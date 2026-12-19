"""Traces, metrics and logs for the customer-support demo.

Design rules:

* Metric labels come from fixed sets (route template, prompt version, model,
  tool, outcome). User, session, prompt and trace IDs never become labels.
* Outcomes are judged from what the request did (answer, retrieved context,
  tool calls). The active chaos profile is never read here, so faults are
  detected the same way a real one would be.
* Request metrics are buffered and recorded when the request ends. Only then is
  it known whether tail sampling keeps the trace, so exemplars are attached
  only to traces that will exist in Tempo.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from llm_obs import attributes as attrs
from llm_obs.pricing import compute_cost
from llm_obs.redaction import redact_text, redact_value, redact_with_counts
from llm_obs.tracer import build_tracer_provider
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.logs import SeverityNumber
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import ExemplarFilter, MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanKind, Status, StatusCode

SERVICE = "customer-support-demo"
MCP_SERVICE = "customer-support-mcp"
AI_ROUTES = frozenset({"/ask", "/rag", "/agent"})
# Each outcome with the HTTP status it normally comes with.
OUTCOMES = {
    "ok": 200,
    "empty_answer": 200,
    "no_answer": 200,
    "ungrounded": 200,
    "rate_limited": 429,
    "client_error": 422,
    "error": 500,
}
UNTRACED_PATHS = frozenset({"/health", "/docs", "/openapi.json", "/favicon.ico"})

# Mock and local models are free, which would leave every cost panel at zero.
# They are priced as this model instead; the span records which one was used.
PRICING_MODEL = os.getenv("LLM_PRICING_MODEL", "gpt-4o")
USD_INR_RATE = float(os.getenv("USD_INR_RATE", "88.0"))
HASH_SALT = os.getenv("TELEMETRY_HASH_SALT", "local-demo-salt")

# Must match the tail_sampling policies in docker/otel-lgtm/otelcol-config.yaml.
SLOW_REQUEST_SECONDS = 1.0
HIGH_COST_USD = 0.0006
RETRY_LOOP_CALLS = 3

MIN_GROUNDEDNESS = 0.3
MIN_RETRIEVAL_SCORE = 0.05
MAX_CONTENT_CHARS = 2000

_STOPWORDS = frozenset(
    "a an and are as at be been by can could do does for from has have how i if in is it "
    "me my not of on or our please that the this to was were what when why will with "
    "within you your".split()
)
_REFUSAL = re.compile(r"\b(?:could not|couldn't|cannot|unable to) find\b", re.IGNORECASE)


# ---------------------------------------------------------
# Per-request state
# ---------------------------------------------------------

@dataclass
class RequestState:
    route: str = "unmatched"
    prompt_version: str = "v1"
    outcome: str | None = None
    retrieval_result: str | None = None
    groundedness: float | None = None
    question: str = ""
    cost_usd: float = 0.0
    tokens: int = 0
    tool_calls: Counter[str] = field(default_factory=Counter)
    tool_call_counts: Counter[str] = field(default_factory=Counter)
    retry_loop: bool = False
    pending: list[Callable[[], None]] = field(default_factory=list)


_state: ContextVar[RequestState | None] = ContextVar("request_state", default=None)
_trace_is_kept: ContextVar[bool] = ContextVar("trace_is_kept", default=False)
_tool_found: ContextVar[bool | None] = ContextVar("tool_found", default=None)


class KeptTraceExemplarFilter(ExemplarFilter):
    """Only offer exemplars for traces that tail sampling is certain to keep."""

    def should_sample(self, value, time_unix_nano, attributes, context) -> bool:  # type: ignore[no-untyped-def]
        return (
            _trace_is_kept.get()
            and trace.get_current_span(context).get_span_context().is_valid
        )


# ---------------------------------------------------------
# Providers
# ---------------------------------------------------------

_configured = False
_mcp_provider: TracerProvider | None = None
_mcp_http_duration: Any = None
_mcp_http_active: Any = None
_logger: Any = None

tracer = trace.get_tracer(SERVICE)


def _resource(service_name: str) -> dict[str, str]:
    return {
        SERVICE_NAME: service_name,
        "service.version": "1.0.0",
        "deployment.environment.name": os.getenv("DEPLOYMENT_ENVIRONMENT", "local"),
    }


def setup(
    otlp_endpoint: str,
    model: str,
    *,
    app_provider: TracerProvider | None = None,
    mcp_provider: TracerProvider | None = None,
    metric_reader: MetricReader | None = None,
    logger_provider: LoggerProvider | None = None,
) -> None:
    """Configure all three signals once. Tests pass in-memory replacements."""
    global _configured, _logger, _mcp_provider, _mcp_http_duration, _mcp_http_active
    if _configured:
        return
    _configured = True

    trace.set_tracer_provider(
        app_provider or build_tracer_provider(SERVICE, otlp_endpoint, _resource(SERVICE))
    )
    # The MCP tools stand in for a separate service, so their spans carry their
    # own service.name. That gives a real service boundary in the trace.
    _mcp_provider = mcp_provider or build_tracer_provider(
        MCP_SERVICE, otlp_endpoint, _resource(MCP_SERVICE)
    )

    metrics.set_meter_provider(
        MeterProvider(
            metric_readers=[
                metric_reader
                or PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=otlp_endpoint, insecure=True),
                    export_interval_millis=5_000,
                )
            ],
            resource=Resource.create(_resource(SERVICE)),
            exemplar_filter=KeptTraceExemplarFilter(),
        )
    )

    if metric_reader is None:
        mcp_meter_provider = MeterProvider(
            metric_readers=[
                PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=otlp_endpoint, insecure=True),
                    export_interval_millis=5_000,
                )
            ],
            resource=Resource.create(_resource(MCP_SERVICE)),
            exemplar_filter=KeptTraceExemplarFilter(),
        )
        atexit.register(mcp_meter_provider.shutdown)
        mcp_meter = mcp_meter_provider.get_meter(MCP_SERVICE)
        _mcp_http_duration = mcp_meter.create_histogram(
            "http.server.request.duration", "s", "HTTP server request duration.",
            explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS,
        )
        _mcp_http_active = mcp_meter.create_up_down_counter(
            "http.server.active_requests", "{request}", "Requests being served now.",
        )

    if logger_provider is None:
        logger_provider = LoggerProvider(resource=Resource.create(_resource(SERVICE)))
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=otlp_endpoint, insecure=True))
        )
        atexit.register(logger_provider.shutdown)
    _logger = logger_provider.get_logger(SERVICE)
    _start_counters_at_zero(model)


# ---------------------------------------------------------
# Instruments
# ---------------------------------------------------------

_meter = metrics.get_meter(SERVICE)

_LATENCY_BUCKETS = [
    0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1, 1.5, 2, 2.5, 3, 5, 10,
]
_TOKEN_BUCKETS = [10, 20, 30, 40, 60, 80, 100, 150, 200, 300, 500, 1000, 4000, 16000]
_SCORE_BUCKETS = [0.0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]

http_duration = _meter.create_histogram(
    "http.server.request.duration", "s", "HTTP server request duration.",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS,
)
http_active = _meter.create_up_down_counter(
    "http.server.active_requests", "{request}", "Requests being served now.",
)
ai_requests = _meter.create_counter(
    "llm_obs.requests", "{request}", "AI requests by judged outcome.",
)
llm_duration = _meter.create_histogram(
    "gen_ai.client.operation.duration", "s", "LLM call duration.",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS,
)
llm_ttft = _meter.create_histogram(
    "gen_ai.server.time_to_first_token", "s", "Time to first token.",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS,
)
llm_tokens = _meter.create_histogram(
    "gen_ai.client.token.usage", "{token}", "Tokens used per LLM call.",
    explicit_bucket_boundaries_advisory=_TOKEN_BUCKETS,
)
llm_cost_usd = _meter.create_counter(
    "llm_obs.cost.usd", "{USD}", "Estimated inference cost in US dollars.",
)
llm_cost_inr = _meter.create_counter(
    "llm_obs.cost.inr", "{INR}", "Estimated inference cost in Indian rupees.",
)
retrieval_duration = _meter.create_histogram(
    "llm_obs.retrieval.duration", "s", "Knowledge-base retrieval duration.",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS,
)
retrieval_results = _meter.create_counter(
    "llm_obs.retrieval.results", "{retrieval}", "Retrievals by judged result.",
)
retrieval_score = _meter.create_histogram(
    "llm_obs.retrieval.top_score", "{score}", "Best question/document similarity.",
    explicit_bucket_boundaries_advisory=_SCORE_BUCKETS,
)
answer_groundedness = _meter.create_histogram(
    "llm_obs.answer.groundedness", "{score}", "Share of answer phrases found in the context.",
    explicit_bucket_boundaries_advisory=_SCORE_BUCKETS,
)
answer_relevance = _meter.create_histogram(
    "llm_obs.answer.relevance", "{score}", "Share of question terms covered by the answer.",
    explicit_bucket_boundaries_advisory=_SCORE_BUCKETS,
)
mcp_duration = _meter.create_histogram(
    "llm_obs.mcp.tool.duration", "s", "MCP tool call duration.",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS,
)
mcp_calls_per_request = _meter.create_histogram(
    "llm_obs.mcp.calls_per_request", "{call}", "MCP tool calls made by one request.",
    explicit_bucket_boundaries_advisory=[1, 2, 3, 5, 10, 20],
)
mcp_retry_loops = _meter.create_counter(
    "llm_obs.mcp.retry_loops", "{loop}", "Requests repeating an identical tool call.",
)
pii_redactions = _meter.create_counter(
    "llm_obs.pii.redactions", "{value}", "PII values found in user prompts.",
)


def _start_counters_at_zero(model: str) -> None:
    """Publish every bounded label set up front.

    Prometheus increase() cannot see the step from "no series" to the first
    value, so without this the first burst of a rare fault raises no alert.
    """
    for route in AI_ROUTES:
        for version in ("v1", "v2"):
            labels = {"http.route": route, "prompt.version": version}
            for outcome, status in OUTCOMES.items():
                ai_requests.add(
                    0, {**labels, "outcome": outcome, "http.response.status_code": status}
                )
            llm_cost_usd.add(0, {**labels, attrs.GEN_AI_REQUEST_MODEL: model})
            llm_cost_inr.add(0, {**labels, attrs.GEN_AI_REQUEST_MODEL: model})
        for result in ("ok", "empty", "low_relevance"):
            retrieval_results.add(0, {"http.route": route, "result": result})
        for kind in ("email", "phone", "pan", "aadhaar", "card"):
            pii_redactions.add(0, {"http.route": route, "pii.kind": kind})
    for tool in ("lookup_policy", "lookup_pricing", "create_ticket"):
        mcp_retry_loops.add(0, {"gen_ai.tool.name": tool})


def _record(write: Callable[[], None]) -> None:
    """Buffer a measurement until the request ends, or write it immediately."""
    state = _state.get()
    if state is None:
        write()
    else:
        state.pending.append(write)


def _version_label(prompt_version: str) -> str:
    # prompt_version is client input; an open label would be unbounded.
    return prompt_version if prompt_version in {"v1", "v2"} else "other"


def _request_labels() -> dict[str, str]:
    state = _state.get() or RequestState()
    return {"http.route": state.route, "prompt.version": state.prompt_version}


# ---------------------------------------------------------
# Logs
# ---------------------------------------------------------

_SEVERITY = {
    "INFO": SeverityNumber.INFO,
    "WARN": SeverityNumber.WARN,
    "ERROR": SeverityNumber.ERROR,
}


def log_event(level: str, event: str, message: str, **fields: Any) -> None:
    """Write a redacted, trace-correlated log to Loki and to stdout as JSON."""
    message = redact_text(message)
    attributes = {
        "event": event,
        **{key: redact_value(value) for key, value in fields.items() if value is not None},
    }
    if _logger is not None:
        _logger.emit(
            timestamp=time.time_ns(),
            severity_number=_SEVERITY[level],
            severity_text=level,
            body=message,
            attributes=attributes,
        )
    context = trace.get_current_span().get_span_context()
    entry = {"level": level.lower(), "service": SERVICE, "msg": message, **attributes}
    if context.is_valid:
        entry["trace_id"] = format(context.trace_id, "032x")
    print(json.dumps(entry), flush=True)


def _pseudonym(value: str) -> str:
    return hashlib.sha256(f"{HASH_SALT}:{value}".encode()).hexdigest()[:16]


# ---------------------------------------------------------
# HTTP server boundary
# ---------------------------------------------------------

class TelemetryMiddleware:
    """Opens the server span, then records metrics and the request log."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or scope["path"] in UNTRACED_PATHS:
            await self.app(scope, receive, send)
            return

        method = scope["method"] if scope["method"] in {"GET", "POST"} else "_OTHER"
        headers = {
            key.decode("latin-1"): value.decode("latin-1") for key, value in scope["headers"]
        }
        is_mcp = scope["path"].startswith("/mcp/")
        server_tracer = (
            _mcp_provider.get_tracer(MCP_SERVICE)
            if is_mcp and _mcp_provider is not None
            else tracer
        )
        active_instrument = (
            _mcp_http_active if is_mcp and _mcp_http_active is not None else http_active
        )
        duration_instrument = (
            _mcp_http_duration if is_mcp and _mcp_http_duration is not None else http_duration
        )
        state = RequestState()
        status = 500

        async def send_with_status(message) -> None:  # type: ignore[no-untyped-def]
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        state_token = _state.set(state)
        active_labels = {"http.request.method": method}
        active_instrument.add(1, active_labels)
        start = time.perf_counter()
        try:
            with server_tracer.start_as_current_span(
                method, context=extract(headers), kind=SpanKind.SERVER
            ) as span:
                try:
                    await self.app(scope, receive, send_with_status)
                finally:
                    duration = time.perf_counter() - start
                    _finish_request(
                        span, state, scope, method, status, duration, duration_instrument
                    )
        finally:
            active_instrument.add(-1, active_labels)
            _state.reset(state_token)


