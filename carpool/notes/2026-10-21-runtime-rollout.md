# v3.4.9 host runtime rollout tool

`carpool/deploy/public-slots/runtime_v3_4_9.py` is an operator tool, not an automatic hook. It was not run against production during authoring. Exact source: `/home/ubuntu/chatshare-public-benefit/builds/<fullSHA>/deploy/linux-chrome`. Operator must verify that build directory was extracted from the approved immutable tag; the script records full SHA and all six file hashes, but cannot prove the provenance of an unpacked build directory itself.

```sh
sudo python3 carpool/deploy/public-slots/runtime_v3_4_9.py apply --sha <fullSHA> --tag v3.4.9 --execute
sudo python3 carpool/deploy/public-slots/runtime_v3_4_9.py rollback-preview --tag v3.4.9
sudo python3 carpool/deploy/public-slots/runtime_v3_4_9.py rollback --tag v3.4.9 --execute
```

The nine production runtime instances are allowlisted; the independent candidate is excluded. Preconditions: no nonterminal imports, queued/running slot operations, host jobs or slot jobs; every runtime authenticated localhost health must report idle and ready. Existing dependency files must exactly match; the script reuses current venvs rather than installing dependencies or changing Chrome.

Only the unique production worker container is stopped. Controller is briefly stopped to fence slot changes. Each instance receives a final-order version drop-in, keeps its existing config/profile/proxy/ports, then restarts with verified ready/idle health. Existing drop-ins and effective unit properties are stored in root-readable manifest under production/releases/<tag>/runtime-rollout. Controller configuration changes only runtime_dir/python, retaining private settings and owner/mode. Its unit changes to the candidate controller.py as well.

Worker/controller running state is restored in finally, including partial failure. New jobs can still queue at the site while worker is stopped; the next preflight check rejects them rather than silently running them during rollout. Avoid admin imports/slot operations during rollout. This tool does not freeze visitor chat or lock the business database. After a failure the rollout may be partial: keep manifest and artifact, inspect states and use explicit rollback. Apply refuses any existing target, so never re-run with the same tag expecting it to overwrite files.

Rollback restores only this rollout's drop-ins and the controller version fields; no database, profile, proxy or port restoration. An idle-but-unready runtime or fully stopped failed unit can be rolled back. An active unit whose authenticated health cannot be read is deliberately refused; first inspect and explicitly stop that single failed runtime after establishing it has no active browser. Rollback preserves the immutable new artifact for diagnosis.

The script verifies API runtime readiness, not actual upstream imports or user chat. Final acceptance must include real same-account repair from the user's active local Chrome and retained conversation/task continuity, plus production identity/log checks.

Local tests: `PYTHONPATH=carpool:mirror-mvp /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -q carpool/tests/test_runtime_rollout.py` -> 4 passed. Tests cover read-only DB safety, private config preservation, no-mutation rollback preview, and worker/controller restoration on failure. No deployment was executed.
