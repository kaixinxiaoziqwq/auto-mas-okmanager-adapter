"""解析 OK-Manager 的 logs/reports/history.json。

字段读取故意兼容 PascalCase/camelCase，并同时接受数组与常见包装键；
但语义判定保持严格：只把本轮新增、StartedAt 不早于启动前、且 IsQueueRun
为真的条目当作本次整条队列结果。解析失败抛 HistoryFormatError，由调用方
决定是短暂重试还是报错。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

OUTCOMES = ("succeeded", "partial_failed", "failed", "cancelled", "skipped")
_OUTCOME_LABELS = {
    "succeeded": "成功",
    "partial_failed": "部分失败",
    "failed": "失败",
    "cancelled": "被取消",
    "skipped": "跳过",
}


class HistoryFormatError(ValueError):
    """history.json 无法读取或结构不符合预期。"""


@dataclass(frozen=True)
class HistoryItem:
    script_name: str
    task_name: str
    status: str
    exit_code: int | None
    error_message: str
    report_path: str


@dataclass(frozen=True)
class RunHistoryEntry:
    entry_id: str
    is_queue_run: bool
    started_at: datetime | None
    outcome: str
    summary: str
    items: tuple[HistoryItem, ...]
    raw: dict[str, Any]


@dataclass(frozen=True)
class HistorySnapshot:
    entries: tuple[RunHistoryEntry, ...]
    ids: frozenset[str]


def _get(obj: dict[str, Any], *names: str, default: Any = None) -> Any:
    """按精确名、忽略大小写、忽略下划线的顺序取值。"""

    for name in names:
        if name in obj:
            return obj[name]
    lowered = {str(key).replace("_", "").lower(): value for key, value in obj.items()}
    for name in names:
        key = name.replace("_", "").lower()
        if key in lowered:
            return lowered[key]
    return default


def _normalize_outcome(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return "unknown"
    if isinstance(value, (int, float)):
        # RunHistoryOutcome 的默认 System.Text.Json 枚举顺序推断；若上游显式写字符串则走下面分支。
        return {
            0: "succeeded",
            1: "partial_failed",
            2: "failed",
            3: "cancelled",
            4: "skipped",
        }.get(int(value), "unknown")
    text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    compact = text.replace("_", "")
    aliases = {
        "succeeded": "succeeded",
        "success": "succeeded",
        "ok": "succeeded",
        "complete": "succeeded",
        "completed": "succeeded",
        "partialfailed": "partial_failed",
        "partiallyfailed": "partial_failed",
        "failed": "failed",
        "fail": "failed",
        "error": "failed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
        "cancelledbyuser": "cancelled",
        "canceledbyuser": "cancelled",
        "skipped": "skipped",
        "skip": "skipped",
        "skippedbyuser": "skipped",
    }
    return aliases.get(compact, aliases.get(text, "unknown"))


def _parse_time(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1e12:  # milliseconds
            seconds /= 1000
        elif seconds > 1e9:
            pass
        else:  # .NET ticks-ish numeric; too large/small to be a normal epoch
            return None
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        result = datetime.fromisoformat(text)
    except ValueError:
        return None
    if result.tzinfo is None:
        result = result.astimezone()  # 无时区标记时按本机时间解释
    return result.astimezone(timezone.utc)


def _parse_item(raw: Any) -> HistoryItem | None:
    if not isinstance(raw, dict):
        return None
    status_value = _get(raw, "Status", "Outcome", "Result", "State")
    exit_code_value = _get(raw, "ExitCode", "ExitCodeOrNull")
    exit_code: int | None
    try:
        exit_code = int(exit_code_value) if exit_code_value is not None else None
    except (TypeError, ValueError):
        exit_code = None
    status = _normalize_outcome(status_value)
    if status == "unknown" and exit_code is not None:
        status = "succeeded" if exit_code == 0 else "failed"
    return HistoryItem(
        script_name=str(_get(raw, "ScriptName", "Name", default="") or ""),
        task_name=str(_get(raw, "TaskName", "Task", default="") or ""),
        status=status,
        exit_code=exit_code,
        error_message=str(_get(raw, "ErrorMessage", "Error", default="") or ""),
        report_path=str(_get(raw, "ReportPath", "Report", default="") or ""),
    )


def _entry_id(raw: dict[str, Any]) -> str:
    value = _get(raw, "Id", "ID", "Guid", "Uid")
    if value is not None and str(value).strip():
        return str(value)
    canonical = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "synthetic:" + hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def _parse_entry(raw: Any) -> RunHistoryEntry | None:
    if not isinstance(raw, dict):
        return None
    items_raw = _get(raw, "Items", "Runs", "Children", default=[])
    items: list[HistoryItem] = []
    if isinstance(items_raw, list):
        for item_raw in items_raw:
            item = _parse_item(item_raw)
            if item is not None:
                items.append(item)
    is_queue_value = _get(raw, "IsQueueRun", "IsQueue", default=False)
    is_queue = is_queue_value if isinstance(is_queue_value, bool) else str(is_queue_value).strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return RunHistoryEntry(
        entry_id=_entry_id(raw),
        is_queue_run=is_queue,
        started_at=_parse_time(_get(raw, "StartedAt", "Started", "Timestamp")),
        outcome=_normalize_outcome(_get(raw, "Outcome", "Result", "Status")),
        summary=str(_get(raw, "Summary", "Message", default="") or ""),
        items=tuple(items),
        raw=raw,
    )


def parse_history(payload: Any) -> HistorySnapshot:
    if isinstance(payload, list):
        raw_entries = payload
    elif isinstance(payload, dict):
        raw_entries = None
        for key in ("Entries", "entries", "Runs", "runs", "History", "history", "Items", "items", "Records", "records"):
            value = payload.get(key)
            if isinstance(value, list):
                raw_entries = value
                break
        if raw_entries is None:
            if any(k in payload for k in ("Id", "id", "Outcome", "outcome", "IsQueueRun", "isQueueRun")):
                raw_entries = [payload]
            else:
                raise HistoryFormatError("history.json 根对象里没有可识别的记录数组")
    else:
        raise HistoryFormatError("history.json 根节点不是数组或对象")
    entries = tuple(entry for raw in raw_entries if (entry := _parse_entry(raw)) is not None)
    return HistorySnapshot(entries=entries, ids=frozenset(entry.entry_id for entry in entries))


def read_history(path: Path) -> HistorySnapshot:
    """读取历史文件；不存在视为空库，半写入/坏 JSON 抛 HistoryFormatError。"""

    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return HistorySnapshot(entries=(), ids=frozenset())
    except UnicodeDecodeError as error:
        # 半写入的多字节中文可能只写出前几个字节；视作暂时不完整的历史，让 runner 继续重试。
        raise HistoryFormatError(f"{path} 含有写到一半的 UTF-8 字符（可能正在写入）：{error}") from error
    except OSError as error:
        raise HistoryFormatError(f"无法读取 {path}：{error}") from error
    if not raw_text.strip():
        raise HistoryFormatError(f"{path} 当前是空文件（可能正在写入）")
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as error:
        raise HistoryFormatError(f"{path} 不是完整 JSON（可能正在写入）：{error}") from error
    return parse_history(payload)


def find_new_queue_entry(
    before: HistorySnapshot,
    after: HistorySnapshot,
    launch_time: datetime,
    *,
    tolerance_seconds: float = 10.0,
) -> RunHistoryEntry | None:
    """寻找启动之后新增、属于本轮整条队列的记录。"""

    lower = launch_time.astimezone(timezone.utc) - timedelta(seconds=tolerance_seconds)
    # 缺少或无法解析 StartedAt 的新条目没有本轮关联证据，不能单凭空时间或合并进文件的旧记录判成功；继续等待。
    candidates = [
        entry
        for entry in after.entries
        if entry.entry_id not in before.ids
        and entry.is_queue_run
        and entry.started_at is not None
        and entry.started_at >= lower
    ]
    if not candidates:
        return None
    # 新产生的条目理论上唯一；若历史文件被手工合并多条，取最早开始的本轮候选。
    candidates.sort(key=lambda entry: entry.started_at or datetime.max.replace(tzinfo=timezone.utc))
    return candidates[0]


def _truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_entry(entry: RunHistoryEntry) -> str:
    """把 RunHistoryEntry 压成适合 MAS 节点原因/通知的短摘要。"""

    parts = [f"OK 管家整队列：{_OUTCOME_LABELS.get(entry.outcome, entry.outcome)}"]
    if entry.summary:
        parts.append(_truncate(entry.summary, 300))
    if entry.items:
        succeeded = sum(item.status == "succeeded" for item in entry.items)
        parts.append(f"项目 {succeeded}/{len(entry.items)} 成功")
        failed_items = [
            item
            for item in entry.items
            if item.status not in ("succeeded", "skipped")
            or (item.exit_code is not None and item.exit_code != 0)
            or item.error_message
        ]
        for item in failed_items[:8]:
            label = item.script_name or item.task_name or "未命名项目"
            detail = f"{label}"
            if item.exit_code is not None:
                detail += f"（退出码 {item.exit_code}）"
            if item.error_message:
                detail += f"：{_truncate(item.error_message, 160)}"
            parts.append(detail)
        if len(failed_items) > 8:
            parts.append(f"另有 {len(failed_items) - 8} 个失败项目未展开")
    return _truncate("\n".join(parts), 2000)
