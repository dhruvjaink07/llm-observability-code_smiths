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
