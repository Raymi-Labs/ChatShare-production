#!/usr/bin/env python3
"""G3: is the public mirror's event loop (main thread) stalled by pure CPU work?  Read-only /proc only.

    sudo -n nice -n19 python3 -I - <container> [seconds] < g3_mainthread.py      # on OVH, over stdin
    python3 -I g3_mainthread.py --pid <pid> [seconds]                             # tests / local

Every second it reads /proc/<pid>/task/<pid>/status (voluntary_ctxt_switches) and .../stat (utime,
stime) for the main thread (tid == pid; the mirror image runs `python -m mirror.serve` as PID 1 of
the container, so `docker inspect .State.Pid` is that thread). A second is "stuck" when the thread
made **zero voluntary context switches** and was **on CPU (user + sys) for >= 90 % of the second**.
An asyncio loop that has nothing to do sleeps in epoll (a voluntary switch), so a loop that is
serving normally is never stuck for long. A run of >= 5 consecutive stuck seconds is a stall (plan
4.1 G3; the 13:2x-13:4x production measurements were 7-15 s at user 100 %, sys 0 %). user + sys and
not user alone: on a VM without a vDSO clock the same pure-Python loop shows ~50 % sys (every
time.monotonic() is a syscall that does not sleep), and a user-only rule missed all three test stalls.
Each stall is labelled by its sys share: `compute` when sys <= 10 % of on-CPU time (the 13:3x
production signature: user 100 %, sys 0 %), `syscalls` otherwise (e.g. a loop saturated by I/O, which
also never sleeps; on a VM without a vDSO clock a pure-Python stall shows up as `syscalls` too, so the
label is only meaningful on the production host). Per-thread rchar + wchar are printed for diagnosis;
they do not count socket recv/send, so 0 there does not prove there was no network I/O.

Output: one line per second (UTC time, vcs delta, user/sys ticks, stuck flag), then one verdict line
    G3 PASS samples=150 max_stuck_run=2s
    G3 FAIL samples=150 stalls=13:33:04+14s/compute,13:34:20+7s/compute max_stuck_run=14s
    G3 UNKNOWN <reason>                  (process vanished, pid lookup failed, too few samples)
Exit 0 = PASS, 1 = FAIL, 2 = UNKNOWN. UNKNOWN does not count as passing.
No writes, no ptrace, no signals; docker is only used for `docker inspect`.
"""
import os
import subprocess
import sys
import time

STALL_SECONDS = 5
CPU_SHARE = 0.9


def read_thread(proc, pid):
    base = f"{proc}/{pid}/task/{pid}"
    with open(base + "/stat") as f:
        raw = f.read()
    fields = raw[raw.rindex(")") + 2:].split()           # comm may contain spaces or ')'
    utime, stime = int(fields[11]), int(fields[12])      # stat fields 14 and 15
    vcs = None
    with open(base + "/status") as f:
        for line in f:
            if line.startswith("voluntary_ctxt_switches:"):
                vcs = int(line.split()[1])
    if vcs is None:
        raise RuntimeError("no voluntary_ctxt_switches")
    try:
        with open(base + "/io") as f:
            io = sum(int(row.split()[1]) for row in f if row.startswith(("rchar:", "wchar:")))
    except OSError:
        io = None
    return vcs, utime, stime, io


def kind(user, sys_):
    return "compute" if sys_ <= 0.1 * (user + sys_) else "syscalls"


def sample(pid, seconds, proc="/proc", clock=time.monotonic, sleep=time.sleep, now=time.gmtime, out=print):
    hz = os.sysconf("SC_CLK_TCK")
    rows, run, max_run, stalls = 0, 0, 0, []
    start_of_run, run_user, run_sys = None, 0, 0
    try:
        prev = read_thread(proc, pid)
    except (OSError, ValueError, RuntimeError) as e:
        return 2, f"G3 UNKNOWN cannot read main thread of pid {pid}: {type(e).__name__}"
    t_prev = clock()
    for _ in range(seconds):
        sleep(1)
        try:
            cur = read_thread(proc, pid)
        except (OSError, ValueError, RuntimeError) as e:
            return 2, f"G3 UNKNOWN main thread vanished after {rows} samples: {type(e).__name__}"
        t_cur = clock()
        dt = max(t_cur - t_prev, 1e-6)
        dv, du, ds = cur[0] - prev[0], cur[1] - prev[1], cur[2] - prev[2]
        dio = "-" if cur[3] is None or prev[3] is None else str((cur[3] - prev[3]) // 1024)
        stuck = dv == 0 and du + ds >= CPU_SHARE * hz * dt
        stamp = time.strftime("%H:%M:%S", now())
        out(f"{stamp} vcs={dv:<5d} user={du:<4d} sys={ds:<4d} ioKB={dio:<6} dt={dt:.2f} stuck={int(stuck)}")
        if stuck:
            if run == 0:
                start_of_run, run_user, run_sys = stamp, 0, 0
            run += 1
            run_user += du
            run_sys += ds
            max_run = max(max_run, run)
        else:
            if run >= STALL_SECONDS:
                stalls.append(f"{start_of_run}+{run}s/{kind(run_user, run_sys)}")
            run = 0
        prev, t_prev = cur, t_cur
        rows += 1
    if run >= STALL_SECONDS:
        stalls.append(f"{start_of_run}+{run}s/{kind(run_user, run_sys)}(ongoing)")
    if rows < seconds:
        return 2, f"G3 UNKNOWN only {rows}/{seconds} samples"
    if stalls:
        return 1, f"G3 FAIL samples={rows} stalls={','.join(stalls)} max_stuck_run={max_run}s"
    return 0, f"G3 PASS samples={rows} max_stuck_run={max_run}s"


def container_pid(name):
    out = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", name],
                         capture_output=True, text=True, timeout=20)
    pid = out.stdout.strip()
    if out.returncode or not pid.isdigit() or pid == "0":
        raise SystemExit(f"G3 UNKNOWN docker inspect {name} gave no running pid")
    return int(pid)


def main(argv):
    if len(argv) >= 2 and argv[0] == "--pid":
        pid, rest = int(argv[1]), argv[2:]
    elif argv:
        pid, rest = container_pid(argv[0]), argv[1:]
    else:
        raise SystemExit(__doc__)
    seconds = int(rest[0]) if rest else 150
    code, verdict = sample(pid, seconds)
    print(verdict, flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
