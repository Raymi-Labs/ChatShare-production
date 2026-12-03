"""Unified preview wizard and authenticated noVNC websocket gateway."""

import asyncio
import contextlib
import json
import re
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .. import (
    admins,
    chrome_transport,
    clock,
    slot_egress,
    slot_mapping,
)
from .. import (
    chrome_imports as imports,
)
from .. import (
    slot_observability as snapshots,
)
from ..export_validation import SESSION
from ..linux_chrome import manual_form
from . import PREFIX, settings, views

router = APIRouter(dependencies=[Depends(views.guard)])
websocket_router = APIRouter()


def owner(request):
    return request.state.admin.admin_id, request.cookies.get(admins.COOKIE, "")


def denied():
    return HTTPException(
        409, "当前状态不能执行。请检查槽位、映射确认和验证结果；凭据不会回显。"
    )


@router.get("/slots")
async def slots_page(request: Request):
    return views.redirect("/fleet?view=vm")


@router.get("/slots/{slot_id}")
async def slot_detail(request: Request, slot_id: str):
    try:
        slot = await views.database().read(lambda c: snapshots.get_on(c, slot_id, clock.now()))
    except ValueError:
        raise HTTPException(404)
    if request.query_params.get("fragment") == "1":
        return HTMLResponse(views.env.get_template("console/slot_card.html").render(
            slot=slot, prefix=PREFIX, csrf=request.state.csrf))
    return views.redirect("/fleet?view=vm&open=" + quote(slot_id, safe=""))


@router.post("/mappings")
async def apply_mapping(request: Request):
    if request.state.form.get("confirmed") != "yes":
        raise denied()
    await views.database().run(lambda c: slot_mapping.apply_on(c, request.state.admin.email, clock.now()))
    return views.redirect("/fleet?view=vm")


@router.post("/mappings/{batch}/{row_id}/undo")
async def undo_mapping(request: Request, batch: str, row_id: int):
    try:
        await views.database().run(lambda c: slot_mapping.undo_on(c, batch, row_id, request.state.admin.email, clock.now()))
    except (ValueError, KeyError):
        raise HTTPException(409, "映射已变更或已撤销，请刷新后查看。")
    return views.redirect("/fleet?view=vm")


@router.post("/slots/{slot_id}/approve-egress")
async def approve_egress(request: Request, slot_id: str):
    f = request.state.form
    try:
        if f.get("confirmed") != "yes":
            raise ValueError("approval_required")
        expected = int(f.get("revision", -1))
        snapshot = await views.database().read(lambda c: snapshots.get_on(c, slot_id, clock.now()))
        if snapshot['stale'] or not snapshot['drift'] or snapshot['revision'] != expected:
            raise ValueError("observation_changed")
        runtime = chrome_transport.route(slot_id)
        runtime['runtime_ready'] = await asyncio.to_thread(chrome_transport.runtime_ready, runtime)
        # Operator-managed candidate; never republish the old route with a new
        # observed identity. Probe only after explicit approval, before the CAS.
        from .. import chrome_worker
        candidate_url = runtime.get('approved_proxy_url', '')
        if not candidate_url:
            raise ValueError('approved_route_required')
        observation = await asyncio.to_thread(chrome_worker.probe_egress, candidate_url)
        runtime.update(exit_ip=observation['exit_ip'], observed_timezone=observation['timezone'])
        def commit(c):
            current = snapshots.get_on(c, slot_id, clock.now())
            if current['stale'] or not current['drift']:
                raise ValueError('observation_changed')
            slot_egress.approve_on(c, slot_id, {}, current, clock.now(),
                actor=request.state.admin.email, confirmed=True, expected_revision=expected,
                relay=candidate_url, runtime=runtime)
        await views.database().run(commit)
    except (ValueError, KeyError):
        raise denied()
    return views.redirect("/fleet?view=vm")


@router.post("/slots/{slot_id}/{action}")
async def slot_action(request: Request, slot_id: str, action: str):
    if action not in ("sync", "probe"):
        raise HTTPException(404)

    def work(c):
        if slot_id != "all":
            snapshots.get_on(c, slot_id, clock.now())
        if slot_id == "all" and action != "sync":
            raise ValueError("invalid_job")
        return snapshots.enqueue_on(
            c, "slot." + action, slot_id, request.state.admin.email, clock.now()
        )

    try:
        job = await views.database().run(work)
    except ValueError:
        raise denied()
    return views.redirect("/jobs/" + job)


