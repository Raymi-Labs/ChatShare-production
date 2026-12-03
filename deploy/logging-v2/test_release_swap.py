"""release_swap.py: guards, clone-config swap, verified rollback (fake Docker API)."""
import copy
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_swap as rs  # noqa: E402

REV_OLD = "a" * 40
REV_NEW = "b" * 40


class FakeDocker:
    """In-memory containers/images with the API surface release_swap uses."""

    def __init__(self):
        self.containers = {}
        self.images = {}
        self.calls = []
        self.unhealthy = set()
        self.fail_start = set()
        self.seq = 0

    def add_image(self, ref, rev, extra_labels=None):
        self.images[ref] = {"Id": "sha256:" + (ref.replace(":", "_") * 4)[:64],
                            "Config": {"Labels": {rs.REVISION: rev, **(extra_labels or {})}}}

    def add_container(self, name, image, env=("A=1", "SECRET=s3cret"), net="appnet", mode=None):
        self.seq += 1
        cid = f"{self.seq:064x}"
        img = self.images[image]
        self.containers[name] = {
            "Id": cid, "Name": "/" + name, "Image": img["Id"],
            "State": {"Running": True},
            "Config": {"Image": image, "Env": list(env), "Cmd": ["python", "-m", "app"],
                       "ExposedPorts": {"8899/tcp": {}},
                       "Labels": {"com.docker.compose.service": name, **img["Config"]["Labels"]},
                       "WorkingDir": "/app", "User": "", "Hostname": cid[:12]},
            "HostConfig": {"Memory": 1024, "NetworkMode": mode or net, "Binds": [f"/srv/{name}:/state"],
                           "PortBindings": {"8899/tcp": [{"HostIp": "127.0.0.1", "HostPort": "60431"}]}},
            "Mounts": [{"Type": "bind", "Source": f"/srv/{name}", "Destination": "/state", "Mode": "", "RW": True,
                        "Propagation": "rprivate"}],
            "NetworkSettings": {"Networks": {} if mode else {net: {"Aliases": [name.split("-")[-1], cid[:12]]}}},
        }
        return cid

    # API used by release_swap
    def container(self, name):
        c = self.containers.get(name)
        return copy.deepcopy(c) if c else None

    def image(self, ref):
        i = self.images.get(ref)
        return copy.deepcopy(i) if i else None

    def stop(self, name, t):
        self.calls.append(("stop", name))
        self.containers[name]["State"]["Running"] = False

    def rename(self, name, new):
        self.calls.append(("rename", name, new))
        assert new not in self.containers, "name_conflict"
        c = self.containers.pop(name)
        c["Name"] = "/" + new
        self.containers[new] = c

    def create(self, name, config):
        self.calls.append(("create", name))
        assert name not in self.containers
        self.seq += 1
        cid = f"{self.seq:064x}"
        img = self.images[config["Image"]]
        mode = config["HostConfig"].get("NetworkMode") or ""
        if mode.startswith("container:") and config.get("Hostname"):
            raise RuntimeError("docker_400:/containers/create:conflicting options: hostname and the network mode")
        if mode.startswith("container:") and config.get("ExposedPorts"):
            raise RuntimeError("docker_400:/containers/create:conflicting options: port exposing and the "
                               "container type network mode")
        cfg = {k: copy.deepcopy(v) for k, v in config.items() if k not in ("HostConfig", "NetworkingConfig")}
        if not cfg.get("Hostname"):  # Docker: given hostname kept; else the netns owner's / a fresh id
            cfg["Hostname"] = "holder00000" if mode.startswith("container:") else cid[:12]
        if "ExposedPorts" not in cfg:  # Docker fills it from the image's EXPOSE
            cfg["ExposedPorts"] = {"9999/tcp": {}}
        nets = {}
        for net, info in ((config.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}).items():
            nets[net] = {"Aliases": list(info.get("Aliases") or []) + [cid[:12]]}
        self.containers[name] = {"Id": cid, "Name": "/" + name, "Image": img["Id"], "State": {"Running": False},
                                 "Config": cfg, "HostConfig": copy.deepcopy(config["HostConfig"]),
                                 "Mounts": copy.deepcopy(self._mounts_for(config)),
                                 "NetworkSettings": {"Networks": nets}}

    @staticmethod
    def _mounts_for(config):
        # Real Docker derives Mounts from HostConfig.Binds; so does the fake.
        out = []
        for b in config["HostConfig"].get("Binds") or []:
            src, dst = b.split(":")[:2]
            out.append({"Type": "bind", "Source": src, "Destination": dst, "Mode": "", "RW": True,
                        "Propagation": "rprivate"})
        return out

    def start(self, name):
        self.calls.append(("start", name))
        if name in self.fail_start:
            raise RuntimeError("docker_500:/containers/start")
        self.containers[name]["State"]["Running"] = True

    def probe(self, name, health):
        return name not in self.unhealthy and self.containers[name]["State"]["Running"]


