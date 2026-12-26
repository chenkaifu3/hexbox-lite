# -*- coding: utf-8 -*-
"""
四维联动选牌打分引擎 (reco_engine.py)
综合评估：
1. 全局海克斯梯度基础分 (Tier 1 ~ 5) + 英雄机制契合度修正
2. 当前选牌轮次阶段修正 (Stage 1 ~ 4 发育/即战力偏移)
3. 敌方 5 人阵容伤害结构与前排坦度针对修正 (Matchup Shift)
4. 与本局已选海克斯的流派强联动及冲突互斥修正 (Synergy / Conflict)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from data_loader import (
    AugmentInfo,
    HeroInfo,
    HexDataStore,
    SAMPLE_HIGH_CONF,
    SAMPLE_MIN_RECOMMEND,
    classify_sample_tier,
)
import math
from hex_score import (
    BUILD_STYLE_LABELS,
    HIGH_HEAL_HERO_NAMES,
    calc_hex_score,
    calc_item_hex_score,
    calc_stage_shift_conservative,
    classify_build_style,
    dedup_game_items_with_tear_merge,
    get_item_exclusion_groups,
    get_item_style_scores,
    get_merged_item_display_name,
    is_completed_item,
    is_shop_purchasable_item,
    normalize_tear_item_id,
    wilson_lower_bound,
)
from public_data_sync import wilson_upper_bound
from synergy_rules import (
    build_hero_traits,
    evaluate_augment_hero_fit,
    evaluate_hard_mechanical_veto,
    evaluate_pair_synergy,
    infer_live_hero_traits,
    is_hero_tank,
)


# 基础梯度分映射 (tier 1最强 -> 5最弱)
TIER_BASE_SCORES: Dict[int, float] = {
    1: 79.0,
    2: 72.0,
    3: 65.0,
    4: 58.0,
    5: 50.0,
}


# 敌方阵容针对物理因果门控集合（仅用于校验实测克制表 patch_hero_matchup_item_v1 的因果合法性，绝不硬塞拍脑袋底分）
_COUNTER_HEAL_ITEMS: set = {"3165", "3033", "6609", "3075"}  # 莫雷洛秘典 / 凡性的提醒 / 炼金链锯剑 / 反甲
_COUNTER_TANK_ITEMS: set = {
    "3036", "3033", "6694", "3071", "3302", "3153",  # 多米尼克 / 凡性 / 赛瑞尔达 / 黑切 / 界弓 / 破败
    "6653", "3135", "3137", "8010", "4633", "2503",  # 大面具 / 法穿棒 / 蜕生 / 放血者 / 裂隙 / 黯炎火炬
}

# 极端冷门跨流派无实采数据时的通用同流派核心兜底（绝不回退塞入对立流派装备）
_GENERIC_STYLE_FALLBACK_ITEMS: Dict[str, Tuple[str, ...]] = {
    "SUP": ("6617", "4005", "6616", "3504", "6620", "6621"),
    "TANK": ("3084", "3083", "6664", "2502", "2504", "3110"),
    "AP": ("6655", "2503", "6653", "4645", "3118", "3089"),
    "AD": ("6676", "3031", "3032", "6672", "3078", "3153"),
}


@dataclass
class ItemRecommendation:
    item_id: str
    display_name: str
    score: float
    raw_win_rate: float = 0.50
    games: int = 0
    pick_rate: float = 0.0
    is_low_sample: bool = False
    style_code: str = ""
    style_tag: str = ""
    reason: str = ""
    is_aug_bound: bool = False


# 零例外海克斯字面直接升级/绑定成装映射（仅收录官方机制明确点名某件具体成装的符文）
_AUG_DIRECT_ITEM_BINDINGS: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "钢化你心": (("3084",), "TANK"),
    "升级：无尽之刃": (("3031",), "AD"),
    "升级：收集者": (("6676",), "AD"),
    "升级：狂妄": (("6697",), "AD"),
    "升级：死亡之舞": (("6333",), "AD"),
    "升级：破败": (("3153",), "AD"),
    "升级：中娅": (("3157",), "AP"),
    "升级：中娅沙漏": (("3157",), "AP"),
    "升级：献祭": (("3068", "6664"), "TANK"),
    "升级：米凯尔": (("3222",), "SUP"),
    "升级：米凯尔的祝福": (("3222",), "SUP"),
    "升级：炽热香炉": (("3504",), "SUP"),
}


@dataclass
class CardEvaluation:
    slot_index: int              # 0=左卡, 1=中卡, 2=右卡
    augment_name: str
    rarity: str                  # 白银 / 黄金 / 棱彩
    base_tier: int               # 原始全局梯度 1~5
    final_score: float           # 0 ~ 100 综合得分
    grade: str                   # "T0 必拿" | "T1 强推" | "T2 可选" | "T3 凑合" | "陷阱慎选" | "低样本(仅观察)"
    is_best: bool = False
    augment_id: str = ""
    base_score: float = 65.0
    hex_score: float = 55.0
    wilson_wr_low: Optional[float] = None
    vs_base_lift: Optional[float] = None
    hero_delta: float = 0.0
    stage_delta: float = 0.0
    matchup_delta: float = 0.0
    synergy_delta: float = 0.0
    build_style_tag: str = ""
    hero_aug_games: int = 0
    games: int = 0
    sample_tier: str = ""
    is_low_sample: bool = False
    is_high_conf: bool = False
    reasons: List[str] = field(default_factory=list)


def _logit(p: float) -> float:
    pc = max(1e-4, min(1.0 - 1e-4, float(p)))
    return math.log(pc / (1.0 - pc))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(40.0, x))
        return 1.0 / (1.0 + z)
    z = math.exp(max(-40.0, x))
    return z / (1.0 + z)


class AugmentRecoEngine:
    def __init__(self, store: HexDataStore):
        self.store = store
        self._hero_archetype_cache: Dict[str, str] = {}
        self._archetype_cache_size: int = -1
        # 低秩加权矩阵分解 (Weighted Ridge ALS) 协同过滤隐因子缓存
        self._latent_fp: Tuple[Any, ...] = (-1, -1, "", -1)
        self._latent_hero_idx: Dict[str, int] = {}
        self._latent_aug_idx: Dict[str, int] = {}
        self._latent_U: Any = None
        self._latent_V: Any = None

    def _ensure_latent_model(self) -> None:
        """
        第一性原理协同过滤：在「公开先验 + 本地国服实测」合并矩阵上拟合低秩加权 Ridge ALS。
        对残差协同 r_{h,a} = (WR_{h,a} - WR_h) - (WR_a - 0.50) 按 sqrt(min(n, 1500)) 加权分解，
        自动为全部 173×235 中稀疏/未见格子生成跨英雄泛化的隐因子协同先验，替代人工拍脑袋写规则。
        """
        pub_all = getattr(self.store, "public_hero_aug_priors", None) or {}
        loc_all = getattr(self.store, "local_hero_aug_stats", None) or {}
        cur_patch = str(getattr(self.store, "active_meta_patch", "") or "")
        cur_games = max(
            int(getattr(self.store, "local_aug_agg_games", 0) or 0),
            int(getattr(self.store, "active_meta_games", 0) or 0),
        )
        fp = (len(pub_all), len(loc_all), cur_patch, cur_games)
        if fp == self._latent_fp:
            return
        self._latent_fp = fp
        self._latent_hero_idx.clear()
        self._latent_aug_idx.clear()
        self._latent_U = None
        self._latent_V = None

        # 合并公开先验 (0.7 权) + 本地实测 (1.0 权) 观测单元格
        obs: Dict[Tuple[str, str], Tuple[float, float, float]] = {}  # (hid, aug) -> (w_wins, w_games, w_exp)
        for hid, amap in pub_all.items():
            if not isinstance(amap, dict):
                continue
            for aname, rec in amap.items():
                if not isinstance(rec, dict):
                    continue
                g = int(rec.get("games") or 0)
                if g < 15:
                    continue
                w = int(rec.get("wins") or 0)
                hb = float(rec.get("hero_base_wr") or 0.50)
                obs[(str(hid), str(aname))] = (0.7 * w, 0.7 * g, 0.7 * g * hb)

        for hid, amap in loc_all.items():
            if not isinstance(amap, dict):
                continue
            for aname, rec in amap.items():
                if not isinstance(rec, dict):
                    continue
                tw, tg = rec.get("total", (0, 0))
                g = int(tg or 0)
                if g < 15:
                    continue
                w = int(tw or 0)
                hb = float(rec.get("hero_base_wr") or 0.50)
                key = (str(hid), str(aname))
                prev = obs.get(key)
                if prev is None:
                    obs[key] = (float(w), float(g), float(g) * hb)
                else:
                    obs[key] = (prev[0] + w, prev[1] + g, prev[2] + g * hb)

        if len(obs) < 30:
            return
        heroes = sorted({k[0] for k in obs})
        augs = sorted({k[1] for k in obs})
        n_h, n_a = len(heroes), len(augs)
        if n_h < 5 or n_a < 5:
            return

        try:
            import numpy as np
        except Exception:
            return

        h_idx = {h: i for i, h in enumerate(heroes)}
        a_idx = {a: j for j, a in enumerate(augs)}

        # 计算每张海克斯在合并矩阵中的全局平均相对胜率，用于扣除主效应只分解交互残差
        aug_lift_num = np.zeros(n_a, dtype=np.float64)
        aug_lift_den = np.zeros(n_a, dtype=np.float64)
        triples: List[Tuple[int, int, float, float]] = []
        for (hid, aname), (ww, wg, wexp) in obs.items():
            if wg <= 0:
                continue
            hi = h_idx[hid]
            ai = a_idx[aname]
            raw_lift = (ww - wexp) / wg
            wt = math.sqrt(min(wg, 1500.0))
            aug_lift_num[ai] += wt * raw_lift
            aug_lift_den[ai] += wt
            triples.append((hi, ai, raw_lift, wt))

        aug_mean = np.where(aug_lift_den > 0, aug_lift_num / np.maximum(1e-9, aug_lift_den), 0.0)
        by_h: List[List[Tuple[int, float, float]]] = [[] for _ in range(n_h)]
        by_a: List[List[Tuple[int, float, float]]] = [[] for _ in range(n_a)]
        for hi, ai, raw_lift, wt in triples:
            res = max(-0.15, min(0.15, raw_lift - float(aug_mean[ai])))
            by_h[hi].append((ai, res, wt))
            by_a[ai].append((hi, res, wt))

        rank = min(8, n_h - 1, n_a - 1)
        if rank < 2:
            return
        rng = np.random.default_rng(202604)
        U = rng.normal(0.0, 0.05, size=(n_h, rank))
        V = rng.normal(0.0, 0.05, size=(n_a, rank))
        reg = 3.0 * np.eye(rank, dtype=np.float64)

        for _ in range(12):
            for hi in range(n_h):
                rows_h = by_h[hi]
                if not rows_h:
                    continue
                js = np.fromiter((x[0] for x in rows_h), dtype=np.int32, count=len(rows_h))
                rs = np.fromiter((x[1] for x in rows_h), dtype=np.float64, count=len(rows_h))
                ws = np.fromiter((x[2] for x in rows_h), dtype=np.float64, count=len(rows_h))
                Vs = V[js]
                A_mat = (Vs * ws[:, None]).T @ Vs + reg
                b_vec = (Vs * (ws * rs)[:, None]).sum(axis=0)
                U[hi] = np.linalg.solve(A_mat, b_vec)
            for ai in range(n_a):
                rows_a = by_a[ai]
                if not rows_a:
                    continue
                hs = np.fromiter((x[0] for x in rows_a), dtype=np.int32, count=len(rows_a))
                rs = np.fromiter((x[1] for x in rows_a), dtype=np.float64, count=len(rows_a))
                ws = np.fromiter((x[2] for x in rows_a), dtype=np.float64, count=len(rows_a))
                Us = U[hs]
                A_mat = (Us * ws[:, None]).T @ Us + reg
                b_vec = (Us * (ws * rs)[:, None]).sum(axis=0)
                V[ai] = np.linalg.solve(A_mat, b_vec)

        self._latent_hero_idx = h_idx
        self._latent_aug_idx = a_idx
        self._latent_U = U
        self._latent_V = V

    def predict_latent_synergy(self, hero_id: str, aug_name: str) -> Optional[float]:
        """返回加权 ALS 预测的交互残差胜率偏移（小数，如 +0.03 表示 +3% 额外协同）。"""
        self._ensure_latent_model()
        if self._latent_U is None or self._latent_V is None:
            return None
        hi = self._latent_hero_idx.get(str(hero_id))
        ai = self._latent_aug_idx.get(str(aug_name))
        if hi is None or ai is None:
            return None
        val = float(self._latent_U[hi] @ self._latent_V[ai])
        return max(-0.08, min(0.08, val))

    @staticmethod
    def _classify_hero_archetype(traits: Dict[str, float]) -> str:
        """统一归入 6 大职业原型 (support/tank/marksman/assassin/mage/fighter)，与数据库原型双卡分桶 100% 同名对齐。"""
        if traits.get("heal_shield", 0.0) >= 0.65 and traits.get("hp_tank", 0.0) < 0.70:
            return "support"
        if traits.get("hp_tank", 0.0) >= 0.75:
            return "tank"
        if max(traits.get("on_hit", 0.0), traits.get("crit", 0.0)) >= 0.70 and traits.get("ranged", 0.0) >= 0.60:
            return "marksman"
        if traits.get("ad_caster", 0.0) >= 0.70 and traits.get("ranged", 0.0) <= 0.35 and traits.get("hp_tank", 0.0) < 0.55:
            return "assassin"
        if max(traits.get("ap_burst", 0.0), traits.get("ap_dot", 0.0)) >= 0.65:
            return "mage"
        return "fighter"

    def _get_hero_archetype(self, hero_id: str) -> str:
        heroes_map = getattr(self.store, "heroes_by_id", {}) or {}
        if len(heroes_map) != self._archetype_cache_size:
            self._hero_archetype_cache.clear()
            self._archetype_cache_size = len(heroes_map)
        cached = self._hero_archetype_cache.get(hero_id)
        if cached is not None:
            return cached
        valid_roles = {"tank", "mage", "marksman", "fighter", "assassin", "support"}
        pub_meta = (getattr(self.store, "public_hero_meta", {}) or {}).get(hero_id)
        if isinstance(pub_meta, dict):
            roles = [str(r).strip().lower() for r in (pub_meta.get("roles") or [])]
            if roles and roles[0] in valid_roles:
                arch = roles[0]
                self._hero_archetype_cache[hero_id] = arch
                return arch
        h = heroes_map.get(hero_id)
        arch = self._classify_hero_archetype(build_hero_traits(h)) if h else "fighter"
        self._hero_archetype_cache[hero_id] = arch
        return arch

    def _calc_archetype_aug_prior(
        self, aug_name: str, aug_id: str, archetype: str, exclude_hero_id: str
    ) -> Optional[Tuple[float, float, float, int]]:
        """聚合本地同原型其他英雄使用该海克斯的实测表现，作为第2层层次贝叶斯先验。"""
        all_local = getattr(self.store, "local_hero_aug_stats", None)
        if not all_local:
            return None
        arch_wins = 0
        arch_games = 0
        arch_exp_wins = 0.0
        for hid, aug_map in all_local.items():
            if hid == exclude_hero_id or not isinstance(aug_map, dict):
                continue
            rec = aug_map.get(aug_name) or (aug_map.get(aug_id) if aug_id else None)
            if not isinstance(rec, dict):
                continue
            if self._get_hero_archetype(hid) != archetype:
                continue
            ow, og = rec.get("total", (0, 0))
            og_i = int(og or 0)
            if og_i <= 0:
                continue
            arch_wins += int(ow or 0)
            arch_games += og_i
            ob = float(rec.get("hero_base_wr") or 0.50)
            arch_exp_wins += og_i * ob
        if arch_games < 40:
            return None
        arch_base_wr = arch_exp_wins / float(arch_games)
        a_hs, a_wlow, a_lift = calc_hex_score(arch_wins, arch_games, arch_base_wr)
        return a_hs, a_wlow, a_lift, arch_games

    def analyze_enemy_comp(self, enemy_heroes: List[HeroInfo]) -> Dict[str, float]:
        """分析敌方阵容总伤害结构（物理占比、法伤占比、重装坦克数量）"""
        if not enemy_heroes:
            return {"phys_share": 0.48, "magic_share": 0.48, "tank_count": 1.0}

        total_dpm = 0.0
        phys_dpm = 0.0
        magic_dpm = 0.0
        tank_count = 0.0

        pub_meta_all = getattr(self.store, "public_hero_meta", {}) or {}
        for h in enemy_heroes:
            w = max(1000.0, h.dpm)
            total_dpm += w
            phys_dpm += w * h.phys_ratio
            magic_dpm += w * h.magic_ratio
            if is_hero_tank(h, pub_meta_all.get(h.id)):
                tank_count += 1.0

        return {
            "phys_share": phys_dpm / total_dpm if total_dpm > 0 else 0.48,
            "magic_share": magic_dpm / total_dpm if total_dpm > 0 else 0.48,
            "tank_count": tank_count,
        }

    def _calc_matchup_delta(
        self,
        aug_name: str,
        my_hero: Optional[HeroInfo],
        enemy_comp: Dict[str, float],
        has_enemies: bool,
        hero_aug_wr: Optional[float] = None,
    ) -> Tuple[float, Optional[str]]:
        if not has_enemies or not my_hero:
            return 0.0, None

        phys_share = enemy_comp["phys_share"]
        magic_share = enemy_comp["magic_share"]
        tank_count = float(enemy_comp.get("tank_count", 0.0) or 0.0)
        delta = 0.0
        reason = None

        # 1) 优先使用本机自采的实测敌方阵容克制表 patch_hero_matchup_aug_v1 (支持高物伤/高法伤/多前排>=2坦)
        live_mu = (getattr(self.store, "local_hero_matchup_aug", None) or {}).get(my_hero.id, {}).get(aug_name, {})
        used_live_phys_magic = False
        if live_mu and hero_aug_wr is not None:
            best_abs = 0.0
            checks: List[Tuple[bool, str, str]] = [
                (phys_share >= 0.60, "phys", f"敌方物理偏高({phys_share:.0%})"),
                (magic_share >= 0.60, "magic", f"敌方法伤偏高({magic_share:.0%})"),
                (tank_count >= 2.0, "tank", f"敌方多前排({int(round(tank_count))}坦)"),
            ]
            for cond, tag, lbl in checks:
                if not cond or tag not in live_mu:
                    continue
                mw, mg = live_mu[tag]
                if mg < 20:
                    continue
                raw_d = (float(mw) / float(mg)) - float(hero_aug_wr)
                shrunk_d = raw_d * (float(mg) / (float(mg) + 120.0))
                d_val = max(-7.0, min(8.0, shrunk_d * 220.0))
                delta += d_val
                if tag in ("phys", "magic"):
                    used_live_phys_magic = True
                if abs(d_val) >= 1.5 and abs(d_val) > best_abs:
                    best_abs = abs(d_val)
                    reason = f"{lbl}，实测克制 {'+' if d_val > 0 else ''}{d_val:.1f} ({mg}场)"

        # 2) 本地尚未积累足够物/法克制样本时，平滑回退静态 augment_matchup_v1 小表
        if not used_live_phys_magic:
            h_deltas = self.store.hero_matchup_deltas.get(my_hero.id, {}).get(aug_name, {})
            m_games = int(self.store.hero_aug_matchup_games.get(my_hero.id, {}).get(aug_name, 0) or 0)
            m_shrink = (m_games / (m_games + 400.0)) if m_games > 0 else 0.75
            if phys_share >= 0.60 and "physical" in h_deltas:
                d = h_deltas["physical"] * 220.0 * m_shrink
                delta += d
                if abs(d) >= 1.5 and not reason:
                    reason = f"敌方物理偏高({phys_share:.0%})，克制修正 {'+' if d > 0 else ''}{d:.1f}"
            elif magic_share >= 0.60 and "magic" in h_deltas:
                d = h_deltas["magic"] * 220.0 * m_shrink
                delta += d
                if abs(d) >= 1.5 and not reason:
                    reason = f"敌方法伤偏高({magic_share:.0%})，克制修正 {'+' if d > 0 else ''}{d:.1f}"

        return max(-10.0, min(12.0, round(delta, 1))), reason

    @staticmethod
    def _soft_saturate_score(raw_total: float) -> float:
        """
        对四维叠加后的总分做平滑软饱和（替代硬截断 99.5），
        在 [25, 86] 区间近似线性，超过 86 分后渐近逼近 99.5，保证两张顶级神卡仍可拉开区分度。
        """
        import math
        if raw_total > 86.0:
            excess = raw_total - 86.0
            return round(86.0 + 13.5 * math.tanh(excess / 22.0), 1)
        if raw_total < 25.0:
            deficit = 25.0 - raw_total
            return round(25.0 - 20.0 * math.tanh(deficit / 25.0), 1)
        return round(raw_total, 1)

    def evaluate_cards(
        self,
        candidate_names: List[str],
        my_hero: Optional[HeroInfo] = None,
        selected_augments: Optional[List[str]] = None,
        enemy_heroes: Optional[List[HeroInfo]] = None,
        stage: Optional[int] = None,
        live_state: Optional[Any] = None,
    ) -> List[CardEvaluation]:
        """
        对当前三选一（或多张）候选海克斯执行四维纯数据+机制联动打分：
        1. 国服自采「英雄×海克斯×轮次」经验贝叶斯 + ALS 隐因子 + 2999 实时流派后验基座；
        2. 官方元数据物理硬门控（无蓝条/零硬控）+ 轮次窗口实测偏移（扣除第 4 轮系统偏差）；
        3. 敌方 5 人阵容实测克制修正（高物伤 / 高法伤 / 多前排坦克）；
        4. 原型分桶 + 全服去偏 Log-Odds 双卡实测交互与属性互转三卡机制传递。
        """
        picked = list(selected_augments or [])
        enemies = list(enemy_heroes or [])
        # 若未显式指定阶段，优先用官方 2999 实时等级 (3/7/11/15 级) 精确判定轮次，其次回退已选牌数
        if stage is not None:
            cur_stage = max(1, min(4, int(stage)))
        elif live_state is not None and hasattr(live_state, "stage_from_level"):
            cur_stage = max(1, min(4, int(live_state.stage_from_level())))
        else:
            cur_stage = min(4, len(picked) + 1)

        hero_traits: Optional[Dict[str, float]] = None
        build_style_tag = ""
        live_style_code = ""
        if my_hero:
            item_cats = getattr(self.store, "item_categories", None) or None
            item_prs = getattr(self.store, "item_prices", None) or None
            hero_traits, build_style_tag = infer_live_hero_traits(
                my_hero,
                live_state=live_state,
                selected_augments=picked,
                item_categories=item_cats,
                item_prices=item_prs,
            )
            if live_state is not None:
                live_style_code = classify_build_style(
                    getattr(live_state, "item_ids", None) or [],
                    item_categories=item_cats,
                    item_prices=item_prs,
                    live_state=live_state,
                )
        my_arch = self._get_hero_archetype(my_hero.id) if my_hero else ""
        enemy_comp = self.analyze_enemy_comp(enemies)
        local_hero_augs = (
            getattr(self.store, "local_hero_aug_stats", {}).get(my_hero.id, {})
            if my_hero
            else {}
        )
        local_style_tot_hero = (
            (getattr(self.store, "local_hero_style_tot", None) or {}).get(my_hero.id, {})
            if my_hero
            else {}
        )
        local_style_augs_cur = (
            (getattr(self.store, "local_hero_style_aug", None) or {}).get(my_hero.id, {}).get(live_style_code, {})
            if (my_hero and live_style_code)
            else {}
        )
        # 判定用户当前是否走异化非主流出装流派（如 AP 牛头 / AP 女枪，本流派占比 < 35%）
        is_offmeta_live_style = False
        if live_style_code and local_style_tot_hero:
            tot_styled_g = sum(v[1] for v in local_style_tot_hero.values())
            cur_styled_g = int((local_style_tot_hero.get(live_style_code) or (0, 0))[1])
            if tot_styled_g >= 50 and (cur_styled_g / float(tot_styled_g)) < 0.35:
                is_offmeta_live_style = True
        elif live_style_code and hero_traits:
            # 尚无流派汇总前，按英雄基础定位客观识别明显异化（如肉坦出 AP、AD 射手出 AP）
            if live_style_code == "AP" and (hero_traits.get("hp_tank", 0.0) >= 0.70 or max(hero_traits.get("crit", 0.0), hero_traits.get("ad_caster", 0.0)) >= 0.75):
                is_offmeta_live_style = True
            elif live_style_code == "AD" and max(hero_traits.get("ap_burst", 0.0), hero_traits.get("ap_dot", 0.0)) >= 0.75:
                is_offmeta_live_style = True

        public_hero_augs = (
            getattr(self.store, "public_hero_aug_priors", {}).get(my_hero.id, {})
            if my_hero
            else {}
        )
        pub_hero_meta = (
            getattr(self.store, "public_hero_meta", {}).get(my_hero.id)
            if my_hero
            else None
        )
        pub_aug_meta_all = getattr(self.store, "public_aug_meta", {}) or {}
        local_pair_stats = getattr(self.store, "local_aug_pair_stats", {}) or {}
        local_arch_pairs = (
            (getattr(self.store, "local_arch_pair_stats", None) or {}).get(my_arch, {})
            if my_arch
            else {}
        )
        local_aug_global = getattr(self.store, "local_aug_global_stats", {}) or {}
        local_slot_base = getattr(self.store, "local_slot_base_wr", {}) or {}
        local_pair_base = float(getattr(self.store, "local_pair_base_wr", 0.50) or 0.50)
        active_meta_games = max(
            int(getattr(self.store, "active_meta_games", 0) or 0),
            int(getattr(self.store, "local_aug_agg_games", 0) or 0),
        )
        if local_slot_base:
            all_slot_base = sum(local_slot_base.values()) / float(len(local_slot_base))
        else:
            all_slot_base = 0.50
        cur_slot_base = float(local_slot_base.get(cur_stage, all_slot_base))

        results: List[CardEvaluation] = []
        for idx, raw_name in enumerate(candidate_names):
            aug_info: Optional[AugmentInfo] = self.store.augments_by_name.get(raw_name)
            if not aug_info:
                canonical = self.store.augment_aliases.get(raw_name.strip().lower(), raw_name)
                aug_info = self.store.augments_by_name.get(canonical)

            name = aug_info.name if aug_info else raw_name
            aug_id = aug_info.id if aug_info else ""
            rarity = aug_info.rarity if aug_info else "未知"
            base_tier = aug_info.tier if aug_info else 3

            # Tier 0) 全局海克斯基座分：优先采用当前生效桶同源数据，对照搭配英雄加权基准 (消除选率偏置)
            g_stat = local_aug_global.get(name)
            if isinstance(g_stat, dict) and int(g_stat.get("games") or 0) > 0:
                a_games = int(g_stat.get("games") or 0)
                a_wins = int(g_stat.get("wins") or 0)
                g_base_wr = float(g_stat.get("weighted_base_wr") or 0.50)
            else:
                a_games = aug_info.games if aug_info else 0
                a_wins = aug_info.wins if aug_info else 0
                g_base_wr = 0.50

            wilson_low: Optional[float] = None
            vs_lift: Optional[float] = None
            if a_games > 0 and a_wins >= 0:
                hs_val, w_low, lift_pct = calc_hex_score(a_wins, a_games, g_base_wr)
                base_score = hs_val
                wilson_low = w_low
                vs_lift = lift_pct
            else:
                base_score = TIER_BASE_SCORES.get(base_tier, 65.0)
                hs_val = base_score

            # ========== 路线 1：纯 HexData 原版 Wilson 95% (z=1.96) 直看本英雄/本流派 ==========
            # 彻底移除混流派全局先验与 ALS 混权拉扯：
            # 1) 局内已定流派且本英雄该流派 >=15 场 -> 直接纯算本英雄×本流派 Wilson95 HexScore；
            # 2) 局内已定流派但本英雄该流派 <15 场  -> 直接用全服同流派去偏 Wilson95 HexScore 兜底（彻底杜绝跨流派偷分）；
            # 3) 未定流派（或同流派全服不足30场）且本英雄全量 >=15 场 -> 直接纯算本英雄 Wilson95 HexScore；
            # 4) 仅本地均无直接样本 (<15 场) 时，依次回退公开先验 -> 全服全局加权 HexScore -> Tier 梯度。
            pub_rec = public_hero_augs.get(name) or (public_hero_augs.get(aug_id) if aug_id else None)
            h_aug_rec = local_hero_augs.get(name) or (local_hero_augs.get(aug_id) if aug_id else None)
            pub_games = int(pub_rec.get("games") or 0) if isinstance(pub_rec, dict) else 0
            hero_aug_games = int((h_aug_rec.get("total") or (0, 0))[1] or 0) if isinstance(h_aug_rec, dict) else 0

            hero_data_note: Optional[str] = None
            stat_anti_synergy = False
            stat_anti_note: Optional[str] = None

            # 预取当前已定流派的全服同流派聚合（若测试手工注入了 local_hero_style_aug 但未刷新汇总，自动即时聚合）
            style_glob_rec: Optional[dict] = None
            if live_style_code:
                st_glob_all = getattr(self.store, "local_style_aug_global_stats", None) or {}
                style_glob_rec = (st_glob_all.get(live_style_code) or {}).get(name)
                if style_glob_rec is None:
                    raw_all_hsa = getattr(self.store, "local_hero_style_aug", None) or {}
                    raw_all_hst = getattr(self.store, "local_hero_style_tot", None) or {}
                    if raw_all_hsa:
                        gw_s, gg_s, gwb_s = 0, 0, 0.0
                        for _hid_k, _smap in raw_all_hsa.items():
                            _rec_s = (_smap.get(live_style_code) or {}).get(name) if isinstance(_smap, dict) else None
                            if not _rec_s:
                                continue
                            _w_i, _g_i = int(_rec_s[0]), int(_rec_s[1])
                            if _g_i <= 0:
                                continue
                            _ht = (raw_all_hst.get(_hid_k) or {}).get(live_style_code)
                            _bwr = (float(_ht[0]) / float(_ht[1])) if (_ht and int(_ht[1]) >= 20) else 0.50
                            gw_s += _w_i
                            gg_s += _g_i
                            gwb_s += float(_g_i) * _bwr
                        if gg_s > 0:
                            style_glob_rec = {"wins": gw_s, "games": gg_s, "weighted_base_wr": gwb_s / float(gg_s)}

            st_rec = local_style_augs_cur.get(name) if (my_hero and live_style_code) else None
            st_lbl = BUILD_STYLE_LABELS.get(live_style_code, live_style_code) if live_style_code else ""
            used_direct_hero_or_style = False
            direct_raw_wr: Optional[float] = None
            direct_base_wr: Optional[float] = None

            # 分支 1：局内已定流派且「本英雄 × 当前流派」>= 15 场 -> 直接单用本流派纯 Wilson95
            if my_hero and live_style_code and st_rec is not None and int(st_rec[1]) >= 15:
                sw_s, sg_s = int(st_rec[0]), int(st_rec[1])
                st_tot = local_style_tot_hero.get(live_style_code)
                if st_tot and int(st_tot[1]) >= 30:
                    st_base_wr = float(st_tot[0]) / float(st_tot[1])
                else:
                    st_base_wr = float((h_aug_rec or {}).get("hero_base_wr") or my_hero.win_rate or 0.50)
                base_score, wilson_low, vs_lift = calc_hex_score(sw_s, sg_s, st_base_wr)
                direct_raw_wr = float(sw_s) / float(sg_s)
                direct_base_wr = st_base_wr
                hero_data_note = f"{st_lbl}实测 {sg_s}场 (W95相对流派基准 {vs_lift:+.1f}%)"
                used_direct_hero_or_style = True
                s_whigh = wilson_upper_bound(sw_s, sg_s, z=1.96)
                if sg_s >= 25 and s_whigh < st_base_wr and (st_base_wr - float(sw_s) / float(sg_s)) >= 0.02:
                    stat_anti_synergy = True
                    stat_anti_note = f"⚠ {st_lbl}统计反协同：{sg_s}场显著低于流派基准"

            # 分支 2：局内已定流派但本英雄该流派 < 15 场 -> 用「全服同流派」纯 Wilson95 兜底（绝不混对立流派全局/英雄遗产）
            elif (
                my_hero
                and live_style_code
                and isinstance(style_glob_rec, dict)
                and int(style_glob_rec.get("games") or 0) >= 30
            ):
                sg_w = int(style_glob_rec.get("wins") or 0)
                sg_g = int(style_glob_rec.get("games") or 0)
                sg_base = float(style_glob_rec.get("weighted_base_wr") or 0.50)
                base_score, wilson_low, vs_lift = calc_hex_score(sg_w, sg_g, sg_base)
                direct_raw_wr = float(sg_w) / float(sg_g)
                direct_base_wr = sg_base
                hero_data_note = f"全服{st_lbl}兜底 {sg_g}场 (W95相对基准 {vs_lift:+.1f}%)"
                used_direct_hero_or_style = True
                sg_whigh = wilson_upper_bound(sg_w, sg_g, z=1.96)
                if sg_g >= 100 and sg_whigh < sg_base and (sg_base - float(sg_w) / float(sg_g)) >= 0.02:
                    stat_anti_synergy = True
                    stat_anti_note = f"⚠ 全服{st_lbl}反协同：{sg_g}场显著低于流派基准"

            # 分支 3：未定流派（如第1轮）或无同流派全服数据，且「本英雄全量」>= 15 场 -> 直接单用本英雄纯 Wilson95
            elif my_hero and isinstance(h_aug_rec, dict) and hero_aug_games >= 15:
                hw, _hg = h_aug_rec.get("total", (0, 0))
                h_base_wr = float(h_aug_rec.get("hero_base_wr") or my_hero.win_rate or 0.50)
                base_score, wilson_low, vs_lift = calc_hex_score(int(hw), hero_aug_games, h_base_wr)
                direct_raw_wr = float(hw) / float(hero_aug_games)
                direct_base_wr = h_base_wr
                hero_data_note = f"国服本英雄实测 {hero_aug_games}场 (W95相对基准 {vs_lift:+.1f}%)"
                used_direct_hero_or_style = True
                if hero_aug_games >= 30:
                    h_whigh = wilson_upper_bound(int(hw), hero_aug_games, z=1.96)
                    loc_wr = float(hw) / float(hero_aug_games)
                    if h_whigh < h_base_wr and (h_base_wr - loc_wr) >= 0.02:
                        stat_anti_synergy = True
                        stat_anti_note = f"⚠ 统计反协同：国服实测 {hero_aug_games}场显著低于本英雄基准"

            # 分支 4：本地无直接样本 (<15 场)，回退去偏公开 Hero×Augment 先验
            elif my_hero and isinstance(pub_rec, dict) and pub_games >= 15:
                base_score = float(pub_rec.get("hex_score") or base_score)
                wilson_low = float(pub_rec.get("wilson_low") or 0.0)
                vs_lift = float(pub_rec.get("shrunk_lift") or pub_rec.get("raw_lift") or 0.0)
                if pub_games > 0:
                    direct_raw_wr = float(pub_rec.get("wins") or 0) / float(pub_games)
                    direct_base_wr = float(pub_rec.get("hero_base_wr") or 0.50)
                hero_data_note = f"公开先验 {pub_games}场 (相对英雄基准 {vs_lift:+.1f}%)"
                used_direct_hero_or_style = True
                if bool(pub_rec.get("is_stat_anti_synergy")):
                    stat_anti_synergy = True
                    stat_anti_note = f"⚠ 统计反协同：公开实测 {pub_games}场显著低于本英雄基准"

            # 若大样本池 (>=1万场) 中当前英雄/流派本身已有实采记录，但该卡在四重直查均无依据，
            # 说明属于该英雄/流派几乎无人选用的跨定位冷牌（例如软辅琴女拿亮出你的剑 0 场、全服软辅仅 7 场），
            # 严禁直接套用其他职业打出的全服高分(如 94.0 [T0必拿])压过真正有实测的本职业神卡！
            unseen_for_hero_style = bool(
                my_hero is not None
                and active_meta_games >= 10_000
                and not used_direct_hero_or_style
                and bool(local_hero_augs or local_style_augs_cur)
            )
            if unseen_for_hero_style:
                base_score = round(max(35.0, min(62.0, 52.0 + 0.25 * (base_score - 55.0))), 1)
                if (
                    live_style_code
                    and isinstance(style_glob_rec, dict)
                    and int(style_glob_rec.get("games") or 0) > 0
                ):
                    _ug_w = int(style_glob_rec.get("wins") or 0)
                    _ug_g = int(style_glob_rec.get("games") or 0)
                    hero_data_note = f"{st_lbl}极少选用(全服仅{_ug_g}场，胜率{_ug_w / float(_ug_g):.0%})，不套用跨职业全服评分"
                else:
                    hero_data_note = f"本英雄/当前流派极少选用(仅{hero_aug_games}场)，不套用跨职业全服评分"

            # 若局内正在走异化非主流流派且尚无该流派实测，不拿主流出装的反协同红牌误杀异化玩法
            if is_offmeta_live_style and not (st_rec is not None and int(st_rec[1]) >= 15) and stat_anti_synergy and not used_direct_hero_or_style:
                stat_anti_synergy = False
                stat_anti_note = None

            # 属性互转三卡物理传递（纯客观机制传递：物理转魔法 + 珠光护手使暴击增伤卡在法师上物理全额生效，按暴击原型实测还原）
            if (
                my_hero
                and picked
                and ("物理转魔法" in picked)
                and ("珠光护手" in picked)
                and (name in ("升级：无尽之刃", "夺命暴击"))
            ):
                crit_prior = self._calc_archetype_aug_prior(name, aug_id, "marksman", my_hero.id)
                if crit_prior is not None:
                    c_hs, _c_wl, c_lift, c_cnt = crit_prior
                    if c_hs > base_score:
                        base_score = round(0.25 * base_score + 0.75 * c_hs, 1)
                        stat_anti_synergy = False
                        stat_anti_note = None
                        hero_data_note = f"⚡ 物转法+珠光三卡解禁（参照暴击原型 {c_cnt}场实测）"

            reasons: List[str] = []
            severe_veto_reason: Optional[str] = None
            hard_veto_triggered = False
            # 维度1: 仅保留官方元数据物理硬门控（无蓝条/无硬控）+ 统计自动反协同，已彻底删除人工旧卡规则
            hero_delta = 0.0
            if hero_traits:
                h_nm = my_hero.name if my_hero else ""
                aug_meta = (pub_aug_meta_all.get(aug_id) if aug_id else None) or pub_aug_meta_all.get(name)
                veto_d, veto_r = evaluate_hard_mechanical_veto(
                    name, hero_traits, hero_name=h_nm, hero_meta=pub_hero_meta, aug_meta=aug_meta
                )
                if veto_d < 0.0:
                    hard_veto_triggered = True
                    hero_delta = round(veto_d, 1)
                    if veto_r:
                        severe_veto_reason = f"{veto_r} ({hero_delta:.0f})"

            if stat_anti_synergy and stat_anti_note and not severe_veto_reason:
                severe_veto_reason = stat_anti_note

            # 维度2: 轮次阶段偏移（优先采用本机实测分槽位偏移，并扣除第4轮系统基线偏移防止全局误扣）
            stage_delta = 0.0
            used_local_global_slot = False
            slot_sys_bias = cur_slot_base - all_slot_base
            if isinstance(g_stat, dict) and int(g_stat.get("games") or 0) >= 1000:
                g_slots = g_stat.get("slots") or {}
                g_sw, g_sg = g_slots.get(cur_stage, (0, 0))
                if int(g_sg) >= 200:
                    g_avg_wr = float(g_stat["wins"]) / float(g_stat["games"])
                    g_slot_diff = ((float(g_sw) / float(g_sg)) - g_avg_wr) - slot_sys_bias
                    g_sw_shrink = float(g_sg) / (float(g_sg) + 600.0)
                    stage_delta = round(max(-4.5, min(5.5, g_slot_diff * g_sw_shrink * 140.0)), 1)
                    used_local_global_slot = True
            if not used_local_global_slot:
                raw_shift = self.store.stage_shifts.get((name, cur_stage), 0.0)
                raw_var = self.store.stage_shift_vars.get((name, cur_stage), 0.0)
                eff_shift, _stage_neff = calc_stage_shift_conservative(raw_shift, raw_var)
                # 对老静态回退表严格限幅 [-5.0, +6.0]，杜绝 -28.7% 幸存者偏差毒值误杀神卡
                stage_delta = round(max(-5.0, min(6.0, eff_shift * 55.0)), 1)
            if isinstance(h_aug_rec, dict):
                slot_map = h_aug_rec.get("slots") or {}
                sw, sg = slot_map.get(cur_stage, (0, 0))
                hw_all, hg_all = h_aug_rec.get("total", (0, 0))
                if int(sg) >= 60 and int(hg_all) >= 150:
                    slot_diff = ((float(sw) / float(sg)) - (float(hw_all) / float(hg_all))) - slot_sys_bias
                    s_w = float(sg) / (float(sg) + 350.0)
                    local_sd = max(-6.0, min(7.0, slot_diff * 140.0))
                    stage_delta = round((1.0 - s_w) * stage_delta + s_w * local_sd, 1)
            if stage_delta >= 2.5:
                reasons.append(f"第{cur_stage}轮处于强势窗口 (+{stage_delta:.0f})")
            elif stage_delta <= -2.5:
                reasons.append(f"第{cur_stage}轮发力偏慢/时机偏晚 ({stage_delta:.0f})")

            # 维度3: 敌方阵容针对修正（优先本机实测高物/高法/多前排克制表，样本不足平滑回退静态表）
            cur_ha_wr: Optional[float] = None
            if isinstance(h_aug_rec, dict) and hero_aug_games >= 30:
                cur_ha_wr = float((h_aug_rec.get("total") or (0, 1))[0]) / float(hero_aug_games)
            matchup_delta, m_reason = self._calc_matchup_delta(
                name, my_hero, enemy_comp, has_enemies=bool(enemies), hero_aug_wr=cur_ha_wr
            )
            if m_reason:
                reasons.append(m_reason)

            # 维度4: 100% 数据驱动双向双卡交互（优先 6 原型分桶双卡，去英雄选率偏置 + Log-Odds 加性预期 + 扣双卡全池基线）
            synergy_delta, s_notes = evaluate_pair_synergy(name, picked, hero_traits=hero_traits)
            block_pos_syn = bool(hard_veto_triggered)
            if picked and (local_pair_stats or local_arch_pairs) and synergy_delta > -40.0:
                def _single_wr_and_base(anm: str) -> Optional[Tuple[float, float]]:
                    gs_i = local_aug_global.get(anm)
                    if isinstance(gs_i, dict) and int(gs_i.get("games") or 0) >= 300:
                        return (
                            float(gs_i["wins"]) / float(gs_i["games"]),
                            float(gs_i.get("weighted_base_wr") or 0.50),
                        )
                    ai_i = self.store.augments_by_name.get(anm)
                    if ai_i and ai_i.games >= 300:
                        return float(ai_i.wins) / float(ai_i.games), 0.50
                    return None

                cand_wb = _single_wr_and_base(name)
                if cand_wb is not None:
                    wr_cand, base_cand = cand_wb
                    pair_pool_shift = local_pair_base - 0.50
                    for p_name in picked:
                        if p_name == name:
                            continue
                        p_wb = _single_wr_and_base(p_name)
                        if p_wb is None:
                            continue
                        wr_p, base_p = p_wb
                        pk = (name, p_name) if name < p_name else (p_name, name)
                        glob_rec = local_pair_stats.get(pk)
                        arch_rec = local_arch_pairs.get(pk)
                        use_arch = bool(arch_rec and arch_rec[1] >= 50)
                        if not use_arch and (not glob_rec or glob_rec[1] < 150):
                            continue
                        if use_arch and glob_rec and glob_rec[1] >= 150:
                            apw, apg = int(arch_rec[0]), int(arch_rec[1])
                            gpw, gpg = int(glob_rec[0]), int(glob_rec[1])
                            w_ar = float(apg) / (float(apg) + 180.0)
                            wr_ab = w_ar * (apw / float(apg)) + (1.0 - w_ar) * (gpw / float(gpg))
                            eff_pg = apg if w_ar >= 0.5 else gpg
                            eff_pw = int(round(wr_ab * eff_pg))
                            src_tag_p = "同职业实测" if w_ar >= 0.4 else "实测"
                        elif use_arch:
                            eff_pw, eff_pg = int(arch_rec[0]), int(arch_rec[1])
                            wr_ab = float(eff_pw) / float(eff_pg)
                            src_tag_p = "同职业实测"
                        else:
                            eff_pw, eff_pg = int(glob_rec[0]), int(glob_rec[1])
                            wr_ab = float(eff_pw) / float(eff_pg)
                            src_tag_p = "实测"

                        # 去英雄选率偏置 + 扣双卡池整体偏移 + Log-Odds 组合防溢界
                        eff_base_ab = max(0.35, min(0.65, 0.5 * (base_cand + base_p) + pair_pool_shift))
                        exp_add = _sigmoid(_logit(wr_cand) + _logit(wr_p) - _logit(eff_base_ab))
                        raw_inter = wr_ab - exp_add
                        shrunk_inter = raw_inter * (float(eff_pg) / (float(eff_pg) + 350.0))
                        if (not block_pos_syn) and shrunk_inter >= 0.015:
                            p_add = round(min(18.0, shrunk_inter * 180.0), 1)
                            if p_add >= 2.0:
                                scale_p = 1.0 if synergy_delta < 12.0 else 0.5
                                eff_add = round(p_add * scale_p, 1)
                                synergy_delta = max(-45.0, min(28.0, synergy_delta + eff_add))
                                s_notes.append(
                                    f"⚡ {src_tag_p}联动【{p_name}】(+{eff_add:.0f}，{eff_pg}场超额{raw_inter*100:+.1f}%)"
                                )
                        elif shrunk_inter <= -0.020:
                            # 负联动/互斥须通过 Wilson95 上界显著低于去偏加性预期校验，避免小样本噪声误杀
                            pair_whigh = wilson_upper_bound(eff_pw, eff_pg, z=1.96)
                            if pair_whigh < exp_add:
                                p_pen = -round(min(22.0, abs(shrunk_inter) * 200.0), 1)
                                if p_pen <= -2.5:
                                    synergy_delta = max(-45.0, min(28.0, synergy_delta + p_pen))
                                    s_notes.append(
                                        f"⚠ {src_tag_p}互斥/负联动【{p_name}】({p_pen:.0f}，{eff_pg}场低于预期{raw_inter*100:.1f}%)"
                                    )

            if block_pos_syn and synergy_delta > 0.0:
                synergy_delta = 0.0
                s_notes = [nt for nt in s_notes if nt.startswith("⚠") or "已在前序" in nt]

            # 理由优先级重排（UI 展示前 2 条）：硬警告 > 强联动/互斥 > 核心数据摘要 > 轮次/克制，避免联动理由被挤出面板
            ordered_reasons: List[str] = []
            if severe_veto_reason:
                ordered_reasons.append(severe_veto_reason)
            if s_notes and abs(synergy_delta) >= 3.0:
                ordered_reasons.extend(s_notes[:1])
                if hero_data_note:
                    ordered_reasons.append(hero_data_note)
                elif wilson_low is not None and vs_lift is not None:
                    ordered_reasons.append(f"Wilson95下界 {wilson_low:.1%}（相对全局 {vs_lift:+.1f}%）")
                ordered_reasons.extend(s_notes[1:])
            else:
                if hero_data_note:
                    ordered_reasons.append(hero_data_note)
                elif wilson_low is not None and vs_lift is not None:
                    ordered_reasons.append(f"Wilson95下界 {wilson_low:.1%}（相对全局 {vs_lift:+.1f}%）")
                ordered_reasons.extend(s_notes)
            ordered_reasons.extend(reasons)
            reasons = ordered_reasons

            if not reasons:
                reasons.append(f"通用梯度 T{base_tier}（{rarity}阶稳健选项）")

            raw_total = base_score + hero_delta + stage_delta + matchup_delta + synergy_delta
            final_score = self._soft_saturate_score(raw_total)

            a_tier_lbl, a_can_rec, a_is_high = classify_sample_tier(a_games)
            # 当本地实采池已具规模 (>=1万场) 时，未达标 (<837 含 0 场未见) 一律诚实标低样本，杜绝 0 场绕过门槛抢占首选
            if active_meta_games >= 10_000 and a_games < SAMPLE_MIN_RECOMMEND:
                a_tier_lbl, a_can_rec, a_is_high = "低样本(仅观察)", False, False
            global_is_low = bool(not a_can_rec)
            a_is_low = bool(global_is_low or unseen_for_hero_style)

            if global_is_low:
                grade = "低样本(仅观察)"
                reasons.insert(0, f"低样本({a_games}场<{SAMPLE_MIN_RECOMMEND})，仅作观察线索，不进入推荐")
            elif hard_veto_triggered and final_score < 52.0:
                grade = "陷阱慎选"
            elif unseen_for_hero_style:
                grade = "低样本(仅观察)"
                a_tier_lbl, a_is_high = "低样本(仅观察)", False
            elif final_score >= 85.0:
                grade = "T0 必拿"
            elif final_score >= 75.5:
                grade = "T1 强推"
            elif final_score >= 65.0:
                grade = "T2 可选"
            elif final_score >= 52.0:
                grade = "T3 凑合"
            else:
                # 严格区分「真陷阱（物理硬门控 / 统计反协同 / 强负互斥 / 实际胜率低于基准）」与「实际胜率不低、仅因样本较少被 Wilson95 下界保守拉低」
                is_real_trap = bool(
                    hard_veto_triggered
                    or stat_anti_synergy
                    or synergy_delta <= -8.0
                    or (
                        direct_raw_wr is not None
                        and direct_base_wr is not None
                        and direct_raw_wr < (direct_base_wr - 0.005)
                    )
                    or (direct_raw_wr is None and a_games > 0 and (float(a_wins) / float(a_games)) < (g_base_wr - 0.005))
                )
                grade = "陷阱慎选" if is_real_trap else "保守(样本偏少)"

            results.append(
                CardEvaluation(
                    slot_index=idx,
                    augment_name=name,
                    rarity=rarity,
                    base_tier=base_tier,
                    final_score=final_score,
                    grade=grade,
                    augment_id=aug_id,
                    base_score=base_score,
                    hex_score=round(hs_val, 1),
                    wilson_wr_low=wilson_low,
                    vs_base_lift=vs_lift,
                    hero_delta=round(hero_delta, 1),
                    stage_delta=round(stage_delta, 1),
                    matchup_delta=round(matchup_delta, 1),
                    synergy_delta=round(synergy_delta, 1),
                    build_style_tag=build_style_tag,
                    hero_aug_games=hero_aug_games,
                    games=a_games,
                    sample_tier=a_tier_lbl,
                    is_low_sample=a_is_low,
                    is_high_conf=a_is_high,
                    reasons=reasons[:3],
                )
            )

        if results:
            eligible = [r for r in results if not r.is_low_sample]
            if eligible:
                best = max(eligible, key=lambda r: r.final_score)
                best.is_best = True

        return results

    def recommend_items(
        self,
        my_hero: Optional[HeroInfo],
        selected_augments: Optional[List[str]] = None,
        enemy_heroes: Optional[List[HeroInfo]] = None,
        live_state: Optional[Any] = None,
        limit: int = 4,
    ) -> List[ItemRecommendation]:
        """
        动态出装推荐引擎（100% 回归 HexData 原版 calc_item_hex_score 口径，零拍脑袋加减分）：
        1. 锁定单一连贯流派（2999实时出装 -> 已选绑定海克斯 -> 本英雄主流流派），在当前流派桶内计算官方 65%/35% HexScore；
        2. 严格遵守 HexData 837 场推荐门槛：达标样本优先按 HexScore 排，冷门不足 limit 件时按 HexScore 补齐并诚实标「低样本」；
        3. 仅叠加官方字面绑定海克斯置顶 + 纯实测海克斯×装备 / 敌方阵容实测克制（零拍脑袋保底分）；
        4. 物理硬过滤：剔除背包已有成装 + 不可购特装 + 官方唯一被动互斥组去重（女神泪/耀光咒刃5件/物穿/法穿/救主灵刃/提亚马特/献祭/合体帽）。
        """
        if not my_hero:
            return []

        hid = str(my_hero.id)
        picked = list(selected_augments or [])
        enemies = list(enemy_heroes or [])
        item_cats = getattr(self.store, "item_categories", None) or None
        item_prs = getattr(self.store, "item_prices", None) or None

        # Step 1: 解析 2999 实时背包已有成装与已占互斥组（含 228002/226668/223069 合体装反向互斥）
        raw_owned = list(getattr(live_state, "item_ids", None) or []) if live_state is not None else []
        owned_completed = set(
            dedup_game_items_with_tear_merge(raw_owned, completed_only=True, item_prices=item_prs)
        )
        owned_excl_groups = set()
        for oid in owned_completed:
            owned_excl_groups.update(get_item_exclusion_groups(oid))

        # Step 2: 确定单一连贯目标流派（2999实时出装 > 已选绑定海克斯 > 英雄实测主流 > 基础定位）
        live_style = ""
        if live_state is not None:
            live_style = classify_build_style(
                raw_owned, item_categories=item_cats, item_prices=item_prs, live_state=live_state
            )

        bound_items: Dict[str, str] = {}  # item_id -> aug_name
        aug_implied_style = ""
        has_stat_converter = any(a in ("物理转魔法", "魔法转物理") for a in picked)
        for p_aug in picked:
            bind = _AUG_DIRECT_ITEM_BINDINGS.get(p_aug)
            if bind:
                b_iids, b_style = bind
                if not aug_implied_style:
                    aug_implied_style = b_style
                for biid in b_iids:
                    nid = normalize_tear_item_id(biid)
                    if nid and nid not in bound_items:
                        bound_items[nid] = p_aug

        style_tot_hero = (getattr(self.store, "local_hero_style_tot", None) or {}).get(hid, {})
        dominant_style = ""
        if style_tot_hero:
            # 在有效主流流派 (占比>=20%且>=30场) 中按 Wilson95 胜率选版本最强流派
            tot_sg = sum(int(v[1]) for v in style_tot_hero.values())
            valid_styles = [
                (st_k, int(v[0]), int(v[1]))
                for st_k, v in style_tot_hero.items()
                if int(v[1]) >= 30 and tot_sg > 0 and (int(v[1]) / float(tot_sg)) >= 0.20
            ]
            if valid_styles:
                dominant_style = max(valid_styles, key=lambda x: (wilson_lower_bound(x[1], x[2]), x[2]))[0]
            else:
                dominant_style = max(style_tot_hero.items(), key=lambda kv: kv[1][1])[0]
        if not dominant_style:
            tr = build_hero_traits(my_hero)
            if tr.get("heal_shield", 0.0) >= 0.65 and tr.get("hp_tank", 0.0) < 0.70:
                dominant_style = "SUP"
            elif tr.get("hp_tank", 0.0) >= 0.75:
                dominant_style = "TANK"
            elif max(tr.get("ap_burst", 0.0), tr.get("ap_dot", 0.0)) >= 0.65:
                dominant_style = "AP"
            else:
                dominant_style = "AD"

        target_style = live_style or aug_implied_style or dominant_style
        style_tag = BUILD_STYLE_LABELS.get(target_style, "")

        # Step 3: 准备各层实测表与候选成装池（归并 12xxxx 大乱斗变体 ID 与女神泪三系）
        base_item_list = list((getattr(self.store, "local_hero_item_stats", None) or {}).get(hid) or [])
        base_item_map: Dict[str, Any] = {}
        for r in base_item_list:
            nid_b = normalize_tear_item_id(r.item_id)
            if not nid_b:
                continue
            prev = base_item_map.get(nid_b)
            if prev is None or int(r.games) > int(prev.games):
                base_item_map[nid_b] = r
        hero_tot_g_all = max(
            int(getattr(my_hero, "games", 0) or 0),
            sum(int(v[1]) for v in style_tot_hero.values()),
        )

        raw_style_items = (
            (getattr(self.store, "local_hero_style_items", None) or {}).get(hid, {}).get(target_style, {})
            if target_style
            else {}
        )
        style_items_map: Dict[str, Tuple[int, int]] = {}
        for raw_iid, (sw, sg) in raw_style_items.items():
            nid_s = normalize_tear_item_id(raw_iid)
            if not nid_s:
                continue
            pw, pg = style_items_map.get(nid_s, (0, 0))
            style_items_map[nid_s] = (pw + int(sw), pg + int(sg))

        style_tot_rec = style_tot_hero.get(target_style)
        style_tot_w = int(style_tot_rec[0]) if style_tot_rec else 0
        style_tot_g = int(style_tot_rec[1]) if style_tot_rec else 0
        style_base_wr = (
            (float(style_tot_w) / float(style_tot_g))
            if (style_tot_rec and style_tot_g >= 20)
            else float(my_hero.win_rate or 0.50)
        )
        style_has_rich_data = bool(style_tot_g >= 60 and sum(v[1] for v in style_items_map.values()) >= 80)

        aug_item_all = getattr(self.store, "local_aug_item_stats", None) or {}
        aug_global_all = getattr(self.store, "local_aug_global_stats", None) or {}
        item_global_all = getattr(self.store, "local_item_global_wr", None) or {}
        raw_mu_item_hero = (getattr(self.store, "local_hero_matchup_items", None) or {}).get(hid, {})
        mu_item_hero: Dict[str, Dict[str, Tuple[int, int]]] = {}
        for raw_iid, tmap in raw_mu_item_hero.items():
            nid_m = normalize_tear_item_id(raw_iid)
            if not nid_m:
                continue
            dst_t = mu_item_hero.setdefault(nid_m, {})
            for tk, (mw, mg) in tmap.items():
                pmw, pmg = dst_t.get(tk, (0, 0))
                dst_t[tk] = (pmw + int(mw), pmg + int(mg))

        # 敌方 5 人阵容针对标签（phys / magic / tank / heal）
        enemy_tags: List[Tuple[str, str]] = []
        if enemies:
            ec = self.analyze_enemy_comp(enemies)
            if ec["phys_share"] >= 0.60:
                enemy_tags.append(("phys", f"针对高物伤({ec['phys_share']:.0%})"))
            elif ec["magic_share"] >= 0.60:
                enemy_tags.append(("magic", f"针对高法伤({ec['magic_share']:.0%})"))
            if ec["tank_count"] >= 2.0:
                enemy_tags.append(("tank", f"克制{int(round(ec['tank_count']))}前排"))
            heal_cnt = sum(1 for eh in enemies if eh.name in HIGH_HEAL_HERO_NAMES)
            if heal_cnt >= 2:
                enemy_tags.append(("heal", f"针对高回复({heal_cnt}人)"))
        active_enemy_tag_keys = {tk for tk, _ in enemy_tags}

        cand_ids: List[str] = []
        seen_c = set()
        raw_cand_sources = (
            list(bound_items.keys())
            + list(style_items_map.keys())
            + list(base_item_map.keys())
            + list(my_hero.core_item_ids)
        )
        if not style_has_rich_data and target_style in _GENERIC_STYLE_FALLBACK_ITEMS:
            raw_cand_sources.extend(_GENERIC_STYLE_FALLBACK_ITEMS[target_style])

        for iid in raw_cand_sources:
            nid = normalize_tear_item_id(iid)
            if not nid or nid in seen_c or nid in owned_completed:
                continue
            if not is_completed_item(nid, item_prices=item_prs, item_categories=item_cats):
                continue
            # 严格过滤商店不可常规购买的任务白送/合体特装（金铲铲 994403、22xxxx 合体装及 >=4500 天价特装）
            if nid not in bound_items and not is_shop_purchasable_item(iid, item_prices=item_prs):
                continue
            seen_c.add(nid)
            cand_ids.append(nid)

        if not cand_ids:
            return []

        def _is_cross_style_clashing(iid_chk: str) -> bool:
            """防止在锁定单一流派时混入纯对立流派装备（含 AP 流拦截纯软辅装、AD 流拦截纯 AP 巫妖/纳什）"""
            if not target_style or has_stat_converter or iid_chk in bound_items:
                return False
            sc_map = get_item_style_scores(iid_chk, item_categories=item_cats, item_prices=item_prs)
            if not sc_map:
                return False
            cur_w = sc_map.get(target_style, 0.0)
            if target_style == "AD":
                return cur_w <= 0.0 and (
                    sc_map.get("AP", 0.0) >= 0.75
                    or sc_map.get("SUP", 0.0) >= 0.80
                    or sc_map.get("TANK", 0.0) >= 0.85
                )
            if target_style == "AP":
                return (
                    (cur_w <= 0.0 and (sc_map.get("AD", 0.0) >= 0.75 or sc_map.get("TANK", 0.0) >= 0.85))
                    or (sc_map.get("SUP", 0.0) >= 0.85 and cur_w < 0.60)
                )
            if target_style == "TANK":
                return cur_w <= 0.0 and (sc_map.get("AP", 0.0) >= 0.85 or sc_map.get("AD", 0.0) >= 0.85)
            if target_style == "SUP":
                return cur_w <= 0.0 and (
                    sc_map.get("AD", 0.0) >= 0.75
                    or sc_map.get("TANK", 0.0) >= 0.85
                    or sc_map.get("AP", 0.0) >= 0.90
                )
            return False

        def _item_matches_enemy_counter(iid_chk: str, tag_k: str) -> bool:
            """物理因果属性门控：仅真正具备对应克制属性的装备才允许叠加实测敌方克制偏移"""
            if tag_k == "heal":
                return iid_chk in _COUNTER_HEAL_ITEMS
            if tag_k == "tank":
                return iid_chk in _COUNTER_TANK_ITEMS
            cats_i = set((item_cats or {}).get(iid_chk) or ())
            if tag_k == "phys":
                return ("Armor" in cats_i) or (iid_chk in {"3075", "3143", "3110", "3742", "6662", "6333", "3157", "3026", "6665", "2502"})
            if tag_k == "magic":
                return ("SpellBlock" in cats_i) or (iid_chk in {"2504", "4401", "3065", "3001", "3156", "3091", "3102", "3139", "6665", "6664"})
            return False

        # 构造当前目标流派下所有合法成装的场次加权 Wilson95 对照池（严格对齐 HexData 65% 相对基准）
        style_peers: List[Tuple[float, float]] = []
        if style_has_rich_data:
            for siid, (sw, sg) in style_items_map.items():
                if sg <= 0:
                    continue
                if not is_completed_item(siid, item_prices=item_prs, item_categories=item_cats) or not is_shop_purchasable_item(siid, item_prices=item_prs):
                    continue
                if _is_cross_style_clashing(siid):
                    continue
                style_peers.append((wilson_lower_bound(sw, sg), float(sg)))

        fallback_set = set(_GENERIC_STYLE_FALLBACK_ITEMS.get(target_style, ()))
        scored: List[ItemRecommendation] = []

        for iid in cand_ids:
            is_bound = iid in bound_items
            base_r = base_item_map.get(iid)
            st_rec = style_items_map.get(iid)
            st_g = int(st_rec[1]) if st_rec else 0
            st_w = int(st_rec[0]) if st_rec else 0
            tot_g = int(base_r.games) if base_r else 0
            tot_wr = float(base_r.raw_win_rate) if base_r else float(my_hero.win_rate or 0.50)

            # 严格过滤纯对立流派缝合怪
            if _is_cross_style_clashing(iid):
                continue

            is_causal_counter_cand = any(_item_matches_enemy_counter(iid, tk) for tk in active_enemy_tag_keys)
            # 当目标流派已有充分数据时，只允许该流派内有实测样本的装备参与评分（绑定装除外）
            if style_has_rich_data and not is_bound and st_g < 15:
                if not (is_causal_counter_cand and tot_g >= 30):
                    continue
            if not is_bound and st_g < 15 and tot_g < 30 and iid not in my_hero.core_item_ids:
                if not (not style_has_rich_data and iid in fallback_set):
                    continue

            disp_nm = get_merged_item_display_name(iid, self.store.get_item_name(iid))
            eff_wr = tot_wr
            eff_g = tot_g
            pick_rate = 0.0
            is_low_sample = True
            reason_parts: List[str] = []

            # 核心评分：100% 复用 HexData 官方 calc_item_hex_score (65% 相对表现 + 35% 持有/未持有收缩差, Wilson 95%)
            if style_has_rich_data and st_g >= 15:
                st_res = calc_item_hex_score(
                    iid,
                    disp_nm,
                    st_w,
                    st_g,
                    style_tot_w,
                    style_tot_g,
                    style_peers,
                )
                base_sc = float(st_res.hex_score)
                eff_wr = float(st_res.raw_win_rate)
                eff_g = int(st_res.games)
                pick_rate = float(eff_g) / float(max(1, style_tot_g))
                is_low_sample = not bool(st_res.can_recommend)
                low_tag = " · 低样本" if is_low_sample else ""
                reason_parts.append(f"{style_tag} 选{pick_rate:.1%} · 胜{eff_wr:.1%}({eff_g}场){low_tag}")
            elif base_r is not None and tot_g >= 30:
                base_sc = float(base_r.hex_score)
                eff_wr = float(base_r.raw_win_rate)
                eff_g = int(base_r.games)
                pick_rate = (float(eff_g) / float(hero_tot_g_all)) if hero_tot_g_all > 0 else 0.0
                is_low_sample = not bool(base_r.can_recommend)
                low_tag = " · 低样本" if is_low_sample else ""
                pr_str = f"选{pick_rate:.1%} · " if pick_rate > 0.0 else ""
                reason_parts.append(f"{pr_str}胜{eff_wr:.1%}({eff_g}场){low_tag}")
            else:
                base_sc = 65.0
                is_low_sample = True
                if iid in my_hero.core_item_ids:
                    reason_parts.append("核心出装 · 低样本")
                elif iid in fallback_set:
                    reason_parts.append(f"{style_tag}通用核心 · 低样本")

            # 增量1: 官方字面绑定海克斯置顶 + 纯实测海克斯×装备协同 (patch_aug_item_v1)
            aug_delta = 0.0
            if is_bound:
                aug_delta += 25.0
                reason_parts.insert(0, f"⚡ 绑定【{bound_items[iid]}】")
            elif picked and aug_item_all:
                ig_rec = item_global_all.get(iid)
                item_g_wr = (float(ig_rec[0]) / float(ig_rec[1])) if (ig_rec and ig_rec[1] >= 100) else 0.50
                best_a_note = ""
                best_a_abs = 0.0
                for p_aug in picked:
                    amap = aug_item_all.get(p_aug) or {}
                    aw, ag = 0, 0
                    for rk, rv in amap.items():
                        if normalize_tear_item_id(rk) == iid:
                            aw += int(rv[0])
                            ag += int(rv[1])
                    if ag < 40:
                        continue
                    gs_a = aug_global_all.get(p_aug)
                    aug_wr = (float(gs_a["wins"]) / float(gs_a["games"])) if (isinstance(gs_a, dict) and gs_a.get("games", 0) >= 200) else 0.50
                    exp_wr = _sigmoid(_logit(aug_wr) + _logit(item_g_wr) - _logit(0.50))
                    raw_d = (float(aw) / float(ag)) - exp_wr
                    shrunk_d = raw_d * (float(ag) / (float(ag) + 180.0))
                    d_sc = max(-6.0, min(12.0, shrunk_d * 180.0))
                    if abs(d_sc) >= 1.5:
                        aug_delta += d_sc
                        if abs(d_sc) > best_a_abs:
                            best_a_abs = abs(d_sc)
                            best_a_note = f"⚡ 联动【{p_aug}】({'+' if d_sc > 0 else ''}{d_sc:.0f})"
                aug_delta = max(-8.0, min(16.0, aug_delta))
                if best_a_note:
                    reason_parts.insert(0, best_a_note)

            # 增量2: 敌方 5 人阵容纯实测针对 (patch_hero_matchup_item_v1 + 物理因果属性门控，零拍脑袋保底分)
            mu_delta = 0.0
            if enemy_tags:
                mu_for_i = mu_item_hero.get(iid) or {}
                ref_wr = eff_wr if eff_g >= 20 else style_base_wr
                best_m_note = ""
                best_m_abs = 0.0
                for tag_k, tag_lbl in enemy_tags:
                    if not _item_matches_enemy_counter(iid, tag_k):
                        continue
                    m_rec = mu_for_i.get(tag_k)
                    if not m_rec or m_rec[1] < 15:
                        continue
                    mw, mg = int(m_rec[0]), int(m_rec[1])
                    raw_md = (float(mw) / float(mg)) - ref_wr
                    shrunk_md = raw_md * (float(mg) / (float(mg) + 80.0))
                    d_m = max(-4.0, min(10.0, shrunk_md * 200.0))
                    if abs(d_m) >= 1.5:
                        mu_delta += d_m
                        if abs(d_m) > best_m_abs:
                            best_m_abs = abs(d_m)
                            best_m_note = f"{tag_lbl}({'+' if d_m > 0 else ''}{d_m:.0f})"
                mu_delta = max(-6.0, min(14.0, mu_delta))
                if best_m_note:
                    reason_parts.append(best_m_note)

            tot_sc = round(max(5.0, min(99.5, base_sc + aug_delta + mu_delta)), 1)
            scored.append(
                ItemRecommendation(
                    item_id=iid,
                    display_name=disp_nm,
                    score=tot_sc,
                    raw_win_rate=round(eff_wr, 4),
                    games=eff_g,
                    pick_rate=round(pick_rate, 4),
                    is_low_sample=is_low_sample,
                    style_code=target_style,
                    style_tag=style_tag,
                    reason=" · ".join(reason_parts[:2]),
                    is_aug_bound=is_bound,
                )
            )

        # 严格按 HexData 原版口径排序：官方绑定装置顶 > 达标样本(>=837场)优先 > 纯 HexScore 降序 > 场次降序
        scored.sort(
            key=lambda x: (1 if x.is_aug_bound else 0, 0 if x.is_low_sample else 1, x.score, x.games),
            reverse=True,
        )

        # Step 4: 官方唯一被动互斥组去重（含耀光咒刃5件 + 合体装反向互斥）+ 同名变体去重
        out: List[ItemRecommendation] = []
        used_groups = set(owned_excl_groups)
        used_names = {
            get_merged_item_display_name(oid, self.store.get_item_name(oid))
            for oid in owned_completed
        }
        for rec in scored:
            if rec.display_name in used_names:
                continue
            grps = get_item_exclusion_groups(rec.item_id)
            if grps and any(g in used_groups for g in grps):
                continue
            out.append(rec)
            used_names.add(rec.display_name)
            used_groups.update(grps)
            if len(out) >= limit:
                break
        return out
