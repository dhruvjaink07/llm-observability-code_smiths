"""Telemetry behaviour: connected traces, no PII, bounded labels, fault detection."""

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.trace import SpanKind

from demo import server, telemetry, traffic

PII = {
    "email": "riya.patel@example.com",
    "phone": "+91-9123456780",
    "pan": "FGHIJ5678K",
}
QUESTION = "Can I get a refund for my recent purchase?"
FORBIDDEN_LABELS = {
    "prompt", "question", "user_id", "session_id", "trace_id", "span_id",
    "enduser.pseudo.id", "gen_ai.conversation.id",
}


@pytest.fixture
def client(monkeypatch):
    # Route outbound MCP calls back into the app so both sides are real.
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        server.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.ASGITransport(app=server.app), **kwargs
        ),
    )
    with TestClient(server.app) as test_client:
        test_client.post("/admin/chaos", json={"profile": None})
        yield test_client
        test_client.post("/admin/chaos", json={"profile": None})


def ask(client, path, question=QUESTION, chaos=None, **extra):
    client.post("/admin/chaos", json={"profile": chaos})
    return client.post(path, json={"question": question, **PII, **extra})


def root(spans, path):
    return next(s for s in spans.get_finished_spans() if s.name == f"POST {path}")


def points(metric_reader):
    data = metric_reader.get_metrics_data()
    return [
        (metric.name, point)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.data.data_points
    ]


def test_agent_request_is_one_connected_trace(client, spans):
    client.post("/admin/chaos", json={"profile": None})
    spans.clear()
    assert client.post("/agent", json={"question": QUESTION}).status_code == 200
    # One request, one trace: no second instrumentation layer is active.
    assert len({s.context.trace_id for s in spans.get_finished_spans()}) == 1

    server_span = root(spans, "/agent")
    trace_id = server_span.context.trace_id
    in_trace = [s for s in spans.get_finished_spans() if s.context.trace_id == trace_id]
    by_start = [s.name for s in sorted(in_trace, key=lambda s: s.start_time)]
    assert by_start == [
        "POST /agent",
        "invoke_agent customer_support",
        "retrieval knowledge_base",
        "construct_prompt",
        "chat mock",
        "execute_tool lookup_policy",
        "POST /mcp/tools/lookup_policy",
    ]

    tool = next(s for s in in_trace if s.name.startswith("execute_tool"))
    mcp = next(s for s in in_trace if s.name.startswith("POST /mcp"))
    assert mcp.parent.span_id == tool.context.span_id
    assert mcp.kind is SpanKind.SERVER
    assert mcp.resource.attributes["service.name"] == "customer-support-mcp"


def test_incoming_traceparent_is_continued(client, spans):
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    client.post(
        "/rag",
        json={"question": QUESTION},
        headers={"traceparent": f"00-{trace_id}-b7ad6b7169203331-01"},
    )
    assert format(root(spans, "/rag").context.trace_id, "032x") == trace_id


@pytest.mark.parametrize("path", ["/ask", "/rag", "/agent"])
def test_no_raw_pii_in_spans_logs_or_stdout(client, spans, logs, capsys, path):
    question = (
        f"Please create a ticket, my email is {PII['email']}, "
        f"phone {PII['phone']} and PAN {PII['pan']}"
    )
    assert ask(client, path, question, user_id=PII["email"]).status_code == 200

    exported = "".join(span.to_json() for span in spans.get_finished_spans())
    exported += "".join(record.to_json() for record in logs.get_finished_logs())
    exported += capsys.readouterr().out
    assert "[REDACTED_EMAIL]" in exported
    for value in PII.values():
        assert value not in exported


@pytest.mark.parametrize(
    ("chaos", "path", "outcome"),
    [
        (None, "/rag", "ok"),
        ("silent_bad", "/rag", "empty_answer"),
        ("poor_retrieval", "/rag", "no_answer"),
        ("v2_regression", "/ask", "ungrounded"),
        ("rate_limit", "/agent", "rate_limited"),
    ],
)
def test_outcome_is_detected(client, spans, chaos, path, outcome):
    ask(client, path, chaos=chaos)
    assert root(spans, path).attributes["llm_obs.outcome"] == outcome


