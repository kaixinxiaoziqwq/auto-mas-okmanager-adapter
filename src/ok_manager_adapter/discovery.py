"""只读发现 OK 脚本管家的目录、项目清单和队列状态。

v1 不修改 state.json，也不替 OK-Manager 决定队列内容；这里的结果只用于
配置校验、诊断与运行前展示。真正的队列调度和完成结果以 OK-Manager 的
history.json 为准。
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class DiscoveryError(ValueError):
    """OK-Manager 安装或状态文件无法读取。"""


# 同一 OK 管家目录的冷启动/写配置必须串行；键用规范化后的绝对路径，避免大小写/相对路径绕过。
_MANAGER_LOCKS: dict[str, asyncio.Lock] = {}


def manager_lock(root: Path) -> asyncio.Lock:
    """返回按 ``manager.root.resolve()`` 共享的目录级互斥锁。"""

    key = os.path.normcase(str(root.resolve()))
    lock = _MANAGER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _MANAGER_LOCKS[key] = lock
    return lock


def any_manager_busy() -> bool:
    """是否有账号任务或配置写回正持有某个 OK 管家目录锁。"""

    return any(lock.locked() for lock in _MANAGER_LOCKS.values())


@dataclass(frozen=True)
class ManagerPaths:
    root: Path
    executable: Path
    state_path: Path
    history_path: Path

    @property
    def reports_dir(self) -> Path:
        return self.history_path.parent


@dataclass(frozen=True)
class OkManagerProject:
    project_id: str
    name: str
    installed: bool
    queued: bool
    local_directory: str
    launch: str
    is_custom: bool = False


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            return json.load(stream)
    except FileNotFoundError as error:
        raise DiscoveryError(f"找不到 OK 管家文件：{path}") from error
    except (OSError, json.JSONDecodeError) as error:
        raise DiscoveryError(f"无法读取 OK 管家文件 {path}：{error}") from error


def read_state(root: Path) -> dict[str, Any]:
    """读取 state.json；结构异常时明确报错，不吞成默认值。"""

    path = root / "state.json"
    data = _read_json(path)
    if not isinstance(data, dict):
        raise DiscoveryError(f"OK 管家状态文件结构无效：{path}")
    return data


def manager_executable(root: Path, exe_name: str = "") -> Path:
    name = (exe_name or "").strip() or "ScriptManager.App.exe"
    try:
        root_resolved = root.resolve()
    except OSError as error:
        raise DiscoveryError(f"无法解析 OK 管家目录：{root}（{error}）") from error
    relative = Path(name)
    # 只允许选择 OK 管家根目录内部的主程序：绝对路径、盘符相对路径和 .. 都拒绝，
    # 软链接也必须在解析后仍位于根目录内，防止 /status 被用来探测或执行目录外程序。
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise DiscoveryError("OK 管家主程序必须位于所选目录内部，不能使用绝对路径或 .. 越界")
    candidate = root_resolved / relative
    try:
        candidate = candidate.resolve()
    except OSError as error:
        raise DiscoveryError(f"无法解析 OK 管家主程序路径：{candidate}（{error}）") from error
    if not candidate.is_relative_to(root_resolved):
        raise DiscoveryError("OK 管家主程序必须位于所选目录内部，不能指向目录外的可执行文件")
    if not candidate.is_file():
        raise DiscoveryError(
            f"找不到 OK 管家主程序：{candidate}；请确认目录与主程序文件名（当前版本通常是 ScriptManager.App.exe）"
        )
    return candidate


def resolve_manager(manager_dir: str | Path, exe_name: str = "") -> ManagerPaths:
    """校验配置并返回只读路径集合。"""

    raw = str(manager_dir or "").strip().strip('"')
    if not raw:
        raise DiscoveryError("请先配置 OK 管家目录（包含 scripts、state.json、logs 的目录）")
    root = Path(raw)
    if not root.is_dir():
        raise DiscoveryError(f"OK 管家目录不存在：{root}")
    root = root.resolve()
    if not (root / "state.json").is_file():
        # 用户常选到解压目录的外层（如 ok-manager-vX-win-x64）；若里面只有一个含
        # state.json 的直接子目录（通常名为 OK-Manager），自动向内一层，不让用户重选。
        children = [
            candidate
            for candidate in sorted(root.iterdir())
            if candidate.is_dir() and (candidate / "state.json").is_file()
        ]
        if len(children) == 1:
            root = children[0].resolve()
        else:
            raise DiscoveryError(
                f"目录里没有 state.json，不是有效的 OK 管家根目录：{root}；"
                "请选择 OK 管家主程序所在目录（通常名为 OK-Manager，里面应有 state.json、scripts、logs）"
            )
    state_path = root / "state.json"
    executable = manager_executable(root, exe_name)
    return ManagerPaths(
        root=root,
        executable=executable,
        state_path=state_path,
        history_path=root / "logs" / "reports" / "history.json",
    )


def _project_id(manifest: dict[str, Any], fallback: str) -> str:
    raw = manifest.get("id") or fallback
    return str(raw)


def discover_projects(root: Path, state: dict[str, Any] | None = None) -> list[OkManagerProject]:
    """读取 scripts/*.json 并叠加 state.json 的安装/队列状态。

    自定义项目不在内置清单里时也会从 state.CustomProjects 列出；其启动细节
    不在 v1 自动拼装，v1 只负责触发 OK-Manager 自己的整条队列。
    """

    if state is None:
        state = read_state(root)
    scripts_state = state.get("Scripts") or {}
    if not isinstance(scripts_state, dict):
        scripts_state = {}
    # AddedProjectIds 只表示“已添加到 OK 管家”，不等于进入队列；队列参与以
    # Scripts[id].QueueTask 非 null 为准（空字符串代表项目默认工作流，同样已入队）。
    queued_ids = {
        str(project_id)
        for project_id, item in scripts_state.items()
        if isinstance(item, dict) and item.get("QueueTask") is not None
    }

    projects: list[OkManagerProject] = []
    seen: set[str] = set()
    scripts_dir = root / "scripts"
    if scripts_dir.is_dir():
        for manifest_path in sorted(scripts_dir.glob("*.json")):
            try:
                manifest = _read_json(manifest_path)
            except DiscoveryError:
                continue
            if not isinstance(manifest, dict):
                continue
            project_id = _project_id(manifest, manifest_path.stem)
            if project_id in seen:
                continue
            seen.add(project_id)
            script_state = scripts_state.get(project_id) or {}
            if not isinstance(script_state, dict):
                script_state = {}
            local_directory = str(script_state.get("LocalDirectory") or "")
            executable = str(manifest.get("executable") or "")
            launch = " ".join(
                part for part in (executable, str(manifest.get("arguments") or "")) if part
            ).strip()
            name = str(manifest.get("name") or project_id)
            projects.append(
                OkManagerProject(
                    project_id=project_id,
                    name=name,
                    installed=project_id in scripts_state,
                    queued=project_id in queued_ids,
                    local_directory=local_directory,
                    launch=launch,
                )
            )

    custom = state.get("CustomProjects") or []
    if isinstance(custom, list):
        for index, item in enumerate(custom):
            if isinstance(item, dict):
                project_id = str(item.get("Id") or item.get("id") or f"custom-{index + 1}")
                name = str(item.get("Name") or item.get("name") or project_id)
            else:
                project_id = f"custom-{index + 1}"
                name = str(item)
            if project_id in seen:
                continue
            seen.add(project_id)
            if not isinstance(item, dict):
                item = {}
            projects.append(
                OkManagerProject(
                    project_id=project_id,
                    name=name,
                    installed=True,
                    queued=(("QueueTask" in item and item.get("QueueTask") is not None)
                            or ("queueTask" in item and item.get("queueTask") is not None))
                    or project_id in queued_ids,
                    local_directory=str(item.get("LocalDirectory") or item.get("directory") or ""),
                    launch=str(item.get("Executable") or item.get("executable") or ""),
                    is_custom=True,
                )
            )
    return projects


def has_any_projects(root: Path, state: dict[str, Any] | None = None) -> bool:
    """是否存在已添加/已识别的原生或自定义项目。"""

    if state is None:
        state = read_state(root)
    scripts_state = state.get("Scripts") or {}
    custom = state.get("CustomProjects") or []
    return bool((isinstance(scripts_state, dict) and scripts_state) or (isinstance(custom, list) and custom))