@router.get("/imports")
async def wizard(request: Request):
    def read(c):
        targets = [
            dict(r)
            for r in c.execute(
                "SELECT account_id,tier,slot_id,slot_webchat_id,egress_id,slot_state FROM accounts WHERE status='active' AND tier IN ('plus','pro') ORDER BY account_id"
            )
        ]
        for r in targets:
            r["suggested"] = imports.suggest(r["account_id"])
        return targets, snapshots.list_on(c, dict(request.query_params), clock.now())

    targets, slots = await views.database().read(read)
    return await views.page(
        request,
        "import",
        "导入账号",
        "admin_fleet",
        targets=targets,
        slots=slots,
        selected=request.query_params.get("account_id", ""),
        draft=None,
    )


@router.post("/imports")
async def create(request: Request):
    f = request.state.form
    try:
        draft = await views.database().run(
            lambda c: imports.create_on(
                c,
                *owner(request),
                str(f.get("account_id", "")),
                str(f.get("tier", "")),
                str(f.get("slot_id", "")),
                f.get("confirmed") == "yes",
                clock.now(),
                str(f.get("profile_id", "")),
            )
        )
    except (ValueError, KeyError):
        raise denied()
    return views.redirect("/imports/" + draft["id"])


@router.post("/imports/batch")
async def batch_preview(request: Request):
    try:
        rows = json.loads(request.state.form.get("items", "[]"))
    except (ValueError, TypeError):
        raise denied()
    if not isinstance(rows, list) or not 1 <= len(rows) <= 30:
        raise denied()
    results = []
    for item in rows:
        try:
            if not isinstance(item, dict):
                raise ValueError("invalid_item")

            def work(c):
                d = imports.create_on(
                    c,
                    *owner(request),
                    str(item.get("account_id") or ""),
                    str(item.get("tier", "")),
                    str(item.get("slot") or ""),
                    item.get("confirmed") is True,
                    clock.now(),
                )
                if item.get("bundle"):
                    imports.queue_on(
                        c,
                        d["id"],
                        *owner(request),
                        "validate",
                        clock.now(),
                        item["bundle"],
                    )
                slot = snapshots.get_on(c, d["slot_id"], clock.now())
                cookies = (item.get("bundle") or {}).get("cookies", [])
                has_st = isinstance(cookies, list) and any(
                    isinstance(cookie, dict) and isinstance(cookie.get("name"), str)
                    and (cookie["name"] == SESSION or cookie["name"].startswith(SESSION + "."))
                    and bool(cookie.get("value")) for cookie in cookies
                )
                return {
                    "id": d["id"], "ok": True, "account_id": d["account_id"],
                    "tier": d["tier"], "slot_id": d["slot_id"],
                    "exit_ip": slot["exit_ip"], "timezone": slot["proxy_timezone"],
                    "has_st": has_st, "state": "待验证" if item.get("bundle") else "待捕获",
                }

            results.append(await views.database().run(work))
        except (ValueError, KeyError):
            results.append({"ok": False, "error": "条目无效、映射未确认或槽位不可用"})
    return await views.page(
        request, "import_batch", "批量导入预览", "admin_fleet", results=results
    )


@router.get("/imports/{key}")
async def draft_page(request: Request, key: str):
    try:

        def read(c):
            d = imports.get_on(c, key, *owner(request), clock.now())
            return imports.public(d), snapshots.get_on(c, d["slot_id"], clock.now())

        draft, slot = await views.database().read(read)
    except ValueError:
        raise HTTPException(404)
    if request.query_params.get("format") == "json":
        return JSONResponse(draft, headers={"Cache-Control": "no-store"})
    return await views.page(
        request, "import", "导入账号", "admin_fleet", draft=draft, slots=[slot]
    )