@pytest.mark.parametrize("question", traffic.QUESTIONS)
def test_canned_answer_is_ungrounded_for_every_question(client, spans, question):
    ask(client, "/rag", question)
    assert root(spans, "/rag").attributes["llm_obs.outcome"] == "ok"
    spans.clear()
    ask(client, "/rag", question, chaos="v2_regression")
    assert root(spans, "/rag").attributes["llm_obs.outcome"] == "ungrounded"


def test_retry_loop_is_detected(client, spans, logs):
    ask(client, "/agent", chaos="mcp_retry_loop")
    attributes = root(spans, "/agent").attributes
    assert attributes["llm_obs.mcp.calls"] == 3
    assert attributes["llm_obs.mcp.retry_loop"] is True
    events = [r.log_record.attributes["event"] for r in logs.get_finished_logs()]
    assert "mcp_retry_loop" in events


def test_v2_request_is_high_cost_and_v1_is_not(client, spans):
    ask(client, "/ask", prompt_version="v1")
    v1 = root(spans, "/ask").attributes["llm_obs.request.cost_usd"]
    spans.clear()
    ask(client, "/ask", prompt_version="v2")
    v2 = root(spans, "/ask").attributes["llm_obs.request.cost_usd"]
    assert 0 < v1 < telemetry.HIGH_COST_USD < v2


def test_metric_labels_are_bounded(client, metric_reader):
    ask(client, "/rag", prompt_version="client-made-this-up")
    ask(client, "/agent")
    client.get("/no/such/path/12345")

    recorded = points(metric_reader)
    assert {
        "http.server.request.duration",
        "gen_ai.client.token.usage",
        "gen_ai.server.time_to_first_token",
        "llm_obs.cost.usd",
        "llm_obs.cost.inr",
        "llm_obs.mcp.tool.duration",
    } <= {name for name, _ in recorded}
    for _, point in recorded:
        assert not FORBIDDEN_LABELS & set(point.attributes)
        assert point.attributes.get("prompt.version", "v1") in {"v1", "v2", "other"}
        assert point.attributes.get("http.route") != "/no/such/path/12345"


def test_exemplars_only_reference_kept_traces(client, spans, metric_reader):
    points(metric_reader)
    ask(client, "/rag")
    healthy = root(spans, "/rag").context.trace_id
    spans.clear()
    ask(client, "/rag", chaos="silent_bad")
    flagged = root(spans, "/rag").context.trace_id

    trace_ids = {
        exemplar.trace_id for _, point in points(metric_reader) for exemplar in point.exemplars
    }
    assert flagged in trace_ids
    assert healthy not in trace_ids


def test_rate_limit_preserves_prompt_version_and_counts_pii(client, spans, metric_reader):
    question = f"Refund please, email {PII['email']}"
    response = ask(client, "/ask", question=question, chaos="rate_limit", prompt_version="v2")
    assert response.status_code == 429
    server_span = root(spans, "/ask")
    assert server_span.attributes["prompt.version"] == "v2"
    assert server_span.attributes["llm_obs.outcome"] == "rate_limited"
    pii_points = [
        p for name, p in points(metric_reader) if name == "llm_obs.pii.redactions"
    ]
    assert any(
        p.attributes.get("pii.kind") == "email" and p.value >= 1 for p in pii_points
    )


@pytest.mark.parametrize("question", traffic.QUESTIONS)
@pytest.mark.parametrize("with_pii", [False, True])
def test_normal_questions_are_ok_and_relevant_even_with_pii(client, spans, question, with_pii):
    full_q = question + (traffic.PII_SUFFIX.format(**PII) if with_pii else "")
    response = ask(client, "/rag", full_q)
    assert response.status_code == 200
    assert root(spans, "/rag").attributes["llm_obs.outcome"] == "ok"
    pipeline_span = next(
        s for s in spans.get_finished_spans() if s.name == "customer_support.rag"
    )
    assert pipeline_span.attributes["llm_obs.answer.relevance"] >= 0.3


