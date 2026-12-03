"""Feedback privacy and persistence through real SQLite and ASGI."""
import io

import pytest
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient
from PIL import Image

from carpool import admins, clock, csrf


def png():
    out=io.BytesIO();Image.new('RGB',(8,8),'red').save(out,'PNG');return out.getvalue()


async def test_feedback_private_idempotent_and_admin_status(db,at):
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
    db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as owner, AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as other:
        h={'origin':'https://public.test'}
        with clock.frozen(at):
            await owner.post('/identity',headers=h)
            setup=(await owner.get('/feedback/session')).json()
            data={'description':'<script>alert(1)</script> 上传一直失败，请协助检查','request_key':'a'*32,'csrf_token':setup['csrf_token']}
            result=await owner.post('/feedback',headers=h,data=data,files={'images':('x.png',png(),'image/png')})
            assert result.status_code==201
            ticket=result.json()['ticket_id']
            again=await owner.post('/feedback',headers=h,data=data,files={'images':('x.png',png(),'image/png')})
            assert again.json()['ticket_id']==ticket
            page=await owner.get('/feedback/'+ticket)
            assert '&lt;script&gt;' in page.text and '<script>alert' not in page.text
            attachment=db.read_now(lambda c:c.execute('SELECT id FROM pb_feedback_images').fetchone()[0])
            assert (await owner.get('/feedback/images/'+attachment)).status_code==200
            assert (await other.get('/feedback/'+ticket)).status_code==404
            assert (await other.get('/feedback/images/'+attachment)).status_code==404
            assert (await other.get('/admin/feedback')).status_code==401
            await other.post('/admin/login',headers=h,data={'username':'operator','password':'synthetic-password'})
            assert (await other.get('/admin/feedback/'+ticket)).status_code==200
            assert (await other.get('/feedback/images/'+attachment)).status_code==200
            assert (await other.post('/admin/feedback/'+ticket,headers=h,data={'status':'resolved'})).status_code==403
            response=await other.post('/admin/feedback/'+ticket,headers=h,data={'status':'resolved','csrf_token':csrf.token_for(other.cookies[admins.COOKIE])})
            assert response.status_code==303
            assert '已解决' in (await owner.get('/feedback/'+ticket)).text
            assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_feedback').fetchone()[0])==1


async def test_feedback_rejects_csrf_and_disguised_active_content(db,at):
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as c:
        h={'origin':'https://public.test'};await c.post('/identity',headers=h)
        setup=(await c.get('/feedback/session')).json()
        data={'description':'截图上传失败，请协助检查','request_key':'b'*32,'csrf_token':setup['csrf_token']}
        assert (await c.post('/feedback',headers={'origin':'https://evil.test'},data=data)).status_code==403
        assert (await c.post('/feedback',headers=h,data={**data,'csrf_token':'bad'})).status_code==403
        for raw in (b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',b'<html>hello</html>',png()[:30]):
            assert (await c.post('/feedback',headers=h,data=data,files={'images':('image.png',raw,'image/png')})).status_code==422
        assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_feedback').fetchone()[0])==0


async def test_feedback_limits_files_rate_and_persists_without_seat(db,at):
    from carpool.db import Db
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as c:
        h={'origin':'https://public.test'};await c.post('/identity',headers=h)
        setup=(await c.get('/feedback/session')).json()
        data={'description':'中文反馈，上传截图以后无法正常显示。','request_key':'c'*32,'csrf_token':setup['csrf_token']}
        result=await c.post('/feedback',headers={**h,'content-length':str(11*1024*1024)},content=b'')
        assert result.status_code==413
        result=await c.post('/feedback',headers=h,data=data,files=[('images',('a.png',png(),'image/png'))]*4)
        assert result.status_code==400
        result=await c.post('/feedback',headers=h,data=data,files={'images':('a.png',b'a'*(3*1024*1024+1),'image/png')})
        assert result.status_code==422
        for number in range(5):
            result=await c.post('/feedback',headers=h,data={**data,'request_key':str(number)*32},files={'images':('a.png',png(),'image/png')})
            assert result.status_code==201
        assert (await c.post('/feedback',headers=h,data={**data,'request_key':'d'*32})).status_code==429
        assert db.read_now(lambda conn:conn.execute('SELECT COUNT(*) FROM pb_leases').fetchone()[0])==0
        ticket=result.json()['ticket_id']
        # A fresh application/database handle keeps the same rows and binary screenshots.
        fresh=Db(db.path);fresh.migrate()
        try:
            newapp=build(fresh,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='synthetic-key')
            async with AsyncClient(transport=ASGITransport(app=newapp),base_url='https://public.test',cookies=c.cookies) as restarted:
                assert '中文反馈' in (await restarted.get('/feedback/'+ticket)).text
                image=fresh.read_now(lambda conn:conn.execute('SELECT id FROM pb_feedback_images WHERE ticket_id=?',(ticket,)).fetchone()[0])
                response=await restarted.get('/feedback/images/'+image)
                assert response.status_code==200 and response.headers['content-type']=='image/jpeg'
                assert Image.open(io.BytesIO(response.content)).size==(8,8)
        finally:fresh.close()


def test_feedback_image_reencoding_removes_appended_html_and_rejects_animation():
    from carpool.public_feedback import image_bytes
    mime,raw=image_bytes(png()+b'<script>secret appended</script>')
    assert mime=='image/jpeg' and b'secret appended' not in raw
    output=io.BytesIO();Image.new('RGB',(8,8),'red').save(output,'WEBP',save_all=True,append_images=[Image.new('RGB',(8,8),'blue')],duration=100,loop=0)
    with pytest.raises(ValueError,match='静态'):image_bytes(output.getvalue())


def test_concurrent_feedback_same_key_is_one_ticket(db,at):
    from concurrent.futures import ThreadPoolExecutor

    from carpool.public_feedback import create_on, image_bytes

    from carpool import public_benefit as pb
    token=db.write_now(lambda c:pb.create_visitor_on(c,at))
    def submit(_):
        return db.write_now(lambda c:create_on(c,pb._digest(token),'same-request-key-001','重复点击提交仍然只产生一个工单',[image_bytes(png())],at))
    with ThreadPoolExecutor(max_workers=4) as pool:ids=list(pool.map(submit,range(4)))
    assert len(set(ids))==1
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_feedback_images').fetchone()[0])==1


def test_feedback_rejects_excess_pixels_without_decode(monkeypatch):
    from carpool.public_feedback import image_bytes
    image=Image.new('RGB',(4000,3001));output=io.BytesIO();image.save(output,'PNG')
    with pytest.raises(ValueError,match='尺寸过大'):image_bytes(output.getvalue())


def test_previous_migration_set_accepts_additive_feedback_schema(db,tmp_path,monkeypatch):
    """Old application sees checksum-identical migrations 1..32 and preserves later additive tables."""
    import shutil

    from carpool import db as module
    latest=max(int(p.name.split('_',1)[0]) for p in module._MIGRATIONS.glob('*.sql'))
    old=tmp_path/'old-migrations';old.mkdir()
    for path in module._MIGRATIONS.glob('*.sql'):
        if int(path.name.split('_',1)[0])<=32:shutil.copyfile(path,old/path.name)
    monkeypatch.setattr(module,'_MIGRATIONS',old)
    db.migrate()
    assert db.read_now(lambda c:c.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0])==latest
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM pb_feedback').fetchone()[0])==0
