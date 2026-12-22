# Tomato delivery plan

Work in order. Keep the code small enough to explain in a live walkthrough. For each task, add and run tests, update the [build log](docs/BUILD_LOG.md), check Git status, commit and push to `main`. Mark a milestone complete only after its live checks pass against the deployed URL.

## Mandatory

### 1. M1 · Deploy the gateway first

- [x] Verify model IDs, pricing, streaming and tool behavior in official Gemini and Groq docs. Record sources and provider differences in one config file.
- [x] Set up the shared Docker image, web process, Postgres, Redis and `.env.example`. Add team keys, Bearer authentication and both flag-gated eval endpoints from the [contract](docs/SPEC.md).
- [x] Implement one httpx adapter for normal replies, SSE and tools. Deploy the web process.
- [x] **Live** — Create teams, reject an invalid key, list providers and complete a chat, stream and tool round trip on each provider. Check both eval routes with the flag off and on.

### 2. M2 · Route and recover

- [x] Rank providers per route by cost, speed or quality. Apply team policy to unknown models. Add bounded retries with backoff, fallback and a circuit breaker. Retry streams only before sending output.
- [x] Test 429, 5xx, timeout, breaker opening, cooldown and recovery. Scope chaos injection to one request.
- [x] **Live** — Exercise all three policies with `"auto"`. Force each provider to fail in turn using `X-Tomato-Chaos`. Verify a successful reply from the other provider and a healthy next request.

### 3. M3 · Enforce limits and account for usage

- [x] Enforce per-key RPM in Redis and per-team token and INR limits under concurrent requests. Reconcile charges with provider usage for streamed and ordinary replies.
- [x] **Live** — Exceed each limit separately, verify clear 429s and team isolation, and compare recorded counts and charges with provider usage.

### 4. M4 · Cache safe requests

- [x] Use embeddings and pgvector. Filter by team and compatible request settings before similarity search. Add configurable threshold, TTL and hit rate. Bypass tools and requests with changing state.
- [x] **Live** — Verify a paraphrase hits. Check misses for a changed fact, expired entry and another team. Confirm the hit rate matches the requests.

### 5. M5 · Apply guardrails

- [x] Redact phone, email, Aadhaar and PAN before logging or sending text to any provider, including embeddings. Enforce blocked topics before cache lookup. Validate JSON against the requested schema and retry repair once.
- [x] **Live** — Check synthetic PII by echo and logs. Exercise topic changes, valid output, successful repair and failure after one repair.
- [x] **After M4** — Verify a blocked topic cannot get a cached answer.

### 6. M6 · Compare and promote prompts

- [x] Add the control plane API for versioned prompts, variables, datasets and promotion. Run evals in the worker through the gateway, bypassing the cache for fair comparisons.
- [x] **Live** — Compare v1 and v2 on two models using the same dataset. Inspect accuracy, latency and cost for all four combinations. Promote a version and confirm the next request uses it without a deploy.

### 7. M7 · Trace requests and show metrics

- [x] Hand off trace events without waiting for Redis or Postgres. Have the worker drain Redis Streams into Postgres. Record route, provider, tokens, INR, latency, cache hit, fallback and outcome.
- [x] Serve the dashboard with p50 and p95 latency, error rate and spend by team. Test slow queue and worker failures.
- [x] **Live** — Match successes, streams, failures, hits and forced fallbacks to one trace each. Cross-check dashboard figures against stored traces.

### 8. M8 · Run the refund agent

- [ ] Run the agent process from the same image. Give it mock order lookup and refund tools. Send model calls through the gateway.
- [ ] **Live** — Try an eligible order, a repeated refund and an unknown order. Check order state, tool calls and dashboard traces.

### Submission check · M1–M8

- [ ] Rerun the full suite and all live checks on the submission URL. Verify the eval flag is on. Document setup, live examples without secrets, measured results and known limits in the README.
- [ ] Rehearse the four [grader questions](docs/SPEC.md#questions-graders-will-ask) using the actual code and traces.

## Extras after M1–M8 pass live

- [ ] **G1** Add an admin UI for existing control plane actions. Verify changes take effect live.
- [ ] **G2** Run 50 concurrent streams. Check whether p95 gateway overhead is below 50 ms after excluding provider time. Publish the method and observed numbers in the README.
- [ ] **Bonus** Test Hindi PII detection, then expose tools through an MCP server and verify a client call.
