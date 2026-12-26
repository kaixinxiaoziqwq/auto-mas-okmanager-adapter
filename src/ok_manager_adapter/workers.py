"""OK-Manager 插件的 L3/L4：独占冷启动整队运行、实时日志、结果写回、通知与历史落库。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from auto_mas_core import (
    AutoProxyWorker,
    DeviceHandle,
    History,
    LogRecord,
    ScriptSkip,
    TaskMode,
    TaskScriptItem,
    TaskUserItem,
    UserEntry,
    UserExpander,
)
from auto_mas_core.host.core_history import HistorySaveError
from auto_mas_core.host.models_schema import HistoryWrite
from auto_mas_core.notify import Notify, NotifyPayload, TaskResultReport
from auto_mas_core.utils import get_logger

from .config import OkManagerScriptEntry, OkManagerUserEntry
from .discovery import (
    DiscoveryError,
    ManagerPaths,
    has_any_projects,
    manager_lock,
    read_state,
    resolve_manager,
)
from .log_tailer import NativeLogTailer
from .monitor import HistoryFormatError, read_history
from .project_control import ProjectControlError, enforce_child_session_blocks
from .runner import OkManagerRunError, QueueRunResult, run_queue

logger = get_logger("ok-manager 专项")
UTC4 = timezone(timedelta(hours=4))
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_HISTORY_STATUS = {"完成": "success", "异常": "error", "跳过": "skipped", "已取消": "cancelled"}
# 原生 history 的整队结果 -> MAS 账号状态 / 账号卡片上的代理摘要标签。
_STATUS_BY_OUTCOME = {
    "succeeded": "完成",
    "partial_failed": "异常",
    "failed": "异常",
    "cancelled": "已取消",
    "skipped": "跳过",
}
_PROXY_BY_OUTCOME = {
    "succeeded": "成功",
    "partial_failed": "部分失败",
    "failed": "失败",
    "cancelled": "已取消",
    "skipped": "跳过",
}
_PROXY_BY_STATUS = {"完成": "成功", "异常": "失败", "跳过": "跳过", "已取消": "已取消"}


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
        self._log_record: LogRecord | None = None
        self._result_message = ""
        self._final_status: str | None = None
        self._proxy_status: str | None = None
        self._history_saved = False

    async def _ensure_log_record(self) -> LogRecord | None:
        """首次需要日志时就在本账号下建立本轮唯一的 LogRecord，后续增量追加同一记录。"""

        if self._log_record is not None:
            return self._log_record
        try:
            payload = LogRecord(status="运行中", content=[]).model_dump(
                context={"audience": "persist"}
            )
            payload["info"]["start_time"] = datetime.now().astimezone()
            uid = self.user_info.logs.add(LogRecord, payload=payload)
            await self.user_info.logs.commit()
            self._log_record = self.user_info.logs[uid]
        except Exception:  # 日志是旁路，失败不能掩盖真正的执行异常
            logger.warning("创建 OK-Manager 运行日志记录失败", exc_info=True)
            return None
        return self._log_record

    async def _log(self, message: str) -> None:
        if not message:
            return
        self._log_lines.append(message)
        record = await self._ensure_log_record()
        if record is None:
            return
        try:
            # 只追加新行并提交到账号自己的日志节点；不再每行全量拼接 script_info 字符串。
            await record.append_content(message + "\n")
        except Exception:  # 日志是旁路，不能掩盖真正的执行异常
            logger.debug("写入 OK 管家账号运行日志失败", exc_info=True)

    async def _mark_log_record(self, status: str) -> None:
        """结束/异常/取消时更新同一条实时日志的状态，保留此前流式输出的全部内容。"""

        record = await self._ensure_log_record()
        if record is None:
            return
        try:
            content = list(record.info.content)
            line = status + "\n"
            # _log 写入的每条正文都自带换行；已有同摘要（无论是否带换行）时不能再次追加。
            if status and status not in content and line not in content:
                content.append(line)
            await record.set_state(status=status or record.info.status, content=content)
        except Exception:
            logger.debug("更新 OK 管家账号运行日志状态失败", exc_info=True)

    def _store_account_summary(self, proxy_status: str, message: str) -> None:
        """任务写作用域内回写账号编辑页的「上次运行结果」与代理摘要；finish 会再次统一确认。"""

        if self.settings is not None:
            self.settings.info.last_result = message
            self.settings.info.proxy_status = proxy_status

    async def _run_exclusive(self, manager: ManagerPaths, run_fields: Any) -> QueueRunResult:
        """在目录级互斥锁内完成存活复查、强制拦截项写回、冷启动和整轮等待。"""

        async with manager_lock(manager.root):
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
                f"由 AUTO-MAS 独占启动 OK 管家整条队列：{manager.executable} --run-queue（超时 {run_fields.run_timeout_minutes} 分钟）\n"
                f"原生日志目录：{manager.root / 'logs'}（新增日志会同步到本节点日志）"
            )
            if repaired_guard:
                await self._log("已强制勾选 OK 管家子会话拦截项：AUTO-MAS_AutoStart · 此会话中不启动\n")
            log_task = asyncio.create_task(
                _pump_native_logs(
                    self._log,
                    tailer,
                    interval_seconds=max(0.5, run_fields.poll_interval_seconds),
                )
            )
            try:
                return await run_queue(
                    manager,
                    timeout_seconds=run_fields.run_timeout_minutes * 60,
                    poll_interval_seconds=run_fields.poll_interval_seconds,
                    launch_time=launch_time,
                    baseline=baseline,
                )
            finally:
                log_task.cancel()
                with suppress(asyncio.CancelledError):
                    await log_task

    async def main_logic(self) -> None:
        run = self.expander.script_config.Run
        await self._ensure_log_record()
        try:
            manager: ManagerPaths = resolve_manager(run.ok_manager_dir, run.exe_name)
        except DiscoveryError as error:
            raise OkManagerRunError(str(error)) from error

        result = await self._run_exclusive(manager, run)
        self._result_message = result.message
        self._final_status = _STATUS_BY_OUTCOME.get(result.outcome, "异常")
        self._proxy_status = _PROXY_BY_OUTCOME.get(result.outcome, "异常")
        self._store_account_summary(self._proxy_status, result.message)
        try:
            if self.user_info.status != self._final_status:
                await self.user_info.set_state(status=self._final_status)
        except Exception:
            logger.warning("写回 OK-Manager 账号结束状态失败", exc_info=True)
        await self._log(result.message)

    async def on_crash(self, exc: BaseException) -> None:
        """保留本轮已经创建的日志节点并标成异常，不再让宿主另建只含一行的日志覆盖实时输出。"""

        message = str(exc).strip() or type(exc).__name__
        if not self._result_message:
            self._result_message = message
        self._final_status = "异常"
        self._proxy_status = "异常"
        self._store_account_summary("异常", message)
        try:
            await self._log(message)
            if self.user_info.status != "异常":
                await self.user_info.set_state(status="异常")
        except Exception:
            logger.warning("记录 OK-Manager 运行异常失败", exc_info=True)
        try:
            logger.error(f"OK 管家账号运行异常：{type(exc).__name__}: {message}")
        except Exception:
            pass

    async def _notify_user(self, title: str, message: str) -> None:
        """按账号页配置的邮件/Server 酱/自定义 Webhook 投递本轮结果。"""

        if self.settings is None or not getattr(
            getattr(self.settings, "notify", None), "enabled", False
        ):
            return
        try:
            await Notify.send_user(
                NotifyPayload(title=title, text=message),
                self.settings,
            )
        except Exception as error:  # noqa: BLE001 - 通知失败不能掩盖本轮任务结果
            logger.warning(f"OK 管家账号结果通知提交失败：{error}")

    async def finish(self) -> None:
        """统一写回账号结果标签、节点日志状态、MAS 原生历史与账号通知（仅执行一次）。"""

        if self._history_saved:
            return
        self._history_saved = True
        user = self.user_info
        host_cancelled = (
            self.cancelled
            or self.task_info.info.status == "cancelled"
            or user.status == "已取消"
        )
        if host_cancelled:
            status_label = "已取消"
            proxy_status = "已取消"
            # 原生取消同样保留了 history 明细；只有外层强停、没有结果时才回退到固定文案。
            message = self._result_message or "任务被用户取消"
        else:
            status_label = self._final_status or user.status
            if status_label not in ("完成", "异常", "跳过", "已取消"):
                status_label = "异常"
            proxy_status = self._proxy_status or _PROXY_BY_STATUS.get(status_label, "异常")
            message = (
                self._result_message
                or str(getattr(user.info, "result", "") or "").strip()
                or status_label
            )

        # 账号状态、日志节点以及账号编辑页的「上次运行结果 / 代理情况摘要」。
        try:
            if user.status != status_label:
                await user.set_state(status=status_label)
        except Exception:
            logger.warning("写回 OK-Manager 账号结束状态失败", exc_info=True)
        await self._mark_log_record(message)
        self._store_account_summary(proxy_status, message)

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

        # 宿主 Notify.send_user 只检查各渠道子开关，不会替调用方判断账号通知总开关 Enabled。
        if (
            self.settings is not None
            and getattr(getattr(self.settings, "notify", None), "enabled", False)
            and status_label not in ("跳过", "已取消")
        ):
            title = f"{self.script_info.name or 'OK 管家'} · {user.name}：{status_label}"
            await self._notify_user(title, message)


class OkManagerExpander(UserExpander[OkManagerScriptEntry]):
    """L3：托管级校验，并把请求派发给独占冷启动整条原生队列的 Worker。"""

    def __init__(
        self,
        script: TaskScriptItem,
        config: OkManagerScriptEntry,
        *,
        device: DeviceHandle | None = None,
    ) -> None:
        super().__init__(script, config, device=device)
        self.started_at = datetime.now().astimezone()

    async def check(self) -> str | ScriptSkip | None:
        run = self.script_config.Run
        try:
            manager = resolve_manager(run.ok_manager_dir, run.exe_name)
            state = read_state(manager.root)
        except DiscoveryError as error:
            return str(error)
        if self.task_info.mode == TaskMode.AUTO_PROXY and not has_any_projects(
            manager.root, state
        ):
            return ScriptSkip(reason="OK 管家尚未识别到任何项目，请先打开 OK 管家添加/安装一个项目")
        return None

    def build_worker(
        self,
        user: TaskUserItem,
        config: UserEntry | None,
        *,
        device: DeviceHandle | None = None,
    ) -> AutoProxyWorker:
        if config is not None and not isinstance(config, OkManagerUserEntry):
            raise ValueError("OK 管家账号配置类型无效")
        match self.task_info.mode:
            case TaskMode.AUTO_PROXY:
                return OkManagerAutoProxyWorker(self, user, config, device=device)
            case _:
                raise ValueError("OK 管家专项仅支持自动代理模式（整条原生队列）")

    async def finish(self) -> None:
        """整托管所有账号收尾后向全局渠道推送一次代理结果报告；失败只告警。"""

        if (
            self.cancelled
            or self.task_info.info.status == "cancelled"
            or getattr(self, "_skipped", None) is not None
        ):
            return
        users = [
            user
            for user in self.script_info.users.values()
            if user.status in ("完成", "异常", "跳过")
        ]
        if not users:
            return
        rows = [f"{user.name}：{user.info.result}" for user in users]
        script_name = self.script_info.name or "OK 管家"
        title = f"{script_name} 代理结果报告"
        report = TaskResultReport(
            start_time=self.started_at.strftime(_TIME_FORMAT),
            end_time=datetime.now().strftime(_TIME_FORMAT),
            completed_count=sum(user.status == "完成" for user in users),
            uncompleted_count=sum(user.status == "异常" for user in users),
            result="\n\n".join(rows),
            template_fields={"title": title, "script_name": script_name},
        )
        try:
            await Notify.push_proxy_result(
                title=title,
                report=report,
                task_info=self.task_info,
            )
        except Exception as error:  # noqa: BLE001 - 通知失败只记录，不影响任务与历史结果
            logger.warning(f"OK 管家代理结果通知提交失败：{error}")
