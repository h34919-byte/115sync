"""115 云端文件智能打开与内置内容预览组件（文本/图片直出预览、大视频流式播放、下载缓存打开）。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import webbrowser
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app115sync.config import get_app_data_dir
from app115sync.formatting import format_bytes, format_eta, format_speed
from app115sync.stream_proxy import get_stream_proxy
from app115sync.sync_engine import CloudEntry, RemoteStorageProtocol

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico"}
VIDEO_EXTS = {
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".m4v",
    ".ts",
    ".rmvb",
    ".mpg",
    ".mpeg",
}
AUDIO_EXTS = {".mp3", ".flac", ".wav", ".aac", ".ogg", ".m4a", ".wma", ".ape"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso"}
DOC_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"}
TEXT_EXTS = {
    ".txt",
    ".md",
    ".markdown",
    ".log",
    ".json",
    ".xml",
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".conf",
    ".csv",
    ".tsv",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".html",
    ".htm",
    ".css",
    ".sql",
    ".sh",
    ".bat",
    ".ps1",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".java",
    ".go",
    ".rs",
    ".nfo",
    ".srt",
    ".ass",
    ".vtt",
    ".lrc",
}

TEXT_PREVIEW_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
IMAGE_PREVIEW_MAX_BYTES = 30 * 1024 * 1024  # 30 MB
DIRECT_CACHE_OPEN_LIMIT = 120 * 1024 * 1024  # 120 MB


def get_preview_cache_dir() -> Path:
    cache_dir = get_app_data_dir() / "preview_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def clear_preview_cache() -> int:
    cache_dir = get_preview_cache_dir()
    removed = 0
    for item in cache_dir.iterdir():
        try:
            if item.is_file():
                item.unlink()
                removed += 1
            elif item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


def safe_cache_filename(entry: CloudEntry) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", entry.name).strip() or "file"
    prefix = entry.pickcode or entry.fid or "f"
    return f"{prefix}_{cleaned}"


def file_icon_and_type(entry: CloudEntry) -> tuple[str, str]:
    if entry.is_dir:
        return "📁", "文件夹"
    ext = Path(entry.name).suffix.lower()
    if ext in IMAGE_EXTS:
        return "🖼️", f"{ext[1:].upper()} 图片"
    if ext in VIDEO_EXTS:
        return "🎬", f"{ext[1:].upper()} 视频"
    if ext in AUDIO_EXTS:
        return "🎵", f"{ext[1:].upper()} 音频"
    if ext in ARCHIVE_EXTS:
        return "📦", f"{ext[1:].upper()} 压缩包"
    if ext in DOC_EXTS:
        return "📄", f"{ext[1:].upper()} 文档"
    if ext in TEXT_EXTS:
        return "📝", f"{ext[1:].upper()} 文本"
    if ext:
        return "📃", f"{ext[1:].upper()} 文件"
    return "📃", "文件"


def decode_text_bytes(raw: bytes) -> tuple[str, str]:
    """智能检测并解码文本字节内容，返回 (解码文本, 编码名)。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(容错)"


def detect_external_media_players() -> list[tuple[str, Path]]:
    """探测 Windows 本机常见支持直链流式播放的外部播放器（PotPlayer / VLC / mpv）。"""
    if os.name != "nt":
        return []
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")

    candidates: list[tuple[str, list[Path]]] = [
        (
            "PotPlayer",
            [
                Path(pf) / "DAUM" / "PotPlayer" / "PotPlayerMini64.exe",
                Path(pf86) / "DAUM" / "PotPlayer" / "PotPlayerMini.exe",
            ],
        ),
        (
            "VLC",
            [
                Path(pf) / "VideoLAN" / "VLC" / "vlc.exe",
                Path(pf86) / "VideoLAN" / "VLC" / "vlc.exe",
            ],
        ),
        (
            "mpv",
            [
                Path(pf) / "mpv" / "mpv.exe",
                Path(local) / "Programs" / "mpv" / "mpv.exe",
            ],
        ),
    ]
    found: list[tuple[str, Path]] = []
    for label, paths in candidates:
        for p in paths:
            if p.is_file():
                found.append((label, p))
                break
        else:
            which = shutil.which(label.lower())
            if which:
                found.append((label, Path(which)))
    return found


