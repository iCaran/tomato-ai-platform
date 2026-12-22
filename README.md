# Tomato

Web applies `tomato/schema.sql` on startup. GET /health checks Postgres and Redis and returns 503 if either probe fails. Agent and worker expose process health only. All three bind to `0.0.0.0` on Railway's `PORT`.

Web creates `refund-agent` once with a ₹100 budget and a SHA-256 hash of `AGENT_API_KEY`. Restarts preserve its key and budget. If the variable is blank, web logs a warning and skips setup. Changing the variable alone does not rotate an existing key. Budget enforcement is planned for M3.

## Local run

1. Run `docker compose build web` and then `docker compose up --no-build --wait`. All three services share `tomato:local`. Compose uses its own local database settings even if a Railway .env exists.
2. Open http://localhost:8000/health for web, http://localhost:8001/health for agent and http://localhost:8002/health for worker.
3. Run `docker compose down` to stop the stack. The named Postgres volume persists.

With Python 3.12, install `python -m pip install -r requirements.txt pytest` and run `python -m pytest -q`. For integration tests set both database URLs from .env.example in your shell to target Compose and set a local AGENT_API_KEY. Run `python -m pytest -q -m integration`. This applies the schema and seeds the team. Shell values override .env.

## Railway

1. Open the existing production project. Reuse the online pgvector and Redis services. For a new project, add a pgvector template with the stock pgvector/pgvector entrypoint and a Railway Redis service. Keep the names `pgvector` and `Redis`.
2. Add three services from this GitHub repo on main with the default root and Dockerfile. Railway can build each service independently. Set the service names, start commands and healthcheck paths below.
3. In web > Variables > Raw Editor add the two references below. Set AGENT_API_KEY to a unique random secret of at least 32 bytes encoded as hex. Leave PORT automatic. Worker needs no custom variables.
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

This project's template started with the stock Postgres entrypoint, bypassing its app-role bootstrap. The private URL above uses the initialized database owner for extension creation. Restrict it to web. Separate schema privileges from runtime access before adding user-facing database operations.

Web also reads `GEMINI_API_KEY`, `GROQ_API_KEY`, `ADMIN_TOKEN`, `DASHBOARD_ADMIN_PASSWORD`, `DASHBOARD_DEMO_PASSWORD`, `ENABLE_EVAL_HOOKS` and `USD_INR` for upcoming features. Leave the flag false until the hooks are ready. No exchange rate is assumed.
