"""Generate a connector file automatically, in Python. Runs on the hub or in a GitHub Action. No AI is used here.

Cloud packages, three methods in order:
  1. OpenAPI: the service's OpenAPI 3 description (given, or fetched from a URL). One tool per operation.
  2. Endpoint catalog: a short hand-kept list of real endpoints, for providers with no spec.
  3. Sign-in tool list: the MCP tools the service listed at sign-in, proxied to tools/call.

Local packages, three methods in order:
  1. Declared: the tools written in the package manifest, with their input schemas.
  2. Source scan: functions decorated with @<name>.tool in the package's Python files, with their type hints.
  3. Live handshake: run the package's "run" command and ask it for tools/list. Only when allow_run is true
     (a GitHub Action runner or the hub). It runs the package's code, so it never runs in the cloud.

The "run" command is a list in owner.package.json, for example ["python", "server.py"]. It runs in the package folder.
A local connector calls each tool by starting that command and speaking MCP over stdio for one call.

If every method fails, the caller asks Gemini and passes these reasons on. Generated code must pass check().
CLI:  python -m server.connector_gen input.json output.py
"""

from __future__ import annotations

import ast
import base64
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
METHODS = ("get", "post", "put", "patch", "delete")
MAX_TOOLS = 150
KNOWN_OPENAPI = {
    "github": "https://raw.githubusercontent.com/github/rest-api-description/main/descriptions/api.github.com/api.github.com.json",
}
KNOWN_CATALOG = {
    "github": [
        {"method": "GET", "path": "/user", "name": "get_authenticated_user", "description": "Get the signed-in user.", "params": []},
        {"method": "GET", "path": "/repos/{owner}/{repo}", "name": "get_repo", "description": "Get a repository.",
         "params": [{"name": "owner", "in": "path"}, {"name": "repo", "in": "path"}]},
    ],
}
PY_TYPES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "list": "array", "dict": "object"}


class Failed(Exception):
    pass


def _tool(name: str, description: str, schema: dict, call: dict) -> dict:
    return {"name": name, "description": (description or name).strip()[:500] or name, "input_schema": schema, "call": call}


def _snake(s: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(s))
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").lower()


def _resolve(spec: dict, node: Any, depth: int = 0) -> Any:
    if not isinstance(node, dict) or depth > 10:
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target: Any = spec
        for part in ref[2:].split("/"):
            target = target.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(target, dict) else None
        return _resolve(spec, target, depth + 1)
    return node


def tools_from_openapi(spec: dict) -> tuple[list[dict], int]:
    """Cloud method 1. Each operation becomes one tool that calls its real method and path."""
    if not isinstance(spec, dict) or not str(spec.get("openapi", "")).startswith("3") or not isinstance(spec.get("paths"), dict):
        return [], 0
    tools: list[dict] = []
    used: set[str] = set()
    skipped = 0
    for path, item in spec["paths"].items():
        for method in METHODS:
            op = (item or {}).get(method)
            if not isinstance(op, dict):
                continue
            props: dict[str, dict] = {}
            required: list[str] = []
            params: list[dict] = []
            bad = False
            for raw in list((item or {}).get("parameters", [])) + list(op.get("parameters", [])):
                p = _resolve(spec, raw)
                if not isinstance(p, dict) or p.get("in") not in ("path", "query"):
                    continue
                if not IDENT.match(str(p.get("name", ""))):
                    bad = True
                    break
                sch = _resolve(spec, p.get("schema")) or {}
                props[p["name"]] = {"type": sch.get("type", "string"), "description": p.get("description", "")}
                if p["in"] == "path" or p.get("required"):
                    required.append(p["name"])
                params.append({"name": p["name"], "in": p["in"]})
            body = _resolve(spec, op.get("requestBody")) or {}
            media = (body.get("content") or {}).get("application/json") if isinstance(body, dict) else None
            schema = _resolve(spec, media.get("schema")) if isinstance(media, dict) else None
            if not bad and isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
                for prop, raw in schema["properties"].items():
                    if not IDENT.match(prop) or prop in props:
                        bad = True
                        break
                    ps = _resolve(spec, raw) or {}
                    props[prop] = {"type": ps.get("type", "string"), "description": ps.get("description", "")}
                    params.append({"name": prop, "in": "body"})
                for r in schema.get("required", []):
                    if r in props and r not in required:
                        required.append(r)
            if bad:
                skipped += 1
                continue
            base = _snake(op.get("operationId") or f"{method}_{path}")
            name = base if TOOL_NAME.match(base) else _snake(f"{method}_{path}")
            n, i = name, 2
            while n in used:
                n, i = f"{name}_{i}", i + 1
            if not TOOL_NAME.match(n):
                skipped += 1
                continue
            used.add(n)
            tools.append(_tool(n, op.get("summary") or op.get("description") or f"{method.upper()} {path}",
                               {"type": "object", "properties": props, "required": required},
                               {"method": method.upper(), "path": path, "params": params}))
            if len(tools) >= MAX_TOOLS:
                return tools, skipped
    return tools, skipped


