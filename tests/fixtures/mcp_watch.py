"""Loopback subscription peer. No files or network outside the caller's fixture."""
import json
from pathlib import Path
import sys


KEY = "io.modelcontextprotocol/subscriptionId"
PRIVATE = "DO-NOT-FORWARD-NOTIFICATION"
URI = "fixture://guide/说明"


def events(request, mode="normal"):
    identity = request.get("id")
    method = request["method"]

    def done(result):
        return {"jsonrpc": "2.0", "id": identity, "result": result}

    if method == "server/discover":
        capabilities = {"tools": {"listChanged": True}, "prompts": {"listChanged": True},
                        "resources": {"listChanged": True, "subscribe": mode != "disabled"}}
        yield done({"resultType": "complete", "supportedVersions": ["2026-07-28"], "capabilities": capabilities})
    elif method == "tools/list":
        yield done({"tools": [{"name": "echo", "inputSchema": {"type": "object", "properties": {}}}]})
    elif method == "resources/read":
        yield done({"contents": [{"uri": request["params"]["uri"], "text": "ON-DEMAND-READ"}]})
    elif method == "notifications/cancelled":
        if mode == "late":
            yield {"jsonrpc": "2.0", "id": request["params"]["requestId"], "result": {"private": PRIVATE}}
    elif method == "subscriptions/listen":
        if mode == "no_ack":
            return
        wanted = request["params"]["notifications"]
        meta = {KEY: identity, "secret": PRIVATE}
        granted = dict(wanted)
        if mode == "disabled_ack":
            granted = {}
        if mode == "overbroad":
            granted["promptsListChanged"] = True
        if mode == "bad_ack":
            granted = {"resourceSubscriptions": ["fixture://other"]}
        ack = {"jsonrpc": "2.0", "method": "notifications/subscriptions/acknowledged",
               "params": {"_meta": meta, "notifications": granted}}
        if mode == "error":
            yield {"jsonrpc": "2.0", "id": identity, "error": {"code": -32010, "message": PRIVATE}}
            return
        if mode != "before_ack":
            yield ack
        if mode in ("hold", "disabled_ack", "eof"):
            return
        if mode == "duplicate_ack":
            yield ack
            return
        if mode in ("end", "bad_end"):
            yield done({"resultType": "complete", "_meta": meta if mode == "end" else {}, "ignored": PRIVATE})
            return
        if mode == "cancelled":
            yield {"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": identity, "_meta": meta}}
            return
        params = {"_meta": {KEY: "other"} if mode == "wrong_id" else meta, "ignored": PRIVATE}
        if "resourceSubscriptions" in wanted:
            event = "resources/updated"
            params["uri"] = "fixture://other" if mode == "wrong_uri" else wanted["resourceSubscriptions"][0]
        else:
            event = next(iter(wanted)).removesuffix("ListChanged") + "/list_changed"
        if mode == "unexpected":
            event = "tools/list_changed"
        yield {"jsonrpc": "2.0", "method": "notifications/" + event, "params": params}
    else:
        yield done({})


if __name__ == "__main__":
    record = Path(sys.argv[1])
    for line in sys.stdin.buffer:
        request = json.loads(line)
        with record.open("a", encoding="utf-8") as log:
            log.write(json.dumps(request) + "\n")
        for event in events(request, sys.argv[2]):
            sys.stdout.buffer.write(json.dumps(event).encode() + b"\n")
            sys.stdout.buffer.flush()
