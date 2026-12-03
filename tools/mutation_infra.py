"""Pytest protocol for infrastructure failures in any runtest phase.

AssertionError/TypeError/ValueError remain product failures. Tests may explicitly
raise InfrastructureError or use pytest.mark.infrastructure for dependency probes.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest


class InfrastructureError(RuntimeError):
    pass


def pytest_configure(config):
    config.addinivalue_line('markers', 'infrastructure: a dependency availability probe')


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if not call.excinfo:
        return
    error = call.excinfo.value
    # Network libraries often wrap OSError in their own exception hierarchy.
    infra = isinstance(error, (OSError, TimeoutError, subprocess.SubprocessError, ImportError, InfrastructureError))
    module = type(error).__module__
    name = type(error).__name__
    infra |= module.startswith(('httpx', 'httpcore', 'requests', 'curl_cffi', 'urllib3', 'aiohttp')) and any(
        word in name for word in ('Timeout', 'Connect', 'Transport', 'Network', 'Proxy', 'RequestException'))
    infra |= item.get_closest_marker('infrastructure') is not None
    if report.failed and infra:
        path = os.environ.get('MUTATION_INFRA_REPORT')
        if path:
            with Path(path).open('a') as handle:
                handle.write(json.dumps({'nodeid': item.nodeid, 'phase': report.when, 'type': name}) + '\n')