def _route_label(scope: dict[str, Any]) -> str:
    """Use a fixed route, not the raw path, so unknown URLs share one label."""
    if scope.get("route") is None:
        return "unmatched"
    # No route in this app has path parameters, so a matched path is a template.
    return scope["path"]


def _finish_request(
    span: trace.Span,
    state: RequestState,
    scope: dict[str, Any],
    method: str,
    status: int,
    duration: float,
    duration_instrument: Any = None,
) -> None:
    state.route = _route_label(scope)
    if status == 429:
        state.outcome = "rate_limited"
    elif status >= 500:
        state.outcome = "error"
    elif status >= 400:
        state.outcome = "client_error"

    http_labels = {
        "http.request.method": method,
        "http.route": state.route,
        "http.response.status_code": status,
    }
    span.update_name(f"{method} {state.route}")
    span.set_attributes(http_labels)
    if status >= 500:
        span.set_status(Status(StatusCode.ERROR))

    is_ai = state.route in AI_ROUTES
    mcp_calls = sum(state.tool_calls.values())
    if is_ai:
        state.outcome = state.outcome or "ok"
        span.set_attributes(
            {
                "llm_obs.outcome": state.outcome,
                "prompt.version": state.prompt_version,
                "llm_obs.request.cost_usd": state.cost_usd,
                "llm_obs.mcp.calls": mcp_calls,
                "llm_obs.mcp.retry_loop": state.retry_loop,
            }
        )

    kept = (
        status >= 400
        or duration > SLOW_REQUEST_SECONDS
        or state.cost_usd > HIGH_COST_USD
        or state.retry_loop
        or (is_ai and state.outcome != "ok")
    )
    kept_token = _trace_is_kept.set(kept)
    try:
        for write in state.pending:
            write()
        (duration_instrument or http_duration).record(duration, http_labels)
        if is_ai:
            ai_requests.add(
                1,
                {
                    **_request_labels(),
                    "outcome": state.outcome or "ok",
                    "http.response.status_code": status,
                },
            )
        for tool_name, count in state.tool_call_counts.items():
            mcp_calls_per_request.record(count, {"gen_ai.tool.name": tool_name})
    finally:
        _trace_is_kept.reset(kept_token)

    if is_ai:
        level = "ERROR" if status >= 500 else "INFO" if state.outcome == "ok" else "WARN"
        log_event(
            level,
            "request_completed",
            f"{method} {state.route} {status} outcome={state.outcome} "
            f"duration={duration * 1000:.0f}ms prompt={state.prompt_version}",
            route=state.route,
            status=status,
            outcome=state.outcome,
            prompt_version=state.prompt_version,
            duration_ms=round(duration * 1000, 1),
            tokens=state.tokens,
            cost_usd=round(state.cost_usd, 8),
            groundedness=state.groundedness,
            retrieval_result=state.retrieval_result,
            mcp_calls=mcp_calls,
            question=state.question or None,
        )


