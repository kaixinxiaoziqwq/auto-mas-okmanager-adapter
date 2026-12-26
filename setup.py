"""发版构建钩子：sdist 归档前清掉 setuptools 自动塞进 src/ 的 egg-info。

宿主插件合规检查会扫描解包后 ``src/`` 下的全部顶层项；``auto_mas_okmanager_adapter.egg-info``
与真正的唯一包 ``ok_manager_adapter`` 并列会被 BASE-S02 判为顶层包不唯一。MANIFEST.in 的 prune
只能清文件，setuptools 仍会重新加入 egg-info/SOURCES.txt 和目录节点，因此必须在发布树阶段整体移除。
"""

from __future__ import annotations

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.sdist import sdist as _sdist


class _CleanSdist(_sdist):
    def make_release_tree(self, base_dir: str, files: list[str]) -> None:
        super().make_release_tree(base_dir, files)
        source_root = Path(base_dir) / "src"
        if not source_root.is_dir():
            return
        for metadata_dir in source_root.glob("*.egg-info"):
            if metadata_dir.is_dir():
                shutil.rmtree(metadata_dir, ignore_errors=True)
            else:
                metadata_dir.unlink(missing_ok=True)
        for cache_dir in source_root.rglob("__pycache__"):
            shutil.rmtree(cache_dir, ignore_errors=True)
        for compiled in source_root.rglob("*.py[co]"):
            compiled.unlink(missing_ok=True)


setup(cmdclass={"sdist": _CleanSdist})
