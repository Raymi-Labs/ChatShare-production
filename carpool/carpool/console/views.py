"""Console routes: all writes share one Origin + per-session-token dependency."""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)

from .. import accounts, admin, admins, audit, clock, limits
from ..config import settings as config
from ..logging import TRACE, event, log_safe, write_on
from ..render import env
from . import PAGES, PREFIX, batch, health2, logs, queries, settings


def database():
    from ..app import db

    return db


def redirect(path=""):
    return RedirectResponse(PREFIX + path, status_code=303)


async def guard(request: Request):
    now = clock.now()
    login = request.url.path == PREFIX + "/login"
    resolved = await database().run(
        lambda c: settings.resolve_on(c, request.cookies.get(admins.COOKIE, ""), now)
    )
    if not resolved and not login:
        raise HTTPException(303, headers={"Location": PREFIX + "/login"})
    request.state.admin = resolved[0] if resolved else None
    request.state.csrf = (
        resolved[1] if resolved else request.cookies.get("console_login_csrf", "")
    )
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        try:
            length = int(request.headers.get("content-length", "0") or 0)
        except ValueError:
            raise HTTPException(400, "请求长度无效")
        if length > 256000:
            raise HTTPException(413)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 256000:
                raise HTTPException(413)
        request._body = bytes(raw)
        try:
            body = (
                await request.json()
                if "application/json" in request.headers.get("content-type", "")
                else dict(await request.form())
            )
        except (ValueError, TypeError):
            raise HTTPException(400, "表单无效")
        if not isinstance(body, dict):
            raise HTTPException(400, "表单无效")
        request.state.form = body
        if not settings.csrf_valid(
            request.headers.get("origin", ""),
            config.public_origin,
            body.get("_csrf", ""),
            request.state.csrf,
        ):
            await database().run(
                lambda c: write_on(
                    c,
                    [
                        event(
                            "security",
                            "security.csrf",
                            ok=0,
                            error_class="invalid_request",
                        )
                    ],
                )
            )
            raise HTTPException(403, "来源或 CSRF token 无效")


router = APIRouter(dependencies=[Depends(guard)])


@router.get('/logs/status')
async def log_storage_status():
    from ..observability.storage import store_for
    return await asyncio.to_thread(store_for(database()).status)