# ---------------------------------------------------------
# Pipeline stages
# ---------------------------------------------------------

@contextmanager
def pipeline(
    name: str,
    route: str,
    prompt_version: str,
    question: str,
    user_id: str,
    session_id: str,
) -> Iterator[trace.Span]:
    """Span around one AI request. Counts and masks PII found in the question."""
    state = _state.get() or RequestState()
    state.route = route
    state.prompt_version = _version_label(prompt_version)
    redacted, found = redact_with_counts(question)
    state.question = redacted[:MAX_CONTENT_CHARS]

    with tracer.start_as_current_span(name) as span:
        span.set_attributes(
            {
                "http.route": route,
                "prompt.version": state.prompt_version,
                "enduser.pseudo.id": _pseudonym(user_id),
                "gen_ai.conversation.id": _pseudonym(session_id),
                "llm_obs.pii.redacted": sum(found.values()),
            }
        )
        for kind, count in found.items():
            labels = {"http.route": route, "pii.kind": kind}
            _record(lambda count=count, labels=labels: pii_redactions.add(count, labels))
        if found:
            log_event(
                "INFO", "pii_redacted", "PII removed from prompt telemetry",
                route=route, prompt_version=state.prompt_version,
                kinds=",".join(sorted(found)),
            )
        yield span


