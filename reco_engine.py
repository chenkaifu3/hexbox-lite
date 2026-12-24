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
from hex_score import calc_hex_score, calc_stage_shift_conservative
from synergy_rules import (
    build_hero_traits,
    calc_bonus_gold_stat_delta,
    evaluate_augment_hero_fit,
    evaluate_pair_synergy,
    infer_live_hero_traits,
)


# 基础梯度分映射 (tier 1最强 -> 5最弱)
TIER_BASE_SCORES: Dict[int, float] = {
    1: 79.0,
    2: 72.0,
    3: 65.0,
    4: 58.0,
    5: 50.0,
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
    econ_bonus_delta: float = 0.0
    build_style_tag: str = ""
    hero_aug_games: int = 0
    games: int = 0
    sample_tier: str = ""
    is_low_sample: bool = False
    is_high_conf: bool = False
    reasons: List[str] = field(default_factory=list)


class AugmentRecoEngine:
    def __init__(self, store: HexDataStore):
        self.store = store

    def analyze_enemy_comp(self, enemy_heroes: List[HeroInfo]) -> Dict[str, float]:
        """分析敌方阵容总伤害结构（物理占比、法伤占比、重装坦克数量）"""
        if not enemy_heroes:
            return {"phys_share": 0.48, "magic_share": 0.48, "tank_count": 1.0}

        total_dpm = 0.0
        phys_dpm = 0.0
        magic_dpm = 0.0
        tank_count = 0.0

        for h in enemy_heroes:
            w = max(1000.0, h.dpm)
            total_dpm += w
            phys_dpm += w * h.phys_ratio
            magic_dpm += w * h.magic_ratio
            traits = build_hero_traits(h)
            if traits.get("hp_tank", 0.0) >= 0.75:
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
    ) -> Tuple[float, Optional[str]]:
        if not has_enemies:
            return 0.0, None

        phys_share = enemy_comp["phys_share"]
        magic_share = enemy_comp["magic_share"]
        tank_count = enemy_comp["tank_count"]
        delta = 0.0
        reason = None

            # 1. 优先查询本地 augment_matchup_v1 统计克制偏移（小样本按 paired_games 向 0 收缩，防噪声过拟合）
        if my_hero:
            h_deltas = self.store.hero_matchup_deltas.get(my_hero.id, {}).get(aug_name, {})
            m_games = int(self.store.hero_aug_matchup_games.get(my_hero.id, {}).get(aug_name, 0) or 0)
            m_shrink = (m_games / (m_games + 400.0)) if m_games > 0 else 0.75
            if phys_share >= 0.60 and "physical" in h_deltas:
                d = h_deltas["physical"] * 220.0 * m_shrink
                delta += d
                if abs(d) >= 1.5:
                    reason = f"敌方物理偏高({phys_share:.0%})，克制修正 {'+' if d>0 else ''}{d:.1f}"
            elif magic_share >= 0.60 and "magic" in h_deltas:
                d = h_deltas["magic"] * 220.0 * m_shrink
                delta += d
                if abs(d) >= 1.5:
                    reason = f"敌方法伤偏高({magic_share:.0%})，克制修正 {'+' if d>0 else ''}{d:.1f}"

        # 2. 前排多坦克 / 单一伤害阵容的针对性词条加分
        if tank_count >= 2.0 and any(
            k in aug_name for k in ["巨人杀手", "炼狱导管", "火上浇油", "高压锅", "穿针引线", "侵蚀", "魔法飞弹"]
        ):
            bonus = min(9.0, 3.5 * tank_count)
            delta += bonus
            reason = f"敌方多前排({int(tank_count)}坦)，百分比/打坦收益显著提升 (+{bonus:.0f})"
        elif tank_count == 0 and "巨人杀手" in aug_name:
            delta -= 4.0
            reason = "敌方全员脆皮无重坦，巨杀增伤较难吃满 (-4)"

        if magic_share >= 0.68 and any(k in aug_name for k in ["防护面纱", "蓝色屏障", "秘术卫士", "自适应防护"]):
            delta += 6.0
            reason = f"敌方法伤高达 {magic_share:.0%}，法术护盾/魔抗性价比极高 (+6)"
        elif phys_share >= 0.68 and any(k in aug_name for k in ["装甲冲击", "山脉龙魂", "坚不可破", "升级：死亡之舞"]):
            delta += 6.0
            reason = f"敌方菜刀队(物理 {phys_share:.0%})，护甲减伤收益极高 (+6)"

        return max(-10.0, min(12.0, delta)), reason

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
        card_bonuses: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> List[CardEvaluation]:
        """
        对当前三选一（或多张）候选海克斯执行五维数据+机制联动打分：
        1. 国服自采「英雄×海克斯×轮次」Wilson 95% 层次贝叶斯基座（样本不足平滑回退全局海克斯/静态 Tier）；
        2. 动态英雄流派画像适配（融合 2999 实时出装/面板/已选牌，识别 AP 女枪、钢门卡特等特殊玩法）；
        3. 轮次阶段偏移（优先读取实时英雄等级 3/7/11/15 级精确判定轮次）；
        4. 敌方 5 人阵容伤害结构与前排坦度克制；
        5. 已选海克斯成对联动 / 国服实测高胜率组合 / 26.x 套装羁绊 / 冲突互斥 + 经济/属性边际效用修正。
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
        if my_hero:
            hero_traits, build_style_tag = infer_live_hero_traits(
                my_hero, live_state=live_state, selected_augments=picked
            )
        enemy_comp = self.analyze_enemy_comp(enemies)
        local_hero_augs = (
            getattr(self.store, "local_hero_aug_stats", {}).get(my_hero.id, {})
            if my_hero
            else {}
        )
        local_pair_stats = getattr(self.store, "local_aug_pair_stats", {}) or {}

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

            # 1) 全局海克斯基座分：始终对照全局基准 0.50（绝不用全局海克斯胜率减当前英雄胜率）
            a_games = aug_info.games if aug_info else 0
            a_wins = aug_info.wins if aug_info else 0

            wilson_low: Optional[float] = None
            vs_lift: Optional[float] = None
            if aug_info and aug_info.games > 0 and aug_info.wins >= 0:
                hs_val, w_low, lift_pct = calc_hex_score(a_wins, aug_info.games, 0.50)
                base_score = hs_val
                wilson_low = w_low
                vs_lift = lift_pct
            else:
                base_score = TIER_BASE_SCORES.get(base_tier, 65.0)
                hs_val = base_score

            # 2) 国服自采「当前英雄 × 该海克斯」专属真数据层次融合（对照本英雄自身胜率，样本越大权越重）
            h_aug_rec = local_hero_augs.get(name) or (local_hero_augs.get(aug_id) if aug_id else None)
            hero_aug_games = 0
            hero_data_weight = 0.0
            hero_data_note: Optional[str] = None
            if my_hero and isinstance(h_aug_rec, dict):
                hw, hg = h_aug_rec.get("total", (0, 0))
                hero_aug_games = int(hg or 0)
                if hero_aug_games >= 30:
                    h_base_wr = float(h_aug_rec.get("hero_base_wr") or my_hero.win_rate or 0.50)
                    h_hs, h_wlow, h_lift = calc_hex_score(int(hw), hero_aug_games, h_base_wr)
                    # 平滑经验贝叶斯权重：300场占 33%，600场占 50%，1800场占 75%
                    hero_data_weight = hero_aug_games / float(hero_aug_games + 600.0)
                    # 仅在玩家走非异化常规流派时高权采纳英雄历史统计，走特殊异化玩法时降低历史常规出装统计权重
                    if build_style_tag.startswith("特殊·"):
                        hero_data_weight *= 0.45
                    base_score = round((1.0 - hero_data_weight) * base_score + hero_data_weight * h_hs, 1)
                    if hero_aug_games >= 200:
                        wilson_low = h_wlow
                        vs_lift = h_lift
                        hero_data_note = f"国服本英雄实测 {hero_aug_games}场 (相对英雄基准 {h_lift:+.1f}%)"

            reasons: List[str] = []

            # 维度1: 动态英雄流派机制契合度（当国服本英雄大样本已主导基座分时，规则权重同步收敛防重复计分）
            hero_delta = 0.0
            if hero_traits:
                raw_hd, h_reason = evaluate_augment_hero_fit(name, hero_traits)
                # 特殊异化玩法保留 100% 实时机制权重；常规大样本按 1 - 0.65*w 平滑收敛防双重加分
                rule_keep = 1.0 if build_style_tag.startswith("特殊·") else max(0.35, 1.0 - 0.65 * hero_data_weight)
                hero_delta = round(raw_hd * rule_keep, 1)
                if h_reason and abs(hero_delta) >= 2.0:
                    sign = "+" if hero_delta >= 0 else ""
                    reasons.append(f"{h_reason} ({sign}{hero_delta:.0f})")

            # 维度2: 轮次阶段偏移（优先叠加本英雄该轮次真实胜率偏移，否则走静态保守收缩偏移）
            raw_shift = self.store.stage_shifts.get((name, cur_stage), 0.0)
            raw_var = self.store.stage_shift_vars.get((name, cur_stage), 0.0)
            eff_shift, _stage_neff = calc_stage_shift_conservative(raw_shift, raw_var)
            stage_delta = max(-12.0, min(14.0, eff_shift * 85.0))
            if isinstance(h_aug_rec, dict):
                slot_map = h_aug_rec.get("slots") or {}
                sw, sg = slot_map.get(cur_stage, (0, 0))
                hw_all, hg_all = h_aug_rec.get("total", (0, 0))
                if int(sg) >= 60 and int(hg_all) >= 120:
                    slot_diff = (float(sw) / float(sg)) - (float(hw_all) / float(hg_all))
                    s_w = float(sg) / (float(sg) + 400.0)
                    local_sd = max(-12.0, min(14.0, slot_diff * 160.0))
                    stage_delta = round((1.0 - s_w) * stage_delta + s_w * local_sd, 1)
            if stage_delta >= 3.0:
                reasons.append(f"第{cur_stage}轮处于强势窗口 (+{stage_delta:.0f})")
            elif stage_delta <= -3.0:
                reasons.append(f"第{cur_stage}轮发力偏慢/时机偏晚 ({stage_delta:.0f})")

            # 维度3: 敌方阵容针对修正
            matchup_delta, m_reason = self._calc_matchup_delta(
                name, my_hero, enemy_comp, has_enemies=bool(enemies)
            )
            if m_reason:
                reasons.append(m_reason)

            # 维度4: 与已选海克斯流派联动 / 套装羁绊 / 国服实测双卡胜率 / 互斥
            synergy_delta, s_notes = evaluate_pair_synergy(name, picked)
            if picked and local_pair_stats and abs(synergy_delta) < 12.0:
                for p_name in picked:
                    pk = (name, p_name) if name < p_name else (p_name, name)
                    pair_rec = local_pair_stats.get(pk)
                    if pair_rec and pair_rec[1] >= 120:
                        pw, pg = pair_rec
                        p_hs, _pwl, p_lift = calc_hex_score(pw, pg, 0.50)
                        if p_lift >= 3.0:
                            p_add = round(min(12.0, (p_lift - 1.5) * 1.6 * (pg / (pg + 500.0))), 1)
                            if p_add >= 2.0:
                                synergy_delta = max(-45.0, min(28.0, synergy_delta + p_add))
                                s_notes.append(f"实测联动【{p_name}】(+{p_add:.0f}，{pg}场胜率优势)")
            reasons = s_notes + reasons

            # 维度5: 额外金币 / 属性锻造器 / 动态附赠词条边际效用修正（严防与大样本胜率重复计分）
            c_bonus = card_bonuses[idx] if (card_bonuses and idx < len(card_bonuses)) else None
            has_strong_data = bool(a_games >= SAMPLE_MIN_RECOMMEND or hero_aug_games >= 400)
            econ_bonus_delta, econ_note = calc_bonus_gold_stat_delta(
                name,
                hero_traits,
                cur_stage,
                live_state=live_state,
                has_strong_aug_data=has_strong_data,
                extra_bonus=c_bonus,
            )
            if econ_note:
                reasons.append(econ_note)

            if hero_data_note:
                reasons.insert(0, hero_data_note)
            elif wilson_low is not None and vs_lift is not None:
                reasons.insert(
                    0,
                    f"Wilson95下界 {wilson_low:.1%}（相对全局 {vs_lift:+.1f}%）",
                )

            if not reasons:
                reasons.append(f"通用梯度 T{base_tier}（{rarity}阶稳健选项）")

            raw_total = base_score + hero_delta + stage_delta + matchup_delta + synergy_delta + econ_bonus_delta
            final_score = self._soft_saturate_score(raw_total)

            a_tier_lbl, a_can_rec, a_is_high = classify_sample_tier(a_games)
            a_is_low = bool(a_games > 0 and not a_can_rec)

            if a_is_low:
                grade = "低样本(仅观察)"
                reasons.insert(0, f"低样本({a_games}场<{SAMPLE_MIN_RECOMMEND})，仅作观察线索，不进入推荐")
            elif final_score >= 85.0:
                grade = "T0 必拿"
            elif final_score >= 75.5:
                grade = "T1 强推"
            elif final_score >= 65.0:
                grade = "T2 可选"
            elif final_score >= 52.0:
                grade = "T3 凑合"
            else:
                grade = "陷阱慎选"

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
                    econ_bonus_delta=round(econ_bonus_delta, 1),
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
