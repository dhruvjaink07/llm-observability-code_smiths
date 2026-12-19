# LLM Observability Starter Kit

A lightweight, self-hosted observability starter kit for LLM applications. Monitor traces, model usage, latency, errors, and AI workflows locally using OpenTelemetry and Grafana.

The project helps developers understand what happens inside their AI applications, troubleshoot issues, and explore LLM observability without depending on external monitoring platforms.

## The Problem

Teams building AI applications often lack visibility into their systems:

- **Limited visibility:** It is difficult to understand what happens inside LLM calls, chains, and tool executions.
- **Debugging challenges:** Slow responses, failed requests, and unexpected model behavior are difficult to investigate.
- **Usage and cost tracking:** Developers need visibility into token usage and estimated model costs.
- **Lack of centralized monitoring:** Teams need a shared place to inspect traces, metrics, and logs.
- **Vendor dependency:** Teams may prefer to keep their observability data within their own infrastructure.

## Architecture

The starter kit uses OpenTelemetry and the lightweight `grafana/otel-lgtm` stack.

```mermaid
flowchart LR
    A["FastAPI Support AI<br/>/ask · /rag · /agent · MCP"] --> B["OpenTelemetry + llm_obs SDK"]
    B --> C["OTLP<br/>4317 / 4318"]
    C --> D["Grafana OTel LGTM"]
    D --> E["Grafana<br/>Dashboards and Exploration"]
    F["Developers"] --> E
```

The `grafana/otel-lgtm` container provides a local observability stack with Grafana, Tempo, Loki, Prometheus, and an OpenTelemetry Collector.

## Quick Start

### Prerequisites

- Docker Desktop
- Python 3.11+
- Git

### 1. Clone the repository

```bash
git clone https://github.com/grafanamumbai/llm-observability-starter.git
cd llm-observability-starter
```

### 2. Configure environment variables (optional)

`LLM_MODE=mock` is enabled by default so no OpenAI API key is required. Optionally copy `.env.example`:

```bash
cp .env.example .env
```

### 3. Start the stack

```bash
docker compose up --build -d
```

*(If local Docker hits a TLS proxy during build, run `DOCKER_BUILDKIT=0 docker compose build`.)*

This starts the lightweight `grafana/otel-lgtm` stack and the offline `demo-app` (`http://localhost:8000`).

### 4. Generate traffic & explore Grafana

```bash
uv run python demo/demo/traffic.py --requests 100 --interval 0.2
```

Open Grafana at **http://localhost:3000** (`admin` / `admin`) or Swagger API docs at **http://localhost:8000/docs**. The dashboard is at **http://localhost:3000/d/llm-observability**.

To inject a known fault (the traffic simulator adds them at random), run `uv run python demo/demo/fault.py all`, or name one, such as `slow_rag`.

For a detailed walkthrough, see [docs/demo-guide.md](docs/demo-guide.md). For the dashboard, alerts, sampling, PII masking and fault investigation, see [docs/observability.md](docs/observability.md).

## What is implemented

- **Customer-support AI app** (`demo/demo/server.py`): `/ask`, `/rag`, `/agent`, `/mcp/tools/*`, `/admin/chaos`; W3C `traceparent` propagation across the `customer-support-demo` → `customer-support-mcp` boundary; deterministic mock/Ollama/OpenAI modes.
- **OpenTelemetry instrumentation** (`sdk/llm_obs/` + `demo/demo/telemetry.py`): distributed traces, bounded-cardinality RED/TTFT/token/cost/retrieval/answer-quality/MCP metrics, trace-correlated structured logs, exemplars linking metric points to kept traces.
- **Quality judging**: per-request outcome (`ok`, `empty_answer`, `no_answer`, `ungrounded`, `rate_limited`, `client_error`, `error`), groundedness and answer relevance; silent HTTP 200 failures are classified instead of hidden.
- **PII protection**: two redaction layers (SDK before export + OpenTelemetry Collector), salted user/session pseudonyms, `llm_obs.pii.redacted` span counts and `pii_redacted` logs; raw-PII log check panel.
- **Tail sampling** (`docker/otel-lgtm/otelcol-config.yaml`): keeps errors/4xx/5xx, slow requests (>1 s), high-cost requests (>$0.0006), bad outcomes and MCP retry loops; 10% of the rest; telemetry pipeline savings/health panels.
- **Grafana dashboard** (`dashboards/json/llm-observability.json`, 60 panels): overview, RED metrics, LLM TTFT/tokens/cost by prompt version, answer quality/prompt drift, retrieval (RAG), MCP tools, Loki logs, Tempo traces, telemetry pipeline.
- **Unified Alerting** (`dashboards/provisioning/alerting/llm-observability.yaml`, 14 rules): includes `Empty answers (HTTP 200)` and both `Prompt v2` regression rules, with noise-guard minimum counts/durations; each rule links to its panel, traces and logs.
- **Slack routing** (`dashboards/provisioning/alerting/slack.yaml`): the six known issues route to DevOps (`slow_rag`, `mcp_retry_loop`, `rate_limit`) or SDE (`poor_retrieval`, `silent_bad`, `v2_regression`), with impact/metrics/root cause/next step/panel/trace/log links; webhook/IDs live in `.env`.
- **Fault injection** (`demo/demo/fault.py`): `slow_rag`, `poor_retrieval`, `mcp_retry_loop`, `rate_limit`, `silent_bad`, `v2_regression`; run one, `all` (rotating), `tour`, `healthy` or `off`.
- **Traffic generator** (`demo/demo/traffic.py`): synthetic customer-support requests with a 10% PII suffix rate and random chaos profiles.
- **Evidence bundles** (`exports/`): exported Prometheus metrics, Tempo traces, Loki logs, alert history/state, dashboard/alert config and Grafana screenshots for every issue below.
- **Tests**: SDK handler/pricing/redaction/tracer tests, demo server/telemetry/dashboard/fault tests (`uv run pytest`).

