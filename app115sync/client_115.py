"""115 网盘协议适配层（基于 p115client）。

设计原则：
1. 仅封装登录校验、扫码登录、容量查询、分页目录/文件浏览、最近上传、搜索、创建目录、安全预览下载与单向增量上传。
2. 严禁封装或调用任何删除云端文件/目录的接口。
3. 严格只读访问本地待上传文件。
4. 支持真·暂停/恢复与毫秒级中断停止（可中断文件流 + 活跃网络会话池清理 + 请求超时）。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# 兼容 Python 3.12：p115client 0.0.9.8+ 的部分工具子模块引用了 Python 3.13 新增的 os.process_cpu_count
if not hasattr(os, "process_cpu_count"):
    os.process_cpu_count = os.cpu_count  # type: ignore[attr-defined]

import urllib3
import urllib3_future
from p115client import P115Client, check_response  # noqa: E402
from p115client.exception import P115AuthenticationError  # noqa: E402
from p115client.tool.attr import normalize_attr  # noqa: E402

from app115sync.sync_engine import (  # noqa: E402
    AuthExpiredError,
    CloudEntry,
    CloudPageResult,
    CloudSpaceInfo,
    RemoteFileMeta,
    RemoteFolder,
    SpeedEstimator,
    UploadResult,
)

# 推荐的扫码登录端列表（默认支付宝小程序，与官方 115生活电脑端及手机 App 各自独立，不互踢）
RECOMMENDED_LOGIN_APPS: list[tuple[str, str]] = [
    ("alipaymini", "支付宝小程序（默认推荐，不与 115生活电脑端及手机 App 互踢）"),
    ("tv", "安卓电视端 TV（独立会话，不与电脑端及手机 App 互踢）"),
    ("wechatmini", "微信小程序（独立会话，不与电脑端及手机 App 互踢）"),
    ("os_windows", "115 电脑端 Windows（注意：会与官方 115生活客户端抢号互踢）"),
    ("web", "115 网页端（注意：可能与浏览器网页端互踢或触发 IP 校验）"),
]

AUTH_ERROR_CODES = {99, 990001, 40101009, 40101010, 40101017}

# 获取下载直链与流式预览时保持一致的标准 UA，避免 CDN 校验失败返回 403
DOWNLOAD_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# 分块上传每片大小（10MB：兼顾 115 OSS 最低要求与快速响应停止）
UPLOAD_PART_SIZE = 10 * 1024 * 1024
# 可中断文件流每次读取切片大小（64KB）
READ_SLICE_SIZE = 64 * 1024


@dataclass(frozen=True)
class QrLoginSession:
    """一次 115 二维码扫码登录会话。"""

    uid: str
    time: int
    sign: str
    qrcode_url: str
    app: str

    def to_status_payload(self) -> dict[str, Any]:
        return {"uid": self.uid, "time": self.time, "sign": self.sign}


class _ControllableReadFile:
    """支持即时取消与安全暂停的只读文件包装器（实现 SupportsRead 接口）。

    每次最多以 64KB 切片读取，在每片前后都会立即响应取消/暂停信号，
    从根本上解决大文件上传时“暂停/停止无法及时停下”的问题。
    """

    def __init__(
        self,
        path: Path,
        should_cancel: Callable[[], bool] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
    ) -> None:
        self._path = path
        self._fp = open(path, "rb")
        self._should_cancel = should_cancel
        self._wait_if_paused = wait_if_paused
        self._closed = False
        self._lock = threading.Lock()

    def _check_control(self) -> None:
        if self._closed:
            raise InterruptedError("同步已取消")
        if self._should_cancel and self._should_cancel():
            raise InterruptedError("同步已取消")
        if self._wait_if_paused:
            self._wait_if_paused()
        if self._should_cancel and self._should_cancel():
            raise InterruptedError("同步已取消")

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._fp.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        self._check_control()
        return self._fp.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        self._check_control()
        # 流式小块读取，避免阻塞取消或暂停
        if size is None or size < 0:
            chunks: list[bytes] = []
            while True:
                self._check_control()
                part = self._fp.read(READ_SLICE_SIZE)
                if not part:
                    break
                chunks.append(part)
            return b"".join(chunks)

        if size <= READ_SLICE_SIZE:
            return self._fp.read(size)

        remaining = int(size)
        buf = bytearray()
        while remaining > 0:
            self._check_control()
            chunk = self._fp.read(min(READ_SLICE_SIZE, remaining))
            if not chunk:
                break
            buf.extend(chunk)
            remaining -= len(chunk)
        return bytes(buf)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                try:
                    self._fp.close()
                except Exception:
                    pass

    def __enter__(self) -> "_ControllableReadFile":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def _cookies_dict_to_str(cookie_data: dict[str, Any] | str) -> str:
    if isinstance(cookie_data, str):
        return cookie_data.strip()
    return "; ".join(f"{k}={v}" for k, v in cookie_data.items() if v is not None)


def _extract_size_bytes(val: Any) -> int:
    """容错解析 115 空间字段（支持 int/float/str 或 {'size': ...} 字典）。"""
    if isinstance(val, dict):
        val = val.get("size", 0)
    try:
        return max(0, int(float(val or 0)))
    except (TypeError, ValueError):
        return 0


def _extract_mtime(item: dict[str, Any]) -> int:
    for key in ("te", "tp", "t", "to", "upt", "uppt", "mtime", "ctime"):
        raw = item.get(key)
        if raw is None or raw == "":
            continue
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            continue
    return 0


def _parse_cloud_entry(item: dict[str, Any], fallback_parent_cid: int = 0) -> CloudEntry | None:
    """统一解析 115 webapi / proapi / search 返回的文件或文件夹条目。"""
    if not isinstance(item, dict):
        return None
    try:
        attr = normalize_attr(item, simple=True)
        name = str(attr.get("name") or "").strip()
        if name:
            is_dir = bool(attr.get("is_dir"))
            item_id = int(attr.get("id") or 0)
            parent_id = int(attr.get("parent_id") or fallback_parent_cid)
            mtime = int(attr.get("mtime") or attr.get("ctime") or 0)
            return CloudEntry(
                is_dir=is_dir,
                cid=item_id if is_dir else parent_id,
                fid="" if is_dir else str(item_id),
                name=name,
                size=0 if is_dir else max(0, int(attr.get("size") or 0)),
                pickcode=str(attr.get("pickcode") or ""),
                sha1="" if is_dir else str(attr.get("sha1") or "").upper(),
                mtime=mtime,
                parent_cid=parent_id,
            )
    except Exception:
        pass

    # 兜底手工解析
    name = str(item.get("n") or item.get("fn") or item.get("file_name") or "").strip()
    if not name:
        return None

    fid_raw = item.get("fid") or item.get("file_id") or ""
    fc = str(item.get("fc", ""))
    has_sha = bool(item.get("sha") or item.get("sha1"))
    is_file = bool(fid_raw) and (fc != "0") or (fc == "1") or has_sha
    mtime = _extract_mtime(item)
    pickcode = str(item.get("pc") or item.get("pick_code") or "")

    if not is_file:
        dir_cid_raw = item.get("cid") if item.get("cid") is not None else item.get("id")
        if dir_cid_raw is None:
            return None
        parent_raw = item.get("pid") if item.get("pid") is not None else fallback_parent_cid
        return CloudEntry(
            is_dir=True,
            cid=int(dir_cid_raw),
            fid="",
            name=name,
            size=0,
            pickcode=pickcode,
            sha1="",
            mtime=mtime,
            parent_cid=int(parent_raw),
        )

    parent_raw = (
        item.get("cid")
        if item.get("cid") is not None
        else (item.get("pid") if item.get("pid") is not None else fallback_parent_cid)
    )
    size_raw = item.get("s") if item.get("s") is not None else (item.get("fs") or 0)
    return CloudEntry(
        is_dir=False,
        cid=int(parent_raw),
        fid=str(fid_raw or item.get("id") or ""),
        name=name,
        size=max(0, int(size_raw or 0)),
        pickcode=pickcode,
        sha1=str(item.get("sha") or item.get("sha1") or "").upper(),
        mtime=mtime,
        parent_cid=int(parent_raw),
    )


def _check_auth_error(resp: Any) -> None:
    """识别 115 响应中的登录过期或风控校验错误。"""
    if not isinstance(resp, dict):
        return
    errno = resp.get("errno") or resp.get("errNo") or resp.get("code")
    if isinstance(errno, int) and errno in AUTH_ERROR_CODES:
        msg = resp.get("error") or resp.get("message") or f"登录已失效 (errno={errno})"
        raise AuthExpiredError(str(msg))
    if resp.get("state") is False:
        err_text = str(resp.get("error") or resp.get("message") or "")
        if any(k in err_text for k in ("登录", "重新登录", "过期", "验证", "风控", "911")):
            raise AuthExpiredError(err_text or "115 会话已失效，请重新扫码登录")


def create_qr_login_session(app: str = "alipaymini") -> QrLoginSession:
    """申请新的 115 扫码登录二维码令牌。"""
    resp = P115Client.login_qrcode_token()
    check_response(resp)
    data = resp["data"]
    uid = str(data["uid"])
    qrcode_url = str(data.get("qrcode") or f"https://115.com/scan/dg-{uid}")
    return QrLoginSession(
        uid=uid,
        time=int(data["time"]),
        sign=str(data["sign"]),
        qrcode_url=qrcode_url,
        app=app,
    )


def poll_qr_login_status(session: QrLoginSession) -> tuple[int, str]:
    """轮询二维码状态。"""
    resp = P115Client.login_qrcode_scan_status(session.to_status_payload())
    data = resp.get("data") or {}
    status = int(data.get("status", 0))
    status_map = {
        0: "请使用手机 115 App 扫描二维码",
        1: "已扫码，请在手机上点击“确认登录”...",
        2: "手机端已确认，正在换取会话凭据...",
        -1: "二维码已过期，请点击刷新",
        -2: "登录已在手机端取消",
    }
    return status, status_map.get(status, f"未知状态 ({status})")


def fetch_qr_login_cookies(session: QrLoginSession) -> tuple[str, str, str]:
    """在手机确认登录后，换取 Cookie 字符串及用户 ID / 昵称。"""
    resp = P115Client.login_qrcode_scan_result(session.uid, app=session.app)
    check_response(resp)
    data = resp.get("data") or {}
    cookie_obj = data.get("cookie")
    if not cookie_obj:
        raise RuntimeError(f"扫码结果未包含 Cookie: {resp}")
    cookies_str = _cookies_dict_to_str(cookie_obj)
    user_id = str(data.get("user_id") or "")
    user_name = str(data.get("user_name") or "")
    return cookies_str, user_id, user_name


class P115StorageAdapter:
    """基于 p115client 的只读浏览 + 单向增量上传适配器（实现 RemoteStorageProtocol）。"""

    def __init__(self, cookies: str) -> None:
        if not cookies or not cookies.strip():
            raise AuthExpiredError("尚未登录 115 账号")
        self._cookies = cookies.strip()
        self._client = P115Client(self._cookies)
        self._ops_lock = threading.Lock()
        self._active_sessions: set[Any] = set()
        self._active_files: set[_ControllableReadFile] = set()

    @property
    def cookies(self) -> str:
        return self._cookies

    def _register_session(self, pool: Any) -> None:
        with self._ops_lock:
            self._active_sessions.add(pool)

    def _unregister_session(self, pool: Any) -> None:
        with self._ops_lock:
            self._active_sessions.discard(pool)

    def _register_file(self, fh: _ControllableReadFile) -> None:
        with self._ops_lock:
            self._active_files.add(fh)

    def _unregister_file(self, fh: _ControllableReadFile) -> None:
        with self._ops_lock:
            self._active_files.discard(fh)

    def abort_active_operations(self) -> None:
        """强制中断当前所有正在进行的上传/网络会话，确保停止操作秒级生效。"""
        with self._ops_lock:
            files = list(self._active_files)
            sessions = list(self._active_sessions)
        for fh in files:
            try:
                fh.close()
            except Exception:
                pass
        for pool in sessions:
            try:
                pool.clear()
            except Exception:
                pass

    def verify_login(self) -> dict[str, str]:
        """校验当前 Cookie 是否有效，并返回用户信息。"""
        try:
            resp = self._client.user_my_info(timeout=15)
            _check_auth_error(resp)
            check_response(resp)
            data = resp.get("data") or {}
            uid = str(data.get("uid") or data.get("user_id") or self._client.user_id or "")
            uname = str(data.get("uname") or data.get("user_name") or f"用户_{uid}")
            return {"user_id": uid, "user_name": uname}
        except P115AuthenticationError as exc:
            raise AuthExpiredError(f"115 登录已失效: {exc}") from exc
        except AuthExpiredError:
            raise
        except Exception as exc:
            try:
                if not self._client.login_status():
                    raise AuthExpiredError("115 会话已过期，请重新扫码登录") from exc
            except AuthExpiredError:
                raise
            except Exception:
                pass
            raise RuntimeError(f"校验 115 登录状态失败: {exc}") from exc

    def get_space_info(self) -> CloudSpaceInfo:
        """获取 115 网盘总容量、已用空间与剩余空间。"""
        try:
            resp = self._client.fs_index_info(timeout=15)
            _check_auth_error(resp)
            if resp.get("state") and isinstance(resp.get("data"), dict):
                space = resp["data"].get("space_info") or resp["data"]
                total = _extract_size_bytes(space.get("all_total"))
                used = _extract_size_bytes(space.get("all_use"))
                remain = _extract_size_bytes(space.get("all_remain"))
                if total > 0:
                    if remain == 0 and total >= used:
                        remain = total - used
                    return CloudSpaceInfo(total_bytes=total, used_bytes=used, remain_bytes=remain)
        except AuthExpiredError:
            raise
        except Exception:
            pass

        try:
            resp2 = self._client.user_space_info(timeout=15)
            _check_auth_error(resp2)
            check_response(resp2)
            data = resp2.get("data") or {}
            total = _extract_size_bytes(data.get("all_total"))
            used = _extract_size_bytes(data.get("all_use"))
            remain = _extract_size_bytes(data.get("all_remain"))
            if remain == 0 and total >= used:
                remain = total - used
            return CloudSpaceInfo(total_bytes=total, used_bytes=used, remain_bytes=remain)
        except P115AuthenticationError as exc:
            raise AuthExpiredError(f"115 登录已失效: {exc}") from exc

    def _request_files_dual(self, payload: dict[str, Any]) -> dict[str, Any]:
        """双通道请求目录/文件列表：优先 webapi，异常或空响应时自动回退 proapi (fs_files_app)。"""
        last_exc: Exception | None = None
        for call in (
            lambda: self._client.fs_files(payload, timeout=20),
            lambda: self._client.fs_files_app(payload, timeout=20),
        ):
            try:
                resp = call()
                _check_auth_error(resp)
                check_response(resp)
                return resp
            except (AuthExpiredError, P115AuthenticationError) as exc:
                if isinstance(exc, AuthExpiredError):
                    raise
                raise AuthExpiredError(f"115 登录已失效: {exc}") from exc
            except Exception as exc:
                last_exc = exc
                continue
        assert last_exc is not None
        raise last_exc

    def list_dir_page(
        self,
        cid: int,
        offset: int = 0,
        limit: int = 200,
        order: str = "file_name",
        asc: int = 1,
        should_cancel: Callable[[], bool] | None = None,
    ) -> CloudPageResult:
        """分页读取指定云端目录内容（默认每页 200 个，秒级打开大目录，支持双通道回退）。"""
        if should_cancel and should_cancel():
            raise InterruptedError("已取消")
        payload = {
            "cid": int(cid),
            "limit": max(1, min(1150, int(limit))),
            "offset": max(0, int(offset)),
            "show_dir": 1,
            "cur": 1,
            "fc_mix": 0,
            "count_folders": 1,
            "o": order,
            "asc": int(asc),
            "custom_order": 1,
        }
        resp = self._request_files_dual(payload)
        raw_items = resp.get("data") or []
        entries: list[CloudEntry] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                parsed = _parse_cloud_entry(item, fallback_parent_cid=int(cid))
                if parsed is not None:
                    entries.append(parsed)

        total_count = int(resp.get("count") or len(entries))
        folder_count = int(resp.get("folder_count") or sum(1 for e in entries if e.is_dir))
        file_count = int(resp.get("file_count") or sum(1 for e in entries if not e.is_dir))
        return CloudPageResult(
            entries=entries,
            total_count=max(total_count, len(entries)),
            offset=max(0, int(offset)),
            limit=max(1, int(limit)),
            folder_count=folder_count,
            file_count=file_count,
        )

    def list_recent_uploads(self, offset: int = 0, limit: int = 200) -> CloudPageResult:
        """获取 115 网盘全盘最近上传/创建的文件列表（按上传时间倒序）。"""
        payload = {
            "cid": 0,
            "limit": max(1, min(500, int(limit))),
            "offset": max(0, int(offset)),
            "show_dir": 0,
            "cur": 0,
            "o": "user_ptime",
            "asc": 0,
            "custom_order": 1,
            "type": 99,
        }
        resp = self._request_files_dual(payload)
        raw_items = resp.get("data") or []
        entries: list[CloudEntry] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                parsed = _parse_cloud_entry(item, fallback_parent_cid=0)
                if parsed is not None and not parsed.is_dir:
                    entries.append(parsed)

        total_count = int(resp.get("count") or len(entries))
        return CloudPageResult(
            entries=entries,
            total_count=max(total_count, len(entries)),
            offset=max(0, int(offset)),
            limit=max(1, int(limit)),
            folder_count=0,
            file_count=len(entries),
        )

    def search_files(
        self, keyword: str, cid: int = 0, offset: int = 0, limit: int = 200
    ) -> CloudPageResult:
        """在 115 网盘中搜索文件与文件夹（双通道自动回退）。"""
        kw = keyword.strip()
        if not kw:
            return self.list_dir_page(cid=cid, offset=offset, limit=limit)

        payload = {
            "search_value": kw,
            "cid": int(cid),
            "limit": max(1, min(500, int(limit))),
            "offset": max(0, int(offset)),
            "fc_mix": 0,
        }
        last_exc: Exception | None = None
        resp: dict[str, Any] | None = None
        for call in (
            lambda: self._client.fs_search(payload, timeout=20),
            lambda: self._client.fs_search_app(payload, timeout=20),
        ):
            try:
                resp = call()
                _check_auth_error(resp)
                check_response(resp)
                break
            except (AuthExpiredError, P115AuthenticationError) as exc:
                if isinstance(exc, AuthExpiredError):
                    raise
                raise AuthExpiredError(f"115 登录已失效: {exc}") from exc
            except Exception as exc:
                last_exc = exc
                resp = None

        if resp is None:
            assert last_exc is not None
            raise last_exc

        raw_items = resp.get("data") or []
        entries: list[CloudEntry] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                parsed = _parse_cloud_entry(item, fallback_parent_cid=int(cid))
                if parsed is not None:
                    entries.append(parsed)

        total_count = int(resp.get("count") or len(entries))
        folder_count = sum(1 for e in entries if e.is_dir)
        file_count = len(entries) - folder_count
        return CloudPageResult(
            entries=entries,
            total_count=max(total_count, len(entries)),
            offset=max(0, int(offset)),
            limit=max(1, int(limit)),
            folder_count=folder_count,
            file_count=file_count,
        )

    def _iter_dir_items(
        self, cid: int, should_cancel: Callable[[], bool] | None = None
    ) -> list[dict[str, Any]]:
        """分页拉取某个云端目录下的所有直接子项（支持中途即时取消）。"""
        items: list[dict[str, Any]] = []
        offset = 0
        limit = 1000
        while True:
            if should_cancel and should_cancel():
                raise InterruptedError("同步已取消")
            payload = {
                "cid": int(cid),
                "limit": limit,
                "offset": offset,
                "show_dir": 1,
                "cur": 1,
                "fc_mix": 0,
            }
            resp = self._request_files_dual(payload)
            batch = resp.get("data") or []
            if not isinstance(batch, list):
                break
            items.extend(batch)
            total = int(resp.get("count") or len(items))
            offset += len(batch)
            if not batch or offset >= total:
                break
        return items

    def list_dir_entries(
        self, cid: int, should_cancel: Callable[[], bool] | None = None
    ) -> list[CloudEntry]:
        """列出指定云端目录下的全部文件夹与文件详细信息（文件夹在前，按名称排序）。"""
        items = self._iter_dir_items(cid, should_cancel=should_cancel)
        folders: list[CloudEntry] = []
        files: list[CloudEntry] = []
        for item in items:
            entry = _parse_cloud_entry(item, fallback_parent_cid=int(cid))
            if entry is None:
                continue
            if entry.is_dir:
                folders.append(entry)
            else:
                files.append(entry)

        folders.sort(key=lambda e: e.name.lower())
        files.sort(key=lambda e: e.name.lower())
        return folders + files

    def list_folders(
        self, parent_cid: int, should_cancel: Callable[[], bool] | None = None
    ) -> list[RemoteFolder]:
        """列出指定云端目录下的直接子文件夹。"""
        entries = self.list_dir_entries(parent_cid, should_cancel=should_cancel)
        return [
            RemoteFolder(cid=e.cid, name=e.name, parent_cid=int(parent_cid))
            for e in entries
            if e.is_dir
        ]

    def list_files_in_dir(
        self, cid: int, should_cancel: Callable[[], bool] | None = None
    ) -> dict[str, RemoteFileMeta]:
        """列出指定云端目录下的直接文件（键为文件名）。"""
        entries = self.list_dir_entries(cid, should_cancel=should_cancel)
        return {
            e.name: RemoteFileMeta(
                fid=e.fid,
                name=e.name,
                size=e.size,
                sha1=e.sha1,
                parent_cid=int(cid),
            )
            for e in entries
            if not e.is_dir
        }

    def create_folder(self, parent_cid: int, name: str) -> int:
        """在指定 115 目录下创建子文件夹，若已存在则自动查回其 cid。"""
        try:
            resp = self._client.fs_mkdir(name, pid=int(parent_cid), timeout=20)
            _check_auth_error(resp)
            if resp.get("state"):
                cid_val = resp.get("cid") or (resp.get("data") or {}).get("cid")
                if cid_val is not None:
                    return int(cid_val)
            if resp.get("errno") == 20004:
                for folder in self.list_folders(parent_cid):
                    if folder.name == name:
                        return folder.cid
            check_response(resp)
        except P115AuthenticationError as exc:
            raise AuthExpiredError(f"115 登录已失效: {exc}") from exc

        for folder in self.list_folders(parent_cid):
            if folder.name == name:
                return folder.cid
        raise RuntimeError(f"创建网盘目录失败: {name}")

    def get_download_url(self, pickcode: str) -> tuple[str, dict[str, str]]:
        """获取 115 云端文件的临时下载直链与所需请求头（多端通道自动回退，确保请求头一致）。"""
        if not pickcode:
            raise RuntimeError("该文件缺少提取码 (pickcode)，无法获取下载链接")

        last_exc: Exception | None = None
        for app_channel in ("chrome", "android", "os_windows", "web"):
            try:
                url_obj = self._client.download_url(
                    pickcode,
                    app=app_channel,
                    user_agent=DOWNLOAD_USER_AGENT,
                    timeout=20,
                )
                url_str = str(url_obj).strip()
                if not url_str:
                    continue
                raw_headers = url_obj.get("headers") if hasattr(url_obj, "get") else {}
                headers = {str(k): str(v) for k, v in (raw_headers or {}).items() if v}
                # 确保 UA 与获取直链时完全一致
                has_ua = any(k.lower() == "user-agent" for k in headers)
                if not has_ua:
                    headers["User-Agent"] = DOWNLOAD_USER_AGENT
                return url_str, headers
            except P115AuthenticationError as exc:
                raise AuthExpiredError(f"115 登录已失效: {exc}") from exc
            except AuthExpiredError:
                raise
            except Exception as exc:
                last_exc = exc
                continue

        raise RuntimeError(f"无法获取 115 文件下载直链: {last_exc}")

    def read_file_preview_bytes(
        self,
        entry: CloudEntry,
        max_bytes: int = 8 * 1024 * 1024,
        should_cancel: Callable[[], bool] | None = None,
    ) -> tuple[bytes, bool]:
        """流式拉取文件前 max_bytes 字节，用于内置文本/图片即时预览。

        返回:
            (data, truncated): 读取到的字节数据以及是否因超过 max_bytes 而截断。
        """
        if should_cancel and should_cancel():
            raise InterruptedError("已取消预览")

        url, headers = self.get_download_url(entry.pickcode)
        req_headers = dict(headers)
        if entry.size > max_bytes > 0:
            req_headers["Range"] = f"bytes=0-{max_bytes - 1}"

        http = urllib3.PoolManager()
        self._register_session(http)
        resp = None
        try:
            resp = http.request(
                "GET",
                url,
                headers=req_headers,
                preload_content=False,
                redirect=True,
                timeout=urllib3.Timeout(connect=15.0, read=30.0),
            )
            if resp.status not in (200, 206):
                raise RuntimeError(f"115 下载服务器返回异常状态码 HTTP {resp.status}")

            buf = bytearray()
            truncated = False
            for chunk in resp.stream(READ_SLICE_SIZE):
                if should_cancel and should_cancel():
                    raise InterruptedError("已取消预览")
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    buf.extend(chunk[: max(0, max_bytes - len(buf))])
                    truncated = True
                    break
                buf.extend(chunk)
            if entry.size > max_bytes:
                truncated = True
            return bytes(buf), truncated
        finally:
            if resp is not None:
                try:
                    resp.release_conn()
                except Exception:
                    pass
            self._unregister_session(http)
            try:
                http.clear()
            except Exception:
                pass

    def download_file_to_cache(
        self,
        entry: CloudEntry,
        dest_path: Path,
        progress_cb: Callable[[int, int, float, float | None], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Path:
        """将 115 云端文件流式下载到本地目标路径（保留请求头、校验状态码、支持即时取消）。"""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # 若缓存文件已存在且大小一致且非空（或原文件本身为 0 字节），直接复用
        if dest_path.exists() and dest_path.stat().st_size == entry.size and entry.size >= 0:
            if progress_cb:
                progress_cb(entry.size, entry.size, 0.0, 0.0)
            return dest_path

        url, headers = self.get_download_url(entry.pickcode)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

        estimator = SpeedEstimator()
        last_emit = 0.0
        downloaded = 0

        http = urllib3.PoolManager()
        self._register_session(http)
        resp = None
        try:
            resp = http.request(
                "GET",
                url,
                headers=headers,
                preload_content=False,
                redirect=True,
                timeout=urllib3.Timeout(connect=15.0, read=30.0),
            )
            if resp.status not in (200, 206):
                raise RuntimeError(f"下载失败：服务器返回 HTTP {resp.status}")

            cl = resp.headers.get("Content-Length")
            total = int(cl) if (cl and cl.isdigit()) else int(entry.size or 0)

            with open(tmp_path, "wb") as fp:
                for chunk in resp.stream(READ_SLICE_SIZE):
                    if should_cancel and should_cancel():
                        raise InterruptedError("已取消下载")
                    if not chunk:
                        continue
                    fp.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    speed = estimator.update(downloaded, now=now)
                    if progress_cb and (
                        now - last_emit >= 0.12 or (total > 0 and downloaded >= total)
                    ):
                        last_emit = now
                        eta = (
                            estimator.estimate_eta(max(0, total - downloaded))
                            if total > 0
                            else None
                        )
                        progress_cb(downloaded, total, speed, eta)

            tmp_path.replace(dest_path)
            if progress_cb:
                progress_cb(downloaded, max(downloaded, entry.size), estimator.speed_bps, 0.0)
            return dest_path
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise
        finally:
            if resp is not None:
                try:
                    resp.release_conn()
                except Exception:
                    pass
            self._unregister_session(http)
            try:
                http.clear()
            except Exception:
                pass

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
    ) -> UploadResult:
        """上传单个本地文件到 115 网盘（秒传优先 + 10MB 分片直传 + 即时暂停/停止）。

        注意：仅以只读方式读取 local_path，绝不修改本地文件。
        """
        if should_cancel and should_cancel():
            raise InterruptedError("同步已取消")
        if wait_if_paused:
            wait_if_paused()

        sent_bytes = 0

        def _reporthook(delta: int) -> None:
            nonlocal sent_bytes
            if should_cancel and should_cancel():
                raise InterruptedError("同步已取消")
            if wait_if_paused:
                wait_if_paused()
            sent_bytes = min(file_size, sent_bytes + int(delta))
            if progress_cb:
                progress_cb(sent_bytes, file_size)

        upload_session = urllib3_future.PoolManager()
        self._register_session(upload_session)
        try:
            if file_size == 0:
                resp = self._client.upload_file_sample(
                    b"",
                    pid=int(parent_cid),
                    filename=remote_name,
                    session=upload_session,
                    timeout=30,
                )
                _check_auth_error(resp)
                check_response(resp)
                if progress_cb:
                    progress_cb(0, 0)
                data = resp.get("data") or {}
                fid = str(data.get("file_id") or data.get("fid") or "")
                return UploadResult(reused=False, remote_fid=fid, remote_name=remote_name)

            partsize = UPLOAD_PART_SIZE if file_size > UPLOAD_PART_SIZE else 0
            with _ControllableReadFile(
                local_path,
                should_cancel=should_cancel,
                wait_if_paused=wait_if_paused,
            ) as controllable_file:
                self._register_file(controllable_file)
                try:
                    resp = self._client.upload_file(
                        file=controllable_file,
                        pid=int(parent_cid),
                        filename=remote_name,
                        filesha1=file_sha1,
                        filesize=file_size,
                        partsize=partsize,
                        reporthook=_reporthook,
                        session=upload_session,
                        timeout=30,
                    )
                finally:
                    self._unregister_file(controllable_file)

            _check_auth_error(resp)
            check_response(resp)
        except P115AuthenticationError as exc:
            raise AuthExpiredError(f"115 登录已失效: {exc}") from exc
        except InterruptedError:
            raise
        except BaseException as exc:
            # p115client 的 upload_file 会将中断异常包装为 MultipartUploadAbort，此处还原为取消信号
            if (
                (should_cancel and should_cancel())
                or isinstance(exc.__cause__, InterruptedError)
                or isinstance(exc.__context__, InterruptedError)
            ):
                raise InterruptedError("同步已取消") from exc
            raise
        finally:
            self._unregister_session(upload_session)
            try:
                upload_session.clear()
            except Exception:
                pass

        if progress_cb:
            progress_cb(file_size, file_size)

        reused = bool(resp.get("reuse")) or resp.get("status") == 2
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        fid = str(
            data.get("file_id")
            or data.get("fid")
            or resp.get("file_id")
            or resp.get("pick_code")
            or ""
        )
        final_name = str(data.get("file_name") or remote_name)
        return UploadResult(reused=reused, remote_fid=fid, remote_name=final_name)
