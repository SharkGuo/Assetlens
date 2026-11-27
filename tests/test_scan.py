from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from assetlens import query, store


FIXTURE = Path(__file__).parent / "fixtures" / "MiniUnity"
SCENE = "Scenes/Entry.unity"
LAMP = "Prefabs/Lamp.prefab"
BEACON = "Prefabs/Beacon.prefab"
COOKIE = "Art/Cookie.png"
ORPHAN = "Art/Unused.png"
LAMP_GUID = "2" * 32
COOKIE_GUID = "4" * 32


@pytest.fixture
def indexed(tmp_path):
    root = tmp_path / "MiniUnity"
    shutil.copytree(FIXTURE, root)
    with closing(store.connect(tmp_path / "index.db")) as conn:
        query.add_project(conn, "demo", str(root))
        query.scan_project(conn, "demo")
        yield conn, root


def paths(result):
    return {item["path"] for item in result["items"]}


def test_scan_distinct_edges_and_asset_reports(indexed):
    conn, _ = indexed
    rows = conn.execute("SELECT path, refs_in, refs_out FROM assets WHERE project = ?", ("demo",))
    assert {path: (incoming, outgoing) for path, incoming, outgoing in rows} == {
        SCENE: (0, 2),
        LAMP: (1, 1),
        BEACON: (1, 1),
        COOKIE: (2, 0),
        ORPHAN: (0, 0),
    }
    assert paths(query.find_unused(conn, "demo", type="texture")) == {ORPHAN}
    duplicates = query.find_duplicates(conn, "demo")
    assert duplicates["count"] == 1
    group = duplicates["items"][0]
    assert group["count"] == 2
    assert set(group["paths"]) == {COOKIE, ORPHAN}
    assert group["size_bytes"] == (FIXTURE / "Assets" / COOKIE).stat().st_size
    for identifier in (COOKIE, COOKIE_GUID):
        assert paths(query.who_references(conn, "demo", identifier)) == {LAMP, BEACON}
    assert paths(query.deps(conn, "demo", SCENE)) == {LAMP, BEACON, COOKIE}


def test_rescan_updates_only_selected_project(indexed, tmp_path):
    conn, root = indexed
    other_root = tmp_path / "Copy"
    shutil.copytree(root, other_root)
    query.add_project(conn, "copy", str(other_root))
    query.scan_project(conn, "copy")

    # Move a texture with its .meta and remove one referencing prefab.
    texture = root / "Assets" / COOKIE
    texture.rename(texture.with_name("Moved.png"))
    meta = texture.with_name(texture.name + ".meta")
    meta.rename(meta.with_name("Moved.png.meta"))
    (root / "Assets" / BEACON).unlink()
    (root / "Assets" / (BEACON + ".meta")).unlink()
    query.scan_project(conn, "demo")

    assert paths(query.who_references(conn, "demo", "Art/Moved.png")) == {LAMP}
    assert paths(query.who_references(conn, "copy", COOKIE)) == {LAMP, BEACON}
    assert query.asset_summary(conn, "demo")["count"] == 4
    assert query.asset_summary(conn, "copy")["count"] == 5


def test_dependencies_handle_cycles_and_repeated_references(indexed):
    conn, root = indexed
    with (root / "Assets" / LAMP).open("a", encoding="utf-8") as prefab:
        prefab.write("\n  alternateCookie: {guid: " + COOKIE_GUID + "}\n")
        prefab.write("  relatedPrefab: {guid: " + "3" * 32 + "}\n")
    with (root / "Assets" / BEACON).open("a", encoding="utf-8") as prefab:
        prefab.write("\n  relatedPrefab: {guid: " + LAMP_GUID + "}\n")
    query.scan_project(conn, "demo")
    assert paths(query.deps(conn, "demo", LAMP)) == {BEACON, COOKIE}
    row = conn.execute("SELECT refs_in, refs_out FROM assets WHERE project=? AND guid=?", ("demo", LAMP_GUID)).fetchone()
    assert tuple(row) == (2, 2)


def test_exclusions_and_failed_rescan_preserve_index(indexed):
    conn, root = indexed
    for directory in ("Library", "Temp", "obj", ".git", "Logs", "Build"):
        ignored = root / "Assets" / directory
        ignored.mkdir()
        (ignored / "generated.asset").write_text("generated", encoding="utf-8")
    assert query.scan_project(conn, "demo")["count"] == 5

    previous = query.asset_summary(conn, "demo")
    # Unity cannot distinguish two assets with the same GUID.
    meta = root / "Assets" / (ORPHAN + ".meta")
    meta.write_text("guid: " + COOKIE_GUID + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        query.scan_project(conn, "demo")
    assert query.asset_summary(conn, "demo") == previous
    assert paths(query.who_references(conn, "demo", COOKIE_GUID)) == {LAMP, BEACON}


def cli(*args, code=0):
    result = subprocess.run(
        [sys.executable, "-m", "assetlens.cli", *map(str, args)],
        cwd=FIXTURE.parents[2],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def test_cli_json_contract_and_export(tmp_path):
    db = tmp_path / "assets.db"
    cli("--json", "projects", "add", "demo", FIXTURE, "--db", db)
    cli("scan", "demo", "--json", "--db", db)
    report = cli("report", "--db", db, "unused", "--type", "texture", "--json")
    assert report["project"] == "demo"
    assert report["count"] == 1
    assert paths(report) == {ORPHAN}
    assert cli("--db", db, "report", "largest", "-n", "1", "--json")["count"] == 1
    output = tmp_path / "assets.jsonl"
    assert cli("export", "dataset", "--out", output, "--db", db, "--json")["count"] == 5
    records = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert {record["path"] for record in records} == {SCENE, LAMP, BEACON, COOKIE, ORPHAN}
    assert cli("refs", "Missing.prefab", "--json", "--db", db, code=2)["error"]
    assert cli("report", "largest", "-n", "abc", "--db", db, "--json", code=1)["error"]
