"""轻量级周期任务调度器（纯标准库实现，无额外调度依赖）。"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from app115sync.config import SyncTaskConfig


def compute_next_run_timestamp(task: SyncTaskConfig, now: datetime | None = None) -> float:
    """根据任务的周期设定计算下一次执行时间戳。"""
    current = now or datetime.now()
    if task.schedule_type == "daily":
        try:
            hour_str, minute_str = task.daily_time.strip().split(":")
            hour, minute = int(hour_str), int(minute_str)
            hour = max(0, min(23, hour))
            minute = max(0, min(59, minute))
        except Exception:
            hour, minute = 23, 0

        target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= current:
            target += timedelta(days=1)
        return target.timestamp()

    # 默认按固定分钟间隔
    minutes = max(5, int(task.interval_minutes))
    return (current + timedelta(minutes=minutes)).timestamp()


class TaskScheduler:
    """后台定时检查任务到期并按顺序触发回调的调度器。"""

    def __init__(self, on_trigger: Callable[[str], None]) -> None:
        self._on_trigger = on_trigger
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._next_runs: dict[str, float] = {}
        self._tasks: dict[str, SyncTaskConfig] = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="115syncScheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def sync_tasks(self, tasks: list[SyncTaskConfig]) -> None:
        """根据最新配置刷新调度表（保留未修改周期任务的下次运行时间）。"""
        now_dt = datetime.now()
        with self._lock:
            new_map = {t.id: t for t in tasks}
            # 移除已删除或已禁用的任务
            for old_id in list(self._next_runs.keys()):
                if old_id not in new_map or not new_map[old_id].enabled:
                    self._next_runs.pop(old_id, None)

            for tid, task in new_map.items():
                if not task.enabled:
                    continue
                old_task = self._tasks.get(tid)
                schedule_changed = (
                    old_task is None
                    or old_task.schedule_type != task.schedule_type
                    or old_task.interval_minutes != task.interval_minutes
                    or old_task.daily_time != task.daily_time
                    or not old_task.enabled
                )
                if tid not in self._next_runs or schedule_changed:
                    self._next_runs[tid] = compute_next_run_timestamp(task, now_dt)

            self._tasks = new_map

    def reschedule_after_run(self, task_id: str) -> None:
        """某任务执行完毕后，重新排定下一次运行时间。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task and task.enabled:
                self._next_runs[task_id] = compute_next_run_timestamp(task)

    def get_next_run_text(self, task_id: str) -> str:
        with self._lock:
            ts = self._next_runs.get(task_id)
            task = self._tasks.get(task_id)
        if not task or not task.enabled or ts is None:
            return "已暂停"
        dt = datetime.fromtimestamp(ts)
        now = datetime.now()
        if dt.date() == now.date():
            return dt.strftime("今天 %H:%M")
        return dt.strftime("%m-%d %H:%M")

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            due_ids: list[str] = []
            now_ts = time.time()
            with self._lock:
                for tid, next_ts in list(self._next_runs.items()):
                    task = self._tasks.get(tid)
                    if task and task.enabled and now_ts >= next_ts:
                        due_ids.append(tid)
                        # 先推后下一次时间，防止重复触发
                        self._next_runs[tid] = compute_next_run_timestamp(task)

            for tid in due_ids:
                if self._stop_event.is_set():
                    break
                try:
                    self._on_trigger(tid)
                except Exception:
                    pass

            self._stop_event.wait(timeout=2.0)
