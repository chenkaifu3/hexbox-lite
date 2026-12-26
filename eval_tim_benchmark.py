# -*- coding: utf-8 -*-
"""
TIM 群聊 Hexdata 官网查分截图 · 独立只读对账分析核心 (eval_tim_benchmark.py)
定位：
- 绝不介入、绝不修改隐藏分核心算法与本地主数据库（100% 只读对账基准）；
- 自动扫描 TIM 群聊图片缓存目录（或任意指定目录），按尺寸 (1440px) 与宣纸底色 (#FAF9F5) 筛出 Hexdata 个人查分卡；
- 复用本地 PP-OCRv5 ONNX 模型提取：玩家名#编号、区服（严格只取艾欧尼亚 HN1）、官网预估海斗分、官网稳定性、截至时间与近期对局均分；
- 与本地最新全服快照（或 --live 纯只读 LCU 实时投影）自动对账，供 CLI 与 一键官网对账 GUI 共用。
"""
from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

from data_loader import HexDataStore, LOCAL_UPDATES_DIR
from ocr_watcher import LocalAugmentOcr

def _detect_default_tim_group2_dir() -> str:
    """自动探测本机 TIM/QQ 群聊图片缓存目录（支持 HEXBOX_BENCHMARK_DIR 覆盖，源码不含任何个人账号路径）。"""
    env_dir = os.environ.get("HEXBOX_BENCHMARK_DIR", "").strip()
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    tf_root = Path.home() / "Documents" / "Tencent Files"
    if tf_root.is_dir():
        cands: List[Tuple[float, str]] = []
        for sub in tf_root.iterdir():
            if not sub.is_dir() or not sub.name.isdigit():
                continue
            g2 = sub / "Image" / "Group2"
            if g2.is_dir():
                try:
                    cands.append((g2.stat().st_mtime, str(g2)))
                except OSError:
                    cands.append((0.0, str(g2)))
        if cands:
            cands.sort(reverse=True)
            return cands[0][1]
    return ""


DEFAULT_TIM_GROUP2_DIR = _detect_default_tim_group2_dir()
CACHE_PATH = os.path.join(LOCAL_UPDATES_DIR, "tim_benchmark_cache.json")
CSV_OUT_PATH = os.path.join(LOCAL_UPDATES_DIR, "tim_benchmark_latest.csv")

# Hexdata 1440px 标准查分图顶部固定区域 ROI (x1, y1, x2, y2)
_ROI_NAME = (178, 36, 860, 122)            # 玩家名 #编号
_ROI_SERVER = (178, 122, 840, 174)         # 区服 · 海克斯大乱斗近 30 局 · Lv.xxx
_ROI_SCORE = (48, 240, 820, 480)           # 大号黑字海斗分（如 3076）
_ROI_META = (48, 550, 860, 622)            # 估值稳定性 高/较低 已计入对局截至 MM/DD HH:MM
_ROI_RECENT_AVG = (1010, 940, 1300, 1055)  # 近期对局均分（如 2117）

_TAG_RE = re.compile(r"^(.*?)\s*[#＃]\s*(\d{3,6})\s*$")
_TAG5_FALLBACK_RE = re.compile(r"^(.+?)\s*(\d{5})\s*$")
_SCORE_RE = re.compile(r"(?<!\d)(\d{3,4})(?!\d)")
_CUTOFF_RE = re.compile(r"(\d{1,2}/\d{1,2})\s*(\d{1,2}:\d{2})")

