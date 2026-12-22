"""UI 公共图标与现代浅色 115 风格样式表。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap


def create_app_icon() -> QIcon:
    """绘制简洁清爽的 115sync 应用图标（无需外部图片资源）。"""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    # 圆角亮蓝背景
    painter.setBrush(QColor("#1677FF"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 14, 14)

    # 居中绘制 115 文字与向上同步标识
    painter.setPen(QColor("#FFFFFF"))
    font = QFont("Segoe UI", 16, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(pixmap.rect().adjusted(0, 6, 0, 0), Qt.AlignmentFlag.AlignCenter, "115")

    font_small = QFont("Segoe UI", 10, QFont.Weight.Bold)
    painter.setFont(font_small)
    painter.drawText(pixmap.rect().adjusted(0, 0, 0, -34), Qt.AlignmentFlag.AlignCenter, "▲")

    painter.end()
    return QIcon(pixmap)


APP_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #FFFFFF;
    color: #1F2328;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}

/* ---- 左侧导航栏 ---- */
QFrame#Sidebar {
    background-color: #F4F6F9;
    border-right: 1px solid #E5E7EB;
}
QLabel#SidebarSection {
    color: #8C959F;
    font-size: 12px;
    font-weight: 500;
    padding: 8px 12px 4px 12px;
    border: none;
}
QPushButton#NavButton {
    text-align: left;
    background-color: transparent;
    border: none;
    border-radius: 8px;
    padding: 9px 14px;
    color: #24292F;
    font-size: 13px;
    font-weight: 500;
}
QPushButton#NavButton:hover {
    background-color: #E8EEF6;
}
QPushButton#NavButton:checked {
    background-color: #1677FF;
    color: #FFFFFF;
    font-weight: 600;
}

/* ---- 右侧顶部栏与内容卡片 ---- */
QFrame#TopBar {
    background-color: #FFFFFF;
    border-bottom: 1px solid #EEF0F4;
}
QFrame#Card {
    background-color: #FFFFFF;
    border: 1px solid #E5E7EB;
    border-radius: 10px;
}

/* ---- 通用分组框与按钮 ---- */
QGroupBox {
    background-color: #FFFFFF;
    border: 1px solid #E5E7EB;
    border-radius: 10px;
    margin-top: 12px;
    padding: 12px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: #1F2328;
}
QPushButton {
    background-color: #FFFFFF;
    border: 1px solid #D8DEE6;
    border-radius: 7px;
    padding: 6px 14px;
    color: #24292F;
}
QPushButton:hover {
    background-color: #F3F5F8;
    border-color: #C4CCD6;
}
QPushButton:pressed {
    background-color: #E8ECF2;
}
QPushButton:disabled {
    color: #9CA3AF;
    background-color: #F8FAFC;
    border-color: #E5E7EB;
}
QPushButton[primary="true"] {
    background-color: #1677FF;
    border: 1px solid #1677FF;
    color: #FFFFFF;
    font-weight: 600;
}
QPushButton[primary="true"]:hover {
    background-color: #0958D9;
    border-color: #0958D9;
}
QPushButton[primary="true"]:disabled {
    background-color: #91CAFF;
    border-color: #91CAFF;
    color: #FFFFFF;
}
QPushButton[pill="true"] {
    border-radius: 16px;
    padding: 6px 16px;
}
QPushButton[danger="true"] {
    color: #CF222E;
    border-color: #F1C0C4;
    background-color: #FFFFFF;
}
QPushButton[danger="true"]:hover {
    background-color: #FFEBE9;
}
QPushButton[warning="true"] {
    color: #B45309;
    border-color: #FCD34D;
    background-color: #FFFBEB;
    font-weight: 600;
}
QPushButton[warning="true"]:hover {
    background-color: #FEF3C7;
}
QPushButton[flatlink="true"] {
    background-color: transparent;
    border: none;
    color: #1677FF;
    padding: 2px 4px;
}
QPushButton[flatlink="true"]:hover {
    color: #0958D9;
    text-decoration: underline;
    background-color: transparent;
}
QPushButton[breadcrumb="true"] {
    background-color: transparent;
    border: none;
    border-radius: 4px;
    color: #57606A;
    padding: 3px 6px;
    font-size: 13px;
}
QPushButton[breadcrumb="true"]:hover {
    background-color: #F0F4F8;
    color: #1677FF;
}
QPushButton[breadcrumbActive="true"] {
    background-color: transparent;
    border: none;
    color: #1677FF;
    font-weight: 600;
    padding: 3px 6px;
    font-size: 13px;
}

/* ---- 输入框与搜索框 ---- */
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTimeEdit {
    background-color: #FFFFFF;
    border: 1px solid #D8DEE6;
    border-radius: 7px;
    padding: 5px 10px;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTimeEdit:focus {
    border-color: #1677FF;
}
QLineEdit#SearchBox {
    background-color: #F2F4F7;
    border: 1px solid transparent;
    border-radius: 16px;
    padding: 6px 14px;
    color: #1F2328;
}
QLineEdit#SearchBox:focus {
    background-color: #FFFFFF;
    border-color: #1677FF;
}

/* ---- 表格（清爽 115 列表风） ---- */
QTableWidget {
    background-color: #FFFFFF;
    border: none;
    gridline-color: #F2F4F7;
    selection-background-color: #EFF6FF;
    selection-color: #1D4ED8;
    outline: 0;
}
QTableWidget::item {
    padding: 6px 8px;
    border-bottom: 1px solid #F2F4F7;
}
QTableWidget::item:hover {
    background-color: #F8FAFC;
}
QHeaderView::section {
    background-color: #FFFFFF;
    border: none;
    border-bottom: 1px solid #EBEEF5;
    padding: 8px 8px;
    font-weight: 500;
    color: #6B7280;
}

/* ---- 进度条 ---- */
QProgressBar {
    background-color: #E8EDF3;
    border: none;
    border-radius: 4px;
    height: 8px;
    text-align: center;
}
QProgressBar::chunk {
    background-color: #1677FF;
    border-radius: 4px;
}
QProgressBar#StorageBar {
    background-color: #DFE5EE;
    border-radius: 3px;
    height: 6px;
}
QProgressBar#StorageBar::chunk {
    background-color: #1677FF;
    border-radius: 3px;
}
"""
