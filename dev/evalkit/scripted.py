"""A scripted stand-in for the model, so the loop can be tested without a model.

Same idea as mini-swe-agent's DeterministicModel and the OpenAI Agents SDK's
ScriptedModel: replies are written in advance and replayed in order, and calling
the model after the script has run out fails the test. Every call streams, as
every call of the harness's does (core/llm.py, `complete`), in the API it is
called in (model/apis/): the Chat Completions API's chunks, its text and a tool
call's arguments in pieces, its usage last; or the Responses API's typed
events, the same pieces, then the response's end with its usage.
"""

import json
import threading
from types import SimpleNamespace

from openai.types.chat import ChatCompletionChunk
from openai.types.responses import (
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
)

class ScriptedModel:
    """Stands in for OpenAI(): its chat.completions and its responses, one
    script for both. Pass it as make_session(client=...).

    Each script item is one model reply:
        {"content": "text"}                           an answer
        {"raw_content": "text"}                       exact provider output
        {"raw_content": ["piece", "piece"]}            exact stream boundaries
        {"tools": [("run_command", {"command": "date"})]}    tool calls; the arguments are
                                                      a dict, or a raw (broken) string
        {"reasoning": "text"}                         reasoning_content before it
        {"finish_reason": "length", ...}              a reply cut off at the limit
                                                      (Responses: incomplete)
        {"incomplete": "reason", ...}                 Responses: incomplete for
                                                      that reason
        {"failed": "why", ...}                        Responses: failed
        {"prompt_tokens": 5000, ...}                  usage (default grows 100/call)
        {"cached_tokens": 4000, ...}                  of those, cache hits
        {"raise": SomeError(...)}                     the call fails instead
    and how it streams:
        {"silent": 5, ...}         nothing for 5 s before the first chunk
        {"stall_after": 1, ...}    nothing more after that many chunks, until
                                   the stream is closed
        {"drip": 0.1, ...}         that many seconds between chunks
        {"progress": 1, ...}       llama.cpp's prompt progress chunks (an empty
                                   delta and `prompt_progress`), every 0.1 s
                                   for that many seconds, before the first
                                   token; the Responses API has none
        {"keepalive": 1, ...}      chunks that carry nothing, every 0.1 s for
                                   that many seconds, before the first token
        {"no_finish": True, ...}   the stream ends without a finish reason
                                   (Responses: without its end)
    A wait ends early when the harness closes the stream. `calls` holds
    what each call showed the model: the Chat Completions API's messages, or
    the Responses API's items after its instructions as a system message.
    """

    def __init__(self, script):
        self.script = list(script)
        # The messages the model was shown, one list per call
        self.calls = []
        # The model name and everything else each call passed
        self.models = []
        self.options = []
        # Each call's stream, so a test can see it was closed
        self.streams = []
        # Which API each call came in
        self.apis = []
        self.chat = self
        self.completions = self
        self.responses = Responses(self)

    @property
    def done(self):
        return not self.script

    def create(self, model, messages, tools=None, stream=False, **options):
        return self.take("chat_completions", model, messages, options, Stream,
                         stream)

    def post(self, path, *, body, **options):
        if path == "/chat/completions":
            return self.create(**body)
        if path == "/responses":
            return self.responses.create(**body)
        raise AssertionError(f"unexpected model endpoint: {path}")

    def take(self, api, model, shown, options, kind, stream):
        if not stream:
            raise AssertionError("every model call streams (core/llm.py)")
        self.calls.append([dict(m) for m in shown])
        self.models.append(model)
        self.options.append(options)
        self.apis.append(api)
        if not self.script:
            raise AssertionError("unexpected model call: the script has run out")
        item = self.script.pop(0)
        if "raise" in item:
            raise item["raise"]
        if "raw_content" in item:
            raw = item["raw_content"]
            pieces = raw if isinstance(raw, list) else halves(raw)
            item = {**item, "content": "".join(pieces), "pieces": pieces}
        reply = kind(item, len(self.calls), model)
        self.streams.append(reply)
        return reply


class Responses:
    """The scripted model's responses.create, the Responses API's door."""

    def __init__(self, model):
        self.model = model

    def create(self, model, input, instructions=None, tools=None,
               stream=False, **options):
        shown = list(input)
        if instructions is not None:
            shown.insert(0, {"role": "system", "content": instructions})
        return self.model.take("responses", model, shown, options,
                               ResponsesStream, stream)


