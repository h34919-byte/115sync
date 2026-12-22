"""本机 127.0.0.1 流式播放代理（解决 PotPlayer/VLC/浏览器因 UA/Cookie 校验导致 403 无法播放的问题）。

工作原理：
1. 仅监听 127.0.0.1 随机端口，外部网络无法访问，并使用随机 Token 隔离路径。
2. 播放器（如 PotPlayer / VLC / mpv）直接访问本机 HTTP URL，正常发送 HEAD/GET/Range 拖动请求。
3. 代理层自动携带 115 直链严格要求的 User-Agent 与 Cookie 请求头向上游 CDN 拉流并透传 Range，
   遇到 403/直链过期时自动刷新直链并无感重试。
"""

from __future__ import annotations

import mimetypes
import secrets
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import quote, unquote, urlparse

import urllib3

from app115sync.sync_engine import CloudEntry, RemoteStorageProtocol

_CACHE_TTL_SEC = 240.0  # 直链缓存 4 分钟，遇 403 时立即刷新
_STREAM_CHUNK_SIZE = 128 * 1024  # 128KB 流式转发块，兼顾 4K 蓝光码率与低内存占用


@dataclass
class _RegisteredStream:
    token: str
    storage: RemoteStorageProtocol
    entry: CloudEntry
    cached_url: str = ""
    cached_headers: dict[str, str] | None = None
    cached_at: float = 0.0
    lock: threading.Lock = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.lock is None:
            self.lock = threading.Lock()