@contextmanager
def retrieval(question: str) -> Iterator[Callable[[list[dict[str, str]], float], None]]:
    """Span around retrieval. Call the yielded function with documents and score."""
    start = time.perf_counter()
    with tracer.start_as_current_span("retrieval knowledge_base") as span:
        span.set_attributes(
            {
                "gen_ai.operation.name": "retrieval",
                "gen_ai.data_source.id": "support-knowledge-base",
                "gen_ai.retrieval.query.text": redact_text(question)[:MAX_CONTENT_CHARS],
            }
        )

        def finish(documents: list[dict[str, str]], top_score: float) -> None:
            duration = time.perf_counter() - start
            if not documents:
                result = "empty"
            elif top_score < MIN_RETRIEVAL_SCORE:
                result = "low_relevance"
            else:
                result = "ok"
            state = _state.get()
            if state is not None:
                state.retrieval_result = result

            document_ids = [document["id"] for document in documents]
            span.set_attributes(
                {
                    "llm_obs.retrieval.document_count": len(documents),
                    "llm_obs.retrieval.document_ids": document_ids,
                    "llm_obs.retrieval.top_score": round(top_score, 4),
                    "llm_obs.retrieval.result": result,
                }
            )
            req_labels = _request_labels()
            route = req_labels["http.route"]
            labels = {"http.route": route, "result": result}
            _record(lambda: retrieval_duration.record(duration, {"http.route": route}))
            _record(lambda: retrieval_results.add(1, labels))
            _record(lambda: retrieval_score.record(max(top_score, 0.0), {"http.route": route}))
            if result != "ok" or duration > SLOW_REQUEST_SECONDS:
                log_event(
                    "WARN",
                    "retrieval_degraded",
                    f"Retrieval degraded: result={result} duration={duration * 1000:.0f}ms "
                    f"top_score={top_score:.2f}",
                    route=route,
                    prompt_version=req_labels["prompt.version"],
                    retrieval_result=result,
                    duration_ms=round(duration * 1000, 1),
                    top_score=round(top_score, 4),
                    document_ids=",".join(document_ids),
                )

        yield finish


