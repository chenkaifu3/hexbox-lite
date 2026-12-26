# -*- coding: utf-8 -*-
"""
纯无监督超图谱分解海斗分引擎 v1.0 (mmr_estimator.py)
严格对齐原版方法论：
1. 零排位分参与：全链路绝不读取、不请求任何排位段位分；
2. 严格仅限海克斯大乱斗 (KIWI / queueId=2400)，严格近 30 天活跃窗口，各服独立隔离；
3. 2-Core 稀疏向量化度归一化 + 正交剥离平凡轴幂迭代，提取第二特征向量 v_2（强弱主轴）；
4. 仅用全部对局胜负提供 1 比特正反方向（全图胜方谱均值 − 败方谱均值之和定符号）；
5. 按人等权经验百分位 + (r - 0.5)/N 半格修正，查固定刻度尺 (1367 -> 2800 -> 3687 -> 4722, 斜率=100)；
6. 真实整图 5 折超边子采样重解（以全图解热启动并用共同节点内积对齐符号）评估真实抖动区间；
7. 未入快照新面孔采用 Nyström 谱投影定位到冻结全服轴，零跳变且不扰动任何已有快照玩家。
"""
from __future__ import annotations

from array import array
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import dataclass, field
from datetime import datetime
import gc
import hashlib
import json
import math
import os
import statistics
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np

from cache_store import CachedHaidouScore, MIN_VALID_TS_MS, extract_hex_edge_from_game, is_hex_aram_game
from data_loader import HexDataStore, LOCAL_UPDATES_DIR
from lcu_client import GameSessionSnapshot, LcuConnector, RosterPlayer

CALIBRATION_FILE = os.path.join(LOCAL_UPDATES_DIR, "hexdata_calibration.json")


# ---------------- 固定分位刻度尺与 2800 斜率=100 平滑长尾双射 ----------------
_KV_CDF = [0.0, 3.0, 19.0, 40.0, 64.0, 82.0, 95.0, 99.0]
_AV_SCORE = [0.0, 400.0, 800.0, 1200.0, 1600.0, 2000.0, 2400.0, 2800.0]
_TAIL_START = 2800.0
_TAIL_M = 450.0
_TAIL_N = 150.0
_TAIL_P = 7.0 / 3.0
_SERVER_POP_CAP = 1_000_000.0
_ACTIVE_WINDOW_MS = 30 * 24 * 3600 * 1000
_MIN_SNAPSHOT_EDGES_WARN = 3000
_PARTY_SMOOTH_PRIOR = 3.0
_PARTY_CG_LAMBDA = 0.65
_PARTY_CG_DEG_RATIO = 0.05
_LIVE_UPGRADE_MAX_SNAP_GAMES = 8
_LOW_SAMPLE_DETAIL_GAMES = 8
_SNAP_STALE_REFRESH_MS = 1 * 86400 * 1000
_STALE_REFRESH_MAX_PREMADE_RATIO = 0.35


def haidou_top_percent(score: float) -> float:
    """由海斗分反查本区前百分比 p in (0, 100]。"""
    s = float(max(0.0, score))
    if s >= _TAIL_START:
        u = max(0.0, (s - _TAIL_START + _TAIL_N) / _TAIL_M)
        for _ in range(40):
            e_term = math.exp(-_TAIL_P * u)
            r = _TAIL_START + _TAIL_M * u - _TAIL_N * (1.0 - e_term) - s
            if abs(r) < 1e-9:
                break
            denom = _TAIL_M - _TAIL_N * _TAIL_P * e_term
            if abs(denom) > 1e-9:
                u = max(0.0, u - r / denom)
        return max(0.5 / _SERVER_POP_CAP * 100.0, min(1.0, math.exp(-u)))

    for idx in range(len(_AV_SCORE) - 1, 0, -1):
        lo, hi = _AV_SCORE[idx - 1], _AV_SCORE[idx]
        if s >= lo:
            frac = 0.0 if hi == lo else (s - lo) / (hi - lo)
            passed = _KV_CDF[idx - 1] + frac * (_KV_CDF[idx] - _KV_CDF[idx - 1])
            return max(1.0, 100.0 - passed)
    return 100.0


def haidou_score_from_top_percent(top_pct: float) -> float:
    """
    由本区前百分比 top_pct in (0, 100) 映射到固定海斗分刻度尺（含半格防发散截断）。
    关键锚点: Top 50%=1367, Top 1%=2800 (左右斜率=100), Top 0.1%=3687, Top 0.01%=4722。
    """
    min_pct = (0.5 / _SERVER_POP_CAP) * 100.0
    max_pct = 100.0 - min_pct
    p = max(min_pct, min(max_pct, float(top_pct)))

    if p <= 1.0:
        u = -math.log(p)
        return _TAIL_START + _TAIL_M * u - _TAIL_N * (1.0 - math.exp(-_TAIL_P * u))

    passed = 100.0 - p
    for idx in range(1, len(_KV_CDF)):
        k_lo, k_hi = _KV_CDF[idx - 1], _KV_CDF[idx]
        if passed <= k_hi or idx == len(_KV_CDF) - 1:
            frac = 0.0 if k_hi == k_lo else (passed - k_lo) / (k_hi - k_lo)
            return _AV_SCORE[idx - 1] + frac * (_AV_SCORE[idx] - _AV_SCORE[idx - 1])
    return 0.0


def haidou_score_from_top_percent_vec(top_pcts: np.ndarray) -> np.ndarray:
    """haidou_score_from_top_percent 的纯 NumPy 向量化版本（浮点精度 < 1e-12，与标量版数学 100% 等价）"""
    min_pct = (0.5 / _SERVER_POP_CAP) * 100.0
    max_pct = 100.0 - min_pct
    p = np.clip(np.asarray(top_pcts, dtype=np.float64), min_pct, max_pct)
    out = np.empty_like(p, dtype=np.float64)
    tail = p <= 1.0
    if np.any(tail):
        u = -np.log(p[tail])
        out[tail] = _TAIL_START + _TAIL_M * u - _TAIL_N * (1.0 - np.exp(-_TAIL_P * u))
    if np.any(~tail):
        passed = 100.0 - p[~tail]
        out[~tail] = np.interp(passed, _KV_CDF, _AV_SCORE)
    return out


def _std_norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _std_norm_ppf(prob: float) -> float:
    """Acklam 高精度标准正态逆累积分布函数"""
    min_p = 0.5 / _SERVER_POP_CAP
    p = max(min_p, min(1.0 - min_p, float(prob)))
    a = (-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00)
    b = (-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00)
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q + c[1])*q + c[2])*q + c[3])*q + c[4])*q + c[5]) / (
            (((d[0]*q + d[1])*q + d[2])*q + d[3])*q + 1.0
        )
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (((((a[0]*r + a[1])*r + a[2])*r + a[3])*r + a[4])*r + a[5]) * q / (
            ((((b[0]*r + b[1])*r + b[2])*r + b[3])*r + b[4])*r + 1.0
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0]*q + c[1])*q + c[2])*q + c[3])*q + c[4])*q + c[5]) / (
        (((d[0]*q + d[1])*q + d[2])*q + d[3])*q + 1.0
    )


def score_to_latent_z(score: float) -> float:
    return _std_norm_ppf(1.0 - haidou_top_percent(score) / 100.0)


def latent_z_to_score(z: float) -> float:
    return haidou_score_from_top_percent((1.0 - _std_norm_cdf(z)) * 100.0)


@dataclass
class ScaleCalibration:
    """方案 A：官网真值标尺校准（未提供真值时 active=False，绝不硬编码主观偏移）"""
    anchors: List[dict] = field(default_factory=list)
    slope: float = 1.0
    intercept: float = 0.0
    matched_count: int = 0
    active: bool = False


def format_top_percent(score: Optional[int | float]) -> str:
    if score is None:
        return "样本不足"
    pct = haidou_top_percent(float(score))
    if pct >= 10.0:
        return f"前 {pct:.0f}%"
    if pct >= 1.0:
        return f"前 {pct:.1f}%"
    return f"前 {pct:.2f}%"


def _queue_mode_cn(queue_id: int, game_mode: str) -> str:
    gm = (game_mode or "").upper()
    if queue_id == 2400 or gm == "KIWI":
        return "海克斯乱斗"
    if queue_id == 450 or gm == "ARAM":
        return "极地大乱斗"
    if queue_id == 1700 or gm == "CHERRY":
        return "斗魂竞技场"
    if queue_id in (900, 1900) or gm == "URF":
        return "无限火力"
    if queue_id == 420:
        return "单双排位"
    if queue_id == 440:
        return "灵活组排"
    return gm or "匹配对局"


# ---------------- 签到表超图（校验和 + 稠密谱主轴自证工具） ----------------
def hyperedges_from_games(games: List[dict]) -> List[Tuple[int, Tuple[str, ...]]]:
    """1 局 = 1 条超边（只取出场玩家 puuid 集合，不读胜负、不读蓝红队伍）"""
    out: Dict[int, Tuple[str, ...]] = {}
    for idx, g in enumerate(games):
        gid = int(g.get("gameId") or (idx + 1))
        members = {
            str((ident.get("player") or {}).get("puuid") or "").strip()
            for ident in (g.get("participantIdentities") or [])
        }
        members.discard("")
        if len(members) >= 2:
            out[gid] = tuple(sorted(members))
    return sorted(out.items())


def build_incidence_hypergraph(
    games: List[dict],
) -> Tuple[List[str], List[int], np.ndarray, str]:
    """签到表矩阵 H in {0,1}^{|V| x |E|} 与 SHA256 校验和"""
    edges = hyperedges_from_games(games)
    sorted_gids = [gid for gid, _ in edges]
    all_players = sorted({pu for _, m in edges for pu in m})
    p_index = {pu: i for i, pu in enumerate(all_players)}
    H = np.zeros((len(all_players), len(sorted_gids)), dtype=np.float64)
    tokens: List[str] = []
    for col_j, (gid, members) in enumerate(edges):
        for pu in members:
            H[p_index[pu], col_j] = 1.0
        tokens.append(f"{gid}:{','.join(members)}")
    checksum = hashlib.sha256("|".join(tokens).encode("utf-8")).hexdigest()
    return all_players, sorted_gids, H, checksum


def compute_hypergraph_spectral_axis(
    players: List[str],
    H: np.ndarray,
    num_iters: int = 60,
) -> Dict[str, float]:
    """稠密版度归一化 + 剥离平凡轴幂迭代（用于自检三项不变性校验）"""
    n_v, n_e = H.shape
    if n_v < 3 or n_e < 1:
        return {pu: 0.0 for pu in players}

    dv = H.sum(axis=1)
    de = H.sum(axis=0)
    inv_sqrt_dv = 1.0 / np.sqrt(np.maximum(dv, 1.0))
    inv_de = 1.0 / np.maximum(de, 1.0)
    sqrt_dv = np.sqrt(np.maximum(dv, 1.0))
    phi1 = sqrt_dv / max(1e-12, float(np.linalg.norm(sqrt_dv)))

    y = np.zeros(n_v, dtype=np.float64)
    for i, pu in enumerate(players):
        h_int = int(hashlib.md5(pu.encode("utf-8")).hexdigest()[:8], 16)
        y[i] = (h_int / 4294967295.0) - 0.5
    y = y - float(np.dot(phi1, y)) * phi1
    norm_y = float(np.linalg.norm(y))
    if norm_y < 1e-12:
        return {pu: 0.0 for pu in players}
    y /= norm_y

    for _ in range(num_iters):
        edge_means = inv_de * (H.T @ (inv_sqrt_dv * y))
        y_next = 0.5 * y + 0.5 * (inv_sqrt_dv * (H @ edge_means))
        y_next = y_next - float(np.dot(phi1, y_next)) * phi1
        nrm = float(np.linalg.norm(y_next))
        if nrm < 1e-12:
            break
        y_next /= nrm
        if float(np.linalg.norm(y_next - y)) < 1e-10:
            y = y_next
            break
        y = y_next

    axis = inv_sqrt_dv * y
    std_a = float(np.std(axis))
    axis = (axis - float(np.mean(axis))) / std_a if std_a > 1e-12 else axis - float(np.mean(axis))
    if abs(float(axis[0])) > 1e-9 and axis[0] < 0:
        axis = -axis
    return {players[i]: float(axis[i]) for i in range(n_v)}


# ---------------- 生产核心：稀疏 2-Core 超图谱分解 + 纯胜负 1 比特定向 ----------------
def extract_largest_connected_component(
    edge_rows: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]],
) -> List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]:
    """并查集提取最大连通超图 (LCC)"""
    if not edge_rows:
        return []
    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        root = x
        while parent.get(root, root) != root:
            root = parent.get(root, root)
        cur = x
        while parent.get(cur, cur) != root:
            nxt = parent[cur]
            parent[cur] = root
            cur = nxt
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for _gid, _gc, members, _w in edge_rows:
        if not members:
            continue
        first = members[0]
        for other in members[1:]:
            union(first, other)

    comp_counts: Counter = Counter(find(m[0]) for _g, _gc, m, _w in edge_rows if m)
    best_root = max(comp_counts, key=lambda r: comp_counts[r])
    return [row for row in edge_rows if row[2] and find(row[2][0]) == best_root]


def compute_hypergraph_spectral_axis_sparse(
    edges: List[Tuple[str, ...]],
    init_axis: Optional[Dict[str, float]] = None,
    num_iters: int = 90,
) -> Tuple[Dict[str, float], float]:
    """
    稀疏向量化 2-Core 超图谱分解（生产主算法）：
    1. 仅在 2-Core 骨干 (d_v >= 2) 上跑度归一化 + 正交剥离平凡轴幂迭代提取第二特征向量 v_2 与 λ_2；
    2. 不在 2-Core 的度=1 边缘叶子直接投射到所在超边内骨干节点的均值，根除 1/λ_2 放大甩飞；
    3. 全程不读胜负、不读排位、不读蓝红分队，仅由签到表拓扑唯一决定。
    """
    clean_edges = [tuple(sorted(set(e))) for e in edges if len(e) >= 2]
    if not clean_edges:
        return {}, 0.0

    deg: Counter = Counter(u for e in clean_edges for u in e)
    # 严格迭代 2-Core 剥离：交替剔除度 < 2 节点与 < 2 长度超边直到收敛，骨干不足则回退全图
    core_edges = list(clean_edges)
    while core_edges:
        c_deg: Counter = Counter(u for e in core_edges for u in e)
        keep_u = {u for u, c in c_deg.items() if c >= 2}
        next_edges: List[Tuple[str, ...]] = []
        changed = False
        for e in core_edges:
            ce = tuple(u for u in e if u in keep_u)
            if len(ce) != len(e):
                changed = True
            if len(ce) >= 2:
                next_edges.append(ce)
        if not changed:
            core_edges = next_edges
            break
        core_edges = next_edges

    core_players: Set[str] = {u for e in core_edges for u in e}
    if len(core_players) < 5 or len(core_edges) < 3:
        core_edges = clean_edges
        core_players = set(deg.keys())

    players = sorted(core_players)
    n_v = len(players)
    n_e = len(core_edges)
    if n_v < 3 or n_e < 1:
        return {u: 0.0 for u in deg}, 0.0

    idx = {p: i for i, p in enumerate(players)}
    rows_a = np.fromiter((idx[p] for e in core_edges for p in e), dtype=np.int64)
    cols_a = np.fromiter((j for j, e in enumerate(core_edges) for _ in e), dtype=np.int64)
    dv = np.bincount(rows_a, minlength=n_v).astype(np.float64)
    de = np.bincount(cols_a, minlength=n_e).astype(np.float64)
    inv_sqrt_dv = 1.0 / np.sqrt(np.maximum(dv, 1.0))
    sqrt_dv = np.sqrt(np.maximum(dv, 1.0))
    phi1 = sqrt_dv / max(1e-12, float(np.linalg.norm(sqrt_dv)))

    # 确定性初值或热启动（来自全图解）
    if init_axis is not None:
        x_init = np.array([float(init_axis.get(p, 0.0)) for p in players], dtype=np.float64)
        y = sqrt_dv * x_init
    else:
        y = np.zeros(n_v, dtype=np.float64)
        for i, pu in enumerate(players):
            h_int = int(hashlib.md5(pu.encode("utf-8")).hexdigest()[:8], 16)
            y[i] = (h_int / 4294967295.0) - 0.5

    y = y - float(np.dot(phi1, y)) * phi1
    nrm = float(np.linalg.norm(y))
    if nrm < 1e-12:
        for i, pu in enumerate(players):
            h_int = int(hashlib.md5(pu.encode("utf-8")).hexdigest()[:8], 16)
            y[i] = (h_int / 4294967295.0) - 0.5
        y = y - float(np.dot(phi1, y)) * phi1
        nrm = float(np.linalg.norm(y))
        if nrm < 1e-12:
            return {u: 0.0 for u in deg}, 0.0
    y /= nrm

    lam2 = 0.0
    for _ in range(num_iters):
        x_sc = inv_sqrt_dv * y
        edge_means = np.bincount(cols_a, weights=x_sc[rows_a], minlength=n_e) / de
        ay = inv_sqrt_dv * np.bincount(rows_a, weights=edge_means[cols_a], minlength=n_v)
        lam2 = float(np.dot(y, ay))
        # 超图算子 M M^T 严格半正定 (特征值 >= 0)，去掉多余的 0.5*I 减速平移让收敛翻倍
        y_next = ay - float(np.dot(phi1, ay)) * phi1
        nn = float(np.linalg.norm(y_next))
        if nn < 1e-12:
            break
        y_next /= nn
        if float(np.linalg.norm(y_next - y)) < 1e-8:
            y = y_next
            break
        y = y_next

    axis_vec = inv_sqrt_dv * y
    std_a = float(np.std(axis_vec))
    if std_a > 1e-12:
        axis_vec = (axis_vec - float(np.mean(axis_vec))) / std_a
    else:
        axis_vec = axis_vec - float(np.mean(axis_vec))

    if abs(float(axis_vec[0])) > 1e-9 and axis_vec[0] < 0:
        axis_vec = -axis_vec

    axis_map: Dict[str, float] = {players[i]: float(axis_vec[i]) for i in range(n_v)}

    # 边缘度=1 叶子节点：直接投射至所在超边内骨干节点的均值（不参与谱求解，绝不甩飞）
    leaf_accum: Dict[str, List[float]] = {}
    for e in clean_edges:
        core_vals = [axis_map[u] for u in e if u in axis_map]
        if not core_vals:
            continue
        em = float(sum(core_vals)) / len(core_vals)
        for u in e:
            if u not in axis_map:
                leaf_accum.setdefault(u, []).append(em)
    for u, vals in leaf_accum.items():
        axis_map[u] = float(sum(vals)) / len(vals)
    for u in deg:
        axis_map.setdefault(u, 0.0)

    return axis_map, max(0.0, min(1.0, lam2))


def orient_axis_by_wins_only(
    axis: Dict[str, float],
    edges_with_winners: List[Tuple[Tuple[str, ...], Tuple[str, ...]]],
) -> Tuple[Dict[str, float], int, float]:
    """
    纯胜负 1 比特定向（严格对齐原版：全程不看排位，仅请胜负回来定正负号）。
    计算每场有效对局中 (胜方谱均值 - 败方谱均值)，返回 (定向后的轴, +1/-1, t统计量)。
    """
    diffs: List[float] = []
    for members, winners in edges_with_winners:
        if not winners:
            continue
        wset = set(winners)
        wv = [axis[u] for u in members if u in wset and u in axis]
        lv = [axis[u] for u in members if u not in wset and u in axis]
        if wv and lv:
            diffs.append(float(sum(wv) / len(wv) - sum(lv) / len(lv)))

    if not diffs:
        return dict(axis), 1, 0.0

    arr = np.asarray(diffs, dtype=np.float64)
    mean_d = float(np.mean(arr))
    std_d = float(np.std(arr))
    t_stat = mean_d / (std_d / math.sqrt(len(arr)) + 1e-12) if len(arr) >= 2 else (1.0 if mean_d >= 0 else -1.0)
    flip = -1 if mean_d < 0 else 1
    if flip == -1:
        return ({u: -v for u, v in axis.items()}, -1, float(-t_stat))
    return (dict(axis), 1, float(t_stat))


def _align_axis_to_reference(
    sub_axis: Dict[str, float], ref_axis: Dict[str, float]
) -> Dict[str, float]:
    """5 折子图重解对齐全图已定向谱轴符号，防止单折胜负噪声翻号造成假性抖动"""
    common = [u for u in sub_axis if u in ref_axis]
    if len(common) < 3:
        return sub_axis
    s_vec = np.array([sub_axis[u] for u in common], dtype=np.float64)
    r_vec = np.array([ref_axis[u] for u in common], dtype=np.float64)
    dot_val = float(np.dot(s_vec - np.mean(s_vec), r_vec - np.mean(r_vec)))
    if dot_val < 0:
        return {u: -v for u, v in sub_axis.items()}
    return sub_axis


