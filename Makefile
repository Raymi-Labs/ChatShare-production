# One gate for local, hooks and CI. `make check` is the only command that may
# merge to main; it runs the static gates and every component suite.
PY ?= $(abspath .venv/bin/python)
export PYTHON_DOTENV_DISABLED=1

.PHONY: check gates agentenv cs suites carpool mirror-mvp mirror control business public-borrow lint

check: gates agentenv cs suites

gates:
	$(PY) tools/gates/check.py --ratchet
	$(PY) -m pytest -q --tb=line -p no:cacheprovider tools/gates/test_check.py
	ruff check .
	$(PY) tools/check_architecture.py

agentenv:
	$(PY) -m pytest -q --tb=line -p no:cacheprovider tools/agentenv/test_wt.py

cs:
	PYTHON_DOTENV_DISABLED=1 $(PY) -m pytest -q --tb=line -p no:cacheprovider tools/cs/test_cs_stack.py

suites: carpool mirror-mvp public-borrow mirror control business

carpool:
	cd carpool && PYTHONPATH=. $(PY) -m pytest -q --tb=line -p no:cacheprovider
mirror-mvp:
	cd mirror-mvp && PYTHONPATH=. $(PY) -m pytest -q --tb=line -p no:cacheprovider
public-borrow:
	PYTHONPATH=. $(PY) -m pytest -q --tb=line -p no:cacheprovider scripts/e2e/release/test_check_public_borrow.py
mirror:
	cd mirror && PYTHONPATH=.:.. $(PY) -m pytest -q --tb=line -p no:cacheprovider tests
control:
	cd mirror/control && PYTHONPATH=.:.. $(PY) -m pytest -q --tb=line -p no:cacheprovider tests
business:
	PYTHONPATH=site:mirror:mirror/control $(PY) -m pytest -q --tb=line -p no:cacheprovider site/tests tests/commercial_acceptance tools/ops_bot tools/logging_v2 deploy/commercial-production/test_check_chrome_cutover.py
