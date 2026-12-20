"""The stress run: ZERO's real server at each load, every stage timed.

For each load (sessions side by side): a throwaway home (its config names the
model server's model and mode), the probed server started on it, one warm-up session
(its turns not counted, as OpenClaw's warm turns), then the window: the
sessions (sessions.py, SESSIONS_PER_PROCESS to a process), the full screen
following session 0 (screen_probe.py), a probe from outside on a fixed
cadence, uncoordinated with the load (OpenClaw's), and the server's CPU and
memory read from /proc. Then the server is stopped and every home, socket,
process and scratch folder the level made is removed. A level that strains the
machine (memory short, the server's own memory past its cap) stops early, said
in its findings.

    python -m dev.stress.run [--loads 1 10 50 100 200] [--out DIR]
writes DIR/results.json and, by report.py, DIR/baseline.md. Run from the
checkout root. It needs no key and calls no paid model.
"""

import argparse
import ast
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from client.connection import request  # noqa: E402
from dev import lab
from dev.stress import report  # noqa: E402
from dev.stress.model_server import KINDS, workload_kind
from dev.stress.sessions import MODEL, MODE
from dev.stress.stats import summary, worst_each_second  # noqa: E402
from components.model.servers import key_envs  # noqa: E402
from paths import Paths  # noqa: E402

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1]
PYTHON = sys.executable
LOADS = (1, 10, 50, 100, 200)
# Dedicated cache folders: run scratch stays separate from --against worktrees
RUNS_DIR = Path.home() / ".cache" / "zero-stress-runs"
WORKTREES_DIR = Path.home() / ".cache" / "zero-stress-worktrees"
BASELINES_DIR = Path.home() / ".cache" / "zero-stress-baselines"
PRESERVED_CACHE_DIRS = frozenset({RUNS_DIR.name, WORKTREES_DIR.name, BASELINES_DIR.name})
# Each load runs at least this many turns, so one session has samples too
LEAST_TURNS = 30
TURNS_EACH = 3
SESSIONS_PER_PROCESS = 25
# How often the outside probe asks, in seconds: hello, and the list
HELLO_EVERY_SECONDS = 0.1
LIST_EVERY_SECONDS = 0.5
# How often the server's CPU and memory are read, in seconds
SAMPLE_EVERY_SECONDS = 0.5
# A level stops early below this much memory left on the machine, or with the
# server past this much of its own (MiB)
LEAST_FREE_MIB = 2048
MOST_SERVER_MIB = 6144
# A level's own cap, in seconds
LEVEL_SECONDS = 1200
# The model server's context window, as models.toml says it
CONTEXT_WINDOW = 200_000


def models_toml(port):
    return (f'[load]\ntitle = "The stress run\'s model server"\n'
            f'url = "http://127.0.0.1:{port}/v1"\n'
            'api = "chat_completions"\n'
            f"context_window = {CONTEXT_WINDOW}\n")


