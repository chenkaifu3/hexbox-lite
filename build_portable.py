# -*- coding: utf-8 -*-
"""
HexBox-Lite 单机全能绿色免安装版一键打包脚本 (build_portable.py)
产物：
  release/HexBox-Lite_v1.5_HN1_Portable.zip
特性：
  1. 双击 HexBox-Lite.exe 即用，无需目标电脑安装 Python 或 D:\\HexBox；
  2. 仅打包必需中文 OCR 模型 (PP-OCRv5_mobile_rec.onnx) 与 ~800KB 静态游戏数据；
  3. 自动从本机 haidou_cache.db 只读导出纯净精简离线快照库（仅含 254 万+ 玩家
     spectral_snapshot_v1 与 spectral_snapshot_meta，剥离 ~800MB 原始对局与个人记录）；
  4. 自动附带已校准好的 data_updates/hexdata_calibration.json（8 点全分段官网标尺）。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile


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
    "torch",
    "tensorflow",
    "sklearn",
    "sympy",
    "lxml",
]


def export_slim_snapshot_db(src_db_path: str, dst_db_path: str) -> tuple[int, int, int]:
    """只读导出精简离线快照库（仅 spectral_snapshot_v1 + spectral_snapshot_meta，不含原始局与个人详单）"""
    if os.path.exists(dst_db_path):
        os.remove(dst_db_path)

    # 先用项目正式类初始化完整表结构，保证与新版软件 100% 兼容
    sys.path.insert(0, ROOT_DIR)
    from cache_store import HaidouCacheDB

    tmp_init = HaidouCacheDB(dst_db_path)
    tmp_init.close()

    dst = sqlite3.connect(dst_db_path)
    src = sqlite3.connect(f"file:{src_db_path}?mode=ro", uri=True)
    try:
        dst.execute("PRAGMA journal_mode=OFF;")
        dst.execute("PRAGMA synchronous=OFF;")
        dst.execute("PRAGMA temp_store=MEMORY;")

        # 复制 spectral_snapshot_meta
        meta_rows = src.execute(
            """
            SELECT region, built_at, total_edges, total_players, scored_players,
                   lambda2, win_t_stat, sorted_axes_json, lcc_ratio, axis_agreement
            FROM spectral_snapshot_meta
            """
        ).fetchall()
        dst.executemany(
            """
            INSERT OR REPLACE INTO spectral_snapshot_meta
            (region, built_at, total_edges, total_players, scored_players,
             lambda2, win_t_stat, sorted_axes_json, lcc_ratio, axis_agreement)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            meta_rows,
        )

        # 流式批量复制 spectral_snapshot_v1（254万行仅需数秒，低内存）
        cur_src = src.execute(
            """
            SELECT region, puuid, axis_val, mmr, ci_low, ci_high,
                   confidence_label, games_count, updated_at
            FROM spectral_snapshot_v1
            """
        )
        total_rows = 0
        scored_rows = 0
        while True:
            batch = cur_src.fetchmany(50000)
            if not batch:
                break
            dst.executemany(
                """
                INSERT INTO spectral_snapshot_v1
                (region, puuid, axis_val, mmr, ci_low, ci_high,
                 confidence_label, games_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            total_rows += len(batch)
            scored_rows += sum(1 for r in batch if r[3] is not None)
        dst.commit()

        # 压实并切回干净单文件 DELETE 模式（防止打包带入 -wal/-shm）
        dst.execute("PRAGMA journal_mode=DELETE;")
        dst.execute("VACUUM;")
        dst.commit()
    finally:
        src.close()
        dst.close()

    # 清理可能残留的 wal/shm
    for suf in ("-wal", "-shm"):
        p = dst_db_path + suf
        if os.path.exists(p):
            os.remove(p)

    edges_meta = int(meta_rows[0][2]) if meta_rows else 0
    return total_rows, scored_rows, edges_meta


def run_pyinstaller() -> None:
    os.chdir(ROOT_DIR)
    for d in (os.path.join(ROOT_DIR, "build"), os.path.join(ROOT_DIR, "dist")):
        if os.path.exists(d):
            shutil.rmtree(d)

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
        "--hidden-import", "cv2",
        "--hidden-import", "PIL",
        "--hidden-import", "httpx",
        "--hidden-import", "psutil",
        "--hidden-import", "hex_score",
        "--hidden-import", "asset_manager",
    ]
    for ex in EXCLUDES:
        args.extend(["--exclude-module", ex])
    args.append(os.path.join(ROOT_DIR, "main.py"))

    print("[1/4] Running PyInstaller (with --collect-binaries onnxruntime & DLL-scan guard)...")
    # PyInstaller 6.x 的 find_binary_dependencies 会硬编码将 PyQt5 置顶导入，
    # 随后同进程再导入 onnxruntime 会因 PyQt5 旧版 msvcp140.dll 引发 0xC0000005；
    # 通过 --collect-binaries onnxruntime 显式收集其全部 DLL，并在 DLL 路径探测子进程中跳过 onnxruntime 即可彻底根治。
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


def copy_assets() -> None:
    print("[2/4] Copying static data, Chinese OCR model & official calibration...")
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

    for fn in ("hexdata_calibration.json", "client_sync_override.json"):
        src = os.path.join(ROOT_DIR, "data_updates", fn)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(updates_dst, fn))

    # 裁剪 PyQt5 里无用的超大 QtWebEngine / QtQml / 翻译等冗余插件进一步瘦身
    internal_dir = os.path.join(DIST_DIR, "_internal")
    internal_qt = os.path.join(internal_dir, "PyQt5", "Qt5")
    for sub in ("translations", "qml"):
        p = os.path.join(internal_qt, sub)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
    # 清理 PyQt5/Qt5/bin 中可能与 onnxruntime 冲突的旧版 VC 运行库（统一复用 _internal 根目录新版 DLL）
    qt_bin = os.path.join(internal_qt, "bin")
    if os.path.isdir(qt_bin):
        for dll_name in ("msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
            root_dll = os.path.join(internal_dir, dll_name)
            old_dll = os.path.join(qt_bin, dll_name)
            if os.path.exists(root_dll) and os.path.exists(old_dll):
                try:
                    os.remove(old_dll)
                except Exception:
                    pass

    readme_txt = (
        "HexBox-Lite 海克斯大乱斗助手 — 单机全能绿色版\n"
        "================================================\n"
        "1. 使用方式：解压整个文件夹后，直接双击 HexBox-Lite.exe 即可运行（无需安装 Python）。\n"
        "2. 内置数据：已自带艾欧尼亚 (HN1) 254 万+ 玩家精简离线谱快照及 8 点官网标尺校准，\n"
        "   连上运行中的英雄联盟客户端后即可秒查隐藏分、进局自动显示双方 10 人预估分、选人评分与选牌联动打分。\n"
        "3. 游戏图标：英雄头像、装备与海克斯图标会在连上 LOL 客户端后自动从本地客户端毫秒级缓存到 asset_cache/ 目录。\n"
        "4. 快捷键：\n"
        "   - F8：局内随时唤出/隐藏双方隐藏分透明面板（即使关闭主界面自动弹出也可随时按 F8 唤出）\n"
        "   - F9：手动重扫当前三选一海克斯卡片\n"
        "   - Alt+1 / Alt+2 / Alt+3：手动记录本局已选海克斯（通常点击选卡会自动记录）\n"
        "5. 后续更新快照：主电脑重建新快照后，只需用新导出的精简 haidou_cache.db 覆盖本目录同名文件即可。\n"
    )
    with open(os.path.join(DIST_DIR, "使用说明.txt"), "w", encoding="utf-8") as f:
        f.write(readme_txt)


def build_zip(zip_path: str) -> float:
    print(f"[4/4] Creating portable ZIP: {zip_path} ...")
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
    t0 = time.perf_counter()
    run_pyinstaller()
    copy_assets()

    print("[3/4] Exporting slim 2.54M offline snapshot DB (stripped raw matches)...")
    src_db = os.path.join(ROOT_DIR, "haidou_cache.db")
    dst_db = os.path.join(DIST_DIR, "haidou_cache.db")
    tot_p, sc_p, edges_m = export_slim_snapshot_db(src_db, dst_db)
    db_mb = os.path.getsize(dst_db) / (1024 * 1024)
    print(f"      Exported slim DB: {db_mb:.1f} MB | {tot_p:,} players ({sc_p:,} scored, from {edges_m:,} edges)")

    zip_name = f"HexBox-Lite_v1.5_HN1_{tot_p // 10000}w_Portable.zip"
    zip_path = os.path.join(RELEASE_DIR, zip_name)
    zip_mb = build_zip(zip_path)

    dir_bytes = sum(
        os.path.getsize(os.path.join(r, f))
        for r, _d, fs in os.walk(DIST_DIR)
        for f in fs
    )
    print(
        f"\n=== PORTABLE BUILD COMPLETE in {time.perf_counter() - t0:.1f}s ===\n"
        f"  Folder : {DIST_DIR} ({dir_bytes / (1024*1024):.1f} MB uncompressed)\n"
        f"  Archive: {zip_path} ({zip_mb:.1f} MB compressed)\n"
    )


if __name__ == "__main__":
    main()
