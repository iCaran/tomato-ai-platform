# Tomato AI platform

"Tomato" has 40 product teams calling LLM providers directly. Build its internal AI platform. It needs an OpenAI-compatible gateway with routing, fallbacks, caching, guardrails, budgets, a prompt registry, evals and tracing, plus a refund agent running on it.

## Parts

- Gateway (hot path).
- Control plane API and dashboard UI.
- Async trace pipeline (gateway → queue → trace store, never blocks a request).
- Eval runner (background jobs).
- Reference refund agent.

## Contract (keep exactly)

- `POST /v1/chat/completions`, OpenAI-compatible, `stream: true` and `tools` supported, key in `Authorization: Bearer`.
- Header `X-Tomato-Chaos: fail-provider=<name>` makes the gateway treat that provider as failing for that request. The request must still succeed.
- When an env flag is on: `POST /api/eval/team`, with optional `{"rpm", "budget_inr", "blocked_topics"}`, creates a team with one key and returns `{"api_key"}`. `GET /api/eval/providers` returns `{"providers": ["<name>", ...]}`: the names the chaos header accepts.
- A model name the gateway does not know (graders send `"auto"`) routes by the team's policy.

## Mandatory (counted only if working live)

- **M1** Chat completions with SSE streaming and tool calls across 2+ providers behind one API. Per-team API keys.
- **M2** Per-route policy (cheapest, fastest, best quality). Automatic fallback on 429, 5xx and timeouts with retries, backoff and a circuit breaker.
- **M3** Per-team token and INR budgets, per-key requests per minute, clear 429s. Usage matches provider token counts.
- **M4** Embedding-based semantic cache, configurable similarity threshold and TTL, isolated per team, hit-rate metric.
- **M5** PII redaction (phone, email, Aadhaar, PAN) before the provider and in logs. Blocked-topics policy. JSON-schema output validation with one automatic repair retry.
- **M6** Versioned prompts with variables, eval datasets, runs comparing v1 vs v2 across 2 models on accuracy, latency and cost. Promote a version without a deploy.
- **M7** A trace per request (route, provider, tokens, INR, latency, cache hit, fallback). Dashboard with p50 and p95 latency, error rate, spend by team.
- **M8** Refund agent with tools on a mock orders database, running through the gateway, traces visible.

## Extras

- **G1** Admin UI.
- **G2** Load test with 50 concurrent streams, gateway overhead p95 under 50 ms excluding provider time, numbers in README.
- **Bonus** Hindi PII detection, MCP server.

## Points

| Area | Points |
| --- | ---: |
| Gateway | 15 |
| Routing | 15 |
| Budgets | 10 |
| Cache | 8 |
| Guardrails | 12 |
| Prompts and evals | 12 |
| Observability | 10 |
| Agent | 8 |
| Engineering (deploy, load test, docs, tests) | 10 |
| Bonus | Up to 30 |

Total capped at 100.

## Questions graders will ask

- Where does the hot path end?
- How does the circuit breaker open and close?
- How do you stop the cache serving a wrong answer?
- What breaks first at 10x traffic?
