# Repository Bug Status & Grafana Investigation Guide

This document tracks all functional, observability, SDK, and infrastructure bugs from the original starter repository—marking which ones are **Fixed** and which behaviors remain **intentional chaos profiles**—and explains how to verify each in **Grafana**.

> **Test verification:** `.venv/bin/pytest -v` passes **125 tests** covering SDK fixes, app logic, telemetry invariants, alerting guards, and dashboard queries. For the full metrics-era audit and resolution table, see [metrics-audit-and-bugs.md](metrics-audit-and-bugs.md).

---

## Current Stack Status

- **Traces (Tempo):** Full connected waterfall across `customer-support-demo` (`/ask`, `/rag`, `/agent`) and `customer-support-mcp` (`/mcp/tools/*`) with W3C `traceparent` propagation, `retrieval`, `construct_prompt`, `chat`, and `execute_tool` spans.
- **Metrics (Prometheus):** Bounded-cardinality `gen_ai.*` and `llm_obs.*` metrics with `KeptTraceExemplarFilter` exemplars. `/mcp/tools/*` HTTP metrics export under `service_name="customer-support-mcp"` in production.
- **Logs (Loki):** Redacted, trace-correlated OTLP logs (`request_completed`, `pii_redacted`, `retrieval_degraded`, `mcp_retry_loop`, `mcp_tool_not_found`, `mcp_tool_failed`), all carrying `prompt_version`.
- **Collector (`otel-lgtm`):** Two-layer PII redaction (`RedactingSpanExporter` + `transform/pii` with tightened RE2 card regex) and quality-aware `tail_sampling`.
- **Dashboards & Alerts:** Provisioned `llm-observability` dashboard (`http://localhost:3000/d/llm-observability`) and **14** Unified Alerting rules (including `cs-low-relevance` and hardened `cs-v2-cost`, `cs-v2-quality`, `cs-slo-burn`, and `cs-pii-leak`).

---

## Part 1: Application, Logic & Chaos Status (`demo/`)

| Item | Status | Summary |
| :--- | :--- | :--- |
| Cross-boundary `traceparent` (`/agent` → `/mcp/tools/*`) | **Fixed** | `telemetry.tool_call()` injects W3C context and `TelemetryMiddleware` extracts incoming headers into a `customer-support-mcp` server span. |
| `rate_limit` (`429`) before pipeline span | **Fixed** | Moved inside `telemetry.pipeline(...)` in `/ask`, `/rag`, and `/agent`, preserving `prompt.version` and `pii_redactions` counting. |
| Global mutable `ACTIVE_CHAOS_PROFILE` race | **Fixed** | Added optional per-request `X-Chaos-Profile` header (used by `traffic.py`); `/admin/chaos` remains for manual live chaos injection. |
| `/agent` routing, `tier: "pro"`, `lookup_policy` misses | **Fixed** | Parses `basic`/`enterprise`/`pro`, uses redacted `request.question` for default ticket `issue`, detects `urgent`, and supports policy synonyms (`charge`/`charged`/`payment`/`invoice`, etc.). |
| `infer()` token split, `model`, upstream errors | **Fixed** | Sums `prompt_eval_count` + `eval_count` in Ollama mode, returns `MODEL_NAME`, and maps upstream `HTTPStatusError`/`RequestError` to `HTTPException`. |
| `execute_mcp_tool()` connection pooling & errors | **Fixed** | Uses a lifespan-managed `httpx.AsyncClient` and maps `httpx.RequestError` to HTTP `502`. |
| `fake_embedding` & PII-induced `ungrounded` failures | **Fixed** | Redacts PII, strips `[REDACTED_*]`, drops stopwords, and canonicalizes tokens; `_call_llm()` matches intent from the customer question first. |
| Raw PII in telemetry | **Fixed** | Redacted in `telemetry.py`, `RedactingSpanExporter`, and `otelcol-config.yaml` before Tempo/Loki storage. |
| `slow_rag`, `poor_retrieval`, `rate_limit`, `mcp_retry_loop`, `silent_bad`, `v2_regression` | **Intentional Chaos** | Triggered only via `X-Chaos-Profile` or `POST /admin/chaos` for observability testing and live fault demos. |

---

## Part 2: SDK & Instrumentation Status (`sdk/llm_obs/`)