def open_local_file_with_system(path: str | Path, parent: QWidget | None = None) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            webbrowser.open(Path(path).as_uri())
    except Exception as exc:
        QMessageBox.warning(
            parent,
            "无法直接打开",
            f"文件已保存至：\n{path}\n\n但调用系统默认程序失败：{exc}",
        )


# ==================== 后台线程 ====================


class _PreviewBytesWorker(QThread):
    loaded = Signal(bytes, bool)
    failed = Signal(str)

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        max_bytes: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._storage = storage
        self._entry = entry
        self._max_bytes = max_bytes
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            data, truncated = self._storage.read_file_preview_bytes(
                self._entry,
                max_bytes=self._max_bytes,
                should_cancel=self._cancel_event.is_set,
            )
            self.loaded.emit(data, truncated)
        except InterruptedError:
            self.failed.emit("__CANCELLED__")
        except Exception as exc:
            self.failed.emit(str(exc))


class _DownloadWorker(QThread):
    progress = Signal(int, int, float, object)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        dest_path: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._storage = storage
        self._entry = entry
        self._dest_path = dest_path
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            saved = self._storage.download_file_to_cache(
                entry=self._entry,
                dest_path=self._dest_path,
                progress_cb=lambda d, t, spd, eta: self.progress.emit(d, t, spd, eta),
                should_cancel=self._cancel_event.is_set,
            )
            self.finished_ok.emit(str(saved))
        except InterruptedError:
            self.failed.emit("__CANCELLED__")
        except Exception as exc:
            self.failed.emit(str(exc))


# ==================== 下载弹窗 ====================


