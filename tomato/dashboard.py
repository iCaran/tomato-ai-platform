import secrets
from html import escape
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic

router = APIRouter(prefix="/dashboard")
WINDOWS = {"1h": "1 hour", "24h": "24 hours", "7d": "7 days", "all": "All time"}
RECENT = " FROM (SELECT * FROM traces ORDER BY at DESC, id DESC LIMIT 100) traces"
SUMMARY = """
    SELECT count(*) requests, percentile_cont(.5) WITHIN GROUP (ORDER BY latency_ms) p50,
           percentile_cont(.95) WITHIN GROUP (ORDER BY latency_ms) p95,
           count(*) FILTER (WHERE server_error) errors,
           count(*) FILTER (WHERE status BETWEEN 400 AND 499 AND NOT server_error) rejected,
           count(*) FILTER (WHERE detail->>'cache' = 'hit') hits,
           count(*) FILTER (WHERE detail->>'cache' IN ('hit','miss')) lookups
    FROM (SELECT status, latency_ms, detail, CASE
        WHEN status BETWEEN 500 AND 599 OR detail->>'outcome' = 'interrupted' THEN true
        -- Provider selection precedes budget checks. Upstream 4xx settle at zero tokens.
        WHEN status IN (400, 413, 422, 429) AND detail->>'outcome' <> 'blocked' THEN
            coalesce((SELECT NOT u.reserved AND u.prompt_tokens = 0 AND u.completion_tokens = 0
                      FROM request_usage u
                      WHERE u.team_id = traces.team_id AND u.trace_id = traces.id
                      ORDER BY u.id DESC LIMIT 1), false)
        ELSE false END AS server_error
        {source}) classified
"""


def login(request: Request, credentials=Depends(HTTPBasic(auto_error=False))):
    state = request.app.state
    demo = getattr(state, "dashboard_demo_password", None)
    admin = getattr(state, "dashboard_admin_password", None)
    if credentials:
        role = credentials.username
        expected = {"demo": demo, "admin": admin if admin != demo else None}.get(role)
        if expected and expected.strip() and secrets.compare_digest(
                expected.encode(), credentials.password.encode()):
            return role
    raise HTTPException(401, "Dashboard login required", headers={"WWW-Authenticate": 'Basic realm="Tomato"'})


def page(role, content):
    return HTMLResponse(f"""<!doctype html><html lang=en><meta charset=utf-8>
    <meta name=viewport content="width=device-width,initial-scale=1">
    <title>Tomato · Gateway</title><style>
    *{{box-sizing:border-box}}body{{margin:auto;padding:3vw;max-width:1220px;background:#f6f6f2;
    color:#202e29;font:15px/1.55 system-ui}}header,section{{display:flex;gap:14px;flex-wrap:wrap}}
    header{{justify-content:space-between;align-items:center;border-bottom:1px solid #ccc;padding-bottom:18px}}
    header a{{font-size:22px;font-weight:800;color:#c53520;text-decoration:none}}
    h1{{letter-spacing:-1px}}h2{{margin-top:32px;font-size:19px}}article,div,dl{{background:white;
    border:1px solid #dedfd9;border-radius:12px;overflow:auto}}article{{flex:1 1 150px;padding:16px}}
    b{{display:block;font-size:26px}}small,dt,th{{color:#596860}}table{{width:100%;white-space:nowrap;
    border-collapse:collapse;text-align:left;font-variant-numeric:tabular-nums}}td,th{{padding:12px 16px;
    border-bottom:1px solid #eee}}a,.ok{{color:#00654f}}strong{{color:#b43822}}
    dl{{padding:20px;display:grid;grid-template-columns:30% 70%;gap:10px 0}}dd{{overflow-wrap:anywhere;margin:0}}
    select{{padding:7px;border:1px solid #ccc;border-radius:6px;margin:0 6px}}
    form{{margin-bottom:16px}}
    button{{background:#00654f;color:white;padding:8px 14px;border:0;border-radius:6px;cursor:pointer}}
    summary{{color:#00654f;cursor:pointer;margin:12px 0}}details article{{flex-basis:300px}}
    details p,.failures td{{white-space:pre-wrap;overflow-wrap:anywhere;vertical-align:top}}
    .failures td{{min-width:140px}}.failures td:nth-child(2){{min-width:260px}}
    </style><header><a href="/dashboard">● Tomato</a><a href="/dashboard/runs">Evaluations</a><span>Gateway &nbsp; / &nbsp; {role}</span></header>
    {content}</html>""",
    headers={"Cache-Control": "private, no-store", "Content-Security-Policy":
             "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"})


def team(row):
    return f"Team {row['team_id']}" if row["team_id"] else "Unauthenticated"


