"""OK-Manager 插件的 L3/L4：独占冷启动整队运行、日志转发、历史落库和配置窗口。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from auto_mas_core import (
    AutoProxyWorker,
    DeviceHandle,
    History,
    ScriptConfigWorker,
    ScriptSkip,
    TaskMode,
    TaskUserItem,
    UserEntry,
    UserExpander,
)
from auto_mas_core.host.core_history import HistorySaveError
from auto_mas_core.host.models_schema import HistoryWrite
from auto_mas_core.utils import ProcessManager, get_logger

from .config import OkManagerScriptEntry, OkManagerUserEntry
from .discovery import (
    DiscoveryError,
    ManagerPaths,
    has_any_projects,
    read_state,
    resolve_manager,
)
from .log_tailer import NativeLogTailer
from .monitor import HistoryFormatError, read_history
from .project_control import ProjectControlError, enforce_child_session_blocks
from .runner import OkManagerRunError, run_queue

logger = get_logger("ok-manager 专项")
UTC4 = timezone(timedelta(hours=4))
_HISTORY_STATUS = {"完成": "success", "异常": "error", "跳过": "skipped", "已取消": "cancelled"}


async def is_ok_manager_running(executable: Path) -> bool:
    """按精确可执行文件路径检查是否有 OK-Manager 存活（含托盘实例）。"""

    from auto_mas_core.host.utils_process_operations import is_process_stopped

    return not await is_process_stopped(executable, all_sessions=True)


async def _pump_native_logs(
    sink: Callable[[str], Awaitable[None]],
    tailer: NativeLogTailer,
    *,
    interval_seconds: float = 0.8,
) -> None:
    """把 OK-Manager 原生 logs/*.log 的新增行实时转发到 MAS 节点日志。"""

    try:
        while True:
            lines = tailer.read_new()
            if lines:
                await sink("\n".join(lines))
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        lines = tailer.flush()
        if lines:
            with suppress(Exception):
                await asyncio.shield(sink("\n".join(lines)))
        raise


class OkManagerAutoProxyWorker(AutoProxyWorker):
    """一次 MAS 自动代理账号任务 = 冷启动 OK-Manager 并运行它的整条原生队列。"""

    def __init__(
        self,
        expander: "OkManagerExpander",
        user: TaskUserItem,
        config: OkManagerUserEntry | None,
        *,
        device: DeviceHandle | None = None,
    ) -> None:
        super().__init__(expander, user, config, device=device)
        self.expander: OkManagerExpander = expander
        self.settings = config
        self.started_at = datetime.now(UTC4)
        self._log_lines: list[str] = []
        self._result_message = ""
        self._history_saved = False

    async def _log(self, message: str) -> None:
        if message:
            self._log_lines.append(message)
        try:
            await self.expander.script_info.append_log(message + "\n")
        except Exception:  # 日志是旁路，不能掩盖真正的执行异常
            logger.debug("写入 OK-Manager 节点日志失败", exc_info=True)

    async def main_logic(self) -> None:
        run = self.expander.script_config.Run
        try:
            manager: ManagerPaths = resolve_manager(run.ok_manager_dir, run.exe_name)
        except DiscoveryError as error:
            raise OkManagerRunError(str(error)) from error

        if await is_ok_manager_running(manager.executable):
            raise OkManagerRunError(
                "OK 管家正在运行（含托盘常驻实例）；v1 仅支持独占冷启动，请先完全退出 OK 管家后再由 AUTO-MAS 启动"
            )

        # 死设定：OK 管家子会话中绝不启动 AUTO-MAS 的登录自启动任务。即使有人在 OK 管家界面取消了勾选，
        # 每次由 MAS 冷启动整队列前也在这里强制补回（独占启动前 state.json 由插件安全写回）。
        try:
            repaired_guard = enforce_child_session_blocks(manager.root)
        except ProjectControlError as error:
            raise OkManagerRunError(f"无法强制写入 OK 管家子会话拦截设置：{error}") from error

        try:
            baseline = read_history(manager.history_path)
        except HistoryFormatError as error:
            raise OkManagerRunError(f"无法读取 OK 管家历史记录：{error}") from error

        launch_time = datetime.now(timezone.utc)
        tailer = NativeLogTailer(manager.root / "logs")
        await self._log(
            f"由 AUTO-MAS 独占启动 OK 管家整条队列：{manager.executable} --run-queue（超时 {run.run_timeout_minutes} 分钟）\n"
            f"原生日志目录：{manager.root / 'logs'}（新增日志会同步到本节点日志）"
        )
        if repaired_guard:
            await self._log("已强制勾选 OK 管家子会话拦截项：AUTO-MAS_AutoStart · 此会话中不启动\n")
        log_task = asyncio.create_task(
            _pump_native_logs(
                self._log,
                tailer,
                interval_seconds=max(0.5, run.poll_interval_seconds),
            )
        )
        try:
            result = await run_queue(
                manager,
                timeout_seconds=run.run_timeout_minutes * 60,
                poll_interval_seconds=run.poll_interval_seconds,
                launch_time=launch_time,
                baseline=baseline,
            )
        finally:
            log_task.cancel()
            with suppress(asyncio.CancelledError):
                await log_task
        self._result_message = result.message
        await self._log(result.message)
        status = "完成" if result.outcome == "succeeded" else "异常"
        await self.expander.record_user_state(
            self.user_info,
            status=status,
            reason=result.message,
        )

    async def finish(self) -> None:
        """把本次节点日志、结果和原生输出保存到 MAS 历史记录（仅写一次）。"""

        if self._history_saved:
            return
        self._history_saved = True
        user = self.user_info
        cancelled = (
            self.cancelled
            or self.task_info.info.status == "cancelled"
            or user.status == "已取消"
        )
        status_label = "已取消" if cancelled else user.status
        message = (
            "任务被用户取消"
            if cancelled
            else (self._result_message or str(getattr(user.info, "result", "") or status_label))
        )
        history_status = _HISTORY_STATUS.get(status_label, "error")
        lines = list(self._log_lines)
        if message and message not in lines:
            lines.append(message)
        record = HistoryWrite(
            time=self.started_at,
            username=user.name,
            script_name=self.script_info.name,
            status=history_status,
            message=message,
            logs="\n".join(lines) + ("\n" if lines else ""),
        )
        try:
            await History.record(record)
        except HistorySaveError as error:
            state = "记录已保存，部分内容归档失败" if error.record_saved else "记录未保存"
            logger.warning(f"OK 管家历史{state}：{error}")
        except Exception as error:  # noqa: BLE001 - 历史失败不能掩盖本轮任务结果
            logger.warning(f"OK 管家历史保存失败：{error}")


class OkManagerConfigWorker(ScriptConfigWorker):
    """不带 --run-queue 打开/唤醒 OK-Manager 原生 UI，供用户配置队列与脚本。"""

    def __init__(
        self,
        expander: "OkManagerExpander",
        user: TaskUserItem,
        config: OkManagerUserEntry | None,
        *,
        device: DeviceHandle | None = None,
    ) -> None:
        super().__init__(expander, user, config, device=device)
        self.expander: OkManagerExpander = expander
        self.process_manager = ProcessManager()
        self._launched = False

    async def check(self) -> str | None:
        run = self.expander.script_config.Run
        try:
            resolve_manager(run.ok_manager_dir, run.exe_name)
        except DiscoveryError as error:
            return str(error)
        return None

    async def main_logic(self) -> None:
        run = self.expander.script_config.Run
        manager = resolve_manager(run.ok_manager_dir, run.exe_name)

        if await is_ok_manager_running(manager.executable):
            # 单实例转发：启动一个很快退出的转发器把已有窗口唤到前台，不接管托盘进程。
            from auto_mas_core.utils import ProcessRunner

            await ProcessRunner.run_process(
                manager.executable,
                cwd=manager.root,
                timeout=20,
                kill_tree_on_cancel=True,
            )
            await self.expander.record_user_state(
                self.user_info, status="完成", reason="已唤醒正在运行的 OK 管家窗口"
            )
            return

        # 打开原生界面配置前也先补齐死设定，让子会话页里的 AUTO-MAS_AutoStart 保持勾选。
        with suppress(ProjectControlError):
            enforce_child_session_blocks(manager.root)

        await self.process_manager.open_process(manager.executable, cwd=manager.root)
        self._launched = True
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise

    async def finish(self) -> None:
        try:
            if self._launched:
                with suppress(Exception):
                    await self.process_manager.kill()
        finally:
            self._launched = False


class OkManagerExpander(UserExpander[OkManagerScriptEntry]):
    """L3：托管级校验，并把请求派发给整队列 Worker 或配置窗口 Worker。"""

    async def check(self) -> str | ScriptSkip | None:
        run = self.script_config.Run
        try:
            manager = resolve_manager(run.ok_manager_dir, run.exe_name)
            state = read_state(manager.root)
        except DiscoveryError as error:
            return str(error)
        if not has_any_projects(manager.root, state):
            return ScriptSkip(reason="OK 管家尚未识别到任何项目，请先打开 OK 管家添加/安装一个项目")
        return None

    def build_worker(
        self,
        user: TaskUserItem,
        config: UserEntry | None,
        *,
        device: DeviceHandle | None = None,
    ) -> AutoProxyWorker | ScriptConfigWorker:
        if config is not None and not isinstance(config, OkManagerUserEntry):
            raise ValueError("OK 管家账号配置类型无效")
        match self.task_info.mode:
            case TaskMode.AUTO_PROXY:
                return OkManagerAutoProxyWorker(self, user, config, device=device)
            case _:
                raise ValueError("OK 管家专项仅支持自动代理模式（整条原生队列）")
