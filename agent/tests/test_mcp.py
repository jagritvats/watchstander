import pytest
from mcp.server.mcpserver.exceptions import ToolError
from watchstander.ledger import Ledger
from watchstander.mcp_server import build_server
from watchstander.tools import read_tools
from watchstander.tools.kube import Kube
from watchstander.tools.signals import Signals


def _text(result) -> str:
    content = result[0] if isinstance(result, tuple) else result
    if hasattr(content, "content"):
        content = content.content
    return "".join(getattr(c, "text", "") for c in content)


async def test_tools_are_listed_read_only_with_schemas_from_signatures():
    server = build_server(read_tools(Signals(), Kube(run=lambda a: (0, "", ""))))
    tools = {t.name: t for t in await server.list_tools()}
    assert {"prom_query", "logs", "k8s_get", "deploy_history"} <= set(tools)
    assert tools["prom_query"].annotations.read_only_hint is True
    schema = tools["pod_logs"].input_schema
    assert schema["required"] == ["target"]
    assert {"tail", "previous", "grep"} <= set(schema["properties"])


async def test_calls_are_recorded_with_evidence_ids():
    ledger = Ledger()
    kube = Kube(run=lambda a: (0, "NAME READY\nledger 1/1", ""))
    server = build_server(kube.tools(), ledger)
    out = _text(await server.call_tool("k8s_get", {"kind": "pods"}))
    assert out.startswith('[E1] <observation tool="k8s_get"') and "\nNAME READY" in out
    assert ledger.entries["E1"].tool == "k8s_get"


async def test_bad_input_is_a_tool_error_not_evidence():
    ledger = Ledger()
    server = build_server(Kube(run=lambda a: (0, "", "")).tools(), ledger)
    with pytest.raises(ToolError, match="kind' must be one of"):
        await server.call_tool("k8s_get", {"kind": "secrets"})
    assert ledger.entries == {}
