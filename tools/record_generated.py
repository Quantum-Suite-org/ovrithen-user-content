# Run by generate-connector. Decides the cloud connector for one request, writes the connector and the manifest,
# and leaves fallback.json behind only when every method failed (the workflow then calls the cloud back).
import json
import re
import sys
import hashlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from connector_gen import generate  # noqa: E402

req = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
uid = req["uid"]
name = re.sub(r"[^a-z0-9-]", "-", str(req.get("name", "")).lower()).strip("-")
fname = "falcon-connector-mcp-%s-cloud.py" % name
request = {"type": "cloud", "name": name, "service": req.get("service"), "openapi_url": req.get("openapi_url"),
           "tools_list": req.get("tools_list") or [], "allow_run": False}
result = generate(request)
Path("connectors/results").mkdir(parents=True, exist_ok=True)
Path("connectors/results/%s.json" % uid).write_text(json.dumps(result), encoding="utf-8")
manifest = {"schema": 1, "uid": uid, "name": name, "type": "cloud", "version": req.get("version") or "1.0.0",
            "connector_file": fname, "sha256": "", "source": {"kind": "cloud", "ref": req.get("service") or uid}}
if result["ok"]:
    Path("connectors/generated/cloud").mkdir(parents=True, exist_ok=True)
    Path("connectors/generated/cloud/" + fname).write_text(result["code"], encoding="utf-8")
    manifest.update(sha256=hashlib.sha256(result["code"].encode("utf-8")).hexdigest(), status="pending_owner_approval", generated_by=result["method"])
else:
    manifest.update(status="waiting_for_fallback", reasons=result["reasons"])
    Path("fallback.json").write_text(json.dumps({"uid": uid, "name": name, "version": manifest["version"],
                                                  "service": req.get("service"), "reasons": result["reasons"]}), encoding="utf-8")
Path("connectors/cloud").mkdir(parents=True, exist_ok=True)
Path("connectors/cloud/%s.json" % uid).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
print(json.dumps({"ok": result["ok"], "status": manifest["status"]}))