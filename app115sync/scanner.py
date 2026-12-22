"""严格只读的本地目录扫描与哈希计算模块。

安全承诺：
- 本模块仅以只读方式遍历目录（os.scandir）、读取文件元数据（os.stat）以及
  以 'rb' 模式读取文件内容计算 SHA1。
- 绝不创建、修改、重命名、移动或删除本地目标文件夹内的任何文件或子目录。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from app115sync.ignore import IgnoreMatcher

SHA1_CHUNK_SIZE = 1024 * 1024  # 1 MiB


@dataclass(frozen=True)
class LocalFileEntry:
    """本地文件只读快照条目。"""

    abs_path: Path
    rel_path: str  # 统一使用 POSIX '/' 分隔符，如 "docs/report.pdf"
    rel_dir: str   # 所在相对目录，根目录为 ""，子目录如 "docs/2026"
    name: str
    size: int
    mtime_ns: int


def scan_local_directory_readonly(
    root_dir: str | Path,
    ignore_matcher: IgnoreMatcher | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> Iterator[LocalFileEntry]:
    """以只读方式递归扫描本地目录，忽略符号链接以防循环遍历。"""
    root = Path(root_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"本地文件夹不存在或无法访问: {root}")

    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        if should_cancel and should_cancel():
            return
        current_dir, rel_dir = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            continue

        subdirs: list[tuple[Path, str]] = []
        for entry in entries:
            if should_cancel and should_cancel():
                return
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child_rel_dir = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                    if ignore_matcher and ignore_matcher.should_ignore_dir(child_rel_dir, entry.name):
                        continue
                    subdirs.append((Path(entry.path), child_rel_dir))
                elif entry.is_file(follow_symlinks=False):
                    rel_path = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                    if ignore_matcher and ignore_matcher.should_ignore_file(rel_path, entry.name):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    yield LocalFileEntry(
                        abs_path=Path(entry.path),
                        rel_path=rel_path,
                        rel_dir=rel_dir,
                        name=entry.name,
                        size=stat.st_size,
                        mtime_ns=stat.st_mtime_ns,
                    )
            except OSError:
                continue

        # 逆序压栈以保证按字典序深度优先遍历
        for item in reversed(subdirs):
            stack.append(item)


def compute_file_sha1_readonly(
    file_path: Path,
    should_cancel: Callable[[], bool] | None = None,
) -> str:
    """以只读二进制模式计算文件大写 SHA1 哈希值。"""
    hasher = hashlib.sha1()
    with open(file_path, "rb") as fp:
        while True:
            if should_cancel and should_cancel():
                raise InterruptedError("计算文件校验已取消")
            chunk = fp.read(SHA1_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().upper()
