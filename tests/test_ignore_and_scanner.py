"""测试忽略规则匹配、本地只读扫描器与周期调度计算。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app115sync.config import SyncTaskConfig
from app115sync.ignore import IgnoreMatcher
from app115sync.scanner import compute_file_sha1_readonly, scan_local_directory_readonly
from app115sync.scheduler import compute_next_run_timestamp


def test_ignore_matcher_filters_files_and_dirs() -> None:
    matcher = IgnoreMatcher(["*.tmp", "~$*", ".git/", "node_modules/", "sub/secret.txt"])

    assert matcher.should_ignore_file("a.tmp", "a.tmp")
    assert matcher.should_ignore_file("docs/~$report.docx", "~$report.docx")
    assert matcher.should_ignore_file("sub/secret.txt", "secret.txt")
    assert matcher.should_ignore_dir(".git", ".git")
    assert matcher.should_ignore_dir("app/node_modules", "node_modules")

    assert not matcher.should_ignore_file("docs/report.docx", "report.docx")
    assert not matcher.should_ignore_dir("docs", "docs")


def test_readonly_scanner_and_sha1(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / ".git").mkdir()
    f1 = tmp_path / "hello.txt"
    f2 = tmp_path / "docs" / "note.md"
    f_ignored = tmp_path / "docs" / "temp.tmp"
    f_git = tmp_path / ".git" / "config"

    f1.write_bytes(b"hello 115")
    f2.write_bytes(b"markdown content")
    f_ignored.write_bytes(b"should skip")
    f_git.write_bytes(b"git config")

    matcher = IgnoreMatcher(["*.tmp", ".git/"])
    entries = list(scan_local_directory_readonly(tmp_path, ignore_matcher=matcher))
    rel_paths = [e.rel_path for e in entries]

    import hashlib

    assert rel_paths == ["hello.txt", "docs/note.md"]
    assert compute_file_sha1_readonly(f1) == hashlib.sha1(b"hello 115").hexdigest().upper()


def test_config_dpapi_roundtrip_and_no_delete_api() -> None:
    from app115sync.client_115 import P115StorageAdapter
    from app115sync.config import AppConfig

    cfg = AppConfig()
    sample_cookie = "UID=12345_R2_1700000000; CID=abcdef; SEID=123456; KID=999999"
    cfg.set_cookies(sample_cookie)
    assert cfg.encrypted_cookies != sample_cookie
    assert cfg.get_cookies() == sample_cookie

    # 验证 P115StorageAdapter 能够使用字符串 Cookie 正常实例化
    adapter = P115StorageAdapter(sample_cookie)
    assert adapter.cookies == sample_cookie

    # 确认适配器不包含任何删除云端文件的方法
    public_methods = [m.lower() for m in dir(P115StorageAdapter) if not m.startswith("_")]
    assert not any(word in m for m in public_methods for word in ("delete", "remove", "unlink", "trash"))


def test_formatting_and_speed_estimator() -> None:
    from app115sync.formatting import format_bytes, format_eta, format_speed
    from app115sync.sync_engine import CloudSpaceInfo, SpeedEstimator

    assert format_bytes(512) == "512 B"
    assert format_bytes(1024 * 1024 * 5) == "5.00 MB"
    assert format_bytes(1024 ** 4 * 2) == "2.00 TB"
    assert format_speed(0) == "--"
    assert format_speed(1024 * 1024 * 10) == "10.00 MB/s"
    assert format_eta(None) == "计算中..."
    assert format_eta(65) == "01:05"
    assert format_eta(3661) == "01:01:01"

    space = CloudSpaceInfo(total_bytes=1000, used_bytes=250, remain_bytes=750)
    assert space.used_percent == 25.0

    est = SpeedEstimator()
    est._start_ts = 100.0
    est._last_ts = 100.0
    spd = est.update(10_000_000, now=101.0)
    assert spd == 10_000_000.0
    assert est.estimate_eta(30_000_000) == 3.0


def test_compute_next_run_timestamp() -> None:
    now = datetime(2026, 12, 17, 10, 0, 0)

    t_interval = SyncTaskConfig(schedule_type="interval", interval_minutes=30)
    next_ts = compute_next_run_timestamp(t_interval, now=now)
    assert datetime.fromtimestamp(next_ts) == datetime(2026, 12, 17, 10, 30, 0)

    # 当天尚未到达 23:00
    t_daily_today = SyncTaskConfig(schedule_type="daily", daily_time="23:00")
    next_ts2 = compute_next_run_timestamp(t_daily_today, now=now)
    assert datetime.fromtimestamp(next_ts2) == datetime(2026, 12, 17, 23, 0, 0)

    # 当天已过 08:30，应排到明天 08:30
    t_daily_tomorrow = SyncTaskConfig(schedule_type="daily", daily_time="08:30")
    next_ts3 = compute_next_run_timestamp(t_daily_tomorrow, now=now)
    assert datetime.fromtimestamp(next_ts3) == datetime(2026, 12, 18, 8, 30, 0)
