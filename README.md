# Tomato

Web applies `tomato/schema.sql` on startup. GET /health checks Postgres and Redis and returns 503 if either probe fails. Agent and worker expose process health only. All three bind to `0.0.0.0` on Railway's `PORT`.

Web creates `refund-agent` once with a ₹100 budget and a SHA-256 hash of `AGENT_API_KEY`. Restarts preserve its key and budget. If the variable is blank, web logs a warning and skips setup. Changing the variable alone does not rotate an existing key. Budget enforcement is planned for M3.

## Local run

1. Run `docker compose build web` and then `docker compose up --no-build --wait`. All three services share `tomato:local`. Compose uses its own local database settings even if a Railway .env exists.
2. Open http://localhost:8000/health for web, http://localhost:8001/health for agent and http://localhost:8002/health for worker.
3. Run `docker compose down` to stop the stack. The named Postgres volume persists.

With Python 3.12, install `python -m pip install -r requirements-dev.txt` and run `python -m pytest -q`. For integration tests set both database URLs from .env.example in your shell to target an isolated Compose stack and set a local AGENT_API_KEY. Run `python -m pytest -q -m integration`. This writes test teams, keys and eval charges. Shell values override .env.

## Gateway

1. Configure GEMINI_API_KEY, GROQ_API_KEY and a random ADMIN_TOKEN on web. Keep them outside Git. For public evaluation, set a positive USD_INR conversion rate and ENABLE_EVAL_HOOKS=true. Restart web after changes.
2. Set BASE_URL to the gateway origin. The local Compose default is http://127.0.0.1:8000. Run `python scripts/smoke.py` with the development dependencies and ADMIN_TOKEN. The full run creates test teams, makes real provider calls, checks tools and policies, forces failover in both directions and exercises caching. With only public access the script skips the admin checks. It prints no keys.
3. Point the OpenAI SDK at `BASE_URL/v1` with the issued team key. Use a [configured model](tomato/config.py) for explicit routing. Keep the entire assistant tool message for replay, including extra_content. Request stream_options.include_usage for a final usage-only chunk.

### Routing and recovery

Unknown names including `auto` use the team's policy. For example, PATCH a team with `{"policy":"cheapest","route_policies":{"review":"best_quality","quick":"fastest"}}` and send `X-Tomato-Route: review`. The default route is `/v1/chat/completions`. A PATCH containing route_policies replaces the map. Use `{}` for the map to clear it. Known models take priority. The policy still selects the other provider's model on fallback.

| Policy | How the gateway ranks models |
| --- | --- |
| cheapest | Sum of the standard text input and output rates, weighted equally |
| fastest | Lowest mean duration of the last 20 successful attempts per model within five minutes, through stream completion. Measured models rank first. Price breaks ties and determines cold starts. |
| best_quality | Configured preference for Flash, GPT-OSS 120B, Flash-Lite, then GPT-OSS 20B |

Each provider gets one model and up to three attempts for 429, 5xx or transport failures. Delays start at 50 and 100 ms plus up to 50% jitter. After three failed requests to a provider within 60 seconds its circuit opens. Open providers go last and can still serve as a last resort. After 30 seconds one request can probe with a single attempt. Success closes the circuit and failure restarts the cooldown. Breakers and timings are local to the web process and reset on restart.

The gateway waits for a usable stream event before sending headers. Later failures yield a sanitized SSE error followed by `[DONE]`. Inspect `X-Tomato-Provider`, `X-Tomato-Model` and `X-Tomato-Fallback` for the selected route. Send `X-Tomato-Chaos: fail-provider=gemini` or `fail-provider=groq` to simulate a 503 on each attempt for that provider without calling it or affecting its breaker. Eval RPM counts once per incoming request. Each real attempt needs its own budget reservation.

### Admin API

Pass `Authorization: Bearer <ADMIN_TOKEN>` to all routes below. Missing server configuration denies access. Store the returned api_key immediately. Only SHA-256 digests persist.

| Method and path | Result |
| --- | --- |
| GET /api/admin/breakers | Per-provider state, recent failure count, probe activity and recent mean latency by model in milliseconds |
| POST /api/admin/teams | Accepts name and optional settings. Returns team, key_id and api_key. |
| GET /api/admin/teams?after=0 | Up to 100 teams in ID order |
| GET or PATCH /api/admin/teams/{id} | Read team or update any subset of settings |
| GET or POST /api/admin/teams/{id}/keys | List IDs and timestamps or issue a new key |
| DELETE /api/admin/teams/{id}/keys/{key_id} | Revoke a key, including the initial key |

