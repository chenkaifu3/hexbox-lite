# -*- coding: utf-8 -*-
"""
端到端自动化自检脚本 v1.0 (self_test.py)
严格核验纯无监督超图谱分解复刻版的全部数学性质与工程红线：
1. 固定刻度尺与长尾接缝：1367(中位) -> 2800(前1%) -> 3687(前0.1%) -> 4722(前0.01%)，2800 左右斜率均为 100
2. 三项防偷看胜负校验测试（稠密 + 稀疏 2-Core 生产求解器双验证）：
   ① 反转每场胜负 -> 签到表校验和不变，谱分解强弱主轴不变 (误差 = 0)
   ② 打乱每场蓝红队伍重排 -> 签到表校验和不变，谱分解强弱主轴不变 (误差 = 0)
   ③ 签到表只改一个格子 -> 校验和整串立即改变
3. 零排位接口硬断言：调用 get_ranked_stats / get_ranked_stats_batch 立即抛 AssertionError
4. 严格仅限海克斯大乱斗 (KIWI / 2400)：混入 ARAM(450) 与 45 天前旧局，断言全部排除
5. 真实整图 5 折超边重解 + 纯胜负 1 比特定向 + 快照冻结 0 分差 + 新面孔 Nyström 投影
6. 关闭主界面自动弹出开关后 F8 仍可随时唤出/隐藏透明置顶浮窗
7. 静态数据版本同步与热重载口子校验
"""
from __future__ import annotations

from collections import Counter
import copy
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from unittest.mock import MagicMock

from cache_store import HaidouCacheDB, extract_hex_edge_from_game
from data_loader import HexDataStore, LOCAL_UPDATES_DIR, classify_sample_tier
from hn1_crawler import Hn1HexCrawler, _TieredFrontier
from ocr_watcher import LocalAugmentOcr
from reco_engine import AugmentRecoEngine
from lcu_client import GameSessionSnapshot, LcuConnector, RosterPlayer
from mmr_estimator import (
    CALIBRATION_FILE,
    MmrEstimator,
    _compute_lcc_int,
    _extract_5v5_and_parties,
    _scores_from_axis_subset,
    _solve_party_corrected_axis,
    _solve_sparse_2core_int,
    build_incidence_hypergraph,
    compute_hypergraph_spectral_axis,
    compute_hypergraph_spectral_axis_sparse,
    haidou_score_from_top_percent,
    haidou_top_percent,
    orient_axis_by_wins_only,
)
import numpy as np

from main import setup_high_dpi
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication
from overlay_ui import MainControlWindow


def _forbid_ranked(*_args, **_kwargs):
    raise AssertionError("红线违反：严禁在海斗分全链路中调用任何排位接口!")


