"""Index Unity GUIDs using streamed byte matching on text-serialized assets."""

import hashlib
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

from . import store


_EXTENSIONS = {
    "prefab": ".prefab",
    "material": ".mat",
    "texture": ".png .jpg .jpeg .tga .tif .tiff .psd .psb .bmp .gif .exr .hdr .dds .ktx .ktx2",
    "audio": ".wav .mp3 .ogg .aif .aiff .flac .mod .it .s3m .xm",
    "animation": ".anim",
    "controller": ".controller .overridecontroller",
    "script": ".cs .js .boo",
    "model": ".fbx .obj .blend .dae .3ds .dxf .gltf .glb .max .ma .mb",
    "font": ".ttf .otf .ttc",
}
_TYPE_BY_EXT = {ext: kind for kind, names in _EXTENSIONS.items() for ext in names.split()}
ASSET_TYPES = frozenset(_EXTENSIONS) | {"other"}
_TEXT_EXTENSIONS = frozenset(
    ".prefab .mat .asset .unity .anim .controller .overridecontroller .playable "
    ".mask .mixer .spriteatlas .spriteatlasv2 .physicmaterial .physicsmaterial "
    ".physicsmaterial2d .rendertexture .terrainlayer .preset .guiskin .lighting "
    ".signal .flare .fontsettings .cubemap .giparams .shadervariants".split()
)
_SKIP = {"library", "temp", "obj", ".git", "logs", "build"}
_META_GUID = re.compile(rb"^(?:\xef\xbb\xbf)?guid:[ \t]*([0-9a-f]{32})[ \t]*$")
_REF_GUID = re.compile(rb"(?<=\W)guid: ([0-9a-f]{32})(?=[^a-zA-Z0-9_])")
_OVERLAP = len(b" guid: ") + 32
_CHUNK_SIZE = 1 << 20


def _guid(path: Path) -> str | None:
    try:
        with path.with_name(path.name + ".meta").open("rb") as meta:
            for line in meta:
                match = _META_GUID.fullmatch(line.rstrip(b"\r\n"))
                if match:
                    return match[1].decode("ascii")
    except FileNotFoundError:
        pass
    return None


def _read_asset(path: Path, parse_refs: bool) -> tuple[os.stat_result, str, set[str]]:
    digest = hashlib.md5(usedforsecurity=False)
    refs: set[str] = set()
    tail = b"\n"
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        block = stream.read(_CHUNK_SIZE)
        parse_refs = parse_refs and b"\x00" not in block[:8192]
        while block:
            digest.update(block)
            if parse_refs:
                data = tail + block
                refs.update(m[1].decode("ascii") for m in _REF_GUID.finditer(data))
                # A GUID and its delimiters can cross the block boundary.
                tail = data[-_OVERLAP:]
            block = stream.read(_CHUNK_SIZE)
        if parse_refs:
            refs.update(m[1].decode("ascii") for m in _REF_GUID.finditer(tail + b"\n"))
        after = os.fstat(stream.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError(f"Asset changed during scan; retry: {path}")
    return after, digest.hexdigest(), refs


def _linked(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _raise_walk_error(error: OSError) -> None:
    raise error


def _asset_paths(assets: Path, database: str):
    # Exclude our own index even when --db points inside Assets.
    excluded = {Path(database + suffix) for suffix in ("", "-wal", "-shm", "-journal")} if database else set()
    for folder, dirs, files in os.walk(assets, onerror=_raise_walk_error):
        base = Path(folder)
        dirs[:] = [d for d in dirs if d.casefold() not in _SKIP and not _linked(base / d)]
        for filename in files:
            if filename.casefold().endswith(".meta"):
                continue
            path = base / filename
            if path not in excluded and not _linked(path) and path.is_file():
                yield path


def scan_project(conn: sqlite3.Connection, name_or_path: str | Path) -> dict:
    """Replace one project's complete dependency graph in a single transaction."""
    target = str(name_or_path)
    if not target.strip():
        raise ValueError("A project name or path is required.")
    row = conn.execute("SELECT * FROM projects WHERE name = ?", (target,)).fetchone()
    if row is None:
        root = store.unity_root(target)
        row = conn.execute("SELECT * FROM projects WHERE root_path = ?", (str(root),)).fetchone()
        name = row["name"] if row else store.add_project(conn, root.name, root)["project"]
    else:
        name = row["name"]
        root = store.unity_root(row["root_path"])
    assets = root / "Assets"
    database = conn.execute("PRAGMA database_list").fetchone()["file"]
    count = missing = edges = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM refs WHERE project = ?", (name,))
        conn.execute("DELETE FROM assets WHERE project = ?", (name,))
        for path in _asset_paths(assets, database):
            guid = _guid(path)
            ext = path.suffix.lower()
            info, digest, refs = _read_asset(path, guid is not None and ext in _TEXT_EXTENSIONS)
            rel = path.relative_to(assets).as_posix()
            try:
                conn.execute(
                    "INSERT INTO assets(project, guid, path, type, size_bytes, mtime, md5, refs_in, refs_out) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (name, guid, rel, _TYPE_BY_EXT.get(ext, "other"), info.st_size, info.st_mtime, digest, len(refs)),
                )
            except sqlite3.IntegrityError:
                conflict = conn.execute("SELECT path FROM assets WHERE project = ? AND guid = ?", (name, guid)).fetchone()
                if conflict:
                    raise ValueError(f"Duplicate GUID {guid} in {conflict['path']} and {rel}") from None
                raise
            conn.executemany("INSERT INTO refs VALUES (?, ?, ?)", ((name, guid, dst) for dst in refs))
            count += 1
            missing += guid is None
            edges += len(refs)
        conn.execute(
            "UPDATE assets SET refs_in = (SELECT COUNT(*) FROM refs WHERE project = assets.project "
            "AND dst_guid = assets.guid) WHERE project = ?", (name,),
        )
        unresolved = conn.execute(
            "SELECT COUNT(*) FROM refs r WHERE r.project = ? AND NOT EXISTS "
            "(SELECT 1 FROM assets a WHERE a.project = r.project AND a.guid = r.dst_guid)", (name,),
        ).fetchone()[0]
        scanned_at = datetime.now(timezone.utc).isoformat()
        conn.execute("UPDATE projects SET scanned_at = ? WHERE name = ?", (scanned_at, name))
    return {"project": name, "count": count, "edge_count": edges, "missing_guid": missing,
            "unresolved_refs": unresolved, "scanned_at": scanned_at}
