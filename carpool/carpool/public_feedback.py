"""Anonymous private feedback; images live transactionally with their tickets."""
import asyncio
import hashlib
import hmac
import io
import re
import secrets
import warnings

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from PIL import Image, UnidentifiedImageError

from . import admins, audit, clock, csrf, feedback_markers, limits
from . import public_benefit as pb

MAX_BODY = 10 * 1024 * 1024
MAX_IMAGE = 3 * 1024 * 1024
MAX_PIXELS = 12_000_000
MAX_CONTACT = 128
CONTACT_RETENTION = 30 * 86400
STATES = {'new':'未处理','working':'处理中','resolved':'已解决'}


def contact_value(raw):
    """Optional contact: one line, bounded, never required."""
    value=' '.join(str(raw or '').split())
    if len(value)>MAX_CONTACT:raise ValueError('联系方式最多 %d 字' % MAX_CONTACT)
    return value


def snapshot_on(c,visitor,at,ua=''):
    """Diagnostic context at submission. Account tail and states only; no content."""
    leases=[dict(r) for r in c.execute('SELECT account_id,tier,created_at,released_at,release_reason FROM pb_leases '
        'WHERE visitor_hash=? ORDER BY created_at DESC LIMIT 3',(visitor,))]
    parts=[]
    for lease in leases:
        health=c.execute('SELECT state FROM account_health WHERE account_id=?',(lease['account_id'],)).fetchone()
        parts.append('{}:..{}:{}:{}:{}'.format(lease['tier'],lease['account_id'][-6:],
            'open' if lease['released_at'] is None else (lease['release_reason'] or 'released'),
            at-lease['created_at'],health[0] if health else 'unchecked'))
    browser=('mac' if 'Mac OS X' in ua else 'win' if 'Windows' in ua else 'android' if 'Android' in ua
             else 'ios' if ('iPhone' in ua or 'iPad' in ua) else 'linux' if 'Linux' in ua else 'other')
    engine='chrome' if 'Chrome/' in ua else 'firefox' if 'Firefox/' in ua else 'safari' if 'Safari/' in ua else 'other'
    return 'leases={};os={};browser={}'.format('|'.join(parts) or 'none',browser,engine)


def clear_contacts_on(c,at):
    """Erase contact values 30 days after a ticket was resolved; audit without the value."""
    rows=[r[0] for r in c.execute("SELECT id FROM pb_feedback WHERE contact<>'' AND status='resolved' "
                                  'AND resolved_at IS NOT NULL AND resolved_at<=?',(at-CONTACT_RETENTION,))]
    for ticket in rows:
        c.execute("UPDATE pb_feedback SET contact='' WHERE id=?",(ticket,))
        audit.record_on(c,'system','feedback.contact_cleared',ticket,'retention 30d',at)
    return len(rows)


def image_bytes(raw):
    if not raw or len(raw)>MAX_IMAGE:raise ValueError('每张截图不得超过 3 MiB')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in ('PNG','JPEG','WEBP') or getattr(image,'n_frames',1)!=1:
                    raise ValueError('仅支持静态 PNG、JPEG 或 WebP 截图')
                if image.width*image.height>MAX_PIXELS:raise ValueError('截图尺寸过大，请缩小后重试')
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                # Re-encode pixels only: remove EXIF, embedded metadata and appended content.
                output=io.BytesIO();image.convert('RGB').save(output,'JPEG',quality=88)
                result=output.getvalue()
                if len(result)>MAX_IMAGE:raise ValueError('截图处理后仍过大，请缩小后重试')
                return 'image/jpeg',result
    except (UnidentifiedImageError,OSError,SyntaxError,Image.DecompressionBombError,Image.DecompressionBombWarning):
        raise ValueError('图片无效，请选择完整的 PNG、JPEG 或 WebP 截图') from None


