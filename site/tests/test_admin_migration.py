from test_business_edges import env, register


def test_admin_migration_page_renders_actual_persisted_fields(env):
    c,m,app=env;register(c,m)
    uid=c.get('/api/session').json()['user']['id']
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1 WHERE id=?',(uid,))
        db.execute('INSERT INTO migration_rows VALUES (?,?,?,?,?,?,?)',('source-1','legacy-customer','legacy-order','original-alias','plus / shared_3 / 3 seats','verified',1900000000))
    r=c.get('/admin/migration',follow_redirects=False)
    assert r.status_code==303
    assert r.headers['location']=='/manage#commercial-business/migration'
    rows=c.get('/api/manage/commercial-business/data/migration').json()['rows']
    assert len(rows)==1
    assert rows[0]['user_ref']=='legacy-customer'
    assert rows[0]['order_ref']=='legacy-order'
    assert rows[0]['account_ref']=='original-alias'
    assert 'shared_3' in rows[0]['promise']
    assert rows[0]['state']=='verified'