@contextmanager
def prompt_construction(prompt_version: str) -> Iterator[Callable[[str], None]]:
    """Span around prompt building. Call the yielded function with the prompt."""
    with tracer.start_as_current_span("construct_prompt") as span:

        def finish(prompt: str) -> None:
            span.set_attributes(
                {
                    "prompt.version": _version_label(prompt_version),
                    "llm_obs.prompt.characters": len(prompt),
                    "llm_obs.prompt.words": len(prompt.split()),
                }
            )

        yield finish


@contextmanager
def llm_call(
    provider: str, model: str, prompt: str, prompt_version: str
) -> Iterator[Callable[[dict[str, Any]], None]]:
    """Span around inference. Call the yielded function with the LLM result."""
    start = time.perf_counter()
    base = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": provider,
        attrs.GEN_AI_REQUEST_MODEL: model,
    }
    with tracer.start_as_current_span(f"chat {model}", kind=SpanKind.CLIENT) as span:
        span.set_attributes(
            {
                **base,
                attrs.GEN_AI_SYSTEM: provider,
                "prompt.version": _version_label(prompt_version),
                attrs.LLM_OBS_PROMPT: redact_text(prompt)[:MAX_CONTENT_CHARS],
            }
        )

        def finish(result: dict[str, Any]) -> None:
            input_tokens = result["input_tokens"]
            output_tokens = result["output_tokens"]
            ttft = result["ttft_ms"] / 1000
            priced_as = model
            cost = compute_cost(model, input_tokens, output_tokens, provider=provider)
            if provider.lower() in {"mock", "demo", "ollama"} and cost == 0.0:
                priced_as = PRICING_MODEL
                cost = compute_cost(PRICING_MODEL, input_tokens, output_tokens) or 0.0
            elif cost is None:
                priced_as = "unpriced"
                cost = 0.0

            state = _state.get()
            if state is not None:
                state.cost_usd += cost
                state.tokens += input_tokens + output_tokens

            span.set_attributes(
                {
                    attrs.GEN_AI_RESPONSE_MODEL: model,
                    attrs.GEN_AI_USAGE_INPUT_TOKENS: input_tokens,
                    attrs.GEN_AI_USAGE_OUTPUT_TOKENS: output_tokens,
                    attrs.LLM_OBS_COST_USD: cost,
                    "llm_obs.cost_inr": cost * USD_INR_RATE,
                    "llm_obs.pricing.model": priced_as,
                    "llm_obs.ttft_ms": result["ttft_ms"],
                    attrs.LLM_OBS_COMPLETION: redact_text(result["answer"])[:MAX_CONTENT_CHARS],
                }
            )
            labels = {**_request_labels(), attrs.GEN_AI_REQUEST_MODEL: model}
            input_labels = {**labels, "gen_ai.token.type": "input"}
            output_labels = {**labels, "gen_ai.token.type": "output"}
            _record(lambda: llm_ttft.record(ttft, labels))
            _record(lambda: llm_tokens.record(input_tokens, input_labels))
            _record(lambda: llm_tokens.record(output_tokens, output_labels))
            _record(lambda: llm_cost_usd.add(cost, labels))
            _record(lambda: llm_cost_inr.add(cost * USD_INR_RATE, labels))

        labels = {**base, **_request_labels()}
        try:
            yield finish
        except Exception as exc:
            labels["error.type"] = type(exc).__name__
            span.set_attribute("error.type", type(exc).__name__)
            raise
        finally:
            duration = time.perf_counter() - start
            _record(lambda: llm_duration.record(duration, labels))