class DownloadProgressDialog(QDialog):
    """带实时速度与即时取消的 115 文件下载弹窗。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        dest_path: Path | None = None,
        title: str = "正在准备打开文件",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(460)
        self.setModal(True)

        self.result_path: str = ""
        self._dest = dest_path or (get_preview_cache_dir() / safe_cache_filename(entry))

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.title_label = QLabel(f"文件：{entry.name}（{format_bytes(entry.size)}）")
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(self.title_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.detail_label = QLabel("正在向 115 获取下载直链并建立传输...")
        self.detail_label.setStyleSheet("color: #57606A; font-size: 12px;")
        layout.addWidget(self.detail_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self._on_cancel)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)

        self._worker = _DownloadWorker(storage, entry, self._dest, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_progress(self, downloaded: int, total: int, speed: float, eta: object) -> None:
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            eta_txt = format_eta(eta if isinstance(eta, (int, float)) else None)
            self.detail_label.setText(
                f"进度：{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%)   "
                f"速度：{format_speed(speed)}   剩余：{eta_txt}"
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText(
                f"已下载：{format_bytes(downloaded)}   速度：{format_speed(speed)}"
            )

    def _on_done(self, path: str) -> None:
        self.result_path = path
        self.accept()

    def _on_failed(self, err: str) -> None:
        if err == "__CANCELLED__":
            self.reject()
            return
        QMessageBox.critical(self, "下载失败", f"获取或下载 115 文件失败：\n{err}")
        self.reject()

    def _on_cancel(self) -> None:
        self.cancel_btn.setEnabled(False)
        self.detail_label.setText("正在取消...")
        self._worker.cancel()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(1500)
        super().closeEvent(event)


# ==================== 内置文本内容预览窗 ====================


class TextPreviewDialog(QDialog):
    """内置文本/代码/字幕/日志文件内容直出预览窗。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"文件内容预览 - {entry.name}")
        self.resize(820, 580)
        self._storage = storage
        self._entry = entry
        self._raw_bytes: bytes | None = None

        root = QVBoxLayout(self)
        root.setSpacing(8)

        top = QHBoxLayout()
        self.info_label = QLabel(
            f"📝 {entry.name}  ({format_bytes(entry.size)})  ·  正在读取文件内容..."
        )
        self.info_label.setStyleSheet("font-weight: 600; color: #1F2328;")
        top.addWidget(self.info_label, 1)

        self.wrap_chk = QCheckBox("自动换行")
        self.wrap_chk.setChecked(True)
        self.wrap_chk.toggled.connect(self._toggle_wrap)
        top.addWidget(self.wrap_chk)

        copy_btn = QPushButton("复制全文")
        copy_btn.clicked.connect(self._copy_all)
        top.addWidget(copy_btn)

        save_btn = QPushButton("另存为...")
        save_btn.clicked.connect(self._save_as)
        top.addWidget(save_btn)

        sys_btn = QPushButton("系统程序打开")
        sys_btn.setProperty("primary", True)
        sys_btn.clicked.connect(self._open_with_system)
        top.addWidget(sys_btn)
        root.addLayout(top)

        self.editor = QPlainTextEdit()
        self.editor.setReadOnly(True)
        self.editor.setPlaceholderText("正在从 115 网盘流式读取文件内容，请稍候...")
        self.editor.setStyleSheet(
            "QPlainTextEdit { font-family: 'Consolas', 'Microsoft YaHei UI', monospace; font-size: 13px; }"
        )
        root.addWidget(self.editor, 1)

        self._worker = _PreviewBytesWorker(storage, entry, TEXT_PREVIEW_MAX_BYTES, self)
        self._worker.loaded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _toggle_wrap(self, checked: bool) -> None:
        self.editor.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth
            if checked
            else QPlainTextEdit.LineWrapMode.NoWrap
        )

    def _on_loaded(self, data: bytes, truncated: bool) -> None:
        self._raw_bytes = data
        text, enc = decode_text_bytes(data)
        self.editor.setPlainText(text)
        extra = "（文件较大，仅预览前 2 MB，可点击右上角另存查看全部）" if truncated else ""
        self.info_label.setText(
            f"📝 {self._entry.name}  ({format_bytes(self._entry.size)} · 编码 {enc}){extra}"
        )

    def _on_failed(self, err: str) -> None:
        if err == "__CANCELLED__":
            return
        self.info_label.setText(f"读取失败：{err}")
        self.editor.setPlainText(f"无法读取文件内容：\n{err}")

    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self.editor.toPlainText())

    def _save_as(self) -> None:
        download_cloud_file_as(self._storage, self._entry, self)

    def _open_with_system(self) -> None:
        cache_path = get_preview_cache_dir() / safe_cache_filename(self._entry)
        if self._raw_bytes is not None and len(self._raw_bytes) == self._entry.size:
            cache_path.write_bytes(self._raw_bytes)
            open_local_file_with_system(cache_path, self)
            return
        dlg = DownloadProgressDialog(self._storage, self._entry, cache_path, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_path:
            open_local_file_with_system(dlg.result_path, self)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(1200)
        super().closeEvent(event)


# ==================== 内置图片内容预览窗 ====================


class ImagePreviewDialog(QDialog):
    """内置图片直出预览窗（支持窗口缩放自适应、另存与系统相册打开）。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"图片预览 - {entry.name}")
        self.resize(860, 620)
        self._storage = storage
        self._entry = entry
        self._raw_bytes: bytes | None = None
        self._pixmap: QPixmap | None = None

        root = QVBoxLayout(self)
        root.setSpacing(8)

        top = QHBoxLayout()
        self.info_label = QLabel(f"🖼️ {entry.name}  ({format_bytes(entry.size)})  ·  正在加载图片...")
        self.info_label.setStyleSheet("font-weight: 600; color: #1F2328;")
        top.addWidget(self.info_label, 1)

        save_btn = QPushButton("另存为...")
        save_btn.clicked.connect(lambda: download_cloud_file_as(self._storage, self._entry, self))
        top.addWidget(save_btn)

        sys_btn = QPushButton("系统程序打开")
        sys_btn.setProperty("primary", True)
        sys_btn.clicked.connect(self._open_with_system)
        top.addWidget(sys_btn)
        root.addLayout(top)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setStyleSheet("QScrollArea { background-color: #111827; border-radius: 8px; }")

        self.image_label = QLabel("正在加载图片内容...")
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setStyleSheet("color: #E5E7EB; font-size: 14px;")
        self.scroll.setWidget(self.image_label)
        root.addWidget(self.scroll, 1)

        self._worker = _PreviewBytesWorker(storage, entry, IMAGE_PREVIEW_MAX_BYTES, self)
        self._worker.loaded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_loaded(self, data: bytes, _truncated: bool) -> None:
        self._raw_bytes = data
        pm = QPixmap()
        if pm.loadFromData(data):
            self._pixmap = pm
            self.info_label.setText(
                f"🖼️ {self._entry.name}  ({pm.width()} × {pm.height()} · {format_bytes(self._entry.size)})"
            )
            self._render_scaled()
        else:
            self.info_label.setText(f"🖼️ {self._entry.name}（内置解码器不支持此格式，请点击系统程序打开）")
            self.image_label.setText("当前图片格式无法内置预览，请点击右上角「系统程序打开」。")

    def _render_scaled(self) -> None:
        if self._pixmap is None:
            return
        vp = self.scroll.viewport().size()
        target_w = max(200, vp.width() - 24)
        target_h = max(200, vp.height() - 24)
        scaled = self._pixmap.scaled(
            target_w,
            target_h,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.image_label.setPixmap(scaled)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._render_scaled()

    def _on_failed(self, err: str) -> None:
        if err == "__CANCELLED__":
            return
        self.info_label.setText(f"加载失败：{err}")
        self.image_label.setText(f"无法读取图片内容：\n{err}")

    def _open_with_system(self) -> None:
        cache_path = get_preview_cache_dir() / safe_cache_filename(self._entry)
        if self._raw_bytes is not None and len(self._raw_bytes) == self._entry.size:
            cache_path.write_bytes(self._raw_bytes)
            open_local_file_with_system(cache_path, self)
            return
        dlg = DownloadProgressDialog(self._storage, self._entry, cache_path, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_path:
            open_local_file_with_system(dlg.result_path, self)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(1200)
        super().closeEvent(event)


# ==================== 音视频与大文件打开方式对话框 ====================


class LargeFileOpenDialog(QDialog):
    """视频/音频及大文件打开选择框（支持外部播放器直接流式播放，避免先下 20GB 才能看）。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("打开云端文件")
        self.setMinimumWidth(500)
        self._storage = storage
        self._entry = entry
        self._players = detect_external_media_players()

        root = QVBoxLayout(self)
        root.setSpacing(12)

        icon, type_text = file_icon_and_type(entry)
        card = QFrame()
        card.setStyleSheet(
            "QFrame { background-color: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 8px; }"
        )
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(12, 10, 12, 10)
        name_lbl = QLabel(f"{icon}  {entry.name}")
        name_lbl.setWordWrap(True)
        name_lbl.setStyleSheet("border: none; font-weight: 600; font-size: 14px; color: #0F172A;")
        c_lay.addWidget(name_lbl)

        meta_lbl = QLabel(f"类型：{type_text}   |   大小：{format_bytes(entry.size)}")
        meta_lbl.setStyleSheet("border: none; color: #475569; font-size: 12px;")
        c_lay.addWidget(meta_lbl)
        root.addWidget(card)

        ext = Path(entry.name).suffix.lower()
        is_media = ext in VIDEO_EXTS or ext in AUDIO_EXTS

        hint = QLabel(
            "该文件为音视频或体积较大，推荐直接在线流式播放/打开直链，或选择下载到本地文件夹："
            if is_media
            else "该文件体积较大，推荐选择保存到本地目录后打开，或直接复制下载直链："
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #475569;")
        root.addWidget(hint)

        if is_media and self._players:
            player_row = QHBoxLayout()
            for label, exe_path in self._players:
                btn = QPushButton(f"▶ 用 {label} 在线流式播放（免下载）")
                btn.setProperty("primary", True)
                btn.clicked.connect(
                    lambda _checked=False, p=exe_path, n=label: self._play_with_player(n, p)
                )
                player_row.addWidget(btn)
            root.addLayout(player_row)

        action_row = QHBoxLayout()
        browser_btn = QPushButton("在浏览器打开直链")
        if is_media and not self._players:
            browser_btn.setProperty("primary", True)
        browser_btn.clicked.connect(self._open_in_browser)
        action_row.addWidget(browser_btn)

        copy_btn = QPushButton("复制直链")
        copy_btn.clicked.connect(self._copy_url)
        action_row.addWidget(copy_btn)

        download_btn = QPushButton("下载到本地并打开...")
        if not is_media:
            download_btn.setProperty("primary", True)
        download_btn.clicked.connect(self._download_and_open)
        action_row.addWidget(download_btn)
        root.addLayout(action_row)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("取消")
        close_btn.clicked.connect(self.reject)
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def _play_with_player(self, player_name: str, exe_path: Path) -> None:
        try:
            # 通过内置 127.0.0.1 流式代理转发 Range 请求并自动附带 115 所需 UA/Cookie，
            # 彻底避免 PotPlayer / VLC 等播放器直接访问 115 直链报 403「服务器已关闭或地址错误」
            local_url = get_stream_proxy().register(
                self._storage, self._entry, prefetch=True
            )
            subprocess.Popen([str(exe_path), local_url], close_fds=True)
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "流式播放失败", f"调用 {player_name} 失败：\n{exc}")

    def _open_in_browser(self) -> None:
        try:
            local_url = get_stream_proxy().register(
                self._storage, self._entry, prefetch=True
            )
            webbrowser.open(local_url)
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "打开失败", str(exc))

    def _copy_url(self) -> None:
        try:
            local_url = get_stream_proxy().register(
                self._storage, self._entry, prefetch=True
            )
            QApplication.clipboard().setText(local_url)
            QMessageBox.information(
                self,
                "已复制本机播放地址",
                "已复制本机流式代理地址到剪贴板（可直接粘贴进 PotPlayer / VLC / 浏览器播放，"
                "需保持 115sync 在后台运行）。",
            )
        except Exception as exc:
            QMessageBox.warning(self, "获取地址失败", str(exc))

    def _download_and_open(self) -> None:
        saved = download_cloud_file_as(self._storage, self._entry, self)
        if saved:
            open_local_file_with_system(saved, self)
            self.accept()


