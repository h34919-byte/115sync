"""全局设置对话框（防风控节流、托盘行为、开机自启与默认忽略规则）。"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app115sync.autostart import is_autostart_enabled
from app115sync.config import AppConfig


class SettingsDialog(QDialog):
    """应用全局参数设置。"""

    def __init__(self, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("全局设置")
        self.setMinimumWidth(480)
        self.setModal(True)

        self._config = config
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        self.delay_spin = QDoubleSpinBox()
        self.delay_spin.setRange(0.5, 10.0)
        self.delay_spin.setSingleStep(0.2)
        self.delay_spin.setDecimals(1)
        self.delay_spin.setSuffix(" 秒")
        self.delay_spin.setValue(max(0.5, float(self._config.request_delay_sec)))
        form.addRow("防风控请求间隔：", self.delay_spin)

        delay_hint = QLabel("每次网盘操作前的最小等待间隔，建议保持 1.0 ~ 2.0 秒以防触发 115 风控。")
        delay_hint.setStyleSheet("color: #57606A; font-size: 12px;")
        delay_hint.setWordWrap(True)
        form.addRow("", delay_hint)

        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(0, 5)
        self.retries_spin.setValue(int(self._config.max_retries))
        self.retries_spin.setSuffix(" 次")
        form.addRow("单文件失败重试：", self.retries_spin)

        self.tray_chk = QCheckBox("点击窗口关闭按钮时最小化到系统托盘（继续定时同步）")
        self.tray_chk.setChecked(self._config.minimize_to_tray)
        form.addRow("后台常驻：", self.tray_chk)

        self.autostart_chk = QCheckBox("Windows 开机自动启动（静默启动到系统托盘）")
        self.autostart_chk.setChecked(is_autostart_enabled() or self._config.auto_start)
        form.addRow("开机自启：", self.autostart_chk)

        self.ignore_edit = QPlainTextEdit()
        self.ignore_edit.setFixedHeight(130)
        self.ignore_edit.setPlainText("\n".join(self._config.default_ignore_patterns))
        form.addRow("全局默认忽略规则：", self.ignore_edit)

        root.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QPushButton("保存设置")
        save_btn.setProperty("primary", True)
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(save_btn)
        root.addLayout(btn_row)

    def _save(self) -> None:
        self._config.request_delay_sec = float(self.delay_spin.value())
        self._config.max_retries = int(self.retries_spin.value())
        self._config.minimize_to_tray = self.tray_chk.isChecked()
        self._config.auto_start = self.autostart_chk.isChecked()
        self._config.default_ignore_patterns = [
            line.strip()
            for line in self.ignore_edit.toPlainText().splitlines()
            if line.strip()
        ]
        self.accept()
