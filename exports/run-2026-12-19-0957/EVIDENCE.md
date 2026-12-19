# Evidence Packet — `mcp_retry_loop` & `rate_limit` (`2026-12-19T09:57Z`)

Supplements [`exports/run-2026-12-19-0856/`](../run-2026-12-19-0856/EVIDENCE.md) with live dashboard panel screenshots, panel metadata, PromQL comparisons, and `trace_id` analysis for **`mcp_retry_loop`** (`~09:03Z` / `14:33 IST`, 4 `/agent` requests) and **`rate_limit` (`HTTP 429`)** (`~09:20Z` / `14:50 IST`, 5 requests across `/ask`, `/rag`, and `/agent`).

- **Capture window:** `http://localhost:3000/d/llm-observability?from=now-1h&to=now` captured at `2026-12-19T09:57Z` (`15:27 IST`).

---

## 1. Side-by-Side Comparison: Identification from Metrics

| Dimension | `mcp_retry_loop` (Runaway MCP Retry Loop) | `rate_limit` (`HTTP 429` Burst / No Real Limiter) |
| :--- | :--- | :--- |
| **App trigger** | [`agent()`](../../demo/demo/server.py#L616-L625) loops `execute_mcp_tool()` 3× with identical args | [`ask()` / `rag()` / `agent()`](../../demo/demo/server.py#L471-L574) raise `HTTPException(429)` before `telemetry.pipeline()` |
| **HTTP status & `outcome`** | HTTP `200`, `outcome="ok"` (silent failure) | HTTP `429`, `outcome="rate_limited"` (hard failure) |
| **Overview row** | **Normal** (`Hard failures` = 0%, `Silent failures` = 0%) | **Degraded** (`Hard failures` > 0%, `Request outcomes` shows `rate_limited`, `Error-budget burn rate` climbs) |
| **RED metrics row** | Status `200` only; latency ~158–166 ms | **Panel 15** shows `429` spike; **Panel 16** shows `< 10 ms` exemplar dots |
| **LLM / Retrieval / MCP rows** | **Panel 35** (`Tool calls by tool`) 3× spike; **Panel 37** (`Tool calls per agent request`) = `3.0`; **Panel 38** (`Runaway retry loops`) `> 0` | **All flat (`0`)** — pipeline never starts (`tokens=0`, `mcp_calls=0`) |
| **Primary PromQL** | `sum by (gen_ai_tool_name) (increase(llm_obs_mcp_retry_loops_total{service_name="customer-support-demo"}[5m]))` | `sum by (http_route, prompt_version) (increase(llm_obs_requests_total{service_name="customer-support-demo", outcome="rate_limited"}[5m]))` |
| **Ratio / supporting PromQL** | `rate(llm_obs_mcp_calls_per_request_sum[5m]) / (rate(llm_obs_mcp_calls_per_request_count[5m]) > 0)` (`1` → `3`) | `rate(llm_obs_requests_total{outcome="rate_limited"}[5m]) / (rate(llm_obs_requests_total[5m]) > 0)` |
| **Alert rule** | `cs-mcp-loop`: fires at `>= 2` loops in `5m` (`for: 1m`) | `cs-rate-limit`: fires at `> 10%` of requests AND `>= 3` in `5m` (`for: 1m`) |
| **Tail-sampling policy (Panel 54)** | `mcp-retry-loop` (`span.llm_obs.mcp.retry_loop = true`) | `http-4xx-5xx` (`http.response.status_code` in `400..599`) |
| **Metric blind spot / bug** | If `create_ticket` loops, metrics don't expose the 3 duplicate ticket IDs; if multiple tools ran in one request, `calls_per_request` attributes all calls to the last tool | `429` runs before `pipeline()`, so `v2` requests are mislabeled as `prompt_version="v1"` and `pii_redactions` are skipped; also no real rate limiter exists in code |

---

## 2. Which Issue Requires `trace_id`?

| Stage | `mcp_retry_loop` | `rate_limit` (`429`) |
| :--- | :--- | :--- |
| **Detection & Alerting** | **No `trace_id` needed** — `llm_obs_mcp_retry_loops_total` and `llm_obs_mcp_calls_per_request` catch and alert on it directly in Prometheus. | **No `trace_id` needed** — `llm_obs_requests_total{outcome="rate_limited"}` and status `429` catch and alert on it directly in Prometheus. |
| **Root-Cause Verification** | **Yes (`trace_id` recommended/needed)** — Metrics tell you *which tool* looped, not *what happened inside the request*. Opening a `trace_id` (e.g. `92eaa1eec34242b9a24e4c49d9a04ad6`) in Tempo proves all **3 consecutive `execute_tool` → `POST /mcp/tools/*`** spans happened sequentially inside one request, shows per-attempt timing (`llm_obs.mcp.attempt = 1, 2, 3`), and links across `customer-support-demo` → `customer-support-mcp`. | **Usually No (optional)** — Since `tokens=0` and `mcp_calls=0` in metrics/logs already point to an early reject, a `trace_id` (e.g. `16f294a93a4b26b8e2a7e8fe6656d18c`) is only needed to confirm *where* the `429` originated: **1 `< 1 ms` server span with 0 child spans** = rejected at API entry (vs. an upstream OpenAI/MCP `429`, which would show a `chat` or `execute_tool` child span failing). *(Filter Tempo by `span.http.response.status_code = 429`, not `status = error`.)* |

---

## 3. Panel Metadata (`dashboards/json/llm-observability.json`)

| Panel ID | Title & Type | `gridPos` | Datasource | Unit & Thresholds | Description | Query (`expr` / `query`) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **3** | `Hard failures` (`stat`) | `x:3, y:1, w:3, h:4` | `prometheus` | `percentunit`, orange `0.02`, red `0.05` | Share of requests answered with HTTP 429 or 5xx. | `(sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version", outcome=~"error\|rate_limited"}[5m]))) / ((sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version"}[5m]))) > 0)` |
| **10** | `Firing and pending alerts` (`alertlist`) | `x:0, y:5, w:8, h:9` | `null` | `null` | Every rule links to this dashboard, the matching traces and the matching logs. | Built-in Grafana alertlist |
| **11** | `Request outcomes` (`timeseries`) | `x:8, y:5, w:10, h:9` | `prometheus` | `reqps`, green (`null`) | What users actually received. Everything except "ok" is a problem, including the HTTP 200 outcomes. | `sum by (outcome) (rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version"}[$__rate_interval])) > 0` |
| **12** | `Error-budget burn rate` (`timeseries`) | `x:18, y:5, w:6, h:9` | `prometheus` | `x`, red `6` | How fast the 5% error budget is being spent. 1x is sustainable; the alert fires above 6x on both windows. | `(1 - (sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", outcome=~"ok"}[5m]))) / ((sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route"}[5m]))) > 0)) / 0.05` (and `[30m]`) |
| **15** | `Responses by status code` (`timeseries`) | `x:8, y:15, w:8, h:9` | `prometheus` | `reqps`, green (`null`) | HTTP status codes. Compare with "Request outcomes": silent failures are all 200 here. | `sum by (http_response_status_code) (rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version"}[$__rate_interval])) > 0` |
| **16** | `Latency p50 / p95 / p99` (`timeseries`, `exemplar: true`) | `x:16, y:15, w:8, h:9` | `prometheus` | `s`, red `1.5` | Request latency. Dots are exemplars. They are only attached to traces that tail sampling keeps, so every dot opens. | `histogram_quantile(0.5\|0.95\|0.99, sum by (le) (rate(http_server_request_duration_seconds_bucket{service_name="customer-support-demo", http_route=~"$route"}[$__rate_interval])))` |
| **35** | `Tool calls by tool` (`timeseries`) | `x:0, y:70, w:6, h:9` | `prometheus` | `ops`, green (`null`) | MCP tool calls per second. | `sum by (gen_ai_tool_name) (rate(llm_obs_mcp_tool_duration_seconds_count{service_name="customer-support-demo"}[$__rate_interval]))` |
| **36** | `Tool latency p95` (`timeseries`) | `x:6, y:70, w:6, h:9` | `prometheus` | `s`, green (`null`) | Includes the HTTP round trip to the tool server. | `histogram_quantile(0.95, sum by (le, gen_ai_tool_name) (rate(llm_obs_mcp_tool_duration_seconds_bucket{service_name="customer-support-demo"}[$__rate_interval])))` |
| **37** | `Tool calls per agent request` (`timeseries`) | `x:12, y:70, w:6, h:9` | `prometheus` | `short`, green (`null`) | Healthy requests make one call. A rise means the agent is repeating itself. | `(sum by (gen_ai_tool_name) (rate(llm_obs_mcp_calls_per_request_sum{service_name="customer-support-demo"}[$__rate_interval]))) / ((sum by (gen_ai_tool_name) (rate(llm_obs_mcp_calls_per_request_count{service_name="customer-support-demo"}[$__rate_interval]))) > 0)` |
| **38** | `Runaway retry loops` (`timeseries`) | `x:18, y:70, w:6, h:9` | `prometheus` | `short`, green (`null`) | Requests that called the same tool with identical arguments three or more times. | `sum by (gen_ai_tool_name) (increase(llm_obs_mcp_retry_loops_total{service_name="customer-support-demo"}[$__rate_interval]))` |
| **41** | `Problem events` (`timeseries`) | `x:8, y:80, w:8, h:9` | `loki` (`range`) | `short`, green (`null`) | Detected problems, counted from structured log events. | `sum by (event) (count_over_time({service_name="customer-support-demo"} \| event=~"mcp_retry_loop\|mcp_tool_failed\|retrieval_degraded" [$__auto]))` |
| **43** | `Problem logs` (`logs`) | `x:0, y:89, w:12, h:10` | `loki` (`range`) | `null` | Warnings and errors only. | `{service_name="customer-support-demo"} \| detected_level=~"warn\|error" \| route=~"$route"` |
| **46** | `Failed, slow and low-quality requests` (`table`) | `x:0, y:100, w:12, h:10` | `tempo` (`traceql`, `limit: 30`) | `null` | These are always kept by tail sampling. | `{ resource.service.name="customer-support-demo" && kind=server && (status=error \|\| span.http.response.status_code >= 400 \|\| duration > 1s \|\| span.llm_obs.outcome =~ "empty_answer\|no_answer\|ungrounded" \|\| span.llm_obs.mcp.retry_loop = true) } \| select(span.llm_obs.outcome, span.prompt.version, span.http.response.status_code, span.llm_obs.mcp.calls)` |
| **54** | `Traces kept, by policy` (`timeseries`) | `x:16, y:121, w:8, h:9` | `prometheus` | `short`, green (`null`) | Why traces were kept. One trace can match several policies. | `sum by (policy) (increase(otelcol_processor_tail_sampling_count_traces_sampled_total{service_name="otelcol-contrib", decision="sampled"}[$__rate_interval]))` |

---

## 4. Timestamped Screenshots

- `screenshots/2026-12-19T09-57Z_01-overview-row.png` — Overview row (`ok` at `14:33` vs. `rate_limited` at `14:50`, `Hard failures` `100.0%`, `SLI (1h)` `44.5%`, `Error-budget burn rate` `20.0 x`)
- `screenshots/2026-12-19T09-57Z_02-red-metrics-row.png` — RED metrics row (`200` at `14:33` vs. `429` at `14:50`, `Latency p50 / p95 / p99` with exemplar dots)
- `screenshots/2026-12-19T09-57Z_03-mcp-tools-row.png` — MCP tools row (`Tool calls by tool`, `Tool latency p95` `24.3 ms`, `Tool calls per agent request` `3.0`, `Runaway retry loops` `8.66` / `4.33` / `4.33`)
- `screenshots/2026-12-19T09-57Z_04-logs-problem-events.png` — Logs row (`Problem events`: `mcp_retry_loop` `4`)
- `screenshots/2026-12-19T09-57Z_05-logs-problem-logs.png` — Logs row (`Problem logs`: `WARN` `429` `outcome=rate_limited`)
- `screenshots/2026-12-19T09-57Z_06-traces-failed-table.png` — Traces row (`Failed, slow and low-quality requests` showing `429` `<1 ms`–`1 ms` traces and `164–166 ms` retry-loop traces)
- `screenshots/2026-12-19T09-57Z_07-telemetry-pipeline-row.png` — Telemetry pipeline row (`Metric series` `747`, `Spans refused or failed` `0`, `App health check` `UP`)
- `screenshots/2026-12-19T09-57Z_08-traces-kept-by-policy.png` — Panel 54 (`mcp-retry-loop` `13.3` vs. `http-4xx-5xx` `20.3`)
