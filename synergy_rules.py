# -*- coding: utf-8 -*-
"""
英雄机制画像与海克斯联动/互斥规则库
结合英雄核心出装、伤害结构与实战特例自动推导 173 名英雄的机制适配向量，
并定义海克斯与英雄、海克斯与已选海克斯之间的化学反应及冲突陷阱。
"""
from __future__ import annotations

from typing import Dict, List, Tuple
from data_loader import HeroInfo


# 英雄特例微调表：覆盖仅靠出装不易区分的特殊技能机制
# 维度说明:
# on_hit(特效/攻速), crit(暴击), ap_dot(持续法伤/多段触发), ap_burst(高法强爆发),
# ad_caster(物理技能), ah_spam(高频小技能/吃CD), hp_tank(叠血肉坦), cc_engage(硬控),
# heal_shield(治疗护盾), ranged(远程吃射程), ult_weight(>0极度吃大招, <0不吃大招/形态切换),
# summoner(召唤物), channel(引导持续施法), spin(旋转技能)
HERO_SPECIAL_TRAITS: Dict[str, Dict[str, float]] = {
    "寒冰射手": {"on_hit": 0.9, "crit": 0.85, "ranged": 1.0, "ah_spam": 0.6, "ap_dot": 0.35},
    "深渊巨口": {"on_hit": 1.0, "ranged": 1.0, "ap_dot": 0.4},
    "暗夜猎手": {"on_hit": 1.0, "ranged": 0.85},
    "虚空之女": {"on_hit": 0.95, "ap_burst": 0.5, "ranged": 0.8},
    "正义天使": {"on_hit": 1.0, "ap_dot": 0.6, "ranged": 0.9},
    "瘟疫之源": {"on_hit": 0.85, "crit": 0.9, "ranged": 1.0, "ap_dot": 0.4},
    "无极剑圣": {"on_hit": 1.0, "ah_spam": 0.6},
    "圣枪游侠": {"on_hit": 0.75, "crit": 0.85, "ah_spam": 0.75, "ranged": 0.75},
    "探险家": {"on_hit": 0.85, "ah_spam": 1.0, "ad_caster": 0.9, "ap_burst": 0.45, "ranged": 0.9, "ult_weight": -0.3},
    "戏命师": {"crit": 1.0, "ad_caster": 0.8, "ranged": 0.9, "on_hit": -0.5},  # 固定攻速不吃纯攻速特效
    "法外狂徒": {"crit": 0.9, "ad_caster": 0.7, "on_hit": -0.3},
    "沙漠玫瑰": {"crit": 1.0, "ad_caster": 0.8, "ult_weight": 0.9, "spin": 0.8},
    "厄加特": {"on_hit": 0.8, "hp_tank": 0.6},
    "无畏战车": {"on_hit": 0.8, "hp_tank": 0.6},
    "兽灵行者": {"ult_weight": -1.0, "ah_spam": 0.8, "hp_tank": 0.7, "on_hit": 0.5},
    "未来守护者": {"ult_weight": -1.0, "ad_caster": 1.0, "ranged": 0.6},
    "狂野女猎手": {"ult_weight": -1.0, "ap_burst": 0.9, "heal_shield": 0.4},
    "蜘蛛女皇": {"ult_weight": -1.0, "ap_burst": 0.9},
    "符文法师": {"ult_weight": -0.8, "ah_spam": 1.0, "ap_dot": 0.8, "ap_burst": 0.8},
    "魔蛇之拥": {"ap_dot": 1.0, "ah_spam": 1.0},
    "复仇焰魂": {"ap_dot": 1.0, "ranged": 0.7},
    "迅捷斥候": {"ap_dot": 1.0, "on_hit": 0.5, "ult_weight": 0.8},
    "炼金术士": {"ap_dot": 1.0, "hp_tank": 0.6},
    "虚空先知": {"ap_dot": 1.0, "summoner": 1.0, "channel": 0.8, "ult_weight": 0.9},
    "荆棘之兴": {"ap_dot": 0.9, "summoner": 1.0, "cc_engage": 0.5},
    "大发明家": {"ap_dot": 0.85, "summoner": 1.0},
    "恶魔小丑": {"summoner": 0.9, "ap_dot": 0.7, "ad_caster": 0.6},
    "黑暗之女": {"summoner": 0.9, "ap_burst": 1.0, "ult_weight": 0.8},
    "翠神": {"summoner": 0.9, "heal_shield": 1.0},
    "牧魂人": {"summoner": 1.0, "hp_tank": 0.7},
    "百裂冥犬": {"summoner": 0.8, "ad_caster": 1.0},
    "沙漠皇帝": {"summoner": 0.8, "on_hit": 0.85, "ap_dot": 0.8, "ranged": 0.9},
    "远古恐惧": {"channel": 1.0, "ap_dot": 0.8, "ap_burst": 0.8, "ult_weight": 1.0, "cc_engage": 0.7},
    "死亡颂唱者": {"ap_dot": 1.0, "ap_burst": 0.8, "ult_weight": 1.0, "channel": 0.7},
    "不祥之刃": {"channel": 0.9, "on_hit": 0.8, "ap_burst": 0.8, "ult_weight": 0.9, "spin": 0.9},
    "德玛西亚之力": {"spin": 1.0, "ad_caster": 0.8, "hp_tank": 0.6, "crit": 0.5},
    "齐天大圣": {"spin": 0.9, "ad_caster": 0.9, "ult_weight": 0.9, "cc_engage": 0.7},
    "诺克萨斯之手": {"spin": 0.6, "ad_caster": 0.8, "hp_tank": 0.7, "heal_shield": 0.4},
    "熔岩巨兽": {"ult_weight": 1.0, "cc_engage": 1.0, "hp_tank": 0.85, "ap_burst": 0.6},
    "众星之子": {"heal_shield": 1.0},
    "琴瑟仙女": {"heal_shield": 1.0, "ah_spam": 0.9},
    "魔法猫咪": {"heal_shield": 1.0, "ah_spam": 0.8},
    "天启者": {"heal_shield": 0.95, "ah_spam": 0.9, "ap_burst": 0.5, "ult_weight": -0.6},
    "风暴之怒": {"heal_shield": 1.0, "cc_engage": 0.5},
    "仙灵女巫": {"heal_shield": 1.0, "on_hit": 0.3},
    "明烛": {"heal_shield": 1.0},
    "唤潮鲛姬": {"heal_shield": 1.0},
    "星籁歌姬": {"heal_shield": 0.85, "ap_dot": 0.6, "cc_engage": 0.6, "ah_spam": 0.8},
    "瓦洛兰之盾": {"heal_shield": 0.9, "hp_tank": 0.8, "cc_engage": 0.7},
    "虚空行者": {"ult_weight": 1.0, "ap_burst": 0.95, "ah_spam": 0.8},
    "皮城女警": {"crit": 1.0, "ranged": 1.0},
    "暴走萝莉": {"crit": 1.0, "on_hit": 0.75, "ranged": 1.0},
    "麦林炮手": {"crit": 1.0, "on_hit": 0.7, "ranged": 1.0},
    "惩戒之箭": {"on_hit": 0.8, "ad_caster": 0.7, "ap_burst": 0.5, "ranged": 1.0},
    "炽炎雏龙": {"ah_spam": 0.9, "ad_caster": 0.85, "crit": 0.7, "ranged": 0.85},
    "祖安狂人": {"hp_tank": 1.0, "heal_shield": 0.7, "cc_engage": -0.3},
    "虚空恐惧": {"hp_tank": 1.0, "cc_engage": 0.7, "ult_weight": 0.8},
    "亡灵战神": {"hp_tank": 1.0, "cc_engage": 0.8},
    "腕豪": {"hp_tank": 0.9, "ad_caster": 0.7, "heal_shield": 0.5, "cc_engage": 0.7},
}