async def page(request, template, title, active, **data):
    now = clock.now()
    global_data = await database().read(
        lambda c: (
            queries.automation_on(c, now),
            settings.get_on(c, request.state.admin.admin_id),
        )
    )
    context = {
        "request": request,
        "prefix": PREFIX,
        "pages": PAGES,
        "who": request.state.admin,
        "csrf": request.state.csrf,
        "title": title,
        "active": active,
        "now": now,
        "automation": global_data[0],
        "preferences": global_data[1],
        "q": dict(request.query_params),
        "labels": health2.LABELS,
        "actions": batch.ACTIONS,
        **data,
    }
    from zoneinfo import ZoneInfo

    display_env = env.overlay()
    display_env.filters = {
        **env.filters,
        "moment": lambda at: datetime.fromtimestamp(
            at, ZoneInfo(global_data[1]["timezone"])
        ).strftime("%Y-%m-%d %H:%M"),
    }
    response = HTMLResponse(
        display_env.get_template("console/" + template + ".html").render(**context)
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/login")
async def login_page(request: Request):
    if request.state.admin:
        return redirect()
    token = secrets.token_urlsafe(32)
    response = HTMLResponse(
        env.get_template("console/login.html").render(
            prefix=PREFIX, csrf=token, error=request.query_params.get("error", "")
        )
    )
    response.set_cookie(
        "console_login_csrf",
        token,
        httponly=True,
        secure=config.secure_cookies,
        samesite="lax",
        max_age=900,
        path=PREFIX,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/login")
async def login(request: Request):
    form = request.state.form
    now = clock.now()
    # Uvicorn resolves only trusted proxy peers into scope.client. Do not trust
    # arbitrary X-Forwarded-For here or store its legacy digest as a displayed IP.
    ip = request.client.host if request.client else ""
    username = str(form.get("username", ""))[:80]
    password = str(form.get("password", ""))[:200]
    if (
        not limits.limiter.check("admin-login", ip, now).ok
        or not limits.limiter.check("admin-login-user", username, now).ok
    ):
        return redirect("/login?error=登录过于频繁")
    who = await database().run(lambda c: admins.verify_on(c, username, password))
    if not who:
        await database().run(
            lambda c: write_on(c, [event("auth", "admin.login_fail", ok=0)])
        )
        return redirect("/login?error=用户名或密码错误")
    ua = request.headers.get("user-agent", "")[:200]

    def create(c):
        sid = settings.create_session_on(c, who.admin_id, ua, ip, now)
        settings.audit_on(c, who.email, "admin.login", at=now)
        return sid

    sid = await database().run(create)
    response = redirect()
    response.delete_cookie("console_login_csrf", path=PREFIX)
    response.set_cookie(
        admins.COOKIE,
        sid,
        httponly=True,
        secure=config.secure_cookies,
        samesite="lax",
        max_age=settings.ABSOLUTE,
        path="/",
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    await database().run(
        lambda c: admins.session_revoke_on(
            c,
            request.cookies.get(admins.COOKIE, ""),
            request.state.admin.admin_id,
            clock.now(),
        )
    )
    response = redirect("/login")
    response.delete_cookie(admins.COOKIE, path="/")
    return response


@router.get("")
async def overview(request: Request):
    now = clock.now()
    data = await database().read(
        lambda c: (
            queries.overview_on(
                c, now, all_todos=request.query_params.get("todos") == "all"
            ),
            queries.fleet_on(c, {"view": "attention"}, now),
        )
    )
    return await page(
        request, "overview", "总览", "admin", stats=data[0], fleet=data[1]
    )


@router.get("/fleet")
async def fleet(request: Request):
    q = dict(request.query_params)
    q.setdefault("view", "account")
    q.setdefault("layout", "cards")
    try:
        data = await database().read(lambda c: queries.fleet_console_on(c, q, clock.now()))
    except ValueError:
        raise HTTPException(400, "筛选值无效")
    return await page(request, "fleet", "车队", "admin_fleet", **data, q=q)


@router.get("/fleet.csv")
async def fleet_csv(request: Request):
    q = dict(request.query_params)
    condition, args = queries.where(q)
    fields = (
        "account_id",
        "tier",
        "purpose",
        "status",
        "impact",
        "occupants",
        "seat_cap",
        "holds",
        "egress_label",
        "slot_state",
        "checked_at",
    )
    rows = await database().read(
        lambda c: [
            dict(r)
            for r in c.execute(
                queries.BASE + "SELECT * FROM fleet" + condition + " LIMIT 50000", args
            )
        ]
    )
    await database().run(
        lambda c: settings.audit_on(
            c,
            request.state.admin.email,
            "fleet.csv",
            detail=f"count={len(rows)}",
            at=clock.now(),
        )
    )
    return StreamingResponse(
        iter(
            [
                logs.csv_line(fields),
                *(logs.csv_line([r[k] for k in fields]) for r in rows),
            ]
        ),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=fleet.csv"},
    )


@router.post("/fleet/selection")
async def selection(request: Request):
    query = request.state.form.get("query", {})
    if not isinstance(query, dict) or set(query) - queries.FILTERS:
        raise HTTPException(400, "筛选无效")
    rows = await database().read(
        lambda c: queries.fleet_on(c, query, clock.now(), all_ids=True)
    )
    return {"count": len(rows), "rows": rows}


@router.post("/fleet/batch")
async def submit_batch(request: Request):
    f = request.state.form
    who = request.state.admin
    try:
        rows = f.get("rows", [])
        if isinstance(rows, str):
            rows = json.loads(rows)
        if not isinstance(rows, list) or int(f.get("confirmed_count", -1)) != len(rows):
            raise ValueError("确认数量不一致")

        def enqueue(c):
            if f.get("query") is not None:
                current = queries.fleet_on(c, f["query"], clock.now(), all_ids=True)
                if current != rows:
                    raise ValueError("筛选结果已变化，请重新确认精确数量")
            return batch.enqueue_on(
                c,
                who.email,
                str(f["action"]),
                rows,
                str(f.get("value", "")),
                clock.now(),
                admin_id=who.admin_id,
            )

        job = await database().run(enqueue)
    except (ValueError, TypeError, KeyError):
        raise HTTPException(409, "数量、参数或筛选已变化，请重新选择确认")
    return redirect("/jobs/" + job)


@router.get("/fleet/{account_id}/config")
async def account_config(request: Request, account_id: str):
    try:
        data = await database().read(
            lambda c: queries.account_on(c, account_id, clock.now())
        )
    except KeyError:
        raise HTTPException(404)
    return await page(
        request, "config", "高级配置", "admin_fleet", account=data, error=""
    )


@router.post("/fleet/{account_id}/config")
async def save_config(request: Request, account_id: str):
    f = request.state.form
    who = request.state.admin
    try:
        revision = int(f["revision"])
        tier = str(f["tier"])
        purpose = str(f["purpose"])
        batch.validate("tier", tier)
        batch.validate("purpose", purpose)
        until = int(f.get("maintenance_until", 0))
        tags = [t.strip() for t in str(f.get("tags", "")).split(",") if t.strip()]
        if len(tags) > 20 or any(len(t) > 40 or log_safe(t) != t for t in tags):
            raise ValueError("tags：标签无效")
        replace = f.get("replace_credentials") == "yes"
        if replace or f.get('replace_slot') == 'yes' or 'egress_id' in f:
            raise ValueError('请通过统一导入向导更新凭据和槽位')
        jar = json.loads(f.get("jar") or "{}") if replace else {}
        if not isinstance(jar, dict) or any(
            type(k) != str or type(v) != str for k, v in jar.items()
        ):
            raise ValueError("jar：需要键值字符串对象")

        def save(c):
            current = accounts.get_on(c, account_id)
            batch.require_classification(current, tier, purpose)
            if (
                c.execute(
                    "UPDATE accounts SET revision=revision+1,updated_at=? WHERE account_id=? AND revision=?",
                    (clock.now(), account_id, revision),
                ).rowcount
                != 1
            ):
                raise ValueError("revision：账号已被修改，请刷新")
            c.execute(
                "UPDATE accounts SET tier=?,purpose=?,maintenance_until=?,tags=?,serving_revision=serving_revision+1 WHERE account_id=?",
                (
                    tier,
                    purpose,
                    until,
                    json.dumps(tags, ensure_ascii=False),
                    account_id,
                ),
            )
            previous = (
                c.execute(
                    "SELECT egress_id FROM accounts WHERE account_id=?", (account_id,)
                ).fetchone()[0]
                or ""
            )
            egress = str(f.get("egress_id", previous))
            if egress != previous:
                from .actions import require_reviewfix

                require_reviewfix(c)
                if not c.execute(
                    "SELECT 1 FROM egress WHERE egress_id=? AND state='active'",
                    (egress,),
                ).fetchone():
                    raise ValueError("egress_id")
                admin.set_account_egress_on(
                    c, account_id, egress, who.email, clock.now()
                )
            if f.get("replace_slot") == "yes":
                from .actions import bind_slot_on

                bind_slot_on(c, account_id, f, who.email, clock.now())
            if replace:
                # Entire credential version replacement, never read/merge old jar.
                accounts.put_credentials_on(
                    c,
                    account_id,
                    session_token=str(f.get("session_token", "")),
                    access_token=str(f.get("access_token", "")),
                    jar=jar,
                    user_agent=str(f.get("user_agent", "")),
                    originator=str(f.get("originator", "")),
                    at=clock.now(),
                )
            settings.audit_on(
                c, who.email, "account.config", account_id, at=clock.now()
            )

        await database().run(save)
    except (ValueError, TypeError, KeyError):
        data = await database().read(
            lambda c: queries.account_on(c, account_id, clock.now())
        )
        response = await page(
            request,
            "config",
            "高级配置",
            "admin_fleet",
            account=data,
            error="保存失败：检查字段格式与版本，凭据不会回显。",
        )
        response.status_code = 409
        return response
    return redirect("/fleet/" + quote(account_id, safe=""))


@router.get("/fleet/{account_id}")
async def account(request: Request, account_id: str):
    try:
        data = await database().read(
            lambda c: queries.account_on(c, account_id, clock.now())
        )
    except KeyError:
        raise HTTPException(404)
    if request.query_params.get("fragment") == "1":
        return HTMLResponse(
            env.get_template("console/account_content.html").render(
                account=data, prefix=PREFIX, labels=health2.LABELS, csrf=request.state.csrf
            )
        )
    return await page(request, "account", "账号详情", "admin_fleet", account=data)


@router.get("/health")
async def health(request: Request):
    query = dict(request.query_params)

    def read(c):
        return queries.fleet_on(c, query, clock.now()), [
            dict(r)
            for r in c.execute(
                queries.BASE
                + "SELECT business_state,COUNT(*) n FROM fleet GROUP BY business_state"
            )
        ]

    data = await database().read(read)
    return await page(
        request, "health", "健康", "admin_health", fleet=data[0], counts=data[1]
    )


@router.get("/jobs")
async def jobs_page(request: Request):
    q = request.query_params
    condition = []
    args = []
    for key in ("kind", "state", "created_by"):
        if q.get(key):
            condition.append(key + "=?")
            args.append(q[key])
    try:
        for key, op in (("since", ">="), ("until", "<=")):
            if q.get(key):
                condition.append("created_at" + op + "?")
                args.append(int(q[key]))
    except ValueError:
        raise HTTPException(400, "任务时间范围无效")
    sql = (
        "SELECT * FROM jobs"
        + (" WHERE " + " AND ".join(condition) if condition else "")
        + " ORDER BY created_at DESC LIMIT 100"
    )
    data = await database().read(
        lambda c: (
            [dict(r) for r in c.execute(sql, args)],
            [
                dict(r)
                for r in c.execute(
                    "SELECT id,account_id,kind,state,created_at FROM slot_jobs ORDER BY id DESC LIMIT 30"
                )
            ],
        )
    )
    return await page(
        request, "jobs", "任务", "admin_jobs", rows=data[0], legacy=data[1]
    )


@router.get("/jobs/{job_id}")
async def job_page(request: Request, job_id: str):
    data = await database().read(
        lambda c: (
            c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone(),
            [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM job_items WHERE job_id=? ORDER BY idx", (job_id,)
                )
            ],
        )
    )
    if not data[0]:
        raise HTTPException(404)
    return await page(
        request, "job", "任务详情", "admin_jobs", job=dict(data[0]), items=data[1]
    )


@router.post("/jobs/{job_id}/{action}")
async def job_action(request: Request, job_id: str, action: str):
    who = request.state.admin
    try:
        if action == "cancel":
            await database().run(
                lambda c: batch.cancel_on(c, job_id, who.email, clock.now())
            )
        elif action == "retry":
            job_id = await database().run(
                lambda c: batch.retry_on(
                    c, job_id, who.email, who.admin_id, clock.now()
                )
            )
        else:
            raise HTTPException(404)
    except ValueError:
        raise HTTPException(409, "当前任务没有可重试的失败项")
    return redirect("/jobs/" + job_id)


@router.post("/todos/{item_id}/close")
async def close_todo(request: Request, item_id: int):
    f = request.state.form
    state = f.get("state")
    reason = f.get("reason", "")
    now = clock.now()
    if state not in ("done", "ignored") or (
        state == "ignored" and reason not in ("已迁移", "已知问题", "观察中", "其他")
    ):
        raise HTTPException(400, "请选择忽略原因")

    def close(c):
        c.execute(
            "UPDATE ops_queue SET state=?,reason=?,closed_at=?,closed_by=?,ignored_until=? WHERE id=? AND state='open'",
            (
                state,
                reason,
                now,
                request.state.admin.email,
                now + 7 * 86400 if state == "ignored" else 0,
                item_id,
            ),
        )
        settings.audit_on(
            c, request.state.admin.email, "ops.close", str(item_id), reason, now
        )

    await database().run(close)
    return redirect()


@router.get("/trade")
async def trade(request: Request):
    try:
        data = await database().read(
            lambda c: queries.trade_on(c, dict(request.query_params))
        )
    except ValueError:
        raise HTTPException(400, "交易筛选无效")
    return await page(request, "trade", "交易与权益", "admin_trade", rows=data)


@router.get("/search")
async def search(request: Request):
    data = await database().read(
        lambda c: queries.search_on(c, request.query_params.get("q", ""))
    )
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/logs")
async def log_page(request: Request):
    q = dict(request.query_params)
    now = clock.now()
    pref = await database().read(
        lambda c: settings.get_on(c, request.state.admin.admin_id)
    )
    q.setdefault("window", "1h" if q.get("view") == "slow" else pref["log_window"])
    try:
        data = await database().read(
            lambda c: (
                logs.events_on(c, q, now),
                logs.audits_on(c, q, now),
                logs.chart_on(c, now, q.get("window", "24h")),
                [
                    dict(r)
                    for r in c.execute(
                        "SELECT name,query_json FROM saved_views WHERE admin_id=? AND page='logs'",
                        (request.state.admin.admin_id,),
                    )
                ],
            )
        )
    except ValueError:
        raise HTTPException(400, "日志筛选无效")
    return await page(
        request,
        "logs",
        "日志与审计",
        "admin_logs",
        rows=data[0],
        audits=data[1],
        charts=data[2],
        saved=data[3],
        q=q,
    )


@router.get("/logs/stream")
async def stream(request: Request):
    q = dict(request.query_params)
    q.pop("before", None)
    q.setdefault("window", "15m")
    q["after"] = request.headers.get("last-event-id") or q.get("after", "0")
    try:
        logs.where(q, clock.now())
    except ValueError:
        raise HTTPException(400)

    async def events():
        while not await request.is_disconnected():
            session = await database().run(
                lambda c: settings.resolve_on(
                    c, request.cookies.get(admins.COOKIE, ""), clock.now(), touch=False
                )
            )
            if not session:
                return
            rows = await database().read(
                lambda c: logs.events_on(c, q, clock.now(), 200, True)
            )
            for row in rows:
                q["after"] = str(row["id"])
                yield f"id: {row['id']}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
            yield ": heartbeat\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/logs.csv")
async def export_logs(request: Request):
    q = dict(request.query_params)
    now = clock.now()
    try:
        logs.where(q, now)
    except ValueError:
        raise HTTPException(400)
    await database().run(
        lambda c: settings.audit_on(c, request.state.admin.email, "logs.csv", at=now)
    )
    fields = (
        "at",
        "source",
        "category",
        "event",
        "ok",
        "error_class",
        "status",
        "upstream_status",
        "duration_ms",
        "email",
        "ip",
        "account_id",
        "seat",
        "trace_id",
        "request_id",
        "detail",
    )

    async def generate():
        yield logs.csv_line(fields)
        count = 0
        while count < 50000:
            rows = await database().read(
                lambda c: logs.events_on(c, q, now, min(200, 50000 - count))
            )
            if not rows:
                break
            for row in rows:
                yield logs.csv_line([row[k] for k in fields])
            count += len(rows)
            q["before"] = str(rows[-1]["id"])

    return StreamingResponse(
        generate(),
        media_type="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=events.csv",
            "Cache-Control": "no-store",
        },
    )


