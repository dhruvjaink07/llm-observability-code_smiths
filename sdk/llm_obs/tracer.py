
"""OTel TracerProvider setup for LLM observability."""

from __future__ import annotations

import atexit
from collections.abc import Mapping

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from llm_obs.redaction import RedactingSpanExporter


def _shutdown_provider(provider: TracerProvider) -> None:
    """Flush pending spans and shut down the provider on process exit."""
    try:
        provider.force_flush()
    finally:
        provider.shutdown()


def build_tracer_provider(
    service_name: str,
    otlp_endpoint: str,
    resource_attributes: Mapping[str, str] | None = None,
) -> TracerProvider:
    """Create a provider that batches spans and redacts PII before export."""
    resource = Resource.create({**(resource_attributes or {}), SERVICE_NAME: service_name})
    provider = TracerProvider(resource=resource)

    exporter = OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)
    # A short delay keeps all spans of a trace inside the collector's
    # tail-sampling decision window.
    provider.add_span_processor(
        BatchSpanProcessor(RedactingSpanExporter(exporter), schedule_delay_millis=1_000)
    )
    atexit.register(_shutdown_provider, provider)
    return provider


def configure(
    service_name: str = "llm-app",
    otlp_endpoint: str = "http://localhost:4317",
) -> trace.Tracer:
    """Set up a TracerProvider with a batching OTLP exporter and return a Tracer.

    Call once at application startup before creating any callback handlers.
    Export is async/batched — the instrumented app's request path is never blocked.
    """
    trace.set_tracer_provider(build_tracer_provider(service_name, otlp_endpoint))

    return trace.get_tracer(
        "llm_obs",
        schema_url="https://opentelemetry.io/schemas/1.24.0",
    )
