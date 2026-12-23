CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Upgrade the original skeleton without replacing existing team IDs.
ALTER TABLE teams
    ADD COLUMN IF NOT EXISTS name text UNIQUE,
    ADD COLUMN IF NOT EXISTS api_key_hash bytea UNIQUE,
    ADD COLUMN IF NOT EXISTS budget_inr numeric CHECK (budget_inr >= 0),
    ADD COLUMN IF NOT EXISTS policy text NOT NULL DEFAULT 'gemini_first',
    ADD COLUMN IF NOT EXISTS route_policies jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS token_budget bigint NOT NULL DEFAULT 1000000,
    ADD COLUMN IF NOT EXISTS rpm integer NOT NULL DEFAULT 60,
    ADD COLUMN IF NOT EXISTS blocked_topics text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS cache_threshold double precision NOT NULL DEFAULT 0.95,
    ADD COLUMN IF NOT EXISTS cache_ttl integer NOT NULL DEFAULT 3600,
    ADD COLUMN IF NOT EXISTS cache_hits bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cache_lookups bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS is_eval boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS spent_inr numeric NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS used_tokens bigint NOT NULL DEFAULT 0;

ALTER TABLE teams ALTER COLUMN policy SET DEFAULT 'gemini_first';
ALTER TABLE teams ALTER COLUMN cache_threshold SET DEFAULT 0.95;

CREATE TABLE IF NOT EXISTS chat_cache (
    team_id bigint NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    scope bytea NOT NULL,
    prompt bytea NOT NULL,
    facts bytea NOT NULL,
    embedding vector(768),
    model text NOT NULL,
    answer text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (team_id, scope, prompt)
);
CREATE INDEX IF NOT EXISTS cache_expiry ON chat_cache(expires_at);

CREATE TABLE IF NOT EXISTS team_keys (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id bigint NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    digest bytea NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS eval_spend (
    day date PRIMARY KEY,
    spent_inr numeric NOT NULL
);
CREATE TABLE IF NOT EXISTS request_usage (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trace_id uuid NOT NULL,
    team_id bigint NOT NULL REFERENCES teams(id),
    key_id bigint NOT NULL,
    model text NOT NULL,
    prompt_tokens bigint NOT NULL,
    completion_tokens bigint NOT NULL,
    usd_inr numeric NOT NULL,
    cost_inr numeric NOT NULL,
    reserved boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS usage_trace ON request_usage(team_id, trace_id);

CREATE TABLE IF NOT EXISTS traces (
    id uuid PRIMARY KEY,
    at timestamptz NOT NULL,
    team_id bigint,
    status integer NOT NULL,
    latency_ms double precision NOT NULL,
    tokens bigint NOT NULL,
    cost_inr numeric NOT NULL,
    reserved boolean NOT NULL,
    detail jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS traces_recent ON traces(at DESC);

-- Older workers can still replay queued previews during a rolling deployment.
CREATE OR REPLACE FUNCTION strip_trace_prompt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.detail := NEW.detail - 'prompt';
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER strip_trace_prompt BEFORE INSERT OR UPDATE OF detail ON traces
    FOR EACH ROW WHEN (NEW.detail ? 'prompt') EXECUTE FUNCTION strip_trace_prompt();
UPDATE traces SET detail = detail - 'prompt' WHERE detail ? 'prompt';

CREATE TABLE IF NOT EXISTS prompts (
    name text PRIMARY KEY,
    versions text[] NOT NULL,
    live integer NOT NULL DEFAULT 1 CHECK (live BETWEEN 1 AND cardinality(versions))
);
CREATE TABLE IF NOT EXISTS datasets (
    name text PRIMARY KEY,
    cases jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    prompt text NOT NULL REFERENCES prompts(name),
    dataset text NOT NULL REFERENCES datasets(name),
    versions integer[] NOT NULL,
    models text[] NOT NULL,
    team_id bigint NOT NULL REFERENCES teams(id),
    key_id bigint,
    finished boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS results (
    run_id bigint REFERENCES runs(id),
    version integer,
    model text,
    num integer,
    answer text,
    error text,
    ms double precision NOT NULL,
    trace_id uuid,
    PRIMARY KEY (run_id, version, model, num)
);
