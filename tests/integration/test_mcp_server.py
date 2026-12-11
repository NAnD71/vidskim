import os
import sys

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from vidskim.mcp_server import mcp


@pytest.mark.asyncio
async def test_mcp_exposes_the_compact_evidence_toolset():
    async with Client(mcp) as client:
        tools = await client.list_tools()
    assert {tool.name for tool in tools} == {
        "vidskim_open",
        "vidskim_read",
        "vidskim_plan",
        "vidskim_assess",
        "vidskim_finish",
        "vidskim_ask",
        "vidskim_search",
        "vidskim_process",
        "vidskim_status",
        "vidskim_cancel",
        "vidskim_jobs",
    }


@pytest.mark.asyncio
async def test_mcp_stdio_transport_handshake(tmp_path):
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "vidskim.mcp_server"],
        env={**os.environ, "VIDSKIM_HOME": str(tmp_path), "PYTHONUTF8": "1"},
    )
    async with Client(transport) as client:
        tools = await client.list_tools()
    assert len(tools) == 11
    by_name = {tool.name: tool for tool in tools}
    assert "session_id" in by_name["vidskim_status"].inputSchema["properties"]
    assert "session_id" in by_name["vidskim_cancel"].inputSchema["properties"]


def test_mcp_startup_prunes_expired_sessions(tmp_path, monkeypatch):
    from vidskim import mcp_server
    from vidskim.paths import Paths
    from vidskim.service import VidSkimService

    svc = VidSkimService(Paths.resolve(tmp_path))
    svc.store.touch_session("expired_ses", ttl_days=-1)
    svc.store.touch_session("active_ses", ttl_days=7)
    monkeypatch.setattr(mcp_server, "_service", svc)

    pruned = mcp_server._prune_expired_sessions()
    assert pruned["deleted"] == ["expired_ses"]
    remaining = {row["id"] for row in svc.store.list_sessions()}
    assert remaining == {"active_ses"}