def rate(n, total):
    return f"{100*n/total:.1f}%" if total else "—"


@router.get("")
async def dashboard(request: Request, window: Literal["1h", "24h", "7d", "all"] = "7d", role=Depends(login)):
    label = WINDOWS[window]
    source = " FROM traces"
    if window != "all":
        source += f" WHERE at >= now() - interval '{label}'"
        label = "Last " + label
    notice = ""
    async with request.app.state.db.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
        stats = await db.fetchrow(SUMMARY.format(source=source))
        if not stats["requests"] and window != "all":
            source = RECENT
            stats = await db.fetchrow(SUMMARY.format(source=source))
            if stats["requests"]:
                label = "Most recent requests"
                notice = f"<p>No traffic in the last {WINDOWS[window]}. Showing up to 100 most recent requests.</p>"
        teams = await db.fetch("""SELECT team_id, count(*) requests, sum(cost_inr) spend,
                                bool_or(reserved) held""" + source + " GROUP BY team_id ORDER BY spend DESC")
        rows = await db.fetch("SELECT id, at, team_id, detail, latency_ms, status, cost_inr" +
                              source + " ORDER BY at DESC, id DESC LIMIT $1", 100 if source == RECENT else 50)
    cards = [("Requests", stats["requests"], label)]
    for key in ("p50", "p95"):
        value = stats[key]
        cards.append((key + " latency", f"{value:,.1f} ms" if value is not None else "—", "End to end"))
    cards.extend([("Server error rate", rate(stats["errors"], stats["requests"]), f'{stats["errors"]} failures'),
                  ("Rejected by policy", rate(stats["rejected"], stats["requests"]), f'{stats["rejected"]} requests'),
                  ("Cache hit rate", rate(stats["hits"], stats["lookups"]), f'{stats["lookups"]} lookups')])
    options = "".join(f'<option value="{key}"{" selected" if key == window else ""}>{title}</option>'
                      for key, title in WINDOWS.items())
    html = f"""<h1>{label}</h1><form method="get"><label>Window <select name="window">{options}</select></label>
               <button>Apply</button></form>{notice}<section>""" + "".join(
        f"<article>{title}<b>{value}</b><small>{note}</small></article>" for title,value,note in cards)
    html += """</section><h2>Spend by team</h2><div><table><tr><th>Team<th>Requests<th>INR including holds</tr>"""
    for row in teams:
        html += f"""<tr><td>{team(row)}<td>{row['requests']}<td>₹{row['spend']:.6f}
                    {' · held funds' if row['held'] else ''}</tr>"""
    html += """</table></div><h2>Recent traces</h2><div><table><tr><th>Trace<th>UTC<th>Team<th>Outcome
               <th>Provider<th>Cache<th>Latency<th>INR</tr>"""
    for row in rows:
        d = row["detail"]
        html += f"""<tr><td><a href="/dashboard/{row['id']}">{str(row['id'])[:8]}</a>
        <td>{row['at']:%Y-%m-%d %H:%M:%S}<td>{team(row)}<td><strong class="{'ok' if d['outcome']=='ok' else ''}">
        {row['status']} · {escape(d['outcome'])}</strong><td>{escape(d['provider']) or '—'}
        {' · fallback' if d['fallback'] else ''}<td>{escape(d['cache'])}
        <td>{row['latency_ms']:,.1f} ms<td>₹{row['cost_inr']:.6f}</tr>"""
    return page(role, html + "</table></div>" + ("" if rows else "<p>No traces yet.</p>"))


@router.get("/{trace_id}")
async def detail(trace_id: UUID, request: Request, role=Depends(login)):
    row = await request.app.state.db.fetchrow("SELECT * FROM traces WHERE id=$1", trace_id)
    if not row:
        raise HTTPException(404, "Trace not found")
    d = row["detail"]
    fields = {"Trace ID": trace_id, "Started": row["at"], "Team": team(row),
              "HTTP status": row["status"], "Outcome": d["outcome"], "Latency": f'{row["latency_ms"]} ms',
              "Provider": d["provider"], "Model": d["model"], "Streaming": d["streaming"],
              "Cache": d["cache"], "Fallback": d["fallback"], "Tokens": row["tokens"],
              "INR": format(row["cost_inr"], "f"), "Includes hold": row["reserved"]}
    if role == "admin":
        fields.update({"Route": d["route"], "Prompt characters": d.get("prompt_length"),
                       "Prompt SHA-256": d.get("prompt_sha256")})
    items = "".join(f"<dt>{k}</dt><dd>{escape(str(v)) if v not in ('',None) else '—'}</dd>"
                    for k,v in fields.items())
    return page(role, f'<h1>Trace details</h1><dl>{items}</dl><a href="/dashboard">All traces</a>')
