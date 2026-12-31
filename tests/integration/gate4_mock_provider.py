"""Local HTTP protocol fixture. No prompts or generated text are persisted."""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "Qwen/Qwen4-35B-A3B-FP8"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self.reply({"status": "ok"})
        elif self.path == "/v1/models":
            self.reply({"data": [{"id": MODEL}]})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/v1/chat/completions" or "Authorization" in self.headers:
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == MODEL and body["max_tokens"] == 256
        production = "--bs2027" in sys.argv
        if production:
            assert body["temperature"] in (0, 0.3, 0.7)
            assert body["seed"] in range(202701, 202706)
        else:
            assert body["temperature"] == 0
        assert body["chat_template_kwargs"]["enable_thinking"] is False
        assert len(body["messages"]) == 2
        prompt = body["messages"][1]["content"]
        assert "Resident of this dwelling." not in prompt
        allowed = json.loads(prompt.split("Permitted actions\n")[-1])
        assert all(fields.endswith("reason") for fields in allowed.values())
        fmt = body["response_format"]
        assert fmt["type"] == "json_schema"
        spec = fmt["json_schema"]
        assert spec["name"] == "resident_decision" and spec["strict"] is True
        schema = spec["schema"]
        branches = schema.get("anyOf", [schema]) if production else schema["anyOf"]
        assert len(branches) == len(allowed)
        state = json.loads(prompt.split("Current state\n")[1].split("\n\n")[0])
        for action, branch in zip(sorted(allowed), branches, strict=True):
            props = branch["properties"]
            assert props["action_type"]["const"] == action
            required = branch["required"]
            assert required == list(props) and branch["additionalProperties"] is False
            assert required[0] == "action_type" and required[-1] == "reason"
            if "dr_event_id" in props:
                assert props["dr_event_id"]["const"] == state["event"]["event_id"]
            if action == "accept_dr":
                assert props["requested_value"]["maximum"] == abs(state["event"]["offered_delta_K"])
        has_memory = "Previous evening\n" in prompt
        with Path(sys.argv[1]).open("a") as log:
            if production:
                log.write(f"{body['seed']} {body['temperature']} {int(has_memory)}\n")
            else:
                log.write(f"{state['time'][:10]} {int(has_memory)}\n")
        choice: dict = {"action_type": "hold", "reason": "Keep current settings."}
        if "accept_dr" in allowed:
            choice.update(
                action_type="accept_dr",
                dr_event_id=state["event"]["event_id"],
                requested_value=1.25,
                unit="K",
                reason="A small reduction is fine.",
            )
        message = {"role": "assistant", "content": json.dumps(choice)}
        self.reply(
            {
                "id": "test",
                "model": MODEL,
                "object": "chat.completion",
                "created": 0,
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 500,
                    "completion_tokens": 25,
                    "total_tokens": 525,
                    "prompt_tokens_details": {"cached_tokens": 200},
                },
            }
        )


if __name__ == "__main__":
    ThreadingHTTPServer.request_queue_size = 512
    server = ThreadingHTTPServer(("127.0.0.1", 8000), Handler)
    print("mock provider ready", flush=True)
    server.serve_forever()
