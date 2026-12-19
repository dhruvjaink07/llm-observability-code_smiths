# Evidence — empty/generic answers, prompt v2 regression, and PII redaction (`2026-12-19T10:01Z`)

Run on the updated `main` (`6774f5e`: Slack routing, dashboard updates, `fault.py`, trace-id matching).

- Stack: `docker compose up --build -d`
- Traffic: `uv run python demo/demo/traffic.py --requests 100 --interval 0.2`
- Faults: `uv run python demo/demo/fault.py all` (3 s baseline, all six faults rotating, default 120 s)
- Request logs: `10:01:38Z` – `10:04:28Z`
  - Traffic window `10:01:30Z`–`10:02:20Z`: **100 requests**
  - Fault window `10:02:24Z`–`10:04:35Z`: **683 requests**
- Evidence panel window: `10:00:30Z`–`10:05:00Z` (`from=1797674430000&to=1797674700000`)
- PII panel window: `10:01:30Z`–`10:02:20Z` (`from=1797674490000&to=1797674540000`)

## Run summary (Loki `event="request_completed"`)

| Window | Requests | Outcome counts | Prompt versions |
|---|---:|---|---|
| Traffic | 100 | ok 93, ungrounded 2, rate_limited 2, empty_answer 2, no_answer 1 | v1 100 |
| Fault (`fault.py all`) | 683 | ok 161, no_answer 207, rate_limited 105, empty_answer 105, ungrounded 105 | v1 578, v2 105 |
| **Total** | **783** | **ok 254, no_answer 208, ungrounded 107, rate_limited 107, empty_answer 107** | **v1 678, v2 105** |

No HTTP 5xx. Every v2 request (105/105) was `ungrounded`; every `empty_answer` was HTTP 200.
PII redaction events: **7** requests, each with email + phone + PAN (21 values redacted).

---

## 1. Generic / dummy / empty answers not relevant (Issue 5: Empty answers)

**How to find it:** Overview **Silent failures** stat (panel 4) and **Request outcomes** (panel 11); **Answer quality** → **Silent failures by type** (panel 26, `empty_answer`); **Logs** → **Problem logs** (panel 43, `POST ... 200 outcome=empty_answer`); **Traces** → **Failed, slow and low-quality requests** (panel 46); open the trace and inspect the parent span (`llm_obs.answer.characters=0`, `llm_obs.outcome=empty_answer`, groundedness 0, relevance 0).

### Evidence

| Signal | Value |
|---|---|
| Trace | `f1835ebdd4777ff148d7317b53e2424d` — `POST /ask` at `10:02:31.449Z`, 122.66 ms, HTTP **200**, `prompt.version="v1"` |
| `customer_support.ask` span | 121.46 ms; `llm_obs.answer.characters=0`, `llm_obs.answer.groundedness=0`, `llm_obs.answer.relevance=0`, `llm_obs.outcome=empty_answer` |
| Retrieval span | `document_ids=["refund-policy","ticket-escalation"]`, `result=ok`, `top_score=0.3411`; retrieval is healthy |
| `chat mock` span | 120.93 ms, `ttft_ms=120`, input 46 / output 18 tokens, cost `$0.000295` — the LLM call completed and was billed; the endpoint then returned an empty answer (`silent_bad` sets `answer=""` after `infer`) |
| Loki trace log | WARN `POST /ask 200 outcome=empty_answer duration=122.4ms groundedness=0 prompt=v1 status=200 tokens=64` (`trace_id=f1835ebd…`) |
| Related traces | `/rag` `ecfe28d85f3794d1b5a1a97ff689dcbd` (122.2 ms) and `/agent` `a9bf6115069b93976f52adbbd4710051` (138.9 ms) also returned HTTP 200 `empty_answer` in the same round |
| Metrics at `10:05:00Z` (`increase[5m]`) | `empty_answer` share vs `ok|empty_answer` = **0.296** (>0.10 alert threshold); empty answers in last 2 m ≈ 78; silent-failure share 0.624 |
| Alert | `Empty answers (HTTP 200)` (`cs-empty-answers`, team `sde`, Issue 5): **Pending 10:02:50Z** (A=0.110390, C=17.49 blank/2m) → **Alerting 10:03:50Z** (A=0.251852, C=70.58, E=0) → normal `10:09:30Z` (annotations history in `alerts/alert-transitions-summary.json`) |

### Generic / non-relevant answers (related)

