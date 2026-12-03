"""Regression promises for the operator proxy workbench."""
import asyncio
import json
import time

from gateway import admin_nodes as nodes
from utils import node_probe, proxy_observations, store, globals as state
import pytest
from fastapi import HTTPException
from starlette.requests import Request


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch):
    monkeypatch.setattr(state, 'routing_config', {'proxies':[], 'bindings':{}, 'groups':[]})
    monkeypatch.setattr(node_probe, '_measurements', {})
    monkeypatch.setattr(nodes, '_tasks', nodes.OrderedDict())


def test_probe_history_survives_runtime_reset_and_redacts(db):
    url = 'socks5h://operator:very-secret@127.0.0.1:1080'
    node_probe._record(url, ok=False, tier=1, latency_ms=12,
                       detail={'error': 'connect failed ' + url})
    node_probe._measurements.clear()
    records = proxy_observations.history(url)
    assert records and not records[0]['ok']
    assert 'very-secret' not in json.dumps(records)


def test_new_import_is_gated_and_password_change_updates_binding(db):
    state.routing_config = {'proxies': [], 'bindings': {}, 'groups': []}
    store.set_meta(nodes.META_KEY, '{}')
    def import_url(url):
        items, _, _, _, _ = nodes._parse_batch(url, 'socks5h', state.routing_config['proxies'],
                                              nodes.load_meta(), max_lines=500, limit_label='paste')
        nodes._commit_items(items, 'paste', 'test')
        return items
    url = 'socks5h://operator:old-password@127.0.0.1:1080'
    import_url(url)
    assert not proxy_observations.admitted(url)
    node_probe._record(url, ok=True, tier=2, latency_ms=10, detail={})
    assert proxy_observations.admitted(url)
    replacement = url.replace('old-password', 'new-password')
    items = import_url(replacement)
    assert items[0]['action'] == 'changed'
    assert len(state.routing_config['proxies']) == 1
    assert state.routing_config['proxies'][0]['proxy_url'] == replacement
    assert not proxy_observations.admitted(replacement)


def test_alias_is_not_a_credentials_escape_hatch(db):
    url = 'socks5h://operator:private-password@127.0.0.1:1080'
    row = nodes._build_row({'name': url, 'proxy_url': url}, {}, {}, True, {})
    assert 'private-password' not in json.dumps(nodes._public_row(row))


def test_completed_task_is_durable(db):
    task = {'id': 'tk-durable', 'status': 'done', 'total': 1, 'done': 1,
            'results': [{'id': 'px-example'}], 'created_at': time.time(), 'node_ids': ['px-example']}
    nodes._persist_task(task)
    nodes._tasks.clear()
    recovered = nodes._task_or_404('tk-durable')
    assert recovered['status'] == 'done' and recovered['done'] == 1


def test_running_task_is_interrupted_after_restart(db):
    task = {'id': 'tk-interrupted', 'status': 'running', 'total': 2, 'done': 1,
            'results': [{'id': 'px-example'}], 'created_at': time.time(), 'node_ids': ['px-example', 'px-next']}
    nodes._persist_task(task)
    nodes._tasks.clear()
    assert nodes._task_or_404(task['id'])['status'] == 'interrupted'


def setup_migration(monkeypatch):
    from utils.antiban import bucket
    monkeypatch.setattr(nodes, '_guard_write', lambda *args: None)
    calls=[]
    monkeypatch.setattr(bucket, 'resync_from_routing', lambda **kwargs: calls.append(kwargs))
    state.routing_config={'proxies':[{'name':'A','proxy_url':'http://127.0.0.1:12001'},
                                     {'name':'B','proxy_url':'http://127.0.0.1:12002'}],
                          'bindings':{'first':{'proxy_url':'http://127.0.0.1:12001'},
                                      'second':{'proxy_url':'http://127.0.0.1:12001'}}, 'groups':[]}
    store.set_meta(nodes.META_KEY,'{}')
    src,dst=[nodes.stable_id_of(nodes.parse_proxy_line(p['proxy_url'])[0]) for p in state.routing_config['proxies']]
    request=Request({'type':'http','method':'POST','path':'/admin/api/nodes/migrate','headers':[]})
    def invoke(**kwargs):
        return asyncio.run(nodes.migrate_nodes(request,from_id=src,to_id=dst,**kwargs))
    return invoke,calls