## Issues monitored — screenshots (2 per issue)

Each issue has exactly two evidence screenshots below; full exports and metadata are under `exports/` (see `EVIDENCE.md` in each run folder) and the PR #2 evidence bundle.

### Issue 1 — Slow RAG retrieval (2.1 s sleep before embedding/scoring)

`slow_rag`: `retrieval knowledge_base` span 2102 ms in a 2224 ms `/rag` request; p99 2.33 s while p95 stays ~10 ms. Evidence: [`exports/run-2026-12-19-0856/EVIDENCE.md`](exports/run-2026-12-19-0856/EVIDENCE.md).

![issue1 evidence 1](exports/run-2026-12-19-0856/screenshots/panel-16-latency-p50-p95-p99.png)

![issue1 evidence 2](exports/run-2026-12-19-0856/screenshots/trace-slow-rag-7538a039-waterfall.png)

### Issue 2 — Irrelevant context / off-topic answer with HTTP 200

`poor_retrieval`: retrieval returns `irrelevant-document`; LLM refusal is HTTP 200 `no_answer`. Known issue: Pricing question answered from `refund-policy`, graded `ok` with `answer.relevance=0`. Evidence: [`exports/run-2026-12-19-0856/EVIDENCE.md`](exports/run-2026-12-19-0856/EVIDENCE.md).

![issue2 evidence 1](exports/run-2026-12-19-0856/screenshots/trace-irrelevant-context-c1537c98-retrieval-attrs.png)

![issue2 evidence 2](exports/run-2026-12-19-0856/screenshots/logs-irrelevant-context-c1537c98.png)

### Issue 3 — Runaway MCP retry loop

`mcp_retry_loop`: `/agent` calls the same tool 3× with identical arguments (attempts 1/2/3); HTTP stays 200, `tool calls per request` hits 3.0. Evidence: [`exports/run-2026-12-19-0957/EVIDENCE.md`](exports/run-2026-12-19-0957/EVIDENCE.md).

![issue3 evidence 1](exports/run-2026-12-19-0957/screenshots/2026-12-19T09-57Z_03-mcp-tools-row.png)

![issue3 evidence 2](exports/run-2026-12-19-0957/screenshots/2026-12-19T09-57Z_06-traces-failed-table.png)

### Issue 4 — HTTP 429 rate limiting

`rate_limit`: requests rejected before pipeline with HTTP 429 `rate_limited`; no retrieval/LLM/MCP spans, ~1 ms response. Evidence: [`exports/run-2026-12-19-0957/EVIDENCE.md`](exports/run-2026-12-19-0957/EVIDENCE.md).

![issue4 evidence 1](exports/run-2026-12-19-0957/screenshots/2026-12-19T09-57Z_02-red-metrics-row.png)

![issue4 evidence 2](exports/run-2026-12-19-0957/screenshots/2026-12-19T09-57Z_05-logs-problem-logs.png)

### Issue 5 — Generic / dummy / empty answers (HTTP 200)

`silent_bad`: LLM call completes and bills, but response is blank — HTTP 200 with `outcome=empty_answer`, `llm_obs.answer.characters=0`, groundedness 0, relevance 0. `Empty answers (HTTP 200)` alert fired. Generic canned `v2` answers are also graded `ungrounded` with relevance 0. Evidence: [`exports/run-2026-12-19-1001/EVIDENCE.md`](exports/run-2026-12-19-1001/EVIDENCE.md).

![issue5 evidence 1](exports/run-2026-12-19-1001/screenshots/panel-26-silent-failures-by-type.png)

![issue5 evidence 2](exports/run-2026-12-19-1001/screenshots/trace-empty-answer-f1835ebd-span-attrs.png)

### Issue 6 — Prompt v2 regression (worse TTFT, tokens, answers)

