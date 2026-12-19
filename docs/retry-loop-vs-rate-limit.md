# `mcp_retry_loop` vs. `rate_limit` (`HTTP 429`): Metric Identification, `trace_id` Usage & Panel Metadata

This document compares how **`mcp_retry_loop`** and **`rate_limit` (`HTTP 429`)** are identified from metrics, explains when **`trace_id`** is required, and records the full Grafana panel metadata for every panel involved.

> **Live capture window:** All screenshots below were captured from `http://localhost:3000/d/llm-observability?from=now-1h&to=now` (`Last 1 hour`), showing both the **`~14:33` `mcp_retry_loop` burst** (4 `/agent` requests) and the **`~14:50` `rate_limit` (`429`) burst** (5 requests across `/ask`, `/rag`, and `/agent`).

---

## 1. Side-by-Side Comparison: Identification from Metrics

| Dimension | `mcp_retry_loop` (Runaway MCP Retry Loop) | `rate_limit` (`HTTP 429` Burst / No Real Limiter) |
| :--- | :--- | :--- |
| **App trigger** | [`agent()`](../demo/demo/server.py#L616-L625) loops `execute_mcp_tool()` 3× with identical args | [`ask()` / `rag()` / `agent()`](../demo/demo/server.py#L471-L574) raise `HTTPException(429)` before `telemetry.pipeline()` |
| **HTTP status & `outcome`** | HTTP `200`, `outcome="ok"` (silent failure) | HTTP `429`, `outcome="rate_limited"` (hard failure) |
| **Overview row** | **Normal** (`Hard failures` = 0%, `Silent failures` = 0%) | **Degraded** (`Hard failures` > 0%, `Request outcomes` shows `rate_limited`, `Error-budget burn rate` climbs) |
| **RED metrics row** | Status `200` only; latency slightly higher (~158–166 ms) | **Panel 15** shows `429` spike; **Panel 16** shows `< 5 ms` exemplar dots |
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
| **Root-Cause Verification** | **Yes (`trace_id` recommended/needed)** — Metrics tell you *which tool* looped, not *what happened inside the request*. Opening a `trace_id` (e.g. `92eaa1eec34242b9a24e4c49d9a04ad6`) in Tempo proves all **3 consecutive `execute_tool` → `POST /mcp/tools/*`** spans happened sequentially inside one request, shows per-attempt timing (`llm_obs.mcp.attempt = 1, 2, 3`), and links across `customer-support-demo` → `customer-support-mcp`. | **Usually No (optional)** — Since `tokens=0` and `mcp_calls=0` in metrics/logs already point to an early reject, a `trace_id` (e.g. `16f294a93a4b26b8e2a7e8fe6656d18c`) is only needed to confirm *where* the `429` originated: **1 `< 1 ms` server span with 0 child spans** = rejected at API entry (vs. an upstream OpenAI/MCP `429`, which would show a `chat` or `execute_tool` child span failing). *(Note: filter Tempo by `span.http.response.status_code = 429`, not `status = error`, because `429` spans do not set `StatusCode.ERROR`.)* |

---

## 3. Panel Metadata (`dashboards/json/llm-observability.json`)

All panels live in dashboard UID `llm-observability` (`http://localhost:3000/d/llm-observability`).

### A. Panels for `mcp_retry_loop`

| Panel ID & Link | Title & Type | `gridPos` | Datasource | Unit & Thresholds | Description | Query (`expr` / `query`) & `legendFormat` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **35** ([Open](http://localhost:3000/d/llm-observability?viewPanel=35)) | `Tool calls by tool` (`timeseries`) | `x:0, y:70, w:6, h:9` | `prometheus` | `ops`, green (`null`) | MCP tool calls per second. | `sum by (gen_ai_tool_name) (rate(llm_obs_mcp_tool_duration_seconds_count{service_name="customer-support-demo"}[$__rate_interval]))`<br>Legend: `{{gen_ai_tool_name}}` |
| **36** ([Open](http://localhost:3000/d/llm-observability?viewPanel=36)) | `Tool latency p95` (`timeseries`) | `x:6, y:70, w:6, h:9` | `prometheus` | `s`, green (`null`) | Includes the HTTP round trip to the tool server. | `histogram_quantile(0.95, sum by (le, gen_ai_tool_name) (rate(llm_obs_mcp_tool_duration_seconds_bucket{service_name="customer-support-demo"}[$__rate_interval])))`<br>Legend: `{{gen_ai_tool_name}}` |
| **37** ([Open](http://localhost:3000/d/llm-observability?viewPanel=37)) | `Tool calls per agent request` (`timeseries`) | `x:12, y:70, w:6, h:9` | `prometheus` | `short`, green (`null`) | Healthy requests make one call. A rise means the agent is repeating itself. | `(sum by (gen_ai_tool_name) (rate(llm_obs_mcp_calls_per_request_sum{service_name="customer-support-demo"}[$__rate_interval]))) / ((sum by (gen_ai_tool_name) (rate(llm_obs_mcp_calls_per_request_count{service_name="customer-support-demo"}[$__rate_interval]))) > 0)`<br>Legend: `{{gen_ai_tool_name}}` |
| **38** ([Open](http://localhost:3000/d/llm-observability?viewPanel=38)) | `Runaway retry loops` (`timeseries`) | `x:18, y:70, w:6, h:9` | `prometheus` | `short`, green (`null`) | Requests that called the same tool with identical arguments three or more times. | `sum by (gen_ai_tool_name) (increase(llm_obs_mcp_retry_loops_total{service_name="customer-support-demo"}[$__rate_interval]))`<br>Legend: `{{gen_ai_tool_name}}`<br>Linked Alert: `cs-mcp-loop` (`> 1.5` in `5m`, `for: 1m`, `severity: critical`) |
| **41** ([Open](http://localhost:3000/d/llm-observability?viewPanel=41)) | `Problem events` (`timeseries`) | `x:8, y:80, w:8, h:9` | `loki` (`range`) | `short`, green (`null`) | Detected problems, counted from structured log events. | `sum by (event) (count_over_time({service_name="customer-support-demo"} \| event=~"mcp_retry_loop\|mcp_tool_failed\|retrieval_degraded" [$__auto]))`<br>Legend: `{{event}}` |

### B. Panels for `rate_limit` (`HTTP 429`)

| Panel ID & Link | Title & Type | `gridPos` | Datasource | Unit & Thresholds | Description | Query (`expr` / `query`) & `legendFormat` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **3** ([Open](http://localhost:3000/d/llm-observability?viewPanel=3)) | `Hard failures` (`stat`) | `x:3, y:1, w:3, h:4` | `prometheus` | `percentunit`, green (`null`), orange (`0.02`), red (`0.05`) | Share of requests answered with HTTP 429 or 5xx. | `(sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version", outcome=~"error\|rate_limited"}[5m]))) / ((sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version"}[5m]))) > 0)`<br>Legend: `Hard failures` |
| **11** ([Open](http://localhost:3000/d/llm-observability?viewPanel=11)) | `Request outcomes` (`timeseries`) | `x:8, y:5, w:10, h:9` | `prometheus` | `reqps`, green (`null`) | What users actually received. Everything except "ok" is a problem, including the HTTP 200 outcomes. | `sum by (outcome) (rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version"}[$__rate_interval])) > 0`<br>Legend: `{{outcome}}` |
| **12** ([Open](http://localhost:3000/d/llm-observability?viewPanel=12)) | `Error-budget burn rate` (`timeseries`) | `x:18, y:5, w:6, h:9` | `prometheus` | `x`, green (`null`), red (`6`) | How fast the 5% error budget is being spent. 1x is sustainable; the alert fires above 6x on both windows. | A (`5m window`): `(1 - (sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", outcome=~"ok"}[5m]))) / ((sum(rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route"}[5m]))) > 0)) / 0.05`<br>B (`30m window`): same over `[30m]` |
| **15** ([Open](http://localhost:3000/d/llm-observability?viewPanel=15)) | `Responses by status code` (`timeseries`) | `x:8, y:15, w:8, h:9` | `prometheus` | `reqps`, green (`null`) | HTTP status codes. Compare with "Request outcomes": silent failures are all 200 here. | `sum by (http_response_status_code) (rate(llm_obs_requests_total{service_name="customer-support-demo", http_route=~"$route", prompt_version=~"$prompt_version"}[$__rate_interval])) > 0`<br>Legend: `{{http_response_status_code}}`<br>Linked Alert: `cs-rate-limit` (`> 0.1` and `>= 3` in `5m`, `for: 1m`, `severity: warning`) |
| **16** ([Open](http://localhost:3000/d/llm-observability?viewPanel=16)) | `Latency p50 / p95 / p99` (`timeseries`, `exemplar: true`) | `x:16, y:15, w:8, h:9` | `prometheus` | `s`, green (`null`), red (`1.5`) | Request latency. Dots are exemplars. They are only attached to traces that tail sampling keeps, so every dot opens. | A (`p50`): `histogram_quantile(0.5, sum by (le) (rate(http_server_request_duration_seconds_bucket{service_name="customer-support-demo", http_route=~"$route"}[$__rate_interval])))`<br>B (`p95`): `histogram_quantile(0.95, ...)`<br>C (`p99`): `histogram_quantile(0.99, ...)` |

### C. Shared Triage Panels (Alerts, Logs, Traces & Tail Sampling)

| Panel ID & Link | Title & Type | `gridPos` | Datasource | Unit & Thresholds | Description | Query (`expr` / `query`) & `legendFormat` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **10** ([Open](http://localhost:3000/d/llm-observability?viewPanel=10)) | `Firing and pending alerts` (`alertlist`) | `x:0, y:5, w:8, h:9` | `null` | `null` | Every rule links to this dashboard, the matching traces and the matching logs. | Built-in Grafana alertlist (no PromQL target) |
| **43** ([Open](http://localhost:3000/d/llm-observability?viewPanel=43)) | `Problem logs` (`logs`) | `x:0, y:89, w:12, h:10` | `loki` (`range`) | `null` | Warnings and errors only. | `{service_name="customer-support-demo"} \| detected_level=~"warn\|error" \| route=~"$route"` |
| **46** ([Open](http://localhost:3000/d/llm-observability?viewPanel=46)) | `Failed, slow and low-quality requests` (`table`) | `x:0, y:100, w:12, h:10` | `tempo` (`traceql`, `limit: 30`, `tableType: traces`) | `null` | These are always kept by tail sampling. | `{ resource.service.name="customer-support-demo" && kind=server && (status=error \|\| span.http.response.status_code >= 400 \|\| duration > 1s \|\| span.llm_obs.outcome =~ "empty_answer\|no_answer\|ungrounded" \|\| span.llm_obs.mcp.retry_loop = true) } \| select(span.llm_obs.outcome, span.prompt.version, span.http.response.status_code, span.llm_obs.mcp.calls)` |
| **54** ([Open](http://localhost:3000/d/llm-observability?viewPanel=54)) | `Traces kept, by policy` (`timeseries`) | `x:16, y:121, w:8, h:9` | `prometheus` | `short`, green (`null`) | Why traces were kept. One trace can match several policies. | `sum by (policy) (increase(otelcol_processor_tail_sampling_count_traces_sampled_total{service_name="otelcol-contrib", decision="sampled"}[$__rate_interval]))`<br>Legend: `{{policy}}` |

---

## 4. Live Panel Screenshots

### Overview Row (Panels 2–12)
Shows `Request outcomes` (`ok` at `14:33` vs. `rate_limited` at `14:50`), `Hard failures` (`100.0%`), `SLI (1h)` (`44.5%`), and `Error-budget burn rate` (`20.0 x`).

![Overview row](images/01-overview-row.png)

### RED Metrics Row (Panels 14–16)
Shows `Request rate by route` (`/agent` at `14:33`, `/ask` at `14:50`), `Responses by status code` (`200` at `14:33` vs. `429` at `14:50`), and `Latency p50 / p95 / p99` with exemplar dots (`175–200 ms` at `14:33` vs. `<10 ms` at `14:50`).

![RED metrics row](images/02-red-metrics-row.png)

### MCP Tools Row (Panels 35–38)
Shows the `14:33` `mcp_retry_loop` burst across `create_ticket`, `lookup_policy`, and `lookup_pricing`: `Tool calls by tool` (`0.109 ops/s` / `0.0544 ops/s`), `Tool latency p95` (`24.3 ms`), `Tool calls per agent request` (`3.0`), and `Runaway retry loops` (`8.66` / `4.33` / `4.33`).

![MCP tools row](images/03-mcp-tools-row.png)

### Logs (Loki) Row — `Problem events` (Panel 41) & `Problem logs` (Panel 43)
Shows `Problem events` (`mcp_retry_loop: 4` spike at `14:33`) and `Problem logs` (`WARN` `POST /ask 429`, `POST /agent 429`, `POST /rag 429` `outcome=rate_limited` at `14:50:12`).

![Logs problem events](images/04-logs-problem-events.png)

![Logs problem logs](images/05-logs-problem-logs.png)

### Traces (Tempo) Row — `Failed, slow and low-quality requests` (Panel 46)
Lists both the `14:50:12` `429` traces (`<1 ms`–`1 ms`) and the `14:33:16` `POST /agent` `mcp_retry_loop` traces (`164 ms`, `166 ms`).

![Traces failed table](images/06-traces-failed-table.png)

### Telemetry Pipeline Row & `Traces kept, by policy` (Panel 54)
Shows `Telemetry pipeline` stats (`Metric series` `747`, `Spans refused or failed` `0`, `App health check` `UP`) and Panel 54 isolating `mcp-retry-loop` (`13.3` total at `14:33`) vs. `http-4xx-5xx` (`20.3` total at `14:50`).

![Telemetry pipeline row](images/07-telemetry-pipeline-row.png)

![Traces kept by policy](images/08-traces-kept-by-policy.png)
