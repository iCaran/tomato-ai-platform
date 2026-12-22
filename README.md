# Tomato

The web process applies `tomato/schema.sql` on startup. GET /health checks Postgres and Redis and returns 503 if either probe fails. The agent only answers GET /health. The worker logs readiness and waits without consuming messages.

## Local run

1. Run `docker compose build web` and then `docker compose up --no-build --wait`. All three services share `tomato:local`. Compose uses its own local database settings even if a Railway .env exists.
2. Open http://localhost:8000/health and http://localhost:8001/health. Run `docker compose logs worker` to check the worker.
3. Run `docker compose down` to stop the stack. The named Postgres volume persists.

With Python 3.12, install `python -m pip install -r requirements.txt pytest` and run `python -m pytest -q`. The two integration tests require `INTEGRATION=1` and apply the schema to DATABASE_URL. Set both database URLs from .env.example in your shell to target Compose. Shell values override .env.

## Railway

1. Open the existing production project. Reuse the online pgvector and Redis services. For a new project, add a pgvector template with the stock pgvector/pgvector entrypoint and a Railway Redis service. Keep the names `pgvector` and `Redis`.
2. Add three services from this GitHub repo on main with the default root and Dockerfile. Railway can build each service independently. Set the service names, start commands and healthcheck paths below.
3. In web > Variables > Raw Editor add the two references below. Leave PORT automatic. Worker and agent need no variables. No model credentials are used yet.
4. Apply staged changes. Check the worker logs for `Worker ready`. Under Settings > Networking > Public Networking, generate a domain each for web and agent. Check /health on both.

| Service | Start command | Healthcheck |
| --- | --- | --- |
| web | python -m tomato web | /health |
| worker | python -m tomato worker | Leave blank |
| agent | python -m tomato agent | /health |

```dotenv
DATABASE_URL=postgresql://${{pgvector.POSTGRES_USER}}:${{pgvector.POSTGRES_PASSWORD}}@${{pgvector.RAILWAY_PRIVATE_DOMAIN}}:5432/${{pgvector.POSTGRES_DB}}
REDIS_URL=${{Redis.REDIS_URL}}
```

This project's template started with the stock Postgres entrypoint, bypassing its app-role bootstrap. The private URL above uses the initialized database owner for extension creation. Restrict it to web. Separate schema privileges from runtime access before adding user-facing database operations.
