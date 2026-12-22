"""构建 115sync Windows 免安装绿色便携包（PyInstaller onedir + ZIP 压缩包）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPixmap

ROOT = Path(__file__).resolve().parent
ASSETS_DIR = ROOT / "assets"
ICON_PATH = ASSETS_DIR / "115sync.ico"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
RELEASE_DIR = ROOT / "release"

# 读取版本号
sys.path.insert(0, str(ROOT))
from app115sync import __app_name__, __version__  # noqa: E402


USAGE_README = f"""{__app_name__} v{__version__}（Windows 64位 免安装绿色版）
============================================================

一、使用方法
1. 将本压缩包完整解压到电脑任意目录（例如 D:\\115sync\\，请不要直接在压缩包内双击运行）。
2. 进入解压后的文件夹，直接双击 115sync.exe 即可运行，无需安装 Python 或任何运行库。
3. 首次打开后，点击右上角「支付宝扫码登录」，用手机 115 App 扫码即可登录。
   （默认使用支付宝小程序独立通道，与官方 115生活电脑端及手机 App 互不抢号）

二、主要功能
- 全部文件：分页浏览 115 网盘目录、搜索、新建文件夹、上传文件、双击在线预览文本/图片、
  大视频免下载调用 PotPlayer / VLC / mpv 流式播放。
- 最近上传：查看 115 云端最近上传与本机同步上传记录，支持安全清除列表记录（绝不删云端/本地文件）。
- 同步任务：本地文件夹严格只读 -> 115 网盘单向增量定时备份（不删云端、保留历史版本）。
- 传输管理：实时进度、速度、预估剩余时间，支持暂停/继续与立即停止。
- 设置：防风控请求间隔、最小化到系统托盘、Windows 开机静默自启、忽略规则、清理预览缓存。

三、数据存储说明（隐私安全）
- 本便携包不含任何个人账号数据。
- 每台电脑上的登录凭据（经 Windows DPAPI 加密）、同步任务配置、增量索引与日志均独立保存在：
  %APPDATA%\\115sync\\
- 软件绝不会在您的本地备份文件夹内创建任何隐藏文件，也绝不会修改或删除本地或云端文件。

四、常见问题
- 若 Windows Defender / 杀毒软件首次弹窗提示未知发布者，点击「更多信息 -> 仍要运行」即可。
- 播放 115 云端大视频（PotPlayer / VLC）期间，请保持 115sync 在后台或系统托盘运行。
"""


def generate_ico(dest: Path) -> None:
    """用 Qt 渲染高分辨率圆角图标并保存为多尺寸 Windows .ico 文件。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])

    size = 256
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#1677FF"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(16, 16, 224, 224, 54, 54)

    painter.setPen(QColor("#FFFFFF"))
    font_main = QFont("Segoe UI", 64, QFont.Weight.Bold)
    painter.setFont(font_main)
    painter.drawText(pixmap.rect().adjusted(0, 26, 0, 0), Qt.AlignmentFlag.AlignCenter, "115")

    font_arrow = QFont("Segoe UI", 38, QFont.Weight.Bold)
    painter.setFont(font_arrow)
    painter.drawText(pixmap.rect().adjusted(0, 0, 0, -134), Qt.AlignmentFlag.AlignCenter, "▲")
    painter.end()

    tmp_png = dest.with_suffix(".png")
    pixmap.save(str(tmp_png), "PNG")

    with Image.open(tmp_png) as img:
        img.save(
            dest,
            format="ICO",
            sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
        )
    try:
        tmp_png.unlink()
    except OSError:
        pass
    _ = app