class Stream:
    """One scripted reply's chunks, iterated as the SDK's Stream is; close()
    ends any wait at once, as closing the response does."""

    def __init__(self, item, n, model):
        self.item = item
        self.n = n
        self.model = model
        self.closed = threading.Event()

    def close(self):
        self.closed.set()

    def keepalive(self):
        """What a stream sends that carries nothing."""
        return self.chunk({})

    def progress(self):
        """llama.cpp's prompt progress: an empty delta, and how far the
        server has read the prompt."""
        return self.chunk({"role": "assistant", "content": None}, extra={
            "prompt_progress": {"total": 100, "cache": 0, "processed": 50}})

    def chunk(self, delta=None, finish_reason=None, usage=None, extra=None):
        choices = []
        if delta is not None or finish_reason is not None:
            # Validated as "stop"; the reason itself is set after (below)
            choices = [{
                "index": 0,
                "delta": delta or {},
                "finish_reason": finish_reason and "stop",
            }]
        body = {
            "id": f"scripted-{self.n}",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": self.model,
            "choices": choices,
        }
        if usage is not None:
            body["usage"] = usage
        body.update(extra or {})
        chunk = ChatCompletionChunk.model_validate(body)
        # The SDK builds chunks without checking them, so a finish reason its
        # types don't list (DeepSeek's "aborted") still reaches the harness
        if finish_reason is not None:
            chunk.choices[0].finish_reason = finish_reason
        return chunk

    def chunks(self):
        item, n = self.item, self.n
        reasoning = item.get("reasoning")
        if reasoning:
            for piece in halves(reasoning):
                yield self.chunk({"reasoning_content": piece})
        content = item.get("content")
        if content:
            for piece in item.get("pieces") or halves(content):
                yield self.chunk({"content": piece})
        for i, (name, args) in enumerate(item.get("tools", [])):
            text = args if isinstance(args, str) else json.dumps(args)
            first, second = (halves(text) + [""])[:2]
            yield self.chunk({"tool_calls": [{
                "index": i, "id": f"call_{n}_{i}", "type": "function",
                "function": {"name": name, "arguments": first},
            }]})
            if second:
                yield self.chunk({"tool_calls": [{
                    "index": i, "function": {"arguments": second},
                }]})
        if item.get("no_finish"):
            return
        default = "tool_calls" if item.get("tools") else "stop"
        yield self.chunk({}, item.get("finish_reason", default))
        prompt_tokens = item.get("prompt_tokens", 100 * n)
        completion_tokens = item.get("completion_tokens", 10)
        yield self.chunk(usage={
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_tokens_details": {"cached_tokens": item.get("cached_tokens", 0)},
        })

    def __iter__(self):
        item = self.item
        if self.closed.wait(item.get("silent", 0)):
            return
        progress = item.get("progress", 0)
        while progress > 0:
            yield self.progress()
            progress -= 0.1
            if self.closed.wait(0.1):
                return
        keepalive = item.get("keepalive", 0)
        while keepalive > 0:
            yield self.keepalive()
            keepalive -= 0.1
            if self.closed.wait(0.1):
                return
        for count, chunk in enumerate(self.chunks()):
            if count and self.closed.wait(item.get("drip", 0)):
                return
            if count == item.get("stall_after"):
                self.closed.wait()
                return
            yield chunk


class ResponsesStream(Stream):
    """One scripted reply as the Responses API's typed events: the same
    pieces as the chat chunks, each output item whole when done, then the
    response completed, incomplete or failed with its usage."""

    def event(self, kind, **fields):
        return SimpleNamespace(type=kind, **fields)

    def keepalive(self):
        return self.event("response.in_progress")

    def chunks(self):
        item, n = self.item, self.n
        yield self.event("response.created")
        index = 0
        reasoning = item.get("reasoning")
        if reasoning:
            for piece in halves(reasoning):
                yield self.event("response.reasoning_text.delta",
                                 output_index=index, delta=piece)
            index += 1
        content = item.get("content")
        if content:
            for piece in item.get("pieces") or halves(content):
                yield self.event("response.output_text.delta",
                                 output_index=index, delta=piece)
            index += 1
        for i, (name, args) in enumerate(item.get("tools", [])):
            text = args if isinstance(args, str) else json.dumps(args)
            call = ResponseFunctionToolCall(
                type="function_call", call_id=f"call_{n}_{i}", id=f"fc_{n}_{i}",
                name=name, arguments="", status="in_progress",
            )
            yield self.event("response.output_item.added", output_index=index,
                             item=call)
            for piece in halves(text):
                yield ResponseFunctionCallArgumentsDeltaEvent(
                    type="response.function_call_arguments.delta", item_id=call.id,
                    output_index=index, sequence_number=0, delta=piece,
                )
            done = call.model_copy(update={"arguments": text, "status": "completed"})
            yield self.event("response.output_item.done", output_index=index,
                             item=done)
            index += 1
        if item.get("no_finish"):
            return
        prompt_tokens = item.get("prompt_tokens", 100 * n)
        usage = SimpleNamespace(
            input_tokens=prompt_tokens, output_tokens=item.get("completion_tokens", 10),
            input_tokens_details=SimpleNamespace(
                cached_tokens=item.get("cached_tokens", 0)),
        )
        if "failed" in item:
            response = SimpleNamespace(
                usage=usage, error=SimpleNamespace(message=item["failed"]))
            yield self.event("response.failed", response=response)
            return
        reason = item.get("incomplete")
        if reason is None and item.get("finish_reason") in ("length",
                                                             "content_filter"):
            reason = {"length": "max_output_tokens"}.get(
                item["finish_reason"], item["finish_reason"])
        if reason is not None:
            response = SimpleNamespace(
                usage=usage,
                incomplete_details=SimpleNamespace(reason=reason))
            yield self.event("response.incomplete", response=response)
            return
        yield self.event("response.completed",
                         response=SimpleNamespace(usage=usage))


def halves(text):
    """A text in two pieces, as a stream splits it; a short one whole."""
    if len(text) < 2:
        return [text]
    middle = len(text) // 2
    return [text[:middle], text[middle:]]