`v2_regression`: v2 is ~2.7× slower TTFT (p95 395 ms vs 148 ms), ~3× tokens (195 vs 64 per trace; 182 vs 52 per request), ~3.9× cost per 1k requests, groundedness 0%, 100% bad answers; generic canned reply. Both `Prompt v2 cost regression` and `Prompt v2 quality regression` fired at 10:03:40Z. Evidence: [`exports/run-2026-12-19-1001/EVIDENCE.md`](exports/run-2026-12-19-1001/EVIDENCE.md).

![issue6 evidence 1](exports/run-2026-12-19-1001/screenshots/panel-25-prompt-version-comparison.png)

![issue6 evidence 2](exports/run-2026-12-19-1001/screenshots/trace-v2-regression-2e8e5b09-chat-span-attrs.png)

### PII redaction while processing user requests

7 PII requests redacted (email + phone + PAN each; `pii.redacted=3`); trace query/prompt/logs carry `[REDACTED_EMAIL]`/`[REDACTED_PHONE]`/`[REDACTED_PAN]`; raw-PII log check = 0; `Raw PII found in logs` alert never fired. Known issue: PII in question still changes retrieval (`ungrounded`). Evidence: [`exports/run-2026-12-19-1001/EVIDENCE.md`](exports/run-2026-12-19-1001/EVIDENCE.md).

![pii evidence 1](exports/run-2026-12-19-1001/screenshots/panel-42-pii-masked-in-prompts.png)

![pii evidence 2](exports/run-2026-12-19-1001/screenshots/trace-pii-redacted-8d0e8a6b-retrieval-attrs.png)

## Instrumentation

The SDK provides a callback handler for instrumenting LangChain applications.

Example:

```python
from llm_obs import configure, LlmObsCallbackHandler

tracer = configure(
    service_name="my-app",
    otlp_endpoint="http://localhost:4317",
)

handler = LlmObsCallbackHandler(
    tracer=tracer,
    route="/chat",
)

answer = chain.invoke(
    {"question": "What is LLM observability?"},
    config={"callbacks": [handler]},
)
```

The handler captures telemetry from supported LLM, chain, and tool execution events.

See [docs/instrumentation.md](docs/instrumentation.md) for setup instructions and examples.

## Grafana MCP Setup

This project supports integration with the Grafana MCP server (`mcp-grafana`) so AI assistants and MCP-compatible clients can interact with Grafana.

Teams are expected to configure `mcp-grafana` to connect to their local Grafana instance:

```text
http://localhost:3000
```

Make sure the Grafana stack is running before configuring the MCP server. [.mcp.json](.mcp.json) already configures it for Claude Code, using Docker and read-only tools; other clients can copy the same block. For other setups, follow the official [Grafana MCP documentation](https://github.com/grafana/mcp-grafana) for installation, authentication, and client configuration.

## Configuration

Environment variables and local configuration are documented in `.env.example`.

The OpenTelemetry endpoints exposed by the local stack are:

| Component        | Endpoint                |
| ---------------- | ----------------------- |
| Grafana          | `http://localhost:3000` |
| OTLP gRPC        | `localhost:4317`        |
| OTLP HTTP        | `http://localhost:4318` |
| Demo application | `http://localhost:8000` |

## Project Structure

```text
llm-observability-starter/
│
├── sdk/
│   ├── llm_obs/
│   │   ├── handler.py
│   │   ├── pricing.py
│   │   ├── redaction.py
│   │   ├── tracer.py
│   │   └── attributes.py
│   └── tests/
│
├── demo/
│   └── demo/
│       ├── server.py
│       ├── fault.py
│       ├── mcp_tools.py
│       ├── telemetry.py
│       └── traffic.py
│
├── dashboards/
│   ├── json/
│   └── provisioning/
│       ├── alerting/
│       ├── dashboards/
│       └── datasources/
│
├── docs/
│   ├── demo-guide.md
│   ├── instrumentation.md
│   └── observability.md
│
├── exports/
│   ├── run-2026-12-19-0856/   # slow RAG + irrelevant context evidence
│   ├── run-2026-12-19-0957/   # MCP retry loop + HTTP 429 evidence
│   └── run-2026-12-19-1001/   # empty answers + v2 regression + PII evidence
├── docker-compose.yml
├── .env.example
├── PROBLEM_STATEMENT.md
└── README.md
```

## Running Tests

Install the project dependencies:

```bash
uv sync
```

Run the test suite:

```bash
uv run pytest
```

## Problem Statement

For the project's goals, expected functionality, and contribution context, see [PROBLEM_STATEMENT.md](PROBLEM_STATEMENT.md).

## Ground Rules for Participants

- **Work locally or in your own private copy/fork.** Do **not** push finished dashboards, instrumentation solutions, or pull requests back to this starter repository.
- Review [PROBLEM_STATEMENT.md](PROBLEM_STATEMENT.md) for mandatory Track 4 deliverables and judging criteria.

## License

See the repository for license information.
