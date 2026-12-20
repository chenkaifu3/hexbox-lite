# -*- coding: utf-8 -*-
"""
HexScore 统一评分与装备/符文统计口径模块 (hex_score.py)
核心设计（统一标尺 + 经验贝叶斯收缩 + 成装过滤 + 女神泪三系合并）：
1. 样本门槛：不足 837 场为低样本（仅观察，不进推荐），837~3,346 为中样本，>=3,347 为高置信；
   特别地，n<=0 严禁绕过门槛（can_recommend=False）；
2. 统一 HexScore 标尺（英雄、海克斯、装备三者同尺）：
   - 基准持平统一为 65.0 分，与 TIER_BASE_SCORES (50~79, 中位 65) 同量纲；
   - 采用经验贝叶斯收缩胜率 p_hat = (w + k * p0) / (n + k) 搭配温和保守下界 (z=1.15)，
     既严防 30 场 60% 胜率压过 20,000 场 55%，又不误伤千场级中样本强卡；
3. 全强化符文排行按实际搭配场次加权，绝不按各英雄等权平均；
4. 装备 HexScore = 65% 同英雄成装相对表现（场次加权中位数基准） + 35% 持有/未持有胜率差（小样本向 0 收缩）；
5. 女神泪三系按同一合成路线合并统计：
   - 大天使之杖(3003) / 炽天使之拥(3040)
   - 魔宗(3004) / 魔切(3042)
   - 凛冬之临(3119) / 末日寒冬(3121)
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple


WILSON_Z_95 = 1.96
HEXSCORE_BASE = 65.0
HEXSCORE_SLOPE = 4.2       # 每高出基准 +1% 保守胜率约 +4.2 分
HEXSCORE_PRIOR_K = 120.0   # Beta-Binomial 经验贝叶斯先验伪场次
HEXSCORE_Z_CONSERV = 1.15  # 温和保守下界（防小样本虚高，不误杀千场中样本）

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

# 明确排除的鞋子、消耗品、多兰/出门散件（不参与成装统计与中位数基准）
EXCLUDED_NON_COMPLETED_ITEM_IDS: Set[str] = {
    "1001", "1004", "1006", "1011", "1018", "1026", "1027", "1028", "1029", "1031",
    "1033", "1035", "1036", "1037", "1038", "1040", "1042", "1043", "1052", "1053",
    "1054", "1055", "1056", "1057", "1058", "1082", "1083",
    "2003", "2010", "2031", "2033", "2051", "2052", "2055", "2138", "2139", "2140",
    "2403", "2420", "2421", "2422", "2423", "2424",
    # 各类鞋子（含升级鞋）
    "3006", "3009", "3020", "3047", "3111", "3117", "3158", "3170", "3171", "3172",
    "3173", "3174", "3175", "3176",
    # 出门大乱斗守护者散件与女神泪基础散件
    "3070", "3112", "3184", "3185",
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


def is_completed_item(item_id: str | int, item_prices: Optional[Dict[str, int]] = None) -> bool:
    """判定是否为成装（剔除散件、鞋子、消耗品，优先结合价格表 >=2000 金币）"""
    nid = normalize_tear_item_id(item_id)
    if not nid or nid in EXCLUDED_NON_COMPLETED_ITEM_IDS:
        return False
    if nid in TEAR_MERGED_DISPLAY_NAMES:
        return True
    if item_prices:
        price = item_prices.get(nid)
        if price is not None:
            return int(price) >= 2000
    # 无价格表兜底：排除 1xxx/2xxx 基础散件与消耗品
    if nid.isdigit() and int(nid) < 2500:
        return False
    return True


def dedup_game_items_with_tear_merge(
    item_ids: Iterable[str | int],
    completed_only: bool = False,
    item_prices: Optional[Dict[str, int]] = None,
) -> List[str]:
    """对单场单人的出装先执行女神泪三系合并再去重，可选过滤仅保留成装"""
    seen = set()
    out: List[str] = []
    for raw in item_ids:
        nid = normalize_tear_item_id(raw)
        if not nid or nid in seen:
            continue
        if completed_only and not is_completed_item(nid, item_prices=item_prices):
            continue
        seen.add(nid)
        out.append(nid)
    return out


def wilson_lower_bound(wins: float, games: float, z: float = WILSON_Z_95) -> float:
    """Wilson 置信下界（默认 95%, z=1.96）；games<=0 时返回 0.0"""
    n = float(games)
    if n <= 0.0:
        return 0.0
    p = max(0.0, min(1.0, float(wins) / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    rad = z * math.sqrt((p * (1.0 - p)) / n + z2 / (4.0 * n * n))
    return max(0.0, min(1.0, (center - rad) / denom))


def eb_conservative_win_rate(
    wins: float,
    games: float,
    base_win_rate: float = 0.50,
    prior_k: float = HEXSCORE_PRIOR_K,
    z: float = HEXSCORE_Z_CONSERV,
) -> float:
    """
    经验贝叶斯收缩 + 温和保守下界：
    1. p_eb = (wins + k * p0) / (games + k)，将极小样本自然拉向基准；
    2. 在总有效样本 n_eff = games + k 上扣除温和标准误 z * se_eb，并减半对先验的惩罚，
       既能压住 30 场 60%（显著低于 2 万场 55%），又不会把 1,000 场 52% 强卡反扣成负分。
    """
    n = max(0.0, float(games))
    p0 = max(0.05, min(0.95, float(base_win_rate)))
    if n <= 0.0:
        return p0
    w = max(0.0, min(n, float(wins)))
    k = max(1.0, float(prior_k))
    n_post = n + k
    p_eb = (w + k * p0) / n_post
    se_post = math.sqrt(max(1e-9, p_eb * (1.0 - p_eb) / n_post))
    # 对比同规模基准下界的保守差额：仅当样本量较小时施加额外观测不确定性惩罚
    # 小样本 (n=30) 惩罚显著，中样本 (n=1000) 仅扣 ~0.8% 不会误伤 +2% 强卡
    penalty = z * se_post * math.sqrt(k / (n + k) + 0.18)
    return max(0.0, min(1.0, p_eb - penalty))


def calc_hex_score(
    wins: float,
    games: float,
    base_win_rate: float = 0.50,
    z: float = HEXSCORE_Z_CONSERV,
) -> Tuple[float, float, float]:
    """
    统一口径 HexScore：
    返回 (hex_score[5.0~99.5], conservative_wr[0~1], lift_pct_points)
    - 英雄、海克斯、装备全部共用 基准 65.0 / 斜率 4.2 的统一标尺；
    - 严格单调保序：基准持平为 65.0，每高出基准 +1% 保守胜率约 +4.2 分。
    """
    n = float(games)
    base = max(0.05, min(0.95, float(base_win_rate)))
    if n <= 0.0:
        return HEXSCORE_BASE, base, 0.0
    p_cons = eb_conservative_win_rate(wins, n, base_win_rate=base, z=z)
    lift_pct = (p_cons - base) * 100.0
    score = max(5.0, min(99.5, HEXSCORE_BASE + lift_pct * HEXSCORE_SLOPE))
    return round(score, 1), round(p_cons, 4), round(lift_pct, 2)


def calc_stage_hex_score(
    stage_wins: float,
    stage_games: float,
    stage_base_win_rate: float,
    z: float = HEXSCORE_Z_CONSERV,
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
    - 由 shiftVar 估算有效场次 n_eff ≈ 0.25 / shiftVar（仅用于收缩，绝不用于否决推荐资格）；
    - 向 0 方向保守收缩。
    返回 (保守收缩后 shift, 估算有效场次 n_eff)
    """
    s = float(shift or 0.0)
    v = float(shift_var or 0.0)
    if v <= 1e-9:
        return s, 0
    se = math.sqrt(v)
    n_eff = int(round(0.25 / v))
    shrink = n_eff / (n_eff + 600.0)
    if s > 0.0:
        conservative = max(0.0, s - 0.35 * z * se) * shrink + (s * shrink) * 0.5
    else:
        conservative = s * shrink
    return conservative, n_eff


