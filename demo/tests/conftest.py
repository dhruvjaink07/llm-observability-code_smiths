"""Send test telemetry to memory, never to a running local stack."""

import pytest
from llm_obs.redaction import RedactingSpanExporter
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from demo import telemetry

SPANS = InMemorySpanExporter()
METRICS = InMemoryMetricReader()
LOGS = InMemoryLogRecordExporter()


def _tracer_provider(service: str) -> TracerProvider:
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(SPANS)))
    return provider


_logs = LoggerProvider()
_logs.add_log_record_processor(SimpleLogRecordProcessor(LOGS))
telemetry.setup(
    "unused",
    "mock",
    app_provider=_tracer_provider(telemetry.SERVICE),
    mcp_provider=_tracer_provider(telemetry.MCP_SERVICE),
    metric_reader=METRICS,
    logger_provider=_logs,
)


@pytest.fixture
def spans():
    SPANS.clear()
    return SPANS


@pytest.fixture
def logs():
    LOGS.clear()
    return LOGS


@pytest.fixture
def metric_reader():
    return METRICS
