# -*- coding: utf-8 -*-
"""
HexScore 统一评分与装备/符文统计口径模块 (hex_score.py)
严格遵循 01/来源、02/样本、03/排序 规则：
1. 样本门槛：不足 837 场为低样本（仅观察，不进推荐），837~3,346 为中样本，>=3,347 为高置信；
2. HexScore 采用 Wilson 95% 置信下界 (z=1.96) 衡量相对英雄/轮次基准胜率的保守超额表现，
   场次越少向下方收缩越明显（30场60%胜率绝不会排在20,000场55%前面）；
3. 全强化符文排行按实际搭配场次加权，绝不按各英雄等权平均；
4. 装备 HexScore = 65% 同英雄出装相对表现 + 35% 持有/未持有胜率差（小样本向 0 收缩，仅反映历史关联）；
5. 女神泪三系按同一合成路线合并统计：
   - 大天使之杖(3003) / 炽天使之拥(3040)
   - 魔宗(3004) / 魔切(3042)
   - 凛冬之临(3119) / 末日寒冬(3121)
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


WILSON_Z_95 = 1.96

# 女神泪三系同一合成路线合并映射（叠满形态归并至基础合成件 ID）
TEAR_ITEM_MERGE_MAP: Dict[str, str] = {
    "3040": "3003",  # 炽天使之拥 -> 大天使之杖
    "3042": "3004",  # 魔切 -> 魔宗
    "3121": "3119",  # 末日寒冬 -> 凛冬之临
}

TEAR_MERGED_DISPLAY_NAMES: Dict[str, str] = {
    "3003": "大天使/炽天使",
    "3004": "魔宗/魔切",
    "3119": "凛冬/末日寒冬",
}


def normalize_tear_item_id(item_id: str | int) -> str:
    """将女神泪叠满形态统一归一化到合成路线主 ID"""
    sid = str(item_id or "").strip()
    if not sid or sid == "0":
        return ""
    return TEAR_ITEM_MERGE_MAP.get(sid, sid)


def get_merged_item_display_name(item_id: str | int, fallback_name: str = "") -> str:
    nid = normalize_tear_item_id(item_id)
    if nid in TEAR_MERGED_DISPLAY_NAMES:
        return TEAR_MERGED_DISPLAY_NAMES[nid]
    return fallback_name or (f"装备#{nid}" if nid else "")


def dedup_game_items_with_tear_merge(item_ids: Iterable[str | int]) -> List[str]:
    """对单场单人的出装先执行女神泪三系合并再去重，防止叠满与未叠满重复计数"""
    seen = set()
    out: List[str] = []
    for raw in item_ids:
        nid = normalize_tear_item_id(raw)
        if nid and nid not in seen:
            seen.add(nid)
            out.append(nid)
    return out


def wilson_lower_bound(wins: float, games: float, z: float = WILSON_Z_95) -> float:
    """Wilson 95% 置信下界 (z=1.96)；games<=0 时返回 0.0"""
    n = float(games)
    if n <= 0.0:
        return 0.0
    p = max(0.0, min(1.0, float(wins) / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    rad = z * math.sqrt((p * (1.0 - p)) / n + z2 / (4.0 * n * n))
    return max(0.0, min(1.0, (center - rad) / denom))


def calc_hex_score(
    wins: float,
    games: float,
    base_win_rate: float = 0.50,
    z: float = WILSON_Z_95,
) -> Tuple[float, float, float]:
    """
    计算标准 HexScore：
    返回 (hex_score[5.0~99.5], wilson_low_wr[0~1], lift_pct_points)
    - lift_pct_points = (wilson_low_wr - base_win_rate) * 100
    - 严格单调保序：基准持平为 55.0，每高出基准 +1% 保守胜率约 +5.2 分
    """
    n = float(games)
    base = max(0.05, min(0.95, float(base_win_rate)))
    if n <= 0.0:
        return 55.0, base, 0.0
    w_low = wilson_lower_bound(wins, n, z=z)
    lift_pct = (w_low - base) * 100.0
    score = max(5.0, min(99.5, 55.0 + lift_pct * 5.2))
    return round(score, 1), round(w_low, 4), round(lift_pct, 2)


def calc_stage_hex_score(
    stage_wins: float,
    stage_games: float,
    stage_base_win_rate: float,
    z: float = WILSON_Z_95,
) -> Tuple[float, float, float]:
    """分轮次 HexScore：与全局采用完全相同公式，仅替换为对应轮次的胜场、场次与轮次基准胜率"""
    return calc_hex_score(stage_wins, stage_games, stage_base_win_rate, z=z)


def calc_stage_shift_conservative(
    shift: float,
    shift_var: float = 0.0,
    z: float = WILSON_Z_95,
) -> Tuple[float, int]:
    """
    针对仅给出 (shift, shiftVar) 的静态轮次数据，用保守下界收缩防小样本高估：
    - 由 shiftVar 估算有效场次 n_eff ≈ 0.25 / shiftVar；
    - 向 0 方向保守收缩（当 shift > 0 扣除部分标准误，避免小样本虚高）。
    返回 (保守收缩后 shift, 估算有效场次 n_eff)
    """
    s = float(shift or 0.0)
    v = float(shift_var or 0.0)
    if v <= 1e-9:
        return s, 0
    se = math.sqrt(v)
    n_eff = int(round(0.25 / v))
    # 经验贝叶斯向 0 收缩，同时惩罚高方差
    shrink = n_eff / (n_eff + 800.0)
    if s > 0.0:
        conservative = max(0.0, s - 0.5 * z * se) * shrink + (s * shrink) * 0.5
    else:
        conservative = s * shrink
    return conservative, n_eff


def calc_weighted_augment_hex_score(
    hero_aug_records: Sequence[Tuple[int, int, float]],
    z: float = WILSON_Z_95,
) -> Tuple[float, float, float, int]:
    """
    全强化符文排行（严格按实际搭配场次加权，绝不按各英雄等权平均）：
    hero_aug_records: [(wins_c, games_c, hero_base_wr_c), ...]
    返回 (hex_score, wilson_low_wr, lift_pct_points, total_games)
    """
    tot_w = 0.0
    tot_n = 0.0
    weighted_base_sum = 0.0
    for w_c, n_c, base_c in hero_aug_records:
        if n_c <= 0:
            continue
        tot_w += float(w_c)
        tot_n += float(n_c)
        weighted_base_sum += float(n_c) * max(0.05, min(0.95, float(base_c)))
    if tot_n <= 0.0:
        return 55.0, 0.50, 0.0, 0
    weighted_base = weighted_base_sum / tot_n
    sc, w_low, lift = calc_hex_score(tot_w, tot_n, weighted_base, z=z)
    return sc, w_low, lift, int(round(tot_n))


@dataclass
class ItemHexScoreResult:
    item_id: str
    display_name: str
    games: int
    wins: int
    raw_win_rate: float
    wilson_low_wr: float
    relative_score: float       # 65% 权重部分：同英雄出装内相对表现
    diff_score: float           # 35% 权重部分：持有 vs 未持有胜率差（向 0 收缩后）
    shrunk_win_diff: float      # 收缩后的持有/未持有胜率差（历史关联，非因果收益）
    hex_score: float            # 综合装备 HexScore = 0.65 * relative + 0.35 * diff
    is_tear_merged: bool = False
    sample_tier: str = "未标场次"
    can_recommend: bool = True
    is_high_conf: bool = False


def calc_item_hex_score(
    item_id: str,
    display_name: str,
    item_wins: int,
    item_games: int,
    hero_total_wins: int,
    hero_total_games: int,
    hero_all_item_wilson_lows: Sequence[float],
    shrink_k: float = 400.0,
    z: float = WILSON_Z_95,
) -> ItemHexScoreResult:
    """
    装备 HexScore 严格按 65% / 35% 双部分构成：
    - 65%：该装备在同一英雄所有出装中的相对表现（基于 Wilson 95% 下界对照该英雄出装池基准）；
    - 35%：持有与未持有该装备时的胜率差，对照样本偏少时向 0 收缩（仅反映历史关联，非因果收益）。
    """
    nid = normalize_tear_item_id(item_id)
    merged_name = get_merged_item_display_name(nid, display_name)
    is_tear = nid in TEAR_MERGED_DISPLAY_NAMES

    n1 = max(0, int(item_games))
    w1 = max(0, min(n1, int(item_wins)))
    raw_wr = (w1 / float(n1)) if n1 > 0 else 0.50
    w_low = wilson_lower_bound(w1, n1, z=z)

    # 1. 65% 部分：同英雄所有出装中的相对表现
    valid_peers = [float(x) for x in hero_all_item_wilson_lows if x > 0.0]
    if valid_peers:
        peer_sorted = sorted(valid_peers)
        mid = peer_sorted[len(peer_sorted) // 2]
        rel_lift_pct = (w_low - mid) * 100.0
    else:
        hero_base = (hero_total_wins / float(hero_total_games)) if hero_total_games > 0 else 0.50
        rel_lift_pct = (w_low - hero_base) * 100.0
    rel_score = max(5.0, min(99.5, 55.0 + rel_lift_pct * 5.2))

    # 2. 35% 部分：持有 vs 未持有胜率差（小样本向 0 收缩）
    n0 = max(0, int(hero_total_games) - n1)
    w0 = max(0, min(n0, int(hero_total_wins) - w1))
    if n1 > 0 and n0 > 0:
        p1 = w1 / float(n1)
        p0 = w0 / float(n0)
        raw_diff = p1 - p0
        n_eff = (n1 * n0) / float(n1 + n0)
        shrink = n_eff / (n_eff + float(shrink_k))
        shrunk_diff = raw_diff * shrink
    else:
        shrunk_diff = 0.0
    diff_score = max(5.0, min(99.5, 55.0 + shrunk_diff * 100.0 * 5.2))

    final_hs = round(max(5.0, min(99.5, 0.65 * rel_score + 0.35 * diff_score)), 1)

    if n1 <= 0:
        s_tier, can_rec, hi_conf = "未标场次", True, False
    elif n1 < 837:
        s_tier, can_rec, hi_conf = "低样本(仅观察)", False, False
    elif n1 < 3347:
        s_tier, can_rec, hi_conf = "中样本", True, False
    else:
        s_tier, can_rec, hi_conf = "高置信", True, True

    return ItemHexScoreResult(
        item_id=nid,
        display_name=merged_name,
        games=n1,
        wins=w1,
        raw_win_rate=round(raw_wr, 4),
        wilson_low_wr=round(w_low, 4),
        relative_score=round(rel_score, 1),
        diff_score=round(diff_score, 1),
        shrunk_win_diff=round(shrunk_diff, 4),
        hex_score=final_hs,
        is_tear_merged=is_tear,
        sample_tier=s_tier,
        can_recommend=can_rec,
        is_high_conf=hi_conf,
    )