@router.get("/logs/{trace_id}")
async def trace_page(request: Request, trace_id: str):
    if not TRACE.fullmatch(trace_id):
        raise HTTPException(404)
    data = await database().read(lambda c: logs.trace_on(c, trace_id))
    return await page(
        request,
        "trace",
        "链路详情",
        "admin_logs",
        trace=trace_id,
        events=data["events"],
        spans=data["spans"],
    )


@router.post("/views")
async def save_view(request: Request):
    f = request.state.form
    name = str(f.get("name", "")).strip()[:60]
    target = f.get("page")
    query = f.get("query", {})
    if isinstance(query, str):
        try:
            query = json.loads(query)
        except ValueError:
            raise HTTPException(400)
    allowed = queries.FILTERS if target == "fleet" else logs.FILTER_KEYS
    if (
        target not in ("fleet", "logs")
        or not name
        or not isinstance(query, dict)
        or set(query) - allowed
        or any(type(v) not in (str, int) for v in query.values())
    ):
        raise HTTPException(400)
    if any(len(str(v)) > 300 or log_safe(v) != str(v) for v in query.values()):
        raise HTTPException(400)
    await database().run(
        lambda c: c.execute(
            """INSERT INTO saved_views(admin_id,page,name,query_json,created_at)
       VALUES (?,?,?,?,?) ON CONFLICT(admin_id,page,name) DO UPDATE SET query_json=excluded.query_json""",
            (
                request.state.admin.admin_id,
                target,
                name,
                json.dumps(query),
                clock.now(),
            ),
        )
    )
    return redirect("/" + target)