def server_env(home):
    """The server's environment: this one, less ZERO's variables and any
    model key, with ZERO_HOME on the throwaway home. TMPDIR is left as it is,
    so the sandbox's scratch folders land where a user's do."""
    keys = set(key_envs())
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ZERO_") and k not in keys}
    env["ZERO_HOME"] = str(home)
    # Keep throwaway stress homes isolated from the host desktop keyring.
    env["ZERO_CUSTODY_BACKEND"] = "local_file"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class Sampler:
    """The server's CPU (its own, and its commands', which it waits for) and
    memory, and the machine's memory left, every SAMPLE_EVERY_SECONDS."""

    def __init__(self, pid):
        self.pid = pid
        self.rows = []
        self.strained = None
        self.stop = threading.Event()
        self.ticks = os.sysconf("SC_CLK_TCK")

    def read(self):
        stat = Path(f"/proc/{self.pid}/stat").read_text()
        fields = stat[stat.rindex(")") + 2:].split()
        own = (int(fields[11]) + int(fields[12])) / self.ticks
        children = (int(fields[13]) + int(fields[14])) / self.ticks
        threads = int(fields[17])
        status = Path(f"/proc/{self.pid}/status").read_text()
        rss = next(int(line.split()[1]) for line in status.splitlines()
                   if line.startswith("VmRSS:")) / 1024
        meminfo = Path("/proc/meminfo").read_text()
        free = next(int(line.split()[1]) for line in meminfo.splitlines()
                    if line.startswith("MemAvailable:")) / 1024
        load = float(Path("/proc/loadavg").read_text().split()[0])
        return own, children, threads, rss, free, load

    def run(self):
        last = None
        while not self.stop.wait(SAMPLE_EVERY_SECONDS):
            try:
                now = time.monotonic()
                own, children, threads, rss, free, load = self.read()
            except (OSError, ValueError, StopIteration):
                continue
            if last is not None:
                seconds = now - last[0]
                self.rows.append({
                    "at": now,
                    "cpu_percent": 100 * (own - last[1]) / seconds,
                    "commands_cpu_percent": 100 * (children - last[2]) / seconds,
                    "threads": threads, "rss_mib": rss, "free_mib": free,
                    "load_average": load,
                })
            last = (now, own, children)
            if free < LEAST_FREE_MIB:
                self.strained = f"the machine had {free:.0f} MiB left"
            elif rss > MOST_SERVER_MIB:
                self.strained = f"the server reached {rss:.0f} MiB"

    def start(self):
        threading.Thread(target=self.run, name="stress-sampler", daemon=True).start()
        return self


class OutsideProbe:
    """Requests on a fixed cadence, whatever the load does: server/hello, and
    session/list (the whole list, under the database's lock)."""

    def __init__(self, socket):
        self.socket = socket
        self.samples = {"outside: server/hello answered": [],
                        "outside: session/list answered": []}
        self.failed = 0
        self.stop = threading.Event()

    def ask(self, name, payload):
        at = time.monotonic()
        try:
            reply = request(self.socket, payload, timeout=60)
        except Exception:
            self.failed += 1
            return
        if not reply.get("ok"):
            self.failed += 1
            return
        self.samples[name].append((at, time.monotonic() - at))

    def run(self, name, payload, every):
        due = time.monotonic()
        while not self.stop.is_set():
            self.ask(name, payload)
            due += every
            wait = due - time.monotonic()
            if wait > 0:
                self.stop.wait(wait)
            else:
                # Behind its cadence: the next ask goes now, none is skipped
                # quietly, and the lag shows in the samples
                due = time.monotonic()

    def start(self):
        from protocol import version

        hello = {"message": "server/hello", "protocol": version.PROTOCOL}
        listing = {"message": "session/list", "protocol": version.PROTOCOL}
        for name, payload, every in (
                ("outside: server/hello answered", hello, HELLO_EVERY_SECONDS),
                ("outside: session/list answered", listing, LIST_EVERY_SECONDS)):
            threading.Thread(target=self.run, args=(name, payload, every),
                             daemon=True, name="stress-outside").start()
        return self


def wait_for_server(socket, process, seconds=60):
    from protocol import version

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("the probed server exited as it started")
        try:
            if request(socket, {"message": "server/hello",
                                "protocol": version.PROTOCOL},
                       timeout=5).get("ok"):
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("the probed server didn't answer in time")


def sessions_processes(env, level, count, turns, start, label, *, kinds, first=0):
    """The sessions' processes, SESSIONS_PER_PROCESS each: (process, its
    findings' file)."""
    found = []
    work, sids = level / "work", level / f"sids-{label}"
    sids.mkdir(exist_ok=True)
    for begin in range(first, first + count, SESSIONS_PER_PROCESS):
        share = min(SESSIONS_PER_PROCESS, first + count - begin)
        out = level / f"sessions-{label}-{begin}.json"
        process = subprocess.Popen(
            [PYTHON, str(HERE / "sessions.py"), str(out), str(begin), str(share),
             str(turns), repr(start), str(work), str(sids), *kinds],
            env=env, cwd=level, stdout=subprocess.DEVNULL,
            stderr=open(level / f"sessions-{label}-{begin}.log", "w"))
        found.append((process, out))
    return found


