# Tomato repository rules

- Use Python 3.12, FastAPI, httpx, asyncpg with plain SQL (no ORM), Postgres with pgvector, Redis for rate limits and a Redis Streams queue. Serve the dashboard as HTML with a little JavaScript and no build step.
- Use Gemini and Groq through their OpenAI-compatible endpoints with one shared adapter. Start from `gemini-3.5-flash-lite`, `gemini-3.8-flash`, `openai/gpt-oss-20b` and `openai/gpt-oss-120b`. Check current names, prices and quirks in official docs and keep them in one config file with source links. No Gemini 2.x models.
- Keep one repo, one Docker image and three processes. The web process runs the gateway and control plane, the worker handles traces and evals, and the agent runs the refund app.
- Use plain functions. Avoid speculative abstraction. Write comments that explain why. Aim for under 3,000 lines of application code.
- Give every feature a test. Run tests, then make small honest commits and push to `main`.
- Whenever behaviour changes, update README.md and ARCHITECTURE.md in the same commit.
- Never commit or print secrets. Check `git status` before committing. Keep `.env.example` current.
- Never invent results or numbers. If you did not run something, say so.
- Write from scratch. Do not look up or copy other participants' solutions.
- After each task, add an entry to `docs/BUILD_LOG.md` covering what was built, what broke, how it was fixed and what I should check myself. Never write that I checked something.
- Decide small things yourself and log why. When I must click something, give numbered steps.
