"""Run the real app with a scripted Bedrock client (no AWS calls).

Usage: python tests/fake_server.py PORT
The reply is picked from the last user turn; every payload is kept for /_payloads.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

import boto3  # noqa: E402

PAYLOADS = []
TOOL_CALL = 'TOOL_START\n{"name": "databricks.get_databricks_status", "arguments": {}}\nTOOL_END'

CLIENT_TOOL = '{"name": "render_table", "arguments": {"title": "t"}}'


def _events(*tokens):
    return [{"chunk": {"bytes": json.dumps({"generation": t}).encode()}} for t in tokens]


class FakeBedrock:
    def invoke_model_with_response_stream(self, **kwargs):
        payload = json.loads(kwargs["body"])
        PAYLOADS.append(payload)
        if "nova" in kwargs["modelId"]:
            events = [{"messageStart": {"role": "assistant"}},
                      {"contentBlockDelta": {"delta": {"text": "nova says hi"}, "contentBlockIndex": 0}},
                      {"messageStop": {"stopReason": "end_turn"}}]
            return {"body": [{"chunk": {"bytes": json.dumps(e).encode()}} for e in events]}
        prompt = payload["prompt"]
        if "client-tool" in prompt:
            return {"body": _events("TOOL_START\n", CLIENT_TOOL, "\nTOOL_", "END")}
        if "use-tool" in prompt:
            if "TOOL_RESULT" in prompt:
                return {"body": _events("FINAL-ANSWER")}
            return {"body": _events(TOOL_CALL[:20], TOOL_CALL[20:])}
        return {"body": _events("Hello ", "there")}


boto3.client = lambda *a, **k: FakeBedrock()

import uvicorn  # noqa: E402
from main import app  # noqa: E402


@app.get("/_payloads")
def payloads():
    return PAYLOADS


uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
