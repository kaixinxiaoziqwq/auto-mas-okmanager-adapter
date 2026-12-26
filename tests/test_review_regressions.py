"""审查报告所列回归：扫描窗口竞态、历史半写入、状态/日志映射、结果写回与清理失败传播。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from auto_mas_core.host.utils_common_process_runner import ProcessCleanupUnconfirmed
from ok_manager_adapter import plugin as plugin_module
from ok_manager_adapter import workers
from ok_manager_adapter.discovery import (
    DiscoveryError,
    any_manager_busy,
    manager_executable,
    manager_lock,
    resolve_manager,
)
from ok_manager_adapter.log_tailer import NativeLogTailer
from ok_manager_adapter.monitor import (
    HistoryFormatError,
    _normalize_outcome,
    find_new_queue_entry,
    format_entry,
    parse_history,
    read_history,
)
from ok_manager_adapter.runner import OkManagerRunError, run_queue


def _entry(entry_id: str = "new", **extra: object) -> dict[str, object]:
    return {
        "Id": entry_id,
        "IsQueueRun": True,
        "StartedAt": "2026-12-25T02:00:01Z",
        "Outcome": "Succeeded",
        "Summary": "测试队列",
        "Items": [{"ScriptName": "游戏甲", "ExitCode": 0}],
        **extra,
    }


# ---------- 历史读取、时间戳与状态映射 ----------


def test_truncated_utf8_is_retryable_history_format_error(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    path.write_bytes(b'[{"Id":"x","Summary":"\xe4\xb8')  # “中”只写了一半
    with pytest.raises(HistoryFormatError, match="UTF-8"):
        read_history(path)


@pytest.mark.asyncio
async def test_truncated_utf8_history_eventually_recovers(tmp_path: Path) -> None:
    root = tmp_path / "OK-Manager"
    (root / "logs" / "reports").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "ScriptManager.App.exe").write_bytes(b"stub")
    (root / "state.json").write_text('{"Scripts":{"aaa":{}}}', encoding="utf-8")
    manager = resolve_manager(root)
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)

    async def runner(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    async def writer() -> None:
        await asyncio.sleep(0.03)
        manager.history_path.write_bytes(b'[{"Id":"new","StartedAt":"2026-12-25T02:00:01Z","Summary":"\xe4\xb8')
        await asyncio.sleep(0.08)
        manager.history_path.write_text(json.dumps([_entry()], ensure_ascii=False), encoding="utf-8")

    task = asyncio.create_task(writer())
    try:
        result = await run_queue(
            manager,
            timeout_seconds=2,
            poll_interval_seconds=0.02,
            exit_grace_seconds=1.0,
            launch_time=launch,
            process_runner=runner,
        )
    finally:
        await task
    assert result.outcome == "succeeded"


@pytest.mark.parametrize("started", [None, "", "not-a-timestamp", 0])
def test_invalid_or_missing_time_cannot_prove_success(started: object) -> None:
    before = parse_history([])
    after = parse_history([_entry(StartedAt=started)])
    found = find_new_queue_entry(
        before,
        after,
        datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc),
    )
    assert found is None


def test_skipped_is_not_unknown_or_failed() -> None:
    assert _normalize_outcome("Skipped") == "skipped"
    assert _normalize_outcome("skip") == "skipped"
    assert _normalize_outcome(4) == "skipped"
    snapshot = parse_history(
        [
            _entry(Outcome="Skipped", Items=[{"ScriptName": "跳过项目", "Status": "Skipped"}]),
        ]
    )
    entry = snapshot.entries[0]
    assert entry.outcome == "skipped"
    assert entry.items[0].status == "skipped"
    text = format_entry(entry)
    assert "跳过" in text
    assert "跳过项目" not in text  # skipped 子项不能进入失败明细


# ---------- 原生日志尾行与跨轮询半行 ----------


def _append(path: Path, text: str) -> None:
    with path.open("ab") as stream:
        stream.write(text.encode("utf-8"))


def test_final_log_without_newline_arrives_after_last_poll(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    file = logs / "system.log"
    file.write_bytes(b"")
    tailer = NativeLogTailer(logs)
    _append(file, "[12:00] polled\n")
    assert tailer.read_new() == ["[OK管家/system] [12:00] polled"]
    _append(file, "[12:00] final tail without newline")
    assert tailer.flush() == ["[OK管家/system] [12:00] final tail without newline"]
    assert tailer.flush() == []


def test_log_spans_last_poll_is_not_split(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    file = logs / "system.log"
    file.write_bytes(b"")
    tailer = NativeLogTailer(logs)
    _append(file, "[12:00] half ")
    assert tailer.read_new() == []
    # 最后半段也没有换行，但必须与上一轮缓冲拼成同一行，而不是拆成两条。
    _append(file, "line")
    assert tailer.flush() == ["[OK管家/system] [12:00] half line"]


# ---------- runner 清理失败透传、二次取消与宽限参数 ----------


def _manager(tmp_path: Path):
    root = tmp_path / "OK-Manager"
    (root / "logs" / "reports").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "ScriptManager.App.exe").write_bytes(b"stub")
    (root / "state.json").write_text('{"Scripts":{"aaa":{}}}', encoding="utf-8")
    return resolve_manager(root)


@pytest.mark.asyncio
async def test_process_cleanup_unconfirmed_is_propagated(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    async def fragile_runner(*args: object, **kwargs: object) -> SimpleNamespace:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            raise ProcessCleanupUnconfirmed("无法确认 OK 管架子进程树已停止")
        raise AssertionError("unreachable")

    with pytest.raises(ProcessCleanupUnconfirmed, match="无法确认"):
        await run_queue(
            manager,
            timeout_seconds=0.06,
            poll_interval_seconds=0.01,
            exit_grace_seconds=0.02,
            launch_time=datetime.now(timezone.utc),
            process_runner=fragile_runner,
        )


@pytest.mark.asyncio
async def test_second_cancel_waits_for_process_tree_cleanup(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    cleanup_finished = asyncio.Event()
    started = asyncio.Event()

    async def slow_cleanup_runner(*args: object, **kwargs: object) -> SimpleNamespace:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.12)
            cleanup_finished.set()
            raise
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    task = asyncio.create_task(
        run_queue(
            manager,
            timeout_seconds=30,
            poll_interval_seconds=0.02,
            exit_grace_seconds=0.02,
            launch_time=datetime.now(timezone.utc),
            process_runner=slow_cleanup_runner,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleanup_finished.is_set()


@pytest.mark.asyncio
async def test_process_exit_grace_seconds_is_effective(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    cancelled = asyncio.Event()

    async def runner(*args: object, **kwargs: object) -> SimpleNamespace:
        manager.history_path.write_text(json.dumps([_entry()]), encoding="utf-8")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    started = time.monotonic()
    result = await run_queue(
        manager,
        timeout_seconds=2,
        poll_interval_seconds=0.02,
        exit_grace_seconds=10.0,
        process_exit_grace_seconds=0.01,
        launch_time=datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc),
        process_runner=runner,
    )
    elapsed = time.monotonic() - started
    assert result.outcome == "succeeded"
    assert cancelled.is_set()
    assert elapsed < 0.8  # 旧实现硬编码等待 2 秒


@pytest.mark.asyncio
async def test_confirmed_history_survives_ordinary_process_side_exit_error(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    async def runner(*args: object, **kwargs: object) -> SimpleNamespace:
        manager.history_path.write_text(json.dumps([_entry()]), encoding="utf-8")
        raise TimeoutError("进程侧在写入 history 后自行超时退出")

    result = await run_queue(
        manager,
        timeout_seconds=2,
        poll_interval_seconds=0.02,
        exit_grace_seconds=0.05,
        process_exit_grace_seconds=0.01,
        launch_time=datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc),
        process_runner=runner,
    )
    assert result.outcome == "succeeded"
    assert result.entry.entry_id == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped-in-timeout"])
async def test_confirmed_history_still_propagates_process_cleanup_unconfirmed(
    tmp_path: Path, wrapped: bool
) -> None:
    manager = _manager(tmp_path)

    async def runner(*args: object, **kwargs: object) -> SimpleNamespace:
        manager.history_path.write_text(json.dumps([_entry()]), encoding="utf-8")
        error = ProcessCleanupUnconfirmed("进程树仍未确认停止")
        if wrapped:
            raise TimeoutError("清理超时") from error
        raise error

    with pytest.raises(ProcessCleanupUnconfirmed, match="进程树仍未确认停止"):
        await run_queue(
            manager,
            timeout_seconds=2,
            poll_interval_seconds=0.02,
            exit_grace_seconds=0.05,
            process_exit_grace_seconds=0.01,
            launch_time=datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc),
            process_runner=runner,
        )


@pytest.mark.asyncio
async def test_final_grace_unknown_outcome_has_explicit_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    calls = {"n": 0}
    from ok_manager_adapter import runner as runner_module

    real_read = runner_module.read_history

    def flaky_read(path: Path):
        calls["n"] += 1
        # 1=启动前基线（空库）；2~4=进程退出宽限内的“仍在写入”；5=宽限到期后的最后一次读取。
        if calls["n"] == 1:
            return real_read(path)
        if calls["n"] <= 4:
            raise HistoryFormatError("仍在写入")
        return parse_history([_entry(Outcome="FutureState")])

    async def quick(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner_module, "read_history", flaky_read)
    with pytest.raises(OkManagerRunError, match="无法识别 OK 管家队列结果") as caught:
        await run_queue(
            manager,
            timeout_seconds=0.5,
            poll_interval_seconds=0.03,
            exit_grace_seconds=0.05,
            process_exit_grace_seconds=0.01,
            launch_time=datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc),
            process_runner=quick,
        )
    assert calls["n"] >= 5
    assert "FutureState" in str(caught.value) or "unknown" in str(caught.value)


# ---------- executable 路径边界与目录锁 ----------


@pytest.mark.parametrize(
    "name",
    [
        "../escape.exe",
        "sub/../../escape.exe",
        "C:/Windows/System32/cmd.exe",
        "\\\\server\\share\\evil.exe",
    ],
)
def test_manager_executable_rejects_paths_outside_root(tmp_path: Path, name: str) -> None:
    root = tmp_path / "OK-Manager"
    root.mkdir()
    (root / "state.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "escape.exe"
    outside.write_bytes(b"stub")
    with pytest.raises(DiscoveryError):
        manager_executable(root, name)


@pytest.mark.asyncio
async def test_manager_lock_is_shared_by_resolved_root_and_reports_busy(tmp_path: Path) -> None:
    root = tmp_path / "OK-Manager"
    root.mkdir()
    lock = manager_lock(root)
    assert lock is manager_lock(root / "." / ".." / "OK-Manager")
    assert not lock.locked()
    async with lock:
        assert any_manager_busy()
        assert lock.locked()
    assert not lock.locked()


# ---------- plugin /control 安全边界 ----------


class _Request:
    def __init__(self, body: dict[str, object], headers: dict[str, str] | None = None) -> None:
        self.headers = {"x-plugin-ui-provider": "ok_manager", "x-plugin-ui-activation": "act"}
        if headers:
            self.headers.update(headers)
        self._body = body
        self.query_params: dict[str, str] = {}

    async def json(self) -> dict[str, object]:
        return self._body


class _DummyScript:
    def __init__(self, root: Path, *, locked: bool = False) -> None:
        self.is_locked = locked
        self.Run = SimpleNamespace(
            ok_manager_dir=str(root),
            exe_name="ScriptManager.App.exe",
            run_timeout_minutes=240,
            poll_interval_seconds=2.0,
        )


class _ForeignScript:
    is_locked = False


def _script(root: Path, *, locked: bool = False) -> _DummyScript:
    return _DummyScript(root, locked=locked)


def _make_control_root(tmp_path: Path, *, emulator: bool) -> Path:
    root = tmp_path / ("emu" if emulator else "plain")
    (root / "scripts").mkdir(parents=True)
    (root / "ScriptManager.App.exe").write_bytes(b"stub")
    (root / "scripts" / "demo.json").write_text(
        json.dumps({"id": "demo", "name": "演示项目", "supportsEmulator": emulator, "queueArguments": "-t Daily"}),
        encoding="utf-8",
    )
    state = {
        "AddedProjectIds": ["demo"],
        "Scripts": {"demo": {"QueueTask": None, "RunTask": "Daily"}},
    }
    (root / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return root


def _patch_control_env(monkeypatch: pytest.MonkeyPatch, root: Path, script: object) -> None:
    monkeypatch.setattr(plugin_module, "Config", SimpleNamespace(ScriptConfig={"sid": script}))
    monkeypatch.setattr(plugin_module, "_activation_valid", lambda request: True)
    monkeypatch.setattr(plugin_module, "OkManagerScriptEntry", _DummyScript)


@pytest.mark.asyncio
async def test_manager_start_during_scan_blocks_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_control_root(tmp_path, emulator=True)
    script = _script(root)
    _patch_control_env(monkeypatch, root, script)
    before = (root / "state.json").read_text(encoding="utf-8")
    scan_started = False

    async def never_running_before_scan(executable: Path) -> bool:
        return scan_started

    def slow_scan() -> list[dict[str, object]]:
        nonlocal scan_started
        scan_started = True
        return []

    monkeypatch.setattr(plugin_module, "is_ok_manager_running", never_running_before_scan)
    monkeypatch.setattr(plugin_module, "scan_emulator_instances", slow_scan)
    request = _Request(
        {
            "action": "set_project",
            "scriptId": "sid",
            "locale": "zh-CN",
            "expectedRoot": str(root),
            "projectId": "demo",
            "changes": {"queued": True},
        },
        {"x-plugin-ui-script": "sid"},
    )
    result = await plugin_module.OkManagerPlugin().manager_control(request)
    assert result["ok"] is False
    assert result.get("code") == 409
    assert scan_started is True
    assert (root / "state.json").read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_non_emulator_project_does_not_scan_or_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_control_root(tmp_path, emulator=False)
    script = _script(root)
    _patch_control_env(monkeypatch, root, script)

    async def not_running(executable: Path) -> bool:
        return False

    def forbidden_scan() -> list[dict[str, object]]:
        raise AssertionError("不支持模拟器的项目不应触发扫描")

    monkeypatch.setattr(plugin_module, "is_ok_manager_running", not_running)
    monkeypatch.setattr(plugin_module, "scan_emulator_instances", forbidden_scan)
    request = _Request(
        {
            "action": "set_project",
            "scriptId": "sid",
            "expectedRoot": str(root),
            "projectId": "demo",
            "changes": {"queued": True},
        },
        {"x-plugin-ui-script": "sid"},
    )
    result = await plugin_module.OkManagerPlugin().manager_control(request)
    assert result["ok"] is True
    saved = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert saved["Scripts"]["demo"]["QueueTask"] == "Daily"


@pytest.mark.asyncio
async def test_control_rejects_header_mismatch_lock_and_stale_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_control_root(tmp_path, emulator=False)
    other = tmp_path / "other-root"
    other.mkdir()
    script = _script(root)
    _patch_control_env(monkeypatch, root, script)
    base = {
        "action": "set_project",
        "scriptId": "sid",
        "expectedRoot": str(root),
        "projectId": "demo",
        "changes": {"queued": True},
    }
    route = plugin_module.OkManagerPlugin()
    # 缺/错 x-plugin-ui-script
    result = await route.manager_control(_Request(base))
    assert result["ok"] is False and result.get("code") == 403
    result = await route.manager_control(_Request(base, {"x-plugin-ui-script": "other-sid"}))
    assert result["ok"] is False and result.get("code") == 403
    # expectedRoot 是旧草稿目录，不能拿它写已落盘目录
    result = await route.manager_control(
        _Request({**base, "expectedRoot": str(other)}, {"x-plugin-ui-script": "sid"})
    )
    assert result["ok"] is False and result.get("code") == 409
    result = await route.manager_control(_Request({k: v for k, v in base.items() if k != "expectedRoot"}, {"x-plugin-ui-script": "sid"}))
    assert result["ok"] is False and result.get("code") == 409
    # 宿主配置锁定（自动代理启动/收尾窗口）不得写或双开
    script.is_locked = True
    result = await route.manager_control(_Request(base, {"x-plugin-ui-script": "sid"}))
    assert result["ok"] is False and result.get("code") == 409
    # 非 OkManagerScriptEntry 类型直接拒绝
    script.is_locked = False
    monkeypatch.setattr(plugin_module, "Config", SimpleNamespace(ScriptConfig={"sid": _ForeignScript()}))
    result = await route.manager_control(_Request(base, {"x-plugin-ui-script": "sid"}))
    assert result["ok"] is False and result.get("code") == 403
    # 快捷启动/停止分支已下线
    monkeypatch.setattr(plugin_module, "Config", SimpleNamespace(ScriptConfig={"sid": script}))
    result = await route.manager_control(_Request({"action": "start_queue", "scriptId": "sid"}, {"x-plugin-ui-script": "sid"}))
    assert result["ok"] is False and "不支持" in str(result["message"])


@pytest.mark.asyncio
async def test_status_requires_activation_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_control_root(tmp_path, emulator=False)
    monkeypatch.setattr(plugin_module, "_activation_valid", lambda request: False)
    result = await plugin_module.OkManagerPlugin().manager_status(_Request({}))
    assert result["ok"] is False and result.get("code") == 403
    assert "未授权" in str(result["message"])


def test_user_config_exposes_only_unified_custom_webhooks_with_legacy_marker() -> None:
    from ok_manager_adapter.config import OkManagerUserEntry

    fields = OkManagerUserEntry.model_fields
    assert "custom_webhooks" in fields
    assert "Notify_CustomWebhooks" not in fields
    assert any(
        getattr(marker, "name", "") == "Notify_CustomWebhooks"
        for marker in fields["custom_webhooks"].metadata
    )


OLD_HOOK_ID = "11111111-1111-4111-8111-111111111111"
NEW_HOOK_ID = "22222222-2222-4222-8222-222222222222"


def _webhook_collection(uid: str, name: str) -> dict[str, object]:
    # ConfigCollection 的真实持久化形状：order 是 {uid,type} 索引，data 以 UUID 为键。
    return {
        "order": [{"uid": uid, "type": "Webhook"}],
        "data": {uid: {"Info": {"Name": name}}},
    }


def test_v012_dual_webhook_payload_migrates_old_items_into_empty_base_collection() -> None:
    from ok_manager_adapter.config import OkManagerUserEntry

    # 0.1.2 落盘形状：基类默认空 custom_webhooks 与真实旧集合 Notify_CustomWebhooks 同时存在。
    payload = {
        "custom_webhooks": {"order": [], "data": {}},
        "Notify_CustomWebhooks": _webhook_collection(OLD_HOOK_ID, "通知-old-hook"),
    }
    entry = OkManagerUserEntry.model_validate(payload)
    assert [str(key) for key in entry.custom_webhooks.keys()] == [OLD_HOOK_ID]
    assert entry.custom_webhooks[UUID(OLD_HOOK_ID)].Info.Name == "通知-old-hook"
    assert "Notify_CustomWebhooks" not in entry.model_dump()


def test_nonempty_new_webhooks_still_win_over_legacy_collection() -> None:
    from ok_manager_adapter.config import OkManagerUserEntry

    payload = {
        "custom_webhooks": _webhook_collection(NEW_HOOK_ID, "通知-new-hook"),
        "Notify_CustomWebhooks": _webhook_collection(OLD_HOOK_ID, "通知-old-hook"),
    }
    entry = OkManagerUserEntry.model_validate(payload)
    assert [str(key) for key in entry.custom_webhooks.keys()] == [NEW_HOOK_ID]
    assert entry.custom_webhooks[UUID(NEW_HOOK_ID)].Info.Name == "通知-new-hook"


# ---------- worker：结果写回、通知、同一条日志、取消/异常 ----------


class _FakeLogRecord:
    def __init__(self, status: str = "未开始", content: list[str] | None = None) -> None:
        self.info = SimpleNamespace(status=status, content=list(content or []))

    def model_dump(self, **kwargs: object) -> dict[str, object]:
        return {"info": {"status": self.info.status, "content": list(self.info.content)}}

    async def append_content(self, *lines: str) -> None:
        self.info.content.extend(lines)

    async def set_state(self, **fields: object) -> None:
        for key, value in fields.items():
            setattr(self.info, key, value)


class _FakeLogs:
    def __init__(self) -> None:
        self.values: dict[str, _FakeLogRecord] = {}

    def add(self, cls: type, payload: dict[str, object]) -> str:
        uid = f"log-{len(self.values) + 1}"
        info = payload.get("info", {})
        assert isinstance(info, dict)
        record = cls(status=info.get("status", "未开始"), content=list(info.get("content", [])))
        record.info.start_time = info.get("start_time")
        self.values[uid] = record
        return uid

    async def commit(self) -> None:
        return None

    def __getitem__(self, uid: str) -> _FakeLogRecord:
        return self.values[uid]

    def __iter__(self):
        return iter(self.values.values())


class _FakeUser:
    def __init__(self) -> None:
        self.name = "测试账号"
        self.info = SimpleNamespace(status="运行", result="")
        self.logs = _FakeLogs()

    @property
    def status(self) -> str:
        return str(self.info.status)

    async def set_state(self, *, status: str) -> None:
        self.info.status = status


class _FakeHistory:
    records: list[object] = []

    @classmethod
    async def record(cls, record: object) -> None:
        cls.records.append(record)


class _FakeNotify:
    sent: list[tuple[object, object]] = []
    pushed: list[dict[str, object]] = []

    @classmethod
    async def send_user(cls, payload: object, user_config: object) -> None:
        cls.sent.append((payload, user_config))

    @classmethod
    async def push_proxy_result(cls, **kwargs: object) -> None:
        cls.pushed.append(kwargs)


def _make_worker(monkeypatch: pytest.MonkeyPatch) -> tuple[workers.OkManagerAutoProxyWorker, _FakeUser, SimpleNamespace]:
    monkeypatch.setattr(workers, "LogRecord", _FakeLogRecord)
    _FakeHistory.records = []
    _FakeNotify.sent = []
    _FakeNotify.pushed = []
    monkeypatch.setattr(workers, "History", _FakeHistory)
    monkeypatch.setattr(workers, "Notify", _FakeNotify)
    worker = object.__new__(workers.OkManagerAutoProxyWorker)
    worker.started_at = datetime.now(timezone.utc)
    worker._log_lines = []
    worker._log_record = None
    worker._result_message = ""
    worker._final_status = None
    worker._proxy_status = None
    worker._history_saved = False
    worker.cancelled = False
    user = _FakeUser()
    worker.user_info = user
    worker.script_info = SimpleNamespace(name="OK 管家")
    worker.task_info = SimpleNamespace(info=SimpleNamespace(status="running"))
    worker.settings = SimpleNamespace(
        info=SimpleNamespace(last_result="", proxy_status=""),
        notify=SimpleNamespace(enabled=True),
    )
    return worker, user, worker.settings


@pytest.mark.asyncio
async def test_worker_success_writes_account_fields_one_log_and_notifies(monkeypatch: pytest.MonkeyPatch) -> None:
    worker, user, settings = _make_worker(monkeypatch)
    await worker._log("实时第一行")
    worker._result_message = "OK 管家整队列：成功\n项目 1/1 成功"
    worker._final_status = "完成"
    worker._proxy_status = "成功"
    await worker._log(worker._result_message)
    await worker.finish()

    assert settings.info.last_result == worker._result_message
    assert settings.info.proxy_status == "成功"
    assert user.status == "完成"
    assert len(user.logs.values) == 1  # 收尾不能另建一条覆盖实时日志
    record = next(iter(user.logs.values.values()))
    assert record.info.status == worker._result_message
    joined = "".join(record.info.content)
    assert "实时第一行" in joined and "项目 1/1 成功" in joined
    # _log 已写入的摘要带换行，收尾更新同一记录状态时不得再追加第二遍。
    assert record.info.content.count(worker._result_message + "\n") == 1
    assert joined.count(worker._result_message) == 1
    assert len(_FakeHistory.records) == 1
    assert _FakeHistory.records[0].status == "success"
    assert len(_FakeNotify.sent) == 1
    payload, config = _FakeNotify.sent[0]
    assert config is worker.settings
    assert "完成" in str(payload.title) and "测试账号" in str(payload.title)
    assert "成功" in str(payload.text) and "项目 1/1 成功" in str(payload.text)


@pytest.mark.asyncio
async def test_worker_disabled_account_notify_skips_send_user(monkeypatch: pytest.MonkeyPatch) -> None:
    worker, user, settings = _make_worker(monkeypatch)
    settings.notify.enabled = False
    worker._result_message = "OK 管家整队列：成功"
    worker._final_status = "完成"
    worker._proxy_status = "成功"
    await worker._log(worker._result_message)
    await worker.finish()
    assert user.status == "完成"
    assert settings.info.proxy_status == "成功"
    assert _FakeNotify.sent == []  # 账号通知总开关关闭时即使子开关原值仍开着也不能发送
    assert len(_FakeHistory.records) == 1


@pytest.mark.asyncio
async def test_worker_native_cancel_keeps_details_and_marks_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    worker, user, settings = _make_worker(monkeypatch)
    detail = "OK 管家整队列：被取消\n项目 1/2 成功\n坏项目（退出码 2）"
    worker._result_message = detail
    worker._final_status = "已取消"
    worker._proxy_status = "已取消"
    await worker._log(detail)
    await worker.finish()

    assert user.status == "已取消"
    assert settings.info.proxy_status == "已取消"
    assert settings.info.last_result == detail  # 不被固定“任务被用户取消”覆盖
    assert _FakeHistory.records[0].status == "cancelled"
    assert _FakeHistory.records[0].message == detail
    assert _FakeNotify.sent == []


@pytest.mark.asyncio
async def test_expander_finish_pushes_one_global_proxy_result_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeNotify.pushed = []
    monkeypatch.setattr(workers, "Notify", _FakeNotify)
    expander = object.__new__(workers.OkManagerExpander)
    expander.started_at = datetime.now(timezone.utc)
    expander.cancelled = False
    expander._skipped = None
    expander.task_info = SimpleNamespace(info=SimpleNamespace(status="running"))
    expander.script_info = SimpleNamespace(
        name="OK 管家",
        users={
            "a": SimpleNamespace(name="账号甲", status="完成", info=SimpleNamespace(result="全部成功")),
            "b": SimpleNamespace(name="账号乙", status="异常", info=SimpleNamespace(result="坏项目失败")),
        },
    )
    await expander.finish()
    assert len(_FakeNotify.pushed) == 1
    report = _FakeNotify.pushed[0]["report"]
    assert report.completed_count == 1
    assert report.uncompleted_count == 1
    assert "账号甲" in report.result and "全部成功" in report.result
    assert "账号乙" in report.result and "坏项目失败" in report.result
    assert report.template_fields["title"] == "OK 管家 代理结果报告"
    assert report.template_fields["script_name"] == "OK 管家"


@pytest.mark.asyncio
async def test_expander_skipped_script_does_not_push_empty_global_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeNotify.pushed = []
    monkeypatch.setattr(workers, "Notify", _FakeNotify)
    expander = object.__new__(workers.OkManagerExpander)
    expander.started_at = datetime.now(timezone.utc)
    expander.cancelled = False
    expander._skipped = "OK 管家尚未识别到任何项目"
    expander.task_info = SimpleNamespace(info=SimpleNamespace(status="skipped"))
    expander.script_info = SimpleNamespace(
        name="OK 管家",
        users={
            "a": SimpleNamespace(name="账号甲", status="跳过", info=SimpleNamespace(result="未开始运行")),
        },
    )
    await expander.finish()
    assert _FakeNotify.pushed == []


@pytest.mark.asyncio
async def test_worker_crash_keeps_same_log_and_records_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    worker, user, settings = _make_worker(monkeypatch)
    await worker._log("开始执行")
    await worker.on_crash(RuntimeError("boom"))
    assert user.status == "异常"
    await worker.finish()

    assert settings.info.proxy_status == "异常"
    assert "boom" in settings.info.last_result
    assert len(user.logs.values) == 1
    record = next(iter(user.logs.values.values()))
    crash_log = "".join(record.info.content)
    assert "开始执行" in crash_log
    assert "boom" in crash_log
    assert crash_log.count("boom") == 1  # 异常路径同样不能在 finish 重复追加摘要
    assert record.info.content.count("boom\n") == 1
    assert _FakeHistory.records[0].status == "error"
    assert len(_FakeNotify.sent) == 1
