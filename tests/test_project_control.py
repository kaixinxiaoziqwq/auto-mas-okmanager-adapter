import json
from pathlib import Path

import pytest

from ok_manager_adapter.project_control import (
    FORCED_CHILD_SESSION_BLOCKED_TASKS,
    ProjectControlError,
    child_session_guard_status,
    default_queue_task,
    enforce_child_session_blocks,
    ensure_child_session_blocked_tasks,
    list_project_modules,
    load_project_instances,
    load_project_tasks,
    reorder_projects,
    supports_instances,
    update_project,
)


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "OK-Manager"
    (root / "scripts").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "scripts" / "ok-nte.json").write_text(
        json.dumps(
            {
                "id": "ok-nte",
                "name": "OK-NTE",
                "queueArguments": "-t DailyRoutineTask -e --auto-start true",
                "supportsChildSession": True,
                "sources": [{"type": "GitHubRelease"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "scripts" / "zzz-od.json").write_text(
        json.dumps(
            {
                "id": "zzz-od",
                "name": "绝区零一条龙",
                "queueArguments": "--onedragon --close-game",
                "supportsChildSession": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "state.json").write_text(
        json.dumps(
            {
                "ThemePreference": "Default",
                "AddedProjectIds": ["ok-nte", "zzz-od"],
                "Scripts": {
                    "ok-nte": {
                        "InstalledVersion": "v1.6.5",
                        "PreferredSessionMode": "childSession",
                        "QueueTask": None,
                        "RunTask": "DailyRoutineTask",
                        "QueueTimeoutMinutes": 60,
                        "AutoUpdateBeforeQueue": False,
                    },
                    "zzz-od": {
                        "InstalledVersion": "v2.6.2",
                        "PreferredSessionMode": "childSession",
                        "QueueTask": None,
                        "RunTask": "",
                        "QueueTimeoutMinutes": 60,
                        "AutoUpdateBeforeQueue": False,
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def test_default_queue_task_derives_from_manifest_or_run_task(tmp_path):
    root = _make_root(tmp_path)
    modules = {item["id"]: item for item in list_project_modules(root)}
    assert modules["ok-nte"]["default_queue_task"] == "DailyRoutineTask"
    assert modules["zzz-od"]["default_queue_task"] == ""
    assert modules["ok-nte"]["queued"] is False


def test_toggle_queued_writes_state_atomically_and_preserves_other_keys(tmp_path):
    root = _make_root(tmp_path)
    updated = update_project(root, "ok-nte", {"queued": True})
    assert updated["queued"] is True
    assert updated["queue_task"] == "DailyRoutineTask"
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["ThemePreference"] == "Default"
    assert state["Scripts"]["ok-nte"]["QueueTask"] == "DailyRoutineTask"
    assert (root / "state.json.mas.bak").is_file()
    assert not (root / "state.json.mas.tmp").exists()
    # empty string is a valid queued value for default-workflow projects
    updated_z = update_project(root, "zzz-od", {"queued": True})
    assert updated_z["queued"] is True
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["zzz-od"]["QueueTask"] == ""
    updated_z = update_project(root, "zzz-od", {"queued": False})
    assert updated_z["queued"] is False
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["zzz-od"]["QueueTask"] is None


def test_update_session_timeout_and_auto_update(tmp_path):
    root = _make_root(tmp_path)
    updated = update_project(
        root,
        "ok-nte",
        {"session_mode": "mainDesktop", "queue_timeout_minutes": 0, "auto_update_before_queue": True},
    )
    assert updated["preferred_session_mode"] == "mainDesktop"
    assert updated["queue_timeout_minutes"] == 0
    assert updated["auto_update_before_queue"] is True
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["ok-nte"]["PreferredSessionMode"] == "mainDesktop"
    assert state["Scripts"]["ok-nte"]["QueueTimeoutMinutes"] == 0
    assert state["Scripts"]["ok-nte"]["AutoUpdateBeforeQueue"] is True


def test_update_rejects_invalid_changes_without_touching_state(tmp_path):
    root = _make_root(tmp_path)
    original = (root / "state.json").read_bytes()
    with pytest.raises(ProjectControlError, match="超时"):
        update_project(root, "ok-nte", {"queue_timeout_minutes": -1})
    with pytest.raises(ProjectControlError, match="运行位置"):
        update_project(root, "ok-nte", {"session_mode": "emulator"})
    with pytest.raises(ProjectControlError, match="不支持"):
        update_project(root, "ok-nte", {"executable": "evil.exe"})
    assert (root / "state.json").read_bytes() == original
    assert not (root / "state.json.mas.bak").exists()


def test_default_queue_task_ignores_flagless_arguments():
    assert default_queue_task({"queueArguments": "--onedragon --close-game"}, {"RunTask": ""}) == ""
    assert default_queue_task({"queueArguments": "-t DailyRoutineTask"}, {}) == "DailyRoutineTask"


def test_list_project_modules_survives_unexpected_task_parse_failure(tmp_path, monkeypatch):
    import ok_manager_adapter.project_control as project_control

    root = _make_root(tmp_path)

    def broken_parser(*args, **kwargs):
        raise RuntimeError("future project used an unexpected task syntax")

    monkeypatch.setattr(project_control, "load_project_tasks", broken_parser)
    modules = {module["id"]: module for module in project_control.list_project_modules(root)}
    assert set(modules) == {"ok-nte", "zzz-od"}
    assert modules["ok-nte"]["tasks"] == []
    assert modules["ok-nte"]["queued"] is False
    assert modules["zzz-od"]["tasks"] == []


def _install_task_project(root: Path, tmp_path: Path) -> Path:
    game = tmp_path / "game"
    working = game / "data" / "apps" / "ok-nte" / "working"
    source = working / "src"
    (source / "tasks" / "daily").mkdir(parents=True)
    (source / "tasks" / "onetime").mkdir(parents=True)
    (source / "config.py").write_text(
        """"onetime_tasks": [
        ["src.tasks.onetime.LauncherTask", "LauncherTask"],  # hidden
        ["src.tasks.daily.DailyRoutineTask", "DailyRoutineTask"],
        # ["src.tasks.onetime.CommentedTask", "CommentedTask"],
        ["src.tasks.onetime.FishingTask", "FishingTask"],
        ["src.tasks.onetime.AutoShopExchangeTask", "AutoShopExchangeTask"],
    ],
""",
        encoding="utf-8",
    )
    (source / "tasks" / "daily" / "DailyRoutineTask.py").write_text(
        'class DailyRoutineTask:\n    def __init__(self):\n        self.name = "日常任务"\n', encoding="utf-8"
    )
    (source / "tasks" / "onetime" / "FishingTask.py").write_text(
        'class FishingTask:\n    def __init__(self):\n        self.name = "自动钓鱼"\n', encoding="utf-8"
    )
    (source / "tasks" / "onetime" / "AutoShopExchangeTask.py").write_text(
        'class AutoShopExchangeTask:\n'
        '    NAME = "自动商店兑换"\n'
        '    def __init__(self):\n'
        '        self.name = self.NAME\n',
        encoding="utf-8",
    )
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["Scripts"]["ok-nte"]["LocalDirectory"] = str(game)
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return game


def test_load_project_tasks_parses_hidden_and_labels(tmp_path):
    root = _make_root(tmp_path)
    _install_task_project(root, tmp_path)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    manifest = json.loads((root / "scripts" / "ok-nte.json").read_text(encoding="utf-8"))
    tasks = load_project_tasks(root, "ok-nte", manifest, state["Scripts"]["ok-nte"])
    assert [(task["index"], task["class_name"], task["label"]) for task in tasks] == [
        (2, "DailyRoutineTask", "日常任务"),
        (3, "FishingTask", "自动钓鱼"),
        (4, "AutoShopExchangeTask", "自动商店兑换"),
    ]
    modules = {item["id"]: item for item in list_project_modules(root)}
    nte = modules["ok-nte"]
    assert nte["selected_task"] == "DailyRoutineTask"
    assert nte["task_label"] == "日常任务"
    assert [task["class_name"] for task in nte["tasks"]] == [
        "DailyRoutineTask",
        "FishingTask",
        "AutoShopExchangeTask",
    ]


def test_selecting_task_updates_run_and_queue_task(tmp_path):
    root = _make_root(tmp_path)
    _install_task_project(root, tmp_path)
    updated = update_project(root, "ok-nte", {"queued": True, "selected_task": "FishingTask"})
    assert updated["selected_task"] == "FishingTask"
    assert updated["queue_task"] == "FishingTask"
    assert updated["task_label"] == "自动钓鱼"
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["ok-nte"]["RunTask"] == "FishingTask"
    assert state["Scripts"]["ok-nte"]["QueueTask"] == "FishingTask"
    # 未入队时选集只改 RunTask，之后入队默认使用用户选的任务而不是清单默认值
    update_project(root, "ok-nte", {"queued": False, "selected_task": "DailyRoutineTask"})
    updated = update_project(root, "ok-nte", {"queued": True})
    assert updated["queue_task"] == "DailyRoutineTask"
    with pytest.raises(ProjectControlError, match="任务不属于该项目"):
        update_project(root, "ok-nte", {"selected_task": "NotATask"})


def _install_source_tasks(root: Path, tmp_path: Path, sources: dict[str, str]) -> Path:
    game = tmp_path / "ast-game"
    source_root = game / "data" / "apps" / "ok-nte" / "working" / "src"
    tasks_dir = source_root / "tasks" / "onetime"
    tasks_dir.mkdir(parents=True)
    entries = []
    for class_name, code in sources.items():
        (tasks_dir / f"{class_name}.py").write_text(code, encoding="utf-8")
        entries.append(f'        ["src.tasks.onetime.{class_name}", "{class_name}"],')
    (source_root / "config.py").write_text(
        '"onetime_tasks": [\n' + "\n".join(entries) + "\n    ],\n", encoding="utf-8"
    )
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["Scripts"]["ok-nte"]["LocalDirectory"] = str(game)
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return game


AST_TASK_NAME_CASES = [
    (
        "literal_self_name",
        "LiteralTask",
        """
class LiteralTask:
    def __init__(self):
        self.name = "字面量任务"
""",
        "字面量任务",
    ),
    (
        "self_attr_and_class_attr_backref",
        "AttrBackrefTask",
        """
class AttrBackrefTask:
    _prefix = "前缀" + "·"
    _suffix = "标题"

    def __init__(self):
        self._label = self._prefix + self._suffix
        self.name = self._label + "（实例属性回查）"
""",
        "前缀·标题（实例属性回查）",
    ),
    (
        "class_attr_chain",
        "ClassAttrBackrefTask",
        """
class ClassAttrBackrefTask:
    BASE = "模块"
    LABEL = BASE + "类属性"

    def __init__(self):
        self.name = self.LABEL
""",
        "模块类属性",
    ),
    (
        "module_constants_concat",
        "ModuleConstTask",
        """
PREFIX = "模块"
TASK_TITLE = PREFIX + "常量任务"

class ModuleConstTask:
    def __init__(self):
        self.name = TASK_TITLE
""",
        "模块常量任务",
    ),
    (
        "class_attr_from_module_constant",
        "BridgeTask",
        """
MODULE_TITLE = "模块→类属性"

class BridgeTask:
    LABEL = MODULE_TITLE

    def __init__(self):
        self.name = self.LABEL
""",
        "模块→类属性",
    ),
    (
        "self_tr_unwrap",
        "SelfTrTask",
        """
class SelfTrTask:
    SUFFIX = "任务"

    def __init__(self):
        self.name = self.tr("自动" + self.SUFFIX)
""",
        "自动任务",
    ),
    (
        "gettext_underscore_unwrap",
        "GettextTask",
        """
LABEL = "翻译"

class GettextTask:
    def __init__(self):
        self.name = _(LABEL + "任务")
""",
        "翻译任务",
    ),
    (
        "string_concat_and_augassign",
        "ConcatTask",
        """
class ConcatTask:
    def __init__(self):
        self.name = "异环" + "·"
        self.name += "自动化" + "任务"
""",
        "异环·自动化任务",
    ),
    (
        "fstring_static_parts",
        "FStringTask",
        """
class FStringTask:
    TITLE = "格式"

    def __init__(self):
        self.name = f"{self.TITLE}/{_('任务')}"
""",
        "格式/任务",
    ),
    (
        "super_init_name_with_local",
        "SuperInitTask",
        """
class SuperInitTask:
    TITLE = "基类"

    def __init__(self, *args, **kwargs):
        label = _(self.TITLE + "命名")
        super().__init__(*args, name=label, **kwargs)
""",
        "基类命名",
    ),
    (
        "priority_self_name_over_super_and_class",
        "PrioritySelfTask",
        """
class PrioritySelfTask:
    NAME = "类属性名"

    def __init__(self):
        super().__init__(name="基类名")
        self.name = self.tr("实例名")
""",
        "实例名",
    ),
    (
        "priority_super_name_over_class_attr",
        "PrioritySuperTask",
        """
class PrioritySuperTask:
    NAME = "类属性名"

    def __init__(self):
        super().__init__(name="基类优先")
""",
        "基类优先",
    ),
    (
        "class_attr_task_name_fallback",
        "ClassAttrOnlyTask",
        """
class ClassAttrOnlyTask:
    TASK_NAME = "只写类属性"
""",
        "只写类属性",
    ),
    (
        "class_attr_annotated_name_fallback",
        "ClassNameAttrOnlyTask",
        """
class ClassNameAttrOnlyTask:
    name: str = "类属性name"
""",
        "类属性name",
    ),
    (
        "dynamic_expression_falls_back_to_class_name",
        "DynamicUnresolvedTask",
        """
class DynamicUnresolvedTask:
    def __init__(self, value):
        self.name = value.upper()
""",
        "DynamicUnresolvedTask",
    ),
    (
        "syntax_error_falls_back_to_class_name",
        "BrokenSyntaxTask",
        """
class BrokenSyntaxTask:
    def __init__(self):
        self.name = "未闭合
""",
        "BrokenSyntaxTask",
    ),
    (
        "cyclic_constants_fall_back_to_class_name",
        "CycleConstTask",
        """
A = B
B = A

class CycleConstTask:
    NAME = A
""",
        "CycleConstTask",
    ),
]


@pytest.mark.parametrize(
    ("class_name", "source", "expected"),
    [(case[1], case[2], case[3]) for case in AST_TASK_NAME_CASES],
    ids=[case[0] for case in AST_TASK_NAME_CASES],
)
def test_ast_task_name_variants(tmp_path, class_name, source, expected):
    root = _make_root(tmp_path)
    _install_source_tasks(root, tmp_path, {class_name: source})
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    manifest = json.loads((root / "scripts" / "ok-nte.json").read_text(encoding="utf-8"))
    tasks = load_project_tasks(root, "ok-nte", manifest, state["Scripts"]["ok-nte"], locale="zh-CN")
    assert len(tasks) == 1
    assert tasks[0]["class_name"] == class_name
    assert tasks[0]["label"] == expected


def _add_project(
    root: Path, project_id: str, manifest: dict, local_directory: Path | None = None, **state_fields
) -> dict:
    (root / "scripts" / f"{project_id}.json").write_text(
        json.dumps({"id": project_id, "name": project_id, **manifest}, ensure_ascii=False),
        encoding="utf-8",
    )
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    entry = {
        "InstalledVersion": None,
        "PreferredSessionMode": None,
        "DesktopTargetEnabled": None,
        "SelectedEmulatorInstanceKeys": [],
        "QueueTask": None,
        "RunTask": None,
        "QueueTimeoutMinutes": None,
        "AutoUpdateBeforeQueue": False,
        "LocalDirectory": str(local_directory) if local_directory else None,
    }
    entry.update(state_fields)
    state["Scripts"][project_id] = entry
    state["AddedProjectIds"].append(project_id)
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return entry


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _emu(key: str, label: str) -> dict:
    return {
        "key": key,
        "type": "MuMu",
        "brand": label.split(" #")[0],
        "index": key.rsplit("::", 1)[-1],
        "name": label,
        "label": label,
        "short_label": label,
        "adb_address": "127.0.0.1:5555",
        "adb_inferred": True,
        "status": "offline",
    }


def test_supports_instances_requires_autostart_argument():
    assert supports_instances({"queueArguments": "--autostart --quit-after-run"}) is True
    assert supports_instances({"queueArguments": "--autostart -i foo"}) is True
    assert supports_instances({"queueArguments": "--onedragon --close-game"}) is False
    assert supports_instances({}) is False


def test_maaend_instances_include_default_and_mxu_saved_names(tmp_path):
    game = tmp_path / "MaaEnd"
    _write_json(
        game / "config" / "mxu-MaaEnd.json",
        {"settings": {"autoStartInstanceId": "x"}, "instances": [{"id": "x", "name": "AUTO-MAS"}, {"id": "y", "name": "小号"}]},
    )
    # OK-Manager 会忽略 unsaved 临时文件
    _write_json(game / "config" / "mxu-unsaved-1.json", {"instances": [{"name": "不该出现"}]})
    (game / "config" / "mxu-MaaEnd.json").write_text(
        '{"instances": [{"id": "x", "name": "AUTO-MAS"}, {"id": "y", "name": "小号"},],}', encoding="utf-8"
    )
    root = _make_root(tmp_path)
    manifest = {
        "queueArguments": "--autostart --quit-after-run",
        "supportsChildSession": True,
        "defaultSessionMode": "ChildSession",
    }
    _add_project(root, "maaend", manifest, local_directory=game)

    modules = {item["id"]: item for item in list_project_modules(root, locale="zh-CN", emulators=[])}
    maaend = modules["maaend"]
    assert maaend["task_option_kind"] == "instances"
    assert maaend["selected_task"] == ""
    assert maaend["task_label"] == "默认实例"
    assert [(task["class_name"], task["label"]) for task in maaend["tasks"]] == [
        ("", "默认实例"),
        ("instance:AUTO-MAS", "AUTO-MAS"),
        ("instance:小号", "小号"),
    ]
    assert [task["index"] for task in maaend["tasks"]] == [0, 1, 2]

    # 未入队时选集只写 RunTask，入队时沿用用户选过的实例
    updated = update_project(root, "maaend", {"selected_task": "instance:AUTO-MAS"})
    assert updated["selected_task"] == "instance:AUTO-MAS"
    assert updated["task_label"] == "AUTO-MAS"
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["maaend"]["RunTask"] == "instance:AUTO-MAS"
    assert state["Scripts"]["maaend"]["QueueTask"] is None
    updated = update_project(root, "maaend", {"queued": True})
    assert updated["queue_task"] == "instance:AUTO-MAS"
    assert updated["task_label"] == "AUTO-MAS"
    # 切回默认实例：空字符串是合法的已入队值
    updated = update_project(root, "maaend", {"selected_task": ""})
    assert updated["selected_task"] == ""
    assert updated["task_label"] == "默认实例"
    assert updated["queue_task"] == ""
    with pytest.raises(ProjectControlError, match="实例不属于该项目"):
        update_project(root, "maaend", {"selected_task": "instance:不存在"})


def test_m9a_instances_follow_mfa_order_and_fall_back_to_file_id(tmp_path):
    game = tmp_path / "M9A"
    config = game / "config"
    _write_json(config / "config.json", {"Instances.Order": ["b-id", "a-id"]})
    _write_json(config / "instances" / "a-id.json", {"InstanceName": "日常-复刻"})
    _write_json(config / "instances" / "b-id.json", {"InstanceName": " 日常-长草 "})
    _write_json(config / "instances" / "c-id.json", {"AdbDevice": {"AdbSerial": "127.0.0.1:16384"}})
    root = _make_root(tmp_path)
    manifest = {"queueArguments": "--autostart --quit-after-run", "appAdapter": "M9a"}
    _add_project(root, "m9a", manifest, local_directory=game)

    options = load_project_instances(root, manifest, {"LocalDirectory": str(game)}, "zh-CN")
    assert [item["label"] for item in options] == ["默认实例", "日常-长草", "日常-复刻", "c-id"]
    assert [item["class_name"] for item in options][1:] == [
        "instance:日常-长草",
        "instance:日常-复刻",
        "instance:c-id",
    ]


def test_m9a_saved_instance_wins_over_desktop_target(tmp_path):
    game = tmp_path / "M9A"
    _write_json(game / "config" / "instances" / "x.json", {"InstanceName": "日常-复刻"})
    root = _make_root(tmp_path)
    manifest = {
        "queueArguments": "--autostart --quit-after-run",
        "appAdapter": "M9a",
        "supportsDesktop": True,
        "supportsEmulator": True,
        "supportsChildSession": False,
        "desktopTargetEnabledByDefault": False,
    }
    key = "e:\\\\mumu\\\\mumumanager.exe::0"
    _add_project(
        root,
        "m9a",
        manifest,
        local_directory=game,
        DesktopTargetEnabled=True,
        SelectedEmulatorInstanceKeys=[key],
    )
    modules = {item["id"]: item for item in list_project_modules(root, emulators=[_emu(key, "MuMu模拟器 #0（MuMu安卓设备）")])}
    m9a = modules["m9a"]
    assert m9a["desktop_target_enabled"] is False
    assert m9a["desktop_target_exclusive"] is True
    assert m9a["run_target_missing"] is False


def test_hybrid_m9a_target_defaults_and_exclusive_switch(tmp_path):
    game = tmp_path / "M9A"
    (game / "config" / "instances").mkdir(parents=True)
    root = _make_root(tmp_path)
    manifest = {
        "queueArguments": "--autostart --quit-after-run",
        "appAdapter": "M9a",
        "supportsDesktop": True,
        "supportsEmulator": True,
        "supportsChildSession": False,
        "desktopTargetEnabledByDefault": False,
    }
    _add_project(root, "m9a", manifest, local_directory=game)
    key1 = "e:\\\\mumu\\\\a\\\\mumumanager.exe::0"
    key2 = "e:\\\\mumu\\\\b\\\\mumumanager.exe::0"
    emulators = [_emu(key1, "MuMu模拟器 #0（MuMu安卓设备）"), _emu(key2, "MuMu模拟器 #0（MuMu模拟器12）")]

    m9a = {item["id"]: item for item in list_project_modules(root, locale="zh-CN", emulators=emulators)}["m9a"]
    assert m9a["task_option_kind"] == "instances"
    assert m9a["supports_emulator"] is True
    assert m9a["supports_child_session"] is False
    assert m9a["desktop_target_enabled"] is False
    assert m9a["run_target_missing"] is True
    assert [(t["key"], t["selected"], t["available"]) for t in m9a["emulator_targets"]] == [
        (key1, False, True),
        (key2, False, True),
    ]

    updated = update_project(root, "m9a", {"desktop_target_enabled": True}, emulators=emulators)
    assert updated["desktop_target_enabled"] is True
    assert updated["run_target_missing"] is False
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["m9a"]["DesktopTargetEnabled"] is True
    assert state["Scripts"]["m9a"]["SelectedEmulatorInstanceKeys"] == []

    # 勾选模拟器会自动取消桌面端（M9A 二选一）
    updated = update_project(root, "m9a", {"emulator_instance_keys": [key2]}, emulators=emulators)
    assert updated["desktop_target_enabled"] is False
    assert updated["run_target_missing"] is False
    assert [(t["key"], t["selected"]) for t in updated["emulator_targets"]] == [(key1, False), (key2, True)]
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["m9a"]["DesktopTargetEnabled"] is False
    assert state["Scripts"]["m9a"]["SelectedEmulatorInstanceKeys"] == [key2]

    original = (root / "state.json").read_bytes()
    with pytest.raises(ProjectControlError, match="二选一"):
        update_project(
            root,
            "m9a",
            {"desktop_target_enabled": True, "emulator_instance_keys": [key1]},
            emulators=emulators,
        )
    with pytest.raises(ProjectControlError, match="不存在或未被 OK 管家识别"):
        update_project(root, "m9a", {"emulator_instance_keys": ["bad::key"]}, emulators=emulators)
    assert (root / "state.json").read_bytes() == original

    # 选回桌面端会清空已保存的模拟器选择
    updated = update_project(root, "m9a", {"desktop_target_enabled": True}, emulators=emulators)
    assert updated["desktop_target_enabled"] is True
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["m9a"]["SelectedEmulatorInstanceKeys"] == []


def test_hybrid_maa_can_combine_desktop_and_multiple_emulators(tmp_path):
    root = _make_root(tmp_path)
    manifest = {
        "appAdapter": "Maa",
        "supportsDesktop": True,
        "supportsEmulator": True,
        "supportsChildSession": True,
        "desktopTargetEnabledByDefault": False,
        "defaultSessionMode": "ChildSession",
    }
    _add_project(root, "maa", manifest)
    key1 = "e:\\\\mumu\\\\a\\\\mumumanager.exe::0"
    key2 = "e:\\\\mumu\\\\b\\\\mumumanager.exe::0"
    emulators = [_emu(key1, "MuMu模拟器 #0（MuMu安卓设备）"), _emu(key2, "MuMu模拟器 #0（MuMu模拟器12）")]

    maa = {item["id"]: item for item in list_project_modules(root, locale="zh-CN", emulators=emulators)}["maa"]
    assert maa["task_option_kind"] == "default"
    assert maa["task_label"] == ""
    assert maa["desktop_target_exclusive"] is False
    assert maa["desktop_target_enabled"] is False
    assert maa["run_target_missing"] is True

    updated = update_project(
        root,
        "maa",
        {"desktop_target_enabled": True, "emulator_instance_keys": [key2, key1, key2], "session_mode": "mainDesktop"},
        emulators=emulators,
    )
    assert updated["desktop_target_enabled"] is True
    assert updated["run_target_missing"] is False
    assert updated["preferred_session_mode"] == "mainDesktop"
    assert updated["emulator_instance_keys"] == [key2, key1]
    assert {t["key"] for t in updated["emulator_targets"] if t["selected"]} == {key1, key2}
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["Scripts"]["maa"]["DesktopTargetEnabled"] is True
    assert state["Scripts"]["maa"]["SelectedEmulatorInstanceKeys"] == [key2, key1]

    # 仅取消桌面端时保留已选模拟器
    updated = update_project(root, "maa", {"desktop_target_enabled": False}, emulators=emulators)
    assert updated["desktop_target_enabled"] is False
    assert updated["emulator_instance_keys"] == [key2, key1]
    assert updated["run_target_missing"] is False

    # 已选但本次扫描不到的实例在界面上仍可见；保留它不会被拒绝
    updated = update_project(root, "maa", {"emulator_instance_keys": [key1, key2]}, emulators=[emulators[0]])
    assert updated["emulator_instance_keys"] == [key1, key2]
    assert [t["available"] for t in updated["emulator_targets"]] == [True, False]

    # 清空模拟器且没有桌面端 -> 回到未选择目标状态
    updated = update_project(root, "maa", {"emulator_instance_keys": []}, emulators=emulators)
    assert updated["run_target_missing"] is True


def test_target_fields_rejected_for_non_emulator_project(tmp_path):
    root = _make_root(tmp_path)
    original = (root / "state.json").read_bytes()
    with pytest.raises(ProjectControlError, match="不支持选择模拟器运行目标"):
        update_project(root, "ok-nte", {"desktop_target_enabled": True})
    with pytest.raises(ProjectControlError, match="不支持选择模拟器运行目标"):
        update_project(root, "zzz-od", {"emulator_instance_keys": []})
    assert (root / "state.json").read_bytes() == original
    assert not (root / "state.json.mas.bak").exists()


def test_forced_child_session_block_is_added_on_every_state_write(tmp_path):
    root = _make_root(tmp_path)
    assert FORCED_CHILD_SESSION_BLOCKED_TASKS == ("\\AUTO-MAS_AutoStart",)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert "ChildSessionBlockedTasks" not in state
    assert child_session_guard_status(state)["enforced"] is False

    update_project(root, "ok-nte", {"queue_timeout_minutes": 30})
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["ChildSessionBlockedTasks"] == ["\\AUTO-MAS_AutoStart"]
    guard = child_session_guard_status(state)
    assert guard["enforced"] is True
    assert guard["forced_blocked_tasks"] == ["\\AUTO-MAS_AutoStart"]
    assert guard["blocked_tasks"] == ["\\AUTO-MAS_AutoStart"]

    # 用户自己在 OK 管家勾选的其它计划任务保留；已有同路径（大小写不敏感）不重复追加。
    state["ChildSessionBlockedTasks"] = ["\\KeepMe", "\\auto-mas_autostart", "\\Another"]
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    reorder_projects(root, ["zzz-od", "ok-nte"])
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["ChildSessionBlockedTasks"] == ["\\KeepMe", "\\auto-mas_autostart", "\\Another"]
    assert child_session_guard_status(state)["enforced"] is True


def test_ensure_child_session_blocked_tasks_is_idempotent_and_repairs_bad_shape():
    state = {"ChildSessionBlockedTasks": ["\\CustomTask"]}
    assert ensure_child_session_blocked_tasks(state) is True
    assert state["ChildSessionBlockedTasks"] == ["\\CustomTask", "\\AUTO-MAS_AutoStart"]
    assert ensure_child_session_blocked_tasks(state) is False
    assert state["ChildSessionBlockedTasks"] == ["\\CustomTask", "\\AUTO-MAS_AutoStart"]

    broken = {"ChildSessionBlockedTasks": "not-a-list"}
    assert ensure_child_session_blocked_tasks(broken) is True
    assert broken["ChildSessionBlockedTasks"] == ["\\AUTO-MAS_AutoStart"]


def test_enforce_child_session_blocks_repairs_state_file_once(tmp_path):
    root = _make_root(tmp_path)
    assert enforce_child_session_blocks(root) is True
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["ChildSessionBlockedTasks"] == ["\\AUTO-MAS_AutoStart"]
    assert (root / "state.json.mas.bak").is_file()
    assert not (root / "state.json.mas.tmp").exists()
    after_first = (root / "state.json").read_bytes()
    backup_first = (root / "state.json.mas.bak").read_bytes()

    assert enforce_child_session_blocks(root) is False
    assert (root / "state.json").read_bytes() == after_first
    assert (root / "state.json.mas.bak").read_bytes() == backup_first

    # 被手动取消勾选后，下次冷启动前会补回且不丢其它设置
    state["ChildSessionBlockedTasks"] = []
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    assert enforce_child_session_blocks(root) is True
    repaired = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert repaired["ChildSessionBlockedTasks"] == ["\\AUTO-MAS_AutoStart"]
    assert repaired["Scripts"]["ok-nte"]["RunTask"] == "DailyRoutineTask"


def test_reorder_projects_updates_added_order_and_preserves_hidden(tmp_path):
    root = _make_root(tmp_path)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["AddedProjectIds"] = ["ok-nte", "hidden-ghost", "zzz-od"]
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    saved = reorder_projects(root, ["zzz-od", "ok-nte"])
    assert saved == ["zzz-od", "ok-nte", "hidden-ghost"]
    with pytest.raises(ProjectControlError, match="未知项目"):
        reorder_projects(root, ["ok-nte", "missing"])
    with pytest.raises(ProjectControlError, match="重复"):
        reorder_projects(root, ["ok-nte", "ok-nte"])
