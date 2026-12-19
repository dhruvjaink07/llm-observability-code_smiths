# Evidence packet — run `2026-12-19T08:56:20Z`

Scope: one synthetic traffic run of **100 requests** via `traffic.py`, investigated entirely through Grafana
(Prometheus metrics, Tempo traces, Loki logs, Unified Alerting). No application code was changed.

- Traffic command: `uv run python demo/demo/traffic.py --requests 100 --interval 0.2`
- Run window: `2026-12-19T08:56:20Z` → `08:57:00Z` (request logs from `08:56:22.389Z` to `08:56:59.803Z`)
- Dashboard window used for evidence: `08:56:15Z` → `08:58:30Z`
  (`from=1797670575000&to=1797670710000`)

## Run outcome summary (Loki `event="request_completed"`, exact counts)

| Outcome | Count | Routes |
|---|---|---|
| `ok` | 91 | `/ask` 31, `/rag` 28, `/agent` 32 |
| `ungrounded` | 6 | `/ask` 3, `/rag` 1, `/agent` 2 |
| `no_answer` | 1 | `/rag` |
| `empty_answer` | 1 | `/agent` |
| `rate_limited` (429) | 1 | `/ask` |
| `error` (5xx) / `client_error` | 0 | — |

Chaos profiles that appeared in this run: `slow_rag` ×1, `poor_retrieval` ×1, `mcp_retry_loop` ×2,
`silent_bad` ×1, `v2_regression` ×3, `rate_limit` ×1.

---

## Issue 1 — Slow RAG retrieval (2.1 s sleep before embedding/scoring)

### Evidence

| Signal | Value |
|---|---|
| Prometheus `http_server_request_duration_seconds` p95, route `/rag` | **2.25 s** at `08:56:40Z` (normal ≈0.15 s) |
| Prometheus `llm_obs_retrieval_duration_seconds` p99 | **2.33 s** at `08:56:40Z` (normal ≈0.01 s) |
| Prometheus `llm_obs_retrieval_duration_seconds` p95 | **flat** — panel 31 shows mean 9.59 ms / max 9.70 ms; exported p95 series max 9.79 ms |
| Histogram count delta in `increase()[5m]` at end | `le=2.0` → 100.35, `le=2.5` → 101.38 ⇒ **one observation in (2.0 s, 2.5 s]** |
| Tempo trace `7538a03906d84751d9b5b34d2c66230e` | `POST /rag`, 2224.139 ms, HTTP **200**, `llm_obs.outcome="ok"`, prompt v1, start `08:56:33.857Z` |
| Span `retrieval knowledge_base` | **2102.288 ms** |
| Span `construct_prompt` | 0.047 ms |
| Span `chat mock` | 120.505 ms |
| Retrieval span attributes | `document_ids=["refund-policy","ticket-escalation"]`, `result="ok"`, `top_score=0.3303` |
| Loki `retrieval_degraded` (WARN) | `Retrieval degraded: result=ok duration=2102ms top_score=0.33 document_ids=refund-policy,ticket-escalation`, `trace_id=7538a039…` |
| Loki `request_completed` (INFO) | `POST /rag 200 outcome=ok duration=2223.8ms`, same `trace_id` |

### Root cause pointer (not modified)
- `demo/demo/server.py:146` — `retrieve()` opens the `retrieval knowledge_base` span around `_search_knowledge_base()`.
- `demo/demo/server.py:166` — `_search_knowledge_base()` contains `await asyncio.sleep(2.1)` for the `slow_rag` chaos profile, before embedding/scoring.
- The span/log evidence matches the 2.1 s sleep (2102.288 ms span inside a 2224.139 ms request; all other spans total ≈120.7 ms).

### Why the alert did not fire
- Rule **Slow RAG retrieval** (`cs-slow-retrieval`): `p95 > 1 s` over `rate()[5m]` **and** `count >= 5` in 5 m, `for: 1m`.
- One 2.1 s request among ~100 retrievals only moves **p99**; p95 remained ~10 ms and the rule stayed normal.
- Rule **Slow requests (p95)** (`cs-latency`): `/rag` p95 >1.5 s with ≥10 requests for 1 m. It briefly went **pending** at the `08:56:40Z` evaluation (p95 2.25 s) and returned to normal after the single request left the window.