@router.get("/settings")
async def settings_page(request: Request):
    who = request.state.admin
    data = await database().read(
        lambda c: (
            [
                dict(r)
                for r in c.execute(
                    "SELECT username,role,status,last_login_at FROM admins"
                )
            ],
            [
                dict(r)
                for r in c.execute(
                    "SELECT user_agent,ip_digest,created_at,last_seen,expires_at FROM admin_sessions WHERE admin_id=? AND revoked_at=0 AND expires_at>?",
                    (who.admin_id, clock.now()),
                )
            ],
        )
    )
    return await page(
        request,
        "settings",
        "设置",
        "admin_settings",
        admin_list=data[0],
        session_list=data[1],
    )


@router.post("/settings")
async def save_settings(request: Request):
    f = request.state.form
    try:
        value = f.get("value")
        value = json.loads(value) if isinstance(value, str) else value
        await database().run(
            lambda c: settings.save_on(
                c,
                request.state.admin.admin_id,
                str(f["key"]),
                value,
                request.state.admin.email,
                clock.now(),
            )
        )
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "设置键、类型或值无效")
    return redirect("/settings")


@router.post("/settings/password")
async def password(request: Request):
    who = request.state.admin
    f = request.state.form
    if not await database().run(
        lambda c: admins.verify_on(c, who.username, str(f.get("current_password", "")))
    ):
        raise HTTPException(400, "当前密码不正确")
    try:

        def change(c):
            admins.set_password_on(
                c, who.admin_id, str(f.get("password", "")), clock.now()
            )
            settings.audit_on(c, who.email, "admin.password", at=clock.now())

        await database().run(change)
    except ValueError:
        raise HTTPException(400, "新密码至少 8 位")
    response = redirect("/login")
    response.delete_cookie(admins.COOKIE, path="/")
    return response


