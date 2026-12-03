import json

from mirror import seats, sidebar
from tests.conftest import ACCOUNT
from tests.final_harness import setup, Upstream
from tests.test_public_benefit_port import _headers


IDS = [f'00000000-0000-4000-8000-{i:012d}' for i in range(1, 6)]
LIST = '/backend-api/conversations'


async def test_commercial_list_survives_truncated_upstream_and_rechecks_seat(monkeypatch, tmp_path):
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True, state_dir=str(tmp_path))
    h, _, _ = _headers('A', 'b-1', 'grant-a')
    other, _, _ = _headers('B', 'b-2', 'grant-b')
    ledger = pool.ledger(ACCOUNT)
    ledger.bind('A', 'b-1')
    ledger.bind('B', 'b-2')
    book = ledger.scoped('A', 'b-1')
    for cid in IDS[:3]:
        assert book.claim(cid, 'A')
    book.remember_sidebar([(IDS[0], {'title':'Old'}), (IDS[1], {'title':'Earlier'})])
    assert book.claim(IDS[4], 'A')
    assert ledger.scoped('B', 'b-2').claim(IDS[3], 'B')
    ledger.scoped('B', 'b-2').remember_sidebar([(IDS[3], {'title':'Other seat'})])
    replies[LIST] = lambda: Upstream(json.dumps({
        'items':[{'id':IDS[3],'title':'other seat'}, {'id':IDS[2],'title':'Recent','update_time':99}],
        'offset':0,'limit':20,'total':50,
    }).encode())
    try:
        page1 = await client.get(LIST+'?offset=0&limit=2', headers=h)
        assert page1.status_code == 200, page1.text
        assert page1.json()['total'] == 3
        assert [r['id'] for r in page1.json()['items']] == [IDS[2],IDS[1]]
        page2 = await client.get(LIST+'?offset=2&limit=2', headers=h)
        assert [r['id'] for r in page2.json()['items']] == [IDS[0]]
        isolated = await client.get(LIST+'?offset=0&limit=2', headers=other)
        assert [r['id'] for r in isolated.json()['items']] == [IDS[3]]
        assert len([url for url,_ in calls if url.startswith('http') and LIST in url]) == 2
        limited = await client.get(LIST+'?offset=0&limit=4', headers=h)
        assert limited.status_code == 200
        assert {r['id'] for r in limited.json()['items']} == set(IDS[:3])
        assert next(r for r in limited.json()['items'] if r['id']==IDS[2])['title']=='Recent'
        assert book.owns(IDS[4], 'A')
        replies[LIST+'/'+IDS[4]] = lambda: Upstream(json.dumps({
            'conversation_id':IDS[4], 'title':'Recovered title', 'messages':[],
        }).encode())
        assert (await client.get(LIST+'/'+IDS[4], headers=h)).status_code == 200
        restored = await client.get(LIST+'?offset=0&limit=2', headers=h)
        assert restored.json()['total'] == 4
        restored_items = restored.json()['items'] + (await client.get(LIST+'?offset=2&limit=2', headers=h)).json()['items']
        assert next(row['title'] for row in restored_items if row['id'] == IDS[4]) == 'Recovered title'
        ledger.bind('A', 'b-3')
        stale = await client.get(LIST+'?offset=0&limit=2', headers=h)
        assert stale.status_code in (401,403,409)
        assert not any(cid in stale.text for cid in IDS)
    finally:
        await client.aclose()
        await pool.aclose()


async def test_cold_upstream_429_keeps_owned_ids_but_not_unknown_ones(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True)
    h, _, _ = _headers('A', 'b-1', 'grant-a')
    ledger = pool.ledger(ACCOUNT)
    ledger.bind('A','b-1')
    assert ledger.scoped('A','b-1').claim(IDS[0],'A')
    ledger.scoped('A','b-1').remember_sidebar([(IDS[0], {'title':'Known title'})])
    replies[LIST] = lambda: Upstream(b'{"detail":"limited"}', status=429)
    try:
        r = await client.get(LIST+'?offset=0&limit=20',headers=h)
        assert r.status_code==200
        assert [row['id'] for row in r.json()['items']]==[IDS[0]]
        assert sum(LIST in url for url,_ in calls)==1
    finally:
        await client.aclose()
        await pool.aclose()


async def test_only_successful_owned_write_updates_sidebar_state(monkeypatch):
    pool, client, _, replies = setup(monkeypatch, managed_sessions=True)
    h, _, _ = _headers('A', 'b-1', 'grant-a')
    ledger = pool.ledger(ACCOUNT)
    ledger.bind('A','b-1')
    assert ledger.scoped('A','b-1').claim(IDS[0],'A')
    ledger.scoped('A','b-1').remember_sidebar([(IDS[0], {'title':'Archive target'})])
    detail = '/backend-api/conversation/'+IDS[0]
    replies[LIST] = lambda: Upstream(b'{"items":[],"offset":0,"limit":20,"total":0}')
    try:
        replies[detail] = lambda: Upstream(b'{"detail":"failed"}',status=500)
        r = await client.patch(detail,json={'is_archived':True},headers=h)
        assert r.status_code == 500
        assert (await client.get(LIST,headers=h)).json()['total']==1
        replies[detail] = lambda: Upstream(b'{}')
        r = await client.patch(detail,json={'is_archived':True},headers=h)
        assert r.status_code == 200
        assert (await client.get(LIST,headers=h)).json()['total']==0
        r = await client.patch(detail,json={'is_archived':False},headers=h)
        assert r.status_code == 200
        assert (await client.get(LIST,headers=h)).json()['total']==1
        r = await client.delete(detail,headers=h)
        assert r.status_code == 200
        assert (await client.get(LIST,headers=h)).json()['total']==0
    finally:
        await client.aclose()
        await pool.aclose()