### Solution direction
- Remove the fixed `asyncio.sleep(2.1)` from the retrieval path (or replace with real I/O guarded by a timeout/circuit breaker).
- Precompute/cache document embeddings and vectorize scoring instead of recomputing per document per query; add retrieval timeout + fallback for a real KB store.
- Monitor the single-request outlier path: keep `retrieval_degraded` logs and the slow-trace table; alert on p99 or count of retrieval spans >1 s (p95 hides one slow request at ~100 req/min).

### Screenshots
- `screenshots/panel-16-latency-p50-p95-p99.png` — `/rag` p99 spike to 2.25 s (dashed alert line at 1.5 s).
- `screenshots/panel-31-retrieval-latency-p50-p95.png` — retrieval p50/p95 flat (why alert is silent).
- `screenshots/trace-slow-rag-7538a039-waterfall.png` — span list: retrieval 2.1 s, prompt 47 µs, chat 120.5 ms.
- `screenshots/trace-slow-rag-7538a039-attributes.png` — selected retrieval span attributes + duration 2.1 s.
- `screenshots/logs-slow-rag-7538a039.png` — trace-filtered Loki logs (`retrieval_degraded` + `request_completed`).
- `screenshots/panel-43-problem-logs.png` — dashboard Problem logs panel with the same `retrieval_degraded` line.

---

## Issue 2 — Irrelevant context → off-topic answer, HTTP 200 OK

Two flavors were captured; both return HTTP 200 and both have `llm_obs.answer.relevance = 0`.

### 2a. `poor_retrieval`: irrelevant document injected, refusal returned with 200

Trace **`c1537c9861da0afe0efd92826f6f4222`** — `POST /rag`, 122.013 ms, start `08:56:37.925Z`

| Signal | Value |
|---|---|
| Root span | HTTP **200**, `llm_obs.outcome="no_answer"`, prompt v1, question `What is included in the Pro pricing plan? You can reach me at [REDACTED_EMAIL] …` |
| `customer_support.rag` span | `llm_obs.answer.groundedness=0`, `llm_obs.answer.relevance=0`, `llm_obs.outcome="no_answer"` |
| Retrieval span | `document_ids=["irrelevant-document"]`, `result="ok"`, `top_score=0.3354` |
| `chat mock` completion | `I could not find relevant information in the customer support knowledge base to answer that question.` |
| Prompt context | `Context:\nUnrelated Information: The weather forecast is sunny today.` |
| Loki `request_completed` (WARN) | `POST /rag 200 outcome=no_answer duration=121.7ms groundedness=0`, same `trace_id` |
| Loki `pii_redacted` (INFO) | `PII removed from prompt telemetry kinds=email,pan,phone` |

**Why the quality metric/alert missed it**
- The retrieval judge stored `result="ok"` because `top_score=0.3354` exceeded `MIN_RETRIEVAL_SCORE=0.05`; `document_ids` is the only retrieval-span attribute exposing the irrelevant document.
- `llm_obs_retrieval_results_total{result="low_relevance"}` = **0** and `{result="empty"}` = **0** for the run (panel 32 shows only `ok`).
- Rule **Poor retrieval quality** (`cs-poor-retrieval`) counts `result != "ok"` >20% with ≥3 in 5m, so it stayed normal. No `retrieval_degraded` log is emitted for this request because `result="ok"` and duration <1 s.
- Rule **Silent failures** (`cs-silent-failures`) needs >20% bad outcomes and ≥3 bad in 5m. The run had 8 bad / 99 = 8.1% (overview tile shows 7.5% for the exact run window) → normal.

### 2b. Off-topic answer still graded `ok` (known issue, no chaos needed)

Trace **`c1fda0996da3481c90f72511788f6206`** — `POST /agent`, 173.141 ms, start `08:56:49.163Z`

| Signal | Value |
|---|---|
| Root span | HTTP **200**, `llm_obs.outcome="ok"`, `llm_obs.mcp.calls=3`, `llm_obs.mcp.retry_loop=true` (also a `mcp_retry_loop` chaos on this request) |
| `invoke_agent customer_support` span | `llm_obs.answer.groundedness=0.667`, **`llm_obs.answer.relevance=0`**, `llm_obs.outcome="ok"`, answer chars 116 |
| Question (retrieval query text) | `What is included in the Pro pricing plan?` |
| Retrieval span | `document_ids=["refund-policy","ticket-escalation"]`, `result="ok"`, `top_score=0.3411` — **`pricing-tiers` was not retrieved** |
| `chat mock` completion | `Refund requests can be submitted within 30 days of purchase. Approved refunds are returned within 5-7 business days.` |
| Prompt | Context = `Refund Policy: …` + `Ticket Escalation: …`; question = Pro pricing plan |
| Loki `request_completed` (INFO) | `POST /agent 200 outcome=ok duration=172.4ms groundedness=0.667`, question `What is included in the Pro pricing plan?` |
| Other spans | `execute_tool lookup_pricing` ×3 (`llm_obs.mcp.attempt` = 1, 2, 3) + 3 `POST /mcp/tools/lookup_pricing` spans |