def finished(processes, deadline):
    """Wait for each; past the deadline the rest are killed. True if all ended
    on their own."""
    whole = True
    for process, _ in processes:
        try:
            process.wait(timeout=max(deadline - time.monotonic(), 0.1))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            whole = False
    return whole


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def model_stats(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/stats?reset=1",
                                timeout=10) as reply:
        return json.load(reply)


def stop_server(socket, process):
    from protocol import version

    try:
        request(socket, {"message": "server/stop", "protocol": version.PROTOCOL,
                         "id": "stress-stop", "force": True,
                         "reason": "stopped"}, timeout=30)
    except Exception:
        pass
    try:
        process.wait(timeout=60)
        return True
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        return False


def processes_of(home):
    """The PIDs of processes whose environment names this run's home."""
    mark = f"ZERO_HOME={home}".encode()
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if mark in (entry / "environ").read_bytes().split(b"\0"):
                found.append(int(entry.name))
        except OSError:
            continue
    return found


def clean_up(level, home):
    """Every process, scratch folder and file the level made, gone; what was
    left over, said."""
    left = {}
    pids = processes_of(home)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    if pids:
        left["processes_killed"] = len(pids)
    listing = level / "scratch-folders.txt"
    stayed = 0
    if listing.exists():
        for line in listing.read_text().splitlines():
            folder = Path(line.strip())
            if folder.name.startswith("agent-tmp-") and folder.exists():
                stayed += 1
                shutil.rmtree(folder, ignore_errors=True)
    if stayed:
        left["scratch_folders_removed"] = stayed
    shutil.rmtree(level, ignore_errors=True)
    return left


def client_stages(turns, start, end, kinds):
    """A message's wait, the first word's and a turn's, as the sessions saw
    them, within the window."""
    rows = [t for t in turns if start <= t["sent"] <= end]
    stages = {
        "message: a message's wait (sent to acked)":
            [(t["sent"], t["acked"] - t["sent"]) for t in rows],
        "message: the first word's wait (sent to the first reply)":
            [(t["sent"], t["first_word"] - t["sent"]) for t in rows
             if t["first_word"] is not None],
        "message: a turn, whole (sent to its end)":
            [(t["sent"], t["ended"] - t["sent"]) for t in rows
             if t["ended"] is not None],
    }
    for kind in kinds:
        stages[f"message: a {kind} turn, whole"] = [
            (t["sent"], t["ended"] - t["sent"]) for t in rows
            if t["ended"] is not None and t["kind"] == kind]
    return stages


def resources(rows):
    found = {}
    for name in ("cpu_percent", "commands_cpu_percent", "threads", "rss_mib",
                 "free_mib", "load_average"):
        found[name] = summary([r[name] for r in rows])
    return found


def is_stress_run_dir(path):
    """True only for folders carrying a stress run's own marker files."""
    if not path.is_dir():
        return False
    return (path / "run.pid").is_file() or any(path.glob("load-*"))


def sweep_killed_runs(log, cache_dir=None):
    """Remove leftover stress run folders whose process is gone.

    Only folders carrying `run.pid` or `load-*` are swept; the container
    directories (`zero-stress-runs`, `zero-stress-worktrees`) and unrelated
    `zero-stress-*` folders are never touched.
    """
    cache = Path(cache_dir) if cache_dir is not None else Path.home() / ".cache"
    candidates = []
    runs = cache / RUNS_DIR.name
    if runs.is_dir():
        candidates.extend(sorted(runs.iterdir()))
    for legacy in sorted(cache.glob("zero-stress-*")):
        if legacy.name not in PRESERVED_CACHE_DIRS:
            candidates.append(legacy)
    for base in candidates:
        if not is_stress_run_dir(base):
            continue
        pid_file = base / "run.pid"
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text().strip())
                os.kill(pid, 0)
                continue
            except (OSError, ValueError):
                pass
        for level in base.glob("load-*"):
            clean_up(level, level / "home")
        shutil.rmtree(base, ignore_errors=True)
        log(f"removed what a killed run left in {base}")


