"""The upgrade on a copy of a real home: every M7 gate's step (pace rule 15).

    python dev/home_copy_check.py [--home ~/.zero]
        [--installed RELEASE_OR_CLONE | --against GIT_REF]

The home is copied, file by file and never opened in place, into a private
scratch folder (0700), less its keys, its app token and its run folder. The
installed ZERO (or a detached worktree of --against) reads the copy first
using the same reader as the candidate. The offline updater checks the copy. This tree's
server then lists, reads and searches the copied sessions through the protocol.
Then the checks:
- every session is still there and reads as before;
- each session log stays readable in the current format;
- session modes, network settings and bridge pins survive the update;
- the database's rows match its logs (dev/rows_check.py);
- the model's history and the rendered transcript match exactly;
- the list of MCP servers reads, its servers never started;
- the source and all four protected homes are unchanged, by hash.
The copy is deleted at the end, whatever happened. No model is called.
"""

import argparse
from contextlib import contextmanager
from itertools import chain
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TREE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TREE))

# What the copy leaves out: the keys and the app token, and the running
# server's sockets and locks
LEFT_OUT = ("custody", "keys.toml", "vault.key", "vault.enc", "siwc.json", "app-token", "run")


def copy_home(home, scratch):
    """The home's files into `scratch`/home, by plain copies."""
    target = scratch / "home"
    shutil.copytree(home, target, symlinks=True,
                    ignore=lambda folder, names: [
                        n for n in names
                        if Path(folder) == Path(home) and (
                            n in LEFT_OUT or n.startswith((".siwc.json.", ".backup-", ".update-staging-"))
                        )])
    state = target / "state"
    for path in chain((state, target / "config.toml"), state.rglob("*")):
        if path.is_symlink() and not path.resolve().is_relative_to(target):
            raise ValueError(f"Copied state points outside the copy: {path}")
    return target


def mcp_servers_aside(copy, scratch):
    """The copy's list of MCP servers, moved out of it before this tree's
    server starts there, so none of the user's servers is started: they are
    the user's own programs, outside any sandbox. Read here instead; None
    where the home has no list."""
    from components.mcp_servers import listed
    path = copy / "mcp_servers.toml"
    if not path.exists():
        return None
    aside = scratch / "mcp_servers.toml"
    path.rename(aside)
    return listed.read(aside)


def installed_paths(installed):
    """The interpreter and source in a bundled release or legacy clone."""
    from operating_system import installation
    from paths import CODE_FOLDER

    installed = Path(installed)
    python = installed / installation.interpreter
    if python.is_file():
        return python, installed / CODE_FOLDER
    return installed / ".venv/bin/python", installed


def copy_environment(home):
    """Use only the copied home's own custody when spawning a reader or server."""
    from paths import APP_NAME_ENV, CUSTODY_DIR_ENV, DEVICE_NAME_ENV

    environment = {**os.environ, "ZERO_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    for name in (CUSTODY_DIR_ENV, APP_NAME_ENV, DEVICE_NAME_ENV):
        environment.pop(name, None)
    return environment


def default_installed():
    from installation.install_folder import InstallFolder

    store = InstallFolder()
    if version := store.current_version():
        return store.release(version)
    return Path.home() / "Applications/zero"


def repo_root(start=TREE):
    """The git checkout root containing `start` (works in linked worktrees)."""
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
        if (path / "server" / "main.py").is_file():
            return path
    tried = ", ".join(str(rel) for rel in candidates)
    raise RuntimeError(f"no ZERO source tree in {worktree} (tried: {tried})")


@contextmanager
def git_worktree(ref, repo=None):
    """Check out `ref` into a temporary detached worktree and remove it always."""
    root = repo_root() if repo is None else Path(repo).resolve()
    resolved = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True, text=True,
    )
    if resolved.returncode != 0:
        raise RuntimeError(f"unknown git ref {ref!r}: {resolved.stderr.strip()}")
    commit = resolved.stdout.strip()
    scratch = Path(tempfile.mkdtemp(prefix="zero-home-against-"))
    worktree = scratch / "tree"
    try:
        added = subprocess.run(
            ["git", "-C", str(root), "worktree", "add", "--detach",
             str(worktree), commit],
            capture_output=True, text=True,
        )
        if added.returncode != 0:
            raise RuntimeError(
                f"git worktree add failed for {ref!r}: {added.stderr.strip()}"
            )
        yield worktree
    finally:
        if worktree.exists():
            subprocess.run(
                ["git", "-C", str(root), "worktree", "remove", "--force",
                 str(worktree)],
                capture_output=True, text=True,
            )
        shutil.rmtree(scratch, ignore_errors=True)
        subprocess.run(
            ["git", "-C", str(root), "worktree", "prune"],
            capture_output=True, text=True,
        )


