import os
import json
import urllib.request
import urllib.error

TOOLS = [
    {
        "name": "nowhere_svc_request",
        "description": "Make an HTTP request to the Nowhere Service API (api.nowhere.example.com).",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The API endpoint path (e.g., / or /v1/status)."
                },
                "method": {
                    "type": "string",
                    "description": "HTTP method (GET, POST, PUT, DELETE). Default is GET.",
                    "default": "GET"
                },
                "headers": {
                    "type": "object",
                    "description": "Optional HTTP headers as key-value pairs.",
                    "additionalProperties": {"type": "string"}
                },
                "body": {
                    "type": "string",
                    "description": "Optional request body string for POST/PUT requests."
                }
            },
            "required": ["path"]
        }
    }
]

def call(name, arguments):
    if name != "nowhere_svc_request":
        return {"ok": False, "error": f"Unknown tool: {name}"}

    base_url = os.environ.get("NOWHERE_SVC_URL", "https://api.nowhere.example.com")
    path = arguments.get("path", "")
    if not path.startswith("/"):
        path = "/" + path

    url = base_url.rstrip("/") + path
    method = arguments.get("method", "GET").upper()
    headers = arguments.get("headers", {})
    body = arguments.get("body")

    # Include authorization if available in environment
    auth_token = os.environ.get("NOWHERE_SVC_TOKEN") or os.environ.get("API_TOKEN")
    if auth_token and "Authorization" not in headers:
        headers["Authorization"] = f"Bearer {auth_token}"

    data = body.encode("utf-8") if body is not None else None

    req = urllib.request.Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)

    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            status_code = response.getcode()
            response_bytes = response.read()
            response_text = response_bytes.decode("utf-8", errors="replace")
            
            result = {
                "status_code": status_code,
                "body": response_text
            }
            return {"ok": True, "text": json.dumps(result)}
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        return {
            "ok": True,
            "text": json.dumps({
                "status_code": e.code,
                "body": error_body,
                "error": str(e)
            })
        }
    except urllib.error.URLError as e:
        return {"ok": False, "error": f"URL error connecting to {url}: {e.reason}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
