"""单向增量备份核心引擎（本地只读 -> 115 网盘，绝不删除云端文件）。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

from app115sync.config import AppConfig, SyncTaskConfig
from app115sync.database import StateDatabase, SyncedFileRecord
from app115sync.ignore import IgnoreMatcher
from app115sync.scanner import (
    LocalFileEntry,
    compute_file_sha1_readonly,
    scan_local_directory_readonly,
)


class AuthExpiredError(RuntimeError):
    """115 登录态失效或触发风控校验异常。"""


@dataclass(frozen=True)
class CloudSpaceInfo:
    """115 网盘容量统计信息。"""

    total_bytes: int
    used_bytes: int
    remain_bytes: int

    @property
    def used_percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, max(0.0, self.used_bytes * 100.0 / self.total_bytes))


@dataclass(frozen=True)
class RemoteFolder:
    """115 网盘目录元数据。"""

    cid: int
    name: str
    parent_cid: int


@dataclass(frozen=True)
class RemoteFileMeta:
    """115 网盘文件元数据。"""

    fid: str
    name: str
    size: int
    sha1: str
    parent_cid: int


@dataclass(frozen=True)
class CloudEntry:
    """115 网盘目录或文件的详细展示条目（用于云端文件浏览器）。"""

    is_dir: bool
    cid: int
    fid: str
    name: str
    size: int
    pickcode: str
    sha1: str
    mtime: int
    parent_cid: int


@dataclass(frozen=True)
class CloudPageResult:
    """115 网盘分页列表结果（对应全部文件、最近上传、搜索结果）。"""

    entries: list[CloudEntry]
    total_count: int
    offset: int
    limit: int
    folder_count: int = 0
    file_count: int = 0


@dataclass(frozen=True)
class UploadResult:
    """单文件上传结果。"""

    reused: bool  # True 表示命中 115 秒传
    remote_fid: str
    remote_name: str


class RemoteStorageProtocol(Protocol):
    """云端存储适配接口（仅含查询、建目录、上传与预览下载，不包含任何删除能力）。"""

    def verify_login(self) -> dict[str, str]: ...

    def get_space_info(self) -> CloudSpaceInfo: ...

    def list_folders(self, parent_cid: int) -> list[RemoteFolder]: ...

    def list_dir_entries(self, cid: int) -> list[CloudEntry]: ...

    def list_dir_page(
        self,
        cid: int,
        offset: int = 0,
        limit: int = 200,
        order: str = "user_ptime",
        asc: int = 0,
    ) -> CloudPageResult: ...

    def list_recent_uploads(self, offset: int = 0, limit: int = 200) -> CloudPageResult: ...

    def search_files(
        self, keyword: str, cid: int = 0, offset: int = 0, limit: int = 200
    ) -> CloudPageResult: ...

    def list_files_in_dir(self, cid: int) -> dict[str, RemoteFileMeta]: ...

    def create_folder(self, parent_cid: int, name: str) -> int: ...

    def get_download_url(self, pickcode: str) -> tuple[str, dict[str, str]]: ...

    def read_file_preview_bytes(
        self,
        entry: CloudEntry,
        max_bytes: int = 8 * 1024 * 1024,
        should_cancel: Callable[[], bool] | None = None,
    ) -> tuple[bytes, bool]: ...

    def download_file_to_cache(
        self,
        entry: CloudEntry,
        dest_path: Path,
        progress_cb: Callable[[int, int, float, float | None], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Path: ...

    def upload_file(
        self,
        local_path: Path,
        parent_cid: int,
        remote_name: str,
        file_size: int,
        file_sha1: str,
        progress_cb: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
    ) -> UploadResult: ...


@dataclass
class SyncProgress:
    """同步实时进度快照（包含单文件进度、上传速度与预估剩余时间）。"""

    task_id: str
    task_name: str
    phase: str  # "scanning" | "syncing" | "finished" | "cancelled" | "error"
    current_file: str = ""
    processed_files: int = 0
    total_files: int = 0
    uploaded_files: int = 0
    reused_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    file_bytes_sent: int = 0
    file_bytes_total: int = 0
    speed_bps: float = 0.0
    file_eta_sec: float | None = None
    task_bytes_sent: int = 0
    task_bytes_total: int = 0
    task_eta_sec: float | None = None
    message: str = ""


@dataclass
class SyncSummary:
    """单次任务同步汇总结果。"""

    task_id: str
    task_name: str
    started_at: float
    finished_at: float
    total_scanned: int = 0
    uploaded: int = 0
    reused: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: bool = False
    error_message: str = ""
    failed_details: list[str] = field(default_factory=list)

    @property
    def status_text(self) -> str:
        if self.cancelled:
            return "已取消"
        if self.error_message:
            return f"出错: {self.error_message}"
        if self.failed > 0:
            return f"完成(新增 {self.uploaded}, 秒传 {self.reused}, 跳过 {self.skipped}, 失败 {self.failed})"
        if self.uploaded == 0 and self.reused == 0:
            return f"已是最新(共 {self.total_scanned} 个文件)"
        return f"成功(上传 {self.uploaded}, 秒传 {self.reused}, 跳过 {self.skipped})"


class SpeedEstimator:
    """基于指数移动平均（EMA）的上传/下载速率与预估时间计算器。"""

    def __init__(self, alpha: float = 0.35) -> None:
        self._alpha = alpha
        self._start_ts = time.monotonic()
        self._last_ts = self._start_ts
        self._last_bytes = 0
        self.speed_bps: float = 0.0

    def update(self, current_bytes: int, now: float | None = None) -> float:
        ts = now if now is not None else time.monotonic()
        dt = ts - self._last_ts
        delta = current_bytes - self._last_bytes
        if dt >= 0.15 and delta >= 0:
            instant = delta / dt if dt > 0 else 0.0
            if self.speed_bps <= 0:
                self.speed_bps = instant
            else:
                self.speed_bps = self._alpha * instant + (1.0 - self._alpha) * self.speed_bps
            self._last_ts = ts
            self._last_bytes = current_bytes
        elif self.speed_bps <= 0 and current_bytes > 0:
            total_dt = ts - self._start_ts
            if total_dt > 0.05:
                self.speed_bps = current_bytes / total_dt
        return self.speed_bps

    def estimate_eta(self, remaining_bytes: int) -> float | None:
        if remaining_bytes <= 0:
            return 0.0
        if self.speed_bps <= 1.0:
            return None
        return remaining_bytes / self.speed_bps


def _build_versioned_name(original_name: str, existing_names: set[str]) -> str:
    """当云端存在同名且内容不同的旧文件时，生成带时间戳的新文件名以保留旧版不覆盖。"""
    p = Path(original_name)
    stem = p.stem
    suffix = p.suffix
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = f"{stem}_{stamp}{suffix}"
    idx = 1
    while candidate in existing_names:
        candidate = f"{stem}_{stamp}_{idx}{suffix}"
        idx += 1
    return candidate


class SyncEngine:
    """执行本地只读目录到 115 网盘的单向增量备份引擎。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        db: StateDatabase,
        app_config: AppConfig,
        on_log: Callable[[str, str, str, str], None] | None = None,
        on_progress: Callable[[SyncProgress], None] | None = None,
    ) -> None:
        self.storage = storage
        self.db = db
        self.app_config = app_config
        self._on_log = on_log
        self._on_progress = on_progress
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._run_lock = threading.Lock()
        self._active_abort_callbacks: list[Callable[[], None]] = []
        self._abort_lock = threading.Lock()

    def register_abort_callback(self, cb: Callable[[], None]) -> None:
        with self._abort_lock:
            self._active_abort_callbacks.append(cb)

    def unregister_abort_callback(self, cb: Callable[[], None]) -> None:
        with self._abort_lock:
            try:
                self._active_abort_callbacks.remove(cb)
            except ValueError:
                pass

    def pause(self) -> None:
        """暂停当前同步（安全挂起在当前数据块，不丢失进度，可随时恢复或彻底停止）。"""
        if not self._cancel_event.is_set():
            self._pause_event.set()

    def resume(self) -> None:
        """恢复已暂停的同步任务。"""
        self._pause_event.clear()

    def is_paused(self) -> bool:
        return self._pause_event.is_set() and not self._cancel_event.is_set()

    def wait_if_paused(self) -> None:
        """若处于暂停状态则分段休眠等待恢复；一旦收到停止信号立即抛出 InterruptedError。"""
        while self._pause_event.is_set():
            if self._cancel_event.is_set():
                raise InterruptedError("同步已取消")
            # 每次最多等 0.1 秒，确保停止或恢复瞬时响应
            self._cancel_event.wait(timeout=0.1)
        if self._cancel_event.is_set():
            raise InterruptedError("同步已取消")

    def request_cancel(self) -> None:
        """立即中止当前同步（若处于暂停状态也会立刻唤醒并强制中断活跃连接）。"""
        self._cancel_event.set()
        self._pause_event.clear()
        with self._abort_lock:
            callbacks = list(self._active_abort_callbacks)
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass
        # 通知底层存储适配器中止当前在途网络请求
        abort_fn = getattr(self.storage, "abort_active_operations", None)
        if callable(abort_fn):
            try:
                abort_fn()
            except Exception:
                pass

    def reset_cancel(self) -> None:
        self._cancel_event.clear()
        self._pause_event.clear()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _log(self, level: str, message: str, task: SyncTaskConfig) -> None:
        self.db.add_log(message=message, level=level, task_id=task.id, task_name=task.name)
        if self._on_log:
            self._on_log(level, task.id, task.name, message)

    def _emit_progress(self, progress: SyncProgress) -> None:
        if self._on_progress:
            self._on_progress(progress)

    def _throttle(self) -> None:
        self.wait_if_paused()
        delay = max(0.0, float(self.app_config.request_delay_sec))
        if delay <= 0:
            return
        if self._cancel_event.wait(timeout=delay):
            raise InterruptedError("同步已取消")
        self.wait_if_paused()

    def _call_list_folders(self, parent_cid: int) -> list[RemoteFolder]:
        try:
            return self.storage.list_folders(parent_cid, should_cancel=self.is_cancelled)  # type: ignore[call-arg]
        except TypeError:
            return self.storage.list_folders(parent_cid)

    def _call_list_files_in_dir(self, cid: int) -> dict[str, RemoteFileMeta]:
        try:
            return self.storage.list_files_in_dir(cid, should_cancel=self.is_cancelled)  # type: ignore[call-arg]
        except TypeError:
            return self.storage.list_files_in_dir(cid)

    def _call_upload_file(
        self,
        *,
        local_path: Path,
        parent_cid: int,
        remote_name: str,
        file_size: int,
        file_sha1: str,
        progress_cb: Callable[[int, int], None],
    ) -> UploadResult:
        try:
            return self.storage.upload_file(
                local_path=local_path,
                parent_cid=parent_cid,
                remote_name=remote_name,
                file_size=file_size,
                file_sha1=file_sha1,
                progress_cb=progress_cb,
                should_cancel=self.is_cancelled,
                wait_if_paused=self.wait_if_paused,
            )
        except TypeError:
            return self.storage.upload_file(
                local_path=local_path,
                parent_cid=parent_cid,
                remote_name=remote_name,
                file_size=file_size,
                file_sha1=file_sha1,
                progress_cb=progress_cb,
                should_cancel=self.is_cancelled,
            )

    def _ensure_remote_dir(
        self,
        task: SyncTaskConfig,
        rel_dir: str,
        mem_cache: dict[str, int],
        remote_subfolders_cache: dict[int, dict[str, int]],
    ) -> int:
        """确保相对子目录在 115 目标目录下存在，优先命中内存和 SQLite 缓存。"""
        norm = rel_dir.strip("/")
        if not norm:
            return int(task.remote_cid)

        if norm in mem_cache:
            return mem_cache[norm]

        cached = self.db.get_cached_dir_cid(task.id, norm)
        if cached is not None:
            mem_cache[norm] = cached
            return cached

        parts = norm.split("/")
        current_cid = int(task.remote_cid)
        built_path = ""
        for part in parts:
            if self.is_cancelled():
                raise InterruptedError("同步已取消")
            built_path = f"{built_path}/{part}" if built_path else part
            if built_path in mem_cache:
                current_cid = mem_cache[built_path]
                continue
            db_cid = self.db.get_cached_dir_cid(task.id, built_path)
            if db_cid is not None:
                mem_cache[built_path] = db_cid
                current_cid = db_cid
                continue

            if current_cid not in remote_subfolders_cache:
                self._throttle()
                folders = self._call_list_folders(current_cid)
                remote_subfolders_cache[current_cid] = {f.name: f.cid for f in folders}

            existing = remote_subfolders_cache[current_cid]
            if part in existing:
                next_cid = existing[part]
            else:
                self._throttle()
                next_cid = self.storage.create_folder(current_cid, part)
                existing[part] = next_cid

            mem_cache[built_path] = next_cid
            self.db.set_cached_dir_cid(task.id, built_path, next_cid)
            current_cid = next_cid

        return current_cid

    def run_task(self, task: SyncTaskConfig) -> SyncSummary:
        """同步单个任务（串行加锁，确保不会并发触发 115 风控）。"""
        with self._run_lock:
            started_at = time.time()
            summary = SyncSummary(
                task_id=task.id,
                task_name=task.name,
                started_at=started_at,
                finished_at=started_at,
            )
            if self.is_cancelled():
                summary.cancelled = True
                summary.finished_at = time.time()
                return summary

            local_root = Path(task.local_dir)
            if not local_root.exists() or not local_root.is_dir():
                summary.error_message = f"本地目录不存在: {task.local_dir}"
                summary.finished_at = time.time()
                self._log("ERROR", summary.error_message, task)
                return summary

            self._log("INFO", f"开始增量扫描: {task.local_dir} -> 115:{task.remote_path}", task)
            self._emit_progress(
                SyncProgress(
                    task_id=task.id,
                    task_name=task.name,
                    phase="scanning",
                    message="正在只读扫描本地文件夹...",
                )
            )

            patterns: list[str] = []
            if task.use_default_ignores:
                patterns.extend(self.app_config.default_ignore_patterns)
            patterns.extend(task.ignore_patterns)
            matcher = IgnoreMatcher(patterns)

            try:
                all_files: list[LocalFileEntry] = list(
                    scan_local_directory_readonly(
                        local_root,
                        ignore_matcher=matcher,
                        should_cancel=self.is_cancelled,
                    )
                )
            except Exception as exc:
                summary.error_message = f"扫描本地文件夹失败: {exc}"
                summary.finished_at = time.time()
                self._log("ERROR", summary.error_message, task)
                return summary

            if self.is_cancelled():
                summary.cancelled = True
                summary.finished_at = time.time()
                self._log("WARN", "扫描阶段被用户取消", task)
                return summary

            summary.total_scanned = len(all_files)

            candidates: list[tuple[LocalFileEntry, SyncedFileRecord | None]] = []
            for entry in all_files:
                prev = self.db.get_synced_file(task.id, entry.rel_path)
                if prev is not None and prev.size == entry.size and prev.mtime_ns == entry.mtime_ns:
                    summary.skipped += 1
                    continue
                candidates.append((entry, prev))

            if not candidates:
                summary.finished_at = time.time()
                self._log(
                    "INFO",
                    f"扫描完成，共 {summary.total_scanned} 个文件均已同步，无需上传（0 次网络请求）",
                    task,
                )
                self._emit_progress(
                    SyncProgress(
                        task_id=task.id,
                        task_name=task.name,
                        phase="finished",
                        processed_files=summary.total_scanned,
                        total_files=summary.total_scanned,
                        skipped_files=summary.skipped,
                        message="所有文件已是最新",
                    )
                )
                return summary

            task_bytes_total = sum(entry.size for entry, _ in candidates)
            task_bytes_done = 0

            self._log(
                "INFO",
                f"发现 {len(candidates)} 个新增或变更文件（已跳过 {summary.skipped} 个未变化文件）",
                task,
            )

            mem_dir_cache: dict[str, int] = {"": int(task.remote_cid)}
            remote_subfolders_cache: dict[int, dict[str, int]] = {}
            remote_files_cache: dict[int, dict[str, RemoteFileMeta]] = {}

            processed = summary.skipped
            for entry, prev in candidates:
                if self.is_cancelled():
                    summary.cancelled = True
                    break
                try:
                    self.wait_if_paused()
                except InterruptedError:
                    summary.cancelled = True
                    break

                self._emit_progress(
                    SyncProgress(
                        task_id=task.id,
                        task_name=task.name,
                        phase="syncing",
                        current_file=entry.rel_path,
                        processed_files=processed,
                        total_files=summary.total_scanned,
                        uploaded_files=summary.uploaded,
                        reused_files=summary.reused,
                        skipped_files=summary.skipped,
                        failed_files=summary.failed,
                        file_bytes_sent=0,
                        file_bytes_total=entry.size,
                        task_bytes_sent=task_bytes_done,
                        task_bytes_total=task_bytes_total,
                        message=f"正在校验: {entry.rel_path}",
                    )
                )

                try:
                    file_sha1 = compute_file_sha1_readonly(
                        entry.abs_path, should_cancel=self.is_cancelled
                    )
                    if prev is not None and prev.sha1 == file_sha1:
                        self.db.upsert_synced_file(
                            SyncedFileRecord(
                                task_id=task.id,
                                rel_path=entry.rel_path,
                                size=entry.size,
                                mtime_ns=entry.mtime_ns,
                                sha1=file_sha1,
                                remote_cid=prev.remote_cid,
                                remote_fid=prev.remote_fid,
                                remote_name=prev.remote_name,
                                synced_at=time.time(),
                            )
                        )
                        summary.skipped += 1
                        task_bytes_done += entry.size
                        processed += 1
                        continue

                    target_cid = self._ensure_remote_dir(
                        task, entry.rel_dir, mem_dir_cache, remote_subfolders_cache
                    )

                    if target_cid not in remote_files_cache:
                        self._throttle()
                        remote_files_cache[target_cid] = self._call_list_files_in_dir(target_cid)

                    remote_files = remote_files_cache[target_cid]
                    upload_name = entry.name

                    if upload_name in remote_files:
                        existing_meta = remote_files[upload_name]
                        if existing_meta.sha1 and existing_meta.sha1.upper() == file_sha1:
                            self.db.upsert_synced_file(
                                SyncedFileRecord(
                                    task_id=task.id,
                                    rel_path=entry.rel_path,
                                    size=entry.size,
                                    mtime_ns=entry.mtime_ns,
                                    sha1=file_sha1,
                                    remote_cid=target_cid,
                                    remote_fid=existing_meta.fid,
                                    remote_name=existing_meta.name,
                                    synced_at=time.time(),
                                )
                            )
                            summary.skipped += 1
                            task_bytes_done += entry.size
                            processed += 1
                            self._log("INFO", f"云端已存在相同文件，跳过: {entry.rel_path}", task)
                            continue

                        if task.conflict_policy == "skip_existing":
                            summary.skipped += 1
                            task_bytes_done += entry.size
                            processed += 1
                            self._log(
                                "WARN",
                                f"云端已有同名不同内容文件，按策略跳过: {entry.rel_path}",
                                task,
                            )
                            continue

                        upload_name = _build_versioned_name(
                            entry.name, set(remote_files.keys())
                        )
                        self._log(
                            "INFO",
                            f"保留云端旧版，新版本将以 {upload_name} 上传: {entry.rel_path}",
                            task,
                        )

                    result = self._upload_with_retry(
                        task=task,
                        entry=entry,
                        target_cid=target_cid,
                        upload_name=upload_name,
                        file_sha1=file_sha1,
                        processed=processed,
                        summary=summary,
                        task_bytes_done=task_bytes_done,
                        task_bytes_total=task_bytes_total,
                    )

                    remote_files[result.remote_name] = RemoteFileMeta(
                        fid=result.remote_fid,
                        name=result.remote_name,
                        size=entry.size,
                        sha1=file_sha1,
                        parent_cid=target_cid,
                    )
                    self.db.upsert_synced_file(
                        SyncedFileRecord(
                            task_id=task.id,
                            rel_path=entry.rel_path,
                            size=entry.size,
                            mtime_ns=entry.mtime_ns,
                            sha1=file_sha1,
                            remote_cid=target_cid,
                            remote_fid=result.remote_fid,
                            remote_name=result.remote_name,
                            synced_at=time.time(),
                        )
                    )

                    task_bytes_done += entry.size
                    if result.reused:
                        summary.reused += 1
                        self._log("INFO", f"秒传成功: {entry.rel_path}", task)
                    else:
                        summary.uploaded += 1
                        self._log("INFO", f"上传成功: {entry.rel_path}", task)

                except AuthExpiredError as exc:
                    summary.error_message = str(exc)
                    self._log("ERROR", f"登录态失效或触发风控，中断同步: {exc}", task)
                    break
                except InterruptedError:
                    summary.cancelled = True
                    break
                except Exception as exc:
                    if self.is_cancelled():
                        summary.cancelled = True
                        break
                    summary.failed += 1
                    task_bytes_done += entry.size
                    err_msg = f"{entry.rel_path}: {exc}"
                    summary.failed_details.append(err_msg)
                    self._log("ERROR", f"上传失败 - {err_msg}", task)
                    self.db.clear_dir_cache(task.id)
                    mem_dir_cache = {"": int(task.remote_cid)}

                processed += 1

            summary.finished_at = time.time()
            phase = "cancelled" if summary.cancelled else ("error" if summary.error_message else "finished")
            self._log("INFO", f"任务结束: {summary.status_text}", task)
            self._emit_progress(
                SyncProgress(
                    task_id=task.id,
                    task_name=task.name,
                    phase=phase,
                    processed_files=processed,
                    total_files=summary.total_scanned,
                    uploaded_files=summary.uploaded,
                    reused_files=summary.reused,
                    skipped_files=summary.skipped,
                    failed_files=summary.failed,
                    task_bytes_sent=task_bytes_done,
                    task_bytes_total=task_bytes_total,
                    message=summary.status_text,
                )
            )
            return summary

    def _upload_with_retry(
        self,
        task: SyncTaskConfig,
        entry: LocalFileEntry,
        target_cid: int,
        upload_name: str,
        file_sha1: str,
        processed: int,
        summary: SyncSummary,
        task_bytes_done: int,
        task_bytes_total: int,
    ) -> UploadResult:
        max_attempts = max(1, int(self.app_config.max_retries) + 1)
        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            if self.is_cancelled():
                raise InterruptedError("同步已取消")
            self._throttle()
            if self.is_cancelled():
                raise InterruptedError("同步已取消")

            estimator = SpeedEstimator()
            last_emit_ts = 0.0

            def _progress_cb(sent: int, total: int) -> None:
                nonlocal last_emit_ts
                now = time.monotonic()
                speed = estimator.update(sent, now=now)
                # 节流每 0.15s 更新一次 UI，或完成时立刻更新
                if sent < total and (now - last_emit_ts) < 0.15:
                    return
                last_emit_ts = now

                file_remaining = max(0, total - sent)
                task_sent_now = min(task_bytes_total, task_bytes_done + sent)
                task_remaining = max(0, task_bytes_total - task_sent_now)

                self._emit_progress(
                    SyncProgress(
                        task_id=task.id,
                        task_name=task.name,
                        phase="syncing",
                        current_file=entry.rel_path,
                        processed_files=processed,
                        total_files=summary.total_scanned,
                        uploaded_files=summary.uploaded,
                        reused_files=summary.reused,
                        skipped_files=summary.skipped,
                        failed_files=summary.failed,
                        file_bytes_sent=sent,
                        file_bytes_total=total,
                        speed_bps=speed,
                        file_eta_sec=estimator.estimate_eta(file_remaining),
                        task_bytes_sent=task_sent_now,
                        task_bytes_total=task_bytes_total,
                        task_eta_sec=estimator.estimate_eta(task_remaining),
                        message=f"正在上传 ({attempt}/{max_attempts}): {entry.rel_path}",
                    )
                )

            try:
                return self._call_upload_file(
                    local_path=entry.abs_path,
                    parent_cid=target_cid,
                    remote_name=upload_name,
                    file_size=entry.size,
                    file_sha1=file_sha1,
                    progress_cb=_progress_cb,
                )
            except (AuthExpiredError, InterruptedError):
                raise
            except Exception as exc:
                if self.is_cancelled():
                    raise InterruptedError("同步已取消") from exc
                last_exc = exc
                if attempt < max_attempts:
                    backoff = min(15.0, 2.0 ** attempt)
                    self._log(
                        "WARN",
                        f"上传异常，{backoff:.0f}s 后重试 ({attempt}/{max_attempts - 1}): {entry.rel_path} ({exc})",
                        task,
                    )
                    if self._cancel_event.wait(timeout=backoff):
                        raise InterruptedError("同步已取消") from exc

        assert last_exc is not None
        raise last_exc
