"""注册 OK 脚本管家（OK-Manager）整队列桥接专项。"""

import asyncio

from fastapi import Request

from auto_mas_core import Config, Plugin, ScriptAdapterPlugin, ScriptTypeDecl, TaskMode, plugin_route

from .config import OkManagerScriptEntry, OkManagerUserEntry
from .discovery import (
    DiscoveryError,
    discover_projects,
    has_any_projects,
    read_state,
    resolve_manager,
)
from .project_control import (
    FORCED_CHILD_SESSION_BLOCKED_TASKS,
    ProjectControlError,
    child_session_guard_status,
    list_project_modules,
    reorder_projects,
    update_project,
)
from .emulator_scan import scan_emulator_instances
from .quick_control import QUICK_CONTROLLER, QuickControlError
from .workers import OkManagerExpander, is_ok_manager_running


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

    @plugin_route("/status", methods=["GET"])
    async def manager_status(self, request: Request) -> dict[str, object]:
        """供自定义托管面板只读探测 OK 管家目录、项目与进程状态（不修改任何文件）。"""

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
        # 模拟器列表用于混合项目（MAA / M9A 等）的「运行目标」勾选；只读查询官方管理器并短暂缓存。
        # 放到线程里避免 MuMuManager/ldconsole 查询阻塞事件循环。
        emulators = await asyncio.to_thread(scan_emulator_instances)
        return {
            "ok": True,
            "root": str(manager.root),
            "executable": manager.executable.name,
            "history_exists": manager.history_path.is_file(),
            "running": running,
            "has_projects": has_any_projects(manager.root, state),
            "child_session": child_session_guard_status(state),
            "forced_child_session_blocked_tasks": list(FORCED_CHILD_SESSION_BLOCKED_TASKS),
            "quick": QUICK_CONTROLLER.status_for(manager.root),
            "modules": list_project_modules(manager.root, state, locale, emulators=emulators),
            "projects": [
                {
                    "id": project.project_id,
                    "name": project.name,
                    "installed": project.installed,
                    "queued": project.queued,
                }
                for project in projects
            ],
        }

    @plugin_route("/control", methods=["POST"])
    async def manager_control(self, request: Request) -> dict[str, object]:
        """面板内由 MAS 启动/停止一轮 OK-Manager 整队列（需有效面板激活头，只认托管配置里的目录）。"""

        provider = request.headers.get("x-plugin-ui-provider", "")
        activation = request.headers.get("x-plugin-ui-activation", "")
        if (
            provider != "ok_manager"
            or not activation
            or Plugin.validate_frontend_activation("ok_manager", activation) is None
        ):
            return {"ok": False, "code": 403, "message": "面板控制请求未授权或已过期，请重新打开托管页面"}
        try:
            body = await request.json()
        except Exception:
            return {"ok": False, "message": "控制请求格式无效"}
        if not isinstance(body, dict):
            return {"ok": False, "message": "控制请求格式无效"}
        action = str(body.get("action") or "")
        script_id = str(body.get("scriptId") or "")
        locale = str(body.get("locale") or request.query_params.get("locale") or "")
        try:
            script = Config.ScriptConfig[script_id]
        except Exception:
            return {"ok": False, "message": "找不到对应的 OK 管家托管配置"}
        run = getattr(script, "Run", None) or getattr(script, "run", None)
        try:
            manager = resolve_manager(
                getattr(run, "ok_manager_dir", None),
                str(getattr(run, "exe_name", "") or ""),
            )
        except DiscoveryError as error:
            return {"ok": False, "message": str(error)}

        if action == "start_queue":
            if QUICK_CONTROLLER.status_for(manager.root).get("running"):
                return {"ok": False, "message": "已有一轮由 MAS 面板启动的 OK 管家队列正在运行"}
            if await is_ok_manager_running(manager.executable):
                return {
                    "ok": False,
                    "message": "OK 管家正在运行（含托盘实例）；请先在 OK 管家界面/托盘退出，或等待当前由 MAS 启动的队列停止后再试",
                }
            try:
                quick = await QUICK_CONTROLLER.start_queue(
                    manager=manager,
                    run_timeout_minutes=int(getattr(run, "run_timeout_minutes", 240) or 240),
                    poll_interval_seconds=float(getattr(run, "poll_interval_seconds", 2.0) or 2.0),
                )
            except QuickControlError as error:
                return {"ok": False, "message": str(error)}
            return {"ok": True, "quick": quick}
        if action == "stop_queue":
            try:
                quick = await QUICK_CONTROLLER.stop_queue(root=manager.root)
            except QuickControlError as error:
                return {"ok": False, "message": str(error)}
            return {"ok": True, "quick": quick}
        if action == "set_project":
            if QUICK_CONTROLLER.status_for(manager.root).get("running") or await is_ok_manager_running(
                manager.executable
            ):
                return {
                    "ok": False,
                    "message": "OK 管家正在后台运行（含托盘），选项已锁定不能修改；请先完全退出 OK 管家（包括托盘）再保存项目设置",
                }
            project_id = str(body.get("projectId") or "")
            changes = body.get("changes")
            if not project_id:
                return {"ok": False, "message": "缺少项目 ID"}
            try:
                emulators = await asyncio.to_thread(scan_emulator_instances)
                project = update_project(manager.root, project_id, changes, locale, emulators=emulators)
            except ProjectControlError as error:
                return {"ok": False, "message": str(error)}
            return {"ok": True, "project": project}
        if action == "set_project_order":
            if QUICK_CONTROLLER.status_for(manager.root).get("running") or await is_ok_manager_running(
                manager.executable
            ):
                return {
                    "ok": False,
                    "message": "OK 管家正在后台运行（含托盘），选项已锁定不能修改；请先完全退出 OK 管家（包括托盘）再调整脚本顺序",
                }
            order = body.get("order")
            try:
                saved_order = reorder_projects(manager.root, order if isinstance(order, list) else [])
            except ProjectControlError as error:
                return {"ok": False, "message": str(error)}
            return {"ok": True, "order": saved_order}
        return {"ok": False, "message": f"不支持的控制动作：{action}"}