def run_level(load, base, model_port, log, keep, kinds):
    level = base / f"load-{load}"
    home = level / "home"
    home.mkdir(parents=True, mode=0o700)
    (level / "work").mkdir()
    (home / "config.toml").write_text(f'model = "{MODEL}"\nmode = "{MODE}"\n')
    (home / "models.toml").write_text(models_toml(model_port))
    env = server_env(home)
    socket = None
    found = {"load": load}
    server = None
    try:
        out, window = level / "probes.json", level / "window.json"
        server = subprocess.Popen(
            [PYTHON, str(HERE / "probed_server.py"), str(out), str(window),
             str(level / "scratch-folders.txt")],
            env=env, cwd=level, stdout=open(level / "server.log", "w"),
            stderr=subprocess.STDOUT, start_new_session=True)
        socket = Paths(home).socket
        wait_for_server(socket, server)
        log(f"load {load}: server up (pid {server.pid}); warming up")
        warm = sessions_processes(env, level, 1, 3, time.monotonic(), "warm",
                                  kinds=kinds, first=10_000)
        finished(warm, time.monotonic() + 300)
        turns = max(TURNS_EACH, math.ceil(LEAST_TURNS / load))
        sampler = Sampler(server.pid).start()
        outside = OutsideProbe(socket).start()
        start = time.monotonic() + 1.0
        sessions = sessions_processes(env, level, load, turns, start, "run", kinds=kinds)
        log(f"load {load}: {load} sessions x {turns} turns started")
        screen = None
        stop_file = level / "screen.stop"
        sid0 = level / "sids-run" / "0"
        deadline = time.monotonic() + 120
        while not sid0.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if sid0.exists():
            screen = subprocess.Popen(
                [PYTHON, str(HERE / "screen_probe.py"), str(level / "screen.json"),
                 sid0.read_text(), str(stop_file), str(window)],
                env=env, cwd=level, stdout=subprocess.DEVNULL,
                stderr=open(level / "screen.log", "w"))
        ended = time.monotonic() + LEVEL_SECONDS
        whole = True
        while any(p.poll() is None for p, _ in sessions):
            if sampler.strained or time.monotonic() > ended:
                whole = False
                break
            time.sleep(0.5)
        whole = finished(sessions, time.monotonic() + 1) and whole
        end = time.monotonic()
        window.write_text(json.dumps({"from": start, "to": end}))
        stop_file.write_text("")
        if screen is not None:
            try:
                screen.wait(timeout=60)
            except subprocess.TimeoutExpired:
                screen.kill()
                screen.wait()
        outside.stop.set()
        sampler.stop.set()
        found["model_server"] = model_stats(model_port)
        found["server_stopped_cleanly"] = stop_server(socket, server)
        log(f"load {load}: window {end - start:.0f} s; server stopped")
        turns_seen, errors, own_lateness = [], {}, []
        for _, path in sessions:
            got = read_json(path) or {}
            turns_seen += got.get("turns", [])
            errors.update(got.get("errors", {}))
            if got.get("own_lateness"):
                own_lateness.append(got["own_lateness"])
        probes = read_json(out) or {}
        screen_found = read_json(level / "screen.json") or {}
        stages = dict(probes.get("stages", {}))
        stages.update(screen_found.get("stages", {}))
        series = dict(probes.get("series", {}))
        series.update(screen_found.get("series", {}))
        for name, rows in {**client_stages(turns_seen, start, end, kinds),
                           **outside.samples}.items():
            got = summary([r[1] for r in rows])
            if got is not None:
                stages[name] = got
                series[name] = worst_each_second(rows, start)
        series["cpu: the server's share of a core (%)"] = [
            (int(r["at"] - start), r["cpu_percent"]) for r in sampler.rows]
        series["memory: the server's RSS (MiB)"] = [
            (int(r["at"] - start), r["rss_mib"]) for r in sampler.rows]
        answered = sum(1 for t in turns_seen if t["answered"])
        traceback = "Traceback" in (level / "server.log").read_text(errors="replace")
        found.update({
            "seconds": end - start,
            "turns_each": turns,
            "turn_counts": dict(Counter(t["kind"] for t in turns_seen if t["ended"] is not None)),
            "stages": stages,
            "series": series,
            "resources": resources(sampler.rows),
            "probe_bytes": probes.get("probe_bytes"),
            "client_own_lateness_max": max(
                (o["max"] for o in own_lateness), default=None),
            "checks": {
                "turns_planned": load * turns,
                "turns_sent": len(turns_seen),
                "turns_answered_right": answered,
                "sessions_with_errors": errors,
                "outside_probe_failures": outside.failed,
                "server_traceback": traceback,
                "whole": whole,
                "strained": sampler.strained,
            },
        })
        if traceback:
            found["server_log_tail"] = (level / "server.log").read_text(
                errors="replace")[-4000:]
    finally:
        checks = found.get("checks", {})
        failed = (not checks or checks.get("server_traceback")
                  or checks.get("sessions_with_errors")
                  or checks.get("turns_answered_right") != checks.get("turns_planned"))
        if failed and level.exists():
            # The logs of a level that failed a check are kept beside the results
            for each in level.glob("*.log"):
                shutil.copy(each, keep / f"load-{load}-{each.name}")
        if server is not None and server.poll() is None:
            if socket is not None:
                stop_server(socket, server)
            else:
                os.killpg(server.pid, signal.SIGKILL)
                server.wait()
        found["left_over"] = clean_up(level, home)
    return found