def tools_from_catalog(provider: str) -> list[dict]:
    """Cloud method 2. The hand-kept catalog for a provider."""
    out = []
    for e in KNOWN_CATALOG.get(provider, []):
        props = {p["name"]: {"type": "string", "description": p["name"]} for p in e["params"]}
        out.append(_tool(e["name"], e["description"], {"type": "object", "properties": props, "required": list(props)},
                         {"method": e["method"], "path": e["path"], "params": e["params"]}))
    return out


def tools_from_mcp_list(items: list) -> list[dict]:
    """Cloud method 3. The MCP tools/list the upload got at sign-in."""
    out = []
    for t in items or []:
        if not isinstance(t, dict) or not TOOL_NAME.match(str(t.get("name", ""))):
            continue
        schema = t.get("inputSchema") or t.get("input_schema") or {"type": "object", "properties": {}}
        out.append(_tool(t["name"], str(t.get("description", "")), schema, {"mcp": True}))
        if len(out) >= MAX_TOOLS:
            break
    return out


def tools_declared(items: list) -> list[dict]:
    """Local method 1. Tools written in the package manifest."""
    out = []
    for t in items or []:
        if not isinstance(t, dict) or not TOOL_NAME.match(str(t.get("name", ""))):
            continue
        schema = t.get("input_schema") or t.get("inputSchema") or {"type": "object", "properties": {}}
        out.append(_tool(t["name"], str(t.get("description", "")), schema, {"stdio": True}))
    return out


_DECORATED = re.compile(r"@\s*[A-Za-z_][\w.]*\.tool\s*\([^)]*\)\s*\n\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\((.*?)\)\s*(?:->[^:]*)?:", re.S)


def tools_from_source(source_dir: str) -> list[dict]:
    """Local method 2. Functions decorated with @<name>.tool, with their type hints."""
    out = []
    root = Path(source_dir)
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*.py")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for m in _DECORATED.finditer(text):
            name, args = m.group(1), m.group(2)
            if not TOOL_NAME.match(name):
                continue
            props: dict[str, dict] = {}
            required: list[str] = []
            for part in [a.strip() for a in args.split(",") if a.strip()]:
                if part in ("self", "*", "/") or part.startswith("*"):
                    continue
                pm = re.match(r"([A-Za-z_]\w*)\s*(?::\s*([A-Za-z_][\w\[\], .]*))?\s*(=.*)?$", part)
                if not pm:
                    continue
                arg = pm.group(1)
                typ = (pm.group(2) or "str").split("[")[0].strip()
                props[arg] = {"type": PY_TYPES.get(typ, "string")}
                if pm.group(3) is None:
                    required.append(arg)
            doc = re.search(r'"""(.*?)"""', text[m.end():m.end() + 400], re.S)
            desc = (doc.group(1).strip().splitlines() or [name])[0] if doc else name
            out.append(_tool(name, desc, {"type": "object", "properties": props, "required": required}, {"stdio": True}))
    return out


def _request(method: str, params: dict, req_id: Optional[int] = None) -> dict:
    msg: dict = {"jsonrpc": "2.0", "method": method, "params": params}
    if req_id is not None:
        msg["id"] = req_id
    return msg


def handshake_tools(run: list[str], cwd: Optional[str], timeout: int = 60) -> list[dict]:
    """Local method 3. Run the package's own command and ask it for tools/list. Only when allowed (never in the cloud)."""
    msgs = [
        _request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                "clientInfo": {"name": "ovrithen", "version": "1"}}, 1),
        _request("notifications/initialized", {}),
        _request("tools/list", {}, 2),
    ]
    proc = subprocess.run(run, input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True,
                          text=True, timeout=timeout, cwd=cwd or None)
    for line in proc.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") == 2 and "result" in msg:
            return tools_from_mcp_list(msg["result"].get("tools", []))
    raise Failed("the package did not answer tools/list (exit %s)" % proc.returncode)


def _b64_json(obj: Any) -> str:
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")