def test_subset_migration_is_exact_and_does_not_allocate_others(db,monkeypatch):
    from utils.antiban.concurrency import anon_id
    invoke,calls=setup_migration(monkeypatch)
    chosen=anon_id('first')
    preview=json.loads(invoke(phase='preview',selected=chosen).body)
    invoke(phase='commit',selected=chosen,preview_token=preview['preview_token'])
    assert state.routing_config['bindings']['first']['proxy_url'].endswith('12002')
    assert state.routing_config['bindings']['second']['proxy_url'].endswith('12001')
    assert calls==[{'assign_unbound':False}]


def test_changed_preview_is_rejected(db,monkeypatch):
    invoke,_=setup_migration(monkeypatch)
    preview=json.loads(invoke(phase='preview').body)
    state.routing_config['bindings']['third']={'proxy_url':'http://127.0.0.1:12001'}
    with pytest.raises(HTTPException,match='迁移范围已变化'):
        invoke(phase='commit',preview_token=preview['preview_token'])


def test_busy_account_is_not_migrated(db,monkeypatch):
    from utils.antiban import concurrency
    invoke,_=setup_migration(monkeypatch)
    monkeypatch.setattr(concurrency,'in_flight',lambda token:1)
    with pytest.raises(HTTPException,match='进行中的请求'):
        invoke(phase='commit')


def test_workspace_counts_unique_accounts_and_masks_alias(db,monkeypatch):
    from gateway.proxy_workspace import payload
    setup_migration(monkeypatch)
    for token in ('first','second'):
        store.upsert_account(token,real_email='same@example.test',plan_type='plus')
    state.routing_config['proxies'][0]['name']='http://user:secret@127.0.0.1:12001'
    value=payload()
    row=next(r for r in value['rows'] if r['port']==12001)
    assert row['unique_accounts']==1 and row['bound_account_count']==2
    assert 'secret' not in json.dumps(value)


def test_delete_restore_refuses_to_overwrite_new_identity(db,monkeypatch):
    setup_migration(monkeypatch)
    state.routing_config['bindings']={}
    p=state.routing_config['proxies'][0]
    node_id=nodes.stable_id_of(nodes.parse_proxy_line(p['proxy_url'])[0])
    request=Request({'type':'http','method':'POST','path':'/admin/nodes','headers':[]})
    asyncio.run(nodes.delete_node(request,node_id=node_id,confirm=node_id,reason='fixture'))
    assert store.get_meta('proxy.deleted.'+node_id)
    asyncio.run(nodes.restore_node(request,node_id=node_id))
    assert not proxy_observations.admitted(p['proxy_url'])
    # A later node with the same identity cannot be overwritten by recovery.
    store.set_meta('proxy.deleted.'+node_id,json.dumps({'entry':p,'meta':{},'at':time.time()}))
    with pytest.raises(HTTPException,match='不会覆盖'):
        asyncio.run(nodes.restore_node(request,node_id=node_id))


def test_probe_retention_removes_only_expired_samples(db):
    url='http://127.0.0.1:10000'
    proxy_observations.record(url,{'ts':time.time()-8*86400,'ok':True,'tier':2,'latency_ms':1})
    proxy_observations.record(url,{'ts':time.time(),'ok':False,'tier':2,'latency_ms':1,'status':429})
    history=proxy_observations.history(url)
    assert len(history)==1 and history[0]['error']=='目标站点限流'