# PP-OCRv5 偶发繁简形近字纠偏表（用于 LCU 精确按名查 PUUID 兜底重试）
_TRAD_TO_SIMP = str.maketrans({
    "貓": "猫", "腳": "脚", "間": "间", "龍": "龙", "風": "风", "雲": "云", "飛": "飞",
    "無": "无", "愛": "爱", "夢": "梦", "與": "与", "為": "为", "來": "来", "時": "时",
    "這": "这", "個": "个", "們": "们", "說": "说", "點": "点", "頭": "头", "發": "发",
    "開": "开", "關": "关", "見": "见", "聽": "听", "書": "书", "畫": "画", "魚": "鱼",
    "鳥": "鸟", "馬": "马", "車": "车", "門": "门", "長": "长", "東": "东", "國": "国",
    "學": "学", "電": "电", "話": "话", "買": "买", "賣": "卖", "紅": "红", "藍": "蓝",
    "綠": "绿", "黃": "黄", "黑": "黑", "劍": "剑", "戰": "战", "神": "神", "殺": "杀",
    "義": "义", "氣": "气", "體": "体", "實": "实", "樂": "乐", "聲": "声", "動": "动",
    "機": "机", "會": "会", "對": "对", "錯": "错", "強": "强", "弱": "弱", "遠": "远",
    "近": "近", "邊": "边", "過": "过", "進": "进", "還": "还", "從": "从", "後": "后",
    "裏": "里", "麵": "面", "隻": "只", "雙": "双", "條": "条", "張": "张", "樣": "样",
    "種": "种", "號": "号", "萬": "万", "億": "亿", "歲": "岁", "華": "华", "慶": "庆",
    "陽": "阳", "陰": "阴", "靈": "灵", "魂": "魂", "寶": "宝", "貝": "贝", "財": "财",
    "溫": "温", "薑": "姜", "縱": "纵", "麗": "丽", "叄": "叁",
})

_SEGMENTS = [
    ("<1500", 0, 1500),
    ("1500~1799", 1500, 1800),
    ("1800~2099", 1800, 2100),
    ("2100~2499", 2100, 2500),
    ("2500~2999", 2500, 3000),
    (">=3000", 3000, 99999),
]


def _is_hexdata_card(img_path: Path) -> Optional[Image.Image]:
    """极速筛选 Hexdata 1440px 宣纸底色 (#FAF9F5) 标准查分卡片图"""
    try:
        im = Image.open(img_path)
        w, h = im.size
        if w != 1440 or h < 1600:
            im.close()
            return None
        rgb = im.convert("RGB")
        r, g, b = rgb.getpixel((20, 20))
        if abs(r - 250) + abs(g - 249) + abs(b - 245) > 28:
            im.close()
            return None
        r2, g2, b2 = rgb.getpixel((20, min(630, h - 10)))
        if abs(r2 - 250) + abs(g2 - 249) + abs(b2 - 245) > 35:
            im.close()
            return None
        return rgb
    except Exception:
        return None


def _tight_crop_dark_text(rgb_crop: Image.Image, dark_thr: int = 185, pad: int = 8) -> np.ndarray:
    """对浅底深字区域做紧密外接框裁切（顺手清除极浅灰水印，大幅提升大号黑字 OCR 准确率）"""
    arr = np.asarray(rgb_crop, dtype=np.uint8)
    gray = (0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).astype(np.uint8)
    mask = gray < dark_thr
    if int(mask.sum()) < 20:
        return arr[:, :, ::-1].copy()
    ys, xs = np.where(mask)
    y0 = max(0, int(ys.min()) - pad)
    y1 = min(arr.shape[0], int(ys.max()) + pad + 1)
    x0 = max(0, int(xs.min()) - pad)
    x1 = min(arr.shape[1], int(xs.max()) + pad + 1)
    sub = arr[y0:y1, x0:x1].copy()
    if dark_thr <= 125:
        sub_g = gray[y0:y1, x0:x1]
        sub[sub_g > 155] = 250
    return sub[:, :, ::-1].copy()


def _ocr_lines(ocr: LocalAugmentOcr, bgr_crops: List[np.ndarray]) -> List[Tuple[str, float]]:
    if not bgr_crops:
        return []
    batch = ocr._preprocess_batch(bgr_crops)
    probs = ocr.session.run(None, {ocr.input_name: batch})[0]
    return ocr._ctc_decode(probs)