def plan_for(tmp_path, names, stage="drill", drain=None):
    return {"tag": "lv2-test", "stage": stage, "release_dir": str(tmp_path / "rel"),
            "services": [{"name": n, "image": f"img-{n}:new", "revision": REV_NEW,
                          "health": {"port": 8899, "path": "/", "statuses": [200], "tries": 2}} for n in names],
            "drain": drain}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "DRILL_ROOT", str(tmp_path) + "/")
    d = FakeDocker()
    names = ["lv2drill-site", "lv2drill-mirror"]
    for n in names:
        d.add_image(f"img-{n}:old", REV_OLD, {"chatshare.schema_max": "34"})
        d.add_image(f"img-{n}:new", REV_NEW, {"chatshare.schema_max": "35"})
        d.add_container(n, f"img-{n}:old")
    plan = plan_for(tmp_path, names)
    return d, plan, names


def release(plan, d):
    return rs.Release(plan, d, rs.Drain(plan.get("drain")), sleep=lambda s: None)


# ------------------------------------------------------------------ guards
def test_drill_refuses_non_drill_names(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "DRILL_ROOT", str(tmp_path) + "/")
    for bad in ("chatshare-public-production-mirror-1", "commercial-production-site", "random"):
        with pytest.raises(rs.Refused):
            rs.check_plan(plan_for(tmp_path, [bad]), drill=True, stage=None)


def test_production_requires_stage_and_allowlist(tmp_path):
    p = plan_for(tmp_path, ["chatshare-public-production-mirror-1"], stage="production")
    p["release_dir"] = "/opt/chatshare-ops-releases/x/production"
    rs.check_plan(p, drill=False, stage="production")
    with pytest.raises(rs.Refused):  # plan says production, command line says drill
        rs.check_plan(p, drill=True, stage=None)
    with pytest.raises(rs.Refused):
        rs.check_plan(plan_for(tmp_path, ["lv2drill-site"], stage="production"), drill=False, stage="production")


@pytest.mark.parametrize("name", ["commercial-acceptance-site", "chatshare-public-benefit-mirror-1",
                                  "chatshare-public-ingress"])
def test_acceptance_names_always_refused(tmp_path, name):
    for stage, drill in (("production", False), ("drill", True)):
        with pytest.raises(rs.Refused, match="acceptance"):
            rs.check_plan(plan_for(tmp_path, [name], stage=stage), drill=drill, stage=None if drill else stage)


def test_recovery_runtime_actions_are_scoped_to_the_commercial_controller(tmp_path):
    control = "commercial-production-control"
    p = plan_for(tmp_path, [control], stage="production")
    svc = p["services"][0]
    svc["runtime_actions"] = "browser,slots_create"
    rs.check_plan(p, False, "production")
    old = {"Config": {"Env": ["UNCHANGED=sha256:existing",
                              rs._hash_env(rs.RUNTIME_ACTIONS_ENV + "=browser")]}}
    assert rs.expected_identity(svc, old)["Config"]["Env"] == [
        "UNCHANGED=sha256:existing", rs._hash_env(rs.RUNTIME_ACTIONS_ENV + "=browser,slots_create")]
    assert rs.env_for(svc, ["UNCHANGED=value", rs.RUNTIME_ACTIONS_ENV + "=browser"]) == [
        "UNCHANGED=value", rs.RUNTIME_ACTIONS_ENV + "=browser,slots_create"]
    for name, value in [(control, "slots"), ("commercial-production-site", "browser,slots_create")]:
        svc.update(name=name, runtime_actions=value)
        with pytest.raises(rs.Refused, match="invalid runtime_actions"):
            rs.check_plan(p, False, "production")