def repo_root(start=SRC):
    done = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    if done.returncode != 0:
        raise RuntimeError(f"not inside a git repository: {done.stderr.strip()}")
    return Path(done.stdout.strip()).resolve()


def resolve_source_tree(worktree, candidate_rel=None):
    """Locate ZERO's source tree inside `worktree` across path renames."""
    candidates = []
    if candidate_rel is not None:
        candidates.append(Path(candidate_rel))
    for rel in (Path("."), Path("agents/zero/src"), Path("agents/v7")):
        if rel not in candidates:
            candidates.append(rel)
    for rel in candidates:
        path = Path(worktree) / rel
        if (path / "dev" / "stress" / "run.py").is_file():
            return path
    tried = ", ".join(str(rel) for rel in candidates)
    raise RuntimeError(f"no ZERO stress tree in {worktree} (tried: {tried})")


def git_commit(repo, ref):
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True, text=True,
    )
    if done.returncode != 0:
        raise RuntimeError(f"unknown git ref {ref!r}: {done.stderr.strip()}")
    return done.stdout.strip()


def pid_alive(path):
    try:
        os.kill(int(path.read_text().strip()), 0)
        return True
    except (OSError, ValueError):
        return False


def assert_same_filesystem(repo, worktree_dir):
    repo_dev = os.stat(repo).st_dev
    worktree_dev = os.stat(worktree_dir).st_dev
    if repo_dev != worktree_dev:
        raise RuntimeError(
            f"baseline worktree filesystem ({worktree_dir}, st_dev={worktree_dev}) "
            f"differs from repository ({repo}, st_dev={repo_dev}); "
            "paired stress runs require matching filesystems"
        )


