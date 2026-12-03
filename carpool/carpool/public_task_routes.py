"""Authenticated recovery inventory and explicit abandonment of pre-restart unknowns."""
from urllib.parse import urlencode
from datetime import datetime, timezone
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from . import clock, csrf, admins, public_benefit as pb


def install(app, db, templates, authenticate, protect):
    @app.get('/admin/tasks')
    async def tasks(request: Request, after_at: int = -1, after_id: str = ''):
        await authenticate(request)
        if after_at < -1 or len(after_id) > 128:
            raise HTTPException(422)
        at = clock.now()
        rows = await db.read(lambda c: pb.task_recovery_rows_on(c, at, after=(after_at,after_id)))
        for row in rows:
            row['started_display'] = datetime.fromtimestamp(row['started_at'], timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        observer = await db.read(lambda c: pb.recovery_observer_on(c,at))
        next_url = '/admin/tasks?' + urlencode({'after_at':rows[-1]['started_at'],
            'after_id':rows[-1]['task_id']}) if len(rows) == 100 else ''
        return HTMLResponse(templates.get_template('public_tasks.html').render(
            tasks=rows, observer=observer, next_url=next_url,
            csrf_token=csrf.token_for(request.cookies.get(admins.COOKIE,''))))

    @app.post('/admin/tasks/{task_id}/abandon')
    async def abandon(request: Request, task_id: str):
        who = await authenticate(request)
        form = await protect(request)
        if form.get('confirm') != 'abandon_unknown':
            raise HTTPException(422, '请明确确认上游状态未知，仍放弃本地跟踪。')
        try:
            started_at = int(str(form.get('started_at','')))
        except ValueError:
            raise HTTPException(422)
        try:
            await db.run(lambda c: pb.abandon_unknown_on(c,task_id,started_at,who.email,
                str(form.get('reason','')),clock.now()))
        except pb.Denied as exc:
            raise HTTPException(409,str(exc))
        return RedirectResponse('/admin/tasks',status_code=303)
