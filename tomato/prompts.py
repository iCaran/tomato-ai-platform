import re
from html import escape
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from .config import LITE, SMALL, MODELS
from .control import admin
from .dashboard import login, page, rate

router = APIRouter()
api = APIRouter(prefix="/api/admin", dependencies=[Depends(admin)])
Slug = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
FIELD = re.compile(r"{([a-zA-Z_]\w*)}")
STREAM = "tomato:runs"


def render(template, variables):
    if (not isinstance(variables, dict) or set(FIELD.findall(template)) != variables.keys()
            or not all(isinstance(v, str) for v in variables.values())):
        raise HTTPException(400, "Expected exactly the template variables as strings")
    return FIELD.sub(lambda match: variables[match[1]], template)


async def expand(db, body, headers):
    spec = body.pop("tomato_prompt")
    if (not isinstance(spec, dict) or set(spec) != {"name", "variables"}
            or not isinstance(spec["name"], str) or body.get("messages") not in (None, [])):
        raise HTTPException(400, "Use tomato_prompt with name and variables in place of messages")
    row = await db.fetchrow("SELECT live, versions[live] AS template FROM prompts WHERE name=$1", spec["name"])
    if not row:
        raise HTTPException(404, "Unknown prompt")
    body["messages"] = [{"role": "user", "content": render(row["template"], spec["variables"])}]
    headers["x-tomato-prompt-version"] = str(row["live"])


class Prompt(BaseModel):
    name: Slug
    template: str = Field(min_length=1, max_length=16000)


@api.post("/prompts", status_code=201)
async def append(request: Request, data: Prompt):
    if re.search("[{}]", FIELD.sub("", data.template)) or not data.template.strip():
        raise HTTPException(400, "Use {variable} placeholders")
    return dict(await request.app.state.db.fetchrow("""
        INSERT INTO prompts(name,versions) VALUES ($1,ARRAY[$2::text])
        ON CONFLICT(name) DO UPDATE SET versions=prompts.versions || excluded.versions
        RETURNING name, cardinality(versions) AS version, live""", data.name, data.template))


@api.get("/prompts")
async def registry(request: Request):
    return [dict(r) for r in await request.app.state.db.fetch("SELECT * FROM prompts ORDER BY name")]


@api.post("/prompts/{name}/promote/{version}")
async def promote(request: Request, name: Slug, version: int):
    if not await request.app.state.db.fetchval(
            "UPDATE prompts SET live=$2 WHERE name=$1 AND versions[$2] IS NOT NULL RETURNING live",
            name, version):
        raise HTTPException(404, "Unknown version")
    return {"name": name, "live": version}


class Case(BaseModel):
    variables: dict[str, str]
    expected: str = Field(min_length=1)


class Dataset(BaseModel):
    name: Slug
    cases: list[Case] = Field(min_length=1, max_length=500)


@api.post("/datasets", status_code=201)
async def dataset(request: Request, data: Dataset):
    if not await request.app.state.db.fetchval(
            "INSERT INTO datasets VALUES ($1,$2) ON CONFLICT DO NOTHING RETURNING name",
            data.name, data.model_dump()["cases"]):
        raise HTTPException(409, "Dataset already exists")
    return {"name": data.name, "size": len(data.cases)}


@api.get("/datasets/{name}")
async def cases(request: Request, name: Slug):
    return await request.app.state.db.fetchval("SELECT cases FROM datasets WHERE name=$1", name)


class Run(BaseModel):
    prompt: Slug
    dataset: Slug
    team_id: int
    versions: tuple[int, int] = (1, 2)
    models: tuple[str, str] = (LITE, SMALL)


@api.post("/runs", status_code=202)
async def enqueue(request: Request, data: Run):
    state = request.app.state
    row = await state.db.fetchrow("""SELECT versions,cases FROM prompts,datasets,teams
        WHERE prompts.name=$1 AND datasets.name=$2 AND teams.id=$3 AND NOT is_eval""",
        data.prompt, data.dataset, data.team_id)
    if not row:
        raise HTTPException(404, "Unknown prompt, dataset or private team")
    if (len(set(data.versions)) != 2 or not all(1 <= v <= len(row["versions"]) for v in data.versions)
            or {MODELS.get(m, (None,))[0] for m in data.models} != {"groq", "gemini"}):
        raise HTTPException(400, "Choose two different versions and one model per provider")
    for v in data.versions:
        for case in row["cases"]:
            render(row["versions"][v-1], case["variables"])
    rid = await state.db.fetchval("""INSERT INTO runs(prompt,dataset,versions,models,team_id)
        VALUES ($1,$2,$3,$4,$5) RETURNING id""", data.prompt, data.dataset,
        data.versions, data.models, data.team_id)
    try:
        await state.redis.xadd(STREAM, {"id": rid}, maxlen=1000)
    except (RedisError, OSError):
        pass  # The worker also checks for committed jobs after a read timeout.
    return {"id": rid, "url": f"/dashboard/runs/{rid}"}


