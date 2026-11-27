"""SQLite schema and project registration for AssetLens."""

import os
import sqlite3
from pathlib import Path


class NotFound(ValueError):
    """The requested project, path or asset could not be found."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    name TEXT PRIMARY KEY NOT NULL,
    root_path TEXT NOT NULL UNIQUE,
    scanned_at TEXT
);
CREATE TABLE IF NOT EXISTS assets (
    project TEXT NOT NULL REFERENCES projects(name) ON DELETE CASCADE,
    guid TEXT,
    path TEXT NOT NULL,
    type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime REAL NOT NULL,
    md5 TEXT NOT NULL,
    refs_in INTEGER NOT NULL,
    refs_out INTEGER NOT NULL,
    PRIMARY KEY (project, path),
    UNIQUE (project, guid)
);
CREATE TABLE IF NOT EXISTS refs (
    project TEXT NOT NULL REFERENCES projects(name) ON DELETE CASCADE,
    src_guid TEXT NOT NULL,
    dst_guid TEXT NOT NULL,
    PRIMARY KEY (project, src_guid, dst_guid)
);
CREATE INDEX IF NOT EXISTS refs_by_destination ON refs(project, dst_guid);
CREATE INDEX IF NOT EXISTS assets_by_hash ON assets(project, md5);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open the index, creating its parent directory and schema as needed."""
    if db_path is None:
        local = os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share"
        db_path = os.getenv("ASSETLENS_DB") or Path(local) / "AssetLens" / "assetlens.db"
    if str(db_path) != ":memory:":
        db_path = Path(db_path).expanduser().resolve()
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=60)
    try:
        conn.row_factory = sqlite3.Row
        conn.create_function("casefold", 1, str.casefold, deterministic=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    except Exception:
        conn.close()
        raise
    return conn


def unity_root(path: str | Path) -> Path:
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise NotFound(f"Path does not exist: {root}")
    if not all((root / directory).is_dir() for directory in ("Assets", "ProjectSettings")):
        raise ValueError(f"Unity project requires Assets/ and ProjectSettings/: {root}")
    return root


def add_project(conn: sqlite3.Connection, name: str, path: str | Path) -> dict:
    """Register a name and root. Repeating an identical registration is safe."""
    if not name or name != name.strip() or name.casefold() == "all":
        raise ValueError("Choose a nonempty project name without surrounding spaces; 'all' is reserved.")
    root = str(unity_root(path))
    with conn:
        conn.execute("INSERT OR IGNORE INTO projects(name, root_path) VALUES (?, ?)", (name, root))
        row = conn.execute("SELECT * FROM projects WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"This root is already registered under another name: {root}")
        if Path(row["root_path"]) != Path(root):
            raise ValueError(f"Project name already registered with a different root: {name}")
    return {"project": row["name"], "root_path": row["root_path"], "scanned_at": row["scanned_at"]}
