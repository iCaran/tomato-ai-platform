# Tomato architecture

One Python 3.12 image runs three FastAPI processes. Web serves the OpenAI-compatible gateway, admin API and server-rendered dashboard. The worker persists traces and evaluates prompts. The agent owns the mock refund workflow. Only web needs provider credentials. The worker starts prompt evaluations when `GATEWAY_BASE_URL` is set.

Web serves public HTML at `GET /` with links to the dashboard, hosted refund agent, health endpoint and repository. The hosted demo login is static public text. The page never reads runtime credentials.

`GET /dashboard` uses HTTP Basic with a read-only demo role. The `window` query accepts `1h`, `24h`, `7d` (default) or `all`. A read-only repeatable-read transaction computes metrics and spend for the whole window and lists its newest 50 traces. If a bounded window is empty, all three queries use the same latest 100 traces ordered by timestamp and ID, and the page labels the fallback when history exists.

Server error rate and Rejected by policy share the full window or fallback denominator. Each trace counts once. Server errors include 5xx (including failed output schema repair), interrupted streams and upstream 4xx. Other 4xx count as policy rejections, including invalid input schemas. For 400, 413, 422 and 429, the dashboard infers upstream rejection from a settled zero-token final ledger attempt, excluding explicit topic blocks. Provider selection precedes budget checks, so a provider name alone cannot distinguish these cases. A local refusal after an upstream zero-token rejection can still look like a provider failure because traces lack a final rejection source.

```mermaid
flowchart LR
    Client[Team client] -->|Bearer key| Web
    Browser[Browser] -->|Chat| Agent
    Browser -->|HTTP Basic| Web
    Agent -->|Team key| Web
    Agent -->|Visitor limits and mock writes| Redis
    Web -->|Shared httpx adapter| Gemini
    Web -->|Shared httpx adapter| Groq
    Web -->|Embeddings| Gemini
    Web -->|asyncpg| DB[(Postgres + pgvector)]
    Web -->|RPM and eval notifications| Redis[(Redis)]
    Web -->|After response| Buffer[Local trace queue]
    Buffer -->|XADD| Redis
    Redis -->|Streams| Worker
    Worker -->|Traces and evaluation results| DB
    Worker -->|Pinned calls via gateway| Web
```

## Request path

All three processes use the same [validation handler](tomato/validation.py). It discards submitted values, nested keys and validator messages without logging the exception. The shared launcher disables Uvicorn access logs because request targets include query strings.

1. Web assigns a trace ID and resolves the bearer key digest to a team. It expands a named prompt if present, redacts sensitive input and applies a rolling Redis limit once per key per request. Blocked topics trigger a keyword check and, on a miss, a classifier. An inconclusive classification stops the request.
2. For eligible single-turn text, web checks a team-scoped exact key first. A semantic lookup uses a Gemini embedding, matching facts, expiry and a similarity threshold. A hit can replay as server-sent events (SSE) with zero chat usage. Tool conversations bypass this path.
3. A known model selects the preferred route. Otherwise the route override or team policy ranks models. The topic classifier uses that same policy. New admin and eval teams and direct SQL inserts default to `gemini_first` (Flash-Lite then GPT-OSS 20B). Existing rows keep their policy. `cheapest` reverses that order. `fastest` prefers Groq and ranks models within each provider by recent mean duration, with price breaking ties. `best_quality` prefers Flash then GPT-OSS 120B. Before each paid chat attempt, web locks the team row, checks token and INR limits, records a reservation and commits. The lock is released before the network call. Chat reservations and byte-based embedding allowances share a UTC daily limit across public teams (`EVAL_DAILY_INR`, ₹50 by default). Embedding allowances stay in `eval_spend` and do not enter the team chat ledger.
4. The shared adapter retries transient failures with backoff and can switch providers before committing a stream. Groq 429s skip backoff and move directly to Gemini. If Gemini already failed or has no key, one remaining attempt may use the other Groq model with its own reservation. Pinned Groq calls return 429 immediately. Chaos injects local 503s without charging the simulated provider or changing its breaker. Web waits for the first usable event. Once streaming begins, a failure produces an SSE error and a terminator because restarting could duplicate text or tool calls. Schema requests buffer output for validation and allow one repair.
5. Reported usage settles the chat reservation. Upstream 4xx responses release it at zero cost. Missing usage can leave a hold. The client sees the final answer's usage. The ledger also includes auxiliary attempts, so compare the trace with all its ledger rows before investigating a discrepancy.
6. When the chat handler exits, even on error, web tries to queue a trace locally. A publisher writes to Redis Streams. The worker aggregates ledger rows, inserts the trace, then acknowledges and deletes the event. Pending messages can be reclaimed after 30 seconds. A duplicate insert is harmless because the trace ID is unique.