def test_drill_guard_on_drain_and_marker_paths(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("drillroot")
    monkeypatch.setattr(rs, "DRILL_ROOT", str(tmp_path) + "/")
    gate = {"kind": "public-gate", "tool": "/opt/chatshare-manager/current/public-slots/drain.py",
            "database": "/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3", "owner": "x"}
    with pytest.raises(rs.Refused, match="production"):
        rs.check_plan(plan_for(tmp_path, ["lv2drill-site"], drain=gate), drill=True, stage=None)
    marker = {"kind": "task-marker", "database": str(tmp_path / "production" / "mirror.sqlite3"), "owner": "x"}
    with pytest.raises(rs.Refused, match="production"):
        rs.check_plan(plan_for(tmp_path, ["lv2drill-site"], drain=marker), drill=True, stage=None)
    outside = {"kind": "task-marker", "database": "/srv/other/mirror.sqlite3", "owner": "x"}
    with pytest.raises(rs.Refused, match="under"):
        rs.check_plan(plan_for(tmp_path, ["lv2drill-site"], drain=outside), drill=True, stage=None)
    p = plan_for(tmp_path, ["lv2drill-site"])
    p["release_dir"] = "/opt/chatshare-ops-releases/production-x"
    with pytest.raises(rs.Refused):
        rs.check_plan(p, drill=True, stage=None)
    # the drain program may live outside the drill root as long as its database is inside
    ok = {"kind": "public-gate", "tool": "/opt/chatshare-manager/current/public-slots/drain.py",
          "database": str(tmp_path / "pub" / "public.sqlite3"), "owner": "x"}
    rs.check_plan(plan_for(tmp_path, ["lv2drill-site"], drain=ok), drill=True, stage=None)


def test_symlinked_drain_database_into_prod_dir_is_refused(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("drillroot")
    monkeypatch.setattr(rs, "DRILL_ROOT", str(tmp_path) + "/")
    prod = tmp_path / "x-production-state"
    prod.mkdir()
    (prod / "public.sqlite3").write_text("")
    link = tmp_path / "innocent"
    link.symlink_to(prod)
    gate = {"kind": "task-marker", "database": str(link / "public.sqlite3"), "owner": "x"}
    with pytest.raises(rs.Refused, match="production"):
        rs.check_plan(plan_for(tmp_path, ["lv2drill-site"], drain=gate), drill=True, stage=None)


def test_main_requires_drill_or_stage(tmp_path, world):
    d, plan, _ = world
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(plan))
    with pytest.raises(SystemExit):
        rs.main(["preview", str(f)], docker=d)


# ------------------------------------------------------------------ apply / rollback
def test_apply_swaps_only_image_and_keeps_identity(world):
    d, plan, names = world
    before = {n: rs.normalize(d.container(n)) for n in names}
    state = release(plan, d).apply()
    assert state["phase"] == "applied"
    for n in names:
        cur = d.container(n)
        assert cur["Config"]["Labels"][rs.REVISION] == REV_NEW
        assert cur["Config"]["Labels"]["com.docker.compose.service"] == n  # old labels kept
        assert cur["Config"]["Labels"]["chatshare.schema_max"] == "35"  # image labels win
        assert rs.normalize(cur)["Config"]["Env"] == before[n]["Config"]["Env"]
        assert cur["HostConfig"] == d.container(n + "-before-lv2-test")["HostConfig"]
        assert not d.container(n + "-before-lv2-test")["State"]["Running"]
    assert not any(c[0] == "compose" for c in d.calls)
    rel = Path(plan["release_dir"])
    assert oct(rel.stat().st_mode & 0o777) == "0o700"
    snap = (rel / "before.json").read_text()
    assert "s3cret" not in snap and "SECRET=sha256:" in snap


def test_rollback_restores_same_containers_in_reverse_order(world):
    d, plan, names = world
    old_ids = {n: d.container(n)["Id"] for n in names}
    snap = {n: rs.normalize(d.container(n)) for n in names}
    r = release(plan, d)
    r.apply()
    d.calls.clear()
    state = r.rollback()
    assert state["phase"] == "rolled_back"
    for n in names:
        cur = d.container(n)
        assert cur["Id"] == old_ids[n] and cur["State"]["Running"]
        assert rs.full_diff(rs.normalize(cur), snap[n]) == []
        assert d.container(n + "-failed-lv2-test") is not None
    starts = [c[1] for c in d.calls if c[0] == "start"]
    assert starts == list(reversed(names))
    ok, rows = r.verify()
    assert ok, rows


def test_rollback_fails_loudly_when_restored_container_does_not_run(world):
    d, plan, names = world
    r = release(plan, d)
    r.apply()
    real_start = d.start
    restored = names[0]  # rollback goes in reverse order; the first service is restored last

    def start_but_die(name):
        real_start(name)
        if name == restored and d.containers[name]["Config"]["Labels"][rs.REVISION] == REV_OLD:
            d.containers[name]["State"]["Running"] = False  # the old container exits right after start
    d.start = start_but_die
    with pytest.raises(RuntimeError, match="not_running"):
        r.rollback()


def test_rollback_fails_when_restored_container_unhealthy(world):
    d, plan, names = world
    r = release(plan, d)
    r.apply()
    d.unhealthy.add(names[-1])
    with pytest.raises(RuntimeError, match="restored_unhealthy"):
        r.rollback()


def test_rollback_refuses_if_someone_redeployed_since(world):
    d, plan, names = world
    r = release(plan, d)
    r.apply()
    # another terminal replaces the first service with its own container
    d.rename(names[0], names[0] + "-before-other")
    d.add_image("other:1", "c" * 40)
    d.add_container(names[0], "other:1")
    with pytest.raises(rs.Refused, match="no longer"):
        r.rollback()
    assert d.container(names[0])["Config"]["Image"] == "other:1"  # untouched


def test_apply_failure_restores_everything_swapped_so_far(world):
    d, plan, names = world
    old_ids = {n: d.container(n)["Id"] for n in names}
    d.unhealthy.add(names[1])  # second service fails health after swap
    with pytest.raises(RuntimeError, match="health_check_failed"):
        release(plan, d).apply()
    for n in names:
        assert d.container(n)["Id"] == old_ids[n] and d.container(n)["State"]["Running"]
    state = json.loads((Path(plan["release_dir"]) / "state.json").read_text())
    assert state["phase"] == "apply_failed_restored"
    with pytest.raises(rs.Refused):
        release(plan, d).rollback()


def test_apply_refuses_wrong_revision_label(world):
    d, plan, names = world
    d.images[f"img-{names[0]}:new"]["Config"]["Labels"][rs.REVISION] = "d" * 40
    with pytest.raises(rs.Refused, match="revision"):
        release(plan, d).apply()
    assert d.calls == []


def test_apply_refuses_if_backup_name_exists(world):
    d, plan, names = world
    d.add_container(names[0] + "-before-lv2-test", f"img-{names[0]}:old")
    with pytest.raises(rs.Refused, match="exists"):
        release(plan, d).apply()


def test_container_network_mode_has_no_endpoints_config(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "DRILL_ROOT", str(tmp_path) + "/")
    d = FakeDocker()
    d.add_image("old:1", REV_OLD)
    d.add_image("new:1", REV_NEW)
    d.add_container("lv2drill-x", "old:1", mode="container:lv2drill-holder")
    plan = plan_for(tmp_path, ["lv2drill-x"])
    plan["services"][0]["image"] = "new:1"
    captured = {}
    real = d.create

    def spy(name, config):
        captured.update(config)
        real(name, config)
    d.create = spy
    release(plan, d).apply()
    assert "NetworkingConfig" not in captured
    assert "Hostname" not in captured  # Docker: "conflicting options: hostname and the network mode"
    assert captured["HostConfig"]["NetworkMode"] == "container:lv2drill-holder"


def test_bridge_network_clone_keeps_old_hostname(world):
    # Matches what the production clones did (new container keeps the old Hostname).
    d, plan, names = world
    old_host = d.container(names[0])["Config"]["Hostname"]
    captured = {}
    real = d.create

    def spy(name, config):
        captured.setdefault(name, config)
        real(name, config)
    d.create = spy
    release(plan, d).apply()
    assert captured[names[0]]["Hostname"] == old_host
    assert d.container(names[0])["Config"]["Hostname"] == old_host


# ------------------------------------------------------------------ drain hooks
def _tasks_db(path, running):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE IF NOT EXISTS pb_tasks(id INTEGER PRIMARY KEY, state TEXT)")
        c.execute("DELETE FROM pb_tasks")
        c.executemany("INSERT INTO pb_tasks(state) VALUES (?)", [("running",)] * running)


def test_task_marker_drain_writes_and_removes_marker(world, tmp_path):
    d, plan, names = world
    db = tmp_path / "commercial" / "mirror.sqlite3"
    _tasks_db(db, 0)
    plan["drain"] = {"kind": "task-marker", "database": str(db), "owner": "lv2-test", "timeout": 5}
    rs.check_plan(plan, drill=True, stage=None)
    seen = []
    real = d.stop

    def stop(name, t):
        seen.append(json.loads((db.parent / "deployment-drain.json").read_text())["phase"])
        real(name, t)
    d.stop = stop
    release(plan, d).apply()
    assert seen and set(seen) == {"sealed"}
    assert not (db.parent / "deployment-drain.json").exists()


def test_task_marker_refuses_when_another_release_drains(world, tmp_path):
    d, plan, _ = world
    db = tmp_path / "commercial" / "mirror.sqlite3"
    _tasks_db(db, 0)
    (db.parent / "deployment-drain.json").write_text(json.dumps({"owner": "someone-else", "phase": "draining"}))
    plan["drain"] = {"kind": "task-marker", "database": str(db), "owner": "lv2-test"}
    with pytest.raises(RuntimeError, match="another_release"):
        release(plan, d).apply()
    assert d.calls == []
    assert json.loads((db.parent / "deployment-drain.json").read_text())["owner"] == "someone-else"


def test_public_gate_calls_begin_seal_resume_and_resumes_on_failure(world, tmp_path):
    d, plan, names = world
    db = tmp_path / "public" / "public.sqlite3"
    plan["drain"] = {"kind": "public-gate", "tool": "/x/drain.py", "database": str(db), "owner": "lv2-test",
                     "start_below": 5}
    calls = []

    class Out:
        def __init__(self, data):
            self.returncode, self.stdout = 0, json.dumps(data)

    def fake_run(cmd, **kw):
        action = cmd[3]
        calls.append(action)
        assert cmd[5] == str(db) and cmd[7] == "lv2-test"
        return Out({"running_tasks": 0, "phase": action})
    d.unhealthy.add(names[0])
    r = rs.Release(plan, d, rs.Drain(plan["drain"], run=fake_run, sleep=lambda s: None), sleep=lambda s: None)
    with pytest.raises(RuntimeError):
        r.apply()
    assert calls[:1] == ["status"] and "begin" in calls and "seal" in calls and calls[-1] == "resume"


def test_skip_drain_never_touches_database(world, tmp_path):
    d, plan, _ = world
    plan["drain"] = {"kind": "task-marker", "database": str(tmp_path / "nope" / "mirror.sqlite3"), "owner": "x"}
    r = rs.Release(plan, d, rs.Drain(plan["drain"], skip=True), sleep=lambda s: None)
    r.apply()
    assert not (tmp_path / "nope").exists()


def test_normalize_hides_env_values_and_own_aliases(world):
    d, _, names = world
    n = rs.normalize(d.container(names[0]))
    assert all("s3cret" not in e for e in n["Config"]["Env"])
    cid = d.container(names[0])["Id"]
    assert cid[:12] not in n["Networks"]["appnet"]


def test_wrong_cmd_entrypoint_is_refused(world, tmp_path):
    # 模拟公益站镜像 CMD 指向了商业 app（2026-11-28 事故复现）
    d = FakeDocker()
    name = "chatshare-public-production-site-1"
    img_ref = "img-public-site:wrong"
    d.add_image(img_ref, "a" * 40, {"chatshare.schema_max": "50"})
    # 商业 app 入口被错误打包进公益镜像
    d.images[img_ref]["Config"]["Cmd"] = ["python", "-m", "carpool.serve"]
    d.add_container(name, "img-public-site:wrong")
    d.containers[name]["Mounts"] = [{"Destination": "/state", "Type": "bind", "Source": "/opt/state"}]
    p = plan_for(tmp_path, [name], stage="production")
    p["services"][0]["image"] = img_ref
    p["services"][0]["revision"] = "a" * 40
    # 换一张不同的旧容器镜像，让 preflight 不会因 same-image 拒绝
    d.add_image("img-public-site:old", "c" * 40, {"chatshare.schema_max": "49"})
    d.containers[name]["Image"] = d.images["img-public-site:old"]["Id"]
    r = rs.Release(p, d, rs.Drain(None))
    with pytest.raises(rs.Refused, match="carpool.public_web"):
        r.preflight()


def test_correct_cmd_entrypoint_passes_preflight(world, tmp_path):
    d = FakeDocker()
    name = "chatshare-public-production-site-1"
    img_ref = "img-public-site:correct"
    d.add_image(img_ref, "b" * 40, {"chatshare.schema_max": "50"})
    d.images[img_ref]["Config"]["Cmd"] = ["python", "-m", "carpool.public_web:application"]
    d.add_container(name, img_ref)
    d.containers[name]["Mounts"] = [{"Destination": "/state", "Type": "bind", "Source": "/opt/state"}]
    # old image is different so preflight doesn't reject same-image
    d.add_image("img-public-site:old", "d" * 40, {"chatshare.schema_max": "49"})
    d.containers[name]["Image"] = d.images["img-public-site:old"]["Id"]
    p = plan_for(tmp_path, [name], stage="production")
    p["services"][0]["image"] = img_ref
    p["services"][0]["revision"] = "b" * 40
    r = rs.Release(p, d, rs.Drain(None))
    rows = r.preflight()
    assert len(rows) == 1

    d, plan, names = world
    db = tmp_path / "public" / "public.sqlite3"
    plan["drain"] = {"kind": "public-gate", "tool": "/x/drain.py", "database": str(db), "owner": "lv2-test",
                     "start_below": 0, "max_wait": 0}

    class Out:
        returncode, stdout = 0, json.dumps({"running_tasks": 2})
    calls = []
    r = rs.Release(plan, d, rs.Drain(plan["drain"], run=lambda cmd, **kw: calls.append(cmd[3]) or Out(),
                                     sleep=lambda s: None), sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="no_quiet_moment"):
        r.apply()
    assert set(calls) == {"status"}  # never began, sealed or resumed the gate
    assert d.calls == []
    state = json.loads((Path(plan["release_dir"]) / "state.json").read_text())
    assert state["phase"] == "aborted_unchanged"
    with pytest.raises(rs.Refused, match="aborted_unchanged"):
        r.rollback()


def test_cs_check_field_is_accepted_by_check_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "DRILL_ROOT", str(tmp_path) + "/")
    p = plan_for(tmp_path, ["lv2drill-site"])
    p["cs_check"] = {
        "cmd": ["python3", "tools/cs_check.py", "--env", "acceptance"],
        "timeout": 120,
    }
    # check_plan must not raise — cs_check is an optional post-deploy field
    result = rs.check_plan(p, drill=True, stage=None)
    assert len(result) == 1