@router.post("/settings/revoke")
async def revoke(request: Request):
    who = request.state.admin
    sid = request.cookies.get(admins.COOKIE, "")

    def update(c):
        c.execute(
            "UPDATE admin_sessions SET revoked_at=? WHERE admin_id=? AND sid<>? AND revoked_at=0",
            (clock.now(), who.admin_id, sid),
        )
        settings.audit_on(c, who.email, "admin.revoke_others", at=clock.now())

    await database().run(update)
    return redirect("/settings")


# Isolated aliases prove switching semantics without modifying existing /admin.
@router.get("/pool")
async def old_pool(request: Request):
    return redirect(
        "/fleet"
        + (
            "?open=" + quote(request.query_params["acc"], safe="")
            if request.query_params.get("acc")
            else ""
        )
    )


@router.get("/egress")
async def old_egress(request: Request):
    return redirect("/fleet?view=egress")


@router.get("/orders")
async def old_orders(request: Request):
    return redirect("/trade?tab=orders")


@router.get("/users")
async def old_users(request: Request):
    return redirect("/trade?tab=users")


@router.get("/audit")
async def old_audit(request: Request):
    return redirect("/logs?tab=audit")


@router.get("/ops")
async def old_ops(request: Request):
    return redirect()


@router.post("/egress/config")
async def egress_config(request: Request):
    from .actions import egress_on

    try:
        await database().run(
            lambda c: egress_on(
                c, request.state.admin.email, request.state.form, clock.now()
            )
        )
    except (ValueError, KeyError):
        raise HTTPException(409, "出口参数无效，或操作需要 review-fix 基础设施")
    return redirect("/fleet?view=egress")


