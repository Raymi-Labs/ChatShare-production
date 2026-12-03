import importlib.util
from pathlib import Path
import sqlite3
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import contracts
import report
import metrics
import action_digest


def database():
    c = sqlite3.connect(':memory:')
    c.executescript('''
      CREATE TABLE accounts(account_id TEXT,status TEXT,slot_id TEXT);
      CREATE TABLE account_health(account_id TEXT,state TEXT,checked_at INTEGER,last_ok_at INTEGER,detail TEXT);
      CREATE TABLE account_health_events(account_id TEXT,state TEXT,created_at INTEGER);
      CREATE TABLE commerce_reservations(state TEXT,reserved_until INTEGER,reservation_id TEXT,client_id TEXT,tier TEXT,account_id TEXT);
      CREATE TABLE users(id TEXT,email TEXT,created_at INTEGER);
      CREATE TABLE payment_events(price_cents INTEGER,received_at INTEGER);
      CREATE TABLE entitlements(id TEXT,user_id TEXT,tier TEXT,expires_at INTEGER,status TEXT,account_alias TEXT);
      CREATE TABLE orders(id TEXT,user_id TEXT,status TEXT,created_at INTEGER,reservation_id TEXT);
      CREATE TABLE pb_tasks(state TEXT,started_at INTEGER);
      CREATE TABLE pb_queue(state TEXT);
      CREATE TABLE pb_feedback(id TEXT,created_at INTEGER,description TEXT,status TEXT);
      CREATE TABLE log_rollup_1h(source TEXT,bucket INTEGER,category TEXT,error_class TEXT,n INTEGER,fail_n INTEGER);
    ''')
    return c


def test_unchecked_accounts_count_in_denominator():
    c = database()
    c.executemany('insert into accounts values(?,?,?)', [('a','active','s'),('b','active','s'),('c','disabled','s')])
    c.execute("insert into account_health values('a','ok',100,100,'')")
    result = contracts.health_counts(c)
    assert result['active_total'] == 2
    assert result['states'] == {'ok': 1, 'unchecked': 1}


def test_cancelled_and_unfinished_not_counted_as_model_failures():
    c = database()
    c.executemany('insert into pb_tasks values(?,10)', [('completed',),('completed',),('failed',),('cancelled',),('running',)])
    result = contracts.task_counts(c, 0, 20)
    assert result == {'total':5, 'completed':2, 'failed':1, 'cancelled':1, 'unfinished':1,
                      'terminal_denominator':3, 'success_pct':66.7}


def test_backup_counts_only_artifacts_not_directory_touch(tmp_path):
    (tmp_path / 'unrelated').write_text('fixture')
    (tmp_path / 'directory.cms').mkdir()
    assert contracts.backup_age_hours(tmp_path, 1000) is None


def test_command_failure_is_not_successful_empty_output(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(contracts.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1,stdout='',stderr='secret'))
    with pytest.raises(RuntimeError, match='command_failed'):
        contracts.command(['fixture'])


def test_daily_is_read_only_and_precise_about_stale_rows(monkeypatch, tmp_path):
    c = database()
    c.execute("insert into commerce_reservations values('reserved',1,'fixture','client','plus','a')")
    c.execute("insert into entitlements values('fixture','u','plus',1,'active','alias')")
    c.executemany('insert into pb_feedback values(?,1,?,\'new\')', [('test','运维验收测试 fixture'),('real','下载不成功')])
    c.execute("insert into accounts values('a','active','s')")
    now = 1793620800
    monkeypatch.setattr(report, 'NOW', now)
    monkeypatch.setattr(report, 'NOW_ET', datetime.fromtimestamp(now, ZoneInfo('America/New_York')))
    monkeypatch.setattr(report, 'ro', lambda p: c)
    monkeypatch.setattr(report, 'BK', str(tmp_path))
    monkeypatch.setattr(report, 'sh', lambda cmd: '')
    monkeypatch.setattr(report, 'cert_days', lambda: None)
    monkeypatch.setattr(report, 'wear', lambda: {})
    monkeypatch.setattr(report, 'hist', lambda name: [])
    monkeypatch.setattr(report, 'snapshot', lambda: pytest.fail('preview must not write'))
    monkeypatch.setattr(sys, 'argv', ['report.py', 'daily'])
    before = c.total_changes
    text = report.daily()
    assert c.total_changes == before
    assert '已不占席位' in text and '按到期时间拒绝访问' in text
    assert '合成测试反馈 1 条' in text and '待处理反馈 1 条' in text
    assert 'unchecked 1' in text and '备份产物状态未知' in text
    assert '24 个完整小时' in text and '昨日付费入账' in text


