import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ok_manager_adapter.discovery import resolve_manager
from ok_manager_adapter.monitor import parse_history, read_history
from ok_manager_adapter.runner import OkManagerRunError, OkManagerTimeoutError, run_queue


@dataclass
class FakeResult:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


def _manager(tmp_path: Path):
    root = tmp_path / "OK-Manager"
    (root / "logs" / "reports").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "ScriptManager.App.exe").write_bytes(b"stub")
    (root / "state.json").write_text('{"AddedProjectIds":["aaa"],"Scripts":{"aaa":{}}}', encoding="utf-8")
    return resolve_manager(root)


def _write_history(manager, entries):
    path = manager.history_path
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _entry(entry_id="new", outcome="Succeeded", started="2026-12-25T02:00:01Z", **extra):
    return {
        "Id": entry_id,
        "IsQueueRun": True,
        "StartedAt": started,
        "Outcome": outcome,
        "Summary": "测试队列",
        "Items": [{"ScriptName": "游戏甲", "ExitCode": 0}],
        **extra,
    }


@pytest.mark.asyncio
async def test_fast_zero_exit_is_not_completion_and_late_history_is_accepted(tmp_path):
    manager = _manager(tmp_path)
    _write_history(manager, [_entry("old", started="2026-12-25T01:00:00Z")])
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)

    async def fast_runner(*args, **kwargs):
        return FakeResult(returncode=0)

    async def writer():
        await asyncio.sleep(0.2)
        _write_history(manager, [_entry("old", started="2026-12-25T01:00:00Z"), _entry("new")])

    writer_task = asyncio.create_task(writer())
    try:
        result = await run_queue(
            manager,
            timeout_seconds=2,
            poll_interval_seconds=0.04,
            exit_grace_seconds=1.0,
            launch_time=launch,
            process_runner=fast_runner,
        )
    finally:
        await writer_task
    assert result.outcome == "succeeded"
    assert result.entry.entry_id == "new"
    assert "成功" in result.message


@pytest.mark.asyncio
async def test_partial_failed_result_and_running_process_is_cancelled(tmp_path):
    manager = _manager(tmp_path)
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    cancelled = asyncio.Event()

    async def still_running_runner(*args, **kwargs):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def writer():
        await asyncio.sleep(0.12)
        _write_history(manager, [_entry("new", "PartialFailed", Items=[{"ScriptName": "坏脚本", "ExitCode": 2, "ErrorMessage": "boom"}])])

    writer_task = asyncio.create_task(writer())
    try:
        result = await run_queue(
            manager,
            timeout_seconds=2,
            poll_interval_seconds=0.03,
            exit_grace_seconds=0.1,
            launch_time=launch,
            process_runner=still_running_runner,
        )
    finally:
        await writer_task
    assert result.outcome == "partial_failed"
    assert "坏脚本" in result.message and "boom" in result.message
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_crash_without_history_reports_exit_code_and_output(tmp_path):
    manager = _manager(tmp_path)
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)

    async def crashing_runner(*args, **kwargs):
        await asyncio.sleep(0.02)
        return FakeResult(returncode=17, stdout="no project enabled\ntrace tail")

    with pytest.raises(OkManagerRunError, match=r"退出码 17.*no project enabled"):
        await run_queue(
            manager,
            timeout_seconds=1,
            poll_interval_seconds=0.02,
            exit_grace_seconds=0.08,
            launch_time=launch,
            process_runner=crashing_runner,
        )


@pytest.mark.asyncio
async def test_timeout_cancels_owned_process(tmp_path):
    manager = _manager(tmp_path)
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    cancelled = asyncio.Event()

    async def hung_runner(*args, **kwargs):
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    with pytest.raises(OkManagerTimeoutError, match="分钟未完成"):
        await run_queue(
            manager,
            timeout_seconds=0.12,
            poll_interval_seconds=0.02,
            exit_grace_seconds=0.02,
            launch_time=launch,
            process_runner=hung_runner,
        )
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_outer_cancellation_propagates_and_cancels_process(tmp_path):
    manager = _manager(tmp_path)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_runner(*args, **kwargs):
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    task = asyncio.create_task(
        run_queue(
            manager,
            timeout_seconds=30,
            poll_interval_seconds=0.05,
            launch_time=datetime.now(timezone.utc),
            process_runner=hung_runner,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_transient_partial_history_is_retried(tmp_path):
    manager = _manager(tmp_path)
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)

    async def runner(*args, **kwargs):
        return FakeResult(returncode=0)

    async def writer():
        await asyncio.sleep(0.05)
        manager.history_path.write_text('{"Entries":[{"Id":', encoding="utf-8")
        await asyncio.sleep(0.12)
        _write_history(manager, [_entry("new")])

    writer_task = asyncio.create_task(writer())
    try:
        result = await run_queue(
            manager,
            timeout_seconds=2,
            poll_interval_seconds=0.05,
            exit_grace_seconds=1.0,
            launch_time=launch,
            process_runner=runner,
        )
    finally:
        await writer_task
    assert result.outcome == "succeeded"


@pytest.mark.asyncio
async def test_ignores_non_queue_and_stale_new_entry_then_errors(tmp_path):
    manager = _manager(tmp_path)
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)

    async def runner(*args, **kwargs):
        _write_history(
            manager,
            [
                _entry("single", IsQueueRun=False),
                _entry("stale", started="2026-12-25T01:00:00Z"),
            ],
        )
        return FakeResult(returncode=0)

    with pytest.raises(OkManagerRunError, match="没有出现本轮新的整条队列运行记录"):
        await run_queue(
            manager,
            timeout_seconds=1,
            poll_interval_seconds=0.02,
            exit_grace_seconds=0.08,
            launch_time=launch,
            process_runner=runner,
        )