@router.get("/trade/users/{user_id}")
async def trade_user(request: Request, user_id: str):
    def read(c):
        person = c.execute(
            "SELECT user_id,email,status,created_at FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        ents = [
            dict(r)
            for r in c.execute(
                """SELECT e.entitlement_id,e.tier,e.seats,e.state,e.ends_at,
          b.account_id,b.seat FROM entitlements e LEFT JOIN seat_bindings b ON b.entitlement_id=e.entitlement_id
          AND b.state IN ('active','retained') WHERE e.user_id=?""",
                (user_id,),
            )
        ]
        orders_ = [
            dict(r)
            for r in c.execute(
                "SELECT order_id,amount_minor,status,created_at FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 50",
                (user_id,),
            )
        ]
        return dict(person) if person else None, ents, orders_

    data = await database().read(read)
    if not data[0]:
        raise HTTPException(404)
    return await page(
        request,
        "user",
        "用户详情",
        "admin_trade",
        person=data[0],
        entitlements=data[1],
        orders=data[2],
    )


@router.post("/trade/users/{user_id}/{action}")
async def trade_user_action(request: Request, user_id: str, action: str):
    from .actions import user_action_on

    try:
        await database().run(
            lambda c: user_action_on(
                c, user_id, action, request.state.admin.email, clock.now()
            )
        )
    except (ValueError, KeyError):
        raise HTTPException(409, "操作需要已合并的 review-fix 基础设施")
    return redirect("/trade/users/" + quote(user_id, safe=""))


