# -*- coding: utf-8 -*-
"""
英雄机制画像与海克斯联动/互斥规则库
结合英雄核心出装、伤害结构与实战特例自动推导 173 名英雄的机制适配向量，
并定义海克斯与英雄、海克斯与已选海克斯之间的化学反应及冲突陷阱。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from data_loader import HeroInfo


# 无蓝条英雄集合（禁止推荐依赖法力值上限/回蓝的纯法力转化卡，如由心及物、没法力没问题、溢流等）
NO_MANA_HEROES = {
    "德玛西亚之力", "祖安狂人", "铁铠冥魂", "不祥之刃", "疾风剑豪", "封魔剑魂",
    "暗裔剑魔", "腕豪", "狂暴之心", "影流之主", "盲僧", "离群之刺", "放逐之刃",
    "虚空遁地兽", "机械公敌", "生化魔人", "猩红收割者", "暴怒骑士", "狂厄蔷薇",
    "铁血狼母", "傲之追猎者", "蛮族之王", "龙血武姬", "迷失之牙", "暮光之眼",
    "荒漠屠夫", "破败之王", "卑尔维斯",
}

# 缺乏任何定身/击飞/击退/拉拽/压制/眩晕/禁锢/嘲讽/魅惑/恐惧技能的零硬控英雄集合
# （仅保留 100% 物理上无法触发「巨像的勇气」「不动如山」「恶趣味(GuiltyPleasure)」的英雄，严禁误伤带夹子/禁锢/击退/拉拽的英雄）
NO_HARD_CC_HEROES = {
    "沙漠死神", "祖安狂人", "德玛西亚之力", "海兽祭司", "狂战士",
    "蛮族之王", "无极剑圣", "死亡颂唱者", "探险家", "深渊巨口",
    "瘟疫之源", "圣枪游侠", "法外狂徒", "赏金猎人", "虚空之女",
    "战争女神", "影流之主", "刀锋之影", "猩红收割者", "炽炎雏龙",
    "祖安花火", "影哨", "不祥之刃", "正义天使", "百裂冥犬", "狂野女猎手",
}

# 人工英雄特例微调表（已清空：不再维护主观 18 维打分表）
HERO_SPECIAL_TRAITS: Dict[str, Dict[str, float]] = {}


def build_hero_traits(hero: HeroInfo) -> Dict[str, float]:
    """根据核心出装 + 伤害占比 + 英雄特例推导英雄 18 维机制特征 (0.0 ~ 1.0)"""
    t: Dict[str, float] = {
        "on_hit": 0.0,
        "crit": 0.0,
        "ap_dot": 0.0,
        "ap_burst": 0.0,
        "ad_caster": 0.0,
        "ah_spam": 0.3,
        "hp_tank": 0.0,
        "cc_engage": 0.15,
        "heal_shield": 0.0,
        "ranged": 0.0,
        "ult_weight": 0.25,
        "summoner": 0.0,
        "channel": 0.0,
        "spin": 0.0,
        "channel_vuln": 0.0,
        "death_passive": 0.0,
        "stack_scaler": 0.0,
        "melee_jugg": 0.0,
    }

    items_str = " ".join(hero.core_items + hero.starter_items)

    # 1. 由公式核心装识别流派
    if any(k in items_str for k in ["鬼索", "破败", "海妖", "纳什之牙", "界弓", "卢安娜"]):
        t["on_hit"] = max(t["on_hit"], 0.85)
    if any(k in items_str for k in ["无尽之刃", "收集者", "育恩塔尔", "夺萃之镰", "疾射火炮", "幻影之舞"]):
        t["crit"] = max(t["crit"], 0.9)
        t["ranged"] = max(t["ranged"], 0.75)
    if any(k in items_str for k in ["兰德里的折磨", "黯炎火炬", "瑞莱的冰晶节杖", "裂隙制造者"]):
        t["ap_dot"] = max(t["ap_dot"], 0.85)
        t["ah_spam"] = max(t["ah_spam"], 0.7)
    if any(k in items_str for k in ["灭世者的死亡之帽", "影焰", "风暴狂涌", "卢登", "视界专注"]):
        t["ap_burst"] = max(t["ap_burst"], 0.9)
        t["ranged"] = max(t["ranged"], 0.5)
    if any(k in items_str for k in ["狂妄", "公理圆弧", "赛瑞尔达", "朔极之矛", "黑色切割者", "三相之力"]):
        t["ad_caster"] = max(t["ad_caster"], 0.85)
        t["ah_spam"] = max(t["ah_spam"], 0.75)
    if "公理圆弧" in items_str:
        t["ult_weight"] = max(t["ult_weight"], 0.75)
    if any(k in items_str for k in ["月石再生器", "炽热香炉", "黎明核心", "歌之权冠", "米凯尔", "花晓之剑", "救赎"]):
        t["heal_shield"] = max(t["heal_shield"], 0.95)
        t["ah_spam"] = max(t["ah_spam"], 0.75)
        t["ranged"] = max(t["ranged"], 0.7)
    if any(k in items_str for k in ["心之钢", "狂徒铠甲", "霸王血铠", "兰顿之兆", "千变者贾修", "败魔"]):
        # 软辅大乱斗常出狂徒续航（如索拉卡），严禁把远程软辅误标成重装坦克/近战战士
        if t["heal_shield"] >= 0.85 and not any(k in items_str for k in ["心之钢", "兰顿之兆", "千变者贾修", "败魔"]):
            t["hp_tank"] = max(t["hp_tank"], 0.30)
        else:
            t["hp_tank"] = max(t["hp_tank"], 0.9)
            # v2.1 修复：出肉装不再无脑赋予 cc_engage=0.6（避免狗头/蒙多/盖伦/俄洛伊等无硬控重装白嫖巨像勇气）
            if hero.name not in NO_HARD_CC_HEROES:
                t["cc_engage"] = max(t["cc_engage"], 0.35)
            if t["ranged"] < 0.3:
                t["melee_jugg"] = max(t["melee_jugg"], 0.65)
    if any(k in items_str for k in ["基克的聚合", "班德尔音管"]):
        t["hp_tank"] = max(t["hp_tank"], 0.75)
        if hero.name not in NO_HARD_CC_HEROES:
            t["cc_engage"] = max(t["cc_engage"], 0.80)

    # 2. 由物法伤害比例兜底
    if hero.magic_ratio >= 0.7 and t["ap_burst"] == 0 and t["ap_dot"] == 0 and t["hp_tank"] < 0.7:
        t["ap_burst"] = 0.7
    if hero.phys_ratio >= 0.7 and t["crit"] == 0 and t["on_hit"] == 0 and t["ad_caster"] == 0:
        t["ad_caster"] = 0.7

    # 3. 缺乏定身硬控英雄清零 cc_engage
    if hero.name in NO_HARD_CC_HEROES:
        t["cc_engage"] = 0.0

    # 4. 应用特例微调
    overrides = HERO_SPECIAL_TRAITS.get(hero.name, {})
    for k, v in overrides.items():
        t[k] = v

    return t


# 单卡人工特征权重表（已清空：完全交由全量实测胜率 + 加权ALS + 官方元数据物理门控决定）
AUGMENT_HERO_RULES: Dict[str, Tuple[Dict[str, float], str]] = {}

# 英雄 × 海克斯 精确反协同黑名单（已清空：完全交由全量实测胜率 + 统计显著自动反协同决定）
HERO_AUGMENT_ANTI_SYNERGY: Dict[Tuple[str, str], Tuple[float, str]] = {}

# 需要稳定定身硬控才能触发的符文集合（注意：罪恶快感/罪恶快感！是金克丝击杀加速被动 GetExcited/GetJinxed，真正的定身回血 GuiltyPleasure 国服译为「恶趣味」）
HARD_CC_REQUIRED_AUGMENTS = {"巨像的勇气", "不动如山", "恶趣味"}

# 强依赖法力值上限/回复的符文集合
MANA_REQUIRED_AUGMENTS = {"由心及物", "没法力，没问题", "溢流"}


# 人工概念套装表（已清空：所有真实双卡/套装协同均直接由 aug_pair_agg_v1 实测胜率超额交互计算）
AUGMENT_SET_BONUSES: Dict[str, Tuple[set, float, float, str]] = {}


def is_hero_tank(hero: HeroInfo, hero_meta: Optional[Dict[str, Any]] = None) -> bool:
    """判定英雄是否为前排坦克：优先读取官方 CommunityDragon roles，缺失时回退基础特征。"""
    if isinstance(hero_meta, dict):
        roles = [str(r).strip().lower() for r in (hero_meta.get("roles") or [])]
        if roles:
            return "tank" in roles
    return build_hero_traits(hero).get("hp_tank", 0.0) >= 0.70


def infer_live_hero_traits(
    hero: HeroInfo,
    live_state: Optional[Any] = None,
    selected_augments: Optional[List[str]] = None,
    item_categories: Optional[Dict[str, List[str]]] = None,
    item_prices: Optional[Dict[str, int]] = None,
) -> Tuple[Dict[str, float], str]:
    """
    结合官方 2999 实时出装与面板执行 100% 客观的 4 档装备流派识别（AP / AD / TANK / SUP）：
    不施加任何主观硬编码英雄特例，仅返回基础机制特征与当前流派中文标签。
    """
    from hex_score import BUILD_STYLE_LABELS, classify_build_style

    traits = build_hero_traits(hero)
    if live_state is None:
        return traits, ""
    item_ids = getattr(live_state, "item_ids", None) or []
    style_code = classify_build_style(
        item_ids,
        item_categories=item_categories,
        item_prices=item_prices,
        live_state=live_state,
    )
    return traits, BUILD_STYLE_LABELS.get(style_code, "")


# 人工手写双卡联动/互斥表（已清空：正联动与负互斥全部由 aug_pair_agg_v1 实测超额胜率双向计算）
SYNERGY_PAIRS: List[Tuple[str, str, float, str]] = []
CONFLICT_PAIRS: List[Tuple[str, str, float, str]] = []


def evaluate_hard_mechanical_veto(
    aug_name: str,
    traits: Dict[str, float],
    hero_name: str = "",
    hero_meta: Optional[Dict[str, Any]] = None,
    aug_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[float, Optional[str]]:
    """
    零例外物理/机械不可触发门控（不随数据样本衰减）：
    优先读取官方 CommunityDragon/DataDragon 解析出的元数据，其次回退内置集合。
    仅拦截物理上完全无法触发或机制彻底失效的组合，不做主观强弱判断。
    """
    h_nm = str(hero_name or "").strip()

    # 1. 无蓝条英雄 × 纯法力转化/回蓝海克斯
    req_mana = bool(
        (aug_meta and aug_meta.get("requires_mana"))
        or (aug_name in MANA_REQUIRED_AUGMENTS)
    )
    no_mana = bool(
        (hero_meta is not None and hero_meta.get("has_mana") is False)
        or (h_nm and h_nm in NO_MANA_HEROES)
    )
    if req_mana and no_mana:
        return -22.0, "⚠ 物理门控：无蓝条英雄无法触发法力值上限/回蓝转化收益"

    # 2. 物理零定身硬控英雄 × 定身触发海克斯（沉默/减速不触发；注意非肉坦默认 cc_engage=0.15，只有 <=0.0 才是真无硬控）
    req_cc = bool(
        (aug_meta and aug_meta.get("requires_hard_cc"))
        or (aug_name in HARD_CC_REQUIRED_AUGMENTS)
    )
    no_hard_cc = bool(
        (h_nm and h_nm in NO_HARD_CC_HEROES)
        or (traits.get("cc_engage", 0.15) <= 0.0)
    )
    if req_cc and no_hard_cc:
        return -18.0, "⚠ 物理门控：当前英雄缺乏稳定定身硬控，难以触发定身护盾/回血"

    # 3. 极少数引擎级机械失效特例（如戏命师固定攻速、死歌灵体不可选取开大）
    if h_nm:
        anti = HERO_AUGMENT_ANTI_SYNERGY.get((h_nm, aug_name))
        if anti is not None:
            return float(anti[0]), f"⚠ {anti[1]}"

    return 0.0, None


def evaluate_augment_hero_fit(
    aug_name: str,
    traits: Dict[str, float],
    hero_name: str = "",
    hero_meta: Optional[Dict[str, Any]] = None,
    aug_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[float, Optional[str]]:
    """仅执行官方元数据驱动的物理硬门控（已删除全部人工单卡权重与关键词猜想规则）。"""
    return evaluate_hard_mechanical_veto(
        aug_name, traits, hero_name=hero_name, hero_meta=hero_meta, aug_meta=aug_meta
    )


def evaluate_pair_synergy(
    candidate_name: str,
    selected_augments: List[str],
    hero_traits: Optional[Dict[str, float]] = None,
) -> Tuple[float, List[str]]:
    """仅防重复选卡；双卡正联动与负互斥完全交由推荐引擎基于 aug_pair_agg_v1 实测胜率计算。"""
    if not selected_augments:
        return 0.0, []
    if candidate_name in selected_augments:
        return -50.0, ["已在前序轮次拥有该海克斯"]
    return 0.0, []
