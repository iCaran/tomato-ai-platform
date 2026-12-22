CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Upgrade the original skeleton without replacing existing team IDs.
ALTER TABLE teams
    ADD COLUMN IF NOT EXISTS name text UNIQUE,
    ADD COLUMN IF NOT EXISTS api_key_hash bytea UNIQUE,
    ADD COLUMN IF NOT EXISTS budget_inr numeric CHECK (budget_inr >= 0);
