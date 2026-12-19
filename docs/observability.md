# Observability Guide

How the customer-support assistant is monitored, how to demo it, and how to investigate a fault.

## Start it

```bash
docker compose up --build -d
uv run python demo/demo/traffic.py --requests 300 --interval 0.2
```

Open **http://localhost:3000/d/llm-observability** (`admin` / `admin`). Grafana loads the dashboard and the alert rules from this repository, in the **LLM Observability** folder.

| What | Where |
| --- | --- |
| Instrumentation | [demo/demo/telemetry.py](../demo/demo/telemetry.py) |
| PII masking | [sdk/llm_obs/redaction.py](../sdk/llm_obs/redaction.py) and the collector |
| Collector: masking and tail sampling | [docker/otel-lgtm/otelcol-config.yaml](../docker/otel-lgtm/otelcol-config.yaml) |
| Dashboard | [dashboards/json/llm-observability.json](../dashboards/json/llm-observability.json) |
| Alert rules | [dashboards/provisioning/alerting/llm-observability.yaml](../dashboards/provisioning/alerting/llm-observability.yaml) |
| Grafana MCP server | [.mcp.json](../.mcp.json) |

## What one request looks like

```text
POST /agent                              customer-support-demo
└─ invoke_agent customer_support
   ├─ retrieval knowledge_base
   ├─ construct_prompt
   ├─ chat mock
   └─ execute_tool lookup_policy
      └─ POST /mcp/tools/lookup_policy   customer-support-mcp
```

The trace crosses the HTTP call to the MCP tools through the W3C `traceparent` header. The tools run in the same process, but their spans use their own service name because they stand in for a separate service.

Every log line carries the trace ID, so logs link to traces and traces link back to logs.

## Outcomes

HTTP status alone hides most LLM failures. Each request gets one outcome, based on what it did:

| Outcome | HTTP | Meaning |
| --- | --- | --- |
| `ok` | 200 | Usable answer, backed by the retrieved documents |
| `empty_answer` | 200 | The answer is blank |
| `no_answer` | 200 | The assistant says it could not find the answer |
| `ungrounded` | 200 | Fewer than 30% of the answer's phrases appear in the retrieved context |
| `rate_limited` | 429 | Rejected before the pipeline ran |
| `client_error` | 4xx | Invalid request |
| `error` | 5xx | Unhandled failure |

The telemetry code never reads the active chaos profile. Faults are found from their symptoms.

Groundedness compares phrases, not meaning. It is fast and free, but a correct answer in different words can score low. With a real LLM, review the 30% threshold or replace the check with an LLM judge on sampled traffic.

## Metrics

| Metric | Labels |
| --- | --- |
| `http_server_request_duration_seconds` | method, route, status code |
| `llm_obs_requests_total` | route, prompt version, outcome, status code |
| `gen_ai_server_time_to_first_token_seconds` | route, prompt version, model |
| `gen_ai_client_operation_duration_seconds` | operation, provider, model, error type |
| `gen_ai_client_token_usage` | route, prompt version, model, token type |
| `llm_obs_cost_usd_total`, `llm_obs_cost_inr_total` | route, prompt version, model |
| `llm_obs_retrieval_duration_seconds`, `llm_obs_retrieval_top_score` | route |
| `llm_obs_retrieval_results_total` | route, result |
| `llm_obs_answer_groundedness`, `llm_obs_answer_relevance` | route, prompt version |
| `llm_obs_mcp_tool_duration_seconds` | tool, outcome |
| `llm_obs_mcp_calls_per_request`, `llm_obs_mcp_retry_loops_total` | tool |
| `llm_obs_pii_redactions_total` | route, kind |

Every label has a fixed set of values. User, session, prompt and trace IDs are never labels. `prompt_version` comes from the client, so any value other than `v1` or `v2` is recorded as `other`.

**Cost is an estimate.** Mock and local models are free, so they are priced as `LLM_PRICING_MODEL` (`gpt-4o` by default). Rupees use the fixed `USD_INR_RATE`; set it to the current rate before you report a cost.

**Exemplars** are attached only to requests that tail sampling always keeps, so an exemplar never links to a missing trace. Healthy requests therefore have no exemplars.

## PII

Emails, phone numbers, PANs, Aadhaar numbers and card numbers are masked twice: in the application before export, and again in the collector for any service that does not use the SDK. User and session IDs are stored as salted hashes. The **Raw PII found in logs** alert fires if a value gets through.

To check it yourself in Explore, each of these must return nothing:

```logql
{service_name=~".+"} |~ `[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}`
```

```traceql
{ span.llm_obs.prompt =~ ".*[A-Z]{5}[0-9]{4}[A-Z].*" }
```

If you add a format, change both `redaction.py` and `otelcol-config.yaml`.

## Tail sampling

The collector waits 6 seconds for a trace to complete, then keeps all of these and 10% of the rest:

- errors, and any 4xx or 5xx response
- requests slower than 1 second
- requests that cost more than $0.0006 (a normal v1 request costs about $0.0003)
- outcomes `empty_answer`, `no_answer` and `ungrounded`
- MCP retry loops

In a test of 170 requests from `traffic.py`, 966 spans became 191 (80% fewer) and trace bytes fell by 78%. The **Telemetry pipeline** row shows the live figures. Savings shrink as the share of faulty requests grows.

Request metrics come from the application, so sampling does not affect them. The service graph is built from sampled traces: use it for structure, not for rates.

## Alerts

