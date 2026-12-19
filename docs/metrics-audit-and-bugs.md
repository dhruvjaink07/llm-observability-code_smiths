# Observability Audit & Bugs List from Metrics

> **Status update:** All non-chaos bugs cataloged below have been fixed and verified with **125 passing tests** (`.venv/bin/pytest -v`). See the [Resolution Summary](#resolution-summary) at the end of this document.

This document audits the observability changes introduced in commits `042e464` (`feat: basic metrics tracked using otel, dashboard created`) and `1a7a22e`, and catalogs application, pipeline, and telemetry bugs surfaced through the emitted OpenTelemetry metrics.

## Verification Scope

- **Unit & integration tests (`.venv/bin/pytest -v`):** **89 passed** in 9.67s.
- **In-process telemetry simulation:** Executed all 6 questions from [`demo/demo/traffic.py`](../demo/demo/traffic.py#L13-L20), PII-suffixed requests, and all 6 chaos profiles against the FastAPI app using OpenTelemetry `InMemoryMetricReader`, `InMemorySpanExporter`, and `InMemoryLogRecordExporter`.
- **Live `docker compose` + Grafana MCP verification:** Started `demo-app` and `otel-lgtm` (`http://localhost:3000`, `http://localhost:8000`), generated 150 requests via `traffic.py --requests 150 --interval 0.1`, and queried live Prometheus, Loki, Tempo, and Grafana Alerting rules via `mcp-grafana`. All 13 provisioned alert rules evaluated with `health="ok"`.
- **Browser UI note:** The `browser` subagent could not open Chrome because Chrome remote debugging (`DevToolsActivePort`) was not enabled on this machine; dashboard queries were verified directly against the live datasources via `mcp-grafana`.

---

## Part 1: Audit of the New Changes

### 1. Alerting & Dashboard Query Bugs

1. **NaN / `+Inf` division bug in `v2` regression alert rules**
   - **Location:** [`dashboards/provisioning/alerting/llm-observability.yaml`](../dashboards/provisioning/alerting/llm-observability.yaml#L490-L548) (`cs-v2-cost`, `cs-v2-quality`)
   - **Issue:** Both rules divide by `v1` `[1h]` baseline rates without a `> 0` denominator guard or a minimum `v1` sample count (unlike dashboard Panel 29, which includes `> 0`). Because `_start_counters_at_zero()` initializes `v1` counters at `0`, zero `v1` traffic in the last hour evaluates `0 / 0 = NaN`, and `v1` traffic consisting only of `429`/`500` responses (`cost = 0`) causes `cs-v2-cost` to divide by `0` (`+Inf`) and false-fire.

2. **Silent `NaN` returned by `cs-v2-cost` inner ratio when `v2` or `v1` is absent**
   - **Location:** [`dashboards/provisioning/alerting/llm-observability.yaml`](../dashboards/provisioning/alerting/llm-observability.yaml#L490-L548) (`cs-v2-cost`, `cs-v2-quality`)
   - **Issue:** Confirmed live via `mcp-grafana`: the inner `v2 / v1` ratio expression evaluates to `NaN` when `v2` has zero requests (and `cs-v2-cost` / `cs-v2-quality` also lack `> 0` and minimum-sample guards on the `v1` `[1h]` baseline). While `and on() (... >= 5)` suppresses firing when `v2 < 5`, running `>= 5` `v2` requests with `0` `v1` requests in the past hour still yields `NaN` (and `v1` traffic with only `429`/`500` responses yields `+Inf` in `cs-v2-cost`).
   - *(Note: Live Prometheus confirmed `service_name="otelcol-contrib"` and `receiver="otlp"` on `otelcol_receiver_accepted_spans_total`, so Panels 51–54, 58, and 60 match the live collector labels without double-counting.)*

3. **Loki `All application logs` panel drops warning/error events when filtered by prompt version**
   - **Location:** [`dashboards/json/llm-observability.json`](../dashboards/json/llm-observability.json) (Panel 44), [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L520-L719)
   - **Issue:** Panel 44 filters `| prompt_version=~"$prompt_version"`, but only `request_completed` logs include `prompt_version`. Selecting `v1` or `v2` in the dashboard variable hides all `retrieval_degraded`, `mcp_retry_loop`, `mcp_tool_failed`, and `pii_redacted` logs.

4. **PII leak alert and panel miss Aadhaar, card numbers, and non-`+` phones**
   - **Location:** [`dashboards/provisioning/alerting/llm-observability.yaml`](../dashboards/provisioning/alerting/llm-observability.yaml#L601-L603) (`cs-pii-leak`), [`dashboards/json/llm-observability.json`](../dashboards/json/llm-observability.json) (Panel 56)
   - **Issue:** Both use `| line_format "{{__line__}} {{.question}}"`, which ignores other structured log attributes, and their regex only checks email, PAN, and `+`-prefixed phone numbers—missing Aadhaar, credit card numbers, and local phone formats (`9876543210`, `202-555-0147`) redacted in [`sdk/llm_obs/redaction.py`](../sdk/llm_obs/redaction.py#L20-L28).

5. **Dashboard panels with missing template variable filters**
   - **Location:** [`dashboards/json/llm-observability.json`](../dashboards/json/llm-observability.json) (Panels 12, 19), [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L605-L609)
   - **Issue:** `gen_ai.client.operation.duration` does not record `http.route` or `prompt.version`, so `$route` and `$prompt_version` do not filter Panel 19 (`LLM call duration p50 / p95 / p99`). Panel 12 (`Error-budget burn rate`) filters by `$route` but omits `prompt_version=~"$prompt_version"`.

### 2. Telemetry, Collector & Configuration Bugs

6. **Pre-pipeline `rate_limit` (`429`) misattributes `prompt_version` and skips PII counting**
   - **Location:** [`demo/demo/server.py`](../demo/demo/server.py#L471-L574), [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L92)
   - **Issue:** `/ask`, `/rag`, and `/agent` check `ACTIVE_CHAOS_PROFILE == "rate_limit"` and raise `HTTPException(429)` before entering `telemetry.pipeline(...)`. As a result, `RequestState.prompt_version` remains `"v1"` even when `prompt_version="v2"` is requested, skewing `llm_obs_requests_total` by version and skipping `pii_redactions` counting.

7. **Silent `gpt-4o` pricing fallback on unknown or local models**
   - **Location:** [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L624-L628)
   - **Issue:** `if not cost:` falls back to `PRICING_MODEL` (`gpt-4o`) for both `0.0` (`mock`/`ollama`) and `None` (unlisted models) or `0`-token calls, labeling `llm_obs.cost.usd` with `gen_ai.request.model=model` while billing at `gpt-4o` rates.

8. **`mcp_calls_per_request` attributes all calls to the last tool**
   - **Location:** [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L460-L461), [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L676)
   - **Issue:** `state.tool_name = tool_name` overwrites earlier tool names, so if `/agent` invokes multiple distinct tools in one request, all calls are recorded under the final tool's `gen_ai.tool.name`.

9. **Single `MeterProvider` mixes `/mcp/tools/*` HTTP metrics into `customer-support-demo`**
   - **Location:** [`demo/demo/telemetry.py`](../demo/demo/telemetry.py#L153-L174)
   - **Issue:** Traces split `/mcp/tools/*` under `service.name="customer-support-mcp"`, whereas `http.server.request.duration` records `/mcp/tools/*` under `service_name="customer-support-demo"`.

10. **Broad card regex & array-attribute gap in redaction**
    - **Location:** [`sdk/llm_obs/redaction.py`](../sdk/llm_obs/redaction.py#L24), [`docker/otel-lgtm/otelcol-config.yaml`](../docker/otel-lgtm/otelcol-config.yaml#L59-L61)
    - **Issue:** `\b(?:[0-9][ -]?){12,15}[0-9]\b` matches any 13–16 digit numeric ID or millisecond timestamp as `[REDACTED_CARD]`. In the collector, OTTL `replace_all_patterns(attributes, "value", ...)` operates on scalar strings and skips array attributes such as `llm_obs.retrieval.document_ids`.

11. **`docker-compose.yml` hardcodes `LLM_MODE: mock`**
    - **Location:** [`docker-compose.yml`](../docker-compose.yml#L25)
    - **Issue:** Setting `LLM_MODE=openai` or `LLM_MODE=ollama` in `.env` has no effect on the `demo-app` container unless changed to `${LLM_MODE:-mock}`.

12. **Stale untracked bug guide**
    - **Location:** [`docs/bugs-and-grafana-guide.md`](../docs/bugs-and-grafana-guide.md)
    - **Issue:** Untracked file still describes the pre-`042e464` starter state ("zero custom metrics, empty Loki, no dashboards/alerts").

13. **Pre-existing SDK bugs still unfixed in `sdk/llm_obs/`**
    - [`sdk/llm_obs/pricing.py`](../sdk/llm_obs/pricing.py#L45-L50): `"gpt-4o"` precedes `"gpt-4o-mini"` in `_PRICING`, causing 16.7× overbilling for unlisted `gpt-4o-mini-*` snapshots; bare Ollama model names (`"llama3.2"`) return `None` instead of `0.0`.
    - [`sdk/llm_obs/handler.py`](../sdk/llm_obs/handler.py#L81-L97), [`sdk/llm_obs/handler.py`](../sdk/llm_obs/handler.py#L202-L261): `on_llm_end` `break` exits only the inner generation loop; `or` treats `0` tokens as falsy and passes `None` into `compute_cost()`; no `on_retriever_start`/`on_retriever_error` span; unlocked `self._active` with cross-context `otel_context.detach()`; `_fail()` records raw exception text even when `redact_content=True` unless wrapped by `RedactingSpanExporter`.
    - [`sdk/llm_obs/tracer.py`](../sdk/llm_obs/tracer.py#L45-L59): `configure()` is not idempotent and registers duplicate `atexit` shutdown handlers on repeated calls.

---

## Part 2: Bugs List Found Using Metrics

### 1. Application & Pipeline Bugs Exposed by Emitted Metrics

| Bug | Metric Evidence (Observed) | Root Cause |
| :--- | :--- | :--- |
| **4/6 normal questions return wrong/off-topic answers (no chaos)** | `llm_obs.answer.relevance` averages **0.139** (`sum=0.833, count=6` per route) while `llm_obs.requests{outcome="ok"}` is 100% (`groundedness >= 0.667`, HTTP 200) | In [`demo/demo/server.py`](../demo/demo/server.py#L111-L130) & [`server.py`](../demo/demo/server.py#L273-L294): `fake_embedding` hashes raw `\w+` tokens without stemming/synonyms (`"Pro pricing plan"` retrieves `refund-policy`; `"charged twice"` misses `billing-sla`), and `_call_llm()` matches `"refund"` before `"billing"` and `"billing"` before `"escalat"`, so multi-doc prompts trigger the wrong canned answer. |
| **PII in questions causes 50% silent `ungrounded` failures (no chaos)** | Appending `traffic.PII_SUFFIX` to the 6 questions on `/rag` produces **3/6** `llm_obs.requests{outcome="ungrounded"}` (`groundedness=0.0`, HTTP 200) | [`retrieve()`](../demo/demo/server.py#L146-L195) embeds the raw question including email/phone/PAN text, shifting cosine similarity to mismatched docs for `Pro pricing`, `escalating ticket`, and `charged twice`. |
| **`slow_rag` retrieval latency spike (HTTP 200)** | `llm_obs.retrieval.duration` = **2.102 s**, `http.server.request.duration` = **2.232 s** | [`_search_knowledge_base()`](../demo/demo/server.py#L167-L168) sleeps `2.1s`. |
| **`poor_retrieval` silent `no_answer` (HTTP 200)** | `llm_obs.retrieval.top_score` = **0.0**, `llm_obs.retrieval.results{result="low_relevance"}` & `llm_obs.requests{outcome="no_answer"}` increment | [`_search_knowledge_base()`](../demo/demo/server.py#L170-L177) returns `irrelevant-document`; `_call_llm()` emits refusal text. |
| **`silent_bad` blank answers at HTTP 200** | `llm_obs.requests{outcome="empty_answer", http.response.status_code=200}`, `llm_obs.answer.groundedness` = **0.0** | [`server.py`](../demo/demo/server.py#L497-L633) overwrites `result["answer"] = ""`. |
| **`v2_regression` 3× cost/token/TTFT spike + ungrounded deflection** | `gen_ai.server.time_to_first_token` = **0.36 s** (vs 0.12 s), `gen_ai.client.token.usage` = **150** (vs 50), `llm_obs.cost.usd` = **\$0.00078** (vs \$0.00026), `llm_obs.requests{prompt.version="v2", outcome="ungrounded"}` | [`_call_llm()`](../demo/demo/server.py#L302-L312) triples TTFT and tokens; endpoints overwrite `answer` with a canned deflection. |
| **`mcp_retry_loop` silent 3× tool fan-out** | `llm_obs.mcp.calls_per_request` = **3**, `llm_obs.mcp.retry_loops` increments, HTTP status = `200`, `outcome = "ok"` | [`agent()`](../demo/demo/server.py#L616-L625) executes `execute_mcp_tool()` 3 times sequentially with identical payloads. |
| **`rate_limit` pre-pipeline 429 burst** | `llm_obs.requests{outcome="rate_limited", http.response.status_code=429}` increments; `http.server.request.duration` ≈ **1.3 ms**; 0 tokens/cost | [`server.py`](../demo/demo/server.py#L471-L573) raises `429` before pipeline execution. |

### 2. Blind Spots Where Current Metrics & Alerts Miss Bugs

1. **No alert on `llm_obs.answer.relevance`:** Because off-topic answers remain grounded in a retrieved document (`groundedness >= 0.667`), the **0.139** average relevance bug passes every SLO and silent-failure alert.
2. **MCP functional tool misses (`found=False`) look like `outcome="ok"`:** In `/agent`, `"Why was I charged twice this month?"` calls `lookup_policy` and gets `{"found": False, "message": "No matching policy was found."}` (and `lookup_pricing` hardcodes `{"tier": "pro"}`, `create_ticket` sends `request.issue` instead of `request.question`, and `infer()` runs before the tool call). `llm_obs.mcp.tool.duration` only sets `outcome="error"` on raised exceptions, hiding `found=False` misses.
3. **Client `422` validation errors burn the Good-answer SLO:** `llm_obs_requests_total` includes `outcome="client_error"` (`422`) in Panel 9, Panel 12, and alert `cs-slo-burn`, so malformed client requests consume reliability error budget.
4. **Inconsistent `ollama` token count & non-standard `"model"` response field:** [`_call_llm()`](../demo/demo/server.py#L332) sets `token_count = output_tokens` (dropping `input_tokens`) in `ollama` mode, and [`server.py`](../demo/demo/server.py#L379) returns `"model": LLM_MODE` instead of `MODEL_NAME`.
5. **Process-global chaos state & unhandled upstream `HTTPStatusError`:** [`ACTIVE_CHAOS_PROFILE`](../demo/demo/server.py#L31) races under concurrent requests, and `response.raise_for_status()` in `ollama`/`openai` modes ([`server.py`](../demo/demo/server.py#L326-L352)) turns upstream 429/503 responses into HTTP 500s.

---

## Part 3: How to Identify Each Bug Using PromQL

Every query below was verified against the live Prometheus metric schema in `otel-lgtm`. Replace `[5m]` with `[15m]` when inspecting sparse traffic.

### 1. Off-Topic Answers Under HTTP 200 (Low Relevance Bug)
- **PromQL:**
  ```promql
  (
    sum by (http_route) (rate(llm_obs_answer_relevance_sum{service_name="customer-support-demo"}[5m]))
  ) / (
    sum by (http_route) (rate(llm_obs_answer_relevance_count{service_name="customer-support-demo"}[5m])) > 0
  )
  ```
- **What to look for:** Values staying below `0.3` (live traffic showed **`0.101`** on `/agent`, **`0.131`** on `/rag`, **`0.140`** on `/ask`) even while `outcome="ok"` is high and groundedness is `~0.60–0.68`.

### 2. Silent HTTP 200 Failures (`empty_answer`, `no_answer`, `ungrounded` — including PII-induced `ungrounded`)
- **PromQL (failure share by type & route):**
  ```promql
  sum by (http_route, outcome) (
    increase(llm_obs_requests_total{service_name="customer-support-demo", outcome=~"empty_answer|no_answer|ungrounded"}[5m])
  )
  ```
- **PromQL (overall silent failure rate):**
  ```promql
  sum(rate(llm_obs_requests_total{service_name="customer-support-demo", outcome=~"empty_answer|no_answer|ungrounded"}[5m]))
  /
  (sum(rate(llm_obs_requests_total{service_name="customer-support-demo", outcome=~"ok|empty_answer|no_answer|ungrounded"}[5m])) > 0)
  ```
- **What to look for:** Non-zero `ungrounded` counts even when `prompt_version="v1"` and no chaos is active (live 150-request run showed `~5` on `/rag`, `~2` on `/ask`, `~1` on `/agent` from PII-suffixed questions), `empty_answer` for `silent_bad`, and `no_answer` for `poor_retrieval`.
- **Loki / TraceQL drill-down:** `{service_name="customer-support-demo"} | outcome=~"empty_answer|no_answer|ungrounded"` and `{ resource.service.name="customer-support-demo" && kind=server && span.llm_obs.outcome =~ "empty_answer|no_answer|ungrounded" }`.

### 3. `slow_rag` (Retrieval Latency Spike vs. LLM Latency)
- **PromQL (p95 retrieval duration vs. overall HTTP duration):**
  ```promql
  histogram_quantile(0.95, sum by (le, http_route) (rate(llm_obs_retrieval_duration_seconds_bucket{service_name="customer-support-demo"}[5m])))
  ```
  Compare against LLM p95:
  ```promql
  histogram_quantile(0.95, sum by (le) (rate(gen_ai_client_operation_duration_seconds_bucket{service_name="customer-support-demo"}[5m])))
  ```
- **What to look for:** Retrieval p95 jumping from `~0.01 s` (`9.5–9.9 ms` baseline) to `> 2.0 s` while LLM call duration remains `~0.12–0.15 s`.

### 4. `poor_retrieval` (Off-Topic / Low-Score Knowledge-Base Matches)
- **PromQL (degraded retrieval rate & mean similarity score):**
  ```promql
  sum by (http_route, result) (increase(llm_obs_retrieval_results_total{service_name="customer-support-demo", result!="ok"}[5m]))
  ```
  ```promql
  sum by (http_route) (rate(llm_obs_retrieval_top_score_sum{service_name="customer-support-demo"}[5m]))
  /
  (sum by (http_route) (rate(llm_obs_retrieval_top_score_count{service_name="customer-support-demo"}[5m])) > 0)
  ```
- **What to look for:** `result="low_relevance"` (or `"empty"`) rising alongside `llm_obs_retrieval_top_score` dropping toward `0.0`.

### 5. `rate_limit` (HTTP `429` Bursts & Pre-Pipeline Short-Circuit)
- **PromQL:**
  ```promql
  sum by (http_route, prompt_version) (
    increase(llm_obs_requests_total{service_name="customer-support-demo", outcome="rate_limited"}[5m])
  )
  ```
- **What to look for:** `outcome="rate_limited"` (`http_response_status_code="429"`) rising while `gen_ai_client_token_usage_count` stays flat and request latency for `429`s is `< 5 ms`. Note the telemetry bug: `429`s always appear under `prompt_version="v1"`.

### 6. `mcp_retry_loop` (Runaway Duplicate Tool Calls at HTTP 200)
- **PromQL (loop counter & average calls per `/agent` request):**
  ```promql
  sum by (gen_ai_tool_name) (increase(llm_obs_mcp_retry_loops_total{service_name="customer-support-demo"}[5m]))
  ```
  ```promql
  sum by (gen_ai_tool_name) (rate(llm_obs_mcp_calls_per_request_sum{service_name="customer-support-demo"}[5m]))
  /
  (sum by (gen_ai_tool_name) (rate(llm_obs_mcp_calls_per_request_count{service_name="customer-support-demo"}[5m])) > 0)
  ```
- **What to look for:** `llm_obs_mcp_retry_loops_total` `> 0` and average calls per request rising from `1` toward `3` with `outcome="ok"` on `llm_obs_mcp_tool_duration_seconds_count`.

### 7. `v2_regression` (3× Cost, Token, TTFT Jump & Quality Drop)
- **PromQL (TTFT p95, tokens/request, and cost/request `v2` vs `v1`):**
  ```promql
  histogram_quantile(0.95, sum by (le, prompt_version) (rate(gen_ai_server_time_to_first_token_seconds_bucket{service_name="customer-support-demo"}[5m])))
  ```
  ```promql
  sum by (prompt_version) (rate(gen_ai_client_token_usage_sum{service_name="customer-support-demo"}[5m]))
  /
  (sum by (prompt_version) (rate(gen_ai_server_time_to_first_token_seconds_count{service_name="customer-support-demo"}[5m])) > 0)
  ```
  ```promql
  (
    sum by (prompt_version) (increase(llm_obs_cost_usd_total{service_name="customer-support-demo"}[5m]))
    /
    (sum by (prompt_version) (increase(llm_obs_requests_total{service_name="customer-support-demo"}[5m])) > 0)
  )
  ```
- **What to look for:** `prompt_version="v2"` showing `~0.36 s` TTFT (vs `~0.12 s`), `~3×` tokens/request, `~3×` cost/request (`>$0.0006`), and rising `outcome="ungrounded"` rate.

### 8. Tail-Sampling Effectiveness & Collector Health
- **PromQL (kept traces by policy, byte reduction, and dropped spans):**
  ```promql
  sum by (policy) (increase(otelcol_processor_tail_sampling_count_traces_sampled_total{service_name="otelcol-contrib", decision="sampled"}[15m]))
  ```
  ```promql
  1 - (
    sum(increase(otelcol_processor_batch_batch_send_size_bytes_sum{service_name="otelcol-contrib", processor="batch/sampled"}[15m]))
    /
    (sum(increase(otelcol_processor_batch_batch_send_size_bytes_sum{service_name="otelcol-contrib", processor="batch/received"}[15m])) > 0)
  )
  ```
- **What to look for:** `low-quality` and `slow` policies keeping 100% of faulty traces while `healthy-baseline` samples down routine traffic (in the live 150-request run, `batch/received` was `422,413` bytes vs `batch/sampled` `74,754` bytes — `~82%` byte reduction).

---

## Resolution Summary

| Category | Item | Fix Applied |
| :--- | :--- | :--- |
| **Alerts & Dashboard** | `cs-v2-cost`, `cs-v2-quality` `NaN`/`+Inf` | Added `> 0` denominator guards on both `v2` and `v1` and `>= 5` `v1` `[1h]` sample guards in `dashboards/provisioning/alerting/llm-observability.yaml`. Guarded Panel 29's `v1` cost/req divisor with `> 0`. |
| **Alerts & Dashboard** | `cs-slo-burn`, Panels 9 & 12 | Excluded `outcome="client_error"` (`422`) from SLO denominator and added `prompt_version=~"$prompt_version"` to Panel 12. |
| **Alerts & Dashboard** | Panel 19 & `gen_ai.client.operation.duration` | Emitted `http.route` and `prompt.version` on `llm_duration` and filtered Panel 19 by `$route` and `$prompt_version`. |
| **Alerts & Dashboard** | Panel 44 dropping warning/error logs | Added `prompt_version` to `pii_redacted`, `retrieval_degraded`, `mcp_retry_loop`, and `mcp_tool_failed` log events. |
| **Alerts & Dashboard** | `cs-pii-leak` & Panel 56 gaps | Expanded `line_format` to cover `question`, `document_ids`, `tool`, `route`, `event`, and `outcome`, and matched email, PAN, `+`-phone, tightened card, Aadhaar, and local phone formats. |
| **Alerts & Dashboard** | Missing relevance alert | Added `cs-low-relevance` alert rule linked to Panel 28 (`< 0.3`, `>= 5` samples in `5m`). |
| **Alerts & Dashboard** | Panel 41 tool misses | Included `mcp_tool_not_found` in `Problem events`. |
| **Telemetry & Config** | Pre-pipeline `rate_limit` (`429`) | Moved the `rate_limit` check inside `telemetry.pipeline(...)` in `/ask`, `/rag`, and `/agent` so `prompt.version` and `pii_redactions` are recorded. |
| **Telemetry & Config** | Unknown model billed as `gpt-4o` | Restricted `PRICING_MODEL` fallback to `mock`/`demo`/`ollama` free providers; unknown paid models record `llm_obs.pricing.model="unpriced"` and `0.0`. |
| **Telemetry & Config** | `mcp_calls_per_request` attribution | Tracked per-tool counts in `RequestState.tool_call_counts` instead of overwriting a single `tool_name`. |
| **Telemetry & Config** | `/mcp/tools/*` mixed metric service | Created a separate `MeterProvider` for `customer-support-mcp` in production so HTTP metrics match trace `service.name`. |
| **Telemetry & Config** | MCP `found=False` hidden as `ok` | Added `telemetry.observe_tool_result()` setting `llm_obs.mcp.found`, logging `mcp_tool_not_found`, and recording `outcome="not_found"`. |
| **Telemetry & Config** | Card regex false positives | Tightened RE2-compatible card pattern in `sdk/llm_obs/redaction.py` and `docker/otel-lgtm/otelcol-config.yaml`, plus Luhn validation in Python. (Array attributes such as `llm_obs.retrieval.document_ids` are scrubbed by `RedactingSpanExporter` before export.) |
| **Telemetry & Config** | `docker-compose.yml` hardcoded `LLM_MODE` | Changed to `LLM_MODE: ${LLM_MODE:-mock}`. |
| **App & Retrieval** | Low relevance / PII-induced `ungrounded` | Normalized/stemmed tokens and stripped PII/redaction markers in `fake_embedding()`, `_call_llm()`, and relevance scoring; selected mock answers primarily from the customer question. |
| **App & Retrieval** | `/agent` routing & `lookup_policy` | Parsed `basic`/`enterprise`/`pro` tier, used redacted `request.question` for default ticket `issue`, set `priority="urgent"` when requested, and added policy synonyms in `demo/demo/mcp_tools.py`. |
| **App & Retrieval** | `ollama` tokens, `model`, errors, pooling | Summed `prompt_eval_count` + `eval_count`, returned `MODEL_NAME`, mapped upstream `HTTPStatusError`/`RequestError` to `HTTPException`, and reused a lifespan-managed `httpx.AsyncClient` for MCP calls. |
| **App & Retrieval** | Global chaos race | Added per-request `X-Chaos-Profile` header support in `server.py` and updated `traffic.py` to use it (preserving `/admin/chaos`). |
| **SDK** | `pricing.py`, `handler.py`, `tracer.py`, `pyproject.toml` | Sorted prefix fallback longest-first and recognized bare `llama3.2` / `provider="ollama"`; fixed `0`/`None` & batched `usage_metadata` in `on_llm_end`; added `on_retriever_start`/`on_retriever_error` spans; locked `self._active` with safe cross-context `detach()`; redacted exception text when `redact_content=True`; made `configure()` idempotent; moved `dev` deps to `[project.optional-dependencies]`. |
| **Docs** | Stale bug guide | Updated `docs/bugs-and-grafana-guide.md` to reflect fixed vs. intentional chaos behavior. |

> **Note:** Live container rebuild/re-verification (`docker compose up --build -d`) could not be executed from this sandboxed shell (`docker` is restricted). Rebuild the stack and re-run `traffic.py` to see the updated metrics, alerts, and dashboard live.
