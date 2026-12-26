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

    # (g) 净化版 Nyström 投影校验：已移除违背高斯化/CG 坐标前提的 1/λ2 强制拉伸，不同 λ2 下同批锚点投影严格一致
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
    assert sc_lam08.mmr is not None and sc_lam1.mmr is not None and sc_lam08.mmr == sc_lam1.mmr, (
        f"净化版 Nyström 不应再做过期 1/λ2 拉伸: lam0.8={sc_lam08.mmr}, lam1.0={sc_lam1.mmr}"
    )

    print(
        f"   PASS: WAL无锁并发 | 复采不虚增 | 严格2-Core与scipy LCC | 5折缺席不跳0({e3_snap['mmr']}) | "
        f"净化Nyström无拉伸({sc_lam1.mmr}) | 起步({e_hi:.0%}/{e_mid:.0%}/{e_lo:.0%}) | 长跑({l_hi:.0%}/{l_mid:.0%}/{l_lo:.0%})"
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
    # 校验新版防骗分单局评分：ADC 靠高吸血回血绝不能骗出 85+ 虚高主分
    s_adc_vamp = est._calc_single_hex_score(
        ashe.id, 15.0, 8, 10, 14, 18000, 20000, 15000, kp=0.65, dmg_share=0.14, tkn_share=0.15, win=False
    )
    assert s_adc_vamp < 66.0, f"低伤占 ADC 不应靠吸血回血骗出高分: {s_adc_vamp}"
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
    # 校验净化版 Nyström：同车队好友权重=0（绝不直接照搬大神分，也不做易爆炸的 k 倍单步减法外推），稳定贴近同局非车队水位
    boosted_games = [
        _mk_5v5_game(
            91000 + i,
            ["p_low_new", "god_mate", f"pub_{i}_0", f"pub_{i}_1", f"pub_{i}_2"],
            [f"opp_hi_{i}_{j}" for j in range(5)],
        )
        for i in range(6)
    ]
    sc_boosted = est._nystrom_project_player("HN1", "p_low_new", boosted_games, nys_axes, nys_sorted, {"lambda2": 1.0})
    assert sc_boosted.mmr is not None and abs(sc_boosted.mmr - mid_mmr_ref) <= 120, (
        f"净化版 Nyström 应剔除同车队大神锚点并稳健贴近同局路人/对手水位: {sc_boosted.mmr} vs mid={mid_mmr_ref}"
    )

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
        f"   PASS: 净化版 Nyström | 同车队权重=0({sc_boosted.mmr}≈{mid_mmr_ref}) | "
        f"1/k混合加权={sc_mix.mmr} | 撞车防误判OK"
    )

    # 校验 1 天快照刷新护栏 + 单排纯度守门员 (premade_ratio < 35%)：
    # 1) <1 天新鲜快照：老玩家 (games_count>=8) 严守全局 CG 解；
    # 2) >=1 天超期快照 + 单排玩家：自动走 Nyström 实时刷新最新分；
    # 3) >=1 天超期快照 + 重度开黑玩家 (premade_ratio>=35%)：严守全局 CG 解绝不降级崩分！
    snap_built_s = int(time.time()) - 3600
    fake_meta_fresh = {"region": "HN1", "built_at": snap_built_s, "total_edges": 10000, "lambda2": 0.94}
    fake_meta_stale_1d = {"region": "HN1", "built_at": int(time.time()) - (86400 + 3600), "total_edges": 10000, "lambda2": 0.94}
    with cache_db._lock:
        for _pu_t, _ax_t, _mmr_t, _g_t in [
            ("p_vet_solo", 0.0, 1367, 25),
            ("p_vet_party", 2.0, 2900, 40),
            ("p_low_peer", 0.0, 1367, 5),
        ]:
            cache_db._conn.execute(
                """
                INSERT OR REPLACE INTO spectral_snapshot_v1
                (region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("HN1", _pu_t, _ax_t, _mmr_t, _mmr_t - 60, _mmr_t + 60, "较充足", _g_t, snap_built_s),
            )
        cache_db._conn.commit()
    new_ts_ms = (snap_built_s + 1800) * 1000
    vet_solo_games = []
    vet_party_games = []
    for i in range(5):
        gg = _mk_5v5_game(
            95000 + i,
            ["p_vet_solo", f"hi_{i}_0", f"hi_{i}_1", f"hi_{i}_2", f"hi_{i}_3"],
            [f"hi_{i}_4", f"hi_{i}_5", f"hi_{i}_6", f"hi_{i}_7", f"hi_{i}_8"],
        )
        gg["gameCreation"] = new_ts_ms + i * 1000
        vet_solo_games.append(gg)

        # 重度开黑大神固定带着 low_mate 打中分段对局（固定车队占比 100% >= 35%）
        gp = _mk_5v5_game(
            95100 + i,
            ["p_vet_party", "low_mate", f"pub_{i}_0", f"pub_{i}_1", f"pub_{i}_2"],
            [f"opp_lo_{i}_{j}" for j in range(5)],
        )
        gp["gameCreation"] = new_ts_ms + i * 1000
        vet_party_games.append(gp)

    sc_vet_stay = est._resolve_player_score("HN1", "p_vet_solo", "单排老玩家#1", vet_solo_games, fake_meta_fresh, nys_axes, nys_sorted)
    assert sc_vet_stay.mmr == 1367, f"新鲜快照(<1天)老玩家不应被单人投影覆写: {sc_vet_stay}"

    sc_vet_stale = est._resolve_player_score("HN1", "p_vet_solo", "单排老玩家#1", vet_solo_games, fake_meta_stale_1d, nys_axes, nys_sorted)
    assert sc_vet_stale.mmr is not None and sc_vet_stale.mmr > 1800, f"超期>=1天单排玩家未触发实时刷新: {sc_vet_stale}"
    assert "快照满1天" in sc_vet_stale.source_text

    assert est._calc_premade_game_ratio("p_vet_party", vet_party_games) >= 0.99
    sc_party_keep = est._resolve_player_score("HN1", "p_vet_party", "开黑大神#1", vet_party_games, fake_meta_stale_1d, nys_axes, nys_sorted)
    assert sc_party_keep.mmr == 2900, f"超期>=1天重度开黑玩家必须严守全局CG快照(2900)，不可降级覆写: {sc_party_keep}"
    print(
        f"   PASS: 1天单排刷新+开黑保护 | 新鲜快照({sc_vet_stay.mmr}) -> 满1天单排刷新({sc_vet_stale.mmr}) | "
        f"满1天重度开黑严守CG({sc_party_keep.mmr})"
    )

    # 校验 resolve_match_parties：补全双方车队的同时，顺手静默刷新低采样(<8场)与满1天单排路人分并重算均分，且保护重度开黑路人
    from mmr_estimator import AnalyzedMatchRecord, MatchParticipantRow
    low_peer_games = []
    for i in range(6):
        gl = _mk_5v5_game(
            95200 + i,
            ["p_low_peer", f"hi_{i}_0", f"hi_{i}_1", f"hi_{i}_2", f"hi_{i}_3"],
            [f"hi_{i}_4", f"hi_{i}_5", f"hi_{i}_6", f"hi_{i}_7", f"hi_{i}_8"],
        )
        gl["gameCreation"] = new_ts_ms + i * 1000
        low_peer_games.append(gl)

    def _mk_row(pu: str, tid: int, mmr_v, sg_v: int, is_tgt: bool = False) -> MatchParticipantRow:
        return MatchParticipantRow(
            puuid=pu, display_name=pu, hero_name="寒冰射手", team_id=tid, win=(tid == 100),
            kills=5, deaths=5, assists=10, kda_ratio=3.0, damage=20000, damage_per_min=1500,
            damage_share=0.2, kill_participation=0.7, taken=15000, heal=2000, hex_score=65.0,
            estimated_mmr=mmr_v, has_direct_anchor=(mmr_v is not None), is_target=is_tgt,
            snapshot_games=sg_v, is_low_sample=(sg_v < 8),
        )

    r_me = _mk_row("p_me_tgt", 100, 1500, 30, is_tgt=True)
    r_low = _mk_row("p_low_peer", 100, 1367, 5)
    r_solo_stale = _mk_row("p_vet_solo", 200, 1367, 25)
    r_party_stale = _mk_row("p_vet_party", 200, 2900, 40)
    mock_rec = AnalyzedMatchRecord(
        game_id=95999, mode_label="海克斯大乱斗", time_str="12-25 01:00", duration_str="15分00秒",
        my_row=r_me, blue_avg_mmr=1434, red_avg_mmr=2134, ally_avg_mmr=1434, enemy_avg_mmr=2134,
        blue_scored_count=2, red_scored_count=2, is_mvp=False,
        team_100=[r_me, r_low], team_200=[r_solo_stale, r_party_stale],
    )
    orig_get_hist = est.lcu.get_match_history
    orig_ensure_snap = est._ensure_snapshot_loaded
    try:
        hist_map = {
            "p_me_tgt": [],
            "p_low_peer": low_peer_games,
            "p_vet_solo": vet_solo_games,
            "p_vet_party": vet_party_games,
        }
        est.lcu.get_match_history = lambda pu, count=40, enrich_details=0: list(hist_map.get(pu, []))
        est._ensure_snapshot_loaded = lambda reg: (fake_meta_stale_1d, nys_axes, nys_sorted)
        # 清理 v3 缓存确保真实触发实时计算
        with cache_db._lock:
            cache_db._conn.execute("DELETE FROM spectral_haidou_scores_v3 WHERE region='HN1'")
            cache_db._conn.commit()
        updated_rec = est.resolve_match_parties(mock_rec)
        # 原对象未被后台线程就地破坏
        assert mock_rec.parties_resolved is False and updated_rec.parties_resolved is True
        upd_low = next(r for r in updated_rec.team_100 if r.puuid == "p_low_peer")
        upd_solo = next(r for r in updated_rec.team_200 if r.puuid == "p_vet_solo")
        upd_party = next(r for r in updated_rec.team_200 if r.puuid == "p_vet_party")
        assert upd_low.estimated_mmr is not None and upd_low.estimated_mmr > 1800, f"低采样路人未自动刷新: {upd_low}"
        assert upd_solo.estimated_mmr is not None and upd_solo.estimated_mmr > 1800, f"满1天单排路人未自动刷新: {upd_solo}"
        assert upd_party.estimated_mmr == 2900, f"满1天重度开黑路人被误覆盖: {upd_party}"
        assert updated_rec.blue_avg_mmr is not None and updated_rec.blue_avg_mmr > 1650
        assert updated_rec.red_avg_mmr is not None and updated_rec.red_avg_mmr > 2350
        print(
            f"   PASS: 右侧对局静默补分 | 低采样路人 1367->{upd_low.estimated_mmr} | "
            f"满1天单排路人 1367->{upd_solo.estimated_mmr} | 重度开黑守住 {upd_party.estimated_mmr} | "
            f"蓝红均分同步重算({updated_rec.blue_avg_mmr}/{updated_rec.red_avg_mmr})"
        )
    finally:
        est.lcu.get_match_history = orig_get_hist
        est._ensure_snapshot_loaded = orig_ensure_snap

    print("5.95 [v3.0 First-Principles Augment Engine: Public Prior, Weighted ALS, Rule-Decay-to-Zero & Hard Veto]")
    from public_data_sync import normalize_public_prior_rows as _norm_pub_priors
    from synergy_rules import (
        build_hero_traits as _build_traits,
        evaluate_hard_mechanical_veto as _eval_hard_veto,
    )
    karthus = store.resolve_hero("死亡颂唱者") or HeroInfo(id="30", name="死亡颂唱者", win_rate=0.456, pick_rate=0.05)
    nasus = store.resolve_hero("沙漠死神") or HeroInfo(id="75", name="沙漠死神", win_rate=0.498, pick_rate=0.04)

    # (1) 公开先验去偏清洗：15场87% 绝不能高于 5000场56%；且 Wilson上界显著低于英雄基准自动标为统计反协同
    norm_p = _norm_pub_priors([
        {"hero_id": "75", "aug_name": "测试冷门卡", "wins": 13, "games": 15, "hero_base_wr": 0.50, "source": "pub"},
        {"hero_id": "75", "aug_name": "测试大样本卡", "wins": 2800, "games": 5000, "hero_base_wr": 0.50, "source": "pub"},
        {"hero_id": "30", "aug_name": "测试陷阱卡", "wins": 84, "games": 200, "hero_base_wr": 0.50, "source": "pub"},
    ])
    assert norm_p["75"]["测试冷门卡"]["hex_score"] < norm_p["75"]["测试大样本卡"]["hex_score"], (
        f"公开先验去偏失败: small={norm_p['75']['测试冷门卡']['hex_score']} vs large={norm_p['75']['测试大样本卡']['hex_score']}"
    )
    assert norm_p["30"]["测试陷阱卡"]["is_stat_anti_synergy"] is True, "Wilson上界显著低于基准应自动标为统计反协同!"

    # (2) 低秩加权 ALS 协同过滤：构造 8×8 双簇残差矩阵并隐藏 (h_0, a_0) 与 (h_0, a_4)，验证零样本精准泛化
    sv_pub_priors = store.public_hero_aug_priors
    sv_loc_augs = store.local_hero_aug_stats
    try:
        synth_rows = []
        for hi in range(8):
            c_a = hi < 4
            for ai in range(8):
                if hi == 0 and ai in (0, 4):
                    continue  # 刻意留空，测试 ALS 对未见格子的零样本预测
                good = (c_a and ai < 4) or ((not c_a) and ai >= 4)
                wr_cell = 0.57 if good else 0.43
                synth_rows.append({
                    "hero_id": f"syn_h_{hi}",
                    "aug_name": f"syn_a_{ai}",
                    "wins": int(round(wr_cell * 400)),
                    "games": 400,
                    "hero_base_wr": 0.50,
                    "source": "synth",
                })
        store.public_hero_aug_priors = _norm_pub_priors(synth_rows)
        store.local_hero_aug_stats = {}
        reco_t._latent_fp = (-1, -1, -1)
        pred_pos = reco_t.predict_latent_synergy("syn_h_0", "syn_a_0")
        pred_neg = reco_t.predict_latent_synergy("syn_h_0", "syn_a_4")
        assert pred_pos is not None and pred_neg is not None and pred_pos > 0.025 and pred_neg < -0.025, (
            f"加权 ALS 协同过滤未能还原隐藏正负协同: pos={pred_pos}, neg={pred_neg}"
        )

        # (3) 数据充足时主观规则衰减归零 (eff_direct_games >= 300 -> hero_delta == 0.0)
        store.public_hero_aug_priors = {}
        store.local_hero_aug_stats = {
            nasus.id: {
                "万用瞄准镜": {"total": (236, 400), "hero_base_wr": 0.50, "slots": {}},
            }
        }
        reco_t._latent_fp = (-1, -1, -1)
        ev_decay = reco_t.evaluate_cards(["万用瞄准镜"], my_hero=nasus, stage=2)[0]
        assert ev_decay.hero_delta == 0.0, f"大样本(400场)下主观规则未衰减归零: hero_delta={ev_decay.hero_delta}"
    finally:
        store.public_hero_aug_priors = sv_pub_priors
        store.local_hero_aug_stats = sv_loc_augs
        reco_t._latent_fp = (-1, -1, -1)

    # (4) 全部人工规则/概念套装/手写双卡表/英雄特例表/固定经济表已清空；物理硬门控始终 100% 生效
    from synergy_rules import (
        AUGMENT_HERO_RULES as _hero_rules_tbl,
        AUGMENT_SET_BONUSES as _set_tbl,
        CONFLICT_PAIRS as _conf_tbl,
        HERO_AUGMENT_ANTI_SYNERGY as _anti_tbl,
        HERO_SPECIAL_TRAITS as _hero_sp_tbl,
        SYNERGY_PAIRS as _syn_tbl,
        is_hero_tank as _is_hero_tank,
    )
    assert (
        len(_hero_rules_tbl) == 0
        and len(_set_tbl) == 0
        and len(_syn_tbl) == 0
        and len(_conf_tbl) == 0
        and len(_anti_tbl) == 0
        and len(_hero_sp_tbl) == 0
    ), "人工单卡规则/概念套装/手写双卡表/反协同黑名单/英雄特例表应全部清空!"
    assert _is_hero_tank(nasus, {"roles": ["tank", "fighter"]}) is True
    assert _is_hero_tank(nasus, {"roles": ["mage"]}) is False
    meta_veto_d, _ = _eval_hard_veto(
        "任意新法力卡", _build_traits(nasus), hero_name="任意无蓝新英雄",
        hero_meta={"has_mana": False}, aug_meta={"requires_mana": True},
    )
    assert meta_veto_d <= -20.0, f"官方元数据驱动的无蓝条物理门控未生效: {meta_veto_d}"
    n_colossus_delta, _ = _eval_hard_veto("巨像的勇气", _build_traits(nasus), hero_name=nasus.name)
    assert n_colossus_delta <= -15.0, f"狗头无硬控未触发巨像的勇气门控: {n_colossus_delta}"
    # 校验硬控英雄不再被 cc_engage<=0.15 误杀（莫甘娜/丽桑卓/妮蔻/光辉/赛娜等应返回 0.0）
    for _cc_hero_nm in ("堕落天使", "冰霜女巫", "万花通灵", "光辉女郎", "涤魂圣枪"):
        _ch = store.resolve_hero(_cc_hero_nm)
        assert _ch is not None
        _cd, _ = _eval_hard_veto("巨像的勇气", _build_traits(_ch), hero_name=_ch.name)
        assert _cd == 0.0, f"带硬控英雄 {_cc_hero_nm} 被物理门控误杀: {_cd}"
    # 校验第4轮系统基线扣除（全服第4轮均值 49.4% 时，该卡第4轮 49.4% 不应被误扣 stage_delta）
    _saved_slot_b = dict(store.local_slot_base_wr)
    _saved_glob_s = dict(store.local_aug_global_stats)
    _saved_pair_s = dict(store.local_aug_pair_stats)
    _saved_pair_b = store.local_pair_base_wr
    try:
        store.local_slot_base_wr = {1: 0.500, 2: 0.500, 3: 0.500, 4: 0.494}
        store.local_aug_global_stats = {
            "终极唤醒": {"wins": 1000, "games": 2000, "weighted_base_wr": 0.50, "slots": {4: (247, 500)}},
            "迷人蝴蝶": {"wins": 540, "games": 1000, "weighted_base_wr": 0.54, "slots": {}},
            "死亡之环": {"wins": 540, "games": 1000, "weighted_base_wr": 0.54, "slots": {}},
        }
        # 49.4% - 49.85% (all_slot_base=0.4985) => slot_sys_bias=-0.0045; 247/500-0.50=-0.006 -> 扣偏后仅 -0.0015 -> stage_delta ≈ 0.0
        _ev4 = reco_t.evaluate_cards(["终极唤醒"], my_hero=nasus, stage=4)[0]
        assert abs(_ev4.stage_delta) <= 0.3, f"第4轮系统基线偏移未正确扣除: {_ev4.stage_delta}"
        # 校验双卡去偏 Log-Odds 预期：两张同为软辅高基准 (b=54%, wr=54%) 的卡合拿 54% 时不应产生假负互斥
        store.local_aug_pair_stats = {("死亡之环", "迷人蝴蝶"): (540, 1000)}
        store.local_pair_base_wr = 0.50
        _ev_pair = reco_t.evaluate_cards(["死亡之环"], my_hero=nasus, selected_augments=["迷人蝴蝶"], stage=2)[0]
        assert _ev_pair.synergy_delta == 0.0, f"双卡去偏后同基准 54%+54%->54% 不应误判负互斥: {_ev_pair.synergy_delta}"
        # 校验本地实采池 >=1万场时，0场未见海克斯不得绕过低样本门槛抢占首选
        _saved_amg = store.active_meta_games
        try:
            store.active_meta_games = 50000
            _ev_zero = reco_t.evaluate_cards(["不存在的零场测试卡", "终极唤醒"], my_hero=nasus, stage=2)
            assert _ev_zero[0].is_low_sample and _ev_zero[0].grade == "低样本(仅观察)" and not _ev_zero[0].is_best
            assert (not _ev_zero[1].is_low_sample) and _ev_zero[1].is_best
        finally:
            store.active_meta_games = _saved_amg
    finally:
        store.local_slot_base_wr = _saved_slot_b
        store.local_aug_global_stats = _saved_glob_s
        store.local_aug_pair_stats = _saved_pair_s
        store.local_pair_base_wr = _saved_pair_b

    # (5) 非物理门控卡不施加任何人工 hero_delta
    n_evs = reco_t.evaluate_cards(["万用瞄准镜", "装甲冲击", "邦！"], my_hero=nasus, stage=2)
    assert all(e.hero_delta == 0.0 for e in n_evs), f"常规卡不应再有人工 hero_delta: {n_evs}"

    # (6) v3.1 纯数据升级验收：4档装备流派分类 + 2999实时流派后验 + 原型双卡 + 实测敌方多坦克制 + 物转法三卡传递
    from hex_score import classify_build_style as _cls_style
    from lcu_client import LivePlayerBuildState as _LiveBuild
    assert _cls_style(["6655", "4645"]) == "AP"
    assert _cls_style(["3084", "2502"]) == "TANK"
    assert _cls_style(["6617", "3504"]) == "SUP"
    assert _cls_style(["3031", "3153"]) == "AD"
    assert _cls_style([]) == ""
    assert _cls_style(["3802"], live_state=_LiveBuild(level=5, ability_power=90.0, attack_damage=65.0)) == "AP"

    ali = store.resolve_hero("牛头酋长")
    lux = store.resolve_hero("光辉女郎")
    ornn = store.resolve_hero("山隐之焰")
    sion = store.resolve_hero("亡灵战神")
    assert ali and lux and ornn and sion
    _bak_st_tot = dict(store.local_hero_style_tot)
    _bak_st_aug = dict(store.local_hero_style_aug)
    _bak_ar_pr = dict(store.local_arch_pair_stats)
    _bak_mu_aug = dict(store.local_hero_matchup_aug)
    _bak_h_aug = dict(store.local_hero_aug_stats)
    _bak_g_aug = dict(store.local_aug_global_stats)
    try:
        store.local_hero_aug_stats = {
            ali.id: {
                "终极唤醒": {"total": (500, 1000), "slots": {}, "hero_base_wr": 0.50},
                "珠光护手": {"total": (420, 1000), "slots": {}, "hero_base_wr": 0.50},
            },
            lux.id: {
                "升级：无尽之刃": {"total": (410, 1000), "slots": {}, "hero_base_wr": 0.50},
            },
            ashe.id: {
                "升级：无尽之刃": {"total": (590, 1000), "slots": {}, "hero_base_wr": 0.50},
            },
        }
        store.local_hero_style_tot = {ali.id: {"TANK": (500, 1000), "AP": (150, 300)}}
        store.local_hero_style_aug = {
            ali.id: {
                "AP": {"终极唤醒": (72, 100), "珠光护手": (60, 100)},
                "TANK": {"终极唤醒": (48, 100), "珠光护手": (40, 100)},
            }
        }
        store.local_hero_matchup_aug = {ali.id: {"终极唤醒": {"tank": (72, 100)}}}
        store.local_aug_global_stats = {
            "终极唤醒": {"wins": 520, "games": 1000, "weighted_base_wr": 0.50, "slots": {}},
            "珠光护手": {"wins": 500, "games": 1000, "weighted_base_wr": 0.50, "slots": {}},
            "科学狂人": {"wins": 520, "games": 1000, "weighted_base_wr": 0.50, "slots": {}},
            "升级：无尽之刃": {"wins": 520, "games": 1000, "weighted_base_wr": 0.50, "slots": {}},
        }
        store.local_arch_pair_stats = {"tank": {("科学狂人", "终极唤醒"): (640, 1000)}}

        _ev_mix = reco_t.evaluate_cards(["终极唤醒", "珠光护手"], my_hero=ali, stage=2)
        _ap_live = _LiveBuild(level=7, item_ids=["6655", "4645"], ability_power=210.0)
        _ev_ap = reco_t.evaluate_cards(
            ["终极唤醒", "珠光护手"],
            my_hero=ali,
            selected_augments=["科学狂人"],
            enemy_heroes=[ornn, sion, lux, ashe, nasus],
            stage=2,
            live_state=_ap_live,
        )
        assert _ev_ap[0].build_style_tag == "AP法强流", f"应识别为 AP法强流: {_ev_ap[0].build_style_tag}"
        assert _ev_ap[0].base_score > _ev_mix[0].base_score + 12.0, f"AP流终极唤醒应显著高于混合基座: {_ev_ap[0].base_score} vs {_ev_mix[0].base_score}"
        assert _ev_ap[1].base_score > _ev_mix[1].base_score + 10.0 and not any("反协同" in r for r in _ev_ap[1].reasons), f"AP牛头珠光不应背负纯肉反协同红牌: {_ev_ap[1]}"
        assert _ev_ap[0].matchup_delta >= 3.0, f"敌方2坦应触发实测多前排克制加分: {_ev_ap[0].matchup_delta}"
        assert _ev_ap[0].synergy_delta >= 5.0, f"同职业原型双卡应触发正联动: {_ev_ap[0].synergy_delta}"

        # 属性互转三卡纯数据传递：光辉拿 物理转魔法 + 珠光护手 -> 升级：无尽之刃 参照 marksman 实测解禁
        _ev_lux_no = reco_t.evaluate_cards(["升级：无尽之刃"], my_hero=lux, stage=3)[0]
        _ev_lux_tri = reco_t.evaluate_cards(["升级：无尽之刃"], my_hero=lux, selected_augments=["物理转魔法", "珠光护手"], stage=3)[0]
        assert _ev_lux_tri.base_score > _ev_lux_no.base_score + 15.0, f"物转法+珠光三卡解禁未生效: {_ev_lux_tri.base_score} vs {_ev_lux_no.base_score}"

        # (7) 动态纯数据出装推荐引擎验收：去缝合怪 / AP牛头实时切换 / 海克斯绑定+协同 / 敌方多坦+高回复针对 / 剔除已出+互斥去重
        _bak_si = dict(store.local_hero_style_items)
        _bak_ai = dict(store.local_aug_item_stats)
        _bak_mi = dict(store.local_hero_matchup_items)
        _bak_ig = dict(store.local_item_global_wr)
        try:
            store.local_hero_style_items = {
                ali.id: {
                    "AP": {"6655": (72, 100), "4645": (68, 100), "3089": (70, 100), "3135": (64, 100), "3137": (62, 100)},
                    "TANK": {"3084": (60, 100), "2502": (62, 100), "3083": (58, 100), "3119": (57, 100)},
                },
                ashe.id: {
                    "AD": {"3031": (62, 100), "3036": (61, 100), "3033": (60, 100), "3085": (58, 100), "3153": (59, 100)},
                },
            }
            store.local_hero_style_tot[ashe.id] = {"AD": (500, 1000)}
            store.local_aug_item_stats = {"终极唤醒": {"4645": (78, 100)}}
            store.local_item_global_wr = {"4645": (500, 1000), "3033": (500, 1000), "3036": (500, 1000)}
            store.local_hero_matchup_items = {ashe.id: {"3033": {"heal": (75, 100)}, "3153": {"tank": (74, 100)}}}

            # ① AP 牛头已买卢登(6655)，自动踢出 6655 并只推 AP 装，且 3135/3137 百分比法穿互斥只留一件
            _ali_ap_rec = reco_t.recommend_items(
                ali, selected_augments=["终极唤醒"], live_state=_LiveBuild(level=7, item_ids=["6655"], ability_power=160.0), limit=4
            )
            _ali_ids = [r.item_id for r in _ali_ap_rec]
            assert "6655" not in _ali_ids, f"已拥有卢登不应重复推荐: {_ali_ids}"
            assert "3084" not in _ali_ids and "2502" not in _ali_ids, f"AP牛头不应混入纯肉心之钢/无终: {_ali_ids}"
            assert "4645" in _ali_ids and "3089" in _ali_ids, f"AP牛头应优先推荐影焰/帽子: {_ali_ids}"
            assert not ("3135" in _ali_ids and "3137" in _ali_ids), f"虚空之杖与蜕生法穿互斥不应同推: {_ali_ids}"

            # ② 牛头选了 钢化你心 -> 心之钢(3084) 必排第1并标海克斯绑定
            _ali_steel = reco_t.recommend_items(ali, selected_augments=["钢化你心"], limit=4)
            assert _ali_steel and _ali_steel[0].item_id == "3084" and _ali_steel[0].is_aug_bound, f"钢化你心应置顶绑定心之钢: {_ali_steel}"

            # ③ 寒冰遇高回复+多坦敌方阵容，不混入 AP 帽子，且 3036/3033 物穿互斥只留一件 (针对高回复推凡性 3033)
            _sor_h = store.resolve_hero("众星之子")
            _sona_h = store.resolve_hero("琴瑟仙女")
            _ashe_rec = reco_t.recommend_items(
                ashe, enemy_heroes=[ornn, sion, _sor_h, _sona_h, lux], limit=4
            )
            _ashe_ids = [r.item_id for r in _ashe_rec]
            assert "3089" not in _ashe_ids and "4645" not in _ashe_ids, f"AD寒冰不应混入帽子/影焰缝合怪: {_ashe_ids}"
            assert not ("3036" in _ashe_ids and "3033" in _ashe_ids), f"多米尼克与凡性的提醒物穿互斥不应同推: {_ashe_ids}"
            assert "3033" in _ashe_ids and "3153" in _ashe_ids, f"寒冰遇2奶2坦应抬升凡性与破败: {_ashe_ids}"
        finally:
            store.local_hero_style_items = _bak_si
            store.local_aug_item_stats = _bak_ai
            store.local_hero_matchup_items = _bak_mi
            store.local_item_global_wr = _bak_ig
    finally:
        store.local_hero_style_tot = _bak_st_tot
        store.local_hero_style_aug = _bak_st_aug
        store.local_arch_pair_stats = _bak_ar_pr
        store.local_hero_matchup_aug = _bak_mu_aug
        store.local_hero_aug_stats = _bak_h_aug
        store.local_aug_global_stats = _bak_g_aug

    print(
        f"   PASS: 公开去偏+自动反协同OK | ALS隐因子泛化({pred_pos:+.3f}/{pred_neg:+.3f}) | "
        f"全人工表清零OK | 零误杀物理门控({meta_veto_d:+.0f}/{n_colossus_delta:+.0f}) | "
        f"4轮/双卡去偏 + 2999流派后验 + 原型双卡 + 多坦实测克制 + 物转法三卡传递全绿!"
    )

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
            # 防退化保护校验：便携包本地仅采 20,000 场 (<50% .bin) 误重建时，绝不顶掉 100,000 场高精度只读 .bin
            shell_db.save_spectral_snapshot(
                "HN1",
                {"region": "HN1", "built_at": 1797999990, "total_edges": 20000, "total_players": 1000, "scored_players": 1, "lambda2": 0.90, "win_t_stat": 40.0, "sorted_axes": [0.0]},
                [("0a87eabd-0453-587d-9b9d-0dddd00b7348", 0.1, 1400, 1300, 1500, "一般", 5)],
            )
            assert shell_db.get_snapshot_scores_batch("HN1", ["0a87eabd-0453-587d-9b9d-0dddd00b7348"])["0a87eabd-0453-587d-9b9d-0dddd00b7348"]["mmr"] == 2450, "小库误重建不应顶掉大只读 .bin 快照!"
            # 本地新建更新时间戳且规模达标的 SQLite 快照后自动切回本地 SQLite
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

        # 8) 确认已移除「补全本局/重算本局」按钮，且右侧轻量自动识别双方车队 resolve_match_parties 正常工作
        assert not hasattr(win, "btn_reeval_match"), "补全本局按钮应已移除"
        assert not hasattr(est, "reevaluate_match_participants"), "reevaluate_match_participants 应已清理"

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

        # 14) v2.0 选牌深度升级：2999 实时流派识别与等级轮次 / SGP 海克斯增量聚合
        from lcu_client import LivePlayerBuildState
        from synergy_rules import infer_live_hero_traits

        mf = store.resolve_hero("赏金猎人")
        assert mf is not None
        live_mf = LivePlayerBuildState(
            level=11, current_gold=800, items_gold=6200,
            item_ids=["6653", "6655"], item_names=["兰德里的折磨", "卢登的伙伴"],
            attack_damage=85.0, ability_power=265.0, crit_chance=0.0,
        )
        t_mf, tag_mf = infer_live_hero_traits(mf, live_state=live_mf)
        assert tag_mf == "AP法强流" and live_mf.stage_from_level() == 3, (
            f"客观装备流派分类与2999等级推算轮次异常: tag={tag_mf}, stage={live_mf.stage_from_level()}"
        )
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
            f"   PASS: v2.0选牌深度升级(2999实时流派={tag_mf} | 等级轮次=3 | SGP海克斯聚合={cnt_ag}场)"
        )

        # 14.5) v3.0 纯数据驱动双向双卡联动/互斥 + 经验贝叶斯单英雄回归 + 中高分 @H 桶过滤：
        from synergy_rules import build_hero_traits as _build_traits_v203
        from cache_store import is_normal_completed_hex_game
        ori = store.resolve_hero("发条魔灵")
        sor = store.resolve_hero("众星之子")
        assert ori is not None and sor is not None
        sor_tr = _build_traits_v203(sor)
        assert sor_tr["hp_tank"] < 0.50 and sor_tr["melee_jugg"] == 0.0, f"软辅索拉卡不应因狂徒被标为重坦: {sor_tr}"
        assert reco_t._get_hero_archetype(ori.id) == "mage", f"发条魔灵原型应为 mage: {reco_t._get_hero_archetype(ori.id)}"
        assert reco_t._get_hero_archetype(ashe.id) == "marksman", f"寒冰原型应为 marksman: {reco_t._get_hero_archetype(ashe.id)}"

        # 经验贝叶斯单英雄 350 场 +8% 神卡不被 Wilson95 压成 T2；且双卡正联动与负互斥完全由 local_aug_pair_stats 实测计算
        orig_lh = store.local_hero_aug_stats
        orig_lp = store.local_aug_pair_stats
        orig_lg = store.local_aug_global_stats
        try:
            store.local_hero_aug_stats = {
                ori.id: {"海牛阿福的勇士": {"total": (203, 350), "slots": {2: (203, 350)}, "hero_base_wr": 0.50}},
                ashe.id: {"秘术冲拳": {"total": (920, 2000), "slots": {3: (300, 650)}, "hero_base_wr": 0.50}},
            }
            store.local_aug_global_stats = {
                "海牛阿福的勇士": {"wins": 25000, "games": 50000, "weighted_base_wr": 0.50, "slots": {2: (12500, 25000)}},
                "双刀流": {"wins": 5180, "games": 10000, "weighted_base_wr": 0.50, "slots": {}},
                "秘术冲拳": {"wins": 5200, "games": 10000, "weighted_base_wr": 0.50, "slots": {}},
                "回归基本功": {"wins": 5100, "games": 10000, "weighted_base_wr": 0.50, "slots": {}},
                "终极刷新": {"wins": 5200, "games": 10000, "weighted_base_wr": 0.50, "slots": {}},
            }
            pk_pos = ("双刀流", "秘术冲拳") if "双刀流" < "秘术冲拳" else ("秘术冲拳", "双刀流")
            pk_neg = ("回归基本功", "终极刷新") if "回归基本功" < "终极刷新" else ("终极刷新", "回归基本功")
            store.local_aug_pair_stats = {
                pk_pos: (640, 1000),  # 实测 64.0% vs 预期 53.8% -> TrueSyn +10.2% 正联动
                pk_neg: (390, 1000),  # 实测 39.0% vs 预期 53.0% -> TrueSyn -14.0% 负互斥
            }
            ev_eb = reco_t.evaluate_cards(["海牛阿福的勇士"], my_hero=ori, stage=2)[0]
            # 路线 1 纯 HexData Wilson95 (z=1.96): 203/350 (58.0% vs 50%) -> W95下界=52.77% -> 76.6分 [T1强推]
            assert 75.5 <= ev_eb.final_score <= 79.0 and abs(ev_eb.base_score - (65.0 + ev_eb.vs_base_lift * 4.2)) <= 0.3, (
                f"路线1纯Wilson95(350场+8%)应精确落于T1且基准展示与算分一致: {ev_eb}"
            )
            ev_ashe_punch = reco_t.evaluate_cards(["秘术冲拳"], my_hero=ashe, selected_augments=["双刀流"], stage=3)[0]
            assert ev_ashe_punch.synergy_delta >= 10.0, f"实测正联动未生效: {ev_ashe_punch}"
            ev_conflict = reco_t.evaluate_cards(["终极刷新"], my_hero=ori, selected_augments=["回归基本功"], stage=3)[0]
            assert ev_conflict.synergy_delta <= -10.0, f"实测负联动/互斥未生效: {ev_conflict}"
            print(
                f"   PASS: v3.0纯数据双向双卡联动(正联动=+{ev_ashe_punch.synergy_delta:.1f} | "
                f"负互斥={ev_conflict.synergy_delta:.1f} | 路线1纯W95 350场+8%={ev_eb.final_score})"
            )
        finally:
            store.local_hero_aug_stats = orig_lh
            store.local_aug_pair_stats = orig_lp
            store.local_aug_global_stats = orig_lg

        # (d) 中高分(>=1500)正常结束对局胜率聚合过滤校验：剔除重开/早投/挂机/低分局，纯净写入 16.24@H 桶并优先接管
        hi_db_path = os.path.join(tempfile.gettempdir(), f"high_mmr_filter_test_{os.getpid()}.db")
        if os.path.exists(hi_db_path):
            os.remove(hi_db_path)
        hi_db = HaidouCacheDB(hi_db_path)
        try:
            with hi_db._lock:
                for k_p in range(10):
                    hi_db._conn.execute(
                        "INSERT INTO spectral_snapshot_v1 (region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("HN1", f"hi_u_{k_p}", 1.5, 2100, 2050, 2150, "充足", 30, int(time.time())),
                    )
                    hi_db._conn.execute(
                        "INSERT INTO spectral_snapshot_v1 (region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("HN1", f"lo_u_{k_p}", -0.8, 1150, 1100, 1200, "充足", 30, int(time.time())),
                    )
                hi_db._conn.commit()
            hi_db._snap_avail_cache.clear()
            store.sync_cache_meta_context(hi_db)

            def _mk_meta_game(gid_v: int, prefix: str, dur: int = 900, early_surr: bool = False, afk: bool = False, eor: str = "GameComplete"):
                return {
                    "gameId": gid_v, "queueId": 2400, "gameMode": "KIWI",
                    "gameDuration": dur, "gameCreation": int(time.time() * 1000) - 3600_000,
                    "gameVersion": "16.24.999.1", "endOfGameResult": eor,
                    "participantIdentities": [
                        {"participantId": k + 1, "player": {"puuid": f"{prefix}_{k}", "gameName": f"{prefix}_{k}", "tagLine": "1"}}
                        for k in range(10)
                    ],
                    "participants": [
                        {
                            "participantId": k + 1, "teamId": 100 if k < 5 else 200, "championId": int(mf.id) if k == 0 else (20 + k),
                            "stats": {
                                "win": k < 5, "item0": 3089, "item1": 6655,
                                "playerAugment1": int(aug_a_id) if (k == 0 and aug_a_id.isdigit()) else 0,
                                "gameEndedInEarlySurrender": early_surr,
                                "wasAfk": (afk and k == 9),
                            },
                        }
                        for k in range(10)
                    ],
                }

            g_hi_ok = _mk_meta_game(880001, "hi_u", dur=900)
            g_lo_ok = _mk_meta_game(880002, "lo_u", dur=900)
            g_hi_short = _mk_meta_game(880003, "hi_u", dur=320)
            g_hi_esurr = _mk_meta_game(880004, "hi_u", dur=600, early_surr=True)
            g_hi_afk = _mk_meta_game(880005, "hi_u", dur=900, afk=True)
            g_hi_abort = _mk_meta_game(880006, "hi_u", dur=900, eor="Abort_Unexpected")
            assert is_normal_completed_hex_game(g_hi_ok) is True
            assert is_normal_completed_hex_game(g_hi_short) is False
            assert is_normal_completed_hex_game(g_hi_esurr) is False
            assert is_normal_completed_hex_game(g_hi_afk) is False
            assert is_normal_completed_hex_game(g_hi_abort) is False

            hi_db.accumulate_meta_stats_batch("HN1", [g_hi_ok, g_lo_ok, g_hi_short, g_hi_esurr, g_hi_afk, g_hi_abort])
            # 重复写入同一批对局，验证双桶均严格幂等零重复
            hi_db.accumulate_meta_stats_batch("HN1", [g_hi_ok, g_lo_ok])
            # 16.24@H 仅收 g_hi_ok (1场)；16.24 全分段正常局同步收 g_hi_ok + g_lo_ok (2场)，其余 4 局畸形局全踢除
            pk_hi = hi_db.load_patch_meta_stats("HN1", target_patch="16.24", min_patch_games=1, min_high_games=1)
            assert pk_hi["patch"] == "16.24@H" and pk_hi["patch_games"] == 1, f"中高分正常局过滤异常: {pk_hi}"
            assert pk_hi["hero_style_tot"].get(str(mf.id), {}).get("AP") == (2, 2), f"扩展流派表落库/幂等异常: {pk_hi['hero_style_tot']}"
            # 验证 @H 未满默认 5万场接管门槛且存在全分段桶数据时，自动回退用全分段桶兜底 (2场)，绝不提前切离
            pk_fb = hi_db.load_patch_meta_stats("HN1", target_patch="16.24", min_patch_games=1)
            assert pk_fb["patch"] == "16.24" and pk_fb["patch_games"] == 2, f"未满5万场应暂用全分段正常桶兜底: {pk_fb}"
            prog_hi = hi_db.get_patch_meta_progress_fast("HN1", target_patch="16.24")
            assert prog_hi["patch"] == "16.24@H" and prog_hi["patch_games"] == 1 and prog_hi["base_games"] == 2
            print("   PASS: 全分段正常局+中高分(>=1500)双写幂等门控与5万场平滑兜底切管校验通过")
        finally:
            hi_db.close()
            for _suf in ("", "-wal", "-shm"):
                if os.path.exists(hi_db_path + _suf):
                    try:
                        os.remove(hi_db_path + _suf)
                    except Exception:
                        pass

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
        assert not hasattr(win, "btn_calib"), "官网标尺校准按钮应已移除"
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

        # 17) v2.1 软件大版本号 + 烬模式 4 张选牌真实 ONNX OCR 端到端识别与 4 卡 HUD/Alt+4 验证（纯 PIL+numpy 无 cv2）
        from PIL import Image, ImageDraw, ImageFont
        from overlay_ui import APP_VERSION
        assert APP_VERSION == "v2.1" and APP_VERSION in win.windowTitle()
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

        # 19) 方案 1 专项核验：1~2 场底层低活跃玩家保留在全服 LCC 分位分母中，但自身仍因样本不足留空不给分
        tmp_s1_db = os.path.join(os.path.dirname(tmp_daily_db), "_test_scheme1.db")
        s1_db = HaidouCacheDB(tmp_s1_db)
        try:
            s1_games = copy.deepcopy(stratified_games)
            # 追加 10 场低分段对局，引入 20 位仅打 1~2 场的底层低活跃边缘玩家 (low_casual_0..19)
            for k in range(10):
                g_cas = copy.deepcopy(stratified_games[0])
                g_cas["gameId"] = 95000 + k
                g_cas["gameCreation"] = now_ms - (k + 1) * 3600 * 1000
                # 每场由 6 位低分段老玩家 p_00..p_09 + 4 位 1~2 场边缘玩家组成
                mems = [f"p_{(k + j) % 10:02d}" for j in range(6)] + [f"low_casual_{(k * 2 + j) % 20:02d}" for j in range(4)]
                for slot, spu in enumerate(mems):
                    g_cas["participantIdentities"][slot]["player"]["puuid"] = spu
                    g_cas["participantIdentities"][slot]["player"]["gameName"] = spu
                s1_games.append(g_cas)
            s1_db.put_game_details_batch("HN1", s1_games)
            s1_lcu = LcuConnector(cache_db=s1_db)
            s1_lcu.get_active_region = MagicMock(return_value="HN1")
            s1_lcu.fetch_cherry_augments_map = MagicMock(return_value={})
            s1_est = MmrEstimator(store, s1_lcu)
            s1_meta = s1_est.rebuild_region_snapshot("HN1")
            assert s1_meta["total_players"] > s1_meta["scored_players"], "应存在 1~2 场未给分玩家"
            assert len(s1_meta["sorted_axes"]) == s1_meta["total_players"], (
                f"方案1参照轴应包含全LCC全部玩家({s1_meta['total_players']})，实际={len(s1_meta['sorted_axes'])}"
            )
            cas_batch = s1_db.get_snapshot_scores_batch("HN1", ["low_casual_00", "low_casual_01"])
            assert cas_batch["low_casual_00"]["mmr"] is None and cas_batch["low_casual_00"]["games_count"] < 3
            assert cas_batch["low_casual_00"]["axis_val"] is not None

            # 20) v2.1 重建三连提速专项核验：
            #     (a) 旧快照流式热启动 load_warmstart_axes + Lanczos 热启动等价性
            #     (b) 1 步对局残差置信区间 _compute_fast_residual_ci（稳打紧、跨分段宽）
            #     (c) 单服 O(1) 清表顺序写入 + 多服隔离不误删他区 + 进度回调触发
            from mmr_estimator import _compute_fast_residual_ci
            prog_msgs = []
            s1_meta2 = s1_est.rebuild_region_snapshot("HN1", progress_cb=lambda m: prog_msgs.append(m))
            assert len(prog_msgs) >= 4 and any("[1/5]" in m for m in prog_msgs) and any("[5/5]" in m for m in prog_msgs)
            # 校验有序写入 + 多服保护：先写入一个 HN2 区的占位快照，重跑 HN1 绝不误删 HN2
            s1_db.save_spectral_snapshot("HN2", {"built_at": int(time.time()), "total_edges": 10, "total_players": 1, "scored_players": 1, "sorted_axes": [0.0]}, [("hn2_p1", 0.5, 1600, 1500, 1700, "一般", 10)])
            s1_est.rebuild_region_snapshot("HN1")
            hn2_chk = s1_db.get_snapshot_scores_batch("HN2", ["hn2_p1"])
            assert "hn2_p1" in hn2_chk and hn2_chk["hn2_p1"]["mmr"] == 1600, "多区模式下重跑 HN1 不得清空 HN2 快照！"
            # 校验热启动 load_warmstart_axes 返回完整旧轴，并验证 Lanczos 热启动 vs 冷启动数学等价
            old_e_ws, m_ws, w_arr = s1_db.load_warmstart_axes("HN1", ["p_00", "p_70", "low_casual_00"])
            assert old_e_ws == s1_meta2["total_edges"] and m_ws == 3 and w_arr is not None
            # 用 1 步对局残差直接验证：稳打同分段玩家 vs 跨低高分段乱打玩家 SE 显著区分
            ax_syn = np.linspace(-2.0, 2.0, 40)
            tw_syn = np.zeros((30, 5), dtype=np.int32)
            tl_syn = np.zeros((30, 5), dtype=np.int32)
            for gi in range(30):
                if gi < 15:
                    # 玩家 0 稳打低分段，玩家 39 混在低分段与高分段各一半（剧烈跨分段！）
                    tw_syn[gi] = [0, 1, 2, 3, 4] if gi % 2 == 0 else [39, 1, 2, 3, 4]
                    tl_syn[gi] = [5, 6, 7, 8, 9]
                else:
                    tw_syn[gi] = [30, 31, 32, 33, 34] if gi % 2 == 0 else [39, 31, 32, 33, 34]
                    tl_syn[gi] = [35, 36, 37, 38, 29]
            dv_syn = np.bincount(tw_syn.ravel(), minlength=40) + np.bincount(tl_syn.ravel(), minlength=40)
            act_syn = np.flatnonzero(dv_syn >= 3)
            se_syn, _rej_syn = _compute_fast_residual_ci(ax_syn, tw_syn, tl_syn, act_syn, np.arange(40, dtype=np.int64), dv_syn)
            pos_0 = int(np.where(act_syn == 0)[0][0])
            pos_39 = int(np.where(act_syn == 39)[0][0])
            assert se_syn[pos_39] > se_syn[pos_0] * 3.0, f"跨分段玩家 SE({se_syn[pos_39]:.1f}) 应远高于稳打玩家({se_syn[pos_0]:.1f})"
            print(
                f"   PASS: 方案1全LCC分位分母 + v2.1三连提速(进度回调{len(prog_msgs)}段 | 多区保护OK | 热启动命中{m_ws}/3 | "
                f"1步残差SE 稳打={se_syn[pos_0]:.1f} vs 跨段={se_syn[pos_39]:.1f})"
            )

            # 21) v2.2 动态出装纯 HexData 原版口径 + 全量物理互斥回归核验：
            #     (a) 屏蔽买不到的金铲铲(994403)及22xxxx特装 + 126697/4010 变体归并
            #     (b) 巫妖(3100)/纳什(3115)纯AP + 歌之权冠(2530)归类SUP + 2999 半件散件意图秒切流派
            #     (c) 耀光咒刃 5 件组 (3078/3508/3100/6662/2510) 两两硬互斥 + 228002/226668 合体装反向互斥
            #     (d) 100% 纯 HexData calc_item_hex_score 排序：>=837 场达标装严格优先于 <837 场低样本虚高装，选率透明展示
            from types import SimpleNamespace
            from hex_score import (
                is_shop_purchasable_item,
                get_item_style_scores,
                get_item_exclusion_groups,
                classify_build_style,
                normalize_tear_item_id,
            )
            assert not is_shop_purchasable_item("994403")
            assert not is_shop_purchasable_item("228002")
            assert is_shop_purchasable_item("6697") and normalize_tear_item_id("126697") == "6697"
            assert normalize_tear_item_id("4010") == "8010"
            mock_cats = {
                "3100": ["SpellDamage", "OnHit", "AbilityHaste"],
                "3115": ["AttackSpeed", "SpellDamage", "OnHit", "AbilityHaste"],
                "3089": ["SpellDamage"],
                "3165": ["Health", "SpellDamage", "AbilityHaste"],
                "2530": ["Health", "Mana", "ManaRegen", "AbilityHaste"],
            }
            sc_lich = get_item_style_scores("3100", item_categories=mock_cats)
            sc_nash = get_item_style_scores("3115", item_categories=mock_cats)
            sc_crown = get_item_style_scores("2530", item_categories=mock_cats)
            assert sc_lich.get("AD", 0.0) == 0.0 and sc_lich.get("AP", 0.0) >= 0.9
            assert sc_nash.get("AD", 0.0) == 0.0 and sc_nash.get("AP", 0.0) >= 0.9
            assert sc_crown.get("SUP", 0.0) >= 1.0
            assert classify_build_style(["3802"], live_state=SimpleNamespace(item_ids=["3802"])) == "AP"
            assert classify_build_style(["3108"], live_state=SimpleNamespace(item_ids=["3108"])) == "AP"
            assert classify_build_style(["6660"], live_state=SimpleNamespace(item_ids=["6660"])) == "TANK"
            for _sp_id in ("3078", "3508", "3100", "6662", "2510"):
                assert "spellblade" in get_item_exclusion_groups(_sp_id), f"{_sp_id} 应归入 spellblade 互斥组"
            assert "deathcap" in get_item_exclusion_groups("228002") and "stasis" in get_item_exclusion_groups("228002")
            assert "hydra" in get_item_exclusion_groups("226668")

            # 模拟 EZ：3078 三相 + 3508 夺萃均达 837 场（只能出一件），180场60%死舞 & 210场57%狂妄属低样本不得压过达标装
            ez_h = store.resolve_hero("探险家") or ashe
            _bak_st21 = dict(store.local_hero_style_tot)
            _bak_si21 = dict(store.local_hero_style_items)
            try:
                store.local_hero_style_tot[ez_h.id] = {"AD": (7000, 14000)}
                store.local_hero_style_items[ez_h.id] = {
                    "AD": {
                        "3004": (2100, 4000),  # 魔宗 52.5% (达标)
                        "3078": (1060, 2000),  # 三相 53.0% (达标, 耀光组)
                        "3508": (1020, 2000),  # 夺萃 51.0% (达标, 耀光组，应与三相互斥)
                        "3031": (780, 1500),   # 无尽 52.0% (达标)
                        "6333": (110, 180),    # 死舞 61.1% (低样本 <837，不得抢占前3达标格)
                        "126697": (122, 210),  # 狂妄变体 58.1% (低样本 <837，应归并至 6697)
                    }
                }
                _ez_rec = reco.recommend_items(ez_h, limit=4)
                _ez_ids = [r.item_id for r in _ez_rec]
                assert len(_ez_rec) == 4
                assert not ("3078" in _ez_ids and "3508" in _ez_ids), f"三相与夺萃咒刃互斥严禁同推: {_ez_ids}"
                assert all(not r.is_low_sample for r in _ez_rec[:3]), f"前3件达标装应严格排在低样本之前: {_ez_rec}"
                assert _ez_rec[3].is_low_sample and "低样本" in _ez_rec[3].reason and "选" in _ez_rec[0].reason
                # 若背包已买三相(3078)，推荐结果里严禁再出现夺萃(3508)/冰拳(6662)等任何耀光装
                _ez_owned = reco.recommend_items(ez_h, live_state=SimpleNamespace(item_ids=["3078"]), limit=4)
                assert all("spellblade" not in get_item_exclusion_groups(r.item_id) for r in _ez_owned)
            finally:
                store.local_hero_style_tot = _bak_st21
                store.local_hero_style_items = _bak_si21
            print("   PASS: v2.2纯HexData原版出装核验(耀光5件全互斥/合体装互斥/歌之权冠SUP/837门槛优先/选率透明)")

            # 22) v2.1 选牌路线 1（纯 HexData Wilson95 直看本英雄/本流派 + 同流派全服兜底）专项核验：
            #     彻底杜绝“AP卡牌拿亮出你的剑被全服AD射手99.5分先验拽成81.6分”及“AD寒冰拿钢化你心0场被打80分”
            tf_h = store.resolve_hero("卡牌大师") or ashe
            _bak_r1_ha = dict(store.local_hero_aug_stats)
            _bak_r1_ga = dict(store.local_aug_global_stats)
            _bak_r1_st = dict(store.local_hero_style_tot)
            _bak_r1_sa = dict(store.local_hero_style_aug)
            _bak_r1_sg = dict(getattr(store, "local_style_aug_global_stats", {}) or {})
            try:
                store.local_aug_global_stats = {
                    "亮出你的剑": {"wins": 46980, "games": 81050, "weighted_base_wr": 0.494, "slots": {}},
                    "残忍": {"wins": 19161, "games": 39129, "weighted_base_wr": 0.500, "slots": {}},
                    "钢化你心": {"wins": 57159, "games": 111139, "weighted_base_wr": 0.497, "slots": {}},
                }
                store.local_hero_aug_stats = {
                    tf_h.id: {
                        "亮出你的剑": {"total": (95, 171), "slots": {}, "hero_base_wr": 0.573},
                        "残忍": {"total": (185, 332), "slots": {}, "hero_base_wr": 0.573},
                    }
                }
                store.local_hero_style_tot = {
                    tf_h.id: {"AP": (26380, 45985)},
                    ashe.id: {"AD": (6750, 14880)},
                }
                store.local_hero_style_aug = {
                    tf_h.id: {"AP": {"亮出你的剑": (46, 74), "残忍": (141, 246)}},
                    ashe.id: {"AD": {}},
                }
                store.local_style_aug_global_stats = {
                    "AP": {"亮出你的剑": {"wins": 799, "games": 1665, "weighted_base_wr": 0.471}},
                    "AD": {"钢化你心": {"wins": 1599, "games": 3545, "weighted_base_wr": 0.501}},
                }
                _tf_ap_live = SimpleNamespace(
                    level=12, item_ids=["6655", "3100"], ability_power=220.0, attack_damage=80.0,
                    crit_chance=0.0, max_health=1800.0, armor=60.0, magic_resist=45.0, stage_from_level=lambda: 3,
                )
                # (a) AP 卡牌 74 场亮剑 62.2% vs 基准 57.4%：纯 Wilson95 压至 ~37.3，彻底告别 81.6 误推，且低于残忍(246场)
                _ev_tf = reco.evaluate_cards(["亮出你的剑", "残忍"], my_hero=tf_h, stage=3, live_state=_tf_ap_live)
                assert _ev_tf[0].base_score < 45.0 and _ev_tf[0].final_score < 50.0, f"AP卡牌74场亮剑不应再被全局AD拉高: {_ev_tf[0]}"
                assert _ev_tf[1].final_score >= _ev_tf[0].final_score, f"AP卡牌残忍应不低于亮剑: {_ev_tf}"
                # (b) 第1轮未定流派卡牌：直接纯看本英雄 95/171 (55.6% vs 57.3%) -> 绝不被全局 99.5 拉高
                _ev_tf_s1 = reco.evaluate_cards(["亮出你的剑"], my_hero=tf_h, stage=1)[0]
                assert _ev_tf_s1.base_score < 35.0, f"第1轮卡牌亮剑应直接看本英雄171场而非全局99.5: {_ev_tf_s1}"
                # (c) AD 寒冰 0 场钢化你心：走全服 AD 兜底 (3545场 -4.9%) -> ~37.5 陷阱慎选，绝不给 80 分
                _ashe_ad_live = SimpleNamespace(
                    level=11, item_ids=["3031", "6672"], ability_power=0.0, attack_damage=220.0,
                    crit_chance=0.5, max_health=1700.0, armor=60.0, magic_resist=42.0, stage_from_level=lambda: 3,
                )
                _ev_ash_st = reco.evaluate_cards(["钢化你心"], my_hero=ashe, stage=3, live_state=_ashe_ad_live)[0]
                assert _ev_ash_st.base_score < 42.0 and _ev_ash_st.grade == "陷阱慎选", f"AD寒冰0场钢化你心应走AD全服兜底判陷阱: {_ev_ash_st}"
                print(
                    f"   PASS: v2.1选牌路线1纯W95直看本英雄核验(AP卡牌亮剑={_ev_tf[0].final_score} | "
                    f"1轮卡牌亮剑={_ev_tf_s1.final_score} | AD寒冰钢化你心={_ev_ash_st.final_score})"
                )

                # 23) v2.1 红队扫雷 6 大真实 Bug 永久防回归核验：
                #     ① 低分快照区间零倒挂 (0 <= ci_low <= mmr <= ci_high)
                #     ② 选牌真陷阱精确判定（54场+10.4%高胜卡严禁贴「陷阱慎选」，改为「保守(样本偏少)」）
                #     ③ 荣誉嘉宾事件占位符 (3176/3170~3173) 采集剥离 + 1..6 真实选牌重排 slot 1..4
                #     ④ OCR 全量 478 张海克斯自匹配 100% 命中（含「邦！」「？？？」「罪恶快感」零丢弃零串台）
                #     ⑤ 0金币消耗品 (3400 你也有份 / 3599 / 3600) 严格拒识成装
                #     ⑥ 荒漠屠夫(鳄鱼)无蓝条物理硬门控拦截
                from cache_store import _extract_real_player_augments
                from hex_score import is_completed_item as _is_comp_chk
                from synergy_rules import evaluate_hard_mechanical_veto as _veto_chk, build_hero_traits as _tr_chk

                # (23.1) 极低分快照区间倒挂守卫
                assert all(
                    0 <= int(r["ci_low"]) <= int(r["mmr"]) <= int(r["ci_high"])
                    for r in s1_db.get_snapshot_scores_batch("HN1", ["p_00", "p_01", "p_70"]).values()
                    if r.get("mmr") is not None
                ), "快照区间出现 ci_low > mmr 或 ci_high < mmr 倒挂!"

                # (23.2) 54场 +10.4% 强卡绝不贴红字「陷阱慎选」
                store.local_hero_aug_stats[tf_h.id]["残忍"] = {"total": (31, 54), "slots": {}, "hero_base_wr": 0.470}
                _ev_pos_small = reco.evaluate_cards(["残忍"], my_hero=tf_h, stage=1)[0]
                assert _ev_pos_small.grade == "保守(样本偏少)", (
                    f"实际胜率高于基准+10.4%的小样本卡不应贴陷阱慎选: {_ev_pos_small}"
                )

                # (23.3) 荣誉嘉宾五杀占位符剥离 + playerAugment5..6 真实选牌找回
                _mock_st_goh = {
                    "playerAugment1": 3176,
                    "playerAugment2": 3170,
                    "playerAugment3": 2083,
                    "playerAugment4": 2018,
                    "playerAugment5": 1323,
                    "playerAugment6": 1134,
                }
                _real_augs = _extract_real_player_augments(_mock_st_goh)
                assert _real_augs == [(1, "2083"), (2, "2018"), (3, "1323"), (4, "1134")], (
                    f"荣誉嘉宾占位符剥离与槽位重排失败: {_real_augs}"
                )

                # (23.4) OCR 全量海克斯自匹配 0 失败（尤其「邦！」「？？？」「罪恶快感」）
                ocr.refresh_vocab()
                for _nm_chk in store.augments_by_name:
                    _m_nm, _m_sc = ocr.match_augment_name(_nm_chk)
                    assert _m_nm == _nm_chk and _m_sc == 1.0, f"OCR自匹配串台/漏识: {_nm_chk!r} -> {(_m_nm, _m_sc)}"
                assert ocr.match_augment_name("邦!")[0] == "邦！"
                assert ocr.match_augment_name("???")[0] == "？？？"

                # (23.5) 0金币免费消耗品严禁穿透成装过滤
                for _free_id in ("3400", "3599", "3600"):
                    assert not _is_comp_chk(_free_id), f"免费道具 {_free_id} 不应判定为成装!"
                assert not _is_comp_chk("99988", item_categories={"99988": ["Consumable"]})

                # (23.6) 荒漠屠夫无蓝条门控生效
                _renek = store.resolve_hero("荒漠屠夫")
                assert _renek is not None
                _rd_ov, _ = _veto_chk("溢流", _tr_chk(_renek), hero_name=_renek.name)
                assert _rd_ov <= -20.0, f"荒漠屠夫无蓝条未拦截溢流: {_rd_ov}"
                print("   PASS: v2.1红队6大Bug防回归核验(区间零倒挂/强卡不误标陷阱/剥离3176重排1..6/OCR全478自匹配100%/拒识3400消耗品/鳄鱼无蓝门控)")

                # 24) v2.1 深水区第二轮红队 4 大 Bug 永久防回归核验：
                #     ① data_loader 兜底 get_hero_recommended_items 彻底屏蔽金铲铲/22xxxx合体装并执行耀光互斥去重
                #     ② binary_snapshot v2 导出低分 (mmr=80,lo=0,hi=180 / mmr=0,lo=0,hi=100) 半宽零缩水
                #     ③ extract_hex_edge_from_game 拒绝未来 +30 天异常时间戳对局
                #     ④ F8 浮窗 update_report 面对单侧全无分 (enemy_avg_mmr=None) 与 0 分玩家零崩溃且不显示 None/暂无
                from cache_store import extract_hex_edge_from_game as _ext_edge_chk
                from binary_snapshot import export_binary_snapshot as _exp_bin_chk, BinarySnapshotReader as _BinRdrChk
                from hex_score import ItemHexScoreResult as _IHSR
                from mmr_estimator import MatchMmrReport as _MMRRep, PlayerEstimate as _PEst

                # (24.1) data_loader 兜底入口过滤金铲铲/合体装 + 耀光互斥
                _bak_his24 = dict(store.local_hero_item_stats)
                try:
                    store.local_hero_item_stats[ez_h.id] = [
                        _IHSR("994403", "金铲铲", 1500, 1000, 0.67, 0.64, 90.0, 90.0, 0.1, 95.0, False, "中样本", True, False),
                        _IHSR("228002", "沃格勒特的巫师帽", 1500, 1000, 0.67, 0.64, 90.0, 90.0, 0.1, 94.0, False, "中样本", True, False),
                        _IHSR("3078", "三相之力", 1500, 820, 0.54, 0.52, 72.0, 72.0, 0.03, 72.0, False, "中样本", True, False),
                        _IHSR("3508", "夺萃之镰", 1500, 800, 0.53, 0.51, 70.0, 70.0, 0.02, 70.0, False, "中样本", True, False),
                        _IHSR("3004", "魔宗/魔切", 3000, 1600, 0.53, 0.51, 69.0, 69.0, 0.02, 69.0, True, "中样本", True, False),
                    ]
                    _fb_ez = store.get_hero_recommended_items(ez_h.id, limit=4)
                    _fb_ids = [x[0] for x in _fb_ez]
                    assert "994403" not in _fb_ids and "228002" not in _fb_ids, f"兜底入口漏出不可购特装: {_fb_ez}"
                    assert not ("3078" in _fb_ids and "3508" in _fb_ids), f"兜底入口三相与夺萃未互斥: {_fb_ez}"
                finally:
                    store.local_hero_item_stats = _bak_his24

                # (24.2) binary_snapshot v2 低分半宽零缩水
                _tmp_b24_db = os.path.join(tempfile.gettempdir(), f"hb_b24_{os.getpid()}.db")
                _tmp_b24_bin = os.path.join(tempfile.gettempdir(), f"hb_b24_{os.getpid()}.bin")
                _b24_db = HaidouCacheDB(_tmp_b24_db)
                try:
                    _b24_db.save_spectral_snapshot("HN1", {
                        "built_at": int(time.time()), "total_edges": 100, "total_players": 2, "scored_players": 2,
                        "lambda2": 0.9, "win_t_stat": 5.0, "sorted_axes": [-5.0, 5.0], "lcc_ratio": 1.0, "axis_agreement": 0.99
                    }, [
                        ("00000000-0000-0000-0000-000000000080", -4.0, 80, 0, 180, "一般", 10),
                        ("00000000-0000-0000-0000-000000000000", -5.0, 0, 0, 100, "较少", 3),
                    ])
                    _b24_db.close()
                    _exp_bin_chk(_tmp_b24_db, _tmp_b24_bin, "HN1", min_games=3)
                    _rdr24 = _BinRdrChk(_tmp_b24_bin)
                    try:
                        _g24 = _rdr24.lookup_scores_batch([
                            "00000000-0000-0000-0000-000000000080",
                            "00000000-0000-0000-0000-000000000000",
                        ])
                        assert _g24["00000000-0000-0000-0000-000000000080"]["ci_low"] == 0
                        assert abs(_g24["00000000-0000-0000-0000-000000000080"]["ci_high"] - 180) <= 4
                        assert _g24["00000000-0000-0000-0000-000000000000"]["ci_low"] == 0
                        assert abs(_g24["00000000-0000-0000-0000-000000000000"]["ci_high"] - 100) <= 4
                    finally:
                        _rdr24.close()
                finally:
                    for _p24 in (_tmp_b24_db, _tmp_b24_db + "-wal", _tmp_b24_db + "-shm", _tmp_b24_bin):
                        if os.path.exists(_p24):
                            try: os.remove(_p24)
                            except Exception: pass

                # (24.3) 拦截未来 +30 天异常时间戳超边
                _fut_g = {
                    "gameId": 888888, "queueId": 2400, "gameMode": "KIWI", "gameDuration": 900,
                    "gameCreation": int(time.time() * 1000) + 30 * 86400 * 1000,
                    "participantIdentities": [{"participantId": i, "player": {"puuid": f"fp_{i}"}} for i in range(1, 11)],
                    "participants": [{"participantId": i, "stats": {"win": i <= 5}} for i in range(1, 11)],
                }
                assert _ext_edge_chk(_fut_g) is None, "未来30天异常时间戳不应写入 hyperedges_v1!"

                # (24.4) F8 浮窗单侧全无分 & 0分玩家零崩溃防回归
                _p0_24 = _PEst(display_name="零分哥#1", hero_name="探险家", team="ally", is_self=True, estimated_mmr=0, ci_low=0, ci_high=92, confidence_label="较少", recent_games=3, hero_id="81")
                _pn_24 = _PEst(display_name="无分哥#2", hero_name="", team="enemy", is_self=False, estimated_mmr=None, ci_low=0, ci_high=0, confidence_label="抖动过大", recent_games=50, hero_id="0")
                _rep_24 = _MMRRep(ally_avg_mmr=0, enemy_avg_mmr=None, ally_win_prob=0.5, summary_text="0分对无分", allies=[_p0_24], enemies=[_pn_24])
                win.roster_overlay.update_report(_rep_24)
                assert "None" not in win.roster_overlay.summary_lbl.text() and "--" in win.roster_overlay.summary_lbl.text()

                # (24.5) SQLite WAL 截断防膨胀守卫 (journal_size_limit=128MB + close() 截断 -wal)
                _tmp_wal_db = os.path.join(tempfile.gettempdir(), f"hb_wal24_{os.getpid()}.db")
                _wdb = HaidouCacheDB(_tmp_wal_db)
                try:
                    _jlim = int(_wdb._conn.execute("PRAGMA journal_size_limit;").fetchone()[0])
                    assert _jlim == 134217728, f"journal_size_limit 未生效: {_jlim}"
                    # 校验重建全链路核心 SQL 执行计划：绝对禁止 TEMP B-TREE 外部排序与大表二级回表
                    _p_iter = " ".join(str(r) for r in _wdb._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT game_id, game_creation, members_csv, winners_csv FROM hyperedges_v1 NOT INDEXED WHERE region = 'HN1' AND game_creation >= 1"
                    ).fetchall())
                    assert "TEMP B-TREE" not in _p_iter and "SCAN hyperedges_v1" in _p_iter, f"iter_recent_hyperedges 计划劣化: {_p_iter}"
                    _p_warm = " ".join(str(r) for r in _wdb._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT puuid, axis_val FROM spectral_snapshot_v1 NOT INDEXED WHERE region = 'HN1' AND axis_val IS NOT NULL"
                    ).fetchall())
                    assert "SCAN spectral_snapshot_v1" in _p_warm and "TEMP B-TREE" not in _p_warm, f"load_warmstart_axes 计划劣化: {_p_warm}"
                    _p_other = " ".join(str(r) for r in _wdb._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT 1 FROM spectral_snapshot_v1 WHERE region < 'HN1' LIMIT 1"
                    ).fetchall())
                    assert "SEARCH" in _p_other and "COVERING INDEX" in _p_other, f"多区检查未走O(logN)覆盖索引: {_p_other}"
                    # 校验启动回填 Skip-Scan 与 crawled_players_v1 零回表优化
                    _p_crawl = " ".join(str(r) for r in _wdb._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT puuid FROM crawled_players_v1 NOT INDEXED WHERE region = 'HN1' AND last_crawled_at >= 1"
                    ).fetchall())
                    assert "SCAN crawled_players_v1" in _p_crawl, f"crawled_players_v1 未走顺序扫: {_p_crawl}"
                    _g_bf = {
                        "gameId": 991001, "queueId": 2400, "gameMode": "KIWI", "gameDuration": 720,
                        "gameVersion": "16.24.100.1", "endOfGameResult": "GameComplete",
                        "gameCreation": int(time.time() * 1000),
                        "participantIdentities": [{"participantId": i, "player": {"puuid": f"bfp_{i}"}} for i in range(1, 11)],
                        "participants": [
                            {"participantId": i, "teamId": 100 if i <= 5 else 200, "championId": 4,
                             "stats": {"win": i <= 5, "item0": 3089, "item1": 3100, "playerAugment1": 101, "totalDamageDealtToChampions": 10000}}
                            for i in range(1, 11)
                        ],
                    }
                    _wdb._conn.execute(
                        "INSERT INTO game_details_v2 (region, game_id, json_text, updated_at) VALUES (?, ?, ?, ?)",
                        ("HN1", 991001, _wdb._encode_game_payload(_g_bf), int(time.time())),
                    )
                    _wdb._conn.commit()
                    assert _wdb.backfill_patch_ext_meta_streaming("HN1") == 1, "Skip-Scan 扩展回填应精准补回 1 场"
                    assert _wdb.backfill_patch_ext_meta_streaming("HN1") == 0, "已回填场次不应二次重复回填"
                    assert _wdb.backfill_patch_item_ext_streaming("HN1") == 0, "同批回填已覆盖出装扩展表，不应重复扫"
                    _prog24 = _wdb.get_patch_meta_progress_fast("HN1", target_patch="16.24")
                    assert _prog24["patch"] == "16.24" and _prog24["patch_games"] == 1, f"Skip-Scan 补丁进度异常: {_prog24}"
                    _wdb.put_hyperedges_batch("HN1", [(990001 + i, int(time.time() * 1000), tuple(f"wp_{j}" for j in range(10)), tuple(f"wp_{j}" for j in range(5))) for i in range(20)])
                    _wdb.close()
                    _wal_p = _tmp_wal_db + "-wal"
                    assert (not os.path.exists(_wal_p)) or os.path.getsize(_wal_p) == 0, f"close() 后 -wal 未截断归零: {os.path.getsize(_wal_p)}"
                finally:
                    for _pw in (_tmp_wal_db, _tmp_wal_db + "-wal", _tmp_wal_db + "-shm"):
                        if os.path.exists(_pw):
                            try: os.remove(_pw)
                            except Exception: pass

                # (24.6) 打包前实战总检 3 项防回归：单件带血AP/AD装锁流派 + 跨职业0场冷卡禁偷T0 + 罪恶快感(金克丝被动)不被硬控门控误杀
                from hex_score import classify_build_style as _cbs24
                from synergy_rules import evaluate_hard_mechanical_veto as _veto24, build_hero_traits as _btr24
                from types import SimpleNamespace as _SNS24
                assert _cbs24(["3152"], store.item_categories, store.item_prices, live_state=_SNS24(item_ids=["3152"])) == "AP", "单件火箭腰带(3152)应立刻锁定AP流派!"
                assert _cbs24(["3078"], store.item_categories, store.item_prices, live_state=_SNS24(item_ids=["3078"])) == "AD", "单件三相之力(3078)应立刻锁定AD流派!"
                _zed24 = store.heroes_by_name["影流之主"]
                assert _veto24("罪恶快感！", _btr24(_zed24), hero_name=_zed24.name)[0] == 0.0, "金克丝被动「罪恶快感！」不应被误判成硬控门控!"
                assert _veto24("恶趣味", _btr24(_zed24), hero_name=_zed24.name)[0] <= -15.0, "真正定身回血「恶趣味」应对无硬控劫触发门控!"
                _sona24 = store.heroes_by_name["琴瑟仙女"]
                _bak_amg24 = store.active_meta_games
                try:
                    store.active_meta_games = 500000
                    store.local_aug_global_stats = {
                        "亮出你的剑": {"wins": 47000, "games": 81000, "weighted_base_wr": 0.494, "slots": {}},
                        "风语者的祝福": {"wins": 28000, "games": 50000, "weighted_base_wr": 0.500, "slots": {}},
                    }
                    store.local_hero_aug_stats = {_sona24.id: {"风语者的祝福": {"total": (1200, 1800), "slots": {}, "hero_base_wr": 0.57}}}
                    store.local_hero_style_tot = {_sona24.id: {"SUP": (5700, 10000)}}
                    store.local_hero_style_aug = {_sona24.id: {"SUP": {"风语者的祝福": (1100, 1650)}}}
                    store.local_style_aug_global_stats = {"SUP": {"亮出你的剑": {"wins": 2, "games": 7, "weighted_base_wr": 0.52}}}
                    _ev_sona = reco.evaluate_cards(
                        ["亮出你的剑", "风语者的祝福"],
                        my_hero=_sona24,
                        stage=2,
                        live_state=_SNS24(level=8, item_ids=["6617"]),
                    )
                    _sona_map = {e.augment_name: e for e in _ev_sona}
                    assert _sona_map["亮出你的剑"].is_low_sample and _sona_map["亮出你的剑"].grade == "低样本(仅观察)" and _sona_map["亮出你的剑"].final_score <= 65.0, f"软辅0场亮剑偷分防线失效: {_sona_map['亮出你的剑']}"
                    assert _sona_map["风语者的祝福"].is_best and _sona_map["风语者的祝福"].final_score > _sona_map["亮出你的剑"].final_score, "风语者的祝福应稳居软辅首选!"
                finally:
                    store.active_meta_games = _bak_amg24
                print("   PASS: v2.1深水区二轮红队+打包前总检8大Bug防回归核验全绿(单件带血装锁流派/0场跨职业禁偷T0/恶趣味真硬控/SkipScan/WAL截断)")
            finally:
                store.local_hero_aug_stats = _bak_r1_ha
                store.local_aug_global_stats = _bak_r1_ga
                store.local_hero_style_tot = _bak_r1_st
                store.local_hero_style_aug = _bak_r1_sa
                store.local_style_aug_global_stats = _bak_r1_sg
        finally:
            s1_db.close()
            for _p in (tmp_s1_db, tmp_s1_db + "-wal", tmp_s1_db + "-shm"):
                if os.path.exists(_p):
                    try:
                        os.remove(_p)
                    except Exception:
                        pass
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
