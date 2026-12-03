"""Run the injected identity script: browser time must not change between turns."""
import json
import subprocess

import pytest

from mirror.identity import SHIM_SCRIPT


def _offsets(timezone, instants):
    # A separate JS realm keeps the shim's Date/Intl patches out of the runner.
    script = """
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const context = vm.createContext({navigator: {}, window: {}, screen: {}, document: {currentScript: {
  dataset: {csIdentity: JSON.stringify({timezone: input.timezone})}}}});
vm.runInContext(input.shim, context);
console.log(JSON.stringify(vm.runInContext(`
  ${JSON.stringify(input.instants)}.map(value => {
    try {
      const result = new Date(value).getTimezoneOffset();
      return Number.isNaN(result) ? 'NaN' : result;
    } catch (error) { return error.name; }
  })`, context)));
"""
    result = subprocess.run(["node", "-e", script], input=json.dumps({
        "shim": SHIM_SCRIPT, "timezone": timezone, "instants": instants,
    }), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize("timezone,instant,expected", [
    ("America/Los_Angeles", "2026-07-01T12:00:00", 420),
    ("America/Los_Angeles", "2026-12-01T12:00:00", 480),
    ("Asia/Tokyo", "2026-10-18T00:00:00", -540),
    ("UTC", "2026-10-18T00:00:00", 0),
])
def test_offset_does_not_drift_with_milliseconds(timezone, instant, expected):
    assert _offsets(timezone, [f"{instant}.{ms:03d}Z" for ms in (0, 1, 499, 999)]) == [expected] * 4


def test_invalid_date_keeps_native_nan_behavior():
    assert _offsets("America/Los_Angeles", ["invalid"]) == ["NaN"]


def test_offset_still_changes_at_the_daylight_saving_boundary():
    assert _offsets("America/Los_Angeles", [
        "2026-11-01T08:59:59.999Z", "2026-11-01T09:00:00.001Z",
    ]) == [420, 480]
