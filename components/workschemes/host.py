"""The disposable Python canvas. Its only runtime interface is the inherited stream."""

import asyncio
import contextvars
import hashlib
import inspect
import json
import os
import sys
import types


MAX_FRAME_BYTES = 16 * 1024 * 1024
_current = contextvars.ContextVar("work_branch")


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def fingerprint(method, arguments):
    data = json.dumps([method, arguments], allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def pack(value):
    if isinstance(value, Agent):
        return {"$work.agent": value.receipt}
    if isinstance(value, Board):
        return {"$work.board": value.id}
    if isinstance(value, (list, tuple)):
        return [pack(item) for item in value]
    if isinstance(value, dict):
        if len(value) == 1:
            key, item = next(iter(value.items()))
            if key in ("$work.agent", "$work.board", "$work.literal"):
                return {"$work.literal": [key, pack(item)]}
        return {key: pack(item) for key, item in value.items()}
    return value


def unpack(work, value):
    if isinstance(value, dict):
        if value.keys() == {"$work.literal"}:
            key, item = value["$work.literal"]
            return {key: unpack(work, item)}
        if value.keys() == {"$work.agent"}:
            return work._agent(value["$work.agent"])
        if value.keys() == {"$work.board"}:
            return Board(work, value["$work.board"])
        return {key: unpack(work, item) for key, item in value.items()}
    if isinstance(value, list):
        return [unpack(work, item) for item in value]
    return value


def agent_id(target):
    return target.id if isinstance(target, Agent) else target


def targets(values):
    items = (values,) if isinstance(values, (Agent, str)) else values
    return [agent_id(item) for item in items]


class Agent:
    def __init__(self, work, receipt):
        self._work = work
        self.receipt = receipt

    @property
    def id(self):
        return self.receipt["agent_id"]

    @property
    def worktree(self):
        return self.receipt["worktree"]

    async def run(self, message, *, reply_schema=None, mode=None, network=None, model=None, effort=None):
        return await self._work.invoke(
            "run", agent_id=self.id, text=message, reply_schema=reply_schema,
            mode=mode, network=network, model=model, effort=effort,
        )

    async def send(self, message):
        return await self._work.send(self.id, message)

    async def answer(self, ask_id, message, *, choice=None):
        return await self._work.invoke(
            "answer", agent_id=self.id, ask_id=ask_id, text=message, choice=choice,
        )

    async def stop(self, *, close=False, discard_changes=False):
        return await self._work.invoke(
            "stop", agent_id=self.id, close=close, discard_changes=discard_changes,
        )


class Board:
    def __init__(self, work, board_id):
        self._work = work
        self.id = board_id

    async def post(self, text):
        return await self._work.invoke("post", board_id=self.id, text=text)

    async def read(self, since_seq=0):
        return await self._work.invoke("read", board_id=self.id, since_seq=since_seq)

    async def wait(self, since_seq=0, mentions=None, timeout_seconds=None):
        return await self._work.invoke(
            "wait_post", board_id=self.id, since_seq=since_seq,
            mentions=mentions, timeout_seconds=timeout_seconds,
        )


class Branch:
    def __init__(self, prefix):
        self.prefix = prefix
        self.index = 0

    def next_key(self):
        self.index += 1
        return f"{self.prefix}/{self.index}"


class Work:
    def __init__(self, rpc, launch):
        self._rpc = rpc
        self.id = launch["id"]
        self.workspace = launch["workspace"]
        self._previous = launch["history"]
        self._seen = set()
        self._active = set()
        self._blocked = 0
        self._root = Branch(str(launch["generation"]))
        self._agents = {}
        self._updates = {}

    def _agent(self, receipt):
        sid = receipt["agent_id"]
        if sid not in self._agents:
            self._agents[sid] = Agent(self, receipt)
        return self._agents[sid]

    def _refresh(self, key, sid, receipt):
        """Remember the producing step, even when the branch returns a different value."""
        if sid in self._agents:
            self._agents[sid].receipt = receipt
        parent = key
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            if "/" in parent and not parent.rsplit("/", 1)[1].startswith("branch"):
                self._updates.setdefault(parent, {})[sid] = key

    def _replay(self, response):
        for sid, key in response.get("updates", {}).items():
            value = self._previous[key]["completed"]["value"]
            if isinstance(value, list):
                value = next(item for item in value if item["agent_id"] == sid)
            self._refresh(key, sid, value)
        return unpack(self, self._value(response))

    def _complete(self, key, **result):
        self._rpc("complete", key=key, updates=self._updates.pop(key, {}), **result)

    def _begin(self, operation, arguments):
        key = _current.get().next_key()
        self._seen.add(key)
        prior = self._previous.get(key)
        if prior is not None:
            if prior["digest"] != fingerprint(operation, arguments):
                raise RuntimeError(f"replay_diverged at {key} ({operation})")
            if "completed" in prior:
                return key, prior["completed"]
            if prior.get("perform"):
                return key, {"perform": True}
        return key, self._rpc("invoke", key=key, operation=operation, arguments=arguments)

    def _verified_progress(self):
        for key in self._previous.keys() - self._seen:
            parent = key
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                if parent in self._seen and "completed" in self._previous.get(parent, {}):
                    break
            else:
                raise RuntimeError(f"replay_diverged at missing step {key}")

    def _park_if_blocked(self):
        if self._blocked and self._blocked == len(self._active):
            self._verified_progress()
            self._rpc("park")
            # An unwind would execute finally clauses at a suspension point.
            os._exit(0)

    @staticmethod
    def _value(response):
        if "error" in response:
            raise RuntimeError(response["error"])
        return response["value"]

    async def invoke(self, operation, *, refresh=(), **fields):
        key, response = self._begin(operation, {k: v for k, v in fields.items() if v is not None})
        if response.get("pending"):
            self._blocked += 1
            try:
                self._park_if_blocked()
                await asyncio.Future()
            finally:
                self._blocked -= 1
        result = self._value(response)
        if operation in ("run", "answer", "stop"):
            self._refresh(key, fields["agent_id"], result)
        for receipt in result if refresh else ():
            if receipt["agent_id"] in refresh:
                self._refresh(key, receipt["agent_id"], receipt)
        return result

    async def agent_access(self):
        """Read the launch options as a replayable step."""
        return await self.invoke("agent_access")

    async def agent(self, message=None, *, title=None, frame="", place="inherit", context="fresh",
                    model=None, effort=None, mode=None, network=None, tools=None, skills=None,
                    boards=None, contacts=None, budget_weighted_tokens=None, turn_timeout_seconds=None,
                    reply_schema=None, wait=True):
        receipt = await self.invoke(
            "agent", text=message, title=title, frame=frame, place=place, context=context,
            model=model, effort=effort, mode=mode, network=network, tools=tools, skills=skills,
            boards=[item.id if isinstance(item, Board) else item for item in boards or ()],
            contacts=targets(contacts or ()), budget_weighted_tokens=budget_weighted_tokens,
            turn_timeout_seconds=turn_timeout_seconds, reply_schema=reply_schema, wait_for_reply=wait,
        )
        return self._agent(receipt)

    @staticmethod
    def result(receipt, *, structured=False):
        """Require a completed turn before using its reply as evidence."""
        state = receipt["state"]
        reply = receipt.get("reply") or {}
        value = reply.get("data" if structured else "answer")
        if state == "idle" and (value is not None if structured else isinstance(value, str) and value.strip()):
            return value
        detail = receipt.get("error") or ("missing reply" if state == "idle" else "turn incomplete")
        raise RuntimeError(f"Agent {receipt['agent_id']} ({state}): {detail}")

    async def board(self, name="main", *, members=()):
        result = await self.invoke("open", name=name, members=targets(members))
        return Board(self, result["board_id"])

    async def send(self, to, message):
        return await self.invoke("send", to=targets(to), text=message)

    async def wait(self, targets=(), *, until="all_settled", timeout_seconds=None):
        watched = (targets,) if isinstance(targets, (Agent, str)) else list(targets)
        return await self.invoke(
            "observe", targets=[agent_id(item) for item in watched],
            refresh={item.id for item in watched if isinstance(item, Agent)},
            until=until, timeout_seconds=timeout_seconds,
        )

    async def ask(self, question, *, choices=None):
        return await self.invoke("ask", question=question, choices=choices)

    async def restart(self, new_args):
        self._verified_progress()
        self._rpc("restart", args=pack(new_args))
        os._exit(0)

    def _failure(self, key, error):
        message = str(error)
        if type(error) is not RuntimeError or not message:
            message = f"{type(error).__name__}: {message}"
        self._complete(key, error=message)
        if not isinstance(error, Exception):
            raise error
        raise RuntimeError(message) from error

    async def _local(self, operation, arguments, fn, /, *args, **kwargs):
        key, response = self._begin(operation, arguments)
        if not response.get("perform"):
            if inspect.iscoroutine(fn):
                fn.close()
            return self._replay(response)
        token = _current.set(Branch(key))
        try:
            if inspect.isawaitable(fn):
                result = await fn
            else:
                if inspect.iscoroutinefunction(fn):
                    result = fn(*args, **kwargs)
                else:
                    result = await asyncio.to_thread(fn, *args, **kwargs)
                if inspect.isawaitable(result):
                    result = await result
            packed = json.loads(encode(pack(result)))
        except BaseException as exc:
            self._failure(key, exc)
        finally:
            _current.reset(token)
        self._complete(key, value=packed)
        return unpack(self, packed)

    async def step(self, name, fn, *args, **kwargs):
        return await self._local(
            "step", {"name": name, "args": pack(args), "kwargs": pack(kwargs)}, fn, *args, **kwargs,
        )

    async def parallel(self, *branches):
        if not branches:
            return []
        key, response = self._begin("parallel", {"count": len(branches)})
        if not response.get("perform"):
            for item in branches:
                if inspect.iscoroutine(item):
                    item.close()
            return self._replay(response)

        async def branch(index, item):
            _current.set(Branch(f"{key}/branch{index}"))
            value = await self._local("branch", {"index": index}, item)
            self._active.discard(asyncio.current_task())
            self._park_if_blocked()
            return value

        tasks = [asyncio.create_task(branch(i, item)) for i, item in enumerate(branches)]
        self._active.discard(asyncio.current_task())
        self._active.update(tasks)
        try:
            results = await asyncio.gather(*tasks)
        except BaseException as exc:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._failure(key, exc)
        finally:
            self._active.difference_update(tasks)
            self._active.add(asyncio.current_task())
        self._complete(key, value=pack(results))
        return results

    async def execute(self, launch):
        self._active.add(asyncio.current_task())
        _current.set(self._root)
        module = types.ModuleType("workscheme")
        module.__file__ = launch["path"]
        sys.modules[module.__name__] = module
        source = launch["source"]
        if hashlib.sha256(source.encode()).hexdigest() != launch["sha256"]:
            raise RuntimeError("Invalid launch snapshot.")
        exec(compile(source, module.__file__, "exec"), vars(module))
        fn = getattr(module, "run", None)
        if not inspect.iscoroutinefunction(fn):
            raise TypeError("Define async def run(work, args).")
        args = launch["args"]
        value = await fn(self, unpack(self, args) if launch["generation"] else args)
        self._verified_progress()
        self._rpc("finish", value=value)


def serve():
    # Reserve both protocol streams before any imported script can use stdio.
    incoming, outgoing = os.dup(0), os.dup(1)
    with open(os.devnull, "r+b") as blank:
        os.dup2(blank.fileno(), 0)
        os.dup2(blank.fileno(), 1)
    with os.fdopen(incoming, "rb") as reader, os.fdopen(outgoing, "wb") as writer:
        sequence = 0

        def rpc(method, **params):
            nonlocal sequence
            sequence += 1
            message = encode({"jsonrpc": "2.0", "id": sequence, "method": method, "params": params})
            if len(message) > MAX_FRAME_BYTES:
                raise ValueError("Workscheme message exceeds 16 MiB.")
            writer.write(message + b"\n")
            writer.flush()
            response = json.loads(reader.readline(MAX_FRAME_BYTES + 1))
            if response.get("id") != sequence or response.get("jsonrpc") != "2.0":
                raise RuntimeError("Invalid host response.")
            if "error" in response:
                raise RuntimeError(response["error"]["message"])
            return response["result"]

        launch = rpc("launch")
        try:
            asyncio.run(Work(rpc, launch).execute(launch))
        except BaseException as exc:
            rpc("fail", error=f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    serve()
