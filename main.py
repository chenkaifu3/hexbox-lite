# -*- coding: utf-8 -*-
"""
HexBox-Lite 海克斯大乱斗轻量助手启动入口 (main.py)
注意:
1. 必须优先导入 ocr_watcher (onnxruntime/cv2) 加载新版 VC 运行库，随后再导入 PyQt5。
2. 必须在 QApplication 实例化前启用 High-DPI 浮点缩放，彻底适配 2K/4K 125%~200% 系统缩放。
"""
from __future__ import annotations

import io
import os
import sys
import urllib3

# 1. 优先加载 ONNXRuntime / OpenCV 动态库
from data_loader import DEFAULT_HEXBOX_ROOT, HexDataStore
from ocr_watcher import LocalAugmentOcr
from reco_engine import AugmentRecoEngine
from lcu_client import LcuConnector
from mmr_estimator import MmrEstimator

# 2. 再加载 PyQt5 并开启 Per-Monitor 高分屏无损浮点缩放
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import QApplication, QMessageBox
from overlay_ui import MainControlWindow


def setup_high_dpi() -> None:
    if hasattr(Qt, "HighDpiScaleFactorRoundingPolicy"):
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)


def main() -> int:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    setup_high_dpi()

    app = QApplication(sys.argv)
    app.setApplicationName("HexBox-Lite")
    app.setFont(QFont("Microsoft YaHei UI", 10))

    root_dir = os.environ.get("HEXBOX_DATA_ROOT", DEFAULT_HEXBOX_ROOT)
    if not os.path.exists(os.path.join(root_dir, "data", "augments.json")):
        QMessageBox.critical(
            None,
            "未找到静态资源包",
            f"未找到基础数据目录: {root_dir}\\data\n请确认 D:\\HexBox 目录存在，或通过环境变量 HEXBOX_DATA_ROOT 指定。",
        )
        return 1

    store = HexDataStore(root_dir)
    reco = AugmentRecoEngine(store)
    ocr = LocalAugmentOcr(store)
    lcu = LcuConnector()
    estimator = MmrEstimator(store, lcu)

    win = MainControlWindow(store, reco, ocr, lcu, estimator)
    win.show()
    return app.exec_()


class _NullStream(io.TextIOBase):
    """纯内存无副作用空输出流，彻底避免 --windowed 模式下打开 Windows 'nul' 设备报 FileNotFoundError。"""

    encoding = "utf-8"
    errors = "replace"

    def write(self, s: str) -> int:
        return len(s) if s else 0

    def writelines(self, lines) -> None:
        return None

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = _NullStream()
    if sys.stderr is None:
        sys.stderr = _NullStream()
    try:
        sys.exit(main())
    except Exception:
        import ctypes
        import traceback
        err_txt = traceback.format_exc()
        _base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
        log_path = os.path.join(_base, "startup_error.log")
        try:
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(err_txt)
        except Exception:
            pass
        ctypes.windll.user32.MessageBoxW(0, err_txt[:1200], "HexBox-Lite Startup Error", 0x10)
        sys.exit(1)