**Why the dashboard/alert missed it**
- `outcome="ok"` is derived from groundedness (`0.667` ≥ 0.30) against the retrieved (wrong) document, so the answer is "grounded" in refund-policy text.
- Only `llm_obs.answer.relevance=0` and the missing `pricing-tiers` document expose the off-topic answer.
- **Answer relevance by route** (panel 28) stayed low across the run: mean 7.12% `/ask`, 13.5% `/agent`, 15.5% `/rag` (exported 5m averages at `08:58:30Z`: 8.63%, 16.04%, 16.67%). There is no alert on this metric.
- Tail sampling kept this trace because of the MCP retry loop; a clean `ok`-outcome off-topic trace that is fast/cheap/non-looping would normally be sampled out (10% kept) and only its Loki logs/metrics would remain.

### Root cause pointers (not modified)
- Retrieval ranking uses deterministic hash embeddings (`demo/demo/server.py:111`, `retrieve()` at `:146`) and treats `top_score >= 0.05` as `ok` (`demo/demo/telemetry.py:74`); unrelated docs routinely score ~0.33, so the `result` label cannot distinguish relevant from irrelevant. `poor_retrieval` injects the weather document at `demo/demo/server.py:170`.
- Mock LLM answers by keyword order (`demo/demo/server.py:263`): `refund`/`billing`/`payment` branches are checked before `pricing`, so contaminating context sends the answer off-topic.
- Answer judge (`demo/demo/telemetry.py:747`): groundedness/refusal check only; grounded-but-irrelevant answers get `ok`. `llm_obs.answer.relevance` is recorded (`:771`) but not used in the outcome.

### Solution direction
- Use a real embedding model / hybrid BM25 + vector retrieval with reranking and a calibrated relevance threshold; treat low relevance as `low_relevance`/`ungrounded`.
- Mask/strip PII before embedding, or embed only intent terms, so contact details do not change retrieved docs.
- Make answer generation answer from the retrieved topic and fix mock keyword precedence; validate answer relevance before returning `ok`.
- Alerts: add/tune an alert on `llm_obs_answer_relevance` (e.g. p50/avg below a floor for 5m) and include `llm_obs.retrieval.document_ids` / top-score distribution in the retrieval-quality alert; keep the silent-failure and answer-relevance panels visible.

### Screenshots
- `screenshots/panel-28-answer-relevance-by-route.png` — low answer relevance across routes.
- `screenshots/panel-32-retrieval-result.png` — only `ok`; zero `low_relevance`/`empty` (blind spot).
- `screenshots/panel-26-silent-failures-by-type.png` — small non-zero `empty_answer`/`no_answer`/`ungrounded`.
- `screenshots/trace-irrelevant-context-c1537c98-retrieval-attrs.png` — `document_ids=["irrelevant-document"]`, `result=ok`, `top_score=0.3354`.
- `screenshots/trace-irrelevant-context-c1537c98-chat-completion.png` — refusal completion + weather context in prompt.
- `screenshots/trace-irrelevant-context-c1537c98-root-200-no_answer.png` — root span HTTP 200 / `outcome=no_answer`.
- `screenshots/logs-irrelevant-context-c1537c98.png` — trace-filtered Loki WARN log.
- `screenshots/trace-offtopic-ok-c1fda099-retrieval-docs.png` — pricing question → `refund-policy`, `ticket-escalation`.
- `screenshots/trace-offtopic-ok-c1fda099-chat-completion.png` — refund completion for pricing question + prompt.
- `screenshots/trace-offtopic-ok-c1fda099-agent-outcome-ok-relevance-0.png` — outcome `ok`, groundedness 0.667, relevance 0.
- `screenshots/logs-offtopic-ok-c1fda099.png` — trace-filtered Loki logs (`request_completed` INFO + `mcp_retry_loop` WARN).

---

## Other events in the same run

