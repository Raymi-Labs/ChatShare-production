# Falsification record

A suite that has only ever been green is not evidence. For each of the three
highest-value invariants below, this file records the exact one-line revert that
must make the suite fail, the targeted test, and the result of actually running
that revert in a **scratch copy** of the worktree.

Date: 2026-11-20. No repository file was modified for these runs.

Reproduction pattern (POSIX shell):

```sh
scratch=$(mktemp -d)
rsync -a --exclude '__pycache__' --exclude '.pytest_cache' \
  /Users/Zhuanz/chatgpt-mirror/work/commercial-renewal-capacity/mirror/ \
  "$scratch/mirror/"
# apply the one-line revert below with your editor or a small Python script
cd "$scratch/mirror"
PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:.. \
  /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -q <test> --tb=line
```

## 1. Stream completion

**Invariant.** A send stream that ends without `[DONE]` or a semantic
`message_stream_complete` event is an error, not a success. A raw substring is
not enough: `{"text":"[DONE] message_stream_complete"}` is content.

**File / line.** `mirror/mirror/app.py:335`

```python
raise IncompleteStream("stream ended without completion")
```

**One-line revert.**

```python
pass  # FALSIFICATION: completion check removed
```

**Targeted test.**

```
mirror/tests/test_review_runtime.py::test_sse_completion_is_semantic_and_independent_of_chunking
```

**Actual result (scratch copy).**

```
FAILED ...test_sse_completion_is_semantic_and_independent_of_chunking[data: {"text":"[DONE] message_stream_complete"}\n\n-False]
FAILED ...test_sse_completion_is_semantic_and_independent_of_chunking[data: [DONE]-False]
2 failed, 3 passed
exit=1
```

The failure is `Failed: DID NOT RAISE IncompleteStream`. The two cases that
turned red are exactly the false-positive shapes the L1 parser also rejects.

**Corroboration from the acceptance layer.** The synthetic L1 defect harness
(controlled local server, not production) with a stream that omits `[DONE]`
reported:

```
FAIL L1 send-completion ... done=none stream ended without a completion frame
```

## 2. Admission 403 must remain a 4xx refusal

**Invariant.** A 403 from the control-plane admission check is a normal refusal
(`authorize()` returns `False`, the app answers `_no_pass`/401). It must not
become an uncaught `RuntimeError` and therefore a 5xx. This is the shape behind
the 8.5% of sends that returned 500.

**File / line.** `mirror/mirror/ledger_sync.py:167`

```python
if answer.status_code == 403:
    return False
```

**One-line revert.**

```python
if False and answer.status_code == 403:
    return False
```

The 403 then falls through to `if answer.status_code != 200:` and raises
`RuntimeError("authorization unavailable")`.

**Targeted test.**

```
mirror/tests/test_authorization_diagnostics.py::test_denied_grant_remains_normal_refusal
```

**Actual result (scratch copy).**

```
mirror/mirror/ledger_sync.py:171: RuntimeError: authorization unavailable
FAILED tests/test_authorization_diagnostics.py::test_denied_grant_remains_normal_refusal
1 failed in 0.02s
exit=1
```

## 3. Research relation scoping

**Invariant.** The scoped MCP control calls are authorized only by a proven
relation `(parent conversation, tool message, research session)`. No relation
means the call is refused, even when the parent history is readable. This is
the contract that stopped `subscribe` from becoming an account-wide
subscription.

**File / line.** `mirror/mirror/research.py:151`

```python
if relation is None:
    return False
```

**One-line revert.**

```python
if relation is None:
    return True
```

**Targeted test.**

```
mirror/tests/test_research_recovery_contract.py::test_readable_completed_history_without_creation_still_denies_poll
```

**Actual result (scratch copy).**

```
FAILED tests/test_research_recovery_contract.py::test_readable_completed_history_without_creation_still_denies_poll
E   assert 200 == 403
1 failed in 0.07s
exit=1
```

The 200 is the control call being forwarded upstream without a relation. With
the check in place the same request is refused locally and never reaches
upstream (`calls` stays empty in the test).

## What this does and does not establish

- It establishes that the three repository contracts are load-bearing and that
  the targeted tests are sensitive to their removal.
- It does **not** establish that the same contracts hold in production. That
  requires the deployment and the credentials described in `README.md`; this
  worktree was neither deployed nor given production credentials.
- The L1 checks are independent of these unit tests: they assert the
  production-facing outcome (semantic stream end, scoped control status,
  policy reason string) over real HTTP. The defect harness exercised those
  paths locally, but live assertions remain unrun until credentials exist.
