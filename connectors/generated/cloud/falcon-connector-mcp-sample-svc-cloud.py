# Connector generated from the service's MCP tool list (sign-in). No AI was used.
import base64
import json
import os
import urllib.request

BASE = "https://api.example.com"
TOKEN_ENV = "SAMPLE_SVC_TOKEN"
TOOLS = json.loads(base64.b64decode("W3sibmFtZSI6ICJsaXN0X2l0ZW1zIiwgImRlc2NyaXB0aW9uIjogIkxpc3QgaXRlbXMuIiwgImlucHV0X3NjaGVtYSI6IHsidHlwZSI6ICJvYmplY3QiLCAicHJvcGVydGllcyI6IHt9fX1d").decode("utf-8"))


def call(name, arguments):
    if name not in [t["name"] for t in TOOLS]:
        return {"ok": False, "error": "unknown tool: " + str(name)}
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    token = os.environ.get(TOKEN_ENV, "")
    if token:
        headers["authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            text = resp.read().decode("utf-8", errors="replace").strip()
        line = text if text.startswith("{") else next((l[5:].strip() for l in text.splitlines() if l.startswith("data:")), "{}")
        msg = json.loads(line)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if "error" in msg:
        return {"ok": False, "error": str(msg["error"])}
    result = msg.get("result", {})
    out = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    return {"ok": not result.get("isError", False), "text": out}