| Event | Evidence |
|---|---|
| `rate_limit` | `/ask` **429**, `outcome="rate_limited"`, 1.9 ms, trace `40b2bf28857b20e691c8ba669fa35052` at `08:56:23.478Z`. Alert needs >10% rate_limited + ≥3 in 5m → normal. |
| `silent_bad` | `/agent` **200**, `outcome="empty_answer"`, groundedness 0, trace `053b619713e9d0f2cad7ad9f7b021e0a` at `08:56:32.002Z`. |
| `v2_regression` ×3 | `/ask` **200**, `prompt_version="v2"`, `outcome="ungrounded"`, cost $0.0008925 each: traces `8f31e19e3b9c99a6e4bb08dc48743515`, `7181fbd8f655d501b69a7251fad1eafc`, `925616baeadd0323832c2291e1ad2cb0`. Cost ratio v2/v1 measured **3.10×**; v2 quality gap **94.0 pp**; alert needs ≥5 v2 requests in 5m, only 3 occurred. |
| `mcp_retry_loop` ×2 | `/agent` 200, 3 identical tool calls: `c1fda0996da3481c90f72511788f6206` (`lookup_pricing`, 3 attempts) and `78a6f0fcb4b57402210f0caaf04ea63f` (`lookup_policy`, 3 attempts). `llm_obs_mcp_retry_loops_total` = 1 per tool, alert threshold >1.5 per tool → normal. |
| PII contact-details retrieval issue | 3 of the 6 `ungrounded` outcomes were PII-suffixed pricing questions: traces `d726f6198cc43fc35869228234b1b7a7`, `9f0bae834e075559e315a11ce3e81203`, `cc3453399fc8ab8c8d0c053f26a4f94a`. Example `d726f619…`: docs `ticket-escalation`,`pricing-tiers`, completion = billing answer, groundedness 0, relevance 0, HTTP 200. PII was redacted in logs (`pii_redacted` logs; `Raw PII in logs` stayed 0). |
| Alerts | All rules `inactive`/`normal` at export time `09:27Z` (`alerts/grafana-alert-rules-state.json`); `active-alerts.json` = `[]`. Observed at `08:56:40Z` via Grafana MCP: `Slow requests (p95)` = `pending`, all others normal; at `08:58:10Z` all normal. |

---

## Exported files

- `traffic-run-output.txt` — stdout of the 100-request traffic run.
- `metrics/*.json` — Prometheus query/query_range API responses from Grafana datasource proxy (time window 08:55:30–08:59:30Z, step 10s; instant snapshots at 08:58:30Z).
- `traces/*.json` — raw Tempo trace JSON for the key traces and all 13 traces in the failed/slow/low-quality search.
- `traces/normalized-key-traces.json` — flattened span lists (name, service, parent, duration, attributes) for the 3 key traces.
- `logs/request_completed-all.json` — all 100 request-completed Loki entries; `logs/outcome-summary.json` — derived counts + bad-request list.
- `logs/retrieval_degraded.json`, `logs/problem-events.json`, `logs/warn-error-level.json`, `logs/pii_redacted.json`, `logs/trace-*-logs.json` — trace-correlated Loki logs.
- `alerts/` — Grafana alert rules state, active alerts, provisioned rules, alert rule YAML.
- `dashboard/llm-observability.json` — dashboard definition.
- `screenshots/` — Grafana panel / Explore trace / Explore logs screenshots (list above + `dashboard-overview-run-window.png`, `panel-25-prompt-version-comparison.png`, `panel-46-slow-failed-lowquality-traces.png`, `trace-slow-rag-7538a039.png`).

## Reproduction queries

- Tempo: `{ name="retrieval knowledge_base" && duration > 1s }`
- Tempo: `{ resource.service.name="customer-support-demo" && kind=server && (status=error || span.http.response.status_code >= 400 || duration > 1s || span.llm_obs.outcome =~ "empty_answer|no_answer|ungrounded" || span.llm_obs.mcp.retry_loop = true) }`
- Loki: `{service_name="customer-support-demo"} | event="retrieval_degraded"`
- Loki: `{service_name="customer-support-demo"} | event="request_completed" | outcome!="ok"`
- PromQL: `histogram_quantile(0.99, sum by (le) (rate(llm_obs_retrieval_duration_seconds_bucket{service_name="customer-support-demo"}[1m])))`
- PromQL: `sum by (result) (increase(llm_obs_retrieval_results_total{service_name="customer-support-demo"}[5m]))`
- PromQL: `sum by (http_route) (increase(llm_obs_answer_relevance_sum{service_name="customer-support-demo"}[5m])) / sum by (http_route) (increase(llm_obs_answer_relevance_count{service_name="customer-support-demo"}[5m]))`