def parse_hexdata_image(ocr: LocalAugmentOcr, rgb_img: Image.Image) -> Dict[str, Any]:
    """从单张 1440px Hexdata 查分图提取全部结构化字段"""
    c_name = _tight_crop_dark_text(rgb_img.crop(_ROI_NAME), dark_thr=205, pad=8)
    c_srv = _tight_crop_dark_text(rgb_img.crop(_ROI_SERVER), dark_thr=205, pad=6)
    c_score = _tight_crop_dark_text(rgb_img.crop(_ROI_SCORE), dark_thr=110, pad=14)
    c_meta = _tight_crop_dark_text(rgb_img.crop(_ROI_META), dark_thr=220, pad=6)
    c_ravg = _tight_crop_dark_text(rgb_img.crop(_ROI_RECENT_AVG), dark_thr=150, pad=10)

    (t_name, cf_n), (t_srv, _), (t_score, cf_s), (t_meta, _), (t_ravg, _) = _ocr_lines(
        ocr, [c_name, c_srv, c_score, c_meta, c_ravg]
    )

    raw_name = t_name.strip()
    m_tag = _TAG_RE.match(raw_name)
    if m_tag:
        clean_name = f"{m_tag.group(1).strip()}#{m_tag.group(2).strip()}"
    else:
        m5 = _TAG5_FALLBACK_RE.match(raw_name)
        if m5:
            clean_name = f"{m5.group(1).strip()}#{m5.group(2).strip()}"
        else:
            clean_name = raw_name.replace(" #", "#").replace("# ", "#").replace("＃", "#")

    server = t_srv.split("·")[0].split("•")[0].split(" ")[0].strip() if t_srv else ""
    is_hn1 = ("艾欧尼亚" in t_srv) or ("艾欧" in server)

    score_val: Optional[int] = None
    digits_s = re.sub(r"[^\d]", "", t_score)
    if digits_s.isdigit():
        v = int(digits_s)
        if 300 <= v <= 5500:
            score_val = v
    if score_val is None:
        m_sc = _SCORE_RE.search(t_score)
        if m_sc:
            v = int(m_sc.group(1))
            if 300 <= v <= 5500:
                score_val = v

    # 区分个人查分卡与单场战报海报（战报海报无海斗分且 server 行无“大乱斗/Lv.”）
    is_profile_card = bool(score_val is not None and ("大乱斗" in t_srv or "Lv" in t_srv or "近" in t_srv))

    stability = ""
    meta_ns = t_meta.replace(" ", "")
    if "较高" in meta_ns:
        stability = "较高"
    elif "较低" in meta_ns:
        stability = "较低"
    elif "稳定性高" in meta_ns or "稳定性已" in meta_ns:
        stability = "高"
    elif "稳定性中" in meta_ns:
        stability = "中"
    elif "稳定性低" in meta_ns:
        stability = "低"
    m_cut = _CUTOFF_RE.search(t_meta)
    cutoff_str = f"{m_cut.group(1)} {m_cut.group(2)}" if m_cut else ""

    recent_avg: Optional[int] = None
    m_ra = _SCORE_RE.search(t_ravg)
    if m_ra:
        rv = int(m_ra.group(1))
        if 300 <= rv <= 5000:
            recent_avg = rv

    return {
        "name": clean_name,
        "raw_name": raw_name,
        "name_conf": round(cf_n, 3),
        "server": server,
        "is_hn1": bool(is_hn1 and is_profile_card),
        "is_profile_card": is_profile_card,
        "official_mmr": score_val,
        "score_conf": round(cf_s, 3),
        "stability": stability or "未知",
        "cutoff": cutoff_str,
        "recent_avg": recent_avg,
        "raw_server": t_srv,
        "raw_meta": t_meta,
    }


def _load_cache() -> dict:
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("images", {})
                d.setdefault("puuids", {})
                return d
        except Exception:
            pass
    return {"images": {}, "puuids": {}}


