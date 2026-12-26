"""只读扫描 OK-Manager 能选择的模拟器实例（MuMu / 雷电），口径对齐其 EmulatorManagerService。

只做两件事：从 Windows 卸载注册表定位官方管理器 exe；调用管理器自身的只读查询命令
（MuMuManager ``info -v all`` / ldconsole ``list2``）列出实例。不启动、不关闭、不改任何
模拟器配置，也不调用 shell。Windows 之外直接返回空列表，方便在别的平台跑单测。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

_UNINSTALL_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
_QUERY_TIMEOUT_SECONDS = 6.0
_CACHE_TTL_SECONDS = 10.0
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"at": 0.0, "instances": []}

# 与 OK-Manager 0.1.63 EmulatorDiscoveryService.Brands 保持一致；只有 MuMu / 雷电能列出实例。
_BRANDS: tuple[dict[str, Any], ...] = (
    {
        "type": "MuMu",
        "brand": "MuMu模拟器",
        "executables": ("MuMuManager.exe", "MuMuPlayer.exe"),
        "keywords": ("MuMu Player", "MuMuPlayer", "Netease MuMu", "MuMu模拟器", "YXArkNights", "YXReverse1999"),
        "parent_levels": 2,
    },
    {
        "type": "LDPlayer",
        "brand": "雷电模拟器",
        "executables": ("ldconsole.exe", "dnconsole.exe", "LDPlayer.exe", "dnplayer.exe"),
        "keywords": ("LDPlayer", "雷电模拟器", "leidian", "XuanZhi LDPlayer"),
        "parent_levels": 2,
    },
)
_MUMU_RELATIVE_PATTERNS: tuple[tuple[str, ...], ...] = (
    ("MuMuManager.exe",),
    ("nx_main", "MuMuManager.exe"),
    ("shell", "MuMuManager.exe"),
)
_CMDLINE_PATH_RE = re.compile(
    r"""([A-Za-z]:[/\\](?:[^/\\:*?"<>|\r\n]+[/\\])*[^/\\:*?"<>|\r\n]+\.(?:exe|cmd|bat|lnk|msi))(?:,\d+)?""",
    re.IGNORECASE,
)
_ICON_INDEX_RE = re.compile(r",\d+\s*$")
_LEADING_QUOTED_RE = re.compile(r'^\s*"([^"]+)"')


def _clean_display_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _strip_icon_index(path: str) -> str:
    return _ICON_INDEX_RE.sub("", path).strip()


def _normalize_fs_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip().strip("\"'")
    if text.startswith("\\??\\"):
        text = text[4:]
        if text.lower().startswith("unc\\"):
            text = "\\\\" + text[4:].lstrip("\\")
    if text.startswith("\\\\?\\") and len(text) >= 7 and text[5] == ":":
        text = text[4:]
    prefix = "\\SystemRoot"
    if text.lower().startswith(prefix.lower()) and (len(text) == len(prefix) or text[len(prefix)] in "\\/"):
        root = (os.environ.get("SystemRoot") or r"C:\Windows").rstrip("\\/")
        text = root + text[len(prefix):]
    return text.strip()


def _extract_path_from_command(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip()
    quoted = _LEADING_QUOTED_RE.match(text)
    if quoted:
        return _strip_icon_index(quoted.group(1).strip())
    match = _CMDLINE_PATH_RE.search(text)
    if match:
        return _strip_icon_index(match.group(1).strip())
    # 未加引号且路径带空格：逐个扩展，直到命中的真实文件。
    parts = text.split()
    if not parts:
        return ""
    first = _strip_icon_index(parts[0])
    if not re.match(r"^[A-Za-z]:[/\\]", first):
        return _strip_icon_index(text.split(" ", 1)[0].strip())
    if os.path.exists(first):
        return first
    candidate = first
    for part in parts[1:]:
        if part.startswith(("/", "-")):
            break
        trial = _strip_icon_index(f"{candidate} {part}")
        if os.path.exists(trial):
            return trial
        candidate = f"{candidate} {part}"
    final = _strip_icon_index(candidate)
    return final if os.path.exists(final) else ""


def _find_mumu_manager(base_dir: str) -> str:
    bases: list[str] = []
    current = base_dir
    for _ in range(3):
        if current and current not in bases:
            bases.append(current)
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        current = parent
    for directory in bases:
        for pattern in _MUMU_RELATIVE_PATTERNS:
            candidate = os.path.join(directory, *pattern)
            if os.path.isfile(candidate):
                return candidate
    return ""


def _find_manager_near_base(base_dir: str, primary_names: tuple[str, ...], max_parent_levels: int) -> str:
    current = base_dir
    for _ in range(max_parent_levels + 1):
        for name in primary_names:
            candidate = os.path.join(current, name)
            if os.path.isfile(candidate):
                return candidate
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        current = parent
    return ""


def _resolve_candidate_to_manager(raw_path: str, brand: dict[str, Any]) -> str:
    normalized = _normalize_fs_path(raw_path)
    if not normalized:
        return ""
    is_file = os.path.isfile(normalized)
    is_dir = not is_file and os.path.isdir(normalized)
    if not is_file and not is_dir:
        return ""
    primary = ("ldconsole.exe", "dnconsole.exe") if brand["type"] == "LDPlayer" else (brand["executables"][0],)
    if is_file and os.path.basename(normalized).lower() in {name.lower() for name in primary}:
        return normalized
    base_dir = os.path.dirname(normalized) if is_file else normalized
    if not base_dir:
        return ""
    if brand["type"] == "MuMu":
        return _find_mumu_manager(base_dir)
    return _find_manager_near_base(base_dir, primary, int(brand["parent_levels"]))


def _discover_emulators() -> list[dict[str, str]]:
    """从卸载注册表定位模拟器管理器（只读）。"""

    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:  # pragma: no cover - 仅 Windows 可达
        return []

    candidates: dict[str, list[str]] = {}
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                root = winreg.OpenKey(hive, _UNINSTALL_SUBKEY, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with root:
                try:
                    subkey_count = winreg.QueryInfoKey(root)[0]
                except OSError:
                    continue
                for index in range(subkey_count):
                    try:
                        name = winreg.EnumKey(root, index)
                        sub = winreg.OpenKey(root, name, 0, winreg.KEY_READ | view)
                    except OSError:
                        continue
                    with sub:
                        try:
                            display_name, _ = winreg.QueryValueEx(sub, "DisplayName")
                        except OSError:
                            continue
                        if not isinstance(display_name, str) or not display_name.strip():
                            continue
                        extracted: list[str] = []
                        for value_name in ("UninstallString", "DisplayIcon", "InstallLocation"):
                            try:
                                raw, _ = winreg.QueryValueEx(sub, value_name)
                            except OSError:
                                continue
                            if not isinstance(raw, str) or not raw.strip():
                                continue
                            if value_name == "InstallLocation":
                                path = raw.strip().strip("\"'")
                            else:
                                path = _extract_path_from_command(raw)
                            if path and path not in extracted:
                                extracted.append(path)
                        if not extracted:
                            continue
                        for brand in _BRANDS:
                            keywords = brand["keywords"]
                            if not any(kw and kw.lower() in display_name.lower() for kw in keywords):
                                continue
                            bucket = candidates.setdefault(brand["type"], [])
                            for path in extracted:
                                if path not in bucket:
                                    bucket.append(path)

    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for brand in _BRANDS:
        for raw in candidates.get(brand["type"], []):
            manager = _resolve_candidate_to_manager(raw, brand)
            if not manager:
                continue
            try:
                full = os.path.normpath(os.path.abspath(manager))
            except OSError:
                continue
            key = full.lower()
            if key in seen:
                continue
            seen.add(key)
            results.append({"id": key, "type": brand["type"], "brand": brand["brand"], "manager_path": full})
    return results


def _decode_output(data: bytes | None) -> str:
    if not data:
        return ""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _run_manager(manager_path: str, args: list[str]) -> tuple[int, str]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW：不弹出控制台窗口
    completed = subprocess.run(
        [manager_path, *args],
        cwd=os.path.dirname(manager_path) or None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=_QUERY_TIMEOUT_SECONDS,
        check=False,
        **kwargs,
    )
    return int(completed.returncode), _decode_output(completed.stdout)


def _extract_json_documents(text: str) -> list[Any]:
    decoder = json.JSONDecoder()
    documents: list[Any] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char not in "{[":
            index += 1
            continue
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            index += 1
            continue
        documents.append(value)
        index = max(end, index + 1)
    return documents


def _string_or_number(obj: dict[str, Any], name: str) -> str | None:
    if name not in obj:
        return None
    value = obj.get(name)
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _truthy_json(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1"}
    return False


def _mumu_entries(document: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if isinstance(document, dict):
        if "index" in document and "name" in document:
            return [document]
        for value in document.values():
            if isinstance(value, dict) and "index" in value and "name" in value:
                entries.append(value)
    elif isinstance(document, list):
        for value in document:
            if isinstance(value, dict) and "index" in value and "name" in value:
                entries.append(value)
    return entries


def parse_mumu_instances(emulator: dict[str, str], raw_output: str) -> list[dict[str, Any]]:
    """解析 MuMuManager ``info -v all`` 输出（容忍前面夹带日志行的 JSON）。"""

    for document in _extract_json_documents(raw_output):
        entries = _mumu_entries(document)
        if not entries:
            continue
        instances: list[dict[str, Any]] = []
        for entry in entries:
            index = _string_or_number(entry, "index") or "0"
            name = (_string_or_number(entry, "name") or "").strip() or f"MuMu #{index}"
            has_android = "is_android_started" in entry
            has_process = "is_process_started" in entry
            if has_android and _truthy_json(entry.get("is_android_started")):
                status = "online"
            elif has_process and _truthy_json(entry.get("is_process_started")):
                status = "starting"
            elif has_android or has_process:
                status = "offline"
            else:
                status = "unknown"
            host = _string_or_number(entry, "adb_host_ip") or _string_or_number(entry, "adb_host") or ""
            port = _string_or_number(entry, "adb_port") or ""
            inferred = not host.strip() or not port.strip() or port.strip() == "0"
            if inferred:
                try:
                    adb_address = f"127.0.0.1:{5555 + int(index) * 2}"
                except ValueError:
                    adb_address = "未知"
            else:
                adb_address = f"{host.strip()}:{port.strip()}"
            brand = emulator["brand"]
            instances.append(
                {
                    "key": f"{emulator['id']}::{index}",
                    "emulator_id": emulator["id"],
                    "type": "MuMu",
                    "brand": brand,
                    "index": index,
                    "name": name,
                    "label": f"{brand} #{index}（{name}）",
                    "short_label": f"{brand} #{index}",
                    "adb_address": adb_address,
                    "adb_inferred": inferred,
                    "status": status,
                    "manager_path": emulator["manager_path"],
                }
            )
        instances.sort(key=lambda item: (int(item["index"]) if str(item["index"]).isdigit() else 2**31, item["index"]))
        return instances
    return []


def parse_ldplayer_instances(emulator: dict[str, str], raw_output: str) -> list[dict[str, Any]]:
    """解析 ldconsole ``list2`` 的 CSV 行。"""

    instances: list[dict[str, Any]] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 10:
            continue
        try:
            idx = int(parts[0].strip())
        except ValueError:
            continue
        title = parts[1].strip()
        try:
            in_android = int(parts[4].strip())
        except ValueError:
            in_android = -1
        status = {1: "online", 2: "starting", 0: "offline"}.get(in_android, "unknown")
        brand = emulator["brand"]
        name = title or f"{brand} #{idx}"
        instances.append(
            {
                "key": f"{emulator['id']}::{idx}",
                "emulator_id": emulator["id"],
                "type": "LDPlayer",
                "brand": brand,
                "index": str(idx),
                "name": name,
                "label": f"{brand} #{idx}（{name}）",
                "short_label": f"{brand} #{idx}",
                "adb_address": f"emulator-{5554 + idx * 2}",
                "adb_inferred": False,
                "status": status,
                "manager_path": emulator["manager_path"],
            }
        )
    instances.sort(key=lambda item: int(item["index"]))
    return instances


def scan_emulator_instances(force: bool = False) -> list[dict[str, Any]]:
    """返回当前可选的模拟器实例列表；结果短暂缓存，任何单个管理器失败只跳过它。"""

    with _CACHE_LOCK:
        now = time.monotonic()
        if not force and now - float(_CACHE.get("at") or 0.0) < _CACHE_TTL_SECONDS:
            return [dict(item) for item in _CACHE.get("instances", [])]
        collected: list[dict[str, Any]] = []
        for emulator in _discover_emulators():
            try:
                if emulator["type"] == "MuMu":
                    code, output = _run_manager(emulator["manager_path"], ["info", "-v", "all"])
                    if code != 0:
                        _LOGGER.debug("MuMuManager info failed (%s): %s", code, output[:200])
                        continue
                    instances = parse_mumu_instances(emulator, output)
                elif emulator["type"] == "LDPlayer":
                    code, output = _run_manager(emulator["manager_path"], ["list2"])
                    if code != 0:
                        _LOGGER.debug("ldconsole list2 failed (%s): %s", code, output[:200])
                        continue
                    instances = parse_ldplayer_instances(emulator, output)
                else:  # pragma: no cover - _BRANDS 目前只有两类
                    continue
            except Exception as error:  # noqa: BLE001 - 单个模拟器失败不能拖垮状态接口
                _LOGGER.debug("emulator scan failed for %s: %s", emulator.get("manager_path"), error)
                continue
            collected.extend(instances)
        _CACHE["at"] = time.monotonic()
        _CACHE["instances"] = collected
        return [dict(item) for item in collected]


__all__ = [
    "parse_ldplayer_instances",
    "parse_mumu_instances",
    "scan_emulator_instances",
]