def test_recovery_proof_uses_post_assignment_snapshot(db,monkeypatch):
    from gateway import admin_pool
    import hashlib
    token='recovery-after-route-assignment'
    store.upsert_account(token,status='healthy')
    def resolve(t):
        store.upsert_account(t,proxy_url='http://127.0.0.1:12345')
        return 'http://127.0.0.1:12345'
    monkeypatch.setattr(admin_pool.fleet_health,'_resolve_proxy',resolve)
    result=admin_pool._restore_state(token)
    assert result['version']==hashlib.sha256(json.dumps(store.get_account(token),sort_keys=True).encode()).hexdigest()


def test_new_empty_node_enters_runtime_candidates_only_after_probe(db,monkeypatch):
    from utils import configs
    from utils.antiban import bucket
    monkeypatch.setattr(configs,'enable_antiban',True)
    monkeypatch.setattr(state,'antiban_bucket',{})
    monkeypatch.setattr(bucket,'_persist',lambda:None)
    monkeypatch.setattr(bucket,'_ip_blocked',lambda url:False)
    store.set_meta(nodes.META_KEY,'{}')
    url='http://127.0.0.9:18765'
    items,*_=nodes._parse_batch(url,'http',[],{},max_lines=500,limit_label='paste')
    nodes._commit_items(items,'paste','test')
    assert state.antiban_bucket['buckets']
    assert not state.antiban_bucket['account_index']
    assert bucket._pick_least_loaded_healthy() is None
    node_probe._record(url,ok=True,tier=2,latency_ms=1,detail={})
    assert bucket._pick_least_loaded_healthy()[1]['proxy_url']==url


def test_restart_does_not_resurrect_deleted_nodes_or_rotated_credentials(db,monkeypatch):
    from utils.antiban import bucket
    monkeypatch.setattr(bucket,'_persist',lambda:None)
    monkeypatch.setattr(state,'token_list',['current'])
    state.routing_config={'proxies':[{'name':'live','proxy_url':'http://127.0.0.1:12000'}],
                          'bindings':{'current':{'proxy_url':'http://127.0.0.1:12000'}}}
    monkeypatch.setattr(state,'antiban_bucket',{'buckets':{'old':{'proxy_url':'http://127.0.0.1:11999',
        'accounts':['rotated'],'status':'healthy','last_request_at':{'rotated':1}}},
        'account_index':{'rotated':'old'},'account_preferred':{'rotated':'old'},'account_since':{}})
    bucket._sync_from_routing()
    assert 'rotated' not in state.antiban_bucket['account_index']
    assert state.antiban_bucket['buckets']['old']['status']=='dead'
    assert not state.antiban_bucket['buckets']['old']['accounts']


def test_manual_migration_becomes_preferred_exit(db,monkeypatch):
    from utils import configs
    from utils.antiban import bucket
    monkeypatch.setattr(nodes,'_guard_write',lambda *args:None)
    monkeypatch.setattr(configs,'enable_antiban',True)
    monkeypatch.setattr(bucket,'_persist',lambda:None)
    monkeypatch.setattr(state,'token_list',['current'])
    monkeypatch.setattr(state,'antiban_bucket',{})
    state.routing_config={'proxies':[{'name':'A','proxy_url':'http://127.0.0.1:12000'},
                                    {'name':'B','proxy_url':'http://127.0.0.1:12001'}],
                          'bindings':{'current':{'proxy_url':'http://127.0.0.1:12000'}}}
    store.set_meta(nodes.META_KEY,'{}')
    a,b=[nodes.stable_id_of(nodes.parse_proxy_line(p['proxy_url'])[0]) for p in state.routing_config['proxies']]
    bucket._sync_from_routing()
    state.antiban_bucket['account_preferred']['current']=bucket._bucket_id_for_proxy('http://127.0.0.1:12000')
    request=Request({'type':'http','method':'POST','path':'/admin/nodes','headers':[]})
    asyncio.run(nodes.migrate_nodes(request,phase='commit',from_id=a,to_id=b))
    assert state.antiban_bucket['account_preferred']['current']==bucket._bucket_id_for_proxy('http://127.0.0.1:12001')
