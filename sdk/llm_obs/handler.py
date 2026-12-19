
"""LangChain/LangGraph callback handler that emits OTel spans."""

from __future__ import annotations

import threading
import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from opentelemetry import context as otel_context, trace
from opentelemetry.trace import Span, Status, StatusCode

from llm_obs import attributes as attrs
from llm_obs.pricing import compute_cost
from llm_obs.redaction import redact_text

# Storage type: run_id -> (span, otel_context_token, perf_counter_start, model, system)
_Entry = tuple[Span, object, float, str | None, str | None]


class LlmObsCallbackHandler(BaseCallbackHandler):
    """Drop-in LangChain/LangGraph callback handler."""

    raise_error = False

    def __init__(
        self,
        tracer: trace.Tracer | None = None,
        route: str | None = None,
        redact_content: bool = False,
    ) -> None:
        super().__init__()
        self._tracer = tracer or trace.get_tracer("llm_obs")
        self._route = route
        self._redact = redact_content
        self._lock = threading.Lock()
        self._active: dict[UUID, _Entry] = {}

    # ------------------------------------------------------------------
    # LLM events
    # ------------------------------------------------------------------

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        model = _extract_model(serialized, kwargs)
        system = _infer_system(serialized)
        span = self._tracer.start_span(
            "llm.generate", context=self._parent_ctx(parent_run_id)
        )
        token = otel_context.attach(trace.set_span_in_context(span))

        span.set_attribute(attrs.GEN_AI_SYSTEM, system)
        span.set_attribute(attrs.GEN_AI_REQUEST_MODEL, model)

        if self._route:
            span.set_attribute(attrs.LLM_OBS_ROUTE, self._route)

        if not self._redact and prompts:
            span.set_attribute(attrs.LLM_OBS_PROMPT, "\n---\n".join(prompts))

        with self._lock:
            self._active[run_id] = (span, token, time.perf_counter(), model, system)

    def on_llm_end(
        self, response: LLMResult, *, run_id: UUID, **kwargs: Any
    ) -> None:
        entry = self._pop_active(run_id)
        if entry is None:
            return

        span, token, t0, model, system = entry
        try:
            # Token counts: support provider-specific llm_output and
            # AIMessage.usage_metadata formats without treating 0 as falsy.
            llm_out = response.llm_output or {}
            usage = llm_out.get("token_usage") or llm_out.get("usage") or {}

            input_tokens = _first_int(usage, ("prompt_tokens", "input_tokens"))
            output_tokens = _first_int(usage, ("completion_tokens", "output_tokens"))

            meta_input = 0
            meta_output = 0
            found_metadata = False
            for generation_list in response.generations:
                for generation in generation_list:
                    message = getattr(generation, "message", None)
                    metadata = getattr(message, "usage_metadata", None) or {}
                    if metadata:
                        found_metadata = True
                        meta_input += _first_int(metadata, ("input_tokens",))
                        meta_output += _first_int(metadata, ("output_tokens",))

            if found_metadata:
                input_tokens = meta_input
                output_tokens = meta_output

            span.set_attribute(attrs.GEN_AI_USAGE_INPUT_TOKENS, input_tokens)
            span.set_attribute(attrs.GEN_AI_USAGE_OUTPUT_TOKENS, output_tokens)
            span.set_attribute(
                attrs.LLM_OBS_LATENCY_MS,
                int((time.perf_counter() - t0) * 1000),
            )

            cost = compute_cost(
                model or "", input_tokens, output_tokens, provider=system
            )
            if cost is not None:
                span.set_attribute(attrs.LLM_OBS_COST_USD, cost)

            if not self._redact and response.generations:
                texts = [
                    generation.text
                    for generation_list in response.generations
                    for generation in generation_list
                    if hasattr(generation, "text") and generation.text
                ]
                if texts:
                    span.set_attribute(
                        attrs.LLM_OBS_COMPLETION, "\n---\n".join(texts)
                    )

            span.set_status(Status(StatusCode.OK))
        finally:
            _detach_token(token)
            span.end()

    def on_llm_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._fail(run_id, error)

    # ------------------------------------------------------------------
    # Chain events
    # ------------------------------------------------------------------

    def on_chain_start(
        self,
        serialized: dict[str, Any],
        inputs: dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        name = serialized.get("name") or (serialized.get("id") or ["chain"])[-1]
        span = self._tracer.start_span(
            f"chain.{name}", context=self._parent_ctx(parent_run_id)
        )
        token = otel_context.attach(trace.set_span_in_context(span))

        if self._route:
            span.set_attribute(attrs.LLM_OBS_ROUTE, self._route)

        with self._lock:
            self._active[run_id] = (span, token, time.perf_counter(), None, None)

    def on_chain_end(
        self, outputs: dict[str, Any], *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._ok(run_id)

    def on_chain_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._fail(run_id, error)

    # ------------------------------------------------------------------
    # Tool events
    # ------------------------------------------------------------------

    def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        name = serialized.get("name", "tool")
        span = self._tracer.start_span(
            f"tool.{name}", context=self._parent_ctx(parent_run_id)
        )
        token = otel_context.attach(trace.set_span_in_context(span))

        if not self._redact:
            span.set_attribute("tool.input", input_str[:2000])

        with self._lock:
            self._active[run_id] = (span, token, time.perf_counter(), None, None)

    def on_tool_end(
        self, output: Any, *, run_id: UUID, **kwargs: Any
    ) -> None:
        with self._lock:
            entry = self._active.get(run_id)
        if entry and not self._redact:
            entry[0].set_attribute("tool.output", str(output)[:2000])
        self._ok(run_id)

    def on_tool_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._fail(run_id, error)

    # ------------------------------------------------------------------
    # Retriever events
    # ------------------------------------------------------------------

    def on_retriever_start(
        self,
        serialized: dict[str, Any],
        query: str,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        name = serialized.get("name") or (serialized.get("id") or ["retriever"])[-1]
        span = self._tracer.start_span(
            f"retriever.{name}", context=self._parent_ctx(parent_run_id)
        )
        token = otel_context.attach(trace.set_span_in_context(span))

        if self._route:
            span.set_attribute(attrs.LLM_OBS_ROUTE, self._route)
        if not self._redact and query:
            span.set_attribute("gen_ai.retrieval.query.text", query[:2000])

        with self._lock:
            self._active[run_id] = (span, token, time.perf_counter(), None, None)

    def on_retriever_end(
        self,
        documents: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        entry = self._pop_active(run_id)
        if entry is not None:
            span, token, t0, _, _ = entry
            try:
                span.set_attribute(
                    attrs.LLM_OBS_LATENCY_MS,
                    int((time.perf_counter() - t0) * 1000),
                )
                self._attach_retrieved_context(span, documents)
                span.set_status(Status(StatusCode.OK))
            finally:
                _detach_token(token)
                span.end()
            return

        # Fallback if on_retriever_start was never invoked.
        if self._redact or parent_run_id is None:
            return
        with self._lock:
            parent_entry = self._active.get(parent_run_id)
        if parent_entry is None:
            return
        self._attach_retrieved_context(parent_entry[0], documents)

    def on_retriever_error(
        self, error: BaseException, *, run_id: UUID, **kwargs: Any
    ) -> None:
        self._fail(run_id, error)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _attach_retrieved_context(self, span: Span, documents: Any) -> None:
        try:
            doc_list = list(documents or ())
            span.set_attribute("llm_obs.retrieval.document_count", len(doc_list))
            if self._redact:
                return
            texts = [
                document.page_content
                for document in doc_list
                if hasattr(document, "page_content")
            ]
            if texts:
                span.set_attribute(
                    attrs.LLM_OBS_RETRIEVED_CONTEXT,
                    "\n---\n".join(texts)[:4000],
                )
        except Exception:
            pass

    def _pop_active(self, run_id: UUID) -> _Entry | None:
        with self._lock:
            return self._active.pop(run_id, None)

    def _parent_ctx(self, parent_run_id: UUID | None) -> Any:
        if parent_run_id is None:
            return None

        with self._lock:
            entry = self._active.get(parent_run_id)
        return trace.set_span_in_context(entry[0]) if entry else None

    def _ok(self, run_id: UUID) -> None:
        entry = self._pop_active(run_id)
        if entry is None:
            return

        span, token, _, _, _ = entry
        try:
            span.set_status(Status(StatusCode.OK))
        finally:
            _detach_token(token)
            span.end()

    def _fail(self, run_id: UUID, error: BaseException) -> None:
        entry = self._pop_active(run_id)
        if entry is None:
            return

        span, token, _, _, _ = entry
        try:
            if self._redact:
                safe_message = redact_text(str(error))
                span.add_event(
                    "exception",
                    {
                        "exception.type": type(error).__name__,
                        "exception.message": safe_message,
                    },
                )
                span.set_status(Status(StatusCode.ERROR, safe_message))
            else:
                span.record_exception(error)
                span.set_status(Status(StatusCode.ERROR, str(error)))
        finally:
            _detach_token(token)
            span.end()


# ------------------------------------------------------------------
# Module-level helpers
# ------------------------------------------------------------------

def _detach_token(token: object) -> None:
    try:
        otel_context.detach(token)  # type: ignore[arg-type]
    except ValueError:
        # LangChain may invoke end/error callbacks in a different thread or task.
        pass


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return int(value)
    return 0

def _extract_model(serialized: dict[str, Any], kwargs: dict[str, Any]) -> str:
    invocation = kwargs.get("invocation_params") or {}
    return (
        invocation.get("model_name")
        or invocation.get("model")
        or (serialized.get("kwargs") or {}).get("model_name")
        or (serialized.get("kwargs") or {}).get("model")
        or "unknown"
    )


def _infer_system(serialized: dict[str, Any]) -> str:
    needle = " ".join(str(x) for x in (serialized.get("id") or [])).lower()

    if "openai" in needle:
        return "openai"
    if "anthropic" in needle or "claude" in needle:
        return "anthropic"
    if "google" in needle or "gemini" in needle or "vertex" in needle:
        return "google"
    if "cohere" in needle:
        return "cohere"
    if "ollama" in needle:
        return "ollama"
    if "mock" in needle:
        return "mock"

    return "unknown"