| Alert | Fires when | Severity |
| --- | --- | --- |
| Assistant is down | The outside health check fails | critical |
| High HTTP 5xx rate | More than 5% of requests | critical |
| HTTP 429 burst | More than 10% of requests | warning |
| Good-answer SLO is burning fast | The 5% error budget burns over 6x, on both 5m and 30m | critical |
| Slow requests (p95) | p95 above 1.5 s on a route | warning |
| Slow RAG retrieval | p95 retrieval above 1 s | warning |
| Silent failures | More than 20% of HTTP 200 answers are bad | critical |
| Empty answers (HTTP 200) | More than 10% of HTTP 200 answers are blank | critical |
| Poor retrieval quality | More than 20% of retrievals are empty or off topic | warning |
| Runaway MCP retry loop | Two or more looping requests in 5 minutes | critical |
| Prompt v2 cost regression | v2 costs over 2x v1 per request | warning |
| Prompt v2 quality regression | v2 fails at least 20 points more often than v1 | critical |
| Raw PII found in logs | Any unmasked value | critical |
| Collector is losing spans | Any span refused or not delivered | warning |

Ratio alerts also need a minimum number of events, so one bad request during quiet hours does not page anyone. Each alert links to its dashboard panel, the matching traces and the matching logs.

### Slack

The six known issues are sent to Slack. Each message mentions one person and holds the impact, two or three metrics, the root cause, the next step, and links to the panel, traces and logs.

| Person | Issues |
| --- | --- |
| DevOps (speed and capacity) | 1 Slow RAG retrieval, 3 MCP retry loop, 4 HTTP 429 rate limiting |
| SDE (answer quality) | 2 Irrelevant context, 5 Empty answers, 6 Prompt v2 regression |

Set `SLACK_WEBHOOK_URL`, `SLACK_DEVOPS_USER_ID` and `SLACK_SDE_USER_ID` in `.env`, then run `docker compose up -d`. The webhook is a secret, so never commit it. Without it, alerts stay in Grafana.

Routing is in [slack.yaml](../dashboards/provisioning/alerting/slack.yaml). A rule is sent when it has a `team` label (`devops` or `sde`) and an `issue` label. The other rules are shown in Grafana only. The root-cause text is written in advance for each rule; the numbers are live. An issue that is still firing is repeated after four hours, and there is no message when it clears.

## Grafana MCP

[.mcp.json](../.mcp.json) runs the official `grafana/mcp-grafana` image with write tools disabled. Claude Code picks it up when started in this folder; other clients can copy the same block. The Grafana stack must be running.

Example question for the assistant: *"Something is wrong with the customer-support app. Use Grafana to find the root cause, and show me a trace and a log line as evidence."*

## Investigating a fault

1. **Alert or overview row:** is it a hard failure, a silent failure, latency or cost?
2. **Request outcomes:** which outcome is growing, and on which route?
3. **Failed, slow and low-quality requests:** open a trace and find the span that is slow or wrong.
4. **Logs for this span:** read the matching log line.

| Injected fault | What you see | Evidence |
| --- | --- | --- |
| `slow_rag` | p95 latency and retrieval latency jump | `retrieval knowledge_base` takes 2.1 s of the trace |
| `poor_retrieval` | `low_relevance` and `no_answer` rise | `llm_obs.retrieval.document_ids` is `irrelevant-document` |
| `rate_limit` | 429s, no retrieval or LLM activity | The trace has only the server span |
| `mcp_retry_loop` | Tool calls per request go from 1 to 3, with no errors | Three identical `execute_tool` spans |
| `silent_bad` | All HTTP 200, `empty_answer` rises | `llm_obs.answer.characters` is 0 |
| `v2_regression` | v2 cost about 3x, groundedness near 0 | `prompt.version` is `v2`, outcome `ungrounded` |

### Inject a fault on demand

Each command sends three seconds of healthy traffic, switches the fault on, prints the exact time, and clears the fault at the end (also after Ctrl+C).

| # | Issue | Command |
| --- | --- | --- |
| 1 | Slow RAG retrieval | `uv run python demo/demo/fault.py slow_rag` |
| 2 | Irrelevant context | `uv run python demo/demo/fault.py poor_retrieval` |
| 3 | MCP retry loop | `uv run python demo/demo/fault.py mcp_retry_loop` |
| 4 | HTTP 429 rate limiting | `uv run python demo/demo/fault.py rate_limit` |
| 5 | Empty answers | `uv run python demo/demo/fault.py silent_bad` |
| 6 | Prompt v2 regression | `uv run python demo/demo/fault.py v2_regression` |
| | All six at once | `uv run python demo/demo/fault.py all` |
| | All six, one after another | `uv run python demo/demo/fault.py tour` |
| | Healthy traffic only | `uv run python demo/demo/fault.py healthy` |
| | Clear a fault left on | `uv run python demo/demo/fault.py off` |

The numbers 1 to 6 work as names, and `--seconds 60` changes the duration. Faults run for two minutes by default, long enough for the alerts to fire.

In a test of `all`, every fault reached Prometheus within 6 seconds, the alerts were pending within about 20 seconds, and they fired after about 80 seconds. Failed traces appear after the 6-second sampling wait.

The app holds one fault at a time, so `all` rotates through them every few seconds. Any other traffic you send meanwhile is affected too.

## Known issues in the demo app

The dashboard shows these with no fault injected. They are left as they are.

- **Off-topic answers.** "What is included in the Pro pricing plan?" is answered with the refund policy. The answer is grounded in a retrieved document, so its outcome is `ok`, but **Answer relevance by route** stays low.
- **Contact details change retrieval.** When a customer adds an email or phone number to a question, the search returns different documents, and some answers become `ungrounded`.