@router.get("/trade/orders/{order_id}")
async def trade_order(request: Request, order_id: str):
    def read(c):
        row = c.execute(
            """SELECT o.order_id,o.user_id,u.email,o.offer_id,o.amount_minor,o.status,o.provider,
           o.provider_txn,o.created_at,o.paid_at,o.refunded_at,o.hold_account_id FROM orders o
           JOIN users u USING(user_id) WHERE order_id=?""",
            (order_id,),
        ).fetchone()
        return dict(row) if row else None, [
            dict(r) for r in audit.for_target_on(c, order_id)
        ]

    data = await database().read(read)
    if not data[0]:
        raise HTTPException(404)
    return await page(
        request, "order", "订单详情", "admin_trade", order=data[0], timeline=data[1]
    )


@router.post("/trade/orders/{order_id}/refund")
async def trade_refund(request: Request, order_id: str):
    from .actions import refund_on

    if request.state.form.get("channel_refunded") != "yes":
        raise HTTPException(400, "请先在渠道后台完成退款")
    try:
        await database().run(
            lambda c: refund_on(c, order_id, request.state.admin.email, clock.now())
        )
    except ValueError:
        raise HTTPException(409, "退款记账需要 review-fix，或该订单不能自动退款")
    return redirect("/trade/orders/" + quote(order_id, safe=""))


@router.post("/trade/entitlements/{entitlement_id}/compensate")
async def trade_compensate(request: Request, entitlement_id: str):
    from .actions import compensate_on

    f = request.state.form
    try:
        await database().run(
            lambda c: compensate_on(
                c,
                entitlement_id,
                int(f.get("hours", 0)) * 3600,
                str(f.get("reason", "")),
                request.state.admin.email,
                clock.now(),
            )
        )
    except (ValueError, KeyError):
        raise HTTPException(400, "补时需要有效时长与理由")
    return redirect("/trade?tab=entitlements")


@router.post("/settings/silence")
async def add_silence(request: Request):
    f = request.state.form
    try:
        if f.get("kind") not in ("account_id", "tag"):
            raise ValueError()
        until = int(
            datetime.fromisoformat(str(f["until"]))
            .replace(tzinfo=clock.BEIJING)
            .timestamp()
        )
        if until <= clock.now():
            raise ValueError()
        who = request.state.admin

        def save(c):
            rules = settings.get_on(c, who.admin_id)["silences"]
            rules.append({str(f["kind"]): str(f["target"]), "until": until})
            settings.save_on(c, who.admin_id, "silences", rules, who.email, clock.now())

        await database().run(save)
    except (ValueError, KeyError):
        raise HTTPException(400, "静默对象或时间无效")
    return redirect("/settings")
