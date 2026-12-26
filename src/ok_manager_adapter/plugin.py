"""注册 OK 脚本管家（OK-Manager）整队列桥接专项。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from fastapi import Request

from auto_mas_core import (
    Config,
    Plugin,
    ScriptAdapterPlugin,
    ScriptTypeDecl,
    TaskMode,
    plugin_route,
)

from .config import OkManagerScriptEntry, OkManagerUserEntry
from .discovery import (
    DiscoveryError,
    any_manager_busy,
    discover_projects,
    has_any_projects,
    manager_lock,
    read_state,
    resolve_manager,
)
from .emulator_scan import scan_emulator_instances
from .project_control import (
    FORCED_CHILD_SESSION_BLOCKED_TASKS,
    ProjectControlError,
    child_session_guard_status,
    list_project_modules,
    project_supports_emulator,
    reorder_projects,
    update_project,
)
from .workers import OkManagerExpander, is_ok_manager_running

_UI_UNAUTHORIZED = "面板请求未授权或已过期，请重新打开托管页面"
_CONFIG_LOCKED = (
    "当前 OK 管家托管配置正在使用（运行中或收尾提交中），已锁定不能修改；请等待任务结束"
)
_MANAGER_RUNNING = (
    "OK 管家正在后台运行（含托盘），选项已锁定不能修改；请先完全退出 OK 管家（包括托盘）再保存设置"
)


def _activation_valid(request: Request) -> bool:
    provider = request.headers.get("x-plugin-ui-provider", "")
    activation = request.headers.get("x-plugin-ui-activation", "")
    return (
        provider == "ok_manager"
        and bool(activation)
        and Plugin.validate_frontend_activation("ok_manager", activation) is not None
    )


def _same_root(expected_root: str, actual_root: Path) -> bool:
    try:
        expected = Path(expected_root).resolve()
    except OSError:
        return False
    return os.path.normcase(str(expected)) == os.path.normcase(str(actual_root.resolve()))


class OkManagerPlugin(ScriptAdapterPlugin):
    """v1：唯一执行路径是独占冷启动 OK-Manager 的整条原生队列。"""

    script_type_key = "ok_manager"
    decl = ScriptTypeDecl(
        script_type=OkManagerScriptEntry,
        user_type=OkManagerUserEntry,
        plan_type=None,
        expander_class=OkManagerExpander,
        supported_modes=(TaskMode.AUTO_PROXY,),
    )

    async def teardown_blockers(self) -> list[str]:
        """账号整队列运行或写回 state.json 期间拒绝停用/热重载，避免留下孤儿进程或半写状态。"""

        if any_manager_busy():
            return ["OK 管家整队列正在运行或正在写回配置，请等待本轮任务结束再停用或重载插件"]
        return []

    async def on_disable(self) -> None:
        """面板快捷队列分支已下线；停用后没有插件自持的后台任务或进程需要额外回收。"""

    async def on_teardown(self) -> None:
        """进程退出时宿主会统一收尾任务；插件自身的目录锁随实例释放。"""

    @plugin_route("/status", methods=["GET"])
    async def manager_status(self, request: Request) -> dict[str, object]:
        """供自定义托管面板只读探测 OK 管家目录、项目与进程状态（不修改任何文件）。"""

        if not _activation_valid(request):
            return {"ok": False, "code": 403, "message": _UI_UNAUTHORIZED}
        path = request.query_params.get("path", "")
        exe_name = request.query_params.get("exe_name", "")
        script_id = request.query_params.get("scriptId", "")
        locale = request.query_params.get("locale", "")
        if not path.strip() and script_id:
            try:
                script = Config.ScriptConfig[script_id]
                run = getattr(script, "Run", None) or getattr(script, "run", None)
                path = str(getattr(run, "ok_manager_dir", "") or "")
                if not exe_name:
                    exe_name = str(getattr(run, "exe_name", "") or "")
            except Exception as error:  # noqa: BLE001 - 账号页只读探测
                return {"ok": False, "message": f"读取托管目录失败：{type(error).__name__}: {error}"}
        if not path.strip():
            return {"ok": False, "message": "尚未选择 OK 管家目录"}
        try:
            manager = resolve_manager(path, exe_name)
            state = read_state(manager.root)
            projects = discover_projects(manager.root, state)
            running = await is_ok_manager_running(manager.executable)
        except DiscoveryError as error:
            return {"ok": False, "message": str(error)}
        except Exception as error:  # noqa: BLE001 - 面板探测失败只回报，不影响运行
            return {"ok": False, "message": f"{type(error).__name__}: {error}"}
        # 只有存在 supportsEmulator 项目且需要展示可选实例时才在线程里扫描；其余项目不等待模拟器查询。
        modules = await asyncio.to_thread(list_project_modules, manager.root, state, locale)
        return {
            "ok": True,
            "root": str(manager.root),
            "executable": manager.executable.name,
            "history_exists": manager.history_path.is_file(),
            "running": running,
            "has_projects": has_any_projects(manager.root, state),
            "child_session": child_session_guard_status(state),
            "forced_child_session_blocked_tasks": list(FORCED_CHILD_SESSION_BLOCKED_TASKS),
            "modules": modules,
            "projects": [
                {
                    "id": project.project_id,
                    "name": project.name,
                    "installed": project.installed,
                    "queued": project.queued,
                    "custom": project.is_custom,
                }
                for project in projects
            ],
        }

    @plugin_route("/control", methods=["POST"])
    async def manager_control(self, request: Request) -> dict[str, object]:
        """保存已落盘 OK 管家托管配置的项目设置/顺序（需有效激活头、匹配的托管头与目录校验）。"""

        if not _activation_valid(request):
            return {"ok": False, "code": 403, "message": _UI_UNAUTHORIZED}
        try:
            body = await request.json()
        except Exception:
            return {"ok": False, "message": "控制请求格式无效"}
        if not isinstance(body, dict):
            return {"ok": False, "message": "控制请求格式无效"}
        action = str(body.get("action") or "")
        if action not in ("set_project", "set_project_order"):
            return {"ok": False, "message": f"不支持的控制动作：{action}"}
        script_id = str(body.get("scriptId") or "").strip()
        header_script = str(request.headers.get("x-plugin-ui-script") or "").strip()
        if not script_id or not header_script or header_script.lower() != script_id.lower():
            return {
                "ok": False,
                "code": 403,
                "message": "控制请求与当前打开的托管页面不匹配，请重新打开托管页面",
            }
        locale = str(body.get("locale") or request.query_params.get("locale") or "")
        try:
            script = Config.ScriptConfig[script_id]
        except Exception:
            return {"ok": False, "message": "找不到对应的 OK 管家托管配置"}
        if not isinstance(script, OkManagerScriptEntry):
            return {"ok": False, "code": 403, "message": "当前托管配置不属于 OK 管家，已拒绝控制"}
        if getattr(script, "is_locked", False):
            return {"ok": False, "code": 409, "message": _CONFIG_LOCKED}
        run = getattr(script, "Run", None) or getattr(script, "run", None)
        try:
            manager = resolve_manager(
                getattr(run, "ok_manager_dir", None),
                str(getattr(run, "exe_name", "") or ""),
            )
        except DiscoveryError as error:
            return {"ok": False, "message": str(error)}

        expected_root = str(body.get("expectedRoot") or "").strip()
        if not expected_root:
            return {
                "ok": False,
                "code": 409,
                "message": "缺少页面目录校验信息，请刷新 OK 管家页面后重试",
            }
        if not _same_root(expected_root, manager.root):
            return {
                "ok": False,
                "code": 409,
                "message": "页面显示的 OK 管家目录与已保存的托管配置不一致（草稿可能尚未完成保存），请刷新页面后重试",
            }

        async with manager_lock(manager.root):
            # 等锁期间可能已有任务启动或配置被占用，进锁后重新检查，绝不拿旧快照落盘。
            if getattr(script, "is_locked", False):
                return {"ok": False, "code": 409, "message": _CONFIG_LOCKED}
            if await is_ok_manager_running(manager.executable):
                return {"ok": False, "code": 409, "message": _MANAGER_RUNNING}

            if action == "set_project":
                project_id = str(body.get("projectId") or "")
                changes = body.get("changes")
                if not project_id:
                    return {"ok": False, "message": "缺少项目 ID"}
                emulators: list[dict[str, object]] = []
                if project_supports_emulator(manager.root, project_id):
                    # 仅支持模拟器目标的混合项目才做可能耗时数秒的只读扫描；仍在线程里执行不阻塞事件循环。
                    try:
                        emulators = await asyncio.to_thread(scan_emulator_instances)
                    except Exception:  # noqa: BLE001 - 扫描失败只表现为暂无可选实例，已有选择由 update_project 保留
                        emulators = []
                    # 扫描窗口内宿主可能启动任务、OK 管家可能被手动打开：落盘前再次复查。
                    if getattr(script, "is_locked", False):
                        return {"ok": False, "code": 409, "message": _CONFIG_LOCKED}
                    if await is_ok_manager_running(manager.executable):
                        return {"ok": False, "code": 409, "message": _MANAGER_RUNNING}
                try:
                    project = update_project(
                        manager.root,
                        project_id,
                        changes,
                        locale,
                        emulators=emulators,
                    )
                except ProjectControlError as error:
                    return {"ok": False, "message": str(error)}
                return {"ok": True, "project": project}

            order = body.get("order")
            try:
                saved_order = reorder_projects(manager.root, order if isinstance(order, list) else [])
            except ProjectControlError as error:
                return {"ok": False, "message": str(error)}
            return {"ok": True, "order": saved_order}
