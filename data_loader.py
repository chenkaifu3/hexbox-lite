# -*- coding: utf-8 -*-
"""
本地静态数据统一加载器
默认优先复用本机 D:\\HexBox\\data 与 D:\\HexBox\\models 下的离线基础包与开源 OCR 模型。
"""
from __future__ import annotations

import gzip
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from hex_score import (
    HEXSCORE_BASE,
    HEXSCORE_SLOPE,
    ItemHexScoreResult,
    TEAR_MERGED_DISPLAY_NAMES,
    calc_hex_score,
    calc_item_hex_score,
    calc_weighted_augment_hex_score,
    dedup_game_items_with_tear_merge,
    get_merged_item_display_name,
    is_completed_item,
    normalize_tear_item_id,
    wilson_lower_bound,
)


_APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
DEFAULT_HEXBOX_ROOT = (
    _APP_DIR
    if os.path.exists(os.path.join(_APP_DIR, "data", "hexdata_insights.json"))
    else r"D:\HexBox"
)
LOCAL_UPDATES_DIR = os.path.join(_APP_DIR, "data_updates")
PATCH_META_SEED_FILE = os.path.join(LOCAL_UPDATES_DIR, "patch_meta_seed.json.gz")


def _parse_patch_tuple(p: str) -> Tuple[int, ...]:
    parts = [x for x in str(p or "").strip().split(".") if x.isdigit()]
    return tuple(int(x) for x in parts) if len(parts) >= 2 else (0, 0)


