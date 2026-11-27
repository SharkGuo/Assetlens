"""Exercise the actual stdio transport, including JSON text and tool errors."""

import asyncio
import json
from pathlib import Path
import sys

import pytest

mcp = pytest.importorskip("mcp")
from mcp.client.stdio import stdio_client


def test_stdio_tools(tmp_path):
    root = Path(__file__).resolve().parents[1]
    fixture = root / "tests" / "fixtures" / "MiniUnity"
    params = mcp.StdioServerParameters(
        command=sys.executable,
        args=["-m", "assetlens.mcp_server"],
        cwd=str(root),
        env={"ASSETLENS_DB": str(tmp_path / "mcp.db"), "PYTHONIOENCODING": "utf-8"},
    )

    async def exercise():
        async with stdio_client(params) as (reader, writer):
            async with mcp.ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    "list_projects", "scan_project", "find_unused", "find_duplicates", "search_assets",
                    "largest_assets", "who_references", "asset_summary", "export_dataset",
                }
                assert all(tool.description for tool in tools)

                async def call(name, **kwargs):
                    result = await session.call_tool(name, kwargs)
                    assert not result.isError
                    assert len(result.content) == 1
                    return json.loads(result.content[0].text)

                assert (await call("list_projects"))["items"] == []
                scan = await call("scan_project", name_or_path=str(fixture))
                project = scan["project"]
                assert scan["count"] == 5
                assert (await call("list_projects"))["items"][0]["name"] == project
                unused = await call("find_unused", project=project, type="texture")
                assert [item["path"] for item in unused["items"]] == ["Art/Unused.png"]
                assert unused["items"][0]["reason"] == "no_incoming_ref"
                assert (await call("find_unused", project=project))["excluded"]["scene_root"] == 1
                scenes = await call("find_unused", project=project, reason="scene_root")
                assert [item["path"] for item in scenes["items"]] == ["Scenes/Entry.unity"]
                assert scenes["excluded"] == {}
                assert (await call("find_unused", project=project, include_all=True))["count"] == 2
                matches = await call("search_assets", project=project, query="*COOKIE.?ng", type="texture")
                assert [(item["path"], item["refs_in"]) for item in matches["items"]] == [("Art/Cookie.png", 2)]
                assert "error" in await call("search_assets", project=project, query="*", limit=101)
                assert (await call("find_duplicates", project=project))["count"] == 1
                assert (await call("largest_assets", project=project, n=1))["next_offset"] == 1
                refs = await call("who_references", project=project, path_or_guid="Art/Cookie.png")
                assert refs["count"] == 2
                assert (await call("asset_summary", project=project))["count"] == 5
                out = tmp_path / "mcp.jsonl"
                assert (await call("export_dataset", project=project, out_path=str(out)))["count"] == 5
                assert len(out.read_text(encoding="utf-8").splitlines()) == 5
                assert "error" in await call("largest_assets", project=project, n=101)
                assert "error" in await call("largest_assets", project=project, n="invalid")
                assert "error" in await call("who_references", project=project)
                assert "error" in await call("asset_summary", project="unknown")

    asyncio.run(asyncio.wait_for(exercise(), timeout=60))