def test_dst_previous_natural_day_is_25_hours(monkeypatch):
    monkeypatch.setattr(report, 'NOW_ET', datetime(2026,11,2,8,tzinfo=ZoneInfo('America/New_York')))
    assert report.day(0) - report.day(1) == 25 * 3600


def test_metrics_missing_source_is_unknown(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(metrics, 'ro', lambda path: (_ for _ in ()).throw(OSError('secret')))
    monkeypatch.setattr(metrics, 'command', lambda cmd: (_ for _ in ()).throw(OSError('secret')))
    monkeypatch.setattr(metrics, 'backup_age_hours', lambda *args: None)
    monkeypatch.setattr(metrics.shutil, 'disk_usage', lambda path: SimpleNamespace(total=100,used=60,free=30))
    result = metrics.collect(1000)
    assert result['orders'] is None
    assert result['accounts']['commercial'] is None
    assert result['server']['failed_systemd_units'] is None
    assert result['server']['disk_used_pct'] == 66  # same denominator as df/report, excluding reserved blocks
    assert 'commercial_health' in result['collection_errors']
    assert 'secret' not in str(result)


def test_action_digest_separates_fresh_faults_unknown_and_reference_only(monkeypatch,tmp_path):
    c = database()
    now = 1794574800
    c.executescript("""
      ALTER TABLE accounts ADD COLUMN purpose TEXT DEFAULT 'paid';
      ALTER TABLE accounts ADD COLUMN egress_id TEXT;
      CREATE TABLE slot_snapshots(slot_id TEXT,last_synced_at INTEGER,status TEXT,schedulable INTEGER,chrome_ready INTEGER,last_error TEXT);
      ALTER TABLE orders ADD COLUMN paid_at INTEGER;
      ALTER TABLE pb_feedback ADD COLUMN is_test INTEGER DEFAULT 0;
    """)
    c.executemany('INSERT INTO accounts VALUES(?,?,?,?,?)', [('fresh','active','slot-1','paid','exit-a'),
        ('stale','active','slot-2','paid','exit-a'),('retired','active','slot-3','off','exit-a'),
        ('net','active','slot-2','paid','exit-a')])
    c.execute("INSERT INTO account_health VALUES('net','unreachable',?,0,'private network metadata')",(now-1,))
    c.execute("INSERT INTO slot_snapshots VALUES('slot-1',?,'running',1,1,'')",(now-1,))
    c.executemany('INSERT INTO account_health VALUES(?,?,?,?,?)',
        [(i,'session_dead',t,0,'secret-token') for i,t in [('fresh',now-1),('stale',now-86400),('retired',now-1)]])
    c.execute("INSERT INTO orders VALUES('order-1','u','paid_pending',1,'r',?)",(now-360,))
    c.execute("INSERT INTO pb_feedback VALUES('FB-123',?,'private text','new',0)",(now-10,))
    c.execute("INSERT INTO pb_feedback VALUES('FB-TEST',?,'test','new',1)",(now-10,))
    c.execute("INSERT INTO commerce_reservations VALUES('reserved',1,'fixture','client','plus','fresh')")
    c.commit()
    monkeypatch.setattr(report,'NOW',now)
    monkeypatch.setattr(report,'NOW_ET',datetime.fromtimestamp(now,report.ET))
    monkeypatch.setattr(report,'ro',lambda path:c)
    monkeypatch.setattr(report,'BK',str(tmp_path))
    monkeypatch.setattr(report,'wear',lambda:{})
    monkeypatch.setattr(report,'hist',lambda _:[])
    monkeypatch.setattr(report,'cert_days',lambda:70)
    monkeypatch.setattr(report,'sh',lambda _: 'vm2api-test.service loaded failed failed')
    monkeypatch.setattr(action_digest,'deployed',lambda:None)
    monkeypatch.setattr(action_digest,'entry_pages',lambda:{'公益席位': True,'商业首页':True})
    monkeypatch.setattr(action_digest,'capacities',lambda public,now:[('plus',1,3)] if public else None)
    from types import SimpleNamespace
    monkeypatch.setattr(report.shutil,'disk_usage',lambda _:SimpleNamespace(used=40,free=60))
    before = c.total_changes
    data = action_digest.collect(report)
    assert c.total_changes==before
    codes={item['code']:item for item in data['items']}
    assert set(codes)=={'O01','A01','A02','A03','A04','N01','N02','F01'}
    assert 'fresh' in str(codes['A01']['evidence']) and 'stale' in str(codes['A02']['evidence'])
    assert 'retired' not in str(data) and 'private text' not in str(data) and 'secret-token' not in str(data)
    assert codes['F01']['count']==1 and '服务遥测' in data['unknown']
    assert data['facts']['历史过期预占'].startswith('1 条')
    group=action_digest.group_text(data)
    assert all(x not in group for x in ('order-1','slot-1','FB-123','exit-a','private network metadata','历史过期预占','vm2api-test','今日无需'))
    assert action_digest.ADMIN+data['day'] in group
    assert '出口链路待定位' in group and '1 个账号探测不可达，涉及 1 个已关联出口' in group
    assert '商业 未确认' in group and '公益 Plus 1/3' in group
    assert '昨日实收' in group and '昨日注册' in group
    assert group == action_digest.group_text(data,data)


def test_digest_project_progress_uses_runtime_identity_not_restarts():
    name = 'chatshare-public-production-site-1'
    sha = '09b2dcef731636e96b2b73450223af711c655790'
    current = {'revisions':{name:[sha,'2026-11-19T06:11:09Z']}}
    old = {'revisions':{name:['f'*40,'2026-11-18T03:48:29Z']}}
    assert '立即腾位' in action_digest.project_progress(current,old)[0]
    old['revisions'][name][0] = sha
    assert '未观察到' in action_digest.project_progress(current,old)[0]
    assert '未确认' in action_digest.project_progress({},old)[0]


def test_digest_healthy_is_distinct_from_unknown_and_daily_delivery_is_idempotent(monkeypatch,tmp_path):
    data={'version':1,'day':'2026-11-13','generated':'test','items':[],'subjects':{},'unknown':[],'facts':{},'evidence':{}}
    monkeypatch.setattr(report,'NOW_ET',datetime.fromisoformat('2026-11-13T08:00:00-05:00'))
    monkeypatch.setattr(action_digest,'collect',lambda _: data)
    assert '今日无需人工处理' in action_digest.group_text(data)
    assert '今日无需人工处理' not in action_digest.group_text({**data,'unknown':['备份']})
    sent=[]
    def send(msg):
        assert action_digest.read(tmp_path/'2026-11-13.json')==data
        sent.append(msg)
        return {'id':'synthetic-qq-message'}
    with pytest.raises(RuntimeError, match='qq_delivery_unconfirmed'):
        action_digest.deliver(report,lambda _: {},tmp_path)
    assert not (tmp_path/'.last-sent.json').exists()
    assert action_digest.deliver(report,send,tmp_path)
    assert not action_digest.deliver(report,send,tmp_path)
    assert len(sent)==1 and '2026-11-13' in sent[0]
    assert (tmp_path/'.last-sent.json').stat().st_mode & 0o777 == 0o600


def test_campaign_digest_only_includes_actionable_rewards():
    c=sqlite3.connect(':memory:')
    assert action_digest.campaign_attention(c,1000)==[]
    c.executescript("CREATE TABLE campaign_rewards(id,state,error_code,updated_at,created_at);CREATE TABLE campaign_reviews(state);")
    c.executemany('INSERT INTO campaign_rewards VALUES (?,?,?,?,?)',[('ready','ready','',1,1),('done','applied','',1,1),('stuck','executing','retry',1,1),('held','blocked','capacity',900,900)])
    result=action_digest.campaign_attention(c,1000)
    assert len(result)==2 and 'stuck' in result[0] and 'held' in result[1]
    assert all('ready' not in x and 'done' not in x for x in result)