@contextmanager
def baseline_worktree(repo, commit, base_dir=WORKTREES_DIR):
    """Check out `commit` into `base_dir` on the same filesystem, cleaning up
    always."""
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    # Keep a live PID marker while active so pre-hardening baseline refs whose
    # sweep_killed_runs globs zero-stress-* never delete the worktree root.
    pid_file = base / "run.pid"
    wrote_pid = False
    if not pid_alive(pid_file):
        pid_file.write_text(str(os.getpid()))
        wrote_pid = True
    slot = Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=base))
    tree = slot / "tree"
    try:
        assert_same_filesystem(repo, slot)
        added = subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--detach", str(tree),
             commit],
            capture_output=True, text=True,
        )
        if added.returncode != 0:
            raise RuntimeError(
                f"git worktree add failed for {commit}: {added.stderr.strip()}"
            )
        yield tree
    finally:
        if tree.exists():
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)],
                capture_output=True, text=True,
            )
        shutil.rmtree(slot, ignore_errors=True)
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "prune"],
            capture_output=True, text=True,
        )
        if wrote_pid and pid_file.is_file():
            remaining = [p for p in base.iterdir() if p != pid_file]
            if not remaining:
                pid_file.unlink(missing_ok=True)


def baseline_schedule(tree, selected_kinds):
    model = tree / "dev/stress/model_server.py"
    source = model.read_text()
    assignment = next((node for node in ast.parse(source).body
                       if isinstance(node, ast.Assign) and any(
                           isinstance(target, ast.Name) and target.id == "KINDS"
                           for target in node.targets)), None)
    if assignment is None:
        raise ValueError(f"The baseline does not declare a workload schedule in {model}.")
    baseline_kinds = ast.literal_eval(assignment.value)
    common_kinds = tuple(kind for kind in selected_kinds if kind in baseline_kinds)
    if not common_kinds:
        raise ValueError("The baseline and candidate have no selected workload kinds in common.")
    run_source = ast.parse((model.parent / "run.py").read_text())
    supports_kinds = any(isinstance(node, ast.Constant) and node.value == "--kinds"
                         for node in ast.walk(run_source))
    if not supports_kinds and common_kinds != baseline_kinds:
        # Older runners share this constant with their session drivers.
        lines = source.splitlines(keepends=True)
        lines[assignment.lineno - 1:assignment.end_lineno] = [f"KINDS = {common_kinds!r}\n"]
        model.write_text("".join(lines))
    return common_kinds, supports_kinds


def completed_turn_counts(level):
    if "turn_counts" in level:
        return level["turn_counts"]
    # Older runners record the same counts in their per-kind timing samples.
    return {match[1]: stage["count"] for name, stage in level.get("stages", {}).items()
            if (match := re.fullmatch(r"message: a (\w+) turn, whole", name))}


def run_integrity_issues(results, label, kinds, loads):
    issues = []
    levels = results.get("levels", [])
    if [level.get("load") for level in levels] != list(loads):
        issues.append(f"{label}: missing or unexpected load levels")
    for level in levels:
        load = level.get("load")
        checks = level.get("checks", {})
        turns = level.get("turns_each", 0)
        expected = dict(Counter(workload_kind(kinds, index, turn)
                                for index in range(load) for turn in range(turns)))
        counts = completed_turn_counts(level)
        if not turns or counts != expected or sum(counts.values()) != checks.get("turns_planned"):
            issues.append(f"{label} load {load}: workload counts {counts}, expected {expected}")
        if level.get("left_over") or not level.get("server_stopped_cleanly"):
            issues.append(f"{label} load {load}: server or run files needed cleanup")
        if checks.get("server_traceback"):
            issues.append(f"{label} load {load}: server traceback")
        if checks.get("sessions_with_errors"):
            issues.append(
                f"{label} load {load}: {len(checks['sessions_with_errors'])} "
                "session error(s)"
            )
        planned = checks.get("turns_planned")
        answered = checks.get("turns_answered_right")
        if planned is None or answered != planned:
            issues.append(
                f"{label} load {load}: answered {answered}/{planned}"
            )
        if checks.get("outside_probe_failures", 0) > 0:
            issues.append(
                f"{label} load {load}: {checks['outside_probe_failures']} "
                "outside probe failure(s)"
            )
        if not checks.get("whole"):
            issues.append(f"{label} load {load}: incomplete run")
        if checks.get("strained"):
            issues.append(f"{label} load {load}: strained ({checks['strained']})")
    return issues