def test_non_request_logs_include_prompt_version(client, logs):
    question = f"Refund please, email {PII['email']}"
    ask(client, "/rag", question=question, chaos="poor_retrieval", prompt_version="v2")
    ask(client, "/agent", chaos="mcp_retry_loop", prompt_version="v2")
    for event_name in ("pii_redacted", "retrieval_degraded", "mcp_retry_loop"):
        matching = [
            r.log_record.attributes
            for r in logs.get_finished_logs()
            if r.log_record.attributes.get("event") == event_name
        ]
        assert matching, event_name
        assert all(a.get("prompt_version") == "v2" for a in matching), event_name


def test_unknown_paid_model_is_not_billed_as_gpt4o(spans):
    with telemetry.llm_call("openai", "future-unlisted-model", "hi", "v1") as finish:
        finish({"input_tokens": 100, "output_tokens": 50, "ttft_ms": 10.0, "answer": "ok"})
    chat_span = next(
        s for s in spans.get_finished_spans() if s.name == "chat future-unlisted-model"
    )
    from llm_obs import attributes as obs_attrs

    assert chat_span.attributes["llm_obs.pricing.model"] == "unpriced"
    assert chat_span.attributes[obs_attrs.LLM_OBS_COST_USD] == 0.0


def test_llm_duration_includes_route_and_prompt_version(client, metric_reader):
    ask(client, "/rag", prompt_version="v2")
    dur_points = [
        p
        for name, p in points(metric_reader)
        if name == "gen_ai.client.operation.duration"
    ]
    assert any(
        p.attributes.get("http.route") == "/rag"
        and p.attributes.get("prompt.version") == "v2"
        for p in dur_points
    )


def test_mcp_tool_not_found_is_observed(client, spans, logs, metric_reader):
    # Trigger a real call to lookup_policy with an unmatched topic.
    import asyncio

    async def call_unknown():
        with telemetry.pipeline(
            "invoke_agent test", "/agent", "v1", "shipping?", "u1", "s1"
        ):
            return await server.execute_mcp_tool("lookup_policy", {"topic": "shipping"})

    result = asyncio.run(call_unknown())
    assert result["found"] is False
    tool_span = next(
        s for s in spans.get_finished_spans() if s.name == "execute_tool lookup_policy"
    )
    assert tool_span.attributes["llm_obs.mcp.found"] is False
    assert any(
        r.log_record.attributes.get("event") == "mcp_tool_not_found"
        for r in logs.get_finished_logs()
    )
    mcp_dur = [
        p for name, p in points(metric_reader) if name == "llm_obs.mcp.tool.duration"
    ]
    assert any(p.attributes.get("outcome") == "not_found" for p in mcp_dur)


def test_mcp_calls_per_request_splits_by_tool(metric_reader):
    with telemetry.pipeline(
        "invoke_agent test", "/agent", "v1", "help", "u1", "s1"
    ):
        with telemetry.tool_call("lookup_policy", {"topic": "refund"}):
            pass
        with telemetry.tool_call("lookup_pricing", {"tier": "pro"}):
            pass
        with telemetry.tool_call("lookup_pricing", {"tier": "basic"}):
            pass

    state = telemetry.RequestState()
    # Check directly through a simulated request finish.
    assert state.tool_call_counts == {}
    # Call via pipeline + Middleware using a tiny ASGI app.
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def endpoint(request):
        with telemetry.pipeline("invoke_agent multi", "/agent", "v1", "help", "u1", "s1"):
            with telemetry.tool_call("lookup_policy", {"topic": "refund"}):
                pass
            with telemetry.tool_call("lookup_pricing", {"tier": "pro"}):
                pass
            with telemetry.tool_call("lookup_pricing", {"tier": "basic"}):
                pass
        return JSONResponse({"ok": True})

    mini = Starlette(routes=[Route("/agent", endpoint, methods=["POST"])])
    mini.add_middleware(telemetry.TelemetryMiddleware)
    with TestClient(mini) as tc:
        assert tc.post("/agent").status_code == 200

    counts = {
        p.attributes["gen_ai.tool.name"]: p.sum
        for name, p in points(metric_reader)
        if name == "llm_obs.mcp.calls_per_request"
    }
    assert counts["lookup_policy"] >= 1
    assert counts["lookup_pricing"] >= 2
