"""The run's sessions, a share of them in each process of this kind, so the
clients' own clock isn't held up by one Python thread for all of them. Each
session is a closed loop through ZERO's real client (client/connection.py), as
a person's: a message sent, the session watched to its turn's end, a pause,
the next message; like OpenClaw's bench, turns in order within a session and
sessions side by side. For each turn: a message's wait (sent to acked), the
first word's (sent to the first piece of reply on the watch), the turn's (sent
to its end), and whether it was answered as the model server's script says.

    python dev/stress/sessions.py OUT FIRST COUNT TURNS START WORK SIDS [KIND ...]
OUT: the findings' JSON. FIRST and COUNT: which sessions (by index). TURNS:
each one's turns. START: when the first starts, on the monotonic clock; the
rest follow SPAWN_PER_SECOND a second. WORK: the folder the sessions'
workspaces go in. SIDS: a folder each session's id is written to once known.
"""

import json
import random
import sys
import threading
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from client.connection import Connection, Watch
from dev.stress.model_server import KINDS, TURN, workload_kind
from dev.stress.stats import summary
from paths import Paths
from protocol import entries

MODEL = "load/scripted"
MODE = "workspace"
# Sessions started a second, as Locust's spawn rate
SPAWN_PER_SECOND = 50
# A person's pause between an answer and the next message, in seconds
PAUSE_SECONDS = (0.5, 1.5)
# A turn not ended past this is counted as not answered
TURN_SECONDS = 300
HEARTBEAT_SECONDS = 0.005


def turn_text(kind, label):
    return f"{TURN} {kind} {label}"


def watch_turn(stream, msg_id, sent, deadline):
    """Read a session's watch until the turn of message `msg_id` ends: (the
    first word's time, the end's time, its outcome, the reply's text)."""
    begun = False
    first = None
    answer = None
    for line in stream:
        now = time.monotonic()
        event = json.loads(line)
        wire = event.get("record")
        if wire is not None:
            kind = entries.entry_type(wire)
            fields = entries.fields_of(wire)
            if entries.is_turn_input(wire) and fields.get("inbox") == msg_id:
                begun = True
            elif begun and kind == "chat/assistant_reply":
                first = first or now
                answer = entries.assistant_text(wire) or answer
            elif begun and kind == "sessions/turn_end" and fields.get(
                    "inbox") == msg_id:
                return first, now, fields.get("outcome"), answer
        elif ("draft" in event or "draft_delta" in event) and begun:
            first = first or now
        elif "bye" in event or event.get("ok") is False:
            return first, None, f"watch ended: {event}", answer
        if now > deadline:
            break
    return first, None, "no end in time", answer


class Simulated:
    """One session's closed loop."""

    def __init__(self, index, turns, start, work, sids, connection, kinds):
        self.index = index
        self.turns = turns
        self.kinds = kinds
        # Started in order of index, SPAWN_PER_SECOND a second (the run's
        # indexes start at 0; the warm-up's far above, a step after START)
        self.start = start + (index % 10_000) / SPAWN_PER_SECOND
        self.workspace = Path(work) / f"s{index}"
        self.sids = Path(sids)
        self.connection = connection
        self.found = []
        self.error = None

    def run(self):
        try:
            self.loop()
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"

    def loop(self):
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "notes.txt").write_text("a file to list\n")
        pause = random.Random(self.index)
        time.sleep(max(self.start - time.monotonic(), 0))
        sid, watch, stream = None, None, None
        try:
            for turn in range(self.turns):
                kind = workload_kind(self.kinds, self.index, turn)
                label = f"s{self.index}-t{turn}"
                sent = time.monotonic()
                if sid is None:
                    ack = self.connection.send(
                        turn_text(kind, label), mode=MODE, model=MODEL,
                        workspace=str(self.workspace))
                else:
                    ack = self.connection.send(turn_text(kind, label), session=sid)
                acked = time.monotonic()
                if sid is None:
                    sid = ack["session"]
                    (self.sids / str(self.index)).write_text(sid)
                    watch = Watch(self.connection.paths.socket, session=sid)
                    watch.conn.settimeout(TURN_SECONDS)
                    stream = watch.stream
                first, ended, outcome, answer = watch_turn(
                    stream, ack["id"], sent, sent + TURN_SECONDS)
                self.found.append({
                    "index": self.index, "turn": turn, "kind": kind,
                    "sent": sent, "acked": acked, "first_word": first,
                    "ended": ended, "outcome": outcome,
                    "answered": answer == f"DONE {label}",
                    "handled_as": ack.get("handled_as"),
                })
                if ended is None:
                    return
                time.sleep(pause.uniform(*PAUSE_SECONDS))
        finally:
            if watch is not None:
                watch.close()


def heartbeat(stop, late):
    while not stop.is_set():
        at = time.monotonic()
        time.sleep(HEARTBEAT_SECONDS)
        late.append(max(time.monotonic() - at - HEARTBEAT_SECONDS, 0.0))


def main(argv=None):
    out, first, count, turns, start, work, sids, *selected = argv or sys.argv[1:]
    kinds = tuple(selected) if selected else KINDS
    connection = Connection(Paths(), source="stress-run")
    sessions = [Simulated(i, int(turns), float(start), work, sids, connection, kinds)
                for i in range(int(first), int(first) + int(count))]
    threads = [threading.Thread(target=s.run, name=f"stress-s{s.index}")
               for s in sessions]
    stop, late = threading.Event(), []
    threading.Thread(target=heartbeat, args=(stop, late), daemon=True).start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    stop.set()
    Path(out).write_text(json.dumps({
        "turns": [t for s in sessions for t in s.found],
        "errors": {s.index: s.error for s in sessions if s.error},
        "own_lateness": summary(late),
    }))


if __name__ == "__main__":
    main()