def run_single(args, out, stamp, log):
    sweep_killed_runs(log)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="run-", dir=RUNS_DIR))
    (base / "run.pid").write_text(str(os.getpid()))
    model = subprocess.Popen(
        [PYTHON, str(HERE / "model_server.py"), "--first-chunk-seconds",
         str(args.first_chunk_seconds), "--chunk-gap-seconds",
         str(args.chunk_gap_seconds)],
        stdout=subprocess.PIPE, text=True, cwd=base)
    results = {"label": args.label, "started": stamp,
               "kinds": args.kinds,
               "first_chunk_seconds": args.first_chunk_seconds,
               "chunk_gap_seconds": args.chunk_gap_seconds,
               "python": sys.version.split()[0],
               "gil": getattr(sys, "_is_gil_enabled", lambda: True)(),
               "cores": os.cpu_count(), "levels": []}
    try:
        port = int(model.stdout.readline().split()[1])
        log(f"model server on port {port}")
        for load in args.loads:
            results["levels"].append(run_level(load, base, port, log, out, args.kinds))
            (out / "results.json").write_text(json.dumps(results, indent=1))
            level = results["levels"][-1]
            checks = level.get("checks", {})
            log(f"load {load}: {checks.get('turns_answered_right')}/"
                f"{checks.get('turns_planned')} answered right; left over "
                f"{level.get('left_over')}")
            if checks.get("strained"):
                log(f"load {load}: stopped early, {checks['strained']}; "
                    "no heavier load is run")
                break
    finally:
        model.terminate()
        model.wait()
        shutil.rmtree(base, ignore_errors=True)
    (out / "baseline.md").write_text(report.markdown(results))
    log(f"results in {out}")
    return 0