@router.post("/imports/{key}/{action}")
async def draft_action(request: Request, key: str, action: str):
    if action not in ("open", "capture", "validate", "commit", "cancel", "vnc-token"):
        raise HTTPException(404)
    f = request.state.form
    try:
        if action == "vnc-token":
            token = await views.database().run(
                lambda c: imports.issue_vnc_on(c, key, *owner(request), clock.now())
            )
            return JSONResponse(
                {"token": token},
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
        if action == "commit":
            aid = await views.database().run(
                lambda c: imports.commit_on(
                    c, key, *owner(request), f.get("confirmed") == "yes", clock.now()
                )
            )
            return views.redirect("/fleet/" + quote(aid, safe=""))
        if action == "cancel":
            await views.database().run(
                lambda c: imports.cancel_on(c, key, *owner(request), clock.now())
            )
            return views.redirect("/fleet")
        bundle = manual_form(f) if action == "validate" else None
        await views.database().run(
            lambda c: imports.queue_on(
                c, key, *owner(request), action, clock.now(), bundle
            )
        )
    except (ValueError, KeyError, TypeError):
        raise denied()
    return views.redirect("/imports/" + key)


@router.get("/imports/{key}/chrome")
async def chrome_frame(request: Request, key: str):
    try:
        row = await views.database().read(
            lambda c: imports.get_on(c, key, *owner(request), clock.now())
        )
        if row["state"] != "browser":
            raise ValueError("browser_unavailable")
    except ValueError:
        raise HTTPException(404)
    # Tokens are fetched by POST inside the authenticated frame, never in URLs.
    html = views.env.get_template("console/chrome.html").render(
        prefix=PREFIX, key=key, csrf=request.state.csrf
    )
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'self'",
        },
    )


@router.get("/imports/{key}/assets/{path:path}")
async def chrome_asset(request: Request, key: str, path: str):
    if not re.fullmatch(r"(core|vendor)/[A-Za-z0-9_./-]+\.js", path) or any(
        p in ("", ".", "..") for p in path.split("/")
    ):
        raise HTTPException(404)
    try:
        row = await views.database().read(
            lambda c: imports.get_on(c, key, *owner(request), clock.now())
        )
        route = await asyncio.to_thread(chrome_transport.route, row["slot_id"])
        body = await chrome_transport.request(
            route, "GET", "/assets/" + path, binary=True
        )
    except ValueError:
        raise HTTPException(503, "Chrome 资源不可用")
    return Response(
        body,
        media_type="text/javascript",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@websocket_router.websocket("/imports/{key}/vnc")
async def vnc(socket: WebSocket, key: str):
    db = views.database()
    sid = socket.cookies.get(admins.COOKIE, "")
    if socket.headers.get("origin") != views.config.public_origin.rstrip("/"):
        await socket.close(code=1008)
        return
    resolved = await db.run(lambda c: settings.resolve_on(c, sid, clock.now()))
    if not resolved:
        await socket.close(code=1008)
        return
    admin_id = resolved[0].admin_id
    await socket.accept()
    connected = False
    try:
        msg = await asyncio.wait_for(socket.receive_text(), 5)
        if len(msg) > 512:
            raise ValueError("vnc_denied")
        token = json.loads(msg).get("token", "")
        row = await db.run(
            lambda c: imports.consume_vnc_on(c, key, admin_id, sid, token, clock.now())
        )
        connected = True
        route = await asyncio.to_thread(chrome_transport.route, row["slot_id"])
        from websockets.asyncio.client import connect

        url = (
            route["base_url"].replace("https://", "wss://").replace("http://", "ws://")
            + "/sessions/"
            + quote(row["chrome_session"], safe="")
            + "/vnc"
        )
        async with connect(
            url,
            additional_headers={"Authorization": "Bearer " + route["api_key"]},
            open_timeout=10,
            max_size=4 * 1024 * 1024,
            proxy=None,
        ) as upstream:

            async def upload():
                while True:
                    message = await socket.receive_bytes()
                    await upstream.send(message)

            async def download():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await socket.send_bytes(message)

            async def live():
                while True:
                    await asyncio.sleep(1)

                    def check(c):
                        session = settings.resolve_on(c, sid, clock.now(), touch=False)
                        d = imports.get_on(c, key, admin_id, sid, clock.now())
                        return (
                            session and d["state"] == "browser" and d["vnc_connected"]
                        )

                    if not await db.read(check):
                        return

            tasks = [asyncio.create_task(f()) for f in (upload, download, live)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (TimeoutError, ValueError, WebSocketDisconnect):
        pass
    except Exception:
        pass  # Transport exception text can contain an internal URL.
    finally:
        if connected:
            await db.run(
                lambda c: c.execute(
                    "UPDATE chrome_imports SET vnc_connected=0 WHERE id=?", (key,)
                )
            )
        else:
            await db.run(
                lambda c: settings.audit_on(
                    c, admin_id, "chrome.access_denied", key, at=clock.now()
                )
            )
        with contextlib.suppress(RuntimeError):
            await socket.close(code=1000)
