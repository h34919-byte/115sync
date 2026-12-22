"""115 网盘详细文件浏览与打开弹窗（只读浏览 + 独立缓存预览打开，绝不含删除云端功能）。"""

from __future__ import annotations

import os
import re
import shutil
import threading
import webbrowser
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app115sync.config import get_app_data_dir
from app115sync.formatting import format_bytes, format_eta, format_speed
from app115sync.sync_engine import CloudEntry, CloudSpaceInfo, RemoteStorageProtocol
from app115sync.ui.file_preview import open_cloud_file

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico", ".heic"}
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts"}
AUDIO_EXTS = {".mp3", ".flac", ".wav", ".aac", ".ogg", ".m4a", ".wma"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso"}
DOC_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".csv"}


def _get_preview_cache_dir() -> Path:
    cache_dir = get_app_data_dir() / "preview_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _safe_cache_filename(entry: CloudEntry) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", entry.name).strip() or "file"
    prefix = entry.pickcode or entry.fid or "f"
    return f"{prefix}_{cleaned}"


def _icon_and_type(entry: CloudEntry) -> tuple[str, str]:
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
    if ext:
        return "📃", f"{ext[1:].upper()} 文件"
    return "📃", "文件"


class _LoadDirWorker(QThread):
    loaded = Signal(int, list)
    failed = Signal(str)

    def __init__(
        self, storage: RemoteStorageProtocol, cid: int, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._storage = storage
        self._cid = cid

    def run(self) -> None:
        try:
            entries = self._storage.list_dir_entries(self._cid)
            self.loaded.emit(self._cid, entries)
        except Exception as exc:
            self.failed.emit(str(exc))


class _DownloadAndOpenWorker(QThread):
    progress = Signal(int, int, float, object)  # downloaded, total, speed, eta
    finished_ok = Signal(str)  # local cached file path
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


class _OpenFileProgressDialog(QDialog):
    """下载 115 云端文件到缓存并打开的进度弹窗。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        entry: CloudEntry,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("正在准备打开文件")
        self.setMinimumWidth(440)
        self.setModal(True)

        self.result_path: str = ""
        self._dest = _get_preview_cache_dir() / _safe_cache_filename(entry)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.title_label = QLabel(f"文件：{entry.name}")
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(self.title_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.detail_label = QLabel("正在向 115 请求文件直链并缓存到本地预览目录...")
        self.detail_label.setStyleSheet("color: #57606A; font-size: 12px;")
        layout.addWidget(self.detail_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self._on_cancel)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)

        self._worker = _DownloadAndOpenWorker(storage, entry, self._dest, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_progress(self, downloaded: int, total: int, speed: float, eta: object) -> None:
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            self.detail_label.setText(
                f"已缓存：{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%)   "
                f"速度：{format_speed(speed)}   预估剩余：{format_eta(eta if isinstance(eta, (int, float)) else None)}"
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText(
                f"已缓存：{format_bytes(downloaded)}   速度：{format_speed(speed)}"
            )

    def _on_done(self, path: str) -> None:
        self.result_path = path
        self.accept()

    def _on_failed(self, err: str) -> None:
        if err == "__CANCELLED__":
            self.reject()
            return
        QMessageBox.critical(self, "打开失败", f"获取或缓存 115 文件失败：\n{err}")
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


class CloudExplorerDialog(QDialog):
    """115 网盘详细文件浏览器（支持查看容量、浏览层级内容与直接打开云端文件）。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        space_info: CloudSpaceInfo | None = None,
        initial_cid: int = 0,
        initial_path: str = "/根目录",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("115 网盘文件浏览器")
        self.resize(860, 580)
        self.setMinimumSize(700, 460)

        self._storage = storage
        self._space_info = space_info
        self._all_entries: list[CloudEntry] = []
        self._worker: _LoadDirWorker | None = None

        self._stack: list[tuple[int, str]] = [(0, "根目录")]
        if initial_cid != 0:
            leaf = initial_path.strip("/").split("/")[-1] or str(initial_cid)
            self._stack.append((initial_cid, leaf))

        self._build_ui()
        self._render_space_info()
        self._load_current_dir()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        # ---- 顶部 115 硬盘容量展示条 ----
        space_frame = QFrame()
        space_frame.setStyleSheet(
            "QFrame { background-color: #FFFFFF; border: 1px solid #D0D7DE; border-radius: 8px; }"
        )
        sf_layout = QHBoxLayout(space_frame)
        sf_layout.setContentsMargins(12, 8, 12, 8)
        sf_layout.setSpacing(12)

        self.space_label = QLabel("115 硬盘容量：正在读取...")
        self.space_label.setStyleSheet("border: none; font-weight: 600; color: #1F2328;")
        sf_layout.addWidget(self.space_label)

        self.space_bar = QProgressBar()
        self.space_bar.setRange(0, 1000)
        self.space_bar.setValue(0)
        self.space_bar.setFixedWidth(180)
        self.space_bar.setTextVisible(False)
        sf_layout.addWidget(self.space_bar)

        sf_layout.addStretch(1)

        clear_cache_btn = QPushButton("清理打开缓存")
        clear_cache_btn.setToolTip("仅清理本地临时预览缓存，不影响任何同步文件或网盘文件")
        clear_cache_btn.clicked.connect(self._clear_preview_cache)
        sf_layout.addWidget(clear_cache_btn)

        root.addWidget(space_frame)

        # ---- 导航与操作栏 ----
        nav = QHBoxLayout()
        nav.setSpacing(6)

        self.root_btn = QPushButton("根目录")
        self.root_btn.clicked.connect(self._go_root)
        nav.addWidget(self.root_btn)

        self.up_btn = QPushButton("↑ 上级")
        self.up_btn.clicked.connect(self._go_up)
        nav.addWidget(self.up_btn)

        self.path_label = QLabel("/根目录")
        self.path_label.setStyleSheet(
            "background-color: #FFFFFF; border: 1px solid #D0D7DE; "
            "border-radius: 6px; padding: 5px 10px; color: #1F2328;"
        )
        nav.addWidget(self.path_label, 1)

        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("过滤当前目录...")
        self.filter_edit.setFixedWidth(160)
        self.filter_edit.textChanged.connect(self._apply_filter)
        nav.addWidget(self.filter_edit)

        self.open_btn = QPushButton("打开选中文件")
        self.open_btn.setProperty("primary", True)
        self.open_btn.clicked.connect(self._open_selected)
        nav.addWidget(self.open_btn)

        self.mkdir_btn = QPushButton("+ 新建目录")
        self.mkdir_btn.clicked.connect(self._create_folder)
        nav.addWidget(self.mkdir_btn)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self._load_current_dir)
        nav.addWidget(self.refresh_btn)

        root.addLayout(nav)

        # ---- 详细文件列表表格 ----
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["名称", "类型", "大小", "修改时间"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.doubleClicked.connect(self._on_double_clicked)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)

        root.addWidget(self.table, 1)

        # ---- 底部状态栏 ----
        bottom = QHBoxLayout()
        self.status_label = QLabel("双击文件夹进入，双击文件直接下载缓存并用系统默认程序打开。")
        self.status_label.setStyleSheet("color: #57606A; font-size: 12px;")
        bottom.addWidget(self.status_label, 1)

        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

    def _render_space_info(self) -> None:
        if self._space_info and self._space_info.total_bytes > 0:
            si = self._space_info
            self.space_label.setText(
                f"115 硬盘容量：已用 {format_bytes(si.used_bytes)} / "
                f"共 {format_bytes(si.total_bytes)}（剩余 {format_bytes(si.remain_bytes)} · {si.used_percent:.1f}%）"
            )
            self.space_bar.setValue(int(round(si.used_percent * 10)))
        else:
            self.space_label.setText("115 硬盘容量：暂未获取到容量信息")
            self.space_bar.setValue(0)

    def _current_cid(self) -> int:
        return self._stack[-1][0]

    def _current_path(self) -> str:
        if len(self._stack) == 1:
            return "/根目录"
        return "/" + "/".join(name for _, name in self._stack[1:])

    def _load_current_dir(self) -> None:
        self.path_label.setText(self._current_path())
        self.up_btn.setEnabled(len(self._stack) > 1)
        self.root_btn.setEnabled(len(self._stack) > 1)
        self.table.setRowCount(0)
        self.status_label.setText("正在加载 115 目录内容...")
        self.refresh_btn.setEnabled(False)
        self.mkdir_btn.setEnabled(False)

        self._worker = _LoadDirWorker(self._storage, self._current_cid(), self)
        self._worker.loaded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_load_failed)
        self._worker.start()

    def _on_loaded(self, cid: int, entries: list[CloudEntry]) -> None:
        if cid != self._current_cid():
            return
        self._all_entries = entries
        self.refresh_btn.setEnabled(True)
        self.mkdir_btn.setEnabled(True)
        self._apply_filter()

    def _on_load_failed(self, err: str) -> None:
        self.refresh_btn.setEnabled(True)
        self.mkdir_btn.setEnabled(True)
        self.status_label.setText(f"加载失败: {err}")
        QMessageBox.warning(self, "读取失败", f"无法读取 115 目录内容：\n{err}")

    def _apply_filter(self) -> None:
        keyword = self.filter_edit.text().strip().lower()
        shown = [
            e for e in self._all_entries if not keyword or keyword in e.name.lower()
        ]
        self.table.setRowCount(len(shown))

        dir_count = 0
        file_count = 0
        total_file_bytes = 0

        for row, entry in enumerate(shown):
            icon, type_text = _icon_and_type(entry)
            if entry.is_dir:
                dir_count += 1
            else:
                file_count += 1
                total_file_bytes += entry.size

            name_item = QTableWidgetItem(f"{icon}  {entry.name}")
            name_item.setData(Qt.ItemDataRole.UserRole, entry)
            name_item.setToolTip(entry.name)
            self.table.setItem(row, 0, name_item)

            self.table.setItem(row, 1, QTableWidgetItem(type_text))

            size_item = QTableWidgetItem("--" if entry.is_dir else format_bytes(entry.size))
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 2, size_item)

            mtime_text = (
                datetime.fromtimestamp(entry.mtime).strftime("%Y-%m-%d %H:%M")
                if entry.mtime > 0
                else "--"
            )
            self.table.setItem(row, 3, QTableWidgetItem(mtime_text))

        self.status_label.setText(
            f"共 {dir_count} 个文件夹，{file_count} 个文件"
            + (f"（本目录文件合计 {format_bytes(total_file_bytes)}）" if file_count else "")
            + "  |  双击文件夹进入，双击文件直接打开"
        )

    def _get_selected_entry(self) -> CloudEntry | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _on_double_clicked(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        if entry.is_dir:
            self.filter_edit.clear()
            self._stack.append((entry.cid, entry.name))
            self._load_current_dir()
        else:
            self._open_file_entry(entry)

    def _open_selected(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            QMessageBox.information(self, "提示", "请先选中一个文件或文件夹。")
            return
        if entry.is_dir:
            self.filter_edit.clear()
            self._stack.append((entry.cid, entry.name))
            self._load_current_dir()
        else:
            self._open_file_entry(entry)

    def _open_file_entry(self, entry: CloudEntry) -> None:
        open_cloud_file(self._storage, entry, parent=self)

    def _open_in_browser(self, entry: CloudEntry) -> None:
        try:
            url, _ = self._storage.get_download_url(entry.pickcode)
            webbrowser.open(url)
        except Exception as exc:
            QMessageBox.warning(self, "获取直链失败", str(exc))

    def _copy_download_url(self, entry: CloudEntry) -> None:
        try:
            url, _ = self._storage.get_download_url(entry.pickcode)
            QApplication.clipboard().setText(url)
            self.status_label.setText(f"已复制直链到剪贴板: {entry.name}")
        except Exception as exc:
            QMessageBox.warning(self, "获取直链失败", str(exc))

    def _show_context_menu(self, pos) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        menu = QMenu(self)
        if entry.is_dir:
            enter_act = QAction("进入文件夹", self)
            enter_act.triggered.connect(self._open_selected)
            menu.addAction(enter_act)
        else:
            open_act = QAction("打开文件（缓存并用默认程序打开）", self)
            open_act.triggered.connect(lambda: self._open_file_entry(entry))
            menu.addAction(open_act)

            browser_act = QAction("在浏览器中打开直链", self)
            browser_act.triggered.connect(lambda: self._open_in_browser(entry))
            menu.addAction(browser_act)

            copy_act = QAction("复制临时下载直链", self)
            copy_act.triggered.connect(lambda: self._copy_download_url(entry))
            menu.addAction(copy_act)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _go_root(self) -> None:
        self.filter_edit.clear()
        self._stack = [(0, "根目录")]
        self._load_current_dir()

    def _go_up(self) -> None:
        if len(self._stack) > 1:
            self.filter_edit.clear()
            self._stack.pop()
            self._load_current_dir()

    def _create_folder(self) -> None:
        name, ok = QInputDialog.getText(self, "新建 115 文件夹", "请输入文件夹名称：")
        if not ok or not name.strip():
            return
        name = name.strip()
        if any(ch in name for ch in '<>"'):
            QMessageBox.warning(self, "名称无效", '115 文件夹名不能包含 < > " 字符。')
            return
        try:
            self._storage.create_folder(self._current_cid(), name)
            self._load_current_dir()
        except Exception as exc:
            QMessageBox.critical(self, "创建失败", f"创建 115 目录失败：\n{exc}")

    def _clear_preview_cache(self) -> None:
        cache_dir = _get_preview_cache_dir()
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
        QMessageBox.information(self, "清理完成", f"已清理 {removed} 项本地预览缓存文件。")
