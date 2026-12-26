# -*- coding: utf-8 -*-
"""
v3.0 选牌打分引擎全量实测校核脚本 (audit_reco_1624.py)
基于本机 haidou_cache.db 16.24 补丁 1,531 万次国服真实选卡数据，执行两项硬核校核：
1. 代表英雄实测校核（内瑟斯 / 死歌 / 烬 / 卡特 / 寒冰 / 索拉卡）：
   输出 Top 5 推荐卡、Bottom 5 陷阱卡，并专项检查内瑟斯万用瞄准镜、死歌终极不可阻挡、烬双刀流、狗头巨像的勇气；
2. 全服 173 英雄 × 240 海克斯量化回测：
   - 高样本格子 (games >= 200) 引擎打分 vs 真实胜率差 (Lift) 的 Spearman 秩相关性；
   - 20% 留出法 (Hold-out) 验证加权 ALS 隐因子对完全未见格子的零样本预测精度与 Top10% vs Bottom10% 真实胜率差。
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from typing import Dict, List, Tuple

import numpy as np
from scipy.stats import pearsonr, spearmanr

from data_loader import AugmentInfo, HeroInfo
from reco_engine import AugmentRecoEngine


def _build_1624_store(db_path: str = "haidou_cache.db"):
    ov = json.load(open("data_updates/client_sync_override.json", encoding="utf-8"))
    meta = json.load(open("data_updates/public_meta_cache.json", encoding="utf-8"))
    id2an = {str(k): str(v) for k, v in ov.get("augments", {}).items()}
    id2hn = {
        str(c["id"]): str(c["name"])
        for c in ov.get("champions", [])
        if isinstance(c, dict)
    }

    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT hero_id, aug_id, slot_idx, wins, games FROM patch_hero_aug_v1 WHERE patch=?",
        ("16.24",),
    ).fetchall()
    conn.close()

    htot: Dict[str, List[int]] = {}
    atot: Dict[str, List[int]] = {}
    for h, a, _s, w, g in rows:
        ht = htot.setdefault(str(h), [0, 0])
        ht[0] += int(w)
        ht[1] += int(g)
        at = atot.setdefault(str(a), [0, 0])
        at[0] += int(w)
        at[1] += int(g)

    local_ha: Dict[str, Dict[str, dict]] = {}
    for h, a, s, w, g in rows:
        hs = str(h)
        an = id2an.get(str(a), str(a))
        rec = local_ha.setdefault(hs, {}).setdefault(
            an,
            {"total": [0, 0], "slots": {}, "hero_base_wr": htot[hs][0] / float(htot[hs][1])},
        )
        rec["total"][0] += int(w)
        rec["total"][1] += int(g)
        rec["slots"][int(s)] = (int(w), int(g))

    heroes_by_id = {
        h: HeroInfo(id=h, name=id2hn.get(h, h), win_rate=w / float(g), pick_rate=0.05, games=g, wins=w)
        for h, (w, g) in htot.items()
    }
    augs_by_name = {
        id2an.get(a, a): AugmentInfo(id=a, name=id2an.get(a, a), rarity="黄金", tier=3, games=g, wins=w)
        for a, (w, g) in atot.items()
    }
    aug_idx: Dict[str, dict] = {}
    for k, v in meta.get("augments", {}).items():
        if isinstance(v, dict):
            aug_idx[str(k)] = v
            aid = str(v.get("id") or "").strip()
            if aid:
                aug_idx[aid] = v

    store = SimpleNamespace(
        heroes_by_id=heroes_by_id,
        augments_by_name=augs_by_name,
        augment_aliases={},
        stage_shifts={},
        stage_shift_vars={},
        hero_matchup_deltas={},
        hero_aug_matchup_games={},
        local_hero_aug_stats=local_ha,
        public_hero_aug_priors={},
        public_hero_meta=meta.get("heroes", {}),
        public_aug_meta=aug_idx,
        local_aug_pair_stats={},
        local_aug_agg_games=len(rows),
    )
    return store, id2hn, htot, local_ha


def main() -> None:
    store, id2hn, htot, local_ha = _build_1624_store()
    eng = AugmentRecoEngine(store)

    print("=== [Audit A] 6 名代表英雄 16.24 实测选牌打分校核 (Stage 2) ===")
    spot_checks = {
        "75": ["万用瞄准镜", "更万用的瞄准镜", "最万用的瞄准镜", "巨像的勇气", "装甲冲击", "邦！"],
        "30": ["终极不可阻挡", "回归基本功", "超凡邪恶", "小丑学院", "尊我为王"],
        "202": ["双刀流", "灵巧", "珠光护手", "有始有终"],
        "55": ["终极不可阻挡", "炼狱导管", "珠光护手"],
        "22": ["万用瞄准镜", "双刀流", "火上浇油"],
        "16": ["救赎", "圣杯", "尤里卡", "超凡邪恶"],
    }

    for hid in ("75", "30", "202", "55", "22", "16"):
        hero = store.heroes_by_id[hid]
        hb = htot[hid][0] * 100.0 / htot[hid][1]
        cands = list(local_ha[hid].keys())
        evs = eng.evaluate_cards(cands, my_hero=hero, stage=2)
        ev_map = {e.augment_name: e for e in evs}
        high_evs = [e for e in evs if e.hero_aug_games >= 100]
        high_evs.sort(key=lambda x: x.final_score, reverse=True)

        print(f"\n[{hero.name}] 16.24 基准胜率 {hb:.2f}% | 覆盖海克斯 {len(cands)} 张 (>=100场: {len(high_evs)} 张)")
        print("  TOP 5:")
        for e in high_evs[:5]:
            w, g = local_ha[hid][e.augment_name]["total"]
            wr = w * 100.0 / g
            print(f"    {e.augment_name:10s} | 分={e.final_score:5.1f} ({e.grade}) | 实测={wr:5.2f}% ({wr-hb:+5.2f}%, {g:5d}场) | 规则={e.hero_delta:+4.1f}")
        print("  BOT 5:")
        for e in high_evs[-5:]:
            w, g = local_ha[hid][e.augment_name]["total"]
            wr = w * 100.0 / g
            r0 = e.reasons[0] if e.reasons else ""
            print(f"    {e.augment_name:10s} | 分={e.final_score:5.1f} ({e.grade}) | 实测={wr:5.2f}% ({wr-hb:+5.2f}%, {g:5d}场) | 规则={e.hero_delta:+4.1f} | {r0}")

        # 专项抽检
        print("  专项核对:")
        for sp in spot_checks.get(hid, []):
            e = ev_map.get(sp)
            if e is None:
                e = eng.evaluate_cards([sp], my_hero=hero, stage=2)[0]
                print(f"    {sp:10s} | 分={e.final_score:5.1f} ({e.grade}) | 本地=0场 | 规则={e.hero_delta:+4.1f} | {e.reasons[0] if e.reasons else ''}")
            else:
                w, g = local_ha[hid][sp]["total"]
                wr = w * 100.0 / g
                print(f"    {sp:10s} | 分={e.final_score:5.1f} ({e.grade}) | 实测={wr:5.2f}% ({wr-hb:+5.2f}%, {g:5d}场) | 规则={e.hero_delta:+4.1f} | {e.reasons[0] if e.reasons else ''}")

    print("\n=== [Audit B] 全服 173×240 量化相关性 + 20% 留出法 ALS 零样本回测 ===")
    all_scores: List[float] = []
    all_lifts: List[float] = []
    zero_rule_cnt = 0
    ge300_cnt = 0
    for hid, hero in store.heroes_by_id.items():
        cands = [an for an, rec in local_ha.get(hid, {}).items() if rec["total"][1] >= 200]
        if not cands:
            continue
        evs = eng.evaluate_cards(cands, my_hero=hero, stage=2)
        hb = hero.win_rate
        for e in evs:
            w, g = local_ha[hid][e.augment_name]["total"]
            all_scores.append(e.final_score)
            all_lifts.append((w / float(g) - hb) * 100.0)
            if g >= 300:
                ge300_cnt += 1
                if e.hero_delta == 0.0:
                    zero_rule_cnt += 1

    rho, _ = spearmanr(all_scores, all_lifts)
    pr, _ = pearsonr(all_scores, all_lifts)
    print(f"  全服 >=200场 格子数={len(all_scores)} | 引擎打分 vs 真实胜率差: Spearman={rho:.4f}, Pearson={pr:.4f}")
    print(f"  规则退场核验 (>=300场): {zero_rule_cnt}/{ge300_cnt} ({zero_rule_cnt*100.0/max(1,ge300_cnt):.1f}%) 规则归零（其余为物理硬门控）")

    # 20% 留出法验证 Weighted ALS 对完全未见格子的交互残差预测能力
    rng = np.random.default_rng(42)
    train_ha: Dict[str, Dict[str, dict]] = {}
    holdout: List[Tuple[str, str, float]] = []
    aug_global_lift: Dict[str, Tuple[float, float]] = {}
    for hid, amap in local_ha.items():
        for an, rec in amap.items():
            w, g = rec["total"]
            if g < 50:
                continue
            lift = (w / float(g)) - rec["hero_base_wr"]
            if rng.random() < 0.20 and g >= 150:
                holdout.append((hid, an, lift))
            else:
                train_ha.setdefault(hid, {})[an] = rec
                num, den = aug_global_lift.get(an, (0.0, 0.0))
                aug_global_lift[an] = (num + lift * g, den + g)

    store.local_hero_aug_stats = train_ha
    store.local_aug_agg_games += 1
    eng._latent_fp = (-1, -1, -1)

    preds: List[float] = []
    trues: List[float] = []
    for hid, an, true_lift in holdout:
        p = eng.predict_latent_synergy(hid, an)
        if p is None or an not in aug_global_lift:
            continue
        a_mean = aug_global_lift[an][0] / max(1.0, aug_global_lift[an][1])
        true_res = true_lift - a_mean
        preds.append(p)
        trues.append(true_res)

    als_rho, _ = spearmanr(preds, trues)
    als_pr, _ = pearsonr(preds, trues)
    order = np.argsort(preds)
    k10 = max(1, len(order) // 10)
    bot10_true = float(np.mean([trues[i] for i in order[:k10]])) * 100.0
    top10_true = float(np.mean([trues[i] for i in order[-k10:]])) * 100.0
    print(f"  ALS 20% 留出法 (n={len(preds)} 个完全未见格子):")
    print(f"    零样本交互残差相关性: Spearman={als_rho:.4f}, Pearson={als_pr:.4f}")
    print(f"    ALS 预测 Top10% 真实残差胜率={top10_true:+.2f}% vs Bottom10%={bot10_true:+.2f}% (净拉开 {top10_true - bot10_true:+.2f}%)")


if __name__ == "__main__":
    main()