## Semantic cache selection

New admin and public eval teams share a 0.95 threshold through `Team` and the SQL default. The migration changes no saved thresholds. The [eligibility and bypass rules](README.md#m4-cache) apply first. An exact digest match still returns immediately without an embedding. With threshold 1 or an unavailable embedding, only exact matches can hit.

After an exact miss, pgvector requires cosine strictly above the team's threshold and a matching digest. Design B hashes five sorted sets (numbers, labelled IDs, calendar terms, negations and capitalised names) together with the ordered content words. Sorting makes the sets deterministic. Keeping the sequence prevents a verb substitution, swapped amounts or a moved negation from disappearing. The gateway and benchmark share this function. The new digest applies to all semantic lookups. Older entries still support exact replay but need a fresh write for semantic reuse. No additional prompt text is stored.

The content check normalizes common question openings such as “Is it possible to” and “Can I”, skips limited filler and folds a final s on simple lowercase words while protecting labelled values. This heuristic can miss synonyms and misread singular words ending in s. Use exact-only caching when that risk is unacceptable.

The [60-pair comparison](docs/CACHE_SCORES.md) used real Gemini embeddings. A (> 0.98) scored 6 correct hits and zero wrong hits. The original facts-only B (> 0.95) scored 29 and one, confusing return and exchange. Revised B scored 9 and zero, winning among designs with no wrong hits. **The sample is small** and was used to tune the rule. It does not measure the wrong-hit rate on independent traffic.

## Data model

Before creating a public eval team, web checks one Redis sorted set shared by all replicas and callers. A Lua script uses Redis time to atomically enforce 200 admissions per rolling hour and 1,000 per rolling day. It returns the longer wait if both limits bind. Redis failure stops creation with HTTP 503.

With eval hooks enabled, `EvalOptions` defaults to 60 RPM, 100,000 lifetime tokens and ₹5. It clamps larger requests to 120 RPM, 100,000 tokens and ₹25 respectively. Before each public provider attempt, `limits.bound` normalizes either output limit to `max_tokens` with a default and maximum of 1,024. Actual quota exhaustion still returns HTTP 429.

Web applies [schema.sql](tomato/schema.sql) at startup. The services use plain SQL through asyncpg.

The shared redactor scans message content, tool arguments and results, including escaped JSON. It translates ०–९ to 0–9 in a matching copy. Each digit occupies one code point, so match offsets select the original spans and leave unrelated digits unchanged. Hindi and English cues distinguish phones from ambiguous twelve-digit Aadhaar values and allow spaced PAN and email forms. Order and amount labels take precedence over a generic नंबर or number. Provider keys and Bearer credentials are also masked.

Any changed request bypasses cache key generation and storage. Policy checks, provider calls and usage reservations receive the cleaned body. Logs omit request bodies. Web queues only a character count and SHA-256 of the redacted final user text as message metadata. Startup removes the legacy `prompt` field from trace JSON. A Postgres trigger strips it from delayed events, even if an older worker writes them during deployment.

| Store | Relationships and purpose |
| --- | --- |
| teams, team_keys | One team owns multiple hashed keys. Policies, limits, spend, token totals and cache counters live on the team. Revoking a key leaves historical usage intact. |
| request_usage, eval_spend | Each reserved chat attempt records its trace, team, key, model, counts, conversion rate, INR and reservation state. One daily row caps shared public eval spend. |
| chat_cache | Team ID, scope digest and prompt digest form the primary key. Rows hold an answer, model, expiry, fact digest and optional 768-dimensional vector. |
| traces | One UUID per recorded request, including failures without a team. Indexed timestamps support recent views. JSON detail accompanies status, latency and aggregate usage. The ledger can exist before the trace. |
| prompts, datasets | A prompt name maps to an array of templates and a live version number. A named dataset holds JSON cases. Both are shared, so use sanitized examples. |
| runs, results | A run selects a prompt, dataset, team, versions and models. Each result is keyed by run, version, model and case number, with timing, answer or error and a trace reference. |
| Redis | Rolling limits, visitor-scoped mock order changes with a 24-hour lifetime, trace events and evaluation wakeups. |

### Two paths through the same gateway

**Refunds.** The agent passes tool definitions to web and executes tools locally. The application determines eligibility and amount from fixed orders. Redis protects against duplicate writes within a visitor session. Each gateway chat request gets its own trace ID. A new visitor gets an independent simulation.

**Evaluations.** Redis wakes the worker, which also polls Postgres for unfinished runs. An advisory lock serializes evaluation work. The worker uses a temporary team key, pins the model and skips completed result cells on restart. Promotion changes the live version pointer without a deploy.

## Trade-offs

- Synchronous reservations protect shared budgets during concurrent calls. Interrupted calls can tie up funds. Reconcile holds with provider evidence before releasing them.
- The 1,024-event local queue keeps trace storage off the response path. A crash, full queue or failed publish can lose a trace before Redis can recover it. The dashboard is eventually consistent and cannot replace the ledger.
- Process-local latency samples and circuit breakers avoid a coordination call. Replicas can disagree and restarts erase history.
- Filtering by scope and normalized text before vector ranking limits accidental reuse. Large scopes still require distance calculations across eligible rows. Dynamic requests should opt out of caching.

## What breaks first at 10×?

For ten times the uncached traffic with unchanged quotas, **provider throttling is the first likely limit**. This is a forecast. [Live runs](docs/BUILD_LOG.md#groq-model-throttling) already saw Groq 429s. Retries consume additional capacity and fallback can transfer the burst to the second provider. The [cached replay check](README.md#hosted-concurrency-results) bypasses that work.

These are proposed tests and changes for higher traffic.

1. Track upstream 429s, attempts per request, time to first event and outstanding holds by model. Add shared per-model admission limits in Redis, honor provider retry windows and bound waiting. Return a clear 429 when capacity is exhausted. Reserve headroom for fallback.
2. If quotas rise, measure team-row lock waits and database pool waits, especially for one busy team. Separate cache counters from the budget row and batch counter updates. Keep budget admission transactional.
3. Watch the oldest pending trace, local drops and dashboard lag. Batch inserts and add consumers to the same group, acknowledging only committed events. If delivery must survive a web crash, persist an outbox before returning and measure the extra latency.
4. Validate with 50 simultaneous uncached streams. Measure upstream spans per trace, exclude overlapping provider waits only once, then compute p95 across requests. Report incomplete streams and held reservations alongside latency.

### Deadline and diagnostics

The ASGI deadline wraps the entire web or agent HTTP exchange inside any chat tracing. At 39 seconds it cancels the handler, prevents late sends during cleanup and budgets the final second for a timeout response. A committed SSE response keeps HTTP 200 with an interrupted trace. Web allows 10 seconds to connect and 20 seconds between chat reads within that budget. Provider errors, embedding failures and failed trace delivery log the trace ID. Chat 429 diagnostics include recognized quota units, numeric limits and retry seconds when present, without logging the error body.

The admin cache diagnostic compares the latest 50 stored rows per team using SQL lag within each scope and facts group. A missing vector or preceding row produces a null score. It exposes no content, hashes or vector values. Stored rows can include expired entries pending pruning.

The public grader’s `--cache-only` mode uses three eval teams, adds a below-0.98 paraphrase and a changed action, and checks traces for every chat. The public grader reads through the final byte under its own 40-second timeout. It distinguishes an explicit in-band stream error from an HTTP error when verifying trace outcomes. G2 verifies an exact hit before concurrent replay because a fallback response cannot populate the cache. Its p95 sample includes only the 50 streaming hits.

The full grader sends two order-status conversations to `POST /v1/chat/completions` with automatic routing and tool selection. One uses JSON and one uses SSE for both turns. After assembling any deltas, the grader verifies the requested order ID, echoes the assistant call and supplies a simulated shipped result linked by call ID. The final answer must mention shipped. These checks run separately from forced failover.

Web, the agent, the worker’s evaluation client and the public grader use the same request budget in `tomato/config.py`. The worker applies it to one model and case invocation. A full comparison contains many such requests and can last longer.
