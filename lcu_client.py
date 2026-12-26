# -*- coding: utf-8 -*-
"""
英雄联盟官方本地接口与 SGP 全并发极速战绩连接器 v0.7 (lcu_client.py)
核心优化：
1. SGP 会话 Token 与所属大区 180 秒内存缓存（遇 401 自动无感刷新），消除重复 LCU 请求
2. 单大区 SGP 3 页 (0..19, 20..39, 40..59) 一次性全并发直取，单轮 RTT (~0.25s) 拿齐 60 场 10 人详单
3. 战绩内存缓存支持高场次向低场次向下兼容复用 + 增量续拉第 2~3 页 + 极速探测最新对局 ID
4. LCU 回退模式采用单次批量 SQL 命中本地永久缓存，仅对近 30 天未缓存差量对局并发拉取
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
import psutil
import win32gui

from cache_store import HaidouCacheDB


TENCENT_SGP_SERVERS: Dict[str, str] = {
    "HN1": "https://hn1-k8s-sgp.lol.qq.com:21019",
    "HN10": "https://hn10-k8s-sgp.lol.qq.com:21019",
    "TJ100": "https://tj100-sgp.lol.qq.com:21019",
    "TJ101": "https://tj101-sgp.lol.qq.com:21019",
    "NJ100": "https://nj100-sgp.lol.qq.com:21019",
    "GZ100": "https://gz100-sgp.lol.qq.com:21019",
    "CQ100": "https://cq100-sgp.lol.qq.com:21019",
    "BGP2": "https://bgp2-k8s-sgp.lol.qq.com:21019",
}

_THIRTY_DAYS_MS = 30 * 24 * 3600 * 1000


@dataclass
class RosterPlayer:
    team: str               # "ALLY" | "ENEMY"
    puuid: str
    summoner_id: str
    display_name: str
    champion_id: str
    champion_name: str = ""
    is_self: bool = False


@dataclass
class LivePlayerBuildState:
    """官方 127.0.0.1:2999/liveclientdata 只读局内实时出装与面板状态（零侵入）"""
    level: int = 3
    current_gold: float = 0.0
    items_gold: float = 0.0
    item_ids: List[str] = field(default_factory=list)
    item_names: List[str] = field(default_factory=list)
    attack_damage: float = 0.0
    ability_power: float = 0.0
    crit_chance: float = 0.0        # 归一化 0.0 ~ 1.0
    attack_speed: float = 0.0
    max_health: float = 0.0
    armor: float = 0.0
    magic_resist: float = 0.0
    ability_haste: float = 0.0

    @property
    def net_worth(self) -> float:
        return max(1400.0, float(self.current_gold) + float(self.items_gold))

    def stage_from_level(self) -> int:
        lv = int(self.level or 3)
        if lv <= 5:
            return 1
        if lv <= 9:
            return 2
        if lv <= 13:
            return 3
        return 4


@dataclass
class GameSessionSnapshot:
    connected: bool
    phase: str = "Disconnected"
    queue_id: int = 0
    game_id: int = 0
    my_puuid: str = ""
    my_name: str = ""
    my_champion_id: str = ""
    my_champion_name: str = ""
    allies: List[RosterPlayer] = field(default_factory=list)
    enemies: List[RosterPlayer] = field(default_factory=list)
    bench_champion_ids: List[str] = field(default_factory=list)
    subset_champion_ids: List[str] = field(default_factory=list)


class LcuConnector:
    """纯外部官方本地 LCU + 国服 SGP 全并发 + 2999 局内客户端"""

    def __init__(self, cache_db: Optional[HaidouCacheDB] = None):
        self.cache_db = cache_db or HaidouCacheDB()
        self.port: Optional[int] = None
        self.token: Optional[str] = None
        self._http: Optional[httpx.Client] = None
        self._live_http = httpx.Client(verify=False, timeout=1.8)
        self._sgp_http = httpx.Client(
            verify=False,
            timeout=4.0,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )

        self._state_lock = threading.RLock()
        # LRU 有界内存缓存，防止长期挂机采集/高频查分导致内存缓涨与并发竞态
        # (region, puuid) -> (fetched_ts, requested_count, games_list)
        self._history_mem_cache: OrderedDict[Tuple[str, str], Tuple[float, int, List[dict]]] = OrderedDict()
        self._history_cache_cap = 60
        self._history_cache_ttl = 90.0
        self._summoner_cache: OrderedDict[str, dict] = OrderedDict()
        self._summoner_cache_cap = 1500
        self._known_players: OrderedDict[str, Dict[str, str]] = OrderedDict()
        self._known_players_cap = 10000
        self._cherry_augments_loaded = False
        self._cached_region: Optional[str] = None
        self._cached_sgp_token: Optional[str] = None
        self._cached_sgp_ts: float = 0.0
        self._working_sgp_url: Optional[str] = None

    def discover(self) -> bool:
        if self._http is not None:
            try:
                r = self._http.get("/lol-summoner/v1/current-summoner")
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            self._close_lcu()

        port, token = self._scan_process()
        if not port or not token:
            return False

        self.port = port
        self.token = token
        self._http = httpx.Client(
            base_url=f"https://127.0.0.1:{port}",
            auth=("riot", token),
            verify=False,
            timeout=4.0,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
        return True

    def _close_lcu(self) -> None:
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
        self._http = None
        self.port = None
        self.token = None
        self._cherry_augments_loaded = False
        self._cached_region = None
        self._cached_sgp_token = None
        self._cached_sgp_ts = 0.0
        self._working_sgp_url = None

    @staticmethod
    def _scan_process() -> Tuple[Optional[int], Optional[str]]:
        for proc in psutil.process_iter(["name", "cmdline", "exe"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if name != "leagueclientux.exe":
                    continue
                cmdline = " ".join(proc.info.get("cmdline") or [])
                m_port = re.search(r"--app-port=(\d+)", cmdline)
                m_tok = re.search(r"--remoting-auth-token=([\w\-]+)", cmdline)
                if m_port and m_tok:
                    return int(m_port.group(1)), m_tok.group(1)

                exe_path = proc.info.get("exe") or ""
                if exe_path:
                    for parent in [os.path.dirname(exe_path), os.path.dirname(os.path.dirname(exe_path))]:
                        lf = os.path.join(parent, "lockfile")
                        if os.path.exists(lf):
                            with open(lf, "r", encoding="utf-8", errors="ignore") as f:
                                parts = f.read().strip().split(":")
                            if len(parts) >= 4:
                                return int(parts[2]), parts[3]
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                continue
        return None, None

    def get_json(self, path: str, params: Optional[dict] = None) -> Optional[Any]:
        if not self._http and not self.discover():
            return None
        try:
            http = self._http
            if http is None:
                return None
            resp = http.get(path, params=params)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 401:
                self._close_lcu()
        except httpx.ConnectError:
            self._close_lcu()
        except Exception:
            pass
        return None

    def get_bytes(self, path: str) -> Optional[bytes]:
        """从运行中的 LOL 客户端本地回环接口拉取英雄/装备/海克斯原生 PNG 图标"""
        if not path:
            return None
        if not self._http and not self.discover():
            return None
        try:
            http = self._http
            if http is None:
                return None
            p = path if path.startswith("/") else f"/{path}"
            resp = http.get(p)
            if resp.status_code == 200 and resp.content:
                return resp.content
            if resp.status_code == 401:
                self._close_lcu()
        except httpx.ConnectError:
            self._close_lcu()
        except Exception:
            pass
        return None

    def fetch_cherry_augments_map(self) -> Dict[str, str]:
        if self._cherry_augments_loaded:
            return {}
        data = self.get_json("/lol-game-data/assets/v1/cherry-augments.json")
        if not isinstance(data, list):
            data = self.get_json("/lol-game-data/assets/v1/cherry-augments")
        mapping: Dict[str, str] = {}
        if isinstance(data, list):
            self._cherry_augments_loaded = True
            for item in data:
                if isinstance(item, dict):
                    aid = str(item.get("id") or "").strip()
                    aname = str(item.get("nameTRA") or item.get("name") or "").strip()
                    if aid and aname:
                        mapping[aid] = aname
        return mapping

    def get_current_summoner(self) -> Optional[Dict[str, str]]:
        me = self.get_json("/lol-summoner/v1/current-summoner")
        if not isinstance(me, dict) or not me.get("puuid"):
            return None
        puuid = str(me["puuid"])
        gn = str(me.get("gameName") or me.get("displayName") or "").strip()
        tl = str(me.get("tagLine") or "").strip()
        disp = f"{gn}#{tl}" if (gn and tl) else gn
        info = {"puuid": puuid, "display_name": disp, "level": str(me.get("summonerLevel") or "")}
        self._register_known_player(puuid, disp)
        return info

    def _register_known_player(self, puuid: str, display_name: str) -> None:
        if not puuid or not display_name:
            return
        k_full = display_name.lower()
        short = display_name.split("#")[0].strip().lower()
        entry = {"puuid": puuid, "display_name": display_name}
        with self._state_lock:
            self._known_players[k_full] = entry
            self._known_players.move_to_end(k_full)
            if short:
                if short not in self._known_players:
                    self._known_players[short] = entry
                else:
                    self._known_players.move_to_end(short)
            while len(self._known_players) > self._known_players_cap:
                self._known_players.popitem(last=False)

    def lookup_player_by_name(self, query: str) -> Optional[Dict[str, str]]:
        q = (query or "").strip().replace("＃", "#")
        if not q:
            return self.get_current_summoner()

        data = self.get_json("/lol-summoner/v1/summoners", params={"name": q})
        if isinstance(data, dict) and data.get("puuid"):
            pu = str(data["puuid"])
            gn = str(data.get("gameName") or data.get("displayName") or "").strip()
            tl = str(data.get("tagLine") or "").strip()
            disp = f"{gn}#{tl}" if (gn and tl) else (gn or q)
            res = {"puuid": pu, "display_name": disp, "level": str(data.get("summonerLevel") or "")}
            self._register_known_player(pu, disp)
            return res

        qk = q.lower()
        with self._state_lock:
            cached = self._known_players.get(qk)
            if cached:
                self._known_players.move_to_end(qk)
                return {"puuid": cached["puuid"], "display_name": cached["display_name"], "level": ""}
        return None

    def get_summoner_by_id(self, summoner_id: str | int) -> Optional[dict]:
        sid = str(summoner_id or "").strip()
        if not sid or sid == "0":
            return None
        with self._state_lock:
            if sid in self._summoner_cache:
                self._summoner_cache.move_to_end(sid)
                return self._summoner_cache[sid]
        data = self.get_json(f"/lol-summoner/v1/summoners/{sid}")
        if isinstance(data, dict) and data.get("puuid"):
            with self._state_lock:
                self._summoner_cache[sid] = data
                self._summoner_cache.move_to_end(sid)
                while len(self._summoner_cache) > self._summoner_cache_cap:
                    self._summoner_cache.popitem(last=False)
            return data
        return None

    def get_active_region(self) -> str:
        """
        获取当前客户端所属国服大区标识（严格用于各服独立超图构建与缓存隔离）。
        修复此前将国服误识别为 STAGING.NA 的缺陷：绝不返回 STAGING.NA，优先匹配 TENCENT_SGP_SERVERS 键名。
        """
        if self._cached_region and self._cached_region in TENCENT_SGP_SERVERS:
            return self._cached_region
        _tok, reg = self._get_sgp_token_and_region()
        if reg and reg in TENCENT_SGP_SERVERS:
            self._cached_region = reg
            return reg
        if self._working_sgp_url:
            for k, u in TENCENT_SGP_SERVERS.items():
                if u == self._working_sgp_url:
                    self._cached_region = k
                    return k
        for ep in ("/lol-platform-config/v1/namespaces/LoginDataPacket", "/lol-login/v1/session"):
            info = self.get_json(ep)
            if isinstance(info, dict):
                for field in ("platformId", "region", "webRegion"):
                    raw_r = str(info.get(field) or "").upper().replace("TENCENT_", "").replace("_NEW", "").strip()
                    if raw_r in TENCENT_SGP_SERVERS:
                        self._cached_region = raw_r
                        return raw_r
        reg_info = self.get_json("/riotclient/region-locale")
        if isinstance(reg_info, dict):
            r_str = str(reg_info.get("webRegion") or reg_info.get("region") or "").upper().replace("TENCENT_", "").strip()
            if r_str in TENCENT_SGP_SERVERS:
                self._cached_region = r_str
                return r_str
        return "HN1"

    def get_game_detail(self, game_id: int) -> Optional[dict]:
        """获取单场对局完整 10 人详单（按大区读 SQLite 永久缓存）"""
        if not game_id:
            return None
        reg = self.get_active_region()
        cached = self.cache_db.get_game_detail(reg, game_id)
        if cached and len(cached.get("participants") or []) >= 6:
            self._harvest_known_players(cached)
            return cached

        detail = self.get_json(f"/lol-match-history/v1/games/{game_id}")
        if isinstance(detail, dict) and detail.get("participants"):
            self._harvest_known_players(detail)
            self.cache_db.put_game_details_batch(reg, [detail])
            return detail
        return None

    def _harvest_known_players(self, game_dict: dict) -> None:
        for ident in game_dict.get("participantIdentities", []) or []:
            pl = ident.get("player") or {}
            pu = str(pl.get("puuid") or "").strip()
            gn = str(pl.get("gameName") or pl.get("riotIdGameName") or pl.get("summonerName") or "").strip()
            tl = str(pl.get("tagLine") or pl.get("riotIdTagline") or "").strip()
            disp = f"{gn}#{tl}" if (gn and tl) else gn
            if pu and disp:
                self._register_known_player(pu, disp)

    def _get_sgp_token_and_region(self, force_refresh: bool = False) -> Tuple[Optional[str], Optional[str]]:
        with self._state_lock:
            now = time.time()
            prev_ts = self._cached_sgp_ts
            if (
                not force_refresh
                and self._cached_sgp_token
                and (now - prev_ts) < 180.0
            ):
                return self._cached_sgp_token, self._cached_region
            # 并发 401 时若 5 秒内已被其他线程刷新过，直接复用新 token 避免竞态轰炸
            if force_refresh and self._cached_sgp_token and (now - prev_ts) < 5.0:
                return self._cached_sgp_token, self._cached_region

            tok = self.get_json("/lol-league-session/v1/league-session-token")
            if not isinstance(tok, str) or "." not in tok:
                return None, self._cached_region

            region = self._cached_region if self._cached_region in TENCENT_SGP_SERVERS else None
            try:
                payload_b64 = tok.split(".")[1]
                payload_b64 += "=" * (-len(payload_b64) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8", errors="ignore"))
                for key in ("plt", "reg", "sub_region", "rgn", "platformId", "lol_platform_id"):
                    val = payload.get(key)
                    if isinstance(val, dict):
                        val = val.get("id") or val.get("region") or ""
                    raw_reg = str(val or "").upper().replace("TENCENT_", "").replace("_NEW", "").strip()
                    if raw_reg in TENCENT_SGP_SERVERS:
                        region = raw_reg
                        break
            except Exception:
                pass

            self._cached_sgp_token = tok
            self._cached_sgp_ts = time.time()
            if region:
                self._cached_region = region
            return tok, region

    def fetch_sgp_history_for_region(
        self, region: str, puuid: str, total_count: int = 40
    ) -> Tuple[int, List[dict]]:
        """
        专供艾欧尼亚等指定大区超图采集器使用：
        - 显式请求指定大区 SGP 网关（不写入 15KB 大 JSON 到 game_details_v2，节省空间与 IO）；
        - 原样返回 (http_status_code, normalized_games)，遇到 429 便于采集器退避；
        - 遇到 401/403 自动刷新 token 重试一次。
        """
        reg = (region or "HN1").upper()
        base_url = TENCENT_SGP_SERVERS.get(reg)
        if not base_url or not puuid:
            return 0, []
        tok, _ = self._get_sgp_token_and_region()
        if not tok:
            return 401, []

        headers = {"Authorization": f"Bearer {tok}"}
        offsets = list(range(0, max(1, total_count), 20))

        def _pull_one(off: int, hdr: dict) -> Tuple[int, List[dict]]:
            return self._fetch_sgp_page_raw(
                base_url, puuid, off, min(20, total_count - off), hdr, harvest_names=False
            )

        code0, games0 = _pull_one(offsets[0], headers)
        if code0 in (401, 403):
            tok_new, _ = self._get_sgp_token_and_region(force_refresh=True)
            if tok_new:
                headers = {"Authorization": f"Bearer {tok_new}"}
                code0, games0 = _pull_one(offsets[0], headers)
        if code0 != 200:
            return code0, []

        all_games = list(games0)
        if len(offsets) > 1 and len(games0) >= 15:
            extra_offs = offsets[1:]
            with ThreadPoolExecutor(max_workers=len(extra_offs)) as pool:
                for c_ex, g_ex in pool.map(lambda o: _pull_one(o, headers), extra_offs):
                    if c_ex == 429:
                        return 429, all_games
                    if c_ex == 200 and g_ex:
                        all_games.extend(g_ex)
        return 200, all_games

    def fetch_crawler_seed_puuids(self) -> List[str]:
        """
        获取艾欧尼亚采集器冷启动种子 puuid：
        仅使用当前账号与好友列表自然起步，严禁抓取单双排王者/大师榜（消除高分段采样偏置，零排位接口调用）。
        """
        seeds: List[str] = []
        me = self.get_current_summoner()
        if me and me.get("puuid"):
            seeds.append(me["puuid"])

        friends = self.get_json("/lol-chat/v1/friends")
        if isinstance(friends, list):
            for fr in friends:
                if isinstance(fr, dict) and fr.get("puuid"):
                    seeds.append(str(fr["puuid"]))

        return list(dict.fromkeys(p for p in seeds if p))

    def fetch_client_version_and_assets(self) -> dict:
        """从运行中的客户端读取最新版本号及英雄/装备/海克斯静态表，用于版本更新口子"""
        version = ""
        v_raw = self.get_json("/lol-patch/v1/game-version")
        if isinstance(v_raw, str) and v_raw.strip():
            version = v_raw.strip()
        else:
            b_raw = self.get_json("/system/v1/builds")
            if isinstance(b_raw, dict):
                version = str(b_raw.get("version") or "").strip()

        champions: List[dict] = []
        c_raw = self.get_json("/lol-game-data/assets/v1/champion-summary.json")
        if isinstance(c_raw, list):
            for c in c_raw:
                if not isinstance(c, dict):
                    continue
                cid = int(c.get("id") or -1)
                # 过滤末日人机 / 特殊模式虚拟英雄 ID (>= 1000)，仅同步正常可用英雄
                if cid <= 0 or cid >= 1000:
                    continue
                champions.append({
                    "id": str(cid),
                    "name": str(c.get("name") or "").strip(),
                    "title": str(c.get("title") or "").strip(),
                    "roles": list(c.get("roles") or []),
                })

        items: Dict[str, str] = {}
        item_prices: Dict[str, int] = {}
        item_categories: Dict[str, List[str]] = {}
        i_raw = self.get_json("/lol-game-data/assets/v1/items.json")
        if isinstance(i_raw, list):
            for it in i_raw:
                if isinstance(it, dict) and it.get("id") and it.get("name"):
                    iid_s = str(it["id"])
                    items[iid_s] = str(it["name"]).strip()
                    pr_v = int(it.get("priceTotal") or 0)
                    if pr_v > 0:
                        item_prices[iid_s] = pr_v
                    cats_v = [str(x) for x in (it.get("categories") or []) if x]
                    if cats_v:
                        item_categories[iid_s] = cats_v

        augments: Dict[str, str] = {}
        augment_rarities: Dict[str, str] = {}
        a_raw = self.get_json("/lol-game-data/assets/v1/cherry-augments.json")
        if not isinstance(a_raw, list):
            a_raw = self.get_json("/lol-game-data/assets/v1/cherry-augments")
        if isinstance(a_raw, list):
            for a in a_raw:
                if isinstance(a, dict) and a.get("id"):
                    sid = str(a["id"])
                    nm = str(a.get("nameTRA") or a.get("name") or "").strip()
                    if nm:
                        augments[sid] = nm
                        raw_r = str(a.get("rarity") or "").strip().lower()
                        if "prism" in raw_r or raw_r == "3":
                            augment_rarities[sid] = "棱彩"
                        elif "gold" in raw_r or raw_r == "2":
                            augment_rarities[sid] = "黄金"
                        elif "silver" in raw_r or raw_r == "1":
                            augment_rarities[sid] = "白银"

        return {
            "game_version": version,
            "champions": champions,
            "items": items,
            "item_prices": item_prices,
            "item_categories": item_categories,
            "augments": augments,
            "augment_rarities": augment_rarities,
        }

    def _fetch_sgp_page_raw(
        self,
        base_url: str,
        puuid: str,
        start_idx: int,
        page_count: int,
        headers: dict,
        harvest_names: bool = True,
    ) -> Tuple[int, List[dict]]:
        try:
            resp = self._sgp_http.get(
                f"{base_url}/match-history-query/v1/products/lol/player/{puuid}/SUMMARY",
                params={"startIndex": start_idx, "count": page_count},
                headers=headers,
            )
            if resp.status_code == 200:
                payload = resp.json()
                raw_list = payload.get("games") if isinstance(payload, dict) else payload
                if isinstance(raw_list, list) and raw_list:
                    return 200, [
                        g for x in raw_list
                        if (g := self._normalize_sgp_game(x, harvest_names=harvest_names)) is not None
                    ]
                return 200, []
            return resp.status_code, []
        except Exception:
            return 0, []

    def _fetch_sgp_page(
        self, base_url: str, puuid: str, start_idx: int, page_count: int, headers: dict
    ) -> List[dict]:
        code, games = self._fetch_sgp_page_raw(base_url, puuid, start_idx, page_count, headers)
        if code in (401, 403):
            tok, _ = self._get_sgp_token_and_region(force_refresh=True)
            if tok:
                _, games = self._fetch_sgp_page_raw(
                    base_url, puuid, start_idx, page_count, {"Authorization": f"Bearer {tok}"}
                )
        return games

    def _fetch_sgp_history_single_region(
        self,
        puuid: str,
        total_count: int = 60,
        reuse_prefix: Optional[List[dict]] = None,
        start_offset: int = 0,
    ) -> List[dict]:
        """
        严格只向当前大区 SGP 网关请求：
        当已知本区 base_url 时，对所有需要的分页一次性全并发拉取（单轮 RTT ~0.25s 拿齐 60 场）！
        """
        tok, my_reg = self._get_sgp_token_and_region()
        if not tok:
            return []

        base_url: Optional[str] = None
        if my_reg and my_reg in TENCENT_SGP_SERVERS:
            base_url = TENCENT_SGP_SERVERS[my_reg]
        elif self._working_sgp_url:
            base_url = self._working_sgp_url

        headers = {"Authorization": f"Bearer {tok}"}

        if not base_url:
            # 首次未知子大区时探测唯一可用本服网关并锁定
            first_sz = min(20, max(1, total_count))
            p0: List[dict] = []
            for cand_reg, cand_url in list(TENCENT_SGP_SERVERS.items())[:4]:
                g0 = self._fetch_sgp_page(cand_url, puuid, 0, first_sz, headers)
                if g0:
                    base_url = cand_url
                    self._working_sgp_url = cand_url
                    if not self._cached_region:
                        self._cached_region = cand_reg
                    p0 = g0
                    break
            if not base_url or not p0:
                return []
            all_games = list(p0)
            start_offset = 20
        else:
            all_games = list(reuse_prefix) if reuse_prefix else []

        offsets = list(range(start_offset, max(start_offset, total_count), 20))
        if offsets:
            if len(offsets) == 1:
                off = offsets[0]
                all_games.extend(self._fetch_sgp_page(base_url, puuid, off, min(20, total_count - off), headers))
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(offsets))) as pool:
                    futures = [
                        pool.submit(self._fetch_sgp_page, base_url, puuid, off, min(20, total_count - off), headers)
                        for off in offsets
                    ]
                    for fut in futures:
                        all_games.extend(fut.result())

        if not all_games:
            return []

        dedup: List[dict] = []
        seen_ids = set()
        for g in all_games:
            gid = int(g.get("gameId") or 0)
            if gid and gid in seen_ids:
                continue
            if gid:
                seen_ids.add(gid)
            dedup.append(g)
        dedup.sort(key=lambda x: int(x.get("gameCreation") or 0), reverse=True)

        self.cache_db.put_game_details_batch(self.get_active_region(), dedup)
        return dedup

    def _normalize_sgp_game(self, sgp_entry: dict, harvest_names: bool = True) -> Optional[dict]:
        if not isinstance(sgp_entry, dict):
            return None
        info = sgp_entry.get("json") if isinstance(sgp_entry.get("json"), dict) else sgp_entry
        parts_in = info.get("participants")
        if not isinstance(parts_in, list) or not parts_in:
            return None

        identities: List[dict] = []
        participants: List[dict] = []
        for idx, p in enumerate(parts_in, start=1):
            if not isinstance(p, dict):
                continue
            pid = int(p.get("participantId") or idx)
            pu = str(p.get("puuid") or "")
            gn = str(p.get("riotIdGameName") or p.get("gameName") or p.get("summonerName") or "")
            tl = str(p.get("riotIdTagline") or p.get("tagLine") or "")
            identities.append({
                "participantId": pid,
                "player": {"puuid": pu, "gameName": gn, "tagLine": tl, "summonerName": gn},
            })
            stats = {
                "win": bool(p.get("win")),
                "kills": int(p.get("kills") or 0),
                "deaths": int(p.get("deaths") or 0),
                "assists": int(p.get("assists") or 0),
                "totalDamageDealtToChampions": int(p.get("totalDamageDealtToChampions") or 0),
                "totalDamageTaken": int(p.get("totalDamageTaken") or 0),
                "totalHeal": int(p.get("totalHeal") or 0),
                "totalDamageShieldedOnTeammates": int(p.get("totalDamageShieldedOnTeammates") or 0),
                "timeCCingOthers": int(p.get("timeCCingOthers") or 0),
                "goldEarned": int(p.get("goldEarned") or 0),
                "gameEndedInEarlySurrender": bool(p.get("gameEndedInEarlySurrender")),
                "gameEndedInIGNBSurrender": bool(p.get("gameEndedInIGNBSurrender")),
                "teamEarlySurrendered": bool(p.get("teamEarlySurrendered")),
                "wasAfk": bool(p.get("wasAfk")),
            }
            for i in range(7):
                stats[f"item{i}"] = int(p.get(f"item{i}") or 0)
            for a in range(1, 7):
                val = p.get(f"playerAugment{a}") or p.get(f"playerAugment{a}Id") or 0
                stats[f"playerAugment{a}"] = int(val or 0)

            participants.append({
                "participantId": pid,
                "teamId": int(p.get("teamId") or (100 if idx <= 5 else 200)),
                "championId": int(p.get("championId") or 0),
                "stats": stats,
            })

        norm = {
            "gameId": int(info.get("gameId") or 0),
            "gameCreation": int(info.get("gameCreation") or 0),
            "gameDuration": int(info.get("gameDuration") or 0),
            "gameMode": str(info.get("gameMode") or ""),
            "queueId": int(info.get("queueId") or 0),
            "gameVersion": str(info.get("gameVersion") or ""),
            "endOfGameResult": str(info.get("endOfGameResult") or ""),
            "participantIdentities": identities,
            "participants": participants,
        }
        if harvest_names:
            self._harvest_known_players(norm)
        return norm

    def _fetch_lcu_paginated_history(self, puuid: str, total_count: int, enrich_details: int) -> List[dict]:
        """LCU 多页并发回退拉取 + 单条批量 SQL 命中永久缓存 + 仅对近 30 天未缓存对局并发补全"""
        offsets = list(range(0, max(1, total_count), 20))

        def _pull_lcu_page(beg: int) -> List[dict]:
            end = beg + min(19, total_count - beg - 1)
            data = self.get_json(
                f"/lol-match-history/v1/products/lol/{puuid}/matches",
                params={"begIndex": beg, "endIndex": max(beg, end)},
            )
            if isinstance(data, dict):
                g_wrap = data.get("games")
                if isinstance(g_wrap, dict) and isinstance(g_wrap.get("games"), list):
                    return g_wrap["games"]
                if isinstance(g_wrap, list):
                    return g_wrap
            return []

        raw_games: List[dict] = []
        if len(offsets) == 1:
            raw_games = _pull_lcu_page(0)
        else:
            with ThreadPoolExecutor(max_workers=len(offsets)) as pool:
                for chunk in pool.map(_pull_lcu_page, offsets):
                    raw_games.extend(chunk)

        seen = set()
        unique_games: List[dict] = []
        for g in raw_games:
            gid = int(g.get("gameId") or 0)
            if gid and gid in seen:
                continue
            if gid:
                seen.add(gid)
            unique_games.append(g)
        unique_games.sort(key=lambda x: int(x.get("gameCreation") or 0), reverse=True)
        if not unique_games:
            return []

        reg = self.get_active_region()
        need_lookup_gids = [
            int(g.get("gameId") or 0)
            for g in unique_games
            if int(g.get("gameId") or 0) and len(g.get("participants") or []) < 6
        ]
        db_cached_map = self.cache_db.get_game_details_batch(reg, need_lookup_gids)

        cutoff_ms = int(time.time() * 1000) - _THIRTY_DAYS_MS
        final_map: Dict[int, dict] = {}
        to_fetch_ids: List[int] = []

        for idx, g in enumerate(unique_games):
            gid = int(g.get("gameId") or 0)
            if not gid:
                continue
            if len(g.get("participants") or []) >= 6:
                self._harvest_known_players(g)
                final_map[gid] = g
                continue
            if gid in db_cached_map and len(db_cached_map[gid].get("participants") or []) >= 6:
                self._harvest_known_players(db_cached_map[gid])
                final_map[gid] = db_cached_map[gid]
                continue
            if len(to_fetch_ids) < enrich_details:
                gm = str(g.get("gameMode") or "").upper()
                qid = int(g.get("queueId") or 0)
                gc = int(g.get("gameCreation") or 0)
                is_recent_aram = (gm in ("KIWI", "ARAM") or qid in (2400, 450)) and (gc == 0 or gc >= cutoff_ms)
                if is_recent_aram or idx < 10:
                    to_fetch_ids.append(gid)

        if to_fetch_ids:
            newly_fetched: List[dict] = []

            def _fetch_detail(gid: int) -> Tuple[int, Optional[dict]]:
                d = self.get_json(f"/lol-match-history/v1/games/{gid}")
                if isinstance(d, dict) and d.get("participants"):
                    return gid, d
                return gid, None

            with ThreadPoolExecutor(max_workers=min(8, len(to_fetch_ids))) as pool:
                for gid, det in pool.map(_fetch_detail, to_fetch_ids):
                    if det is not None:
                        self._harvest_known_players(det)
                        final_map[gid] = det
                        newly_fetched.append(det)

            if newly_fetched:
                self.cache_db.put_game_details_batch(reg, newly_fetched)

        return [final_map.get(int(g.get("gameId") or 0), g) for g in unique_games]

    def _evict_expired_history_locked(self, now: float) -> None:
        """在持锁状态下主动清理超过 TTL 的战绩内存缓存，防止大对象长期滞留"""
        ttl = self._history_cache_ttl
        while self._history_mem_cache:
            oldest_k, oldest_v = next(iter(self._history_mem_cache.items()))
            if (now - oldest_v[0]) >= ttl or len(self._history_mem_cache) > self._history_cache_cap:
                self._history_mem_cache.pop(oldest_k, None)
            else:
                break

    def get_match_history(self, puuid: str, count: int = 60, enrich_details: int = 40) -> List[dict]:
        if not puuid:
            return []
        reg = self.get_active_region()
        now = time.time()
        mkey = (reg, puuid)
        with self._state_lock:
            self._evict_expired_history_locked(now)
            cached_entry = self._history_mem_cache.get(mkey)
            if cached_entry is not None:
                if (now - cached_entry[0]) >= self._history_cache_ttl:
                    self._history_mem_cache.pop(mkey, None)
                    cached_entry = None
                else:
                    self._history_mem_cache.move_to_end(mkey)

        if cached_entry is not None:
            ts, prev_cnt, prev_games = cached_entry
            if (now - ts) < self._history_cache_ttl:
                if prev_cnt >= count or len(prev_games) < prev_cnt:
                    return prev_games[:count]
                if prev_cnt >= 20 and len(prev_games) >= max(15, prev_cnt - 5):
                    ext = self._fetch_sgp_history_single_region(
                        puuid, total_count=count, reuse_prefix=prev_games, start_offset=prev_cnt
                    )
                    if ext:
                        with self._state_lock:
                            self._history_mem_cache[mkey] = (now, count, ext)
                            self._history_mem_cache.move_to_end(mkey)
                            self._evict_expired_history_locked(now)
                        return ext[:count]

        games = self._fetch_sgp_history_single_region(puuid, total_count=count)
        if not games:
            games = self._fetch_lcu_paginated_history(puuid, total_count=count, enrich_details=enrich_details)

        if games:
            with self._state_lock:
                self._history_mem_cache[mkey] = (now, count, games)
                self._history_mem_cache.move_to_end(mkey)
                self._evict_expired_history_locked(now)
        return games[:count]

    def clear_player_cache(self, puuid: Optional[str] = None) -> None:
        reg = self.get_active_region()
        with self._state_lock:
            if puuid:
                self._history_mem_cache.pop((reg, puuid), None)
            else:
                self._history_mem_cache.clear()
        if puuid:
            self.cache_db.invalidate_player(reg, puuid)

    def get_live_active_player_state(self, item_prices: Optional[Dict[str, int]] = None) -> Optional[LivePlayerBuildState]:
        """
        从官方本地只读端口 127.0.0.1:2999 读取当前玩家的实时等级、金币、已出装备与面板属性，
        供选牌引擎精准判断轮次（3/7/11/15 级）、识别特殊玩法（如 AP 女枪/钢门卡特）与折算金币边际效用。
        """
        try:
            r_ap = self._live_http.get("https://127.0.0.1:2999/liveclientdata/activeplayer", timeout=0.6)
            if r_ap.status_code != 200:
                return None
            ap = r_ap.json()
            if not isinstance(ap, dict):
                return None
            stats = ap.get("championStats") or {}
            level = int(ap.get("level") or 3)
            cur_gold = float(ap.get("currentGold") or 0.0)
            crit_raw = float(stats.get("critChance") or 0.0)
            crit_norm = crit_raw / 100.0 if crit_raw > 1.5 else crit_raw

            act_name = str(ap.get("riotId") or ap.get("summonerName") or "").strip()
            item_ids: List[str] = []
            item_names: List[str] = []
            items_gold = 0.0
            try:
                r_pl = self._live_http.get("https://127.0.0.1:2999/liveclientdata/playerlist", timeout=0.6)
                if r_pl.status_code == 200:
                    plist = r_pl.json()
                    if isinstance(plist, list):
                        act_lo = act_name.lower()
                        act_base = act_lo.split("#")[0]
                        for p in plist:
                            if not isinstance(p, dict):
                                continue
                            rn = str(p.get("riotId") or p.get("summonerName") or "").strip().lower()
                            gn = str(p.get("riotIdGameName") or "").strip().lower()
                            if act_lo and (rn == act_lo or (act_base and (rn.split("#")[0] == act_base or gn == act_base))):
                                for it in p.get("items") or []:
                                    if not isinstance(it, dict):
                                        continue
                                    iid = str(it.get("itemID") or "").strip()
                                    iname = str(it.get("displayName") or "").strip()
                                    cnt = max(1, int(it.get("count") or 1))
                                    pr = float(it.get("price") or 0.0)
                                    if pr <= 0 and item_prices and iid in item_prices:
                                        pr = float(item_prices[iid])
                                    if iid and iid != "0":
                                        item_ids.append(iid)
                                        if iname:
                                            item_names.append(iname)
                                        items_gold += pr * cnt
                                break
            except Exception:
                pass

            return LivePlayerBuildState(
                level=level,
                current_gold=cur_gold,
                items_gold=items_gold,
                item_ids=item_ids,
                item_names=item_names,
                attack_damage=float(stats.get("attackDamage") or 0.0),
                ability_power=float(stats.get("abilityPower") or 0.0),
                crit_chance=max(0.0, min(1.0, crit_norm)),
                attack_speed=float(stats.get("attackSpeed") or 0.0),
                max_health=float(stats.get("maxHealth") or 0.0),
                armor=float(stats.get("armor") or 0.0),
                magic_resist=float(stats.get("magicResist") or 0.0),
                ability_haste=float(stats.get("abilityHaste") or 0.0),
            )
        except Exception:
            return None

    def get_live_client_playerlist(self) -> Tuple[Optional[str], List[dict]]:
        try:
            r_list = self._live_http.get("https://127.0.0.1:2999/liveclientdata/playerlist")
            if r_list.status_code != 200:
                return None, []
            plist = r_list.json()
            active_name = None
            r_act = self._live_http.get("https://127.0.0.1:2999/liveclientdata/activeplayername")
            if r_act.status_code == 200:
                active_name = str(r_act.json()).strip()
            return active_name, plist if isinstance(plist, list) else []
        except Exception:
            return None, []

    def _parse_team_member(self, raw: dict, team_label: str, my_puuid: str, my_sid: str) -> RosterPlayer:
        puuid = str(raw.get("puuid") or "").strip()
        sid = str(raw.get("summonerId") or "").strip()
        champ_id = str(raw.get("championId") or raw.get("selectedChampionId") or "0")

        gname = str(raw.get("gameName") or raw.get("riotIdGameName") or "").strip()
        tline = str(raw.get("tagLine") or raw.get("riotIdTagLine") or "").strip()
        sname = str(raw.get("summonerName") or raw.get("riotId") or "").strip()

        if (not puuid or not (gname or sname)) and sid and sid != "0":
            s_info = self.get_summoner_by_id(sid)
            if s_info:
                puuid = puuid or str(s_info.get("puuid") or "")
                gname = gname or str(s_info.get("gameName") or "")
                tline = tline or str(s_info.get("tagLine") or "")
                sname = sname or str(s_info.get("displayName") or "")

        disp = f"{gname}#{tline}" if (gname and tline) else (gname or sname or "匿名召唤师")
        if puuid and disp != "匿名召唤师":
            self._register_known_player(puuid, disp)

        is_self = bool((my_puuid and puuid == my_puuid) or (my_sid and sid and sid == my_sid))
        return RosterPlayer(
            team=team_label,
            puuid=puuid,
            summoner_id=sid,
            display_name=disp,
            champion_id=champ_id,
            is_self=is_self,
        )

    def fetch_session_snapshot(self) -> GameSessionSnapshot:
        if not self.discover():
            act_name, plist = self.get_live_client_playerlist()
            if plist:
                return self._snapshot_from_live_only(act_name, plist)
            return GameSessionSnapshot(connected=False)

        me = self.get_json("/lol-summoner/v1/current-summoner") or {}
        my_puuid = str(me.get("puuid") or "")
        my_sid = str(me.get("summonerId") or "")
        my_gname = str(me.get("gameName") or me.get("displayName") or "")
        my_tag = str(me.get("tagLine") or "")
        my_disp = f"{my_gname}#{my_tag}" if (my_gname and my_tag) else my_gname
        if my_puuid and my_disp:
            self._register_known_player(my_puuid, my_disp)

        phase = str(self.get_json("/lol-gameflow/v1/gameflow-phase") or "None")
        snap = GameSessionSnapshot(
            connected=True,
            phase=phase,
            my_puuid=my_puuid,
            my_name=my_disp,
        )

        if phase == "ChampSelect":
            cs = self.get_json("/lol-champ-select/v1/session") or {}
            local_cell = cs.get("localPlayerCellId")
            for m in cs.get("myTeam", []) or []:
                rp = self._parse_team_member(m, "ALLY", my_puuid, my_sid)
                if m.get("cellId") == local_cell:
                    rp.is_self = True
                    snap.my_champion_id = rp.champion_id
                snap.allies.append(rp)

            if not snap.my_champion_id or snap.my_champion_id == "0":
                cur_cid = self.get_json("/lol-champ-select/v1/current-champion")
                if isinstance(cur_cid, int) and cur_cid > 0:
                    snap.my_champion_id = str(cur_cid)

            bench_ids: List[str] = []
            for b_item in cs.get("benchChampions") or []:
                if isinstance(b_item, dict) and b_item.get("championId"):
                    bench_ids.append(str(b_item["championId"]))
                elif isinstance(b_item, (int, str)) and str(b_item) != "0":
                    bench_ids.append(str(b_item))
            for b_id in cs.get("benchChampionIds") or []:
                s_bid = str(b_id or "0")
                if s_bid != "0" and s_bid not in bench_ids:
                    bench_ids.append(s_bid)
            snap.bench_champion_ids = bench_ids

            if cs.get("allowSubsetChampionPicks"):
                sub_list = self.get_json("/lol-lobby-team-builder/champ-select/v1/subset-champion-list")
                if isinstance(sub_list, list):
                    snap.subset_champion_ids = [str(x) for x in sub_list if x and str(x) != "0"]
            return snap

        if phase in ("GameStart", "InProgress", "Reconnect", "PreEndOfGame", "EndOfGame"):
            gf = self.get_json("/lol-gameflow/v1/session") or {}
            gdata = gf.get("gameData") or {}
            snap.game_id = int(gdata.get("gameId") or 0)
            queue_info = gdata.get("queue") or {}
            snap.queue_id = int(queue_info.get("id") or 0)

            t1_raw = gdata.get("teamOne") or []
            t2_raw = gdata.get("teamTwo") or []
            t1 = [self._parse_team_member(x, "T1", my_puuid, my_sid) for x in t1_raw if isinstance(x, dict)]
            t2 = [self._parse_team_member(x, "T2", my_puuid, my_sid) for x in t2_raw if isinstance(x, dict)]

            in_t2 = any(p.is_self for p in t2)
            raw_allies = t2 if in_t2 else t1
            raw_enemies = t1 if in_t2 else t2

            for p in raw_allies:
                p.team = "ALLY"
                if p.is_self:
                    snap.my_champion_id = p.champion_id
            for p in raw_enemies:
                p.team = "ENEMY"

            snap.allies = raw_allies
            snap.enemies = raw_enemies

            act_name, plist = self.get_live_client_playerlist()
            if plist:
                self._enrich_with_live_data(snap, act_name, plist)

        return snap

    @staticmethod
    def find_lol_client_window() -> Optional[Tuple[int, int, int, int]]:
        hwnd = win32gui.FindWindow("RCLIENT", "League of Legends")
        if not hwnd:
            hwnd = win32gui.FindWindow(None, "League of Legends")
        if not hwnd or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return None
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            w, h = r - l, b - t
            if w < 600 or h < 400:
                return None
            return (l, t, w, h)
        except Exception:
            return None

    @staticmethod
    def _enrich_with_live_data(snap: GameSessionSnapshot, act_name: Optional[str], plist: List[dict]) -> None:
        by_name: Dict[str, dict] = {}
        for item in plist:
            rn = str(item.get("riotId") or item.get("summonerName") or "").strip()
            gn = str(item.get("riotIdGameName") or "").strip()
            if rn:
                by_name[rn.lower()] = item
            if gn:
                by_name[gn.lower()] = item

        for p in snap.allies + snap.enemies:
            key1 = p.display_name.lower()
            key2 = p.display_name.split("#")[0].lower()
            matched = by_name.get(key1) or by_name.get(key2)
            if matched:
                cname = str(matched.get("championName") or "").strip()
                if cname:
                    p.champion_name = cname
                if p.is_self and cname:
                    snap.my_champion_name = cname

        if not snap.my_champion_name and act_name:
            m = by_name.get(act_name.lower()) or by_name.get(act_name.split("#")[0].lower())
            if m:
                snap.my_champion_name = str(m.get("championName") or "")

    @staticmethod
    def _snapshot_from_live_only(act_name: Optional[str], plist: List[dict]) -> GameSessionSnapshot:
        snap = GameSessionSnapshot(connected=True, phase="InProgress", my_name=act_name or "")
        my_team_code = "ORDER"
        for item in plist:
            rn = str(item.get("riotId") or item.get("summonerName") or "")
            if act_name and (rn == act_name or rn.split("#")[0] == act_name.split("#")[0]):
                my_team_code = str(item.get("team") or "ORDER")
                snap.my_champion_name = str(item.get("championName") or "")
                break

        for item in plist:
            rn = str(item.get("riotId") or item.get("summonerName") or "召唤师")
            tcode = str(item.get("team") or "ORDER")
            is_ally = tcode == my_team_code
            is_self = bool(act_name and (rn == act_name or rn.split("#")[0] == act_name.split("#")[0]))
            rp = RosterPlayer(
                team="ALLY" if is_ally else "ENEMY",
                puuid="",
                summoner_id="",
                display_name=rn,
                champion_id="0",
                champion_name=str(item.get("championName") or ""),
                is_self=is_self,
            )
            if is_ally:
                snap.allies.append(rp)
            else:
                snap.enemies.append(rp)
        return snap
