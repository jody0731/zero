"""The stress run's model: a model server on this machine (HTTP, the Chat
Completions API, streamed), its process apart from ZERO's, so ZERO's real
client, its HTTP and its parsing are what a session runs. Like OpenClaw's mock
OpenAI server it has two knobs, the wait before the first chunk and the gap
between chunks; unlike a script, it picks each reply from the conversation it
is sent (`reply_for`), so any number of sessions and subagents each
get the reply their step needs.

A session's turn starts with a message the run sends, "LOAD-TURN KIND LABEL":
  plain      a command in the sandbox, then the answer "DONE LABEL"
  subagent   a command, a subagent started (its task "LOAD-SUB LABEL"), a
             wait for its report ("SUB-DONE LABEL"), then the answer
A subagent runs one command and answers.
GET /stats reports the replies served and any delay in sending their chunks.

    python -m dev.stress.model_server [--first-chunk-seconds S] [--chunk-gap-seconds S]
prints "port N" once it listens on 127.0.0.1.
"""

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from dev.stress.stats import summary  # noqa: E402

TURN, SUB = "LOAD-TURN", "LOAD-SUB"
KINDS = ("plain", "subagent")
# The command every step that runs one runs: small and real
COMMAND = "ls -la | head -n 5 && echo ok"
# Waits for a subagent's report before the turn answers without it
MOST_WAITS = 4


def workload_kind(kinds, session_index, turn_index):
    return kinds[(session_index + turn_index) % len(kinds)]


def text_of(message):
    content = message.get("content")
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content
                        if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def turn_start(messages):
    """The index of the newest user message that starts a load step, and its
    text; (None, "") for none."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "user":
            continue
        text = text_of(message)
        if TURN in text or SUB in text:
            return index, text
    return None, ""


def label_after(mark, text):
    found = re.search(re.escape(mark) + r" (?:(\w+) )?([\w-]+)", text)
    if found is None:
        return None, "?"
    return found.group(1), found.group(2)


def run(command):
    return {"content": "Running it.", "calls": [("run_command", {"command": command})]}


def answer(text):
    return {"content": text, "calls": []}


def reply_for(body):
    """What the model says to a request: (kind of call, reply), the reply's
    `content` and its tool `calls` as (name, arguments)."""
    messages = body.get("messages") or []
    start, text = turn_start(messages)
    if start is None:
        return "other", answer("OK.")
    later = messages[start + 1:]
    step = sum(1 for m in later if m.get("role") == "assistant")
    heard = " ".join(text_of(m) for m in later if m.get("role") != "assistant")
    # A subagent's first message quotes its parent's title, so its own mark
    # is looked for first
    if SUB in text:
        _, label = label_after(SUB, text)
        if step == 0:
            return "subagent", run(COMMAND)
        return "subagent", answer(f"SUB-DONE {label}")
    kind, label = label_after(TURN, text)
    if step == 0:
        return "agent", run(COMMAND)
    if kind == "subagent":
        if step == 1:
            return "agent", {"content": "Starting a subagent.", "calls": [(
                "start_subagent", {
                    "task": f"{SUB} {label}: run one command, then answer.",
                    "context": "fresh", "title": f"load sub {label}",
                })]}
        if f"SUB-DONE {label}" in heard:
            return "agent", answer(f"DONE {label}")
        if step - 2 >= MOST_WAITS:
            return "agent", answer(f"DONE {label} without its report")
        return "agent", {"content": "Waiting for it.",
                         "calls": [("wait", {"wait_seconds": 120})]}
    return "agent", answer(f"DONE {label}")


def halves(text):
    if len(text) < 2:
        return [text]
    middle = len(text) // 2
    return [text[:middle], text[middle:]]


def chunks(reply, model, n):
    """The reply as the Chat Completions API streams it: the text in pieces,
    each call's arguments in two, the finish, then the usage."""

    def chunk(delta=None, finish=None, usage=None):
        body = {"id": f"load-{n}", "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model, "choices": []}
        if delta is not None:
            body["choices"] = [{"index": 0, "delta": delta,
                                "finish_reason": finish}]
        if usage is not None:
            body["usage"] = usage
        return body

    found = [chunk({"role": "assistant", "content": ""})]
    words = reply["content"].split(" ")
    for i, word in enumerate(words):
        found.append(chunk({"content": word if i == 0 else " " + word}))
    for i, (name, args) in enumerate(reply["calls"]):
        first, second = (halves(json.dumps(args)) + [""])[:2]
        found.append(chunk({"tool_calls": [{
            "index": i, "id": f"call_{n}_{i}", "type": "function",
            "function": {"name": name, "arguments": first}}]}))
        if second:
            found.append(chunk({"tool_calls": [{
                "index": i, "function": {"arguments": second}}]}))
    found.append(chunk({}, "tool_calls" if reply["calls"] else "stop"))
    found.append(chunk(usage={"prompt_tokens": 1000, "completion_tokens": 20,
                              "total_tokens": 1020}))
    return found


class ModelServer:
    def __init__(self, first_chunk_seconds, chunk_gap_seconds):
        self.first_chunk_seconds = first_chunk_seconds
        self.chunk_gap_seconds = chunk_gap_seconds
        self.reset()

    def reset(self):
        self.calls = {}
        self.lateness = []
        self.n = 0

    def stats(self):
        return {"calls": dict(self.calls), "lateness": summary(self.lateness),
                "first_chunk_seconds": self.first_chunk_seconds,
                "chunk_gap_seconds": self.chunk_gap_seconds}

    async def handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0"))
            body = await reader.readexactly(length) if length else b""
            if method == "GET" and target.startswith("/stats"):
                found = self.stats()
                if "reset" in target:
                    self.reset()
                await self.reply_json(writer, 200, found)
            elif method == "POST" and target.endswith("/chat/completions"):
                await self.stream(writer, json.loads(body))
            else:
                await self.reply_json(writer, 404, {"error": "not here"})
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def reply_json(self, writer, status, data):
        payload = json.dumps(data).encode()
        writer.write(
            f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
            .encode() + payload)
        await writer.drain()

    async def stream(self, writer, body):
        kind, reply = reply_for(body)
        self.calls[kind] = self.calls.get(kind, 0) + 1
        self.n += 1
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                     b"Cache-Control: no-cache\r\nConnection: close\r\n\r\n")
        await writer.drain()
        began = time.monotonic()
        for i, chunk in enumerate(chunks(reply, body.get("model", "?"), self.n)):
            due = began + self.first_chunk_seconds + i * self.chunk_gap_seconds
            wait = due - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self.lateness.append(max(time.monotonic() - due, 0.0))
            writer.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            await writer.drain()
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()


async def serve(first_chunk_seconds, chunk_gap_seconds):
    model = ModelServer(first_chunk_seconds, chunk_gap_seconds)
    server = await asyncio.start_server(model.handle, "127.0.0.1", 0, backlog=1024)
    port = server.sockets[0].getsockname()[1]
    print(f"port {port}", flush=True)
    async with server:
        await server.serve_forever()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="dev.stress.model_server")
    parser.add_argument("--first-chunk-seconds", type=float, default=0.2)
    parser.add_argument("--chunk-gap-seconds", type=float, default=0.02)
    args = parser.parse_args(argv)
    try:
        asyncio.run(serve(args.first_chunk_seconds, args.chunk_gap_seconds))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