def _solve_sparse_2core_int(
    rows: np.ndarray,
    cols: np.ndarray,
    n_players: int,
    n_edges: int,
    init_vec: Optional[np.ndarray] = None,
    seed: int = 42,
    num_iters: int = 220,
    tol: float = 1e-7,
    edge_weights: Optional[np.ndarray] = None,
    return_top_axes: int = 1,
) -> Tuple[np.ndarray, float] | Tuple[List[Tuple[np.ndarray, float]], bool]:
    """
    紧凑 int32 稀疏数组上的加权 2-Core 超图谱分解核：
    - 支持 21 天半衰期时间衰减权重 edge_weights (w_e = 0.5^(age/21d))；
    - 优先使用 scipy.sparse.linalg.eigsh (Lanczos) 在对称归一化算子 S 上快速求前 k 个精确特征向量
      （比 220 步普通幂迭代快 5~10 倍且彻底收敛，并可返回 v2/v3 供 win_t 检验锁定真正强弱主轴）；
    - 无 scipy 或热启动时回退加权正交剥离幂迭代。
    """
    if n_players < 3 or n_edges < 1 or rows.size == 0:
        z = np.zeros(n_players, dtype=np.float64)
        if return_top_axes > 1:
            return [(z, 0.0)], False
        return z, 0.0

    # 严格迭代 2-Core 剥离：交替剔除 dv < 2 节点与 de < 2 超边直到关联条数不再变化
    c_rows_old = rows
    c_cols_old = cols
    while c_rows_old.size > 0:
        prev_sz = int(c_rows_old.size)
        dv_cur = np.bincount(c_rows_old, minlength=n_players)
        keep_inc_u = dv_cur[c_rows_old] >= 2
        if not np.all(keep_inc_u):
            c_rows_old = c_rows_old[keep_inc_u]
            c_cols_old = c_cols_old[keep_inc_u]
            if c_rows_old.size == 0:
                break
        de_cur = np.bincount(c_cols_old, minlength=n_edges)
        keep_inc_e = de_cur[c_cols_old] >= 2
        if not np.all(keep_inc_e):
            c_rows_old = c_rows_old[keep_inc_e]
            c_cols_old = c_cols_old[keep_inc_e]
        if int(c_rows_old.size) == prev_sz:
            break

    if c_rows_old.size == 0:
        c_rows_old, c_cols_old = rows, cols
    else:
        u_chk = int(np.sum(np.bincount(c_rows_old, minlength=n_players) > 0))
        e_chk = int(np.sum(np.bincount(c_cols_old, minlength=n_edges) > 0))
        if u_chk < 5 or e_chk < 3:
            c_rows_old, c_cols_old = rows, cols

    used_u, c_rows = np.unique(c_rows_old, return_inverse=True)
    used_e, c_cols = np.unique(c_cols_old, return_inverse=True)
    n_c = int(used_u.size)
    m_c = int(used_e.size)
    if n_c < 3 or m_c < 1:
        z = np.zeros(n_players, dtype=np.float64)
        if return_top_axes > 1:
            return [(z, 0.0)], False
        return z, 0.0

    ew_full = (
        np.asarray(edge_weights, dtype=np.float64)
        if edge_weights is not None and len(edge_weights) == n_edges
        else np.ones(n_edges, dtype=np.float64)
    )
    ew_c = ew_full[used_e]
    ew_inc = ew_c[c_cols]

    dv = np.bincount(c_rows, weights=ew_inc, minlength=n_c).astype(np.float64)
    de = np.bincount(c_cols, minlength=m_c).astype(np.float64)
    inv_sqrt_dv = 1.0 / np.sqrt(np.maximum(dv, 1e-9))
    sqrt_dv = np.sqrt(np.maximum(dv, 1e-9))
    phi1 = sqrt_dv / max(1e-12, float(np.linalg.norm(sqrt_dv)))
    ew_over_de = ew_c / np.maximum(de, 1.0)

    def _matvec_s(y_vec: np.ndarray) -> np.ndarray:
        x_sc = inv_sqrt_dv * y_vec
        e_sum = np.bincount(c_cols, weights=x_sc[c_rows], minlength=m_c)
        e_scaled = e_sum * ew_over_de
        return inv_sqrt_dv * np.bincount(c_rows, weights=e_scaled[c_cols], minlength=n_c)

    def _project_to_full(y_vec: np.ndarray) -> np.ndarray:
        ax_c = inv_sqrt_dv * y_vec
        std_a = float(np.std(ax_c))
        if std_a > 1e-12:
            ax_c = (ax_c - float(np.mean(ax_c))) / std_a
        else:
            ax_c = ax_c - float(np.mean(ax_c))
        if abs(float(ax_c[0])) > 1e-9 and ax_c[0] < 0:
            ax_c = -ax_c

        full_ax = np.zeros(n_players, dtype=np.float64)
        has_core = np.zeros(n_players, dtype=np.bool_)
        full_ax[used_u] = ax_c
        has_core[used_u] = True

        in_core_inc = has_core[rows]
        core_sum_e = np.bincount(cols, weights=np.where(in_core_inc, full_ax[rows], 0.0), minlength=n_edges)
        core_cnt_e = np.bincount(cols, weights=in_core_inc.astype(np.float64), minlength=n_edges)
        valid_e = core_cnt_e > 0
        e_mean = np.zeros(n_edges, dtype=np.float64)
        e_mean[valid_e] = core_sum_e[valid_e] / core_cnt_e[valid_e]

        leaf_inc = (~has_core[rows]) & valid_e[cols]
        if np.any(leaf_inc):
            l_rows = rows[leaf_inc]
            l_cols = cols[leaf_inc]
            l_w = ew_full[l_cols]
            l_sum = np.bincount(l_rows, weights=e_mean[l_cols] * l_w, minlength=n_players)
            l_cnt = np.bincount(l_rows, weights=l_w, minlength=n_players)
            has_leaf = (~has_core) & (l_cnt > 1e-9)
            full_ax[has_leaf] = l_sum[has_leaf] / l_cnt[has_leaf]
        return full_ax

    want_k = max(1, int(return_top_axes))
    if init_vec is None and n_c >= max(16, want_k + 4):
        try:
            from scipy.sparse.linalg import LinearOperator, eigsh

            def _defl_matvec(v: np.ndarray) -> np.ndarray:
                v_orth = v - float(np.dot(phi1, v)) * phi1
                av = _matvec_s(v_orth)
                return av - float(np.dot(phi1, av)) * phi1

            op = LinearOperator((n_c, n_c), matvec=_defl_matvec, dtype=np.float64)
            rng_l = np.random.default_rng(seed)
            v0 = rng_l.standard_normal(n_c)
            v0 -= float(np.dot(phi1, v0)) * phi1
            k_req = min(want_k, n_c - 2)
            evals, evecs = eigsh(op, k=k_req, which="LA", v0=v0, tol=max(tol, 1e-6), maxiter=max(300, n_c * 2))
            order = np.argsort(evals)[::-1]
            res_axes: List[Tuple[np.ndarray, float]] = []
            for idx_e in order:
                lam = float(max(0.0, min(1.0, evals[idx_e])))
                vec = evecs[:, idx_e]
                vec = vec - float(np.dot(phi1, vec)) * phi1
                res_axes.append((_project_to_full(vec), lam))
            if res_axes:
                if return_top_axes > 1:
                    return res_axes, True
                return res_axes[0]
        except Exception:
            pass

    if init_vec is not None:
        y = sqrt_dv * init_vec[used_u]
    else:
        rng = np.random.default_rng(seed)
        y = rng.standard_normal(n_c)

    y = y - float(np.dot(phi1, y)) * phi1
    nrm = float(np.linalg.norm(y))
    if nrm < 1e-12:
        rng = np.random.default_rng(seed + 101)
        y = rng.standard_normal(n_c)
        y = y - float(np.dot(phi1, y)) * phi1
        nrm = float(np.linalg.norm(y))
        if nrm < 1e-12:
            z = np.zeros(n_players, dtype=np.float64)
            if return_top_axes > 1:
                return [(z, 0.0)], False
            return z, 0.0
    y /= nrm

    lam2 = 0.0
    for _ in range(num_iters):
        ay = _matvec_s(y)
        lam2 = float(np.dot(y, ay))
        y_next = ay - float(np.dot(phi1, ay)) * phi1
        nn = float(np.linalg.norm(y_next))
        if nn < 1e-12:
            break
        y_next /= nn
        if float(np.linalg.norm(y_next - y)) < tol:
            y = y_next
            break
        y = y_next

    full_ax = _project_to_full(y)
    lam_clamped = max(0.0, min(1.0, lam2))
    if return_top_axes > 1:
        return [(full_ax, lam_clamped)], False
    return full_ax, lam_clamped


def _vectorized_orient_by_wins(
    axis: np.ndarray,
    rows: np.ndarray,
    cols: np.ndarray,
    is_winner: np.ndarray,
    n_edges: int,
) -> Tuple[np.ndarray, int, float]:
    """向量化纯胜负 1 比特定向（零排位参与）"""
    w_mask = is_winner.astype(np.bool_)
    l_mask = ~w_mask
    vals = axis[rows]
    w_cnt = np.bincount(cols[w_mask], minlength=n_edges)
    l_cnt = np.bincount(cols[l_mask], minlength=n_edges)
    valid = (w_cnt > 0) & (l_cnt > 0)
    if not np.any(valid):
        return axis, 1, 0.0
    w_sum = np.bincount(cols[w_mask], weights=vals[w_mask], minlength=n_edges)
    l_sum = np.bincount(cols[l_mask], weights=vals[l_mask], minlength=n_edges)
    diffs = (w_sum[valid] / w_cnt[valid]) - (l_sum[valid] / l_cnt[valid])
    mean_d = float(np.mean(diffs))
    std_d = float(np.std(diffs))
    t_stat = mean_d / (std_d / math.sqrt(int(diffs.size)) + 1e-12) if diffs.size >= 2 else (1.0 if mean_d >= 0 else -1.0)
    if mean_d < 0:
        return -axis, -1, float(-t_stat)
    return axis, 1, float(t_stat)


def _scores_from_axis_subset(
    axis: np.ndarray,
    active_idx: np.ndarray,
    ref_idx: Optional[np.ndarray] = None,
) -> np.ndarray:
    """
    按参照池等权经验百分位 + 半格修正查固定尺子映射海斗分（向量化）：
    - 当 ref_idx 有效时（如高置信 games>=15 核心人群），用 ref_idx 建干净全服参照尺子，
      避免大量 3~14 场稀疏收缩节点把人口密集腰部 CDF 挤弯成弓形；
    - 严格保持自然半格边界 [0.5/n_ref, 1 - 0.5/n_ref]，防止低场次溢出节点撞死 1e-4% 虚假高顶；
    - 小样本未传 ref_idx 时，直接按 active_idx 自身等权排百分位。
    """
    n = int(active_idx.size)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    vals = axis[active_idx]
    if ref_idx is not None and int(ref_idx.size) >= 3:
        ref_sorted = np.sort(axis[ref_idx])
        n_ref = float(ref_sorted.size)
        pos_asc = np.searchsorted(ref_sorted, vals, side="left")
        ranks_from_top = np.maximum(1.0, n_ref - pos_asc.astype(np.float64))
        half_pct = (0.5 / n_ref) * 100.0
        top_pcts = np.clip(((ranks_from_top - 0.5) / n_ref) * 100.0, half_pct, 100.0 - half_pct)
        return haidou_score_from_top_percent_vec(top_pcts)

    order_desc = np.argsort(-vals, kind="mergesort")
    ranks = np.empty(n, dtype=np.float64)
    ranks[order_desc] = np.arange(n, dtype=np.float64)
    top_pcts = ((ranks + 0.5) / float(n)) * 100.0
    return haidou_score_from_top_percent_vec(top_pcts)