def baseline_reading(installed, home, scratch, *, python=None, source=None):
    """Load the chosen tree's own reader on a second copy so startup cannot change the input."""
    if python is None or source is None:
        python, source = installed_paths(installed)
    baseline = scratch / "baseline"
    shutil.copytree(home, baseline, symlinks=True)
    out = scratch / "baseline.json"
    subprocess.run(
        [str(python), "-I", str(Path(__file__).resolve()), "--read-copy",
         str(source), str(baseline), str(out)],
        check=True, cwd=scratch, env=copy_environment(baseline),
        stdout=subprocess.DEVNULL,
    )
    return json.loads(out.read_text())


def update_copy(copy, scratch):
    result = subprocess.run(
        [sys.executable, str(TREE / "apps/cli/main.py"), "update", "--home", str(copy)],
        cwd=scratch, env=copy_environment(copy),
        capture_output=True, text=True,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.splitlines()[-1]


def expected_tools(names):
    """Independent authority projection for tools offered before store 18."""
    direct = {
        "bash": "run_command", "write": "write_file", "edit": "edit_file",
        "web_search": "search_web", "web_fetch": "fetch_url", "session_search": "search_sessions",
        "manage_subagents": "subagents", "send_message": "message", "ask_user": "ask",
        "mcp_resource": "read_mcp_resource", "mcp_prompt": "get_mcp_prompt",
    }
    requirements = {
        "skills": {"glob_skills", "grep_skills", "read_skill", "write_skill"},
        "read_file": {"read_file", "inspect_file", "read_file_part"},
        "board": {"board"},
        "search_tools": {"grep_tools", "read_tool_schema"},
    }
    groups = {n: group for group, old in requirements.items() for n in old}
    groups.update(board_post="board", board_read="board", query_tools="search_tools")
    projection = []
    for name in names:
        if name in ("propose_plan", "add_mcp_server", "workschemes", "run_workscheme", "workscheme_trust"):
            continue
        current = groups.get(name, direct.get(name, name))
        if current not in projection and requirements.get(current, set()).issubset(names):
            projection.append(current)
    return projection


def permission_rows(home, *, updating=False):
    """Read the same durable permission fields on both sides of the update."""
    from paths import Paths, UTILITY_FIELDS, readonly_database

    database = Paths(home).db
    if not database.exists():
        return {}
    with readonly_database(database) as db:
        source, = db.execute("PRAGMA user_version").fetchone()
        rows = {}
        for sid, mode, network, confinement, model, workspace, pins in db.execute(
            "SELECT id,mode,network,confinement,model,workspace,pins FROM sessions",
        ):
            fields = json.loads(pins) if pins else None
            if updating:
                agent = (fields or {}).get("agent") or {}
                if (source < 17 and agent.get("request_id") and not agent.get("workscheme_destination")
                        and fields.get("ask_policy") == "park_for_user"):
                    fields.pop("ask_policy")
                agent.pop("workscheme_destination", None)
                if str(agent.get("owner", "")).startswith("workscheme:"):
                    agent["owner"] = "agent:" + agent["owner"].split(":", 1)[1]
                if mode == "ask":
                    mode = "workspace"
                for settings in (fields, (fields or {}).get("switches"), (fields or {}).get("ceiling")):
                    if source < 18 and settings and isinstance(settings.get("tools"), list):
                        settings["tools"] = expected_tools(settings["tools"])
                    for key in ("mode", "runs_as", "max_mode"):
                        if settings and settings.get(key) == "ask":
                            settings[key] = "workspace"
                for settings in (fields, (fields or {}).get("switches")):
                    for key in UTILITY_FIELDS:
                        if settings and settings.get(key) == "current_server":
                            settings[key] = "auto"
                if network == "web":
                    network = "on"
                if fields and (fields.get("ceiling") or {}).get("network") == "web":
                    fields["ceiling"]["network"] = "on"
            rows[sid] = mode, network, confinement, model, workspace, fields
        return rows


def search_word(records, sid=None):
    """A word indexed from a session's own transcript records, if it has one."""
    # Register component EntrySpec declarations before calling searchable().
    import assembly
    from components.session_search.index import search_records, searchable
    from core import attribution, entries
    from core.timeline import LogRecord

    assert assembly is not None
    parsed = [(row, entries.Entry.from_dict(row["entry"])) for row in records]
    copied_to = attribution.copied_through(LogRecord(parsed[0][0]["seq"], parsed[0][1]) if parsed else None)
    answered = {
        entry.get("inbox")
        for _, entry in parsed
        if entries.has(entry, "answer") and entry.get("inbox")
    }
    for row, entry in parsed:
        if sid is not None and row.get("session") not in (None, sid):
            continue
        if copied_to and row["seq"] <= copied_to:
            continue
        if entry.get("steer") and entry.get("inbox") in answered:
            continue
        record = LogRecord(row["seq"], entry)
        for projected in search_records(record):
            if (content := searchable(projected)) and (word := re.search(r"[^\W_]+", content[2])):
                return word[0]
    return None


def read_sessions(call):
    """List active and archived sessions, then read and search their transcripts."""
    hello = call("server/hello")
    listed = [row for archived in (False, True) for row in call(
        "session/list", archived=archived,
    )["sessions"]]
    read, searched = {}, {}
    for row in listed:
        sid = row["id"]
        reply = call("session/read", session=sid, limit=None)
        assert reply["ok"], reply
        read[sid] = reply["records"]
        word = search_word(reply["records"], sid=sid)
        searched[sid] = None
        if word:
            found = call("session/search", session=sid, query=f'"{word}"')
            searched[sid] = found.get("record_count", found.get("error"))
    return hello, listed, read, searched


def served(home, scratch):
    """This tree's server on the copy: hello, the list, every session read
    and searched by a word of its title; then stopped."""
    from client.connection import request
    from paths import Paths
    from protocol import version

    paths = Paths(home)
    proto = version.PROTOCOL

    def call(name, **fields):
        return request(paths.socket, {"message": name, "protocol": proto, **fields})

    with open(scratch / "server.txt", "w") as output:
        server = subprocess.Popen(
            [sys.executable, "-I", str(TREE / "server/main.py")], cwd=scratch,
            env=copy_environment(home), stdout=output, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        while not paths.socket.exists():
            assert server.poll() is None, "the server exited at its start"
            assert time.monotonic() < deadline, "the server didn't start"
            time.sleep(0.05)
        reading = read_sessions(call)
        call("server/stop", id="home-copy-check-stop")
        server.wait(timeout=30)
        return reading
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()


def new_reading(home, *, updating=False):
    from apps.cli import main as zero
    from core import replay
    from paths import Paths
    from server.main import build_runtime
    from sessions.log import Log

    paths = Paths(home)
    runtime = build_runtime(paths)

    class Reader:
        def sessions(self):
            rows = runtime.sessions()
            if not updating:
                return rows
            # Render the updated header with the old reader. Compare all body text verbatim.
            for row in rows:
                # The updated reader lists former script runs as ordinary sessions.
                row.pop("workscheme", None)
                actor = row.get("commissioned_by")
                if isinstance(actor, dict) and actor.get("kind") == "workscheme":
                    actor["kind"] = "agent"
                if row.get("network") == "web":
                    row["network"] = "on"
                if row.get("mode") == "ask":
                    row["mode"] = "workspace"
            return rows

        def history(self, session, after=0, limit=None):
            from server import replies

            records, earlier = runtime.history(session, after, limit)
            wire = [
                projected for row, owner in runtime.record_sessions(session, records)
                if (projected := replies.record(row, session=owner)) is not None
            ]
            return wire, earlier

        def jobs(self, session=None):
            return runtime.services["jobs"].rows(session)

    found = {}
    for row in runtime.sessions():
        log = paths.sessions / f"{row['id']}.jsonl"
        current = Log(log).records()
        found[row["id"]] = {
            "title": row["title"], "state": row["state"],
            "transcript": zero.show(Reader(), row["id"]),
            "model_reads": model_reading(replay.replay(current)),
            "format": current[0].log_format if current else None,
        }
    runtime.store.close()
    return found


def _assistant_comparison_message(entry):
    """Flat assistant message view used solely for cross-version comparison."""
    from core import entries

    message = {"role": "assistant"}
    if content := entries.project(entry):
        message["content"] = content
    if reasoning := entries.combined_text(entry, "reasoning", origin="model"):
        message["reasoning_content"] = reasoning
    calls = [
        {"id": entries.call_id(call), "type": "function",
         "function": {"name": call.get("name"), "arguments": call.get("arguments")}}
        for call in entries.tool_calls(entry)
    ]
    if calls:
        message["tool_calls"] = calls
    return message


def model_reading(conversation):
    """A comparison view in the format used by readers of flat logs."""
    from components.model.apis import conversation as model_conversation
    from core import entries, replay

    found = []
    for entry in conversation:
        if entries.has(entry, "system_prompt"):
            found.append({"role": "system", "content": entries.project(entry)})
        elif entries.has(entry, "assistant_reply"):
            found.append(_assistant_comparison_message(entry))
        elif entries.has(entry, "tool_result"):
            call_id = entries.linked_to(entry, "answers")
            message = {"role": "tool", "tool_call_id": call_id,
                       "content": replay.tool_output(entry)}
            # The flat replay placed tool results ahead of intervening notes.
            at = len(found)
            while at and found[at - 1]["role"] == "user":
                at -= 1
            start = at
            while start and found[start - 1]["role"] == "tool":
                start -= 1
            calls = found[start - 1].get("tool_calls", ()) if start else ()
            found.insert(at if any(c["id"] == call_id for c in calls)
                         else len(found), message)
        else:
            for role, content in model_conversation.passages(entry):
                if role == "system" and found:
                    role = "user"
                if content:
                    found.append({"role": role, "content": content})
    return found


def check(home, installed=None, *, against=None):
    from dev import lab, rows_check
    from paths import Paths
    from server.main import build_runtime

    if installed is not None and against is not None:
        raise ValueError("pass either installed or against, not both")
    sys.path.insert(0, str(lab.required() / "scripts"))
    try:
        from protected_homes import compare_homes, protected_paths, snapshot_homes
    finally:
        sys.path.pop(0)
    if installed is None and against is None:
        installed = default_installed()

    home = Path(home).resolve()
    before = snapshot_homes((home,))
    protected = snapshot_homes(protected_paths(Path.home(), None))
    scratch = Path(tempfile.mkdtemp(prefix="zero-home-copy-"))
    os.chmod(scratch, 0o700)
    results = []

    def said(name, ok, detail=""):
        results.append((name, ok, detail))
        print(f"{'✓' if ok else '✗'} {name}" + (f": {detail}" if detail else ""),
              flush=True)

    try:
        copy = copy_home(home, scratch)
        servers = mcp_servers_aside(copy, scratch)
        if servers is not None:
            said("its MCP servers' list reads, none of them started",
                 not servers.notes,
                 f"{len(servers.entries)} listed; " + "; ".join(servers.notes))
        logs = {p.name: p.read_bytes()
                for p in (copy / "state/sessions").glob("*.jsonl")}
        if against is not None:
            root = repo_root()
            rel = TREE.resolve().relative_to(root)
            with git_worktree(against, repo=root) as worktree:
                baseline_source = resolve_source_tree(worktree, rel)
                old = baseline_reading(
                    None, copy, scratch,
                    python=Path(sys.executable), source=baseline_source,
                )
            reader_label = f"baseline {against} read the copy"
        else:
            old = baseline_reading(installed, copy, scratch)
            reader_label = "the installed ZERO read the copy"
        said(reader_label, True, f"{len(old)} sessions, {len(logs)} logs")
        old_permissions = permission_rows(copy, updating=True)
        said("offline update checked the copy", True, update_copy(copy, scratch))
        hello, listed, read, searched = served(copy, scratch)
        said("this tree's server started on the copy, listed, read and "
             "searched every session", len(read) == len(listed) == len(searched)
             and all(hits is None or (isinstance(hits, int) and hits > 0)
                     for hits in searched.values()),
             f"{len(listed)} listed, {sum(len(r) for r in read.values())} records "
             f"read, searches {sorted(set(map(str, searched.values())))[:6]}")
        current_permissions = permission_rows(copy)
        changes = [sid for sid, row in old_permissions.items() if current_permissions.get(sid) != row]
        said("session permissions and bridge pins match their expected values",
             not changes, ", ".join(changes))
        new = new_reading(copy)
        said("every session is still there", set(new) == set(old)
             and all(new[s]["title"] == old[s]["title"] for s in old),
             f"{len(new)} of {len(old)}")
        others = [sid for sid in old if sid in new and old[sid]["transcript"] != new[sid]["transcript"]]
        said("transcripts preserve the text and attribution", not others, ", ".join(others))
        states = {s: (old[s]["state"], new[s]["state"]) for s in old
                  if s in new and old[s]["state"] != new[s]["state"]}
        said("each session's state as before", not states, json.dumps(states))
        from core.timeline import LOG_FORMAT
        said("each session log uses the current format",
             all(new[s]["format"] == LOG_FORMAT for s in new if f"{s}.jsonl" in logs),
             f"format {LOG_FORMAT}")
        from server import store
        db = sqlite3.connect(Paths(copy).db)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        columns = {(table, row[1]) for table in ("sessions", "asks")
                   for row in db.execute(f"PRAGMA table_info({table})")}
        db.close()
        said("the database upgraded", version == store.FILE_FORMAT and {
            ("sessions", "log_seq"), ("sessions", "pinned"), ("sessions", "sort_order"),
            ("asks", "reason"), ("asks", "about")}
            <= columns, f"format {version}")
        found = rows_check.differences(Paths(copy), build_runtime)
        said("the database's rows match its logs", not found,
             "; ".join(map(str, found[:5])))
        changed = [s for s in old if s in new and new[s]["model_reads"] != old[s]["model_reads"]]
        said("model messages retain their content and recorded sources",
             not changed,
             ", ".join(changed))
    except Exception as error:
        said("the check ran to its end", False, repr(error))
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        said("the copy is deleted", not scratch.exists())
        _, changes = compare_homes(before)
        said("the home is unchanged, by hash", not changes, ", ".join(changes[:5]))
        _, changes = compare_homes(protected)
        said("all four protected homes are unchanged, by hash",
             not changes, ", ".join(changes[:5]))
    return all(ok for _, ok, _ in results)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", default=str(Path.home() / ".zero"))
    parser.add_argument("--installed", default=None)
    parser.add_argument("--against", default=None,
                        help="git ref to read the copy with before upgrading")
    args = parser.parse_args(argv)
    if args.installed and args.against:
        parser.error("--installed and --against cannot be used together")
    installed = Path(args.installed) if args.installed else None
    try:
        return 0 if check(Path(args.home), installed, against=args.against) else 1
    except FileNotFoundError as error:
        parser.error(str(error))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--read-copy"]:
        source, copy, output = sys.argv[2:]
        sys.path.insert(0, source)
        Path(output).write_text(json.dumps(new_reading(Path(copy), updating=True)))
    else:
        sys.exit(main())
