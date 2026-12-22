"""115 网盘云端目录浏览与选择弹窗（支持进入子目录与新建文件夹）。"""

from __future__ import annotations

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app115sync.sync_engine import RemoteFolder, RemoteStorageProtocol


class _LoadFoldersWorker(QThread):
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
            folders = self._storage.list_folders(self._cid)
            self.loaded.emit(self._cid, folders)
        except Exception as exc:
            self.failed.emit(str(exc))


class RemoteBrowserDialog(QDialog):
    """可视化浏览 115 云端目录并选择备份目标目录。"""

    def __init__(
        self,
        storage: RemoteStorageProtocol,
        initial_cid: int = 0,
        initial_path: str = "/根目录",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("选择 115 网盘目标文件夹")
        self.setMinimumSize(500, 440)
        self.setModal(True)

        self._storage = storage
        self._stack: list[tuple[int, str]] = [(0, "根目录")]
        if initial_cid != 0:
            self._stack = [(0, "根目录"), (initial_cid, initial_path.strip("/").split("/")[-1] or str(initial_cid))]
        self._worker: _LoadFoldersWorker | None = None

        self.selected_cid: int = initial_cid
        self.selected_path: str = initial_path

        self._build_ui()
        self._load_current()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        top_bar = QHBoxLayout()
        self.up_btn = QPushButton("↑ 返回上级")
        self.up_btn.clicked.connect(self._go_up)
        top_bar.addWidget(self.up_btn)

        self.path_label = QLabel("/根目录")
        self.path_label.setStyleSheet(
            "background-color: #FFFFFF; border: 1px solid #D0D7DE; "
            "border-radius: 6px; padding: 5px 10px; color: #1F2328;"
        )
        top_bar.addWidget(self.path_label, 1)

        self.mkdir_btn = QPushButton("+ 新建文件夹")
        self.mkdir_btn.clicked.connect(self._create_folder)
        top_bar.addWidget(self.mkdir_btn)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self._load_current)
        top_bar.addWidget(self.refresh_btn)

        root.addLayout(top_bar)

        self.list_widget = QListWidget()
        self.list_widget.setStyleSheet(
            "QListWidget { background: #FFFFFF; border: 1px solid #D0D7DE; border-radius: 6px; }"
            "QListWidget::item { padding: 7px 10px; }"
        )
        self.list_widget.itemDoubleClicked.connect(self._on_item_double_clicked)
        root.addWidget(self.list_widget, 1)

        self.hint_label = QLabel("双击进入子目录，单击选中或直接点击“选择当前目录”确认。")
        self.hint_label.setStyleSheet("color: #57606A; font-size: 12px;")
        root.addWidget(self.hint_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self.ok_btn = QPushButton("选择此目录")
        self.ok_btn.setProperty("primary", True)
        self.ok_btn.clicked.connect(self._confirm_selection)
        btn_row.addWidget(self.ok_btn)
        root.addLayout(btn_row)

    def _current_cid(self) -> int:
        return self._stack[-1][0]

    def _current_path(self) -> str:
        if len(self._stack) == 1:
            return "/根目录"
        return "/" + "/".join(name for _, name in self._stack[1:])

    def _load_current(self) -> None:
        self.path_label.setText(self._current_path())
        self.up_btn.setEnabled(len(self._stack) > 1)
        self.list_widget.clear()
        self.hint_label.setText("正在加载 115 目录列表...")
        self.ok_btn.setEnabled(False)
        self.mkdir_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)

        self._worker = _LoadFoldersWorker(self._storage, self._current_cid(), self)
        self._worker.loaded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_loaded(self, cid: int, folders: list[RemoteFolder]) -> None:
        if cid != self._current_cid():
            return
        self.list_widget.clear()
        for folder in folders:
            item = QListWidgetItem(f"📁  {folder.name}")
            item.setData(Qt.ItemDataRole.UserRole, folder)
            self.list_widget.addItem(item)

        self.hint_label.setText(
            f"共 {len(folders)} 个子目录。双击可进入下级；直接点“选择此目录”则选定当前所在目录（或高亮目录）。"
        )
        self.ok_btn.setEnabled(True)
        self.mkdir_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)

    def _on_failed(self, err: str) -> None:
        self.hint_label.setText(f"加载失败: {err}")
        self.ok_btn.setEnabled(True)
        self.mkdir_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        QMessageBox.warning(self, "读取目录失败", f"无法读取 115 目录：\n{err}")

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        folder: RemoteFolder | None = item.data(Qt.ItemDataRole.UserRole)
        if not folder:
            return
        self._stack.append((folder.cid, folder.name))
        self._load_current()

    def _go_up(self) -> None:
        if len(self._stack) > 1:
            self._stack.pop()
            self._load_current()

    def _create_folder(self) -> None:
        name, ok = QInputDialog.getText(self, "新建 115 文件夹", "请输入文件夹名称：")
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        if any(ch in name for ch in '<>"'):
            QMessageBox.warning(self, "名称无效", '115 文件夹名不能包含 < > " 字符。')
            return
        try:
            self._storage.create_folder(self._current_cid(), name)
            self._load_current()
        except Exception as exc:
            QMessageBox.critical(self, "创建失败", f"创建 115 目录失败：\n{exc}")

    def _confirm_selection(self) -> None:
        selected_item = self.list_widget.currentItem()
        if selected_item is not None:
            folder: RemoteFolder | None = selected_item.data(Qt.ItemDataRole.UserRole)
            if folder:
                self.selected_cid = folder.cid
                base = "" if len(self._stack) == 1 else self._current_path()
                self.selected_path = f"{base}/{folder.name}"
                self.accept()
                return

        self.selected_cid = self._current_cid()
        self.selected_path = self._current_path()
        self.accept()