def export_patch_meta_seed(
    cache_db,
    out_path: str = PATCH_META_SEED_FILE,
    region: str = "HN1",
    target_patch: str = "",
) -> Tuple[str, int, float]:
    """
    将当季最新补丁聚合表 patch_* 导出为极简 gzip 压缩种子 (约 0.5~1.0 MB)，
    供绿色便携包在新电脑开箱零采集即满血享有选英雄 / 成装 / 海克斯 / 双卡实采数据。
    返回 (patch, patch_games, size_mb)。
    """
    pack = cache_db.load_patch_meta_stats(region, target_patch=target_patch, min_patch_games=500)
    patch_lbl = str(pack.get("patch") or "")
    patch_games = int(pack.get("patch_games") or 0)
    if not patch_lbl or patch_games <= 0:
        return "", 0, 0.0

    # 将 tuple 键序列化为紧凑可还原结构
    pair_ser = [[a1, a2, int(w), int(g)] for (a1, a2), (w, g) in (pack.get("pair_agg") or {}).items()]
    hero_aug_ser = {}
    for hid, amap in (pack.get("hero_aug") or {}).items():
        hero_aug_ser[str(hid)] = {
            str(aid): {str(si): [int(w), int(g)] for si, (w, g) in smap.items()}
            for aid, smap in amap.items()
        }
    payload = {
        "patch": patch_lbl,
        "patch_games": patch_games,
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "hero_tot": {str(k): [int(v[0]), int(v[1])] for k, v in (pack.get("hero_tot") or {}).items()},
        "hero_items": {
            str(hid): {str(iid): [int(v[0]), int(v[1])] for iid, v in imap.items()}
            for hid, imap in (pack.get("hero_items") or {}).items()
        },
        "hero_aug": hero_aug_ser,
        "pair_agg": pair_ser,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(out_path, "wb", compresslevel=6) as f:
        f.write(raw_bytes)
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    return patch_lbl, patch_games, size_mb


def load_patch_meta_seed(seed_path: str = PATCH_META_SEED_FILE) -> Optional[dict]:
    """加载随便携包附带的精简离线补丁聚合种子 (patch_meta_seed.json.gz)"""
    if not seed_path or not os.path.exists(seed_path):
        return None
    try:
        with gzip.open(seed_path, "rb") as f:
            raw = json.loads(f.read().decode("utf-8"))
        if not isinstance(raw, dict) or not raw.get("patch"):
            return None
        hero_tot = {str(k): (int(v[0]), int(v[1])) for k, v in (raw.get("hero_tot") or {}).items()}
        hero_items = {
            str(hid): {str(iid): (int(v[0]), int(v[1])) for iid, v in imap.items()}
            for hid, imap in (raw.get("hero_items") or {}).items()
        }
        hero_aug = {}
        for hid, amap in (raw.get("hero_aug") or {}).items():
            hero_aug[str(hid)] = {
                str(aid): {int(si): (int(v[0]), int(v[1])) for si, v in smap.items()}
                for aid, smap in amap.items()
            }
        pair_agg = {}
        for row in raw.get("pair_agg") or []:
            if isinstance(row, list) and len(row) == 4:
                pair_agg[(str(row[0]), str(row[1]))] = (int(row[2]), int(row[3]))
        return {
            "patch": str(raw.get("patch") or ""),
            "patch_games": int(raw.get("patch_games") or 0),
            "hero_tot": hero_tot,
            "hero_items": hero_items,
            "hero_aug": hero_aug,
            "pair_agg": pair_agg,
            "from_seed": True,
        }
    except Exception:
        return None

# 常见英雄外号/简称 -> 官方称号补充映射，方便离线模拟搜索及跨接口对齐
HERO_NICKNAME_MAP: Dict[str, str] = {
    "艾希": "寒冰射手", "寒冰": "寒冰射手",
    "卢锡安": "圣枪游侠", "奥巴马": "圣枪游侠",
    "提莫": "迅捷斥候",
    "伊泽瑞尔": "探险家", "ez": "探险家", "EZ": "探险家",
    "厄运小姐": "赏金猎人", "女枪": "赏金猎人",
    "凯特琳": "皮城女警", "女警": "皮城女警",
    "卡莎": "虚空之女",
    "塔姆": "河流之王",
    "烬": "戏命师",
    "崔斯特": "卡牌大师", "卡牌": "卡牌大师",
    "卡尔萨斯": "死亡颂唱者", "死歌": "死亡颂唱者",
    "斯莫德": "炽炎雏龙", "小火龙": "炽炎雏龙",
    "亚索": "疾风剑豪",
    "格雷福斯": "法外狂徒", "男枪": "法外狂徒",
    "布兰德": "复仇焰魂", "火男": "复仇焰魂",
    "易": "无极剑圣", "剑圣": "无极剑圣",
    "普朗克": "海洋之灾", "船长": "海洋之灾",
    "奥瑞利安索尔": "铸星龙王", "龙王": "铸星龙王",
    "瑟提": "腕豪",
    "墨菲特": "熔岩巨兽", "石头人": "熔岩巨兽",
    "莫甘娜": "堕落天使",
    "萨科": "恶魔小丑", "小丑": "恶魔小丑",
    "瑞兹": "符文法师", "光头": "符文法师",
    "杰斯": "未来守护者",
    "永恩": "封魔剑魂",
    "特朗德尔": "巨魔之王", "巨魔": "巨魔之王",
    "赵信": "德邦总管",
    "薇恩": "暗夜猎手", "vn": "暗夜猎手", "VN": "暗夜猎手",
    "斯维因": "诺克萨斯统领", "乌鸦": "诺克萨斯统领",
    "德莱文": "荣耀行刑官",
    "赫卡里姆": "战争之影", "人马": "战争之影",
    "韦鲁斯": "惩戒之箭",
    "金克丝": "暴走萝莉",
    "嘉文四世": "德玛西亚皇子", "皇子": "德玛西亚皇子",
    "艾克": "时间刺客",
    "蒙多": "祖安狂人", "蒙多医生": "祖安狂人",
    "库奇": "英勇投弹手", "飞机": "英勇投弹手",
    "劫": "影流之主",
    "塞拉斯": "解脱者",
    "菲兹": "潮汐海灵", "小鱼人": "潮汐海灵",
    "赛娜": "涤魂圣枪",
    "图奇": "瘟疫之源", "老鼠": "瘟疫之源",
    "卡特琳娜": "不祥之刃", "卡特": "不祥之刃",
    "莉莉娅": "含羞蓓蕾",
    "茂凯": "扭曲树精", "大树": "扭曲树精",
    "凯隐": "影流之镰",
    "泰达米尔": "蛮族之王", "蛮王": "蛮族之王",
    "锤石": "魂锁典狱长",
    "菲奥娜": "无双剑姬", "剑姬": "无双剑姬",
    "奈德丽": "狂野女猎手", "豹女": "狂野女猎手",
    "科加斯": "虚空恐惧", "大虫子": "虚空恐惧",
    "李青": "盲僧", "瞎子": "盲僧",
    "德莱厄斯": "诺克萨斯之手", "诺手": "诺克萨斯之手",
    "布里茨": "蒸汽机器人", "机器人": "蒸汽机器人",
    "萨勒芬妮": "星籁歌姬",
    "弗拉基米尔": "猩红收割者", "吸血鬼": "猩红收割者",
    "沃利贝尔": "不灭狂雷", "狗熊": "不灭狂雷",
    "维迦": "邪恶小法师", "小法": "邪恶小法师",
    "泽拉斯": "远古巫灵",
    "崔丝塔娜": "麦林炮手", "小炮": "麦林炮手",
    "莫德凯撒": "铁铠冥魂", "铁男": "铁铠冥魂",
    "拉克丝": "光辉女郎", "光辉": "光辉女郎",
    "盖伦": "德玛西亚之力",
    "凯尔": "正义天使", "天使": "正义天使",
    "梅尔": "流光镜影",
    "亚托克斯": "暗裔剑魔", "剑魔": "暗裔剑魔",
    "潘森": "不屈之枪",
    "辛吉德": "炼金术士", "炼金": "炼金术士",
    "吉格斯": "爆破鬼才", "炸弹人": "爆破鬼才",
    "卡兹克": "虚空掠夺者", "螳螂": "虚空掠夺者",
    "雷恩加尔": "傲之追猎者", "狮子狗": "傲之追猎者",
    "贾克斯": "武器大师", "武器": "武器大师",
    "阿狸": "九尾妖狐", "狐狸": "九尾妖狐",
    "玛尔扎哈": "虚空先知", "蚂蚱": "虚空先知",
    "阿萝拉": "双界灵兔", "兔子": "双界灵兔",
    "兰博": "机械公敌",
    "孙悟空": "齐天大圣", "猴子": "齐天大圣",
    "辛德拉": "暗黑元首",
    "加里奥": "正义巨像",
    "维克托": "奥术先驱",
    "诺提勒斯": "深海泰坦", "泰坦": "深海泰坦",
    "阿利斯塔": "牛头酋长", "牛头": "牛头酋长",
    "派克": "血港鬼影",
    "芸阿娜": "不破之誓",
    "古拉加斯": "酒桶",
    "佛耶戈": "破败之王",
    "希维尔": "战争女神", "轮子妈": "战争女神",
    "内瑟斯": "沙漠死神", "狗头": "沙漠死神",
    "维克兹": "虚空之眼", "大眼": "虚空之眼",
    "泰隆": "刀锋之影", "男刀": "刀锋之影",
    "赛恩": "亡灵战神", "塞恩": "亡灵战神",
    "卑尔维斯": "虚空女皇",
    "乌迪尔": "兽灵行者",
    "婕拉": "荆棘之兴",
    "格温": "灵罗娃娃",
    "基兰": "时光守护者", "时光": "时光守护者",
    "蕾欧娜": "曙光女神", "日女": "曙光女神",
    "娑娜": "琴瑟仙女", "琴女": "琴瑟仙女",
    "莎弥拉": "沙漠玫瑰",
    "彗": "异画师",
    "安蓓萨": "铁血狼母",
    "克格莫": "深渊巨口", "大嘴": "深渊巨口",
    "霞": "逆羽",
    "慎": "暮光之眼",
    "阿木木": "殇之木乃伊", "木木": "殇之木乃伊",
    "雷克顿": "荒漠屠夫", "鳄鱼": "荒漠屠夫",
    "奥恩": "山隐之焰",
    "希瓦娜": "龙血武姬", "龙女": "龙血武姬",
    "厄斐琉斯": "残月之肃", "月男": "残月之肃",
    "艾瑞莉娅": "刀锋舞者", "刀妹": "刀锋舞者",
    "魔腾": "永恒梦魇", "梦魇": "永恒梦魇",
    "纳尔": "迷失之牙",
    "奥莉安娜": "发条魔灵", "发条": "发条魔灵",
    "费德提克": "远古恐惧", "稻草人": "远古恐惧",
    "索拉卡": "众星之子", "奶妈": "众星之子",
    "纳亚菲利": "百裂冥犬",
    "阿卡丽": "离群之刺",
    "卡尔玛": "天启者", "扇子妈": "天启者",
    "蔚": "皮城执法官",
    "千珏": "永猎双子",
    "俄洛伊": "海兽祭司",
    "波比": "圣锤之毅",
    "亚恒": "不落魔锋",
    "芮尔": "镕铁少女",
    "奇亚娜": "元素女皇",
    "黛安娜": "皎月女神", "皎月": "皎月女神",
    "黑默丁格": "大发明家", "大头": "大发明家",
    "卡萨丁": "虚空行者",
    "乐芙兰": "诡术妖姬", "妖姬": "诡术妖姬",
    "悠米": "魔法猫咪", "猫咪": "魔法猫咪",
    "厄加特": "无畏战车", "螃蟹": "无畏战车",
    "塔莉垭": "岩雀",
    "锐雯": "放逐之刃",
    "阿克尚": "影哨",
    "瑟庄妮": "北地之怒", "猪妹": "北地之怒",
    "丽桑卓": "冰霜女巫", "冰女": "冰霜女巫",
    "佐伊": "暮光星灵",
    "阿兹尔": "沙漠皇帝", "沙皇": "沙漠皇帝",
    "卡蜜尔": "青钢影",
    "妮蔻": "万花通灵",
    "贝蕾亚": "狂厄蔷薇",
    "努努": "雪原双子",
    "斯卡纳": "上古领主", "蝎子": "上古领主",
    "沃尔夫": "祖安怒兽", "沃里克": "祖安怒兽", "狼人": "祖安怒兽",
    "卡莉丝塔": "复仇之矛", "滑板鞋": "复仇之矛",
    "安妮": "黑暗之女",
    "艾尼维亚": "冰晶凤凰", "冰鸟": "冰晶凤凰",
    "薇古丝": "愁云使者",
    "凯南": "狂暴之心",
    "迦娜": "风暴之怒", "风女": "风暴之怒",
    "奎桑提": "纳祖芒荣耀",
    "卡西奥佩娅": "魔蛇之拥", "蛇女": "魔蛇之拥",
    "布隆": "弗雷尔卓德之心",
    "奎因": "德玛西亚之翼",
    "米利欧": "明烛",
    "泽丽": "祖安花火",
    "烈娜塔": "炼金男爵",
    "奥拉夫": "狂战士",
    "娜美": "唤潮鲛姬",
    "拉莫斯": "披甲龙龟", "龙龟": "披甲龙龟",
    "扎克": "生化魔人",
    "璐璐": "仙灵女巫",
    "伊莉丝": "蜘蛛女皇", "蜘蛛": "蜘蛛女皇",
    "尼菈": "不羁之悦",
    "塔里克": "瓦洛兰之盾", "宝石": "瓦洛兰之盾",
    "洛": "幻翎",
    "伊芙琳": "痛苦之拥", "寡妇": "痛苦之拥",
    "巴德": "星界游神",
    "克烈": "暴怒骑士",
    "雷克塞": "虚空遁地兽", "挖掘机": "虚空遁地兽",
    "艾翁": "翠神",
    "约里克": "牧魂人", "掘墓": "牧魂人",
}


# 统一三档样本门槛：不足 837 为低样本(仅观察)，837–3,346 为中样本(可推荐)，>= 3,347 为高置信
SAMPLE_MIN_RECOMMEND = 837
SAMPLE_HIGH_CONF = 3347


def classify_sample_tier(games: int) -> Tuple[str, bool, bool]:
    """返回 (样本档位文案, 是否可进入推荐, 是否高置信)"""
    g = int(games or 0)
    if g <= 0:
        return "未标场次", True, False
    if g < SAMPLE_MIN_RECOMMEND:
        return "低样本(仅观察)", False, False
    if g <= SAMPLE_HIGH_CONF - 1:
        return "中样本", True, False
    return "高置信", True, True


@dataclass
class AugmentInfo:
    id: str
    name: str
    rarity: str  # "白银" | "黄金" | "棱彩"
    tier: int    # 1 ~ 5 (1最强，5最弱)
    games: int = 0
    wins: int = 0
    wilson_wr_low: float = 0.0
    hex_score: float = 55.0
    sample_tier: str = "未标场次"
    can_recommend: bool = True
    is_high_conf: bool = False


@dataclass
class HeroInfo:
    id: str
    name: str          # 官方称号，如 "寒冰射手"
    win_rate: float
    pick_rate: float
    tier_grade: str = "T3"       # "T0" ~ "T5"
    strength_score: float = 65.0 # 0 ~ 100 综合强度评分（Wilson 95% 下界 HexScore）
    wilson_wr_low: float = 0.50
    dpm: float = 2000.0
    phys_ratio: float = 0.5
    magic_ratio: float = 0.5
    games: int = 0
    wins: int = 0
    sample_tier: str = "未标场次"
    can_recommend: bool = True
    is_high_conf: bool = False
    data_source: str = "16.23 静态"
    starter_items: List[str] = field(default_factory=list)
    core_items: List[str] = field(default_factory=list)
    core_item_ids: List[str] = field(default_factory=list)


def calc_hero_tier_and_score(
    win_rate: float,
    pick_rate: float,
    games: int = 0,
    wins: int = 0,
) -> Tuple[str, float, float]:
    """
    统一 HexScore 标尺（与海克斯、装备同尺：基准 65.0 / 斜率 4.2）：
    - 有真实场次时采用经验贝叶斯保守胜率相对 50% 基准计算，防小样本虚高且不误伤千场中样本；
    - 返回 (tier_grade, hex_score, conservative_wr)。
    """
    if games > 0:
        w_cnt = wins if wins > 0 else int(round(win_rate * games))
        base_hs, p_cons, _lift = calc_hex_score(w_cnt, games, 0.50)
        eff_wr = p_cons
        score = round(max(15.0, min(99.5, base_hs + min(2.0, pick_rate * 10.0))), 1)
    else:
        p_cons = win_rate
        eff_wr = win_rate
        raw_score = HEXSCORE_BASE + (win_rate - 0.50) * 100.0 * HEXSCORE_SLOPE + min(2.0, pick_rate * 10.0)
        score = round(max(15.0, min(99.5, raw_score)), 1)

    if eff_wr >= 0.535 or score >= 82.0:
        grade = "T0"
    elif eff_wr >= 0.515 or score >= 73.5:
        grade = "T1"
    elif eff_wr >= 0.497 or score >= 64.5:
        grade = "T2"
    elif eff_wr >= 0.478 or score >= 56.0:
        grade = "T3"
    elif eff_wr >= 0.458 or score >= 47.0:
        grade = "T4"
    else:
        grade = "T5"
    return grade, score, round(p_cons, 4)


class HexDataStore:
    """统一管理英雄、海克斯、阶段偏移、阵容克制、表现分位与分辨率预设"""

    def __init__(self, hexbox_root: str = DEFAULT_HEXBOX_ROOT):
        self.root = hexbox_root
        self.data_dir = os.path.join(hexbox_root, "data")
        self.models_dir = os.path.join(hexbox_root, "models")

        self.heroes_by_id: Dict[str, HeroInfo] = {}
        self.heroes_by_name: Dict[str, HeroInfo] = {}
        self.augments_by_name: Dict[str, AugmentInfo] = {}
        self.augments_by_id: Dict[str, AugmentInfo] = {}
        self.augment_aliases: Dict[str, str] = {}
        # (augment_name, stage) -> shift (-0.25 ~ +0.35) & shiftVar
        self.stage_shifts: Dict[Tuple[str, int], float] = {}
        self.stage_shift_vars: Dict[Tuple[str, int], float] = {}
        # hero_id -> {aug_name: {'physical': delta, 'magic': delta}}
        self.hero_matchup_deltas: Dict[str, Dict[str, Dict[str, float]]] = {}
        # hero_id -> {aug_name: paired_games}（源自 augment_matchup_v1 真实搭配场次）
        self.hero_aug_matchup_games: Dict[str, Dict[str, int]] = {}
        # 本地对局聚合出的英雄装备 HexScore 排行（女神泪三系合并 + 65/35）
        self.local_hero_item_stats: Dict[str, List[ItemHexScoreResult]] = {}
        # 本地 SGP 对局增量聚合出的国服真实「英雄×海克斯×轮次」与双卡组合统计
        # hero_id -> {aug_name: {"total": (w, g), "slots": {1: (w,g), ...}, "hero_base_wr": float}}
        self.local_hero_aug_stats: Dict[str, Dict[str, dict]] = {}
        # (aug_name_a, aug_name_b) (有序) -> (wins, games)
        self.local_aug_pair_stats: Dict[Tuple[str, str], Tuple[int, int]] = {}
        self.local_aug_agg_games: int = 0
        self.active_meta_patch: str = ""
        self.active_meta_games: int = 0
        self.live_heroes_count: int = 0
        # hero_id -> {'damage': [19 quantiles], 'taken': [...], 'heal': [...]}
        self.benchmarks: Dict[str, Dict[str, List[float]]] = {}
        self.item_names: Dict[str, str] = {}
        self.item_prices: Dict[str, int] = {}
        self.extra_augment_id_names: Dict[str, str] = {}
        self.presets: List[dict] = []
        self.game_version: str = ""
        self.last_sync_time: str = ""

        self._load_all()

    def _read_json(self, filename: str):
        path = os.path.join(self.data_dir, filename)
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _load_all(self) -> None:
        insights = self._read_json("hexdata_insights.json")
        champions = self._read_json("champions.json")
        augments = self._read_json("augments.json")
        aliases = self._read_json("augment_aliases.json")
        stage_val = self._read_json("augment_stage_value_v1.json")
        matchup = self._read_json("augment_matchup_v1.json")
        formula_items = self._read_json("hero_formula_items.json")
        benchmarks = self._read_json("hero_postgame_benchmarks_v1.json")
        self.item_names = {str(k): str(v) for k, v in self._read_json("item_names.json").items()}
        self.item_prices = {}
        prices_path = os.path.join(self.data_dir, "item_prices_v1.json")
        if os.path.exists(prices_path):
            try:
                raw_pr = self._read_json("item_prices_v1.json")
                if isinstance(raw_pr, dict):
                    src_map = raw_pr.get("prices") if isinstance(raw_pr.get("prices"), dict) else raw_pr
                    for k, v in src_map.items():
                        if isinstance(v, (int, float)):
                            self.item_prices[str(k)] = int(v)
                        elif isinstance(v, dict) and v.get("total") is not None:
                            self.item_prices[str(k)] = int(v["total"])
            except Exception:
                pass
        self.presets = self._read_json("augment_presets.json")

        # 1. 构建英雄基础表
        champ_stats = {c["hero"]: c for c in champions}
        hero_damage = matchup.get("heroDamage", {})

        for h in insights.get("heroes", []):
            hid = str(h["id"])
            hname = h["name"]
            st = champ_stats.get(hname, {})
            dmg = hero_damage.get(hid, {})
            wr = float(st.get("win_rate", 0.50))
            pr = float(st.get("pick_rate", 0.05))
            g_cnt = int(st.get("games") or 0)
            w_cnt = int(st.get("wins") or 0)
            s_tier, can_rec, hi_conf = classify_sample_tier(g_cnt)
            t_grade, s_score, w_low = calc_hero_tier_and_score(wr, pr, games=g_cnt, wins=w_cnt)
            info = HeroInfo(
                id=hid,
                name=hname,
                win_rate=wr,
                pick_rate=pr,
                tier_grade=t_grade,
                strength_score=s_score,
                wilson_wr_low=w_low,
                dpm=float(dmg.get("damagePerMinute", 2100.0)),
                phys_ratio=float(dmg.get("physical", 0.45)),
                magic_ratio=float(dmg.get("magic", 0.45)),
                games=g_cnt,
                wins=w_cnt,
                sample_tier=s_tier,
                can_recommend=can_rec,
                is_high_conf=hi_conf,
            )
            self.heroes_by_id[hid] = info
            self.heroes_by_name[hname] = info

        # 填充公式出装（自动对女神泪三系做同一合成路线合并去重）
        for item_entry in formula_items.get("items", []):
            hid = str(item_entry.get("heroId", ""))
            if hid in self.heroes_by_id:
                hero = self.heroes_by_id[hid]
                hero.starter_items = [x["name"] for x in item_entry.get("starterItems", [])]
                merged_ids: List[str] = []
                merged_names: List[str] = []
                seen_ids = set()
                for x in item_entry.get("coreItems", []):
                    nid = normalize_tear_item_id(x.get("id", ""))
                    if not nid or nid in seen_ids:
                        continue
                    seen_ids.add(nid)
                    merged_ids.append(nid)
                    merged_names.append(get_merged_item_display_name(nid, str(x.get("name", ""))))
                hero.core_items = merged_names
                hero.core_item_ids = merged_ids

        # 2. 构建海克斯表
        aug_id_map = {a["name"]: str(a["id"]) for a in insights.get("augments", [])}
        for idx, a in enumerate(augments):
            name = a["augment_name"]
            aid = aug_id_map.get(name, f"local_{idx}")
            ag_cnt = int(a.get("games") or 0)
            aw_cnt = int(a.get("wins") or 0)
            as_tier, a_can_rec, a_hi_conf = classify_sample_tier(ag_cnt)
            a_hs, a_wlow, _ = calc_hex_score(aw_cnt, ag_cnt, 0.50) if ag_cnt > 0 else (55.0, 0.0, 0.0)
            info = AugmentInfo(
                id=aid,
                name=name,
                rarity=a.get("rarity", "黄金"),
                tier=int(a.get("tier", 3)),
                games=ag_cnt,
                wins=aw_cnt,
                wilson_wr_low=a_wlow,
                hex_score=a_hs,
                sample_tier=as_tier,
                can_recommend=a_can_rec,
                is_high_conf=a_hi_conf,
            )
            self.augments_by_name[name] = info
            self.augments_by_id[aid] = info

        # 3. 别名映射
        for alias_key, targets in aliases.items():
            if targets and isinstance(targets, list):
                canonical = targets[0]
                if canonical in self.augments_by_name:
                    self.augment_aliases[alias_key.strip().lower()] = canonical
        for name in self.augments_by_name:
            self.augment_aliases[name.lower()] = name

        # 4. 阶段胜率偏移与方差（用于分轮次保守收缩）
        for row in stage_val.get("rows", []):
            key = (row["name"], int(row["stage"]))
            self.stage_shifts[key] = float(row["shift"])
            if "shiftVar" in row and row["shiftVar"] is not None:
                self.stage_shift_vars[key] = float(row["shiftVar"])

        # 5. 英雄针对敌方物法阵容的海克斯胜率差与实际搭配场次
        for hid, hdata in matchup.get("heroes", {}).items():
            aug_dict: Dict[str, Dict[str, float]] = {}
            games_dict: Dict[str, int] = {}
            for _aid, adata in hdata.get("augments", {}).items():
                aname = adata.get("name", "").replace("任务：", "")
                entry: Dict[str, float] = {}
                paired_g = 0
                if "physical" in adata and isinstance(adata["physical"], list):
                    entry["physical"] = float(adata["physical"][0])
                    if len(adata["physical"]) >= 2:
                        paired_g += int(adata["physical"][1] or 0)
                if "magic" in adata and isinstance(adata["magic"], list):
                    entry["magic"] = float(adata["magic"][0])
                    if len(adata["magic"]) >= 2:
                        paired_g += int(adata["magic"][1] or 0)
                if aname and entry:
                    aug_dict[aname] = entry
                    if paired_g > 0:
                        games_dict[aname] = paired_g
            self.hero_matchup_deltas[str(hid)] = aug_dict
            self.hero_aug_matchup_games[str(hid)] = games_dict

        # 6. 英雄局后表现分位基准
        for hid, bdata in benchmarks.get("heroes", {}).items():
            self.benchmarks[str(hid)] = {
                "damage": [float(x) for x in bdata.get("damage", [])],
                "taken": [float(x) for x in bdata.get("taken", [])],
                "heal": [float(x) for x in bdata.get("heal", [])],
            }

        # 7. 叠加本地版本增量更新与自定义热更新口子
        self._apply_local_overrides()

    def _apply_override_payload(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        ver = str(payload.get("game_version") or "").strip()
        if ver:
            self.game_version = ver
        ts = str(payload.get("synced_at") or "").strip()
        if ts:
            self.last_sync_time = ts

        for ch in payload.get("champions") or []:
            if not isinstance(ch, dict):
                continue
            hid = str(ch.get("id") or "").strip()
            name = str(ch.get("name") or "").strip()
            title = str(ch.get("title") or "").strip()
            if not hid:
                continue
            if hid in self.heroes_by_id:
                hero = self.heroes_by_id[hid]
                if "games" in ch or "wins" in ch:
                    hero.games = int(ch.get("games", hero.games) or 0)
                    hero.wins = int(ch.get("wins", hero.wins) or 0)
                    hero.sample_tier, hero.can_recommend, hero.is_high_conf = classify_sample_tier(hero.games)
                if "win_rate" in ch or "pick_rate" in ch or "games" in ch or "wins" in ch:
                    hero.win_rate = float(ch.get("win_rate", hero.win_rate))
                    hero.pick_rate = float(ch.get("pick_rate", hero.pick_rate))
                    hero.tier_grade, hero.strength_score, hero.wilson_wr_low = calc_hero_tier_and_score(
                        hero.win_rate, hero.pick_rate, games=hero.games, wins=hero.wins
                    )
            else:
                disp_name = name or title or f"英雄#{hid}"
                wr = float(ch.get("win_rate", 0.50))
                pr = float(ch.get("pick_rate", 0.02))
                g_cnt = int(ch.get("games") or 0)
                w_cnt = int(ch.get("wins") or 0)
                s_tier, can_rec, hi_conf = classify_sample_tier(g_cnt)
                tg, sc, wl = calc_hero_tier_and_score(wr, pr, games=g_cnt, wins=w_cnt)
                hero = HeroInfo(
                    id=hid,
                    name=disp_name,
                    win_rate=wr,
                    pick_rate=pr,
                    tier_grade=tg,
                    strength_score=sc,
                    wilson_wr_low=wl,
                    games=g_cnt,
                    wins=w_cnt,
                    sample_tier=s_tier,
                    can_recommend=can_rec,
                    is_high_conf=hi_conf,
                )
                self.heroes_by_id[hid] = hero
                self.heroes_by_name[disp_name] = hero
                if title and title not in self.heroes_by_name:
                    self.heroes_by_name[title] = hero

        for iid, iname in (payload.get("items") or {}).items():
            sid = str(iid).strip()
            snm = str(iname).strip()
            if sid and snm:
                self.item_names[sid] = snm

        aug_rarities = payload.get("augment_rarities") or {}
        for aid, aname in (payload.get("augments") or {}).items():
            sid = str(aid).strip()
            snm = str(aname).strip()
            if not sid or not snm:
                continue
            self.extra_augment_id_names[sid] = snm
            rar = str(aug_rarities.get(sid) or "黄金")
            if sid not in self.augments_by_id:
                info = AugmentInfo(id=sid, name=snm, rarity=rar, tier=3)
                self.augments_by_id[sid] = info
                if snm not in self.augments_by_name:
                    self.augments_by_name[snm] = info
            elif rar in ("白银", "黄金", "棱彩") and self.augments_by_id[sid].rarity == "黄金":
                self.augments_by_id[sid].rarity = rar
            self.augment_aliases.setdefault(snm.lower(), snm)

    def _apply_local_overrides(self) -> None:
        if not os.path.isdir(LOCAL_UPDATES_DIR):
            return
        for fname in ("client_sync_override.json", "custom_overrides.json"):
            fpath = os.path.join(LOCAL_UPDATES_DIR, fname)
            if not os.path.exists(fpath):
                continue
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    self._apply_override_payload(json.load(f))
            except Exception:
                continue

    def reload_all(self) -> None:
        """热重载静态基础包与本地增量更新覆写文件"""
        self.heroes_by_id.clear()
        self.heroes_by_name.clear()
        self.augments_by_name.clear()
        self.augments_by_id.clear()
        self.augment_aliases.clear()
        self.stage_shifts.clear()
        self.stage_shift_vars.clear()
        self.hero_matchup_deltas.clear()
        self.hero_aug_matchup_games.clear()
        self.benchmarks.clear()
        self.item_names.clear()
        self.extra_augment_id_names.clear()
        self.presets.clear()
        self._load_all()

    def aggregate_local_item_rankings(self, cache_db, region: str = "HN1") -> int:
        """
        基于持久化增量聚合表 hero_item_agg_v1 毫秒级计算各英雄的 65/35 成装 HexScore 排行：
        - 若存在尚未聚合的历史详单，采用 fetchmany(300) 流式一次性迁移，彻底消除全表 fetchall() OOM 峰值；
        - 仅纳入成装（排除鞋子/散件/消耗品）且按场次加权中位数作基准，杜绝速败局散件拉低中位数虚抬成装分。
        """
        if not cache_db:
            return 0
        reg = (region or "HN1").upper()
        try:
            cache_db.backfill_hero_item_agg_streaming(reg, item_prices=self.item_prices, batch_size=300)
            hero_tot, hero_items = cache_db.load_hero_item_agg(reg)
        except Exception:
            return 0

        out: Dict[str, List[ItemHexScoreResult]] = {}
        total_games = 0
        for hid, imap in hero_items.items():
            h_wins, h_games = hero_tot.get(hid, (0, 0))
            if h_games <= 0:
                continue
            total_games += h_games
            hero_base = h_wins / float(h_games)
            # 仅统计成装，并记录 (保守胜率, 场次) 用于加权中位数基准
            completed_entries = [
                (iid, w, n) for iid, (w, n) in imap.items()
                if n >= 3 and is_completed_item(iid, item_prices=self.item_prices)
            ]
            peer_weighted = [
                (wilson_lower_bound(w, n), float(n))
                for _iid, w, n in completed_entries
                if n >= 5
            ]
            ranked: List[ItemHexScoreResult] = []
            for iid, w, n in completed_entries:
                disp = get_merged_item_display_name(iid, self.get_item_name(iid))
                res = calc_item_hex_score(
                    item_id=iid,
                    display_name=disp,
                    item_wins=w,
                    item_games=n,
                    hero_total_wins=h_wins,
                    hero_total_games=h_games,
                    hero_all_item_wilson_lows=peer_weighted,
                )
                ranked.append(res)
            ranked.sort(key=lambda r: (1 if r.can_recommend else 0, r.hex_score, r.games), reverse=True)
            if ranked:
                out[hid] = ranked

        self.local_hero_item_stats = out
        return total_games

    def aggregate_local_augment_rankings(self, cache_db, region: str = "HN1") -> int:
        """
        基于持久化增量聚合表 hero_aug_agg_v1 / aug_pair_agg_v1 毫秒级加载国服真实海克斯胜率：
        - 首次流式回填 game_details_v2 历史详单（fetchmany 300 零内存峰值），此后爬虫每采新局自动累加；
        - 按实际搭配场次加权反哺 augments_by_name 的全局 games/wins/HexScore（彻底解决 augments.json games=0）；
        - 起步期保护（全库未满 150,000 局前，仅对达标 >=837 场的卡写全局 games，避免冷启动误将强卡一票否决为低样本）。
        """
        if not cache_db:
            return 0
        reg = (region or "HN1").upper()
        try:
            cache_db.backfill_hero_aug_agg_streaming(reg, batch_size=300)
            agg_games_cnt, hero_aug_raw, pair_raw = cache_db.load_hero_aug_agg(reg)
        except Exception:
            return 0

        self.local_aug_agg_games = int(agg_games_cnt)
        hero_aug_out: Dict[str, Dict[str, dict]] = {}
        # aug_name -> [(wins_c, games_c, hero_base_wr_c), ...] 用于按实际搭配场次加权求全服海克斯排行
        global_aug_records: Dict[str, List[Tuple[int, int, float]]] = {}

        for hid, aug_map in hero_aug_raw.items():
            hero = self.heroes_by_id.get(hid)
            h_base_wr = float(hero.win_rate) if hero else 0.50
            h_dict: Dict[str, dict] = {}
            for aid, slot_map in aug_map.items():
                aname = self.get_augment_name_by_id(aid)
                if not aname or aname.startswith("海克斯#"):
                    continue
                tot_w = sum(v[0] for v in slot_map.values())
                tot_g = sum(v[1] for v in slot_map.values())
                if tot_g <= 0:
                    continue
                h_dict[aname] = {
                    "total": (tot_w, tot_g),
                    "slots": dict(slot_map),
                    "hero_base_wr": h_base_wr,
                }
                global_aug_records.setdefault(aname, []).append((tot_w, tot_g, h_base_wr))
            if h_dict:
                hero_aug_out[hid] = h_dict

        # 反哺全局海克斯样本与 Wilson95 HexScore（全库满 15 万局后全面启用三档冷门拦截，此前仅对 >=837 场卡生效防冷启动误杀）
        pool_mature = agg_games_cnt >= 150_000
        for aname, recs in global_aug_records.items():
            info = self.augments_by_name.get(aname)
            if not info:
                continue
            tot_w = sum(r[0] for r in recs)
            tot_g = sum(r[1] for r in recs)
            if tot_g >= SAMPLE_MIN_RECOMMEND or pool_mature:
                hs_val, w_low, _lift, _n = calc_weighted_augment_hex_score(recs)
                s_tier, can_rec, hi_conf = classify_sample_tier(tot_g)
                info.games = tot_g
                info.wins = tot_w
                info.wilson_wr_low = w_low
                info.hex_score = hs_val
                info.sample_tier = s_tier
                info.can_recommend = can_rec
                info.is_high_conf = hi_conf

        pair_out: Dict[Tuple[str, str], Tuple[int, int]] = {}
        for (a1, a2), (pw, pg) in pair_raw.items():
            n1 = self.get_augment_name_by_id(a1)
            n2 = self.get_augment_name_by_id(a2)
            if not n1 or not n2 or n1.startswith("海克斯#") or n2.startswith("海克斯#") or n1 == n2:
                continue
            pk = (n1, n2) if n1 < n2 else (n2, n1)
            prev = pair_out.get(pk)
            if prev is None:
                pair_out[pk] = (pw, pg)
            else:
                pair_out[pk] = (prev[0] + pw, prev[1] + pg)

        self.local_hero_aug_stats = hero_aug_out
        self.local_aug_pair_stats = pair_out
        return agg_games_cnt

    def refresh_local_meta_rankings(self, cache_db, region: str = "HN1") -> dict:
        """
        三合一版本感知实时聚合加载（选英雄 + 推荐成装 + 选海克斯）：
        - 优先读取当前国服补丁主版本号 (如 16.24) 的纯净分桶统计，未来大更自动开新桶不混老补丁；
        - 选英雄：某英雄在当前补丁本地实采达标 >=837 场时自动切换为本机艾欧尼亚实时胜率/选率/HexScore；
          未满 837 场的老英雄平滑沿用静态先验，新英雄只要有场次即标低样本展示；
        - 成装 65/35 与海克斯（英雄×轮次×双卡）同步切至当前补丁桶。
        """
        if not cache_db:
            pack = load_patch_meta_seed()
            if not pack:
                return {"patch": "", "patch_games": 0, "heroes_live": 0, "augs_qualified": 0, "pairs": 0}
        else:
            reg = (region or "HN1").upper()
            try:
                cache_db.backfill_hero_item_agg_streaming(reg, item_prices=self.item_prices, batch_size=300)
                cache_db.backfill_hero_aug_agg_streaming(reg, batch_size=300)
                pack = cache_db.load_patch_meta_stats(reg, target_patch=self.game_version, min_patch_games=500)
            except Exception:
                pack = {"patch": "", "patch_games": 0, "hero_tot": {}, "hero_items": {}, "hero_aug": {}, "pair_agg": {}}

            # 若存在便携包自带的精简补丁聚合种子 (patch_meta_seed.json.gz)，在本地未采集或样本较少时自动接管；
            # 一旦本地采出更新的补丁或更多场次，自动以本地 SQLite 为准。
            seed_pack = load_patch_meta_seed()
            if seed_pack and int(seed_pack.get("patch_games") or 0) > 0:
                db_p = str(pack.get("patch") or "")
                db_g = int(pack.get("patch_games") or 0)
                sd_p = str(seed_pack.get("patch") or "")
                sd_g = int(seed_pack.get("patch_games") or 0)
                use_seed = False
                if not db_p:
                    use_seed = True
                elif _parse_patch_tuple(sd_p) > _parse_patch_tuple(db_p):
                    use_seed = True
                elif sd_p == db_p and sd_g > db_g:
                    use_seed = True
                if use_seed:
                    pack = seed_pack

        patch_lbl = str(pack.get("patch") or "")
        patch_games = int(pack.get("patch_games") or 0)
        hero_tot = pack.get("hero_tot") or {}
        hero_items = pack.get("hero_items") or {}
        hero_aug_raw = pack.get("hero_aug") or {}
        pair_raw = pack.get("pair_agg") or {}

        self.active_meta_patch = patch_lbl
        self.active_meta_games = patch_games
        self.local_aug_agg_games = patch_games

        # 1) 选英雄自动接管（达标 >=837 场切当前补丁国服实采，新英雄直接标低样本展示）
        tot_hero_picks = sum(v[1] for v in hero_tot.values())
        denom_games = max(1, patch_games, tot_hero_picks // 10)
        live_heroes_cnt = 0
        src_tag = f"{patch_lbl} 实采" if patch_lbl else "本地实采"
        for hid, (hw, hg) in hero_tot.items():
            hero = self.heroes_by_id.get(str(hid))
            if not hero or hg <= 0:
                continue
            is_new_hero_no_static = hero.games <= 0
            if hg >= SAMPLE_MIN_RECOMMEND or is_new_hero_no_static:
                wr = hw / float(hg)
                pr = min(1.0, hg / float(denom_games))
                s_tier, can_rec, hi_conf = classify_sample_tier(hg)
                tg, sc, wl = calc_hero_tier_and_score(wr, pr, games=hg, wins=hw)
                hero.win_rate = wr
                hero.pick_rate = pr
                hero.games = int(hg)
                hero.wins = int(hw)
                hero.sample_tier = s_tier
                hero.can_recommend = can_rec
                hero.is_high_conf = hi_conf
                hero.tier_grade = tg
                hero.strength_score = sc
                hero.wilson_wr_low = wl
                hero.data_source = src_tag
                if hg >= SAMPLE_MIN_RECOMMEND:
                    live_heroes_cnt += 1
        self.live_heroes_count = live_heroes_cnt

        # 2) 成装 65/35 HexScore 排行
        item_out: Dict[str, List[ItemHexScoreResult]] = {}
        for hid, imap in hero_items.items():
            h_wins, h_games = hero_tot.get(hid, (0, 0))
            if h_games <= 0:
                continue
            completed_entries = [
                (iid, w, n) for iid, (w, n) in imap.items()
                if n >= 3 and is_completed_item(iid, item_prices=self.item_prices)
            ]
            peer_weighted = [
                (wilson_lower_bound(w, n), float(n))
                for _iid, w, n in completed_entries
                if n >= 5
            ]
            ranked: List[ItemHexScoreResult] = []
            for iid, w, n in completed_entries:
                disp = get_merged_item_display_name(iid, self.get_item_name(iid))
                res = calc_item_hex_score(
                    item_id=iid, display_name=disp, item_wins=w, item_games=n,
                    hero_total_wins=h_wins, hero_total_games=h_games,
                    hero_all_item_wilson_lows=peer_weighted,
                )
                ranked.append(res)
            ranked.sort(key=lambda r: (1 if r.can_recommend else 0, r.hex_score, r.games), reverse=True)
            if ranked:
                item_out[hid] = ranked
        self.local_hero_item_stats = item_out

        # 3) 海克斯（英雄×轮次×双卡）胜率反哺
        hero_aug_out: Dict[str, Dict[str, dict]] = {}
        global_aug_records: Dict[str, List[Tuple[int, int, float]]] = {}
        for hid, aug_map in hero_aug_raw.items():
            hero = self.heroes_by_id.get(hid)
            h_base_wr = float(hero.win_rate) if hero else 0.50
            h_dict: Dict[str, dict] = {}
            for aid, slot_map in aug_map.items():
                aname = self.get_augment_name_by_id(aid)
                if not aname or aname.startswith("海克斯#"):
                    continue
                tot_w = sum(v[0] for v in slot_map.values())
                tot_g = sum(v[1] for v in slot_map.values())
                if tot_g <= 0:
                    continue
                h_dict[aname] = {"total": (tot_w, tot_g), "slots": dict(slot_map), "hero_base_wr": h_base_wr}
                global_aug_records.setdefault(aname, []).append((tot_w, tot_g, h_base_wr))
            if h_dict:
                hero_aug_out[hid] = h_dict

        pool_mature = patch_games >= 150_000
        augs_qualified = 0
        for aname, recs in global_aug_records.items():
            info = self.augments_by_name.get(aname)
            if not info:
                continue
            tot_w = sum(r[0] for r in recs)
            tot_g = sum(r[1] for r in recs)
            if tot_g >= SAMPLE_MIN_RECOMMEND:
                augs_qualified += 1
            if tot_g >= SAMPLE_MIN_RECOMMEND or pool_mature:
                hs_val, w_low, _lift, _n = calc_weighted_augment_hex_score(recs)
                s_tier, can_rec, hi_conf = classify_sample_tier(tot_g)
                info.games = tot_g
                info.wins = tot_w
                info.wilson_wr_low = w_low
                info.hex_score = hs_val
                info.sample_tier = s_tier
                info.can_recommend = can_rec
                info.is_high_conf = hi_conf

        pair_out: Dict[Tuple[str, str], Tuple[int, int]] = {}
        for (a1, a2), (pw, pg) in pair_raw.items():
            n1 = self.get_augment_name_by_id(a1)
            n2 = self.get_augment_name_by_id(a2)
            if not n1 or not n2 or n1.startswith("海克斯#") or n2.startswith("海克斯#") or n1 == n2:
                continue
            pk = (n1, n2) if n1 < n2 else (n2, n1)
            prev = pair_out.get(pk)
            pair_out[pk] = (pw, pg) if prev is None else (prev[0] + pw, prev[1] + pg)

        self.local_hero_aug_stats = hero_aug_out
        self.local_aug_pair_stats = pair_out
        return {
            "patch": patch_lbl,
            "patch_games": patch_games,
            "heroes_live": live_heroes_cnt,
            "augs_qualified": augs_qualified,
            "pairs": len(pair_out),
        }

    def get_hero_recommended_items(self, hero_id: str, limit: int = 4) -> List[Tuple[str, str, str]]:
        """
        返回英雄推荐出装列表: [(item_id, display_name, badge_note), ...]
        - 优先使用满足样本门槛 (>=837场) 的本地 65/35 装备 HexScore 排行；
        - 否则回退到女神泪合并去重后的公式核心出装。
        """
        hid = str(hero_id or "").strip()
        local_list = self.local_hero_item_stats.get(hid) or []
        qualified = [r for r in local_list if r.can_recommend]
        if len(qualified) >= 2:
            return [
                (r.item_id, r.display_name, f"HexScore {r.hex_score:.0f}")
                for r in qualified[:limit]
            ]
        hero = self.heroes_by_id.get(hid)
        if not hero:
            return []
        res: List[Tuple[str, str, str]] = []
        for idx, iid in enumerate(hero.core_item_ids[:limit]):
            nm = hero.core_items[idx] if idx < len(hero.core_items) else self.get_item_name(iid)
            note = "女神泪合并" if iid in TEAR_MERGED_DISPLAY_NAMES else "核心"
            res.append((iid, nm, note))
        return res

    def sync_from_lcu(self, lcu, silent_if_unchanged: bool = False) -> Tuple[bool, str]:
        """
        从运行中的客户端同步最新版本号、英雄、装备与海克斯符文至
        data_updates/client_sync_override.json 并热重载生效。
        当 silent_if_unchanged=True 时，若版本号一致且本地同步文件距今不足 24 小时则静默跳过。
        """
        if not lcu or not lcu.discover():
            return False, "未检测到运行中的英雄联盟客户端"
        out_path = os.path.join(LOCAL_UPDATES_DIR, "client_sync_override.json")
        if silent_if_unchanged and os.path.exists(out_path) and self.game_version:
            try:
                raw_ver = lcu.get_json("/lol-patch/v1/game-version")
                cur_ver = str(raw_ver).strip() if isinstance(raw_ver, str) else ""
                age_sec = datetime.now().timestamp() - os.path.getmtime(out_path)
                if cur_ver and cur_ver == self.game_version and 0 <= age_sec < 24 * 3600:
                    return False, ""
            except Exception:
                pass
        assets = lcu.fetch_client_version_and_assets()
        if not assets or (
            not assets.get("champions")
            and not assets.get("items")
            and not assets.get("augments")
            and not assets.get("game_version")
        ):
            return False, "未能读取到客户端静态资产接口"
        assets["synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        os.makedirs(LOCAL_UPDATES_DIR, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(assets, f, ensure_ascii=False, indent=2)
        self.reload_all()
        from cache_store import normalize_patch_version
        short_v = normalize_patch_version(self.game_version) or self.game_version or "最新"
        msg = (
            f"已同步 v{short_v} "
            f"(英雄{len(assets.get('champions') or [])}·装备{len(assets.get('items') or {})}·海克斯{len(assets.get('augments') or {})})"
        )
        return True, msg

    def resolve_hero(self, query: str | int) -> Optional[HeroInfo]:
        """支持通过英雄 ID、官方称号、常见俗称/本名查找英雄"""
        if query is None:
            return None
        s = str(query).strip()
        if not s:
            return None
        if s in self.heroes_by_id:
            return self.heroes_by_id[s]
        if s in self.heroes_by_name:
            return self.heroes_by_name[s]
        mapped = HERO_NICKNAME_MAP.get(s) or HERO_NICKNAME_MAP.get(s.lower())
        if mapped and mapped in self.heroes_by_name:
            return self.heroes_by_name[mapped]
        # 包含匹配（例如 LCU 返回 "寒冰射手 艾希"）
        for hname, hinfo in self.heroes_by_name.items():
            if hname in s or s in hname:
                return hinfo
        for nick, canonical in HERO_NICKNAME_MAP.items():
            if len(nick) >= 2 and nick in s and canonical in self.heroes_by_name:
                return self.heroes_by_name[canonical]
        return None

    def get_benchmark_percentile(self, hero_id: str, metric: str, value_per_min: float) -> float:
        """根据英雄 P5~P95 19 个分位点做连续线性插值，消除 5 分阶梯跳变 (返回 2.5 ~ 98.5)"""
        b = self.benchmarks.get(str(hero_id), {}).get(metric)
        if not b:
            return 50.0
        v = float(value_per_min)
        n = len(b)
        if v <= b[0]:
            if b[0] > 1e-6:
                return max(2.5, 5.0 * max(0.0, v / b[0]))
            return 5.0
        for idx in range(1, n):
            hi = b[idx]
            if v <= hi:
                lo = b[idx - 1]
                p_lo = float(idx * 5)
                if hi > lo + 1e-9:
                    frac = (v - lo) / (hi - lo)
                    return round(p_lo + frac * 5.0, 2)
                return p_lo + 2.5
        # 超越 P95 后按末段步长平滑上延至最高 98.5
        if n >= 2 and b[-1] > b[-2] + 1e-9:
            extra = (v - b[-1]) / (b[-1] - b[-2]) * 5.0
            return round(min(98.5, 95.0 + max(0.0, extra)), 2)
        return 97.5

    def get_item_name(self, item_id: str | int) -> str:
        sid = str(item_id or "").strip()
        if not sid or sid == "0":
            return ""
        return self.item_names.get(sid, f"装备#{sid}")

    def get_augment_name_by_id(self, aug_id: str | int) -> str:
        sid = str(aug_id or "").strip()
        if not sid or sid == "0":
            return ""
        if sid in self.augments_by_id:
            return self.augments_by_id[sid].name
        if sid in self.extra_augment_id_names:
            return self.extra_augment_id_names[sid]
        return f"海克斯#{sid}"

    def register_extra_augments(self, mapping: Dict[str, str]) -> None:
        self.extra_augment_id_names.update(mapping)
