import json
from pathlib import Path

import pytest

from ok_manager_adapter.discovery import (
    DiscoveryError,
    discover_projects,
    has_any_projects,
    manager_executable,
    read_state,
    resolve_manager,
)


def _make_manager(tmp_path: Path) -> Path:
    root = tmp_path / "OK-Manager"
    (root / "scripts").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "ScriptManager.App.exe").write_bytes(b"stub")
    (root / "scripts" / "aaa.json").write_text(
        json.dumps(
            {
                "id": "aaa",
                "name": "AAA 游戏",
                "executable": "aaa.exe",
                "arguments": "--gui",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "scripts" / "bad.json").write_text("{not json", encoding="utf-8")
    (root / "state.json").write_text(
        json.dumps(
            {
                "AddedProjectIds": ["aaa"],
                "Scripts": {
                    "aaa": {
                        "InstalledVersion": "v1.0",
                        "LocalDirectory": "D:/Games/aaa",
                        "QueueTask": "DailyRoutineTask",
                    }
                },
                "CustomProjects": [{"Id": "my-custom", "Name": "我的自定义脚本"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def test_resolve_manager_reads_real_layout(tmp_path):
    root = _make_manager(tmp_path)
    manager = resolve_manager(root)
    assert manager.root == root.resolve()
    assert manager.executable == (root / "ScriptManager.App.exe").resolve()
    assert manager.state_path == root / "state.json"
    assert manager.history_path == root / "logs" / "reports" / "history.json"


def test_resolve_manager_accepts_explicit_relative_exe(tmp_path):
    root = _make_manager(tmp_path)
    other = root / "sub" / "My Manager.exe"
    other.parent.mkdir()
    other.write_bytes(b"stub")
    assert manager_executable(root, "sub/My Manager.exe") == other.resolve()


def test_resolve_manager_auto_descends_into_single_ok_manager_child(tmp_path):
    root = _make_manager(tmp_path)
    manager = resolve_manager(tmp_path)
    assert manager.root == root.resolve()
    assert manager.history_path == root.resolve() / "logs" / "reports" / "history.json"


def test_resolve_manager_rejects_ambiguous_children(tmp_path):
    root = _make_manager(tmp_path)
    second = tmp_path / "OtherTool"
    second.mkdir()
    (second / "state.json").write_text("{}", encoding="utf-8")
    with pytest.raises(DiscoveryError, match="目录里没有 state.json"):
        resolve_manager(tmp_path)


@pytest.mark.parametrize(
    ("manager_dir", "exe", "message"),
    [
        ("", "ScriptManager.App.exe", "请先配置 OK 管家目录"),
        ("missing-dir", "", "目录不存在"),
        ("missing-exe", "ScriptManager.App.exe", "找不到 OK 管家主程序"),
    ],
)
def test_resolve_manager_errors(tmp_path, monkeypatch, manager_dir, exe, message):
    root = _make_manager(tmp_path)
    if manager_dir == "missing-dir":
        manager_dir = str(tmp_path / "missing-dir")
    elif manager_dir == "missing-exe":
        manager_dir = str(root)
        exe = "NoSuch.exe"
    with pytest.raises(DiscoveryError, match=message):
        resolve_manager(manager_dir, exe)


def test_resolve_manager_rejects_missing_state(tmp_path):
    root = _make_manager(tmp_path)
    (root / "state.json").unlink()
    with pytest.raises(DiscoveryError, match="没有 state.json"):
        resolve_manager(root)


def test_read_state_invalid_shape(tmp_path):
    root = _make_manager(tmp_path)
    (root / "state.json").write_text("[]", encoding="utf-8")
    with pytest.raises(DiscoveryError, match="结构无效"):
        read_state(root)


def test_discover_projects_merges_manifest_state_and_custom(tmp_path):
    root = _make_manager(tmp_path)
    projects = discover_projects(root)
    by_id = {project.project_id: project for project in projects}
    assert set(by_id) == {"aaa", "my-custom"}  # malformed manifest skipped
    aaa = by_id["aaa"]
    assert aaa.name == "AAA 游戏"
    assert aaa.installed is True
    assert aaa.queued is True
    assert aaa.local_directory == "D:/Games/aaa"
    assert aaa.launch == "aaa.exe --gui"
    custom = by_id["my-custom"]
    assert custom.name == "我的自定义脚本"
    assert custom.installed is True
    assert custom.queued is False


def test_discover_projects_treats_empty_queue_task_as_queued_default_workflow(tmp_path):
    root = _make_manager(tmp_path)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["Scripts"]["aaa"]["QueueTask"] = ""
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    aaa = {project.project_id: project for project in discover_projects(root)}["aaa"]
    assert aaa.queued is True


def test_has_any_projects(tmp_path):
    root = _make_manager(tmp_path)
    assert has_any_projects(root)
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "state.json").write_text("{}", encoding="utf-8")
    assert not has_any_projects(empty)