def observe_tool_result(tool_name: str, result: dict[str, Any]) -> None:
    """Record whether an MCP tool found a match or returned a functional miss."""
    if "found" not in result:
        return
    found = bool(result["found"])
    _tool_found.set(found)
    span = trace.get_current_span()
    span.set_attribute("llm_obs.mcp.found", found)
    if not found:
        state = _state.get() or RequestState()
        log_event(
            "WARN",
            "mcp_tool_not_found",
            f"MCP tool {tool_name} returned found=false",
            route=state.route,
            prompt_version=state.prompt_version,
            tool=tool_name,
        )


@contextmanager
def tool_call(tool_name: str, payload: dict[str, Any]) -> Iterator[dict[str, str]]:
    """Span around an MCP tool call. Yields the headers that carry the trace."""
    state = _state.get() or RequestState()
    # Identical tool and arguments repeated in one request is a runaway loop.
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    key = f"{tool_name}:{digest}"
    state.tool_calls[key] += 1
    state.tool_call_counts[tool_name] += 1
    attempt = state.tool_calls[key]
    start = time.perf_counter()

    found_token = _tool_found.set(None)
    with tracer.start_as_current_span(
        f"execute_tool {tool_name}", kind=SpanKind.CLIENT
    ) as span:
        span.set_attributes(
            {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": tool_name,
                "gen_ai.tool.type": "function",
                "mcp.method.name": "tools/call",
                "llm_obs.mcp.attempt": attempt,
                "peer.service": MCP_SERVICE,
            }
        )
        if attempt == RETRY_LOOP_CALLS:
            state.retry_loop = True
            _record(lambda: mcp_retry_loops.add(1, {"gen_ai.tool.name": tool_name}))
            log_event(
                "WARN",
                "mcp_retry_loop",
                f"Runaway MCP retry loop: {tool_name} called {attempt} times "
                "with identical arguments",
                route=state.route,
                prompt_version=state.prompt_version,
                tool=tool_name,
                mcp_calls=attempt,
            )
        headers: dict[str, str] = {}
        inject(headers)
        labels = {"gen_ai.tool.name": tool_name, "outcome": "ok"}
        try:
            yield headers
        except Exception as exc:
            labels["outcome"] = "error"
            span.set_attribute("error.type", type(exc).__name__)
            log_event(
                "ERROR",
                "mcp_tool_failed",
                f"MCP tool {tool_name} failed: {type(exc).__name__}: {exc}",
                route=state.route,
                prompt_version=state.prompt_version,
                tool=tool_name,
            )
            raise
        finally:
            if labels["outcome"] == "ok" and _tool_found.get() is False:
                labels["outcome"] = "not_found"
            _tool_found.reset(found_token)
            duration = time.perf_counter() - start
            _record(lambda: mcp_duration.record(duration, labels))


