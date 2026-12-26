import json
from datetime import datetime, timedelta, timezone

import pytest

from ok_manager_adapter.monitor import (
    HistoryFormatError,
    find_new_queue_entry,
    format_entry,
    parse_history,
    read_history,
)


def _entry(**overrides):
    entry = {
        "Id": "run-1",
        "IsQueueRun": True,
        "StartedAt": "2026-12-25T10:00:00+08:00",
        "Outcome": "Succeeded",
        "Summary": "全部完成",
        "Items": [
            {"ScriptName": "游戏甲", "ExitCode": 0, "ErrorMessage": "", "ReportPath": "a.html"}
        ],
    }
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Succeeded", "succeeded"),
        ("PartialFailed", "partial_failed"),
        ("Failed", "failed"),
        ("Cancelled", "cancelled"),
        ("partial_failed", "partial_failed"),
        ("canceled", "cancelled"),
    ],
)
def test_parse_four_outcomes(raw, expected):
    snapshot = parse_history([_entry(Outcome=raw)])
    assert snapshot.entries[0].outcome == expected


def test_parse_camel_case_and_wrapper_payload():
    payload = {"entries": [{"id": "x", "isQueueRun": True, "startedAt": "2026-12-25T02:00:00Z", "outcome": "succeeded"}]}
    snapshot = parse_history(payload)
    assert snapshot.ids == {"x"}
    assert snapshot.entries[0].is_queue_run
    assert snapshot.entries[0].started_at == datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)


def test_parse_numeric_outcome_order():
    assert parse_history([_entry(Outcome=1)]).entries[0].outcome == "partial_failed"
    assert parse_history([_entry(Outcome=3)]).entries[0].outcome == "cancelled"


def test_missing_id_synthesizes_stable_id():
    raw = _entry()
    raw.pop("Id")
    first = parse_history([raw]).ids
    second = parse_history([raw]).ids
    assert len(first) == 1
    assert first == second
    assert next(iter(first)).startswith("synthetic:")


def test_read_history_missing_is_empty(tmp_path):
    snapshot = read_history(tmp_path / "missing.json")
    assert snapshot.entries == ()
    assert snapshot.ids == frozenset()


@pytest.mark.parametrize("content", ["", '{"Entries": [', "null", '{"foo": 1}'])
def test_read_history_rejects_empty_or_malformed(tmp_path, content):
    path = tmp_path / "history.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(HistoryFormatError):
        read_history(path)


def test_find_new_entry_requires_new_id_queue_flag_and_recent_start():
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    before = parse_history([_entry(Id="old", IsQueueRun=True)])
    # 旧条目、非队列条目、启动前开始但新写入的长跑队列都不算本轮
    after = parse_history(
        [
            _entry(Id="old", IsQueueRun=True),
            _entry(Id="single", IsQueueRun=False),
            _entry(Id="stale", IsQueueRun=True, StartedAt="2026-12-25T01:00:00Z"),
        ]
    )
    assert find_new_queue_entry(before, after, launch) is None

    fresh = parse_history([*after.entries, _entry(Id="new", IsQueueRun=True, StartedAt="2026-12-25T10:00:00+08:00")])
    found = find_new_queue_entry(before, fresh, launch)
    assert found is not None and found.entry_id == "new"


def test_start_time_tolerance_handles_clock_skew():
    launch = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    before = parse_history([])
    # 5 秒早于 launch，仍在 10 秒容差内
    after = parse_history([_entry(Id="new", StartedAt="2026-12-25T01:59:55Z")])
    assert find_new_queue_entry(before, after, launch, tolerance_seconds=10) is not None


def test_format_entry_partial_failed_details():
    entry = parse_history(
        [
            _entry(
                Outcome="PartialFailed",
                Summary="部分失败",
                Items=[
                    {"ScriptName": "游戏甲", "ExitCode": 0, "ErrorMessage": ""},
                    {"ScriptName": "游戏乙", "ExitCode": 3, "ErrorMessage": "登录失败\n请重试"},
                ],
            )
        ]
    ).entries[0]
    text = format_entry(entry)
    assert "部分失败" in text
    assert "1/2 成功" in text
    assert "游戏乙" in text and "退出码 3" in text and "登录失败 请重试" in text


def test_writer_style_mixed_case_object_roundtrip(tmp_path):
    # 模拟 PascalCase 根对象 + Records 包装，验证读取不依赖特定写法
    path = tmp_path / "history.json"
    path.write_text(json.dumps({"Version": 1, "Records": [_entry()]}), encoding="utf-8")
    assert read_history(path).ids == {"run-1"}