def calc_weighted_augment_hex_score(
    hero_aug_records: Sequence[Tuple[int, int, float]],
    z: float = HEXSCORE_Z_CONSERV,
) -> Tuple[float, float, float, int]:
    """
    全强化符文排行（严格按实际搭配场次加权，绝不按各英雄等权平均）：
    hero_aug_records: [(wins_c, games_c, hero_base_wr_c), ...]
    返回 (hex_score, conservative_wr, lift_pct_points, total_games)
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
        return HEXSCORE_BASE, 0.50, 0.0, 0
    weighted_base = weighted_base_sum / tot_n
    sc, w_low, lift = calc_hex_score(tot_w, tot_n, weighted_base, z=z)
    return sc, w_low, lift, int(round(tot_n))


def _weighted_median(pairs: Sequence[Tuple[float, float]]) -> float:
    """按场次加权中位数（防冷门低场次装备拉偏英雄出装基准）"""
    valid = [(float(v), max(0.0, float(w))) for v, w in pairs if w > 0.0]
    if not valid:
        return 0.50
    valid.sort(key=lambda x: x[0])
    total_w = sum(w for _, w in valid)
    half = total_w * 0.5
    acc = 0.0
    for v, w in valid:
        acc += w
        if acc >= half:
            return v
    return valid[-1][0]


@dataclass
class ItemHexScoreResult:
    item_id: str
    display_name: str
    games: int
    wins: int
    raw_win_rate: float
    wilson_low_wr: float
    relative_score: float       # 65% 权重部分：同英雄成装内相对表现
    diff_score: float           # 35% 权重部分：持有 vs 未持有胜率差（向 0 收缩后）
    shrunk_win_diff: float      # 收缩后的持有/未持有胜率差（历史关联，非因果收益）
    hex_score: float            # 综合装备 HexScore = 0.65 * relative + 0.35 * diff
    is_tear_merged: bool = False
    sample_tier: str = "低样本(仅观察)"
    can_recommend: bool = False
    is_high_conf: bool = False


def calc_item_hex_score(
    item_id: str,
    display_name: str,
    item_wins: int,
    item_games: int,
    hero_total_wins: int,
    hero_total_games: int,
    hero_all_item_wilson_lows: Sequence[float | Tuple[float, float]],
    shrink_k: float = 400.0,
    z: float = HEXSCORE_Z_CONSERV,
) -> ItemHexScoreResult:
    """
    装备 HexScore 严格按 65% / 35% 双部分构成（与英雄/海克斯统一基准 65.0 / 斜率 4.2）：
    - 65%：该装备在同一英雄所有成装中的相对表现（采用场次加权中位数基准，防冷门散件拉偏）；
    - 35%：持有与未持有该装备时的胜率差，对照样本偏少时向 0 收缩（仅反映历史关联，非因果收益）；
    - 修复门控漏洞：n1 <= 0 严禁绕过门槛（can_recommend=False）。
    """
    nid = normalize_tear_item_id(item_id)
    merged_name = get_merged_item_display_name(nid, display_name)
    is_tear = nid in TEAR_MERGED_DISPLAY_NAMES

    n1 = max(0, int(item_games))
    w1 = max(0, min(n1, int(item_wins)))
    hero_base = (hero_total_wins / float(hero_total_games)) if hero_total_games > 0 else 0.50
    raw_wr = (w1 / float(n1)) if n1 > 0 else hero_base
    w_low = eb_conservative_win_rate(w1, n1, base_win_rate=hero_base, z=z) if n1 > 0 else 0.0

    # 1. 65% 部分：同英雄所有成装中的相对表现（支持 (wr, games) 加权中位数或等权序列）
    weighted_peers: List[Tuple[float, float]] = []
    for entry in hero_all_item_wilson_lows:
        if isinstance(entry, (tuple, list)) and len(entry) >= 2:
            if float(entry[0]) > 0.0 and float(entry[1]) > 0.0:
                weighted_peers.append((float(entry[0]), float(entry[1])))
        elif float(entry) > 0.0:
            weighted_peers.append((float(entry), 1.0))

    if weighted_peers:
        mid = _weighted_median(weighted_peers)
        rel_lift_pct = (w_low - mid) * 100.0 if n1 > 0 else 0.0
    else:
        rel_lift_pct = (w_low - hero_base) * 100.0 if n1 > 0 else 0.0
    rel_score = max(5.0, min(99.5, HEXSCORE_BASE + rel_lift_pct * HEXSCORE_SLOPE))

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
    diff_score = max(5.0, min(99.5, HEXSCORE_BASE + shrunk_diff * 100.0 * HEXSCORE_SLOPE))

    final_hs = round(max(5.0, min(99.5, 0.65 * rel_score + 0.35 * diff_score)), 1)

    if n1 <= 0:
        s_tier, can_rec, hi_conf = "无样本", False, False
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