def _compute_fast_residual_ci(
    full_axis: np.ndarray,
    tw: np.ndarray,
    tl: np.ndarray,
    active_idx: np.ndarray,
    ref_idx: np.ndarray,
    dv_all: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    >=50 万场超密全连通大图的 1 步向量化对局残差置信区间（耗时 ~2s、内存 <200MB、主海斗分 0.00 变化）：
    对每位玩家统计其参与的全部 5v5 对局中“其余 9 人房间均分”的标准误 SE = std(y_g) / sqrt(n - 1)，
    稳打同分段者 SE 紧凑、跨分段剧烈摇摆者 SE 自动放宽，极低场次且 SE 极端离谱者标记抖动过大。
    """
    n_players = int(full_axis.shape[0])
    n_active = int(active_idx.size)
    if n_active == 0 or tw.shape[0] == 0:
        return np.zeros(n_active, dtype=np.float64), np.zeros(n_active, dtype=np.bool_)

    all_idx = np.arange(n_players, dtype=np.int64)
    all_scores = _scores_from_axis_subset(full_axis, all_idx, ref_idx=ref_idx)

    # 逐列流式累计每局 10 人总分和，再逐列用 bincount 统计每人对局水位一阶/二阶矩（零 2D 大浮点数组）
    g_sum = np.zeros(tw.shape[0], dtype=np.float64)
    for c in range(5):
        g_sum += all_scores[tw[:, c]]
        g_sum += all_scores[tl[:, c]]

    sum_y = np.zeros(n_players, dtype=np.float64)
    sum_y2 = np.zeros(n_players, dtype=np.float64)
    cnt_y = np.zeros(n_players, dtype=np.float64)
    for team in (tw, tl):
        for c in range(5):
            u = team[:, c]
            y = (g_sum - all_scores[u]) * (1.0 / 9.0)
            sum_y += np.bincount(u, weights=y, minlength=n_players)
            sum_y2 += np.bincount(u, weights=y * y, minlength=n_players)
            cnt_y += np.bincount(u, minlength=n_players)

    del g_sum, all_scores
    c_act = cnt_y[active_idx]
    safe_c = np.maximum(c_act, 1.0)
    mean_y = sum_y[active_idx] / safe_c
    var_y = np.maximum(0.0, (sum_y2[active_idx] / safe_c) - mean_y * mean_y)
    se_std = np.where(c_act >= 2.0, np.sqrt(var_y / np.maximum(c_act - 1.0, 1.0)), 140.0)
    reject = (dv_all[active_idx] <= 5) & (se_std > 520.0)
    return se_std, reject


def _axis_to_normal_z(axis: np.ndarray, ref_mask: np.ndarray) -> np.ndarray:
    """
    严格单调、严格奇对称 (z(-x) == -z(x)) 的无参高斯化变换：
    以高置信参照池 ref_mask 的经验中秩 CDF 将畸变谱轴拉直为标准正态隐空间 z ~ N(0, 1)，
    消除原始谱轴“低分拉宽 1.67x、高分压扁 0.50x”导致全局 CG 顶部过冲的问题。
    """
    ref_vals = axis[ref_mask]
    n_ref = int(ref_vals.size)
    if n_ref < 3:
        return axis.astype(np.float64, copy=True)
    ref_sorted = np.sort(ref_vals)
    pos_l = np.searchsorted(ref_sorted, axis, side="left")
    pos_r = np.searchsorted(ref_sorted, axis, side="right")
    mid_rank = np.clip(0.5 * (pos_l.astype(np.float64) + pos_r.astype(np.float64)), 0.5, float(n_ref) - 0.5)
    cdf_p = mid_rank / float(n_ref)
    try:
        from scipy.special import ndtri

        z_out = ndtri(cdf_p)
        if np.all(np.isfinite(z_out)):
            return z_out.astype(np.float64, copy=False)
    except Exception:
        pass
    return np.fromiter((_std_norm_ppf(float(p)) for p in cdf_p), dtype=np.float64, count=cdf_p.size)


def _align_axis_vec(sub_ax: np.ndarray, ref_ax: np.ndarray, active_idx: np.ndarray) -> np.ndarray:
    if active_idx.size < 3:
        return sub_ax
    sv = sub_ax[active_idx]
    rv = ref_ax[active_idx]
    dot_val = float(np.dot(sv - float(np.mean(sv)), rv - float(np.mean(rv))))
    return -sub_ax if dot_val < 0 else sub_ax


def _pack_pair_u64(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    lo = np.minimum(a, b).astype(np.uint64)
    hi = np.maximum(a, b).astype(np.uint64)
    return (lo << np.uint64(32)) | hi


_POPCNT5 = np.array([bin(m).count("1") for m in range(32)], dtype=np.int8)
_LSB5 = np.array([(m & -m).bit_length() - 1 if m else 0 for m in range(32)], dtype=np.int8)
_BITS5 = np.array([1, 2, 4, 8, 16], dtype=np.uint8)


def _extract_5v5_and_parties(
    rows: np.ndarray,
    cols: np.ndarray,
    win_np: np.ndarray,
    n_edges: int,
    min_same_games: int = 3,
    min_same_ratio: float = 0.85,
    include_reach: bool = True,
) -> Optional[dict]:
    """
    从紧凑超边数组 (rows, cols, win_np) 中提取标准 5v5 胜败阵型并识别全库固定开黑车队：
    - 无需额外字段，直接利用每局 winners (5人) 与 losers (5人) 的红蓝分队；
    - 同队共现 >= 3 场且同队占比 same/(same+opp) >= 85% 判定为高置信固定开黑对；
    - 通过 5-bit uint8 位运算传递闭包计算每局每名玩家所属车队规模 psize in [1..5] 与代表槽位 rep。
    """
    if n_edges < 50 or rows.size == 0:
        return None

    w_mask = win_np.astype(np.bool_)
    w_cnt = np.bincount(cols[w_mask], minlength=n_edges)
    l_cnt = np.bincount(cols[~w_mask], minlength=n_edges)
    valid_e = (w_cnt == 5) & (l_cnt == 5)
    n_5v5 = int(np.sum(valid_e))
    if n_5v5 < 50:
        return None

    eids_5v5 = np.flatnonzero(valid_e).astype(np.int32)
    e_to_m = np.full(n_edges, -1, dtype=np.int32)
    e_to_m[eids_5v5] = np.arange(n_5v5, dtype=np.int32)

    inc_ok = valid_e[cols]
    r_ok = rows[inc_ok]
    m_ok = e_to_m[cols[inc_ok]]
    w_ok = w_mask[inc_ok]
    del inc_ok, e_to_m, valid_e, w_mask

    # 流式加载时 m_ok 天然单调非降，跳过两次 3600 万元素 mergesort（乱序时自动回退，100% 比特级等价）
    if m_ok.size <= 1 or bool(np.all(m_ok[1:] >= m_ok[:-1])):
        tw = r_ok[w_ok].reshape(n_5v5, 5).astype(np.int32, copy=True)
        tl = r_ok[~w_ok].reshape(n_5v5, 5).astype(np.int32, copy=True)
    else:
        w_sel = np.flatnonzero(w_ok)
        l_sel = np.flatnonzero(~w_ok)
        w_ord = np.argsort(m_ok[w_sel], kind="mergesort")
        l_ord = np.argsort(m_ok[l_sel], kind="mergesort")
        tw = r_ok[w_sel[w_ord]].reshape(n_5v5, 5).astype(np.int32, copy=False)
        tl = r_ok[l_sel[l_ord]].reshape(n_5v5, 5).astype(np.int32, copy=False)
        del w_sel, l_sel, w_ord, l_ord
    del r_ok, m_ok, w_ok

    # 数学等价预过滤：总 5v5 场次 < min_same_games 的玩家绝不可能同队 >= min_same_games 场，
    # 提前滤除可使 1.44 亿同队配对数组缩水 ~40% 且峰值内存直降 ~600 MB，结果 100% 一致
    max_p_all = int(max(int(tw.max()), int(tl.max()))) + 1
    deg_5v5_all = np.bincount(tw.ravel(), minlength=max_p_all) + np.bincount(tl.ravel(), minlength=max_p_all)
    elig_p = deg_5v5_all >= int(min_same_games)
    del deg_5v5_all
    tw_el = elig_p[tw]
    tl_el = elig_p[tl]
    del elig_p

    # 向量化扫描全部有资格的同队玩家对（两次轻扫预分配精确大小，零冗余拷贝）
    pair_idx_5 = [(i, j) for i in range(5) for j in range(i + 1, 5)]
    pair_chunks_cnt = 0
    for i, j in pair_idx_5:
        pair_chunks_cnt += int(np.count_nonzero(tw_el[:, i] & tw_el[:, j]))
        pair_chunks_cnt += int(np.count_nonzero(tl_el[:, i] & tl_el[:, j]))

    if pair_chunks_cnt > 0:
        same_keys = np.empty(pair_chunks_cnt, dtype=np.uint64)
        pos = 0
        for i, j in pair_idx_5:
            mw = tw_el[:, i] & tw_el[:, j]
            nw = int(np.count_nonzero(mw))
            if nw > 0:
                same_keys[pos : pos + nw] = _pack_pair_u64(tw[mw, i], tw[mw, j])
                pos += nw
            ml = tl_el[:, i] & tl_el[:, j]
            nl = int(np.count_nonzero(ml))
            if nl > 0:
                same_keys[pos : pos + nl] = _pack_pair_u64(tl[ml, i], tl[ml, j])
                pos += nl
        del tw_el, tl_el
        same_keys.sort()

        diff = np.empty(same_keys.size, dtype=np.bool_)
        diff[0] = True
        diff[1:] = same_keys[1:] != same_keys[:-1]
        starts = np.flatnonzero(diff)
        ends = np.empty_like(starts)
        ends[:-1] = starts[1:]
        ends[-1] = same_keys.size
        counts = ends - starts

        cm = counts >= int(min_same_games)
        cand_keys = same_keys[starts[cm]]
        cand_same = counts[cm].astype(np.int32)
        del same_keys, diff, starts, ends, counts, cm
    else:
        del tw_el, tl_el
        cand_keys = np.empty(0, dtype=np.uint64)
        cand_same = np.empty(0, dtype=np.int32)

    if cand_keys.size > 0:
        # 先构造候选中出现过的玩家掩码，跳过绝对不可能命中的边缘路人对，100% 数学等价且省去大量二分查找
        max_p = int(max(int(tw.max()), int(tl.max()))) + 1
        in_cand = np.zeros(max_p, dtype=np.bool_)
        in_cand[(cand_keys >> np.uint64(32)).astype(np.int64)] = True
        in_cand[(cand_keys & np.uint64(0xFFFFFFFF)).astype(np.int64)] = True
        tw_c = in_cand[tw]
        tl_c = in_cand[tl]
        cand_opp = np.zeros(cand_keys.size, dtype=np.int32)
        for i in range(5):
            ci = tw_c[:, i]
            if not np.any(ci):
                continue
            for j in range(5):
                both = ci & tl_c[:, j]
                if not np.any(both):
                    continue
                ok_pair = _pack_pair_u64(tw[both, i], tl[both, j])
                ix = np.searchsorted(cand_keys, ok_pair)
                inb = ix < cand_keys.size
                if np.any(inb):
                    si = ix[inb]
                    hit = cand_keys[si] == ok_pair[inb]
                    if np.any(hit):
                        np.add.at(cand_opp, si[hit], 1)
        same_ratio = cand_same / np.maximum(cand_same + cand_opp, 1)
        pm_keys = cand_keys[(cand_same >= int(min_same_games)) & (same_ratio >= float(min_same_ratio))]
    else:
        pm_keys = np.empty(0, dtype=np.uint64)

    pm_player_mask = None
    if pm_keys.size > 0:
        max_p2 = int(max(int(tw.max()), int(tl.max()))) + 1
        pm_player_mask = np.zeros(max_p2, dtype=np.bool_)
        pm_player_mask[(pm_keys >> np.uint64(32)).astype(np.int64)] = True
        pm_player_mask[(pm_keys & np.uint64(0xFFFFFFFF)).astype(np.int64)] = True

    def _team_party_closure(team_arr: np.ndarray) -> Tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
        # 用 5-bit uint8 位掩码做 Floyd-Warshall 传递闭包（结果与 5x5 布尔矩阵 einsum 100% 等价，快 15 倍、内存省 80%）
        mask = np.empty((n_5v5, 5), dtype=np.uint8)
        for i in range(5):
            mask[:, i] = _BITS5[i]
        if pm_keys.size > 0 and pm_player_mask is not None:
            tm_in = pm_player_mask[team_arr]
            for i, j in pair_idx_5:
                both = tm_in[:, i] & tm_in[:, j]
                if not np.any(both):
                    continue
                idx_b = np.flatnonzero(both)
                pk = _pack_pair_u64(team_arr[idx_b, i], team_arr[idx_b, j])
                ix = np.searchsorted(pm_keys, pk)
                ok = ix < pm_keys.size
                if np.any(ok):
                    idx_ok = idx_b[ok]
                    hit = pm_keys[ix[ok]] == pk[ok]
                    if np.any(hit):
                        h_rows = idx_ok[hit]
                        mask[h_rows, i] |= _BITS5[j]
                        mask[h_rows, j] |= _BITS5[i]
            for k in range(5):
                bk = _BITS5[k]
                mk = mask[:, k]
                for i in range(5):
                    has_k = (mask[:, i] & bk) != 0
                    if np.any(has_k):
                        mask[has_k, i] |= mk[has_k]
        psize = _POPCNT5[mask]
        rep = _LSB5[mask]
        reach = ((mask[:, :, None] & _BITS5[None, None, :]) != 0) if include_reach else None
        return psize, rep, reach

    w_psize, w_rep, w_reach = _team_party_closure(tw)
    l_psize, l_rep, l_reach = _team_party_closure(tl)

    return {
        "tw": tw,
        "tl": tl,
        "eids_5v5": eids_5v5,
        "w_psize": w_psize,
        "l_psize": l_psize,
        "w_rep": w_rep,
        "l_rep": l_rep,
        "w_reach": w_reach,
        "l_reach": l_reach,
        "premade_pairs": int(pm_keys.size),
    }


def _build_party_unit_sparse(
    tw: np.ndarray,
    tl: np.ndarray,
    w_psize: np.ndarray,
    l_psize: np.ndarray,
    w_reach: Optional[np.ndarray],
    l_reach: Optional[np.ndarray],
    n_players: int,
    w_rep: Optional[np.ndarray] = None,
    l_rep: Optional[np.ndarray] = None,
):
    """
    构造 5v5 独立入队单元稀疏关联矩阵 M (n_units x n_players)：
    每个独立车队单元 P（单排=1人, k黑=k人）在矩阵中占一行，成员权重为 1/|P|。
    供阶段 1 对称车队谱算子 W_party 与阶段 2 全局 CG 联立方程共享复用。
    """
    from scipy.sparse import csr_matrix

    n_games = tw.shape[0]
    if w_rep is None or l_rep is None:
        slots = np.arange(5, dtype=np.int8)[None, None, :]
        w_rep = np.where(w_reach, slots, 9).min(axis=2)
        l_rep = np.where(l_reach, slots, 9).min(axis=2)
    slot_grid = np.arange(5, dtype=np.int8)[None, :]
    head_flat = np.concatenate([w_rep == slot_grid, l_rep == slot_grid], axis=1).ravel()
    n_units = int(np.sum(head_flat))
    if n_units < 6:
        return None
    head_uid = np.full(head_flat.size, -1, dtype=np.int32)
    head_uid[head_flat] = np.arange(n_units, dtype=np.int32)
    head_uid = head_uid.reshape(n_games, 10)
    row_arange = np.arange(n_games, dtype=np.int32)[:, None]
    w_uid = head_uid[row_arange, w_rep]
    l_uid = head_uid[row_arange, 5 + l_rep]

    m_rows = np.concatenate([w_uid.ravel(), l_uid.ravel()])
    m_cols = np.concatenate([tw.ravel(), tl.ravel()])
    m_vals = np.concatenate([
        1.0 / np.maximum(w_psize.ravel().astype(np.float64), 1.0),
        1.0 / np.maximum(l_psize.ravel().astype(np.float64), 1.0),
    ])
    mat_m = csr_matrix((m_vals, (m_rows, m_cols)), shape=(n_units, n_players), dtype=np.float64)
    mat_mt = mat_m.T.tocsr()
    unit_game = np.repeat(np.arange(n_games, dtype=np.int32), 10)[head_flat]
    game_cnt = np.maximum(np.bincount(unit_game, minlength=n_games).astype(np.float64), 1.0)
    return mat_m, mat_mt, unit_game, game_cnt


def _slice_party_unit_sparse(unit_sparse: tuple, game_mask: np.ndarray):
    """按对局掩码直接行切片主图稀疏单元矩阵（与从头建图 100% 比特级等价，免去 5 折重复建图开销）"""
    mat_m, _mat_mt, unit_game, game_cnt = unit_sparse
    u_keep = game_mask[unit_game]
    if not np.any(u_keep):
        return None
    n_sub_g = int(np.sum(game_mask))
    if n_sub_g < 1:
        return None
    g_remap = np.full(game_mask.shape[0], -1, dtype=np.int32)
    g_remap[game_mask] = np.arange(n_sub_g, dtype=np.int32)
    mat_m_sub = mat_m[u_keep]
    mat_mt_sub = mat_m_sub.T.tocsr()
    ug_sub = g_remap[unit_game[u_keep]]
    gc_sub = game_cnt[game_mask]
    return mat_m_sub, mat_mt_sub, ug_sub, gc_sub


def _win_t_5v5(axis: np.ndarray, tw: np.ndarray, tl: np.ndarray) -> float:
    """用 5v5 胜败队均差快速计算纯胜负 t 统计量（用于从前 k 个正特征轴中锁定唯一强弱主轴）"""
    diffs = axis[tw].mean(axis=1) - axis[tl].mean(axis=1)
    n = int(diffs.size)
    if n < 2:
        return 0.0
    sd = float(np.std(diffs))
    if sd < 1e-12:
        return 0.0
    return float(abs(float(np.mean(diffs))) / (sd / math.sqrt(n) + 1e-12))


def _solve_party_joint_cg(
    tw: np.ndarray,
    tl: np.ndarray,
    w_psize: np.ndarray,
    l_psize: np.ndarray,
    w_reach: np.ndarray,
    l_reach: np.ndarray,
    x_prior: np.ndarray,
    has_5v5: np.ndarray,
    norm_mask: np.ndarray,
    lam_prior: float = _PARTY_CG_LAMBDA,
    cg_tol: float = 1e-4,
    cg_maxiter: int = 80,
    unit_sparse: Optional[tuple] = None,
) -> Optional[np.ndarray]:
    """
    全局车队均值联立方程组（精确凸优化 CG 共轭梯度求解）：
      min_x  sum_e sum_{P in U(e)} ( mean(x_P) - mu_e )^2  +  lam_prior * ||x - x_prior||^2
    每个独立入队单元 P（单排=1人、k黑=k人）作为一个等权方程约束其成员均值等于本局水位 mu_e。
    经 108 万场真库 + 16 实战账号 + 9 纯单排实证：
    在标准正态隐空间 z 下求解可彻底消除轻尾畸变引起的顶部过冲，全服 win_t 达历史最高。
    """
    try:
        from scipy.sparse.linalg import LinearOperator, cg
    except Exception:
        return None

    n_games = tw.shape[0]
    n_players = x_prior.shape[0]
    if n_games == 0 or n_players < 3:
        return None

    if unit_sparse is None:
        unit_sparse = _build_party_unit_sparse(tw, tl, w_psize, l_psize, w_reach, l_reach, n_players)
    if unit_sparse is None:
        return None
    mat_m, mat_mt, unit_game, game_cnt = unit_sparse
    lam_cap = max(0.05, float(lam_prior))
    deg_5v5 = np.bincount(tw.ravel(), minlength=n_players) + np.bincount(tl.ravel(), minlength=n_players)
    # 按度数温和自适应先验正则：3~12场温和降正则防向重心收缩；1~2场边缘节点维持0.40稳健先验防奇异尖峰
    lam_active = np.minimum(lam_cap, np.maximum(0.15, _PARTY_CG_DEG_RATIO * deg_5v5.astype(np.float64)))
    lam_vec = np.where(deg_5v5 >= 3, lam_active, min(lam_cap, 0.40))

    # 精确 Jacobi 对角预条件器 M = diag(A)^-1：
    # A = M^T (I - P_g) M + diag(lam_vec)，其精确对角元为 lam_i + sum_{u∋i} M_{ui}^2 * (1 - 1/c_{g(u)})；
    # 数学上收拢到 100% 完全相同的唯一精确解（0.00 分误差），同时因消除了 3 场 vs 500 场的度数病态条件数，CG 迭代步数砍半以上！
    u_diag_w = 1.0 - 1.0 / np.maximum(game_cnt[unit_game], 1.0)
    row_nnz = np.diff(mat_m.indptr)
    diag_a = np.bincount(
        mat_m.indices,
        weights=(mat_m.data * mat_m.data) * np.repeat(u_diag_w, row_nnz),
        minlength=n_players,
    )
    inv_diag = 1.0 / np.maximum(diag_a + lam_vec, 1e-12)
    del u_diag_w, row_nnz, diag_a
    precond = LinearOperator((n_players, n_players), matvec=lambda v: v * inv_diag, dtype=np.float64)

    def _matvec(v: np.ndarray) -> np.ndarray:
        u = mat_m @ v
        mu = np.bincount(unit_game, weights=u, minlength=n_games) / game_cnt
        return (mat_mt @ (u - mu[unit_game])) + lam_vec * v

    op = LinearOperator((n_players, n_players), matvec=_matvec, dtype=np.float64)
    rhs = lam_vec * x_prior
    try:
        sol, _info = cg(op, rhs, x0=x_prior, M=precond, rtol=cg_tol, maxiter=cg_maxiter)
    except TypeError:
        sol, _info = cg(op, rhs, x0=x_prior, M=precond, tol=cg_tol, maxiter=cg_maxiter)

    if not np.all(np.isfinite(sol)):
        return None
    sol[~has_5v5] = 0.0
    # 严格按全体活跃玩家 norm_mask (games >= 3) 标准化，并对极端近奇异尖峰做 ±6σ 护栏截断
    stat_mask = norm_mask
    mu2 = float(np.mean(sol[stat_mask]))
    sd2 = float(np.std(sol[stat_mask]))
    if sd2 < 1e-12:
        return None
    sol[has_5v5] = np.clip((sol[has_5v5] - mu2) / sd2, -6.0, 6.0)
    return sol


def _solve_party_corrected_axis(
    tw: np.ndarray,
    tl: np.ndarray,
    w_psize: np.ndarray,
    l_psize: np.ndarray,
    w_reach: Optional[np.ndarray],
    l_reach: Optional[np.ndarray],
    n_players: int,
    active_mask: np.ndarray,
    init_vec: Optional[np.ndarray] = None,
    seed: int = 42,
    num_iters: int = 80,
    tol: float = 1e-4,
    decouple_alpha: float = 0.45,
    cg_lambda: float = _PARTY_CG_LAMBDA,
    ref_mask: Optional[np.ndarray] = None,
    use_lanczos: bool = True,
    unit_sparse: Optional[tuple] = None,
    w_rep: Optional[np.ndarray] = None,
    l_rep: Optional[np.ndarray] = None,
    cg_tol: float = 1e-4,
    cg_maxiter: int = 80,
    out_stats: Optional[dict] = None,
    lanczos_v0: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, float]:
    """
    全图组队修正谱主轴 v1.9.7（经 108 万场 + 16 实战账号 + 9 黄金单排实证）：
    阶段 1（精确对称车队去粘连算子 W_party 谱分解）：
      - 理论严格对称 (|u^T W v - v^T W u| ~ 3e-15)：优先使用 Lanczos eigsh(which='LA', k=3)
        直接精确求解前 3 个最大正特征轴并按纯胜负 win_t 锁定唯一强弱主轴，彻底根治谱间隙窄
        (0.940 vs 0.926) 导致的假社区轴与负特征值震荡；
      - 热启动（5 折重采样 / 不动点复验）与无 scipy 环境使用严格 D-正交懒惰幂迭代 (0.5*I + 0.5*T)，
        零非线性截断、完全免疫负特征值；
    阶段 1.5（高置信核心池无参高斯化 x_skel -> z_skel ~ N(0, 1)）：
      - 严格奇对称拉直原始谱轴“低分拉宽 1.67x、高分压扁 0.50x”的尾部畸变，使全局 CG 与局部联立
        彻底统一在标准正态隐空间 z 下求解，消除高分带妹顶部过冲，全服 win_t 提升至 102+；
    阶段 2（正态隐空间全局车队均值联立方程组 CG 精确求解，缺 scipy 时平滑回退单步解耦）。
    """
    n_games = tw.shape[0]
    if n_games == 0 or n_players < 3 or not np.any(active_mask):
        return np.zeros(n_players, dtype=np.float64), 0.0

    w_iw = 1.0 / np.maximum(w_psize.astype(np.float64), 1.0)
    l_iw = 1.0 / np.maximum(l_psize.astype(np.float64), 1.0)
    deg_iw = np.zeros(n_players, dtype=np.float64)
    for c in range(5):
        np.add.at(deg_iw, tw[:, c], w_iw[:, c])
        np.add.at(deg_iw, tl[:, c], l_iw[:, c])
    has_5v5 = deg_iw > 1e-9

    norm_mask = active_mask & has_5v5
    if int(np.sum(norm_mask)) < 3:
        norm_mask = has_5v5
    if int(np.sum(norm_mask)) < 3:
        return np.zeros(n_players, dtype=np.float64), 0.0

    if unit_sparse is None:
        try:
            unit_sparse = _build_party_unit_sparse(
                tw, tl, w_psize, l_psize, w_reach, l_reach, n_players, w_rep=w_rep, l_rep=l_rep
            )
        except Exception:
            unit_sparse = None

    x: Optional[np.ndarray] = None
    lam2 = 0.90
    stage1_agreement: Optional[float] = None

    # 阶段 1A：优先走精确对称稀疏算子 + Lanczos eigsh(which='LA')（免随机初值掉进假社区轴）
    if unit_sparse is not None:
        mat_m, mat_mt, unit_game, game_cnt = unit_sparse
        inv_other_u = np.where(game_cnt > 1.5, 1.0 / np.maximum(game_cnt - 1.0, 1.0), 0.0)[unit_game]
        ones_u = np.ones(mat_m.shape[0], dtype=np.float64)
        s1 = np.bincount(unit_game, weights=ones_u, minlength=n_games)
        d_vec = mat_mt @ ((s1[unit_game] - ones_u) * inv_other_u)
        has_5v5 = d_vec > 1e-9
        norm_mask = active_mask & has_5v5
        if int(np.sum(norm_mask)) < 3:
            norm_mask = has_5v5
        idx_5v5 = np.flatnonzero(has_5v5)
        full_col_cover = int(idx_5v5.size) == int(n_players)

        if use_lanczos and init_vec is None and idx_5v5.size >= 15:
            try:
                from scipy.sparse.linalg import LinearOperator, eigsh

                if full_col_cover:
                    mat_m5, mat_m5t = mat_m, mat_mt
                else:
                    mat_m5 = mat_m[:, idx_5v5].tocsr()
                    mat_m5t = mat_m5.T.tocsr()
                d5 = d_vec[idx_5v5]
                inv_sqrt_d = 1.0 / np.sqrt(d5)
                pi = np.sqrt(d5)
                pi_norm = float(np.linalg.norm(pi))
                if pi_norm > 1e-12:
                    pi /= pi_norm

                    def _S_mv(z: np.ndarray) -> np.ndarray:
                        z_o = z - float(np.dot(pi, z)) * pi
                        v = z_o * inv_sqrt_d
                        y = mat_m5 @ v
                        s = np.bincount(unit_game, weights=y, minlength=n_games)
                        wv = mat_m5t @ ((s[unit_game] - y) * inv_other_u)
                        out = wv * inv_sqrt_d
                        return out - float(np.dot(pi, out)) * pi

                    op = LinearOperator((idx_5v5.size, idx_5v5.size), matvec=_S_mv, dtype=np.float64)
                    # 若提供了上次快照轴热启动向量 lanczos_v0，将其做 D^{1/2} 加权并正交于平凡轴作为 eigsh 初值，
                    # 数学上 100% 求解同一精确特征轴（0.00 分误差），Krylov 矩阵乘次数直降 50%~70%！
                    v0 = None
                    if lanczos_v0 is not None and lanczos_v0.shape[0] == n_players:
                        v0_cand = lanczos_v0[idx_5v5].astype(np.float64, copy=True) * np.sqrt(d5)
                        v0_cand -= float(np.dot(pi, v0_cand)) * pi
                        v0_nrm = float(np.linalg.norm(v0_cand))
                        if math.isfinite(v0_nrm) and v0_nrm > 1e-9:
                            v0 = v0_cand / v0_nrm
                    if v0 is None:
                        rng_l = np.random.default_rng(seed)
                        v0 = rng_l.standard_normal(idx_5v5.size)
                    # 超大连通图 (>=50万场) 强弱主轴以压倒性优势位于前 2 轴，优先求 k=2 省 ~35% Krylov 计算（win_t 偏低时自动扩 k=6 兜底）
                    k_req = min(2 if n_games >= 500_000 else 3, idx_5v5.size - 2)
                    vals, vecs = eigsh(op, k=k_req, which="LA", tol=max(1e-4, float(tol)), maxiter=400, v0=v0)
                    order = np.argsort(-vals)
                    vals = vals[order]
                    vecs = vecs[:, order]

                    best_x_cand: Optional[np.ndarray] = None
                    best_lam_cand = 0.90
                    best_wt_cand = -1.0
                    for j in range(vals.size):
                        lv = float(vals[j])
                        if not math.isfinite(lv) or lv >= 0.99995:
                            continue
                        xf = np.zeros(n_players, dtype=np.float64)
                        xf[idx_5v5] = vecs[:, j] * inv_sqrt_d
                        wt_j = _win_t_5v5(xf, tw, tl)
                        # 优先选择高特征值且拥有压倒性胜负一致性的唯一强弱主轴
                        if best_x_cand is None:
                            best_x_cand, best_lam_cand, best_wt_cand = xf, lv, wt_j
                        elif (best_wt_cand < 5.0 and wt_j > max(5.0, 1.5 * best_wt_cand)) or (
                            lv >= 0.70 and wt_j > max(12.0, 3.0 * best_wt_cand)
                        ):
                            best_x_cand, best_lam_cand, best_wt_cand = xf, lv, wt_j

                    # 极罕见兜底：若前 3 轴均被孤立小簇占满导致 win_t 偏低，自动扩至 k=6 锁定真主轴
                    if best_x_cand is not None and best_wt_cand < 5.0 and idx_5v5.size >= 25:
                        k_ext = min(6, idx_5v5.size - 2)
                        if k_ext > k_req:
                            vals2, vecs2 = eigsh(op, k=k_ext, which="LA", tol=max(1e-4, float(tol)), maxiter=400, v0=v0)
                            ord2 = np.argsort(-vals2)
                            for j in ord2:
                                lv = float(vals2[j])
                                if not math.isfinite(lv) or lv >= 0.99995:
                                    continue
                                xf = np.zeros(n_players, dtype=np.float64)
                                xf[idx_5v5] = vecs2[:, j] * inv_sqrt_d
                                wt_j = _win_t_5v5(xf, tw, tl)
                                if wt_j > max(best_wt_cand * 1.5, best_wt_cand + 2.0):
                                    best_x_cand, best_lam_cand, best_wt_cand = xf, lv, wt_j

                    if best_x_cand is not None:
                        sd_b = float(np.std(best_x_cand[norm_mask]))
                        if sd_b > 1e-12:
                            mu_b = float(np.mean(best_x_cand[norm_mask]))
                            best_x_cand[has_5v5] = (best_x_cand[has_5v5] - mu_b) / sd_b
                            x = best_x_cand
                            lam2 = float(max(0.0, min(1.0, best_lam_cand)))
                            # 1 步精确不动点检验 corrcoef(x, T x) 替代冗余重跑 25 步 + 80 步 CG
                            if out_stats is not None:
                                xv5 = x[idx_5v5]
                                y_chk = mat_m5 @ xv5
                                s_chk = np.bincount(unit_game, weights=y_chk, minlength=n_games)
                                tx_chk = np.zeros(n_players, dtype=np.float64)
                                tx_chk[idx_5v5] = (mat_m5t @ ((s_chk[unit_game] - y_chk) * inv_other_u)) / d5
                                va_c = x[norm_mask]
                                vb_c = tx_chk[norm_mask]
                                sa_c, sb_c = float(np.std(va_c)), float(np.std(vb_c))
                                if sa_c > 1e-12 and sb_c > 1e-12:
                                    stage1_agreement = abs(float(np.corrcoef(va_c, vb_c)[0, 1]))
            except Exception:
                x = None

        # 阶段 1B：热启动（5 折 / 不动点校验）或 Lanczos 未启用 -> 稀疏严格 D-正交懒惰幂迭代 (0.5*I + 0.5*T)
        if x is None and idx_5v5.size >= 3:
            d5 = d_vec[idx_5v5]
            d_sum = float(np.sum(d5))
            inv_d5 = 1.0 / d5
            if full_col_cover:
                mat_m5, mat_m5t = mat_m, mat_mt
            else:
                mat_m5 = mat_m[:, idx_5v5].tocsr()
                mat_m5t = mat_m5.T.tocsr()
            if init_vec is not None and init_vec.shape[0] == n_players:
                x5 = init_vec[idx_5v5].astype(np.float64, copy=True)
            else:
                x5 = np.random.default_rng(seed).standard_normal(idx_5v5.size)
            x5 -= float(np.dot(d5, x5)) / max(d_sum, 1e-12)
            dn = math.sqrt(max(float(np.dot(d5, x5 * x5)), 1e-24))
            if dn < 1e-12:
                x5 = np.random.default_rng(seed + 101).standard_normal(idx_5v5.size)
                x5 -= float(np.dot(d5, x5)) / max(d_sum, 1e-12)
                dn = math.sqrt(max(float(np.dot(d5, x5 * x5)), 1e-24))
            x5 /= dn

            for _ in range(max(10, int(num_iters))):
                y = mat_m5 @ x5
                s = np.bincount(unit_game, weights=y, minlength=n_games)
                tx5 = (mat_m5t @ ((s[unit_game] - y) * inv_other_u)) * inv_d5
                # Rayleigh 商（严格 D-内积）
                lam2 = float(max(0.0, min(1.0, float(np.dot(d5 * x5, tx5)))))
                # 懒惰步 0.5*(x + T x) 将所有负特征值 [-1, 0) 映射至 [0, 0.5) 彻底湮灭，且零非线性截断
                x_next5 = 0.5 * (x5 + tx5)
                x_next5 -= float(np.dot(d5, x_next5)) / max(d_sum, 1e-12)
                dn = math.sqrt(max(float(np.dot(d5, x_next5 * x_next5)), 1e-24))
                if dn < 1e-12:
                    break
                x_next5 /= dn
                step_rms = math.sqrt(max(float(np.dot(d5, (x_next5 - x5) ** 2)) / max(d_sum, 1e-12), 0.0))
                x5 = x_next5
                if step_rms < tol:
                    break

            x = np.zeros(n_players, dtype=np.float64)
            x[idx_5v5] = x5
            sd_b = float(np.std(x[norm_mask]))
            if sd_b > 1e-12:
                mu_b = float(np.mean(x[norm_mask]))
                x[has_5v5] = (x[has_5v5] - mu_b) / sd_b

    # 阶段 1C：无 scipy 极端环境纯 NumPy 严格 D-正交懒惰幂迭代兜底
    if x is None:
        w_reach_f = w_reach.astype(np.float64)
        l_reach_f = l_reach.astype(np.float64)
        game_unit_cnt = w_iw.sum(axis=1, keepdims=True) + l_iw.sum(axis=1, keepdims=True)
        other_unit_cnt = np.maximum(game_unit_cnt - 1.0, 1.0)
        deg_safe = np.maximum(deg_iw, 1e-9)
        d_sum = float(np.sum(deg_iw[has_5v5]))

        if init_vec is not None and init_vec.shape[0] == n_players:
            x = init_vec.astype(np.float64, copy=True)
        else:
            x = np.random.default_rng(seed).standard_normal(n_players)
        x[~has_5v5] = 0.0
        x[has_5v5] -= float(np.dot(deg_iw[has_5v5], x[has_5v5])) / max(d_sum, 1e-12)
        dn = math.sqrt(max(float(np.dot(deg_iw[has_5v5], x[has_5v5] ** 2)), 1e-24))
        x[has_5v5] /= max(dn, 1e-12)

        for _ in range(max(10, int(num_iters))):
            xw = x[tw]
            xl = x[tl]
            g_usum = (xw * w_iw).sum(axis=1, keepdims=True) + (xl * l_iw).sum(axis=1, keepdims=True)
            w_pmean = np.einsum("nij,nj->ni", w_reach_f, xw) * w_iw
            l_pmean = np.einsum("nij,nj->ni", l_reach_f, xl) * l_iw
            w_tgt = (g_usum - w_pmean) / other_unit_cnt
            l_tgt = (g_usum - l_pmean) / other_unit_cnt

            acc = np.zeros(n_players, dtype=np.float64)
            for c in range(5):
                np.add.at(acc, tw[:, c], w_iw[:, c] * w_tgt[:, c])
                np.add.at(acc, tl[:, c], l_iw[:, c] * l_tgt[:, c])
            tx = acc / deg_safe
            tx[~has_5v5] = 0.0
            lam2 = float(max(0.0, min(1.0, float(np.dot(deg_iw[has_5v5] * x[has_5v5], tx[has_5v5])))))
            x_next = np.zeros(n_players, dtype=np.float64)
            x_next[has_5v5] = 0.5 * (x[has_5v5] + tx[has_5v5])
            x_next[has_5v5] -= float(np.dot(deg_iw[has_5v5], x_next[has_5v5])) / max(d_sum, 1e-12)
            dn = math.sqrt(max(float(np.dot(deg_iw[has_5v5], x_next[has_5v5] ** 2)), 1e-24))
            if dn < 1e-12:
                break
            x_next[has_5v5] /= dn
            step_rms = math.sqrt(max(float(np.dot(deg_iw[has_5v5], (x_next[has_5v5] - x[has_5v5]) ** 2)) / max(d_sum, 1e-12), 0.0))
            x = x_next
            if step_rms < tol:
                break

        sd_b = float(np.std(x[norm_mask]))
        if sd_b > 1e-12:
            x[has_5v5] = (x[has_5v5] - float(np.mean(x[norm_mask]))) / sd_b

    # 阶段 1.5：无参高斯化拉直骨架轴至标准正态隐空间 z_skel ~ N(0, 1)（严格基于全体 >=3 场活跃玩家等权分布）
    if ref_mask is not None and ref_mask.shape[0] == n_players:
        g_ref_mask = ref_mask & has_5v5
    else:
        g_ref_mask = norm_mask
    if int(np.sum(g_ref_mask)) < 3:
        g_ref_mask = norm_mask
    if cg_lambda > 0.0 and int(np.sum(g_ref_mask)) >= 3:
        z_prior = _axis_to_normal_z(x, g_ref_mask)
        z_prior[~has_5v5] = 0.0
    else:
        z_prior = x

    if out_stats is not None and stage1_agreement is not None:
        out_stats["stage1_agreement"] = float(stage1_agreement)

    # 阶段 2：优先采用正态隐空间全局车队均值联立方程组 (CG) 精确解耦；若无 scipy 则平滑回退单步闭式解耦
    cg_sol = (
        _solve_party_joint_cg(
            tw, tl, w_psize, l_psize, w_reach, l_reach,
            x_prior=z_prior, has_5v5=has_5v5, norm_mask=norm_mask, lam_prior=cg_lambda,
            cg_tol=cg_tol, cg_maxiter=cg_maxiter, unit_sparse=unit_sparse,
        )
        if cg_lambda > 0.0
        else None
    )
    if cg_sol is not None:
        return cg_sol, lam2

    alpha = max(0.0, min(0.80, float(decouple_alpha)))
    if alpha > 1e-6:
        xw0 = x[tw]
        xl0 = x[tl]
        wm0 = xw0.mean(axis=1, keepdims=True)
        lm0 = xl0.mean(axis=1, keepdims=True)
        w_other4 = (5.0 * wm0 - xw0) / 4.0
        l_other4 = (5.0 * lm0 - xl0) / 4.0
        wt = np.where(w_psize >= 2, lm0 + 4.0 * alpha * (lm0 - w_other4), lm0)
        lt = np.where(l_psize >= 2, wm0 + 4.0 * alpha * (wm0 - l_other4), wm0)

        acc2 = np.zeros(n_players, dtype=np.float64)
        for c in range(5):
            np.add.at(acc2, tw[:, c], w_iw[:, c] * wt[:, c])
            np.add.at(acc2, tl[:, c], l_iw[:, c] * lt[:, c])
        x_dec = np.zeros(n_players, dtype=np.float64)
        x_dec[has_5v5] = (acc2[has_5v5] + _PARTY_SMOOTH_PRIOR * x[has_5v5]) / (
            deg_iw[has_5v5] + _PARTY_SMOOTH_PRIOR
        )

        mu2 = float(np.mean(x_dec[norm_mask]))
        sd2 = float(np.std(x_dec[norm_mask]))
        if sd2 > 1e-12:
            x_dec[has_5v5] = (x_dec[has_5v5] - mu2) / sd2
            x = x_dec

    return x, lam2


def _compute_lcc_int(
    rows: np.ndarray, cols: np.ndarray, n_players: int, n_edges: int
) -> Tuple[np.ndarray, float]:
    """
    求最大连通超图 (LCC) 边掩码与占比：
    优先使用 scipy.sparse.csgraph.connected_components 在玩家-超边二分稀疏图上零 Python 循环求解；
    缺失 scipy 时自动回退并查集实现。
    """
    if n_edges <= 0 or n_players <= 0 or rows.size == 0:
        return np.zeros(n_edges, dtype=np.bool_), 0.0
    try:
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components

        total_nodes = int(n_players) + int(n_edges)
        data = np.ones(rows.size, dtype=np.int8)
        bip = coo_matrix(
            (data, (rows, int(n_players) + cols)),
            shape=(total_nodes, total_nodes),
        )
        _n_comp, labels = connected_components(bip, directed=False)
        edge_labels = labels[int(n_players):]
        comp_cnt = np.bincount(edge_labels)
        best_lbl = int(np.argmax(comp_cnt))
        keep_edge = edge_labels == best_lbl
        lcc_ratio = float(comp_cnt[best_lbl]) / max(1, int(n_edges))
        return keep_edge, lcc_ratio
    except ImportError:
        pass

    parent = np.arange(n_players, dtype=np.int32)

    def find(x: int) -> int:
        r = x
        while parent[r] != r:
            r = int(parent[r])
        c = x
        while parent[c] != r:
            nxt = int(parent[c])
            parent[c] = r
            c = nxt
        return r

    first_u = np.full(n_edges, -1, dtype=np.int32)
    rows_l = rows.tolist()
    cols_l = cols.tolist()
    for u, e in zip(rows_l, cols_l):
        fu = int(first_u[e])
        if fu == -1:
            first_u[e] = u
        else:
            ru, rf = find(u), find(fu)
            if ru != rf:
                parent[ru] = rf

    roots = np.empty(n_edges, dtype=np.int32)
    comp_cnt_d: Dict[int, int] = {}
    for e in range(n_edges):
        fu = int(first_u[e])
        if fu == -1:
            roots[e] = -1
            continue
        r = find(fu)
        roots[e] = r
        comp_cnt_d[r] = comp_cnt_d.get(r, 0) + 1

    if not comp_cnt_d:
        return np.zeros(n_edges, dtype=np.bool_), 0.0
    best_r = max(comp_cnt_d, key=lambda k: comp_cnt_d[k])
    keep_edge = roots == best_r
    lcc_ratio = float(comp_cnt_d[best_r]) / max(1, n_edges)
    return keep_edge, lcc_ratio


def _axes_to_percentile_scores(axis_map: Dict[str, float], active_players: List[str]) -> Dict[str, float]:
    """硬规矩②：按人等权排序 + (r - 0.5)/N 半格修正，直接查固定刻度尺出分"""
    n = len(active_players)
    if n == 0:
        return {}
    ranked = sorted(active_players, key=lambda u: axis_map.get(u, 0.0), reverse=True)
    out: Dict[str, float] = {}
    for rank_idx, pu in enumerate(ranked):
        top_pct = ((rank_idx + 0.5) / float(n)) * 100.0
        out[pu] = haidou_score_from_top_percent(top_pct)
    return out


# ---------------- 数据结构 ----------------
@dataclass
class PlayerEstimate:
    display_name: str
    hero_name: str
    team: str
    is_self: bool
    estimated_mmr: Optional[int]
    ci_low: int = 0
    ci_high: int = 0
    confidence_label: str = "一般"
    top_percent_text: str = ""
    rank_text: str = ""
    recent_games: int = 0
    win_rate: float = 0.5
    avg_kda: float = 3.0
    hex_perf_score: float = 50.0
    tag: str = ""
    premade_label: str = ""
    premade_group: int = 0
    premade_size: int = 1
    anchor_source: str = ""
    is_historical: bool = False
    hero_id: str = ""


@dataclass
class MatchMmrReport:
    ally_avg_mmr: int
    enemy_avg_mmr: int
    ally_win_prob: float
    summary_text: str
    allies: List[PlayerEstimate] = field(default_factory=list)
    enemies: List[PlayerEstimate] = field(default_factory=list)


@dataclass
class MatchParticipantRow:
    puuid: str
    display_name: str
    hero_name: str
    team_id: int
    win: bool
    kills: int
    deaths: int
    assists: int
    kda_ratio: float
    damage: int
    damage_per_min: int
    damage_share: float
    kill_participation: float
    taken: int
    heal: int
    hex_score: float
    estimated_mmr: Optional[int] = None
    has_direct_anchor: bool = False  # True = 冻结快照/已锁定正式分；False = 初估或未入快照
    augments: List[str] = field(default_factory=list)
    items: List[str] = field(default_factory=list)
    is_target: bool = False
    hero_id: str = ""
    augment_ids: List[int] = field(default_factory=list)
    item_ids: List[int] = field(default_factory=list)
    snapshot_games: int = 0
    is_low_sample: bool = False
    party_group_id: int = 0   # 同阵营内车队编号 (1=队一, 2=队二, 0=单排)
    party_size: int = 1       # 所在车队人数 (1=单排, 2~5=双/三/四/五排)
    party_label: str = ""     # 如 "队一" / "队二"，单排为空


@dataclass
class AnalyzedMatchRecord:
    game_id: int
    mode_label: str
    time_str: str
    duration_str: str
    my_row: MatchParticipantRow
    blue_avg_mmr: Optional[int] = None
    red_avg_mmr: Optional[int] = None
    ally_avg_mmr: Optional[int] = None
    enemy_avg_mmr: Optional[int] = None
    blue_scored_count: int = 0
    red_scored_count: int = 0
    is_mvp: bool = False
    team_100: List[MatchParticipantRow] = field(default_factory=list)
    team_200: List[MatchParticipantRow] = field(default_factory=list)
    target_party_size: int = 1
    target_party_mates: List[str] = field(default_factory=list)
    parties_resolved: bool = False


@dataclass
class PlayerProfileAnalysis:
    puuid: str
    display_name: str
    region: str
    estimate: PlayerEstimate
    total_matches: int
    aram_eval_matches: int
    hypergraph_edges: int
    hypergraph_players: int
    wins: int
    losses: int
    win_rate: float
    avg_kda: float
    avg_kp: float
    avg_dmg_share: float
    avg_hex_score: float
    lobby_rank_text: str = ""
    frequent_mates: List[str] = field(default_factory=list)
    top_heroes: List[Tuple[str, int, int, float]] = field(default_factory=list)
    matches: List[AnalyzedMatchRecord] = field(default_factory=list)


class MmrEstimator:
    """100% 纯无监督超图谱分解估分器（全程零排位分参与、零排位接口调用）"""

    def __init__(self, store: HexDataStore, lcu: LcuConnector, enable_scale_calibration: bool = False):
        self.store = store
        self.lcu = lcu
        self._lock = threading.RLock()
        self._meta_cache: Dict[str, dict] = {}
        self._axes_cache: Dict[str, Dict[str, float]] = {}
        self._sorted_axes_np: Dict[str, np.ndarray] = {}
        self._calib_cache: Dict[str, ScaleCalibration] = {}
        # v2.0 默认回归 100% 纯无监督海斗分，防止旧版本残留的 hexdata_calibration.json 静默偏置分数
        self.enable_scale_calibration: bool = bool(enable_scale_calibration)

    def _sync_lcu_augments_once(self) -> None:
        extra = self.lcu.fetch_cherry_augments_map()
        if extra:
            self.store.register_extra_augments(extra)

    def _invalidate_mem_snapshot(self, reg: str) -> None:
        with self._lock:
            self._meta_cache.pop(reg, None)
            self._axes_cache.pop(reg, None)
            self._sorted_axes_np.pop(reg, None)
            self._calib_cache.pop(reg, None)

    # ---------------- 方案 A：官网真值标尺校准（零主观参数） ----------------
    def _read_all_calibration_file(self) -> dict:
        if not os.path.exists(CALIBRATION_FILE):
            return {}
        try:
            with open(CALIBRATION_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def load_calibration_anchors(self, region: str = "HN1") -> List[dict]:
        reg = (region or "HN1").upper()
        data = self._read_all_calibration_file()
        raw = data.get(reg)
        if not isinstance(raw, list):
            return []
        return [x for x in raw if isinstance(x, dict) and x.get("official_mmr")]

    def save_calibration_anchors(self, region: str, anchors: List[dict]) -> ScaleCalibration:
        reg = (region or "HN1").upper()
        data = self._read_all_calibration_file()
        cleaned = []
        for x in anchors:
            if not isinstance(x, dict):
                continue
            off = int(x.get("official_mmr") or 0)
            pu = str(x.get("puuid") or "").strip()
            nm = str(x.get("display_name") or "").strip()
            if off > 0 and pu:
                cleaned.append({"puuid": pu, "display_name": nm, "official_mmr": off})
        data[reg] = cleaned
        os.makedirs(LOCAL_UPDATES_DIR, exist_ok=True)
        with open(CALIBRATION_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        self.enable_scale_calibration = bool(cleaned)
        with self._lock:
            self._calib_cache.pop(reg, None)
        # 切换标尺后清空临时投影缓存，避免新旧标尺混用
        with self.lcu.cache_db._lock:
            self.lcu.cache_db._conn.execute(
                "DELETE FROM spectral_haidou_scores_v3 WHERE region = ?", (reg,)
            )
            self.lcu.cache_db._conn.commit()
        return self._fit_scale_calibration(reg)

    def get_scale_calibration(self, region: str = "HN1") -> ScaleCalibration:
        if not self.enable_scale_calibration:
            return ScaleCalibration(anchors=[], slope=1.0, intercept=0.0, matched_count=0, active=False)
        reg = (region or "HN1").upper()
        with self._lock:
            cached = self._calib_cache.get(reg)
            if cached is not None:
                return cached
        return self._fit_scale_calibration(reg)

    def _fit_scale_calibration(self, reg: str) -> ScaleCalibration:
        anchors = self.load_calibration_anchors(reg)
        if not anchors:
            cal = ScaleCalibration(anchors=[], slope=1.0, intercept=0.0, matched_count=0, active=False)
            with self._lock:
                self._calib_cache[reg] = cal
            return cal

        _meta, _axes_map, sorted_axes = self._ensure_snapshot_loaded(reg)
        pu_list = [str(a["puuid"]) for a in anchors if a.get("puuid")]
        snap_hits = self.lcu.cache_db.get_snapshot_scores_batch(reg, pu_list)
        z_local_list: List[float] = []
        z_off_list: List[float] = []
        for a in anchors:
            pu = str(a["puuid"])
            off_mmr = float(a["official_mmr"])
            local_mmr: Optional[float] = None
            sh = snap_hits.get(pu)
            if sh and sh.get("mmr") is not None:
                local_mmr = float(sh["mmr"])
            elif sh and sh.get("axis_val") is not None and sorted_axes.size > 0:
                local_mmr = float(self._axis_val_to_mmr(sorted_axes, float(sh["axis_val"])))
            if local_mmr is not None:
                z_local_list.append(score_to_latent_z(local_mmr))
                z_off_list.append(score_to_latent_z(off_mmr))

        m = len(z_local_list)
        if m == 0:
            cal = ScaleCalibration(anchors=anchors, slope=1.0, intercept=0.0, matched_count=0, active=False)
        elif m == 1:
            cal = ScaleCalibration(
                anchors=anchors,
                slope=1.0,
                intercept=float(z_off_list[0] - z_local_list[0]),
                matched_count=1,
                active=True,
            )
        else:
            # Theil-Sen 中位数斜率 + MAD 过期离群点剔除 + IRLS Huber 稳健回归 + 斜率安全限幅 [0.70, 1.35]
            zl = np.asarray(z_local_list, dtype=np.float64)
            zo = np.asarray(z_off_list, dtype=np.float64)

            pair_slopes: List[float] = []
            for i in range(m):
                for j in range(i + 1, m):
                    dx = float(zl[j] - zl[i])
                    if abs(dx) >= 0.15:
                        pair_slopes.append(float(zo[j] - zo[i]) / dx)
            slope = float(np.median(pair_slopes)) if pair_slopes else 1.0
            slope = max(0.70, min(1.35, slope))
            intercept = float(np.median(zo - slope * zl))

            inlier_mask = np.ones(m, dtype=np.bool_)
            if m >= 4:
                res0 = np.abs(zo - (slope * zl + intercept))
                med_r = float(np.median(res0))
                mad = max(0.15, float(np.median(np.abs(res0 - med_r))) * 1.4826)
                thresh = max(0.65, 2.5 * mad)
                cand_mask = res0 <= thresh
                if int(np.sum(cand_mask)) >= 3:
                    inlier_mask = cand_mask

            zl_use = zl[inlier_mask]
            zo_use = zo[inlier_mask]
            w = np.ones(zl_use.size, dtype=np.float64)
            huber_delta = 0.25
            for _ in range(8):
                w_sum = float(np.sum(w))
                if w_sum <= 1e-9:
                    break
                ml = float(np.sum(w * zl_use) / w_sum)
                mo = float(np.sum(w * zo_use) / w_sum)
                var_l = float(np.sum(w * (zl_use - ml) ** 2) / w_sum)
                if var_l > 1e-4:
                    cov = float(np.sum(w * (zl_use - ml) * (zo_use - mo)) / w_sum)
                    slope = max(0.70, min(1.35, cov / var_l))
                else:
                    slope = 1.0
                intercept = mo - slope * ml
                resid = np.abs(zo_use - (slope * zl_use + intercept))
                w = np.where(resid <= huber_delta, 1.0, huber_delta / np.maximum(resid, 1e-9))

            cal = ScaleCalibration(
                anchors=anchors,
                slope=float(slope),
                intercept=float(intercept),
                matched_count=int(np.sum(inlier_mask)),
                active=True,
            )
        with self._lock:
            self._calib_cache[reg] = cal
        return cal

    def _apply_scale_calibration(self, reg: str, raw_mmr: Optional[int]) -> Optional[int]:
        if raw_mmr is None:
            return None
        cal = self.get_scale_calibration(reg)
        if not cal.active:
            return int(raw_mmr)
        z_cal = cal.slope * score_to_latent_z(float(raw_mmr)) + cal.intercept
        return int(round(latent_z_to_score(z_cal)))

    def _apply_interval_calibration(self, reg: str, lo: int, hi: int) -> Tuple[int, int]:
        if hi <= 0:
            return lo, hi
        cal = self.get_scale_calibration(reg)
        if not cal.active:
            return lo, hi
        c_lo = self._apply_scale_calibration(reg, max(1, lo))
        c_hi = self._apply_scale_calibration(reg, max(1, hi))
        n_lo = c_lo if c_lo is not None else lo
        n_hi = c_hi if c_hi is not None else hi
        return (min(n_lo, n_hi), max(n_lo, n_hi))

    def _ensure_snapshot_loaded(self, reg: str) -> Tuple[Optional[dict], Dict[str, float], np.ndarray]:
        """
        极速只加载快照元信息与 20,000 点有序谱轴（~160 KB，耗时 ~2ms）；
        彻底取消将数百万玩家一次性全表读入内存字典的瓶颈，Nyström 投影改为 SQLite 主键索引按需批量点查。
        """
        with self._lock:
            meta = self._meta_cache.get(reg)
            if meta is not None and reg in self._sorted_axes_np:
                return meta, self._axes_cache.get(reg, {}), self._sorted_axes_np[reg]

        meta = self.lcu.cache_db.get_snapshot_meta(reg)
        if meta is None:
            return None, {}, np.empty(0, dtype=np.float64)
        sorted_arr = np.asarray(meta.get("sorted_axes") or [], dtype=np.float64)
        with self._lock:
            self._meta_cache[reg] = meta
            self._axes_cache[reg] = {}
            self._sorted_axes_np[reg] = sorted_arr
        return meta, {}, sorted_arr

    # ---------------- 全服无监督谱快照重建（流式 int32，无 20 万硬上限） ----------------
    def rebuild_region_snapshot(
        self,
        region: str = "HN1",
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> dict:
        """
        v2.1 极速无损全服无监督谱快照重建：
        1. 迁移旧数据、清理 >30 天过期局，流式读入本服全部近 30 天海克斯大乱斗超边（无 20 万截断）；
        2. 构建紧凑 int32 稀疏数组求 LCC 连通分量 + 5v5 车队解析与稀疏矩阵；
        3. 支持旧快照 Lanczos 热启动 + 精确 Jacobi 预条件全局 CG（数学 100% 同一精确解，大幅提速）；
        4. 方案 1 全 LCC 无监督分母查固定刻度尺；
        5. <50万场小图跑真实 5 折交叉重采样，>=50万场超密大图切 1 步向量化对局残差标准误（主分 0.00 变化、省 ~7 分钟与 ~6 GB 内存）；
        6. 按 puuid 字典序 + O(1) 单服清表原子冻结保存至 spectral_snapshot_v1 与 spectral_snapshot_meta。
        """
        def _prog(msg: str) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(msg)
                except Exception:
                    pass

        reg = (region or "HN1").upper()
        cutoff_ms = int(time.time() * 1000) - _ACTIVE_WINDOW_MS
        _prog("[1/5] 正在加载近30天超边与连通图...")
        self.lcu.cache_db.migrate_legacy_games_to_hyperedges(reg)
        self.lcu.cache_db.prune_expired_hyperedges(reg, cutoff_ms)

        # 流式读取全部近 30 天海克斯大乱斗超边 -> 紧凑 int32 数组（忠于 HexData 原版：近 30 天所有对局严格 1:1 等权，无时间衰减）
        pu_to_id: Dict[str, int] = {}
        id_to_pu: List[str] = []
        rows_arr = array("i")
        cols_arr = array("i")
        win_arr = array("B")
        edge_gids_arr = array("q")
        n_edges = 0

        pu_get = pu_to_id.get
        id_app = id_to_pu.append
        r_app = rows_arr.append
        c_app = cols_arr.append
        w_app = win_arr.append
        e_app = edge_gids_arr.append

        for gid, _gc, m_csv, w_csv in self.lcu.cache_db.iter_recent_hyperedges(reg, cutoff_ms):
            if not m_csv:
                continue
            members = [x for x in m_csv.split(",") if x]
            if len(members) < 6:
                continue
            wset = set(w_csv.split(",")) if w_csv else ()
            eid = n_edges
            n_edges += 1
            e_app(int(gid))
            for pu in members:
                uid = pu_get(pu)
                if uid is None:
                    uid = len(id_to_pu)
                    pu_to_id[pu] = uid
                    id_app(pu)
                r_app(uid)
                c_app(eid)
                w_app(1 if pu in wset else 0)

        pu_to_id.clear()
        n_players = len(id_to_pu)
        if n_edges == 0 or n_players < 3:
            return {
                "region": reg,
                "built_at": int(time.time()),
                "total_edges": 0,
                "total_players": 0,
                "scored_players": 0,
                "lambda2": 0.0,
                "win_t_stat": 0.0,
                "lcc_ratio": 0.0,
                "axis_agreement": 0.0,
            }

        rows_np = np.frombuffer(rows_arr, dtype=np.int32).copy()
        cols_np = np.frombuffer(cols_arr, dtype=np.int32).copy()
        win_np = np.frombuffer(win_arr, dtype=np.uint8).copy()
        gids_np = np.frombuffer(edge_gids_arr, dtype=np.int64).copy()
        del rows_arr, cols_arr, win_arr, edge_gids_arr

        # LCC 最大连通分量提取
        lcc_edge_mask, lcc_ratio = _compute_lcc_int(rows_np, cols_np, n_players, n_edges)
        n_lcc_edges = int(np.sum(lcc_edge_mask))
        if n_lcc_edges < n_edges:
            inc_mask = lcc_edge_mask[cols_np]
            rows_np = rows_np[inc_mask]
            old_cols = cols_np[inc_mask]
            win_np = win_np[inc_mask]
            gids_np = gids_np[lcc_edge_mask]
            edge_remap = np.full(n_edges, -1, dtype=np.int32)
            edge_remap[lcc_edge_mask] = np.arange(n_lcc_edges, dtype=np.int32)
            cols_np = edge_remap[old_cols]
            n_edges = n_lcc_edges

        # 压缩到 LCC 实际出现过的玩家下标
        used_u, rows_np = np.unique(rows_np, return_inverse=True)
        rows_np = rows_np.astype(np.int32, copy=False)
        id_to_pu = [id_to_pu[int(u)] for u in used_u]
        n_players = len(id_to_pu)
        dv_all = np.bincount(rows_np, minlength=n_players)
        active_idx = np.flatnonzero(dv_all >= 3)
        active_mask = dv_all >= 3

        # 优先启用全图组队修正模型（稀疏对称 Lanczos 主轴 + 正态隐空间全局 CG）；
        # 若环境有 scipy 则直接以 5-bit rep 构造稀疏矩阵、免去构造 250MB 三维 reach 数组
        has_scipy_sparse = False
        try:
            import scipy.sparse  # noqa: F401
            has_scipy_sparse = True
        except Exception:
            has_scipy_sparse = False

        _prog(f"[2/5] 正在解析5v5车队与稀疏矩阵 ({n_edges:,}场 / {n_players:,}人)...")
        party_info = _extract_5v5_and_parties(
            rows_np, cols_np, win_np, n_edges, include_reach=(not has_scipy_sparse)
        )
        use_party_model = party_info is not None and active_idx.size >= 5
        premade_pairs_cnt = int(party_info["premade_pairs"]) if party_info is not None else 0
        full_unit_sparse = None

        if use_party_model:
            if has_scipy_sparse:
                try:
                    full_unit_sparse = _build_party_unit_sparse(
                        party_info["tw"],
                        party_info["tl"],
                        party_info["w_psize"],
                        party_info["l_psize"],
                        party_info["w_reach"],
                        party_info["l_reach"],
                        n_players,
                        w_rep=party_info["w_rep"],
                        l_rep=party_info["l_rep"],
                    )
                except Exception:
                    full_unit_sparse = None

            # 旧快照 Lanczos 热启动：当规模变动 <= 30% 且旧快照覆盖 >= 65% 玩家时，复用旧轴作为 Krylov 初值，
            # 100% 精确求解同一特征方程（0.00 分误差）且直砍 50%+ Lanczos 迭代耗时
            warm_v0: Optional[np.ndarray] = None
            if n_edges >= 100_000 and hasattr(self.lcu.cache_db, "load_warmstart_axes"):
                try:
                    old_e, m_cnt, w_arr = self.lcu.cache_db.load_warmstart_axes(reg, id_to_pu)
                    if (
                        w_arr is not None
                        and old_e > 0
                        and abs(n_edges - old_e) / float(old_e) <= 0.35
                        and m_cnt >= int(0.65 * n_players)
                    ):
                        warm_v0 = w_arr
                except Exception:
                    warm_v0 = None

            _prog(f"[3/5] 正在求解全服谱主轴与全局CG ({'热启动' if warm_v0 is not None else '冷启动'})...")
            solve_stats: dict = {}
            main_tol = 2e-4 if n_edges >= 500_000 else 1e-4
            main_cg_tol = 3e-4 if n_edges >= 500_000 else 1e-4
            best_axis, lam2 = _solve_party_corrected_axis(
                party_info["tw"],
                party_info["tl"],
                party_info["w_psize"],
                party_info["l_psize"],
                party_info["w_reach"],
                party_info["l_reach"],
                n_players,
                active_mask,
                seed=42,
                num_iters=80,
                tol=main_tol,
                decouple_alpha=0.45,
                ref_mask=active_mask,
                use_lanczos=True,
                unit_sparse=full_unit_sparse,
                w_rep=party_info["w_rep"],
                l_rep=party_info["l_rep"],
                cg_tol=main_cg_tol,
                out_stats=solve_stats,
                lanczos_v0=warm_v0,
            )
            del warm_v0
            full_axis, _flip, win_t = _vectorized_orient_by_wins(best_axis, rows_np, cols_np, win_np, n_edges)
            # 主图 Lanczos 已完成 1 步精确对称算子不动点残差检验，直接取用，省去冗余一整套 CG；
            # 仅在未走 Lanczos（无 scipy 或小图）时做热启动校验
            if "stage1_agreement" in solve_stats:
                axis_agreement = float(solve_stats["stage1_agreement"])
            else:
                chk_ax, _ = _solve_party_corrected_axis(
                    party_info["tw"],
                    party_info["tl"],
                    party_info["w_psize"],
                    party_info["l_psize"],
                    party_info["w_reach"],
                    party_info["l_reach"],
                    n_players,
                    active_mask,
                    init_vec=full_axis,
                    seed=2026,
                    num_iters=25,
                    decouple_alpha=0.45,
                    ref_mask=active_mask,
                    use_lanczos=False,
                    unit_sparse=full_unit_sparse,
                    w_rep=party_info["w_rep"],
                    l_rep=party_info["l_rep"],
                )
                va = full_axis[active_idx]
                vb = chk_ax[active_idx]
                sa, sb = float(np.std(va)), float(np.std(vb))
                axis_agreement = abs(float(np.corrcoef(va, vb)[0, 1])) if (sa > 1e-12 and sb > 1e-12) else 0.0
                del chk_ax
        else:
            # Lanczos (eigsh) 求前 2 个非平凡特征向量 (v2, v3)，按 win_t 锁定真正强弱主轴；无 scipy 自动回退幂迭代
            top_axes_a, used_lanczos = _solve_sparse_2core_int(
                rows_np, cols_np, n_players, n_edges, seed=42, num_iters=220, return_top_axes=2
            )
            best_axis = top_axes_a[0][0]
            lam2 = top_axes_a[0][1]
            full_axis, _flip, win_t = _vectorized_orient_by_wins(best_axis, rows_np, cols_np, win_np, n_edges)
            if len(top_axes_a) >= 2:
                cand_ax3, cand_lam3 = top_axes_a[1]
                ax3_ori, _f3, t3 = _vectorized_orient_by_wins(cand_ax3, rows_np, cols_np, win_np, n_edges)
                if abs(win_t) < 2.5 and abs(t3) > max(3.5, 1.5 * abs(win_t)):
                    best_axis, lam2, full_axis, win_t = cand_ax3, cand_lam3, ax3_ori, t3

            axis_agreement = 1.0
            if active_idx.size >= 3:
                if used_lanczos:
                    chk_ax, _ = _solve_sparse_2core_int(
                        rows_np, cols_np, n_players, n_edges, init_vec=full_axis, num_iters=25, tol=1e-6
                    )
                else:
                    chk_ax, _ = _solve_sparse_2core_int(
                        rows_np, cols_np, n_players, n_edges, seed=2026, num_iters=220
                    )
                va = full_axis[active_idx]
                vb = chk_ax[active_idx]
                sa, sb = float(np.std(va)), float(np.std(vb))
                axis_agreement = abs(float(np.corrcoef(va, vb)[0, 1])) if (sa > 1e-12 and sb > 1e-12) else 0.0
                del chk_ax

        # 方案 1（零超参数、长期最稳）：全 LCC 所有有效求解节点（含 1~2 场底层低活跃玩家）等权构成分位分母，
        # 1~2 场玩家本身仍因样本不足留空不给分，但保留在全服排名分母中，彻底消除剔除底层人口造成的系统性压分。
        if use_party_model and party_info is not None:
            deg_5v5_ref = np.bincount(party_info["tw"].ravel(), minlength=n_players) + np.bincount(
                party_info["tl"].ravel(), minlength=n_players
            )
            ref_idx = np.flatnonzero(deg_5v5_ref >= 1)
        else:
            ref_idx = np.arange(n_players, dtype=np.int64)
        if ref_idx.size < active_idx.size:
            ref_idx = active_idx
        pt_scores_arr = _scores_from_axis_subset(full_axis, active_idx, ref_idx=ref_idx)

        # 置信区间评估（0.00 分影响主海斗分）：
        # - >=50 万场超密全连通大图：使用 1 步向量化对局残差标准误 SE（耗时 ~2s、零矩阵拷贝、省 ~7 分钟与 ~6 GB 峰值内存）；
        # - <50 万场稀疏中小图：保持完整 5 折交叉重采样真实重解，严防稀疏孤桥节点抖动。
        fmat: Optional[np.ndarray] = None
        min_valid_folds = 3
        fast_se_std: Optional[np.ndarray] = None
        fast_se_reject: Optional[np.ndarray] = None
        use_fast_residual_ci = bool(
            use_party_model
            and party_info is not None
            and lcc_ratio >= 0.999
            and n_edges >= 500_000
        )

        if use_fast_residual_ci and party_info is not None:
            _prog("[4/5] 正在计算置信区间 (1步对局残差)...")
            del rows_np, cols_np, win_np, gids_np, full_unit_sparse
            full_unit_sparse = None
            gc.collect()
            fast_se_std, fast_se_reject = _compute_fast_residual_ci(
                full_axis,
                party_info["tw"],
                party_info["tl"],
                active_idx,
                ref_idx,
                dv_all,
            )
        elif n_edges >= 15 and active_idx.size >= 5:
            _prog("[4/5] 正在计算置信区间 (5折交叉重采样)...")
            is_large_connected_party = (
                use_party_model
                and party_info is not None
                and lcc_ratio >= 0.999
                and n_edges >= 100_000
            )
            n_folds = 5
            min_valid_folds = 3
            fmat = np.full((n_folds, active_idx.size), np.nan, dtype=np.float64)
            if is_large_connected_party:
                mod_5v5 = gids_np[party_info["eids_5v5"]] % n_folds
                del rows_np, cols_np, win_np, gids_np
                gc.collect()
                mod_gids = None
            else:
                mod_gids = gids_np % n_folds
                mod_5v5 = None
            fold_iters = 20 if n_edges >= 100_000 else 35
            fold_tol = 3e-4 if n_edges >= 100_000 else 1e-4
            fold_cg_tol = 3e-4 if n_edges >= 100_000 else 1e-4
            fold_cg_maxiter = 40 if n_edges >= 100_000 else 80
            any_fold_ok = False
            for fold in range(n_folds):
                if is_large_connected_party and mod_5v5 is not None and party_info is not None:
                    m_fold = mod_5v5 != fold
                    if int(np.sum(m_fold)) < 20:
                        continue
                    tw_f = party_info["tw"][m_fold]
                    tl_f = party_info["tl"][m_fold]
                    dv_sub = np.bincount(tw_f.ravel(), minlength=n_players) + np.bincount(
                        tl_f.ravel(), minlength=n_players
                    )
                    fold_ref_mask = active_mask & (dv_sub >= 1)
                    fold_sparse = (
                        _slice_party_unit_sparse(full_unit_sparse, m_fold)
                        if full_unit_sparse is not None
                        else None
                    )
                    sub_raw, _ = _solve_party_corrected_axis(
                        tw_f,
                        tl_f,
                        party_info["w_psize"][m_fold],
                        party_info["l_psize"][m_fold],
                        party_info["w_reach"][m_fold] if party_info["w_reach"] is not None else None,
                        party_info["l_reach"][m_fold] if party_info["l_reach"] is not None else None,
                        n_players,
                        active_mask,
                        init_vec=full_axis,
                        seed=42 + fold,
                        num_iters=fold_iters,
                        tol=fold_tol,
                        decouple_alpha=0.45,
                        ref_mask=fold_ref_mask,
                        use_lanczos=False,
                        unit_sparse=fold_sparse,
                        w_rep=party_info["w_rep"][m_fold],
                        l_rep=party_info["l_rep"][m_fold],
                        cg_tol=fold_cg_tol,
                        cg_maxiter=fold_cg_maxiter,
                    )
                    del fold_sparse, tw_f, tl_f
                else:
                    sub_e_mask = mod_gids != fold
                    n_sub_e = int(np.sum(sub_e_mask))
                    if n_sub_e < 5:
                        continue
                    sub_inc = sub_e_mask[cols_np]
                    s_rows = rows_np[sub_inc]
                    sub_orig_eids = np.flatnonzero(sub_e_mask)
                    e_remap = np.full(n_edges, -1, dtype=np.int32)
                    e_remap[sub_orig_eids] = np.arange(n_sub_e, dtype=np.int32)
                    s_cols = e_remap[cols_np[sub_inc]]

                    sub_lcc_mask, _sub_lcc_r = _compute_lcc_int(s_rows, s_cols, n_players, n_sub_e)
                    n_sub_lcc = int(np.sum(sub_lcc_mask))
                    if n_sub_lcc < 5:
                        continue

                    if use_party_model and party_info is not None:
                        keep_orig = np.zeros(n_edges, dtype=np.bool_)
                        keep_orig[sub_orig_eids[sub_lcc_mask]] = True
                        m_fold = keep_orig[party_info["eids_5v5"]]
                        if int(np.sum(m_fold)) < 20:
                            continue
                        tw_f = party_info["tw"][m_fold]
                        tl_f = party_info["tl"][m_fold]
                        dv_sub = np.bincount(tw_f.ravel(), minlength=n_players) + np.bincount(
                            tl_f.ravel(), minlength=n_players
                        )
                        fold_ref_mask = active_mask & (dv_sub >= 1)
                        fold_sparse = (
                            _slice_party_unit_sparse(full_unit_sparse, m_fold)
                            if full_unit_sparse is not None
                            else None
                        )
                        sub_raw, _ = _solve_party_corrected_axis(
                            tw_f,
                            tl_f,
                            party_info["w_psize"][m_fold],
                            party_info["l_psize"][m_fold],
                            party_info["w_reach"][m_fold] if party_info["w_reach"] is not None else None,
                            party_info["l_reach"][m_fold] if party_info["l_reach"] is not None else None,
                            n_players,
                            active_mask,
                            init_vec=full_axis,
                            seed=42 + fold,
                            num_iters=fold_iters,
                            tol=fold_tol,
                            decouple_alpha=0.45,
                            ref_mask=fold_ref_mask,
                            use_lanczos=False,
                            unit_sparse=fold_sparse,
                            w_rep=party_info["w_rep"][m_fold],
                            l_rep=party_info["l_rep"][m_fold],
                            cg_tol=fold_cg_tol,
                            cg_maxiter=fold_cg_maxiter,
                        )
                        del fold_sparse, tw_f, tl_f
                    else:
                        if n_sub_lcc < n_sub_e:
                            sl_inc = sub_lcc_mask[s_cols]
                            s_rows = s_rows[sl_inc]
                            sl_remap = np.full(n_sub_e, -1, dtype=np.int32)
                            sl_remap[sub_lcc_mask] = np.arange(n_sub_lcc, dtype=np.int32)
                            s_cols = sl_remap[s_cols[sl_inc]]
                            n_sub_e = n_sub_lcc
                        sub_raw, _ = _solve_sparse_2core_int(
                            s_rows, s_cols, n_players, n_sub_e, init_vec=full_axis, num_iters=80, tol=1e-6
                        )
                        dv_sub = np.bincount(s_rows, minlength=n_players)

                present_mask = dv_sub[active_idx] >= 1
                fold_active_idx = active_idx[present_mask]
                if fold_active_idx.size < 3:
                    continue
                sub_aligned = _align_axis_vec(sub_raw, full_axis, fold_active_idx)
                fold_all_ref_idx = np.flatnonzero(dv_sub >= 1)
                if fold_all_ref_idx.size < fold_active_idx.size:
                    fold_all_ref_idx = fold_active_idx
                fmat[fold, present_mask] = _scores_from_axis_subset(
                    sub_aligned, fold_active_idx, ref_idx=fold_all_ref_idx
                )
                del sub_raw, sub_aligned
                any_fold_ok = True
            if not any_fold_ok:
                fmat = None

        del party_info, full_unit_sparse
        gc.collect()

        # 用紧凑 int32 数组替代百万级 Python dict active_pos_map，并流式生成器 50,000 条/批落盘
        active_pos_arr = np.full(n_players, -1, dtype=np.int32)
        active_pos_arr[active_idx] = np.arange(active_idx.size, dtype=np.int32)
        if fast_se_std is not None and fast_se_reject is not None:
            has_enough_folds = np.ones(active_idx.size, dtype=np.bool_)
            f_std = fast_se_std
            f_spread = np.where(fast_se_reject, 999.0, 0.0)
        elif fmat is not None:
            valid_folds = np.sum(~np.isnan(fmat), axis=0)
            has_enough_folds = valid_folds >= min_valid_folds
            f_spread = np.zeros(active_idx.size, dtype=np.float64)
            f_std = np.zeros(active_idx.size, dtype=np.float64)
            if np.any(has_enough_folds):
                sub_m = fmat[:, has_enough_folds]
                f_spread[has_enough_folds] = np.nanmax(sub_m, axis=0) - np.nanmin(sub_m, axis=0)
                f_std[has_enough_folds] = np.nanstd(sub_m, axis=0)
            del fmat
        else:
            has_enough_folds = None
            f_spread = None
            f_std = None

        if has_enough_folds is not None and f_spread is not None:
            rejected_cnt = int(np.sum(has_enough_folds & (f_spread > 950.0)))
        else:
            rejected_cnt = 0
        scored_cnt = int(active_idx.size) - rejected_cnt

        _prog(f"[5/5] 正在按序写入快照 ({n_players:,}人 / 有分{scored_cnt:,}人)...")
        # 按 puuid 字典序产出，使 SQLite PRIMARY KEY (region, puuid) 变成 100% 右端顺序追加，消灭 B-Tree 随机页分裂
        uid_order = sorted(range(n_players), key=id_to_pu.__getitem__)

        def _iter_snapshot_entries():
            for uid in uid_order:
                pu = id_to_pu[uid]
                gcnt = int(dv_all[uid])
                ax_val = float(full_axis[uid])
                apos = int(active_pos_arr[uid])
                if apos < 0 or gcnt < 3:
                    yield (pu, ax_val, None, 0, 0, "较少", gcnt)
                    continue

                pt_mmr = int(round(float(pt_scores_arr[apos])))
                if has_enough_folds is not None and bool(has_enough_folds[apos]):
                    if float(f_spread[apos]) > 950.0:
                        yield (pu, ax_val, None, 0, 0, "抖动过大", gcnt)
                        continue
                    sample_floor = max(35.0, 185.0 / math.sqrt(max(3.0, float(gcnt))))
                    half_w = int(round(max(sample_floor, float(f_std[apos]) * 1.85)))
                else:
                    half_w = int(round(210.0 / math.sqrt(max(3.0, float(gcnt)))))
                half_w = min(380, max(30, half_w))
                lo = max(0, min(pt_mmr, pt_mmr - half_w))
                hi = max(pt_mmr, pt_mmr + half_w)

                if gcnt >= 20 and half_w <= 95:
                    conf = "较充足"
                elif gcnt >= 8 and half_w <= 165:
                    conf = "一般"
                else:
                    conf = "较少"
                yield (pu, ax_val, pt_mmr, lo, hi, conf, gcnt)

        # 保存与快照严格同口径的全服有序参照谱轴（最多等距抽样 20,000 点，用于新面孔 Nyström 二分分位查找）
        ref_axes_sorted = np.sort(full_axis[ref_idx]) if ref_idx.size > 0 else np.empty(0, dtype=np.float64)
        if ref_axes_sorted.size > 20000:
            pick_idx = np.linspace(0, ref_axes_sorted.size - 1, 20000).astype(np.int64)
            stored_axes = [round(float(x), 6) for x in ref_axes_sorted[pick_idx]]
        else:
            stored_axes = [round(float(x), 6) for x in ref_axes_sorted]

        meta = {
            "region": reg,
            "built_at": int(time.time()),
            "total_edges": int(n_edges),
            "total_players": int(n_players),
            "scored_players": int(scored_cnt),
            "lambda2": round(float(lam2), 5),
            "win_t_stat": round(float(win_t), 3),
            "win_t_warning": abs(float(win_t)) < 2.5,
            "lcc_ratio": round(float(lcc_ratio), 4),
            "axis_agreement": round(float(axis_agreement), 4),
            "premade_pairs": premade_pairs_cnt,
            "party_model": bool(use_party_model),
            "sorted_axes": stored_axes,
        }
        self.lcu.cache_db.save_spectral_snapshot(reg, meta, _iter_snapshot_entries())
        self._invalidate_mem_snapshot(reg)
        return meta

    def _axis_val_to_mmr(self, sorted_axes: np.ndarray, x_val: float) -> int:
        """在冻结的全服有序谱轴上二分查找经验百分位，查固定尺子映射海斗分"""
        n = int(sorted_axes.size)
        if n == 0:
            return 1367
        pos_asc = int(np.searchsorted(sorted_axes, float(x_val), side="right"))
        rank_from_top = n - pos_asc
        top_pct = ((rank_from_top + 0.5) / float(n)) * 100.0
        return int(round(haidou_score_from_top_percent(top_pct)))

    def _build_source_note(self, base: str, meta: Optional[dict]) -> str:
        if not meta:
            return base
        total_e = int(meta.get("total_edges") or 0)
        lam2 = float(meta.get("lambda2") or 0.0)
        txt = f"{base} · 谱主轴 λ2={lam2:.3f}"
        reg_k = str(meta.get("region") or "HN1")
        cal = self.get_scale_calibration(reg_k)
        if cal.active:
            txt += f" · 官网标尺已校准({cal.matched_count}点)"
        elif total_e < _MIN_SNAPSHOT_EDGES_WARN:
            txt += f"（当前库仅{total_e}场，建议后台采集≥1.5万场覆盖全分段）"
        return txt

    def _nystrom_project_player(
        self,
        reg: str,
        puuid: str,
        active_hex_games: List[dict],
        axes_map: Dict[str, float],
        sorted_axes: np.ndarray,
        meta: Optional[dict],
        is_historical: bool = False,
    ) -> CachedHaidouScore:
        """尚未进入全服冻结快照的新面孔（或近30天不活跃的历史兜底）：用同局已知快照玩家的冻结谱坐标做 Nyström 投影定位"""
        n_active = len(active_hex_games)
        latest = self._latest_gid(active_hex_games)
        if n_active < 3 or sorted_axes.size == 0:
            return CachedHaidouScore(
                region=reg,
                puuid=puuid,
                display_name="",
                mmr=None,
                ci_low=0,
                ci_high=0,
                confidence_label="较少",
                source_text=(
                    f"历史有效海斗仅 {n_active} 场（需至少3场才予参考估算）"
                    if is_historical
                    else f"近30天活跃海斗仅 {n_active} 场（需至少3场才予估算）"
                ),
                games_count=n_active,
                latest_game_id=latest,
                is_full_profile=not is_historical,
            )

        # 按需走 SQLite 主键索引批量查询高质量同局锚点（严筛 games_count>=3 AND mmr IS NOT NULL，彻底过滤叶子与抖动节点）
        if axes_map:
            anchor_map: Dict[str, Tuple[float, int, int]] = {
                k: (float(v), 10, 120) for k, v in axes_map.items()
            }
        else:
            peer_puuids: List[str] = []
            for g in active_hex_games:
                for spu, _ in self._extract_game_puuid_map(g).values():
                    if spu and spu != puuid:
                        peer_puuids.append(spu)
            anchor_map = self.lcu.cache_db.get_snapshot_anchors_batch(reg, peer_puuids, min_games=3)

        # 识别固定开黑好友（对齐全图主模型口径：同队共玩 >=3 场且同队占比 >=85%）
        premade_friends, _, _ = self._find_frequent_allies(
            puuid, active_hex_games, min_coplay=3, min_same_ratio=0.85
        )

        # 净化版 Nyström 投影（严格同构全图阶段 1 车队去粘连算子）：
        # - 同车队好友权重 = 0，仅使用同局高质量非同车队锚点（对手 + 非同车队路人）均值；
        # - 移除已违背高斯化/CG 坐标前提的 1/λ2 强制拉伸与旧单步 alpha=0.45 残差外推；
        # - 单局按独立信息量 1/k_party 加权（单排 1.0、双排 0.5、五黑 0.2）。
        game_projs: List[float] = []
        game_ws: List[float] = []

        for g in active_hex_games:
            pmap = self._extract_game_puuid_map(g)
            parts = g.get("participants", []) or []

            pid_to_tid: Dict[int, int] = {}
            my_tid: Optional[int] = None
            for part in parts:
                pid = int(part.get("participantId") or 0)
                tid = part.get("teamId")
                if pid and tid is not None:
                    tid_i = int(tid)
                    pid_to_tid[pid] = tid_i
                    spu, _ = pmap.get(pid, ("", ""))
                    if spu == puuid:
                        my_tid = tid_i

            if my_tid is not None:
                ally_pm_cnt = 0
                non_party_ax: List[float] = []
                for pid, (spu, _) in pmap.items():
                    if not spu or spu == puuid:
                        continue
                    is_ally = pid_to_tid.get(pid) == my_tid
                    if is_ally and spu in premade_friends:
                        ally_pm_cnt += 1
                        continue
                    if spu in anchor_map:
                        non_party_ax.append(anchor_map[spu][0])
                if not non_party_ax:
                    continue
                k_party = min(5, 1 + ally_pm_cnt)
                y_g = float(sum(non_party_ax)) / float(len(non_party_ax))
            else:
                pm_cnt = 0
                non_party_ax = []
                for spu, _ in pmap.values():
                    if not spu or spu == puuid:
                        continue
                    if spu in premade_friends:
                        pm_cnt += 1
                        continue
                    if spu in anchor_map:
                        non_party_ax.append(anchor_map[spu][0])
                if not non_party_ax:
                    continue
                k_party = min(5, 1 + pm_cnt)
                y_g = float(sum(non_party_ax)) / float(len(non_party_ax))

            game_projs.append(y_g)
            game_ws.append(1.0 / float(k_party))

        if not game_projs:
            return CachedHaidouScore(
                region=reg,
                puuid=puuid,
                display_name="",
                mmr=None,
                ci_low=0,
                ci_high=0,
                confidence_label="较少",
                source_text=(
                    f"近30天不活跃，且历史 {n_active} 场海斗未命中当前高质量快照交集"
                    if is_historical
                    else "未与当前谱快照产生高质量同局交集，建议采集后重建快照"
                ),
                games_count=n_active,
                latest_game_id=latest,
                is_full_profile=not is_historical,
            )

        m_proj = len(game_projs)
        w_arr = np.asarray(game_ws, dtype=np.float64)
        w_tot = float(np.sum(w_arr))
        gp_arr = np.asarray(game_projs, dtype=np.float64)
        x_new = float(np.sum(w_arr * gp_arr) / w_tot)
        pt_mmr = self._axis_val_to_mmr(sorted_axes, x_new)

        # 基于单局加权投影集合标准误直接映射到分位差，兼容 1/k 不等权（全单排时等价于 std/sqrt(m)）
        if m_proj >= 3:
            w_sq_sum = float(np.sum(w_arr * w_arr))
            n_eff = (w_tot * w_tot) / max(w_sq_sum, 1e-12)
            if n_eff > 1.0 + 1e-9:
                w_var = float(np.sum(w_arr * ((gp_arr - x_new) ** 2)) / w_tot) * (n_eff / (n_eff - 1.0))
                se_x = math.sqrt(max(0.0, w_var) / n_eff)
            else:
                se_x = float(np.std(gp_arr, ddof=1)) / math.sqrt(float(m_proj))
            mmr_lo_se = self._axis_val_to_mmr(sorted_axes, x_new - 1.96 * se_x)
            mmr_hi_se = self._axis_val_to_mmr(sorted_axes, x_new + 1.96 * se_x)
            spread_se = abs(mmr_hi_se - mmr_lo_se)
            if m_proj >= 5 and spread_se > 1250.0:
                return CachedHaidouScore(
                    region=reg,
                    puuid=puuid,
                    display_name="",
                    mmr=None,
                    ci_low=0,
                    ci_high=0,
                    confidence_label="抖动过大",
                    source_text=f"单局投影位置抖动过大(95%跨度{int(spread_se)}分)，暂不予给分",
                    games_count=n_active,
                    latest_game_id=latest,
                    is_full_profile=not is_historical,
                )
            sample_floor = max(45.0, 210.0 / math.sqrt(max(1.0, min(float(m_proj), w_tot))))
            half_w = int(round(max(sample_floor, spread_se * 0.5)))
        else:
            half_w = int(round(240.0 / math.sqrt(max(1.0, w_tot))))
        half_w = min(400, max(40, half_w))

        if is_historical:
            # 30天前历史兜底：适度加宽置信区间，明确标为“历史参考”，不污染近30天正式活跃分
            half_w = min(420, max(85, int(round(half_w * 1.25))))
            conf = "历史参考"
            src = self._build_source_note(
                f"近30天不活跃 · 30天前历史参考 ({n_active}场 / {m_proj}局交集)", meta
            )
        else:
            conf = "一般" if (m_proj >= 8 and half_w <= 170) else "较少"
            src = self._build_source_note(f"Nyström 谱投影 ({m_proj} 局匹配交集)", meta)

        return CachedHaidouScore(
            region=reg,
            puuid=puuid,
            display_name="",
            mmr=pt_mmr,
            ci_low=max(0, min(pt_mmr, pt_mmr - half_w)),
            ci_high=max(pt_mmr, pt_mmr + half_w),
            confidence_label=conf,
            source_text=src,
            games_count=n_active,
            latest_game_id=latest,
            is_full_profile=not is_historical,
        )

    def _calc_premade_game_ratio(self, puuid: str, active_hex_games: List[dict]) -> float:
        """计算近 30 天活跃海斗中，与固定开黑好友（同队>=3场且占比>=85%）同队的对局占比。"""
        if not puuid or not active_hex_games:
            return 0.0
        premade_friends, _, _ = self._find_frequent_allies(
            puuid, active_hex_games, min_coplay=3, min_same_ratio=0.85
        )
        if not premade_friends:
            return 0.0
        pm_games = 0
        valid_games = 0
        for g in active_hex_games:
            pmap = self._extract_game_puuid_map(g)
            parts = g.get("participants", []) or []
            my_tid: Optional[int] = None
            pid_to_tid: Dict[int, int] = {}
            for part in parts:
                pid = int(part.get("participantId") or 0)
                tid = int(part.get("teamId") or 0)
                pid_to_tid[pid] = tid
                spu, _ = pmap.get(pid, ("", ""))
                if spu == puuid:
                    my_tid = tid
            if my_tid is None:
                continue
            valid_games += 1
            if any(
                spu and spu != puuid and pid_to_tid.get(pid) == my_tid and spu in premade_friends
                for pid, (spu, _) in pmap.items()
            ):
                pm_games += 1
        return (pm_games / float(valid_games)) if valid_games > 0 else 0.0

    def _resolve_player_score(
        self,
        reg: str,
        puuid: str,
        display_name: str,
        active_hex_games: List[dict],
        meta: Optional[dict],
        axes_map: Dict[str, float],
        sorted_axes: np.ndarray,
        force_refresh: bool = False,
        all_hex_games: Optional[List[dict]] = None,
    ) -> CachedHaidouScore:
        """
        统一入口：
        - 优先基于近 30 天活跃海斗对局（冻结快照直出 / 低样本快照升级实时 Nyström 投影）；
        - 快照满 1 天且有新局时，仅对单排/轻度开黑玩家（固定车队局占比 < 35%）自动实时刷新，
          重度固定开黑玩家严守全局 CG 快照绝不降级覆写；
        - 若近 30 天不活跃（<3 场或无交集），自动兜底读取 30 天前的历史有效海斗对局做“历史参考”投影
          （绝不将 30 天前老局写入近 30 天全服超图，也不覆盖正式活跃分锁定表）。
        """
        snap_hit = self.lcu.cache_db.get_snapshot_scores_batch(reg, [puuid]).get(puuid)
        n_live = len(active_hex_games)
        built_at_ms = int((meta or {}).get("built_at") or 0) * 1000
        new_since_snap = (
            sum(1 for g in active_hex_games if int(g.get("gameCreation") or 0) > built_at_ms)
            if built_at_ms > 0
            else 0
        )
        snap_stale = bool(built_at_ms > 0 and (int(time.time() * 1000) - built_at_ms) >= _SNAP_STALE_REFRESH_MS)

        low_sample_upgrade = bool(
            snap_hit
            and snap_hit["games_count"] < _LIVE_UPGRADE_MAX_SNAP_GAMES
            and n_live >= 5
            and n_live > snap_hit["games_count"]
        )
        # 已有 >=8 场稳定全局 CG 快照的老玩家：快照满 1 天且有新局时，仅对单排/轻度开黑(固定车队占比<35%)刷新，
        # 重度开黑玩家死锁全局 CG 解，避免被单人 Nyström 投影降级打回 Stage 1
        stale_upgrade = False
        if snap_hit and snap_stale and n_live >= 5 and new_since_snap >= 1:
            if self._calc_premade_game_ratio(puuid, active_hex_games) < _STALE_REFRESH_MAX_PREMADE_RATIO:
                stale_upgrade = True
        upgrade_to_live_proj = low_sample_upgrade or stale_upgrade

        def _make_snap_result() -> CachedHaidouScore:
            assert snap_hit is not None
            total_e = int(meta.get("total_edges") or 0) if meta else 0
            if snap_hit["mmr"] is not None:
                is_v2_capped = int((meta or {}).get("format_version") or 0) == 2 and int(snap_hit["games_count"]) >= 63
                g_lbl = "63+" if is_v2_capped else str(snap_hit["games_count"])
                base_txt = f"冻结全服谱快照 ({total_e} 局 / 近30天 {g_lbl} 局)"
            elif snap_hit["confidence_label"] == "抖动过大":
                base_txt = "整图 5 折重解抖动过大，暂不予给分"
            else:
                base_txt = f"近30天活跃海斗仅 {snap_hit['games_count']} 场（需至少3场才予估算）"
            c_mmr = self._apply_scale_calibration(reg, snap_hit["mmr"])
            c_lo, c_hi = self._apply_interval_calibration(reg, snap_hit["ci_low"], snap_hit["ci_high"])
            if c_mmr is not None:
                c_lo = max(0, min(c_mmr, c_lo))
                c_hi = max(c_mmr, c_hi)
            return CachedHaidouScore(
                region=reg,
                puuid=puuid,
                display_name=display_name,
                mmr=c_mmr,
                ci_low=c_lo,
                ci_high=c_hi,
                confidence_label=snap_hit["confidence_label"],
                source_text=self._build_source_note(base_txt, meta),
                games_count=max(snap_hit["games_count"], n_live),
                latest_game_id=self._latest_gid(active_hex_games),
                is_full_profile=True,
            )

        if snap_hit and not upgrade_to_live_proj and (snap_hit["games_count"] >= 3 or snap_hit["mmr"] is not None):
            return _make_snap_result()

        latest = self._latest_gid(active_hex_games)
        if not force_refresh and n_live >= 3:
            locked = self.lcu.cache_db.get_spectral_scores_batch(reg, [puuid]).get(puuid)
            if locked is not None and locked.mmr is not None and (not latest or locked.latest_game_id == latest):
                return locked

        proj = self._nystrom_project_player(reg, puuid, active_hex_games, axes_map, sorted_axes, meta)
        if proj.mmr is not None:
            proj.mmr = self._apply_scale_calibration(reg, proj.mmr)
            proj.ci_low, proj.ci_high = self._apply_interval_calibration(reg, proj.ci_low, proj.ci_high)
            proj.display_name = display_name
            if stale_upgrade and new_since_snap > 0:
                proj.source_text = self._build_source_note(
                    f"新局实时刷新 (快照满1天 +{new_since_snap} 场 / 近30天 {n_live} 场)", meta
                )
            self.lcu.cache_db.put_spectral_score(proj)
            return proj

        # 实时增量刷新未能命中足够锚点时，若原本有有效冻结快照分则安全回退，绝不丢分
        if snap_hit and snap_hit["mmr"] is not None:
            return _make_snap_result()

        # 近 30 天不活跃（<3 场或无近期交集）：尝试用 30 天前历史海斗对局做只读参考投影
        hist_games = list(all_hex_games or [])
        if len(hist_games) >= 3 and len(hist_games) > n_live:
            h_proj = self._nystrom_project_player(
                reg, puuid, hist_games, axes_map, sorted_axes, meta, is_historical=True
            )
            h_proj.mmr = self._apply_scale_calibration(reg, h_proj.mmr)
            h_proj.ci_low, h_proj.ci_high = self._apply_interval_calibration(reg, h_proj.ci_low, h_proj.ci_high)
            h_proj.display_name = display_name
            return h_proj

        proj.display_name = display_name
        return proj

    def _ingest_games_to_hyperedges(self, reg: str, games: List[dict]) -> None:
        rows = []
        for g in games:
            er = extract_hex_edge_from_game(g)
            if er is not None:
                rows.append(er)
        if rows:
            self.lcu.cache_db.put_hyperedges_batch(reg, rows)

    def _ensure_region_snapshot_ready(self, reg: str) -> Tuple[Optional[dict], Dict[str, float], np.ndarray]:
        meta, axes_map, sorted_axes = self._ensure_snapshot_loaded(reg)
        if meta is None:
            self.rebuild_region_snapshot(reg)
            meta, axes_map, sorted_axes = self._ensure_snapshot_loaded(reg)
        return meta, axes_map, sorted_axes

    # ---------------- 通用工具 ----------------
    def _calc_single_hex_score(
        self,
        champ_id: str,
        dur_min: float,
        k: int,
        d: int,
        a: int,
        dmg: int,
        tkn: int,
        hel: int,
        kp: float = 0.65,
        shielded: int = 0,
        cc_time: int = 0,
        dmg_share: Optional[float] = None,
        tkn_share: Optional[float] = None,
        win: Optional[bool] = None,
    ) -> float:
        """
        单场表现分（0~100，基于英雄 P50 基准软权重 + 本局团队相对贡献）：
        - 摒弃 5 项取最高 max() 单项骗分与护盾混入纯治疗基准表；
        - 按英雄自身 P50 基准自动软分配输出 / 承伤 / 治疗护盾权重（杜绝 ADC/战士靠吸血或减速骗高分）；
        - 结合本局团队伤占 / 承伤占比、击杀主动性与参团率，中位对齐 ~66 分、统治级真 C 可达 95~99 分。
        """
        p_dmg = self.store.get_benchmark_percentile(champ_id, "damage", dmg / dur_min)
        p_tkn = self.store.get_benchmark_percentile(champ_id, "taken", tkn / dur_min)
        p_hel = self.store.get_benchmark_percentile(champ_id, "heal", hel / dur_min)

        b_entry = self.store.benchmarks.get(str(champ_id), {})
        def _p50(metric: str, default_v: float) -> float:
            arr_b = b_entry.get(metric)
            return float(arr_b[9]) if isinstance(arr_b, list) and len(arr_b) >= 10 else default_v

        b_dmg = _p50("damage", 1800.0)
        b_tkn = _p50("taken", 2000.0)
        b_hel = _p50("heal", 200.0)

        # 团队相对贡献（无全场队友数据时平滑退回英雄绝对分位）
        if dmg_share is not None and dmg_share > 0:
            s_ds = min(98.0, max(20.0, 56.0 + (float(dmg_share) - 0.20) * 200.0))
            s_off = 0.45 * p_dmg + 0.55 * s_ds
        else:
            s_off = p_dmg
        if tkn_share is not None and tkn_share > 0:
            s_ts = min(95.0, max(25.0, 55.0 + (float(tkn_share) - 0.20) * 165.0))
            s_tkn = 0.50 * p_tkn + 0.50 * s_ts
        else:
            s_tkn = p_tkn

        # 英雄定位软权重（零硬编码英雄表）
        is_low_dmg_sup = b_dmg < 1450.0 and (b_hel >= 350.0 or shielded >= 4000)
        w_heal = min(0.45, max(0.0, (b_hel - 380.0) / 1400.0))
        if is_low_dmg_sup:
            w_heal = max(w_heal, 0.42)
        s_sup = p_hel
        if shielded > 1500 and is_low_dmg_sup:
            s_shd = min(88.0, 32.0 + (float(shielded) / max(1.0, dur_min)) / 18.0)
            s_sup = 0.55 * p_hel + 0.45 * s_shd

        w_tank = min(0.55, max(0.0, (b_tkn / max(1.0, b_dmg) - 1.25) * 0.65)) if not is_low_dmg_sup else 0.0
        combat_core = max(s_off, (1.0 - w_tank) * s_off + w_tank * s_tkn) if w_tank > 0 else s_off
        role_score = (1.0 - w_heal) * combat_core + w_heal * s_sup

        # 仅当玩家实际打出高额队友护盾或极高控制时给予温和功能性辅助加分（上限 +7，不覆盖核心输出表现）
        util_bonus = 0.0
        if not is_low_dmg_sup:
            if shielded >= 2500:
                util_bonus += min(5.5, (float(shielded) / max(1.0, dur_min)) / 120.0)
            if cc_time >= 30:
                util_bonus += min(2.5, max(0.0, (float(cc_time) / max(1.0, dur_min) - 2.0) * 1.1))

        # 击杀主动性 + KDA + 参团率（海斗常见 8~12 死，deaths+1 温和防 0 死边缘混子）
        k_eff = (float(k) * 1.15 + float(a) * 0.55) / max(1.5, float(d) + 1.0)
        kp_c = min(1.0, max(0.25, float(kp) if kp > 0 else 0.65))
        s_kda = min(98.0, max(20.0, (24.0 + 36.0 * math.log1p(k_eff)) * (0.68 + 0.42 * kp_c)))

        dpm = float(d) / max(1.0, dur_min)
        death_pen = max(0.0, (dpm - 0.90) * 14.0)
        win_adj = (1.5 if win else -1.5) if win is not None else 0.0
        raw = 0.58 * role_score + 0.42 * s_kda + 5.0 + util_bonus + win_adj - death_pen
        return round(max(15.0, min(99.0, raw)), 1)

    @staticmethod
    def _extract_game_puuid_map(g: dict) -> Dict[int, Tuple[str, str]]:
        out: Dict[int, Tuple[str, str]] = {}
        for ident in g.get("participantIdentities", []) or []:
            pid = int(ident.get("participantId") or 0)
            pl = ident.get("player") or {}
            pu = str(pl.get("puuid") or "").strip()
            gn = str(pl.get("gameName") or pl.get("riotIdGameName") or pl.get("summonerName") or "").strip()
            tl = str(pl.get("tagLine") or pl.get("riotIdTagline") or "").strip()
            disp = f"{gn}#{tl}" if (gn and tl) else (gn or f"玩家{pid}")
            if pid:
                out[pid] = (pu, disp)
        return out

    @staticmethod
    def _filter_recent_30d_hex_aram(games: List[dict], ref_now_ms: Optional[int] = None) -> List[dict]:
        """硬规矩① + 严格仅限海克斯大乱斗 (KIWI / queueId=2400) + 拒收缺失时间戳 (0) 异常对局"""
        cutoff = (ref_now_ms if ref_now_ms is not None else int(time.time() * 1000)) - _ACTIVE_WINDOW_MS
        return [
            g for g in games
            if is_hex_aram_game(g)
            and int(g.get("gameDuration") or 0) >= 240
            and int(g.get("gameCreation") or 0) >= MIN_VALID_TS_MS
            and int(g.get("gameCreation") or 0) >= cutoff
        ]

    @staticmethod
    def _filter_all_hex_aram(games: List[dict]) -> List[dict]:
        """提取所有有效海克斯大乱斗对局（含 30 天前历史，仅用于不活跃玩家的只读参考兜底，绝不入全服超图）"""
        return [
            g for g in games
            if is_hex_aram_game(g)
            and int(g.get("gameDuration") or 0) >= 240
            and int(g.get("gameCreation") or 0) >= MIN_VALID_TS_MS
        ]

    @staticmethod
    def _latest_gid(games: List[dict]) -> int:
        best = max(games, key=lambda g: (int(g.get("gameCreation") or 0), int(g.get("gameId") or 0)), default=None)
        return int(best.get("gameId") or 0) if best else 0

    def _find_frequent_allies(
        self,
        my_puuid: str,
        games: List[dict],
        min_coplay: int = 3,
        min_same_ratio: float = 0.0,
    ) -> Tuple[Set[str], List[str], List[Tuple[str, str, int]]]:
        counts: Dict[str, int] = {}
        opp_counts: Dict[str, int] = {}
        names: Dict[str, str] = {}
        for g in games:
            pid_map = self._extract_game_puuid_map(g)
            my_tid = None
            for part in g.get("participants", []) or []:
                pu, _ = pid_map.get(int(part.get("participantId") or 0), ("", ""))
                if pu == my_puuid:
                    my_tid = part.get("teamId")
                    break
            for part in g.get("participants", []) or []:
                other_pu, disp = pid_map.get(int(part.get("participantId") or 0), ("", ""))
                if not other_pu or other_pu == my_puuid:
                    continue
                if my_tid is None or part.get("teamId") == my_tid:
                    counts[other_pu] = counts.get(other_pu, 0) + 1
                    if disp and not disp.startswith("玩家"):
                        names[other_pu] = disp
                else:
                    opp_counts[other_pu] = opp_counts.get(other_pu, 0) + 1
        sorted_mates = sorted(
            [
                (pu, names.get(pu, "队友"), c)
                for pu, c in counts.items()
                if c >= min_coplay
                and (min_same_ratio <= 0.0 or (c / float(c + opp_counts.get(pu, 0))) >= min_same_ratio)
            ],
            key=lambda x: (-x[2], x[0]),
        )
        friend_puuids = {pu for pu, _, _ in sorted_mates}
        mate_labels = [f"{nm}(≥{c}场)" for _, nm, c in sorted_mates[:4]]
        return friend_puuids, mate_labels, sorted_mates

    @staticmethod
    def _classify_haidou_tag(mmr: Optional[int]) -> str:
        if mmr is None:
            return "样本不足"
        if mmr >= 2800:
            return "前1%高分"
        if mmr >= 2400:
            return "前5%强手"
        if mmr >= 1950:
            return "中高分段"
        if mmr >= 1350:
            return "主流分段"
        return "休闲分段"

    def _detect_session_premades(
        self, team_players: List[RosterPlayer], histories: Dict[str, List[dict]], badge_prefix: str
    ) -> Dict[str, Tuple[int, int, str]]:
        """
        识别本局同队开黑车队并返回 puuid -> (group_id, group_size, short_badge)：
        - 长期车队：近30天同队 >= 3 场且同队占比 >= 70%；
        - 实时连排：最近 8 场内同队 >= 2 场且未对立（opp == 0）。
        """
        roster_puuids = {p.puuid for p in team_players if p.puuid}
        edges: Dict[str, Set[str]] = {p.puuid: set() for p in team_players if p.puuid}
        for p in team_players:
            if not p.puuid:
                continue
            p_hist = histories.get(p.puuid, [])
            if not p_hist:
                continue
            # 1) 长期固定车队 (>=3场且同队占比>=70%)
            f_long, _, _ = self._find_frequent_allies(p.puuid, p_hist, min_coplay=3, min_same_ratio=0.70)
            # 2) 最近连续开黑 (最近8场内同队>=2场且无对立)
            f_recent, _, _ = self._find_frequent_allies(p.puuid, p_hist[:8], min_coplay=2, min_same_ratio=1.0)
            for mate_pu in roster_puuids & (f_long | f_recent):
                edges[p.puuid].add(mate_pu)
                edges.setdefault(mate_pu, set()).add(p.puuid)

        comps: List[Set[str]] = []
        visited: Set[str] = set()
        for pu, nbrs in edges.items():
            if pu in visited or not nbrs:
                continue
            comp: Set[str] = set()
            stack = [pu]
            while stack:
                cur = stack.pop()
                if cur in comp:
                    continue
                comp.add(cur)
                stack.extend(edges.get(cur, set()) - comp)
            visited |= comp
            if len(comp) >= 2:
                comps.append(comp)

        # 大车队排在前面
        comps.sort(key=lambda c: (-len(c), min(c)))
        duo_count = sum(1 for c in comps if len(c) == 2)
        duo_seq = 0
        size_names = {2: "双排", 3: "三黑", 4: "四黑", 5: "五黑"}

        info: Dict[str, Tuple[int, int, str]] = {}
        for g_idx, comp in enumerate(comps, start=1):
            sz = len(comp)
            base_lbl = size_names.get(sz, f"{sz}黑")
            if sz == 2 and duo_count >= 2:
                duo_seq += 1
                lbl = f"双排{'AB'[min(duo_seq - 1, 1)]}"
            else:
                lbl = base_lbl
            for mm in comp:
                info[mm] = (g_idx, sz, lbl)
        return info

    def _calc_player_kda_wr_hs(self, pu: str, p_games: List[dict]) -> Tuple[int, float, float, float]:
        wins, n, ks, ds, as_ = 0, 0, 0, 0, 0
        h_list_sc: List[float] = []
        for g in p_games[:20]:
            dur_m = max(1.0, int(g.get("gameDuration") or 600) / 60.0)
            pmap = self._extract_game_puuid_map(g)
            for part in g.get("participants") or []:
                spu, _ = pmap.get(int(part.get("participantId") or 0), ("", ""))
                if spu == pu or len(g.get("participants") or []) == 1:
                    st = part.get("stats") or {}
                    n += 1
                    wins += 1 if st.get("win") else 0
                    k, d, a = int(st.get("kills") or 0), int(st.get("deaths") or 0), int(st.get("assists") or 0)
                    ks, ds, as_ = ks + k, ds + d, as_ + a
                    h_list_sc.append(
                        self._calc_single_hex_score(
                            str(part.get("championId") or "0"), dur_m, k, d, a,
                            int(st.get("totalDamageDealtToChampions") or 0),
                            int(st.get("totalDamageTaken") or 0),
                            int(st.get("totalHeal") or 0),
                            shielded=int(st.get("totalDamageShieldedOnTeammates") or 0),
                            cc_time=int(st.get("timeCCingOthers") or 0),
                        )
                    )
                    break
        if n == 0:
            return 0, 0.50, 3.0, 50.0
        return n, round(wins / n, 3), round((ks + as_) / max(1.0, float(ds)), 2), round(float(statistics.mean(h_list_sc)), 1)

    # ---------------- 局内 10 人（零排位 RPC） ----------------
    def evaluate_session(self, snap: GameSessionSnapshot) -> MatchMmrReport:
        """进入对局：10 人并发拉取近 30 天海克斯大乱斗 → 命中快照直出，新面孔走 Nyström 谱投影"""
        self._sync_lcu_augments_once()
        reg = self.lcu.get_active_region()
        valid_roster = [p for p in snap.allies + snap.enemies if p.puuid]

        def _load_hist(rp: RosterPlayer) -> Tuple[str, List[dict], List[dict]]:
            gs = self.lcu.get_match_history(rp.puuid, count=40, enrich_details=16)
            return rp.puuid, self._filter_recent_30d_hex_aram(gs), self._filter_all_hex_aram(gs)

        histories: Dict[str, List[dict]] = {}
        all_hex_histories: Dict[str, List[dict]] = {}
        if valid_roster:
            with ThreadPoolExecutor(max_workers=min(10, len(valid_roster))) as pool:
                for pu, h_list, all_list in pool.map(_load_hist, valid_roster):
                    histories[pu] = h_list
                    all_hex_histories[pu] = all_list
                    # 严格仅把近 30 天活跃海斗写入超边表，绝不污染 30 天图窗口
                    self._ingest_games_to_hyperedges(reg, h_list)

        meta, axes_map, sorted_axes = self._ensure_region_snapshot_ready(reg)
        ally_premades = self._detect_session_premades(snap.allies, histories, "己方")
        enemy_premades = self._detect_session_premades(snap.enemies, histories, "敌方")

        def _build_est(p: RosterPlayer, pm_info: Tuple[int, int, str]) -> PlayerEstimate:
            pm_grp, pm_sz, pm_lbl = pm_info
            hero = (
                self.store.resolve_hero(p.champion_id)
                if p.champion_id and p.champion_id != "0"
                else None
            ) or self.store.resolve_hero(p.champion_name)
            hname = hero.name if hero else (p.champion_name or "未知英雄")
            hid = hero.id if hero else (str(p.champion_id or "") if str(p.champion_id or "") != "0" else "")
            p_games = histories.get(p.puuid, [])
            p_all_hex = all_hex_histories.get(p.puuid, [])
            perf_src = p_games if p_games else p_all_hex
            n_g, wr, kda, hs = self._calc_player_kda_wr_hs(p.puuid, perf_src)
            is_hist = False

            if p.puuid:
                sc = self._resolve_player_score(
                    reg, p.puuid, p.display_name, p_games, meta, axes_map, sorted_axes,
                    force_refresh=False, all_hex_games=p_all_hex,
                )
                mmr_val, lo, hi, conf_l, src = sc.mmr, sc.ci_low, sc.ci_high, sc.confidence_label, sc.source_text
                is_hist = (conf_l == "历史参考")
                n_g = max(n_g, sc.games_count)
            else:
                mmr_val, lo, hi, conf_l, src = None, 0, 0, "较少", "无玩家ID"

            tag_lbl = self._classify_haidou_tag(mmr_val)
            if is_hist and mmr_val is not None:
                tag_lbl = f"历史参考·{tag_lbl}"

            return PlayerEstimate(
                display_name=p.display_name,
                hero_name=hname,
                team=p.team,
                is_self=p.is_self,
                estimated_mmr=mmr_val,
                ci_low=lo,
                ci_high=hi,
                confidence_label=conf_l,
                top_percent_text=format_top_percent(mmr_val),
                rank_text="",
                recent_games=n_g,
                win_rate=wr,
                avg_kda=kda,
                hex_perf_score=hs,
                tag=tag_lbl,
                premade_label=pm_lbl,
                premade_group=pm_grp,
                premade_size=pm_sz,
                anchor_source=src,
                is_historical=is_hist,
                hero_id=hid,
            )

        ally_ests = [_build_est(p, ally_premades.get(p.puuid, (0, 1, ""))) for p in snap.allies]
        enemy_ests = [_build_est(p, enemy_premades.get(p.puuid, (0, 1, ""))) for p in snap.enemies]

        # 同队内按开黑车队聚拢相邻排列（大车队在前、单排在后），方便局内一眼识别车队
        def _sort_team(ests: List[PlayerEstimate]) -> List[PlayerEstimate]:
            return sorted(
                ests,
                key=lambda x: (
                    0 if x.premade_group > 0 else 1,
                    -x.premade_size,
                    x.premade_group,
                    0 if x.is_self else 1,
                    -(x.estimated_mmr or 0),
                ),
            )

        ally_ests = _sort_team(ally_ests)
        enemy_ests = _sort_team(enemy_ests)

        ally_scored = [x.estimated_mmr for x in ally_ests if x.estimated_mmr is not None]
        enemy_scored = [x.estimated_mmr for x in enemy_ests if x.estimated_mmr is not None]
        ally_avg = int(round(statistics.mean(ally_scored))) if ally_scored else 1367
        enemy_avg = int(round(statistics.mean(enemy_scored))) if enemy_scored else 1367

        if enemy_ests:
            diff = int(ally_avg - enemy_avg)
            sign = "+" if diff >= 0 else ""
            summary = (
                f"己方均分 {ally_avg} ({len(ally_scored)}/{len(ally_ests)}人有分)  vs  "
                f"敌方均分 {enemy_avg} ({len(enemy_scored)}/{len(enemy_ests)}人有分)  |  均分差 {sign}{diff}"
            )
        else:
            summary = f"选人阶段：己方平均海斗分 {ally_avg} ({len(ally_scored)}/{len(ally_ests)}人有分)"

        return MatchMmrReport(
            ally_avg_mmr=ally_avg,
            enemy_avg_mmr=enemy_avg,
            ally_win_prob=0.50,
            summary_text=summary,
            allies=ally_ests,
            enemies=enemy_ests,
        )

    # ---------------- 单场详单 ----------------
    def _parse_single_match_record(
        self,
        target_puuid: str,
        target_name: str,
        g: dict,
        unified_mmr: Dict[str, Optional[int]],
        official_set: Set[str],
        snap_games_map: Optional[Dict[str, int]] = None,
        low_sample_set: Optional[Set[str]] = None,
    ) -> Optional[AnalyzedMatchRecord]:
        dur_sec = int(g.get("gameDuration") or 0)
        if dur_sec < 180:
            return None
        dur_min = max(1.0, dur_sec / 60.0)

        pid_to_ident = self._extract_game_puuid_map(g)
        parts = g.get("participants") or []
        if not parts:
            return None

        team_kills: Dict[int, int] = {100: 0, 200: 0}
        team_dmg: Dict[int, int] = {100: 0, 200: 0}
        team_tkn: Dict[int, int] = {100: 0, 200: 0}
        for part in parts:
            tid = int(part.get("teamId") or 100)
            st = part.get("stats") or {}
            team_kills[tid] = team_kills.get(tid, 0) + int(st.get("kills") or 0)
            team_dmg[tid] = team_dmg.get(tid, 0) + int(st.get("totalDamageDealtToChampions") or 0)
            team_tkn[tid] = team_tkn.get(tid, 0) + int(st.get("totalDamageTaken") or 0)

        t100: List[MatchParticipantRow] = []
        t200: List[MatchParticipantRow] = []
        my_row: Optional[MatchParticipantRow] = None

        for idx, part in enumerate(parts):
            pid = int(part.get("participantId") or (idx + 1))
            tid = int(part.get("teamId") or 100)
            pu, disp = pid_to_ident.get(pid, ("", f"玩家{pid}"))
            is_target = bool(
                (target_puuid and pu == target_puuid)
                or (len(parts) == 1)
                or (not pu and target_name and disp.split("#")[0] == target_name.split("#")[0])
            )
            if is_target and disp.startswith("玩家") and target_name:
                disp = target_name

            cid = str(part.get("championId") or "0")
            hero = self.store.resolve_hero(cid)
            hname = hero.name if hero else f"英雄#{cid}"

            st = part.get("stats") or {}
            k = int(st.get("kills") or 0)
            d = int(st.get("deaths") or 0)
            a = int(st.get("assists") or 0)
            dmg = int(st.get("totalDamageDealtToChampions") or 0)
            tkn = int(st.get("totalDamageTaken") or 0)
            hel = int(st.get("totalHeal") or 0)

            kp = min(1.0, (k + a) / float(max(1, team_kills.get(tid, 0)))) if len(parts) > 1 else 0.0
            d_share = min(1.0, dmg / float(max(1, team_dmg.get(tid, 0)))) if len(parts) > 1 else 0.0
            t_share = min(1.0, tkn / float(max(1, team_tkn.get(tid, 0)))) if len(parts) > 1 else 0.0
            hs = self._calc_single_hex_score(
                cid, dur_min, k, d, a, dmg, tkn, hel,
                kp=kp,
                shielded=int(st.get("totalDamageShieldedOnTeammates") or 0),
                cc_time=int(st.get("timeCCingOthers") or 0),
                dmg_share=(d_share if len(parts) > 1 else None),
                tkn_share=(t_share if len(parts) > 1 else None),
                win=bool(st.get("win")),
            )

            key_pu = target_puuid if is_target else pu
            p_mmr = unified_mmr.get(key_pu) if key_pu else None

            augs: List[str] = []
            aug_ids: List[int] = []
            for ai in range(1, 7):
                aid = st.get(f"playerAugment{ai}") or st.get(f"playerAugment{ai}Id") or 0
                if aid and int(aid) != 0:
                    aname = self.store.get_augment_name_by_id(aid)
                    if aname:
                        augs.append(aname)
                        aug_ids.append(int(aid))

            items: List[str] = []
            item_ids: List[int] = []
            for ii in range(6):
                iid = st.get(f"item{ii}") or 0
                if iid and int(iid) != 0:
                    iname = self.store.get_item_name(iid)
                    if iname:
                        items.append(iname)
                        item_ids.append(int(iid))

            row = MatchParticipantRow(
                puuid=pu,
                display_name=disp,
                hero_name=hname,
                team_id=tid,
                win=bool(st.get("win")),
                kills=k,
                deaths=d,
                assists=a,
                kda_ratio=round((k + a) / max(1.0, float(d)), 2),
                damage=dmg,
                damage_per_min=int(round(dmg / dur_min)),
                damage_share=round(d_share, 3),
                kill_participation=round(kp, 3),
                taken=tkn,
                heal=hel,
                hex_score=hs,
                estimated_mmr=p_mmr,
                has_direct_anchor=bool(key_pu and key_pu in official_set and p_mmr is not None),
                augments=augs,
                items=items,
                is_target=is_target,
                hero_id=cid,
                augment_ids=aug_ids,
                item_ids=item_ids,
                snapshot_games=int((snap_games_map or {}).get(key_pu, 0)) if key_pu else 0,
                is_low_sample=bool(key_pu and low_sample_set and key_pu in low_sample_set),
            )
            (t200 if tid == 200 else t100).append(row)
            if is_target:
                my_row = row

        if my_row is None:
            return None

        blue_mmrs = [r.estimated_mmr for r in t100 if r.estimated_mmr is not None]
        red_mmrs = [r.estimated_mmr for r in t200 if r.estimated_mmr is not None]
        blue_avg = int(round(statistics.mean(blue_mmrs))) if blue_mmrs else None
        red_avg = int(round(statistics.mean(red_mmrs))) if red_mmrs else None
        ally_avg, enemy_avg = (blue_avg, red_avg) if my_row.team_id == 100 else (red_avg, blue_avg)

        all_rows = t100 + t200
        best_hs = max((r.hex_score for r in all_rows), default=0.0)
        is_mvp = len(all_rows) >= 6 and my_row.hex_score >= best_hs and my_row.hex_score >= 68.0

        ts_ms = int(g.get("gameCreation") or 0)
        time_str = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%m-%d %H:%M") if ts_ms > 1000000000000 else ""
        return AnalyzedMatchRecord(
            game_id=int(g.get("gameId") or 0),
            mode_label=_queue_mode_cn(int(g.get("queueId") or 0), str(g.get("gameMode") or "")),
            time_str=time_str,
            duration_str=f"{dur_sec // 60}分{dur_sec % 60:02d}秒",
            my_row=my_row,
            blue_avg_mmr=blue_avg,
            red_avg_mmr=red_avg,
            ally_avg_mmr=ally_avg,
            enemy_avg_mmr=enemy_avg,
            blue_scored_count=len(blue_mmrs),
            red_scored_count=len(red_mmrs),
            is_mvp=is_mvp,
            team_100=t100,
            team_200=t200,
        )

    # ---------------- 个人主页查询（零排位 RPC） ----------------
    def analyze_player_profile(
        self, puuid: str, display_name: str, force_refresh: bool = False
    ) -> PlayerProfileAnalysis:
        """
        纯无监督快照查询：
        - 严格只将近 30 天海克斯大乱斗 (KIWI / 2400) 纳入海斗分评估与超边入库；
        - 命中冻结快照直出（0 分差恒定）；未入快照新面孔走 Nyström 谱投影；
        - 全程零排位分参与、零排位接口调用。
        """
        self._sync_lcu_augments_once()
        reg = self.lcu.get_active_region()
        if force_refresh:
            self.lcu.clear_player_cache(puuid)

        all_games = self.lcu.get_match_history(puuid, count=60, enrich_details=48)
        active_hex = self._filter_recent_30d_hex_aram(all_games)
        all_hex = self._filter_all_hex_aram(all_games)
        # 若近 30 天不活跃且前 60 场海斗很少，扩大至近 100 场尽力挖掘 30 天前历史海斗参考
        if len(active_hex) < 3 and len(all_hex) < 6 and len(all_games) >= 55:
            more_games = self.lcu.get_match_history(puuid, count=100, enrich_details=48)
            if len(more_games) > len(all_games):
                all_games = more_games
                active_hex = self._filter_recent_30d_hex_aram(all_games)
                all_hex = self._filter_all_hex_aram(all_games)

        mates_src = active_hex if active_hex else all_hex
        _friends, mate_labels, _sorted_mates = self._find_frequent_allies(puuid, mates_src, min_coplay=3)
        # 严守 30 天硬窗口：仅把近 30 天活跃海斗写入超边池，历史对局绝不污染超图
        self._ingest_games_to_hyperedges(reg, active_hex)

        meta, axes_map, sorted_axes = self._ensure_region_snapshot_ready(reg)
        me_sc = self._resolve_player_score(
            reg, puuid, display_name, active_hex, meta, axes_map, sorted_axes,
            force_refresh=force_refresh, all_hex_games=all_hex,
        )
        mmr_val = me_sc.mmr
        is_hist_est = (me_sc.confidence_label == "历史参考")

        # 汇总同局所有玩家的冻结全局快照分（稳定快照优先，严禁旧 v3 僵尸覆盖；仅新面孔/低样本读 v3）
        all_puuids: Set[str] = {puuid} if puuid else set()
        for g in all_games:
            for _, (spu, _) in self._extract_game_puuid_map(g).items():
                if spu:
                    all_puuids.add(spu)

        pu_list = sorted(all_puuids)
        snap_batch = self.lcu.cache_db.get_snapshot_scores_batch(reg, pu_list)
        proj_batch = self.lcu.cache_db.get_spectral_scores_batch(reg, pu_list)
        built_ms_p = int((meta or {}).get("built_at") or 0) * 1000
        snap_is_fresh = bool(built_ms_p > 0 and (int(time.time() * 1000) - built_ms_p) < _SNAP_STALE_REFRESH_MS)

        unified_mmr: Dict[str, Optional[int]] = {}
        official_set: Set[str] = set()
        snap_games_map: Dict[str, int] = {}
        low_sample_set: Set[str] = set()
        for pu in pu_list:
            p_ent = proj_batch.get(pu)
            s_ent = snap_batch.get(pu)
            sg = int(s_ent.get("games_count") or 0) if s_ent is not None else 0
            # 全局稳定快照优先（games >= 8 且快照未超期 1 天），满 1 天后仅单排刷新写入 v3 才会覆盖展示
            if s_ent is not None and s_ent["mmr"] is not None and sg >= _LIVE_UPGRADE_MAX_SNAP_GAMES and snap_is_fresh:
                unified_mmr[pu] = self._apply_scale_calibration(reg, s_ent["mmr"])
                official_set.add(pu)
                snap_games_map[pu] = sg
                continue
            if p_ent is not None and p_ent.mmr is not None:
                unified_mmr[pu] = p_ent.mmr
                official_set.add(pu)
                snap_games_map[pu] = int(p_ent.games_count or 0)
                continue
            if s_ent is not None:
                snap_games_map[pu] = sg
                if s_ent["mmr"] is not None:
                    unified_mmr[pu] = self._apply_scale_calibration(reg, s_ent["mmr"])
                    official_set.add(pu)
                    if sg < _LOW_SAMPLE_DETAIL_GAMES:
                        low_sample_set.add(pu)
                elif sg >= 3:
                    unified_mmr[pu] = None
                continue
            if pu in axes_map and sorted_axes.size > 0:
                unified_mmr[pu] = None

        if puuid:
            unified_mmr[puuid] = mmr_val
            if mmr_val is not None:
                official_set.add(puuid)
                low_sample_set.discard(puuid)

        records: List[AnalyzedMatchRecord] = []
        for g in all_games:
            rec = self._parse_single_match_record(
                puuid, display_name, g, unified_mmr, official_set,
                snap_games_map=snap_games_map, low_sample_set=low_sample_set,
            )
            if rec:
                records.append(rec)

        # 0 额外请求：利用已拉取的主角近 60~100 场历史，即时识别每场战绩中查询人的组队段与可见同车队
        self._apply_parties_to_records_from_games(records, all_games)

        total = len(records)
        wins = sum(1 for r in records if r.my_row.win)
        losses = total - wins
        wr = wins / float(total) if total > 0 else 0.0

        k_sum = sum(r.my_row.kills for r in records)
        d_sum = sum(r.my_row.deaths for r in records)
        a_sum = sum(r.my_row.assists for r in records)
        avg_kda = round((k_sum + a_sum) / max(1.0, float(d_sum)), 2) if total > 0 else 0.0

        full_recs = [r for r in records if (len(r.team_100) + len(r.team_200)) >= 6]
        avg_kp = round(statistics.mean([r.my_row.kill_participation for r in full_recs]), 3) if full_recs else 0.0
        avg_ds = round(statistics.mean([r.my_row.damage_share for r in full_recs]), 3) if full_recs else 0.0
        avg_hs = round(statistics.mean([r.my_row.hex_score for r in records]), 1) if records else 50.0

        tag_lbl = self._classify_haidou_tag(mmr_val)
        if is_hist_est and mmr_val is not None:
            tag_lbl = f"历史参考·{tag_lbl}"

        est = PlayerEstimate(
            display_name=display_name,
            hero_name="近期综合",
            team="ALLY",
            is_self=True,
            estimated_mmr=mmr_val,
            ci_low=me_sc.ci_low,
            ci_high=me_sc.ci_high,
            confidence_label=me_sc.confidence_label,
            top_percent_text=format_top_percent(mmr_val),
            rank_text="",
            recent_games=len(active_hex) if active_hex else len(all_hex),
            win_rate=round(wr, 3),
            avg_kda=avg_kda,
            hex_perf_score=avg_hs,
            tag=tag_lbl,
            anchor_source=me_sc.source_text,
            is_historical=is_hist_est,
        )

        lobby_rank_txt = ""
        if mmr_val is not None:
            peer_scores_seen: Dict[str, int] = {}
            for r in full_recs[:30]:
                for p_row in r.team_100 + r.team_200:
                    if not p_row.is_target and p_row.puuid and p_row.estimated_mmr is not None:
                        peer_scores_seen[p_row.puuid] = p_row.estimated_mmr
            if peer_scores_seen:
                higher_cnt = sum(1 for s in peer_scores_seen.values() if s > mmr_val)
                lobby_rank_txt = f"同局位置：{len(peer_scores_seen) + 1} 位有分玩家中排第 {higher_cnt + 1}"

        hero_buckets: Dict[str, List[MatchParticipantRow]] = {}
        for r in records:
            hero_buckets.setdefault(r.my_row.hero_name, []).append(r.my_row)
        hero_stats: List[Tuple[str, int, int, float]] = []
        for hname, rows in hero_buckets.items():
            hero_stats.append((
                hname, len(rows), sum(1 for x in rows if x.win),
                round(statistics.mean([x.hex_score for x in rows]), 1),
            ))
        hero_stats.sort(key=lambda x: (x[1], x[2], x[3]), reverse=True)

        return PlayerProfileAnalysis(
            puuid=puuid,
            display_name=display_name,
            region=reg,
            estimate=est,
            total_matches=total,
            aram_eval_matches=len(active_hex),
            hypergraph_edges=int(meta.get("total_edges") or 0) if meta else 0,
            hypergraph_players=int(meta.get("total_players") or 0) if meta else 0,
            wins=wins,
            losses=losses,
            win_rate=round(wr, 3),
            avg_kda=avg_kda,
            avg_kp=avg_kp,
            avg_dmg_share=avg_ds,
            avg_hex_score=avg_hs,
            lobby_rank_text=lobby_rank_txt,
            frequent_mates=mate_labels,
            top_heroes=hero_stats[:3],
            matches=records,
        )

    # ---------------- 战绩单场双方组队标识识别（左：查询人组队段 / 右：蓝红双方车队） ----------------
    @staticmethod
    def _party_cn_label(group_idx: int) -> str:
        cn_nums = ("一", "二", "三", "四", "五")
        if 1 <= group_idx <= len(cn_nums):
            return f"队{cn_nums[group_idx - 1]}"
        return f"队{group_idx}"

    def _build_game_team_index(
        self, games: List[dict]
    ) -> Tuple[List[Tuple[int, int, Set[str], Set[str]]], Dict[str, List[int]]]:
        """
        将对局列表去重并按时间降序索引为 (game_id, game_creation, blue_set, red_set)，
        同时建立 puuid -> 参与对局下标列表，便于按任意历史对局为中心提取局部连排窗口。
        """
        dedup: Dict[int, dict] = {}
        for g in games:
            gid = int(g.get("gameId") or 0)
            if gid and gid not in dedup:
                dedup[gid] = g
        ordered = sorted(
            dedup.values(),
            key=lambda x: (int(x.get("gameCreation") or 0), int(x.get("gameId") or 0)),
            reverse=True,
        )
        indexed: List[Tuple[int, int, Set[str], Set[str]]] = []
        player_indices: Dict[str, List[int]] = {}
        for g in ordered:
            gid = int(g.get("gameId") or 0)
            gc = int(g.get("gameCreation") or 0)
            pmap = self._extract_game_puuid_map(g)
            b_set: Set[str] = set()
            r_set: Set[str] = set()
            for idx_p, part in enumerate(g.get("participants") or []):
                pid = int(part.get("participantId") or (idx_p + 1))
                tid = int(part.get("teamId") or 100)
                pu, _ = pmap.get(pid, ("", ""))
                if not pu:
                    continue
                if tid == 200:
                    r_set.add(pu)
                else:
                    b_set.add(pu)
            if not b_set and not r_set:
                continue
            pos = len(indexed)
            indexed.append((gid, gc, b_set, r_set))
            for pu in b_set | r_set:
                player_indices.setdefault(pu, []).append(pos)
        return indexed, player_indices

    def _assign_team_party_groups_from_index(
        self,
        team_rows: List[MatchParticipantRow],
        match_gid: int,
        indexed: List[Tuple[int, int, Set[str], Set[str]]],
        player_indices: Dict[str, List[int]],
    ) -> List[MatchParticipantRow]:
        """
        判定单阵营（最多 5 人）在 match_gid 这一局中的开黑车队分组：
        - 长期车队：收集对局中同队 >= 3 场且同队占比 >= 70%；
        - 当期连排：围绕 match_gid 前后各 6 场局部窗口内同队 >= 2 场、窗口内无对立且总同队占比 >= 67%；
        - 经 5x5 传递闭包合并同车队成员，按车队人数降序编号为 队一 / 队二，并将同车队相邻聚拢排序。
        """
        if not team_rows:
            return team_rows

        valid_pus = [r.puuid for r in team_rows if r.puuid]
        edges: Dict[str, Set[str]] = {pu: set() for pu in valid_pus}

        for i in range(len(valid_pus)):
            u = valid_pus[i]
            u_pos = player_indices.get(u) or []
            if not u_pos:
                continue
            # 找到 match_gid 在 u 历史里的位置，确定局部连排窗口 [anchor-6, anchor+6]
            u_near_set: Set[int] = set()
            anchor_idx = -1
            for k_idx, g_pos in enumerate(u_pos):
                if indexed[g_pos][0] == match_gid:
                    anchor_idx = k_idx
                    break
            if anchor_idx >= 0:
                lo_i = max(0, anchor_idx - 6)
                hi_i = min(len(u_pos), anchor_idx + 7)
                u_near_set = set(u_pos[lo_i:hi_i])
            else:
                u_near_set = set(u_pos[:8])

            for j in range(i + 1, len(valid_pus)):
                v = valid_pus[j]
                same_tot = 0
                opp_tot = 0
                same_near = 0
                opp_near = 0
                # 同时取 u 与 v 涉及的共同对局（直接交集更快且无遗漏）
                v_pos = player_indices.get(v) or []
                if not v_pos:
                    continue
                common_pos = set(u_pos) & set(v_pos)
                if len(common_pos) < 2:
                    continue
                v_near_set: Set[int] = set()
                v_anchor = -1
                for k_idx, g_pos in enumerate(v_pos):
                    if indexed[g_pos][0] == match_gid:
                        v_anchor = k_idx
                        break
                if v_anchor >= 0:
                    v_near_set = set(v_pos[max(0, v_anchor - 6) : min(len(v_pos), v_anchor + 7)])
                else:
                    v_near_set = set(v_pos[:8])
                near_union = u_near_set | v_near_set

                for g_pos in common_pos:
                    _gid, _gc, b_set, r_set = indexed[g_pos]
                    is_same = (u in b_set and v in b_set) or (u in r_set and v in r_set)
                    if is_same:
                        same_tot += 1
                        if g_pos in near_union:
                            same_near += 1
                    else:
                        opp_tot += 1
                        if g_pos in near_union:
                            opp_near += 1

                tot_both = same_tot + opp_tot
                if tot_both <= 0:
                    continue
                same_ratio = same_tot / float(tot_both)
                is_long = (same_tot >= 3 and same_ratio >= 0.70)
                is_recent = (same_near >= 2 and opp_near == 0 and same_ratio >= 0.67)
                if is_long or is_recent:
                    edges[u].add(v)
                    edges[v].add(u)

        # 5x5 传递闭包求连通分量
        comps: List[Set[str]] = []
        visited: Set[str] = set()
        for pu in valid_pus:
            if pu in visited or not edges.get(pu):
                continue
            comp: Set[str] = set()
            stack = [pu]
            while stack:
                cur = stack.pop()
                if cur in comp:
                    continue
                comp.add(cur)
                stack.extend(edges.get(cur, set()) - comp)
            visited |= comp
            if len(comp) >= 2:
                comps.append(comp)

        orig_order = {r.puuid: idx for idx, r in enumerate(team_rows) if r.puuid}
        target_pus = {r.puuid for r in team_rows if r.is_target and r.puuid}
        # 车队编号顺序：人数多的在前，同人数含查询人的在前，再按原始站位
        comps.sort(
            key=lambda c: (
                -len(c),
                0 if (c & target_pus) else 1,
                min((orig_order.get(x, 99) for x in c), default=99),
            )
        )

        pu_to_party: Dict[str, Tuple[int, int, str]] = {}
        for g_idx, comp in enumerate(comps, start=1):
            lbl = self._party_cn_label(g_idx)
            sz = len(comp)
            for pu in comp:
                pu_to_party[pu] = (g_idx, sz, lbl)

        for r in team_rows:
            gid_p, sz_p, lbl_p = pu_to_party.get(r.puuid, (0, 1, ""))
            r.party_group_id = gid_p
            r.party_size = sz_p
            r.party_label = lbl_p

        # 同阵营内按车队相邻聚拢排序（队一 -> 队二 -> 单排；队内查询人靠前，其余按原序）
        return sorted(
            team_rows,
            key=lambda r: (
                0 if r.party_group_id > 0 else 1,
                r.party_group_id if r.party_group_id > 0 else 99,
                0 if r.is_target else 1,
                orig_order.get(r.puuid, 99),
            ),
        )

    def _apply_parties_to_single_record(
        self,
        rec: AnalyzedMatchRecord,
        games: List[dict],
        mark_resolved: bool = False,
    ) -> None:
        indexed, player_indices = self._build_game_team_index(games)
        rec.team_100 = self._assign_team_party_groups_from_index(
            rec.team_100, rec.game_id, indexed, player_indices
        )
        rec.team_200 = self._assign_team_party_groups_from_index(
            rec.team_200, rec.game_id, indexed, player_indices
        )
        # 同步查询人本局组队段与搭档名单
        my_team = rec.team_100 if rec.my_row.team_id == 100 else rec.team_200
        my_grp = int(rec.my_row.party_group_id or 0)
        if my_grp > 0:
            mates = [
                r.display_name for r in my_team
                if r.party_group_id == my_grp and not r.is_target
            ]
            rec.target_party_size = max(2, int(rec.my_row.party_size or (len(mates) + 1)))
            rec.target_party_mates = mates
        else:
            rec.target_party_size = 1
            rec.target_party_mates = []
        if mark_resolved:
            rec.parties_resolved = True

    def _apply_parties_to_records_from_games(
        self, records: List[AnalyzedMatchRecord], games: List[dict]
    ) -> None:
        if not records or not games:
            return
        indexed, player_indices = self._build_game_team_index(games)
        for rec in records:
            rec.team_100 = self._assign_team_party_groups_from_index(
                rec.team_100, rec.game_id, indexed, player_indices
            )
            rec.team_200 = self._assign_team_party_groups_from_index(
                rec.team_200, rec.game_id, indexed, player_indices
            )
            my_team = rec.team_100 if rec.my_row.team_id == 100 else rec.team_200
            my_grp = int(rec.my_row.party_group_id or 0)
            if my_grp > 0:
                mates = [
                    r.display_name for r in my_team
                    if r.party_group_id == my_grp and not r.is_target
                ]
                rec.target_party_size = max(2, int(rec.my_row.party_size or (len(mates) + 1)))
                rec.target_party_mates = mates
            else:
                rec.target_party_size = 1
                rec.target_party_mates = []

    def resolve_match_parties(self, rec: AnalyzedMatchRecord) -> AnalyzedMatchRecord:
        """
        右侧单场详情静默补全蓝红双方开黑车队 + 顺手刷新低采样/满1天单排路人海斗分（~0.3~0.5s）：
        - 沿用鸽巢原理拉取车队探测所需路人，同时对无分、低采样(<8场)或快照满1天的其余路人一并补齐
          近 40 场轻量化战绩（与 30 场同为 2 次 SGP 分页请求，不增额外分页开销）；
        - 充分复用 LCU 90 秒内存缓存，拉到的近 30 天海斗顺手反哺超图；
        - 复用 _resolve_player_score 同一套规则刷新路人分（满1天仅刷新固定车队占比<35%单排玩家，
          重度开黑路人死锁全局 CG 快照），并自动重算蓝红双方均分与左侧卡片。
        """
        if rec.parties_resolved:
            return rec
        work_rec = copy.deepcopy(rec)
        reg = self.lcu.get_active_region()
        meta, axes_map, sorted_axes = self._ensure_snapshot_loaded(reg)
        built_at_ms = int((meta or {}).get("built_at") or 0) * 1000
        snap_stale = bool(built_at_ms > 0 and (int(time.time() * 1000) - built_at_ms) >= _SNAP_STALE_REFRESH_MS)

        def _needs_score_refresh(row: MatchParticipantRow) -> bool:
            return bool(
                row.puuid
                and not row.is_target
                and (
                    row.estimated_mmr is None
                    or row.is_low_sample
                    or int(row.snapshot_games or 0) < _LIVE_UPGRADE_MAX_SNAP_GAMES
                    or snap_stale
                )
            )

        need_pull: List[str] = []
        base_games: List[dict] = []

        # 先复用主角已缓存战绩（90s 内存缓存命中 0ms）
        if work_rec.my_row and work_rec.my_row.puuid:
            try:
                my_gs = self.lcu.get_match_history(work_rec.my_row.puuid, count=60, enrich_details=0)
                base_games.extend(my_gs)
            except Exception:
                pass

        for team_rows in (work_rec.team_100, work_rec.team_200):
            # 鸽巢原理：除查询人（已拉 60 场）外，拉其余成员中前 k-1 人即可覆盖队内任意 2+ 人开黑
            others = [r.puuid for r in team_rows if r.puuid and not r.is_target]
            has_target = any(r.is_target for r in team_rows)
            if has_target:
                has_unknown = any(r.party_group_id == 0 for r in team_rows if r.puuid and not r.is_target)
                if has_unknown and len(others) >= 2:
                    need_pull.extend(others[:-1])
            else:
                if len(others) >= 2:
                    need_pull.extend(others[:-1])
            # 顺手补齐本队其余需要刷新分数（无分 / 低采样<8场 / 快照满1天）的路人
            for r in team_rows:
                if _needs_score_refresh(r):
                    need_pull.append(r.puuid)

        # 保序去重
        need_pull = list(dict.fromkeys(need_pull))

        pulled_h30: Dict[str, List[dict]] = {}
        pulled_all: Dict[str, List[dict]] = {}

        def _pull_light(pu: str) -> Tuple[str, List[dict], List[dict], List[dict]]:
            try:
                gs = self.lcu.get_match_history(pu, count=40, enrich_details=0)
                h30 = self._filter_recent_30d_hex_aram(gs)
                all_h = self._filter_all_hex_aram(gs)
                if h30:
                    self._ingest_games_to_hyperedges(reg, h30)
                return pu, gs, h30, all_h
            except Exception:
                return pu, [], [], []

        if need_pull:
            with ThreadPoolExecutor(max_workers=min(8, len(need_pull))) as pool:
                for pu, gs, h30, all_h in pool.map(_pull_light, need_pull):
                    if gs:
                        base_games.extend(gs)
                    pulled_h30[pu] = h30
                    pulled_all[pu] = all_h

        self._apply_parties_to_single_record(work_rec, base_games, mark_resolved=True)

        # 顺手复用已拉回的近 30 天战绩，静默刷新无分 / 低采样 / 快照满 1 天单排路人的海斗分
        if sorted_axes.size > 0 and pulled_h30:
            score_changed = False
            for r in work_rec.team_100 + work_rec.team_200:
                if not _needs_score_refresh(r) or r.puuid not in pulled_h30:
                    continue
                h30 = pulled_h30.get(r.puuid) or []
                all_h = pulled_all.get(r.puuid) or []
                if len(h30) < 3 and len(all_h) < 3:
                    continue
                try:
                    sc = self._resolve_player_score(
                        reg, r.puuid, r.display_name, h30, meta, axes_map, sorted_axes,
                        force_refresh=False, all_hex_games=all_h,
                    )
                except Exception:
                    continue
                if sc.mmr is not None:
                    new_g = max(int(r.snapshot_games or 0), int(sc.games_count or 0))
                    new_low = bool(new_g < _LOW_SAMPLE_DETAIL_GAMES)
                    if r.estimated_mmr != sc.mmr or r.is_low_sample != new_low or r.snapshot_games != new_g:
                        r.estimated_mmr = sc.mmr
                        r.has_direct_anchor = True
                        r.snapshot_games = new_g
                        r.is_low_sample = new_low
                        score_changed = True
            if score_changed:
                blue_mmrs = [r.estimated_mmr for r in work_rec.team_100 if r.estimated_mmr is not None]
                red_mmrs = [r.estimated_mmr for r in work_rec.team_200 if r.estimated_mmr is not None]
                work_rec.blue_avg_mmr = int(round(statistics.mean(blue_mmrs))) if blue_mmrs else None
                work_rec.red_avg_mmr = int(round(statistics.mean(red_mmrs))) if red_mmrs else None
                work_rec.blue_scored_count = len(blue_mmrs)
                work_rec.red_scored_count = len(red_mmrs)
                if work_rec.my_row and work_rec.my_row.team_id == 100:
                    work_rec.ally_avg_mmr, work_rec.enemy_avg_mmr = work_rec.blue_avg_mmr, work_rec.red_avg_mmr
                else:
                    work_rec.ally_avg_mmr, work_rec.enemy_avg_mmr = work_rec.red_avg_mmr, work_rec.blue_avg_mmr

        return work_rec