def http_connector(service: str, tools: list[dict], token_env: str) -> str:
    specs = [{"name": t["name"], "method": t["call"]["method"], "path": t["call"]["path"], "params": t["call"]["params"]} for t in tools]
    return "\n".join([
        "# Connector generated automatically from the service's own description. No AI was used.",
        "import base64", "import json", "import os", "import urllib.error", "import urllib.parse", "import urllib.request", "",
        "BASE = " + json.dumps(service),
        "TOKEN_ENV = " + json.dumps(token_env),
        'TOOLS = json.loads(base64.b64decode("%s").decode("utf-8"))' % _b64_json(specs), "", "",
        "def call(name, arguments):",
        '    spec = next((t for t in TOOLS if t["name"] == name), None)',
        "    if spec is None:",
        '        return {"ok": False, "error": "unknown tool: " + str(name)}',
        "    arguments = arguments or {}",
        '    path = spec["path"]',
        "    query, body = {}, {}",
        '    for p in spec["params"]:',
        '        v = arguments.get(p["name"])',
        "        if v is None:",
        "            continue",
        '        if p["in"] == "path":',
        '            path = path.replace("{" + p["name"] + "}", urllib.parse.quote(str(v), safe=""))',
        '        elif p["in"] == "query":',
        '            query[p["name"]] = v',
        "        else:",
        '            body[p["name"]] = v',
        '    url = BASE.rstrip("/") + path',
        "    if query:",
        '        url += "?" + urllib.parse.urlencode(query)',
        '    headers = {"accept": "application/json", "user-agent": "ovrithen-connector"}',
        '    token = os.environ.get(TOKEN_ENV, "")',
        "    if token:",
        '        headers["authorization"] = "Bearer " + token',
        "    data = None",
        "    if body:",
        '        headers["content-type"] = "application/json"',
        '        data = json.dumps(body).encode("utf-8")',
        "    req = urllib.request.Request(url, data=data, headers=headers, method=spec[\"method\"])",
        "    try:",
        "        with urllib.request.urlopen(req, timeout=30) as resp:",
        '            return {"ok": True, "text": resp.read().decode("utf-8", errors="replace")}',
        "    except urllib.error.HTTPError as e:",
        '        return {"ok": False, "error": "HTTP " + str(e.code) + ": " + e.read().decode("utf-8", errors="replace")[:500]}',
        "    except Exception as e:",
        '        return {"ok": False, "error": str(e)}',
        "",
    ])


def stdio_connector(run: list[str], tools: list[dict], cwd: Optional[str]) -> str:
    """A local connector. Each call starts the package's own command and speaks MCP over stdio."""
    specs = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]} for t in tools]
    return "\n".join([
        "# Local connector generated automatically. It starts the package with its own run command and calls tools/call over stdio.",
        "import base64", "import json", "import subprocess", "",
        "RUN = " + json.dumps(run),
        "CWD = " + json.dumps(cwd or None),
        'TOOLS = json.loads(base64.b64decode("%s").decode("utf-8"))' % _b64_json(specs), "", "",
        "def call(name, arguments):",
        '    if name not in [t["name"] for t in TOOLS]:',
        '        return {"ok": False, "error": "unknown tool: " + str(name)}',
        "    msgs = [",
        '        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "ovrithen", "version": "1"}}},',
        '        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},',
        '        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}},',
        "    ]",
        "    try:",
        '        proc = subprocess.run(RUN, input="\\n".join(json.dumps(m) for m in msgs) + "\\n", capture_output=True, text=True, timeout=300, cwd=CWD)',
        "    except Exception as e:",
        '        return {"ok": False, "error": str(e)}',
        "    for line in proc.stdout.splitlines():",
        "        try:",
        "            msg = json.loads(line)",
        "        except ValueError:",
        "            continue",
        '        if msg.get("id") == 2:',
        '            if "error" in msg:',
        '                return {"ok": False, "error": str(msg["error"])}',
        '            result = msg.get("result", {})',
        '            text = "\\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")',
        '            return {"ok": not result.get("isError", False), "text": text}',
        '    return {"ok": False, "error": "the package gave no answer (exit " + str(proc.returncode) + ")"}',
        "",
    ])


def proxy_connector(service: str, tools: list[dict], token_env: str) -> str:
    """A cloud connector for tools taken from a sign-in tools/list. Each call goes to the service's tools/call."""
    specs = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]} for t in tools]
    return "\n".join([
        "# Connector generated from the service's MCP tool list (sign-in). No AI was used.",
        "import base64", "import json", "import os", "import urllib.request", "",
        "BASE = " + json.dumps(service),
        "TOKEN_ENV = " + json.dumps(token_env),
        'TOOLS = json.loads(base64.b64decode("%s").decode("utf-8"))' % _b64_json(specs), "", "",
        "def call(name, arguments):",
        '    if name not in [t["name"] for t in TOOLS]:',
        '        return {"ok": False, "error": "unknown tool: " + str(name)}',
        '    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}',
        '    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}',
        '    token = os.environ.get(TOKEN_ENV, "")',
        "    if token:",
        '        headers["authorization"] = "Bearer " + token',
        '    req = urllib.request.Request(BASE, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")',
        "    try:",
        "        with urllib.request.urlopen(req, timeout=60) as resp:",
        '            text = resp.read().decode("utf-8", errors="replace").strip()',
        '        line = text if text.startswith("{") else next((l[5:].strip() for l in text.splitlines() if l.startswith("data:")), "{}")',
        "        msg = json.loads(line)",
        "    except Exception as e:",
        '        return {"ok": False, "error": str(e)}',
        '    if "error" in msg:',
        '        return {"ok": False, "error": str(msg["error"])}',
        '    result = msg.get("result", {})',
        '    out = "\\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")',
        '    return {"ok": not result.get("isError", False), "text": out}',
        "",
    ])