async def report(db, rid):
    run = await db.fetchrow("""SELECT r.*,live,cases,ARRAY[p.versions[r.versions[1]],
        p.versions[r.versions[2]]] AS templates FROM runs r JOIN prompts p ON r.prompt=p.name
        JOIN datasets d ON dataset=d.name WHERE r.id=$1""", rid)
    if not run:
        raise HTTPException(404, "Unknown run")
    rows = await db.fetch("""SELECT x.*, sum(u.cost_inr) cost, bool_or(u.reserved) held
        FROM results x JOIN runs r ON r.id=x.run_id LEFT JOIN request_usage u
        ON u.team_id=r.team_id AND u.trace_id=x.trace_id WHERE run_id=$1
        GROUP BY x.run_id,x.version,x.model,x.num ORDER BY num""", rid)
    cases = run["cases"]
    pairs = []
    for version in run["versions"]:
        for model in run["models"]:
            scores = [r for r in rows if r["version"] == version and r["model"] == model]
            failures = []
            for r in scores:
                case = cases[r["num"]-1]
                if r["error"] or r["answer"].strip() != case["expected"].strip():
                    failures.append(dict(num=r["num"], **case, answer=r["answer"], error=r["error"]))
            attempted = [r for r in scores if r["ms"] > 0]
            pairs.append(dict(version=version, model=model, done=len(scores), total=len(cases),
                skipped=len(scores)-len(attempted),
                correct=len(scores)-len(failures), failures=failures,
                mean_ms=sum(r["ms"] for r in attempted)/len(attempted) if attempted else None,
                cost_inr=sum(r["cost"] or 0 for r in scores), held=any(r["held"] for r in scores),
                unknown=any(r["cost"] is None for r in attempted)))
    return {**dict(run), "pairs": pairs}


@api.get("/runs/{rid}")
async def results(request: Request, rid: int):
    return await report(request.app.state.db, rid)


router.include_router(api)


@router.get("/dashboard/runs")
async def history(request: Request, role=Depends(login)):
    rows = await request.app.state.db.fetch("SELECT * FROM runs ORDER BY id DESC LIMIT 100")
    return page(role, "<h1>Evaluation runs</h1>" + "".join(
        f'<p><a href="/dashboard/runs/{r["id"]}">#{r["id"]} · {r["prompt"]} / {r["dataset"]}</a>'
        f' · {"Complete" if r["finished"] else "Pending"}</p>' for r in rows))


@router.post("/dashboard/runs/{rid}/{version}")
async def button(request: Request, rid: int, version: int, role=Depends(login)):
    if role != "admin" or request.headers.get("sec-fetch-site") != "same-origin":
        raise HTTPException(403)
    name = await request.app.state.db.fetchval(
        "SELECT prompt FROM runs WHERE id=$1 AND finished AND $2=ANY(versions)", rid, version)
    if not name:
        raise HTTPException(404)
    await promote(request, name, version)
    return RedirectResponse(f"/dashboard/runs/{rid}", 303)


@router.get("/dashboard/runs/{rid}")
async def comparison(request: Request, rid: int, role=Depends(login)):
    run = await report(request.app.state.db, rid)
    html = f"""<h1>{run['prompt']} · Run {rid}</h1><p>{run['dataset']} · Team {run['team_id']}
    · Live v{run['live']} · {"Complete" if run['finished'] else "Running — refresh for progress"}</p>
    <div><table><tr><th>Version<th>Model<th>Scored<th>Accuracy<th>Mean latency<th>Total INR<th>Release</tr>"""
    failed = ""
    for p in run["pairs"]:
        v = p["version"]
        action = "Live" if v == run["live"] else ""
        if not action and role == "admin" and run["finished"]:
            action = f'<form method=post action="/dashboard/runs/{rid}/{v}"><button>Promote v{v}</button></form>'
        ms = f'{p["mean_ms"]:.1f} ms' if p["mean_ms"] is not None else "—"
        skipped = f' · {p["skipped"]} skipped' if p["skipped"] else ""
        html += f"""<tr><td>v{v}<td>{p['model']}<td>{p['done']} / {p['total']}{skipped}
        <td>{rate(p['correct'],p['done'])} · {p['correct']} correct<td>{ms}<td>₹{p['cost_inr']:.6f}
        {"incl. holds" if p['held'] else ""}{"incomplete" if p['unknown'] else ""}<td>{action}</tr>"""
        for f in p["failures"]:
            detail = ""
            if role == "admin":
                detail = "".join(f"<br><small>{escape(k)}</small> {escape(value)}"
                                 for k,value in f["variables"].items())
            got = escape(f["error"] or f["answer"] or "(empty)") if role == "admin" else "Failed"
            expected = escape(f["expected"]) if role == "admin" else "—"
            failed += f'<tr><td>v{v} · {p["model"]}<td>#{f["num"]} {detail}<td>{expected}<td>{got}</tr>'
    html += "</table></div><p>Exact match after trimming. Errors count as misses.</p>"
    if role == "admin":
        html += "<details><summary>Compare prompt text</summary><section>"
        for v, template in zip(run["versions"], run["templates"]):
            html += f"<article><strong>v{v}</strong><p>{escape(template)}</p></article>"
        html += "</section></details>"
    return page(role, html + "<h2>Failed cases</h2>" + (
        '<div><table class="failures"><tr><th>Pair<th>Case<th>Expected<th>Received</tr>'
        + failed + "</table></div>" if failed else "None recorded."))
