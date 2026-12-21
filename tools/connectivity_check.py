"""Connectivity check for an ovrithen connector: it must load, list its tools, and answer a read-only tool with no
required arguments. Run as: python3 connectivity_check.py <ovrithen-connector-mcp-*.py>. Exit 1 with a reason on any failure."""
import importlib.util
import sys


def fail(reason):
    print("connectivity: FAIL - " + reason)
    sys.exit(1)


def read_only(tool):
    return tool.get("readOnly") is True or (tool.get("annotations") or {}).get("readOnlyHint") is True


def required_args(tool):
    schema = tool.get("input_schema") or tool.get("inputSchema") or {}
    return schema.get("required") or []


def main(path):
    try:
        spec = importlib.util.spec_from_file_location("connector_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as e:  # noqa: BLE001 - reported as the reason
        fail("the file does not load: " + str(e))
    tools = getattr(module, "TOOLS", None)
    if not isinstance(tools, list) or not tools:
        fail("TOOLS must be a non-empty list")
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
            fail("every tool needs a name")
        if not isinstance(tool.get("description"), str):
            fail("tool " + tool["name"] + " needs a description")
    probes = [t for t in tools if read_only(t) and not required_args(t)]
    if not probes:
        fail("no read-only tool without required arguments to check the connector with")
    probe = probes[0]
    try:
        result = module.call(probe["name"], {})
    except Exception as e:  # noqa: BLE001
        fail(probe["name"] + " raised: " + str(e))
    if isinstance(result, dict) and result.get("ok") is False:
        fail(probe["name"] + " answered an error: " + str(result.get("error", "")))
    print("connectivity: ok - " + str(len(tools)) + " tools listed; " + probe["name"] + " answered")


if __name__ == "__main__":
    main(sys.argv[1])