# ==================== 统一入口函数 ====================


def download_cloud_file_as(
    storage: RemoteStorageProtocol,
    entry: CloudEntry,
    parent: QWidget | None = None,
) -> str:
    """弹出保存位置选择框并下载 115 云端文件，返回本地保存路径（取消返回空字符串）。"""
    default_dir = Path.home() / "Downloads"
    default_target = str((default_dir if default_dir.exists() else Path.home()) / entry.name)
    save_path, _ = QFileDialog.getSaveFileName(parent, "保存 115 文件到本地", default_target)
    if not save_path:
        return ""
    dlg = DownloadProgressDialog(
        storage=storage,
        entry=entry,
        dest_path=Path(save_path),
        title="正在下载 115 文件",
        parent=parent,
    )
    if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_path:
        return dlg.result_path
    return ""


def open_cloud_file(
    storage: RemoteStorageProtocol,
    entry: CloudEntry,
    parent: QWidget | None = None,
) -> None:
    """根据文件类型与大小智能打开 115 云端文件并直接展示内容。"""
    ext = Path(entry.name).suffix.lower()

    if ext in TEXT_EXTS:
        dlg = TextPreviewDialog(storage, entry, parent=parent)
        dlg.exec()
        return

    if ext in IMAGE_EXTS and entry.size <= IMAGE_PREVIEW_MAX_BYTES:
        dlg = ImagePreviewDialog(storage, entry, parent=parent)
        dlg.exec()
        return

    if ext in VIDEO_EXTS or ext in AUDIO_EXTS or entry.size > DIRECT_CACHE_OPEN_LIMIT:
        dlg = LargeFileOpenDialog(storage, entry, parent=parent)
        dlg.exec()
        return

    cache_path = get_preview_cache_dir() / safe_cache_filename(entry)
    dlg = DownloadProgressDialog(storage, entry, cache_path, parent=parent)
    if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_path:
        open_local_file_with_system(dlg.result_path, parent=parent)
