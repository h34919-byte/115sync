"""115sync 桌面应用入口（支持单实例防重复运行与 --minimized 静默启动）。"""

from __future__ import annotations

import sys

from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from app115sync import __app_name__
from app115sync.ui.main_window import MainWindow
from app115sync.ui.theme import APP_STYLESHEET

SINGLE_INSTANCE_KEY = "115sync_SingleInstance_IPC_v1"


def _notify_existing_instance() -> bool:
    """若已有实例在运行，发送唤醒信号并返回 True。"""
    socket = QLocalSocket()
    socket.connectToServer(SINGLE_INSTANCE_KEY)
    if socket.waitForConnected(400):
        socket.write(b"SHOW")
        socket.flush()
        socket.waitForBytesWritten(400)
        socket.disconnectFromServer()
        return True
    return False


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(__app_name__)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(APP_STYLESHEET)

    if "--smoke-test" in sys.argv:
        # 打包后离线自检：验证冻结环境下的依赖导入与主界面构建无异常
        import p115client  # noqa: F401
        import urllib3_future  # noqa: F401
        from app115sync.stream_proxy import LocalStreamProxy  # noqa: F401

        window = MainWindow(start_minimized=True)
        for idx in range(window.stack.count()):
            window._switch_page(idx)
        window._cleanup_before_exit()
        return 0

    if _notify_existing_instance():
        return 0

    start_minimized = "--minimized" in sys.argv
    window = MainWindow(start_minimized=start_minimized)

    # 监听后续重复启动请求并唤醒主窗口
    QLocalServer.removeServer(SINGLE_INSTANCE_KEY)
    server = QLocalServer()
    if server.listen(SINGLE_INSTANCE_KEY):

        def _on_new_connection() -> None:
            conn = server.nextPendingConnection()
            if conn:
                conn.waitForReadyRead(300)
                conn.close()
                conn.deleteLater()
            window.showNormal()
            window.raise_()
            window.activateWindow()

        server.newConnection.connect(_on_new_connection)

    if not start_minimized:
        window.show()

    exit_code = app.exec()
    server.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