- Canned generic answer used by `v2_regression`: `"Your request has been processed. Please contact support."` (56 characters — matches `llm_obs.answer.characters=56` on trace `2e8e5b0977817a5bf4514ca53faff0f2`).
- Trace `chat mock` attribute `llm_obs.completion` is recorded when `infer()` finishes, before `v2_regression`/`silent_bad` override the final response; the judged attributes (`outcome`, `answer.characters`, `groundedness`, `relevance`) are on the parent span and reflect the final response.
- Pre-existing off-topic answer issue (no fault): `"What is included in the Pro pricing plan?"` retrieved `refund-policy`/`ticket-escalation` and returned an `ok` answer grounded in the refund doc with `answer.relevance=0` (folder `../run-2026-12-19-0856/`).

### Screenshots (folder `screenshots/`)

- `panel-04-silent-failures-stat.png` — Silent failures 60.7% during the fault window
- `panel-11-request-outcomes.png` — `empty_answer` / `no_answer` / `ungrounded` / `rate_limited` outcomes
- `panel-26-silent-failures-by-type.png` — `empty_answer`, `no_answer`, `ungrounded` rates
- `panel-43-problem-logs-empty-answers.png` — three WARN `200 outcome=empty_answer` request logs (v1, groundedness 0)
- `panel-46-failed-lowquality-traces.png` — trace table including `f1835ebd…` 122 ms, `2e8e5b09…` 362 ms, `2e8e…` etc.
- `trace-empty-answer-f1835ebd-waterfall.png` — trace waterfall (`chat mock` 120.93 ms)
- `trace-empty-answer-f1835ebd-span-attrs.png` — parent span attributes: `answer.characters=0`, `outcome=empty_answer`, `groundedness=0`, `relevance=0`
- `logs-empty-answer-f1835ebd.png` — trace-filtered Loki log

---

## 2. Prompt v2 regression (Issue 6: slower, more tokens, worse/generic answers)

**How to find it:** **Answer quality and prompt drift** → **Prompt version comparison** (panel 25), **Time to first token p95 by prompt version** (panel 18), **Tokens per request by prompt version** (panel 21), **Groundedness by prompt version** (panel 27), **v2 cost per request, relative to v1** (panel 29). Open a v2 trace: `prompt.version=v2`, `llm_obs.ttft_ms=360`, tokens ×3, outcome `ungrounded`.

### Evidence

| Metric | v1 | v2 | Change |
|---|---:|---:|---:|
| Requests (Loki exact; panel 25 extrapolated) | 678 (681) | 105 (106) | — |
| `gen_ai_server_time_to_first_token` p95 (panel 18 / exported) | **148 ms** (0.1475 s) | **395 ms** (0.395 s) | **2.7× slower** |
| Trace chat `llm_obs.ttft_ms` | 120 ms (`f1835ebd…`) | **360 ms** (`2e8e5b09…`) | **3×** |
| Tokens / request (panel 21 mean; panel 25 uses ~52 vs 182) | 54 (max 61) | **181** (max 184) | **3.35×** |
| Trace tokens (input/output/total) | 46 / 18 / **64** | 141 / 54 / **195** | 3.07× / 3× / **3.05×** |
| Cost per 1,000 requests (panel 25) | $0.217 | **$0.850** | **3.9×** |
| Trace cost (`llm_obs.cost_usd`) | $0.000295 | **$0.0008925** | 3.03× |
| v2/v1 cost per request (panel 29 / exported) | — | **3.9×** (3.91 at 10:05Z) | alert threshold 2× |
| Groundedness (panel 27 mean / panel 25) | 38.2% / 31% | **0%** | — |
| Silent-failure share (panel 25) | 46.8% (all faults) | **100.0%** | — |
| Bad-rate gap (v2 − v1) | — | **+53 pp** at 10:05Z (+59 pp at alert) | alert threshold 20 pp |

### Trace `2e8e5b0977817a5bf4514ca53faff0f2` (`POST /ask`, 10:02:31.599Z, 362.16 ms, HTTP 200)