# ---------------------------------------------------------
# Answer quality
# ---------------------------------------------------------

_REDACTED_MARKER = re.compile(r"\[REDACTED_[A-Z_]+\]")
_RELEVANCE_SYNONYMS = {
    "charged": "charge",
    "charges": "charge",
    "charging": "charge",
    "twice": "duplicate",
    "double": "duplicate",
    "escalate": "escalation",
    "escalated": "escalation",
    "escalating": "escalation",
    "refunds": "refund",
    "refunded": "refund",
    "refunding": "refund",
    "plans": "plan",
    "prices": "pricing",
    "price": "pricing",
    "tickets": "ticket",
    "issues": "issue",
    "queries": "query",
    "resolve": "response",
    "resolution": "response",
}


def _words(text: str) -> list[str]:
    return [
        word for word in re.findall(r"[a-z0-9]+", text.lower()) if word not in _STOPWORDS
    ]


def _relevance_words(text: str) -> set[str]:
    """Normalized content words for relevance scoring (ignores redaction tokens)."""
    cleaned = _REDACTED_MARKER.sub(" ", text)
    return {
        _RELEVANCE_SYNONYMS.get(word, word)
        for word in _words(cleaned)
        if word not in {"reach", "pan", "email", "phone", "aadhaar", "card", "long", "take", "month"}
    }


def _phrases(text: str) -> set[tuple[str, str]]:
    """Neighbouring word pairs. Single words are too easy to match by chance:
    a canned "contact support" reply shares half its words with any policy."""
    words = _words(text)
    return set(zip(words, words[1:], strict=False))


def _coverage(needed: set[Any], available: set[Any]) -> float:
    return len(needed & available) / len(needed) if needed else 0.0


def judge_answer(answer: str, context: str) -> tuple[str, float]:
    """Classify an HTTP 200 answer. A cheap lexical check, not an LLM judge."""
    if not answer.strip():
        return "empty_answer", 0.0
    groundedness = _coverage(_phrases(answer), _phrases(context))
    if _REFUSAL.search(answer):
        return "no_answer", groundedness
    if groundedness < MIN_GROUNDEDNESS:
        return "ungrounded", groundedness
    return "ok", groundedness


def observe_answer(
    answer: str,
    documents: list[dict[str, str]],
    tool_result: dict[str, Any] | None = None,
) -> None:
    """Record whether the final answer is usable, grounded and on topic."""
    state = _state.get() or RequestState()
    context = " ".join(f"{doc['title']} {doc['content']}" for doc in documents)
    if tool_result:
        context += " " + json.dumps(tool_result)
    state.outcome, groundedness = judge_answer(answer, context)
    state.groundedness = round(groundedness, 3)
    relevance = _coverage(_relevance_words(state.question), _relevance_words(answer))

    trace.get_current_span().set_attributes(
        {
            "llm_obs.outcome": state.outcome,
            "llm_obs.answer.groundedness": state.groundedness,
            "llm_obs.answer.relevance": round(relevance, 3),
            "llm_obs.answer.characters": len(answer),
        }
    )
    labels = _request_labels()
    _record(lambda: answer_groundedness.record(groundedness, labels))
    _record(lambda: answer_relevance.record(relevance, labels))