def test_titles_and_explicit_invisibility_survive_restart(tmp_path):
    path = tmp_path/'ledger.json'
    ledger = seats.SeatBook(str(path))
    ledger.bind('A','b-1')
    book = ledger.scoped('A','b-1')
    for cid in IDS[:4]:
        assert book.claim(cid,'A')
    book.remember_sidebar([(IDS[0], {'title':'Still here','update_time':1}),
                           (IDS[1], {'title':'Hidden', 'is_visible':False}),
                           (IDS[2], {'title':'Archived', 'is_archived':True}),
                           (IDS[3], {'title':'Work', 'conversation_origin':'tpp'})])
    loaded=seats.SeatBook(str(path)).scoped('A','b-1')
    assert sidebar.page(loaded.sidebar_rows(),(0,20,True))['items']==[
        {'id':IDS[0],'title':'Still here','update_time':1}]
    assert sidebar.mutation('backend-api/conversation/id/'+IDS[1],'DELETE',None)==(IDS[1],{'is_visible':False})
    assert sidebar.query('offset=0&limit=20&is_archived=true') is None
    assert sidebar.query('offset=0&limit=20&project_id=foo') is None
    assert sidebar.query('offset=0&limit=20&offset=1') is None


def test_untitled_rows_are_excluded_before_pagination():
    rows = [(IDS[0], {'title':'  ', 'update_time':9}), (IDS[1], {}),
            (IDS[2], {'title':None}), (IDS[3], {'title':'历史对话'})]
    result = sidebar.page(rows, (0, 1, False))
    assert result['total'] == 1
    assert result['items'] == [{'id':IDS[3], 'title':'历史对话'}]
    assert sidebar.page(rows, (1, 1, False))['items'] == []


async def test_real_detail_404_hides_only_owned_row_and_success_restores(monkeypatch, tmp_path):
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True, state_dir=str(tmp_path))
    headers, _, _ = _headers('A', 'b-1', 'grant-a')
    ledger = pool.ledger(ACCOUNT)
    ledger.bind('A', 'b-1')
    ledger.bind('B', 'b-2')
    book = ledger.scoped('A', 'b-1')
    missing, healthy, other = IDS[:3]
    for cid in (missing, healthy):
        assert book.claim(cid, 'A')
    assert ledger.scoped('B', 'b-2').claim(other, 'B')
    path = LIST+'/'+missing
    keep = LIST+'/'+healthy
    replies[LIST] = lambda: Upstream(json.dumps({
        'items':[{'id':missing,'title':'original'},{'id':healthy,'title':'healthy'}],
        'offset':0,'limit':20,'total':2}).encode())
    try:
        replies[keep] = lambda: Upstream(b'{"detail":"unavailable"}', status=503)
        replies['/backend-api/conversation/init'] = lambda: Upstream(b'{}', status=404)
        foreign = await client.get(LIST+'/'+other, headers=headers)
        assert foreign.status_code == 403
        assert not any((LIST+'/'+other) in url for url,_ in calls)
        assert (await client.get(keep, headers=headers)).status_code == 503
        assert (await client.post('/backend-api/conversation/init', headers=headers)).status_code == 404
        assert (await client.get(LIST, headers=headers)).json()['total'] == 2
        replies[path] = lambda: Upstream(b'{"detail":"not found"}', status=404)
        result = await client.get(path, headers=headers)
        assert result.status_code == 404 and result.headers['x-chatshare-sidebar-detail'] == 'missing'
        assert [row['id'] for row in (await client.get(LIST, headers=headers)).json()['items']] == [healthy]
        saved = seats.SeatBook(str(tmp_path/'ledger'/f'{ACCOUNT}.json')).scoped('A','b-1')
        assert saved.owns(missing,'A')
        assert sidebar.page(saved.sidebar_rows(),(0,20,False))['total'] == 1
        assert sum(path in url for url,_ in calls) == 1
        replies[path] = lambda: Upstream(json.dumps({
            'conversation_id':missing,'title':'Restored','messages':[{'id':'m'}],
        }).encode())
        result = await client.get(path, headers=headers)
        assert result.status_code == 200 and result.headers['x-chatshare-sidebar-detail'] == 'available'
        rows = (await client.get(LIST, headers=headers)).json()['items']
        assert {row['id'] for row in rows} == {missing, healthy}
        assert next(row['title'] for row in rows if row['id']==missing) == 'Restored'
    finally:
        await client.aclose()
        await pool.aclose()