def run_tests() -> None:
    print("1. [Fixed Scale & Smooth Tail (2800 -> 3687 -> 4722, C1 Slope = 100) Check]")
    s_50 = round(haidou_score_from_top_percent(50.0))
    s_1 = round(haidou_score_from_top_percent(1.0))
    s_01 = round(haidou_score_from_top_percent(0.1))
    s_001 = round(haidou_score_from_top_percent(0.01))
    eps = 1e-5
    slope_left = (haidou_score_from_top_percent(1.0) - haidou_score_from_top_percent(1.0 + eps)) / eps
    slope_right = (haidou_score_from_top_percent(1.0 - eps) - haidou_score_from_top_percent(1.0)) / eps
    print(
        f"   锚点核验: Top50%={s_50}, Top1%={s_1}, Top0.1%={s_01}, Top0.01%={s_001} | "
        f"2800左斜率={slope_left:.2f}, 右斜率={slope_right:.2f}"
    )
    assert s_50 == 1367 and s_1 == 2800 and s_01 == 3687 and s_001 == 4722
    assert abs(slope_left - 100.0) < 0.05 and abs(slope_right - 100.0) < 0.05
    assert abs(haidou_top_percent(3687) - 0.1) < 0.005

    print("2. [Hypergraph Spectral Axis & Three Invariance Verification Tests]")
    rng = random.Random(42)
    stratified_games = []
    now_ms = int(time.time() * 1000)
    # 构造 80 名具有真实水平 0..79 的海克斯大乱斗玩家，200 场 10 人局，高水平方胜率更高以提供清晰 1-bit 方向
    for gid in range(1, 201):
        center = rng.randint(6, 73)
        pool = [f"p_{max(0, min(79, center + rng.randint(-8, 8))):02d}" for _ in range(32)]
        picked = list(dict.fromkeys(pool))
        while len(picked) < 10:
            cand = f"p_{rng.randint(0, 79):02d}"
            if cand not in picked:
                picked.append(cand)
        picked = picked[:10]
        # 让编号大的 5 人胜率略高 (提供真实的 1-bit 方向信号)
        picked_idx_sorted = sorted(picked, key=lambda x: int(x.split("_")[1]), reverse=True)
        strong_team = set(picked_idx_sorted[:5])
        strong_wins = rng.random() < 0.68
        idents = [
            {"participantId": i + 1, "player": {"puuid": pu, "gameName": pu, "tagLine": "HN1"}}
            for i, pu in enumerate(picked)
        ]
        parts = [
            {
                "participantId": i + 1,
                "teamId": 100 if i < 5 else 200,
                "championId": 22 + (i % 10),
                "stats": {
                    "win": (picked[i] in strong_team) if strong_wins else (picked[i] not in strong_team),
                    "kills": 8, "deaths": 6, "assists": 15,
                    "totalDamageDealtToChampions": 28000, "totalDamageTaken": 19000, "totalHeal": 2500,
                },
            }
            for i in range(10)
        ]
        stratified_games.append({
            "gameId": gid,
            "gameCreation": now_ms - gid * 3600_000,
            "gameDuration": 980,
            "gameMode": "KIWI",
            "queueId": 2400,
            "participantIdentities": idents,
            "participants": parts,
        })

    pl_0, _, H_0, csum_0 = build_incidence_hypergraph(stratified_games)
    axis_0 = compute_hypergraph_spectral_axis(pl_0, H_0)

    low_group_mean = sum(axis_0[f"p_{i:02d}"] for i in range(10)) / 10.0
    high_group_mean = sum(axis_0[f"p_{i:02d}"] for i in range(70, 80)) / 10.0
    assert abs(high_group_mean - low_group_mean) > 1.8

    flipped_games = copy.deepcopy(stratified_games)
    for g in flipped_games:
        for p in g["participants"]:
            p["stats"]["win"] = not p["stats"]["win"]
    pl_1, _, H_1, csum_1 = build_incidence_hypergraph(flipped_games)
    axis_1 = compute_hypergraph_spectral_axis(pl_1, H_1)
    max_diff_1 = max(abs(axis_0[k] - axis_1[k]) for k in axis_0)
    assert csum_1 == csum_0 and max_diff_1 == 0.0

    shuffled_games = copy.deepcopy(stratified_games)
    for g in shuffled_games:
        paired = list(zip(g["participantIdentities"], g["participants"]))
        rng.shuffle(paired)
        for new_pid, (id_obj, pt_obj) in enumerate(paired, start=1):
            id_obj["participantId"] = new_pid
            pt_obj["participantId"] = new_pid
            pt_obj["teamId"] = 100 if new_pid <= 5 else 200
        g["participantIdentities"] = [x[0] for x in paired]
        g["participants"] = [x[1] for x in paired]
    pl_2, _, H_2, csum_2 = build_incidence_hypergraph(shuffled_games)
    axis_2 = compute_hypergraph_spectral_axis(pl_2, H_2)
    max_diff_2 = max(abs(axis_0[k] - axis_2[k]) for k in axis_0)
    assert csum_2 == csum_0 and max_diff_2 == 0.0

    tampered_games = copy.deepcopy(stratified_games)
    tampered_games[0]["participantIdentities"][0]["player"]["puuid"] = "p_tampered_cell"
    _, _, _, csum_3 = build_incidence_hypergraph(tampered_games)
    assert csum_3 != csum_0

    # 稀疏 2-Core 生产求解器 + 纯胜负 1 比特定向验证
    raw_edges = [extract_hex_edge_from_game(g) for g in stratified_games]
    raw_edges = [e for e in raw_edges if e is not None]
    sp_axis, lam2 = compute_hypergraph_spectral_axis_sparse([e[2] for e in raw_edges])
    ori_axis, flip, t_stat = orient_axis_by_wins_only(sp_axis, [(e[2], e[3]) for e in raw_edges])
    hi_m = sum(ori_axis[f"p_{i:02d}"] for i in range(70, 80)) / 10.0
    lo_m = sum(ori_axis[f"p_{i:02d}"] for i in range(10)) / 10.0
    assert hi_m > lo_m, f"胜负 1 比特定向未能区分强弱端: hi={hi_m}, lo={lo_m}"
    print(
        f"   PASS: ①反转胜负轴误差={max_diff_1:.1e} | ②打乱队伍轴误差={max_diff_2:.1e} | "
        f"③单格篡改突变 ({csum_0[:8]}!={csum_3[:8]}) | 2-Core λ2={lam2:.4f}, win_t={t_stat:.2f}"
    )

    print("3. [Zero Ranked RPC, KIWI-Only Filter, Snapshot 5-Fold & Nystrom Projection Check]")
    store = HexDataStore()
    tmp_db = os.path.join(tempfile.gettempdir(), "hexbox_lite_test_v10.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    cache_db = HaidouCacheDB(tmp_db)

    # 混入普通极地大乱斗 (450/ARAM) 与 45 天前旧海克斯乱斗，验证严格过滤
    aram_450_game = copy.deepcopy(stratified_games[0])
    aram_450_game["gameId"] = 88888
    aram_450_game["gameMode"] = "ARAM"
    aram_450_game["queueId"] = 450
    expired_kiwi_game = copy.deepcopy(stratified_games[1])
    expired_kiwi_game["gameId"] = 99999
    expired_kiwi_game["gameCreation"] = now_ms - 45 * 24 * 3600 * 1000

    assert extract_hex_edge_from_game(aram_450_game) is None
    cache_db.put_game_details_batch("HN1", stratified_games + [aram_450_game, expired_kiwi_game])
    cache_db.prune_expired_hyperedges("HN1", now_ms - 30 * 24 * 3600 * 1000)
    st_db = cache_db.get_hyperedge_stats("HN1", now_ms - 30 * 24 * 3600 * 1000)
    assert st_db["total_edges"] == 200, f"应仅入库 200 场近30天 KIWI，实际 {st_db['total_edges']}"

    mock_lcu = LcuConnector(cache_db=cache_db)
    mock_lcu.get_active_region = MagicMock(return_value="HN1")
    mock_lcu.fetch_cherry_augments_map = MagicMock(return_value={})
    # 硬断言：已彻底移除已断裂的排位接口死代码！
    assert not hasattr(LcuConnector, "get_ranked_stats_batch")
    assert not hasattr(LcuConnector, "get_ranked_stats")
    assert not hasattr(LcuConnector, "get_cached_ranked_batch")

    # 校验缺失时间戳 (gameCreation=0) 被严格拒绝入库，且存量脏数据会被 prune 清理
    zero_ts_game = copy.deepcopy(stratified_games[0])
    zero_ts_game["gameId"] = 77777
    zero_ts_game["gameCreation"] = 0
    assert extract_hex_edge_from_game(zero_ts_game) is None
    with cache_db._lock:
        cache_db._conn.execute(
            "INSERT OR REPLACE INTO hyperedges_v1 (region, game_id, game_creation, members_csv, winners_csv) VALUES (?, ?, ?, ?, ?)",
            ("HN1", 77777, 0, "z0,z1,z2,z3,z4,z5", "z0"),
        )
        cache_db._conn.commit()
    pruned_zero = cache_db.prune_expired_hyperedges("HN1", now_ms - 30 * 24 * 3600 * 1000)
    assert pruned_zero >= 1, "prune_expired_hyperedges 应清理 game_creation=0 脏记录!"

    def fake_history(pu: str, count: int = 60, enrich_details: int = 48):
        if pu == "p_newcomer":
            # 新面孔：和 p_70~p_79 高分段同局打了 5 场（不在快照内，走 Nyström）
            out = []
            for k in range(5):
                g = copy.deepcopy(stratified_games[k])
                g["gameId"] = 70000 + k
                g["participantIdentities"][0]["player"]["puuid"] = "p_newcomer"
                for slot in range(1, 10):
                    g["participantIdentities"][slot]["player"]["puuid"] = f"p_{70 + (slot % 10):02d}"
                out.append(g)
            return out
        if pu == "p_only_1_game":
            g1 = copy.deepcopy(stratified_games[0])
            g1["gameId"] = 71001
            g1["participantIdentities"][0]["player"]["puuid"] = "p_only_1_game"
            return [g1]
        base = [
            g for g in stratified_games
            if any(x["player"]["puuid"] == pu for x in g["participantIdentities"])
        ]
        if pu == "p_70":
            return base + [aram_450_game, expired_kiwi_game]
        return base[:count]

    mock_lcu.get_match_history = MagicMock(side_effect=fake_history)

    est = MmrEstimator(store, mock_lcu)
    t0 = time.perf_counter()
    meta = est.rebuild_region_snapshot("HN1")
    t_rebuild = (time.perf_counter() - t0) * 1000
    assert meta["total_edges"] == 200 and meta["scored_players"] >= 70
    assert meta["lcc_ratio"] > 0.9, f"LCC 连通占比过低: {meta['lcc_ratio']}"
    assert meta["axis_agreement"] > 0.99, f"双初值收敛一致性不足: {meta['axis_agreement']}"
    streamed_cnt = sum(1 for _ in cache_db.iter_recent_hyperedges("HN1", now_ms - 30 * 24 * 3600 * 1000))
    assert streamed_cnt == 200
    print(
        f"   全服快照重建完成: {meta['total_edges']} 局 / {meta['scored_players']} 人 / "
        f"LCC={meta['lcc_ratio']:.0%} / λ2={meta['lambda2']} / win_t={meta['win_t_stat']} / "
        f"收敛={meta['axis_agreement']:.4f} / 耗时 {t_rebuild:.0f} ms"
    )

    # 校验高分玩家 p_70 vs 低分玩家 p_05，以及跨查询 0 分差
    prof_high = est.analyze_player_profile("p_70", "p_70#HN1")
    prof_low = est.analyze_player_profile("p_05", "p_05#HN1")
    assert prof_high.estimate.estimated_mmr is not None and prof_low.estimate.estimated_mmr is not None
    assert prof_high.estimate.estimated_mmr > prof_low.estimate.estimated_mmr + 600
    print(
        f"   无排位分层核验: 高分 p_70={prof_high.estimate.estimated_mmr} ({prof_high.estimate.top_percent_text}) "
        f"区间 {prof_high.estimate.ci_low}~{prof_high.estimate.ci_high} vs 低分 p_05={prof_low.estimate.estimated_mmr}"
    )

    # 校验冻结快照 0 分差（无论查谁，快照内 p_70 分数 100% 恒定）
    p70_in_low_matches = {
        row.estimated_mmr for rec in prof_low.matches for row in rec.team_100 + rec.team_200
        if row.puuid == "p_70" and row.estimated_mmr is not None
    }
    assert not p70_in_low_matches or p70_in_low_matches == {prof_high.estimate.estimated_mmr}
    prof_high_again = est.analyze_player_profile("p_70", "p_70#HN1")
    assert prof_high_again.estimate.estimated_mmr == prof_high.estimate.estimated_mmr

    # 校验未入快照新面孔 Nyström 谱投影
    prof_new = est.analyze_player_profile("p_newcomer", "新面孔#HN1")
    assert prof_new.estimate.estimated_mmr is not None and prof_new.estimate.estimated_mmr >= 1900
    print(f"   Nyström 新面孔投影: {prof_new.estimate.estimated_mmr} ({prof_new.estimate.anchor_source})")

    # 校验低样本拒识（近30天仅 1 场海斗）
    prof_1 = est.analyze_player_profile("p_only_1_game", "低样本#HN1")
    assert prof_1.estimate.estimated_mmr is None
    print(f"   低样本拒识核验: 1场海斗 estimated_mmr={prof_1.estimate.estimated_mmr}")

    # 校验局内 10 人评估（全程零排位 RPC）
    snap = GameSessionSnapshot(
        connected=True, phase="InProgress", my_puuid="p_70", my_name="p_70#HN1",
        allies=[RosterPlayer("ALLY", f"p_{70+i:02d}", "", f"p_{70+i:02d}#HN1", "22", is_self=(i == 0)) for i in range(5)],
        enemies=[RosterPlayer("ENEMY", f"p_{5+i:02d}", "", f"p_{5+i:02d}#HN1", "81") for i in range(5)],
    )
    rep = est.evaluate_session(snap)
    assert rep.ally_avg_mmr > rep.enemy_avg_mmr + 500
    assert len(cache_db.get_snapshot_scores_batch("TJ100", ["p_70"])) == 0
    print(f"   局内 10 人评估 PASS: 己方均分 {rep.ally_avg_mmr} vs 敌方均分 {rep.enemy_avg_mmr} (零排位接口调用)")

    print("4. [v1.2 Memory Guard, WAL Lock-Free Concurrency, Exact Delta & Tiered Sampling Check]")
    test_lcu = LcuConnector(cache_db=cache_db)
    raw_sgp_sample = {
        "json": {
            "gameId": 555001, "gameCreation": now_ms, "gameDuration": 900,
            "gameMode": "KIWI", "queueId": 2400,
            "participants": [
                {"participantId": 1, "puuid": "pu_leak_test", "riotIdGameName": "测试路人", "riotIdTagline": "HN1", "teamId": 100, "championId": 22, "win": True}
            ],
        }
    }
    test_lcu._normalize_sgp_game(raw_sgp_sample, harvest_names=False)
    assert len(test_lcu._known_players) == 0, "采集路径 harvest_names=False 不应写入 _known_players!"
    for i in range(12000):
        test_lcu._register_known_player(f"pu_{i}", f"player_{i}#1")
    assert len(test_lcu._known_players) <= 10000, f"_known_players 超出上限: {len(test_lcu._known_players)}"

    # (a) WAL 无锁并发验证：iter_recent_hyperedges 停在中途时，子线程可立即写入新超边不阻塞
    it_gen = cache_db.iter_recent_hyperedges("HN1", now_ms - 30 * 24 * 3600 * 1000, batch_size=20)
    first_row = next(it_gen)
    assert first_row is not None
    write_ok = threading.Event()
    dup_res = []
    new_edge = (999001, now_ms, tuple(f"w_{i}" for i in range(10)), tuple(f"w_{i}" for i in range(5)))

    def _concurrent_writer():
        ins1 = cache_db.put_hyperedges_batch_new("HN1", [new_edge])
        ins2 = cache_db.put_hyperedges_batch_new("HN1", [new_edge])  # 重复写入应返回空
        dup_res.append((len(ins1), len(ins2)))
        write_ok.set()

    tw = threading.Thread(target=_concurrent_writer)
    tw.start()
    assert write_ok.wait(timeout=1.5), "iter_recent_hyperedges 仍然持锁阻塞了并发写库!"
    tw.join()
    it_gen.close()
    assert dup_res == [(1, 0)], f"精确去重新增返回异常: {dup_res}"

    # (b) _TieredFrontier O(1) 增量计数与数据库实测严格一致
    cut_30 = now_ms - 30 * 24 * 3600 * 1000
    t_cnt, d_cnt = cache_db.count_recent_hyperedges_and_degrees("HN1", cut_30)
    fr_chk = _TieredFrontier()
    fr_chk.load_baseline(t_cnt, d_cnt, set(), 0)
    extra_e = (999002, now_ms, ("w_0", "w_1", "w_2", "w_3", "w_4", "brand_new_u"), ("w_0",))
    ins_rows = cache_db.put_hyperedges_batch_new("HN1", [extra_e])
    for _g, _gc, members, _w in ins_rows:
        fr_chk.add_edge(members)
    db_st = cache_db.get_hyperedge_stats("HN1", cut_30)
    assert fr_chk.total_edges == db_st["total_edges"]
    assert fr_chk.total_players == db_st["total_players"]
    assert fr_chk.active_players_ge3 == db_st["active_players_ge3"]

    # (c) 全量三桶自适应均衡抽样验证（起步期 25/35/40 vs 长跑期 20/30/50）
    deg_3 = Counter(
        {f"hi_{i}": 8 for i in range(400)}
        | {f"mid_{i}": 3 for i in range(400)}
        | {f"lo_{i}": 1 for i in range(400)}
    )
    fr_early = _TieredFrontier()
    fr_early.load_baseline(50_000, deg_3, set(), 0)
    rng_s = random.Random(7)
    early_picks = fr_early.sample_batch(300, rng_s)
    e_hi = sum(1 for u in early_picks if u.startswith("hi_")) / 300.0
    e_mid = sum(1 for u in early_picks if u.startswith("mid_")) / 300.0
    e_lo = sum(1 for u in early_picks if u.startswith("lo_")) / 300.0
    assert e_hi >= 0.15 and e_mid >= 0.20 and e_lo >= 0.25

    fr_late = _TieredFrontier()
    fr_late.load_baseline(250_000, deg_3, set(), 0)
    late_picks = fr_late.sample_batch(300, random.Random(7))
    l_hi = sum(1 for u in late_picks if u.startswith("hi_")) / 300.0
    l_mid = sum(1 for u in late_picks if u.startswith("mid_")) / 300.0
    l_lo = sum(1 for u in late_picks if u.startswith("lo_")) / 300.0
    assert l_hi >= 0.12 and l_mid >= 0.18 and l_lo >= 0.40

    # (d) v1.3 复采不虚增 crawled_players
    c1 = cache_db.mark_crawled_players("HN1", [("cp_1", 10), ("cp_2", 5)])
    c2 = cache_db.mark_crawled_players("HN1", [("cp_1", 12), ("cp_2", 8)])
    assert c1 == 2 and c2 == 0, f"复采虚增: first={c1}, second={c2}"

    # (e) v1.3 严格迭代 2-Core 级联剥离 + scipy LCC 连通分量 + 5 折缺席不跳 0.0
    # 构造带级联尾巴的图：节点 0..7 形成紧密团 (deg>=4)，节点 8..11 为级联链条 (单轮过滤会残留度=1 节点)
    r_list, c_list = [], []
    eid = 0
    for a in range(0, 8):
        b = (a + 1) % 8
        c = (a + 2) % 8
        r_list.extend([a, b, c])
        c_list.extend([eid, eid, eid])
        eid += 1
    # 挂两条尾巴边: (7, 8), (8, 9), (9, 10) -> 10 度=1 剥除后，边(9,10)剩1人被删，9 度跌为1继续剥除
    for u, v in ((7, 8), (8, 9), (9, 10)):
        r_list.extend([u, v])
        c_list.extend([eid, eid])
        eid += 1
    r_np = np.asarray(r_list, dtype=np.int32)
    c_np = np.asarray(c_list, dtype=np.int32)
    lcc_mask, lcc_r = _compute_lcc_int(r_np, c_np, 11, eid)
    assert lcc_r == 1.0 and bool(np.all(lcc_mask))
    ax_2c, _ = _solve_sparse_2core_int(r_np, c_np, 11, eid, seed=42, num_iters=60)
    assert np.all(np.isfinite(ax_2c))

    # (f) 5 折重采样缺席不跳 0.0 验证：加入一个只打 3 场高分对局的玩家 p_edge_3
    tmp_db2 = os.path.join(tempfile.gettempdir(), "hexbox_lite_test_v13_fold.db")
    if os.path.exists(tmp_db2):
        os.remove(tmp_db2)
    db2 = HaidouCacheDB(tmp_db2)
    g_copy = copy.deepcopy(stratified_games)
    # 构造 3 场全落在 mod 5 == 0, 1, 2 的高分段局（保证在 fold=0,1,2 时该玩家缺席其中一场）
    e3_games = []
    for k, gid_e in enumerate((50000, 50005, 50010)):
        gg = copy.deepcopy(g_copy[k])
        gg["gameId"] = gid_e
        gg["participantIdentities"][0]["player"]["puuid"] = "p_edge_3"
        for s in range(1, 10):
            gg["participantIdentities"][s]["player"]["puuid"] = f"p_{70 + (s % 10):02d}"
        e3_games.append(gg)
    db2.put_game_details_batch("HN1", g_copy + e3_games)
    lcu2 = LcuConnector(cache_db=db2)
    est2 = MmrEstimator(db2 and store, lcu2)
    m2 = est2.rebuild_region_snapshot("HN1")
    e3_snap = db2.get_snapshot_scores_batch("HN1", ["p_edge_3"]).get("p_edge_3")
    assert e3_snap is not None and e3_snap["mmr"] is not None, f"3场高分玩家不应被误判抖动过大: {e3_snap}"
    db2.close()
    try:
        os.remove(tmp_db2)
    except Exception:
        pass

    # (g) Nyström 阻尼 1/λ2 补偿验证：λ2=0.80 时高分新面孔投影坐标应比 λ2=1.0 更远离均值 0
    fake_axes = {f"p_{70+i:02d}": 1.5 for i in range(10)}
    fake_sorted = np.linspace(-2.5, 2.5, 500)
    proj_games = []
    for k in range(5):
        gg = copy.deepcopy(stratified_games[k])
        gg["gameId"] = 81000 + k
        gg["participantIdentities"][0]["player"]["puuid"] = "p_nys"
        for s in range(1, 10):
            gg["participantIdentities"][s]["player"]["puuid"] = f"p_{70 + (s % 10):02d}"
        proj_games.append(gg)
    sc_lam1 = est._nystrom_project_player("HN1", "p_nys", proj_games, fake_axes, fake_sorted, {"lambda2": 1.0, "total_edges": 5000})
    sc_lam08 = est._nystrom_project_player("HN1", "p_nys", proj_games, fake_axes, fake_sorted, {"lambda2": 0.80, "total_edges": 5000})
    assert sc_lam08.mmr is not None and sc_lam1.mmr is not None and sc_lam08.mmr > sc_lam1.mmr, (
        f"Nyström 1/λ2 阻尼补偿未生效: lam0.8={sc_lam08.mmr}, lam1.0={sc_lam1.mmr}"
    )

    print(
        f"   PASS: WAL无锁并发 | 复采不虚增 | 严格2-Core与scipy LCC | 5折缺席不跳0({e3_snap['mmr']}) | "
        f"Nyström补偿({sc_lam1.mmr}->{sc_lam08.mmr}) | 起步({e_hi:.0%}/{e_mid:.0%}/{e_lo:.0%}) | 长跑({l_hi:.0%}/{l_mid:.0%}/{l_lo:.0%})"
    )

    print("5. [v1.4 Sample Tier (837 / 3,347), Scheme A Official Calibration & Live-Proj Upgrade Check]")
    assert classify_sample_tier(836) == ("低样本(仅观察)", False, False)
    assert classify_sample_tier(837) == ("中样本", True, False)
    assert classify_sample_tier(3346) == ("中样本", True, False)
    assert classify_sample_tier(3347) == ("高置信", True, True)
    ashe = store.resolve_hero("寒冰射手")
    assert ashe is not None and ashe.games > 3347 and ashe.wins > 0 and ashe.is_high_conf

    # 验证低样本 (<837) 海克斯在选牌引擎中不进入推荐且不抢占 is_best
    reco_t = AugmentRecoEngine(store)
    aug_names = list(store.augments_by_name.keys())[:2]
    low_aug = store.augments_by_name[aug_names[0]]
    mid_aug = store.augments_by_name[aug_names[1]]
    saved_a = (low_aug.tier, low_aug.games, low_aug.sample_tier, low_aug.can_recommend, low_aug.is_high_conf)
    saved_b = (mid_aug.tier, mid_aug.games, mid_aug.sample_tier, mid_aug.can_recommend, mid_aug.is_high_conf)
    try:
        low_aug.tier, low_aug.games = 1, 500
        low_aug.sample_tier, low_aug.can_recommend, low_aug.is_high_conf = classify_sample_tier(500)
        mid_aug.tier, mid_aug.games = 3, 1200
        mid_aug.sample_tier, mid_aug.can_recommend, mid_aug.is_high_conf = classify_sample_tier(1200)
        evs = reco_t.evaluate_cards([low_aug.name, mid_aug.name])
        assert evs[0].is_low_sample and evs[0].grade == "低样本(仅观察)" and not evs[0].is_best
        assert (not evs[1].is_low_sample) and evs[1].is_best
    finally:
        low_aug.tier, low_aug.games, low_aug.sample_tier, low_aug.can_recommend, low_aug.is_high_conf = saved_a
        mid_aug.tier, mid_aug.games, mid_aug.sample_tier, mid_aug.can_recommend, mid_aug.is_high_conf = saved_b

    # 验证方案 A 官网真值标尺校准（零主观参数：未配置时不偏移，配置后严格保序对齐）
    had_cal = os.path.exists(CALIBRATION_FILE)
    cal_backup = open(CALIBRATION_FILE, "rb").read() if had_cal else None
    try:
        if os.path.exists(CALIBRATION_FILE):
            os.remove(CALIBRATION_FILE)
        est._calib_cache.clear()
        cal_empty = est.get_scale_calibration("HN1")
        assert not cal_empty.active and cal_empty.slope == 1.0 and cal_empty.intercept == 0.0
        raw_high = est.analyze_player_profile("p_70", "p_70#HN1").estimate.estimated_mmr
        raw_low = est.analyze_player_profile("p_05", "p_05#HN1").estimate.estimated_mmr

        cal_on = est.save_calibration_anchors("HN1", [
            {"puuid": "p_05", "display_name": "p_05#HN1", "official_mmr": 1200},
            {"puuid": "p_70", "display_name": "p_70#HN1", "official_mmr": 2700},
        ])
        assert cal_on.active and cal_on.matched_count == 2
        ch = est.analyze_player_profile("p_70", "p_70#HN1").estimate.estimated_mmr
        cl = est.analyze_player_profile("p_05", "p_05#HN1").estimate.estimated_mmr
        assert ch is not None and cl is not None and abs(ch - 2700) <= 20 and abs(cl - 1200) <= 20 and ch > cl
        est.save_calibration_anchors("HN1", [])
        restored_high = est.analyze_player_profile("p_70", "p_70#HN1").estimate.estimated_mmr
        assert restored_high == raw_high
        print(f"   PASS: 三档门槛(837/3347)生效 | 低样本不进推荐 | 方案A校准({raw_low},{raw_high})->({cl},{ch})并可一键复原({restored_high})")
    finally:
        if had_cal and cal_backup is not None:
            with open(CALIBRATION_FILE, "wb") as f:
                f.write(cal_backup)
        elif os.path.exists(CALIBRATION_FILE):
            os.remove(CALIBRATION_FILE)
        est._calib_cache.clear()

    # 验证低样本快照 (<15场) 在实时拿到更多本人对局时自动升级为完整对局 Nyström 投影
    with cache_db._lock:
        cache_db._conn.execute(
            "INSERT OR REPLACE INTO spectral_snapshot_v1 (region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("HN1", "p_newcomer", 0.0, 1367, 1100, 1600, "较少", 3, int(time.time())),
        )
        cache_db._conn.commit()
    cache_db.invalidate_player("HN1", "p_newcomer")
    prof_up = est.analyze_player_profile("p_newcomer", "新面孔#HN1")
    assert prof_up.estimate.estimated_mmr is not None and "Nyström" in prof_up.estimate.anchor_source

    from hex_score import (
        calc_hex_score,
        calc_item_hex_score,
        calc_stage_hex_score,
        calc_weighted_augment_hex_score,
        dedup_game_items_with_tear_merge,
        wilson_lower_bound,
    )
    print("5.5 [v1.5 HexScore Wilson95, Weighted Augment, 65/35 Item, Tear Merge & Inactive Historical Fallback]")
    # (1) Wilson 95% 置信下界防小样本虚高：30场60%胜率 绝不能排在 20,000场55%胜率 前面
    hs_small, wl_small, lift_small = calc_hex_score(18, 30, 0.50)
    hs_large, wl_large, lift_large = calc_hex_score(11000, 20000, 0.50)
    assert wl_small < wl_large and hs_small < hs_large, (
        f"小样本60%(30场)不应高于大样本55%(2万场): small=({hs_small},{wl_small}), large=({hs_large},{wl_large})"
    )

    # (2) 全强化符文按实际搭配场次加权，绝不按各英雄等权平均
    w_hs, w_low, _w_lift, w_tot = calc_weighted_augment_hex_score([
        (9, 10, 0.50),        # 冷门英雄偶发 90% 胜率
        (5000, 10000, 0.50),  # 热门英雄 50% 胜率
    ])
    assert w_tot == 10010 and w_low < 0.515, f"冷门英雄偶发高胜率不应虚抬加权总评: w_low={w_low}, w_hs={w_hs}"

    # (3) 分轮次 HexScore 采用同一公式（轮次基准替换）
    st_hs, st_wl, st_lift = calc_stage_hex_score(1200, 2000, 0.52)
    assert st_wl > 0.52 and st_lift > 0 and st_hs > 55.0

    # (4) 女神泪三系合并统计：大天使(3003)/炽天使(3040)、魔宗(3004)/魔切(3042)、凛冬(3119)/末日寒冬(3121)
    merged_items = dedup_game_items_with_tear_merge([3003, 3040, 3004, 3042, 3119, 3121, 3089])
    assert merged_items == ["3003", "3004", "3119", "3089"], f"女神泪三系合并失败: {merged_items}"

    # (5) 装备 HexScore 65/35 构成 + 小样本向中间收缩
    it_small = calc_item_hex_score("3040", "炽天使之拥", 21, 30, 5000, 10000, [0.50, 0.52, 0.49])
    it_large = calc_item_hex_score("3040", "炽天使之拥", 2800, 4000, 5000, 10000, [0.50, 0.52, 0.49])
    assert it_small.item_id == "3003" and it_small.is_tear_merged and not it_small.can_recommend
    assert it_large.is_high_conf and it_large.shrunk_win_diff > it_small.shrunk_win_diff * 2.5
    assert it_large.hex_score > it_small.hex_score

    # (6) 近 30 天不活跃玩家：用 30 天前历史有效海斗做只读参考估算（不污染近 30 天超图，不写活跃锁定表）
    old_ts_ms = now_ms - 45 * 24 * 3600 * 1000
    hist_games_p = []
    for k in range(5):
        gg = copy.deepcopy(stratified_games[k])
        gg["gameId"] = 99000 + k
        gg["gameCreation"] = old_ts_ms - k * 3600 * 1000
        gg["participantIdentities"][0]["player"]["puuid"] = "p_inactive_hist"
        for s in range(1, 10):
            gg["participantIdentities"][s]["player"]["puuid"] = f"p_{70 + (s % 10):02d}"
        hist_games_p.append(gg)
    edge_before = cache_db.get_hyperedge_stats("HN1", now_ms - 30 * 24 * 3600 * 1000)["total_edges"]
    # 模拟该玩家只有 45 天前的历史海斗
    orig_gh = mock_lcu.get_match_history
    def _hist_mock_gh(puuid, count=60, enrich_details=0):
        if puuid == "p_inactive_hist":
            return hist_games_p
        return orig_gh(puuid, count=count, enrich_details=enrich_details)
    mock_lcu.get_match_history = _hist_mock_gh
    try:
        prof_hist = est.analyze_player_profile("p_inactive_hist", "老兵回归#HN1")
        assert prof_hist.estimate.estimated_mmr is not None and prof_hist.estimate.is_historical
        assert prof_hist.estimate.confidence_label == "历史参考"
        assert "历史参考" in prof_hist.estimate.anchor_source
        # 确认 45 天前的历史对局绝对没有写进近 30 天超边表，且未写进活跃锁定表
        edge_after = cache_db.get_hyperedge_stats("HN1", now_ms - 30 * 24 * 3600 * 1000)["total_edges"]
        assert edge_after == edge_before, "30天前历史对局不应被写入近30天超边池!"
        assert "p_inactive_hist" not in cache_db.get_spectral_scores_batch("HN1", ["p_inactive_hist"])
        # 确认详细战绩行携带 hero_id / item_ids / augment_ids 与参团率
        assert prof_hist.matches and prof_hist.matches[0].my_row.hero_id != ""
    finally:
        mock_lcu.get_match_history = orig_gh

    print(
        f"   PASS: Wilson95/EB压分(30场60%={hs_small} < 2万场55%={hs_large}) | 场次加权({w_low:.3f}) | "
        f"女神泪三系合并 | 装备65/35收缩({it_small.hex_score}<{it_large.hex_score}) | "
        f"30天不活跃历史参考(~{prof_hist.estimate.estimated_mmr})"
    )

    print("5.6 [v1.6.1 Audit Fixes: Wilson95 z=1.96, Equal-Weight 30d Hypergraph, Robust Calib, Zlib & Frontier]")
    from data_loader import HeroInfo
    from hex_score import is_completed_item
    # (1) 严格对齐官方 Wilson 95% 置信下界 (z=1.96)：30场60%下界=42.3%，远低于20,000场55%下界=54.3%
    hs_30, wl_30, _ = calc_hex_score(18, 30, 0.50)
    hs_20k, wl_20k, _ = calc_hex_score(11000, 20000, 0.50)
    assert abs(wl_30 - wilson_lower_bound(18, 30, z=1.96)) < 1e-3 and hs_30 < hs_20k - 40.0, (
        f"Wilson 95% (z=1.96) 核验异常: 30场60%=({hs_30},{wl_30}), 2万场55%=({hs_20k},{wl_20k})"
    )
    # (2) 装备空样本门控修复 + 成装过滤（排除鞋子/散件）
    it_zero = calc_item_hex_score("3089", "灭世者的死亡之帽", 0, 0, 5000, 10000, [])
    assert not it_zero.can_recommend, "n1<=0 不得绕过低样本门槛返回 can_recommend=True!"
    assert not is_completed_item("1001") and not is_completed_item("3006") and is_completed_item("3003") and is_completed_item("3040")
    # (3) 选牌全局海克斯基准口径对齐：强势英雄(56%) vs 弱势英雄(44%) 不应改变全局海克斯 base_score
    hi_hero = HeroInfo(id="991", name="强势测试", win_rate=0.56, pick_rate=0.05)
    lo_hero = HeroInfo(id="992", name="弱势测试", win_rate=0.44, pick_rate=0.05)
    test_aug = store.augments_by_name[list(store.augments_by_name.keys())[0]]
    sv_aug = (test_aug.games, test_aug.wins)
    try:
        test_aug.games, test_aug.wins = 5000, 2600  # 全局 52% 胜率
        ev_hi = reco_t.evaluate_cards([test_aug.name], my_hero=hi_hero)[0]
        ev_lo = reco_t.evaluate_cards([test_aug.name], my_hero=lo_hero)[0]
        assert ev_hi.base_score == ev_lo.base_score and ev_hi.base_score > 65.0, (
            f"全局海克斯基准分被英雄胜率错配扭曲: hi={ev_hi.base_score}, lo={ev_lo.base_score}"
        )
    finally:
        test_aug.games, test_aug.wins = sv_aug
    # (4) 连续线性插值分位 + 单场表现分对低参团混子折减 & 护盾/控制加分
    p_a = store.get_benchmark_percentile(ashe.id, "damage", 1500.0)
    p_b = store.get_benchmark_percentile(ashe.id, "damage", 1560.0)
    assert p_b >= p_a
    s_low_kp = est._calc_single_hex_score(ashe.id, 15.0, 4, 0, 2, 18000, 12000, 1000, kp=0.25)
    s_hi_kp = est._calc_single_hex_score(ashe.id, 15.0, 4, 0, 2, 18000, 12000, 1000, kp=0.85)
    assert s_hi_kp > s_low_kp + 4.0, f"参团率修正未拉开差距: hi_kp={s_hi_kp}, lo_kp={s_low_kp}"
    s_sup_no = est._calc_single_hex_score(ashe.id, 15.0, 1, 3, 18, 9000, 14000, 3000, kp=0.75, shielded=0, cc_time=0)
    s_sup_yes = est._calc_single_hex_score(ashe.id, 15.0, 1, 3, 18, 9000, 14000, 3000, kp=0.75, shielded=10000, cc_time=55)
    assert s_sup_yes > s_sup_no + 5.0, f"护盾/控制时长未纳入辅助评估: yes={s_sup_yes}, no={s_sup_no}"
    # (5) 稳健校准斜率限幅 [0.70, 1.35] 与离群点抗干扰
    try:
        cal_rob = est.save_calibration_anchors("HN1", [
            {"puuid": "p_05", "display_name": "p_05#HN1", "official_mmr": 900},
            {"puuid": "p_25", "display_name": "p_25#HN1", "official_mmr": 1400},
            {"puuid": "p_50", "display_name": "p_50#HN1", "official_mmr": 1850},
            {"puuid": "p_70", "display_name": "p_70#HN1", "official_mmr": 2400},
            {"puuid": "p_10", "display_name": "p_10#HN1", "official_mmr": 4200},  # 故意塞入极端过期离群锚点
        ])
        assert 0.70 <= cal_rob.slope <= 1.35, f"稳健校准斜率越界: {cal_rob.slope}"
        assert cal_rob.matched_count == 4, f"MAD 未剔除极端离群锚点: matched={cal_rob.matched_count}"
    finally:
        if had_cal and cal_backup is not None:
            with open(CALIBRATION_FILE, "wb") as f:
                f.write(cal_backup)
        elif os.path.exists(CALIBRATION_FILE):
            os.remove(CALIBRATION_FILE)
        est._calib_cache.clear()
    # (6) game_details_v2 zlib 压缩 BLOB 与增量 hero_item_agg_v1 验证
    with cache_db._lock:
        raw_blob = cache_db._conn.execute("SELECT json_text FROM game_details_v2 LIMIT 1").fetchone()
    assert raw_blob is not None and isinstance(raw_blob[0], (bytes, bytearray)), "game_details_v2 未启用 zlib BLOB 压缩!"
    h_tot_agg, _h_it_agg = cache_db.load_hero_item_agg("HN1")
    assert len(h_tot_agg) > 0, "hero_item_agg_v1 增量聚合表未写入!"
    print(
        f"   PASS: Wilson95(30场60%={hs_30}<2万场55%={hs_20k}) | 全局选牌口径一致({ev_hi.base_score}) | "
        f"参团/护盾评估({s_low_kp}->{s_hi_kp}, {s_sup_no}->{s_sup_yes}) | 稳健校准剔离群(slope={cal_rob.slope:.3f}) | zlib压缩+增量表"
    )

    print("5.9 [v1.7 Full-Graph Party Correction & Equal-Weight Nyström Check]")
    rng_pm = np.random.default_rng(123)
    n_pm_p = 100
    true_skill = np.linspace(-2.0, 2.0, n_pm_p)
    pm_rows, pm_cols, pm_win = [], [], []
    pm_eid = 0
    for _ in range(300):
        c_skill = float(rng_pm.uniform(-1.8, 1.8))
        dists = np.abs(true_skill - c_skill) + rng_pm.normal(0.0, 0.22, size=n_pm_p)
        picked = np.argsort(dists)[:10].tolist()
        rng_pm.shuffle(picked)
        w_side = picked[:5]
        l_side = picked[5:]
        if float(np.mean(true_skill[w_side])) < float(np.mean(true_skill[l_side])) and rng_pm.random() < 0.7:
            w_side, l_side = l_side, w_side
        for u in w_side:
            pm_rows.append(u)
            pm_cols.append(pm_eid)
            pm_win.append(1)
        for u in l_side:
            pm_rows.append(u)
            pm_cols.append(pm_eid)
            pm_win.append(0)
        pm_eid += 1
    mid_pool = list(range(38, 63))
    for _ in range(20):
        others = rng_pm.choice(mid_pool, size=8, replace=False).tolist()
        w_side = [88, 12] + others[:3]
        l_side = others[3:]
        for u in w_side:
            pm_rows.append(u)
            pm_cols.append(pm_eid)
            pm_win.append(1)
        for u in l_side:
            pm_rows.append(u)
            pm_cols.append(pm_eid)
            pm_win.append(0)
        pm_eid += 1
    pm_r_np = np.asarray(pm_rows, dtype=np.int32)
    pm_c_np = np.asarray(pm_cols, dtype=np.int32)
    pm_w_np = np.asarray(pm_win, dtype=np.uint8)
    pinfo = _extract_5v5_and_parties(pm_r_np, pm_c_np, pm_w_np, pm_eid)
    assert pinfo is not None and pinfo["premade_pairs"] >= 1, f"固定双排未被检出: {pinfo}"
    pm_act = np.bincount(pm_r_np, minlength=n_pm_p) >= 3
    ax_p1, lam_p1 = _solve_party_corrected_axis(
        pinfo["tw"], pinfo["tl"], pinfo["w_psize"], pinfo["l_psize"],
        pinfo["w_reach"], pinfo["l_reach"], n_pm_p, pm_act, seed=42, num_iters=80, decouple_alpha=0.45
    )
    ax_p2, _ = _solve_party_corrected_axis(
        pinfo["tw"], pinfo["tl"], pinfo["w_psize"], pinfo["l_psize"],
        pinfo["w_reach"], pinfo["l_reach"], n_pm_p, pm_act, seed=2026, num_iters=80, decouple_alpha=0.45
    )
    if float(np.dot(ax_p1, true_skill)) < 0:
        ax_p1 = -ax_p1
    if float(np.dot(ax_p2, true_skill)) < 0:
        ax_p2 = -ax_p2
    pm_corr_init = abs(float(np.corrcoef(ax_p1[pm_act], ax_p2[pm_act])[0, 1]))
    pm_corr_true = float(np.corrcoef(ax_p1[pm_act], true_skill[pm_act])[0, 1])
    assert pm_corr_init > 0.99, f"组队修正双初值收敛一致性不足: {pm_corr_init}"
    assert pm_corr_true > 0.92, f"组队修正轴与真实分段相关性不足: {pm_corr_true}"
    assert ax_p1[88] - ax_p1[12] > 1.5, f"大神(88)与低分朋友(12)未被有效拆解: {ax_p1[88]:.2f} vs {ax_p1[12]:.2f}"
    print(
        f"   PASS: 全图组队修正检出={pinfo['premade_pairs']}对 | 双初值一致={pm_corr_init:.4f} | "
        f"真实相关性={pm_corr_true:.4f} | 大神vs低分友拆解=({ax_p1[88]:+.2f} vs {ax_p1[12]:+.2f}) | λ2={lam_p1:.3f}"
    )

    # 校验 v1.9 全局车队均值 CG 联立方程：高分大神(92, 单排在高分) 带 0 单排萌新(100, 从未单排) 双排中分段 25 场，
    # CG 联立方程必须把大神稳在高分段 (+1.0 以上)，同时把 0 单排萌新精准反解回低分段 (-0.7 以下)！
    pm2_rows, pm2_cols, pm2_win = list(pm_rows), list(pm_cols), list(pm_win)
    pm2_eid = pm_eid
    for _ in range(15):
        # 大神 92 在高分段 (85..99) 打单排
        hi_others = rng_pm.choice([u for u in range(84, 100) if u != 92], size=9, replace=False).tolist()
        for u in [92] + hi_others[:4]:
            pm2_rows.append(u); pm2_cols.append(pm2_eid); pm2_win.append(1)
        for u in hi_others[4:]:
            pm2_rows.append(u); pm2_cols.append(pm2_eid); pm2_win.append(0)
        pm2_eid += 1
    for _ in range(25):
        # 大神 92 带 0 单排萌新 100 在中分段 (40..60) 双排
        mid_others = rng_pm.choice(list(range(40, 62)), size=8, replace=False).tolist()
        for u in [92, 100] + mid_others[:3]:
            pm2_rows.append(u); pm2_cols.append(pm2_eid); pm2_win.append(1)
        for u in mid_others[3:]:
            pm2_rows.append(u); pm2_cols.append(pm2_eid); pm2_win.append(0)
        pm2_eid += 1
    r2_np = np.asarray(pm2_rows, dtype=np.int32)
    c2_np = np.asarray(pm2_cols, dtype=np.int32)
    w2_np = np.asarray(pm2_win, dtype=np.uint8)
    pinfo2 = _extract_5v5_and_parties(r2_np, c2_np, w2_np, pm2_eid)
    assert pinfo2 is not None
    act2 = np.bincount(r2_np, minlength=101) >= 3
    ax_cg, _ = _solve_party_corrected_axis(
        pinfo2["tw"], pinfo2["tl"], pinfo2["w_psize"], pinfo2["l_psize"],
        pinfo2["w_reach"], pinfo2["l_reach"], 101, act2, seed=42, num_iters=80, cg_lambda=0.65
    )
    if float(np.dot(ax_cg[:100], true_skill)) < 0:
        ax_cg = -ax_cg
    ax_no_cg, _ = _solve_party_corrected_axis(
        pinfo2["tw"], pinfo2["tl"], pinfo2["w_psize"], pinfo2["l_psize"],
        pinfo2["w_reach"], pinfo2["l_reach"], 101, act2, seed=42, num_iters=80, cg_lambda=0.0
    )
    if float(np.dot(ax_no_cg[:100], true_skill)) < 0:
        ax_no_cg = -ax_no_cg
    assert ax_cg[92] > 1.0, f"CG联立未能把高分带妹大神锚在高分: {ax_cg[92]:.2f}"
    assert ax_cg[100] < -0.50 and ax_cg[100] < ax_no_cg[100] - 0.30, (
        f"CG联立未能显著压低0单排被带方: cg={ax_cg[100]:.2f} vs no_cg={ax_no_cg[100]:.2f}"
    )
    print(
        f"   PASS: CG联立方程 0单排被带方反解 | 大神(92)={ax_cg[92]:+.2f} vs "
        f"0单排搭档(100)={ax_cg[100]:+.2f} (原单步={ax_no_cg[100]:+.2f})"
    )
    # 校验高场次参照 CDF 映射：参照池为 [-2..+2] 均匀分布，哪怕混入大量 0.0 低场次堆叠点也不改变中位与端点映射
    ax_ref_test = np.concatenate([np.linspace(-2.0, 2.0, 1001), np.zeros(3000)])
    sc_ref_clean = _scores_from_axis_subset(ax_ref_test, np.array([0, 500, 1000]), ref_idx=np.arange(1001))
    assert abs(sc_ref_clean[1] - 1367.0) <= 5.0 and sc_ref_clean[2] > 2800.0 and sc_ref_clean[0] < 300.0, (
        f"高场次参照CDF映射异常: {sc_ref_clean}"
    )
    print(f"   PASS: 高场次参照CDF抗堆叠 | 低={sc_ref_clean[0]:.0f}, 中位={sc_ref_clean[1]:.0f}, 顶={sc_ref_clean[2]:.0f}")

    # 同步校验 _nystrom_project_player 已对齐主模型：同车队权重=0 + 5v5 队均残差解耦 + 1/k 加权 + 同队占比>=85%
    def _mk_5v5_game(gid: int, t100_pus: list, t200_pus: list) -> dict:
        all_pus = t100_pus + t200_pus
        return {
            "gameId": gid,
            "queueId": 2400,
            "gameDuration": 900,
            "gameCreation": int(time.time() * 1000) - 3600_000,
            "participantIdentities": [
                {"participantId": i + 1, "player": {"puuid": pu, "gameName": pu, "tagLine": "001"}}
                for i, pu in enumerate(all_pus)
            ],
            "participants": [
                {"participantId": i + 1, "teamId": 100 if i < 5 else 200, "championId": 22, "stats": {"win": i < 5}}
                for i in range(10)
            ],
        }

    nys_sorted = np.linspace(-2.5, 2.5, 1000)
    nys_axes = {
        "god_mate": 2.0,
        "low_mate": -2.0,
        "lo_pm_0": -1.5, "lo_pm_1": -1.5, "lo_pm_2": -1.5, "lo_pm_3": -1.5,
    }
    for i in range(6):
        for j in range(3):
            nys_axes[f"pub_{i}_{j}"] = 0.0
        for j in range(5):
            nys_axes[f"opp_hi_{i}_{j}"] = 0.1
            nys_axes[f"opp_lo_{i}_{j}"] = -0.1
            nys_axes[f"lo_op_{i}_{j}"] = -1.5
        for j in range(9):
            nys_axes[f"hi_{i}_{j}"] = 1.5

    mid_mmr_ref = est._axis_val_to_mmr(nys_sorted, 0.0)
    boosted_games = [
        _mk_5v5_game(
            91000 + i,
            ["p_low_new", "god_mate", f"pub_{i}_0", f"pub_{i}_1", f"pub_{i}_2"],
            [f"opp_hi_{i}_{j}" for j in range(5)],
        )
        for i in range(6)
    ]
    booster_games = [
        _mk_5v5_game(
            92000 + i,
            ["p_hi_new", "low_mate", f"pub_{i}_0", f"pub_{i}_1", f"pub_{i}_2"],
            [f"opp_lo_{i}_{j}" for j in range(5)],
        )
        for i in range(6)
    ]
    sc_boosted = est._nystrom_project_player("HN1", "p_low_new", boosted_games, nys_axes, nys_sorted, {"lambda2": 1.0})
    sc_booster = est._nystrom_project_player("HN1", "p_hi_new", booster_games, nys_axes, nys_sorted, {"lambda2": 1.0})
    assert sc_boosted.mmr is not None and sc_booster.mmr is not None
    assert sc_boosted.mmr < mid_mmr_ref - 80, f"低分抱大神新面孔未被队均解耦拉低: {sc_boosted.mmr} vs mid={mid_mmr_ref}"
    assert sc_booster.mmr > mid_mmr_ref + 80, f"高分带低分友新面孔未被队均解耦拉高: {sc_booster.mmr} vs mid={mid_mmr_ref}"
    assert sc_booster.mmr - sc_boosted.mmr > 180, f"带妹与抱大腿双向拆解幅度不足: {sc_booster.mmr} vs {sc_boosted.mmr}"

    # 校验 1/k 单局加权：3场高分单排(w=1.0) + 3场低分五黑(w=0.2) 应显著偏向单排高分
    mix_games = [
        _mk_5v5_game(
            93000 + i,
            ["p_mix", f"hi_{i}_0", f"hi_{i}_1", f"hi_{i}_2", f"hi_{i}_3"],
            [f"hi_{i}_4", f"hi_{i}_5", f"hi_{i}_6", f"hi_{i}_7", f"hi_{i}_8"],
        )
        for i in range(3)
    ] + [
        _mk_5v5_game(
            93100 + i,
            ["p_mix", "lo_pm_0", "lo_pm_1", "lo_pm_2", "lo_pm_3"],
            [f"lo_op_{i}_{j}" for j in range(5)],
        )
        for i in range(3)
    ]
    sc_mix = est._nystrom_project_player("HN1", "p_mix", mix_games, nys_axes, nys_sorted, {"lambda2": 1.0})
    assert sc_mix.mmr is not None and sc_mix.mmr > mid_mmr_ref + 300, f"1/k 车队信息量加权未生效: {sc_mix.mmr}"

    # 校验高分偶遇撞车（同队3场 + 对面3场，占比50%<85%）不被误判为固定开黑好友
    clash_games = [
        _mk_5v5_game(
            94000 + i,
            ["p_clash", "stranger_x", f"pub_{i}_0", f"pub_{i}_1", f"pub_{i}_2"],
            [f"opp_hi_{i}_{j}" for j in range(5)],
        )
        for i in range(3)
    ] + [
        _mk_5v5_game(
            94100 + i,
            ["p_clash", f"pub_{i}_0", f"pub_{i}_1", f"pub_{i}_2", f"opp_hi_{i}_0"],
            ["stranger_x", f"opp_hi_{i}_1", f"opp_hi_{i}_2", f"opp_hi_{i}_3", f"opp_hi_{i}_4"],
        )
        for i in range(3)
    ]
    pm_clash, _, _ = est._find_frequent_allies("p_clash", clash_games, min_coplay=3, min_same_ratio=0.85)
    assert "stranger_x" not in pm_clash, f"同队3/对面3偶遇路人被误判为开黑: {pm_clash}"
    print(
        f"   PASS: Nyström 组队对齐 | 抱大腿拆解={sc_boosted.mmr} (<{mid_mmr_ref}) | "
        f"带妹拆解={sc_booster.mmr} (>{mid_mmr_ref}) | 1/k混合加权={sc_mix.mmr} | 撞车防误判OK"
    )

    # 校验 v1.8.1 快照老玩家 (games_count>=15) 新打 >=5 场海斗自动增量实时刷新 + <5 场保持冻结不变
    snap_built_s = int(time.time()) - 3600
    fake_meta_inc = {"region": "HN1", "built_at": snap_built_s, "total_edges": 10000, "lambda2": 0.94}
    with cache_db._lock:
        cache_db._conn.execute(
            """
            INSERT OR REPLACE INTO spectral_snapshot_v1
            (region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("HN1", "p_vet_inc", 0.0, 1367, 1300, 1430, "较充足", 25, snap_built_s),
        )
        cache_db._conn.commit()
    old_ts_ms = (snap_built_s - 7200) * 1000
    new_ts_ms = (snap_built_s + 1800) * 1000
    vet_games_few_new = []
    for i in range(4):
        gg = _mk_5v5_game(95000 + i, ["p_vet_inc", f"hi_{i}_0", f"hi_{i}_1", f"hi_{i}_2", f"hi_{i}_3"], [f"hi_{i}_4", f"hi_{i}_5", f"hi_{i}_6", f"hi_{i}_7", f"hi_{i}_8"])
        gg["gameCreation"] = new_ts_ms + i * 1000
        vet_games_few_new.append(gg)
    for i in range(2):
        gg = _mk_5v5_game(95100 + i, ["p_vet_inc", f"hi_{i}_0", f"hi_{i}_1", f"hi_{i}_2", f"hi_{i}_3"], [f"hi_{i}_4", f"hi_{i}_5", f"hi_{i}_6", f"hi_{i}_7", f"hi_{i}_8"])
        gg["gameCreation"] = old_ts_ms + i * 1000
        vet_games_few_new.append(gg)
    sc_vet_stay = est._resolve_player_score("HN1", "p_vet_inc", "老玩家#1", vet_games_few_new, fake_meta_inc, nys_axes, nys_sorted)
    assert sc_vet_stay.mmr == 1367, f"仅新打4场时老玩家不应跳过冻结快照: {sc_vet_stay}"

    gg5 = _mk_5v5_game(95005, ["p_vet_inc", "hi_4_0", "hi_4_1", "hi_4_2", "hi_4_3"], ["hi_4_4", "hi_4_5", "hi_4_6", "hi_4_7", "hi_4_8"])
    gg5["gameCreation"] = new_ts_ms + 5000
    vet_games_5new = vet_games_few_new + [gg5]
    sc_vet_upd = est._resolve_player_score("HN1", "p_vet_inc", "老玩家#1", vet_games_5new, fake_meta_inc, nys_axes, nys_sorted)
    assert sc_vet_upd.mmr is not None and sc_vet_upd.mmr > 1800, f"新打>=5场未触发实时增量刷新: {sc_vet_upd}"
    assert "新局实时刷新" in sc_vet_upd.source_text, f"来源说明未标注增量刷新: {sc_vet_upd.source_text}"
    print(f"   PASS: 快照老玩家增量刷新 | +4场保持冻结({sc_vet_stay.mmr}) -> +5场自动实时刷新({sc_vet_upd.mmr})")

    print("6. [Version Sync Override Hook Check]")
    backup_path = os.path.join(LOCAL_UPDATES_DIR, "client_sync_override.json")
    had_backup = os.path.exists(backup_path)
    backup_bytes = open(backup_path, "rb").read() if had_backup else None
    try:
        sync_mock_lcu = MagicMock()
        sync_mock_lcu.discover = MagicMock(return_value=True)
        sync_mock_lcu.fetch_client_version_and_assets = MagicMock(return_value={
            "game_version": "16.99.test",
            "champions": [{"id": "9999", "name": "测试新英雄", "title": "测试称号"}],
            "items": {"99999": "测试新装备"},
            "augments": {"88888": "测试新海克斯"},
        })
        ok, sync_msg = store.sync_from_lcu(sync_mock_lcu)
        assert ok and store.game_version == "16.99.test"
        assert store.resolve_hero("9999") is not None
        assert store.get_item_name("99999") == "测试新装备"
        assert store.get_augment_name_by_id("88888") == "测试新海克斯"
        print(f"   PASS: {sync_msg}")
    finally:
        if had_backup and backup_bytes is not None:
            with open(backup_path, "wb") as f:
                f.write(backup_bytes)
        elif os.path.exists(backup_path):
            os.remove(backup_path)
        store.reload_all()

    print("7. [UI Smoke & F8 Manual Toggle Independence Check]")
    setup_high_dpi()
    ocr = LocalAugmentOcr(store)
    reco = AugmentRecoEngine(store)
    app = QApplication(sys.argv)
    win = MainControlWindow(store, reco, ocr, mock_lcu, est)
    win._auto_synced_version = True  # 防止 UI 冒烟测试后台改写生产 client_sync_override.json
    win.show()
    win._on_profile_loaded(prof_high)
    win._on_mmr_report(rep)

    # 关闭自动弹出开关后，局内按 F8 仍必须能手动唤出与隐藏！
    win.sw_roster.set_enabled(False) if hasattr(win.sw_roster, "set_enabled") else win._on_roster_switch_toggled(False)
    win.sw_roster.enabled = False
    assert not win.roster_overlay.isVisible()
    win._last_f8_ts = 0.0
    win.toggle_roster_overlay()
    assert win.roster_overlay.isVisible(), "关闭主界面开关后 F8 未能唤出隐藏分浮窗!"
    win._last_f8_ts = 0.0
    win.toggle_roster_overlay()
    assert not win.roster_overlay.isVisible(), "再次按 F8 未能隐藏浮窗!"
    print("   PASS: 关闭主界面开关后 F8 仍可随时手动置顶唤出/隐藏！")

    # 顺手触发选牌浮窗渲染、几何零重叠、点 × 关闭与拖拽位置记忆校验
    ocr.refresh_vocab()
    sample_cards = reco.evaluate_cards(list(store.augments_by_name.keys())[:3], my_hero=ashe, stage=2)
    scr0 = app.primaryScreen()
    dpr0 = scr0.devicePixelRatio() if scr0 else 1.0
    geo0 = scr0.availableGeometry() if scr0 else None
    sim_game_rect = (
        (0, 0, int(round(geo0.width() * dpr0)), int(round(geo0.height() * dpr0)))
        if geo0 else (0, 0, 1920, 1080)
    )
    win.roster_overlay.reset_user_position()
    win.roster_overlay.update_report(rep)
    win.roster_overlay._position_left_hud(sim_game_rect)
    win.roster_overlay.show_topmost()
    win.augment_overlay.reset_user_position()
    win.augment_overlay.update_evaluations(
        sample_cards, my_hero=ashe, picked_augments=[], stage=2, phys_win_rect=sim_game_rect
    )
    assert win.augment_overlay.isVisible() and win.roster_overlay.isVisible()
    # 验证两者已移除鼠标穿透且保留无焦点抢占标志
    from PyQt5.QtCore import Qt as _Qt
    assert not bool(win.roster_overlay.windowFlags() & _Qt.WindowTransparentForInput)
    assert not bool(win.augment_overlay.windowFlags() & _Qt.WindowTransparentForInput)
    assert bool(win.roster_overlay.windowFlags() & _Qt.WindowDoesNotAcceptFocus)
    assert bool(win.augment_overlay.windowFlags() & _Qt.WindowDoesNotAcceptFocus)
    # 验证隐藏分窄幅紧凑停靠左上角偏下，且与居中选牌面板零重叠
    r_geo = win.roster_overlay.geometry()
    a_geo = win.augment_overlay.geometry()
    assert r_geo.width() <= 390, f"隐藏分面板过宽: {r_geo.width()}"
    assert r_geo.x() <= 40 and r_geo.y() >= 140, f"隐藏分未停靠左上角偏下: {r_geo}"
    assert not r_geo.intersects(a_geo), f"隐藏分与选牌面板发生叠放! roster={r_geo}, aug={a_geo}"
    # 校验选牌浮窗内三张评分卡与游戏三张海克斯卡中心横坐标 (30.83% / 50.00% / 69.22%) 1:1 严格对齐
    app.processEvents()
    slot_centers = []
    for i_c in range(win.augment_overlay.cards_layout.count()):
        w_c = win.augment_overlay.cards_layout.itemAt(i_c).widget()
        if w_c is not None:
            g_pos = w_c.mapToGlobal(w_c.rect().center())
            slot_centers.append(g_pos.x())
    if len(slot_centers) == 3:
        from overlay_ui import phys_to_logical_rect as _p2l
        _lx, _ly, _lw, _lh = _p2l(*sim_game_rect)
        _eff_w = min(float(_lw), float(_lh) * (16.0 / 9.0))
        _x_off = (float(_lw) - _eff_w) * 0.5
        exp_cx = [_lx + _x_off + _eff_w * p for p in (0.3083, 0.5000, 0.6922)]
        max_align_err = max(abs(slot_centers[k] - exp_cx[k]) for k in range(3))
        assert max_align_err <= max(18.0, _eff_w * 0.015), (
            f"三张选牌评分卡中心未与游戏海克斯牌对齐: actual={slot_centers} vs exp={exp_cx}"
        )

    # 验证点击 × 关闭按钮可立即关闭面板，并触发选牌防自动弹回记录
    win._active_offer_names = [c.augment_name for c in sample_cards]
    win.augment_overlay.btn_close.click()
    assert not win.augment_overlay.isVisible(), "点击选牌面板 × 未能关闭!"
    assert len(win._dismissed_offer_names) >= 2, "关闭选牌面板后未记录防 OCR 弹回集合!"
    win.roster_overlay.btn_close.click()
    assert not win.roster_overlay.isVisible(), "点击隐藏分面板 × 未能关闭!"

    # 验证拖动后位置记忆不被后续 update_report 覆盖
    win.roster_overlay.show_topmost()
    win.roster_overlay.move(260, 220)
    win.roster_overlay._user_dragged = True
    win.roster_overlay.update_report(rep)
    assert win.roster_overlay.x() == 260 and win.roster_overlay.y() == 220, "用户拖动位置在刷新后被重置!"
    win.roster_overlay.hide()
    print(
        f"   PASS: 防叠放零重叠(隐藏分{r_geo.x()},{r_geo.y()} {r_geo.width()}x{r_geo.height()} vs "
        f"选牌{a_geo.x()},{a_geo.y()} {a_geo.width()}x{a_geo.height()}) | 点×关闭 | 拖动记忆 | 无焦点置顶"
    )

    QTimer.singleShot(250, win.close)
    QTimer.singleShot(400, app.quit)
    rc = app.exec_()
    assert rc == 0

    print("8. [Daily Auto-Update Hook, Catch-up Target, Idle Guard & Priority Crawl Check]")
    from daily_updater import DailyUpdateManager
    from hn1_crawler import Hn1HexCrawler

    tmp_daily_cfg = os.path.join(tempfile.gettempdir(), f"hexbox_daily_test_{os.getpid()}.json")
    tmp_daily_db = os.path.join(tempfile.gettempdir(), f"hexbox_daily_db_{os.getpid()}.db")
    daily_db = HaidouCacheDB(tmp_daily_db)
    try:
        mgr = DailyUpdateManager(config_path=tmp_daily_cfg)
        base_now = 1_800_000_000.0
        assert mgr.get_config(now_ts=base_now).daily_target_edges == 80_000
        # 1) 刚建好 2 小时快照 -> done_today 防重复空跑
        act_fresh, _, _ = mgr.evaluate_action(
            connected=True, phase="Lobby", snap_built_at=int(base_now - 7200), now_ts=base_now
        )
        assert act_fresh == "done_today", f"20h内新鲜快照不应触发日更: {act_fresh}"

        # 2) 间隔 3 天未上线 -> 自动漏日补额 135,000；间隔 5 天 -> 封顶 160,000
        t3, g3 = mgr.compute_effective_target(snap_built_at=int(base_now - 3 * 86400 - 100), now_ts=base_now)
        t5, g5 = mgr.compute_effective_target(snap_built_at=int(base_now - 5 * 86400 - 100), now_ts=base_now)
        assert g3 == 3 and t3 == 135_000, f"3天漏日补额异常: {t3}, {g3}"
        assert g5 == 5 and t5 == 160_000, f"5天补额封顶异常: {t5}, {g5}"

        # 3) 超 24h 且在线 -> start_crawl；手动暂停当日尊重 -> manual_paused
        old_snap = int(base_now - 2 * 86400)
        act_c, _, tgt_c = mgr.evaluate_action(
            connected=True, phase="Lobby", snap_built_at=old_snap, now_ts=base_now
        )
        assert act_c == "start_crawl" and tgt_c == 90_000, f"预期 start_crawl/90000: {act_c}/{tgt_c}"
        mgr.set_manual_paused_today(True, now_ts=base_now)
        act_p, _, _ = mgr.evaluate_action(
            connected=True, phase="Lobby", snap_built_at=old_snap, now_ts=base_now
        )
        assert act_p == "manual_paused", f"未尊重当日手动暂停: {act_p}"
        mgr.set_manual_paused_today(False, now_ts=base_now)

        # 4) 采满定额后：局内/选人严格拦截 -> wait_idle_rebuild；大厅空闲放行 -> start_rebuild
        mgr.record_added_edges(tgt_c, now_ts=base_now, force_save=True)
        for busy_p in ("ChampSelect", "GameStart", "InProgress", "Reconnect"):
            act_b, _, _ = mgr.evaluate_action(
                connected=True, phase=busy_p, snap_built_at=old_snap, now_ts=base_now
            )
            assert act_b == "wait_idle_rebuild", f"{busy_p} 期间误触发重建: {act_b}"
        act_r, _, _ = mgr.evaluate_action(
            connected=True, phase="Lobby", snap_built_at=old_snap, now_ts=base_now
        )
        assert act_r == "start_rebuild", f"大厅空闲未放行重建: {act_r}"

        # 5) 质检红绿灯校验 + 跨日归零校验
        ok_w = mgr.mark_rebuild_completed(
            {"built_at": int(base_now), "total_edges": 50000, "lcc_ratio": 1.0, "axis_agreement": 0.996, "win_t_stat": 88.0},
            now_ts=base_now,
        )
        assert not ok_w, f"健康快照误报告警: {ok_w}"
        bad_w = mgr.inspect_snapshot_health(
            {"total_edges": 50000, "lcc_ratio": 0.85, "axis_agreement": 0.72, "win_t_stat": 1.2}
        )
        assert len(bad_w) == 3, f"异常快照未完整报出 3 项告警: {bad_w}"
        next_day_cfg = mgr.get_config(now_ts=base_now + 2 * 86400)
        assert next_day_cfg.today_added_edges == 0, "跨日累计新增未归零!"

        # 6) 到期高活跃复采查询 + 爬虫优先队列保鲜 & 定额达标自动停采
        now_s = int(time.time())
        with daily_db._lock:
            daily_db._conn.execute(
                "INSERT OR REPLACE INTO crawled_players_v1 (region, puuid, last_crawled_at, games_found) VALUES (?, ?, ?, ?)",
                ("HN1", "due_active_1", now_s - 4 * 86400, 12),
            )
            daily_db._conn.execute(
                "INSERT OR REPLACE INTO crawled_players_v1 (region, puuid, last_crawled_at, games_found) VALUES (?, ?, ?, ?)",
                ("HN1", "due_low_1", now_s - 5 * 86400, 2),
            )
            daily_db._conn.execute(
                "INSERT OR REPLACE INTO crawled_players_v1 (region, puuid, last_crawled_at, games_found) VALUES (?, ?, ?, ?)",
                ("HN1", "fresh_active_1", now_s - 1 * 86400, 20),
            )
            daily_db._conn.commit()
        due_list = daily_db.get_due_recrawl_puuids("HN1", recrawl_sec=3 * 86400, min_games_found=5, limit=10)
        assert "due_active_1" in due_list and "due_low_1" not in due_list and "fresh_active_1" not in due_list

        pulled_order = []
        added_tally = [0]
        goal_hit_evt = threading.Event()

        def _fake_sgp(reg, pu, total_count=40):
            pulled_order.append(pu)
            g1 = _mk_5v5_game(
                980000 + len(pulled_order),
                [pu, "c_a1", "c_a2", "c_a3", "c_a4"],
                ["c_b1", "c_b2", "c_b3", "c_b4", "c_b5"],
            )
            return 200, [g1]

        mock_lcu.discover = MagicMock(return_value=True)
        mock_lcu.fetch_sgp_history_for_region = MagicMock(side_effect=_fake_sgp)
        cr = Hn1HexCrawler(
            lcu=mock_lcu,
            cache_db=daily_db,
            region="HN1",
            on_edges_added=lambda d: added_tally.__setitem__(0, added_tally[0] + int(d)),
            on_goal_reached=lambda _n: goal_hit_evt.set(),
        )
        cr.start(edge_goal=2, priority_puuids=["anchor_gold_1", "anchor_gold_2"], recrawl_puuids=due_list, auto_mode=True)
        assert goal_hit_evt.wait(timeout=8.0), "爬虫定额达标未在预期时间内自动停采!"
        cr.stop()
        assert "anchor_gold_1" in pulled_order[:3] and "anchor_gold_2" in pulled_order[:3], f"黄金锚点未优先保鲜: {pulled_order}"
        assert added_tally[0] >= 2, f"增量回调计数异常: {added_tally}"
        print(f"   PASS: 漏日补额(3d->{t3}, 5d->{t5}) | 局内拦截重建 | 锚点优先保鲜 | 定额自动停采(+{added_tally[0]}场)")

        # 7) 紧凑只读二进制离线快照 (v2 16B/rec mmap) 导出、空壳 SQLite 零内存秒查 & 本地新快照优先切换
        from binary_snapshot import BIN_MAGIC_V2, REC_SIZE, BinarySnapshotReader, export_binary_snapshot
        assert REC_SIZE == 16, f"v2 快照单条记录应为 16 字节: {REC_SIZE}"

        bin_dir = tempfile.mkdtemp(prefix="hexbox_bin_test_")
        try:
            src_bin_db = os.path.join(bin_dir, "src.db")
            dst_bin = os.path.join(bin_dir, "snapshot_hn1.bin")
            shell_db_path = os.path.join(bin_dir, "haidou_cache.db")
            sdb = HaidouCacheDB(src_bin_db)
            sdb.save_spectral_snapshot(
                "HN1",
                {
                    "region": "HN1",
                    "built_at": 1797873700,
                    "total_edges": 100000,
                    "total_players": 5000,
                    "scored_players": 2,
                    "lambda2": 0.942,
                    "win_t_stat": 88.5,
                    "lcc_ratio": 1.0,
                    "axis_agreement": 0.996,
                    "sorted_axes": [-1.5, 0.0, 1.5],
                },
                [
                    ("0a87eabd-0453-587d-9b9d-0dddd00b7348", 1.25, 2450, 2360, 2540, "较充足", 28),
                    ("572e37f8-2e57-5ac0-b290-43b023ca75cb", -0.85, 1120, 1020, 1220, "一般", 9),
                    ("ba81d62a-238b-5bf8-a546-eabfbb2293f1", 0.12, None, 0, 0, "抖动过大", 4),
                    ("9a80d8f2-143b-5c6b-a73f-7e243c4a401b", 0.01, None, 0, 0, "较少", 1),
                ],
            )
            sdb.close()
            rc_bin, sc_bin, ed_bin = export_binary_snapshot(src_bin_db, dst_bin, region="HN1", min_games=3)
            assert rc_bin == 3 and sc_bin == 2 and ed_bin == 100000, f"二进制导出计数异常: {rc_bin},{sc_bin},{ed_bin}"
            with open(dst_bin, "rb") as _bf:
                assert _bf.read(8) == BIN_MAGIC_V2, "导出文件魔数必须为 HXSN0002"
            _rd_chk = BinarySnapshotReader(dst_bin)
            try:
                assert _rd_chk._version == 2 and _rd_chk._rec_size == 16 and _rd_chk.record_count == 3
            finally:
                _rd_chk.close()

            shell_db = HaidouCacheDB(shell_db_path)
            bmeta = shell_db.get_snapshot_meta("HN1")
            assert bmeta and bmeta["total_edges"] == 100000 and abs(bmeta["win_t_stat"] - 88.5) < 1e-6
            bscores = shell_db.get_snapshot_scores_batch(
                "HN1",
                [
                    "0a87eabd-0453-587d-9b9d-0dddd00b7348",
                    "572e37f8-2e57-5ac0-b290-43b023ca75cb",
                    "ba81d62a-238b-5bf8-a546-eabfbb2293f1",
                    "9a80d8f2-143b-5c6b-a73f-7e243c4a401b",
                ],
            )
            _s1 = bscores["0a87eabd-0453-587d-9b9d-0dddd00b7348"]
            assert _s1["mmr"] == 2450 and abs(_s1["axis_val"] - 1.25) < 1e-3
            assert abs(_s1["ci_low"] - 2360) <= 4 and abs(_s1["ci_high"] - 2540) <= 4
            assert _s1["confidence_label"] == "较充足" and _s1["games_count"] == 28
            _s2 = bscores["572e37f8-2e57-5ac0-b290-43b023ca75cb"]
            assert _s2["mmr"] == 1120 and abs(_s2["axis_val"] - (-0.85)) < 1e-3 and _s2["games_count"] == 9
            assert bscores["ba81d62a-238b-5bf8-a546-eabfbb2293f1"]["mmr"] is None
            assert bscores["ba81d62a-238b-5bf8-a546-eabfbb2293f1"]["confidence_label"] == "抖动过大"
            assert "9a80d8f2-143b-5c6b-a73f-7e243c4a401b" not in bscores
            banch = shell_db.get_snapshot_anchors_batch(
                "HN1",
                ["0a87eabd-0453-587d-9b9d-0dddd00b7348", "ba81d62a-238b-5bf8-a546-eabfbb2293f1"],
            )
            assert "0a87eabd-0453-587d-9b9d-0dddd00b7348" in banch and "ba81d62a-238b-5bf8-a546-eabfbb2293f1" not in banch
            bst = shell_db.get_hyperedge_stats_fast("HN1", 0)
            assert bst["total_edges"] == 100000 and bst["active_players_ge3"] == 2
            # 本地新建更新时间戳的 SQLite 快照后自动切回本地 SQLite
            shell_db.save_spectral_snapshot(
                "HN1",
                {"region": "HN1", "built_at": 1797999999, "total_edges": 120000, "total_players": 6000, "scored_players": 1, "lambda2": 0.95, "win_t_stat": 90.0, "sorted_axes": [0.0]},
                [("0a87eabd-0453-587d-9b9d-0dddd00b7348", 1.5, 2600, 2500, 2700, "较充足", 30)],
            )
            assert shell_db.get_snapshot_scores_batch("HN1", ["0a87eabd-0453-587d-9b9d-0dddd00b7348"])["0a87eabd-0453-587d-9b9d-0dddd00b7348"]["mmr"] == 2600
            shell_db.close()
            print(f"   PASS: 只读二进制离线快照(v2 16B/rec mmap)导出、零分差秒查、抖动过滤与新本地快照自动接管全绿!")
        finally:
            shutil.rmtree(bin_dir, ignore_errors=True)

        # 8) v1.9.4 隐空间局部车队联立求解器：0单排三组合精确反解 & 100%死绑防秩亏爆飞
        from mmr_estimator import solve_local_party_joint_z, score_to_latent_z, latent_z_to_score

        z_cai = score_to_latent_z(3481)
        z_xiao = score_to_latent_z(1866)
        z_ying = score_to_latent_z(1675)
        az_syn = {}
        syn_games = []
        gid_s = 1000
        for party, z_mean, cnt in [
            (["p_cai", "p_xiao"], (z_cai + z_xiao) / 2.0, 20),
            (["p_cai", "p_xiao", "p_ying"], (z_cai + z_xiao + z_ying) / 3.0, 22),
            (["p_cai", "p_ying"], (z_cai + z_ying) / 2.0, 12),
        ]:
            for _ in range(cnt):
                opps = [f"o_{gid_s}_{j}" for j in range(5)]
                pubs = [f"pb_{gid_s}_{j}" for j in range(5 - len(party))]
                for u in opps + pubs:
                    az_syn[u] = z_mean
                syn_games.append((gid_s, list(party) + pubs, opps))
                gid_s += 1

        sol3 = solve_local_party_joint_z(["p_cai", "p_xiao", "p_ying"], syn_games, az_syn, lam_prior=0.25)
        sc_cai = latent_z_to_score(sol3["p_cai"][0])
        sc_xiao = latent_z_to_score(sol3["p_xiao"][0])
        sc_ying = latent_z_to_score(sol3["p_ying"][0])
        assert sc_cai > 2920 and sc_xiao < 2120 and sc_ying < 1920 and (sc_cai - sc_xiao) >= 800, (
            f"0单排三组合局部联立未能拆开分差: cai={sc_cai:.0f}, xiao={sc_xiao:.0f}, ying={sc_ying:.0f}"
        )

        # 极端 100% 死绑铁双排（秩亏）防爆飞：两人必须稳稳收敛在均值附近（~2560），差值 < 5 分
        lock_games = syn_games[:20]  # 仅含 (p_cai, p_xiao) 双排，无任何第三组合
        sol_lock = solve_local_party_joint_z(["p_cai", "p_xiao"], lock_games, az_syn, lam_prior=0.25)
        sc_l1 = latent_z_to_score(sol_lock["p_cai"][0])
        sc_l2 = latent_z_to_score(sol_lock["p_xiao"][0])
        assert abs(sc_l1 - sc_l2) < 5 and 2450 < sc_l1 < 2700, f"死绑铁双排防秩亏爆飞失败: {sc_l1:.0f} vs {sc_l2:.0f}"
        print(
            f"   PASS: 隐空间局部车队联立(0单排三组合反解 蔡={sc_cai:.0f}/霄={sc_xiao:.0f}/影={sc_ying:.0f}) | "
            f"100%死绑秩亏稳在均值({sc_l1:.0f}/{sc_l2:.0f})"
        )

        # 9) v1.9.5 肝帝车队 30 天对称扩窗测试：前 40 场挤在近 5 天全是死绑双排，自动扩拉 160 场捞回 15 天前单排拆分局
        now_ms_e = int(time.time() * 1000)
        recent_40 = []
        mid_pool = [f"o_mid_{i}" for i in range(1, 25)]
        hi_pool = [f"o_hi_{i}" for i in range(1, 25)]
        for idx_r in range(40):
            rot = [(idx_r * 3 + j) % len(mid_pool) for j in range(8)]
            g_r = _mk_5v5_game(
                991000 + idx_r,
                ["p_grinder_a", "p_grinder_b", mid_pool[rot[0]], mid_pool[rot[1]], mid_pool[rot[2]]],
                [mid_pool[rot[3]], mid_pool[rot[4]], mid_pool[rot[5]], mid_pool[rot[6]], mid_pool[rot[7]]],
            )
            g_r["gameCreation"] = now_ms_e - (idx_r + 1) * 3600 * 1000  # 全部在近 2 天内
            recent_40.append(g_r)
        older_25_a = []
        for idx_o in range(25):
            rot = [(idx_o * 3 + j) % len(hi_pool) for j in range(9)]
            g_o = _mk_5v5_game(
                992000 + idx_o,
                ["p_grinder_a", hi_pool[rot[0]], hi_pool[rot[1]], hi_pool[rot[2]], hi_pool[rot[3]]],
                [hi_pool[rot[4]], hi_pool[rot[5]], hi_pool[rot[6]], hi_pool[rot[7]], hi_pool[rot[8]]],
            )
            g_o["gameCreation"] = now_ms_e - (15 * 86400 + idx_o * 3600) * 1000  # 15 天前大神单排局
            older_25_a.append(g_o)

        with daily_db._lock:
            snap_seed_rows = (
                [(u, 0.0, 2200, 2100, 2300, "较充足", 30) for u in mid_pool]
                + [(u, 1.5, 3300, 3200, 3400, "较充足", 30) for u in hi_pool]
            )
            for pu_s, ax_s, m_s, lo_s, hi_s, cf_s, g_s in snap_seed_rows:
                daily_db._conn.execute(
                    "INSERT OR REPLACE INTO spectral_snapshot_v1 (region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("HN1", pu_s, ax_s, m_s, lo_s, hi_s, cf_s, g_s, int(time.time())),
                )
            daily_db._conn.commit()

        exp_calls = []

        def _fake_hist_expand(pu, count=60, enrich_details=0):
            exp_calls.append((pu, count))
            if pu == "p_grinder_a":
                return recent_40 + older_25_a if count >= 120 else recent_40
            if pu == "p_grinder_b":
                return recent_40
            return []

        mock_lcu_exp = MagicMock()
        mock_lcu_exp.cache_db = daily_db
        mock_lcu_exp.get_active_region = MagicMock(return_value="HN1")
        mock_lcu_exp.get_match_history = MagicMock(side_effect=_fake_hist_expand)
        est_exp = MmrEstimator(store, mock_lcu_exp)
        est_exp._calib_cache["HN1"] = est._calib_cache.get("HN1") or est.get_scale_calibration("HN1")
        from mmr_estimator import ScaleCalibration
        est_exp._calib_cache["HN1"] = ScaleCalibration(anchors=[], slope=1.0, intercept=0.0, matched_count=0, active=False)

        res_exp = est_exp._try_solve_party_joint_live(
            "HN1", "p_grinder_a", "肝帝A#1", recent_40, {"region": "HN1", "lambda2": 0.94}, fetch_missing_mates=True
        )
        assert any(cnt >= 160 for _p, cnt in exp_calls), f"未触发肝帝 160 场对称扩窗: {exp_calls}"
        assert "p_grinder_a" in res_exp and "p_grinder_b" in res_exp
        assert res_exp["p_grinder_a"].mmr > 2900 and res_exp["p_grinder_b"].mmr < 1750, (
            f"扩窗捞回15天前拆分局后未正确拉开: A={res_exp['p_grinder_a'].mmr}, B={res_exp['p_grinder_b'].mmr}"
        )
        print(
            f"   PASS: 肝帝30天对称扩窗(触发160场捞回15天前拆分局 -> 大神A={res_exp['p_grinder_a'].mmr} vs 被带B={res_exp['p_grinder_b'].mmr})"
        )

        # 10) 端到端校验 reevaluate_match_participants (防 RosterPlayer 字段缺失等重算异常)
        from mmr_estimator import AnalyzedMatchRecord, MatchParticipantRow
        t100_rows = [
            MatchParticipantRow(
                puuid=pu_r, display_name=f"{pu_r}#1", hero_name="寒冰射手", team_id=100, win=True,
                kills=5, deaths=5, assists=10, kda_ratio=3.0, damage=20000, damage_per_min=1500,
                damage_share=0.2, kill_participation=0.6, taken=15000, heal=2000, hex_score=70.0,
                estimated_mmr=2200, has_direct_anchor=True, is_target=(idx_m == 0), hero_id="22",
                snapshot_games=4, is_low_sample=True,
            )
            for idx_m, pu_r in enumerate(["p_grinder_a", "p_grinder_b", "o_mid_1", "o_mid_2", "o_mid_3"])
        ]
        t200_rows = [
            MatchParticipantRow(
                puuid=pu_r, display_name=f"{pu_r}#1", hero_name="探险家", team_id=200, win=False,
                kills=4, deaths=6, assists=8, kda_ratio=2.0, damage=18000, damage_per_min=1300,
                damage_share=0.2, kill_participation=0.5, taken=14000, heal=1000, hex_score=60.0,
                estimated_mmr=2200, has_direct_anchor=True, is_target=False, hero_id="81",
                snapshot_games=30, is_low_sample=False,
            )
            for pu_r in ["o_mid_4", "o_mid_5", "o_mid_6", "o_mid_7", "o_mid_8"]
        ]
        rec_mock = AnalyzedMatchRecord(
            game_id=991000, mode_label="海克斯乱斗", time_str="12-23 01:00", duration_str="15分00秒",
            my_row=t100_rows[0], team_100=t100_rows, team_200=t200_rows,
        )
        # 确保有有效快照 meta 供 _ensure_region_snapshot_ready 读取
        daily_db.save_spectral_snapshot(
            "HN1",
            {
                "region": "HN1", "built_at": int(time.time()), "total_edges": 5000, "total_players": 100,
                "scored_players": 48, "lambda2": 0.94, "win_t_stat": 40.0, "lcc_ratio": 1.0,
                "axis_agreement": 0.996, "sorted_axes": [-1.0, 0.0, 1.0, 1.5],
            },
            [(u, 0.0, 2200, 2100, 2300, "较充足", 30) for u in mid_pool]
            + [(u, 1.5, 3300, 3200, 3400, "较充足", 30) for u in hi_pool],
        )
        rec_done = est_exp.reevaluate_match_participants(rec_mock)
        assert rec_done.blue_avg_mmr is not None and rec_done.red_avg_mmr is not None
        t100_by_pu = {r.puuid: r for r in rec_done.team_100}
        ra_done, rb_done = t100_by_pu["p_grinder_a"], t100_by_pu["p_grinder_b"]
        assert ra_done.estimated_mmr > 2900 and rb_done.estimated_mmr < 1750
        assert not ra_done.is_low_sample
        assert ra_done.party_group_id > 0 and ra_done.party_group_id == rb_done.party_group_id
        print(
            f"   PASS: 精准重算本局10人端到端验证(蓝均={rec_done.blue_avg_mmr} 红均={rec_done.red_avg_mmr} | "
            f"A={ra_done.estimated_mmr} vs B={rb_done.estimated_mmr} | 同车队={ra_done.party_label})"
        )

        # 11) v1.9.6 全搭档精确扣除校验：第4号固定低分搭档(known_extra_mates)绝不被误判成单排拉低大神分
        z_god = score_to_latent_z(3481)
        z_m4 = score_to_latent_z(1650)
        az_kpm = dict(az_syn)
        az_kpm["p_mate4"] = z_m4
        games_with_m4 = list(syn_games)
        for j4 in range(15):
            opps4 = [f"o4_{j4}_{k}" for k in range(5)]
            pubs4 = [f"p4_{j4}_{k}" for k in range(3)]
            z_pair4 = (z_god + z_m4) / 2.0
            for u in opps4 + pubs4:
                az_kpm[u] = z_pair4
            games_with_m4.append((5000 + j4, ["p_cai", "p_mate4"] + pubs4, opps4))
        sol_no_kpm = solve_local_party_joint_z(["p_cai", "p_xiao", "p_ying"], games_with_m4, az_kpm, lam_prior=0.25)
        sol_with_kpm = solve_local_party_joint_z(
            ["p_cai", "p_xiao", "p_ying"], games_with_m4, az_kpm, lam_prior=0.25, known_extra_mates={"p_mate4"}
        )
        sc_no = latent_z_to_score(sol_no_kpm["p_cai"][0])
        sc_yes = latent_z_to_score(sol_with_kpm["p_cai"][0])
        assert sc_yes > sc_no + 300 and sc_yes > 3150, (
            f"次级固定搭档未精确扣除(误当单排): without={sc_no:.0f} vs with={sc_yes:.0f}"
        )
        print(f"   PASS: 全搭档次级扣除防假单排(误当单排={sc_no:.0f} -> 精确扣除={sc_yes:.0f})")

        # 12) v1.9.7 全局隐空间高斯化奇对称性与半格越界修复校验
        from mmr_estimator import _axis_to_normal_z
        skew_x = np.concatenate([np.linspace(-4.0, 0.3, 500), np.linspace(0.3, 1.5, 500), np.array([0.3, 0.3, 2.5, -5.0])])
        ref_m = np.arange(skew_x.size) < 1000
        z_pos = _axis_to_normal_z(skew_x, ref_m)
        z_neg = _axis_to_normal_z(-skew_x, ref_m)
        max_asym = float(np.max(np.abs(z_pos + z_neg)))
        assert max_asym < 1e-10, f"高斯化变换破坏奇对称性: max|z(x)+z(-x)|={max_asym}"
        # 高斯化后 P99 压缩比应恢复到 ~1.0（接近标准正态 +2.326）
        p99_z = float(np.percentile(z_pos[:1000], 99))
        p01_z = float(np.percentile(z_pos[:1000], 1))
        assert 2.15 < p99_z < 2.50 and -2.50 < p01_z < -2.15, f"高斯化尾部未拉直: P1={p01_z}, P99={p99_z}"
        # 溢出 ref 最大值的节点严格落在自然最高半格 0.5/n_ref，不得撞死 1e-4% 虚假平台
        sc_ov = _scores_from_axis_subset(skew_x, np.array([999, 1002]), ref_idx=np.arange(1000))
        assert abs(sc_ov[0] - sc_ov[1]) < 1e-6 and sc_ov[1] < 4300.0, (
            f"参照CDF溢出节点未对齐自然半格: top_ref={sc_ov[0]:.1f} vs overflow={sc_ov[1]:.1f}"
        )
        print(
            f"   PASS: v1.9.7隐空间高斯化奇对称(asym={max_asym:.1e}, P1={p01_z:+.2f}, P99={p99_z:+.2f}) "
            f"& 溢出自然半格封顶({sc_ov[1]:.0f})"
        )

        # 13) v1.9.8 零点分损提速等价性校验（向量化刻度尺 / 5-bit 闭包 / 稀疏切片零误差 / 1步残差一致）
        from mmr_estimator import (
            haidou_score_from_top_percent_vec,
            _build_party_unit_sparse,
            _slice_party_unit_sparse,
        )
        grid_p = np.concatenate([
            np.geomspace(1e-5, 1.0, 200),
            np.linspace(1.0001, 99.999, 500),
        ])
        v_scores = haidou_score_from_top_percent_vec(grid_p)
        s_scores = np.array([haidou_score_from_top_percent(float(p)) for p in grid_p], dtype=np.float64)
        max_vec_err = float(np.max(np.abs(v_scores - s_scores)))
        assert max_vec_err < 1e-11, f"向量化刻度尺与标量版存在偏差: max_err={max_vec_err}"

        sp_full = _build_party_unit_sparse(
            pinfo2["tw"], pinfo2["tl"], pinfo2["w_psize"], pinfo2["l_psize"],
            pinfo2["w_reach"], pinfo2["l_reach"], 101,
            w_rep=pinfo2["w_rep"], l_rep=pinfo2["l_rep"],
        )
        m_sub = (np.arange(pinfo2["tw"].shape[0]) % 5) != 0
        sp_sliced = _slice_party_unit_sparse(sp_full, m_sub)
        sp_rebuilt = _build_party_unit_sparse(
            pinfo2["tw"][m_sub], pinfo2["tl"][m_sub], pinfo2["w_psize"][m_sub], pinfo2["l_psize"][m_sub],
            None, None, 101,
            w_rep=pinfo2["w_rep"][m_sub], l_rep=pinfo2["l_rep"][m_sub],
        )
        diff_nnz = int((sp_sliced[0] - sp_rebuilt[0]).nnz)
        assert diff_nnz == 0 and np.array_equal(sp_sliced[2], sp_rebuilt[2]) and np.array_equal(sp_sliced[3], sp_rebuilt[3]), (
            f"5折稀疏矩阵切片与从头建图不一致: diff_nnz={diff_nnz}"
        )
        st_chk = {}
        _ax_st, _ = _solve_party_corrected_axis(
            pinfo2["tw"], pinfo2["tl"], pinfo2["w_psize"], pinfo2["l_psize"],
            None, None, 101, act2, seed=42, num_iters=80,
            unit_sparse=sp_full, w_rep=pinfo2["w_rep"], l_rep=pinfo2["l_rep"], out_stats=st_chk,
        )
        assert st_chk.get("stage1_agreement", 0.0) > 0.999, f"1步不动点残差检验偏低: {st_chk}"
        print(
            f"   PASS: v1.9.8提速严格等价性(向量化误差={max_vec_err:.1e} | 5折切片diff_nnz=0 | "
            f"1步残差={st_chk['stage1_agreement']:.5f})"
        )

        # 14) v2.0 选牌深度升级：特殊玩法动态流派 / 额外金币属性边际效用 / 26.x 套装 / SGP 海克斯增量聚合
        from lcu_client import LivePlayerBuildState
        from synergy_rules import calc_bonus_gold_stat_delta, infer_live_hero_traits

        mf = store.resolve_hero("赏金猎人")
        assert mf is not None
        live_ap_mf = LivePlayerBuildState(
            level=11, current_gold=800, items_gold=6200,
            item_ids=["6653", "6655"], item_names=["兰德里的折磨", "卢登的伙伴"],
            attack_damage=85.0, ability_power=265.0, crit_chance=0.0,
        )
        t_ap_mf, tag_ap_mf = infer_live_hero_traits(mf, live_state=live_ap_mf)
        assert "AP" in tag_ap_mf and t_ap_mf["ap_dot"] > 0.60 and t_ap_mf["crit"] < 0.45, (
            f"AP 女枪特殊流派未正确识别: tag={tag_ap_mf}, traits={t_ap_mf}"
        )
        ev_ap_mf = reco_t.evaluate_cards(
            ["炼狱导管", "升级：无尽之刃"], my_hero=mf, live_state=live_ap_mf
        )
        assert ev_ap_mf[0].final_score > ev_ap_mf[1].final_score + 8.0, (
            f"AP 女枪选牌未反超纯暴击卡: 炼狱导管={ev_ap_mf[0].final_score} vs 无尽={ev_ap_mf[1].final_score}"
        )
        # 验证额外金币边际效用随轮次衰减（1轮 +500G >> 4轮 +500G）且属性利用率区分 AP/AD
        d_g_s1, _ = calc_bonus_gold_stat_delta("灵活", t_ap_mf, stage=1, extra_bonus={"gold": 500})
        d_g_s4, _ = calc_bonus_gold_stat_delta("灵活", t_ap_mf, stage=4, extra_bonus={"gold": 500})
        assert d_g_s1 > d_g_s4 * 3.0 and d_g_s1 >= 4.0, f"额外金币轮次边际衰减异常: s1={d_g_s1}, s4={d_g_s4}"
        d_ap_on_ap, _ = calc_bonus_gold_stat_delta("灵活", t_ap_mf, stage=2, extra_bonus={"stats": {"ap": 60}})
        d_ad_on_ap, _ = calc_bonus_gold_stat_delta("灵活", t_ap_mf, stage=2, extra_bonus={"stats": {"ad": 35}})
        assert d_ap_on_ap > d_ad_on_ap + 1.5, f"额外属性利用率未区分流派: ap={d_ap_on_ap}, ad={d_ad_on_ap}"
        # 验证 26.x 套装凑套加分（夺金 + 升级：收集者 -> 金币雨套装 2件）
        ev_set = reco_t.evaluate_cards(["升级：收集者"], my_hero=mf, selected_augments=["夺金"], stage=2)[0]
        assert ev_set.synergy_delta >= 6.0, f"金币雨套装 2件套加分未生效: {ev_set}"
        # 验证 SGP 旁路增量海克斯聚合 + 加载反哺
        aug_a_id = store.augments_by_name["炼狱导管"].id
        aug_b_id = store.augments_by_name["易损"].id
        syn_aug_games = []
        for gi in range(45):
            win_f = gi < 32  # 71% 高胜率测试样本
            syn_aug_games.append({
                "gameId": 880000 + gi, "queueId": 2400, "gameDuration": 900,
                "gameCreation": int(time.time() * 1000) - 3600_000,
                "participants": [
                    {
                        "participantId": k + 1, "teamId": 100 if k < 5 else 200,
                        "championId": int(mf.id) if k == 0 else 22,
                        "stats": {
                            "win": win_f if k < 5 else (not win_f),
                            "playerAugment1": int(aug_a_id) if (k == 0 and aug_a_id.isdigit()) else 0,
                            "playerAugment2": int(aug_b_id) if (k == 0 and aug_b_id.isdigit()) else 0,
                        },
                    }
                    for k in range(10)
                ],
            })
        added_ag = daily_db.accumulate_augment_stats_batch("HN1", syn_aug_games)
        assert added_ag == 45, f"海克斯聚合入库局数异常: {added_ag}"
        cnt_ag, h_ag_raw, p_ag_raw = daily_db.load_hero_aug_agg("HN1")
        assert cnt_ag >= 45 and mf.id in h_ag_raw and aug_a_id in h_ag_raw[mf.id], "hero_aug_agg_v1 聚合失败!"
        assert len(p_ag_raw) >= 1, "aug_pair_agg_v1 双卡组合聚合失败!"
        print(
            f"   PASS: v2.0选牌深度升级(AP女枪[{tag_ap_mf}] 炼狱={ev_ap_mf[0].final_score}>无尽={ev_ap_mf[1].final_score} | "
            f"+500G 1轮+{d_g_s1} vs 4轮+{d_g_s4} | 套装+{ev_set.synergy_delta:.0f} | SGP海克斯聚合={cnt_ag}场)"
        )

        # 15) v2.0.1 按补丁分桶三合一聚合 (选英雄 + 成装 + 海克斯) 隔离与达标接管校验
        from cache_store import normalize_patch_version
        assert normalize_patch_version("16.24.8485056+branch.releases-16-24") == "16.24"
        assert normalize_patch_version("16.25.100.1") == "16.25"
        p24_games = []
        for gi in range(520):
            # 构造 520 场 16.24 对局（mf 出现 520 场胜 312 场=60%）以及 10 场 16.23 隔离局
            wf = gi < 312
            p24_games.append({
                "gameId": 770000 + gi, "queueId": 2400, "gameDuration": 900,
                "gameCreation": int(time.time() * 1000) - 3600_000,
                "gameVersion": "16.24.848.5056",
                "participants": [
                    {
                        "participantId": k + 1, "teamId": 100 if k < 5 else 200,
                        "championId": int(mf.id) if k == 0 else (22 if k == 1 else (81 + k)),
                        "stats": {
                            "win": wf if k < 5 else (not wf),
                            "item0": 3003 if k == 0 else 3089,
                            "playerAugment1": int(aug_a_id) if (k == 0 and aug_a_id.isdigit()) else 0,
                        },
                    }
                    for k in range(10)
                ],
            })
        p24_games.append({
            "gameId": 769999, "queueId": 2400, "gameDuration": 900,
            "gameCreation": int(time.time() * 1000) - 3600_000,
            "gameVersion": "16.23.100.1",
            "participants": [
                {"participantId": k + 1, "teamId": 100 if k < 5 else 200, "championId": int(mf.id) if k == 0 else (81 + k), "stats": {"win": False}}
                for k in range(10)
            ],
        })
        daily_db.accumulate_meta_stats_batch("HN1", p24_games)
        pack24 = daily_db.load_patch_meta_stats("HN1", target_patch="16.24", min_patch_games=500)
        assert pack24["patch"] == "16.24" and pack24["patch_games"] == 520, f"补丁分桶未严格隔离16.23: {pack24['patch']}/{pack24['patch_games']}"
        assert pack24["hero_tot"][mf.id] == (312, 520), f"16.24桶英雄胜负统计误差: {pack24['hero_tot'].get(mf.id)}"
        prog24 = daily_db.get_patch_meta_progress_fast("HN1", target_patch="16.24.848.5056")
        assert prog24["patch"] == "16.24" and prog24["patch_games"] == 520, f"补丁实时进度查询异常: {prog24}"
        win._refresh_pool_status_label(force_meta=True)
        tip_txt = win.lbl_pool_status.toolTip()
        assert "hyperedges_v1" in tip_txt and "patch_*" in tip_txt and win.btn_crawl.toolTip() == tip_txt, (
            f"采集悬浮信息未包含 hyperedges_v1 与 patch_* 实时数据: {tip_txt}"
        )
        print(
            f"   PASS: v2.0.1按补丁分桶三合一聚合(16.24纯净桶={pack24['patch_games']}场，严格隔离16.23 | "
            f"女枪={pack24['hero_tot'][mf.id][0]}/{pack24['hero_tot'][mf.id][1]})"
        )

        # 16) v2.0.2 精简主界面 + 后台自动同步版本 + 左侧查询人组队段 & 右侧双方车队分组校验
        from overlay_ui import _fmt_short_patch, MatchCardWidget
        assert _fmt_short_patch("16.24.8485056+branch.releases-16-24.code.publictencent.content.release") == "v16.24"
        assert not hasattr(win, "btn_sync_ver"), "同步游戏版本按钮应已移除并改为后台自动执行"
        assert hasattr(win, "_trigger_auto_version_sync"), "缺少启动后台自动版本同步方法"
        assert len(win.lbl_pool_status.text()) < 90, f"主界面数据池状态条文案过长: {win.lbl_pool_status.text()}"

        # 构造模拟对局检验：蓝方(主角+友A+友B 三排) vs 红方(敌1+敌2 双排, 敌3+敌4 双排, 敌5 单排)，
        # 以及另一场主角单排局，验证左侧组队段 (三排 vs 单排) 与右侧蓝红双方车队分组+聚拢排序
        now_t_ms = int(time.time() * 1000)
        def _mk_party_game(gid_v, gc_v, blue_pus, red_pus):
            parts_g, idents_g = [], []
            for idx_k, pu_k in enumerate(blue_pus + red_pus, start=1):
                tid_k = 100 if idx_k <= 5 else 200
                parts_g.append({
                    "participantId": idx_k, "teamId": tid_k, "championId": 22 + idx_k,
                    "stats": {"win": tid_k == 100, "kills": 5, "deaths": 4, "assists": 10, "totalDamageDealtToChampions": 18000},
                })
                idents_g.append({"participantId": idx_k, "player": {"puuid": pu_k, "gameName": pu_k, "tagLine": "HN1"}})
            return {
                "gameId": gid_v, "queueId": 2400, "gameDuration": 900,
                "gameCreation": gc_v, "participants": parts_g, "participantIdentities": idents_g,
            }

        g_trio_1 = _mk_party_game(910001, now_t_ms - 1000_000, ["me", "f1", "f2", "r1", "r2"], ["e1", "e2", "e3", "e4", "e5"])
        g_trio_2 = _mk_party_game(910002, now_t_ms - 2000_000, ["me", "f1", "f2", "x1", "x2"], ["y1", "y2", "y3", "y4", "y5"])
        g_solo_1 = _mk_party_game(910003, now_t_ms - 3000_000, ["me", "s1", "s2", "s3", "s4"], ["z1", "z2", "z3", "z4", "z5"])
        g_e12 = _mk_party_game(910004, now_t_ms - 1500_000, ["e1", "e2", "q1", "q2", "q3"], ["w1", "w2", "w3", "w4", "w5"])
        g_e34 = _mk_party_game(910005, now_t_ms - 1600_000, ["e3", "e4", "u1", "u2", "u3"], ["v1", "v2", "v3", "v4", "v5"])

        rec_trio = est._parse_single_match_record("me", "me#HN1", g_trio_1, {}, set())
        rec_solo = est._parse_single_match_record("me", "me#HN1", g_solo_1, {}, set())
        assert rec_trio is not None and rec_solo is not None
        est._apply_parties_to_records_from_games([rec_trio, rec_solo], [g_trio_1, g_trio_2, g_solo_1])
        assert rec_trio.target_party_size == 3 and len(rec_trio.target_party_mates) == 2, f"主角三排判定异常: {rec_trio.target_party_size}"
        assert rec_solo.target_party_size == 1 and len(rec_solo.target_party_mates) == 0, f"主角单排判定异常: {rec_solo.target_party_size}"

        # 合并对手历史模拟 resolve_match_parties，校验红方独立检出 队一(e1,e2) 与 队二(e3,e4)，且 e5 单排排在最后
        est._apply_parties_to_single_record(rec_trio, [g_trio_1, g_trio_2, g_solo_1, g_e12, g_e34], mark_resolved=True)
        assert rec_trio.parties_resolved
        blue_labels = [(r.puuid, r.party_label) for r in rec_trio.team_100]
        red_labels = [(r.puuid, r.party_label) for r in rec_trio.team_200]
        assert [lbl for _p, lbl in blue_labels[:3]] == ["队一", "队一", "队一"], f"蓝方三排归组异常: {blue_labels}"
        assert [lbl for _p, lbl in red_labels[:4]] == ["队一", "队一", "队二", "队二"], f"红方双车队归组异常: {red_labels}"
        assert red_labels[4] == ("e5", ""), f"红方单排应排在车队后: {red_labels}"
        # 校验左侧卡片与右侧表格无异常渲染
        _card_trio = MatchCardWidget(rec_trio, win.assets, store)
        win._render_match_detail_table(rec_trio)
        assert win.detail_table.rowCount() == 10 and win.detail_table.cellWidget(0, 1) is not None
        print(
            f"   PASS: v2.0.2精简UI与双方组队标识(短版本={_fmt_short_patch(store.game_version)} | "
            f"左卡组队段=三排/单排 | 右表蓝={blue_labels[:3]} 红={red_labels[:4]})"
        )

        # 17) v2.0 软件大版本号 + 烬模式 4 张选牌真实 ONNX OCR 端到端识别与 4 卡 HUD/Alt+4 验证（纯 PIL+numpy 无 cv2）
        from PIL import Image, ImageDraw, ImageFont
        from overlay_ui import APP_VERSION
        assert APP_VERSION == "v2.0" and APP_VERSION in win.windowTitle()
        assert hasattr(win, "app_ver_badge") and APP_VERSION in win.app_ver_badge.text()

        rois_4 = ocr.compute_card_rois_4(1920, 1080)
        assert len(rois_4) == 4 and all(rois_4[i][0] + rois_4[i][2] < rois_4[i + 1][0] for i in range(3)), (
            f"4卡ROI存在重叠: {rois_4}"
        )
        # 合成 1920x1080 烬模式 4 张卡实机级画面（严格对齐真机中心 407/776/1144/1513、标题 y=456..477，并故意在 y=489..505 画上白底分类胶囊检验零串行）
        syn_img = Image.new("RGB", (1920, 1080), (14, 18, 26))
        draw = ImageDraw.Draw(syn_img)
        font_path = r"C:\Windows\Fonts\msyhbd.ttc"
        if not os.path.exists(font_path):
            font_path = r"C:\Windows\Fonts\msyh.ttc"
        fnt = ImageFont.truetype(font_path, 23)
        fnt_tag = ImageFont.truetype(font_path, 13)
        four_names = ["由心及物", "终极循环往复", "物理转魔法", "纯粹主义者 - 术师"]
        four_tags = ["复原力", "功能", "综合", "综合"]
        four_centers = [407, 776, 1144, 1513]
        for cx_4, txt_4, tag_4 in zip(four_centers, four_names, four_tags):
            # 模拟银白卡片外框与深青底色
            draw.rectangle([cx_4 - 159, 195, cx_4 + 159, 764], fill=(14, 34, 42), outline=(218, 224, 228), width=12)
            bbox = draw.textbbox((0, 0), txt_4, font=fnt)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            draw.text((cx_4 - tw // 2, 466 - th // 2 - 2), txt_4, fill=(246, 248, 250), font=fnt)
            # 标题下方 12px 处绘制白底黑字分类胶囊，确保 ROI 下沿绝不切入
            draw.rectangle([cx_4 - 28, 489, cx_4 + 28, 505], fill=(235, 240, 242))
            draw.text((cx_4 - 18, 489), tag_4, fill=(20, 26, 32), font=fnt_tag)
        bgr_4 = np.ascontiguousarray(np.array(syn_img, dtype=np.uint8)[:, :, ::-1])
        scan_4 = ocr.recognize_from_bgr_frame(bgr_4, window_rect=(0, 0, 1920, 1080))
        assert scan_4.is_offer_screen and scan_4.card_count == 4 and len(scan_4.slots) == 4, (
            f"烬模式4卡真实OCR未识别: {scan_4}"
        )
        matched_4 = [s.matched_name for s in scan_4.slots]
        assert matched_4 == four_names, f"4卡OCR匹配结果偏差: got={matched_4} vs want={four_names}"

        # 验证 4 卡推荐评估、4 卡 HUD 1:1 居中对齐与 Alt+4 选牌快捷键
        evals_4 = reco_t.evaluate_cards(matched_4, my_hero=mf, stage=2)
        assert len(evals_4) == 4
        win._active_offer_names = list(matched_4)
        win.augment_overlay.reset_user_position()
        win.augment_overlay.update_evaluations(
            evals_4, my_hero=mf, picked_augments=[], stage=2, phys_win_rect=(0, 0, 1920, 1080)
        )
        assert win.augment_overlay.cards_layout.count() == 4
        assert "[四选一]" in win.augment_overlay.header_lbl.text()
        assert "Alt+1/2/3/4" in win.augment_overlay.header_lbl.text()
        win._clear_picked_augments()
        win._active_offer_names = list(matched_4)
        win._on_alt_pick_slot(3)
        assert win.picked_augments == ["纯粹主义者 - 术师"], f"Alt+4 选牌未记录第4张卡: {win.picked_augments}"
        print(
            f"   PASS: v2.0版本号与烬模式4卡全链路(真实PP-OCRv5 4/4命中={matched_4} {scan_4.elapsed_ms}ms | "
            f"4卡HUD宽度={win.augment_overlay.width()}px | Alt+4选牌OK)"
        )

        # 18) v2.0 双主题无缝切换 + 现代无箭头胶囊滚动条 + 便携包离线补丁种子导出与接管校验
        from data_loader import export_patch_meta_seed, load_patch_meta_seed
        from ui_themes import build_main_window_qss, get_theme
        qss_dark = build_main_window_qss(get_theme("tech_dark"))
        qss_light = build_main_window_qss(get_theme("soft_light"))
        assert "QScrollBar::handle:vertical" in qss_dark and "height: 0px" in qss_dark
        assert "QScrollBar::handle:vertical" in qss_light and "#F4F6FB" in qss_light
        win.apply_theme("soft_light", persist=False)
        assert win._theme_id == "soft_light" and win.btn_theme.text() == "深色科技"
        win.apply_theme("tech_dark", persist=False)
        assert win._theme_id == "tech_dark" and win.btn_theme.text() == "浅色奶霜"

        tmp_seed = os.path.join(os.path.dirname(tmp_daily_db), "_test_patch_seed.json.gz")
        try:
            sp_lbl, sp_g, sp_mb = export_patch_meta_seed(daily_db, tmp_seed, region="HN1", target_patch="16.24")
            assert sp_lbl == "16.24" and sp_g == 520 and sp_mb > 0
            loaded_sd = load_patch_meta_seed(tmp_seed)
            assert loaded_sd is not None and loaded_sd["patch"] == "16.24" and loaded_sd["patch_games"] == 520
            assert loaded_sd["hero_tot"][mf.id] == (312, 520)
            print(
                f"   PASS: v2.0双主题(科技深/浅色奶霜)与胶囊滑条 + 离线补丁种子导出还原({sp_lbl} {sp_g}场 {sp_mb*1024:.1f}KB)"
            )
        finally:
            if os.path.exists(tmp_seed):
                os.remove(tmp_seed)
    finally:
        daily_db.close()
        for _p in (tmp_daily_cfg, tmp_daily_db, tmp_daily_db + "-wal", tmp_daily_db + "-shm"):
            if os.path.exists(_p):
                try:
                    os.remove(_p)
                except Exception:
                    pass

    try:
        os.remove(tmp_db)
    except Exception:
        pass
    print("\n=== ALL v1.9.2 SPECTRAL MMR, PARTY CG, DAILY AUTO-UPDATE & UI TESTS PASSED ===")


if __name__ == "__main__":
    run_tests()
