# -*- coding: utf-8 -*-
"""
HexBox 官网查分 · 一键只读对账分析工具 GUI (eval_tim_benchmark_gui.py)
定位：
- 完全独立于主软件，不修改 haidou_cache.db、不介入隐藏分算法、不干扰后台挂机采集；
- 双击「一键官网对账.bat」即可启动：打开自动 1 秒出离线快照对账，点一下即可跑纯只读 Live 实时刷新对比。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

# 必须在导入 PyQt5 之前先加载 onnxruntime，防止 Windows 下与 PyQt5 DLL 顺序冲突静默闪退
try:
    import onnxruntime  # noqa: F401
except Exception:
    pass

from eval_tim_benchmark import (
    CSV_OUT_PATH,
    DEFAULT_TIM_GROUP2_DIR,
    run_benchmark,
)

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


class _NumericItem(QTableWidgetItem):
    """支持按数值准确排序的表格项"""

    def __init__(self, text: str, sort_val: Optional[float] = None):
        super().__init__(text)
        self._sort_val = sort_val
        self.setTextAlignment(Qt.AlignCenter)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _NumericItem):
            a = self._sort_val
            b = other._sort_val
            if a is not None and b is not None:
                return a < b
            if a is None and b is not None:
                return True
            if a is not None and b is None:
                return False
        return super().__lt__(other)


class _BenchmarkWorker(QThread):
    progress = pyqtSignal(int, int, str)
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, scan_dir: str, days: int, live: bool, rescan: bool = False):
        super().__init__()
        self.scan_dir = scan_dir
        self.days = days
        self.live = live
        self.rescan = rescan

    def run(self) -> None:
        try:
            res = run_benchmark(
                scan_dir=self.scan_dir,
                days=self.days,
                live=self.live,
                rescan=self.rescan,
                progress_cb=lambda c, t, m: self.progress.emit(int(c), int(t), str(m)),
            )
            if not res.get("ok"):
                self.failed.emit(str(res.get("error") or "未知错误"))
            else:
                self.finished_ok.emit(res)
        except Exception as exc:
            self.failed.emit(f"对账执行异常: {exc}")


class _KpiCard(QFrame):
    def __init__(self, title: str):
        super().__init__()
        self.setObjectName("KpiCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(4)
        self.lbl_title = QLabel(title)
        self.lbl_title.setObjectName("KpiTitle")
        self.lbl_main = QLabel("--")
        self.lbl_main.setObjectName("KpiMain")
        self.lbl_sub = QLabel("等待对账...")
        self.lbl_sub.setObjectName("KpiSub")
        self.lbl_sub.setWordWrap(True)
        lay.addWidget(self.lbl_title)
        lay.addWidget(self.lbl_main)
        lay.addWidget(self.lbl_sub)

    def set_data(self, main_text: str, sub_text: str, accent: str = "#E2E8F0") -> None:
        self.lbl_main.setText(main_text)
        self.lbl_main.setStyleSheet(f"color: {accent}; font-size: 19px; font-weight: 700;")
        self.lbl_sub.setText(sub_text)


class TimBenchmarkWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("HexBox 官网查分 · 一键对账分析（独立只读）")
        self.resize(1220, 760)
        self.scan_dir = DEFAULT_TIM_GROUP2_DIR
        self._worker: Optional[_BenchmarkWorker] = None
        self._last_res: Optional[Dict[str, Any]] = None

        self._init_style()
        self._init_ui()
        # 打开窗口后自动秒跑一次离线快照对账，实现真正“一键即看”
        self._start_run(live=False)

    def _init_style(self) -> None:
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #0F172A;
                color: #E2E8F0;
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
            }
            QFrame#TopBar, QFrame#KpiCard {
                background-color: #1E293B;
                border: 1px solid #334155;
                border-radius: 10px;
            }
            QLabel#KpiTitle {
                color: #94A3B8;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#KpiMain {
                color: #F8FAFC;
                font-size: 19px;
                font-weight: 700;
            }
            QLabel#KpiSub {
                color: #94A3B8;
                font-size: 11px;
            }
            QPushButton {
                background-color: #334155;
                color: #F8FAFC;
                border: 1px solid #475569;
                border-radius: 7px;
                padding: 7px 14px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #475569; }
            QPushButton:disabled { background-color: #1E293B; color: #64748B; border-color: #334155; }
            QPushButton#BtnFast {
                background-color: #2563EB;
                border-color: #3B82F6;
            }
            QPushButton#BtnFast:hover { background-color: #1D4ED8; }
            QPushButton#BtnLive {
                background-color: #059669;
                border-color: #10B981;
            }
            QPushButton#BtnLive:hover { background-color: #047857; }
            QComboBox {
                background-color: #0F172A;
                color: #E2E8F0;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 5px 10px;
                min-width: 96px;
            }
            QComboBox QAbstractItemView {
                background-color: #1E293B;
                color: #E2E8F0;
                selection-background-color: #2563EB;
            }
            QTabWidget::pane {
                border: 1px solid #334155;
                border-radius: 8px;
                background-color: #1E293B;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #1E293B;
                color: #94A3B8;
                border: 1px solid #334155;
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                padding: 7px 16px;
                margin-right: 4px;
                font-weight: 600;
            }
            QTabBar::tab:selected {
                background-color: #2563EB;
                color: #FFFFFF;
                border-color: #3B82F6;
            }
            QTableWidget {
                background-color: #0F172A;
                alternate-background-color: #162033;
                color: #E2E8F0;
                gridline-color: #263348;
                border: none;
                selection-background-color: #1E3A5F;
            }
            QHeaderView::section {
                background-color: #1E293B;
                color: #CBD5E1;
                border: none;
                border-bottom: 1px solid #334155;
                border-right: 1px solid #263348;
                padding: 6px 8px;
                font-weight: 600;
            }
            QProgressBar {
                background-color: #0F172A;
                border: 1px solid #334155;
                border-radius: 5px;
                height: 8px;
                text-align: center;
            }
            QProgressBar::chunk {
                background-color: #38BDF8;
                border-radius: 4px;
            }
            QTextEdit {
                background-color: #0F172A;
                color: #CBD5E1;
                border: none;
                font-family: Consolas, "Microsoft YaHei UI", monospace;
                font-size: 12px;
                padding: 8px;
            }
            QScrollBar:vertical {
                background: #0F172A;
                width: 9px;
                margin: 2px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #475569;
                min-height: 28px;
                border-radius: 4px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        """)

    def _init_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 顶部控制栏
        top_frame = QFrame()
        top_frame.setObjectName("TopBar")
        top_lay = QVBoxLayout(top_frame)
        top_lay.setContentsMargins(12, 10, 12, 10)
        top_lay.setSpacing(8)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_fast = QPushButton("⚡ 快速离线对账 (1秒)")
        self.btn_fast.setObjectName("BtnFast")
        self.btn_fast.clicked.connect(lambda: self._start_run(live=False))

        self.btn_live = QPushButton("🔄 实时刷新对比 (Live)")
        self.btn_live.setObjectName("BtnLive")
        self.btn_live.setToolTip("纯只读走客户端 LCU 拉取近30天战绩，同时对比离线快照分 / 客户端Live分 / 全员纯实时投影分")
        self.btn_live.clicked.connect(lambda: self._start_run(live=True))

        self.cmb_days = QComboBox()
        self.cmb_days.addItem("全部日期", 0)
        self.cmb_days.addItem("仅近 1 天", 1)
        self.cmb_days.addItem("仅近 3 天", 3)
        self.cmb_days.addItem("仅近 7 天", 7)
        self.cmb_days.addItem("仅近 30 天", 30)

        self.btn_dir = QPushButton("📂 换图库目录")
        self.btn_dir.clicked.connect(self._choose_dir)

        self.btn_csv = QPushButton("📊 打开CSV")
        self.btn_csv.clicked.connect(self._open_csv)

        self.btn_open_dir = QPushButton("🖼️ 打开TIM目录")
        self.btn_open_dir.clicked.connect(self._open_scan_dir)

        btn_row.addWidget(self.btn_fast)
        btn_row.addWidget(self.btn_live)
        btn_row.addWidget(QLabel("范围:"))
        btn_row.addWidget(self.cmb_days)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_dir)
        btn_row.addWidget(self.btn_csv)
        btn_row.addWidget(self.btn_open_dir)
        top_lay.addLayout(btn_row)

        stat_row = QHBoxLayout()
        self.lbl_status = QLabel(f"只读模式 · 绝不修改主库与算法 | 当前目录: {self.scan_dir}")
        self.lbl_status.setStyleSheet("color: #94A3B8; font-size: 12px;")
        self.pbar = QProgressBar()
        self.pbar.setRange(0, 100)
        self.pbar.setValue(0)
        self.pbar.setTextVisible(False)
        self.pbar.setFixedWidth(220)
        self.pbar.setVisible(False)
        stat_row.addWidget(self.lbl_status, 1)
        stat_row.addWidget(self.pbar)
        top_lay.addLayout(stat_row)
        root.addWidget(top_frame)

        # 4 张核心 KPI 卡片
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)
        self.card_cov = _KpiCard("样本命中 & 本地快照")
        self.card_all = _KpiCard("全部玩家误差")
        self.card_hi = _KpiCard("官网稳定性「高」")
        self.card_bias = _KpiCard("系统偏移 & 对比")
        for c in (self.card_cov, self.card_all, self.card_hi, self.card_bias):
            kpi_row.addWidget(c, 1)
        root.addLayout(kpi_row)

        # 主体三标签页
        self.tabs = QTabWidget()

        # Tab 1: 玩家明细表
        self.tbl_detail = QTableWidget()
        self.tbl_detail.setAlternatingRowColors(True)
        self.tbl_detail.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tbl_detail.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl_detail.setSortingEnabled(True)
        self.tbl_detail.verticalHeader().setVisible(False)
        self.tbl_detail.verticalHeader().setDefaultSectionSize(30)
        self.tabs.addTab(self.tbl_detail, "📋 玩家对账明细（点击表头可排序）")

        # Tab 2: 分段偏移 & 按天趋势
        tab_trend = QWidget()
        trend_lay = QVBoxLayout(tab_trend)
        trend_lay.setContentsMargins(10, 10, 10, 10)
        trend_lay.setSpacing(8)
        lbl_seg = QLabel("按官网分段误差拆解")
        lbl_seg.setStyleSheet("font-weight: 700; color: #38BDF8;")
        self.tbl_seg = self._make_summary_table()
        lbl_day = QLabel("按日期误差趋势（TIM 群聊往上翻加载历史图后自动累计）")
        lbl_day.setStyleSheet("font-weight: 700; color: #38BDF8;")
        self.tbl_day = self._make_summary_table()
        trend_lay.addWidget(lbl_seg)
        trend_lay.addWidget(self.tbl_seg, 3)
        trend_lay.addWidget(lbl_day)
        trend_lay.addWidget(self.tbl_day, 2)
        self.tabs.addTab(tab_trend, "📈 分段偏移 & 按天趋势")

        # Tab 3: 扫描诊断
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.tabs.addTab(self.txt_log, "🔍 扫描详情 & 未命中名单")

        root.addWidget(self.tabs, 1)

    def _make_summary_table(self) -> QTableWidget:
        t = QTableWidget()
        t.setAlternatingRowColors(True)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.setSelectionBehavior(QTableWidget.SelectRows)
        t.verticalHeader().setVisible(False)
        t.verticalHeader().setDefaultSectionSize(28)
        cols = ["分组", "人数", "MAE", "中位误差", "RMSE", "均值偏移", "相关 r", "≤100分", "≤200分", ">300分"]
        t.setColumnCount(len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        return t

    def _set_busy(self, busy: bool) -> None:
        self.btn_fast.setEnabled(not busy)
        self.btn_live.setEnabled(not busy)
        self.btn_dir.setEnabled(not busy)
        self.cmb_days.setEnabled(not busy)
        self.pbar.setVisible(busy)
        if busy:
            self.pbar.setValue(4)

    def _start_run(self, live: bool) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        days = int(self.cmb_days.currentData() or 0)
        self._set_busy(True)
        mode_txt = "实时刷新对比 (Live)" if live else "快速离线快照对账"
        self.lbl_status.setText(f"正在运行【{mode_txt}】...")
        self._worker = _BenchmarkWorker(self.scan_dir, days=days, live=live, rescan=False)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_progress(self, cur: int, tot: int, msg: str) -> None:
        self.pbar.setMaximum(max(1, tot))
        self.pbar.setValue(min(tot, cur))
        self.lbl_status.setText(msg)

    def _on_failed(self, err: str) -> None:
        self._set_busy(False)
        self.lbl_status.setText(f"失败: {err}")
        QMessageBox.warning(self, "对账失败", err)

    def _on_finished(self, res: Dict[str, Any]) -> None:
        self._set_busy(False)
        self._last_res = res
        live = bool(res.get("live"))
        si = res["snap_info"]
        rows: List[dict] = res["rows"]
        m_all = res["metrics_all"]
        m_hi = res["metrics_hi"]
        m_snap = res["metrics_snap"]
        m_nys = res.get("metrics_nystrom")

        mode_name = "纯只读实时刷新 (Live)" if live else "纯离线快照"
        lcu_tip = ""
        if live and not res.get("lcu_connected"):
            lcu_tip = " | ⚠ 未检测到英雄联盟客户端，已回退离线快照"
        self.lbl_status.setText(
            f"完成【{mode_name}】 · 本地快照 {si['built_str']} ({si['total_edges']:,} 场 / {si['scored_players']:,} 人) · "
            f"扫描 {res['total_files']} 图 / 有效查分卡 {res['profile_cards']} 张 (新识别 {res['new_ocr']}){lcu_tip}"
        )

        # 更新 4 张 KPI 卡片
        self.card_cov.set_data(
            f"{len(rows)} / {res['hn1_dedup']} 人",
            f"艾欧尼亚去重样本 · 有效查分卡 {res['profile_cards']} 张\n快照建于 {si['built_str']}",
            "#38BDF8",
        )
        if m_all["n"] > 0:
            self.card_all.set_data(
                f"MAE {m_all['mae']:.1f}  |  中位 {m_all['med']:.1f}",
                f"相关系数 r = {m_all['r']:.4f}\n≤100分: {m_all['le100']:.0%}   ≤200分: {m_all['le200']:.0%}",
                "#F8FAFC",
            )
            if m_hi["n"] > 0:
                self.card_hi.set_data(
                    f"MAE {m_hi['mae']:.1f}  |  中位 {m_hi['med']:.1f}",
                    f"n={m_hi['n']} 人 | r = {m_hi['r']:.4f}\n≤100分: {m_hi['le100']:.0%}   ≤200分: {m_hi['le200']:.0%}",
                    "#34D399",
                )
            else:
                self.card_hi.set_data("--", "当前范围无高稳定性样本", "#94A3B8")

            gt300_cnt = sum(1 for r in rows if r["abs_diff"] > 300)
            if live and m_nys and m_nys["n"] > 0:
                sub_cmp = (
                    f"快照 MAE {m_snap['mae']:.1f} → 客户端Live {m_all['mae']:.1f}\n"
                    f"全员纯实时投影 MAE {m_nys['mae']:.1f} (中位 {m_nys['med']:.1f})"
                )
            else:
                sub_cmp = f">300 大偏差: {gt300_cnt} 人 ({m_all['gt300']:.0%})\n点右侧【Live】可对照实时近30天投影"
            bias_color = "#FBBF24" if abs(m_all["bias"]) > 100 else "#60A5FA"
            self.card_bias.set_data(f"均值偏 {m_all['bias']:+.1f}", sub_cmp, bias_color)
        else:
            self.card_all.set_data("0 人", "暂无命中样本", "#94A3B8")
            self.card_hi.set_data("--", "", "#94A3B8")
            self.card_bias.set_data("--", "", "#94A3B8")

        self._fill_detail_table(rows, live)
        self._fill_summary_table(self.tbl_seg, res["seg_stats"])
        self._fill_summary_table(self.tbl_day, res["date_stats"])
        self._fill_diag_log(res)

    def _fill_detail_table(self, rows: List[dict], live: bool) -> None:
        t = self.tbl_detail
        t.setSortingEnabled(False)
        t.clearContents()
        if live:
            headers = [
                "日期", "玩家", "官网分", "本地快照", "客户端Live", "纯实时投影",
                "主差值", "纯实时差", "快照场", "近30场", "官网稳", "近局均分", "模式", "官网截至",
            ]
        else:
            headers = [
                "日期", "玩家", "官网分", "本地快照", "差值",
                "本地场", "官网稳", "近局均分", "官网截至", "置信度",
            ]
        t.setColumnCount(len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.setRowCount(len(rows))

        for r_idx, r in enumerate(rows):
            abs_d = int(r["abs_diff"])
            if abs_d <= 100:
                diff_color = QColor("#34D399")
            elif abs_d <= 200:
                diff_color = QColor("#60A5FA")
            elif abs_d <= 300:
                diff_color = QColor("#FBBF24")
            else:
                diff_color = QColor("#F87171")

            if live:
                sm = r["snap_mmr"]
                ny = r["nystrom_mmr"]
                ny_d = r["nystrom_diff"]
                items = [
                    _NumericItem(r["date"], None),
                    _NumericItem(r["name"], None),
                    _NumericItem(str(r["official_mmr"]), r["official_mmr"]),
                    _NumericItem("-" if sm is None else str(sm), sm),
                    _NumericItem(str(r["local_mmr"]), r["local_mmr"]),
                    _NumericItem("-" if ny is None else str(ny), ny),
                    _NumericItem(f"{r['diff']:+d}", abs_d),
                    _NumericItem("-" if ny_d is None else f"{ny_d:+d}", None if ny_d is None else abs(ny_d)),
                    _NumericItem(str(r["games"]), r["games"]),
                    _NumericItem(str(r["live_games"]), r["live_games"]),
                    _NumericItem(r["stability"], None),
                    _NumericItem("-" if not r["recent_avg"] else str(r["recent_avg"]), r["recent_avg"]),
                    _NumericItem(r["live_note"], None),
                    _NumericItem(r["cutoff"], None),
                ]
                items[1].setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
                items[6].setForeground(diff_color)
                f_bold = QFont()
                f_bold.setBold(True)
                items[6].setFont(f_bold)
                if ny_d is not None:
                    a_ny = abs(ny_d)
                    items[7].setForeground(
                        QColor("#34D399") if a_ny <= 100 else QColor("#60A5FA") if a_ny <= 200 else QColor("#FBBF24") if a_ny <= 300 else QColor("#F87171")
                    )
            else:
                items = [
                    _NumericItem(r["date"], None),
                    _NumericItem(r["name"], None),
                    _NumericItem(str(r["official_mmr"]), r["official_mmr"]),
                    _NumericItem(str(r["local_mmr"]), r["local_mmr"]),
                    _NumericItem(f"{r['diff']:+d}", abs_d),
                    _NumericItem(str(r["games"]), r["games"]),
                    _NumericItem(r["stability"], None),
                    _NumericItem("-" if not r["recent_avg"] else str(r["recent_avg"]), r["recent_avg"]),
                    _NumericItem(r["cutoff"], None),
                    _NumericItem(r["conf"], None),
                ]
                items[1].setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
                items[4].setForeground(diff_color)
                f_bold = QFont()
                f_bold.setBold(True)
                items[4].setFont(f_bold)

            for c_idx, it in enumerate(items):
                t.setItem(r_idx, c_idx, it)

        hdr = t.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        t.setSortingEnabled(True)

    def _fill_summary_table(self, tbl: QTableWidget, stat_list: List[tuple]) -> None:
        tbl.setRowCount(len(stat_list))
        for i, (lbl, m) in enumerate(stat_list):
            vals = [
                lbl,
                str(m["n"]),
                f"{m['mae']:.1f}",
                f"{m['med']:.1f}",
                f"{m['rmse']:.1f}",
                f"{m['bias']:+.1f}",
                f"{m['r']:.4f}",
                f"{m['le100']:.0%}",
                f"{m['le200']:.0%}",
                f"{m['gt300']:.0%}",
            ]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                it.setTextAlignment(Qt.AlignCenter)
                tbl.setItem(i, j, it)

    def _fill_diag_log(self, res: Dict[str, Any]) -> None:
        si = res["snap_info"]
        lines = [
            f"扫描目录: {res['scan_dir']}",
            f"本地快照: 建成于 {si['built_str']} | 超边 {si['total_edges']:,} 场 | 有分 {si['scored_players']:,} 人",
            f"扫描总图片: {res['total_files']} 张 | 有效 Hexdata 个人查分卡: {res['profile_cards']} 张 (本次新 OCR: {res['new_ocr']} 张)",
            f"区服分布: {res['server_dist']}",
            f"艾欧尼亚 (HN1) 有效样本: {res['hn1_dedup']} 条 (原始 {res['hn1_raw']} 张) | 本次新解析 PUUID: {res['lcu_resolved']} 人",
            f"已导出最新 CSV: {res['csv_path']}",
            "",
            "--- 指标总览 ---",
        ]
        for lbl, m in [
            ("全部命中(主对比)", res["metrics_all"]),
            ("仅离线快照", res["metrics_snap"]),
            ("全员纯实时 Nyström 投影", res.get("metrics_nystrom")),
            ("官网稳定性「高」", res["metrics_hi"]),
            ("官网稳定性「中/低」", res["metrics_lo"]),
        ]:
            if m and m.get("n", 0) > 0:
                lines.append(
                    f"  {lbl:20s}: n={m['n']:3d} | MAE={m['mae']:5.1f} | 中位={m['med']:5.1f} | "
                    f"均值偏={m['bias']:+6.1f} | r={m['r']:.4f} | <=100:{m['le100']:.0%} <=200:{m['le200']:.0%} >300:{m['gt300']:.0%}"
                )
        if res["unmatched"]:
            lines.append("")
            lines.append(f"--- 未命中/未找到 PUUID ({len(res['unmatched'])} 人) ---")
            for u in res["unmatched"]:
                lines.append(f"  - {u}")
        lines.append("")
        lines.append("提示：平时在 TIM 群聊里正常往上翻加载原图后，再点顶部【快速离线对账】即可自动增量吸纳新日期并生成按天趋势。")
        self.txt_log.setPlainText("\n".join(lines))

    def _choose_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择 TIM / 查分截图目录", self.scan_dir)
        if d:
            self.scan_dir = d
            self._start_run(live=False)

    def _open_csv(self) -> None:
        if os.path.exists(CSV_OUT_PATH):
            os.startfile(CSV_OUT_PATH)
        else:
            QMessageBox.information(self, "提示", "尚未生成对账 CSV，请先执行一次对账。")

    def _open_scan_dir(self) -> None:
        if os.path.exists(self.scan_dir):
            os.startfile(self.scan_dir)
        else:
            QMessageBox.warning(self, "提示", f"目录不存在：{self.scan_dir}")

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.wait(1500)
        super().closeEvent(event)


def main() -> int:
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    win = TimBenchmarkWindow()
    win.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
