"""SQLite 状态持久化：本地已同步文件索引、网盘目录 cid 缓存及同步历史日志。"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from app115sync.config import get_app_data_dir


@dataclass
class SyncedFileRecord:
    """已成功备份到 115 的单个文件记录。"""

    task_id: str
    rel_path: str
    size: int
    mtime_ns: int
    sha1: str
    remote_cid: int
    remote_fid: str
    remote_name: str
    synced_at: float


@dataclass
class SyncLogEntry:
    """同步运行日志条目。"""

    id: int
    timestamp: float
    task_id: str
    task_name: str
    level: str
    message: str


class StateDatabase:
    """线程安全的 SQLite 状态数据库。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (get_app_data_dir() / "state.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS synced_files (
                    task_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    sha1 TEXT NOT NULL,
                    remote_cid INTEGER NOT NULL,
                    remote_fid TEXT NOT NULL DEFAULT '',
                    remote_name TEXT NOT NULL DEFAULT '',
                    synced_at REAL NOT NULL,
                    hidden_in_history INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (task_id, rel_path)
                );

                CREATE TABLE IF NOT EXISTS app_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dir_cache (
                    task_id TEXT NOT NULL,
                    rel_dir TEXT NOT NULL,
                    remote_cid INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (task_id, rel_dir)
                );

                CREATE TABLE IF NOT EXISTS sync_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    task_name TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT 'INFO',
                    message TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sync_logs_ts ON sync_logs (timestamp DESC);
                """
            )
            # 兼容旧版数据库：自动补充 hidden_in_history 列（仅控制历史记录显示，不影响增量索引）
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(synced_files)").fetchall()
            }
            if "hidden_in_history" not in cols:
                self._conn.execute(
                    "ALTER TABLE synced_files ADD COLUMN hidden_in_history INTEGER NOT NULL DEFAULT 0"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -------------------- 文件索引 --------------------

    def get_synced_file(self, task_id: str, rel_path: str) -> SyncedFileRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM synced_files WHERE task_id = ? AND rel_path = ?",
                (task_id, rel_path),
            ).fetchone()
        if not row:
            return None
        return SyncedFileRecord(
            task_id=row["task_id"],
            rel_path=row["rel_path"],
            size=row["size"],
            mtime_ns=row["mtime_ns"],
            sha1=row["sha1"],
            remote_cid=row["remote_cid"],
            remote_fid=row["remote_fid"],
            remote_name=row["remote_name"],
            synced_at=row["synced_at"],
        )

    def upsert_synced_file(self, record: SyncedFileRecord) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO synced_files (
                    task_id, rel_path, size, mtime_ns, sha1,
                    remote_cid, remote_fid, remote_name, synced_at, hidden_in_history
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(task_id, rel_path) DO UPDATE SET
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    sha1 = excluded.sha1,
                    remote_cid = excluded.remote_cid,
                    remote_fid = excluded.remote_fid,
                    remote_name = excluded.remote_name,
                    synced_at = excluded.synced_at,
                    hidden_in_history = 0
                """,
                (
                    record.task_id,
                    record.rel_path,
                    record.size,
                    record.mtime_ns,
                    record.sha1,
                    record.remote_cid,
                    record.remote_fid,
                    record.remote_name,
                    record.synced_at,
                ),
            )

    def count_synced_files(self, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM synced_files WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def list_recent_synced_files(self, limit: int = 200) -> list[SyncedFileRecord]:
        """按同步时间倒序查询未被清除显示的本地同步上传记录。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM synced_files
                WHERE hidden_in_history = 0
                ORDER BY synced_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            SyncedFileRecord(
                task_id=row["task_id"],
                rel_path=row["rel_path"],
                size=row["size"],
                mtime_ns=row["mtime_ns"],
                sha1=row["sha1"],
                remote_cid=row["remote_cid"],
                remote_fid=row["remote_fid"],
                remote_name=row["remote_name"],
                synced_at=row["synced_at"],
            )
            for row in rows
        ]

    def clear_recent_synced_history(self) -> int:
        """清除「本机同步上传记录」的展示条目（严格保留底层增量同步索引，不影响下次跳过判断）。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE synced_files SET hidden_in_history = 1 WHERE hidden_in_history = 0"
            )
            return int(cur.rowcount or 0)

    def hide_recent_synced_item(self, task_id: str, rel_path: str) -> None:
        """从「本机同步上传记录」中隐藏单条展示记录（保留增量索引）。"""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE synced_files SET hidden_in_history = 1 WHERE task_id = ? AND rel_path = ?",
                (task_id, rel_path),
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def delete_task_state(self, task_id: str) -> None:
        """删除某任务的本地索引和目录缓存（不会触碰任何本地或云端文件）。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM synced_files WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM dir_cache WHERE task_id = ?", (task_id,))

    # -------------------- 网盘目录 cid 缓存 --------------------

    def get_cached_dir_cid(self, task_id: str, rel_dir: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT remote_cid FROM dir_cache WHERE task_id = ? AND rel_dir = ?",
                (task_id, rel_dir),
            ).fetchone()
        return int(row["remote_cid"]) if row else None

    def set_cached_dir_cid(self, task_id: str, rel_dir: str, remote_cid: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO dir_cache (task_id, rel_dir, remote_cid, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(task_id, rel_dir) DO UPDATE SET
                    remote_cid = excluded.remote_cid,
                    updated_at = excluded.updated_at
                """,
                (task_id, rel_dir, remote_cid, time.time()),
            )

    def clear_dir_cache(self, task_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM dir_cache WHERE task_id = ?", (task_id,))

    # -------------------- 运行日志 --------------------

    def add_log(
        self,
        message: str,
        level: str = "INFO",
        task_id: str = "",
        task_name: str = "",
    ) -> SyncLogEntry:
        ts = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO sync_logs (timestamp, task_id, task_name, level, message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ts, task_id, task_name, level, message),
            )
            log_id = int(cur.lastrowid or 0)
            # 保留最近 5000 条日志，防止数据库无限增长
            self._conn.execute(
                """
                DELETE FROM sync_logs
                WHERE id NOT IN (
                    SELECT id FROM sync_logs ORDER BY id DESC LIMIT 5000
                )
                """
            )
        return SyncLogEntry(
            id=log_id,
            timestamp=ts,
            task_id=task_id,
            task_name=task_name,
            level=level,
            message=message,
        )

    def list_recent_logs(self, limit: int = 200) -> list[SyncLogEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result = [
            SyncLogEntry(
                id=row["id"],
                timestamp=row["timestamp"],
                task_id=row["task_id"],
                task_name=row["task_name"],
                level=row["level"],
                message=row["message"],
            )
            for row in rows
        ]
        result.reverse()
        return result

    def clear_logs(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sync_logs")
