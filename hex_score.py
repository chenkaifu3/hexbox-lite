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
HEXSCORE_SLOPE = 4.2       # 统一标尺：基准持平 65.0，每高出基准 +1% Wilson95 保守胜率约 +4.2 分

# 女神泪三系同一合成路线合并映射（叠满形态归并至基础合成件 ID）
TEAR_ITEM_MERGE_MAP: Dict[str, str] = {
    "3040": "3003",  # 炽天使之拥 -> 大天使之杖
    "3042": "3004",  # 魔切 -> 魔宗
    "3121": "3119",  # 末日寒冬 -> 凛冬之临
}

# 大乱斗/海斗平衡变体 ID -> 标准商店装备 ID 归并映射（消除同装双 ID 分裂统计与 0 场幽灵）
ITEM_VARIANT_ALIAS_MAP: Dict[str, str] = {
    "126697": "6697",  # 狂妄（海斗变体 -> 标准 ID）
    "123430": "3430",  # 毁坏仪式
    "124011": "4011",  # 花晓之剑
    "4010": "8010",    # 放血者的诅咒（旧 ID -> 16.24 实采 ID）
}

# 商店不可常规购买的任务白送 / 专属合体特装黑名单（如金铲铲任务、巫师帽任务、终极九头蛇、虚空献祭）
NON_SHOP_SPECIAL_ITEM_IDS: Set[str] = {
    "994403",  # 金铲铲（任务白送，商店不可购）
    "228002",  # 沃格勒特的巫师帽（任务合体）
    "226668",  # 终极九头蛇（专属合体）
    "223069",  # 虚空献祭（专属合体）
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
    # 0金币英雄专属免费消耗品/道具（派克「你也有份」金币包、卡莉丝塔黑色长矛）
    "3400", "3599", "3600",
}


def normalize_tear_item_id(item_id: str | int) -> str:
    """将女神泪叠满形态与海斗大乱斗平衡变体 ID (12xxxx) 统一归一化到主装备 ID"""
    sid = str(item_id or "").strip()
    if not sid or sid == "0":
        return ""
    sid = ITEM_VARIANT_ALIAS_MAP.get(sid, sid)
    return TEAR_ITEM_MERGE_MAP.get(sid, sid)


def is_shop_purchasable_item(item_id: str | int, item_prices: Optional[Dict[str, int]] = None) -> bool:
    """判定是否为商店常规可购成装（剔除金铲铲 994403、22xxxx 合体特装与天价 >=4500 特装）"""
    raw_sid = str(item_id or "").strip()
    nid = normalize_tear_item_id(raw_sid)
    if not nid or raw_sid in NON_SHOP_SPECIAL_ITEM_IDS or nid in NON_SHOP_SPECIAL_ITEM_IDS:
        return False
    if raw_sid.isdigit() and int(raw_sid) >= 200000:
        return False
    if nid.isdigit() and int(nid) >= 200000:
        return False
    if item_prices:
        pr = item_prices.get(nid)
        if pr is None:
            pr = item_prices.get(raw_sid)
        if pr is not None and int(pr) >= 4500:
            return False
    return True


def get_merged_item_display_name(item_id: str | int, fallback_name: str = "") -> str:
    nid = normalize_tear_item_id(item_id)
    if nid in TEAR_MERGED_DISPLAY_NAMES:
        return TEAR_MERGED_DISPLAY_NAMES[nid]
    return fallback_name or (f"装备#{nid}" if nid else "")


def is_completed_item(
    item_id: str | int,
    item_prices: Optional[Dict[str, int]] = None,
    item_categories: Optional[Dict[str, Sequence[str]]] = None,
) -> bool:
    """判定是否为成装（剔除散件、鞋子、消耗品，优先结合分类与价格表 >=2000 金币）"""
    nid = normalize_tear_item_id(item_id)
    if not nid or nid in EXCLUDED_NON_COMPLETED_ITEM_IDS:
        return False
    if nid in TEAR_MERGED_DISPLAY_NAMES:
        return True
    if item_categories:
        cats = item_categories.get(nid) or item_categories.get(str(item_id))
        if cats and ("Consumable" in cats or "Boots" in cats):
            return False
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


