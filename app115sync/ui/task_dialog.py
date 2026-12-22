"""新建 / 编辑单向增量同步任务对话框。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTime
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from app115sync.config import SyncTaskConfig
from app115sync.sync_engine import RemoteStorageProtocol
from app115sync.ui.remote_browser import RemoteBrowserDialog


class TaskDialog(QDialog):
    """配置单条本地文件夹 -> 115 网盘目录同步规则。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol | None,
        task: SyncTaskConfig | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑同步任务" if task else "新建同步任务")
        self.setMinimumWidth(540)
        self.setModal(True)

        self._storage = storage
        self._origin = task
        self._remote_cid = task.remote_cid if task else 0
        self._remote_path = task.remote_path if task else "/根目录"

        self.result_task: SyncTaskConfig | None = None
        self._build_ui()
        if task:
            self._load_task(task)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)

        safety_banner = QLabel(
            "安全模式：单向增量备份（本地只读扫描 → 上传至 115），绝不修改本地文件，绝不删除云端文件。"
        )
        safety_banner.setWordWrap(True)
        safety_banner.setStyleSheet(
            "background-color: #ECFDF5; color: #065F46; border: 1px solid #A7F3D0; "
            "border-radius: 6px; padding: 8px; font-weight: 500;"
        )
        root.addWidget(safety_banner)

        form = QFormLayout()
        form.setSpacing(10)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如：工作文档备份、家庭照片备份")
        form.addRow("任务名称：", self.name_edit)

        # 本地目录选择
        local_row = QHBoxLayout()
        self.local_edit = QLineEdit()
        self.local_edit.setPlaceholderText("请选择电脑上要备份的文件夹")
        local_row.addWidget(self.local_edit, 1)
        browse_local_btn = QPushButton("浏览...")
        browse_local_btn.clicked.connect(self._browse_local)
        local_row.addWidget(browse_local_btn)
        form.addRow("本地文件夹：", local_row)

        # 115 目标目录选择
        remote_row = QHBoxLayout()
        self.remote_edit = QLineEdit(self._remote_path)
        self.remote_edit.setReadOnly(True)
        remote_row.addWidget(self.remote_edit, 1)
        browse_remote_btn = QPushButton("选择 115 目录...")
        browse_remote_btn.clicked.connect(self._browse_remote)
        remote_row.addWidget(browse_remote_btn)
        form.addRow("115 目标目录：", remote_row)

        # 周期设定
        schedule_box = QVBoxLayout()
        schedule_box.setSpacing(6)

        interval_row = QHBoxLayout()
        self.radio_interval = QRadioButton("固定间隔自动扫描：每")
        self.radio_interval.setChecked(True)
        interval_row.addWidget(self.radio_interval)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(5, 10080)
        self.interval_spin.setValue(60)
        self.interval_spin.setSuffix(" 分钟")
        interval_row.addWidget(self.interval_spin)

        self.preset_combo = QComboBox()
        self.preset_combo.addItem("快捷周期...", 0)
        self.preset_combo.addItem("每 15 分钟", 15)
        self.preset_combo.addItem("每 30 分钟", 30)
        self.preset_combo.addItem("每 1 小时", 60)
        self.preset_combo.addItem("每 3 小时", 180)
        self.preset_combo.addItem("每 6 小时", 360)
        self.preset_combo.addItem("每 12 小时", 720)
        self.preset_combo.addItem("每 24 小时", 1440)
        self.preset_combo.currentIndexChanged.connect(self._apply_preset)
        interval_row.addWidget(self.preset_combo)
        interval_row.addStretch(1)
        schedule_box.addLayout(interval_row)

        daily_row = QHBoxLayout()
        self.radio_daily = QRadioButton("每天固定时间扫描：")
        daily_row.addWidget(self.radio_daily)
        self.daily_time_edit = QTimeEdit(QTime(23, 0))
        self.daily_time_edit.setDisplayFormat("HH:mm")
        daily_row.addWidget(self.daily_time_edit)
        daily_row.addStretch(1)
        schedule_box.addLayout(daily_row)

        self.radio_interval.toggled.connect(self._update_schedule_controls)
        form.addRow("定时周期：", schedule_box)

        # 同名文件更新策略
        self.conflict_combo = QComboBox()
        self.conflict_combo.addItem(
            "保留云端旧版，修改后的新版本自动加时间戳后缀上传（推荐，不丢历史）",
            "keep_both",
        )
        self.conflict_combo.addItem(
            "跳过云端已存在的同名文件（仅上传全新文件名）",
            "skip_existing",
        )
        form.addRow("本地文件更新时：", self.conflict_combo)

        # 忽略规则
        self.use_default_ignore_chk = QCheckBox(
            "同时启用全局默认忽略规则（跳过 .tmp、~$*、.git/、node_modules/ 等）"
        )
        self.use_default_ignore_chk.setChecked(True)
        form.addRow("", self.use_default_ignore_chk)

        self.ignore_edit = QPlainTextEdit()
        self.ignore_edit.setPlaceholderText(
            "可选：每行一条额外忽略规则（目录以 / 结尾），例如：\n*.log\nCache/\n私人草稿/"
        )
        self.ignore_edit.setFixedHeight(80)
        form.addRow("额外忽略规则：", self.ignore_edit)

        self.enabled_chk = QCheckBox("启用此同步任务")
        self.enabled_chk.setChecked(True)
        form.addRow("", self.enabled_chk)

        root.addLayout(form)

        # 底部按钮
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QPushButton("保存任务")
        save_btn.setProperty("primary", True)
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(save_btn)
        root.addLayout(btn_row)

        self._update_schedule_controls()

    def _update_schedule_controls(self) -> None:
        is_interval = self.radio_interval.isChecked()
        self.interval_spin.setEnabled(is_interval)
        self.preset_combo.setEnabled(is_interval)
        self.daily_time_edit.setEnabled(not is_interval)

    def _apply_preset(self) -> None:
        mins = int(self.preset_combo.currentData() or 0)
        if mins > 0:
            self.interval_spin.setValue(mins)

    def _browse_local(self) -> None:
        start_dir = self.local_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择要备份的本地文件夹", start_dir)
        if chosen:
            self.local_edit.setText(chosen)
            if not self.name_edit.text().strip():
                self.name_edit.setText(Path(chosen).name or "本地备份")

    def _browse_remote(self) -> None:
        if self._storage is None:
            QMessageBox.information(
                self, "提示", "请先在主界面完成 115 扫码登录，再选择云端目标目录。"
            )
            return
        dlg = RemoteBrowserDialog(
            self._storage,
            initial_cid=self._remote_cid,
            initial_path=self._remote_path,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._remote_cid = dlg.selected_cid
            self._remote_path = dlg.selected_path
            self.remote_edit.setText(self._remote_path)

    def _load_task(self, task: SyncTaskConfig) -> None:
        self.name_edit.setText(task.name)
        self.local_edit.setText(task.local_dir)
        self._remote_cid = task.remote_cid
        self._remote_path = task.remote_path
        self.remote_edit.setText(task.remote_path)

        if task.schedule_type == "daily":
            self.radio_daily.setChecked(True)
            t = QTime.fromString(task.daily_time, "HH:mm")
            if t.isValid():
                self.daily_time_edit.setTime(t)
        else:
            self.radio_interval.setChecked(True)
            self.interval_spin.setValue(max(5, task.interval_minutes))

        idx = self.conflict_combo.findData(task.conflict_policy)
        if idx >= 0:
            self.conflict_combo.setCurrentIndex(idx)

        self.use_default_ignore_chk.setChecked(task.use_default_ignores)
        self.ignore_edit.setPlainText("\n".join(task.ignore_patterns))
        self.enabled_chk.setChecked(task.enabled)
        self._update_schedule_controls()

    def _save(self) -> None:
        local_dir = self.local_edit.text().strip()
        if not local_dir or not Path(local_dir).is_dir():
            QMessageBox.warning(self, "提示", "请选择一个有效的本地文件夹。")
            return

        name = self.name_edit.text().strip() or Path(local_dir).name or "未命名任务"
        ignores = [
            line.strip()
            for line in self.ignore_edit.toPlainText().splitlines()
            if line.strip()
        ]

        schedule_type = "daily" if self.radio_daily.isChecked() else "interval"
        daily_time = self.daily_time_edit.time().toString("HH:mm")

        if self._origin is not None:
            task = SyncTaskConfig.from_dict(self._origin.to_dict())
        else:
            task = SyncTaskConfig()

        task.name = name
        task.local_dir = local_dir
        task.remote_cid = int(self._remote_cid)
        task.remote_path = self._remote_path or "/根目录"
        task.enabled = self.enabled_chk.isChecked()
        task.schedule_type = schedule_type
        task.interval_minutes = int(self.interval_spin.value())
        task.daily_time = daily_time
        task.use_default_ignores = self.use_default_ignore_chk.isChecked()
        task.ignore_patterns = ignores
        task.conflict_policy = str(self.conflict_combo.currentData() or "keep_both")

        self.result_task = task
        self.accept()
