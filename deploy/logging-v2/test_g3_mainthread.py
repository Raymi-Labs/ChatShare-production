"""g3_mainthread.py: stall detector over a fake /proc tree (the real-kernel check is in the plan's evidence)."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import g3_mainthread as g3  # noqa: E402

HZ = 100


class FakeProc:
    """Writes /proc/<pid>/task/<pid>/{stat,status} for a scripted sequence of per-second deltas."""

    def __init__(self, root: Path, pid: int, steps, comm="python"):
        self.root, self.pid, self.steps, self.comm = root, pid, list(steps), comm
        self.vcs, self.ut, self.st, self.i = 1000, 5000, 300, 0
        self.write()

    def write(self):
        d = self.root / str(self.pid) / "task" / str(self.pid)
        d.mkdir(parents=True, exist_ok=True)
        # fields after "(comm) ": state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime ...
        rest = ["R", "1", "1", "1", "0", "-1", "0", "10", "0", "0", "0", str(self.ut), str(self.st)] + ["0"] * 39
        (d / "stat").write_text(f"{self.pid} ({self.comm}) " + " ".join(rest) + "\n")
        (d / "status").write_text(f"Name:\t{self.comm}\nvoluntary_ctxt_switches:\t{self.vcs}\n"
                                  "nonvoluntary_ctxt_switches:\t7\n")

    def sleep(self, _):
        dv, du, ds = self.steps[self.i]
        self.i += 1
        if dv is None:                       # process exits
            for p in sorted((self.root / str(self.pid)).rglob("*"), reverse=True):
                p.unlink() if p.is_file() else p.rmdir()
            return
        self.vcs += dv
        self.ut += du
        self.st += ds
        self.write()


def run(tmp_path, steps, comm="python"):
    fake = FakeProc(tmp_path, 4242, steps, comm)
    ticks = iter(range(10_000))
    lines = []
    code, verdict = g3.sample(4242, len(steps), proc=str(tmp_path), clock=lambda: float(next(ticks)),
                              sleep=fake.sleep, out=lines.append)
    return code, verdict, lines


IDLE = (300, 2, 0)        # serving normally: hundreds of voluntary switches, little CPU
BUSY_YIELDING = (150, 70, 1)
STUCK = (0, 100, 0)       # the 13:33 signature: 0 switches, 100 % user


def test_quiet_loop_passes(tmp_path):
    code, verdict, lines = run(tmp_path, [IDLE] * 30)
    assert code == 0 and verdict.startswith("G3 PASS samples=30 max_stuck_run=0s")
    assert len(lines) == 30


def test_busy_but_yielding_loop_is_not_a_stall(tmp_path):
    code, verdict, _ = run(tmp_path, [BUSY_YIELDING] * 30)
    assert code == 0


def test_the_1333_signature_fails(tmp_path):
    steps = [IDLE] * 8 + [STUCK] * 14 + [IDLE] * 8
    code, verdict, _ = run(tmp_path, steps)
    assert code == 1 and "max_stuck_run=14s" in verdict and "+14s/compute" in verdict


def test_four_stuck_seconds_is_below_the_threshold(tmp_path):
    code, verdict, _ = run(tmp_path, [IDLE] * 5 + [STUCK] * 4 + [IDLE] * 5)
    assert code == 0 and "max_stuck_run=4s" in verdict


def test_stall_still_running_at_the_end_counts(tmp_path):
    code, verdict, _ = run(tmp_path, [IDLE] * 5 + [STUCK] * 6)
    assert code == 1 and "(ongoing)" in verdict


def test_one_voluntary_switch_breaks_a_run(tmp_path):
    steps = [STUCK] * 4 + [(1, 99, 0)] + [STUCK] * 4
    code, _, _ = run(tmp_path, steps)
    assert code == 0


def test_heavy_cpu_below_90_percent_is_not_stuck(tmp_path):
    code, _, _ = run(tmp_path, [(0, 80, 0)] * 10)       # e.g. blocked in a syscall part of the time
    assert code == 0


def test_stall_with_non_sleeping_syscalls_counts(tmp_path):
    # Measured on a Lima VM: a pure-Python loop calling time.monotonic() showed ~45 user + ~55 sys.
    code, verdict, _ = run(tmp_path, [IDLE] * 3 + [(0, 45, 55)] * 13 + [IDLE] * 3)
    assert code == 1 and "max_stuck_run=13s" in verdict and "/syscalls" in verdict


def test_comm_with_spaces_and_parens_parses(tmp_path):
    code, verdict, _ = run(tmp_path, [STUCK] * 6, comm="py (x) y")
    assert code == 1


def test_process_vanishing_is_unknown_not_pass(tmp_path):
    code, verdict, _ = run(tmp_path, [IDLE] * 3 + [(None, 0, 0)] + [IDLE] * 3)
    assert code == 2 and verdict.startswith("G3 UNKNOWN main thread vanished after 3 samples")


def test_missing_pid_is_unknown(tmp_path):
    code, verdict = g3.sample(999999, 3, proc=str(tmp_path), sleep=lambda _: None, out=lambda _: None)
    assert code == 2 and "cannot read" in verdict


def test_container_name_goes_through_docker_inspect_only(tmp_path, monkeypatch):
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "docker-args"
    (fake / "docker").write_text(f'#!/bin/sh\necho "$@" > {log}\necho 4242\n')
    (fake / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:/usr/bin:/bin")
    assert g3.container_pid("chatshare-public-production-mirror-1") == 4242
    assert log.read_text().split() == ["inspect", "-f", "{{.State.Pid}}", "chatshare-public-production-mirror-1"]


def test_stopped_container_is_unknown(tmp_path, monkeypatch):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "docker").write_text("#!/bin/sh\necho 0\n")
    (fake / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:/usr/bin:/bin")
    try:
        g3.container_pid("x")
    except SystemExit as e:
        assert str(e).startswith("G3 UNKNOWN")
    else:
        raise AssertionError("expected SystemExit")
