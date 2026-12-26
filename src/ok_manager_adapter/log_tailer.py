"""增量读取 OK-Manager 在 logs/*.log 下追加的原生日志。"""

from __future__ import annotations

from pathlib import Path


class NativeLogTailer:
    """记录启动前偏移，只返回启动后新写入的完整行。

    - 只扫描 ``logs/*.log``，跳过画面帧率刷屏的 child-session-*.log；
    - 文件被截断/轮转（当前大小小于偏移）时自动从头读取；
    - 不完整行暂存在内存，等下一次写入换行后再输出。
    """

    def __init__(self, logs_dir: Path, *, skip_prefixes: tuple[str, ...] = ("child-session-",)) -> None:
        self.logs_dir = logs_dir
        self.skip_prefixes = skip_prefixes
        self._offsets: dict[Path, int] = {}
        self._buffers: dict[Path, bytes] = {}
        if logs_dir.is_dir():
            for path in sorted(logs_dir.glob("*.log")):
                if path.name.startswith(skip_prefixes):
                    continue
                try:
                    self._offsets[path] = path.stat().st_size
                except OSError:
                    continue

    def _eligible_files(self) -> list[Path]:
        if not self.logs_dir.is_dir():
            return []
        return [
            path
            for path in sorted(self.logs_dir.glob("*.log"))
            if not path.name.startswith(self.skip_prefixes)
        ]

    def read_new(self) -> list[str]:
        """返回上次 read_new/flush 之后新出现的完整行（带来源前缀）。"""

        lines: list[str] = []
        for path in self._eligible_files():
            try:
                size = path.stat().st_size
            except OSError:
                continue
            offset = self._offsets.get(path, 0)
            if size < offset:  # 轮转/截断
                offset = 0
                self._buffers.pop(path, None)
            if size == offset and path not in self._buffers:
                continue
            try:
                with path.open("rb") as stream:
                    stream.seek(offset)
                    chunk = stream.read(max(0, size - offset))
            except OSError:
                continue
            self._offsets[path] = offset + len(chunk)
            data = self._buffers.pop(path, b"") + chunk
            parts = data.split(b"\n")
            self._buffers[path] = parts.pop()  # 最后一段可能还没写完
            for raw in parts:
                text = raw.decode("utf-8", errors="replace").rstrip("\r")
                if text.strip():
                    lines.append(f"[OK管家/{path.stem}] {text}")
        return lines

    def flush(self) -> list[str]:
        """任务结束时把最后一次轮询之后新增的内容和没有换行结尾的残留行一起输出。"""

        # 必须先读新增字节：先 pop 旧缓冲会把跨轮询的半行拆成两条，也会丢掉最后一段未换行尾行。
        lines = self.read_new()
        for path in sorted(self._buffers):
            raw = self._buffers.pop(path)
            text = raw.decode("utf-8", errors="replace").rstrip("\r")
            if text.strip():
                lines.append(f"[OK管家/{path.stem}] {text}")
        return lines
