import json

from mirror_control.chrome_worker import pool_members


def test_shared_vm_members_do_not_query_nonexistent_child_vms(tmp_path):
    slot = tmp_path / 'vm-plus-pool-1'
    slot.mkdir()
    (slot / 'account-pool.json').write_text(json.dumps({'accounts':['plus-01','plus-03']}))
    calls = []
    def detail(sid):
        calls.append(sid)
        assert sid == 'vm-plus-pool-1'
        return {'max_concurrency':2,'weight':1}
    members, ids = pool_members({'chrome_pool':{'pool_config_root':str(tmp_path),'pool_member_policy':'shared_vm'}}, 'vm-plus-pool-1', detail, [])
    assert [m['id'] for m in members] == ['plus-01','plus-03']
    assert calls == ['vm-plus-pool-1','vm-plus-pool-1']
    assert 'vm-plus-pool-1' in ids