| Item | Status | Summary |
| :--- | :--- | :--- |
| `compute_cost()` prefix-match ordering (16.7× mini overcharge) & bare `llama3.2` | **Fixed** | Matches longest prefix first, accepts optional `provider`, and treats `mock`/`demo`/`ollama` and `llama3.2` as `0.0`. |
| `on_llm_end()` `0`/`None` & batched `usage_metadata` | **Fixed** | Uses `_first_int()` (never treats `0` as falsy) and sums `usage_metadata` across all batched generations. |
| Missing retriever spans | **Fixed** | Added `on_retriever_start()` and `on_retriever_error()`, timing standalone retrievers with fallback to `parent_run_id` when needed. |
| Async/threaded `detach` & `_active` lock | **Fixed** | Guards `self._active` with `threading.Lock()` and handles cross-context `ValueError` in `_detach_token()`. |
| PII leakage via exceptions when `redact_content=True` | **Fixed** | `_fail()` records redacted exception type/message events and status description instead of raw `record_exception(error)`. |
| Non-idempotent `configure()` | **Fixed** | Thread-safe idempotent guard prevents duplicate `atexit` registration and redundant provider creation. |
| Broad card regex (`13-16` digit IDs/timestamps) | **Fixed** | Tightened RE2-compatible card network pattern + Luhn check in Python. |

---

## Part 3: Collector, Grafana & Packaging Status

| Item | Status | Summary |
| :--- | :--- | :--- |
| `tail_sampling` & `transform/pii` in Collector | **Fixed** | Configured in `docker/otel-lgtm/otelcol-config.yaml` with tightened card regex. |
| Provisioned dashboard & alerting mounts | **Fixed** | Mounted in `docker-compose.yml` alongside `LLM_MODE: ${LLM_MODE:-mock}`. |
| Invalid PEP 621 `dev` key in `sdk/pyproject.toml` | **Fixed** | Moved under `[project.optional-dependencies]`. |
| `cs-v2-cost` / `cs-v2-quality` `NaN`/`+Inf` guards | **Fixed** | Added `> 0` denominator guards and `>= 5` `v1` `[1h]` sample guards (plus Panel 29 guard). |
| `cs-slo-burn` & Panels 9/12/19/41/44/56 | **Fixed** | Excluded `422` `client_error` from SLO; added `$prompt_version` to Panel 12 & Panel 19 (and `llm_duration` metric); added `mcp_tool_not_found` to Panel 41; emitted `prompt_version` on all request logs; expanded `cs-pii-leak` & Panel 56 regex/fields. |
| Off-topic answer relevance alert | **Fixed** | Added `cs-low-relevance` rule linked to Panel 28. |

---

## Part 4: Detecting Chaos Profiles & Verifying Fixes in Grafana

| Signal / Fault | PromQL / TraceQL / LogQL |
| :--- | :--- |
| **Silent HTTP 200 failures** (`silent_bad`, `poor_retrieval`, `v2_regression`) | `sum by (http_route, outcome) (increase(llm_obs_requests_total{service_name="customer-support-demo", outcome=~"empty_answer\|no_answer\|ungrounded"}[5m]))` |
| **Low answer relevance** (off-topic responses) | `sum by (http_route) (rate(llm_obs_answer_relevance_sum{service_name="customer-support-demo"}[5m])) / (sum by (http_route) (rate(llm_obs_answer_relevance_count{service_name="customer-support-demo"}[5m])) > 0)` |
| **`slow_rag` retrieval spike** | `histogram_quantile(0.95, sum by (le, http_route) (rate(llm_obs_retrieval_duration_seconds_bucket{service_name="customer-support-demo"}[5m])))` |
| **`rate_limit` (HTTP 429)** | `sum by (http_route, prompt_version) (increase(llm_obs_requests_total{service_name="customer-support-demo", outcome="rate_limited"}[5m]))` *(Tempo: `{ span.http.response.status_code = 429 }`)* |
| **`mcp_retry_loop`** | `sum by (gen_ai_tool_name) (increase(llm_obs_mcp_retry_loops_total{service_name="customer-support-demo"}[5m]))` |
| **MCP functional misses (`found=false`)** | `sum by (gen_ai_tool_name) (increase(llm_obs_mcp_tool_duration_seconds_count{service_name="customer-support-demo", outcome="not_found"}[5m]))` |
| **`v2_regression` cost ratio** | Panel 29 (`v2 cost per request, relative to v1`) and alert `cs-v2-cost` |
| **Raw PII audit** | Panel 56 (`Raw PII in logs`) and alert `cs-pii-leak` (expected: `0`) |
| **Tail sampling savings** | Panels 51–54 (`Trace bytes saved`, `Traces kept, by policy`) |

---

## Live Stack Verification Note

Rebuild and restart the containers locally after pulling these edits:

```bash
docker compose up --build -d
uv run python demo/demo/traffic.py --requests 100 --interval 0.2
```
