"""Shared CLI and MCP operations. Results contain only JSON-compatible values."""

from functools import wraps
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .scanner import ASSET_TYPES, scan_project
from .store import NotFound, add_project

__all__ = [
    "add_project", "scan_project", "list_projects", "resolve_project", "find_unused",
    "find_duplicates", "largest_assets", "who_references", "deps", "asset_summary",
    "export_dataset", "search_assets",
]

_FIELDS = "path, type, size_bytes, guid"
_EXCLUDED_REASONS = ("editor_script", "resources_dynamic", "scene_root")
UNUSED_REASONS = (*_EXCLUDED_REASONS, "no_incoming_ref")


def _snapshot(operation):
    """Keep all SELECTs in a report on one committed scan during concurrent rescans."""
    @wraps(operation)
    def read(conn, *args, **kwargs):
        if conn.in_transaction:
            return operation(conn, *args, **kwargs)
        with conn:
            conn.execute("BEGIN")
            return operation(conn, *args, **kwargs)
    return read


def _page(conn, sql, params, limit, offset):
    if not isinstance(limit, int) or not 1 <= limit < 2**63 - 1:
        raise ValueError("limit must be a positive integer within SQLite's range")
    if not isinstance(offset, int) or not 0 <= offset < 2**63 - 1:
        raise ValueError("offset must be a nonnegative integer within SQLite's range")
    rows = conn.execute(sql + " LIMIT ? OFFSET ?", (*params, limit + 1, offset)).fetchall()
    return {
        "count": min(len(rows), limit),
        "items": [dict(row) for row in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


def list_projects(conn, limit=100, offset=0):
    return _page(conn, "SELECT name, root_path, scanned_at FROM projects ORDER BY name", (), limit, offset)


def resolve_project(conn, project):
    if project is not None:
        if conn.execute("SELECT 1 FROM projects WHERE name = ?", (project,)).fetchone() is None:
            raise NotFound(f"Unknown project: {project}")
        return project
    rows = conn.execute("SELECT name FROM projects ORDER BY name LIMIT 2").fetchall()
    if not rows:
        raise NotFound("No registered projects. Run 'assetlens projects add NAME PATH' first.")
    if len(rows) > 1:
        raise ValueError("Multiple projects are registered. Choose one with --project NAME.")
    return rows[0]["name"]


def _scanned(conn, project):
    row = conn.execute("SELECT scanned_at FROM projects WHERE name = ?", (project,)).fetchone()
    if row is None:
        raise NotFound(f"Unknown project: {project}")
    if row["scanned_at"] is None:
        raise ValueError(f"Project has no scan yet: {project}")
    return row["scanned_at"]


def _check_type(asset_type):
    if asset_type is not None and asset_type not in ASSET_TYPES:
        raise ValueError("Unknown asset type. Choose from " + ", ".join(sorted(ASSET_TYPES)))


@_snapshot
def find_unused(conn, project, type=None, limit=100, offset=0, *, reason=None, include_all=False):
    _scanned(conn, project)
    _check_type(type)
    if reason is not None and reason not in UNUSED_REASONS:
        raise ValueError("Unknown unused reason. Choose from " + ", ".join(UNUSED_REASONS))

    # Prefix the relative path so the same segment test handles root and nested folders.
    classified = f"""
        WITH unused AS (
            SELECT {_FIELDS}, CASE
                WHEN instr('/' || lower(path), '/editor/') > 0 THEN 'editor_script'
                WHEN instr('/' || lower(path), '/resources/') > 0 THEN 'resources_dynamic'
                WHEN lower(substr(path, -6)) = '.unity' THEN 'scene_root'
                ELSE 'no_incoming_ref'
            END AS reason
            FROM assets WHERE project = ? AND guid IS NOT NULL AND refs_in = 0
                AND (? IS NULL OR type = ?)
        )
    """
    params = (project, type, type)
    excluded = {}
    if reason is None and not include_all:
        counts = conn.execute(
            classified + "SELECT reason, COUNT(*) FROM unused WHERE reason != 'no_incoming_ref' GROUP BY reason",
            params,
        )
        excluded = dict.fromkeys(_EXCLUDED_REASONS, 0)
        excluded.update(counts)
        reason = "no_incoming_ref"

    sql = classified + "SELECT * FROM unused WHERE (? IS NULL OR reason = ?) ORDER BY path"
    page = _page(conn, sql, (*params, reason, reason), limit, offset)
    return {"project": project, **page, "excluded": excluded}


@_snapshot
def search_assets(conn, project, query, type=None, limit=100, offset=0):
    _scanned(conn, project)
    _check_type(type)
    pattern = query.replace("\\", "/").casefold()
    if "*" in pattern or "?" in pattern:
        match = "casefold(path) GLOB ?"
    else:
        match = "instr(casefold(path), ?) > 0"
    sql = f"""
        SELECT {_FIELDS}, refs_in, refs_out FROM assets
        WHERE project = ? AND (? IS NULL OR type = ?) AND {match}
        ORDER BY path
    """
    return {"project": project, **_page(conn, sql, (project, type, type, pattern), limit, offset)}


@_snapshot
def largest_assets(conn, project, n=10, offset=0):
    _scanned(conn, project)
    sql = f"SELECT {_FIELDS} FROM assets WHERE project = ? ORDER BY size_bytes DESC, path"
    return {"project": project, **_page(conn, sql, (project,), n, offset)}


@_snapshot
def find_duplicates(conn, project, limit=100, offset=0):
    _scanned(conn, project)
    sql = """
        SELECT md5, size_bytes, COUNT(*) AS count FROM assets WHERE project = ?
        GROUP BY md5, size_bytes HAVING COUNT(*) > 1
        ORDER BY (COUNT(*) - 1) * size_bytes DESC, md5, size_bytes
    """
    page = _page(conn, sql, (project,), limit, offset)
    remaining = 100
    for index, group in enumerate(page["items"]):
        share = (remaining + page["count"] - index - 1) // (page["count"] - index)
        paths = conn.execute(
            "SELECT path FROM assets WHERE project = ? AND md5 = ? AND size_bytes = ? ORDER BY path LIMIT ?",
            (project, group["md5"], group["size_bytes"], share),
        )
        group["paths"] = [row["path"] for row in paths]
        group["paths_truncated"] = len(group["paths"]) < group["count"]
        remaining -= len(group["paths"])
    return {"project": project, **page}


def _asset(conn, project, identifier):
    path = str(identifier).replace("\\", "/")
    if re.fullmatch("[0-9a-fA-F]{32}", path):
        row = conn.execute(f"SELECT {_FIELDS} FROM assets WHERE project = ? AND guid = ?", (project, path.lower())).fetchone()
        if row is not None:
            return dict(row)
    for candidate in dict.fromkeys((path, path.removeprefix("Assets/"))):
        row = conn.execute(f"SELECT {_FIELDS} FROM assets WHERE project = ? AND path = ?", (project, candidate)).fetchone()
        if row is not None:
            if row["guid"] is None:
                raise ValueError(f"Asset has no valid .meta GUID: {candidate}")
            return dict(row)
    raise NotFound(f"Asset not found in {project}: {identifier}")


@_snapshot
def who_references(conn, project, path_or_guid, limit=100, offset=0):
    _scanned(conn, project)
    target = _asset(conn, project, path_or_guid)
    sql = f"""
        SELECT {_FIELDS} FROM assets a JOIN refs r ON a.project = r.project AND a.guid = r.src_guid
        WHERE r.project = ? AND r.dst_guid = ? ORDER BY a.path
    """
    return {"project": project, "asset": target, **_page(conn, sql, (project, target["guid"]), limit, offset)}


@_snapshot
def deps(conn, project, path_or_guid, limit=100, offset=0):
    _scanned(conn, project)
    target = _asset(conn, project, path_or_guid)
    if Path(target["path"]).suffix.lower() not in {".unity", ".prefab"}:
        raise ValueError("deps expects a scene (.unity) or prefab (.prefab)")
    # UNION visits each GUID once, including in cyclic prefab graphs.
    sql = f"""
        WITH RECURSIVE reachable(id) AS (
            VALUES (?)
            UNION
            SELECT r.dst_guid FROM refs r JOIN reachable ON r.src_guid = reachable.id WHERE r.project = ?
        )
        SELECT {_FIELDS} FROM assets JOIN reachable ON guid = reachable.id
        WHERE project = ? AND guid != ? ORDER BY path
    """
    params = (target["guid"], project, project, target["guid"])
    return {"project": project, "asset": target, **_page(conn, sql, params, limit, offset)}


@_snapshot
def asset_summary(conn, project):
    scanned_at = _scanned(conn, project)
    rows = conn.execute(
        "SELECT type, COUNT(*) AS count, SUM(size_bytes) AS size_bytes FROM assets "
        "WHERE project = ? GROUP BY type ORDER BY type", (project,),
    )
    groups = [dict(row) for row in rows]
    references = conn.execute("SELECT COUNT(*) FROM refs WHERE project = ?", (project,)).fetchone()[0]
    return {
        "project": project, "scanned_at": scanned_at, "count": sum(g["count"] for g in groups),
        "size_bytes": sum(g["size_bytes"] for g in groups), "by_type": groups, "references": references,
    }


@_snapshot
def export_dataset(conn, project, out_path):
    _scanned(conn, project)
    destination = Path(out_path).expanduser().resolve()
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    if db_file and destination in {Path(db_file + suffix) for suffix in ("", "-shm", "-wal", "-journal")}:
        raise ValueError("Choose an export path separate from the SQLite index")
    for row in conn.execute("SELECT root_path FROM projects"):
        if destination.is_relative_to((Path(row["root_path"]) / "Assets").resolve()):
            raise ValueError("Choose an export path outside the indexed Assets directories")
    destination.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=destination.parent, delete=False) as output:
            temp_path = Path(output.name)
            for row in conn.execute("SELECT * FROM assets WHERE project = ? ORDER BY path", (project,)):
                output.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
                count += 1
        os.replace(temp_path, destination)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return {"project": project, "count": count, "out_path": str(destination)}
