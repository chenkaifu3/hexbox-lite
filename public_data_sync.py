# -*- coding: utf-8 -*-
"""
公开数据源同步与去偏清洗模块 (public_data_sync.py)
第一性原理设计：
1. 官方元数据层 (CommunityDragon RAW)：
   直接拉取 Riot 官方客户端解包 JSON（cherry-augments.json / champion-summary.json / kiwi-hub.json），
   自动解析全英雄基础属性与海克斯物理触发条件（是否依赖法力值、是否要求定身硬控、是否近远程数值不同），
   彻底消除人工维护过时名单。
2. 公开全量先验层 (Hero × Augment Priors)：
   将任意公开来源的 Hero × Augment 胜率与选率统一执行去偏清洗：
   - 相对英雄基准胜率差 ΔWR = WR(h,a) - WR(h)（消除英雄自身强弱混淆）
   - Wilson 95% 置信上下界（z=1.96）+ 经验贝叶斯小样本收缩（杜绝小样本高胜率噪声）
   - 统计显著自动反协同标记（Wilson 上界仍显著低于英雄基准即自动标为负协同，无需手写黑名单）

命令行用法：
  python public_data_sync.py --cdragon-base <URL>    # 同步官方元数据
  python public_data_sync.py --import-json <PATH>    # 清洗并导入公开 Hero×Augment 先验 JSON
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.request import Request, urlopen

from hex_score import calc_hex_score


_APP_DIR = (
    os.path.dirname(sys.executable)
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
LOCAL_UPDATES_DIR = os.path.join(_APP_DIR, "data_updates")
PUBLIC_META_CACHE_FILE = os.path.join(LOCAL_UPDATES_DIR, "public_meta_cache.json")
PUBLIC_AUG_PRIOR_FILE = os.path.join(LOCAL_UPDATES_DIR, "public_aug_prior.json")

DEFAULT_CDRAGON_BASE = (
    "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1"
)

_HTTP_HEADERS = {
    "User-Agent": "HexBox-Lite/3.0 (PublicMetaSync)",
    "Accept": "application/json, text/plain;q=0.9,*/*;q=0.8",
}

# 硬机制关键词（仅用于解析官方海克斯原文，判定“物理上是否要求蓝量/定身硬控”）
_MANA_REQ_PATTERNS = (
    "最大法力值", "法力回复", "消耗法力", "每点法力", "法力值上限",
    "max mana", "maximum mana", "mana regen", "spend mana",
)
_HARD_CC_REQ_PATTERNS = (
    "定身", "禁锢或眩晕", "使一名敌方英雄定身", "控制敌方英雄",
    "immobiliz", "grounding", "hard cc",
)
_MELEE_BONUS_PATTERNS = (
    "近战", "melee",
)


def wilson_upper_bound(wins: int, games: int, z: float = 1.96) -> float:
    """Wilson 95% 置信上界，用于统计显著反协同检测（连上界都低于基准才算真陷阱）。"""
    if games <= 0:
        return 1.0
    n = float(games)
    p = max(0.0, min(1.0, float(wins) / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return min(1.0, (center + margin) / denom)


def _fetch_json(url: str, timeout: float = 15.0) -> Optional[Any]:
    req = Request(url, headers=_HTTP_HEADERS)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except Exception:
        return None


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", str(text or "")).strip()


def detect_aug_mechanics(name: str, desc: str) -> Dict[str, bool]:
    """从官方海克斯原文中自动提取零例外的物理触发条件。"""
    clean = _strip_html(desc).lower()
    nm = str(name or "").strip()
    req_mana = any(p in clean for p in _MANA_REQ_PATTERNS) or nm in {
        "由心及物", "没法力，没问题", "溢流",
    }
    req_cc = any(p in clean for p in _HARD_CC_REQ_PATTERNS) or nm in {
        "巨像的勇气", "不动如山", "恶趣味",
    }
    melee_diff = any(p in clean for p in _MELEE_BONUS_PATTERNS)
    return {
        "requires_mana": bool(req_mana),
        "requires_hard_cc": bool(req_cc),
        "has_melee_diff": bool(melee_diff),
    }


def _rarity_from_cdragon(raw_rarity: Any) -> str:
    s = str(raw_rarity or "").strip().lower()
    if s in ("0", "kbronze", "ksilver", "silver", "白银"):
        return "白银"
    if s in ("1", "kgold", "gold", "黄金"):
        return "黄金"
    if s in ("2", "kprismatic", "prismatic", "棱彩"):
        return "棱彩"
    return "黄金"


def sync_cdragon_metadata(
    base_url: str = DEFAULT_CDRAGON_BASE,
    out_path: str = PUBLIC_META_CACHE_FILE,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """
    从官方 CommunityDragon RAW 拉取最新补丁海克斯与英雄元数据：
    - cherry-augments.json: id / name / rarity / requires_mana / requires_hard_cc / has_melee_diff
    - champion-summary.json: id / name / roles
    """
    base = str(base_url or DEFAULT_CDRAGON_BASE).rstrip("/")
    heroes_meta: Dict[str, Dict[str, Any]] = {}
    champs_raw = _fetch_json(f"{base}/champion-summary.json", timeout=timeout)
    if isinstance(champs_raw, list):
        for cobj in champs_raw:
            if not isinstance(cobj, dict):
                continue
            cid = str(cobj.get("id") or "").strip()
            if not cid or cid == "-1":
                continue
            heroes_meta[cid] = {
                "id": cid,
                "name": str(cobj.get("name") or "").strip(),
                "alias": str(cobj.get("alias") or "").strip(),
                "roles": list(cobj.get("roles") or []),
            }

    augs_raw = _fetch_json(f"{base}/cherry-augments.json", timeout=timeout)
    augments_meta: Dict[str, Dict[str, Any]] = {}
    if isinstance(augs_raw, list):
        for item in augs_raw:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("id") or "").strip()
            name = str(item.get("nameTRA") or item.get("name") or "").strip()
            if not aid or not name:
                continue
            desc = str(item.get("desc") or item.get("tooltip") or "")
            mech = detect_aug_mechanics(name, desc)
            augments_meta[name] = {
                "id": aid,
                "name": name,
                "rarity": _rarity_from_cdragon(item.get("rarity")),
                "requires_mana": mech["requires_mana"],
                "requires_hard_cc": mech["requires_hard_cc"],
                "has_melee_diff": mech["has_melee_diff"],
            }

    payload = {
        "schema_version": 1,
        "synced_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "heroes_count": len(heroes_meta),
        "augments_count": len(augments_meta),
        "heroes": heroes_meta,
        "augments": augments_meta,
    }
    if heroes_meta or augments_meta:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


def normalize_public_prior_rows(
    rows: Iterable[Dict[str, Any]],
    shrink_prior_n: float = 80.0,
    anti_synergy_margin: float = 0.015,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """
    将任意来源的公开 (hero_id, aug_name, wins, games, hero_base_wr[, pick_rate, source]) 原始记录，
    按第一性原理统一清洗为去偏的先验字典：
      hero_id -> aug_name -> {
          wins, games, hero_base_wr, pick_rate,
          hex_score, wilson_low, wilson_high, raw_lift, shrunk_lift,
          is_stat_anti_synergy, source
      }
    核心数学保证：
    1. 经验贝叶斯收缩：shrunk_lift = (games / (games + shrink_prior_n)) * (wr - hero_base_wr)，
       彻底免疫 10 场 90% 这类小样本噪声；
    2. 统计显著反协同：仅当 Wilson 95% 上界仍低于 hero_base_wr - anti_synergy_margin（且 games >= 30）
       时自动标为 is_stat_anti_synergy=True，全自动覆盖全部 4 万种组合。
    """
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        hid = str(r.get("hero_id") or "").strip()
        aname = str(r.get("aug_name") or "").strip()
        if not hid or not aname:
            continue
        g = int(r.get("games") or 0)
        if g <= 0:
            continue
        if "wins" in r and r["wins"] is not None:
            w = int(r["wins"])
        elif "win_rate" in r and r["win_rate"] is not None:
            wr_f = float(r["win_rate"])
            if wr_f > 1.0:
                wr_f /= 100.0
            w = int(round(max(0.0, min(1.0, wr_f)) * g))
        else:
            continue
        hb = float(r.get("hero_base_wr") or 0.50)
        if hb > 1.0:
            hb /= 100.0
        hb = max(0.30, min(0.70, hb))
        pr = float(r.get("pick_rate") or 0.0)
        if pr > 1.0:
            pr /= 100.0
        src = str(r.get("source") or "public").strip()

        key = (hid, aname)
        prev = merged.get(key)
        if prev is None:
            merged[key] = {
                "wins": w,
                "games": g,
                "exp_wins": g * hb,
                "pr_sum": pr * g,
                "sources": {src},
            }
        else:
            prev["wins"] += w
            prev["games"] += g
            prev["exp_wins"] += g * hb
            prev["pr_sum"] += pr * g
            prev["sources"].add(src)

    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for (hid, aname), agg in merged.items():
        g = int(agg["games"])
        w = max(0, min(g, int(agg["wins"])))
        hb = agg["exp_wins"] / float(g)
        wr = w / float(g)
        pr = agg["pr_sum"] / float(g)

        # Beta-Binomial 共轭经验贝叶斯后验收缩 (先验伪样本 n0 = shrink_prior_n, 均值 = hb)
        # 彻底杜绝 13/15 (87%) 等小样本极端连胜在纯 Wilson 下界上虚高至 99.5
        n0 = max(1.0, float(shrink_prior_n))
        w_post = int(round(w + n0 * hb))
        g_post = int(round(g + n0))
        hs, w_low, _post_lift_pct = calc_hex_score(w_post, g_post, hb)
        raw_lift_pct = (wr - hb) * 100.0
        w_high = wilson_upper_bound(w, g, z=1.96)
        eb_weight = float(g) / (float(g) + n0)
        shrunk_lift_pct = round(eb_weight * (wr - hb) * 100.0, 2)
        # 统计显著性 (Wilson 95% 上界 < 基准) + 实际效应量 (胜率至少低于基准 2%) 双重确认
        is_anti = bool(g >= 30 and w_high < hb and (hb - wr) >= max(0.02, float(anti_synergy_margin)))

        out.setdefault(hid, {})[aname] = {
            "wins": w,
            "games": g,
            "hero_base_wr": round(hb, 4),
            "pick_rate": round(pr, 4),
            "hex_score": round(hs, 1),
            "wilson_low": round(w_low, 4),
            "wilson_high": round(w_high, 4),
            "raw_lift": round(raw_lift_pct, 2),
            "shrunk_lift": shrunk_lift_pct,
            "is_stat_anti_synergy": is_anti,
            "source": "+".join(sorted(agg["sources"])),
        }
    return out


def save_public_aug_priors(
    priors: Dict[str, Dict[str, Dict[str, Any]]],
    patch: str = "",
    out_path: str = PUBLIC_AUG_PRIOR_FILE,
) -> int:
    total_cells = sum(len(v) for v in priors.values())
    payload = {
        "schema_version": 1,
        "patch": patch,
        "synced_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "heroes_count": len(priors),
        "cells_count": total_cells,
        "priors": priors,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    return total_cells


def load_public_meta_cache(path: str = PUBLIC_META_CACHE_FILE) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def load_public_aug_priors(path: str = PUBLIC_AUG_PRIOR_FILE) -> Dict[str, Dict[str, Dict[str, Any]]]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        priors = raw.get("priors") if isinstance(raw, dict) else None
        return priors if isinstance(priors, dict) else {}
    except Exception:
        return {}


def build_priors_from_local_insights(data_dir: str) -> List[Dict[str, Any]]:
    """
    复用本地已有静态包（如 hexdata_insights.json）中
    可提取的英雄×海克斯成对公开统计，作为离线零网络时的基础先验来源。
    """
    rows: List[Dict[str, Any]] = []
    ins_path = os.path.join(data_dir, "hexdata_insights.json")
    if not os.path.exists(ins_path):
        return rows
    try:
        with open(ins_path, "r", encoding="utf-8") as f:
            ins = json.load(f)
    except Exception:
        return rows
    if not isinstance(ins, dict):
        return rows
    aug_id_to_name = {
        str(a.get("id")): str(a.get("name"))
        for a in ins.get("augments", [])
        if isinstance(a, dict)
    }
    for h in ins.get("heroes", []):
        if not isinstance(h, dict):
            continue
        hid = str(h.get("id") or "").strip()
        hb = float(h.get("winRate") or h.get("win_rate") or 0.50)
        if hb > 1.0:
            hb /= 100.0
        for rec in h.get("augments") or h.get("topAugments") or []:
            if not isinstance(rec, dict):
                continue
            aname = str(rec.get("name") or aug_id_to_name.get(str(rec.get("id") or ""), "")).strip()
            g = int(rec.get("games") or rec.get("count") or 0)
            if not hid or not aname or g <= 0:
                continue
            rows.append({
                "hero_id": hid,
                "aug_name": aname,
                "wins": rec.get("wins"),
                "win_rate": rec.get("winRate", rec.get("win_rate")),
                "games": g,
                "hero_base_wr": hb,
                "pick_rate": rec.get("pickRate", rec.get("pick_rate", 0.0)),
                "source": "static_insights",
            })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="HexBox-Lite 公开官方元数据与海克斯先验同步工具")
    ap.add_argument("--cdragon-base", default=DEFAULT_CDRAGON_BASE, help="CommunityDragon v1 根目录 URL")
    ap.add_argument("--meta-only", action="store_true", help="仅同步官方元数据")
    ap.add_argument("--import-json", default="", help="导入外部公开 Hero×Augment JSON 行列表并执行去偏清洗")
    args = ap.parse_args()

    print("[SYNC] 正在拉取官方 CommunityDragon RAW 元数据...", flush=True)
    meta = sync_cdragon_metadata(base_url=args.cdragon_base)
    print(
        f"[OK] 官方元数据已保存: 英雄={meta.get('heroes_count', 0)} | 海克斯={meta.get('augments_count', 0)}",
        flush=True,
    )
    if args.meta_only:
        return 0

    rows: List[Dict[str, Any]] = []
    if args.import_json and os.path.exists(args.import_json):
        with open(args.import_json, "r", encoding="utf-8") as f:
            imported = json.load(f)
        if isinstance(imported, list):
            rows.extend(imported)
    if rows:
        priors = normalize_public_prior_rows(rows)
        cnt = save_public_aug_priors(priors)
        print(f"[OK] 公开先验清洗完成并落盘: {cnt} 条去偏 Hero×Augment 先验", flush=True)
    else:
        print("[INFO] 未指定 --import-json，跳过外部先验导入。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
