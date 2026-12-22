"""通用字节大小、传输速率与预估时间格式化工具。"""

from __future__ import annotations


def format_bytes(num_bytes: int | float) -> str:
    """将字节数格式化为易读单位（B / KB / MB / GB / TB）。"""
    size = max(0.0, float(num_bytes))
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    idx = 0
    while size >= 1024.0 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(size)} B"
    if size >= 100:
        return f"{size:.1f} {units[idx]}"
    return f"{size:.2f} {units[idx]}"


def format_speed(bytes_per_sec: float) -> str:
    """将字节/秒格式化为传输速率字符串。"""
    if bytes_per_sec <= 0:
        return "--"
    return f"{format_bytes(bytes_per_sec)}/s"


def format_eta(seconds: float | None) -> str:
    """将预估剩余秒数格式化为友好时长。"""
    if seconds is None or seconds < 0:
        return "计算中..."
    secs = int(round(seconds))
    if secs < 1:
        return "< 1秒"
    hours, rem = divmod(secs, 3600)
    minutes, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"
