import hashlib
import secrets
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from . import limits
from .config import ENDPOINTS, EVAL_MAX_INR, EVAL_MAX_RPM, EVAL_TOKEN_BUDGET

router = APIRouter()
COLUMNS = """id, name, policy, route_policies, token_budget, budget_inr, rpm, blocked_topics,
             cache_threshold, cache_ttl, is_eval, spent_inr, used_tokens,
             cache_hits, cache_lookups,
             COALESCE(cache_hits::float / NULLIF(cache_lookups, 0), 0) AS cache_hit_rate"""
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Policy = Literal["gemini_first", "cheapest", "fastest", "best_quality"]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    policy: Policy = "gemini_first"
    route_policies: dict[Name, Policy] = Field(default_factory=dict, max_length=100)
    token_budget: int = Field(1_000_000, ge=0, lt=2**63)
    budget_inr: Decimal = Field(Decimal(100), ge=0, max_digits=18, decimal_places=6)
    rpm: int = Field(60, ge=1, lt=2**31)
    blocked_topics: list[Name] = Field(default_factory=list, max_length=100)
    cache_threshold: float = Field(0.95, ge=0, le=1)
    cache_ttl: int = Field(3600, ge=0, lt=2**31)


class Team(Settings):
    name: Name


class EvalOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rpm: int = Field(60, ge=1)
    token_budget: int = Field(EVAL_TOKEN_BUDGET, ge=0)
    budget_inr: Decimal = Field(Decimal(5), ge=0, decimal_places=6)
    blocked_topics: list[Name] = Field(default_factory=list, max_length=20)

    @field_validator("rpm", "token_budget", "budget_inr", mode="before")
    @classmethod
    def clamp(cls, value, info):
        # Cap before precision checks, including numeric strings from API clients.
        maximum = {"rpm": EVAL_MAX_RPM, "token_budget": EVAL_TOKEN_BUDGET,
                   "budget_inr": EVAL_MAX_INR}[info.field_name]
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return value
        return maximum if number.is_finite() and number > maximum else value


def bearer(request):
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    return key.strip() if scheme.lower() == "bearer" else ""


def digest(key):
    return hashlib.sha256(key.encode()).digest()


async def admin(request: Request):
    token = request.app.state.admin_token
    if not token or not secrets.compare_digest(token.encode(), bearer(request).encode()):
        raise HTTPException(401, "Admin token required")


async def enabled(request: Request):
    if not request.app.state.enable_eval_hooks:
        raise HTTPException(404)


private = APIRouter(prefix="/api/admin/teams", dependencies=[Depends(admin)])
public = APIRouter(prefix="/api/eval", dependencies=[Depends(enabled)])


async def issue(db, team_id):
    key = "tm_" + secrets.token_urlsafe(32)
    row = await db.fetchrow(
        """INSERT INTO team_keys (team_id, digest) VALUES ($1, $2)
           RETURNING id, created_at""", team_id, digest(key)
    )
    return {**row, "api_key": key}


async def create(db, team, is_eval=False):
    async with db.acquire() as conn, conn.transaction():
        try:
            row = await conn.fetchrow(
                f"""INSERT INTO teams (name, policy, token_budget, budget_inr, rpm,
                    blocked_topics, cache_threshold, cache_ttl, is_eval, route_policies)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING {COLUMNS}""",
                team.name, team.policy, team.token_budget, team.budget_inr, team.rpm,
                team.blocked_topics, team.cache_threshold, team.cache_ttl, is_eval, team.route_policies,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "Team already exists") from None
        key = await issue(conn, row["id"])
        return {**row, "key_id": key["id"], "api_key": key["api_key"]}


@private.post("")
async def create_team(request: Request, team: Team):
    return await create(request.app.state.db, team)


@private.get("")
async def teams(request: Request, after: int = 0):
    rows = await request.app.state.db.fetch(
        f"SELECT {COLUMNS} FROM teams WHERE id > $1 ORDER BY id LIMIT 100", after
    )
    return [dict(row) for row in rows]


@private.get("/{team_id}")
async def get_team(request: Request, team_id: int):
    row = await request.app.state.db.fetchrow(f"SELECT {COLUMNS} FROM teams WHERE id=$1", team_id)
    if not row:
        raise HTTPException(404, "Unknown team")
    return dict(row)


@private.get("/{team_id}/usage/{trace_id}")
async def usage(request: Request, team_id: int, trace_id: UUID):
    rows = await request.app.state.db.fetch(
        """SELECT key_id, model, prompt_tokens, completion_tokens, usd_inr::text, cost_inr::text,
                  reserved FROM request_usage WHERE team_id=$1 AND trace_id=$2 ORDER BY id""",
        team_id, trace_id)
    return [dict(row) for row in rows]


@private.get("/{team_id}/cache")
async def cache_diagnostics(request: Request, team_id: int):
    # Limit the window before comparing vectors. Never return the text, hashes or vectors.
    rows = await request.app.state.db.fetch("""
        WITH recent AS (
            SELECT created_at, scope, facts, embedding FROM chat_cache
            WHERE team_id=$1 ORDER BY created_at DESC LIMIT 50
        )
        SELECT created_at, embedding IS NOT NULL AS embedded,
               1 - (embedding <=> lag(embedding) OVER (
                   PARTITION BY scope, facts ORDER BY created_at)) AS previous_similarity
        FROM recent ORDER BY created_at DESC""", team_id)
    return [dict(row) for row in rows]


@private.patch("/{team_id}")
async def update(request: Request, team_id: int, changes: Settings):
    fields = changes.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(400, "No changes")
    # Only declared Settings fields can reach SQL identifiers.
    assignments = ", ".join(f"{k}=${i}" for i, k in enumerate(fields, 2))
    row = await request.app.state.db.fetchrow(
        f"UPDATE teams SET {assignments} WHERE id=$1 RETURNING {COLUMNS}",
        team_id, *fields.values(),
    )
    if not row:
        raise HTTPException(404, "Unknown team")
    return dict(row)


@private.post("/{team_id}/keys")
async def new_key(request: Request, team_id: int):
    try:
        return await issue(request.app.state.db, team_id)
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(404, "Unknown team") from None


@private.get("/{team_id}/keys")
async def keys(request: Request, team_id: int):
    await get_team(request, team_id)
    rows = await request.app.state.db.fetch(
        "SELECT id, created_at FROM team_keys WHERE team_id=$1 ORDER BY id", team_id
    )
    return [dict(row) for row in rows]


@private.delete("/{team_id}/keys/{key_id}", status_code=204)
async def revoke(request: Request, team_id: int, key_id: int):
    if not await request.app.state.db.fetchval(
        "DELETE FROM team_keys WHERE team_id=$1 AND id=$2 RETURNING id", team_id, key_id
    ):
        raise HTTPException(404, "Unknown key")


@public.get("/providers")
async def providers():
    return {"providers": list(ENDPOINTS)}


@public.post("/team")
async def eval_team(request: Request, options: EvalOptions = EvalOptions()):
    team = Team(name=f"eval-{uuid4()}", **options.model_dump())
    await limits.check_team_creation(request.app.state.redis, team.name)
    result = await create(request.app.state.db, team, True)
    return {"api_key": result["api_key"]}


router.include_router(private)
router.include_router(public)
