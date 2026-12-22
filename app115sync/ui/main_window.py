"""115sync 主窗口：仿 115 左侧导航栏布局（全部文件 / 最近上传 / 同步任务 / 传输管理 / 设置 / 左下角容量条）。"""

from __future__ import annotations

import os
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app115sync import __app_name__, __version__
from app115sync.autostart import is_autostart_enabled, set_autostart
from app115sync.client_115 import P115StorageAdapter
from app115sync.config import AppConfig, ConfigStore, SyncTaskConfig, get_app_data_dir
from app115sync.database import StateDatabase
from app115sync.formatting import format_bytes, format_eta, format_speed
from app115sync.scanner import compute_file_sha1_readonly
from app115sync.scheduler import TaskScheduler
from app115sync.stream_proxy import shutdown_stream_proxy
from app115sync.sync_engine import (
    AuthExpiredError,
    CloudSpaceInfo,
    SpeedEstimator,
    SyncEngine,
    SyncProgress,
    SyncSummary,
)
from app115sync.ui.cloud_pages import AllFilesPage, RecentUploadsPage
from app115sync.ui.file_preview import clear_preview_cache
from app115sync.ui.login_dialog import LoginDialog
from app115sync.ui.task_dialog import TaskDialog
from app115sync.ui.theme import create_app_icon

_APP_DISPLAY_NAMES = {
    "alipaymini": "支付宝小程序",
    "tv": "电视端 TV",
    "wechatmini": "微信小程序",
    "os_windows": "Windows 端",
    "web": "网页端",
}


def _format_schedule(task: SyncTaskConfig) -> str:
    if task.schedule_type == "daily":
        return f"每天 {task.daily_time}"
    mins = max(5, int(task.interval_minutes))
    if mins % 60 == 0:
        return f"每 {mins // 60} 小时"
    return f"每 {mins} 分钟"


@dataclass
class _DirectUploadJob:
    """从「全部文件」页点击「上传」按钮发起的手动上传任务。"""

    file_paths: list[str]
    target_cid: int
    target_path: str


class _DirectUploadController:
    """手动上传任务的暂停/恢复/即时停止控制器（与 SyncEngine 控制接口一致）。"""

    def __init__(self, storage: P115StorageAdapter) -> None:
        self._storage = storage
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()

    def pause(self) -> None:
        if not self._cancel_event.is_set():
            self._pause_event.set()

    def resume(self) -> None:
        self._pause_event.clear()

    def is_paused(self) -> bool:
        return self._pause_event.is_set() and not self._cancel_event.is_set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def wait_if_paused(self) -> None:
        while self._pause_event.is_set():
            if self._cancel_event.is_set():
                raise InterruptedError("上传已取消")
            self._cancel_event.wait(timeout=0.1)
        if self._cancel_event.is_set():
            raise InterruptedError("上传已取消")

    def request_cancel(self) -> None:
        self._cancel_event.set()
        self._pause_event.clear()
        self._storage.abort_active_operations()


class _UiBridge(QObject):
    """将后台线程的同步/上传进度、容量、日志与状态安全转发到 Qt 主线程。"""

    log_received = Signal(str, str, str)  # level, task_name, message
    progress_received = Signal(object)  # SyncProgress
    task_finished = Signal(object)  # SyncSummary
    direct_upload_finished = Signal(int, int, bool, str)  # ok_cnt, fail_cnt, cancelled, msg
    auth_verified = Signal(bool, str, str, str)  # ok, user_id, user_name, err_msg
    auth_expired = Signal(str)
    space_loaded = Signal(object, str)  # CloudSpaceInfo | None, err_msg
    queue_state_changed = Signal(bool, bool)  # is_running, is_paused


