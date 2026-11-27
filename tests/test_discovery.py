from contextlib import closing
import json

import pytest

from assetlens import cli, query, store


SCENE = "Scenes/Main.unity"
EDITOR = "Editor/Tool.cs"
RESOURCE = "Resources/Icon.png"
USED = "Art/CrewUsed.png"
ORPHAN = "TextureEditor/ResourcesBackup/Crew_Orphan.png"


def write_asset(root, path, guid, content):
    asset = root / "Assets" / path
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_bytes(content)
    asset.with_name(asset.name + ".meta").write_text(f"guid: {guid}\n", encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "Game"
    (root / "ProjectSettings").mkdir(parents=True)
    used_guid = "4" * 32
    write_asset(root, EDITOR, "1" * 32, b"class Tool {}")
    write_asset(root, RESOURCE, "2" * 32, b"icon")
    write_asset(root, SCENE, "3" * 32, f"m_Texture: {{guid: {used_guid}}}\n".encode())
    write_asset(root, USED, used_guid, b"referenced")
    write_asset(root, ORPHAN, "5" * 32, b"unreferenced")
    db = tmp_path / "index.db"
    with closing(store.connect(db)) as conn:
        query.add_project(conn, "game", str(root))
        query.scan_project(conn, "game")
    return root, db


@pytest.fixture
def run_cli(project, capsys):
    _, db = project

    def run(*args, code=0):
        status = cli.main(["--db", str(db), *args, "--json"])
        output = capsys.readouterr()
        assert status == code, (output.out, output.err)
        return json.loads(output.out)

    return run


def test_unused_default_and_explicit_filters(run_cli):
    default = run_cli("report", "unused", "--limit", "1")
    assert default["count"] == 1
    assert default["next_offset"] is None
    assert [(a["path"], a["reason"]) for a in default["items"]] == [(ORPHAN, "no_incoming_ref")]
    assert default["excluded"] == {"editor_script": 1, "resources_dynamic": 1, "scene_root": 1}
    past_end = run_cli("report", "unused", "--limit", "1", "--offset", "1")
    assert past_end["count"] == 0
    assert past_end["excluded"] == default["excluded"]

    everything = run_cli("report", "unused", "--include-all")
    assert everything["count"] == 4
    assert everything["excluded"] == {}
    assert {a["path"]: a["reason"] for a in everything["items"]} == {
        EDITOR: "editor_script", RESOURCE: "resources_dynamic", SCENE: "scene_root", ORPHAN: "no_incoming_ref",
    }
    resource = run_cli("report", "unused", "--reason", "resources_dynamic", "--type", "texture")
    assert [a["path"] for a in resource["items"]] == [RESOURCE]
    assert resource["excluded"] == {}
    assert run_cli("report", "unused", "--reason", "unknown", code=1)["error"]


def test_unused_classification_precedence(project, run_cli):
    root, db = project
    editor_scene = "Packages/Resources/Nested/Editor/Test.unity"
    dynamic_scene = "Sub/Resources/Scene.unity"
    write_asset(root, editor_scene, "6" * 32, b"%YAML 1.1")
    write_asset(root, dynamic_scene, "7" * 32, b"%YAML 1.1")
    with closing(store.connect(db)) as conn:
        query.scan_project(conn, "game")
    rows = run_cli("report", "unused", "--include-all")["items"]
    reasons = {a["path"]: a["reason"] for a in rows}
    assert reasons[editor_scene] == "editor_script"
    assert reasons[dynamic_scene] == "resources_dynamic"


def test_search_substrings_globs_and_pagination(run_cli):
    first = run_cli("search", "cReW", "--type", "texture", "--limit", "1")
    assert (first["count"], first["next_offset"]) == (1, 1)
    assert first["items"] == [{
        "path": USED, "type": "texture", "size_bytes": len(b"referenced"),
        "guid": "4" * 32, "refs_in": 1, "refs_out": 0,
    }]
    second = run_cli("search", "CREW", "--type", "texture", "--limit", "1", "--offset", "1")
    assert [a["path"] for a in second["items"]] == [ORPHAN]
    assert (second["count"], second["next_offset"]) == (1, None)
    glob = run_cli("search", "*/Cr?w*.PNG", "--type", "texture")
    assert [a["path"] for a in glob["items"]] == [USED, ORPHAN]
    assert [a["path"] for a in run_cli("search", "*.*", "--type", "script")["items"]] == [EDITOR]
    assert [a["path"] for a in run_cli("search", "_")["items"]] == [ORPHAN]
    missing = run_cli("search", "Crew", "--type", "audio")
    assert missing == {"project": "game", "count": 0, "items": [], "next_offset": None}