- `prompt.version="v2"`, `llm_obs.outcome="ungrounded"`, `llm_obs.answer.characters=56` (the canned generic answer), `groundedness=0`, `relevance=0`.
- `chat mock`: **360.84 ms**, `llm_obs.ttft_ms=360`, `gen_ai.usage.input_tokens=141`, `output_tokens=54`, `llm_obs.cost_usd=0.0008925`.
- Prompt contains the v2 template: *"Be detailed and repeat relevant information where possible. Provide a lengthy explanation."*
- `llm_obs.completion` (pre-override model output): `"Refund requests can be submitted within 30 days of purchase. Approved refunds are returned within 5-7 business days."` for question *"Why was I charged twice this month?"*; final response is the 56-char generic line above.
- Loki: WARN `POST /ask 200 outcome=ungrounded duration=361.8ms prompt=v2 cost_usd=0.0008925 groundedness=0 tokens=195 question=Why was I charged twice this month?`.

### Alerts fired (Grafana annotations history)

- `Prompt v2 quality regression` (`cs-v2-quality`, critical, team `sde`): Pending `10:02:40Z` → **Alerting `10:03:40Z`** (A=0.590047 ≈ +59 pp) → Normal `10:09:30Z`.
- `Prompt v2 cost regression` (`cs-v2-cost`, warning, team `sde`): Pending `10:02:40Z` → **Alerting `10:03:40Z`** (A=3.799292 → >2×) → Normal `10:09:30Z`.

### Screenshots (folder `screenshots/`)

- `panel-25-prompt-version-comparison.png` — v1 vs v2 table: requests 681/106, silent failures 46.8%/100%, groundedness 31%/0%, tokens/req 52/182, $0.217/$0.850 per 1k, TTFT p95 147.5/395 ms
- `panel-18-ttft-p95-by-prompt-version.png` — TTFT p95: v1 148 ms vs v2 395 ms
- `panel-21-tokens-per-request-by-prompt-version.png` — tokens/request: v1 mean 54 (max 61) vs v2 mean 181 (max 184)
- `panel-27-groundedness-by-prompt-version.png` — groundedness: v1 mean 38.2% vs v2 0%
- `panel-29-v2-cost-per-request-relative-to-v1.png` — cost ratio 3.9×
- `trace-v2-regression-2e8e5b09-waterfall.png` — 362 ms request, `chat mock` 360.84 ms, prompt construction 16.5 µs
- `trace-v2-regression-2e8e5b09-chat-span-attrs.png` — `prompt.version=v2`, `ttft_ms=360`, input 141 / output 54 tokens, cost $0.0008925, v2 prompt template, completion
- `trace-v2-regression-2e8e5b09-span-attrs.png` — `outcome=ungrounded`, `answer.characters=56`, `groundedness=0`, `relevance=0`, `prompt.version=v2`
- `logs-v2-regression-2e8e5b09.png` — trace-filtered Loki WARN log (`prompt=v2 tokens=195`)

Exported baseline trace: `traces/v1-baseline-ddd555fe.json` (v1, `ok`); exported trace variants for `/rag` and `/agent` in `traces/v2-regression-*.json`.

---

## 3. PII redaction while processing user requests

**How to find it:** **Logs (Loki) → PII masked in prompts** (panel 42) and **Raw PII in logs** (panel 56); Loki `event="pii_redacted"` logs; Tempo trace attributes `llm_obs.pii.redacted`, `gen_ai.retrieval.query.text`, `llm_obs.prompt`; raw-PII LogQL/TraceQL checks.

### Evidence

| Signal | Value |
|---|---|
| PII requests in traffic window | **7** requests: 4 `/agent`, 3 `/rag` (10% PII rate in `traffic.py`) |
| Redaction events (Loki) | 7 × `PII removed from prompt telemetry` with `kinds=email,pan,phone`; trace IDs `476855fa…`, `8d0e8a6b…`, `1550f34a…`, `4ad1bcff…`, `43e1bf40…`, `5a2958c5…`, `4b9eed23…` |
| Prometheus `llm_obs_pii_redactions_total` at 10:02:20Z (`increase[5m]`) | email 7.51, phone 7.51, pan 7.51; aadhaar 0, card 0 (extrapolated ≈7 each; exact 7 events × 1 value/kind) |
| Panel 42 (50 s PII window) | email / pan / phone each 18.4 total (rate-window extrapolation), aadhaar/card 0 |
| Raw PII in logs (panel 56) | **0** over 10:00:30–10:05:00Z |
| Raw PII checks | LogQL email regex → **0 entries**; combined email/PAN/phone regex → **0 entries**; TraceQL `span.llm_obs.prompt =~ ".*[A-Z]{5}[0-9]{4}[A-Z].*"` → **0 traces**; raw trace JSON for `8d0e8a6b…` contains no `example.com`, PAN-like token or `98765` |
| Alert `Raw PII found in logs` (`cs-pii-leak`) | never fired (inactive/normal; no annotations) |

