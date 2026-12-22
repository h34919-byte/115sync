"""测试核心单向增量同步引擎：只读保护、不删云端、0 请求跳过、版本保留与重试。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable

from app115sync.config import AppConfig, SyncTaskConfig
from app115sync.database import StateDatabase
from app115sync.sync_engine import (
    RemoteFileMeta,
    RemoteFolder,
    SyncEngine,
    UploadResult,
)


class Fake115Storage:
    """内存模拟 115 网盘存储（同样不包含任何删除能力）。"""

    def __init__(self) -> None:
        self._next_cid = 100
        self._next_fid = 1000
        # parent_cid -> {folder_name: cid}
        self.folders: dict[int, dict[str, int]] = {0: {}}
        # cid -> {file_name: RemoteFileMeta}
        self.files: dict[int, dict[str, RemoteFileMeta]] = {0: {}}
        self.call_counts: dict[str, int] = {
            "list_folders": 0,
            "list_files_in_dir": 0,
            "create_folder": 0,
            "upload_file": 0,
        }
        self.fail_once_names: set[str] = set()

    def verify_login(self) -> dict[str, str]:
        return {"user_id": "123456", "user_name": "测试用户"}

    def get_space_info(self):
        from app115sync.sync_engine import CloudSpaceInfo

        return CloudSpaceInfo(total_bytes=10 * 1024**4, used_bytes=2 * 1024**4, remain_bytes=8 * 1024**4)

    def list_dir_entries(self, cid: int):
        from app115sync.sync_engine import CloudEntry

        res = []
        for name, sub_cid in self.folders.get(cid, {}).items():
            res.append(
                CloudEntry(True, sub_cid, "", name, 0, "", "", 0, cid)
            )
        for name, meta in self.files.get(cid, {}).items():
            res.append(
                CloudEntry(False, cid, meta.fid, name, meta.size, f"pc_{meta.fid}", meta.sha1, 1700000000, cid)
            )
        return res

    def get_download_url(self, pickcode: str) -> tuple[str, dict[str, str]]:
        return f"https://example.invalid/{pickcode}", {}

    def download_file_to_cache(self, entry, dest_path: Path, progress_cb=None, should_cancel=None) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(b"cached")
        return dest_path

    def list_folders(self, parent_cid: int) -> list[RemoteFolder]:
        self.call_counts["list_folders"] += 1
        children = self.folders.get(parent_cid, {})
        return [
            RemoteFolder(cid=cid, name=name, parent_cid=parent_cid)
            for name, cid in children.items()
        ]

    def list_files_in_dir(self, cid: int) -> dict[str, RemoteFileMeta]:
        self.call_counts["list_files_in_dir"] += 1
        return dict(self.files.get(cid, {}))

    def create_folder(self, parent_cid: int, name: str) -> int:
        self.call_counts["create_folder"] += 1
        children = self.folders.setdefault(parent_cid, {})
        if name in children:
            return children[name]
        cid = self._next_cid
        self._next_cid += 1
        children[name] = cid
        self.folders.setdefault(cid, {})
        self.files.setdefault(cid, {})
        return cid

    def upload_file(
        self,
        local_path: Path,
        parent_cid: int,
        remote_name: str,
        file_size: int,
        file_sha1: str,
        progress_cb: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> UploadResult:
        self.call_counts["upload_file"] += 1
        if should_cancel and should_cancel():
            raise InterruptedError("同步已取消")
        if remote_name in self.fail_once_names:
            self.fail_once_names.remove(remote_name)
            raise RuntimeError("模拟网络抖动")

        # 确认只读读取成功
        raw = local_path.read_bytes()
        assert len(raw) == file_size
        assert hashlib.sha1(raw).hexdigest().upper() == file_sha1

        if progress_cb:
            progress_cb(file_size, file_size)

        fid = str(self._next_fid)
        self._next_fid += 1
        self.files.setdefault(parent_cid, {})[remote_name] = RemoteFileMeta(
            fid=fid,
            name=remote_name,
            size=file_size,
            sha1=file_sha1,
            parent_cid=parent_cid,
        )
        return UploadResult(reused=False, remote_fid=fid, remote_name=remote_name)


def _snapshot_local_tree(root: Path) -> dict[str, tuple[int, int, bytes]]:
    snap: dict[str, tuple[int, int, bytes]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file():
            st = p.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns, p.read_bytes())
        else:
            snap[rel + "/"] = (0, 0, b"")
    return snap


def test_one_way_incremental_backup_and_strict_readonly(tmp_path: Path) -> None:
    local_dir = tmp_path / "my_photos"
    (local_dir / "2026").mkdir(parents=True)
    f1 = local_dir / "a.txt"
    f2 = local_dir / "2026" / "b.txt"
    f1.write_bytes(b"first file")
    f2.write_bytes(b"second file")

    before_snapshot = _snapshot_local_tree(local_dir)

    db = StateDatabase(tmp_path / "state.db")
    storage = Fake115Storage()
    cfg = AppConfig(request_delay_sec=0.0, max_retries=2)
    task = SyncTaskConfig(
        name="照片备份",
        local_dir=str(local_dir),
        remote_cid=0,
        remote_path="/根目录",
        conflict_policy="keep_both",
    )
    engine = SyncEngine(storage=storage, db=db, app_config=cfg)

    # 1. 首次全量增量上传
    summary1 = engine.run_task(task)
    assert summary1.uploaded == 2
    assert summary1.failed == 0
    assert _snapshot_local_tree(local_dir) == before_snapshot  # 严格本地零改动

    # 2. 第二次运行（无改动）：应当 0 次网络请求！
    prev_calls = dict(storage.call_counts)
    summary2 = engine.run_task(task)
    assert summary2.uploaded == 0
    assert summary2.skipped == 2
    assert storage.call_counts == prev_calls

    # 3. 本地删除 f1：同步后云端必须依然保留 a.txt（绝不删云端）
    f1.unlink()
    summary3 = engine.run_task(task)
    assert summary3.failed == 0
    assert "a.txt" in storage.files[0]

    # 4. 本地修改 f2 内容：keep_both 策略下云端保留旧版 b.txt，同时上传带时间戳的新版
    f2.write_bytes(b"second file updated v2")
    summary4 = engine.run_task(task)
    assert summary4.uploaded == 1
    sub_cid = storage.folders[0]["2026"]
    assert "b.txt" in storage.files[sub_cid]
    assert len(storage.files[sub_cid]) == 2  # 旧版 + 新版并存

    db.close()


def test_retry_on_transient_upload_failure(tmp_path: Path) -> None:
    local_dir = tmp_path / "docs"
    local_dir.mkdir()
    (local_dir / "flaky.txt").write_bytes(b"retry me")

    db = StateDatabase(tmp_path / "state.db")
    storage = Fake115Storage()
    storage.fail_once_names.add("flaky.txt")
    cfg = AppConfig(request_delay_sec=0.0, max_retries=2)
    task = SyncTaskConfig(name="重试测试", local_dir=str(local_dir), remote_cid=0)
    engine = SyncEngine(storage=storage, db=db, app_config=cfg)

    summary = engine.run_task(task)
    assert summary.uploaded == 1
    assert summary.failed == 0
    assert storage.call_counts["upload_file"] == 2
    db.close()


def test_cancel_mid_upload_stops_immediately(tmp_path: Path) -> None:
    import threading
    import time

    local_dir = tmp_path / "big"
    local_dir.mkdir()
    (local_dir / "huge.bin").write_bytes(b"x" * 4096)

    db = StateDatabase(tmp_path / "state.db")

    class SlowUploadStorage(Fake115Storage):
        def upload_file(
            self,
            local_path: Path,
            parent_cid: int,
            remote_name: str,
            file_size: int,
            file_sha1: str,
            progress_cb=None,
            should_cancel=None,
        ) -> UploadResult:
            self.call_counts["upload_file"] += 1
            for chunk in range(1, 200):
                if should_cancel and should_cancel():
                    raise InterruptedError("同步已取消")
                if progress_cb:
                    progress_cb(min(file_size, chunk * 100), file_size)
                time.sleep(0.02)
            return super().upload_file(
                local_path, parent_cid, remote_name, file_size, file_sha1, progress_cb, should_cancel
            )

    storage = SlowUploadStorage()
    cfg = AppConfig(request_delay_sec=0.0, max_retries=3)
    task = SyncTaskConfig(name="中断测试", local_dir=str(local_dir), remote_cid=0)
    engine = SyncEngine(storage=storage, db=db, app_config=cfg)

    def _cancel_soon() -> None:
        time.sleep(0.08)
        engine.request_cancel()

    t = threading.Thread(target=_cancel_soon)
    t.start()
    t0 = time.monotonic()
    summary = engine.run_task(task)
    elapsed = time.monotonic() - t0
    t.join()

    assert summary.cancelled is True
    assert summary.failed == 0
    assert storage.call_counts["upload_file"] == 1  # 中断后绝不重试
    assert elapsed < 1.0  # 快速中断
    db.close()
