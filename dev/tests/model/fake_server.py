"""A model server of one's own, for tests: the OpenAI APIs' doors ZERO
uses, on localhost. `/v1/chat/completions` (the Chat Completions API) and
`/v1/responses` (the Responses API) stream one reply, word by word, as
each API streams; `/v1/models` lists the models, with a window where
`windows` gives one (as vLLM's max_model_len). It keeps what it was sent
(the path, the key, the body), so a test can see a call arrive. `broken`
makes every model call fail with a 500, `unlisted` makes /v1/models a 404.
`answer_model` can send a specific reply and return true to replace the
normal stream. A directory override can return an error object for a 503.

What it honours, for measuring a model's features (model/features.py):
`thinks` None never thinks, "always" thinks in every reply, "asked" thinks
unless the request turns thinking off; `structured` answers a request for
JSON with {"colour": "red"}; `refuse` names request fields it answers with a
400 (response_format, text, reasoning_effort, reasoning). `progress` sends a llama.cpp prompt progress chunk first when the request
asks for it (return_progress). `tokenizes` answers
llama.cpp's /tokenize at the server's root, a token for every two characters;
without it that door is a 404."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# What the server thinks, when it does
THOUGHT = "Let me think."


class FakeServer:
    def __init__(self, models=("small",), reply="hello from the server",
                 key=None, windows=None, broken=False, unlisted=False,
                 thinks=None, structured=False, refuse=(), tokenizes=False,
                 progress=False, model_metadata=None, models_for_key=None,
                 answer_model=None):
        self.models = list(models)
        self.windows = windows or {}
        self.broken = broken
        self.unlisted = unlisted
        self.reply = reply
        self.thinks = thinks
        self.structured = structured
        self.refuse = set(refuse)
        self.tokenizes = tokenizes
        self.progress = progress
        self.model_metadata = model_metadata or (lambda name, seen: {})
        # The key it takes; None takes any, or none
        self.key = key
        self.seen = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def refused(self):
                given = self.headers.get("Authorization", "")
                if server.key is None or given == f"Bearer {server.key}":
                    return False
                self.answer(401, {"error": {"message": "bad key"}})
                return True

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                server.seen.append(
                    (self.path, self.headers.get("Authorization"), None)
                )
                if self.refused():
                    return
                if self.path.rstrip("/") != "/v1/models" or server.unlisted:
                    return self.answer(404, {"error": {"message": "no"}})
                models = server.models
                if models_for_key is not None:
                    models = models_for_key(self.headers.get("Authorization"))
                    if models is None:
                        return self.answer(503, {"error": {"message": "Try again"}})
                    if isinstance(models, dict):
                        return self.answer(503, {"error": models})
                self.answer(200, {"object": "list", "data": [
                    {"id": name, "object": "model",
                     **({"max_model_len": server.windows[name]}
                        if name in server.windows else {}),
                     **server.model_metadata(name, server.seen)}
                    for name in models
                ]})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                server.seen.append(
                    (self.path, self.headers.get("Authorization"), body)
                )
                if self.refused():
                    return
                if self.path == "/tokenize":
                    if not server.tokenizes:
                        return self.answer(404, {"error": "not found"})
                    count = len(body.get("content", "")) // 2
                    return self.answer(200, {"tokens": [0] * count})
                if answer_model is not None and answer_model(self, body):
                    return
                if server.broken:
                    return self.answer(500, {"error": {"message": "it broke"}})
                refused = server.refuse & set(body)
                if refused:
                    return self.answer(400, {"error": {
                        "message": f"unknown field {sorted(refused)[0]}"}})
                responses = self.path.rstrip("/").endswith("/responses")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if responses:
                    self.stream_responses(body)
                else:
                    self.stream_chat(body)

            def text(self, body, asked_json, effort):
                """(the thought, the answer's words) for this request."""
                thought = None
                if server.thinks == "always" or (
                    server.thinks == "asked" and effort != "none"
                ):
                    thought = THOUGHT
                if asked_json and server.structured:
                    return thought, ['{"colour": "red"}']
                *words, last = server.reply.split(" ")
                return thought, [*(f"{word} " for word in words), last]

            def stream_chat(self, body):
                if server.progress and body.get("return_progress"):
                    self.event({
                        "id": "c", "object": "chat.completion.chunk",
                        "model": body.get("model"),
                        "choices": [{"index": 0, "delta": {"role": "assistant"},
                                     "finish_reason": None}],
                        "prompt_progress": {"total": 9, "cache": 0,
                                            "processed": 0},
                    })
                thought, words = self.text(
                    body, "response_format" in body,
                    body.get("reasoning_effort"),
                )
                if thought:
                    self.chunk(body, {"reasoning_content": thought}, None)
                for word in words:
                    self.chunk(body, {"content": word}, None)
                self.chunk(body, {}, "stop")
                usage = {"prompt_tokens": 10, "completion_tokens": 3,
                         "total_tokens": 13,
                         "prompt_tokens_details": {"cached_tokens": 4}}
                self.event({"id": "c", "object": "chat.completion.chunk",
                            "model": body.get("model"), "choices": [],
                            "usage": usage})
                self.wfile.write(b"data: [DONE]\n\n")

            def chunk(self, body, delta, finish):
                self.event({
                    "id": "c", "object": "chat.completion.chunk",
                    "model": body.get("model"),
                    "choices": [{"index": 0, "delta": delta,
                                 "finish_reason": finish}],
                })

            def stream_responses(self, body):
                effort = (body.get("reasoning") or {}).get("effort")
                thought, words = self.text(body, "text" in body, effort)
                number = iter(range(1000))
                response = {
                    "id": "resp_1", "object": "response", "created_at": 0,
                    "model": body.get("model"), "status": "in_progress",
                    "output": [], "parallel_tool_calls": True,
                    "tool_choice": "auto", "tools": [],
                }
                self.typed("response.created", number, response=response)
                index = 0
                if thought:
                    self.typed("response.reasoning_text.delta", number,
                               item_id="rs_1", output_index=index,
                               content_index=0, delta=thought)
                    index += 1
                for word in words:
                    self.typed("response.output_text.delta", number,
                               item_id="msg_1", output_index=index,
                               content_index=0, delta=word, logprobs=[])
                usage = {"input_tokens": 10, "output_tokens": 3,
                         "total_tokens": 13,
                         "input_tokens_details": {"cached_tokens": 4},
                         "output_tokens_details": {"reasoning_tokens": 0}}
                self.typed("response.completed", number, response={
                    **response, "status": "completed", "usage": usage,
                })

            def typed(self, kind, number, **fields):
                payload = {"type": kind, "sequence_number": next(number),
                           **fields}
                self.wfile.write(f"event: {kind}\n".encode())
                self.event(payload)

            def event(self, payload):
                self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