def run_pyinstaller() -> Path:
    """使用 PyInstaller 构建精简的 onedir 独立目录版。"""
    hidden_imports = [
        "p115client",
        "p115client.tool.attr",
        "p115cipher",
        "p115oss",
        "p115pickcode",
        "urllib3",
        "urllib3_future",
        "urllib3_future_request",
        "qh3",
        "jh2",
        "h11",
        "orjson",
        "brotli",
        "zstandard",
        "qrcode",
        "qrcode.image.pil",
        "PIL",
        "PIL.Image",
        "Crypto",
        "Crypto.Cipher",
        "Crypto.Cipher.AES",
        "Crypto.Cipher.PKCS1_v1_5",
        "Crypto.PublicKey.RSA",
        "Crypto.Hash.MD5",
        "Crypto.Hash.SHA1",
        "Crypto.Hash.SHA256",
        "Crypto.Util.Padding",
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "PySide6.QtNetwork",
    ]

    excludes = [
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineQuick",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuickWidgets",
        "PySide6.QtQuick3D",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DExtras",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtCharts",
        "PySide6.QtGraphs",
        "PySide6.QtDataVisualization",
        "PySide6.QtDesigner",
        "PySide6.QtSql",
        "PySide6.QtTest",
        "PySide6.QtWebChannel",
        "PySide6.QtWebSockets",
        "PySide6.QtRemoteObjects",
        "PySide6.QtBluetooth",
        "PySide6.QtNfc",
        "PySide6.QtPositioning",
        "PySide6.QtSensors",
        "PySide6.QtSerialPort",
        "PySide6.QtSpatialAudio",
        "PySide6.QtStateMachine",
        "pytest",
        "rich",
        "pygments",
        "markdown_it",
        "tkinter",
        "_tkinter",
        "aiohttp",
    ]

    import importlib.util

    spec = importlib.util.find_spec("p115client")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("未在当前虚拟环境中找到 p115client 包")
    p115_pkg_dir = Path(spec.submodule_search_locations[0]).resolve()

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        __app_name__,
        "--icon",
        str(ICON_PATH),
        # p115client 启动时会通过 Path(__path__[0]).iterdir() 扫描子模块，需保留其源码目录
        "--add-data",
        f"{p115_pkg_dir}{os.pathsep}p115client",
        "--collect-submodules",
        "p115client",
        "--collect-submodules",
        "urllib3_future",
        "--collect-binaries",
        "qh3",
        "--collect-binaries",
        "Crypto",
    ]
    for mod in hidden_imports:
        cmd.extend(["--hidden-import", mod])
    for ex in excludes:
        cmd.extend(["--exclude-module", ex])
    cmd.append(str(ROOT / "main.py"))

    print("Running PyInstaller...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    out_dir = DIST_DIR / __app_name__
    if not (out_dir / f"{__app_name__}.exe").is_file():
        raise RuntimeError(f"未找到构建产物: {out_dir / (__app_name__ + '.exe')}")
    return out_dir


def prune_unused_qt_artifacts(app_dir: Path) -> None:
    """移除 PyInstaller 误带入的超大无关 Qt 插件/语言包及缓存目录（不影响桌面界面运行）。"""
    internal_root = app_dir / "_internal"
    # 清理 _internal\p115client 里的 __pycache__
    for cache_dir in internal_root.rglob("__pycache__"):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir, ignore_errors=True)

    internal = internal_root / "PySide6"
    if not internal.exists():
        return
    # 仅保留中英文 Qt 翻译，清理其它几十种语言包
    trans = internal / "translations"
    if trans.is_dir():
        for f in trans.iterdir():
            name = f.name.lower()
            if not any(k in name for k in ("zh_cn", "zh_tw", "en.")):
                try:
                    f.unlink()
                except OSError:
                    pass
    # 移除明显未使用的超大 Qt6 附加 DLL（如 WebEngine / Quick / Qml / Pdf / Multimedia）
    unused_prefixes = (
        "qt6webengine",
        "qt6pdf",
        "qt6quick",
        "qt6qml",
        "qt6multimedia",
        "qt6charts",
        "qt63d",
        "qt6designer",
        "qt6sql",
        "qt6shadertools",
        "opengl32sw",
    )
    for dll in internal.rglob("*.dll"):
        if dll.name.lower().startswith(unused_prefixes):
            try:
                dll.unlink()
            except OSError:
                pass


def create_portable_zip(app_dir: Path) -> Path:
    """写入使用说明并生成干净的免安装 ZIP 压缩包。"""
    (app_dir / "使用说明.txt").write_text(USAGE_README, encoding="utf-8")

    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    zip_name = f"{__app_name__}_v{__version__}_win64_portable.zip"
    zip_path = RELEASE_DIR / zip_name
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(app_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(__app_name__) / file_path.relative_to(app_dir)
                zf.write(file_path, arcname=arcname.as_posix())
    return zip_path


def main() -> int:
    print(f"Building {__app_name__} v{__version__} portable package...")
    generate_ico(ICON_PATH)
    app_dir = run_pyinstaller()
    prune_unused_qt_artifacts(app_dir)

    # 离线冒烟自检构建出的 .exe
    exe_path = app_dir / f"{__app_name__}.exe"
    print(f"Smoke-testing frozen executable: {exe_path}")
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    subprocess.run([str(exe_path), "--smoke-test"], env=env, check=True, timeout=30)
    print("Smoke test PASSED!")

    zip_path = create_portable_zip(app_dir)
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"Portable ZIP created: {zip_path} ({size_mb:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
