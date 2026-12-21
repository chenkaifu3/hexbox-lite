# -*- coding: utf-8 -*-
"""
HexBox-Lite 独立命令行日更脚本 (daily_update.py)
用途：
- 可手动运行或挂入 Windows 任务计划程序，在客户端开启时自动完成：
  1) 9 个纯单排黄金锚点强制保鲜 + 满 3 天到期高活跃复采 + 三桶均衡定额采集；
  2) 避开对局状态自动执行全图车队 CG 谱分解与 5 折重解；
  3) 自动核验 4 项质检红绿灯 (LCC / axis_agreement / win_t_stat) 并更新日更进度。

用法示例：
  python daily_update.py                      # 按配置自动计算目标（默认 80,000 场，多日未上线自动补额至上限 160,000 场）
  python daily_update.py --target-edges 60000 # 指定本次净新增目标场数
  python daily_update.py --crawl-only         # 仅执行定额保鲜采集，不重建快照
  python daily_update.py --rebuild-only       # 仅立即重建快照（可配 --force 跳过 20h 冷却）
"""
from __future__ import annotations

import argparse
from datetime import datetime
import sys
import threading
import time

import urllib3

from daily_updater import DailyUpdateManager
from data_loader import DEFAULT_HEXBOX_ROOT, HexDataStore
from hn1_crawler import CrawlerStatus, Hn1HexCrawler
from lcu_client import LcuConnector
from mmr_estimator import MmrEstimator


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="HexBox-Lite 艾欧尼亚海斗数据定额保鲜采集与谱快照重建脚本")
    ap.add_argument("--region", default="HN1", help="目标大区，默认 HN1 (艾欧尼亚)")
    ap.add_argument("--target-edges", type=int, default=0, help="本次定额净新增场数（0=使用配置与漏日补额）")
    ap.add_argument("--crawl-only", action="store_true", help="仅定额保鲜采集，不重建快照")
    ap.add_argument("--rebuild-only", action="store_true", help="仅重建快照，不执行采集")
    ap.add_argument("--force", action="store_true", help="忽略 20 小时快照新鲜度保护强制执行")
    ap.add_argument("--wait-client-sec", type=int, default=30, help="等待客户端连接最长时间（秒），默认 30")
    return ap.parse_args()


def main() -> int:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    args = parse_args()
    reg = (args.region or "HN1").upper()

    mgr = DailyUpdateManager()
    store = HexDataStore(DEFAULT_HEXBOX_ROOT)
    lcu = LcuConnector()
    est = MmrEstimator(store, lcu)

    try:
        meta = lcu.cache_db.get_snapshot_meta(reg)
        snap_ts = int(meta["built_at"]) if meta else 0
        eff_target, gap_days = mgr.compute_effective_target(snap_ts)
        target = int(args.target_edges) if int(args.target_edges) > 0 else eff_target

        if not args.force and not args.crawl_only and mgr.is_snapshot_fresh(snap_ts):
            d_str = datetime.fromtimestamp(snap_ts).strftime("%Y-%m-%d %H:%M") if snap_ts else "未知"
            print(f"[SKIP] 当前快照构建于 {d_str}（不足 {mgr.get_config().min_rebuild_interval_hours:.0f} 小时），无需重复更新。加 --force 可强制执行。")
            return 0

        if not args.rebuild_only:
            connected = False
            deadline = time.time() + max(1, int(args.wait_client_sec))
            while time.time() <= deadline:
                if lcu.discover():
                    connected = True
                    break
                time.sleep(2.0)
            if not connected:
                print("[WARN] 未检测到运行中的英雄联盟客户端，退出本次日更采集。")
                return 2

            cfg = mgr.get_config()
            rem = target if args.target_edges > 0 or args.force else max(0, target - cfg.today_added_edges)
            if rem <= 0:
                print(f"[INFO] 今日已累计新增 {cfg.today_added_edges:,} 场，已达本次目标 {target:,} 场。")
            else:
                anchor_pus = [
                    str(a.get("puuid") or "").strip()
                    for a in est.load_calibration_anchors(reg)
                    if a.get("puuid")
                ]
                due_recrawl = lcu.cache_db.get_due_recrawl_puuids(reg, limit=800)
                print(
                    f"[CRAWL] 开始 {reg} 定额保鲜采集：目标 +{rem:,} 场（距上次重建 {gap_days} 天 · "
                    f"锚点保鲜 {len(anchor_pus)} 人 · 到期复采 {len(due_recrawl)} 人）"
                )
                done_evt = threading.Event()
                last_print = [0.0]

                def _on_status(st: CrawlerStatus) -> None:
                    now = time.monotonic()
                    if st.goal_reached or not st.running or (now - last_print[0]) >= 5.0:
                        last_print[0] = now
                        print(f"  -> 总库 {st.total_edges:,} 场 | {st.message}", flush=True)
                    if not st.running:
                        done_evt.set()

                crawler = Hn1HexCrawler(
                    lcu=lcu,
                    cache_db=lcu.cache_db,
                    region=reg,
                    on_status=_on_status,
                    on_edges_added=lambda d: mgr.record_added_edges(int(d), force_save=False),
                    on_goal_reached=lambda _n: done_evt.set(),
                )
                crawler.start(
                    edge_goal=rem,
                    priority_puuids=anchor_pus,
                    recrawl_puuids=due_recrawl,
                    auto_mode=True,
                )
                mgr.mark_anchor_refreshed()
                try:
                    while not done_evt.wait(timeout=1.0):
                        pass
                except KeyboardInterrupt:
                    print("\n[STOP] 收到中断信号，正在安全停采...")
                    crawler.stop()
                    mgr.record_added_edges(0, force_save=True)
                    return 130
                crawler.stop()
                mgr.record_added_edges(0, force_save=True)

        if args.crawl_only:
            print("[DONE] 已完成定额保鲜采集（--crawl-only 跳过重建）。")
            return 0

        # 重建前检查是否正在对局中（如客户端在线且处于选人/对局，提示等待后再建）
        if lcu.discover():
            phase = str(lcu.get_json("/lol-gameflow/v1/gameflow-phase") or "None")
            if not mgr.is_phase_idle_for_rebuild(True, phase) and not args.force:
                print(f"[WAIT] 当前客户端处于 {phase}（选人/对局中），为防团战掉帧跳过本次自动重建；加 --force 可强制执行。")
                return 0

        print(f"[REBUILD] 开始重建 {reg} 谱分解快照（全图车队 CG + 5 折重解）...", flush=True)
        t0 = time.perf_counter()
        new_meta = est.rebuild_region_snapshot(reg)
        dt = time.perf_counter() - t0
        warns = mgr.mark_rebuild_completed(new_meta)
        cal = est.get_scale_calibration(reg)
        print(
            f"[OK] 重建完成 ({dt:.1f}s) | {new_meta.get('total_edges', 0):,} 场 / "
            f"{new_meta.get('total_players', 0):,} 人 / {new_meta.get('scored_players', 0):,} 正式分 | "
            f"LCC={new_meta.get('lcc_ratio', 1.0):.1%} λ2={new_meta.get('lambda2', 0.0):.5f} "
            f"win_t={new_meta.get('win_t_stat', 0.0):.2f} agree={new_meta.get('axis_agreement', 0.0):.4f} | "
            f"标尺={cal.matched_count}点(slope={cal.slope:.4f})"
        )
        if warns:
            print(f"[ALERT] 质检告警：{'；'.join(warns)}")
            return 3
        return 0
    finally:
        lcu.cache_db.close()


if __name__ == "__main__":
    sys.exit(main())
