from datetime import datetime

import ops_reports_v2 as v2


def fake_snapshot(kind, key, prior):
    checks = [
        dict(code=f'H{n:02}', title=title, action=action, summary='测试', state=v2.PASS)
        for n,(title,action) in enumerate(v2.CHECKS,1)
    ]
    shot = dict(version=1, day='2026-11-25', generated='2026-11-25 08:00 EST', checks=checks,
                items=[], evidence={}, facts={}, revisions={})
    return shot, v2.incidents(checks, prior, key), []


def test_calendar_and_dst():
    stamp = datetime(2026,11,2,8,tzinfo=v2.report.ET)
    start, end, lo, hi = v2.period('daily',stamp)
    assert (str(start),str(end),hi-lo)==('2026-11-01','2026-11-02',25*3600)
    start, end, lo, hi = v2.period('weekly',stamp,True)
    assert str(start)=='2026-10-19' and str(end)=='2026-10-26'


def test_healthy_brief_and_unknown_is_not_green():
    shot, _, _ = fake_snapshot('patrol','test',{})
    assert len(v2.render('patrol',shot,'test',False,None,[],None).splitlines())==3
    shot['checks'][0]['state']=v2.UNKNOWN
    out = v2.render('patrol',shot,'test',False,None,[],None)
    assert '未确认 1' in out and '平安' not in out


def test_incident_id_survives_unknown_but_not_recovery():
    item = dict(code='H12',state=v2.BAD)
    prior = v2.incidents([item],{},'first')
    assert item['incident'].startswith('INC-')
    item['state'] = v2.UNKNOWN
    assert v2.incidents([item],prior,'second')==prior
    item['state'] = v2.BAD
    assert v2.incidents([item],prior,'third')==prior
    assert item['continuing']
    item['state'] = v2.PASS
    assert v2.incidents([item],prior,'fourth')=={}
    item['state'] = v2.BAD
    assert v2.incidents([item],{},'fifth')!=prior


def test_unknown_delivery_never_retries(tmp_path):
    calls = []
    def sender(msg):
        calls.append(msg)
        raise TimeoutError
    for _ in range(2):
        assert v2.deliver(tmp_path,tmp_path,'round','patrol',True,fake_snapshot,sender)=='unknown'
    assert len(calls)==1
    assert (tmp_path/'round.snapshot.json').exists()


def test_acceptance_does_not_overwrite_dated_report(tmp_path):
    calls = []
    dated = tmp_path/'2026-11-25.json'
    dated.write_text('{"original":true}')
    def sender(msg):
        calls.append(msg)
        return {'id':'qq-receipt'}
    for _ in range(2):
        assert v2.deliver(tmp_path,tmp_path,'manual','daily',True,fake_snapshot,sender)=='accepted'
    assert len(calls)==1 and '验收' in calls[0]
    assert dated.read_text()=='{"original":true}'
    assert '/2026-11-25' not in calls[0]