def create_on(c,visitor,key,description,images,at,contact='',ua=''):
    old=c.execute('SELECT id FROM pb_feedback WHERE visitor_hash=? AND request_key=?',(visitor,key)).fetchone()
    if old:return old[0]
    if c.execute('SELECT COUNT(*) FROM pb_feedback WHERE visitor_hash=? AND created_at>?',(visitor,at-3600)).fetchone()[0]>=5:
        raise HTTPException(429,'每小时最多提交 5 条反馈，请稍后再试')
    ticket='FB-'+secrets.token_hex(8).upper()
    c.execute('INSERT INTO pb_feedback(id,visitor_hash,request_key,description,created_at,updated_at,is_test,contact) '
              'VALUES (?,?,?,?,?,?,?,?)',
              (ticket,visitor,key,description,at,at,int(feedback_markers.is_synthetic(description)),contact))
    for mime,data in images:
        c.execute('INSERT INTO pb_feedback_images VALUES (?,?,?,?)',(secrets.token_hex(16),ticket,mime,data))
    audit.record_on(c,'visitor','feedback.snapshot',ticket,snapshot_on(c,visitor,at,ua),at)
    return ticket


def install(app,db,templates,origin,identity):
    limiter=limits.Limiter()
    async def admin(request,required=False):
        who=await db.read(lambda c:admins.session_resolve_on(c,request.cookies.get(admins.COOKIE,''),clock.now()))
        if required and who is None:raise HTTPException(401)
        return who

    async def bounded_form(request,limit=MAX_BODY):
        if request.headers.get('origin')!=origin:raise HTTPException(403)
        try:length=int(request.headers.get('content-length','0'))
        except ValueError:raise HTTPException(400)
        if length>limit:raise HTTPException(413,'附件总量过大')
        body=bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body)>limit:raise HTTPException(413,'附件总量过大')
        request._body=bytes(body)
        return await request.form(max_files=3,max_fields=8)

    def render(**data):
        return HTMLResponse(templates.get_template('public_feedback.html').render(states=STATES,**data))

    async def owned(request,ticket,admin_only=False):
        who=await admin(request,admin_only)
        token=await identity(request)
        row=await db.read(lambda c:c.execute('SELECT * FROM pb_feedback WHERE id=?',(ticket,)).fetchone())
        if row is None or (who is None and (not token or row['visitor_hash']!=pb._digest(token))):raise HTTPException(404)
        row=dict(row)
        if who is None or not admin_only:
            # Contact is admin-detail only: never rendered on visitor or shared views.
            row.pop('contact',None)
        return row

    @app.get('/feedback')
    async def form(request:Request):
        return render()

    @app.get('/feedback/session')
    async def session(request:Request):
        token=await identity(request)
        if not token:raise HTTPException(401)
        rows=await db.read(lambda c:[dict(r) for r in c.execute(
            'SELECT id,status,created_at FROM pb_feedback WHERE visitor_hash=? ORDER BY created_at DESC,id DESC LIMIT 20',(pb._digest(token),))])
        return {'csrf_token':csrf.token_for(token),'request_key':secrets.token_hex(16),'tickets':rows}

    @app.post('/feedback')
    async def submit(request:Request):
        token=await identity(request)
        if not token:raise HTTPException(401)
        if request.headers.get('origin')!=origin:raise HTTPException(403)
        source=hashlib.sha256((request.client.host if request.client else 'unknown').encode()).hexdigest()
        if (not limiter.check('feedback-attempt',pb._digest(token)).ok
                or not limiter.check('feedback-source',source).ok):
            raise HTTPException(429,'提交过于频繁，请稍后重试')
        data=await bounded_form(request)
        try:
            if not hmac.compare_digest(csrf.token_for(token),str(data.get('csrf_token',''))):raise HTTPException(403)
            description=str(data.get('description','')).strip();key=str(data.get('request_key',''))
            if not 10<=len(description)<=4000 or not re.fullmatch(r'[a-zA-Z0-9_-]{16,64}',key):
                raise HTTPException(422,'请填写 10–4000 字描述后重新提交')
            try:contact=contact_value(data.get('contact',''))
            except ValueError as exc:raise HTTPException(422,str(exc)) from None
            old=await db.read(lambda c:c.execute('SELECT id FROM pb_feedback WHERE visitor_hash=? AND request_key=?',(pb._digest(token),key)).fetchone())
            if old:return JSONResponse({'ticket_id':old[0]},status_code=200)
            images=[]
            for upload in data.getlist('images'):
                if not getattr(upload,'filename',''):continue
                raw=await upload.read(MAX_IMAGE+1)
                try:images.append(await asyncio.to_thread(image_bytes,raw))
                except ValueError as exc:raise HTTPException(422,str(exc)) from None
            ua=request.headers.get('user-agent','')[:300]
            ticket=await db.run(lambda c:create_on(c,pb._digest(token),key,description,images,clock.now(),contact,ua))
            return JSONResponse({'ticket_id':ticket},status_code=201)
        finally:await data.close()

    @app.get('/feedback/images/{image_id}')
    async def attachment(request:Request,image_id:str):
        meta=await db.read(lambda c:c.execute('SELECT ticket_id FROM pb_feedback_images WHERE id=?',(image_id,)).fetchone())
        if meta is None:raise HTTPException(404)
        await owned(request,meta[0])
        row=await db.read(lambda c:c.execute('SELECT mime,data FROM pb_feedback_images WHERE id=?',(image_id,)).fetchone())
        return Response(row['data'],media_type=row['mime'],headers={'Content-Disposition':'inline; filename="screenshot.jpg"'})

    @app.get('/feedback/{ticket}')
    async def detail(request:Request,ticket:str):
        row=await owned(request,ticket)
        images=await db.read(lambda c:[r[0] for r in c.execute('SELECT id FROM pb_feedback_images WHERE ticket_id=?',(ticket,))])
        return render(ticket=row,images=images)

    @app.get('/admin/feedback')
    async def listing(request:Request,page:int=1):
        await admin(request,True)
        page=max(1,min(page,100000))
        rows=await db.read(lambda c:[dict(r) for r in c.execute('SELECT id,status,is_test,substr(description,1,100) AS description,created_at FROM pb_feedback ORDER BY created_at DESC,id DESC LIMIT 31 OFFSET ?',((page-1)*30,))])
        return render(admin=True,rows=rows[:30],page=page,more=len(rows)>30)

    @app.get('/admin/feedback/{ticket}')
    async def admin_detail(request:Request,ticket:str):
        row=await owned(request,ticket,True)
        images=await db.read(lambda c:[r[0] for r in c.execute('SELECT id FROM pb_feedback_images WHERE ticket_id=?',(ticket,))])
        snapshot=await db.read(lambda c:c.execute("SELECT detail FROM audit_events WHERE action='feedback.snapshot' AND target=? ORDER BY id DESC LIMIT 1",(ticket,)).fetchone())
        return render(admin=True,ticket=row,images=images,snapshot=snapshot[0] if snapshot else '',
                      csrf_token=csrf.token_for(request.cookies.get(admins.COOKIE,'')))

    @app.post('/admin/feedback/{ticket}')
    async def update(request:Request,ticket:str):
        who=await admin(request,True);data=await bounded_form(request,4096)
        try:
            if not hmac.compare_digest(csrf.token_for(request.cookies.get(admins.COOKIE,'')),str(data.get('csrf_token',''))):raise HTTPException(403)
            state=str(data.get('status',''))
            if state not in STATES:raise HTTPException(422)
            flag=data.get('is_test')
            if flag not in (None,'0','1'):raise HTTPException(422)
            def change(c):
                old=c.execute('SELECT status,is_test FROM pb_feedback WHERE id=?',(ticket,)).fetchone()
                if old is None:raise HTTPException(404)
                now=clock.now()
                resolved=now if state=='resolved' and old['status']!='resolved' else None
                c.execute('UPDATE pb_feedback SET status=?,updated_at=?,resolved_at=CASE WHEN ?=? THEN COALESCE(?,resolved_at) ELSE NULL END WHERE id=?',
                          (state,now,state,'resolved',resolved,ticket))
                if state!=old['status']:audit.record_on(c,who.admin_id,'feedback.status',ticket,state,now)
                if flag is not None and int(flag)!=old['is_test']:
                    c.execute('UPDATE pb_feedback SET is_test=? WHERE id=?',(int(flag),ticket))
                    audit.record_on(c,who.admin_id,'feedback.is_test',ticket,flag,now)
            await db.run(change)
        finally:await data.close()
        return RedirectResponse('/admin/feedback/'+ticket,status_code=303)
