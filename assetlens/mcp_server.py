"""AssetLens tools for MCP hosts using stdio."""

from contextlib import closing
import json

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import TextContent

from . import query as queries
from . import store

class AssetLensServer(FastMCP):
    async def call_tool(self, name, arguments):
        # FastMCP validates arguments before entering the Python tool function.
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            return [TextContent(type="text", text=json.dumps({"error": str(exc)}, ensure_ascii=False))]


mcp = AssetLensServer("AssetLens")


def _call(operation, *args, page_size=None, **kwargs):
    try:
        if page_size is not None and not 1 <= page_size <= 100:
            raise ValueError("Page size must be between 1 and 100")
        with closing(store.connect()) as conn:
            payload = operation(conn, *args, **kwargs)
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        # Expose tool failures on the same JSON channel as successful results.
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


@mcp.tool(structured_output=False)
def list_projects(limit: int = 100, offset: int = 0) -> str:
    """List registered Unity projects, their roots and last scan times. Use next_offset to continue."""
    return _call(queries.list_projects, limit, offset, page_size=limit)


@mcp.tool(structured_output=False)
def scan_project(name_or_path: str) -> str:
    """Refresh one project's on-disk index and return scan counts. A new Unity root path registers its directory name."""
    return _call(queries.scan_project, name_or_path)


@mcp.tool(structured_output=False)
def find_unused(
    project: str, type: str | None = None, reason: str | None = None,
    include_all: bool = False, limit: int = 100, offset: int = 0,
) -> str:
    """Find assets with a GUID and no incoming reference. By default, skip Editor folders, Resources folders and scene roots.

    Each item has a reason. The default report's excluded counts cover all skipped matches of the requested type before paging.
    Use include_all for every reason, or specify editor_script, resources_dynamic, scene_root or no_incoming_ref to select one.
    Both explicit modes return an empty excluded object. Follow next_offset for more.
    """
    return _call(
        queries.find_unused, project, type, limit, offset, reason=reason, include_all=include_all, page_size=limit,
    )


@mcp.tool(structured_output=False)
def search_assets(project: str, query: str, type: str | None = None, limit: int = 100, offset: int = 0) -> str:
    """Search asset paths by case-insensitive substring or full-path glob with * and ?. Optionally filter by asset type.

    Results are sorted by path and include path, type, size_bytes, guid, refs_in and refs_out. Follow next_offset for more.
    """
    return _call(queries.search_assets, project, query, type, limit, offset, page_size=limit)


@mcp.tool(structured_output=False)
def find_duplicates(project: str, limit: int = 100, offset: int = 0) -> str:
    """List duplicate file-content groups by MD5 with member counts and bounded path previews. Offset pages groups."""
    return _call(queries.find_duplicates, project, limit, offset, page_size=limit)


@mcp.tool(structured_output=False)
def largest_assets(project: str, n: int = 10, offset: int = 0) -> str:
    """List the largest source assets by file size in bytes, descending. Use next_offset to page through the ranking."""
    return _call(queries.largest_assets, project, n, offset, page_size=n)


@mcp.tool(structured_output=False)
def who_references(project: str, path_or_guid: str, limit: int = 100, offset: int = 0) -> str:
    """List assets directly referencing the target. Supply its GUID or path relative to Assets and follow next_offset for more."""
    return _call(queries.who_references, project, path_or_guid, limit, offset, page_size=limit)


@mcp.tool(structured_output=False)
def asset_summary(project: str) -> str:
    """Summarize indexed file counts, source bytes and references for one project, with a breakdown by asset type."""
    return _call(queries.asset_summary, project)


@mcp.tool(structured_output=False)
def export_dataset(project: str, out_path: str) -> str:
    """Write one JSONL record per indexed asset to a local file. Return only the destination and row count."""
    return _call(queries.export_dataset, project, out_path)


if __name__ == "__main__":
    mcp.run(transport="stdio")