def _cloud(inp: dict, reasons: list[str]) -> Optional[tuple[str, str]]:
    service = inp.get("service", "")
    provider = inp.get("provider") or ("github" if "github" in service else service.split("//")[-1].split("/")[0])
    token_env = re.sub(r"[^A-Z0-9]+", "_", str(inp.get("name", "service")).upper()).strip("_") + "_TOKEN"
    spec = inp.get("openapi")
    url = inp.get("openapi_url") or (KNOWN_OPENAPI.get(provider) if spec is None else None)
    if spec is None and url:
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                spec = json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - kept as a reason
            reasons.append("OpenAPI failed: %s" % e)
    if spec is None and not any(r.startswith("OpenAPI failed") for r in reasons):
        reasons.append("OpenAPI: no description given and none known for %s" % provider)
    if spec is not None:
        tools, skipped = tools_from_openapi(spec)
        if tools:
            return "OpenAPI", http_connector(service, tools, token_env)
        reasons.append("OpenAPI: no usable operations" + (" (%d skipped)" % skipped if skipped else ""))
    tools = tools_from_catalog(provider)
    if tools:
        return "endpoint catalog", http_connector(service, tools, token_env)
    reasons.append("endpoint catalog: nothing listed for %s" % provider)
    tools = tools_from_mcp_list(inp.get("tools_list", []))
    if tools:
        return "sign-in tool list", proxy_connector(service, tools, token_env)
    reasons.append("sign-in tool list: none from the upload")
    return None


def _local(inp: dict, reasons: list[str]) -> Optional[tuple[str, str]]:
    run = inp.get("run")
    if not isinstance(run, list) or not run or not all(isinstance(x, str) for x in run):
        reasons.append('owner.package.json has no "run" command (a list such as ["python", "server.py"])')
        return None
    cwd = inp.get("source_dir") or None
    tools = tools_declared(inp.get("declared_tools", []))
    if tools:
        return "declared tools", stdio_connector(run, tools, cwd)
    reasons.append("declared tools: none in the manifest")
    tools = tools_from_source(inp["source_dir"]) if inp.get("source_dir") else []
    if tools:
        return "source scan", stdio_connector(run, tools, cwd)
    reasons.append("source scan: no @tool functions found")
    if not inp.get("allow_run"):
        reasons.append("live handshake: not allowed here (it runs the package)")
        return None
    try:
        tools = handshake_tools(run, cwd)
    except Exception as e:  # noqa: BLE001
        reasons.append("live handshake failed: %s" % e)
        return None
    if tools:
        return "live handshake", stdio_connector(run, tools, cwd)
    reasons.append("live handshake: no tools answered")
    return None


def check(src: str) -> Optional[str]:
    """The same rules as the hub loader: a TOOLS list, def call(name, arguments), and no eval, exec, compile or __import__."""
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return "syntax error: %s" % e
    if not any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TOOLS" for t in n.targets) for n in tree.body):
        return "no top-level TOOLS list"
    if not any(isinstance(n, ast.FunctionDef) and n.name == "call" and [a.arg for a in n.args.args] == ["name", "arguments"] for n in tree.body):
        return "no top-level def call(name, arguments)"
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec", "compile", "__import__"):
            return "%s() is not allowed in a connector" % node.func.id
    return None


def generate(inp: dict) -> dict:
    """Return {"ok": True, "method", "code"} or {"ok": False, "reasons"}. The caller falls back to Gemini on failure."""
    reasons: list[str] = []
    made = _cloud(inp, reasons) if inp.get("type") == "cloud" else _local(inp, reasons)
    if not made:
        return {"ok": False, "reasons": reasons}
    method, code = made
    problem = check(code)
    if problem:
        return {"ok": False, "reasons": reasons + [method + " made a file that failed the checks: " + problem]}
    return {"ok": True, "method": method, "code": code}


if __name__ == "__main__":
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    result = generate(data)
    if result["ok"]:
        Path(sys.argv[2]).write_text(result["code"], encoding="utf-8")
        print(json.dumps({"ok": True, "method": result["method"]}))
    else:
        print(json.dumps(result))
        sys.exit(1)