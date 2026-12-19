import json
import os
import subprocess
import sys
import threading
import queue

TOOLS = [
    {
        "name": "greet",
        "description": "A local test MCP server greet tool.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Name to greet"
                }
            },
            "required": ["name"]
        }
    }
]

class LocalMCPServerConnector:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.request_id = 0
        self.responses = {}
        self.reader_thread = None
        self._start_server()

    def _start_server(self):
        current_dir = os.path.dirname(os.path.abspath(__file__))
        env = os.environ.copy()
        
        self.proc = subprocess.Popen(
            [sys.executable, "server.py"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=current_dir,
            env=env,
            text=True,
            bufsize=1
        )

        self.reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self.reader_thread.start()

        # Initialize MCP session
        init_req = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "falcon-connector",
                    "version": "1.0.0"
                }
            }
        }
        self._send_raw(init_req)
        
        # Send initialized notification
        notif = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized"
        }
        self._send_raw(notif)

    def _next_id(self):
        with self.lock:
            self.request_id += 1
            return self.request_id

    def _send_raw(self, data):
        line = json.dumps(data) + "\n"
        with self.lock:
            if self.proc and self.proc.stdin:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()

    def _read_stdout(self):
        while self.proc and self.proc.stdout:
            line = self.proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                if "id" in msg and msg["id"] is not None:
                    req_id = msg["id"]
                    with self.lock:
                        self.responses[req_id] = msg
            except json.JSONDecodeError:
                continue

    def call_tool(self, name, arguments):
        req_id = self._next_id()
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments
            }
        }

        self._send_raw(payload)

        # Wait for response with timeout
        import time
        start_time = time.time()
        while time.time() - start_time < 30:
            with self.lock:
                if req_id in self.responses:
                    resp = self.responses.pop(req_id)
                    if "error" in resp:
                        return {"ok": False, "error": str(resp["error"])}
                    result = resp.get("result", {})
                    
                    # Extract text content from MCP result format
                    content_list = result.get("content", [])
                    text_parts = []
                    for item in content_list:
                        if isinstance(item, dict) and item.get("type") == "text":
                            text_parts.append(item.get("text", ""))
                    
                    text_output = "\n".join(text_parts) if text_parts else json.dumps(result)
                    return {"ok": True, "text": text_output}
            time.sleep(0.05)

        return {"ok": False, "error": "Timeout waiting for MCP server response"}

# Singleton connector instance
_connector = None
def _get_connector():
    global _connector
    if _connector is None:
        _connector = LocalMCPServerConnector()
    return _connector

def call(name, arguments):
    try:
        connector = _get_connector()
        return connector.call_tool(name, arguments)
    except Exception as e:
        return {"ok": False, "error": str(e)}