def _save_cache(cache: dict) -> None:
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def _pearson_r(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return (num / (dx * dy)) if (dx > 1e-9 and dy > 1e-9) else 0.0


def calc_metrics(rows: List[dict], val_key: str = "local_mmr") -> Dict[str, Any]:
    valid = [r for r in rows if r.get(val_key) is not None and r.get("official_mmr") is not None]
    n = len(valid)
    if n == 0:
        return {"n": 0, "mae": 0.0, "med": 0.0, "rmse": 0.0, "bias": 0.0, "r": 0.0, "le100": 0.0, "le200": 0.0, "gt300": 0.0}
    diffs = [int(r[val_key]) - int(r["official_mmr"]) for r in valid]
    abs_d = [abs(d) for d in diffs]
    mae = sum(abs_d) / n
    rmse = math.sqrt(sum(d * d for d in diffs) / n)
    bias = sum(diffs) / n
    abs_sorted = sorted(abs_d)
    med = abs_sorted[n // 2] if n % 2 == 1 else 0.5 * (abs_sorted[n // 2 - 1] + abs_sorted[n // 2])
    return {
        "n": n,
        "mae": round(mae, 1),
        "med": round(med, 1),
        "rmse": round(rmse, 1),
        "bias": round(bias, 1),
        "r": round(_pearson_r([float(r["official_mmr"]) for r in valid], [float(r[val_key]) for r in valid]), 4),
        "le100": sum(1 for x in abs_d if x <= 100) / n,
        "le200": sum(1 for x in abs_d if x <= 200) / n,
        "gt300": sum(1 for x in abs_d if x > 300) / n,
    }


def _fmt_metrics(m: Dict[str, Any], label: str) -> str:
    if not m or m.get("n", 0) == 0:
        return f"  {label:18s}: 0 人"
    return (
        f"  {label:18s}: n={m['n']:3d} | MAE={m['mae']:5.1f} | 中位={m['med']:5.1f} | RMSE={m['rmse']:5.1f} | "
        f"均值偏={m['bias']:+6.1f} | r={m['r']:.4f} | <=100:{m['le100']:4.0%} <=200:{m['le200']:4.0%} >300:{m['gt300']:4.0%}"
    )


def _is_record_profile_card(rec: dict) -> bool:
    if "is_profile_card" in rec:
        return bool(rec["is_profile_card"])
    return bool(rec.get("official_mmr") and ("大乱斗" in str(rec.get("raw_server") or "") or "Lv" in str(rec.get("raw_server") or "")))


def run_benchmark(
    scan_dir: str = DEFAULT_TIM_GROUP2_DIR,
    days: int = 0,
    live: bool = False,
    rescan: bool = False,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """
    核心只读扫描与对账入口，供 CLI 与 GUI 一键复用。
    绝不向 haidou_cache.db 写入超边或锁定分，100% 保护挂机采集与主算法。
    """
    def _emit(cur: int, tot: int, msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(cur, tot, msg)
            except Exception:
                pass

    if not str(scan_dir or "").strip():
        return {"ok": False, "error": "未自动检测到 TIM 群图目录，请点击「选择目录」指定截图文件夹（或设置环境变量 HEXBOX_BENCHMARK_DIR）。"}
    scan_root = Path(scan_dir)
    if not scan_root.exists():
        return {"ok": False, "error": f"目录不存在: {scan_root}"}

    _emit(0, 100, "正在扫描目录图片...")
    cache = _load_cache()
    img_cache: Dict[str, dict] = cache["images"]
    pu_cache: Dict[str, str] = cache["puuids"]

    cut_ts = (time.time() - days * 86400) if days > 0 else 0.0
    cand_files: List[Tuple[Path, float]] = []
    for p in scan_root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            continue
        st = p.stat()
        if st.st_mtime < cut_ts:
            continue
        cand_files.append((p, st.st_mtime))
    cand_files.sort(key=lambda x: x[1], reverse=True)

    ocr: Optional[LocalAugmentOcr] = None
    parsed_cards: List[dict] = []
    new_ocr_cnt = 0
    total_files = max(1, len(cand_files))
    for idx_f, (p, mtime) in enumerate(cand_files, 1):
        ckey = f"{p.name}|{int(mtime)}"
        if (not rescan) and ckey in img_cache:
            rec = img_cache[ckey]
            if rec.get("is_hexdata") and _is_record_profile_card(rec):
                parsed_cards.append(rec)
            continue
        rgb = _is_hexdata_card(p)
        if rgb is None:
            img_cache[ckey] = {"is_hexdata": False}
            continue
        if ocr is None:
            _emit(5, 100, "正在加载本地 OCR 模型识别新截图...")
            store_ocr = HexDataStore()
            ocr = LocalAugmentOcr(store_ocr)
        info = parse_hexdata_image(ocr, rgb)
        rgb.close()
        info["is_hexdata"] = True
        info["file"] = p.name
        info["date"] = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        info["mtime"] = int(mtime)
        img_cache[ckey] = info
        if info.get("is_profile_card"):
            parsed_cards.append(info)
        new_ocr_cnt += 1
        if new_ocr_cnt % 3 == 1:
            _emit(10 + int(30 * idx_f / total_files), 100, f"识别新查分图 ({new_ocr_cnt} 张)...")

    _save_cache(cache)

    srv_cnt = Counter((c.get("server") or "未知") for c in parsed_cards)
    hn1_raw = [c for c in parsed_cards if c.get("is_hn1") and c.get("official_mmr") and "#" in str(c.get("name") or "")]
    dedup_map: Dict[Tuple[str, str], dict] = {}
    for c in hn1_raw:
        k = (str(c["name"]).lower(), str(c["date"]))
        if k not in dedup_map or int(c.get("mtime", 0)) > int(dedup_map[k].get("mtime", 0)):
            dedup_map[k] = c
    hn1_cards = sorted(dedup_map.values(), key=lambda x: (x["date"], x["mtime"]), reverse=True)

    # 只读通过在线 LCU 解析缺失 PUUID
    need_names = [c["name"] for c in hn1_cards if c["name"].lower() not in pu_cache]
    lcu = None
    lcu_resolved = 0
    lcu_connected = False
    if need_names or live:
        from lcu_client import LcuConnector
        lcu = LcuConnector()
        lcu_connected = bool(lcu.discover())
        if need_names and lcu_connected:
            _emit(42, 100, f"正在通过客户端查询 {len(need_names)} 位新玩家 PUUID...")
            for nm in need_names:
                try:
                    info_p = lcu.lookup_player_by_name(nm)
                    if not (info_p and info_p.get("puuid")):
                        nm_simp = nm.translate(_TRAD_TO_SIMP)
                        if nm_simp != nm:
                            info_p = lcu.lookup_player_by_name(nm_simp)
                    if info_p and info_p.get("puuid"):
                        pu_cache[nm.lower()] = str(info_p["puuid"])
                        lcu_resolved += 1
                except Exception:
                    continue
            _save_cache(cache)

    # 只读连接主数据库提取本地快照分（绝不写库）
    _emit(48, 100, "正在只读查询本地最新全服快照...")
    db_path = os.path.join(_APP_DIR, "haidou_cache.db")
    conn_ro = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    conn_ro.execute("PRAGMA busy_timeout=10000;")
    snap_meta_row = conn_ro.execute(
        "SELECT built_at, total_edges, scored_players FROM spectral_snapshot_meta WHERE region='HN1'"
    ).fetchone()
    snap_info = {
        "built_at": int(snap_meta_row[0]) if snap_meta_row else 0,
        "built_str": datetime.fromtimestamp(snap_meta_row[0]).strftime("%Y-%m-%d %H:%M") if snap_meta_row else "未知",
        "total_edges": int(snap_meta_row[1]) if snap_meta_row else 0,
        "scored_players": int(snap_meta_row[2]) if snap_meta_row else 0,
    }

    pu_list = sorted({pu_cache[c["name"].lower()] for c in hn1_cards if c["name"].lower() in pu_cache})
    snap_scores: Dict[str, Tuple[Optional[int], int, str]] = {}
    for i in range(0, len(pu_list), 800):
        ch = pu_list[i : i + 800]
        ph = ",".join(["?"] * len(ch))
        for pu, m, g, cl in conn_ro.execute(
            f"SELECT puuid, mmr, games_count, confidence_label FROM spectral_snapshot_v1 WHERE region='HN1' AND puuid IN ({ph})",
            ch,
        ).fetchall():
            snap_scores[str(pu)] = (int(m) if m is not None else None, int(g or 0), str(cl or ""))
    conn_ro.close()

    # 可选 --live 纯只读实时投影模式（绝不入库超边、绝不改锁定分表）
    est = None
    est_meta = None
    est_axes: Dict[str, float] = {}
    est_sorted = np.array([], dtype=np.float64)
    if live and lcu is not None and lcu_connected:
        _emit(52, 100, "正在加载只读谱快照基准用于实时刷新对比...")
        from mmr_estimator import MmrEstimator, _LIVE_UPGRADE_MAX_SNAP_GAMES, _SNAP_STALE_REFRESH_MS, _STALE_REFRESH_MAX_PREMADE_RATIO
        store_live = HexDataStore()
        est = MmrEstimator(store_live, lcu, enable_scale_calibration=False)
        est_meta, est_axes, est_sorted = est._ensure_region_snapshot_ready("HN1")
    else:
        _LIVE_UPGRADE_MAX_SNAP_GAMES = 8
        _SNAP_STALE_REFRESH_MS = 86400 * 1000
        _STALE_REFRESH_MAX_PREMADE_RATIO = 0.35

    matched_rows: List[dict] = []
    unmatched_names: List[str] = []
    total_hn1 = max(1, len(hn1_cards))
    built_at_ms = int((est_meta or {}).get("built_at") or snap_info["built_at"]) * 1000
    snap_stale = bool(built_at_ms > 0 and (int(time.time() * 1000) - built_at_ms) >= _SNAP_STALE_REFRESH_MS)

    for idx_c, c in enumerate(hn1_cards, 1):
        pu = pu_cache.get(c["name"].lower())
        if not pu:
            unmatched_names.append(f"{c['name']}(未找到PUUID)")
            continue
        sc = snap_scores.get(pu)
        snap_m = sc[0] if sc else None
        loc_g = sc[1] if sc else 0
        loc_cl = sc[2] if sc else "未入快照"

        live_ui_m: Optional[int] = snap_m
        nystrom_m: Optional[int] = None
        live_games: int = 0
        live_mode_note: str = "快照"

        if live and est is not None and est_sorted.size > 0:
            _emit(54 + int(42 * idx_c / total_hn1), 100, f"实时查询 ({idx_c}/{len(hn1_cards)}): {c['name']}")
            try:
                all_games = lcu.get_match_history(pu, count=60, enrich_details=24)
                active_hex = est._filter_recent_30d_hex_aram(all_games)
                live_games = len(active_hex)
                if live_games >= 3:
                    proj = est._nystrom_project_player("HN1", pu, active_hex, est_axes, est_sorted, est_meta)
                    if proj.mmr is not None:
                        nystrom_m = int(proj.mmr)
                # 严格复刻当前客户端主页判定规则（纯只读不写库）
                new_since_snap = sum(1 for g in active_hex if int(g.get("gameCreation") or 0) > built_at_ms) if built_at_ms > 0 else 0
                low_sample_up = bool(snap_m is None or (loc_g < _LIVE_UPGRADE_MAX_SNAP_GAMES and live_games >= 5 and live_games > loc_g))
                stale_up = False
                if snap_m is not None and snap_stale and live_games >= 5 and new_since_snap >= 1:
                    if est._calc_premade_game_ratio(pu, active_hex) < _STALE_REFRESH_MAX_PREMADE_RATIO:
                        stale_up = True
                if (low_sample_up or stale_up) and nystrom_m is not None:
                    live_ui_m = nystrom_m
                    live_mode_note = "低样本实时纠偏" if low_sample_up else "满1天单排刷新"
                elif snap_m is not None:
                    live_ui_m = snap_m
                    live_mode_note = "冻结全局快照"
                elif nystrom_m is not None:
                    live_ui_m = nystrom_m
                    live_mode_note = "新面孔实时投影"
            except Exception:
                live_mode_note = "查询异常回退快照"

        use_m = live_ui_m if live else snap_m
        if use_m is None:
            unmatched_names.append(f"{c['name']}(官网{c['official_mmr']},本地{loc_cl}/g={loc_g})")
            continue

        matched_rows.append({
            "date": c["date"],
            "name": c["name"],
            "official_mmr": int(c["official_mmr"]),
            "local_mmr": int(use_m),
            "snap_mmr": snap_m,
            "live_ui_mmr": live_ui_m if live else None,
            "nystrom_mmr": nystrom_m if live else None,
            "diff": int(use_m) - int(c["official_mmr"]),
            "abs_diff": abs(int(use_m) - int(c["official_mmr"])),
            "snap_diff": (int(snap_m) - int(c["official_mmr"])) if snap_m is not None else None,
            "nystrom_diff": (int(nystrom_m) - int(c["official_mmr"])) if nystrom_m is not None else None,
            "games": loc_g,
            "live_games": live_games,
            "conf": loc_cl,
            "live_note": live_mode_note,
            "stability": c["stability"],
            "cutoff": c["cutoff"],
            "recent_avg": c["recent_avg"],
        })

    matched_rows.sort(key=lambda r: r["abs_diff"], reverse=True)

    # 汇总指标
    m_all = calc_metrics(matched_rows, "local_mmr")
    hi_rows = [r for r in matched_rows if r["stability"] in ("高", "较高")]
    lo_rows = [r for r in matched_rows if r["stability"] not in ("高", "较高")]
    m_hi = calc_metrics(hi_rows, "local_mmr")
    m_lo = calc_metrics(lo_rows, "local_mmr")
    m_snap = calc_metrics(matched_rows, "snap_mmr")
    m_nys = calc_metrics(matched_rows, "nystrom_mmr") if live else None

    seg_stats = []
    for slbl, lo, hi in _SEGMENTS:
        sub = [r for r in matched_rows if lo <= r["official_mmr"] < hi]
        if sub:
            seg_stats.append((slbl, calc_metrics(sub, "local_mmr")))

    by_date = defaultdict(list)
    for r in matched_rows:
        by_date[r["date"]].append(r)
    date_stats = [(d, calc_metrics(by_date[d], "local_mmr")) for d in sorted(by_date.keys())]

    # 写出最新 CSV
    os.makedirs(os.path.dirname(CSV_OUT_PATH), exist_ok=True)
    fieldnames = [
        "date", "name", "official_mmr", "snap_mmr", "local_mmr", "nystrom_mmr",
        "diff", "abs_diff", "games", "live_games", "live_note", "conf", "stability", "recent_avg", "cutoff",
    ]
    with open(CSV_OUT_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in matched_rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fieldnames})

    _emit(100, 100, "对账完成")
    return {
        "ok": True,
        "scan_dir": str(scan_root),
        "days": days,
        "live": live,
        "lcu_connected": lcu_connected,
        "total_files": len(cand_files),
        "profile_cards": len(parsed_cards),
        "new_ocr": new_ocr_cnt,
        "server_dist": dict(srv_cnt.most_common(10)),
        "hn1_raw": len(hn1_raw),
        "hn1_dedup": len(hn1_cards),
        "lcu_resolved": lcu_resolved,
        "snap_info": snap_info,
        "rows": matched_rows,
        "unmatched": unmatched_names,
        "metrics_all": m_all,
        "metrics_hi": m_hi,
        "metrics_lo": m_lo,
        "metrics_snap": m_snap,
        "metrics_nystrom": m_nys,
        "seg_stats": seg_stats,
        "date_stats": date_stats,
        "csv_path": CSV_OUT_PATH,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="TIM 群聊 Hexdata 官网截图 · 独立只读隐藏分对账工具")
    ap.add_argument("--dir", default=DEFAULT_TIM_GROUP2_DIR, help="图片目录（默认 TIM Group2 缓存目录）")
    ap.add_argument("--days", type=int, default=0, help="仅扫描最近 N 天内图片（0 表示全部）")
    ap.add_argument("--live", action="store_true", help="纯只读走 LCU 实时 1 天单排刷新 + 全员 Nyström 投影对照")
    ap.add_argument("--rescan", action="store_true", help="忽略 OCR 缓存重新识别所有图片")
    ap.add_argument("--show-all", action="store_true", help="打印全部艾欧尼亚对账明细")
    args = ap.parse_args()

    res = run_benchmark(scan_dir=args.dir, days=args.days, live=args.live, rescan=args.rescan)
    if not res.get("ok"):
        print(f"[ERR] {res.get('error')}")
        return 1

    print(f"=== TIM/素材库 Hexdata 查分图扫描结果 (目录: {res['scan_dir']}) ===")
    print(f"扫描图片文件: {res['total_files']:,} 张 | 有效个人查分卡: {res['profile_cards']} 张 (本次新 OCR: {res['new_ocr']} 张)")
    print("区服分布:", res["server_dist"])
    print(f"有效艾欧尼亚 (HN1) 样本: {res['hn1_dedup']} 条 (原始 {res['hn1_raw']} 张，按玩家×日期去重)")
    si = res["snap_info"]
    print(f"本地对照快照: 建成于 {si['built_str']} | 超边 {si['total_edges']:,} 场 | 有分 {si['scored_players']:,} 人")

    rows = res["rows"]
    mode_lbl = "纯只读实时刷新 Live" if args.live else "纯离线快照"
    print(f"\n=== 对账总览 ({mode_lbl} | 命中 {len(rows)}/{res['hn1_dedup']} 人) ===")
    if res["unmatched"]:
        print(f"未命中/无分 ({len(res['unmatched'])}): {', '.join(res['unmatched'][:12])}")
    if not rows:
        return 0

    print(_fmt_metrics(res["metrics_all"], "全部命中(主对比)"))
    if args.live:
        print(_fmt_metrics(res["metrics_snap"], "  ├─ 仅离线快照"))
        if res["metrics_nystrom"] and res["metrics_nystrom"]["n"] > 0:
            print(_fmt_metrics(res["metrics_nystrom"], "  └─ 全员纯实时投影"))
    if res["metrics_hi"]["n"] > 0:
        print(_fmt_metrics(res["metrics_hi"], "官网稳定性高"))
    if res["metrics_lo"]["n"] > 0:
        print(_fmt_metrics(res["metrics_lo"], "官网稳定性中/低"))

    print("\n=== 按官网分段偏移拆解 ===")
    for slbl, sm in res["seg_stats"]:
        print(_fmt_metrics(sm, f"分段 {slbl}"))

    print("\n=== 按日期趋势 ===")
    for d, dm in res["date_stats"]:
        print(_fmt_metrics(dm, d))

    show_list = rows if args.show_all else rows[:18]
    print(f"\n=== {'全部对账明细' if args.show_all else 'Top 18 误差明细'} (按 |差值| 降序) ===")
    if args.live:
        print(f"  {'日期':10s} {'玩家':20s} {'官网分':>6s} {'快照分':>6s} {'客户端Live':>8s} {'纯实时投':>6s} {'差值':>6s} {'快照场':>4s} {'近30场':>4s} {'稳':>3s} {'近局均':>6s} {'模式'}")
        for r in show_list:
            sm_s = str(r["snap_mmr"]) if r["snap_mmr"] is not None else "-"
            ny_s = str(r["nystrom_mmr"]) if r["nystrom_mmr"] is not None else "-"
            ra_s = str(r["recent_avg"]) if r["recent_avg"] else "-"
            print(
                f"  {r['date']:10s} {r['name'][:20]:20s} {r['official_mmr']:6d} {sm_s:>6s} {r['local_mmr']:8d} {ny_s:>6s} "
                f"{r['diff']:+6d} {r['games']:4d} {r['live_games']:4d} {r['stability']:>3s} {ra_s:>6s} {r['live_note']}"
            )
    else:
        print(f"  {'日期':10s} {'玩家':22s} {'官网分':>6s} {'本地分':>6s} {'差值':>6s} {'本地场':>5s} {'官网稳':>4s} {'近局均分':>6s} {'官网截至':11s}")
        for r in show_list:
            ra_s = str(r["recent_avg"]) if r["recent_avg"] else "-"
            print(
                f"  {r['date']:10s} {r['name'][:22]:22s} {r['official_mmr']:6d} {r['local_mmr']:6d} "
                f"{r['diff']:+6d} {r['games']:5d} {r['stability']:>4s} {ra_s:>6s} {r['cutoff']:11s}"
            )
    print(f"\n[已保存完整对账明细 CSV]: {res['csv_path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
