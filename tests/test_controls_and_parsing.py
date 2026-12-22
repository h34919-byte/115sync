"""测试默认支付宝登录、真暂停/继续、即时停止中断、多接口文件解析与文本解码。"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from app115sync.client_115 import _ControllableReadFile, _parse_cloud_entry
from app115sync.config import AppConfig, SyncTaskConfig
from app115sync.database import StateDatabase
from app115sync.sync_engine import SyncEngine, UploadResult
from app115sync.ui.file_preview import decode_text_bytes
from tests.test_sync_engine import Fake115Storage


def test_default_login_app_is_alipaymini() -> None:
    cfg = AppConfig()
    assert cfg.login_app == "alipaymini"


def test_controllable_read_file_pause_and_instant_cancel(tmp_path: Path) -> None:
    sample = tmp_path / "data.bin"
    payload = b"A" * (200 * 1024)
    sample.write_bytes(payload)

    cancel_ev = threading.Event()
    pause_ev = threading.Event()

    def _wait_paused() -> None:
        while pause_ev.is_set():
            if cancel_ev.is_set():
                raise InterruptedError("cancelled")
            cancel_ev.wait(0.05)

    # 1. 正常完整读取
    with _ControllableReadFile(sample, cancel_ev.is_set, _wait_paused) as fh:
        assert fh.read(len(payload)) == payload

    # 2. 暂停中发出取消信号 -> 立刻抛出 InterruptedError
    pause_ev.set()

    def _cancel_shortly() -> None:
        time.sleep(0.08)
        cancel_ev.set()

    t = threading.Thread(target=_cancel_shortly)
    t.start()
    t0 = time.monotonic()
    with _ControllableReadFile(sample, cancel_ev.is_set, _wait_paused) as fh:
        with pytest.raises(InterruptedError):
            fh.read(128 * 1024)
    elapsed = time.monotonic() - t0
    t.join()
    assert elapsed < 0.8


def test_engine_pause_resume_and_cancel_while_paused(tmp_path: Path) -> None:
    local_dir = tmp_path / "sync_src"
    local_dir.mkdir()
    (local_dir / "file1.bin").write_bytes(b"1" * 2048)
    (local_dir / "file2.bin").write_bytes(b"2" * 2048)

    db = StateDatabase(tmp_path / "state.db")

    class PausableStorage(Fake115Storage):
        def __init__(self) -> None:
            super().__init__()
            self.aborted = False
            self.started_upload = threading.Event()

        def abort_active_operations(self) -> None:
            self.aborted = True

        def upload_file(
            self,
            local_path: Path,
            parent_cid: int,
            remote_name: str,
            file_size: int,
            file_sha1: str,
            progress_cb=None,
            should_cancel=None,
            wait_if_paused=None,
        ) -> UploadResult:
            self.started_upload.set()
            for i in range(10):
                if should_cancel and should_cancel():
                    raise InterruptedError("同步已取消")
                if wait_if_paused:
                    wait_if_paused()
                time.sleep(0.02)
            return super().upload_file(
                local_path, parent_cid, remote_name, file_size, file_sha1, progress_cb, should_cancel
            )

    storage = PausableStorage()
    cfg = AppConfig(request_delay_sec=0.0, max_retries=1)
    task = SyncTaskConfig(name="暂停测试", local_dir=str(local_dir), remote_cid=0)
    engine = SyncEngine(storage=storage, db=db, app_config=cfg)

    def _pause_then_cancel() -> None:
        assert storage.started_upload.wait(timeout=2.0)
        engine.pause()
        time.sleep(0.12)
        assert engine.is_paused() is True
        engine.request_cancel()

    t = threading.Thread(target=_pause_then_cancel)
    t.start()
    t0 = time.monotonic()
    summary = engine.run_task(task)
    elapsed = time.monotonic() - t0
    t.join()

    assert summary.cancelled is True
    assert storage.aborted is True
    assert elapsed < 1.5
    db.close()


def test_parse_cloud_entry_supports_webapi_and_proapi() -> None:
    # webapi 文件夹
    web_dir = {"cid": "288123", "pid": "0", "n": "24电影-港台", "te": "1770688200"}
    e_dir = _parse_cloud_entry(web_dir, fallback_parent_cid=0)
    assert e_dir is not None
    assert e_dir.is_dir is True
    assert e_dir.cid == 288123
    assert e_dir.name == "24电影-港台"

    # webapi 文件
    web_file = {
        "fid": "99887766",
        "cid": "288123",
        "n": "阿飞正传.1990.2160p.mkv",
        "s": 22119081574,
        "pc": "ab12cd34ef",
        "sha": "abcdef0123456789",
        "te": "1770688200",
    }
    e_file = _parse_cloud_entry(web_file, fallback_parent_cid=288123)
    assert e_file is not None
    assert e_file.is_dir is False
    assert e_file.fid == "99887766"
    assert e_file.pickcode == "ab12cd34ef"
    assert e_file.size == 22119081574

    # proapi 文件（fn / fs / fc）
    app_file = {
        "fid": "55443322",
        "pid": "288123",
        "fn": "notes.txt",
        "fc": "1",
        "fs": 1024,
        "pc": "xyz987",
        "sha1": "11223344",
        "upt": 1770688200,
    }
    e_app = _parse_cloud_entry(app_file, fallback_parent_cid=288123)
    assert e_app is not None
    assert e_app.is_dir is False
    assert e_app.name == "notes.txt"
    assert e_app.size == 1024


def test_decode_text_bytes_utf8_and_gbk() -> None:
    text_utf8, enc1 = decode_text_bytes("你好，115 网盘".encode("utf-8"))
    assert text_utf8 == "你好，115 网盘"
    assert "utf-8" in enc1

    text_gbk, enc2 = decode_text_bytes("中文GBK测试内容".encode("gb18030"))
    assert text_gbk == "中文GBK测试内容"
    assert enc2 == "gb18030"


def test_local_stream_proxy_forwards_headers_range_and_refreshes_on_403() -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import urllib3

    from app115sync.stream_proxy import LocalStreamProxy
    from app115sync.sync_engine import CloudEntry

    video_payload = bytes(range(256)) * 4  # 1024 字节模拟媒体文件
    required_ua = "115syncTestUA/1.0"
    required_cookie = "tok=valid_cookie"

    class _Mock115CDN(BaseHTTPRequestHandler):
        def log_message(self, format, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/expired":
                self.send_error(403, "Expired")
                return
            if (
                self.headers.get("User-Agent") != required_ua
                or self.headers.get("Cookie") != required_cookie
            ):
                self.send_error(403, "Missing UA or Cookie")
                return

            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                spec = rng[6:].split(",")[0]
                start_s, end_s = spec.split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else len(video_payload) - 1
                end = min(end, len(video_payload) - 1)
                part = video_payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(part)))
                self.send_header(
                    "Content-Range", f"bytes {start}-{end}/{len(video_payload)}"
                )
                self.end_headers()
                self.wfile.write(part)
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(video_payload)))
            self.end_headers()
            self.wfile.write(video_payload)

    cdn = ThreadingHTTPServer(("127.0.0.1", 0), _Mock115CDN)
    cdn_port = cdn.server_address[1]
    cdn_thread = threading.Thread(target=cdn.serve_forever, daemon=True)
    cdn_thread.start()

    class _ProxyFakeStorage(Fake115Storage):
        def __init__(self) -> None:
            super().__init__()
            self.url_calls = 0

        def get_download_url(self, pickcode: str) -> tuple[str, dict[str, str]]:
            self.url_calls += 1
            # 第一次返回即将 403 的过期地址，第二次返回有效地址
            path = "/expired" if self.url_calls == 1 else "/ok"
            return (
                f"http://127.0.0.1:{cdn_port}{path}",
                {"User-Agent": required_ua, "Cookie": required_cookie},
            )

    proxy = LocalStreamProxy()
    http = urllib3.PoolManager()
    try:
        storage = _ProxyFakeStorage()
        entry = CloudEntry(
            is_dir=False,
            cid=0,
            fid="1001",
            name="4K(1).mkv",
            size=len(video_payload),
            pickcode="pc_4k_test",
            sha1="AA",
            mtime=0,
            parent_cid=0,
        )
        local_url = proxy.register(storage, entry, prefetch=True)

        # 1. 播放器发送 HEAD（不带任何 UA/Cookie），应自动刷新过期直链并返回总长度
        r_head = http.request("HEAD", local_url)
        assert r_head.status == 200
        assert r_head.headers.get("Accept-Ranges") == "bytes"
        assert int(r_head.headers.get("Content-Length", "0")) == len(video_payload)
        assert storage.url_calls == 2  # 403 自动刷新了一次

        # 2. 播放器发送 Range 拖动请求
        r_range = http.request("GET", local_url, headers={"Range": "bytes=10-29"})
        assert r_range.status == 206
        assert r_range.data == video_payload[10:30]
        assert r_range.headers.get("Content-Range") == f"bytes 10-29/{len(video_payload)}"

        # 3. 播放器完整读取
        r_full = http.request("GET", local_url)
        assert r_full.status == 200
        assert r_full.data == video_payload
    finally:
        http.clear()
        proxy.shutdown()
        cdn.shutdown()
        cdn.server_close()


def test_clear_recent_history_preserves_incremental_sync_index(tmp_path: Path) -> None:
    from app115sync.database import SyncedFileRecord

    db = StateDatabase(tmp_path / "state.db")
    try:
        r1 = SyncedFileRecord("t1", "a.png", 100, 1000, "SHA1A", 0, "f1", "a.png", 100.0)
        r2 = SyncedFileRecord("t1", "b.png", 200, 2000, "SHA1B", 0, "f2", "b.png", 200.0)
        db.upsert_synced_file(r1)
        db.upsert_synced_file(r2)
        assert len(db.list_recent_synced_files()) == 2

        # 单条隐藏仅影响展示，不删除增量索引
        db.hide_recent_synced_item("t1", "a.png")
        shown = db.list_recent_synced_files()
        assert [x.rel_path for x in shown] == ["b.png"]
        assert db.get_synced_file("t1", "a.png") is not None

        # 清空全部本机上传记录展示，依然保留增量索引
        cleared = db.clear_recent_synced_history()
        assert cleared == 1
        assert db.list_recent_synced_files() == []
        assert db.get_synced_file("t1", "a.png") is not None
        assert db.get_synced_file("t1", "b.png") is not None

        # 文件更新后重新同步，会再次出现在最近上传记录中
        r2_v2 = SyncedFileRecord("t1", "b.png", 250, 3000, "SHA1B2", 0, "f3", "b_new.png", 300.0)
        db.upsert_synced_file(r2_v2)
        assert [x.remote_name for x in db.list_recent_synced_files()] == ["b_new.png"]

        # 云端最近上传清空时间点存取
        db.set_meta("cloud_recent_cleared_at", "1797507772")
        assert db.get_meta("cloud_recent_cleared_at") == "1797507772"
    finally:
        db.close()