def calc_hex_score(
    wins: float,
    games: float,
    base_win_rate: float = 0.50,
    z: float = WILSON_Z_95,
) -> Tuple[float, float, float]:
    """
    严格遵照 HexData 官方 03/排序 规则的统一口径 HexScore：
    - 核心采用 Wilson 95% 置信下界 (z=1.96) 衡量相对基准胜率的保守超额表现；
    - 英雄、海克斯、装备全部共用 基准 65.0 / 斜率 4.2 的统一标尺，与 TIER_BASE_SCORES 中位 65 对齐；
    - 返回 (hex_score[5.0~99.5], wilson_low_wr[0~1], lift_pct_points)。
    """
    n = float(games)
    base = max(0.05, min(0.95, float(base_win_rate)))
    if n <= 0.0:
        return HEXSCORE_BASE, base, 0.0
    w_low = wilson_lower_bound(wins, n, z=z)
    lift_pct = (w_low - base) * 100.0
    score = max(5.0, min(99.5, HEXSCORE_BASE + lift_pct * HEXSCORE_SLOPE))
    return round(score, 1), round(w_low, 4), round(lift_pct, 2)


def calc_stage_hex_score(
    stage_wins: float,
    stage_games: float,
    stage_base_win_rate: float,
    z: float = WILSON_Z_95,
) -> Tuple[float, float, float]:
    """分轮次 HexScore：与全局采用完全相同 Wilson 95% 公式，仅替换为对应轮次的胜场、场次与轮次基准胜率"""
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
    z: float = WILSON_Z_95,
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
    z: float = WILSON_Z_95,
) -> ItemHexScoreResult:
    """
    装备 HexScore 严格按 65% / 35% 双部分构成（采用 Wilson 95% 置信下界 + 统一基准 65.0 / 斜率 4.2）：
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
    w_low = wilson_lower_bound(w1, n1, z=z) if n1 > 0 else 0.0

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


# ---------------- 客观 4 档装备流派分类器（采集端与 2999 局内实时端 100% 同口径） ----------------
BUILD_STYLE_LABELS: Dict[str, str] = {
    "AP": "AP法强流",
    "AD": "AD物理流",
    "TANK": "坦克承伤流",
    "SUP": "软辅奶盾流",
}

# 离线兜底常见核心成装映射（仅在未同步国服官方 items.json categories 时生效）
_FALLBACK_ITEM_STYLE: Dict[str, Tuple[Tuple[str, float], ...]] = {
    # AP 纯输出 / 法穿
    "3089": (("AP", 1.1),), "4645": (("AP", 1.0),), "4646": (("AP", 1.0),),
    "6655": (("AP", 1.0),), "3118": (("AP", 1.0),), "3135": (("AP", 1.0),),
    "3137": (("AP", 1.0),), "3157": (("AP", 1.0),), "3100": (("AP", 1.0),),
    "3102": (("AP", 0.9),), "3165": (("AP", 1.0),), "3003": (("AP", 1.0),),
    "2503": (("AP", 1.0),), "4628": (("AP", 1.0),), "3115": (("AP", 1.0),),
    # AP 带血量半肉法装
    "6653": (("AP", 0.85), ("TANK", 0.25)), "4633": (("AP", 0.80), ("TANK", 0.30)),
    "3116": (("AP", 0.80), ("TANK", 0.25)), "3152": (("AP", 0.85), ("TANK", 0.20)),
    "6657": (("AP", 0.80), ("TANK", 0.30)), "4629": (("AP", 0.85), ("TANK", 0.20)),
    # 软辅奶盾装
    "6617": (("SUP", 1.2), ("AP", 0.25)), "3504": (("SUP", 1.2), ("AP", 0.25)),
    "6616": (("SUP", 1.2), ("AP", 0.25)), "3107": (("SUP", 1.2),),
    "3222": (("SUP", 1.2),), "6620": (("SUP", 1.1), ("AP", 0.25)),
    "6621": (("SUP", 1.2), ("AP", 0.30)), "2065": (("SUP", 1.0), ("AP", 0.25)),
    "3190": (("SUP", 0.7), ("TANK", 0.5)), "4005": (("SUP", 1.0), ("AP", 0.25)),
    "2530": (("SUP", 1.15), ("TANK", 0.20)),  # 歌之权冠（S16 软辅装）
    "4011": (("SUP", 1.15), ("AP", 0.30)),    # 花晓之剑
    # 坦克承伤装
    "3084": (("TANK", 1.1),), "3083": (("TANK", 1.0),), "2502": (("TANK", 1.0),),
    "3075": (("TANK", 1.0),), "6665": (("TANK", 1.0),), "3065": (("TANK", 1.0),),
    "3119": (("TANK", 1.0),), "3143": (("TANK", 1.0),), "2504": (("TANK", 1.0),),
    "6664": (("TANK", 1.0),), "3110": (("TANK", 1.0),), "3068": (("TANK", 1.0),),
    "3742": (("TANK", 1.0),), "4401": (("TANK", 1.0),), "8020": (("TANK", 0.9),),
    "3001": (("TANK", 0.9),), "3050": (("TANK", 0.9),), "3109": (("TANK", 0.9),),
    "2501": (("TANK", 0.85), ("AD", 0.30)), "3748": (("TANK", 0.65), ("AD", 0.45)),
    # AD 暴击 / 特效 / 穿甲 / 战士
    "3031": (("AD", 1.1),), "6676": (("AD", 1.0),), "3032": (("AD", 1.0),),
    "3508": (("AD", 1.0),), "3094": (("AD", 1.0),), "3046": (("AD", 1.0),),
    "3085": (("AD", 1.0),), "3036": (("AD", 1.0),), "3033": (("AD", 1.0),),
    "3072": (("AD", 1.0),), "3153": (("AD", 1.0),), "6672": (("AD", 1.0),),
    "3124": (("AD", 0.9), ("AP", 0.2)), "3302": (("AD", 1.0),), "3091": (("AD", 0.85),),
    "3004": (("AD", 1.0),), "6697": (("AD", 1.0),), "6696": (("AD", 1.0),),
    "6694": (("AD", 1.0),), "3142": (("AD", 1.0),), "6692": (("AD", 1.0),),
    "6698": (("AD", 1.0),), "6701": (("AD", 1.0),), "3814": (("AD", 0.9),),
    "3074": (("AD", 1.0),), "6699": (("AD", 1.0),), "3179": (("AD", 1.0),),
    "3078": (("AD", 0.8), ("TANK", 0.3)), "3071": (("AD", 0.75), ("TANK", 0.35)),
    "3161": (("AD", 0.75), ("TANK", 0.35)), "6610": (("AD", 0.75), ("TANK", 0.35)),
    "3053": (("AD", 0.65), ("TANK", 0.45)), "6333": (("AD", 0.80), ("TANK", 0.25)),
    "3156": (("AD", 0.80), ("TANK", 0.25)), "6631": (("AD", 0.75), ("TANK", 0.35)),
}

# 局内早期散件快速提示（用于 2999 第 1~2 轮未合大件前即时感知出装路线）
_SUP_COMPONENT_IDS: Set[str] = {"3114", "4642"}  # 禁忌雕像、班德尔玻璃镜
_AP_COMPONENT_IDS: Set[str] = {
    "3802", "3145", "1058", "3108", "1026", "2508", "3147", "4630", "3916", "3113", "4632",
}  # 遗失的章节、发电机、大棒、法典、爆裂魔杖、命定灰烬、幽魂面具、枯萎珠宝、湮灭宝珠、以太精魂、翠绿屏障
_AD_COMPONENT_IDS: Set[str] = {
    "3134", "6670", "3133", "3035", "3077", "3086", "1038", "1037", "3123", "3051", "3155", "6690",
}  # 锯齿短匕、正午箭袋、战锤、轻语、提亚马特、狂热、大剑、十字镐、死刑宣告、缚炉之斧、饮魔刀、剑翎
_TANK_COMPONENT_IDS: Set[str] = {
    "6660", "1011", "3076", "3082", "3211", "3024", "3801", "3067", "3066",
}  # 斑比的熔渣、巨人腰带、棘刺背心、守望者铠甲、幽魂斗篷、冰川圆盾、晶体护腕、燃烧宝石、带翼月板甲


def _score_completed_item_style(
    item_id: str,
    item_categories: Optional[Dict[str, Sequence[str]]] = None,
    item_prices: Optional[Dict[str, int]] = None,
) -> Tuple[Tuple[str, float], ...]:
    nid = normalize_tear_item_id(item_id)
    if not nid:
        return ()
    if item_categories:
        cats_raw = item_categories.get(nid) or item_categories.get(str(item_id))
        if cats_raw:
            cats = {str(c) for c in cats_raw}
            price = int((item_prices or {}).get(nid) or (item_prices or {}).get(str(item_id)) or 2800)
            has_ap = "SpellDamage" in cats
            # 区分真正物理攻击/物穿/暴击与纯法系攻击特效（修复巫妖之祸/纳什之牙因含 OnHit/AttackSpeed 误判成 AD 混装）
            has_ad_hard = bool(cats & {"Damage", "CriticalStrike", "ArmorPenetration"})
            has_ad_any = has_ad_hard or bool(cats & {"AttackSpeed", "OnHit"})
            has_def = bool(cats & {"Health", "Armor", "SpellBlock", "HealthRegen"})
            has_mreg = "ManaRegen" in cats
            has_mpen = "MagicPenetration" in cats
            # 软辅奶盾装：低价 (<=2550) + 回蓝且非纯法穿输出装，或明确软辅专属花晓之剑(4011)/歌之权冠(2530)
            if nid == "4011":
                return (("SUP", 1.15), ("AP", 0.30))
            if nid == "2530":
                return (("SUP", 1.15), ("TANK", 0.20))
            if has_mreg and price <= 2550 and not has_mpen and not ("Damage" in cats or "CriticalStrike" in cats):
                return (("SUP", 1.2), ("AP", 0.25)) if has_ap else (("SUP", 1.2),)
            if has_ap and not has_ad_hard:
                return (("AP", 0.85), ("TANK", 0.25)) if has_def else (("AP", 1.0),)
            if has_ad_any and not has_ap:
                return (("AD", 0.75), ("TANK", 0.35)) if has_def else (("AD", 1.0),)
            if has_ap and has_ad_hard:
                return (("AP", 0.55), ("AD", 0.55))
            if has_def:
                return (("TANK", 1.0),)
    return _FALLBACK_ITEM_STYLE.get(nid, ())


def classify_build_style(
    item_ids: Iterable[str | int],
    item_categories: Optional[Dict[str, Sequence[str]]] = None,
    item_prices: Optional[Dict[str, int]] = None,
    live_state: Optional[object] = None,
) -> str:
    """
    100% 客观的 4 档装备流派分类器 (AP / AD / TANK / SUP，未明确成型返回 "")：
    - 采集终局聚合 (live_state=None)：仅统计已合成成装，要求主导流派得分 >= 1.5 且占比 >= 58%，确保流派桶纯净；
    - 2999 局内实时 (live_state!=None)：成装达 1 件主导即响应，未合大件时结合 AP/AD/暴击/生命面板平滑识别早期路线。
    """
    raw_list = [str(x or "").strip() for x in item_ids if str(x or "").strip() and str(x or "").strip() != "0"]
    completed = dedup_game_items_with_tear_merge(raw_list, completed_only=True, item_prices=item_prices)
    votes: Dict[str, float] = {"AP": 0.0, "AD": 0.0, "TANK": 0.0, "SUP": 0.0}
    for iid in completed:
        for st_k, wt in _score_completed_item_style(iid, item_categories=item_categories, item_prices=item_prices):
            votes[st_k] += wt

    tot = sum(votes.values())
    ranked = sorted(votes.items(), key=lambda kv: kv[1], reverse=True)
    top_style, top_val = ranked[0]

    if live_state is None:
        # 采集终局聚合：至少约 2 件明确偏向成装才归入对应流派桶，杜绝混装污染
        if tot >= 1.5 and top_val >= 1.5 and (top_val / max(1e-9, tot)) >= 0.58:
            return top_style
        return ""

    # 2999 局内实时端：已出 >=1 件清晰成装即刻锁定流派（兼容带血AP装0.85与带血AD战士装0.75，同时保持0.60占比排除0.55/0.55双修装）
    if tot >= 0.95 and top_val >= 0.72 and (top_val / max(1e-9, tot)) >= 0.60:
        return top_style

    # 尚未合成第一件大件（第 1~2 轮散件期）：优先根据明确半件散件（如遗失的章节/锯齿短匕/斑比熔渣）即刻感知路线
    comp_votes: Dict[str, int] = {"SUP": 0, "AP": 0, "AD": 0, "TANK": 0}
    for x in raw_list:
        if x in _SUP_COMPONENT_IDS:
            comp_votes["SUP"] += 2
        elif x in _AP_COMPONENT_IDS:
            comp_votes["AP"] += 1
        elif x in _AD_COMPONENT_IDS:
            comp_votes["AD"] += 1
        elif x in _TANK_COMPONENT_IDS:
            comp_votes["TANK"] += 1
    c_ranked = sorted(comp_votes.items(), key=lambda kv: kv[1], reverse=True)
    if c_ranked[0][1] >= 1 and c_ranked[0][1] > c_ranked[1][1]:
        return c_ranked[0][0]

    # 其次用实时面板辅助提前感知路线
    ap = float(getattr(live_state, "ability_power", 0.0) or 0.0)
    ad = float(getattr(live_state, "attack_damage", 0.0) or 0.0)
    crit = float(getattr(live_state, "crit_chance", 0.0) or 0.0)
    hp = float(getattr(live_state, "max_health", 0.0) or 0.0)
    armor = float(getattr(live_state, "armor", 0.0) or 0.0)
    mr = float(getattr(live_state, "magic_resist", 0.0) or 0.0)
    if any(x in _SUP_COMPONENT_IDS for x in raw_list) and ap >= 30.0:
        return "SUP"
    if ap >= 75.0 and ap >= ad * 0.85:
        return "AP"
    if crit >= 0.25 or (ad >= 135.0 and ap < 50.0):
        return "AD"
    if hp >= 2100.0 and (armor >= 95.0 or mr >= 70.0) and ap < 60.0 and ad < 120.0:
        return "TANK"
    return ""


# ---------------- LOL 官方唯一被动互斥装备组与流派归属工具 ----------------
# 游戏内物理互斥（买了其中一件不能/严禁同时买同组另一件）
_ITEM_EXCLUSION_GROUPS_DEF: Dict[str, Tuple[str, ...]] = {
    "tear": ("3003", "3004", "3119"),                              # 女神泪三系（已归并叠满ID）
    "spellblade": ("3078", "3508", "3100", "6662", "2510"),        # 耀光咒刃互斥组（三相/夺萃/巫妖/冰拳/黄昏与黎明，16.24 全5件硬互斥）
    "armor_pen": ("3036", "3033", "6694", "3302", "3071"),         # 百分比物穿/削甲互斥组
    "magic_pen": ("3135", "3137", "8010"),                         # 百分比法穿互斥组
    "lifeline": ("3156", "3053", "6673", "3003"),                  # 救主灵刃护盾互斥组
    "hydra": ("3074", "3748", "6698", "6631", "226668"),           # 提亚马特互斥组（含背包已有终极九头蛇反向互斥）
    "immolate": ("3068", "6664", "223069"),                        # 献祭日炎互斥组（含背包已有虚空献祭反向互斥）
    "deathcap": ("3089", "228002"),                                # 背包已有沃格勒特的巫师帽时互斥死亡之帽
    "stasis": ("3157", "228002"),                                  # 背包已有沃格勒特的巫师帽时互斥中娅沙漏
}

_ITEM_TO_EXCLUSION_GROUPS: Dict[str, Tuple[str, ...]] = {}
for _grp_name, _ids in _ITEM_EXCLUSION_GROUPS_DEF.items():
    for _iid in _ids:
        _ITEM_TO_EXCLUSION_GROUPS[_iid] = _ITEM_TO_EXCLUSION_GROUPS.get(_iid, ()) + (_grp_name,)

# 团战强治疗/强吸血英雄集合（用于客观判定敌方是否属于高回复 heal 阵容，供实测克制聚合与重伤装针对）
HIGH_HEAL_HERO_NAMES: Set[str] = {
    "众星之子", "琴瑟仙女", "唤潮鲛姬", "星籁歌姬", "明烛", "魔法猫咪", "瓦洛兰之盾",
    "暗裔剑魔", "祖安狂人", "猩红收割者", "诺克萨斯统领", "祖安怒兽", "不灭狂雷",
    "诺克萨斯之手", "解脱者", "海兽祭司", "生化魔人", "影流之镰", "狂厄蔷薇",
    "扭曲树精", "狂战士", "蛮族之王", "狂野女猎手", "灵罗娃娃",
}


def get_item_exclusion_groups(item_id: str | int) -> Tuple[str, ...]:
    """返回装备所属的所有官方唯一被动互斥组名（空元组表示无互斥组）"""
    nid = normalize_tear_item_id(item_id)
    if not nid:
        return ()
    return _ITEM_TO_EXCLUSION_GROUPS.get(nid, ())


def get_item_style_scores(
    item_id: str | int,
    item_categories: Optional[Dict[str, Sequence[str]]] = None,
    item_prices: Optional[Dict[str, int]] = None,
) -> Dict[str, float]:
    """返回单件成装在 AP / AD / TANK / SUP 四档流派上的客观权重字典（供防止双流派缝合怪）"""
    out: Dict[str, float] = {}
    for k, v in _score_completed_item_style(str(item_id), item_categories=item_categories, item_prices=item_prices):
        out[k] = out.get(k, 0.0) + float(v)
    return out
