"""应用配置与同步任务模型，包含基于 Windows DPAPI 的 Cookie 安全存取。"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_IGNORE_PATTERNS: list[str] = [
    "*.tmp",
    "*.temp",
    "*.part",
    "*.crdownload",
    "~$*",
    ".~*",
    "Thumbs.db",
    "desktop.ini",
    ".DS_Store",
    ".git/",
    "__pycache__/",
    "node_modules/",
]


def get_app_data_dir() -> Path:
    """获取软件独立数据目录（绝不在用户同步目录中写入任何文件）。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "115sync"
    else:
        base = Path.home() / ".115sync"
    base.mkdir(parents=True, exist_ok=True)
    return base


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(plain_text: str) -> str:
    """在 Windows 下使用当前用户的 DPAPI 加密敏感字符串，非 Windows 回退 Base64。"""
    raw = plain_text.encode("utf-8")
    if os.name != "nt":
        return "b64:" + base64.b64encode(raw).decode("ascii")

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "115syncCookie",
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        return "b64:" + base64.b64encode(raw).decode("ascii")
    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(encoded: str) -> str:
    """解密由 _dpapi_protect 加密的字符串。"""
    if not encoded:
        return ""
    if encoded.startswith("b64:"):
        return base64.b64decode(encoded[4:]).decode("utf-8")
    if encoded.startswith("dpapi:") and os.name == "nt":
        raw = base64.b64decode(encoded[6:])
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_blob = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
        out_blob = _DATA_BLOB()
        if not crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(out_blob),
        ):
            return ""
        try:
            decrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return decrypted.decode("utf-8")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    # 兼容明文旧数据
    return encoded


@dataclass
class SyncTaskConfig:
    """单条同步任务配置（本地目录 -> 115 网盘目录，严格只读本地、不删云端）。"""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = ""
    local_dir: str = ""
    remote_cid: int = 0
    remote_path: str = "/根目录"
    enabled: bool = True
    # 调度类型: "interval"（按固定间隔）或 "daily"（每天固定时刻）
    schedule_type: str = "interval"
    # schedule_type == "interval" 时生效，单位：分钟（最小 5 分钟，防风控）
    interval_minutes: int = 60
    # schedule_type == "daily" 时生效，格式 "HH:MM"
    daily_time: str = "23:00"
    # 是否使用全局默认忽略规则
    use_default_ignores: bool = True
    # 任务自定义忽略规则
    ignore_patterns: list[str] = field(default_factory=list)
    # 同名文件更新策略: "keep_both"（保留历史，上传新版本由 115 自动重命名或加后缀）或 "skip_existing"（云端已存在同名则跳过）
    # 注意：无论哪种模式，绝不删除云端文件，也绝不修改本地文件
    conflict_policy: str = "keep_both"
    # 最近一次同步摘要（展示用）
    last_sync_at: str = ""
    last_status: str = "未运行"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SyncTaskConfig":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AppConfig:
    """全局应用配置。"""

    # 加密存储的 115 Cookie
    encrypted_cookies: str = ""
    # 登录端标识（默认 alipaymini 支付宝小程序，与官方 115生活电脑端及手机 App 互不抢号）
    login_app: str = "alipaymini"
    # 账号展示信息
    user_id: str = ""
    user_name: str = ""
    # 防风控：每次文件/目录操作之间的最小间隔（秒）
    request_delay_sec: float = 1.2
    # 防风控：失败重试次数
    max_retries: int = 2
    # 桌面交互设置
    minimize_to_tray: bool = True
    start_minimized: bool = False
    auto_start: bool = False
    # 全局默认忽略规则
    default_ignore_patterns: list[str] = field(
        default_factory=lambda: list(DEFAULT_IGNORE_PATTERNS)
    )
    # 同步任务列表
    tasks: list[SyncTaskConfig] = field(default_factory=list)

    def get_cookies(self) -> str:
        return _dpapi_unprotect(self.encrypted_cookies)

    def set_cookies(self, cookies: str) -> None:
        self.encrypted_cookies = _dpapi_protect(cookies.strip()) if cookies.strip() else ""

    def clear_auth(self) -> None:
        self.encrypted_cookies = ""
        self.user_id = ""
        self.user_name = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tasks"] = [t.to_dict() for t in self.tasks]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        tasks_raw = data.get("tasks", [])
        valid = {
            k: v
            for k, v in data.items()
            if k in cls.__dataclass_fields__ and k != "tasks"
        }
        cfg = cls(**valid)
        cfg.tasks = [SyncTaskConfig.from_dict(item) for item in tasks_raw]
        return cfg


class ConfigStore:
    """负责 JSON 配置文件的加载与原子保存。"""

    def __init__(self, config_path: Path | None = None) -> None:
        self.path = config_path or (get_app_data_dir() / "config.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> AppConfig:
        if not self.path.exists():
            return AppConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return AppConfig.from_dict(raw)
        except Exception:
            return AppConfig()

    def save(self, config: AppConfig) -> None:
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(config.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(self.path)
