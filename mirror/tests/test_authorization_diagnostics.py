"""Authority failures remain fail-closed and expose only safe diagnostics."""
from types import SimpleNamespace

import pytest

from mirror import ledger_sync, seats

WHO = seats.Pass(account_id='private-account', seat='pb-12', binding_id='b-12', grant_id='private-grant')

class Session:
    def __init__(self, answer=None, error=None):
        self.answer, self.error = answer, error
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def post(self, *args, **kwargs):
        if self.error: raise self.error
        return self.answer
    get = post

@pytest.mark.parametrize('stage', ['validate', 'hydrate'])
@pytest.mark.parametrize('failure', ['http', 'transport', 'payload'])
async def test_authority_failure_is_diagnosable_without_credentials(monkeypatch, caplog, stage, failure):
    def payload():
        raise ValueError('private-response-body')
    answer = SimpleNamespace(status_code=503 if failure == 'http' else 200, json=payload)
    error = ledger_sync.RequestsError('private-url?token=private-token') if failure == 'transport' else None
    monkeypatch.setattr(ledger_sync, 'AsyncSession', lambda: Session(answer, error))
    sync = ledger_sync.LedgerSync('http://private-host', 'private-key')
    with pytest.raises(RuntimeError):
        await (sync.authorize(WHO) if stage == 'validate' else sync.hydrate(WHO.account_id))
    assert f'authorization stage={stage}' in caplog.text
    assert ('status=503' if failure == 'http' else 'error=') in caplog.text
    assert 'private-' not in caplog.text

async def test_denied_grant_remains_normal_refusal(monkeypatch, caplog):
    monkeypatch.setattr(ledger_sync, 'AsyncSession', lambda: Session(SimpleNamespace(status_code=403)))
    assert await ledger_sync.LedgerSync('http://site', 'key').authorize(WHO) is False
    assert 'authorization stage=' not in caplog.text

@pytest.mark.parametrize('stage', ['validate', 'hydrate'])
@pytest.mark.parametrize('payload', [[], 'private-body', 5, None])
async def test_invalid_authority_shapes_fail_closed(monkeypatch, caplog, stage, payload):
    answer = SimpleNamespace(status_code=200, json=lambda: payload)
    monkeypatch.setattr(ledger_sync, 'AsyncSession', lambda: Session(answer))
    sync = ledger_sync.LedgerSync('http://site', 'key')
    with pytest.raises(RuntimeError, match='authorization unavailable'):
        await (sync.authorize(WHO) if stage == 'validate' else sync.hydrate(WHO.account_id))
    assert 'error=ValueError' in caplog.text
    assert 'private-body' not in caplog.text