### Trace `8d0e8a6bdd6ac3a6308923f9d8f810c5` (`POST /rag`, 10:01:41.663Z, 123.41 ms, HTTP 200)

- Input had email + phone + PAN; parent `customer_support.rag` span: **`llm_obs.pii.redacted=3`**, `outcome="ungrounded"`, `groundedness=0`, `relevance=0`, answer chars 106.
- Retrieval span `gen_ai.retrieval.query.text`:
  `What is included in the Pro pricing plan? You can reach me at [REDACTED_EMAIL] or [REDACTED_PHONE], my PAN is [REDACTED_PAN].`
- `chat mock` `llm_obs.prompt` also carries `[REDACTED_EMAIL]`, `[REDACTED_PHONE]`, `[REDACTED_PAN]`; completion: `Billing queries receive an initial response within 24 business hours. Duplicate charges are high priority.`
- Loki for the trace: INFO `PII removed from prompt telemetry event=pii_redacted kinds=email,pan,phone route=/rag`; WARN `POST /rag 200 outcome=ungrounded … question=…[REDACTED_EMAIL]…[REDACTED_PHONE]…[REDACTED_PAN] … status=200`.
- **Issue observed even after redaction:** PII in the question changes retrieval — docs returned `ticket-escalation` + `pricing-tiers` (not the pricing answer path), so the request is `ungrounded`. This is the known "contact details change retrieval" issue (second PII trace `1550f34a2b7ecc0d549f4e7c987b1809` has the same pattern). Raw PII itself is not leaked: masked in application SDK before export and again by the collector; user/session IDs are salted hashes (`enduser.pseudo.id`, `gen_ai.conversation.id`).
- `rate_limit` short-circuit note: 429 requests return before `telemetry.pipeline()`; their logs omit `question` (no PII logged).

### Screenshots (folder `screenshots/`)

- `panel-42-pii-masked-in-prompts.png` — PII masked by kind (email/pan/phone) in the traffic window
- `panel-56-raw-pii-in-logs-zero.png` — Raw PII in logs = 0
- `trace-pii-redacted-8d0e8a6b-retrieval-attrs.png` — retrieval query text with `[REDACTED_EMAIL]`, `[REDACTED_PHONE]`, `[REDACTED_PAN]`
- `trace-pii-redacted-8d0e8a6b-chat-prompt-attrs.png` — prompt redacted + completion
- `trace-pii-redacted-8d0e8a6b-span-attrs.png` — `llm_obs.pii.redacted=3`, outcome ungrounded, groundedness 0, relevance 0
- `logs-pii-redacted-8d0e8a6b.png` — trace-filtered Loki `pii_redacted` + redacted `request_completed`
- `logs-pii-redacted-events-7.png` — all 7 `pii_redacted` events (`kinds=email,pan,phone`)
- `logs-raw-pii-check-no-logs.png` — raw PII LogQL check returns no logs

---

## Exported files

- `metrics/*.json` — Prometheus query/query_range responses from Grafana datasource proxy (evidence window 10:00:30–10:05:30Z, step 10 s; instant snapshots at 10:05:00Z and 10:02:20Z)
- `traces/*.json` — key Tempo traces (empty answer ask/agent, v2 ask/agent/rag, PII traces, v1 baseline), failed/slow/low-quality search index, v1 ok search
- `logs/request_completed-all.json` (783), `logs/request_completed-traffic-window.json` (100), `logs/request_completed-fault-window.json` (683), `logs/outcome-summary.json`, `logs/pii_redacted.json`, `logs/empty-answers.json`, `logs/v2-regression-requests.json`, `logs/warn-error-level.json`, `logs/raw-pii-check-*.json` (empty results)
- `alerts/alert-annotations-history.json`, `alerts/alert-transitions-summary.json` (Grafana Unified Alerting state transitions: pending → alerting → normal, with evaluated values), `alerts/grafana-alert-rules-state.json`, `alerts/active-alerts.json`, `alerts/provisioned-alert-rules.json`, `alerts/llm-observability-alert-rules.yaml`, `alerts/slack.yaml`
- `dashboard/llm-observability.json` — updated dashboard definition
- `explore-urls.txt` — Grafana Explore URLs for the trace/log screenshots
- `screenshots/` — listed above

No code was modified in this run; only Grafana evidence was exported.
