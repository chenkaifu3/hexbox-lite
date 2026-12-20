# -*- coding: utf-8 -*-
"""
艾欧尼亚 (HN1) 海克斯大乱斗专采器 v1.2 (hn1_crawler.py)
核心优化：
1. 严格锁定大区 HN1，严格只采集海克斯大乱斗 (gameMode == "KIWI" or queueId == 2400，且 duration >= 240s、近 30 天内)。
2. 零排位分读取：不查询、不存储任何排位段位分，只向 HN1 SGP 网关采集签到表超边 (members, winners)。
3. 零全表扫 O(1) 增量统计：启动时流式初始化一次基线计数，之后仅根据 put_hyperedges_batch_new 返回的
   真正新增超边在内存中 O(1) 增量更新 (total_edges / total_players / active_players_ge3)，采集全程不扫全表。
4. 全量三层未采分桶 + 动态均衡配比（无 Top 3000 截断、无全表 sort）：
   - 起步织密期 (< 20 万场)：35% 高交叉 (deg>=5) + 35% 中度活跃 (deg 3~4) + 30% 边缘广度 (deg 1~2)
   - 长跑均衡期 (>= 20 万场)：25% 高交叉 (deg>=5) + 30% 中度活跃 (deg 3~4) + 45% 边缘广度 (deg 1~2)
5. 支持暂停/继续/断点续采、3 天周期自动复采旧玩家以持续更新战绩、遇 429 自动指数退避。
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import random
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple
import uuid

from cache_store import HaidouCacheDB, MIN_VALID_TS_MS, extract_hex_edge_from_game
from lcu_client import LcuConnector


_ACTIVE_WINDOW_MS = 30 * 24 * 3600 * 1000
_RECRAWL_SEC = 3 * 24 * 3600  # 3 天后自动复采，形成持续更新口子
_BALANCE_STAGE_EDGES = 200_000


def _pack_puuid(pu: str) -> bytes:
    """将 36 字符 UUID 压缩为 16 字节紧凑 bytes（非标准 UUID 退回 UTF-8），百万玩家内存直降 ~60%"""
    try:
        return uuid.UUID(pu).bytes
    except Exception:
        return b"\x00" + pu.encode("utf-8", errors="ignore")


def _unpack_puuid(raw: bytes) -> str:
    if len(raw) == 16:
        return str(uuid.UUID(bytes=raw))
    if raw.startswith(b"\x00"):
        return raw[1:].decode("utf-8", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


class _RandomSet:
    """支持 O(1) 插入、O(1) 删除与 O(1) 等概率随机抽样的紧凑 bytes 集合"""

    __slots__ = ("_items", "_pos")

    def __init__(self) -> None:
        self._items: List[bytes] = []
        self._pos: Dict[bytes, int] = {}

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    def __contains__(self, key: bytes) -> bool:
        return key in self._pos

    def add(self, key: bytes) -> None:
        if key in self._pos:
            return
        self._pos[key] = len(self._items)
        self._items.append(key)

    def discard(self, key: bytes) -> None:
        idx = self._pos.pop(key, None)
        if idx is None:
            return
        last = self._items.pop()
        if idx < len(self._items):
            self._items[idx] = last
            self._pos[last] = idx

    def pop_random(self, rng: random.Random) -> bytes:
        idx = rng.randrange(len(self._items))
        key = self._items[idx]
        self._pos.pop(key, None)
        last = self._items.pop()
        if idx < len(self._items):
            self._items[idx] = last
            self._pos[last] = idx
        return key

    def clear(self) -> None:
        self._items.clear()
        self._pos.clear()


class _TieredFrontier:
    """
    紧凑 16 字节 bytes 全量三桶未采池 + O(1) 增量统计器：
    - bucket_edge: deg in (1, 2) 且未采
    - bucket_mid : deg in (3, 4) 且未采
    - bucket_high: deg >= 5      且未采
    """

    def __init__(self) -> None:
        self.deg: Dict[bytes, int] = {}
        self.crawled: Set[bytes] = set()
        self.bucket_edge = _RandomSet()
        self.bucket_mid = _RandomSet()
        self.bucket_high = _RandomSet()
        self.total_edges: int = 0
        self.total_players: int = 0
        self.active_players_ge3: int = 0
        self.crawled_players: int = 0

    @staticmethod
    def _tier_of(d: int) -> int:
        if d >= 5:
            return 2
        if d >= 3:
            return 1
        return 0

    def _bucket(self, tier: int) -> _RandomSet:
        if tier == 2:
            return self.bucket_high
        if tier == 1:
            return self.bucket_mid
        return self.bucket_edge

    def load_baseline(
        self, total_edges: int, deg_counter: Counter, recently_crawled: Set[str], crawled_total: int
    ) -> None:
        self.clear()
        self.total_edges = int(total_edges)
        self.crawled = {_pack_puuid(p) for p in recently_crawled}
        self.crawled_players = int(crawled_total)
        ge3 = 0
        for pu, c in deg_counter.items():
            k = _pack_puuid(pu)
            ic = int(c)
            self.deg[k] = ic
            if ic >= 3:
                ge3 += 1
            if k not in self.crawled:
                self._bucket(self._tier_of(ic)).add(k)
        self.total_players = len(self.deg)
        self.active_players_ge3 = ge3

    def is_crawled(self, pu: str) -> bool:
        return _pack_puuid(pu) in self.crawled

    def add_edge(self, members: Tuple[str, ...]) -> None:
        """仅对数据库确认真正新增的超边调用，保持计数与分桶严格一致"""
        self.total_edges += 1
        for pu in members:
            k = _pack_puuid(pu)
            prev = self.deg.get(k, 0)
            nxt = prev + 1
            self.deg[k] = nxt
            if prev == 0:
                self.total_players += 1
            if prev == 2:
                self.active_players_ge3 += 1
            if k not in self.crawled:
                if prev == 0:
                    self.bucket_edge.add(k)
                else:
                    old_t = self._tier_of(prev)
                    new_t = self._tier_of(nxt)
                    if new_t != old_t:
                        self._bucket(old_t).discard(k)
                        self._bucket(new_t).add(k)

    def mark_crawled(self, pu: str) -> None:
        k = _pack_puuid(pu)
        if k not in self.crawled:
            self.crawled.add(k)
        d = self.deg.get(k, 0)
        if d > 0:
            self._bucket(self._tier_of(d)).discard(k)

    def unmark_crawled(self, pu: str) -> None:
        """遇到 429 或临时网络异常时放回对应未采桶，等待退避后重试"""
        k = _pack_puuid(pu)
        self.crawled.discard(k)
        d = self.deg.get(k, 0)
        if d > 0:
            self._bucket(self._tier_of(d)).add(k)

    def has_uncrawled(self) -> bool:
        return bool(self.bucket_high or self.bucket_mid or self.bucket_edge)

    def _pick_tier_by_stage(self, r: float) -> int:
        if self.total_edges < _BALANCE_STAGE_EDGES:
            if r < 0.25:
                return 2
            if r < 0.60:
                return 1
            return 0
        if r < 0.20:
            return 2
        if r < 0.50:
            return 1
        return 0

    def sample_batch(self, batch_size: int, rng: random.Random) -> List[str]:
        picked: List[str] = []
        for _ in range(batch_size):
            if not self.has_uncrawled():
                break
            pref = self._pick_tier_by_stage(rng.random())
            fallback_order = (pref, (pref + 1) % 3, (pref + 2) % 3)
            for t in fallback_order:
                b = self._bucket(t)
                if b:
                    k = b.pop_random(rng)
                    self.crawled.add(k)
                    picked.append(_unpack_puuid(k))
                    break
        return picked

    def clear(self) -> None:
        self.deg.clear()
        self.crawled.clear()
        self.bucket_edge.clear()
        self.bucket_mid.clear()
        self.bucket_high.clear()
        self.total_edges = 0
        self.total_players = 0
        self.active_players_ge3 = 0
        self.crawled_players = 0


@dataclass
class CrawlerStatus:
    running: bool = False
    paused: bool = False
    region: str = "HN1"
    total_edges: int = 0
    total_players: int = 0
    active_players_ge3: int = 0
    crawled_players: int = 0
    session_added_edges: int = 0
    session_crawled: int = 0
    message: str = "空闲"


class Hn1HexCrawler:
    def __init__(
        self,
        lcu: LcuConnector,
        cache_db: HaidouCacheDB,
        region: str = "HN1",
        on_status: Optional[Callable[[CrawlerStatus], None]] = None,
    ):
        self.lcu = lcu
        self.cache_db = cache_db
        self.region = (region or "HN1").upper()
        self.on_status = on_status

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._rng = random.Random()
        self._status = CrawlerStatus(region=self.region)

    def get_status(self) -> CrawlerStatus:
        with self._lock:
            return CrawlerStatus(**self._status.__dict__)

    def _emit_status(self, msg: Optional[str] = None, frontier: Optional[_TieredFrontier] = None) -> None:
        with self._lock:
            if frontier is not None:
                self._status.total_edges = frontier.total_edges
                self._status.total_players = frontier.total_players
                self._status.active_players_ge3 = frontier.active_players_ge3
                self._status.crawled_players = frontier.crawled_players
            if msg is not None:
                self._status.message = msg
            snap = CrawlerStatus(**self._status.__dict__)
        if self.on_status:
            try:
                self.on_status(snap)
            except Exception:
                pass

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._pause_evt.clear()
                self._status.paused = False
                self._status.running = True
                self._emit_status("采集中...")
                return
            self._stop_evt.clear()
            self._pause_evt.clear()
            self._status.running = True
            self._status.paused = False
            self._status.message = "正在初始化艾欧尼亚海斗超图池..."
            t = threading.Thread(target=self._run_loop, name="Hn1HexCrawler", daemon=True)
            self._thread = t
            t.start()

    def pause(self) -> None:
        self._pause_evt.set()
        with self._lock:
            self._status.paused = True
        self._emit_status("已暂停（支持随时续采）")

    def stop(self) -> None:
        self._stop_evt.set()
        self._pause_evt.clear()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        with self._lock:
            self._status.running = False
            self._status.paused = False

    def _build_degree_and_candidates(
        self,
        deg: Counter,
        recently_crawled: Set[str],
        batch_size: int = 3,
        total_edges: int = 0,
    ) -> List[str]:
        """兼容接口：委托三桶均衡分桶抽样逻辑"""
        fr = _TieredFrontier()
        fr.load_baseline(total_edges or sum(deg.values()) // 10, deg, recently_crawled, len(recently_crawled))
        picked = fr.sample_batch(batch_size, self._rng)
        recently_crawled.update(picked)
        return picked

    def _run_loop(self) -> None:
        cutoff_ms = int(time.time() * 1000) - _ACTIVE_WINDOW_MS
        frontier = _TieredFrontier()
        try:
            migrated = self.cache_db.migrate_legacy_games_to_hyperedges(self.region)
            pruned = self.cache_db.prune_expired_hyperedges(self.region, cutoff_ms)
            total_e, init_deg = self.cache_db.count_recent_hyperedges_and_degrees(self.region, cutoff_ms)
            rec_crawled = self.cache_db.get_recently_crawled(self.region, _RECRAWL_SEC)
            frontier.load_baseline(total_e, init_deg, rec_crawled, len(rec_crawled))
            init_deg.clear()
            rec_crawled.clear()
            init_msg = "采集中（O(1) 增量均衡抽样）"
            if migrated > 0:
                init_msg = f"已迁移历史海斗 {migrated} 场，开始采集中"
            elif pruned > 0:
                init_msg = f"已清理过期 {pruned} 场，开始采集中"
            self._emit_status(init_msg, frontier=frontier)
        except Exception as e:
            self._emit_status(f"初始化异常: {e}")

        seed_queue: List[str] = []
        since_last_refresh = 0
        since_last_prune = 0
        backoff_steps = [5.0, 15.0, 30.0]
        backoff_idx = 0

        def _reload_frontier() -> None:
            now_cut = int(time.time() * 1000) - _ACTIVE_WINDOW_MS
            total_e, new_deg = self.cache_db.count_recent_hyperedges_and_degrees(self.region, now_cut)
            rec_c = self.cache_db.get_recently_crawled(self.region, _RECRAWL_SEC)
            frontier.load_baseline(total_e, new_deg, rec_c, len(rec_c))

        while not self._stop_evt.is_set():
            if self._pause_evt.is_set():
                time.sleep(0.25)
                continue

            if not self.lcu.discover():
                self._emit_status("等待连接英雄联盟客户端...", frontier=frontier)
                self._stop_evt.wait(3.0)
                continue

            batch: List[str] = []
            if frontier.total_players < 50:
                if not seed_queue:
                    seed_queue = [
                        p for p in self.lcu.fetch_crawler_seed_puuids()
                        if not frontier.is_crawled(p)
                    ]
                while seed_queue and len(batch) < 3:
                    p = seed_queue.pop(0)
                    if not frontier.is_crawled(p):
                        batch.append(p)
                        frontier.mark_crawled(p)

            if len(batch) < 3:
                batch.extend(frontier.sample_batch(3 - len(batch), self._rng))

            if not batch:
                _reload_frontier()
                if not frontier.has_uncrawled():
                    self._emit_status("近3天内已知节点已全部采完，60秒后检查新种子...", frontier=frontier)
                    self._stop_evt.wait(60.0)
                    seed_queue = self.lcu.fetch_crawler_seed_puuids()
                continue

            def _pull(pu: str) -> Tuple[str, int, List[dict]]:
                code, gs = self.lcu.fetch_sgp_history_for_region(self.region, pu, total_count=40)
                return pu, code, gs

            hit_429 = False
            hit_transient_err = False
            new_edges: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
            crawled_marks: List[Tuple[str, int]] = []
            now_cut = int(time.time() * 1000) - _ACTIVE_WINDOW_MS

            with ThreadPoolExecutor(max_workers=min(3, len(batch))) as pool:
                for pu, code, gs in pool.map(_pull, batch):
                    if code == 429:
                        hit_429 = True
                        frontier.unmark_crawled(pu)
                        continue
                    if code == 404:
                        crawled_marks.append((pu, 0))
                        continue
                    if code != 200:
                        # 500/502/503/超时等临时网络错误：回退未采池等待重试，绝不误锁 3 天
                        hit_transient_err = True
                        frontier.unmark_crawled(pu)
                        continue
                    found_hex = 0
                    for g in gs:
                        gc = int(g.get("gameCreation") or 0)
                        if gc < MIN_VALID_TS_MS or gc < now_cut:
                            continue
                        er = extract_hex_edge_from_game(g)
                        if er is not None:
                            new_edges.append(er)
                            found_hex += 1
                    crawled_marks.append((pu, found_hex))

            inserted_rows = []
            if new_edges:
                inserted_rows = self.cache_db.put_hyperedges_batch_new(self.region, new_edges)
                for _gid, _gc, members, _winners in inserted_rows:
                    frontier.add_edge(members)
            if crawled_marks:
                new_crawled_cnt = self.cache_db.mark_crawled_players(self.region, crawled_marks)
                frontier.crawled_players += new_crawled_cnt

            added = len(inserted_rows)
            with self._lock:
                self._status.session_added_edges += added
                self._status.session_crawled += len(crawled_marks)
                since_last_refresh += added
                since_last_prune += added

            if hit_429:
                wait_s = backoff_steps[min(backoff_idx, len(backoff_steps) - 1)]
                backoff_idx += 1
                self._emit_status(f"触发网关限流 (429)，退避 {int(wait_s)} 秒...", frontier=frontier)
                self._stop_evt.wait(wait_s)
                continue
            elif hit_transient_err and not crawled_marks:
                self._emit_status("网关临时波动，稍候自动重试（未锁玩家）...", frontier=frontier)
                self._stop_evt.wait(2.5)
                continue
            else:
                backoff_idx = 0

            if since_last_prune >= 5000:
                reclaim = self.cache_db.prune_and_reclaim(self.region, keep_days=30)
                since_last_prune = 0
                if reclaim.get("edges", 0) > 0:
                    _reload_frontier()

            if since_last_refresh >= 20 or (self._status.session_crawled % 6 == 0):
                since_last_refresh = 0
                stage_lbl = "织密" if frontier.total_edges < _BALANCE_STAGE_EDGES else "均衡"
                self._emit_status(
                    f"采集中({stage_lbl}) · 本轮新增 +{self._status.session_added_edges} 场 / 已扫 {self._status.session_crawled} 人",
                    frontier=frontier,
                )

            self._stop_evt.wait(0.35)

        final_edges = frontier.total_edges
        final_players = frontier.total_players
        final_ge3 = frontier.active_players_ge3
        final_crawled = frontier.crawled_players
        frontier.clear()
        seed_queue.clear()
        with self._lock:
            self._status.total_edges = final_edges
            self._status.total_players = final_players
            self._status.active_players_ge3 = final_ge3
            self._status.crawled_players = final_crawled
            self._status.running = False
            self._status.paused = False
        self._emit_status("已停止")
