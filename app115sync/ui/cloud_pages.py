"""嵌入主窗口右侧的 115 网盘页面：「全部文件」与「最近上传」。"""

from __future__ import annotations

import time
import webbrowser
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app115sync.database import StateDatabase, SyncedFileRecord
from app115sync.formatting import format_bytes
from app115sync.stream_proxy import get_stream_proxy
from app115sync.sync_engine import AuthExpiredError, CloudEntry, CloudPageResult, RemoteStorageProtocol
from app115sync.ui.file_preview import (
    download_cloud_file_as,
    file_icon_and_type,
    open_cloud_file,
)


class _CloudListWorker(QThread):
    """后台分页拉取 115 目录列表 / 搜索结果 / 最近上传列表。"""

    loaded = Signal(int, object)  # req_id, CloudPageResult
    failed = Signal(int, str, bool)  # req_id, err_msg, is_auth_error

    def __init__(
        self,
        req_id: int,
        storage: RemoteStorageProtocol,
        mode: str,  # "dir" | "search" | "recent"
        cid: int = 0,
        keyword: str = "",
        offset: int = 0,
        limit: int = 200,
        order: str = "user_ptime",
        asc: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._req_id = req_id
        self._storage = storage
        self._mode = mode
        self._cid = cid
        self._keyword = keyword
        self._offset = offset
        self._limit = limit
        self._order = order
        self._asc = asc

    def run(self) -> None:
        try:
            if self._mode == "recent":
                res = self._storage.list_recent_uploads(offset=self._offset, limit=self._limit)
            elif self._mode == "search" and self._keyword.strip():
                res = self._storage.search_files(
                    keyword=self._keyword.strip(),
                    cid=self._cid,
                    offset=self._offset,
                    limit=self._limit,
                )
            else:
                res = self._storage.list_dir_page(
                    cid=self._cid,
                    offset=self._offset,
                    limit=self._limit,
                    order=self._order,
                    asc=self._asc,
                )
            self.loaded.emit(self._req_id, res)
        except AuthExpiredError as exc:
            self.failed.emit(self._req_id, str(exc), True)
        except Exception as exc:
            self.failed.emit(self._req_id, str(exc), False)


def _format_mtime(ts: int) -> str:
    if ts <= 0:
        return "--"
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "--"


class AllFilesPage(QWidget):
    """「全部文件」页面：仿 115 官方布局，支持分页浏览、搜索、新建文件夹、上传及内置文件打开预览。"""

    upload_files_requested = Signal(list, int, str)  # list[str], target_cid, target_path
    create_sync_task_for_dir = Signal(int, str)  # target_cid, target_path
    auth_expired = Signal(str)

    PAGE_SIZE = 200

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._storage: RemoteStorageProtocol | None = None
        self._stack: list[tuple[int, str]] = [(0, "根目录")]
        self._offset = 0
        self._total_count = 0
        self._search_keyword = ""
        self._req_seq = 0
        self._worker: _CloudListWorker | None = None
        self._entries: list[CloudEntry] = []

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 10)
        root.setSpacing(10)

        # ---- 顶部操作栏（上传 / +新建 / 搜索框 / 排序 / 刷新） ----
        action_bar = QHBoxLayout()
        action_bar.setSpacing(10)

        self.upload_btn = QPushButton("☁  上传")
        self.upload_btn.setProperty("primary", True)
        self.upload_btn.setProperty("pill", True)
        self.upload_btn.setToolTip("选择本地文件直接上传到当前 115 目录（可在左侧「传输管理」查看进度与暂停/停止）")
        self.upload_btn.clicked.connect(self._on_upload_clicked)
        action_bar.addWidget(self.upload_btn)

        self.mkdir_btn = QPushButton("+ 新建文件夹")
        self.mkdir_btn.clicked.connect(self._on_create_folder)
        action_bar.addWidget(self.mkdir_btn)

        self.open_btn = QPushButton("打开 / 预览")
        self.open_btn.clicked.connect(self._open_selected)
        action_bar.addWidget(self.open_btn)

        action_bar.addStretch(1)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("SearchBox")
        self.search_edit.setPlaceholderText("🔍  搜索文件（回车搜索）")
        self.search_edit.setFixedWidth(240)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.returnPressed.connect(self._on_search_triggered)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        action_bar.addWidget(self.search_edit)

        self.sort_combo = QComboBox()
        self.sort_combo.addItem("名称 A→Z", ("file_name", 1))
        self.sort_combo.addItem("名称 Z→A", ("file_name", 0))
        self.sort_combo.addItem("修改时间 ↓", ("user_ptime", 0))
        self.sort_combo.addItem("修改时间 ↑", ("user_ptime", 1))
        self.sort_combo.addItem("大小 ↓", ("file_size", 0))
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        action_bar.addWidget(self.sort_combo)

        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setFixedWidth(36)
        self.refresh_btn.setToolTip("刷新当前目录")
        self.refresh_btn.clicked.connect(self.reload_current)
        action_bar.addWidget(self.refresh_btn)

        root.addLayout(action_bar)

        # ---- 面包屑路径导航栏 ----
        bc_row = QHBoxLayout()
        bc_row.setContentsMargins(0, 2, 0, 2)
        bc_row.setSpacing(4)

        self.up_btn = QPushButton("← 上级")
        self.up_btn.setProperty("breadcrumb", True)
        self.up_btn.clicked.connect(self._go_up)
        bc_row.addWidget(self.up_btn)

        self.breadcrumb_host = QWidget()
        self.breadcrumb_layout = QHBoxLayout(self.breadcrumb_host)
        self.breadcrumb_layout.setContentsMargins(0, 0, 0, 0)
        self.breadcrumb_layout.setSpacing(2)
        bc_row.addWidget(self.breadcrumb_host)

        bc_row.addStretch(1)

        self.hint_label = QLabel("")
        self.hint_label.setStyleSheet("color: #6B7280; font-size: 12px;")
        bc_row.addWidget(self.hint_label)

        root.addLayout(bc_row)

        # ---- 文件列表表格（名称 / 大小 / 修改时间） ----
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["名称", "大小", "修改时间"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.setShowGrid(False)
        self.table.doubleClicked.connect(self._on_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(1, 115)
        self.table.setColumnWidth(2, 150)

        root.addWidget(self.table, 1)

        # ---- 底部分页与统计栏（还原截图底部样式） ----
        footer_line = QFrame()
        footer_line.setFrameShape(QFrame.Shape.HLine)
        footer_line.setStyleSheet("color: #EEF0F4;")
        root.addWidget(footer_line)

        footer = QHBoxLayout()
        footer.setContentsMargins(2, 4, 2, 2)
        footer.setSpacing(10)

        self.prev_btn = QPushButton("上一页")
        self.prev_btn.setProperty("flatlink", True)
        self.prev_btn.clicked.connect(self._prev_page)
        footer.addWidget(self.prev_btn)

        self.next_btn = QPushButton("下一页")
        self.next_btn.setProperty("flatlink", True)
        self.next_btn.clicked.connect(self._next_page)
        footer.addWidget(self.next_btn)

        self.page_info_label = QLabel(f"每页 {self.PAGE_SIZE} 个  共 0 个")
        self.page_info_label.setStyleSheet("color: #6B7280; font-size: 12px;")
        footer.addWidget(self.page_info_label)

        footer.addStretch(1)

        self.summary_label = QLabel("请先登录 115 账号")
        self.summary_label.setStyleSheet("color: #6B7280; font-size: 12px;")
        footer.addWidget(self.summary_label)

        root.addLayout(footer)

        self._render_breadcrumbs()
        self._set_controls_enabled(False)

    # ==================== 公共控制接口 ====================

    def set_storage(self, storage: RemoteStorageProtocol | None) -> None:
        self._storage = storage
        self._set_controls_enabled(storage is not None)
        if storage is None:
            self._entries = []
            self.table.setRowCount(0)
            self._total_count = 0
            self.page_info_label.setText(f"每页 {self.PAGE_SIZE} 个  共 0 个")
            self.summary_label.setText("请先在右上角使用支付宝小程序扫码登录 115")
            self.hint_label.setText("")
            return
        self._stack = [(0, "根目录")]
        self._offset = 0
        self._search_keyword = ""
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self.reload_current()

    def navigate_to(self, cid: int, path_text: str) -> None:
        """跳转到指定 115 目录。"""
        self._search_keyword = ""
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self._offset = 0
        if cid == 0:
            self._stack = [(0, "根目录")]
        else:
            leaf = path_text.strip("/").split("/")[-1] or str(cid)
            self._stack = [(0, "根目录"), (cid, leaf)]
        self.reload_current()

    def current_cid(self) -> int:
        return self._stack[-1][0]

    def current_path(self) -> str:
        if len(self._stack) == 1:
            return "/根目录"
        return "/" + "/".join(name for _, name in self._stack[1:])

    def reload_current(self) -> None:
        self._render_breadcrumbs()
        if self._storage is None:
            return

        self._req_seq += 1
        req_id = self._req_seq
        order_key, asc_val = self.sort_combo.currentData() or ("file_name", 1)
        mode = "search" if self._search_keyword else "dir"

        self.hint_label.setText(
            f"正在搜索「{self._search_keyword}」..." if mode == "search" else "正在加载目录内容..."
        )
        self.refresh_btn.setEnabled(False)
        self.prev_btn.setEnabled(False)
        self.next_btn.setEnabled(False)

        worker = _CloudListWorker(
            req_id=req_id,
            storage=self._storage,
            mode=mode,
            cid=self.current_cid(),
            keyword=self._search_keyword,
            offset=self._offset,
            limit=self.PAGE_SIZE,
            order=order_key,
            asc=asc_val,
            parent=self,
        )
        worker.loaded.connect(self._on_loaded)
        worker.failed.connect(self._on_failed)
        self._worker = worker
        worker.start()

    # ==================== 内部回调与渲染 ====================

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.upload_btn.setEnabled(enabled)
        self.mkdir_btn.setEnabled(enabled)
        self.open_btn.setEnabled(enabled)
        self.search_edit.setEnabled(enabled)
        self.sort_combo.setEnabled(enabled)
        self.refresh_btn.setEnabled(enabled)
        self.prev_btn.setEnabled(False)
        self.next_btn.setEnabled(False)

    def _render_breadcrumbs(self) -> None:
        while self.breadcrumb_layout.count():
            item = self.breadcrumb_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        self.up_btn.setVisible(len(self._stack) > 1 or bool(self._search_keyword))

        for idx, (_cid, name) in enumerate(self._stack):
            if idx > 0:
                sep = QLabel(">")
                sep.setStyleSheet("color: #9CA3AF; padding: 0 2px;")
                self.breadcrumb_layout.addWidget(sep)
            btn = QPushButton(name)
            is_last = idx == len(self._stack) - 1 and not self._search_keyword
            btn.setProperty("breadcrumbActive" if is_last else "breadcrumb", True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, target_idx=idx: self._jump_breadcrumb(target_idx))
            self.breadcrumb_layout.addWidget(btn)

        if self._search_keyword:
            sep = QLabel(">")
            sep.setStyleSheet("color: #9CA3AF; padding: 0 2px;")
            self.breadcrumb_layout.addWidget(sep)
            tag = QLabel(f"搜索「{self._search_keyword}」")
            tag.setStyleSheet("color: #1677FF; font-weight: 600; padding: 3px 6px;")
            self.breadcrumb_layout.addWidget(tag)

    def _jump_breadcrumb(self, idx: int) -> None:
        self._stack = self._stack[: idx + 1]
        self._offset = 0
        self._search_keyword = ""
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self.reload_current()

    def _go_up(self) -> None:
        if self._search_keyword:
            self._search_keyword = ""
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
            self._offset = 0
            self.reload_current()
            return
        if len(self._stack) > 1:
            self._stack.pop()
            self._offset = 0
            self.reload_current()

    def _on_search_triggered(self) -> None:
        self._search_keyword = self.search_edit.text().strip()
        self._offset = 0
        self.reload_current()

    def _on_search_text_changed(self, text: str) -> None:
        if not text.strip() and self._search_keyword:
            self._search_keyword = ""
            self._offset = 0
            self.reload_current()

    def _on_sort_changed(self) -> None:
        self._offset = 0
        self.reload_current()

    def _prev_page(self) -> None:
        if self._offset >= self.PAGE_SIZE:
            self._offset -= self.PAGE_SIZE
            self.reload_current()

    def _next_page(self) -> None:
        if self._offset + self.PAGE_SIZE < self._total_count:
            self._offset += self.PAGE_SIZE
            self.reload_current()

    def _on_loaded(self, req_id: int, page: object) -> None:
        if req_id != self._req_seq or not isinstance(page, CloudPageResult):
            return
        self.refresh_btn.setEnabled(self._storage is not None)
        self._entries = page.entries
        self._total_count = page.total_count

        self.table.setRowCount(len(self._entries))
        dirs = 0
        files = 0
        for row, entry in enumerate(self._entries):
            icon, _type = file_icon_and_type(entry)
            if entry.is_dir:
                dirs += 1
            else:
                files += 1

            name_item = QTableWidgetItem(f"{icon}   {entry.name}")
            name_item.setData(Qt.ItemDataRole.UserRole, entry)
            name_item.setToolTip(entry.name)
            self.table.setItem(row, 0, name_item)

            size_item = QTableWidgetItem("--" if entry.is_dir else format_bytes(entry.size))
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 1, size_item)

            mtime_item = QTableWidgetItem(_format_mtime(entry.mtime))
            mtime_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 2, mtime_item)

        has_prev = self._offset > 0
        has_next = (self._offset + len(self._entries)) < self._total_count
        self.prev_btn.setEnabled(has_prev)
        self.next_btn.setEnabled(has_next)
        cur_page = self._offset // self.PAGE_SIZE + 1
        total_pages = max(1, (self._total_count + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page_info_label.setText(
            f"第 {cur_page}/{total_pages} 页 · 每页 {self.PAGE_SIZE} 个 · 共 {self._total_count} 个"
        )
        if not self._entries:
            self.summary_label.setText("当前目录为空")
        else:
            parts = []
            if dirs:
                parts.append(f"文件夹 {dirs} 个")
            if files:
                parts.append(f"文件 {files} 个")
            detail = " · ".join(parts)
            self.summary_label.setText(f"本页 {len(self._entries)} 个（{detail}）")
        self.hint_label.setText("双击文件夹进入，双击文件直接预览或打开")

    def _on_failed(self, req_id: int, err: str, is_auth: bool) -> None:
        if req_id != self._req_seq:
            return
        self.refresh_btn.setEnabled(self._storage is not None)
        self.hint_label.setText(f"加载失败：{err}")
        if is_auth:
            self.auth_expired.emit(err)
        else:
            QMessageBox.warning(self, "读取失败", f"无法读取 115 目录内容：\n{err}")

    def _get_selected_entry(self) -> CloudEntry | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _on_double_clicked(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        if entry.is_dir:
            self._search_keyword = ""
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
            self._stack.append((entry.cid, entry.name))
            self._offset = 0
            self.reload_current()
        elif self._storage is not None:
            open_cloud_file(self._storage, entry, self)

    def _open_selected(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            QMessageBox.information(self, "提示", "请先选中一个文件夹或文件。")
            return
        if entry.is_dir:
            self._on_double_clicked()
        elif self._storage is not None:
            open_cloud_file(self._storage, entry, self)

    def _on_upload_clicked(self) -> None:
        if self._storage is None:
            QMessageBox.warning(self, "请先登录", "请先登录 115 账号后再上传文件。")
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, f"选择要上传到「{self.current_path()}」的文件", str(Path.home())
        )
        if files:
            self.upload_files_requested.emit(files, self.current_cid(), self.current_path())

    def _on_create_folder(self) -> None:
        if self._storage is None:
            return
        name, ok = QInputDialog.getText(self, "新建文件夹", "请输入文件夹名称：")
        if not ok or not name.strip():
            return
        name = name.strip()
        if any(ch in name for ch in '<>"'):
            QMessageBox.warning(self, "名称无效", '115 文件夹名不能包含 < > " 字符。')
            return
        try:
            self._storage.create_folder(self.current_cid(), name)
            self.reload_current()
        except Exception as exc:
            QMessageBox.critical(self, "创建失败", f"新建文件夹失败：\n{exc}")

    def _show_context_menu(self, pos) -> None:
        entry = self._get_selected_entry()
        if entry is None or self._storage is None:
            return
        menu = QMenu(self)
        if entry.is_dir:
            enter_act = QAction("进入文件夹", self)
            enter_act.triggered.connect(self._on_double_clicked)
            menu.addAction(enter_act)

            sync_here_act = QAction("将此目录设为新同步任务的目标...", self)
            dir_path = (
                f"/{entry.name}"
                if self.current_cid() == 0
                else f"{self.current_path().rstrip('/')}/{entry.name}"
            )
            sync_here_act.triggered.connect(
                lambda: self.create_sync_task_for_dir.emit(entry.cid, dir_path)
            )
            menu.addAction(sync_here_act)
        else:
            open_act = QAction("打开 / 预览文件内容", self)
            open_act.triggered.connect(lambda: open_cloud_file(self._storage, entry, self))  # type: ignore[arg-type]
            menu.addAction(open_act)

            dl_act = QAction("下载到本地...", self)
            dl_act.triggered.connect(lambda: download_cloud_file_as(self._storage, entry, self))  # type: ignore[arg-type]
            menu.addAction(dl_act)

            browser_act = QAction("在浏览器打开直链", self)
            browser_act.triggered.connect(lambda: self._open_url(entry))
            menu.addAction(browser_act)

            copy_act = QAction("复制下载直链", self)
            copy_act.triggered.connect(lambda: self._copy_url(entry))
            menu.addAction(copy_act)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _open_url(self, entry: CloudEntry) -> None:
        if self._storage is None:
            return
        try:
            local_url = get_stream_proxy().register(self._storage, entry, prefetch=True)
            webbrowser.open(local_url)
        except Exception as exc:
            QMessageBox.warning(self, "打开失败", str(exc))

    def _copy_url(self, entry: CloudEntry) -> None:
        if self._storage is None:
            return
        try:
            local_url = get_stream_proxy().register(self._storage, entry, prefetch=True)
            QApplication.clipboard().setText(local_url)
            self.hint_label.setText(f"已复制本机播放地址：{entry.name}")
        except Exception as exc:
            QMessageBox.warning(self, "获取地址失败", str(exc))


class RecentUploadsPage(QWidget):
    """「最近上传」页面：支持查看 115 云端全盘最近上传文件与本机 115sync 同步上传记录。"""

    auth_expired = Signal(str)
    PAGE_SIZE = 200
    _CLOUD_CLEAR_META_KEY = "cloud_recent_cleared_at"

    def __init__(self, db: StateDatabase, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._db = db
        self._storage: RemoteStorageProtocol | None = None
        self._mode = "cloud"  # "cloud" | "local"
        self._offset = 0
        self._total_count = 0
        self._req_seq = 0
        self._worker: _CloudListWorker | None = None
        self._cloud_entries: list[CloudEntry] = []
        self._local_records: list[SyncedFileRecord] = []

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 10)
        root.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)

        self.cloud_tab_btn = QPushButton("115 云端最近上传")
        self.cloud_tab_btn.setCheckable(True)
        self.cloud_tab_btn.setChecked(True)
        self.cloud_tab_btn.clicked.connect(lambda: self._switch_mode("cloud"))
        bar.addWidget(self.cloud_tab_btn)

        self.local_tab_btn = QPushButton("本机同步上传记录")
        self.local_tab_btn.setCheckable(True)
        self.local_tab_btn.clicked.connect(lambda: self._switch_mode("local"))
        bar.addWidget(self.local_tab_btn)

        bar.addStretch(1)

        self.filter_edit = QLineEdit()
        self.filter_edit.setObjectName("SearchBox")
        self.filter_edit.setPlaceholderText("🔍  过滤当前列表...")
        self.filter_edit.setFixedWidth(220)
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._render_table)
        bar.addWidget(self.filter_edit)

        self.restore_cloud_btn = QPushButton("显示全部")
        self.restore_cloud_btn.setProperty("flatlink", True)
        self.restore_cloud_btn.setToolTip("恢复显示所有 115 云端最近上传记录")
        self.restore_cloud_btn.setVisible(False)
        self.restore_cloud_btn.clicked.connect(self._restore_cloud_history)
        bar.addWidget(self.restore_cloud_btn)

        self.clear_btn = QPushButton("清除记录")
        self.clear_btn.setProperty("danger", True)
        self.clear_btn.setToolTip("仅清除当前列表的展示记录，绝不删除本地或 115 网盘文件")
        self.clear_btn.clicked.connect(self._clear_current_records)
        bar.addWidget(self.clear_btn)

        self.refresh_btn = QPushButton("↻ 刷新")
        self.refresh_btn.clicked.connect(self.reload_data)
        bar.addWidget(self.refresh_btn)

        root.addLayout(bar)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["名称", "大小", "上传时间"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.setShowGrid(False)
        self.table.doubleClicked.connect(self._on_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(1, 115)
        self.table.setColumnWidth(2, 160)
        root.addWidget(self.table, 1)

        footer_line = QFrame()
        footer_line.setFrameShape(QFrame.Shape.HLine)
        footer_line.setStyleSheet("color: #EEF0F4;")
        root.addWidget(footer_line)

        footer = QHBoxLayout()
        footer.setContentsMargins(2, 4, 2, 2)
        footer.setSpacing(10)

        self.prev_btn = QPushButton("上一页")
        self.prev_btn.setProperty("flatlink", True)
        self.prev_btn.clicked.connect(self._prev_page)
        footer.addWidget(self.prev_btn)

        self.next_btn = QPushButton("下一页")
        self.next_btn.setProperty("flatlink", True)
        self.next_btn.clicked.connect(self._next_page)
        footer.addWidget(self.next_btn)

        self.status_label = QLabel("请先登录 115 账号")
        self.status_label.setStyleSheet("color: #6B7280; font-size: 12px;")
        footer.addWidget(self.status_label)
        footer.addStretch(1)

        self.tip_label = QLabel("双击文件即可直接预览或打开")
        self.tip_label.setStyleSheet("color: #6B7280; font-size: 12px;")
        footer.addWidget(self.tip_label)
        root.addLayout(footer)

        self._sync_tab_style()

    def _sync_tab_style(self) -> None:
        is_cloud = self._mode == "cloud"
        self.cloud_tab_btn.setChecked(is_cloud)
        self.local_tab_btn.setChecked(not is_cloud)
        self.cloud_tab_btn.setProperty("primary", is_cloud)
        self.local_tab_btn.setProperty("primary", not is_cloud)
        for btn in (self.cloud_tab_btn, self.local_tab_btn):
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _switch_mode(self, mode: str) -> None:
        if mode == self._mode:
            self._sync_tab_style()
            return
        self._mode = mode
        self._offset = 0
        self._sync_tab_style()
        self.reload_data()

    def set_storage(self, storage: RemoteStorageProtocol | None) -> None:
        self._storage = storage
        self._offset = 0
        self.reload_data()

    def reload_data(self) -> None:
        if self._mode == "local":
            self.prev_btn.setVisible(False)
            self.next_btn.setVisible(False)
            self._local_records = self._db.list_recent_synced_files(limit=300)
            self._render_table()
            return

        self.prev_btn.setVisible(True)
        self.next_btn.setVisible(True)
        if self._storage is None:
            self._cloud_entries = []
            self.table.setRowCount(0)
            self.prev_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            self.status_label.setText("请先登录 115 以读取云端最近上传列表（可切换到「本机同步上传记录」）")
            return

        self._req_seq += 1
        req_id = self._req_seq
        self.refresh_btn.setEnabled(False)
        self.status_label.setText("正在加载 115 最近上传文件...")
        worker = _CloudListWorker(
            req_id=req_id,
            storage=self._storage,
            mode="recent",
            offset=self._offset,
            limit=self.PAGE_SIZE,
            parent=self,
        )
        worker.loaded.connect(self._on_loaded)
        worker.failed.connect(self._on_failed)
        self._worker = worker
        worker.start()

    def _prev_page(self) -> None:
        if self._offset >= self.PAGE_SIZE:
            self._offset -= self.PAGE_SIZE
            self.reload_data()

    def _next_page(self) -> None:
        if self._offset + self.PAGE_SIZE < self._total_count:
            self._offset += self.PAGE_SIZE
            self.reload_data()

    def _on_loaded(self, req_id: int, page: object) -> None:
        if req_id != self._req_seq or not isinstance(page, CloudPageResult):
            return
        self.refresh_btn.setEnabled(True)
        self._cloud_entries = page.entries
        self._total_count = page.total_count
        self.prev_btn.setEnabled(self._offset > 0)
        self.next_btn.setEnabled((self._offset + len(self._cloud_entries)) < self._total_count)
        self._render_table()

    def _on_failed(self, req_id: int, err: str, is_auth: bool) -> None:
        if req_id != self._req_seq:
            return
        self.refresh_btn.setEnabled(True)
        self.status_label.setText(f"加载失败：{err}")
        if is_auth:
            self.auth_expired.emit(err)

    def _get_cloud_cleared_at(self) -> int:
        raw = self._db.get_meta(self._CLOUD_CLEAR_META_KEY, "0")
        try:
            return max(0, int(float(raw or 0)))
        except (TypeError, ValueError):
            return 0

    def _clear_current_records(self) -> None:
        if self._mode == "local":
            if not self._local_records:
                QMessageBox.information(self, "提示", "当前没有可清除的本机同步上传记录。")
                return
            reply = QMessageBox.question(
                self,
                "清除本机同步上传记录",
                "确定要清除当前列表中的所有「本机同步上传记录」吗？\n\n"
                "说明：仅清空历史展示记录，绝不会删除您的本地文件或 115 网盘文件，"
                "也不会影响增量同步索引（已同步文件下次仍会自动跳过）。",
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            removed = self._db.clear_recent_synced_history()
            self.reload_data()
            self.tip_label.setText(f"已清除 {removed} 条本机上传记录（不影响同步索引）")
            return

        # 115 云端最近上传：记录本地过滤时间点，绝不删除云端文件
        reply = QMessageBox.question(
            self,
            "清除云端最近上传列表",
            "确定要清空当前「115 云端最近上传」列表显示吗？\n\n"
            "说明：仅隐藏当前时间点之前的记录（之后新上传的云端文件会自动显示，"
            "也可随时点击「显示全部」恢复），绝不会删除 115 网盘上的任何文件。",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        max_ts = max((e.mtime for e in self._cloud_entries), default=0)
        cutoff = max(int(time.time()), int(max_ts))
        self._db.set_meta(self._CLOUD_CLEAR_META_KEY, str(cutoff))
        self._render_table()
        self.tip_label.setText("已清空当前云端列表显示（可随时点击「显示全部」恢复）")

    def _restore_cloud_history(self) -> None:
        self._db.set_meta(self._CLOUD_CLEAR_META_KEY, "0")
        self._render_table()
        self.tip_label.setText("已恢复显示全部 115 云端最近上传记录")

    def _render_table(self) -> None:
        kw = self.filter_edit.text().strip().lower()
        if self._mode == "local":
            self.restore_cloud_btn.setVisible(False)
            shown = [
                r
                for r in self._local_records
                if not kw or kw in r.rel_path.lower() or kw in r.remote_name.lower()
            ]
            self.table.setRowCount(len(shown))
            for row, rec in enumerate(shown):
                display_name = rec.remote_name or Path(rec.rel_path).name
                item0 = QTableWidgetItem(f"📄   {display_name}   ({rec.rel_path})")
                item0.setData(Qt.ItemDataRole.UserRole, rec)
                item0.setToolTip(f"本地相对路径: {rec.rel_path}\n云端目录 cid: {rec.remote_cid}")
                self.table.setItem(row, 0, item0)

                item1 = QTableWidgetItem(format_bytes(rec.size))
                item1.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row, 1, item1)

                item2 = QTableWidgetItem(_format_mtime(int(rec.synced_at)))
                item2.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row, 2, item2)
            self.status_label.setText(f"共 {len(shown)} 条本机同步上传记录")
            return

        cleared_at = self._get_cloud_cleared_at()
        self.restore_cloud_btn.setVisible(cleared_at > 0)
        shown_cloud = [
            e
            for e in self._cloud_entries
            if (cleared_at <= 0 or e.mtime > cleared_at)
            and (not kw or kw in e.name.lower())
        ]
        self.table.setRowCount(len(shown_cloud))
        for row, entry in enumerate(shown_cloud):
            icon, _t = file_icon_and_type(entry)
            item0 = QTableWidgetItem(f"{icon}   {entry.name}")
            item0.setData(Qt.ItemDataRole.UserRole, entry)
            item0.setToolTip(entry.name)
            self.table.setItem(row, 0, item0)

            item1 = QTableWidgetItem(format_bytes(entry.size))
            item1.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 1, item1)

            item2 = QTableWidgetItem(_format_mtime(entry.mtime))
            item2.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 2, item2)

        suffix = "（已过滤旧记录，可点「显示全部」恢复）" if cleared_at > 0 else ""
        self.status_label.setText(
            f"本页显示 {len(shown_cloud)} 个最近上传文件（每页 {self.PAGE_SIZE} 个 · 总计 {self._total_count} 个）{suffix}"
        )

    def _get_selected_payload(self) -> object | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _on_double_clicked(self) -> None:
        payload = self._get_selected_payload()
        if isinstance(payload, CloudEntry) and self._storage is not None:
            open_cloud_file(self._storage, payload, self)

    def _show_context_menu(self, pos) -> None:
        payload = self._get_selected_payload()
        if payload is None:
            return

        if isinstance(payload, SyncedFileRecord):
            menu = QMenu(self)
            remove_act = QAction("从列表中移除此条记录", self)
            remove_act.triggered.connect(lambda: self._hide_single_local_record(payload))
            menu.addAction(remove_act)
            menu.exec(self.table.viewport().mapToGlobal(pos))
            return

        if not isinstance(payload, CloudEntry) or self._storage is None:
            return
        entry = payload
        menu = QMenu(self)
        open_act = QAction("打开 / 预览文件内容", self)
        open_act.triggered.connect(lambda: open_cloud_file(self._storage, entry, self))  # type: ignore[arg-type]
        menu.addAction(open_act)

        dl_act = QAction("下载到本地...", self)
        dl_act.triggered.connect(lambda: download_cloud_file_as(self._storage, entry, self))  # type: ignore[arg-type]
        menu.addAction(dl_act)

        copy_act = QAction("复制本机播放地址", self)
        copy_act.triggered.connect(lambda: self._copy_url(entry))
        menu.addAction(copy_act)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _hide_single_local_record(self, rec: SyncedFileRecord) -> None:
        self._db.hide_recent_synced_item(rec.task_id, rec.rel_path)
        self.reload_data()
        self.tip_label.setText(f"已移除记录：{rec.remote_name or rec.rel_path}")

    def _copy_url(self, entry: CloudEntry) -> None:
        if self._storage is None:
            return
        try:
            url, _ = self._storage.get_download_url(entry.pickcode)
            QApplication.clipboard().setText(url)
            self.tip_label.setText(f"已复制直链：{entry.name}")
        except Exception as exc:
            QMessageBox.warning(self, "获取直链失败", str(exc))