def build_hero_traits(hero: HeroInfo) -> Dict[str, float]:
    """根据核心出装 + 伤害占比 + 英雄特例推导英雄 14 维机制特征 (0.0 ~ 1.0)"""
    t: Dict[str, float] = {
        "on_hit": 0.0,
        "crit": 0.0,
        "ap_dot": 0.0,
        "ap_burst": 0.0,
        "ad_caster": 0.0,
        "ah_spam": 0.3,
        "hp_tank": 0.0,
        "cc_engage": 0.2,
        "heal_shield": 0.0,
        "ranged": 0.0,
        "ult_weight": 0.25,
        "summoner": 0.0,
        "channel": 0.0,
        "spin": 0.0,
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
    if any(k in items_str for k in ["心之钢", "狂徒铠甲", "霸王血铠", "兰顿之兆", "千变者贾修", "败魔"]):
        t["hp_tank"] = max(t["hp_tank"], 0.9)
        t["cc_engage"] = max(t["cc_engage"], 0.6)
    if any(k in items_str for k in ["基克的聚合", "班德尔音管"]):
        t["cc_engage"] = max(t["cc_engage"], 0.85)
        t["hp_tank"] = max(t["hp_tank"], 0.75)
    if any(k in items_str for k in ["月石再生器", "炽热香炉", "黎明核心", "歌之权冠", "米凯尔", "花晓之剑", "救赎"]):
        t["heal_shield"] = max(t["heal_shield"], 0.95)
        t["ah_spam"] = max(t["ah_spam"], 0.75)
        t["ranged"] = max(t["ranged"], 0.7)

    # 2. 由物法伤害比例兜底
    if hero.magic_ratio >= 0.7 and t["ap_burst"] == 0 and t["ap_dot"] == 0 and t["hp_tank"] < 0.7:
        t["ap_burst"] = 0.7
    if hero.phys_ratio >= 0.7 and t["crit"] == 0 and t["on_hit"] == 0 and t["ad_caster"] == 0:
        t["ad_caster"] = 0.7

    # 3. 应用特例微调
    overrides = HERO_SPECIAL_TRAITS.get(hero.name, {})
    for k, v in overrides.items():
        t[k] = v

    return t


# 海克斯与英雄机制的契合度规则:
# augment_name -> ({trait_key: weight}, 说明文案)
# weight 正值代表该机制英雄极度契合，负值代表严重不适配
AUGMENT_HERO_RULES: Dict[str, Tuple[Dict[str, float], str]] = {
    "双刀流": ({"on_hit": 20.0, "crit": 10.0, "ap_burst": -12.0, "hp_tank": -10.0}, "普攻/特效流神卡，攻速与特效触发翻倍"),
    "秘术冲拳": ({"on_hit": 18.0, "ah_spam": 8.0, "ap_burst": -10.0}, "高频普攻大幅缩减全技能冷却"),
    "火上浇油": ({"on_hit": 16.0, "ranged": 6.0, "ap_burst": -10.0}, "高频普攻无限叠灼烧"),
    "灵巧": ({"on_hit": 14.0, "crit": 10.0, "ap_burst": -12.0}, "巨额攻速加成契合普攻射手"),
    "三重射击": ({"on_hit": 15.0, "crit": 12.0, "ap_burst": -10.0}, "强化普攻爆发与特效频率"),
    "多重射击": ({"on_hit": 16.0, "crit": 13.0, "ranged": 6.0, "ap_burst": -12.0}, "多目标分裂打击契合射手"),
    "台风": ({"on_hit": 14.0, "crit": 10.0, "ranged": 5.0}, "分裂箭矢触发额外普攻特效"),
    "轻盈": ({"on_hit": 12.0, "crit": 8.0}, "高攻速转化移速拉扯"),
    "万用瞄准镜": ({"ranged": 11.0, "on_hit": 8.0, "crit": 8.0}, "攻击距离提升改善输出环境"),
    "更万用的瞄准镜": ({"ranged": 14.0, "on_hit": 10.0, "crit": 10.0}, "大幅增加射程，远程拉扯质变"),
    "最万用的瞄准镜": ({"ranged": 17.0, "on_hit": 12.0, "crit": 12.0}, "超远射程碾压，射手T0棱彩"),
    "珠光护手": ({"ap_burst": 18.0, "ap_dot": 14.0, "ad_caster": 12.0, "hp_tank": -8.0, "heal_shield": -12.0}, "技能可暴击，法师与技能爆发流上限神卡"),
    "珠光手镯": ({"ap_burst": 13.0, "ap_dot": 10.0, "ad_caster": 9.0, "heal_shield": -10.0}, "提供技能暴击能力"),
    "易损": ({"ap_dot": 18.0, "on_hit": 10.0, "crit": 8.0}, "装备与持续伤害可暴击，灼烧/特效流核心拼图"),
    "炼狱导管": ({"ap_dot": 20.0, "ah_spam": 10.0, "on_hit": -6.0}, "技能附带叠层灼烧并减基础技能CD，持续法师T0"),
    "魔法飞弹": ({"ap_dot": 16.0, "ranged": 10.0, "ap_burst": 10.0}, "远距离高频技能触发百分比最大生命飞弹"),
    "大法师": ({"ap_burst": 17.0, "ap_dot": 15.0, "ah_spam": 8.0, "ad_caster": -15.0, "crit": -15.0}, "高额法强与技能转化，纯AP核心棱彩"),
    "沃格勒特的巫师帽": ({"ap_burst": 18.0, "ap_dot": 14.0, "ad_caster": -16.0, "crit": -16.0}, "巨额法强帽加冕，AP后期天花板"),
    "超凡邪恶": ({"ap_dot": 16.0, "ah_spam": 12.0, "ap_burst": 10.0, "ad_caster": -15.0}, "高频技能命中无限叠加法强"),
    "巫师式思考": ({"ap_burst": 11.0, "ap_dot": 10.0, "heal_shield": 7.0, "ad_caster": -14.0}, "直接补充高额法术强度"),
    "尤里卡": ({"ap_burst": 15.0, "ap_dot": 16.0, "heal_shield": 12.0, "ad_caster": -14.0}, "法强转化为巨额技能急速"),
    "升级：无尽之刃": ({"crit": 18.0, "ap_burst": -12.0, "hp_tank": -12.0}, "暴击流核心强化，暴伤大幅跃升"),
    "关键暴击": ({"crit": 15.0, "on_hit": 6.0, "ap_burst": -8.0}, "直接补齐高额暴击率"),
    "暴击律动": ({"crit": 16.0, "on_hit": 8.0, "ap_burst": -12.0}, "暴击叠攻速，完美契合暴击射手"),
    "穿针引线": ({"ad_caster": 13.0, "ap_burst": 13.0, "crit": 8.0, "heal_shield": -10.0}, "双穿加成提升中期打坦与斩杀"),
    "巨人杀手": ({"on_hit": 13.0, "crit": 13.0, "ap_dot": 11.0}, "体型缩小移速加快，对大体型目标高额增伤"),
    "回归基本功": ({"ult_weight": -28.0, "ah_spam": 14.0, "ad_caster": 8.0, "ap_dot": 6.0}, "封印大招换取小技能极高增伤与急速（看英雄是否吃R）"),
    "终极刷新": ({"ult_weight": 20.0}, "每轮团战可连放两次大招，大招流神卡"),
    "终极唤醒": ({"ult_weight": 15.0, "ah_spam": 8.0}, "施放大招后刷新全基础技能"),
    "终极循环往复": ({"ult_weight": 14.0}, "大幅压缩大招冷却时间"),
    "终极不可阻挡": ({"ult_weight": 13.0, "channel": 10.0, "cc_engage": 8.0}, "开大招期间免控，防打断利器"),
    "奥术公理": ({"ult_weight": 15.0, "ap_burst": 8.0, "ad_caster": 8.0}, "强化大招伤害且参与击杀返还大招CD"),
    "歌利亚巨人": ({"hp_tank": 19.0, "ranged": -8.0}, "海量生命值与自适应力，重装前排核心棱彩"),
    "坦克引擎": ({"hp_tank": 18.0, "cc_engage": 8.0, "crit": -12.0}, "参与击杀无限叠体型与最大生命值"),
    "钢化你心": ({"hp_tank": 18.0, "cc_engage": 8.0, "crit": -14.0}, "心之钢层数翻倍加速，钢门必拿"),
    "狂徒豪气": ({"hp_tank": 16.0}, "脱战极速回满血量，乱斗续航神器"),
    "巨像的勇气": ({"cc_engage": 20.0, "hp_tank": 12.0, "crit": -14.0}, "定身硬控触发巨额最大生命护盾，硬辅开团T0"),
    "不动如山": ({"cc_engage": 15.0, "hp_tank": 12.0}, "硬控附带余震与双抗提升"),
    "高压锅": ({"hp_tank": 16.0, "cc_engage": 10.0, "ranged": -10.0}, "贴身持续造成最大生命百分比灼烧"),
    "升级：献祭": ({"hp_tank": 15.0, "cc_engage": 10.0, "ranged": -12.0}, "日炎灼烧强化并产金，贴脸坦克前期神卡"),
    "蛋白粉奶昔": ({"hp_tank": 16.0, "heal_shield": 10.0}, "双抗与生命转化高额治疗护盾强度"),
    "重量级打击手": ({"hp_tank": 15.0, "on_hit": 8.0}, "普攻附带自身最大生命值额外伤害"),
    "由心及物": ({"hp_tank": 12.0, "ah_spam": 8.0}, "法力值上限转化为额外最大生命值"),
    "全心为你": ({"heal_shield": 20.0, "crit": -14.0}, "大幅强化对队友的治疗与护盾量，软辅核心"),
    "风语者的祝福": ({"heal_shield": 20.0, "crit": -14.0}, "治疗护盾附带双抗加成，软辅T0棱彩"),
    "会心治疗": ({"heal_shield": 17.0, "hp_tank": 6.0}, "治疗与护盾可暴击，续航上限翻倍"),
    "急救用具": ({"heal_shield": 15.0}, "直接提升治疗与护盾强度"),
    "升级：花晓之剑": ({"heal_shield": 18.0, "on_hit": 6.0}, "普攻触发高额群体智能回血"),
    "死亡之环": ({"heal_shield": 19.0, "hp_tank": 8.0}, "溢出的高频治疗自动转化为对敌魔法伤害"),
    "无限循环往复": ({"ah_spam": 18.0, "ad_caster": 10.0, "ap_dot": 10.0, "heal_shield": 10.0}, "巨额技能急速，无限火力核心"),
    "循环往复": ({"ah_spam": 13.0, "ad_caster": 7.0, "ap_dot": 7.0, "heal_shield": 7.0}, "高性价比技能急速补充"),
    "面包和黄油": ({"ah_spam": 14.0, "ad_caster": 9.0, "ap_burst": 8.0}, "Q技能获得100技能急速，主Q英雄质变"),
    "面包和果酱": ({"ah_spam": 12.0, "heal_shield": 7.0}, "W技能获得100技能急速，W核心英雄质变"),
    "面包和奶酪": ({"ah_spam": 12.0, "cc_engage": 6.0}, "E技能获得100技能急速，E核心英雄质变"),
    "仆从大师": ({"summoner": 24.0, "crit": -12.0, "hp_tank": -8.0}, "召唤物生命、体型与伤害大幅强化"),
    "别停止引导": ({"channel": 22.0}, "引导施法期间大幅增伤减伤"),
    "旋转至胜": ({"spin": 24.0}, "旋转类技能伤害与急速大幅强化"),
    "转得我眩晕了": ({"spin": 20.0}, "专属强化旋转类技能输出"),
    "虚幻武器": ({"ap_dot": 13.0, "ah_spam": 10.0, "on_hit": 10.0}, "技能命中自动附带一次攻击特效触发"),
    "物法皆修": ({"on_hit": 14.0, "ad_caster": 10.0, "ap_burst": 10.0}, "普攻叠法强、技能叠攻击力，双修英雄T0"),
    "老练狙神": ({"ranged": 16.0, "ap_burst": 10.0, "ad_caster": 8.0, "hp_tank": -14.0}, "远距离非指向技能命中返还高额冷却"),
    "狙神飞星": ({"ranged": 14.0, "ap_burst": 8.0, "ad_caster": 8.0, "hp_tank": -12.0}, "远距离Poke附带范围流星追击"),
    "玻璃大炮": ({"ranged": 12.0, "crit": 10.0, "ap_burst": 10.0, "hp_tank": -24.0, "cc_engage": -16.0}, "牺牲生存换极致输出，仅适合后排长手"),
}


# 牌与牌之间的强联动规则表 (无序配对):
# (牌A, 牌B, 加分值, 联动机制说明)
SYNERGY_PAIRS: List[Tuple[str, str, float, str]] = [
    ("易损", "炼狱导管", 20.0, "神级联动：炼狱导管多段灼烧可触发易损暴击，融化全场"),
    ("易损", "高压锅", 18.0, "强力联动：高压锅百分比灼烧可全程触发暴击"),
    ("易损", "火上浇油", 17.0, "强力联动：普攻叠层灼烧可触发易损暴击"),
    ("易损", "升级：献祭", 15.0, "强力联动：献祭光环灼烧可暴击"),
    ("易损", "魔法飞弹", 15.0, "强力联动：飞弹百分比伤害可触发暴击"),
    ("易损", "死亡之环", 15.0, "强力联动：治疗转化的环绕伤害可暴击"),
    ("易损", "关键暴击", 14.0, "暴击率翻倍放大易损持续暴击期望"),
    ("易损", "升级：无尽之刃", 16.0, "无尽高额暴伤直接放大易损暴击倍率"),
    ("珠光护手", "升级：无尽之刃", 19.0, "核弹联动：技能暴击享受无尽巨额暴击伤害加成"),
    ("珠光护手", "关键暴击", 15.0, "直接拉满技能暴击触发率"),
    ("珠光护手", "易损", 15.0, "双暴击词条叠加，技能与装备伤害刀刀烈火"),
    ("珠光手镯", "升级：无尽之刃", 16.0, "技能暴击享受无尽暴伤放大"),
    ("珠光手镯", "关键暴击", 13.0, "补充暴击率稳定触发技能暴击"),
    ("双刀流", "秘术冲拳", 20.0, "神级联动：双刀额外一击完整触发冲拳减CD，实现无限技能"),
    ("双刀流", "火上浇油", 18.0, "双倍打击频率瞬间叠满灼烧层数"),
    ("双刀流", "灵巧", 14.0, "高额基础攻速经双刀流总攻速倍率二次放大"),
    ("双刀流", "台风", 15.0, "双刀高频普攻密集触发台风分裂箭"),
    ("双刀流", "三重射击", 15.0, "极速打出三环爆发伤害"),
    ("双刀流", "多重射击", 16.0, "高频弹幕覆盖全场"),
    ("双刀流", "重量级打击手", 16.0, "双刀高频触发最大生命附伤"),
    ("双刀流", "升级：花晓之剑", 16.0, "双刀高频普攻变成移动泉水"),
    ("秘术冲拳", "灵巧", 13.0, "高攻速加快冲拳刷新技能效率"),
    ("秘术冲拳", "虚幻武器", 18.0, "永动机联动：技能带普攻特效->触发冲拳减技能CD->无限循环"),
    ("虚幻武器", "火上浇油", 16.0, "每次技能命中都自动叠一层火上浇油灼烧"),
    ("虚幻武器", "重量级打击手", 14.0, "技能也能附带最大生命值普攻特效"),
    ("万用瞄准镜", "更万用的瞄准镜", 14.0, "射程双重叠加，八百里外安全点人"),
    ("更万用的瞄准镜", "最万用的瞄准镜", 16.0, "极限射程叠加，防御塔外无伤输出"),
    ("万用瞄准镜", "最万用的瞄准镜", 15.0, "射程双重叠加，输出环境质变"),
    ("会心治疗", "全心为你", 16.0, "高额护盾治疗再触发暴击，一口奶满"),
    ("会心治疗", "风语者的祝福", 16.0, "暴击奶盾配双抗光环，团队坦度质变"),
    ("会心治疗", "关键暴击", 14.0, "高暴击率直接提升暴击治疗触发概率"),
    ("会心治疗", "易损", 13.0, "共用暴击率收益，攻守兼备"),
    ("死亡之环", "全心为你", 18.0, "高额治疗量按比例转化为爆炸魔法伤害"),
    ("死亡之环", "会心治疗", 17.0, "暴击治疗瞬间打出成吨死亡之环伤害"),
    ("死亡之环", "升级：花晓之剑", 17.0, "每次普攻回血都自动炸一圈死亡之环"),
    ("死亡之环", "狂徒豪气", 14.0, "狂徒持续回血高频触发死亡之环"),
    ("死亡之环", "急救用具", 14.0, "治疗量放大同步提升死亡之环伤害"),
    ("钢化你心", "坦克引擎", 17.0, "双无限叠血引擎共振，后期万血巨兽"),
    ("钢化你心", "歌利亚巨人", 18.0, "心之钢叠血被歌利亚百分比生命二次放大"),
    ("坦克引擎", "歌利亚巨人", 17.0, "体型与百分比最大生命双重指数膨胀"),
    ("歌利亚巨人", "重量级打击手", 16.0, "万血面板直接转化为每次普攻数百点额外伤害"),
    ("钢化你心", "重量级打击手", 15.0, "心之钢高血量直接转化为高额普攻附伤"),
    ("歌利亚巨人", "狂徒豪气", 14.0, "超大血池配脱战秒回，团战永不回家"),
    ("歌利亚巨人", "巨像的勇气", 15.0, "最大生命值越高，硬控触发的护盾越厚"),
    ("歌利亚巨人", "高压锅", 15.0, "大体型加高最大生命，高压锅灼烧范围与伤害拉满"),
    ("大法师", "沃格勒特的巫师帽", 18.0, "双棱彩法强乘区叠加，轻松破千法强"),
    ("超凡邪恶", "沃格勒特的巫师帽", 17.0, "无限叠法强经巫师帽百分比倍增"),
    ("超凡邪恶", "炼狱导管", 16.0, "减CD高频丢技能极速叠满超凡邪恶法强"),
    ("尤里卡", "沃格勒特的巫师帽", 17.0, "超高法强经尤里卡转化为上百点技能急速"),
    ("尤里卡", "超凡邪恶", 16.0, "法强越叠越高->技能急速越高->叠法强更快正向飞轮"),
    ("尤里卡", "大法师", 15.0, "高法强同步转化为全技能急速"),
    ("老练狙神", "魔法飞弹", 16.0, "远距离无限刷新Poke技能，高频发射百分比飞弹"),
    ("老练狙神", "狙神飞星", 15.0, "远程连发技能连续召唤流星轰炸"),
    ("属性！", "属性叠属性！", 12.0, "全属性棱镜连抽，面板全面碾压"),
    ("属性叠属性！", "属性叠属性叠属性！", 14.0, "极致锻体流成型"),
]


# 牌与牌之间的机制冲突/陷阱表:
# (牌A, 牌B, 扣分值(负数), 冲突警示说明)
CONFLICT_PAIRS: List[Tuple[str, str, float, str]] = [
    ("回归基本功", "终极刷新", -40.0, "严重冲突：已选【回归基本功】封印大招，大招卡完全作废！"),
    ("回归基本功", "终极唤醒", -40.0, "严重冲突：大招已被封印，无法触发施放大招效果！"),
    ("回归基本功", "终极循环往复", -38.0, "严重冲突：大招已被封印，大招急速完全无效！"),
    ("回归基本功", "终极不可阻挡", -38.0, "严重冲突：大招已被封印，无法触发开大免控！"),
    ("回归基本功", "奥术公理", -36.0, "严重冲突：大招已被封印，大招强化完全作废！"),
    ("玻璃大炮", "歌利亚巨人", -24.0, "流派冲突：脆皮极致输出与重装叠血收益互相抵消"),
    ("玻璃大炮", "坦克引擎", -24.0, "流派冲突：玻璃大炮身板过脆难以站场叠前排层数"),
    ("玻璃大炮", "钢化你心", -24.0, "流派冲突：玻璃大炮不适合贴脸叠心之钢"),
    ("玻璃大炮", "高压锅", -22.0, "流派冲突：玻璃大炮无法贴身站场灼烧"),
    ("物理转魔法", "魔法转物理", -32.0, "转化冲突：双属性互转导致核心乘区混乱"),
    ("缩小引擎", "歌利亚巨人", -16.0, "体型方向相反，部分贴身光环/闪避定位冲突"),
]


def evaluate_augment_hero_fit(aug_name: str, traits: Dict[str, float]) -> Tuple[float, Optional[str]]:
    """计算单张海克斯与当前英雄机制画像的契合修正分 (-25 ~ +22) 及原因"""
    rule = AUGMENT_HERO_RULES.get(aug_name)
    if rule:
        weights, desc = rule
        delta = 0.0
        for tk, w in weights.items():
            val = traits.get(tk, 0.0)
            if tk == "ult_weight":
                # ult_weight 允许正负双向乘积（例如回归基本功 w=-28, 乌迪尔 ult_weight=-1 -> +28分；石头人 ult_weight=+1 -> -28分）
                delta += w * val
            else:
                if val > 0:
                    delta += w * val
        delta = max(-26.0, min(22.0, delta))
        if delta >= 7.0:
            return delta, f"契合英雄：{desc}"
        if delta <= -7.0:
            return delta, f"不适配当前英雄流派（{desc.split('，')[0]}）"
        return delta, None

    # 通用关键词兜底匹配（多标签独立累加，修复 elif 互斥导致复合机制卡漏判）
    delta = 0.0
    hit_reasons: List[str] = []
    if any(k in aug_name for k in ["瞄准镜", "射击", "攻速", "暴击", "无尽", "收集者"]):
        score = traits["crit"] * 10.0 + traits["on_hit"] * 8.0 - traits["ap_burst"] * 6.0 - traits["heal_shield"] * 8.0
        delta += score
        if score >= 7.0:
            hit_reasons.append("契合本英雄普攻/射手输出体系")
    if any(k in aug_name for k in ["巫师", "法力", "奥术", "咒语", "中娅", "风暴狂涌"]):
        score = max(traits["ap_burst"], traits["ap_dot"]) * 10.0 - traits["crit"] * 7.0
        delta += score
        if score >= 7.0:
            hit_reasons.append("契合本英雄法术技能体系")
    if any(k in aug_name for k in ["护盾", "治疗", "急救", "祝福", "黎明", "拯救"]):
        score = traits["heal_shield"] * 12.0 + traits["hp_tank"] * 4.0
        delta += score
        if score >= 7.0:
            hit_reasons.append("契合本英雄护盾/治疗增益机制")
    if any(k in aug_name for k in ["坦克", "装甲", "坚定", "山脉", "不破", "狂徒"]):
        score = traits["hp_tank"] * 11.0 + traits["cc_engage"] * 5.0 - traits["crit"] * 5.0
        delta += score
        if score >= 7.0:
            hit_reasons.append("契合本英雄前排承伤定位")
    if "终极" in aug_name:
        score = traits["ult_weight"] * 12.0
        delta += score
        if score <= -7.0:
            hit_reasons.append("本英雄大招收益低，终极系性价比差")

    reason = "；".join(hit_reasons[:2]) if hit_reasons else None
    return max(-18.0, min(16.0, delta)), reason


def evaluate_pair_synergy(candidate_name: str, selected_augments: List[str]) -> Tuple[float, List[str]]:
    """计算候选海克斯与本局已选海克斯的联动加分与互斥扣分"""
    if not selected_augments:
        return 0.0, []

    total_delta = 0.0
    notes: List[str] = []

    # 若候选卡本身已在已选列表中（防重复选或测试去重提示）
    if candidate_name in selected_augments:
        return -50.0, ["已在前序轮次拥有该海克斯"]

    for picked in selected_augments:
        # 1. 检查互斥冲突
        for a, b, pen, msg in CONFLICT_PAIRS:
            if (candidate_name == a and picked == b) or (candidate_name == b and picked == a):
                total_delta += pen
                notes.append(f"⚠ {msg}")

        # 2. 检查强联动
        for a, b, bonus, msg in SYNERGY_PAIRS:
            if (candidate_name == a and picked == b) or (candidate_name == b and picked == a):
                # 第一条最强联动全额计入，多条联动温和递减防溢出
                scale = 1.0 if total_delta < 12.0 else 0.6
                add = round(bonus * scale, 1)
                total_delta += add
                notes.append(f"⚡ 联动【{picked}】(+{add:.0f})：{msg}")

    return max(-45.0, min(28.0, total_delta)), notes
