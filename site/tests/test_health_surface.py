from test_business_edges import env,register

def test_dashboard_health_is_own_grant_and_upstream_failure_is_unknown(env):
    c,m,app=env;register(c,m);s=app.state.service
    uid=c.get('/api/session').json()['user']['id']
    with s.db.transaction() as db:
        db.execute("INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?)",('e',uid,'g','plus','shared_5',1900086400,1900086400,'原账号','active',1900000000))
    calls=[]
    async def health(gid):
        calls.append(gid)
        return {'status':'login_required','message':'账号需要管理员重新登录','checked_at':1900000000}
    s.mirror.health=health
    r=c.get('/app');assert r.status_code==200 and '账号需要管理员重新登录' in r.text
    assert calls==['g']
    r=c.get('/api/entitlements');assert r.json()['entitlements'][0]['health']['status']=='login_required'
    async def unavailable(gid):
        from chatshare_site.adapters import MirrorError
        raise MirrorError('mirror_unavailable')
    s.mirror.health=unavailable
    r=c.get('/status');assert r.status_code==200 and '暂时无法获取账号状态' in r.text
