"""swap_acceptance.py --rollback: refuses unsafe rollbacks and verifies the restored container."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import swap_acceptance as sa  # noqa: E402


class World:
    def __init__(self):
        self.c = {}
        self.calls = []
        self.die_on_start = set()

    def add(self, name, image, image_id, cid, running=True, labels=None):
        self.c[name] = {"Id": cid, "Image": image_id, "State": {"Running": running}, "RestartCount": 0,
                        "Config": {"Image": image, "Labels": dict(labels or {})}}

    def exists(self, name):
        return name in self.c

    def inspect(self, name):
        import copy
        return copy.deepcopy(self.c[name])

    def call(self, method, path, body=None):
        self.calls.append(path)
        name = path.split("/")[2].split("?")[0]
        if path.endswith("/stop?t=30"):
            self.c[name]["State"]["Running"] = False
        elif "/rename?name=" in path:
            new = path.split("rename?name=")[1]
            assert new not in self.c
            self.c[new] = self.c.pop(name)
        elif path.endswith("/start"):
            self.c[name]["State"]["Running"] = name not in self.die_on_start


@pytest.fixture
def w(monkeypatch):
    world = World()
    monkeypatch.setattr(sa, "exists", world.exists)
    monkeypatch.setattr(sa, "inspect", world.inspect)
    monkeypatch.setattr(sa, "call", world.call)
    return world


N = "chatshare-public-benefit-mirror-1"


def test_rollback_restores_kept_container_and_verifies(w):
    w.add(N + "-before-t1", "old:1", "sha256:old", "id-old", running=False)
    w.add(N, "new:1", "sha256:new", "id-new", labels={sa.TAG_LABEL: "t1"})
    r = sa.rollback(N, "t1", sleep=lambda s: None)
    assert r["ok"] and r["running"] and r["image"] == "old:1"
    assert w.c[N]["Id"] == "id-old"
    assert w.c[N + "-failed-t1"]["Id"] == "id-new"


def test_rollback_refuses_when_current_was_deployed_by_someone_else(w):
    # The reviewer's case: lv2-logrotate's backup still exists, but feedback-fixes
    # has since replaced the container. Rolling back would take that deployment down.
    w.add(N + "-before-lv2-logrotate", "pb:91fc9b0b", "sha256:91f", "id-91f", running=False)
    w.add(N, "pb:16a291a2", "sha256:16a", "id-16a", labels={})
    with pytest.raises(SystemExit, match="not deployed by tag"):
        sa.rollback(N, "lv2-logrotate", sleep=lambda s: None)
    assert w.calls == [] and w.c[N]["Id"] == "id-16a" and w.c[N]["State"]["Running"]


def test_force_overrides_the_tag_check(w):
    w.add(N + "-before-t1", "old:1", "sha256:old", "id-old", running=False)
    w.add(N, "other:9", "sha256:oth", "id-oth", labels={})
    assert sa.rollback(N, "t1", force=True, sleep=lambda s: None)["ok"]


def test_rollback_fails_loudly_when_restored_container_does_not_run(w, capsys):
    w.add(N + "-before-t1", "old:1", "sha256:old", "id-old", running=False)
    w.add(N, "new:1", "sha256:new", "id-new", labels={sa.TAG_LABEL: "t1"})
    w.die_on_start.add(N)
    with pytest.raises(SystemExit, match="rollback_verification_failed: not_running"):
        sa.rollback(N, "t1", wait=2, sleep=lambda s: None)
    assert '"ok": false' in capsys.readouterr().out


def test_rollback_refuses_without_backup(w):
    w.add(N, "new:1", "sha256:new", "id-new", labels={sa.TAG_LABEL: "t1"})
    with pytest.raises(SystemExit, match="does not exist"):
        sa.rollback(N, "t1", sleep=lambda s: None)
    assert w.calls == []


def test_main_refuses_non_acceptance_names(w):
    for bad in ("chatshare-public-production-mirror-1", "commercial-production-site", "lv2drill-x"):
        with pytest.raises(SystemExit, match="refused"):
            sa.main([bad, "--rollback", "t1"])


def test_mount_order_is_not_configuration_drift():
    state = {"Destination": "/state", "Source": "/acceptance/state", "RW": True}
    private = {"Destination": "/run/private", "Source": "/acceptance/private", "RW": False}
    assert sa.same_mounts([state, private], [private, state])
    assert not sa.same_mounts([state, private], [{**private, "RW": True}, state])
    assert not sa.same_mounts([state, private], [state])
