from pathlib import Path

from ok_manager_adapter.log_tailer import NativeLogTailer


def _append(path: Path, text: str) -> None:
    with path.open("ab") as stream:
        stream.write(text.encode("utf-8"))


def test_tailer_only_returns_lines_appended_after_start(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    system = logs / "system-20261225.log"
    project = logs / "ok-nte-20261225.log"
    system.write_text("[18:00] 旧系统日志\n", encoding="utf-8")
    project.write_text("[18:00] 旧项目日志\n", encoding="utf-8")
    tailer = NativeLogTailer(logs)
    assert tailer.read_new() == []

    _append(system, "[18:47] OK脚本管家 已启动\n")
    _append(project, "[18:50] TaskExecutor:正在领取奖励\n")
    lines = tailer.read_new()
    assert lines == [
        "[OK管家/ok-nte-20261225] [18:50] TaskExecutor:正在领取奖励",
        "[OK管家/system-20261225] [18:47] OK脚本管家 已启动",
    ]
    assert tailer.read_new() == []
    _append(project, "[18:50] 下一行\n")
    assert tailer.read_new() == ["[OK管家/ok-nte-20261225] [18:50] 下一行"]


def test_tailer_buffers_partial_line_until_newline(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    file = logs / "system-20261225.log"
    file.write_bytes(b"")
    tailer = NativeLogTailer(logs)
    _append(file, "[18:50] half")
    assert tailer.read_new() == []
    _append(file, " line\nnext\n")
    assert tailer.read_new() == [
        "[OK管家/system-20261225] [18:50] half line",
        "[OK管家/system-20261225] next",
    ]


def test_tailer_skips_child_session_noise_and_handles_truncation(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    noise = logs / "child-session-20261225.log"
    noise.write_text("old fps\n", encoding="utf-8")
    system = logs / "system-20261225.log"
    system.write_text("old content that is longer\n", encoding="utf-8")
    tailer = NativeLogTailer(logs)
    _append(noise, "[18:50] fps 30\n")
    assert tailer.read_new() == []

    system.write_text("[18:51] after rotation\n", encoding="utf-8")
    assert tailer.read_new() == ["[OK管家/system-20261225] [18:51] after rotation"]


def test_tailer_flush_returns_trailing_unterminated_line(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    file = logs / "okww-20261225.log"
    file.write_bytes(b"")
    tailer = NativeLogTailer(logs)
    _append(file, "[18:50] tail without newline")
    assert tailer.read_new() == []
    assert tailer.flush() == ["[OK管家/okww-20261225] [18:50] tail without newline"]
    assert tailer.flush() == []
