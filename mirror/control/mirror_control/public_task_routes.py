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
        abandoned = await db.read(lambda c: [dict(r) for r in c.execute("SELECT t.task_id,t.kind,r.released_at,r.reason,r.late_terminal FROM pb_task_recovery r JOIN pb_tasks t USING(task_id) WHERE r.outcome='abandoned_unknown' ORDER BY r.released_at DESC LIMIT 50")])
        reason_labels={'unobserved':'等待核验','unproven':'尚无明确终态','progress':'已读取任务进展','not_found':'上游资源不可访问','rate_limited':'上游读取限流','auth_unavailable':'凭据待修复','network_unavailable':'网络或上游查询失败','ownership_unavailable':'归属待核验','account_unavailable':'账号暂不可用'}
        for item in abandoned:
            item['reason']=reason_labels.get(item['reason'],'等待核验')
        for row in rows:
            if row['recovery_status'].startswith('失联核验 · '):
                row['recovery_status']='失联核验 · '+reason_labels.get(row['recovery_status'].split(' · ',1)[1],'等待核验')
            row['deadline_display'] = datetime.fromtimestamp(row['deadline_at'], timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') if row['deadline_at'] else ''
        observer = await db.read(lambda c: pb.recovery_observer_on(c,at))
        next_url = '/admin/tasks?' + urlencode({'after_at':rows[-1]['started_at'],
            'after_id':rows[-1]['task_id']}) if len(rows) == 100 else ''
        return HTMLResponse(templates.get_template('public_tasks.html').render(
            tasks=rows, abandoned=abandoned, observer=observer, next_url=next_url,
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
