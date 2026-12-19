"""PII redaction applied before telemetry leaves the process.

This is the first of two layers. The OpenTelemetry Collector repeats the same
patterns (docker/otel-lgtm/otelcol-config.yaml) so that services which do not
use this SDK are covered too. Keep the two pattern lists in step.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status

_CARD_PATTERN = re.compile(
    r"\b(?:"
    r"4[0-9]{3}(?:[ -]?[0-9]{4}){3}|"
    r"5[1-5][0-9]{2}(?:[ -]?[0-9]{4}){3}|"
    r"2[2-7][0-9]{2}(?:[ -]?[0-9]{4}){3}|"
    r"3[47][0-9]{2}[ -]?[0-9]{6}[ -]?[0-9]{5}|"
    r"6(?:011|5[0-9]{2})(?:[ -]?[0-9]{4}){3}|"
    r"4[0-9]{12}"
    r")\b"
)

# Order matters: an international phone number must be matched before the bare
# 12-digit Aadhaar pattern, otherwise "+919876543210" is labelled as an ID.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("pan", re.compile(r"(?i)\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("phone", re.compile(r"\+[0-9][0-9 ().-]{8,16}[0-9]")),
    ("card", _CARD_PATTERN),
    ("aadhaar", re.compile(r"\b[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}\b")),
    ("phone", re.compile(r"\b[6-9][0-9]{4}[ -]?[0-9]{5}\b")),
    ("phone", re.compile(r"\b[0-9]{3}[-. ][0-9]{3}[-. ][0-9]{4}\b")),
)


def _passes_luhn(digits: str) -> bool:
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        num = ord(ch) - 48
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def redact_with_counts(text: str) -> tuple[str, dict[str, int]]:
    """Return the redacted text and how many values of each kind were removed."""
    counts: dict[str, int] = {}
    for kind, pattern in _PATTERNS:
        if kind == "card":
            found = 0

            def _replace_card(match: re.Match[str]) -> str:
                nonlocal found
                digits = re.sub(r"[ -]", "", match.group(0))
                if _passes_luhn(digits):
                    found += 1
                    return "[REDACTED_CARD]"
                return match.group(0)

            text = pattern.sub(_replace_card, text)
        else:
            text, found = pattern.subn(f"[REDACTED_{kind.upper()}]", text)
        if found:
            counts[kind] = counts.get(kind, 0) + found
    return text, counts


def redact_text(text: str) -> str:
    """Replace emails, phone numbers, PANs, Aadhaar and card numbers."""
    return redact_with_counts(text)[0]


def redact_value(value: Any) -> Any:
    """Redact strings, including those nested in lists and mappings."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: redact_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [redact_value(item) for item in value]
    return value


def _redact_span(span: ReadableSpan) -> ReadableSpan:
    return ReadableSpan(
        name=redact_text(span.name),
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=redact_value(span.attributes or {}),
        events=[
            Event(event.name, redact_value(event.attributes or {}), event.timestamp)
            for event in span.events
        ],
        links=span.links,
        kind=span.kind,
        status=Status(
            span.status.status_code,
            redact_text(span.status.description) if span.status.description else None,
        ),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingSpanExporter(SpanExporter):
    """Wraps an exporter so attributes, events and status text are redacted."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._exporter.export([_redact_span(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._exporter.force_flush(timeout_millis)
