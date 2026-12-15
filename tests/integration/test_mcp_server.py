import os
import sys

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from optogram.mcp_server import mcp


@pytest.mark.asyncio
async def test_mcp_exposes_the_compact_evidence_toolset():
    async with Client(mcp) as client:
        tools = await client.list_tools()
    assert {tool.name for tool in tools} == {
        "optogram_open",
        "optogram_read",
        "optogram_plan",
        "optogram_assess",
        "optogram_finish",
        "optogram_ask",
        "optogram_search",
        "optogram_process",
        "optogram_status",
        "optogram_cancel",
        "optogram_jobs",
    }


@pytest.mark.asyncio
async def test_mcp_stdio_transport_handshake(tmp_path):
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "optogram.mcp_server"],
        env={**os.environ, "OPTOGRAM_HOME": str(tmp_path), "PYTHONUTF8": "1"},
    )
    async with Client(transport) as client:
        tools = await client.list_tools()
    assert len(tools) == 11
    by_name = {tool.name: tool for tool in tools}
    assert "session_id" in by_name["optogram_status"].inputSchema["properties"]
    assert "session_id" in by_name["optogram_cancel"].inputSchema["properties"]


def test_mcp_startup_prunes_expired_sessions(tmp_path, monkeypatch):
    from optogram import mcp_server
    from optogram.paths import Paths
    from optogram.service import OptogramService

    svc = OptogramService(Paths.resolve(tmp_path))
    svc.store.touch_session("expired_ses", ttl_days=-1)
    svc.store.touch_session("active_ses", ttl_days=7)
    monkeypatch.setattr(mcp_server, "_service", svc)

    pruned = mcp_server._prune_expired_sessions()
    assert pruned["deleted"] == ["expired_ses"]
    remaining = {row["id"] for row in svc.store.list_sessions()}
    assert remaining == {"active_ses"}


@pytest.mark.asyncio
async def test_mcp_visual_read_returns_inline_image_content(tmp_path, monkeypatch):
    from PIL import Image

    from optogram import mcp_server

    sheet_path = tmp_path / "contact-sheet.jpg"
    Image.new("RGB", (126, 84), color=(40, 120, 200)).save(sheet_path, format="JPEG")

    class FakeService:
        async def read(self, **kwargs):
            return {
                "ok": True,
                "kind": "visual",
                "frames": [str(sheet_path)],
                "contact_sheet": str(sheet_path),
                "contact_sheet_grid": "3x3",
            }

        async def maybe_qr_login_url(self):
            return None

    monkeypatch.setattr(mcp_server, "_service", FakeService())
    async with Client(mcp) as client:
        res = await client.call_tool(
            "optogram_read",
            {"video_id": "BV1xx", "kind": "visual", "start": 0, "end": 10},
        )
    content_types = [block.type for block in res.content]
    assert "text" in content_types
    assert "image" in content_types
    assert res.structured_content["inline_image"] == "contact-sheet.jpg"
    assert res.structured_content["contact_sheet_grid"] == "3x3"