Settings are policy (cheapest, fastest or best_quality), route_policies, token_budget, budget_inr, rpm, blocked_topics, cache_threshold (0–1) and cache_ttl (seconds).

### M4 cache

New teams start with `cache_threshold=0.98` and `cache_ttl=3600` seconds. Existing teams keep their saved values. Set threshold to 1 for exact only, TTL to 0 to disable caching, or send `Cache-Control: no-store` for one request. A shorter TTL takes effect on the next lookup. Entries also have a fixed expiration set when written. Writes prune expired rows in batches.

1. Authenticate and apply RPM and topic policy first. Bypass tools, multi-turn history, redacted input, active topic classifiers, chaos probes, unknown options and common changing-state queries. Use no-store for any other dynamic inputs. The cache accepts a single user text up to 4096 UTF-8 bytes with optional system or developer instructions.
2. Partition by team, route, requested model, effective policy, system/developer messages and every supported option including response format, except streaming transport. Hash the exact user text separately. An exact hit needs no provider request.
3. On an exact miss, send just the user text with Google's sentence-similarity prefix to Gemini Embedding 2, even for Groq routes. Compare 768-dimensional vectors with pgvector cosine similarity strictly above the team's threshold. Require matching ordered text after removing limited conversational filler and normalizing the plural of refund. This preserves numbers, signs, IDs, dates, negatives and most other words. The extra check intentionally misses some paraphrases. If Gemini is unavailable, exact caching still works.
4. Store only successful, complete, non-fallback assistant text after any schema validation. Postgres holds the answer, vector, hashes and metadata. Cache hits set `x-tomato-cache: hit`, have a new trace, zero completion usage and no chat ledger charge. SSE clients get one content chunk, optional zero usage and `[DONE]`. Embedding calls can incur separate platform costs. The OpenAI-compatible endpoint returned no token counts in our measurement. For public eval, each embedding attempt holds one token per UTF-8 input byte at the configured price against the daily ceiling. This conservative allowance remains even on failures.

GET `/api/admin/teams/{id}` returns cumulative `cache_hits`, `cache_lookups` and `cache_hit_rate` (hits divided by eligible lookups, zero before the first lookup). Bypasses do not enter the denominator. Run `python scripts/smoke.py --cache-only` with BASE_URL and ADMIN_TOKEN to verify two new teams live.

#### Ten measured cosine similarities

Run `python -m scripts.cache_scores` with GEMINI_API_KEY. These are raw cosines from two independent Gemini calls per row, before any gate. [Model, price and sources](tomato/config.py) · [Measurement script](scripts/cache_scores.py)

| First text | Second text | Cosine | Expected at 0.98 |
| --- | --- | ---: | --- |
| How long do refunds take? | How long does a refund take? | 0.980980 | Hit |
| What is your return policy? | What's your return policy? | 0.989984 | Hit |
| How do I reset my password? | How can I reset my password? | 0.982720 | Hit |
| Can I return a damaged item? | Can I send back a damaged product? | 0.975972 | Miss, paraphrase |
| Explain the refund policy for order 123. | Explain the refund policy for order 124. | 0.938995 | Miss, number |
| Cancel my order. | Don't cancel my order. | 0.885416 | Miss, negation |
| Is coupon SAVE-A valid? | Is coupon SAVE-B valid? | 0.949338 | Miss, ID |
| Can I return it by May 12? | Can I return it by June 12? | 0.973081 | Miss, date |
| How do I change my shipping address? | How do I change my billing address? | 0.906697 | Miss, different intent |
| What is your return policy? | What is your return policy? | 1.000000 | Miss, different teams |

The prior 0.95 cutoff alone would accept the changed month. With 0.98, three of four paraphrases clear the cutoff and the changed month falls below it. The team and fact gates still apply at any setting. This small synthetic sample is a starting point. Evaluate more pairs from the team's own domain before relaxing the default.

### Public eval

GET /api/eval/providers lists provider names. POST /api/eval/team returns only api_key. Optional fields are rpm (default 10, maximum 60), budget_inr (default 5, maximum 25) and blocked_topics. Turning the flag off hides both routes and disables issued eval keys.

