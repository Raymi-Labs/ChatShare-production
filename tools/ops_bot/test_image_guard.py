import json

import image_guard as guard


def test_old_mismatched_image_id_cannot_send(tmp_path):
    path = tmp_path/'image_state.json'
    path.write_text(json.dumps({'signature':[['commercial',True,'old-image'],
                                            ['public',True,'other-image']]}))
    sent=[]
    result=guard.run(path,inspect=lambda _:True,send=sent.append)
    assert result=={'commercial':True,'public':True} and not sent
    assert json.loads(path.read_text())['signature']==[['commercial',True],['public',True]]


def test_stop_alert_is_not_disabled_and_does_not_repeat_until_recovery(tmp_path):
    path=tmp_path/'image_state.json'
    stopped={guard.CONTAINERS['commercial']}
    def inspect(name):
        return name not in stopped
    sent=[]
    guard.run(path,inspect=inspect,send=sent.append)
    guard.run(path,inspect=inspect,send=sent.append)
    assert len(sent)==1 and 'commercial-production-mirror' in sent[0]
    assert '通道应为' not in sent[0] and 'public' not in sent[0]
    stopped.add(guard.CONTAINERS['public'])
    guard.run(path,inspect=inspect,send=sent.append)
    assert len(sent)==2 and 'chatshare-public-production-mirror-1' in sent[1]
    stopped.clear()
    guard.run(path,inspect=inspect,send=sent.append)
    stopped.add(guard.CONTAINERS['commercial'])
    guard.run(path,inspect=inspect,send=sent.append)
    assert len(sent)==3 and sent[2]==sent[0]


def test_check_never_sends_or_writes_state(tmp_path):
    path=tmp_path/'image_state.json'
    assert guard.run(path,check=True,inspect=lambda _:False,send=lambda _:1/0)=={
        'commercial':False,'public':False}
    assert not path.exists()


def test_inspect_only_reads_running_flag(monkeypatch):
    calls=[]
    def docker(args,**_):
        calls.append(args)
        return 'true'
    monkeypatch.setattr(guard.subprocess,'check_output',docker)
    assert guard.inspect_running('container')
    assert calls==[['docker','inspect','--type','container','--format','{{json .State.Running}}','container']]