def run_against(args, out, log):
    if args.pairs < 1:
        raise ValueError("--pairs must be at least 1")
    repo = repo_root(SRC)
    src_rel = SRC.resolve().relative_to(repo)
    commit = git_commit(repo, args.against)
    head = git_commit(repo, "HEAD")
    before_files, after_files = [], []
    with baseline_worktree(repo, commit) as worktree:
        baseline_tree = resolve_source_tree(worktree, src_rel)
        common_kinds, baseline_accepts_kinds = baseline_schedule(baseline_tree, args.kinds)
        log(f"paired stress against {args.against} ({commit[:10]}) "
            f"in {worktree} ({args.pairs} pair(s), {', '.join(common_kinds)})")
        baseline_cache_dir = None
        if getattr(args, "reuse_baseline", False):
            cache_key_raw = json.dumps(
                {
                    "commit": commit,
                    "loads": list(args.loads),
                    "kinds": list(common_kinds),
                    "first_chunk": args.first_chunk_seconds,
                    "chunk_gap": args.chunk_gap_seconds,
                },
                sort_keys=True,
            )
            key_hash = hashlib.sha256(cache_key_raw.encode("utf-8")).hexdigest()[:12]
            baseline_cache_dir = BASELINES_DIR / f"{commit[:12]}-{key_hash}"
            baseline_cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for pair in range(1, args.pairs + 1):
            for side, tree_dir, collected in (
                ("before", baseline_tree, before_files),
                ("after", SRC.resolve(), after_files),
            ):
                label = f"{side}-{pair}"
                run_out = out / label
                cached_json = (
                    baseline_cache_dir / f"{label}-results.json"
                    if (side == "before" and baseline_cache_dir is not None)
                    else None
                )
                if cached_json is not None and cached_json.is_file():
                    run_out.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cached_json, run_out / "results.json")
                    log(f"reusing cached {label} baseline from {cached_json}")
                    collected.append(run_out / "results.json")
                    continue
                log(f"starting {label} from {tree_dir}")
                cmd = [
                    PYTHON, "-I", str(tree_dir / "dev" / "stress" / "run.py"),
                    "--out", str(run_out), "--label", label,
                    "--first-chunk-seconds", str(args.first_chunk_seconds),
                    "--chunk-gap-seconds", str(args.chunk_gap_seconds),
                    "--loads", *(str(load) for load in args.loads),
                ]
                if side == "after" or baseline_accepts_kinds:
                    cmd += ["--kinds", *common_kinds]
                subprocess.run(cmd, cwd=tree_dir, check=True)
                if cached_json is not None and (run_out / "results.json").is_file():
                    shutil.copy2(run_out / "results.json", cached_json)
                collected.append(run_out / "results.json")
    befores = [json.loads(path.read_text()) for path in before_files]
    afters = [json.loads(path.read_text()) for path in after_files]
    verdict, gate_passed, found = report.compare(befores, afters)
    issues = []
    turn_counts = {}
    for index, (before, after) in enumerate(zip(befores, afters), 1):
        before_label, after_label = f"before-{index}", f"after-{index}"
        for label, run_data in ((before_label, before), (after_label, after)):
            issues.extend(run_integrity_issues(run_data, label, common_kinds, args.loads))
            turn_counts[label] = {level["load"]: completed_turn_counts(level)
                                  for level in run_data["levels"]}
        if turn_counts[before_label] != turn_counts[after_label]:
            issues.append(f"pair {index}: before and after ran different workloads")
    passed = gate_passed and not issues
    (out / "comparison.txt").write_text(verdict + "\n")
    summary_data = {
        "against": args.against,
        "against_commit": commit,
        "candidate_head": head,
        "pairs": args.pairs,
        "loads": args.loads,
        "common_kinds": common_kinds,
        "turn_counts": turn_counts,
        "before_files": [str(path) for path in before_files],
        "after_files": [str(path) for path in after_files],
        "gate_passed": gate_passed,
        "integrity_issues": issues,
        "passed": passed,
        "verdict": verdict,
        "findings": found,
    }
    (out / "summary.json").write_text(json.dumps(summary_data, indent=2) + "\n")
    print(verdict, flush=True)
    if issues:
        print("Integrity issues:\n  " + "\n  ".join(issues), file=sys.stderr,
              flush=True)
    log(f"comparison in {out / 'comparison.txt'}")
    return 0 if passed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="dev.stress.run")
    parser.add_argument("--loads", type=int, nargs="+", default=list(LOADS))
    parser.add_argument("--kinds", choices=KINDS, nargs="+", default=KINDS,
                        help="workload kinds in their schedule order")
    parser.add_argument("--out", help="results folder (defaults to the lab's evals/results or a temporary folder)")
    parser.add_argument("--first-chunk-seconds", type=float, default=0.2)
    parser.add_argument("--chunk-gap-seconds", type=float, default=0.02)
    parser.add_argument("--label", default="", help="a word for the run "
                        "(before, after)")
    parser.add_argument("--against", help="git ref for paired baseline/candidate "
                        "stress comparison")
    parser.add_argument("--pairs", type=int, default=2,
                        help="alternating before/after pairs for --against")
    parser.add_argument("--reuse-baseline", action="store_true",
                        help="cache and reuse baseline before-N results.json for identical commit/schedule")
    args = parser.parse_args(argv)
    if len(args.kinds) != len(set(args.kinds)):
        parser.error("--kinds must list each workload at most once")

    def stopped(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")

    # A stop (Ctrl+C, a kill) still runs every cleanup below
    signal.signal(signal.SIGTERM, stopped)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if args.out:
        out = Path(args.out)
    elif folder := lab.directory():
        out = folder / "evals/results" / f"{stamp}-zero-stress"
    else:
        out = Path(tempfile.mkdtemp(prefix="zero-stress-"))
    out.mkdir(parents=True, exist_ok=True)

    def log(line):
        print(f"{datetime.now():%H:%M:%S} {line}", flush=True)

    if args.against:
        return run_against(args, out, log)
    return run_single(args, out, stamp, log)


if __name__ == "__main__":
    sys.exit(main())
