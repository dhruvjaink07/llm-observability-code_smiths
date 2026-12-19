Track 4 — Observability for AI: Monitoring an LLM App (llm-observability-starter)
Repository: https://github.com/grafanamumbai/llm-observability-starter
Quickstart (100% Offline via LLM_MODE=mock):

git clone https://github.com/grafanamumbai/llm-observability-starter.git

cd llm-observability-starter

cp .env.example .env

docker compose up --build -d

uv run python demo/demo/traffic.py --requests 100 --interval 0.2



Local Endpoints:
Customer Support AI + MCP API Docs: http://localhost:8000/docs (/ask, /rag, /agent, /mcp/tools/*)
Grafana: http://localhost:3000 (admin / admin) — otel-lgtm stack (Prometheus, Tempo, Loki, Collector)
What You Must Build & Prove:
Instrument retrieval, prompt construction, LLM inference (gen_ai.* conventions), and outbound MCP HTTP tool calls across /rag and /agent with W3C traceparent so the full request renders as one connected Tempo trace.
Redact PII (emails, phone numbers, PAN IDs) before telemetry hits Tempo and Loki.
Export bounded-cardinality RED, TTFT/latency, token usage, estimated USD/INR cost, and prompt_version (v1 vs v2) metrics with Prometheus Exemplars (never user_id, session_id, prompt, or trace_id labels).
Configure quality-aware tail_sampling in docker/otel-lgtm/otelcol-config.yaml and alert on silent HTTP 200 failures, poor retrieval, MCP retry loops, and v2 prompt regressions.
Connect mcp-grafana (http://localhost:3000, admin / admin) for live fault investigation.


4. Judging Evaluation Overview (100 Marks)
Every track is evaluated out of 100 marks (5 track-specific criteria × 20 marks each) inside your selected track:


Instrumentation & Signal Collection (20) — Completeness, semantic conventions, and PII/telemetry hygiene.
Distributed Tracing / Correlation (20) — End-to-end trace waterfalls across service/tool boundaries + Loki log linking.
Metrics, Cardinality & Cost / Business SLIs (20) — Bounded labels, exemplars, business accuracy, or verified cost reductions.
Reliability, SLOs & Alerting (20) — Noise-free Grafana Unified Alerting catching hard failures and silent HTTP 200 bugs.
Grafana Dashboards & Live Demo (mcp-grafana) (20) — Clear visualization and real-time root-cause diagnosis during live chaos injection.

Good luck building — Happy Observing!