class MainWindow(QMainWindow):
    """115sync 独立桌面主界面（左侧全功能导航 + 右侧 115 风格内容页）。"""

    PAGE_ALL_FILES = 0
    PAGE_RECENT_UPLOADS = 1
    PAGE_SYNC_TASKS = 2
    PAGE_TRANSFER = 3
    PAGE_SETTINGS = 4

    def __init__(self, start_minimized: bool = False) -> None:
        super().__init__()
        self.setWindowTitle(f"{__app_name__} v{__version__} - 115 网盘与单向增量同步")
        self.resize(1160, 740)
        self.setMinimumSize(940, 600)

        self._app_icon = create_app_icon()
        self.setWindowIcon(self._app_icon)

        self._store = ConfigStore()
        self._config: AppConfig = self._store.load()
        self._db = StateDatabase()
        self._storage: P115StorageAdapter | None = None
        self._space_info: CloudSpaceInfo | None = None
        self._active_controller: SyncEngine | _DirectUploadController | None = None

        self._bridge = _UiBridge()
        self._bridge.log_received.connect(self._append_log_line)
        self._bridge.progress_received.connect(self._on_sync_progress)
        self._bridge.task_finished.connect(self._on_task_finished)
        self._bridge.direct_upload_finished.connect(self._on_direct_upload_finished)
        self._bridge.auth_verified.connect(self._on_auth_verified)
        self._bridge.auth_expired.connect(self._on_auth_expired)
        self._bridge.space_loaded.connect(self._on_space_loaded)
        self._bridge.queue_state_changed.connect(self._on_queue_state_changed)

        self._work_queue: queue.Queue[str | _DirectUploadJob | None] = queue.Queue()
        self._queued_task_ids: set[str] = set()
        self._queue_lock = threading.Lock()
        self._is_running = False
        self._is_paused = False
        self._quitting = False

        self._scheduler = TaskScheduler(on_trigger=self._enqueue_task_by_id)

        self._build_ui()
        self._setup_tray()
        self._load_recent_logs()
        self._refresh_task_table()
        self._load_settings_into_page()

        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="115syncWorker", daemon=True
        )
        self._worker_thread.start()
        self._scheduler.sync_tasks(self._config.tasks)
        self._scheduler.start()

        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(30_000)
        self._ui_timer.timeout.connect(self._refresh_next_run_column)
        self._ui_timer.start()

        self._init_auth_async()

        if start_minimized and QSystemTrayIcon.isSystemTrayAvailable():
            QTimer.singleShot(0, self.hide)

    # ==================== 整体框架构建（左侧导航 + 右侧内容区） ====================

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        # ---- 1. 左侧导航栏 ----
        sidebar = self._build_sidebar()
        shell.addWidget(sidebar)

        # ---- 2. 右侧主区域（顶栏 + 堆叠功能页） ----
        right_col = QWidget()
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        right_layout.addWidget(self._build_top_bar())

        self.stack = QStackedWidget()
        self.all_files_page = AllFilesPage(self)
        self.all_files_page.upload_files_requested.connect(self._enqueue_direct_upload)
        self.all_files_page.create_sync_task_for_dir.connect(self._add_task_for_remote_dir)
        self.all_files_page.auth_expired.connect(self._on_auth_expired)

        self.recent_uploads_page = RecentUploadsPage(self._db, self)
        self.recent_uploads_page.auth_expired.connect(self._on_auth_expired)

        self.sync_tasks_page = self._build_sync_tasks_page()
        self.transfer_page = self._build_transfer_page()
        self.settings_page = self._build_settings_page()

        self.stack.addWidget(self.all_files_page)  # 0
        self.stack.addWidget(self.recent_uploads_page)  # 1
        self.stack.addWidget(self.sync_tasks_page)  # 2
        self.stack.addWidget(self.transfer_page)  # 3
        self.stack.addWidget(self.settings_page)  # 4

        right_layout.addWidget(self.stack, 1)
        shell.addWidget(right_col, 1)

        # 默认选中「全部文件」
        self._switch_page(self.PAGE_ALL_FILES)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(216)

        lay = QVBoxLayout(sidebar)
        lay.setContentsMargins(10, 14, 10, 12)
        lay.setSpacing(4)

        # 顶部品牌标识
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(8, 0, 8, 8)
        brand_row.setSpacing(8)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(self._app_icon.pixmap(24, 24))
        brand_row.addWidget(icon_lbl)
        brand_title = QLabel("115sync")
        brand_title.setStyleSheet("font-size: 16px; font-weight: 700; color: #111827; border: none;")
        brand_row.addWidget(brand_title)
        brand_row.addStretch(1)
        lay.addLayout(brand_row)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self._nav_buttons: dict[int, QPushButton] = {}

        def _add_section(title: str) -> None:
            lbl = QLabel(title)
            lbl.setObjectName("SidebarSection")
            lay.addWidget(lbl)

        def _add_nav(page_idx: int, text: str) -> QPushButton:
            btn = QPushButton(text)
            btn.setObjectName("NavButton")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda: self._switch_page(page_idx))
            self._nav_group.addButton(btn, page_idx)
            self._nav_buttons[page_idx] = btn
            lay.addWidget(btn)
            return btn

        # 网盘分组（对应截图红框 1）
        _add_section("网盘")
        _add_nav(self.PAGE_ALL_FILES, "📁   全部文件")
        _add_nav(self.PAGE_RECENT_UPLOADS, "🕒   最近上传")

        # 同步分组（115sync 核心增量同步）
        _add_section("本地同步")
        _add_nav(self.PAGE_SYNC_TASKS, "🔄   同步任务")

        # 传输分组（对应截图红框 2）
        _add_section("传输")
        self.transfer_nav_btn = _add_nav(self.PAGE_TRANSFER, "⇅   传输管理")

        # 分隔线 + 设置
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #E2E8F0; margin: 10px 6px;")
        lay.addWidget(sep)

        _add_nav(self.PAGE_SETTINGS, "⚙   设置")

        lay.addStretch(1)

        # ---- 左下角 115 网盘容量条（对应截图红框 3） ----
        storage_box = QFrame()
        storage_box.setStyleSheet("QFrame { background: transparent; border: none; }")
        st_lay = QVBoxLayout(storage_box)
        st_lay.setContentsMargins(8, 8, 8, 2)
        st_lay.setSpacing(6)

        self.disk_bar = QProgressBar()
        self.disk_bar.setObjectName("StorageBar")
        self.disk_bar.setRange(0, 1000)
        self.disk_bar.setValue(0)
        self.disk_bar.setTextVisible(False)
        st_lay.addWidget(self.disk_bar)

        st_row = QHBoxLayout()
        st_row.setContentsMargins(0, 0, 0, 0)
        st_row.setSpacing(4)

        self.disk_text_label = QLabel("未登录")
        self.disk_text_label.setStyleSheet("color: #4B5563; font-size: 12px; border: none;")
        st_row.addWidget(self.disk_text_label, 1)

        self.refresh_disk_btn = QPushButton("刷新")
        self.refresh_disk_btn.setProperty("flatlink", True)
        self.refresh_disk_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_disk_btn.setEnabled(False)
        self.refresh_disk_btn.clicked.connect(self._fetch_space_info_async)
        st_row.addWidget(self.refresh_disk_btn)

        st_lay.addLayout(st_row)
        lay.addWidget(storage_box)

        return sidebar

    def _build_top_bar(self) -> QFrame:
        top = QFrame()
        top.setObjectName("TopBar")
        top.setFixedHeight(52)

        lay = QHBoxLayout(top)
        lay.setContentsMargins(20, 0, 20, 0)
        lay.setSpacing(10)

        self.page_title_label = QLabel("全部文件")
        self.page_title_label.setStyleSheet(
            "font-size: 15px; font-weight: 700; color: #111827; border: none;"
        )
        lay.addWidget(self.page_title_label)

        badge = QLabel("本地只读 · 单向增量 · 不删云端")
        badge.setStyleSheet(
            "border: 1px solid #A7F3D0; background-color: #ECFDF5; color: #065F46; "
            "border-radius: 10px; padding: 2px 10px; font-size: 11px; font-weight: 500;"
        )
        lay.addWidget(badge)
        lay.addStretch(1)

        self.account_label = QLabel("未登录")
        self.account_label.setStyleSheet("border: none; font-weight: 600; color: #B45309;")
        lay.addWidget(self.account_label)

        self.login_btn = QPushButton("支付宝扫码登录")
        self.login_btn.setProperty("primary", True)
        self.login_btn.clicked.connect(self._open_login_dialog)
        lay.addWidget(self.login_btn)

        self.logout_btn = QPushButton("退出账号")
        self.logout_btn.clicked.connect(self._logout)
        self.logout_btn.setVisible(False)
        lay.addWidget(self.logout_btn)

        return top

    # ==================== 页面 2：同步任务页 ====================

    def _build_sync_tasks_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(10)

        # 任务操作栏
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        add_btn = QPushButton("+ 新建同步任务")
        add_btn.setProperty("primary", True)
        add_btn.setProperty("pill", True)
        add_btn.clicked.connect(self._add_task)
        toolbar.addWidget(add_btn)

        edit_btn = QPushButton("编辑任务")
        edit_btn.clicked.connect(self._edit_selected_task)
        toolbar.addWidget(edit_btn)

        del_btn = QPushButton("删除任务")
        del_btn.setProperty("danger", True)
        del_btn.clicked.connect(self._delete_selected_task)
        toolbar.addWidget(del_btn)

        toolbar.addSpacing(8)

        self.sync_one_btn = QPushButton("立即同步选中")
        self.sync_one_btn.clicked.connect(self._sync_selected_task)
        toolbar.addWidget(self.sync_one_btn)

        self.sync_all_btn = QPushButton("立即同步全部")
        self.sync_all_btn.clicked.connect(self._sync_all_enabled)
        toolbar.addWidget(self.sync_all_btn)

        self.tasks_pause_btn = QPushButton("⏸ 暂停")
        self.tasks_pause_btn.setProperty("warning", True)
        self.tasks_pause_btn.setEnabled(False)
        self.tasks_pause_btn.clicked.connect(self._toggle_pause_sync)
        toolbar.addWidget(self.tasks_pause_btn)

        self.tasks_stop_btn = QPushButton("■ 停止")
        self.tasks_stop_btn.setProperty("danger", True)
        self.tasks_stop_btn.setEnabled(False)
        self.tasks_stop_btn.clicked.connect(self._stop_current_sync)
        toolbar.addWidget(self.tasks_stop_btn)

        toolbar.addStretch(1)
        root.addLayout(toolbar)

        # 顶部运行状态速览条（同步中可直达传输管理）
        self.sync_banner = QFrame()
        self.sync_banner.setObjectName("Card")
        sb_lay = QHBoxLayout(self.sync_banner)
        sb_lay.setContentsMargins(14, 8, 14, 8)
        sb_lay.setSpacing(12)

        self.sync_banner_label = QLabel("当前空闲：等待定时周期触发或点击“立即同步”")
        self.sync_banner_label.setStyleSheet("border: none; color: #374151; font-weight: 500;")
        sb_lay.addWidget(self.sync_banner_label, 1)

        goto_transfer_btn = QPushButton("查看传输管理 ▸")
        goto_transfer_btn.setProperty("flatlink", True)
        goto_transfer_btn.clicked.connect(lambda: self._switch_page(self.PAGE_TRANSFER))
        sb_lay.addWidget(goto_transfer_btn)
        root.addWidget(self.sync_banner)

        # 任务表格
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["启用", "任务名称", "本地文件夹（只读）", "115 目标目录", "定时周期", "下次同步", "最近状态"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.setShowGrid(False)
        self.table.doubleClicked.connect(self._edit_selected_task)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_task_context_menu)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(3, 150)

        root.addWidget(self.table, 1)
        return page

    # ==================== 页面 3：传输管理页（对应截图红框 2） ====================

    def _build_transfer_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(12)

        # 当前活动传输卡片
        progress_frame = QFrame()
        progress_frame.setObjectName("Card")
        pf_layout = QVBoxLayout(progress_frame)
        pf_layout.setContentsMargins(16, 14, 16, 14)
        pf_layout.setSpacing(10)

        top_prog_row = QHBoxLayout()
        self.progress_label = QLabel("当前没有正在进行的上传或同步传输")
        self.progress_label.setStyleSheet(
            "border: none; color: #111827; font-size: 14px; font-weight: 600;"
        )
        top_prog_row.addWidget(self.progress_label, 1)

        self.file_count_label = QLabel("")
        self.file_count_label.setStyleSheet("border: none; color: #6B7280; font-size: 12px;")
        top_prog_row.addWidget(self.file_count_label)
        pf_layout.addLayout(top_prog_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        pf_layout.addWidget(self.progress_bar)

        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(18)

        self.bytes_progress_label = QLabel("传输进度：--")
        self.bytes_progress_label.setStyleSheet("border: none; color: #4B5563; font-size: 12px;")
        metrics_row.addWidget(self.bytes_progress_label)

        self.speed_label = QLabel("⚡ 速度：--")
        self.speed_label.setStyleSheet(
            "border: none; color: #1677FF; font-size: 12px; font-weight: 600;"
        )
        metrics_row.addWidget(self.speed_label)

        self.eta_label = QLabel("⏱ 预估剩余：--")
        self.eta_label.setStyleSheet(
            "border: none; color: #059669; font-size: 12px; font-weight: 500;"
        )
        metrics_row.addWidget(self.eta_label)

        metrics_row.addStretch(1)

        self.pause_btn = QPushButton("⏸ 暂停传输")
        self.pause_btn.setProperty("warning", True)
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self._toggle_pause_sync)
        metrics_row.addWidget(self.pause_btn)

        self.stop_btn = QPushButton("■ 立即停止")
        self.stop_btn.setProperty("danger", True)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_current_sync)
        metrics_row.addWidget(self.stop_btn)

        pf_layout.addLayout(metrics_row)
        root.addWidget(progress_frame)

        # 运行与传输日志区域
        log_header = QHBoxLayout()
        log_title = QLabel("传输与同步日志")
        log_title.setStyleSheet("font-weight: 600; font-size: 14px; color: #111827;")
        log_header.addWidget(log_title)
        log_header.addStretch(1)

        open_data_btn = QPushButton("打开数据目录")
        open_data_btn.clicked.connect(self._open_data_dir)
        log_header.addWidget(open_data_btn)

        clear_log_btn = QPushButton("清空日志")
        clear_log_btn.clicked.connect(self._clear_logs)
        log_header.addWidget(clear_log_btn)
        root.addLayout(log_header)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(1500)
        self.log_view.setStyleSheet(
            "QPlainTextEdit { font-family: 'Consolas', 'Microsoft YaHei UI', monospace; "
            "font-size: 12px; background-color: #FAFBFC; border: 1px solid #E5E7EB; border-radius: 8px; }"
        )
        root.addWidget(self.log_view, 1)
        return page

    # ==================== 页面 4：嵌入式设置页 ====================

    def _build_settings_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(14)

        card = QFrame()
        card.setObjectName("Card")
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(20, 18, 20, 18)
        card_lay.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(12)

        self.delay_spin = QDoubleSpinBox()
        self.delay_spin.setRange(0.5, 10.0)
        self.delay_spin.setSingleStep(0.2)
        self.delay_spin.setDecimals(1)
        self.delay_spin.setSuffix(" 秒")
        form.addRow("防风控请求间隔：", self.delay_spin)

        delay_hint = QLabel("每次网盘操作前的最小等待间隔，建议保持 1.0 ~ 2.0 秒以防触发 115 风控。")
        delay_hint.setStyleSheet("color: #6B7280; font-size: 12px; border: none;")
        form.addRow("", delay_hint)

        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(0, 5)
        self.retries_spin.setSuffix(" 次")
        form.addRow("单文件失败重试：", self.retries_spin)

        self.tray_chk = QCheckBox("点击窗口关闭按钮时最小化到系统托盘（继续后台定时同步）")
        form.addRow("后台常驻：", self.tray_chk)

        self.autostart_chk = QCheckBox("Windows 开机自动启动（静默启动到系统托盘）")
        form.addRow("开机自启：", self.autostart_chk)

        self.ignore_edit = QPlainTextEdit()
        self.ignore_edit.setFixedHeight(140)
        form.addRow("全局默认忽略规则：", self.ignore_edit)

        card_lay.addLayout(form)

        btn_row = QHBoxLayout()
        clear_cache_btn = QPushButton("清理文件预览缓存")
        clear_cache_btn.clicked.connect(self._clear_preview_cache)
        btn_row.addWidget(clear_cache_btn)

        open_dir_btn = QPushButton("打开配置与日志目录")
        open_dir_btn.clicked.connect(self._open_data_dir)
        btn_row.addWidget(open_dir_btn)

        btn_row.addStretch(1)

        save_btn = QPushButton("保存设置")
        save_btn.setProperty("primary", True)
        save_btn.clicked.connect(self._save_settings_from_page)
        btn_row.addWidget(save_btn)

        card_lay.addLayout(btn_row)
        root.addWidget(card)
        root.addStretch(1)
        return page

    def _load_settings_into_page(self) -> None:
        self.delay_spin.setValue(max(0.5, float(self._config.request_delay_sec)))
        self.retries_spin.setValue(int(self._config.max_retries))
        self.tray_chk.setChecked(self._config.minimize_to_tray)
        self.autostart_chk.setChecked(is_autostart_enabled() or self._config.auto_start)
        self.ignore_edit.setPlainText("\n".join(self._config.default_ignore_patterns))

    def _save_settings_from_page(self) -> None:
        self._config.request_delay_sec = float(self.delay_spin.value())
        self._config.max_retries = int(self.retries_spin.value())
        self._config.minimize_to_tray = self.tray_chk.isChecked()
        self._config.auto_start = self.autostart_chk.isChecked()
        self._config.default_ignore_patterns = [
            line.strip()
            for line in self.ignore_edit.toPlainText().splitlines()
            if line.strip()
        ]
        set_autostart(self._config.auto_start)
        self._store.save(self._config)
        self._log_ui("INFO", "", "全局设置已保存")
        QMessageBox.information(self, "保存成功", "设置已保存并立即生效。")

    def _clear_preview_cache(self) -> None:
        removed = clear_preview_cache()
        QMessageBox.information(self, "清理完成", f"已清理 {removed} 项本地预览缓存文件。")

    # ==================== 左侧导航切换 ====================

    def _switch_page(self, page_idx: int) -> None:
        self.stack.setCurrentIndex(page_idx)
        btn = self._nav_buttons.get(page_idx)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)

        titles = {
            self.PAGE_ALL_FILES: "全部文件",
            self.PAGE_RECENT_UPLOADS: "最近上传",
            self.PAGE_SYNC_TASKS: "本地同步任务",
            self.PAGE_TRANSFER: "传输管理",
            self.PAGE_SETTINGS: "设置",
        }
        self.page_title_label.setText(titles.get(page_idx, "115sync"))

        if page_idx == self.PAGE_RECENT_UPLOADS:
            self.recent_uploads_page.reload_data()
        elif page_idx == self.PAGE_SETTINGS:
            self._load_settings_into_page()

    # ==================== 系统托盘 ====================

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = None
            return
        self._tray = QSystemTrayIcon(self._app_icon, self)
        self._tray.setToolTip(f"{__app_name__} - 115 网盘与单向增量同步")
        self._tray.activated.connect(self._on_tray_activated)

        menu = QMenu(self)
        show_action = QAction("显示主窗口", self)
        show_action.triggered.connect(self._restore_from_tray)
        menu.addAction(show_action)

        sync_action = QAction("立即同步全部启用任务", self)
        sync_action.triggered.connect(self._sync_all_enabled)
        menu.addAction(sync_action)

        menu.addSeparator()

        quit_action = QAction("退出程序", self)
        quit_action.triggered.connect(self._quit_application)
        menu.addAction(quit_action)

        self._tray.setContextMenu(menu)
        self._tray.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _notify_tray(self, title: str, message: str, warn: bool = False) -> None:
        if self._tray is not None:
            icon = (
                QSystemTrayIcon.MessageIcon.Warning
                if warn
                else QSystemTrayIcon.MessageIcon.Information
            )
            self._tray.showMessage(title, message, icon, 5000)

    # ==================== 账号认证与左下角容量条 ====================

    def _init_auth_async(self) -> None:
        cookies = self._config.get_cookies()
        if not cookies:
            self._update_account_ui(logged_in=False)
            return
        self.account_label.setText("正在校验 115 登录态...")

        def _verify() -> None:
            try:
                adapter = P115StorageAdapter(cookies)
                info = adapter.verify_login()
                self._storage = adapter
                self._bridge.auth_verified.emit(
                    True, info.get("user_id", ""), info.get("user_name", ""), ""
                )
            except Exception as exc:
                self._storage = None
                self._bridge.auth_verified.emit(False, "", "", str(exc))

        threading.Thread(target=_verify, daemon=True).start()

    def _on_auth_verified(self, ok: bool, uid: str, uname: str, err: str) -> None:
        if ok:
            self._config.user_id = uid or self._config.user_id
            self._config.user_name = uname or self._config.user_name
            self._store.save(self._config)
            self._update_account_ui(logged_in=True)
            self._log_ui(
                "INFO",
                "",
                f"115 登录态有效：{self._config.user_name} (UID: {self._config.user_id})",
            )
            self._fetch_space_info_async()
            self.all_files_page.set_storage(self._storage)
            self.recent_uploads_page.set_storage(self._storage)
        else:
            self._update_account_ui(logged_in=False)
            self.all_files_page.set_storage(None)
            self.recent_uploads_page.set_storage(None)
            self._log_ui("WARN", "", f"保存的 115 登录态已失效，请重新使用支付宝小程序扫码登录: {err}")

    def _on_auth_expired(self, reason: str) -> None:
        self._storage = None
        self._space_info = None
        self._update_account_ui(logged_in=False)
        self.all_files_page.set_storage(None)
        self.recent_uploads_page.set_storage(None)
        self._notify_tray("115 登录态失效", f"{reason}\n请使用支付宝小程序重新扫码登录。", warn=True)

    def _fetch_space_info_async(self) -> None:
        storage = self._storage
        if storage is None:
            return
        self.disk_text_label.setText("读取容量中...")
        self.refresh_disk_btn.setEnabled(False)

        def _worker() -> None:
            try:
                info = storage.get_space_info()
                self._bridge.space_loaded.emit(info, "")
            except Exception as exc:
                self._bridge.space_loaded.emit(None, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_space_loaded(self, info: object, err: str) -> None:
        self.refresh_disk_btn.setEnabled(self._storage is not None)
        if isinstance(info, CloudSpaceInfo) and info.total_bytes > 0:
            self._space_info = info
            self.disk_bar.setValue(int(round(info.used_percent * 10)))
            self.disk_text_label.setText(
                f"{format_bytes(info.used_bytes)} / {format_bytes(info.total_bytes)}"
            )
            self.disk_text_label.setToolTip(
                f"已用：{format_bytes(info.used_bytes)} ({info.used_percent:.1f}%)\n"
                f"剩余：{format_bytes(info.remain_bytes)}\n"
                f"总量：{format_bytes(info.total_bytes)}"
            )
            self.disk_bar.setToolTip(self.disk_text_label.toolTip())
        else:
            self.disk_bar.setValue(0)
            self.disk_text_label.setText("读取容量失败")
            self.disk_text_label.setToolTip(err or "暂未获取到 115 容量")

    def _update_account_ui(self, logged_in: bool) -> None:
        self.refresh_disk_btn.setEnabled(logged_in)
        if logged_in:
            name = self._config.user_name or "已登录"
            app_code = self._config.login_app or "alipaymini"
            app_label = _APP_DISPLAY_NAMES.get(app_code, app_code)
            self.account_label.setText(f"● {name}（{app_label}）")
            self.account_label.setStyleSheet("border: none; font-weight: 600; color: #059669;")
            self.login_btn.setText("切换账号")
            self.login_btn.setProperty("primary", False)
            self.login_btn.style().unpolish(self.login_btn)
            self.login_btn.style().polish(self.login_btn)
            self.logout_btn.setVisible(True)
        else:
            self.account_label.setText("未登录 115")
            self.account_label.setStyleSheet("border: none; font-weight: 600; color: #B45309;")
            self.login_btn.setText("支付宝扫码登录")
            self.login_btn.setProperty("primary", True)
            self.login_btn.style().unpolish(self.login_btn)
            self.login_btn.style().polish(self.login_btn)
            self.logout_btn.setVisible(False)
            self.disk_bar.setValue(0)
            self.disk_text_label.setText("未登录")

    def _open_login_dialog(self) -> None:
        # 默认固定推荐支付宝小程序登录（即使旧配置曾用过 os_windows 也自动切回 alipaymini）
        default_app = self._config.login_app
        if default_app not in ("alipaymini", "tv", "wechatmini"):
            default_app = "alipaymini"
        dlg = LoginDialog(default_app=default_app, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._config.set_cookies(dlg.result_cookies)
            self._config.user_id = dlg.result_user_id
            self._config.user_name = dlg.result_user_name or f"用户_{dlg.result_user_id}"
            self._config.login_app = dlg.result_app or "alipaymini"
            self._store.save(self._config)
            try:
                self._storage = P115StorageAdapter(dlg.result_cookies)
                self._update_account_ui(logged_in=True)
                self._log_ui(
                    "INFO",
                    "",
                    f"115 登录成功：{self._config.user_name}（端类型：{self._config.login_app}）",
                )
                self._fetch_space_info_async()
                self.all_files_page.set_storage(self._storage)
                self.recent_uploads_page.set_storage(self._storage)
            except Exception as exc:
                QMessageBox.critical(self, "初始化失败", f"创建 115 客户端失败：\n{exc}")

    def _logout(self) -> None:
        reply = QMessageBox.question(
            self,
            "确认退出账号",
            "确定要清除本地保存的 115 登录凭据吗？（不会删除同步任务配置和任何文件）",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._storage = None
        self._space_info = None
        self._config.clear_auth()
        self._store.save(self._config)
        self._update_account_ui(logged_in=False)
        self.all_files_page.set_storage(None)
        self.recent_uploads_page.set_storage(None)
        self._log_ui("INFO", "", "已退出当前 115 账号")

    # ==================== 同步任务管理 ====================

    def _refresh_task_table(self) -> None:
        self.table.setRowCount(len(self._config.tasks))
        for row, task in enumerate(self._config.tasks):
            chk_container = QWidget()
            chk_layout = QHBoxLayout(chk_container)
            chk_layout.setContentsMargins(0, 0, 0, 0)
            chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chk = QCheckBox()
            chk.setChecked(task.enabled)
            chk.toggled.connect(lambda checked, tid=task.id: self._toggle_task_enabled(tid, checked))
            chk_layout.addWidget(chk)
            self.table.setCellWidget(row, 0, chk_container)

            name_item = QTableWidgetItem(task.name)
            name_item.setData(Qt.ItemDataRole.UserRole, task.id)
            self.table.setItem(row, 1, name_item)

            local_item = QTableWidgetItem(task.local_dir)
            local_item.setToolTip(task.local_dir)
            self.table.setItem(row, 2, local_item)

            remote_item = QTableWidgetItem(task.remote_path)
            remote_item.setToolTip(f"{task.remote_path} (cid={task.remote_cid})")
            self.table.setItem(row, 3, remote_item)

            self.table.setItem(row, 4, QTableWidgetItem(_format_schedule(task)))
            self.table.setItem(row, 5, QTableWidgetItem(self._scheduler.get_next_run_text(task.id)))

            status_text = task.last_status or "未运行"
            if task.last_sync_at:
                status_text = f"[{task.last_sync_at}] {status_text}"
            status_item = QTableWidgetItem(status_text)
            status_item.setToolTip(status_text)
            if "出错" in status_text or "失败" in status_text:
                status_item.setForeground(QColor("#CF222E"))
            elif "成功" in status_text or "最新" in status_text:
                status_item.setForeground(QColor("#059669"))
            self.table.setItem(row, 6, status_item)

    def _refresh_next_run_column(self) -> None:
        for row, task in enumerate(self._config.tasks):
            if row < self.table.rowCount():
                self.table.setItem(
                    row, 5, QTableWidgetItem(self._scheduler.get_next_run_text(task.id))
                )

    def _get_selected_task(self) -> SyncTaskConfig | None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._config.tasks):
            return None
        return self._config.tasks[row]

    def _show_task_context_menu(self, pos) -> None:
        task = self._get_selected_task()
        if task is None:
            return
        menu = QMenu(self)
        sync_act = QAction("立即同步此任务", self)
        sync_act.triggered.connect(self._sync_selected_task)
        menu.addAction(sync_act)

        browse_act = QAction(f"在「全部文件」中打开「{task.remote_path}」", self)
        browse_act.setEnabled(self._storage is not None)
        browse_act.triggered.connect(lambda: self._open_remote_dir_in_all_files(task.remote_cid, task.remote_path))
        menu.addAction(browse_act)

        menu.addSeparator()

        edit_act = QAction("编辑任务", self)
        edit_act.triggered.connect(self._edit_selected_task)
        menu.addAction(edit_act)

        del_act = QAction("删除任务规则", self)
        del_act.triggered.connect(self._delete_selected_task)
        menu.addAction(del_act)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _open_remote_dir_in_all_files(self, cid: int, path_text: str) -> None:
        self._switch_page(self.PAGE_ALL_FILES)
        self.all_files_page.navigate_to(cid, path_text)

    def _toggle_task_enabled(self, task_id: str, enabled: bool) -> None:
        for task in self._config.tasks:
            if task.id == task_id:
                task.enabled = enabled
                break
        self._store.save(self._config)
        self._scheduler.sync_tasks(self._config.tasks)
        self._refresh_next_run_column()

    def _add_task(self) -> None:
        dlg = TaskDialog(self._storage, task=None, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_task:
            self._config.tasks.append(dlg.result_task)
            self._store.save(self._config)
            self._scheduler.sync_tasks(self._config.tasks)
            self._refresh_task_table()
            self._log_ui(
                "INFO",
                dlg.result_task.name,
                f"已添加同步任务: {dlg.result_task.local_dir} -> 115:{dlg.result_task.remote_path}",
            )

    def _add_task_for_remote_dir(self, cid: int, path_text: str) -> None:
        preset = SyncTaskConfig(
            name=f"同步到_{Path(path_text).name or '根目录'}",
            remote_cid=cid,
            remote_path=path_text,
        )
        dlg = TaskDialog(self._storage, task=preset, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_task:
            self._config.tasks.append(dlg.result_task)
            self._store.save(self._config)
            self._scheduler.sync_tasks(self._config.tasks)
            self._refresh_task_table()
            self._switch_page(self.PAGE_SYNC_TASKS)
            self._log_ui(
                "INFO",
                dlg.result_task.name,
                f"已添加同步任务: {dlg.result_task.local_dir} -> 115:{dlg.result_task.remote_path}",
            )

    def _edit_selected_task(self) -> None:
        task = self._get_selected_task()
        if task is None:
            QMessageBox.information(self, "提示", "请先在列表中选中一条同步任务。")
            return
        old_remote_cid = task.remote_cid
        old_local_dir = task.local_dir
        dlg = TaskDialog(self._storage, task=task, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_task:
            updated = dlg.result_task
            for i, t in enumerate(self._config.tasks):
                if t.id == updated.id:
                    self._config.tasks[i] = updated
                    break
            if old_remote_cid != updated.remote_cid or old_local_dir != updated.local_dir:
                self._db.delete_task_state(updated.id)
            self._store.save(self._config)
            self._scheduler.sync_tasks(self._config.tasks)
            self._refresh_task_table()
            self._log_ui("INFO", updated.name, "同步任务配置已更新")

    def _delete_selected_task(self) -> None:
        task = self._get_selected_task()
        if task is None:
            QMessageBox.information(self, "提示", "请先选中要删除的同步任务。")
            return
        reply = QMessageBox.question(
            self,
            "确认删除任务",
            f"确定要删除同步任务「{task.name}」吗？\n\n"
            "注意：此操作仅删除备份规则与本地同步索引，绝不会删除您电脑本地或 115 网盘上的任何文件。",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._config.tasks = [t for t in self._config.tasks if t.id != task.id]
        self._db.delete_task_state(task.id)
        self._store.save(self._config)
        self._scheduler.sync_tasks(self._config.tasks)
        self._refresh_task_table()
        self._log_ui("INFO", task.name, "已删除同步任务规则")

    # ==================== 同步/上传排队与真·暂停/即时停止 ====================

    def _enqueue_task_by_id(self, task_id: str) -> None:
        with self._queue_lock:
            if task_id in self._queued_task_ids:
                return
            self._queued_task_ids.add(task_id)
        self._work_queue.put(task_id)

    def _enqueue_direct_upload(
        self, file_paths: list[str], target_cid: int, target_path: str
    ) -> None:
        if self._storage is None:
            QMessageBox.warning(self, "请先登录", "请先使用支付宝小程序扫码登录 115。")
            return
        job = _DirectUploadJob(
            file_paths=list(file_paths), target_cid=int(target_cid), target_path=target_path
        )
        self._work_queue.put(job)
        self._log_ui(
            "INFO",
            "手动上传",
            f"已加入上传队列：{len(file_paths)} 个文件 -> 115:{target_path}",
        )
        self._switch_page(self.PAGE_TRANSFER)

    def _sync_selected_task(self) -> None:
        task = self._get_selected_task()
        if task is None:
            QMessageBox.information(self, "提示", "请先选中要同步的任务。")
            return
        if self._storage is None:
            QMessageBox.warning(self, "请先登录", "请先完成 115 扫码登录再执行同步。")
            return
        self._enqueue_task_by_id(task.id)
        self._log_ui("INFO", task.name, "已加入手动同步队列")

    def _sync_all_enabled(self) -> None:
        if self._storage is None:
            QMessageBox.warning(self, "请先登录", "请先完成 115 扫码登录再执行同步。")
            return
        enabled_tasks = [t for t in self._config.tasks if t.enabled]
        if not enabled_tasks:
            QMessageBox.information(self, "提示", "当前没有已启用的同步任务。")
            return
        for task in enabled_tasks:
            self._enqueue_task_by_id(task.id)
        self._log_ui("INFO", "", f"已将 {len(enabled_tasks)} 个启用任务加入同步队列")

    def _toggle_pause_sync(self) -> None:
        ctrl = self._active_controller
        if ctrl is None or not self._is_running:
            return
        if ctrl.is_paused():
            ctrl.resume()
            self._is_paused = False
            self._update_transfer_control_buttons(running=True, paused=False)
            self._log_ui("INFO", "", "已继续当前传输/同步任务")
        else:
            ctrl.pause()
            self._is_paused = True
            self._update_transfer_control_buttons(running=True, paused=True)
            self.progress_label.setText("⏸ 已暂停当前传输（点击“继续传输”恢复，或“立即停止”彻底取消）")
            self.sync_banner_label.setText("⏸ 当前同步已暂停")
            self.speed_label.setText("⚡ 速度：已暂停")
            self._log_ui("WARN", "", "已暂停当前传输/同步任务")

    def _stop_current_sync(self) -> None:
        # 1. 清空排队中尚未开始的后续任务
        cleared = 0
        with self._queue_lock:
            while True:
                try:
                    pending = self._work_queue.get_nowait()
                except queue.Empty:
                    break
                if pending is None:
                    self._work_queue.put(None)
                    break
                if isinstance(pending, str):
                    self._queued_task_ids.discard(pending)
                self._work_queue.task_done()
                cleared += 1

        # 2. 强制中断当前活跃引擎/上传流（若处于暂停也会立即唤醒并关闭连接）
        ctrl = self._active_controller
        if ctrl is not None:
            ctrl.request_cancel()
            self.stop_btn.setEnabled(False)
            self.tasks_stop_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.tasks_pause_btn.setEnabled(False)
            self.stop_btn.setText("正在停止...")
            self.tasks_stop_btn.setText("停止中...")
            self.progress_label.setText("正在立即中止当前传输，请稍候...")
            self.sync_banner_label.setText("正在停止当前同步...")
            extra = f"（同时取消了 {cleared} 个排队任务）" if cleared > 0 else ""
            self._log_ui("WARN", "", f"已发送立即停止指令{extra}")
        elif cleared > 0:
            self._log_ui("WARN", "", f"已清空 {cleared} 个排队等待的任务")

    def _worker_loop(self) -> None:
        while True:
            item = self._work_queue.get()
            if item is None:
                break
            if isinstance(item, _DirectUploadJob):
                self._run_direct_upload_job(item)
                self._work_queue.task_done()
                continue

            task_id = item
            try:
                task = next((t for t in self._config.tasks if t.id == task_id), None)
                if task is None:
                    continue
                if self._storage is None:
                    self._bridge.log_received.emit(
                        "WARN", task.name, "跳过本次定时同步：尚未登录 115 账号"
                    )
                    continue

                engine = SyncEngine(
                    storage=self._storage,
                    db=self._db,
                    app_config=self._config,
                    on_log=lambda lvl, _tid, tname, msg: self._bridge.log_received.emit(
                        lvl, tname, msg
                    ),
                    on_progress=lambda prog: self._bridge.progress_received.emit(prog),
                )
                self._active_controller = engine
                self._bridge.queue_state_changed.emit(True, False)
                summary = engine.run_task(task)
                self._bridge.task_finished.emit(summary)

                if summary.error_message and any(
                    k in summary.error_message for k in ("登录", "失效", "过期", "风控", "911")
                ):
                    self._bridge.auth_expired.emit(summary.error_message)
            except AuthExpiredError as exc:
                self._bridge.auth_expired.emit(str(exc))
            except Exception as exc:
                self._bridge.log_received.emit("ERROR", "", f"后台同步线程异常: {exc}")
            finally:
                self._active_controller = None
                with self._queue_lock:
                    self._queued_task_ids.discard(task_id)
                self._scheduler.reschedule_after_run(task_id)
                self._bridge.queue_state_changed.emit(False, False)
                self._work_queue.task_done()

    def _run_direct_upload_job(self, job: _DirectUploadJob) -> None:
        storage = self._storage
        if storage is None:
            return
        ctrl = _DirectUploadController(storage)
        self._active_controller = ctrl
        self._bridge.queue_state_changed.emit(True, False)

        ok_cnt = 0
        fail_cnt = 0
        cancelled = False
        valid_paths = [Path(p) for p in job.file_paths if Path(p).is_file()]
        total_files = len(valid_paths)
        total_bytes = sum(p.stat().st_size for p in valid_paths)
        done_bytes = 0

        try:
            for idx, local_path in enumerate(valid_paths):
                if ctrl.is_cancelled():
                    cancelled = True
                    break
                ctrl.wait_if_paused()

                fsize = local_path.stat().st_size
                self._bridge.progress_received.emit(
                    SyncProgress(
                        task_id="__direct__",
                        task_name="手动上传",
                        phase="syncing",
                        current_file=local_path.name,
                        processed_files=idx,
                        total_files=total_files,
                        file_bytes_sent=0,
                        file_bytes_total=fsize,
                        task_bytes_sent=done_bytes,
                        task_bytes_total=total_bytes,
                        message=f"正在校验 SHA1：{local_path.name}",
                    )
                )
                try:
                    sha1 = compute_file_sha1_readonly(local_path, should_cancel=ctrl.is_cancelled)
                    estimator = SpeedEstimator()
                    last_ts = 0.0

                    def _on_prog(sent: int, total: int) -> None:
                        nonlocal last_ts
                        now = time.monotonic()
                        spd = estimator.update(sent, now=now)
                        if sent < total and (now - last_ts) < 0.15:
                            return
                        last_ts = now
                        t_sent = min(total_bytes, done_bytes + sent)
                        self._bridge.progress_received.emit(
                            SyncProgress(
                                task_id="__direct__",
                                task_name="手动上传",
                                phase="syncing",
                                current_file=local_path.name,
                                processed_files=idx,
                                total_files=total_files,
                                file_bytes_sent=sent,
                                file_bytes_total=total,
                                speed_bps=spd,
                                file_eta_sec=estimator.estimate_eta(max(0, total - sent)),
                                task_bytes_sent=t_sent,
                                task_bytes_total=total_bytes,
                                task_eta_sec=estimator.estimate_eta(max(0, total_bytes - t_sent)),
                                message=f"正在上传到 115:{job.target_path} -> {local_path.name}",
                            )
                        )

                    res = storage.upload_file(
                        local_path=local_path,
                        parent_cid=job.target_cid,
                        remote_name=local_path.name,
                        file_size=fsize,
                        file_sha1=sha1,
                        progress_cb=_on_prog,
                        should_cancel=ctrl.is_cancelled,
                        wait_if_paused=ctrl.wait_if_paused,
                    )
                    done_bytes += fsize
                    ok_cnt += 1
                    tag = "秒传成功" if res.reused else "上传成功"
                    self._bridge.log_received.emit(
                        "INFO", "手动上传", f"{tag}: {local_path.name} -> 115:{job.target_path}"
                    )
                except AuthExpiredError as exc:
                    self._bridge.auth_expired.emit(str(exc))
                    return
                except InterruptedError:
                    cancelled = True
                    break
                except Exception as exc:
                    if ctrl.is_cancelled():
                        cancelled = True
                        break
                    fail_cnt += 1
                    done_bytes += fsize
                    self._bridge.log_received.emit(
                        "ERROR", "手动上传", f"上传失败 {local_path.name}: {exc}"
                    )
        except InterruptedError:
            cancelled = True
        finally:
            self._active_controller = None
            self._bridge.queue_state_changed.emit(False, False)

        status_msg = (
            f"手动上传已停止（已完成 {ok_cnt}/{total_files}）"
            if cancelled
            else f"手动上传完成：成功 {ok_cnt} 个，失败 {fail_cnt} 个"
        )
        self._bridge.direct_upload_finished.emit(ok_cnt, fail_cnt, cancelled, status_msg)

    # ==================== 进度与状态 UI 刷新 ====================

    def _update_transfer_control_buttons(self, running: bool, paused: bool) -> None:
        self.pause_btn.setEnabled(running)
        self.tasks_pause_btn.setEnabled(running)
        self.stop_btn.setEnabled(running)
        self.tasks_stop_btn.setEnabled(running)

        self.stop_btn.setText("■ 立即停止")
        self.tasks_stop_btn.setText("■ 停止")

        if running and paused:
            self.pause_btn.setText("▶ 继续传输")
            self.tasks_pause_btn.setText("▶ 继续")
        else:
            self.pause_btn.setText("⏸ 暂停传输")
            self.tasks_pause_btn.setText("⏸ 暂停")

        if running:
            badge = "（已暂停）" if paused else "（进行中）"
            self.transfer_nav_btn.setText(f"⇅   传输管理 {badge}")
        else:
            self.transfer_nav_btn.setText("⇅   传输管理")

    def _on_queue_state_changed(self, running: bool, paused: bool) -> None:
        self._is_running = running
        self._is_paused = paused
        self._update_transfer_control_buttons(running, paused)

    def _on_sync_progress(self, progress: SyncProgress) -> None:
        if self._is_paused:
            return
        if progress.phase == "scanning":
            self.progress_bar.setRange(0, 0)
            msg = f"[{progress.task_name}] {progress.message}"
            self.progress_label.setText(msg)
            self.sync_banner_label.setText(msg)
            self.file_count_label.setText("扫描中...")
            self.bytes_progress_label.setText("传输进度：正在扫描本地变更...")
            self.speed_label.setText("⚡ 速度：--")
            self.eta_label.setText("⏱ 预估剩余：--")
            return

        msg = f"[{progress.task_name}] {progress.message}"
        self.progress_label.setText(msg)
        self.sync_banner_label.setText(msg)
        self.file_count_label.setText(
            f"文件进度：{progress.processed_files} / {progress.total_files}"
        )

        if progress.phase == "syncing" and progress.file_bytes_total > 0:
            file_pct = min(100.0, progress.file_bytes_sent * 100.0 / progress.file_bytes_total)
            self.progress_bar.setRange(0, 1000)
            self.progress_bar.setValue(int(round(file_pct * 10)))

            task_part = ""
            if progress.task_bytes_total > 0:
                task_pct = min(
                    100.0, progress.task_bytes_sent * 100.0 / progress.task_bytes_total
                )
                task_part = (
                    f"  |  总计：{format_bytes(progress.task_bytes_sent)} / "
                    f"{format_bytes(progress.task_bytes_total)} ({task_pct:.1f}%)"
                )

            self.bytes_progress_label.setText(
                f"当前：{format_bytes(progress.file_bytes_sent)} / "
                f"{format_bytes(progress.file_bytes_total)} ({file_pct:.1f}%){task_part}"
            )
            self.speed_label.setText(f"⚡ 速度：{format_speed(progress.speed_bps)}")

            file_eta_txt = format_eta(progress.file_eta_sec)
            task_eta_txt = format_eta(progress.task_eta_sec)
            if progress.task_bytes_total > progress.file_bytes_total:
                self.eta_label.setText(
                    f"⏱ 剩余：当前 {file_eta_txt} · 总计 {task_eta_txt}"
                )
            else:
                self.eta_label.setText(f"⏱ 预估剩余：{file_eta_txt}")
        else:
            self.progress_bar.setRange(0, 1000)
            if progress.total_files > 0:
                ratio = min(1.0, progress.processed_files / progress.total_files)
                self.progress_bar.setValue(int(round(ratio * 1000)))
            else:
                self.progress_bar.setValue(1000 if progress.phase == "finished" else 0)

            if progress.phase == "finished":
                self.bytes_progress_label.setText(
                    f"传输完成（上传 {progress.uploaded_files} · 秒传 {progress.reused_files} · 跳过 {progress.skipped_files}）"
                )
                self.speed_label.setText("⚡ 速度：--")
                self.eta_label.setText("⏱ 预估剩余：00:00")

    def _on_task_finished(self, summary: SyncSummary) -> None:
        ts_str = datetime.fromtimestamp(summary.finished_at).strftime("%m-%d %H:%M")
        for task in self._config.tasks:
            if task.id == summary.task_id:
                task.last_sync_at = ts_str
                task.last_status = summary.status_text
                break
        self._store.save(self._config)
        self._refresh_task_table()

        self.progress_bar.setRange(0, 1000)
        if summary.cancelled:
            self.progress_bar.setValue(0)
            self.bytes_progress_label.setText("传输进度：已手动停止")
            self.speed_label.setText("⚡ 速度：--")
            self.eta_label.setText("⏱ 预估剩余：已停止")
        else:
            self.progress_bar.setValue(1000 if not summary.error_message else 0)
            self.speed_label.setText("⚡ 速度：--")
            self.eta_label.setText("⏱ 预估剩余：已完成" if not summary.error_message else "⏱ 预估剩余：--")

        done_msg = f"[{summary.task_name}] {summary.status_text}"
        self.progress_label.setText(done_msg)
        self.sync_banner_label.setText(done_msg)

        if (summary.uploaded > 0 or summary.reused > 0) and self._storage is not None:
            self._fetch_space_info_async()
            self.all_files_page.reload_current()

        if summary.error_message or summary.failed > 0:
            self._notify_tray(f"同步提醒 - {summary.task_name}", summary.status_text, warn=True)

    def _on_direct_upload_finished(
        self, ok_cnt: int, fail_cnt: int, cancelled: bool, msg: str
    ) -> None:
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0 if (cancelled or fail_cnt > 0 and ok_cnt == 0) else 1000)
        self.progress_label.setText(msg)
        self.sync_banner_label.setText(msg)
        self.bytes_progress_label.setText(msg)
        self.speed_label.setText("⚡ 速度：--")
        self.eta_label.setText("⏱ 预估剩余：已停止" if cancelled else "⏱ 预估剩余：已完成")
        self._log_ui("WARN" if cancelled else "INFO", "手动上传", msg)
        if ok_cnt > 0 and self._storage is not None:
            self._fetch_space_info_async()
            self.all_files_page.reload_current()

    # ==================== 日志与工具 ====================

    def _load_recent_logs(self) -> None:
        entries = self._db.list_recent_logs(limit=120)
        for entry in entries:
            ts = datetime.fromtimestamp(entry.timestamp).strftime("%Y-%m-%d %H:%M:%S")
            prefix = f"[{entry.task_name}] " if entry.task_name else ""
            self.log_view.appendPlainText(f"{ts} [{entry.level}] {prefix}{entry.message}")

    def _log_ui(self, level: str, task_name: str, message: str) -> None:
        self._db.add_log(message=message, level=level, task_name=task_name)
        self._append_log_line(level, task_name, message)

    def _append_log_line(self, level: str, task_name: str, message: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prefix = f"[{task_name}] " if task_name else ""
        self.log_view.appendPlainText(f"{ts} [{level}] {prefix}{message}")

    def _clear_logs(self) -> None:
        self._db.clear_logs()
        self.log_view.clear()

    def _open_data_dir(self) -> None:
        data_dir = str(get_app_data_dir())
        if os.name == "nt":
            os.startfile(data_dir)  # type: ignore[attr-defined]

    # ==================== 窗口关闭与退出 ====================

    def closeEvent(self, event: QCloseEvent) -> None:  # type: ignore[override]
        if not self._quitting and self._config.minimize_to_tray and self._tray is not None:
            event.ignore()
            self.hide()
            self._notify_tray(
                __app_name__,
                "程序已最小化到系统托盘，将继续按设定周期后台自动同步。",
            )
            return
        self._cleanup_before_exit()
        event.accept()

    def _quit_application(self) -> None:
        self._quitting = True
        self._cleanup_before_exit()
        if self._tray is not None:
            self._tray.hide()
        QApplication.quit()

    def _cleanup_before_exit(self) -> None:
        self._scheduler.stop()
        if self._active_controller is not None:
            self._active_controller.request_cancel()
        self._work_queue.put(None)
        shutdown_stream_proxy()
        self._db.close()
