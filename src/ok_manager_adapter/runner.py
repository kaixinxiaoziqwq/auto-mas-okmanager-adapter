"""独占冷启动 OK-Manager 整条队列，并以 history.json 新条目作为主完成判据。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auto_mas_core.host.utils_common_process_runner import ProcessCleanupUnconfirmed

from .discovery import ManagerPaths
from .monitor import (
    HistoryFormatError,
    HistorySnapshot,
    RunHistoryEntry,
    find_new_queue_entry,
    format_entry,
    read_history,
)

ProcessRunnerFunc = Callable[..., Awaitable[Any]]
SleepFunc = Callable[[float], Awaitable[Any]]


class OkManagerRunError(RuntimeError):
    """OK-Manager 队列无法确认结果。"""


class OkManagerTimeoutError(OkManagerRunError):
    """等待 OK-Manager 队列超时。"""


@dataclass(frozen=True)
class QueueRunResult:
    outcome: str
    message: str
    entry: RunHistoryEntry


async def _default_process_runner(program: str, *args: str, **kwargs: Any) -> Any:
    from auto_mas_core.utils import ProcessRunner

    return await ProcessRunner.run_process(program, *args, **kwargs)


def _tail_text(*parts: Any, limit: int = 500) -> str:
    text = " ".join(str(part) for part in parts if part)
    text = " ".join(text.split())
    return text if len(text) <= limit else "…" + text[-limit:]


def _exit_detail(result: Any, last_parse_error: Exception | None) -> str:
    code = getattr(result, "returncode", "未知")
    detail = f"OK 管家进程已退出（退出码 {code}），但没有出现本轮新的整条队列运行记录；请确认队列中有可执行项目且 OK 管家没有卡在启动/更新阶段"
    if last_parse_error is not None:
        detail += f"；最后一次读取 history.json 失败：{last_parse_error}"
    output = _tail_text(getattr(result, "stdout", ""), getattr(result, "stderr", ""))
    if output:
        detail += f"；进程输出末尾：{output}"
    return detail


async def _cancel_process_task(
    task: asyncio.Task[Any], *, ignore_non_cleanup_errors: bool = False
) -> None:
    """取消并等待宿主进程树回收完成；二次取消只延迟重抛，杀树失败必须让调用方看见。

    ``ignore_non_cleanup_errors`` 只供已确认有效 history 结果的路径使用：进程侧普通的超时/退出异常
    不能覆盖已落盘的队列结果；但外层取消与 ProcessCleanupUnconfirmed（含被 TimeoutError 包装的）仍传播。
    """

    current = asyncio.current_task()
    baseline_cancel = current.cancelling() if current is not None else 0
    if not task.done():
        task.cancel()
    raised: BaseException | None = None
    second_cancel = False
    # ProcessRunner 的取消路径最长会等待约 8 秒回收进程树；外层再次取消时 shield 会立刻抛
    # CancelledError，但内部 task 仍在清理，所以循环继续等它真正结束后再决定如何传播。
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > baseline_cancel:
                second_cancel = True
            if task.done():
                break
        except BaseException as error:
            raised = error
            break
    if raised is None and task.done():
        try:
            task.result()
        except asyncio.CancelledError as error:
            raised = error
        except BaseException as error:
            raised = error
    if raised is not None:
        cleanup_error = (
            raised
            if isinstance(raised, ProcessCleanupUnconfirmed)
            else raised.__cause__
        )
        if isinstance(cleanup_error, ProcessCleanupUnconfirmed):
            if second_cancel:
                raise asyncio.CancelledError(
                    "OK 管家进程树尚未确认清理完成，清理等待又被再次取消"
                ) from cleanup_error
            raise cleanup_error
        if not isinstance(raised, asyncio.CancelledError):
            if second_cancel:
                raise asyncio.CancelledError("清理 OK 管家进程时任务再次被取消") from raised
            if not (ignore_non_cleanup_errors and isinstance(raised, Exception)):
                raise raised
    if second_cancel:
        raise asyncio.CancelledError


async def run_queue(
    manager: ManagerPaths,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float = 2.0,
    exit_grace_seconds: float = 5.0,
    launch_time: datetime | None = None,
    baseline: HistorySnapshot | None = None,
    process_runner: ProcessRunnerFunc | None = None,
    sleep: SleepFunc = asyncio.sleep,
    process_exit_grace_seconds: float = 2.0,
) -> QueueRunResult:
    """冷启动 ``<exe> --run-queue`` 并等待新 RunHistoryEntry。

    - 超时、取消或结果落地后的残留进程都通过 ProcessRunner 的
      ``kill_tree_on_cancel=True`` 回收；调用方必须保证启动前 OK-Manager 未运行。
    - ``history.json`` 可能正在被原子替换/半写入；解析错误只记下并下轮重试。
    - 绝不把子进程退出码 0 当作队列完成：只认本轮新增的 IsQueueRun 条目。
    """

    started = launch_time or datetime.now(timezone.utc)
    before = baseline if baseline is not None else read_history(manager.history_path)
    runner = process_runner or _default_process_runner
    loop = asyncio.get_running_loop()
    timeout_seconds = float(timeout_seconds)
    interval = max(0.05, float(poll_interval_seconds))
    deadline = loop.time() + timeout_seconds
    task: asyncio.Task[Any] | None = None
    grace_deadline: float | None = None
    last_parse_error: Exception | None = None
    cleanup_attempted = False

    async def start() -> asyncio.Task[Any]:
        return asyncio.create_task(
            runner(
                str(manager.executable),
                "--run-queue",
                cwd=manager.root,
                timeout=timeout_seconds + exit_grace_seconds + 5.0,
                if_merge_std=True,
                kill_tree_on_cancel=True,
            )
        )

    try:
        task = await start()
        while True:
            entry: RunHistoryEntry | None = None
            try:
                after = read_history(manager.history_path)
                entry = find_new_queue_entry(before, after, started)
                last_parse_error = None
            except (HistoryFormatError, OSError) as error:
                last_parse_error = error

            if entry is not None:
                if entry.outcome == "unknown":
                    raise OkManagerRunError(f"无法识别 OK 管家队列结果：{format_entry(entry)}")
                # 给 OK-Manager 一点自行落盘/退出时间；未退出则取消并按进程树清理。
                if not task.done():
                    await asyncio.wait(
                        {task},
                        timeout=max(
                            0.0,
                            min(exit_grace_seconds, float(process_exit_grace_seconds)),
                        ),
                    )
                cleanup_attempted = True
                await _cancel_process_task(task, ignore_non_cleanup_errors=True)
                return QueueRunResult(entry.outcome, format_entry(entry), entry)

            if task.done():
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    raise
                except TimeoutError as error:
                    raise OkManagerTimeoutError(
                        f"OK 管家整条队列超过 {timeout_seconds / 60:g} 分钟未完成"
                    ) from error
                except Exception as error:
                    raise OkManagerRunError(f"启动或等待 OK 管家失败：{error}") from error
                if grace_deadline is None:
                    grace_deadline = loop.time() + exit_grace_seconds
                if loop.time() >= grace_deadline:
                    # 退出前最后再读一次，覆盖“history 写入后进程才退出”的窄竞态。
                    try:
                        after = read_history(manager.history_path)
                        entry = find_new_queue_entry(before, after, started)
                    except (HistoryFormatError, OSError) as error:
                        last_parse_error = error
                        entry = None
                    if entry is not None:
                        if entry.outcome == "unknown":
                            raise OkManagerRunError(
                                f"无法识别 OK 管家队列结果：{format_entry(entry)}"
                            )
                        return QueueRunResult(entry.outcome, format_entry(entry), entry)
                    raise OkManagerRunError(_exit_detail(result, last_parse_error))

            now = loop.time()
            if now >= deadline:
                raise OkManagerTimeoutError(
                    f"OK 管家整条队列超过 {timeout_seconds / 60:g} 分钟未完成，已终止本轮启动的进程"
                )
            wait_for = min(interval, deadline - now)
            if grace_deadline is not None:
                wait_for = min(wait_for, max(0.01, grace_deadline - now))
            await sleep(max(0.01, wait_for))
    finally:
        # 只有仍存活的进程才需要取消回收；已正常退出/异常结束的 task 已在主流程处理过。
        if task is not None and not cleanup_attempted and not task.done():
            await _cancel_process_task(task)
