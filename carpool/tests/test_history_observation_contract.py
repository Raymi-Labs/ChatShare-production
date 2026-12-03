"""Mirror history metadata must survive the site's existing event contract."""
import json
from pathlib import Path

from carpool.logging import Event


def test_history_admission_and_defer_are_accepted_by_site(capsys, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "mirror-mvp"))
    from mirror import observability as obs
    token = obs.CURRENT.set(obs.Context(account='synthetic-account', seat='synthetic-seat'))
    try:
        obs.emit('upstream', 'upstream.request', path='/backend-api/conversation/{segment}',
                 method='GET', detail='history reader foreground; budget shared_inflight')
        obs.emit('health', 'health.skip', status=503,
                 detail='history reader recovery; reason foreground_budget')
    finally:
        obs.CURRENT.reset(token)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    accepted = []
    for row in rows:
        for key in ('ts','trace','cat','evt','origin_class','host','route_template','stage','reason'):
            row.pop(key, None)
        accepted.append(Event(**row))
    assert len(accepted) == 2
    assert all(r.account_id == 'synthetic-account' for r in accepted)
    assert accepted[1].upstream_status == 0  # Local defer is not an upstream 429.