class LocalStreamProxy:
    """线程安全的本机 HTTP/1.1 Range 流式转发代理（单实例复用）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: dict[str, _RegisteredStream] = {}
        self._pickcode_to_token: dict[tuple[int, str], str] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0
        self._http = urllib3.PoolManager(
            num_pools=16,
            maxsize=16,
            retries=False,
        )

    @property
    def port(self) -> int:
        return self._port

    def ensure_started(self) -> int:
        with self._lock:
            if self._server is not None and self._port > 0:
                return self._port

            proxy_ref = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args) -> None:  # noqa: A002
                    # 静默标准 stderr 日志
                    return

                def do_HEAD(self) -> None:  # noqa: N802
                    proxy_ref._handle_request(self, send_body=False)

                def do_GET(self) -> None:  # noqa: N802
                    proxy_ref._handle_request(self, send_body=True)

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            server.daemon_threads = True
            server.allow_reuse_address = True
            self._server = server
            self._port = int(server.server_address[1])
            self._thread = threading.Thread(
                target=server.serve_forever,
                name="115syncStreamProxy",
                daemon=True,
            )
            self._thread.start()
            return self._port

    def register(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        *,
        prefetch: bool = True,
    ) -> str:
        """注册云端文件并返回本机可播放的 HTTP 流式 URL。

        若 prefetch=True，会提前换取一次 115 直链，若账号异常或提取码无效立即抛错给界面。
        """
        port = self.ensure_started()
        key = (id(storage), entry.pickcode or entry.fid)
        with self._lock:
            existing_token = self._pickcode_to_token.get(key)
            if existing_token and existing_token in self._streams:
                reg = self._streams[existing_token]
            else:
                token = secrets.token_urlsafe(12)
                reg = _RegisteredStream(token=token, storage=storage, entry=entry)
                self._streams[token] = reg
                self._pickcode_to_token[key] = token

        if prefetch:
            self._resolve_upstream(reg, force_refresh=False)

        safe_name = quote(entry.name, safe=".-_()[]")
        return f"http://127.0.0.1:{port}/stream/{reg.token}/{safe_name}"

    def _resolve_upstream(
        self, reg: _RegisteredStream, force_refresh: bool = False
    ) -> tuple[str, dict[str, str]]:
        now = time.monotonic()
        with reg.lock:
            if (
                not force_refresh
                and reg.cached_url
                and reg.cached_headers is not None
                and (now - reg.cached_at) < _CACHE_TTL_SEC
            ):
                return reg.cached_url, dict(reg.cached_headers)
            url, headers = reg.storage.get_download_url(reg.entry.pickcode)
            reg.cached_url = url
            reg.cached_headers = dict(headers)
            reg.cached_at = time.monotonic()
            return url, dict(headers)

    def _lookup_stream(self, path: str) -> _RegisteredStream | None:
        parsed = urlparse(path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2 or parts[0] != "stream":
            return None
        token = unquote(parts[1])
        with self._lock:
            return self._streams.get(token)

    def _open_upstream(
        self,
        reg: _RegisteredStream,
        range_header: str | None,
        method: str,
    ) -> urllib3.BaseHTTPResponse:
        last_resp: urllib3.BaseHTTPResponse | None = None
        for attempt in range(2):
            url, base_headers = self._resolve_upstream(reg, force_refresh=(attempt > 0))
            req_headers = dict(base_headers)
            if range_header:
                req_headers["Range"] = range_header
            elif method == "HEAD":
                # 部分 115 CDN 节点不支持 HEAD 或返回空，使用 Range: bytes=0-0 更稳妥
                req_headers["Range"] = "bytes=0-0"

            req_method = "GET" if (method == "HEAD" and not range_header) else method
            resp = self._http.request(
                req_method,
                url,
                headers=req_headers,
                preload_content=False,
                redirect=True,
                timeout=urllib3.Timeout(connect=15.0, read=60.0),
            )
            if resp.status in (200, 206):
                return resp
            if resp.status in (401, 403, 410) and attempt == 0:
                try:
                    resp.release_conn()
                except Exception:
                    pass
                continue
            last_resp = resp
            break
        assert last_resp is not None
        return last_resp

    def _handle_request(self, handler: BaseHTTPRequestHandler, send_body: bool) -> None:
        reg = self._lookup_stream(handler.path)
        if reg is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Stream not found")
            return

        range_header = handler.headers.get("Range")
        upstream = None
        try:
            upstream = self._open_upstream(
                reg=reg,
                range_header=range_header,
                method="GET" if send_body else "HEAD",
            )

            content_type = (
                upstream.headers.get("Content-Type")
                or mimetypes.guess_type(reg.entry.name)[0]
                or "application/octet-stream"
            )

            # 对 HEAD 请求，用已知文件总大小返回标准 200 + Accept-Ranges: bytes
            if not send_body:
                total_len = reg.entry.size
                cr = upstream.headers.get("Content-Range", "")
                if "/" in cr:
                    tail = cr.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        total_len = int(tail)
                elif upstream.headers.get("Content-Length", "").isdigit() and not range_header:
                    total_len = int(upstream.headers["Content-Length"])

                handler.send_response(HTTPStatus.OK)
                handler.send_header("Content-Type", content_type)
                handler.send_header("Accept-Ranges", "bytes")
                if total_len > 0:
                    handler.send_header("Content-Length", str(total_len))
                handler.send_header("Connection", "close")
                handler.end_headers()
                return

            if upstream.status not in (200, 206):
                handler.send_error(
                    upstream.status, f"Upstream 115 CDN returned HTTP {upstream.status}"
                )
                return

            handler.send_response(upstream.status)
            handler.send_header("Content-Type", content_type)
            handler.send_header("Accept-Ranges", "bytes")
            for hdr in ("Content-Length", "Content-Range", "ETag", "Last-Modified"):
                val = upstream.headers.get(hdr)
                if val:
                    handler.send_header(hdr, val)
            handler.send_header("Connection", "close")
            handler.end_headers()

            for chunk in upstream.stream(_STREAM_CHUNK_SIZE):
                if not chunk:
                    continue
                handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            # 播放器在探测头部或快进/拖动进度条时会主动断开旧连接，属于正常行为
            return
        except Exception as exc:
            try:
                handler.send_error(HTTPStatus.BAD_GATEWAY, f"115 stream error: {exc}")
            except Exception:
                pass
        finally:
            if upstream is not None:
                try:
                    upstream.release_conn()
                except Exception:
                    pass

    def shutdown(self) -> None:
        with self._lock:
            server = self._server
            self._server = None
            self._port = 0
            self._streams.clear()
            self._pickcode_to_token.clear()
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        try:
            self._http.clear()
        except Exception:
            pass


_GLOBAL_PROXY: LocalStreamProxy | None = None
_GLOBAL_PROXY_LOCK = threading.Lock()


def get_stream_proxy() -> LocalStreamProxy:
    """获取进程级共享的本机流式播放代理。"""
    global _GLOBAL_PROXY
    with _GLOBAL_PROXY_LOCK:
        if _GLOBAL_PROXY is None:
            _GLOBAL_PROXY = LocalStreamProxy()
        return _GLOBAL_PROXY


def shutdown_stream_proxy() -> None:
    """应用退出时关闭本机流式播放代理。"""
    global _GLOBAL_PROXY
    with _GLOBAL_PROXY_LOCK:
        proxy = _GLOBAL_PROXY
        _GLOBAL_PROXY = None
    if proxy is not None:
        proxy.shutdown()
