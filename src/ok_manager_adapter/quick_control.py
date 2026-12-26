"""面板内由 MAS 直接启动/停止一轮 OK-Manager 整队列的受控会话。"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from auto_mas_core.utils import get_logger

from .discovery import ManagerPaths
from .log_tailer import NativeLogTailer
from .monitor import read_history
from .project_control import ProjectControlError, enforce_child_session_blocks
from .runner import run_queue

logger = get_logger("ok-manager 面板控制")
UTC4 = timezone(timedelta(hours=4))


class QuickControlError(ValueError):
    """面板控制请求无法执行（可安全展示给用户的环境/状态原因）。"""


@dataclass(slots=True)
class _QuickSession:
    run_id: str
    manager: ManagerPaths
    started_at: datetime
    baseline: object
    launch_time: datetime
    timeout_seconds: float
    poll_interval_seconds: float


class QuickRunController:
    """同一时刻只允许一个由面板发起的整队列进程；只改 state.json 里的强制子会话拦截项。"""

    def __init__(self, *, log_limit: int = 160) -> None:
        self._task: asyncio.Task[None] | None = None
        self._session: _QuickSession | None = None
        self._root: Path | None = None
        self._state = "idle"
        self._outcome: str | None = None
        self._message = ""
        self._finished_at: datetime | None = None
        self._logs: deque[str] = deque(maxlen=log_limit)

    def _now(self) -> str:
        return datetime.now(UTC4).isoformat(timespec="seconds")

    def _running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _append_logs(self, lines: list[str]) -> None:
        if lines:
            self._logs.extend(lines)

    async def _pump_logs(self, tailer: NativeLogTailer, interval_seconds: float) -> None:
        try:
            while True:
                self._append_logs(tailer.read_new())
                await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            self._append_logs(tailer.flush())
            raise

    async def _run(
        self,
        session: _QuickSession,
        tailer: NativeLogTailer,
        baseline: object,
    ) -> None:
        pump = asyncio.create_task(
            self._pump_logs(tailer, max(0.5, session.poll_interval_seconds))
        )
        try:
            result = await run_queue(
                session.manager,
                timeout_seconds=session.timeout_seconds,
                poll_interval_seconds=session.poll_interval_seconds,
                launch_time=session.launch_time,
                baseline=baseline,  # type: ignore[arg-type]
            )
            self._outcome = result.outcome
            self._message = result.message
            self._state = "succeeded" if result.outcome == "succeeded" else (
                "cancelled" if result.outcome == "cancelled" else "error"
            )
            self._append_logs([result.message])
        except asyncio.CancelledError:
            self._outcome = "cancelled"
            self._message = "已由 MAS 面板停止本轮 OK 管家队列"
            self._state = "cancelled"
            raise
        except Exception as error:  # noqa: BLE001 - 面板需展示明确失败原因
            self._outcome = "error"
            self._message = f"{type(error).__name__}: {error}"
            self._state = "error"
            self._append_logs([self._message])
            logger.warning("面板启动的 OK-Manager 队列失败", exc_info=True)
        finally:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump
            self._finished_at = datetime.now(UTC4)

    async def start_queue(
        self,
        *,
        manager: ManagerPaths,
        run_timeout_minutes: int,
        poll_interval_seconds: float,
    ) -> dict[str, object]:
        if self._running():
            raise QuickControlError("已有一轮由 MAS 面板启动的 OK 管家队列正在运行")
        # 冷启动前强制补回死设定：OK 管家子会话不启动 AUTO-MAS_AutoStart。
        try:
            enforce_child_session_blocks(manager.root)
        except ProjectControlError as error:
            raise QuickControlError(f"无法强制写入 OK 管家子会话拦截设置：{error}") from error
        try:
            baseline = read_history(manager.history_path)
        except Exception as error:  # noqa: BLE001
            raise QuickControlError(f"无法读取 OK 管家历史记录：{error}") from error
        launched_at = datetime.now(UTC4)
        session = _QuickSession(
            run_id=uuid4().hex[:8],
            manager=manager,
            started_at=launched_at,
            baseline=baseline,
            launch_time=datetime.now(timezone.utc),
            timeout_seconds=max(1, run_timeout_minutes) * 60,
            poll_interval_seconds=max(0.5, min(30.0, poll_interval_seconds)),
        )
        self._session = session
        self._root = manager.root
        self._state = "running"
        self._outcome = None
        self._finished_at = None
        self._message = "已由 MAS 面板启动整条 OK 管家队列"
        self._logs.clear()
        tailer = NativeLogTailer(manager.root / "logs")
        self._task = asyncio.create_task(self._run(session, tailer, baseline))
        return self.status_for(manager.root)

    async def stop_queue(self, *, root: Path) -> dict[str, object]:
        task = self._task
        if task is None or task.done() or self._root != root:
            raise QuickControlError("当前没有由 MAS 面板启动且可停止的 OK 管家队列")
        if self._state != "stopping":
            self._state = "stopping"
            self._message = "正在停止本轮 OK 管家队列与由 MAS 启动的进程树…"
            task.cancel()
        # 给清理一点时间；未停完也返回 stopping 状态，由面板轮询继续确认。
        await asyncio.wait({task}, timeout=8.0)
        return self.status_for(root)

    def status_for(self, root: Path | None) -> dict[str, object]:
        if root is None or self._root != root or self._session is None:
            return {
                "running": False,
                "state": "idle",
                "outcome": None,
                "message": "",
                "log_tail": [],
            }
        session = self._session
        return {
            "running": self._running(),
            "state": self._state,
            "run_id": session.run_id,
            "started_at": session.started_at.isoformat(timespec="seconds"),
            "finished_at": self._finished_at.isoformat(timespec="seconds")
            if self._finished_at is not None
            else None,
            "outcome": self._outcome,
            "message": self._message,
            "log_tail": list(self._logs)[-80:],
        }

    async def shutdown(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        self._task = None


QUICK_CONTROLLER = QuickRunController()