Eval teams start with 20,000 lifetime tokens. Only single-choice text and local functions are allowed. Output is capped at 512 tokens and encoded requests at 16 KiB. Postgres reserves a conservative prompt estimate plus capped output against both team limits and EVAL_DAILY_INR (₹25 by default across all eval teams per UTC day). Reservations can reject requests near the limit. Successful calls settle at configured standard text prices using provider counts. Missing usage or an interrupted call can leave the full reservation charged. This is an application budget estimate, not an invoice. Disable the flag outside evaluation windows.

## Railway

1. Open the existing production project. Reuse the online pgvector and Redis services. For a new project, add a pgvector template with the stock pgvector/pgvector entrypoint and a Railway Redis service. Keep the names `pgvector` and `Redis`.
2. Add three services from this GitHub repo on main with the default root and Dockerfile. Railway can build each service independently. Set the service names, start commands and healthcheck paths below.
3. In web > Variables > Raw Editor add the two references below. Set AGENT_API_KEY to a unique random secret of at least 32 bytes encoded as hex. Leave PORT automatic. Set worker DATABASE_URL and REDIS_URL to ${{web.DATABASE_URL}} and ${{web.REDIS_URL}}.
4. Under Settings > Networking > Public Networking, generate domains for web and agent if missing. Keep worker private.
5. In agent > Variables set `AGENT_API_KEY=${{web.AGENT_API_KEY}}` and `GATEWAY_BASE_URL=https://${{web.RAILWAY_PUBLIC_DOMAIN}}`. Only agent reads GATEWAY_BASE_URL. See [Railway variable references](https://docs.railway.com/variables/reference).
6. Apply staged changes. Check the worker logs for `Worker ready` and verify /health on web and agent.

| Service | Start command | Healthcheck |
| --- | --- | --- |
| web | python -m tomato web | /health |
| worker | python -m tomato worker | /health (private) |
| agent | python -m tomato agent | /health |

```dotenv
DATABASE_URL=postgresql://${{pgvector.POSTGRES_USER}}:${{pgvector.POSTGRES_PASSWORD}}@${{pgvector.RAILWAY_PRIVATE_DOMAIN}}:5432/${{pgvector.POSTGRES_DB}}
REDIS_URL=${{Redis.REDIS_URL}}
```

This project's template started with the stock Postgres entrypoint, bypassing its app-role bootstrap. The private URL above uses the initialized database owner for extension creation. Restrict it to web and worker. Separate schema privileges from runtime access before adding user-facing database operations.

Web never assumes an exchange rate.

## Traces and dashboard

1. Set distinct ASCII passwords on web for DASHBOARD_ADMIN_PASSWORD and DASHBOARD_DEMO_PASSWORD. Use HTTPS. Unset passwords disable access for that role.
2. Open /dashboard with HTTP Basic username demo (public password tomato-demo on the hosted instance). Select a trace ID for details. The public view uses numeric team IDs and excludes custom routes and chat text.
3. Open a separate private window for username admin. This adds the redacted route and a redacted preview of the final user message. Both logins are read-only. Admin API writes still require ADMIN_TOKEN.

The last 24 hours include all recorded chat outcomes. Errors include HTTP failures, blocks, limits and interrupted streams. Cache rate counts eligible lookups only. Totals include outstanding ledger holds across all attempts. The table shows the latest 50 traces. Open /dashboard/{trace_id} for older requests.

The gateway queues one event after the response finishes. A full queue, failed publish or abrupt web exit can lose events. The worker claims pending entries after 30 seconds and deletes acknowledged entries from the single-group stream. Postgres deduplicates by trace ID. No automatic Postgres retention limit is configured.

## M5 guardrails

Chat input is scrubbed before policy checks and provider attempts, including nested JSON strings and tool history. Use explicit order IDs (`ORD-`, `order_id`) and amount labels or currencies for long business numbers. Unlabelled digit strings can be ambiguous. The current ledger stores usage metadata only.

Teams with blocked topics get a case-insensitive keyword check and then a cheapest-route classifier on misses. An inconclusive classifier stops the request. A match returns HTTP 400 with `error.code=blocked_topic`.

For `response_format.type=json_schema`, the gateway prompts with the schema and validates locally against Draft 2020-12. Use local references. Structured streams wait for a complete answer and emit one validated content chunk plus optional usage. Invalid output gets one repair on the same model, then HTTP 502 if still invalid. All paid calls share one trace and one RPM admission. Client usage describes the final answer, while the admin ledger includes auxiliary calls.
