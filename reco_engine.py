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
from typing import Dict, List, Optional, Tuple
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
    evaluate_augment_hero_fit,
    evaluate_pair_synergy,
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

        # 1. 优先查询本地 augment_matchup_v1 统计克制偏移 (1% 胜率差约折算 2.2 分)
        if my_hero:
            h_deltas = self.store.hero_matchup_deltas.get(my_hero.id, {}).get(aug_name, {})
            if phys_share >= 0.60 and "physical" in h_deltas:
                d = h_deltas["physical"] * 220.0
                delta += d
                if abs(d) >= 1.5:
                    reason = f"敌方物理偏高({phys_share:.0%})，克制修正 {'+' if d>0 else ''}{d:.1f}"
            elif magic_share >= 0.60 and "magic" in h_deltas:
                d = h_deltas["magic"] * 220.0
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

    def evaluate_cards(
        self,
        candidate_names: List[str],
        my_hero: Optional[HeroInfo] = None,
        selected_augments: Optional[List[str]] = None,
        enemy_heroes: Optional[List[HeroInfo]] = None,
        stage: Optional[int] = None,
    ) -> List[CardEvaluation]:
        """对当前三选一（或多张）候选海克斯执行四维联动打分"""
        picked = list(selected_augments or [])
        enemies = list(enemy_heroes or [])
        # 若未显式指定阶段，则由已选牌数量自动推算 (已选0张->第1轮，已选1张->第2轮...)
        cur_stage = stage if stage is not None else min(4, len(picked) + 1)

        hero_traits = build_hero_traits(my_hero) if my_hero else None
        enemy_comp = self.analyze_enemy_comp(enemies)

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
            hero_base_wr = my_hero.win_rate if my_hero else 0.50

            # 统计样本与 Wilson 95% 下界 HexScore 基准
            a_games = aug_info.games if aug_info else 0
            a_wins = aug_info.wins if aug_info else 0
            if a_games <= 0 and my_hero:
                # 尝试复用单英雄 × 海克斯搭配真实样本场次（用于样本门槛判定）
                a_games = int(self.store.hero_aug_matchup_games.get(my_hero.id, {}).get(name, 0) or 0)

            wilson_low: Optional[float] = None
            vs_lift: Optional[float] = None
            if aug_info and aug_info.games > 0 and aug_info.wins >= 0:
                # 有真实胜负统计：严格采用 Wilson 95% 置信下界相对英雄基准胜率计算 HexScore
                hs_val, w_low, lift_pct = calc_hex_score(a_wins, aug_info.games, hero_base_wr)
                base_score = hs_val
                wilson_low = w_low
                vs_lift = lift_pct
            else:
                base_score = TIER_BASE_SCORES.get(base_tier, 65.0)
                hs_val = base_score

            reasons: List[str] = []

            # 维度1: 英雄机制契合度
            hero_delta = 0.0
            if hero_traits:
                hero_delta, h_reason = evaluate_augment_hero_fit(name, hero_traits)
                if h_reason:
                    sign = "+" if hero_delta >= 0 else ""
                    reasons.append(f"{h_reason} ({sign}{hero_delta:.0f})")

            # 维度2: 轮次阶段偏移（使用方差保守下界收缩，防小样本轮次虚高）
            raw_shift = self.store.stage_shifts.get((name, cur_stage), 0.0)
            raw_var = self.store.stage_shift_vars.get((name, cur_stage), 0.0)
            eff_shift, stage_neff = calc_stage_shift_conservative(raw_shift, raw_var)
            if a_games <= 0 and stage_neff > 0:
                a_games = stage_neff
            stage_delta = max(-12.0, min(14.0, eff_shift * 85.0))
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

            # 维度4: 与已选海克斯流派联动 / 互斥
            synergy_delta, s_notes = evaluate_pair_synergy(name, picked)
            # 联动与冲突说明置于最醒目位置
            reasons = s_notes + reasons

            if wilson_low is not None and vs_lift is not None:
                reasons.insert(
                    0,
                    f"Wilson95保守胜率 {wilson_low:.1%}（相对基准 {vs_lift:+.1f}%）",
                )

            if not reasons:
                reasons.append(f"通用梯度 T{base_tier}（{rarity}阶稳健选项）")

            raw_total = base_score + hero_delta + stage_delta + matchup_delta + synergy_delta
            final_score = round(max(5.0, min(99.5, raw_total)), 1)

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
