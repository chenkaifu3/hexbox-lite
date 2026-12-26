# -*- coding: utf-8 -*-
"""
本地 SQLite 持久化缓存库 v1.0 (cache_store.py)
核心设计：
1. 严格仅采集和计算海克斯大乱斗 (gameMode == "KIWI" or queueId == 2400)
2. 新增轻量超边表 hyperedges_v1 (region, game_id, game_creation, members_csv, winners_csv)，
   单条仅 ~350 字节，支持 10 万+ 场近 30 天艾欧尼亚超图秒级加载
3. 新增采集状态表 crawled_players_v1、冻结全服谱快照表 spectral_snapshot_v1 与 spectral_snapshot_meta
4. 新面孔 Nyström 投影锁定表升级为 spectral_haidou_scores_v3（彻底与旧版含排位污染的 v2 表隔离）
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import os
import re
import sqlite3
import sys
import threading
import time
from typing import Dict, Iterable, List, Optional, Set, Tuple
import zlib

from binary_snapshot import BinarySnapshotReader
from hex_score import classify_build_style, dedup_game_items_with_tear_merge

_PATCH_RE = re.compile(r"^(\d+\.\d+)")


def normalize_patch_version(ver: object) -> str:
    """将 '16.24.8485056+branch...' 等完整版本串规范化为主次补丁号 '16.24'"""
    s = str(ver or "").strip()
    if not s:
        return ""
    m = _PATCH_RE.match(s)
    return m.group(1) if m else ""


_BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(_BASE_DIR, "haidou_cache.db")
# 有效对局时间戳下界（2020-01-01 毫秒时间戳），彻底拒绝缺失时间戳 (0) 的异常对局
MIN_VALID_TS_MS = 1_577_836_800_000
# 胜率聚合质量门控：仅统计中高分及以上正常结束对局（排除重开/早投/挂机4v5/低分段乱选噪声）
META_MIN_NORMAL_DURATION_SEC = 480    # >= 8 分钟（海斗 3 分重开、至少完整经历前两轮海克斯）
META_HIGH_MMR_THRESHOLD = 1500        # 对局平均海斗分 >= 1500（全服前 ~47%，过滤后一半低分休闲局，兼顾中段与中高分）
META_HIGH_MMR_MIN_SCORED = 6          # 本局至少 6 名玩家命中全服快照才认定为高置信中高分局
META_HIGH_MMR_SUFFIX = "@H"           # 纯净中高分正常局补丁桶后缀（如 "16.24@H"），与历史全分段物理隔离
META_HIGH_MMR_MIN_GAMES = 50000       # @H 纯净桶自动接管门槛（5万场时主流英雄与绝大多数海克斯跨过 837 场推荐线，未满前用全量桶兜底）

# 海斗「荣誉嘉宾(五杀乐队)」被动事件占位符 ID（非玩家 3/7/11/15 级三选一海克斯，却会霸占 playerAugment1..2 顶偏真实槽位）
_NON_PICK_EVENT_AUG_IDS: Set[str] = {"3176", "3170", "3171", "3172", "3173"}


def _extract_real_player_augments(st: dict) -> List[Tuple[int, str]]:
    """遍历 playerAugment1..6，过滤荣誉嘉宾被动事件占位 ID，将玩家真实选牌按先后重编为 slot 1..4。"""
    out: List[Tuple[int, str]] = []
    seen: Set[str] = set()
    real_slot = 0
    for raw_slot in range(1, 7):
        aid_raw = st.get(f"playerAugment{raw_slot}") or 0
        aid = str(aid_raw).strip()
        if not aid or aid == "0" or aid in _NON_PICK_EVENT_AUG_IDS or aid in seen:
            continue
        seen.add(aid)
        real_slot += 1
        out.append((real_slot, aid))
        if real_slot >= 4:
            break
    return out


def is_hex_aram_game(g: dict) -> bool:
    """严格仅识别海克斯大乱斗 (KIWI / queueId=2400)，绝不混入普通极地大乱斗 (450/ARAM)"""
    gm = str(g.get("gameMode") or "").upper()
    qid = int(g.get("queueId") or 0)
    return gm == "KIWI" or qid == 2400


def is_normal_completed_hex_game(g: dict) -> bool:
    """
    严格判定是否为「正常结束」的海克斯大乱斗对局（专用于英雄/成装/海克斯胜率聚合）：
    1. 属于海克斯大乱斗 (KIWI / 2400) 且对局时长 >= 8 分钟 (480s)；
    2. endOfGameResult 若存在必须为 GameComplete（排除异常中断/重开）；
    3. 全场 10 人无任何人触发提前投降/重开/挂机投降或 AFK 逃跑（排除 4v5 残局，保留中后期正常决胜投降防幸存者偏差）。
    """
    if not is_hex_aram_game(g):
        return False
    if int(g.get("gameDuration") or 0) < META_MIN_NORMAL_DURATION_SEC:
        return False
    eor = str(g.get("endOfGameResult") or "").strip()
    if eor and eor != "GameComplete":
        return False
    parts = g.get("participants") or []
    if len(parts) < 6:
        return False
    for part in parts:
        st = part.get("stats") or {}
        if (
            st.get("gameEndedInEarlySurrender")
            or st.get("teamEarlySurrendered")
            or st.get("gameEndedInIGNBSurrender")
            or st.get("wasAfk")
        ):
            return False
    return True


def extract_hex_edge_from_game(g: dict) -> Optional[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]:
    """从完整对局字典提取海克斯大乱斗超边 (game_id, game_creation_ms, members_sorted, winners_sorted)"""
    if not is_hex_aram_game(g):
        return None
    if int(g.get("gameDuration") or 0) < 240:
        return None
    gid = int(g.get("gameId") or 0)
    gc = int(g.get("gameCreation") or 0)
    max_valid_ts_ms = int(time.time() * 1000) + 86400 * 1000
    if not gid or gc < MIN_VALID_TS_MS or gc > max_valid_ts_ms:
        return None
    pid_to_pu: Dict[int, str] = {}
    for ident in g.get("participantIdentities") or []:
        pid = int(ident.get("participantId") or 0)
        pu = str((ident.get("player") or {}).get("puuid") or "").strip()
        if pid and pu:
            pid_to_pu[pid] = pu
    members = tuple(sorted(set(pid_to_pu.values())))
    if len(members) < 6:
        return None
    winners_set: Set[str] = set()
    for part in g.get("participants") or []:
        if (part.get("stats") or {}).get("win"):
            pu = pid_to_pu.get(int(part.get("participantId") or 0), "")
            if pu:
                winners_set.add(pu)
    return (gid, gc, members, tuple(sorted(winners_set)))


@dataclass
class CachedHaidouScore:
    region: str
    puuid: str
    display_name: str
    mmr: Optional[int]
    ci_low: int
    ci_high: int
    confidence_label: str
    source_text: str
    games_count: int
    latest_game_id: int = 0
    is_full_profile: bool = True


class HaidouCacheDB:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        self._db_dir = os.path.dirname(os.path.abspath(self.db_path))
        self._lock = threading.Lock()
        self._bin_lock = threading.Lock()
        self._bin_readers: Dict[str, Tuple[float, BinarySnapshotReader]] = {}
        self._snap_avail_cache: Dict[str, Tuple[float, bool]] = {}
        # 扩展聚合上下文（由 data_loader 注入：官方装备分类/价格、英雄原型与伤害/坦克标签）
        self._meta_item_categories: Dict[str, List[str]] = {}
        self._meta_item_prices: Dict[str, int] = {}
        self._meta_hero_arch: Dict[str, str] = {}
        # hero_id -> (is_tank, phys_ratio, magic_ratio[, is_high_heal])
        self._meta_hero_comp: Dict[str, Tuple[Any, ...]] = {}
        self._wal_write_ops: int = 0
        self._last_wal_ckpt_ts: float = 0.0
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._init_schema()

    def set_meta_context(
        self,
        item_categories: Optional[Dict[str, List[str]]] = None,
        item_prices: Optional[Dict[str, int]] = None,
        hero_arch_map: Optional[Dict[str, str]] = None,
        hero_comp_map: Optional[Dict[str, Tuple[Any, ...]]] = None,
    ) -> None:
        """注入官方装备分类/价格及英雄原型/阵容属性，使采集旁路与回填自动产出流派、原型双卡与敌方克制实测聚合。"""
        if item_categories is not None:
            self._meta_item_categories = dict(item_categories)
        if item_prices is not None:
            self._meta_item_prices = dict(item_prices)
        if hero_arch_map is not None:
            self._meta_hero_arch = dict(hero_arch_map)
        if hero_comp_map is not None:
            self._meta_hero_comp = dict(hero_comp_map)

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA auto_vacuum=INCREMENTAL;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA wal_autocheckpoint=1000;")
            cur.execute("PRAGMA journal_size_limit=134217728;")  # 128MB WAL 上限，杜绝挂机长跑把 -wal 滚到数十 GB
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS game_details_v2 (
                    region TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    json_text BLOB NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (region, game_id)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_game_details_reg_upd
                ON game_details_v2 (region, updated_at DESC);
                """
            )
            # 清理历史废弃表（不再保存任何排位数据）
            cur.execute("DROP TABLE IF EXISTS ranked_anchors_v2;")
            cur.execute("DROP TABLE IF EXISTS ranked_anchors;")
            cur.execute("DROP TABLE IF EXISTS deep_haidou_scores;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS hero_item_agg_v1 (
                    region TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, hero_id, item_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS hero_tot_agg_v1 (
                    region TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, hero_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS item_agg_games_v1 (
                    region TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    PRIMARY KEY (region, game_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS hero_aug_agg_v1 (
                    region TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    aug_id TEXT NOT NULL,
                    slot_idx INTEGER NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, hero_id, aug_id, slot_idx)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS aug_pair_agg_v1 (
                    region TEXT NOT NULL,
                    aug_a TEXT NOT NULL,
                    aug_b TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, aug_a, aug_b)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS aug_agg_games_v1 (
                    region TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    PRIMARY KEY (region, game_id)
                );
                """
            )
            # 按国服补丁主版本 (如 16.24) 分桶的三合一增量聚合表（英雄胜率/选率 + 成装 + 海克斯/双卡）
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_tot_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_item_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, item_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_aug_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    aug_id TEXT NOT NULL,
                    slot_idx INTEGER NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, aug_id, slot_idx)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_aug_pair_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    aug_a TEXT NOT NULL,
                    aug_b TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, aug_a, aug_b)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_meta_games_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    PRIMARY KEY (region, patch, game_id)
                );
                """
            )
            # 扩展纯数据聚合表（流派基准 + 流派×海克斯 + 原型分桶双卡 + 实测敌方阵容克制 + 独立幂等去重表）
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_style_tot_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    style TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, style)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_style_aug_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    style TEXT NOT NULL,
                    aug_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, style, aug_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_arch_pair_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    arch TEXT NOT NULL,
                    aug_a TEXT NOT NULL,
                    aug_b TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, arch, aug_a, aug_b)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_matchup_aug_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    aug_id TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, aug_id, tag)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_ext_games_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    PRIMARY KEY (region, patch, game_id)
                );
                """
            )
            # 动态出装纯数据聚合表（流派成装 + 海克斯×成装 + 敌方阵容克制成装 + 独立幂等去重）
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_style_item_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    style TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, style, item_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_aug_item_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    aug_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, aug_id, item_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_hero_matchup_item_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    hero_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    games INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (region, patch, hero_id, item_id, tag)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS patch_item_ext_games_v1 (
                    region TEXT NOT NULL,
                    patch TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    PRIMARY KEY (region, patch, game_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS hyperedges_v1 (
                    region TEXT NOT NULL,
                    game_id INTEGER NOT NULL,
                    game_creation INTEGER NOT NULL,
                    members_csv TEXT NOT NULL,
                    winners_csv TEXT NOT NULL,
                    PRIMARY KEY (region, game_id)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_hyperedges_reg_time
                ON hyperedges_v1 (region, game_creation DESC);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS crawled_players_v1 (
                    region TEXT NOT NULL,
                    puuid TEXT NOT NULL,
                    last_crawled_at INTEGER NOT NULL,
                    games_found INTEGER NOT NULL,
                    PRIMARY KEY (region, puuid)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS spectral_snapshot_v1 (
                    region TEXT NOT NULL,
                    puuid TEXT NOT NULL,
                    axis_val REAL NOT NULL,
                    mmr INTEGER,
                    ci_low INTEGER NOT NULL,
                    ci_high INTEGER NOT NULL,
                    confidence_label TEXT NOT NULL,
                    games_count INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (region, puuid)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS spectral_snapshot_meta (
                    region TEXT PRIMARY KEY,
                    built_at INTEGER NOT NULL,
                    total_edges INTEGER NOT NULL,
                    total_players INTEGER NOT NULL,
                    scored_players INTEGER NOT NULL,
                    lambda2 REAL NOT NULL,
                    win_t_stat REAL NOT NULL,
                    sorted_axes_json TEXT NOT NULL,
                    lcc_ratio REAL NOT NULL DEFAULT 1.0,
                    axis_agreement REAL NOT NULL DEFAULT 0.0
                );
                """
            )
            # 增量兼容迁移：保留已有真实库数据，补充质检指标列
            cols = {
                str(r[1]) for r in cur.execute("PRAGMA table_info(spectral_snapshot_meta)").fetchall()
            }
            if "lcc_ratio" not in cols:
                cur.execute(
                    "ALTER TABLE spectral_snapshot_meta ADD COLUMN lcc_ratio REAL NOT NULL DEFAULT 1.0"
                )
            if "axis_agreement" not in cols:
                cur.execute(
                    "ALTER TABLE spectral_snapshot_meta ADD COLUMN axis_agreement REAL NOT NULL DEFAULT 0.0"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS spectral_haidou_scores_v3 (
                    region TEXT NOT NULL,
                    puuid TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    mmr INTEGER,
                    ci_low INTEGER NOT NULL,
                    ci_high INTEGER NOT NULL,
                    confidence_label TEXT NOT NULL,
                    source_text TEXT NOT NULL,
                    games_count INTEGER NOT NULL,
                    latest_game_id INTEGER NOT NULL DEFAULT 0,
                    is_full_profile INTEGER NOT NULL DEFAULT 1,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (region, puuid)
                );
                """
            )
            self._conn.commit()

    def _maybe_checkpoint_wal_locked(self, force_truncate: bool = False) -> None:
        """在持写锁且事务已提交后，周期性执行无阻塞 WAL checkpoint 或收尾截断，杜绝 -wal 无限膨胀。"""
        now_t = time.monotonic()
        if not force_truncate:
            self._wal_write_ops += 1
            if self._wal_write_ops < 150 or (now_t - self._last_wal_ckpt_ts) < 180.0:
                return
        self._wal_write_ops = 0
        self._last_wal_ckpt_ts = now_t
        try:
            mode = "TRUNCATE" if force_truncate else "PASSIVE"
            self._conn.execute(f"PRAGMA wal_checkpoint({mode});")
        except Exception:
            pass

    def close(self) -> None:
        with self._bin_lock:
            for _mt, rd in list(self._bin_readers.values()):
                try:
                    rd.close()
                except Exception:
                    pass
            self._bin_readers.clear()
        with self._lock:
            self._maybe_checkpoint_wal_locked(force_truncate=True)
            try:
                self._conn.close()
            except Exception:
                pass

    def _get_bin_reader_if_preferred(self, region: str) -> Optional[BinarySnapshotReader]:
        """
        优先使用同目录紧凑只读二进制快照 (snapshot_<region>.bin, mmap 零内存二分秒查)：
        - 全程脱离主写锁 self._lock（改用 _bin_lock + WAL 只读连接），绝不被后台重建写库阻塞；
        - 若本地 SQLite 尚无快照，或二进制快照比本地 SQLite 更新，则透明走只读二进制；
        - 若本机已自行重建更新的本地 SQLite 快照，则自动优先使用本地最新 SQLite。
        """
        reg = (region or "HN1").upper()
        bin_path = os.path.join(self._db_dir, f"snapshot_{reg.lower()}.bin")
        if not os.path.exists(bin_path):
            return None
        try:
            mtime = os.path.getmtime(bin_path)
        except OSError:
            return None

        with self._bin_lock:
            cached = self._bin_readers.get(reg)
            if cached is None or abs(cached[0] - mtime) > 1e-6:
                if cached is not None:
                    try:
                        cached[1].close()
                    except Exception:
                        pass
                try:
                    rd = BinarySnapshotReader(bin_path)
                except Exception:
                    self._bin_readers.pop(reg, None)
                    return None
                self._bin_readers[reg] = (mtime, rd)
            else:
                rd = cached[1]

        sql_built_at = 0
        sql_edges = 0
        conn_ro = self._open_readonly_conn()
        try:
            row = conn_ro.execute(
                "SELECT built_at, total_edges FROM spectral_snapshot_meta WHERE region = ?", (reg,)
            ).fetchone()
            if row:
                sql_built_at = int(row[0] or 0)
                sql_edges = int(row[1] or 0)
        except Exception:
            sql_built_at = 0
            sql_edges = 0
        finally:
            conn_ro.close()

        # 防退化保护：仅当本地 SQLite 快照既更新且规模不显著缩水 (>=50% .bin 场次)，或 .bin 已超30天过期时才接管；
        # 彻底杜绝便携包用户用刚采的几万场小库误重建顶掉内置数百万场高精度只读快照。
        bin_edges = int(rd.meta.get("total_edges") or 0)
        bin_expired = bool(rd.built_at > 0 and (time.time() - rd.built_at) > 30 * 86400)
        if sql_built_at > 0 and sql_built_at >= rd.built_at:
            if bin_edges <= 0 or sql_edges >= int(bin_edges * 0.50) or (bin_expired and sql_edges >= 15000):
                return None
        return rd

    @staticmethod
    def _decode_game_payload(raw) -> Optional[dict]:
        """透明兼容 zlib 压缩 BLOB 与历史未压缩 TEXT JSON"""
        if raw is None:
            return None
        try:
            if isinstance(raw, (bytes, bytearray, memoryview)):
                b = bytes(raw)
                if b.startswith((b"x\x9c", b"x\x01", b"x\xda", b"x^")):
                    b = zlib.decompress(b)
                return json.loads(b.decode("utf-8"))
            return json.loads(raw)
        except Exception:
            return None

    @staticmethod
    def _encode_game_payload(g: dict) -> bytes:
        raw = json.dumps(g, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return zlib.compress(raw, level=6)

    # ---------------- 单场 10 人详单压缩缓存（仅海斗 + 30天/1万场上限定期淘汰） ----------------
    def get_game_detail(self, region: str, game_id: int) -> Optional[dict]:
        if not game_id:
            return None
        reg = (region or "HN1").upper()
        with self._lock:
            row = self._conn.execute(
                "SELECT json_text FROM game_details_v2 WHERE region = ? AND game_id = ?",
                (reg, int(game_id)),
            ).fetchone()
        if not row:
            return None
        return self._decode_game_payload(row[0])

    def get_game_details_batch(self, region: str, game_ids: List[int]) -> Dict[int, dict]:
        if not game_ids:
            return {}
        reg = (region or "HN1").upper()
        out: Dict[int, dict] = {}
        with self._lock:
            for i in range(0, len(game_ids), 200):
                chunk = [int(g) for g in game_ids[i : i + 200] if g]
                if not chunk:
                    continue
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT game_id, json_text FROM game_details_v2 WHERE region = ? AND game_id IN ({placeholders})",
                    [reg] + chunk,
                ).fetchall()
                for gid, payload in rows:
                    obj = self._decode_game_payload(payload)
                    if obj is not None:
                        out[int(gid)] = obj
        return out

    def _accumulate_item_stats_locked(self, cur, reg: str, games: List[dict], item_prices: Optional[Dict[str, int]] = None) -> int:
        """在持锁事务中将新海斗对局增量累加进 hero_item_agg_v1（仅统计成装 + 女神泪三系合并）"""
        added_games = 0
        for g in games:
            if not is_hex_aram_game(g) or int(g.get("gameDuration") or 0) < 240:
                continue
            gid = int(g.get("gameId") or 0)
            parts = g.get("participants") or []
            if not gid or len(parts) < 6:
                continue
            cur.execute(
                "INSERT OR IGNORE INTO item_agg_games_v1 (region, game_id) VALUES (?, ?)",
                (reg, gid),
            )
            if cur.rowcount <= 0:
                continue
            added_games += 1
            for part in parts:
                hid = str(part.get("championId") or "0")
                if not hid or hid == "0":
                    continue
                st = part.get("stats") or {}
                win = 1 if st.get("win") else 0
                cur.execute(
                    """
                    INSERT INTO hero_tot_agg_v1 (region, hero_id, wins, games)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT(region, hero_id) DO UPDATE SET
                        wins = wins + excluded.wins,
                        games = games + 1
                    """,
                    (reg, hid, win),
                )
                raw_iids = [st.get(f"item{i}") or 0 for i in range(6)]
                merged_completed = dedup_game_items_with_tear_merge(
                    raw_iids, completed_only=True, item_prices=item_prices
                )
                for iid in merged_completed:
                    cur.execute(
                        """
                        INSERT INTO hero_item_agg_v1 (region, hero_id, item_id, wins, games)
                        VALUES (?, ?, ?, ?, 1)
                        ON CONFLICT(region, hero_id, item_id) DO UPDATE SET
                            wins = wins + excluded.wins,
                            games = games + 1
                        """,
                        (reg, hid, iid, win),
                    )
        return added_games

    def backfill_hero_item_agg_streaming(self, region: str = "HN1", item_prices: Optional[Dict[str, int]] = None, batch_size: int = 300) -> int:
        """流式（fetchmany）将尚未聚合的历史海斗详单一次性迁移至 hero_item_agg_v1，峰值内存 <1MB"""
        reg = (region or "HN1").upper()
        conn_ro = self._open_readonly_conn()
        total_added = 0
        try:
            cur_ro = conn_ro.execute(
                """
                SELECT gd.game_id, gd.json_text
                FROM game_details_v2 gd
                LEFT JOIN item_agg_games_v1 ag
                  ON ag.region = gd.region AND ag.game_id = gd.game_id
                WHERE gd.region = ? AND ag.game_id IS NULL
                """,
                (reg,),
            )
            while True:
                rows = cur_ro.fetchmany(batch_size)
                if not rows:
                    break
                decoded = []
                for _gid, payload in rows:
                    obj = self._decode_game_payload(payload)
                    if obj is not None:
                        decoded.append(obj)
                if decoded:
                    with self._lock:
                        cur_w = self._conn.cursor()
                        total_added += self._accumulate_item_stats_locked(cur_w, reg, decoded, item_prices=item_prices)
                        self._conn.commit()
        finally:
            conn_ro.close()
        return total_added

    def _accumulate_augment_stats_locked(self, cur, reg: str, games: List[dict]) -> int:
        """
        在持锁事务中将新海斗对局的 playerAugment1..4 增量累加至 hero_aug_agg_v1 与 aug_pair_agg_v1：
        - 内存批汇总后再一次性 executemany，每批 50 场耗时 < 2ms，不存原始 JSON，磁盘极省；
        - 严格按 game_id 去重，自动同时统计分轮次槽位 (slot 1..4) 与两两真实双卡组合胜率。
        """
        added_games = 0
        hero_aug_delta: Dict[Tuple[str, str, int], List[int]] = {}
        pair_delta: Dict[Tuple[str, str], List[int]] = {}
        hero_tot_delta: Dict[str, List[int]] = {}

        for g in games:
            if not is_hex_aram_game(g) or int(g.get("gameDuration") or 0) < 240:
                continue
            gid = int(g.get("gameId") or 0)
            parts = g.get("participants") or []
            if not gid or len(parts) < 6:
                continue
            cur.execute(
                "INSERT OR IGNORE INTO aug_agg_games_v1 (region, game_id) VALUES (?, ?)",
                (reg, gid),
            )
            if cur.rowcount <= 0:
                continue
            added_games += 1
            for part in parts:
                hid = str(part.get("championId") or "0").strip()
                if not hid or hid == "0":
                    continue
                st = part.get("stats") or {}
                win = 1 if st.get("win") else 0
                aids = _extract_real_player_augments(st)
                if not aids:
                    continue
                ht = hero_tot_delta.get(hid)
                if ht is None:
                    hero_tot_delta[hid] = [win, 1]
                else:
                    ht[0] += win
                    ht[1] += 1
                for slot_i, aid in aids:
                    key = (hid, aid, slot_i)
                    rec = hero_aug_delta.get(key)
                    if rec is None:
                        hero_aug_delta[key] = [win, 1]
                    else:
                        rec[0] += win
                        rec[1] += 1
                if len(aids) >= 2:
                    only_ids = [x[1] for x in aids]
                    for i in range(len(only_ids)):
                        for j in range(i + 1, len(only_ids)):
                            a1, a2 = only_ids[i], only_ids[j]
                            pk = (a1, a2) if a1 < a2 else (a2, a1)
                            pr = pair_delta.get(pk)
                            if pr is None:
                                pair_delta[pk] = [win, 1]
                            else:
                                pr[0] += win
                                pr[1] += 1

        if hero_aug_delta:
            cur.executemany(
                """
                INSERT INTO hero_aug_agg_v1 (region, hero_id, aug_id, slot_idx, wins, games)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, hero_id, aug_id, slot_idx) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, hid, aid, slot_i, wg[0], wg[1]) for (hid, aid, slot_i), wg in hero_aug_delta.items()],
            )
        if pair_delta:
            cur.executemany(
                """
                INSERT INTO aug_pair_agg_v1 (region, aug_a, aug_b, wins, games)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(region, aug_a, aug_b) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, a1, a2, wg[0], wg[1]) for (a1, a2), wg in pair_delta.items()],
            )
        # 仅在 item_agg 未计入该场英雄总场次时补充基数；hero_aug_agg 本身即可独立按英雄汇总总胜率
        return added_games

    def _has_snapshot_locked(self, cur, reg: str) -> bool:
        """O(1) 判定当前大区是否已有全服海斗分快照（含只读二进制快照或 SQLite 快照，带 30s 缓存）。"""
        now_m = time.monotonic()
        cached = self._snap_avail_cache.get(reg)
        if cached is not None and (now_m - cached[0]) < 30.0:
            return cached[1]
        has_it = False
        if self._get_bin_reader_if_preferred(reg) is not None:
            has_it = True
        else:
            row = cur.execute(
                "SELECT 1 FROM spectral_snapshot_v1 WHERE region = ? AND mmr IS NOT NULL LIMIT 1",
                (reg,),
            ).fetchone()
            has_it = row is not None
        self._snap_avail_cache[reg] = (now_m, has_it)
        return has_it

    def _lookup_mmrs_locked(self, cur, reg: str, puuids: Iterable[str]) -> Dict[str, int]:
        """在已持有主锁 self._lock 时毫秒级批量查快照分（复用当前事务 cur 或只读 mmap，绝不重入死锁）。"""
        uniq = list(dict.fromkeys(str(p).strip() for p in puuids if p))
        if not uniq:
            return {}
        br = self._get_bin_reader_if_preferred(reg)
        if br is not None:
            raw_b = br.lookup_scores_batch(uniq)
            return {
                pu: int(v["mmr"])
                for pu, v in raw_b.items()
                if v and v.get("mmr") is not None
            }
        out: Dict[str, int] = {}
        for i in range(0, len(uniq), 400):
            chunk = uniq[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            for pu, mmr in cur.execute(
                f"SELECT puuid, mmr FROM spectral_snapshot_v1 WHERE region = ? AND mmr IS NOT NULL AND puuid IN ({ph})",
                [reg] + chunk,
            ).fetchall():
                if mmr is not None:
                    out[str(pu)] = int(mmr)
        return out

    def _accumulate_patch_meta_locked(
        self,
        cur,
        reg: str,
        games: List[dict],
        item_prices: Optional[Dict[str, int]] = None,
        min_match_mmr: int = META_HIGH_MMR_THRESHOLD,
    ) -> int:
        """
        三合一按补丁分桶内存批汇总落盘（全分段正常局 + 中高分 >=1500 正常局双桶同步更新）：
        - 过滤条件 1（始终生效）：正常结束海斗对局（时长>=8分钟、GameComplete、无早投/重开、无挂机AFK），
          所有合格正常局均计入普通全分段桶 "{patch}"（如 "16.24"），保持全分段持续保鲜与新版本快速兜底；
        - 过滤条件 2（本地已有海斗分快照时自动激活）：本局至少 6 名玩家命中快照且对局平均海斗分 >= 1500，
          同步双写一份至独立纯净桶 "{patch}@H"（如 "16.24@H"），每个桶按 (region, patch, game_id) 独立幂等去重。
        """
        normal_games: List[dict] = []
        for g in games:
            if not is_normal_completed_hex_game(g):
                continue
            gid = int(g.get("gameId") or 0)
            if not gid:
                continue
            normal_games.append(g)
        if not normal_games:
            return 0

        use_high_gate = bool(min_match_mmr > 0 and self._has_snapshot_locked(cur, reg))
        mmr_map: Dict[str, int] = {}
        if use_high_gate:
            all_pus: List[str] = []
            for g in normal_games:
                for ident in g.get("participantIdentities") or []:
                    pu = str((ident.get("player") or {}).get("puuid") or "").strip()
                    if pu:
                        all_pus.append(pu)
            mmr_map = self._lookup_mmrs_locked(cur, reg, all_pus)

        added_games = 0
        hero_tot_d: Dict[Tuple[str, str], List[int]] = {}
        hero_item_d: Dict[Tuple[str, str, str], List[int]] = {}
        hero_aug_d: Dict[Tuple[str, str, str, int], List[int]] = {}
        pair_d: Dict[Tuple[str, str, str], List[int]] = {}
        # 扩展纯数据聚合缓存（按 patch_ext_games_v1 / patch_item_ext_games_v1 独立幂等去重）
        style_tot_d: Dict[Tuple[str, str, str], List[int]] = {}
        style_aug_d: Dict[Tuple[str, str, str, str], List[int]] = {}
        arch_pair_d: Dict[Tuple[str, str, str, str], List[int]] = {}
        matchup_aug_d: Dict[Tuple[str, str, str, str], List[int]] = {}
        style_item_d: Dict[Tuple[str, str, str, str], List[int]] = {}
        aug_item_d: Dict[Tuple[str, str, str], List[int]] = {}
        matchup_item_d: Dict[Tuple[str, str, str, str], List[int]] = {}

        eff_prices = item_prices if item_prices is not None else (self._meta_item_prices or None)
        eff_cats = self._meta_item_categories or None
        hero_arch_map = self._meta_hero_arch
        hero_comp_map = self._meta_hero_comp

        def _enemy_tags_for_team(parts_list: List[dict], enemy_team_id: int) -> List[str]:
            if not hero_comp_map or not enemy_team_id:
                return []
            t_cnt = 0
            h_cnt = 0
            p_sum = 0.0
            m_sum = 0.0
            e_n = 0
            for ep in parts_list:
                if int(ep.get("teamId") or 0) != enemy_team_id:
                    continue
                ehid = str(ep.get("championId") or "0").strip()
                comp = hero_comp_map.get(ehid)
                if comp is None:
                    continue
                e_n += 1
                if comp[0]:
                    t_cnt += 1
                p_sum += float(comp[1])
                m_sum += float(comp[2])
                if len(comp) >= 4 and comp[3]:
                    h_cnt += 1
            if e_n < 3:
                return []
            tags_out: List[str] = []
            tot_r = p_sum + m_sum
            if tot_r > 0:
                if (p_sum / tot_r) >= 0.60:
                    tags_out.append("phys")
                elif (m_sum / tot_r) >= 0.60:
                    tags_out.append("magic")
            if t_cnt >= 2:
                tags_out.append("tank")
            if h_cnt >= 2:
                tags_out.append("heal")
            return tags_out

        for g in normal_games:
            gid = int(g.get("gameId") or 0)
            parts = g.get("participants") or []
            base_patch = normalize_patch_version(g.get("gameVersion")) or "ALL"
            target_patches: List[str] = [base_patch]
            if use_high_gate:
                g_mmrs: List[int] = []
                for ident in g.get("participantIdentities") or []:
                    pu = str((ident.get("player") or {}).get("puuid") or "").strip()
                    if pu and pu in mmr_map:
                        g_mmrs.append(mmr_map[pu])
                if len(g_mmrs) >= META_HIGH_MMR_MIN_SCORED and (sum(g_mmrs) / float(len(g_mmrs))) >= float(min_match_mmr):
                    hi_patch = f"{base_patch}{META_HIGH_MMR_SUFFIX}" if base_patch != "ALL" else f"ALL{META_HIGH_MMR_SUFFIX}"
                    target_patches.append(hi_patch)

            active_patches: List[str] = []
            active_ext_patches: List[str] = []
            active_item_ext_patches: List[str] = []
            for p_lbl in target_patches:
                cur.execute(
                    "INSERT OR IGNORE INTO patch_meta_games_v1 (region, patch, game_id) VALUES (?, ?, ?)",
                    (reg, p_lbl, gid),
                )
                if cur.rowcount > 0:
                    active_patches.append(p_lbl)
                cur.execute(
                    "INSERT OR IGNORE INTO patch_ext_games_v1 (region, patch, game_id) VALUES (?, ?, ?)",
                    (reg, p_lbl, gid),
                )
                if cur.rowcount > 0:
                    active_ext_patches.append(p_lbl)
                cur.execute(
                    "INSERT OR IGNORE INTO patch_item_ext_games_v1 (region, patch, game_id) VALUES (?, ?, ?)",
                    (reg, p_lbl, gid),
                )
                if cur.rowcount > 0:
                    active_item_ext_patches.append(p_lbl)
            if not active_patches and not active_ext_patches and not active_item_ext_patches:
                continue
            if active_patches:
                added_games += 1

            team_enemy_tags: Dict[int, List[str]] = {}
            if (active_ext_patches or active_item_ext_patches) and hero_comp_map:
                team_enemy_tags[100] = _enemy_tags_for_team(parts, 200)
                team_enemy_tags[200] = _enemy_tags_for_team(parts, 100)

            for part in parts:
                hid = str(part.get("championId") or "0").strip()
                if not hid or hid == "0":
                    continue
                st = part.get("stats") or {}
                win = 1 if st.get("win") else 0
                team_id = int(part.get("teamId") or 0)

                raw_iids = [st.get(f"item{i}") or 0 for i in range(6)]
                merged_completed = dedup_game_items_with_tear_merge(
                    raw_iids, completed_only=True, item_prices=eff_prices
                )

                aids = _extract_real_player_augments(st)
                pair_keys: List[Tuple[str, str]] = []
                if len(aids) >= 2:
                    only_ids = [x[1] for x in aids]
                    for i in range(len(only_ids)):
                        for j in range(i + 1, len(only_ids)):
                            a1, a2 = only_ids[i], only_ids[j]
                            pair_keys.append((a1, a2) if a1 < a2 else (a2, a1))

                for patch in active_patches:
                    hk = (patch, hid)
                    ht = hero_tot_d.get(hk)
                    if ht is None:
                        hero_tot_d[hk] = [win, 1]
                    else:
                        ht[0] += win
                        ht[1] += 1

                    for iid in merged_completed:
                        ik = (patch, hid, iid)
                        ir = hero_item_d.get(ik)
                        if ir is None:
                            hero_item_d[ik] = [win, 1]
                        else:
                            ir[0] += win
                            ir[1] += 1

                    for slot_i, aid in aids:
                        ak = (patch, hid, aid, slot_i)
                        ar = hero_aug_d.get(ak)
                        if ar is None:
                            hero_aug_d[ak] = [win, 1]
                        else:
                            ar[0] += win
                            ar[1] += 1

                    for a1, a2 in pair_keys:
                        pk = (patch, a1, a2)
                        pr = pair_d.get(pk)
                        if pr is None:
                            pair_d[pk] = [win, 1]
                        else:
                            pr[0] += win
                            pr[1] += 1

                if active_ext_patches or active_item_ext_patches:
                    b_style = classify_build_style(
                        merged_completed, item_categories=eff_cats, item_prices=eff_prices, live_state=None
                    )
                    h_arch = hero_arch_map.get(hid, "") if hero_arch_map else ""
                    e_tags = team_enemy_tags.get(team_id, ()) if team_id else ()
                    for patch in active_ext_patches:
                        if b_style:
                            sk = (patch, hid, b_style)
                            sr = style_tot_d.get(sk)
                            if sr is None:
                                style_tot_d[sk] = [win, 1]
                            else:
                                sr[0] += win
                                sr[1] += 1
                            for _si, aid in aids:
                                sak = (patch, hid, b_style, aid)
                                sar = style_aug_d.get(sak)
                                if sar is None:
                                    style_aug_d[sak] = [win, 1]
                                else:
                                    sar[0] += win
                                    sar[1] += 1
                        if h_arch and pair_keys:
                            for a1, a2 in pair_keys:
                                apk = (patch, h_arch, a1, a2)
                                apr = arch_pair_d.get(apk)
                                if apr is None:
                                    arch_pair_d[apk] = [win, 1]
                                else:
                                    apr[0] += win
                                    apr[1] += 1
                        if e_tags and aids:
                            for mtag in e_tags:
                                if mtag == "heal":
                                    continue
                                for _si, aid in aids:
                                    mk = (patch, hid, aid, mtag)
                                    mr = matchup_aug_d.get(mk)
                                    if mr is None:
                                        matchup_aug_d[mk] = [win, 1]
                                    else:
                                        mr[0] += win
                                        mr[1] += 1
                    if active_item_ext_patches and merged_completed:
                        for patch in active_item_ext_patches:
                            if b_style:
                                for iid in merged_completed:
                                    sik = (patch, hid, b_style, iid)
                                    sir = style_item_d.get(sik)
                                    if sir is None:
                                        style_item_d[sik] = [win, 1]
                                    else:
                                        sir[0] += win
                                        sir[1] += 1
                            if aids:
                                for _si, aid in aids:
                                    for iid in merged_completed:
                                        aik = (patch, aid, iid)
                                        air = aug_item_d.get(aik)
                                        if air is None:
                                            aug_item_d[aik] = [win, 1]
                                        else:
                                            air[0] += win
                                            air[1] += 1
                            if e_tags:
                                for mtag in e_tags:
                                    for iid in merged_completed:
                                        mik = (patch, hid, iid, mtag)
                                        mir = matchup_item_d.get(mik)
                                        if mir is None:
                                            matchup_item_d[mik] = [win, 1]
                                        else:
                                            mir[0] += win
                                            mir[1] += 1

        if hero_tot_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_tot_v1 (region, patch, hero_id, wins, games)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, wg[0], wg[1]) for (p, hid), wg in hero_tot_d.items()],
            )
        if hero_item_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_item_v1 (region, patch, hero_id, item_id, wins, games)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, item_id) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, iid, wg[0], wg[1]) for (p, hid, iid), wg in hero_item_d.items()],
            )
        if hero_aug_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_aug_v1 (region, patch, hero_id, aug_id, slot_idx, wins, games)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, aug_id, slot_idx) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, aid, si, wg[0], wg[1]) for (p, hid, aid, si), wg in hero_aug_d.items()],
            )
        if pair_d:
            cur.executemany(
                """
                INSERT INTO patch_aug_pair_v1 (region, patch, aug_a, aug_b, wins, games)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, aug_a, aug_b) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, a1, a2, wg[0], wg[1]) for (p, a1, a2), wg in pair_d.items()],
            )
        if style_tot_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_style_tot_v1 (region, patch, hero_id, style, wins, games)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, style) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, st_l, wg[0], wg[1]) for (p, hid, st_l), wg in style_tot_d.items()],
            )
        if style_aug_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_style_aug_v1 (region, patch, hero_id, style, aug_id, wins, games)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, style, aug_id) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, st_l, aid, wg[0], wg[1]) for (p, hid, st_l, aid), wg in style_aug_d.items()],
            )
        if arch_pair_d:
            cur.executemany(
                """
                INSERT INTO patch_arch_pair_v1 (region, patch, arch, aug_a, aug_b, wins, games)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, arch, aug_a, aug_b) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, ar, a1, a2, wg[0], wg[1]) for (p, ar, a1, a2), wg in arch_pair_d.items()],
            )
        if matchup_aug_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_matchup_aug_v1 (region, patch, hero_id, aug_id, tag, wins, games)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, aug_id, tag) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, aid, tg, wg[0], wg[1]) for (p, hid, aid, tg), wg in matchup_aug_d.items()],
            )
        if style_item_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_style_item_v1 (region, patch, hero_id, style, item_id, wins, games)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, style, item_id) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, st_l, iid, wg[0], wg[1]) for (p, hid, st_l, iid), wg in style_item_d.items()],
            )
        if aug_item_d:
            cur.executemany(
                """
                INSERT INTO patch_aug_item_v1 (region, patch, aug_id, item_id, wins, games)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, aug_id, item_id) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, aid, iid, wg[0], wg[1]) for (p, aid, iid), wg in aug_item_d.items()],
            )
        if matchup_item_d:
            cur.executemany(
                """
                INSERT INTO patch_hero_matchup_item_v1 (region, patch, hero_id, item_id, tag, wins, games)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(region, patch, hero_id, item_id, tag) DO UPDATE SET
                    wins = wins + excluded.wins,
                    games = games + excluded.games
                """,
                [(reg, p, hid, iid, tg, wg[0], wg[1]) for (p, hid, iid, tg), wg in matchup_item_d.items()],
            )
        return added_games

    @staticmethod
    def _get_distinct_patches_skip_scan(conn: sqlite3.Connection, table_name: str, reg: str) -> List[str]:
        """利用主键 (region, patch, game_id) 做递归 CTE 索引跳跃扫描求不重复 patch，220 万行表耗时 <3ms。"""
        if table_name not in ("patch_meta_games_v1", "patch_ext_games_v1", "patch_item_ext_games_v1"):
            raise ValueError(f"Unsupported patch games table: {table_name}")
        rows = conn.execute(
            f"""
            WITH RECURSIVE dp(p) AS (
                SELECT MIN(patch) FROM {table_name} WHERE region = ?
                UNION ALL
                SELECT (SELECT MIN(patch) FROM {table_name} WHERE region = ? AND patch > p)
                FROM dp WHERE p IS NOT NULL
            )
            SELECT p FROM dp WHERE p IS NOT NULL
            """,
            (reg, reg),
        ).fetchall()
        return [str(r[0]) for r in rows if r and r[0] is not None]

    def _backfill_patch_table_via_skip_scan(
        self, table_name: str, region: str = "HN1", batch_size: int = 300
    ) -> int:
        """
        使用索引跳跃扫描 + 主键 (region, patch, game_id) 精确分批反查 game_details_v2 缺失局：
        彻底消灭无 patch 约束的 NOT EXISTS 导致的百亿次嵌套全扫（25分钟 -> 0.19秒），同时杜绝长读快照卡死 WAL 回收。
        """
        reg = (region or "HN1").upper()
        conn_ro = self._open_readonly_conn()
        missing_gids: List[int] = []
        try:
            all_gids = [
                int(r[0])
                for r in conn_ro.execute(
                    "SELECT game_id FROM game_details_v2 WHERE region = ?", (reg,)
                ).fetchall()
            ]
            if not all_gids:
                return 0
            patches = self._get_distinct_patches_skip_scan(conn_ro, table_name, reg)
            covered: Set[int] = set()
            for p_lbl in patches:
                for i in range(0, len(all_gids), 500):
                    chunk = all_gids[i : i + 500]
                    ph = ",".join("?" for _ in chunk)
                    for (gid,) in conn_ro.execute(
                        f"SELECT game_id FROM {table_name} WHERE region = ? AND patch = ? AND game_id IN ({ph})",
                        [reg, p_lbl] + chunk,
                    ).fetchall():
                        covered.add(int(gid))
            missing_gids = [g for g in all_gids if g not in covered]
        finally:
            conn_ro.close()

        if not missing_gids:
            return 0

        total_batched = 0
        step = max(50, int(batch_size or 300))
        for i in range(0, len(missing_gids), step):
            chunk = missing_gids[i : i + step]
            ph = ",".join("?" for _ in chunk)
            conn_b = self._open_readonly_conn()
            try:
                rows = conn_b.execute(
                    f"SELECT game_id, json_text FROM game_details_v2 WHERE region = ? AND game_id IN ({ph})",
                    [reg] + chunk,
                ).fetchall()
            finally:
                conn_b.close()
            decoded = []
            for _gid, payload in rows:
                obj = self._decode_game_payload(payload)
                if obj is not None:
                    decoded.append(obj)
            if decoded:
                with self._lock:
                    cur_w = self._conn.cursor()
                    self._accumulate_patch_meta_locked(cur_w, reg, decoded)
                    self._conn.commit()
                total_batched += len(decoded)
        return total_batched

    def backfill_patch_item_ext_streaming(self, region: str = "HN1", batch_size: int = 300) -> int:
        """流式将 game_details_v2 中尚未写入出装扩展表 (patch_item_ext_games_v1) 的历史正常对局无损回填。"""
        return self._backfill_patch_table_via_skip_scan("patch_item_ext_games_v1", region=region, batch_size=batch_size)

    def backfill_patch_ext_meta_streaming(self, region: str = "HN1", batch_size: int = 300) -> int:
        """流式将 game_details_v2 中尚未写入扩展聚合表 (patch_ext_games_v1) 的历史正常对局无损回填。"""
        return self._backfill_patch_table_via_skip_scan("patch_ext_games_v1", region=region, batch_size=batch_size)

    def accumulate_meta_stats_batch(
        self,
        region: str,
        games: List[dict],
        item_prices: Optional[Dict[str, int]] = None,
    ) -> int:
        """供爬虫旁路调用的三合一增量聚合入口（同时更新按版本分桶表与兼容全量表）"""
        if not games:
            return 0
        reg = (region or "HN1").upper()
        with self._lock:
            cur = self._conn.cursor()
            added_p = self._accumulate_patch_meta_locked(cur, reg, games, item_prices=item_prices)
            added_i = self._accumulate_item_stats_locked(cur, reg, games, item_prices=item_prices)
            added_a = self._accumulate_augment_stats_locked(cur, reg, games)
            if added_p > 0 or added_i > 0 or added_a > 0:
                self._conn.commit()
            return max(added_p, added_a, added_i)

    def load_patch_meta_stats(
        self,
        region: str = "HN1",
        target_patch: str = "",
        min_patch_games: int = 500,
        min_high_games: int = META_HIGH_MMR_MIN_GAMES,
    ) -> dict:
        """
        优先读取目标补丁的纯净中/高分正常局分桶（如 '16.24@H'，对局均分>=1500且正常打完）：
        - 若中高分桶已达标 (>= min_high_games，或无普通桶且 >= min_patch_games) 则全面接管；
        - 刚起步收集未满 min_high_games 时平滑暂用同版本普通桶兜底，避免换版本或刚升级首日空窗。
        """
        reg = (region or "HN1").upper()
        want_p = normalize_patch_version(target_patch)
        conn_ro = self._open_readonly_conn()
        try:
            patch_counts: Dict[str, int] = {}
            for p_str, cnt in conn_ro.execute(
                "SELECT patch, COUNT(*) FROM patch_meta_games_v1 WHERE region = ? GROUP BY patch", (reg,)
            ).fetchall():
                patch_counts[str(p_str)] = int(cnt or 0)

            chosen_patch = ""
            if want_p:
                hi_key = f"{want_p}{META_HIGH_MMR_SUFFIX}"
                hi_cnt = patch_counts.get(hi_key, 0)
                base_cnt = patch_counts.get(want_p, 0)
                if hi_cnt >= int(min_high_games) or (hi_cnt >= int(min_patch_games) and base_cnt < int(min_patch_games)):
                    chosen_patch = hi_key
                elif base_cnt >= int(min_patch_games):
                    chosen_patch = want_p
            else:
                def _ver_key(p_lbl: str):
                    is_h = 1 if p_lbl.endswith(META_HIGH_MMR_SUFFIX) else 0
                    core = p_lbl[: -len(META_HIGH_MMR_SUFFIX)] if is_h else p_lbl
                    if core == "ALL" or "." not in core or not all(x.isdigit() for x in core.split(".")):
                        return None
                    return tuple(int(x) for x in core.split(".")) + (is_h,)

                cands = []
                for p, c in patch_counts.items():
                    vk = _ver_key(p)
                    if vk is None:
                        continue
                    need = int(min_high_games) if vk[-1] == 1 else int(min_patch_games)
                    if c >= need:
                        cands.append((vk, p, c))
                if not cands:
                    for p, c in patch_counts.items():
                        vk = _ver_key(p)
                        if vk is not None and c >= int(min_patch_games):
                            cands.append((vk, p, c))
                if cands:
                    cands.sort(reverse=True)
                    chosen_patch = cands[0][1]

            if chosen_patch:
                tot_g = patch_counts.get(chosen_patch, 0)
                hero_tot: Dict[str, Tuple[int, int]] = {}
                hero_items: Dict[str, Dict[str, Tuple[int, int]]] = {}
                hero_aug: Dict[str, Dict[str, Dict[int, Tuple[int, int]]]] = {}
                pair_agg: Dict[Tuple[str, str], Tuple[int, int]] = {}
                hero_style_tot: Dict[str, Dict[str, Tuple[int, int]]] = {}
                hero_style_aug: Dict[str, Dict[str, Dict[str, Tuple[int, int]]]] = {}
                arch_pair_agg: Dict[str, Dict[Tuple[str, str], Tuple[int, int]]] = {}
                hero_matchup_aug: Dict[str, Dict[str, Dict[str, Tuple[int, int]]]] = {}
                hero_style_items: Dict[str, Dict[str, Dict[str, Tuple[int, int]]]] = {}
                aug_items: Dict[str, Dict[str, Tuple[int, int]]] = {}
                hero_matchup_items: Dict[str, Dict[str, Dict[str, Tuple[int, int]]]] = {}
                for hid, w, g in conn_ro.execute(
                    "SELECT hero_id, wins, games FROM patch_hero_tot_v1 WHERE region = ? AND patch = ?",
                    (reg, chosen_patch),
                ).fetchall():
                    hero_tot[str(hid)] = (int(w), int(g))
                for hid, iid, w, g in conn_ro.execute(
                    "SELECT hero_id, item_id, wins, games FROM patch_hero_item_v1 WHERE region = ? AND patch = ?",
                    (reg, chosen_patch),
                ).fetchall():
                    hero_items.setdefault(str(hid), {})[str(iid)] = (int(w), int(g))
                for hid, aid, si, w, g in conn_ro.execute(
                    "SELECT hero_id, aug_id, slot_idx, wins, games FROM patch_hero_aug_v1 WHERE region = ? AND patch = ?",
                    (reg, chosen_patch),
                ).fetchall():
                    hero_aug.setdefault(str(hid), {}).setdefault(str(aid), {})[int(si)] = (int(w), int(g))
                for a1, a2, w, g in conn_ro.execute(
                    "SELECT aug_a, aug_b, wins, games FROM patch_aug_pair_v1 WHERE region = ? AND patch = ? AND games >= 30",
                    (reg, chosen_patch),
                ).fetchall():
                    pair_agg[(str(a1), str(a2))] = (int(w), int(g))
                try:
                    for hid, st_l, w, g in conn_ro.execute(
                        "SELECT hero_id, style, wins, games FROM patch_hero_style_tot_v1 WHERE region = ? AND patch = ?",
                        (reg, chosen_patch),
                    ).fetchall():
                        hero_style_tot.setdefault(str(hid), {})[str(st_l)] = (int(w), int(g))
                    for hid, st_l, aid, w, g in conn_ro.execute(
                        "SELECT hero_id, style, aug_id, wins, games FROM patch_hero_style_aug_v1 WHERE region = ? AND patch = ? AND games >= 10",
                        (reg, chosen_patch),
                    ).fetchall():
                        hero_style_aug.setdefault(str(hid), {}).setdefault(str(st_l), {})[str(aid)] = (int(w), int(g))
                    for ar, a1, a2, w, g in conn_ro.execute(
                        "SELECT arch, aug_a, aug_b, wins, games FROM patch_arch_pair_v1 WHERE region = ? AND patch = ? AND games >= 30",
                        (reg, chosen_patch),
                    ).fetchall():
                        arch_pair_agg.setdefault(str(ar), {})[(str(a1), str(a2))] = (int(w), int(g))
                    for hid, aid, tg, w, g in conn_ro.execute(
                        "SELECT hero_id, aug_id, tag, wins, games FROM patch_hero_matchup_aug_v1 WHERE region = ? AND patch = ? AND games >= 15",
                        (reg, chosen_patch),
                    ).fetchall():
                        hero_matchup_aug.setdefault(str(hid), {}).setdefault(str(aid), {})[str(tg)] = (int(w), int(g))
                    for hid, st_l, iid, w, g in conn_ro.execute(
                        "SELECT hero_id, style, item_id, wins, games FROM patch_hero_style_item_v1 WHERE region = ? AND patch = ? AND games >= 10",
                        (reg, chosen_patch),
                    ).fetchall():
                        hero_style_items.setdefault(str(hid), {}).setdefault(str(st_l), {})[str(iid)] = (int(w), int(g))
                    for aid, iid, w, g in conn_ro.execute(
                        "SELECT aug_id, item_id, wins, games FROM patch_aug_item_v1 WHERE region = ? AND patch = ? AND games >= 20",
                        (reg, chosen_patch),
                    ).fetchall():
                        aug_items.setdefault(str(aid), {})[str(iid)] = (int(w), int(g))
                    for hid, iid, tg, w, g in conn_ro.execute(
                        "SELECT hero_id, item_id, tag, wins, games FROM patch_hero_matchup_item_v1 WHERE region = ? AND patch = ? AND games >= 15",
                        (reg, chosen_patch),
                    ).fetchall():
                        hero_matchup_items.setdefault(str(hid), {}).setdefault(str(iid), {})[str(tg)] = (int(w), int(g))
                except Exception:
                    pass
                return {
                    "patch": chosen_patch,
                    "patch_games": tot_g,
                    "hero_tot": hero_tot,
                    "hero_items": hero_items,
                    "hero_aug": hero_aug,
                    "pair_agg": pair_agg,
                    "hero_style_tot": hero_style_tot,
                    "hero_style_aug": hero_style_aug,
                    "arch_pair_agg": arch_pair_agg,
                    "hero_matchup_aug": hero_matchup_aug,
                    "hero_style_items": hero_style_items,
                    "aug_items": aug_items,
                    "hero_matchup_items": hero_matchup_items,
                }
        finally:
            conn_ro.close()

        hero_tot_f, hero_items_f = self.load_hero_item_agg(reg)
        aug_g_f, hero_aug_f, pair_f = self.load_hero_aug_agg(reg)
        est_games = max(aug_g_f, sum(v[1] for v in hero_tot_f.values()) // 10)
        return {
            "patch": "",
            "patch_games": est_games,
            "hero_tot": hero_tot_f,
            "hero_items": hero_items_f,
            "hero_aug": hero_aug_f,
            "pair_agg": pair_f,
        }

    def accumulate_augment_stats_batch(self, region: str, games: List[dict]) -> int:
        """供爬虫与战绩入库旁路调用的零负担海克斯胜率增量聚合入口"""
        if not games:
            return 0
        reg = (region or "HN1").upper()
        with self._lock:
            cur = self._conn.cursor()
            added = self._accumulate_augment_stats_locked(cur, reg, games)
            if added > 0:
                self._conn.commit()
            return added

    def backfill_hero_aug_agg_streaming(self, region: str = "HN1", batch_size: int = 300) -> int:
        """流式（fetchmany）将尚未聚合的历史海斗详单迁移至 hero_aug_agg_v1 / aug_pair_agg_v1"""
        reg = (region or "HN1").upper()
        conn_ro = self._open_readonly_conn()
        total_added = 0
        try:
            cur_ro = conn_ro.execute(
                """
                SELECT gd.game_id, gd.json_text
                FROM game_details_v2 gd
                LEFT JOIN aug_agg_games_v1 ag
                  ON ag.region = gd.region AND ag.game_id = gd.game_id
                WHERE gd.region = ? AND ag.game_id IS NULL
                """,
                (reg,),
            )
            while True:
                rows = cur_ro.fetchmany(batch_size)
                if not rows:
                    break
                decoded = []
                for _gid, payload in rows:
                    obj = self._decode_game_payload(payload)
                    if obj is not None:
                        decoded.append(obj)
                if decoded:
                    with self._lock:
                        cur_w = self._conn.cursor()
                        total_added += self._accumulate_augment_stats_locked(cur_w, reg, decoded)
                        self._conn.commit()
        finally:
            conn_ro.close()
        return total_added

    def load_hero_aug_agg(
        self, region: str = "HN1"
    ) -> Tuple[int, Dict[str, Dict[str, Dict[int, Tuple[int, int]]]], Dict[Tuple[str, str], Tuple[int, int]]]:
        """WAL 只读连接毫秒级读取持久化海克斯聚合表，返回 (累计对局数, hero->aug->slot->(w,g), (a,b)->(w,g))"""
        reg = (region or "HN1").upper()
        hero_aug: Dict[str, Dict[str, Dict[int, Tuple[int, int]]]] = {}
        pair_agg: Dict[Tuple[str, str], Tuple[int, int]] = {}
        agg_games_cnt = 0
        conn_ro = self._open_readonly_conn()
        try:
            row_c = conn_ro.execute(
                "SELECT COUNT(*) FROM aug_agg_games_v1 WHERE region = ?", (reg,)
            ).fetchone()
            agg_games_cnt = int(row_c[0] or 0) if row_c else 0
            for hid, aid, slot_i, w, g in conn_ro.execute(
                "SELECT hero_id, aug_id, slot_idx, wins, games FROM hero_aug_agg_v1 WHERE region = ?", (reg,)
            ).fetchall():
                hero_aug.setdefault(str(hid), {}).setdefault(str(aid), {})[int(slot_i)] = (int(w), int(g))
            for a1, a2, w, g in conn_ro.execute(
                "SELECT aug_a, aug_b, wins, games FROM aug_pair_agg_v1 WHERE region = ? AND games >= 30", (reg,)
            ).fetchall():
                pair_agg[(str(a1), str(a2))] = (int(w), int(g))
        finally:
            conn_ro.close()
        return agg_games_cnt, hero_aug, pair_agg

    def load_hero_item_agg(self, region: str = "HN1") -> Tuple[Dict[str, Tuple[int, int]], Dict[str, Dict[str, Tuple[int, int]]]]:
        """毫秒级直接读取持久化的成装聚合表（绝不扫 game_details_v2 大 JSON）"""
        reg = (region or "HN1").upper()
        hero_tot: Dict[str, Tuple[int, int]] = {}
        hero_items: Dict[str, Dict[str, Tuple[int, int]]] = {}
        conn_ro = self._open_readonly_conn()
        try:
            for hid, w, g in conn_ro.execute(
                "SELECT hero_id, wins, games FROM hero_tot_agg_v1 WHERE region = ?", (reg,)
            ).fetchall():
                hero_tot[str(hid)] = (int(w), int(g))
            for hid, iid, w, g in conn_ro.execute(
                "SELECT hero_id, item_id, wins, games FROM hero_item_agg_v1 WHERE region = ?", (reg,)
            ).fetchall():
                hero_items.setdefault(str(hid), {})[str(iid)] = (int(w), int(g))
        finally:
            conn_ro.close()
        return hero_tot, hero_items

    def put_game_details_batch(
        self,
        region: str,
        games: List[dict],
        max_rows: int = 10000,
        ttl_sec: int = 30 * 86400,
    ) -> None:
        """仅缓存海克斯大乱斗对局（zlib 压缩 BLOB，体积立降 ~80%），同步增量聚合装备并按 TTL/上限淘汰"""
        reg = (region or "HN1").upper()
        now = int(time.time())
        rows_to_insert: List[Tuple[str, int, bytes, int]] = []
        edge_rows: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
        hex_games_for_agg: List[dict] = []
        for g in games:
            if not is_hex_aram_game(g):
                continue
            gid = int(g.get("gameId") or 0)
            parts = g.get("participants") or []
            if gid and len(parts) >= 6:
                try:
                    rows_to_insert.append((reg, gid, self._encode_game_payload(g), now))
                    hex_games_for_agg.append(g)
                except Exception:
                    continue
                er = extract_hex_edge_from_game(g)
                if er is not None:
                    edge_rows.append(er)
        if rows_to_insert:
            with self._lock:
                cur = self._conn.cursor()
                cur.executemany(
                    "INSERT OR REPLACE INTO game_details_v2 (region, game_id, json_text, updated_at) VALUES (?, ?, ?, ?)",
                    rows_to_insert,
                )
                self._accumulate_item_stats_locked(cur, reg, hex_games_for_agg)
                self._accumulate_augment_stats_locked(cur, reg, hex_games_for_agg)
                self._accumulate_patch_meta_locked(cur, reg, hex_games_for_agg)
                # 自动淘汰过期 (>30天) 与超出上限 (10,000 场) 的详单，防止磁盘无限膨胀
                cutoff_ts = now - int(ttl_sec)
                cur.execute(
                    "DELETE FROM game_details_v2 WHERE region = ? AND updated_at < ?",
                    (reg, cutoff_ts),
                )
                cnt = int(
                    cur.execute("SELECT COUNT(*) FROM game_details_v2 WHERE region = ?", (reg,)).fetchone()[0]
                )
                if cnt > max_rows:
                    cur.execute(
                        """
                        DELETE FROM game_details_v2
                        WHERE region = ? AND game_id NOT IN (
                            SELECT game_id FROM game_details_v2
                            WHERE region = ? ORDER BY updated_at DESC LIMIT ?
                        )
                        """,
                        (reg, reg, int(max_rows)),
                    )
                self._conn.commit()
                self._maybe_checkpoint_wal_locked()
        if edge_rows:
            self.put_hyperedges_batch(reg, edge_rows)

    def prune_and_reclaim(
        self,
        region: str = "HN1",
        keep_days: int = 30,
        max_detail_rows: int = 10000,
    ) -> Dict[str, int]:
        """清理过期详单/超额详单/已采玩家/过期超边，并执行增量空间回收与 WAL 截断"""
        reg = (region or "HN1").upper()
        now_s = int(time.time())
        cut_s = now_s - keep_days * 86400
        cut_ms = (now_s - keep_days * 86400) * 1000
        stats = {"edges": 0, "details": 0, "crawled": 0}
        with self._lock:
            cur = self._conn.cursor()
            b = self._conn.total_changes
            cur.execute(
                "DELETE FROM hyperedges_v1 WHERE region = ? AND (game_creation < ? OR game_creation < ?)",
                (reg, MIN_VALID_TS_MS, cut_ms),
            )
            stats["edges"] = max(0, self._conn.total_changes - b)
            b = self._conn.total_changes
            cur.execute("DELETE FROM game_details_v2 WHERE region = ? AND updated_at < ?", (reg, cut_s))
            if max_detail_rows > 0:
                cnt = int(
                    cur.execute("SELECT COUNT(*) FROM game_details_v2 WHERE region = ?", (reg,)).fetchone()[0]
                )
                if cnt > max_detail_rows:
                    cur.execute(
                        """
                        DELETE FROM game_details_v2
                        WHERE region = ? AND game_id NOT IN (
                            SELECT game_id FROM game_details_v2
                            WHERE region = ? ORDER BY updated_at DESC LIMIT ?
                        )
                        """,
                        (reg, reg, int(max_detail_rows)),
                    )
            stats["details"] = max(0, self._conn.total_changes - b)
            b = self._conn.total_changes
            cur.execute("DELETE FROM crawled_players_v1 WHERE region = ? AND last_crawled_at < ?", (reg, cut_s))
            stats["crawled"] = max(0, self._conn.total_changes - b)
            self._conn.commit()
            try:
                cur.execute("PRAGMA incremental_vacuum(1000);")
                cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
        return stats

    def _total_db_files_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            try:
                if os.path.exists(p):
                    total += os.path.getsize(p)
            except OSError:
                pass
        return total

    def compact_database(
        self,
        region: str = "HN1",
        keep_days: int = 30,
        max_detail_rows: int = 10000,
        force_vacuum: bool = False,
        batch_size: int = 300,
    ) -> Dict[str, int]:
        """
        一次性安全瘦身并迁移旧库：
        1. 先流式回填 hero_item_agg_v1，确保裁剪历史详单不丢失任何海斗成装统计；
        2. 清理 game_details_v2 中残留的非海斗对局，并将历史未压缩 TEXT JSON 转为 zlib BLOB；
        3. 执行 prune_and_reclaim 裁剪过期与超上限详单；
        4. 若旧库仍处于 auto_vacuum=NONE (0)，执行一次完整 VACUUM 将页头切换为 INCREMENTAL (2)
           并真正释放空闲页与 WAL 体积，之后日常 incremental_vacuum 才会生效。
        注意：全程严格保留 hyperedges_v1 / spectral_snapshot_v1 / crawled_players_v1 有效数据。
        """
        reg = (region or "HN1").upper()
        size_before = self._total_db_files_bytes()
        backfilled = self.backfill_hero_item_agg_streaming(reg, batch_size=batch_size)

        non_kiwi_deleted = 0
        recompressed = 0
        conn_ro = self._open_readonly_conn()
        try:
            cur_ro = conn_ro.execute(
                "SELECT game_id, json_text, typeof(json_text) FROM game_details_v2 WHERE region = ?",
                (reg,),
            )
            while True:
                rows = cur_ro.fetchmany(batch_size)
                if not rows:
                    break
                del_ids: List[Tuple[str, int]] = []
                upd_rows: List[Tuple[bytes, str, int]] = []
                for gid, payload, col_type in rows:
                    obj = self._decode_game_payload(payload)
                    if obj is None or not is_hex_aram_game(obj):
                        del_ids.append((reg, int(gid)))
                        continue
                    is_compressed_blob = (
                        col_type == "blob"
                        and isinstance(payload, (bytes, bytearray, memoryview))
                        and bytes(payload[:2]) in (b"x\x9c", b"x\x01", b"x\xda", b"x^")
                    )
                    if not is_compressed_blob:
                        upd_rows.append((self._encode_game_payload(obj), reg, int(gid)))
                if del_ids or upd_rows:
                    with self._lock:
                        cur_w = self._conn.cursor()
                        if del_ids:
                            cur_w.executemany(
                                "DELETE FROM game_details_v2 WHERE region = ? AND game_id = ?",
                                del_ids,
                            )
                            non_kiwi_deleted += len(del_ids)
                        if upd_rows:
                            cur_w.executemany(
                                "UPDATE game_details_v2 SET json_text = ? WHERE region = ? AND game_id = ?",
                                upd_rows,
                            )
                            recompressed += len(upd_rows)
                        self._conn.commit()
        finally:
            conn_ro.close()

        pruned = self.prune_and_reclaim(reg, keep_days=keep_days, max_detail_rows=max_detail_rows)

        auto_vacuum_migrated = 0
        vacuum_ran = 0
        with self._lock:
            cur = self._conn.cursor()
            av_mode = int(cur.execute("PRAGMA auto_vacuum;").fetchone()[0])
            if av_mode != 2 or force_vacuum:
                cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                if av_mode != 2:
                    cur.execute("PRAGMA auto_vacuum=INCREMENTAL;")
                    auto_vacuum_migrated = 1
                self._conn.commit()
                cur.execute("VACUUM;")
                cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                vacuum_ran = 1

        size_after = self._total_db_files_bytes()
        return {
            "backfilled": int(backfilled),
            "non_kiwi_deleted": int(non_kiwi_deleted),
            "recompressed": int(recompressed),
            "edges_pruned": int(pruned.get("edges", 0)),
            "details_pruned": int(pruned.get("details", 0)),
            "crawled_pruned": int(pruned.get("crawled", 0)),
            "auto_vacuum_migrated": int(auto_vacuum_migrated),
            "vacuum_ran": int(vacuum_ran),
            "size_before_bytes": int(size_before),
            "size_after_bytes": int(size_after),
        }

    # ---------------- 独立只读 WAL 并发连接 ----------------
    def _open_readonly_conn(self) -> sqlite3.Connection:
        """
        打开独立只读 SQLite 连接（WAL 模式下支持与主连接并发读/写，全程不占用 self._lock）。
        """
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.execute("PRAGMA query_only=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    # ---------------- 轻量海克斯大乱斗超边池 hyperedges_v1 ----------------
    def put_hyperedges_batch_new(
        self,
        region: str,
        edge_rows: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]],
    ) -> List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]:
        """
        批量写入海克斯大乱斗轻量超边，精准返回本次真正新增的超边列表（避免重复 game_id 虚增内存 deg）。
        """
        if not edge_rows:
            return []
        reg = (region or "HN1").upper()
        dedup: Dict[int, Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = {}
        for gid, gc, members, winners in edge_rows:
            igid = int(gid or 0)
            igc = int(gc or 0)
            if igid and igc >= MIN_VALID_TS_MS and len(members) >= 6 and igid not in dedup:
                dedup[igid] = (igid, igc, members, winners)
        if not dedup:
            return []

        gids = list(dedup.keys())
        existing: Set[int] = set()
        with self._lock:
            for i in range(0, len(gids), 200):
                chunk = gids[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT game_id FROM hyperedges_v1 WHERE region = ? AND game_id IN ({placeholders})",
                    [reg] + chunk,
                ).fetchall()
                for (egid,) in rows:
                    existing.add(int(egid))

            new_rows = [row for igid, row in dedup.items() if igid not in existing]
            if not new_rows:
                return []
            payload = [
                (reg, igid, gc, ",".join(members), ",".join(winners))
                for igid, gc, members, winners in new_rows
            ]
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO hyperedges_v1
                (region, game_id, game_creation, members_csv, winners_csv)
                VALUES (?, ?, ?, ?, ?)
                """,
                payload,
            )
            self._conn.commit()
            self._maybe_checkpoint_wal_locked()
        return new_rows

    def put_hyperedges_batch(
        self,
        region: str,
        edge_rows: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]],
    ) -> int:
        """批量写入海克斯大乱斗轻量超边，返回本次实际新增条数"""
        return len(self.put_hyperedges_batch_new(region, edge_rows))

    def migrate_legacy_games_to_hyperedges(self, target_region: str = "HN1") -> int:
        """
        若 hyperedges_v1 在目标大区为空，一次性从 game_details_v2（含历史误存为 STAGING.NA 的记录）
        无损迁移全部有效海克斯大乱斗超边，不破坏原表。
        """
        reg = (target_region or "HN1").upper()
        with self._lock:
            has_any = self._conn.execute(
                "SELECT 1 FROM hyperedges_v1 WHERE region = ? LIMIT 1", (reg,)
            ).fetchone()
            if has_any is not None:
                return 0
            rows = self._conn.execute(
                "SELECT json_text FROM game_details_v2 WHERE region IN (?, 'STAGING.NA', 'LOCAL')",
                (reg,),
            ).fetchall()
        edge_rows: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
        for (jtxt,) in rows:
            try:
                g = json.loads(jtxt)
            except Exception:
                continue
            er = extract_hex_edge_from_game(g)
            if er is not None:
                edge_rows.append(er)
        if not edge_rows:
            return 0
        return self.put_hyperedges_batch(reg, edge_rows)

    def iter_recent_hyperedges(
        self, region: str, cutoff_ms: int, batch_size: int = 5000
    ):
        """
        流式读取近 30 天全部海克斯大乱斗超边 (gid, gc, members_csv, winners_csv)。
        使用独立只读 WAL 连接分批 fetchmany，全程 0 秒持有 self._lock，不阻塞采集写库与查分。
        """
        reg = (region or "HN1").upper()
        conn = self._open_readonly_conn()
        try:
            # 强制走主表连续顺序扫 (SCAN hyperedges_v1)，彻底杜绝走时间二级索引触发 800 万次回表
            # 与 ORDER BY game_id ASC 生成 4.5GB C盘外部排序临时文件 (etilqs_*)；谱算法对超边输入顺序无关
            cur = conn.execute(
                """
                SELECT game_id, game_creation, members_csv, winners_csv
                FROM hyperedges_v1 NOT INDEXED
                WHERE region = ? AND game_creation >= ?
                """,
                (reg, int(cutoff_ms)),
            )
            while True:
                batch = cur.fetchmany(batch_size)
                if not batch:
                    break
                for row in batch:
                    yield row
        finally:
            conn.close()

    def count_recent_hyperedges_and_degrees(
        self,
        region: str,
        cutoff_ms: int,
        batch_size: int = 5000,
        on_progress=None,
    ) -> Tuple[int, Counter]:
        """独立只读连接流式统计近 30 天全部海克斯大乱斗场次与每位玩家的出现度数（不持主锁，支持进度回调）"""
        reg = (region or "HN1").upper()
        deg: Counter = Counter()
        total = 0
        next_cb = 200_000
        conn = self._open_readonly_conn()
        try:
            cur = conn.execute(
                """
                SELECT members_csv FROM hyperedges_v1 NOT INDEXED
                WHERE region = ? AND game_creation >= ?
                """,
                (reg, int(cutoff_ms)),
            )
            while True:
                batch = cur.fetchmany(batch_size)
                if not batch:
                    break
                for (m_csv,) in batch:
                    parts = [x for x in str(m_csv).split(",") if x]
                    if len(parts) < 6:
                        continue
                    total += 1
                    for pu in parts:
                        deg[pu] += 1
                if on_progress is not None and total >= next_cb:
                    next_cb = total + 200_000
                    try:
                        on_progress(total)
                    except Exception:
                        pass
        finally:
            conn.close()
        return total, deg

    def load_recent_hyperedges(
        self, region: str, cutoff_ms: int, limit: Optional[int] = None
    ) -> List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]:
        """读取近 30 天海克斯大乱斗轻量超边 (gid, game_creation, members, winners)，默认不截断"""
        reg = (region or "HN1").upper()
        sql = (
            "SELECT game_id, game_creation, members_csv, winners_csv "
            "FROM hyperedges_v1 "
            "WHERE region = ? AND game_creation >= ? "
            "ORDER BY game_creation DESC, game_id DESC"
        )
        params: list = [reg, int(cutoff_ms)]
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
        for gid, gc, m_csv, w_csv in rows:
            members = tuple(x for x in str(m_csv).split(",") if x)
            if len(members) < 6:
                continue
            winners = tuple(x for x in str(w_csv).split(",") if x)
            out.append((int(gid), int(gc or 0), members, winners))
        return out

    def prune_expired_hyperedges(self, region: str, cutoff_ms: int) -> int:
        reg = (region or "HN1").upper()
        with self._lock:
            before = self._conn.total_changes
            self._conn.execute(
                """
                DELETE FROM hyperedges_v1
                WHERE region = ? AND game_creation < ?
                """,
                (reg, int(cutoff_ms)),
            )
            self._conn.commit()
            return max(0, self._conn.total_changes - before)

    def get_hyperedge_stats_fast(self, region: str, cutoff_ms: int) -> dict:
        """毫秒级池状态统计（走索引 COUNT + 快照 meta，绝不扫 members_csv，防止启动卡顿）"""
        reg = (region or "HN1").upper()
        conn = self._open_readonly_conn()
        try:
            total_edges = int(
                conn.execute(
                    "SELECT COUNT(*) FROM hyperedges_v1 WHERE region = ? AND game_creation >= ?",
                    (reg, int(cutoff_ms)),
                ).fetchone()[0]
            )
            crawled_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM crawled_players_v1 WHERE region = ?", (reg,)
                ).fetchone()[0]
            )
            mrow = conn.execute(
                "SELECT total_players, scored_players FROM spectral_snapshot_meta WHERE region = ?",
                (reg,),
            ).fetchone()
            tot_p = int(mrow[0]) if mrow else 0
            act_p = int(mrow[1]) if mrow else 0
        finally:
            conn.close()
        if total_edges == 0 or act_p == 0:
            br = self._get_bin_reader_if_preferred(reg)
            if br is not None:
                if total_edges == 0:
                    total_edges = int(br.meta.get("total_edges") or 0)
                if tot_p == 0:
                    tot_p = int(br.meta.get("total_players") or 0)
                if act_p == 0:
                    act_p = int(br.meta.get("scored_players") or 0)
        return {
            "total_edges": total_edges,
            "total_players": tot_p,
            "active_players_ge3": act_p,
            "crawled_players": crawled_cnt,
        }

    def get_patch_meta_progress_fast(self, region: str = "HN1", target_patch: str = "") -> dict:
        """
        毫秒级无锁只读查询当季补丁聚合表 patch_* 的实时最新进度，供采集状态条与按钮悬浮提示实时展示。
        """
        reg = (region or "HN1").upper()
        want_p = normalize_patch_version(target_patch)
        conn = self._open_readonly_conn()
        try:
            patches_avail = self._get_distinct_patches_skip_scan(conn, "patch_meta_games_v1", reg)
            patch_set = set(patches_avail)
            chosen = ""
            if want_p:
                hi_k = f"{want_p}{META_HIGH_MMR_SUFFIX}"
                if hi_k in patch_set:
                    chosen = hi_k
                elif want_p in patch_set:
                    chosen = want_p
            elif patches_avail:
                cands = []
                for p in patches_avail:
                    is_h = 1 if p.endswith(META_HIGH_MMR_SUFFIX) else 0
                    core = p[: -len(META_HIGH_MMR_SUFFIX)] if is_h else p
                    if core != "ALL" and "." in core and all(x.isdigit() for x in core.split(".")):
                        cands.append((tuple(int(x) for x in core.split(".")) + (is_h,), p))
                if cands:
                    cands.sort(reverse=True)
                    chosen = cands[0][1]
            if not chosen:
                return {
                    "patch": want_p or "",
                    "patch_games": 0,
                    "base_games": 0,
                    "heroes_total": 0,
                    "heroes_rec": 0,
                    "heroes_hi": 0,
                    "augs_total": 0,
                    "augs_rec": 0,
                    "augs_hi": 0,
                }
            base_core = chosen[: -len(META_HIGH_MMR_SUFFIX)] if chosen.endswith(META_HIGH_MMR_SUFFIX) else chosen
            chosen_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM patch_meta_games_v1 WHERE region = ? AND patch = ?",
                    (reg, chosen),
                ).fetchone()[0]
                or 0
            )
            if base_core == chosen:
                base_cnt = chosen_cnt
            elif base_core in patch_set:
                base_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM patch_meta_games_v1 WHERE region = ? AND patch = ?",
                        (reg, base_core),
                    ).fetchone()[0]
                    or 0
                )
            else:
                base_cnt = 0
            h_row = conn.execute(
                """
                SELECT COUNT(*),
                       SUM(CASE WHEN games >= 837 THEN 1 ELSE 0 END),
                       SUM(CASE WHEN games >= 3347 THEN 1 ELSE 0 END)
                FROM patch_hero_tot_v1
                WHERE region = ? AND patch = ?
                """,
                (reg, chosen),
            ).fetchone()
            a_row = conn.execute(
                """
                SELECT COUNT(*),
                       SUM(CASE WHEN tg >= 837 THEN 1 ELSE 0 END),
                       SUM(CASE WHEN tg >= 3347 THEN 1 ELSE 0 END)
                FROM (
                    SELECT SUM(games) AS tg
                    FROM patch_hero_aug_v1
                    WHERE region = ? AND patch = ?
                    GROUP BY aug_id
                )
                """,
                (reg, chosen),
            ).fetchone()
            return {
                "patch": chosen,
                "patch_games": chosen_cnt,
                "base_games": base_cnt,
                "heroes_total": int((h_row[0] if h_row else 0) or 0),
                "heroes_rec": int((h_row[1] if h_row else 0) or 0),
                "heroes_hi": int((h_row[2] if h_row else 0) or 0),
                "augs_total": int((a_row[0] if a_row else 0) or 0),
                "augs_rec": int((a_row[1] if a_row else 0) or 0),
                "augs_hi": int((a_row[2] if a_row else 0) or 0),
            }
        except Exception:
            return {
                "patch": want_p or "",
                "patch_games": 0,
                "base_games": 0,
                "heroes_total": 0,
                "heroes_rec": 0,
                "heroes_hi": 0,
                "augs_total": 0,
                "augs_rec": 0,
                "augs_hi": 0,
            }
        finally:
            conn.close()

    def get_hyperedge_stats(self, region: str, cutoff_ms: int, batch_size: int = 5000) -> dict:
        """独立只读连接流式统计超边池概况（不持主锁、不一次性 fetchall）"""
        reg = (region or "HN1").upper()
        deg: Counter = Counter()
        total_edges = 0
        conn = self._open_readonly_conn()
        try:
            crawled_cnt = conn.execute(
                "SELECT COUNT(*) FROM crawled_players_v1 WHERE region = ?", (reg,)
            ).fetchone()[0]
            cur = conn.execute(
                """
                SELECT members_csv FROM hyperedges_v1 NOT INDEXED
                WHERE region = ? AND game_creation >= ?
                """,
                (reg, int(cutoff_ms)),
            )
            while True:
                batch = cur.fetchmany(batch_size)
                if not batch:
                    break
                for (m_csv,) in batch:
                    parts = [x for x in str(m_csv).split(",") if x]
                    if len(parts) < 6:
                        continue
                    total_edges += 1
                    for pu in parts:
                        deg[pu] += 1
        finally:
            conn.close()
        return {
            "total_edges": total_edges,
            "total_players": len(deg),
            "active_players_ge3": sum(1 for c in deg.values() if c >= 3),
            "crawled_players": int(crawled_cnt),
        }

    # ---------------- 采集器断点与复采管理 ----------------
    def mark_crawled_players(self, region: str, items: List[Tuple[str, int]]) -> int:
        """写入或刷新已采玩家记录，精准返回本次真正新增入表的玩家数（避免复采虚增计数）"""
        if not items:
            return 0
        reg = (region or "HN1").upper()
        now = int(time.time())
        dedup: Dict[str, int] = {}
        for pu, cnt in items:
            if pu:
                dedup[str(pu)] = int(cnt)
        if not dedup:
            return 0
        pus = list(dedup.keys())
        existing: Set[str] = set()
        with self._lock:
            for i in range(0, len(pus), 200):
                chunk = pus[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT puuid FROM crawled_players_v1 WHERE region = ? AND puuid IN ({placeholders})",
                    [reg] + chunk,
                ).fetchall()
                for (epu,) in rows:
                    existing.add(str(epu))
            new_cnt = len(dedup) - len(existing)
            payload = [(reg, pu, now, cnt) for pu, cnt in dedup.items()]
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO crawled_players_v1
                (region, puuid, last_crawled_at, games_found)
                VALUES (?, ?, ?, ?)
                """,
                payload,
            )
            self._conn.commit()
        return max(0, new_cnt)

    def get_recently_crawled(self, region: str, recrawl_sec: int = 259200) -> Set[str]:
        """默认 3 天内已采玩家暂不重复请求，3 天后自动进入复采池保持数据更新（WAL 只读无锁）"""
        reg = (region or "HN1").upper()
        cutoff = int(time.time()) - int(recrawl_sec)
        conn_ro = self._open_readonly_conn()
        try:
            # 强制连续顺序扫主表，消除 38 万行按 (region, puuid) 索引回表随机 IO（9.4s -> 0.18s）
            rows = conn_ro.execute(
                "SELECT puuid FROM crawled_players_v1 NOT INDEXED WHERE region = ? AND last_crawled_at >= ?",
                (reg, cutoff),
            ).fetchall()
        finally:
            conn_ro.close()
        return {str(r[0]) for r in rows}

    def get_due_recrawl_puuids(
        self,
        region: str,
        recrawl_sec: int = 259200,
        min_games_found: int = 5,
        limit: int = 800,
    ) -> List[str]:
        """
        捞出满复采周期（默认 3 天）且此前活跃（上次抓到 >=5 场海斗）的到期复采玩家（WAL 只读无锁），
        按最早爬取时间升序返回，供日更模式精准收割最近 1~3 天全服最新对局。
        """
        reg = (region or "HN1").upper()
        cutoff = int(time.time()) - int(recrawl_sec)
        conn_ro = self._open_readonly_conn()
        try:
            # 强制连续顺序扫主表，杜绝 UI 主线程启动日更时触发 8 秒随机回表冻屏（8.1s -> 0.07s）
            rows = conn_ro.execute(
                """
                SELECT puuid FROM crawled_players_v1 NOT INDEXED
                WHERE region = ? AND last_crawled_at < ? AND games_found >= ?
                ORDER BY last_crawled_at ASC
                LIMIT ?
                """,
                (reg, cutoff, int(min_games_found), int(max(1, limit))),
            ).fetchall()
        finally:
            conn_ro.close()
        return [str(r[0]) for r in rows if r and r[0]]

    # ---------------- 全服冻结谱快照 ----------------
    def save_spectral_snapshot(
        self,
        region: str,
        meta: dict,
        entries: Iterable[Tuple[str, float, Optional[int], int, int, str, int]],
        batch_size: int = 50000,
    ) -> None:
        """原子事务流式分批（50,000条/批）保存全服无监督谱快照，避免百万级 list 峰值吃掉数百 MB 内存"""
        reg = (region or "HN1").upper()
        now = int(time.time())
        axes_json = json.dumps(meta.get("sorted_axes", []), separators=(",", ":"))
        sql_ins = (
            "INSERT OR REPLACE INTO spectral_snapshot_v1 "
            "(region, puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        with self._lock:
            cur = self._conn.cursor()
            # 用两条 O(log N) 覆盖索引边界查找替代全扫数百万行 WHERE region != ?
            other_reg = (
                cur.execute("SELECT 1 FROM spectral_snapshot_v1 WHERE region < ? LIMIT 1", (reg,)).fetchone()
                or cur.execute("SELECT 1 FROM spectral_snapshot_v1 WHERE region > ? LIMIT 1", (reg,)).fetchone()
            )
            if other_reg is None:
                # 单服无他区数据：无 WHERE 清表触发 SQLite O(1) Truncate Optimization，
                # 省掉数百万行逐条 B-Tree DELETE（约 2 分钟 + 数百 MB WAL），多区时安全回退按区清理
                cur.execute("DELETE FROM spectral_snapshot_v1")
            else:
                cur.execute("DELETE FROM spectral_snapshot_v1 WHERE region = ?", (reg,))
            chunk: List[Tuple] = []
            for pu, ax, mmr, lo, hi, conf, gcnt in entries:
                chunk.append((
                    reg,
                    pu,
                    float(ax),
                    int(mmr) if mmr is not None else None,
                    int(lo),
                    int(hi),
                    str(conf),
                    int(gcnt),
                    now,
                ))
                if len(chunk) >= batch_size:
                    cur.executemany(sql_ins, chunk)
                    chunk.clear()
            if chunk:
                cur.executemany(sql_ins, chunk)
                chunk.clear()
            cur.execute(
                """
                INSERT OR REPLACE INTO spectral_snapshot_meta
                (region, built_at, total_edges, total_players, scored_players,
                 lambda2, win_t_stat, sorted_axes_json, lcc_ratio, axis_agreement)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reg,
                    int(meta.get("built_at", now)),
                    int(meta.get("total_edges", 0)),
                    int(meta.get("total_players", 0)),
                    int(meta.get("scored_players", 0)),
                    float(meta.get("lambda2", 0.0)),
                    float(meta.get("win_t_stat", 0.0)),
                    axes_json,
                    float(meta.get("lcc_ratio", 1.0)),
                    float(meta.get("axis_agreement", 0.0)),
                ),
            )
            cur.execute("DELETE FROM spectral_haidou_scores_v3 WHERE region = ?", (reg,))
            self._conn.commit()
            self._snap_avail_cache.pop(reg, None)
            try:
                cur.execute("PRAGMA incremental_vacuum(200);")
            except Exception:
                pass
            self._maybe_checkpoint_wal_locked(force_truncate=True)

    def load_warmstart_axes(
        self, region: str, id_to_pu: List[str]
    ) -> Tuple[int, int, Optional[object]]:
        """
        只读流式加载本服上一次 SQLite 快照的 axis_val，直接填充到紧凑 float64 数组供 Lanczos 热启动：
        - 仅占 ~40 MB 内存（不构造数百万条目大字典），耗时 ~3s，且零写锁并发安全；
        - 返回 (old_total_edges, matched_count, warm_array_or_None)。
        """
        import numpy as np

        reg = (region or "HN1").upper()
        n = len(id_to_pu)
        if n < 3:
            return 0, 0, None
        conn_ro = self._open_readonly_conn()
        try:
            row = conn_ro.execute(
                "SELECT total_edges FROM spectral_snapshot_meta WHERE region = ?",
                (reg,),
            ).fetchone()
            if not row or int(row[0] or 0) <= 0:
                return 0, 0, None
            old_edges = int(row[0])
            pu_to_uid = {pu: idx for idx, pu in enumerate(id_to_pu)}
            warm = np.zeros(n, dtype=np.float64)
            matched = 0
            # 走主表叶页连续顺序扫 (SCAN spectral_snapshot_v1)，杜绝 500 万次按 region 索引回表随机 IO
            cur = conn_ro.execute(
                "SELECT puuid, axis_val FROM spectral_snapshot_v1 NOT INDEXED WHERE region = ? AND axis_val IS NOT NULL",
                (reg,),
            )
            get_uid = pu_to_uid.get
            while True:
                batch = cur.fetchmany(50000)
                if not batch:
                    break
                for pu, ax in batch:
                    uid = get_uid(pu)
                    if uid is not None:
                        warm[uid] = float(ax)
                        matched += 1
            return old_edges, matched, warm
        except Exception:
            return 0, 0, None
        finally:
            conn_ro.close()

    def get_snapshot_meta(self, region: str, include_axes: bool = True) -> Optional[dict]:
        """WAL 无锁并发读取快照元信息，后台落盘 270 万行快照期间绝不阻塞 UI 主线程与查分"""
        reg = (region or "HN1").upper()
        br = self._get_bin_reader_if_preferred(reg)
        if br is not None:
            if include_axes:
                return dict(br.meta)
            return {k: v for k, v in br.meta.items() if k != "sorted_axes"}
        conn_ro = self._open_readonly_conn()
        try:
            if include_axes:
                row = conn_ro.execute(
                    """
                    SELECT built_at, total_edges, total_players, scored_players,
                           lambda2, win_t_stat, sorted_axes_json, lcc_ratio, axis_agreement
                    FROM spectral_snapshot_meta WHERE region = ?
                    """,
                    (reg,),
                ).fetchone()
            else:
                row = conn_ro.execute(
                    """
                    SELECT built_at, total_edges, total_players, scored_players,
                           lambda2, win_t_stat, NULL, lcc_ratio, axis_agreement
                    FROM spectral_snapshot_meta WHERE region = ?
                    """,
                    (reg,),
                ).fetchone()
        finally:
            conn_ro.close()
        if not row:
            return None
        sorted_axes: List[float] = []
        if include_axes and row[6]:
            try:
                sorted_axes = json.loads(row[6])
            except Exception:
                sorted_axes = []
        return {
            "region": reg,
            "built_at": int(row[0]),
            "total_edges": int(row[1]),
            "total_players": int(row[2]),
            "scored_players": int(row[3]),
            "lambda2": float(row[4]),
            "win_t_stat": float(row[5]),
            "sorted_axes": sorted_axes,
            "lcc_ratio": float(row[7] if row[7] is not None else 1.0),
            "axis_agreement": float(row[8] if row[8] is not None else 0.0),
        }

    def get_snapshot_scores_batch(self, region: str, puuids: List[str]) -> Dict[str, dict]:
        if not puuids:
            return {}
        reg = (region or "HN1").upper()
        br = self._get_bin_reader_if_preferred(reg)
        if br is not None:
            return br.lookup_scores_batch(puuids)
        out: Dict[str, dict] = {}
        conn_ro = self._open_readonly_conn()
        try:
            for i in range(0, len(puuids), 200):
                chunk = puuids[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn_ro.execute(
                    f"""
                    SELECT puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count
                    FROM spectral_snapshot_v1 WHERE region = ? AND puuid IN ({placeholders})
                    """,
                    [reg] + chunk,
                ).fetchall()
                for pu, ax, mmr, lo, hi, conf, gcnt in rows:
                    out[str(pu)] = {
                        "axis_val": float(ax),
                        "mmr": int(mmr) if mmr is not None else None,
                        "ci_low": int(lo),
                        "ci_high": int(hi),
                        "confidence_label": str(conf),
                        "games_count": int(gcnt),
                    }
        finally:
            conn_ro.close()
        return out

    def get_snapshot_anchors_batch(
        self, region: str, puuids: List[str], min_games: int = 3
    ) -> Dict[str, Tuple[float, int, int]]:
        """
        专供 Nyström 投影使用的高质量锚点批量点查：
        - 严格限定 games_count >= min_games AND mmr IS NOT NULL（彻底过滤度<3的叶子节点与“抖动过大”节点）；
        - 返回 puuid -> (axis_val, games_count, ci_width)。
        """
        if not puuids:
            return {}
        reg = (region or "HN1").upper()
        br = self._get_bin_reader_if_preferred(reg)
        if br is not None:
            return br.lookup_anchors_batch(puuids, min_games=min_games)
        uniq = list(dict.fromkeys(str(p) for p in puuids if p))
        if not uniq:
            return {}
        out: Dict[str, Tuple[float, int, int]] = {}
        conn = self._open_readonly_conn()
        try:
            for i in range(0, len(uniq), 400):
                chunk = uniq[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT puuid, axis_val, games_count, ci_low, ci_high
                    FROM spectral_snapshot_v1
                    WHERE region = ? AND games_count >= ? AND mmr IS NOT NULL
                      AND puuid IN ({placeholders})
                    """,
                    [reg, int(min_games)] + chunk,
                ).fetchall()
                for pu, ax, gcnt, lo, hi in rows:
                    out[str(pu)] = (float(ax), int(gcnt), max(60, int(hi) - int(lo)))
        finally:
            conn.close()
        return out

    def get_snapshot_axes_batch(self, region: str, puuids: List[str]) -> Dict[str, float]:
        """按需走主键索引批量点查冻结谱坐标（避免启动/首查时全表加载数百万行进 Python 字典）"""
        if not puuids:
            return {}
        reg = (region or "HN1").upper()
        br = self._get_bin_reader_if_preferred(reg)
        if br is not None:
            return br.lookup_axes_batch(puuids)
        uniq = list(dict.fromkeys(str(p) for p in puuids if p))
        if not uniq:
            return {}
        out: Dict[str, float] = {}
        conn = self._open_readonly_conn()
        try:
            for i in range(0, len(uniq), 400):
                chunk = uniq[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT puuid, axis_val FROM spectral_snapshot_v1 WHERE region = ? AND puuid IN ({placeholders})",
                    [reg] + chunk,
                ).fetchall()
                for pu, ax in rows:
                    out[str(pu)] = float(ax)
        finally:
            conn.close()
        return out

    def load_all_snapshot_axes(self, region: str) -> Dict[str, float]:
        reg = (region or "HN1").upper()
        with self._lock:
            rows = self._conn.execute(
                "SELECT puuid, axis_val FROM spectral_snapshot_v1 WHERE region = ?", (reg,)
            ).fetchall()
        return {str(pu): float(ax) for pu, ax in rows}

    # ---------------- 新面孔 Nyström 投影锁定缓存 v3 (无排位污染) ----------------
    def get_spectral_scores_batch(
        self, region: str, puuids: List[str], ttl_sec: int = 86400
    ) -> Dict[str, CachedHaidouScore]:
        if not puuids:
            return {}
        reg = (region or "HN1").upper()
        cutoff = int(time.time()) - ttl_sec
        out: Dict[str, CachedHaidouScore] = {}
        conn_ro = self._open_readonly_conn()
        try:
            for i in range(0, len(puuids), 200):
                chunk = puuids[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                sql = (
                    "SELECT puuid, display_name, mmr, ci_low, ci_high, confidence_label, "
                    "source_text, games_count, latest_game_id, is_full_profile "
                    f"FROM spectral_haidou_scores_v3 WHERE region = ? AND updated_at >= ? AND puuid IN ({placeholders})"
                )
                rows = conn_ro.execute(sql, [reg, cutoff] + chunk).fetchall()
                for pu, dname, mmr, lo, hi, conf_lbl, src, gcnt, lgid, is_full in rows:
                    out[str(pu)] = CachedHaidouScore(
                        region=reg,
                        puuid=str(pu),
                        display_name=str(dname),
                        mmr=int(mmr) if mmr is not None else None,
                        ci_low=int(lo),
                        ci_high=int(hi),
                        confidence_label=str(conf_lbl),
                        source_text=str(src),
                        games_count=int(gcnt),
                        latest_game_id=int(lgid or 0),
                        is_full_profile=bool(is_full),
                    )
        finally:
            conn_ro.close()
        return out

    def put_spectral_score(self, entry: CachedHaidouScore) -> None:
        self.put_spectral_scores_batch([entry])

    def put_spectral_scores_batch(self, entries: List[CachedHaidouScore]) -> None:
        if not entries:
            return
        now = int(time.time())
        rows = []
        for entry in entries:
            if not entry.puuid:
                continue
            reg = (entry.region or "HN1").upper()
            rows.append(
                (
                    reg,
                    entry.puuid,
                    entry.display_name or "",
                    int(entry.mmr) if entry.mmr is not None else None,
                    int(entry.ci_low),
                    int(entry.ci_high),
                    entry.confidence_label or "",
                    entry.source_text or "",
                    int(entry.games_count),
                    int(entry.latest_game_id or 0),
                    1 if entry.is_full_profile else 0,
                    now,
                )
            )
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO spectral_haidou_scores_v3
                (region, puuid, display_name, mmr, ci_low, ci_high, confidence_label,
                 source_text, games_count, latest_game_id, is_full_profile, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()

    def invalidate_player(self, region: str, puuid: str) -> None:
        if not puuid:
            return
        reg = (region or "HN1").upper()
        with self._lock:
            self._conn.execute(
                "DELETE FROM spectral_haidou_scores_v3 WHERE region = ? AND puuid = ?", (reg, puuid)
            )
            self._conn.commit()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="HexBox-Lite 本地缓存库维护工具")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="SQLite 数据库路径")
    parser.add_argument("--region", default="HN1", help="大区代码，默认 HN1")
    parser.add_argument("--keep-days", type=int, default=30, help="保留天数，默认 30")
    parser.add_argument("--max-details", type=int, default=10000, help="最多保留详单场次，默认 10000")
    parser.add_argument("--compact", action="store_true", help="执行一次性旧库压缩、迁移 auto_vacuum=INCREMENTAL 与 VACUUM 瘦身")
    parser.add_argument("--force-vacuum", action="store_true", help="即使已启用 INCREMENTAL 也强制执行完整 VACUUM")
    args = parser.parse_args()

    if args.compact or args.force_vacuum:
        db = HaidouCacheDB(args.db)
        try:
            res = db.compact_database(
                region=args.region,
                keep_days=args.keep_days,
                max_detail_rows=args.max_details,
                force_vacuum=args.force_vacuum,
            )
            mb_before = res["size_before_bytes"] / (1024 * 1024)
            mb_after = res["size_after_bytes"] / (1024 * 1024)
            print(
                f"数据库瘦身完成 ({args.db}): "
                f"{mb_before:.1f} MB -> {mb_after:.1f} MB (释放 {max(0.0, mb_before - mb_after):.1f} MB) | "
                f"回填成装={res['backfilled']}, 清理非海斗={res['non_kiwi_deleted']}, "
                f"重压缩={res['recompressed']}, 淘汰详单={res['details_pruned']}, "
                f"淘汰超边={res['edges_pruned']}, 迁移INCREMENTAL={bool(res['auto_vacuum_migrated'])}, "
                f"VACUUM={bool(res['vacuum_ran'])}"
            )
        finally:
            db.close()
    else:
        parser.print_help()