def test_cs_check_failure_raises_after_swap(world, tmp_path):
    d, plan, names = world
    plan["cs_check"] = {"cmd": ["python3", "tools/cs_check.py", "--env", "acceptance"]}

    class R:
        returncode = 1
        stdout = "1 failed"

    import unittest.mock as m
    with m.patch("subprocess.run", return_value=R()):
        r = rs.Release(plan, d, rs.Drain(None), sleep=lambda s: None)
        with pytest.raises(RuntimeError, match="cs_check_failed"):
            r.apply()


def test_preflight_matches_live_site_commands_and_mounts(tmp_path):
    d = FakeDocker()
    for name, command, mount in (
        ("commercial-production-site", ["python", "-m", "chatshare_site"], "/state"),
        ("chatshare-public-production-site-recovered",
         ["python", "-m", "uvicorn", "carpool.public_web:application", "--factory"],
         "/public-state"),
    ):
        old, new = f"{name}:old", f"{name}:new"
        d.add_image(old, REV_OLD)
        d.add_image(new, REV_NEW)
        d.add_container(name, old)
        d.containers[name]["Config"]["Cmd"] = command
        d.containers[name]["Mounts"][0]["Destination"] = mount
        d.images[new]["Config"]["Cmd"] = command
        plan = plan_for(tmp_path, [name], stage="production")
        plan["services"][0].update(image=new, revision=REV_NEW)
        rs.check_plan(plan, False, "production")
        rel = release(plan, d)
        assert len(rel.preflight()) == 1
        d.images[new]["Config"]["Cmd"] = ["python", "-m", "mirror.serve"]
        with pytest.raises(rs.Refused, match="Wrong image"):
            rel.preflight()
        d.images[new]["Config"]["Cmd"] = command
        d.containers[name]["Mounts"][0]["Type"] = "tmpfs"
        with pytest.raises(rs.Refused, match="bind mount"):
            rel.preflight()


