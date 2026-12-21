# -*- coding: utf-8 -*-
"""
每日全自动更新管理器 (daily_updater.py)
职责：
1. 持久化日更配置与当日断点续算进度 (data_updates/daily_auto_update.json)；
2. 适配“不一定每天上线”的习惯：单次默认 80,000 场，多日未更新时自动按缺口温和补额（最高 160,000 场）；
3. 严格游戏空闲护栏：绝不在选人/载入/局内/重连阶段触发 CPU 密集型谱快照重建；
4. 识别快照刚建成时间 (min_rebuild_interval_hours=20h)，避免刚重建完又重复空跑；
5. 自动核验 4 项质检红绿灯 (LCC / axis_agreement / win_t_stat)。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
import threading
import time
from typing import List, Optional, Tuple

from data_loader import LOCAL_UPDATES_DIR


DAILY_CONFIG_FILE = os.path.join(LOCAL_UPDATES_DIR, "daily_auto_update.json")
BUSY_GAME_PHASES = frozenset({"ChampSelect", "GameStart", "InProgress", "Reconnect"})


def _date_str(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time()).strftime("%Y-%m-%d")


@dataclass
class DailyUpdateConfig:
    enabled: bool = True
    daily_target_edges: int = 80_000
    catchup_enabled: bool = True
    catchup_per_day_edges: int = 45_000
    max_catchup_edges: int = 160_000
    auto_rebuild: bool = True
    min_rebuild_interval_hours: float = 20.0
    today_date: str = ""
    today_added_edges: int = 0
    last_rebuild_date: str = ""
    last_rebuild_at: int = 0
    last_anchor_refresh_date: str = ""


class DailyUpdateManager:
    """线程安全的轻量日更调度状态机"""

    def __init__(self, config_path: str = DAILY_CONFIG_FILE):
        self.config_path = config_path
        self._lock = threading.RLock()
        self._last_save_ts: float = 0.0
        self._manual_paused_date: str = ""
        self._cfg = self._load_or_default()

    def _load_or_default(self) -> DailyUpdateConfig:
        cfg = DailyUpdateConfig(today_date=_date_str())
        if not os.path.exists(self.config_path):
            return cfg
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for k in cfg.__dataclass_fields__:
                    if k in raw and raw[k] is not None:
                        cur_v = getattr(cfg, k)
                        if isinstance(cur_v, bool):
                            setattr(cfg, k, bool(raw[k]))
                        elif isinstance(cur_v, int):
                            setattr(cfg, k, int(raw[k]))
                        elif isinstance(cur_v, float):
                            setattr(cfg, k, float(raw[k]))
                        else:
                            setattr(cfg, k, str(raw[k]))
        except Exception:
            pass
        self._roll_day_locked(cfg, time.time())
        return cfg

    def _save_locked(self, force: bool = True) -> None:
        now_m = time.monotonic()
        if not force and (now_m - self._last_save_ts) < 5.0:
            return
        try:
            os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(asdict(self._cfg), f, ensure_ascii=False, indent=2)
            self._last_save_ts = now_m
        except Exception:
            pass

    def _roll_day_locked(self, cfg: DailyUpdateConfig, now_ts: float) -> bool:
        today = _date_str(now_ts)
        if cfg.today_date != today:
            cfg.today_date = today
            cfg.today_added_edges = 0
            return True
        return False

    def get_config(self, now_ts: Optional[float] = None) -> DailyUpdateConfig:
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            if self._roll_day_locked(self._cfg, ts):
                self._save_locked(force=True)
            return DailyUpdateConfig(**asdict(self._cfg))

    def update_settings(
        self,
        enabled: Optional[bool] = None,
        daily_target_edges: Optional[int] = None,
        catchup_enabled: Optional[bool] = None,
        auto_rebuild: Optional[bool] = None,
        max_catchup_edges: Optional[int] = None,
    ) -> DailyUpdateConfig:
        with self._lock:
            if enabled is not None:
                self._cfg.enabled = bool(enabled)
                if self._cfg.enabled:
                    # 用户主动重新打开自动日更时，解除当日手动暂停锁定
                    self._manual_paused_date = ""
            if daily_target_edges is not None:
                self._cfg.daily_target_edges = max(5_000, min(500_000, int(daily_target_edges)))
            if catchup_enabled is not None:
                self._cfg.catchup_enabled = bool(catchup_enabled)
            if auto_rebuild is not None:
                self._cfg.auto_rebuild = bool(auto_rebuild)
            if max_catchup_edges is not None:
                self._cfg.max_catchup_edges = max(
                    self._cfg.daily_target_edges, min(600_000, int(max_catchup_edges))
                )
            self._save_locked(force=True)
            return DailyUpdateConfig(**asdict(self._cfg))

    def set_manual_paused_today(self, paused: bool, now_ts: Optional[float] = None) -> None:
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            self._manual_paused_date = _date_str(ts) if paused else ""

    def is_manual_paused_today(self, now_ts: Optional[float] = None) -> bool:
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            return self._manual_paused_date == _date_str(ts)

    def record_added_edges(self, delta: int, now_ts: Optional[float] = None, force_save: bool = False) -> int:
        if delta <= 0:
            return self.get_config(now_ts).today_added_edges
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            self._roll_day_locked(self._cfg, ts)
            self._cfg.today_added_edges += int(delta)
            self._save_locked(force=force_save)
            return self._cfg.today_added_edges

    def needs_anchor_refresh_today(self, now_ts: Optional[float] = None) -> bool:
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            return self._cfg.last_anchor_refresh_date != _date_str(ts)

    def mark_anchor_refreshed(self, now_ts: Optional[float] = None) -> None:
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            self._cfg.last_anchor_refresh_date = _date_str(ts)
            self._save_locked(force=True)

    def mark_rebuild_completed(self, meta: dict, now_ts: Optional[float] = None) -> List[str]:
        """登记快照完成时间并返回 4 项体检异常告警列表（空列表表示全部绿灯）"""
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            self._roll_day_locked(self._cfg, ts)
            built = int(meta.get("built_at") or ts)
            self._cfg.last_rebuild_date = _date_str(built)
            self._cfg.last_rebuild_at = built
            self._save_locked(force=True)
        return self.inspect_snapshot_health(meta)

    @staticmethod
    def inspect_snapshot_health(meta: dict) -> List[str]:
        warnings: List[str] = []
        lcc = float(meta.get("lcc_ratio", 1.0) or 0.0)
        agree = float(meta.get("axis_agreement", 1.0) or 0.0)
        win_t = abs(float(meta.get("win_t_stat", 0.0) or 0.0))
        edges = int(meta.get("total_edges", 0) or 0)
        if edges >= 1000 and lcc < 0.99:
            warnings.append(f"LCC连通占比偏低({lcc:.1%})")
        if edges >= 1000 and agree < 0.95:
            warnings.append(f"双初值收敛偏低({agree:.3f})")
        if edges >= 1000 and win_t < 2.5:
            warnings.append(f"胜负定向显著度异常(win_t={win_t:.2f})")
        return warnings

    @staticmethod
    def is_phase_idle_for_rebuild(connected: bool, phase: str) -> bool:
        if not connected:
            return False
        return str(phase or "") not in BUSY_GAME_PHASES

    def _effective_last_rebuild_ts(self, snap_built_at: int) -> int:
        return max(int(self._cfg.last_rebuild_at or 0), int(snap_built_at or 0))

    def compute_effective_target(
        self, snap_built_at: int = 0, now_ts: Optional[float] = None
    ) -> Tuple[int, int]:
        """
        返回 (本次有效日更目标场数, 距上次重建间隔天数)。
        支持“不一定每天上线”的温和漏日补额：
        - 间隔 <= 1 天：按 daily_target_edges（默认 80,000）
        - 间隔 >= 2 天且开启补额：min(max_catchup_edges, max(daily_target_edges, gap_days * 45,000))
        """
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            base = max(5_000, int(self._cfg.daily_target_edges))
            last_ts = self._effective_last_rebuild_ts(snap_built_at)
            if last_ts <= 0:
                return base, 1
            gap_days = max(0, int((ts - last_ts) // 86400))
            if self._cfg.catchup_enabled and gap_days >= 2:
                cap = max(base, int(self._cfg.max_catchup_edges))
                boosted = min(cap, max(base, gap_days * int(self._cfg.catchup_per_day_edges)))
                return boosted, gap_days
            return base, gap_days

    def is_snapshot_fresh(self, snap_built_at: int = 0, now_ts: Optional[float] = None) -> bool:
        """若快照距今不足 min_rebuild_interval_hours (默认 20h)，视为已新鲜，避免重复空跑"""
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            last_ts = self._effective_last_rebuild_ts(snap_built_at)
            if last_ts <= 0:
                return False
            return (ts - last_ts) < float(self._cfg.min_rebuild_interval_hours) * 3600.0

    def evaluate_action(
        self,
        connected: bool,
        phase: str,
        snap_built_at: int = 0,
        crawler_running: bool = False,
        crawler_paused: bool = False,
        rebuild_running: bool = False,
        now_ts: Optional[float] = None,
    ) -> Tuple[str, int, int]:
        """
        判定当前应执行的日更动作，返回 (action, today_added, effective_target)：
        - disabled: 自动日更开关已关闭
        - rebuilding: 正在重建快照
        - done_today: 当前快照已新鲜（<20h）或今日定额+重建均已完成
        - manual_paused: 用户今日手动暂停过，尊重人工控制
        - wait_client: 未连接客户端
        - crawling: 正在自动/手动采集中
        - start_crawl: 应拉起定额日更采集
        - start_rebuild: 今日采够定额且处于游戏空闲期，应自动重建快照
        - wait_idle_rebuild: 今日采够定额，但玩家正在选人/对局中，挂起等待打完再建
        """
        with self._lock:
            ts = now_ts if now_ts is not None else time.time()
            if self._roll_day_locked(self._cfg, ts):
                self._save_locked(force=True)

            target, _gap = self.compute_effective_target(snap_built_at, now_ts=ts)
            added = int(self._cfg.today_added_edges)

            if not self._cfg.enabled:
                return "disabled", added, target
            if rebuild_running:
                return "rebuilding", added, target

            # 快照在 20 小时内刚建好（例如刚手工重建过）且当日尚未走完新一轮重建周期 -> 视作已更新
            fresh = self.is_snapshot_fresh(snap_built_at, now_ts=ts)
            rebuilt_today = self._cfg.last_rebuild_date == self._cfg.today_date
            if fresh or (rebuilt_today and added >= target):
                return "done_today", added, target

            if self._manual_paused_date == self._cfg.today_date:
                return "manual_paused", added, target

            if added < target:
                if crawler_running and not crawler_paused:
                    return "crawling", added, target
                if not connected:
                    return "wait_client", added, target
                return "start_crawl", added, target

            # 今日净新增已达标
            if not self._cfg.auto_rebuild:
                return "done_today", added, target
            if self.is_phase_idle_for_rebuild(connected, phase):
                return "start_rebuild", added, target
            return "wait_idle_rebuild", added, target

    def format_status_badge(
        self,
        snap_built_at: int = 0,
        crawler_running: bool = False,
        rebuild_running: bool = False,
        connected: bool = False,
        phase: str = "None",
        now_ts: Optional[float] = None,
    ) -> str:
        act, added, target = self.evaluate_action(
            connected=connected,
            phase=phase,
            snap_built_at=snap_built_at,
            crawler_running=crawler_running,
            crawler_paused=False,
            rebuild_running=rebuild_running,
            now_ts=now_ts,
        )
        if act == "disabled":
            return "自动日更:关"
        if act == "rebuilding":
            return "日更:自动重建中"
        if act == "done_today":
            last_ts = self._effective_last_rebuild_ts(snap_built_at)
            d_txt = datetime.fromtimestamp(last_ts).strftime("%m-%d %H:%M") if last_ts > 0 else "已同步"
            return f"日更完成({d_txt})"
        if act == "manual_paused":
            return f"日更已手停({added:,}/{target:,})"
        if act == "wait_idle_rebuild":
            return "日更已采满·待打完自动重建"
        if act == "start_rebuild":
            return "日更已采满·准备自动重建"
        if act in ("crawling", "start_crawl"):
            return f"日更 {added:,}/{target:,}场"
        return f"待连客户端({added:,}/{target:,})"
