# -*- coding: utf-8 -*-
"""
HexBox-Lite 最精简绿色免安装版一键打包脚本 v2.1 (build_portable.py)
产物：
  release/HexBox-Lite_v2.1_HN1_Portable.zip
核心精简特性：
  1. 双击 HexBox-Lite.exe 即用，无需目标电脑安装 Python 或 D:\\HexBox；
  2. 采用 v2 极简紧凑只读二进制离线快照 snapshot_hn1.bin（10B blake2b-80 排序 + 16B/人 + mmap 零内存二分秒查），
     337 万有效快照玩家仅 ~51.4 MB（压缩后 ~45 MB，零锁表、零 WAL 损坏风险）；
  3. 仅打包必需中文 OCR 模型 (PP-OCRv5_mobile_rec.onnx)、~800 KB 静态游戏数据与 ~500 KB 当季补丁实采包；
  4. 彻底移除 OpenCV (cv2) 依赖改用内置 PIL+numpy，并自动裁剪无用 Qt 插件/翻译/QML，便携版默认关闭自动挂机爬虫；
  5. 打包前自动清除旧版产物，打包后自动清理临时 build/ 与 .spec 文件，支持 --snapshot-only 单独导出最新离线包。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sys
import time
import zipfile


APP_VERSION = "v2.1"
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
HEXBOX_SRC = r"D:\HexBox"
DIST_DIR = os.path.join(ROOT_DIR, "dist", "HexBox-Lite")
RELEASE_DIR = os.path.join(ROOT_DIR, "release")

REQUIRED_DATA_FILES = [
    "hexdata_insights.json",
    "champions.json",
    "augments.json",
    "augment_aliases.json",
    "augment_stage_value_v1.json",
    "augment_matchup_v1.json",
    "hero_formula_items.json",
    "hero_postgame_benchmarks_v1.json",
    "item_names.json",
    "augment_presets.json",
]

REQUIRED_MODEL_FILES = [
    "PP-OCRv5_mobile_rec.onnx",
    "PP-OCRv5_mobile_rec_keys.txt",
]

EXCLUDES = [
    "cv2",
    "scipy",
    "matplotlib",
    "pandas",
    "tkinter",
    "unittest",
    "pytest",
    "IPython",
    "jupyter",
    "notebook",
    "PyQt6",
    "PySide6",
    "PySide2",
    "PyQt5.QtWebEngine",
    "PyQt5.QtWebEngineCore",
    "PyQt5.QtWebEngineWidgets",
    "PyQt5.QtQml",
    "PyQt5.QtQuick",
    "PyQt5.QtMultimedia",
    "PyQt5.QtSql",
    "PyQt5.QtTest",
    "PyQt5.QtNetwork",
    "PyQt5.QtBluetooth",
    "PyQt5.QtPositioning",
    "PyQt5.QtLocation",
    "PyQt5.QtSensors",
    "PyQt5.QtSerialPort",
    "PyQt5.QtPrintSupport",
    "PyQt5.QtOpenGL",
    "PyQt5.QtDBus",
    "PyQt5.QtXml",
    "PyQt5.QtDesigner",
    "torch",
    "tensorflow",
    "sklearn",
    "sympy",
    "lxml",
]

UNUSED_QT_DLL_PREFIXES = (
    "Qt5WebEngine",
    "Qt5Quick",
    "Qt5Qml",
    "Qt5Multimedia",
    "Qt5Designer",
    "Qt5Location",
    "Qt5Positioning",
    "Qt5Sensors",
    "Qt5Bluetooth",
    "Qt5Nfc",
    "Qt5SerialPort",
    "Qt5Sql",
    "Qt5Test",
    "Qt5WebSockets",
    "Qt5WebChannel",
    "Qt5Network",
    "Qt5PrintSupport",
    "Qt5OpenGL",
    "Qt5DBus",
    "Qt5Xml",
    "opengl32sw",
    "d3dcompiler_",
)

UNUSED_QT_PLUGIN_DIRS = (
    "sqldrivers",
    "mediaservice",
    "audio",
    "bearer",
    "geoservices",
    "position",
    "printsupport",
    "sensorgestures",
    "sensors",
    "webview",
    "playlistformats",
    "qmltooling",
    "scenegraph",
)


def clean_old_artifacts() -> None:
    """清除旧版打包目录、残留 spec 与旧 release 压缩包"""
    for p in (
        os.path.join(ROOT_DIR, "build"),
        os.path.join(ROOT_DIR, "dist"),
        os.path.join(ROOT_DIR, "HexBox-Lite.spec"),
    ):
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            os.remove(p)
    if os.path.isdir(RELEASE_DIR):
        for old_zip in glob.glob(os.path.join(RELEASE_DIR, "HexBox-Lite_*.zip")):
            try:
                os.remove(old_zip)
            except OSError:
                pass


def run_pyinstaller() -> None:
    os.chdir(ROOT_DIR)
    args = [
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name", "HexBox-Lite",
        "--collect-binaries", "onnxruntime",
        "--hidden-import", "win32gui",
        "--hidden-import", "win32api",
        "--hidden-import", "win32con",
        "--hidden-import", "onnxruntime",
        "--hidden-import", "PIL",
        "--hidden-import", "PIL.ImageOps",
        "--hidden-import", "httpx",
        "--hidden-import", "psutil",
        "--hidden-import", "hex_score",
        "--hidden-import", "asset_manager",
        "--hidden-import", "binary_snapshot",
        "--hidden-import", "daily_updater",
        "--hidden-import", "ui_themes",
    ]
    for ex in EXCLUDES:
        args.extend(["--exclude-module", ex])
    args.append(os.path.join(ROOT_DIR, "main.py"))

    print("[1/4] Running PyInstaller (minimal onedir + onnxruntime DLL-scan guard)...")
    import PyInstaller.__main__ as pyi_main
    import PyInstaller.building.build_main as bm

    orig_fbd = bm.find_binary_dependencies

    def _safe_fbd(binaries, import_packages, symlink_suppression_patterns):
        filtered = [p for p in import_packages if not str(p).startswith("onnxruntime")]
        return orig_fbd(binaries, filtered, symlink_suppression_patterns)

    bm.find_binary_dependencies = _safe_fbd
    try:
        pyi_main.run(args)
    finally:
        bm.find_binary_dependencies = orig_fbd


def prune_unneeded_binaries() -> float:
    """安全裁剪绝不使用的 ffmpeg 视频解码库与冗余 Qt 插件/DLL，返回节省的 MB"""
    saved_bytes = 0
    internal_dir = os.path.join(DIST_DIR, "_internal")

    def _rm_file(path: str) -> None:
        nonlocal saved_bytes
        try:
            sz = os.path.getsize(path)
            os.remove(path)
            saved_bytes += sz
        except OSError:
            pass

    def _rm_dir(path: str) -> None:
        nonlocal saved_bytes
        if not os.path.isdir(path):
            return
        for r, _ds, fs in os.walk(path):
            for fn in fs:
                try:
                    saved_bytes += os.path.getsize(os.path.join(r, fn))
                except OSError:
                    pass
        shutil.rmtree(path, ignore_errors=True)

    # 1) 裁剪 cv2 仅用于视频解码的 ~26MB ffmpeg DLL（本程序仅用 cv2 做图像缩放与灰度转换）
    for ff in glob.glob(os.path.join(internal_dir, "**", "opencv_videoio_ffmpeg*.dll"), recursive=True):
        _rm_file(ff)

    # 2) 裁剪 PyQt5 冗余翻译、QML、无用插件与无用 DLL
    internal_qt = os.path.join(internal_dir, "PyQt5", "Qt5")
    for sub in ("translations", "qml"):
        _rm_dir(os.path.join(internal_qt, sub))

    qt_plugins = os.path.join(internal_qt, "plugins")
    for pdir in UNUSED_QT_PLUGIN_DIRS:
        _rm_dir(os.path.join(qt_plugins, pdir))

    qt_bin = os.path.join(internal_qt, "bin")
    if os.path.isdir(qt_bin):
        for fn in os.listdir(qt_bin):
            full = os.path.join(qt_bin, fn)
            if not os.path.isfile(full):
                continue
            if any(fn.startswith(pref) for pref in UNUSED_QT_DLL_PREFIXES):
                _rm_file(full)
        # 清理 PyQt5/Qt5/bin 中可能与 onnxruntime 冲突的旧版 VC 运行库（统一复用 _internal 根目录新版 DLL）
        for dll_name in ("msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
            root_dll = os.path.join(internal_dir, dll_name)
            old_dll = os.path.join(qt_bin, dll_name)
            if os.path.exists(root_dll) and os.path.exists(old_dll):
                _rm_file(old_dll)

    return saved_bytes / (1024 * 1024)


def copy_assets() -> None:
    print("[2/4] Copying minimal static data, Chinese OCR model, calibration & pruning binaries...")
    data_dst = os.path.join(DIST_DIR, "data")
    models_dst = os.path.join(DIST_DIR, "models")
    updates_dst = os.path.join(DIST_DIR, "data_updates")
    os.makedirs(data_dst, exist_ok=True)
    os.makedirs(models_dst, exist_ok=True)
    os.makedirs(updates_dst, exist_ok=True)

    for fn in REQUIRED_DATA_FILES:
        src = os.path.join(HEXBOX_SRC, "data", fn)
        if not os.path.exists(src):
            raise FileNotFoundError(f"Missing required data file: {src}")
        shutil.copy2(src, os.path.join(data_dst, fn))

    for fn in REQUIRED_MODEL_FILES:
        src = os.path.join(HEXBOX_SRC, "models", fn)
        if not os.path.exists(src):
            raise FileNotFoundError(f"Missing required model file: {src}")
        shutil.copy2(src, os.path.join(models_dst, fn))

    for fn in ("client_sync_override.json",):
        src = os.path.join(ROOT_DIR, "data_updates", fn)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(updates_dst, fn))

    # 绿色便携版默认关闭自动挂机爬虫与自动重建（防止小库误重建顶掉内置数百万场只读快照；开箱零带宽秒查）
    portable_daily_cfg = {
        "enabled": False,
        "daily_target_edges": 80000,
        "catchup_enabled": True,
        "catchup_per_day_edges": 45000,
        "max_catchup_edges": 160000,
        "auto_rebuild": False,
        "min_rebuild_interval_hours": 20.0,
        "today_date": "",
        "today_added_edges": 0,
        "last_rebuild_date": "",
        "last_rebuild_at": 0,
        "last_anchor_refresh_date": "",
    }
    with open(os.path.join(updates_dst, "daily_auto_update.json"), "w", encoding="utf-8") as f:
        json.dump(portable_daily_cfg, f, ensure_ascii=False, indent=2)

    pruned_mb = prune_unneeded_binaries()
    print(f"      Pruned unneeded runtime binaries: -{pruned_mb:.1f} MB")


def write_readme(
    bin_mb: float,
    rec_cnt: int,
    sc_cnt: int,
    edges_m: int,
    seed_patch: str = "",
    seed_games: int = 0,
    seed_mb: float = 0.0,
) -> None:
    seed_desc = (
        f"3. 当季补丁精简聚合包（data_updates/patch_meta_seed.json.gz，仅 {seed_mb:.2f} MB）：\n"
        f"   - 内置国服 v{seed_patch} 实采 {seed_games:,} 场纯净英雄/成装/海克斯/双卡胜率统计，开箱零采集即满血可用。\n"
        f"   - 后续若在本地继续采集，或游戏更新新补丁后自动后台同步并采集，本地数据库会自动覆盖接管离线包。\n"
        if seed_patch and seed_games > 0
        else "3. 当季补丁实采聚合：开启采集后自动按补丁分桶累加国服英雄/成装/海克斯胜率。\n"
    )
    readme_txt = (
        f"HexBox-Lite 海克斯大乱斗助手 {APP_VERSION} — 最精简只读二进制绿色全能版\n"
        "====================================================================\n"
        "1. 使用方式：解压整个文件夹后，直接双击 HexBox-Lite.exe 即可运行（无需安装 Python）。\n"
        "   主界面右上角支持「科技深 / 浅色奶霜」一键切换主题并自动记忆。\n"
        "2. 只读二进制离线快照（snapshot_hn1.bin）：\n"
        f"   - 内置艾欧尼亚 (HN1) {edges_m:,} 场稀疏对称 Lanczos + 正态隐空间全局车队 CG（全 LCC 无监督分母）重建的\n"
        f"     {rec_cnt:,} 名有效活跃玩家离线快照（含 {sc_cnt:,} 名正式有分玩家），\n"
        f"     采用 16 字节极简定长排序 + mmap 零内存秒查（仅 {bin_mb:.1f} MB，单局查分 < 0.5 ms）。\n"
        "   - 首次启动自动创建轻量级本地缓存库，默认关闭后台挂机采集与自动重建（内建只读快照防退化保护，防止本地小库误覆盖数百万场离线快照；\n"
        "     如需在本机自动滚动更新，点击主界面「日更:关」即可一键开启）；游戏更新时启动客户端后台自动静默同步新版本资产。\n"
        f"{seed_desc}"
        "4. 选人 / 选牌 / 动态出装全套辅助：\n"
        "   - 支持选人英雄梯度与下步出装、局内常规 3 卡与烬模式 4 卡选牌评分、以及 F8 侧边栏底部实时 2999 背包动态出装推荐（流派锁纯 + 海克斯联动 + 敌方针对）。\n"
        "5. 后续极速跨机更新离线数据（无需重新打包整包）：\n"
        "   - 主电脑更新后执行 python build_portable.py --snapshot-only，会自动在 release/ 导出：\n"
        "     ① snapshot_hn1.bin（最新隐藏分只读二进制快照）\n"
        "     ② patch_meta_seed.json.gz（最新当季补丁选英雄/动态出装/海克斯精简包，约 1~2 MB）\n"
        "   - 直接把这 2 个文件覆盖拷进便携包根目录与 data_updates/ 目录，重启即刻生效！\n"
        "6. 局内浮窗与快捷键：\n"
        "   - 隐藏分面板默认停靠游戏左上角偏下、选牌面板居中偏上（同时支持常规 3 卡与烬模式 4 卡），均可拖动与点 × 关闭；\n"
        "   - F8：局内随时唤出/隐藏双方隐藏分面板；\n"
        "   - F9：手动重扫当前海克斯卡片；\n"
        "   - Alt+1 / Alt+2 / Alt+3 / Alt+4：手动记录本局已选海克斯。\n"
    )
    with open(os.path.join(DIST_DIR, "使用说明.txt"), "w", encoding="utf-8") as f:
        f.write(readme_txt)


def build_zip(zip_path: str) -> float:
    print(f"[4/4] Creating minimal portable ZIP: {zip_path} ...")
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    if os.path.exists(zip_path):
        os.remove(zip_path)
    parent = os.path.dirname(DIST_DIR)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, _dirs, files in os.walk(DIST_DIR):
            for fn in files:
                full = os.path.join(root, fn)
                arc = os.path.relpath(full, parent)
                zf.write(full, arc)
    return os.path.getsize(zip_path) / (1024 * 1024)


def main() -> None:
    ap = argparse.ArgumentParser(description="HexBox-Lite 最精简只读二进制绿色版打包工具")
    ap.add_argument("--snapshot-only", action="store_true", help="仅导出只读二进制 snapshot_hn1.bin 与 patch_meta_seed.json.gz 到 release/")
    ap.add_argument("--keep-dist", action="store_true", help="打包完毕后保留 dist/HexBox-Lite 解压目录供本地验证")
    args = ap.parse_args()

    sys.path.insert(0, ROOT_DIR)
    import sqlite3
    from pathlib import Path
    from binary_snapshot import export_binary_snapshot
    from cache_store import HaidouCacheDB
    from data_loader import DEFAULT_HEXBOX_ROOT, HexDataStore, export_patch_meta_seed

    class _ReadOnlyCacheProxy:
        """零写锁只读代理：供导出 patch_meta_seed 时并发读取正在挂机采集的 haidou_cache.db"""
        def __init__(self, db_path: str):
            self.db_path = db_path
        def _open_readonly_conn(self) -> sqlite3.Connection:
            c = sqlite3.connect(f"file:{Path(self.db_path).as_posix()}?mode=ro", uri=True)
            c.execute("PRAGMA busy_timeout=15000;")
            return c
        load_patch_meta_stats = HaidouCacheDB.load_patch_meta_stats

    src_db = os.path.join(ROOT_DIR, "haidou_cache.db")
    store_tmp = HexDataStore(DEFAULT_HEXBOX_ROOT)
    target_ver = store_tmp.game_version

    if args.snapshot_only:
        t0 = time.perf_counter()
        os.makedirs(RELEASE_DIR, exist_ok=True)
        out_bin = os.path.join(RELEASE_DIR, "snapshot_hn1.bin")
        rec_cnt, sc_cnt, edges_m = export_binary_snapshot(src_db, out_bin, region="HN1", min_games=3)
        mb = os.path.getsize(out_bin) / (1024 * 1024)
        out_seed = os.path.join(RELEASE_DIR, "patch_meta_seed.json.gz")
        sp, sg, smb = export_patch_meta_seed(_ReadOnlyCacheProxy(src_db), out_seed, region="HN1", target_patch=target_ver)
        print(
            f"[OK] Exported {out_bin} ({mb:.2f} MB) in {time.perf_counter() - t0:.1f}s | "
            f"{rec_cnt:,} records ({sc_cnt:,} scored, from {edges_m:,} edges)\n"
            f"[OK] Exported {out_seed} ({smb:.2f} MB) | patch v{sp} ({sg:,} games)"
        )
        return

    t0 = time.perf_counter()
    clean_old_artifacts()
    run_pyinstaller()
    copy_assets()

    print("[3/4] Exporting compact read-only binary snapshot (snapshot_hn1.bin) & patch meta seed...")
    dst_bin = os.path.join(DIST_DIR, "snapshot_hn1.bin")
    rec_cnt, sc_cnt, edges_m = export_binary_snapshot(src_db, dst_bin, region="HN1", min_games=3)
    bin_mb = os.path.getsize(dst_bin) / (1024 * 1024)
    print(f"      Exported binary snapshot: {bin_mb:.2f} MB | {rec_cnt:,} active records ({sc_cnt:,} scored, from {edges_m:,} edges)")

    dst_seed = os.path.join(DIST_DIR, "data_updates", "patch_meta_seed.json.gz")
    seed_patch, seed_games, seed_mb = export_patch_meta_seed(_ReadOnlyCacheProxy(src_db), dst_seed, region="HN1", target_patch=target_ver)
    print(f"      Exported patch meta seed: {seed_mb:.2f} MB | patch v{seed_patch} ({seed_games:,} games)")

    write_readme(bin_mb, rec_cnt, sc_cnt, edges_m, seed_patch=seed_patch, seed_games=seed_games, seed_mb=seed_mb)

    zip_name = f"HexBox-Lite_{APP_VERSION}_HN1_Portable.zip"
    zip_path = os.path.join(RELEASE_DIR, zip_name)
    zip_mb = build_zip(zip_path)

    dir_bytes = sum(
        os.path.getsize(os.path.join(r, f))
        for r, _d, fs in os.walk(DIST_DIR)
        for f in fs
    )

    # 清理中间临时 build/ 与 .spec，保持工程目录整洁
    for tmp_p in (os.path.join(ROOT_DIR, "build"), os.path.join(ROOT_DIR, "HexBox-Lite.spec")):
        if os.path.isdir(tmp_p):
            shutil.rmtree(tmp_p, ignore_errors=True)
        elif os.path.exists(tmp_p):
            os.remove(tmp_p)
    if not args.keep_dist and os.path.isdir(os.path.join(ROOT_DIR, "dist")):
        shutil.rmtree(os.path.join(ROOT_DIR, "dist"), ignore_errors=True)

    print(
        f"\n=== MINIMAL BINARY PORTABLE BUILD COMPLETE in {time.perf_counter() - t0:.1f}s ===\n"
        f"  Snapshot: snapshot_hn1.bin ({bin_mb:.2f} MB, {rec_cnt:,} active / {sc_cnt:,} scored)\n"
        f"  Unpacked: {dir_bytes / (1024 * 1024):.1f} MB\n"
        f"  Archive : {zip_path} ({zip_mb:.1f} MB compressed)\n"
    )


if __name__ == "__main__":
    main()
