"""忽略规则匹配工具（支持通配符文件名与目录名匹配）。"""

from __future__ import annotations

import fnmatch
from typing import Iterable


class IgnoreMatcher:
    """根据用户配置的模式判断相对路径是否应跳过。"""

    def __init__(self, patterns: Iterable[str]) -> None:
        self.dir_patterns: list[str] = []
        self.file_patterns: list[str] = []
        self.path_patterns: list[str] = []

        for raw in patterns:
            p = raw.strip().replace("\\", "/")
            if not p or p.startswith("#"):
                continue
            if p.endswith("/"):
                self.dir_patterns.append(p.rstrip("/"))
            elif "/" in p:
                self.path_patterns.append(p.lstrip("/"))
            else:
                self.file_patterns.append(p)

    def should_ignore_dir(self, rel_dir: str, dir_name: str) -> bool:
        """判断目录是否应跳过遍历。rel_dir 使用 POSIX 分隔符 '/'。"""
        rel_norm = rel_dir.replace("\\", "/").strip("/")
        name_lower = dir_name.lower()
        rel_lower = rel_norm.lower()

        for pat in self.dir_patterns:
            pat_lower = pat.lower()
            if fnmatch.fnmatch(name_lower, pat_lower) or fnmatch.fnmatch(rel_lower, pat_lower):
                return True
        for pat in self.path_patterns:
            if fnmatch.fnmatch(rel_lower, pat.lower()):
                return True
        return False

    def should_ignore_file(self, rel_path: str, file_name: str) -> bool:
        """判断文件是否应忽略。rel_path 使用 POSIX 分隔符 '/'。"""
        rel_norm = rel_path.replace("\\", "/").strip("/")
        name_lower = file_name.lower()
        rel_lower = rel_norm.lower()

        for pat in self.file_patterns:
            if fnmatch.fnmatch(name_lower, pat.lower()):
                return True
        for pat in self.path_patterns:
            if fnmatch.fnmatch(rel_lower, pat.lower()):
                return True
        # 检查父路径段是否命中目录规则
        parts = rel_norm.split("/")[:-1]
        for part in parts:
            part_lower = part.lower()
            for pat in self.dir_patterns:
                if fnmatch.fnmatch(part_lower, pat.lower()):
                    return True
        return False
