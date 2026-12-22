"""115 扫码登录（支持选择不与手机互踢的终端）及手动 Cookie 备用登录弹窗。"""

from __future__ import annotations

import io
import threading
import time

import qrcode
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app115sync.client_115 import (
    P115StorageAdapter,
    RECOMMENDED_LOGIN_APPS,
    QrLoginSession,
    create_qr_login_session,
    fetch_qr_login_cookies,
    poll_qr_login_status,
)


def _render_qrcode_pixmap(content: str, size: int = 210) -> QPixmap:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(content)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pixmap = QPixmap()
    pixmap.loadFromData(buf.getvalue(), "PNG")
    return pixmap.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


class _QrPollWorker(QThread):
    """后台线程：申请二维码并持续轮询扫码状态。"""

    qr_ready = Signal(str)
    status_changed = Signal(str)
    login_succeeded = Signal(str, str, str, str)  # cookies, user_id, user_name, app
    login_failed = Signal(str)

    def __init__(self, app: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.app = app
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        try:
            self.status_changed.emit("正在向 115 请求登录二维码...")
            session: QrLoginSession = create_qr_login_session(app=self.app)
            self.qr_ready.emit(session.qrcode_url)
            self.status_changed.emit("请打开手机 115 App 扫描上方二维码")

            while not self._stop_event.is_set():
                try:
                    status, desc = poll_qr_login_status(session)
                except Exception as exc:
                    self.status_changed.emit(f"网络波动，正在重试查询状态... ({exc})")
                    self._stop_event.wait(2.5)
                    continue

                self.status_changed.emit(desc)
                if status == 2:
                    cookies, uid, uname = fetch_qr_login_cookies(session)
                    if not uname or not uid:
                        try:
                            adapter = P115StorageAdapter(cookies)
                            info = adapter.verify_login()
                            uid = uid or info.get("user_id", "")
                            uname = uname or info.get("user_name", "")
                        except Exception:
                            pass
                    self.login_succeeded.emit(cookies, uid, uname, self.app)
                    return
                if status in (-1, -2):
                    self.login_failed.emit(desc)
                    return

                # 每次间隔 2 秒，低频友好
                self._stop_event.wait(2.0)
        except Exception as exc:
            if not self._stop_event.is_set():
                self.login_failed.emit(f"扫码登录异常: {exc}")


class LoginDialog(QDialog):
    """115 账号登录对话框。"""

    def __init__(self, default_app: str = "alipaymini", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("登录 115 网盘")
        self.setMinimumWidth(440)
        self.setModal(True)

        self.result_cookies: str = ""
        self.result_user_id: str = ""
        self.result_user_name: str = ""
        self.result_app: str = default_app

        self._worker: _QrPollWorker | None = None
        self._build_ui(default_app)
        self._start_qr_login()

    def _build_ui(self, default_app: str) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)

        tabs = QTabWidget()
        root.addWidget(tabs)

        # ---- 选项卡 1：扫码登录 ----
        qr_tab = QWidget()
        qr_layout = QVBoxLayout(qr_tab)
        qr_layout.setSpacing(10)

        self.tip_label = QLabel()
        self.tip_label.setWordWrap(True)
        qr_layout.addWidget(self.tip_label)

        app_row = QHBoxLayout()
        app_row.addWidget(QLabel("登录端类型："))
        self.app_combo = QComboBox()
        selected_idx = 0
        for i, (code, label) in enumerate(RECOMMENDED_LOGIN_APPS):
            self.app_combo.addItem(label, code)
            if code == default_app:
                selected_idx = i
        self.app_combo.setCurrentIndex(selected_idx)
        self.app_combo.currentIndexChanged.connect(self._on_app_changed)
        app_row.addWidget(self.app_combo, 1)
        qr_layout.addLayout(app_row)
        self._update_app_tip(str(self.app_combo.currentData() or "alipaymini"))

        self.qr_label = QLabel("正在加载二维码...")
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setFixedSize(224, 224)
        self.qr_label.setStyleSheet(
            "background-color: #FFFFFF; border: 1px solid #D0D7DE; border-radius: 8px;"
        )
        qr_box = QHBoxLayout()
        qr_box.addStretch(1)
        qr_box.addWidget(self.qr_label)
        qr_box.addStretch(1)
        qr_layout.addLayout(qr_box)

        self.status_label = QLabel("准备就绪")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #424A53; font-weight: 500;")
        qr_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.refresh_btn = QPushButton("刷新二维码")
        self.refresh_btn.clicked.connect(self._start_qr_login)
        btn_row.addWidget(self.refresh_btn)
        btn_row.addStretch(1)
        qr_layout.addLayout(btn_row)

        tabs.addTab(qr_tab, "手机扫码登录（推荐）")

        # ---- 选项卡 2：手动 Cookie 登录 ----
        cookie_tab = QWidget()
        cookie_layout = QVBoxLayout(cookie_tab)
        cookie_layout.setSpacing(10)

        cookie_tip = QLabel(
            "如果扫码遇到网络问题，可粘贴 115 会话 Cookie（包含 UID、CID、SEID、KID）："
        )
        cookie_tip.setWordWrap(True)
        cookie_layout.addWidget(cookie_tip)

        self.cookie_edit = QPlainTextEdit()
        self.cookie_edit.setPlaceholderText("例如：UID=xxx; CID=xxx; SEID=xxx; KID=xxx")
        self.cookie_edit.setFixedHeight(130)
        cookie_layout.addWidget(self.cookie_edit)

        cookie_btn_row = QHBoxLayout()
        cookie_btn_row.addStretch(1)
        self.verify_cookie_btn = QPushButton("验证并登录")
        self.verify_cookie_btn.setProperty("primary", True)
        self.verify_cookie_btn.clicked.connect(self._on_verify_cookie)
        cookie_btn_row.addWidget(self.verify_cookie_btn)
        cookie_layout.addLayout(cookie_btn_row)
        cookie_layout.addStretch(1)

        tabs.addTab(cookie_tab, "手动 Cookie 登录（备用）")

        # 底部取消按钮
        bottom_row = QHBoxLayout()
        bottom_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        bottom_row.addWidget(cancel_btn)
        root.addLayout(bottom_row)

    def _stop_worker(self) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(1500)
            self._worker = None

    def _update_app_tip(self, app_code: str) -> None:
        if app_code == "os_windows":
            self.tip_label.setText(
                "⚠ 抢号提醒：当前选择了「115 电脑端 Windows」，若本机也登录了官方 115生活客户端，\n"
                "两边共用同一通道会导致互相顶下线，强烈建议保持默认的「支付宝小程序」。"
            )
            self.tip_label.setStyleSheet(
                "background-color: #FEF2F2; color: #B91C1C; border: 1px solid #FECACA; "
                "border-radius: 6px; padding: 8px; font-weight: 500;"
            )
        elif app_code == "web":
            self.tip_label.setText(
                "提示：网页端会话可能与浏览器中的 115 网页版互相顶掉，优先推荐默认的「支付宝小程序」。"
            )
            self.tip_label.setStyleSheet(
                "background-color: #FFFBEB; color: #92400E; border: 1px solid #FDE68A; "
                "border-radius: 6px; padding: 8px;"
            )
        else:
            self.tip_label.setText(
                "防互踢推荐：默认使用「支付宝小程序」独立通道扫码登录，\n"
                "可与官方 115生活电脑端、手机 115 App 同时在线，互不顶号。"
            )
            self.tip_label.setStyleSheet(
                "background-color: #EFF6FF; color: #1E40AF; border: 1px solid #BFDBFE; "
                "border-radius: 6px; padding: 8px;"
            )

    def _on_app_changed(self) -> None:
        app_code = str(self.app_combo.currentData() or "alipaymini")
        self._update_app_tip(app_code)
        self._start_qr_login()

    def _start_qr_login(self) -> None:
        self._stop_worker()
        app_code = str(self.app_combo.currentData() or "alipaymini")
        self.qr_label.setPixmap(QPixmap())
        self.qr_label.setText("正在获取二维码...")
        self.status_label.setText("正在连接 115...")
        self.status_label.setStyleSheet("color: #424A53;")

        self._worker = _QrPollWorker(app=app_code, parent=self)
        self._worker.qr_ready.connect(self._on_qr_ready)
        self._worker.status_changed.connect(self._on_status_changed)
        self._worker.login_succeeded.connect(self._on_login_succeeded)
        self._worker.login_failed.connect(self._on_login_failed)
        self._worker.start()

    def _on_qr_ready(self, qr_url: str) -> None:
        self.qr_label.setPixmap(_render_qrcode_pixmap(qr_url))

    def _on_status_changed(self, text: str) -> None:
        self.status_label.setText(text)

    def _on_login_succeeded(self, cookies: str, uid: str, uname: str, app: str) -> None:
        self.result_cookies = cookies
        self.result_user_id = uid
        self.result_user_name = uname
        self.result_app = app
        self.accept()

    def _on_login_failed(self, msg: str) -> None:
        self.status_label.setText(msg)
        self.status_label.setStyleSheet("color: #CF222E; font-weight: 600;")

    def _on_verify_cookie(self) -> None:
        raw = self.cookie_edit.toPlainText().strip()
        if not raw:
            QMessageBox.warning(self, "提示", "请先输入 115 Cookie。")
            return
        self.verify_cookie_btn.setEnabled(False)
        self.verify_cookie_btn.setText("正在验证...")
        try:
            adapter = P115StorageAdapter(raw)
            info = adapter.verify_login()
            self.result_cookies = raw
            self.result_user_id = info.get("user_id", "")
            self.result_user_name = info.get("user_name", "")
            self.result_app = str(self.app_combo.currentData() or "alipaymini")
            self.accept()
        except Exception as exc:
            QMessageBox.critical(self, "验证失败", f"Cookie 无效或网络异常：\n{exc}")
        finally:
            self.verify_cookie_btn.setEnabled(True)
            self.verify_cookie_btn.setText("验证并登录")

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._stop_worker()
        super().closeEvent(event)

    def reject(self) -> None:
        self._stop_worker()
        super().reject()
