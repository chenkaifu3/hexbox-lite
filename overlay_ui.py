# -*- coding: utf-8 -*-
"""
PyQt5 极简低饱和护眼主界面 + 全透明鼠标穿透游戏内三态 HUD v0.6 (overlay_ui.py)
设计准则：
- 配色克制不花眼：采用中性深灰石板三阶 (#121418 / #181B21 / #1F232B) + 柔白灰文字层级 + 单一低饱和石板蓝点缀 (#3B6EA8)
- 去除全屏彩虹色与花哨 Emoji 装饰，靠排版留白、字重与明度呈现清晰信息层次
- 完整展示超图谱分解预估海斗分、本区百分位、子采样参考分数区间、数据置信度以及每场对局双方平均海斗分
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import win32api
from PyQt5.QtCore import (
    QAbstractNativeEventFilter,
    QPoint,
    QSize,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
)
from PyQt5.QtGui import QBrush, QColor, QCursor, QFont, QIcon
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from asset_manager import GameAssetManager
from cache_store import META_HIGH_MMR_MIN_GAMES, normalize_patch_version
from daily_updater import DailyUpdateManager
from data_loader import HeroInfo, HexDataStore
from synergy_rules import is_hero_tank
from hn1_crawler import CrawlerStatus, Hn1HexCrawler
from lcu_client import GameSessionSnapshot, LcuConnector
from mmr_estimator import (
    AnalyzedMatchRecord,
    MatchMmrReport,
    MatchParticipantRow,
    MmrEstimator,
    PlayerEstimate,
    PlayerProfileAnalysis,
)
from ocr_watcher import AugmentScanResult, LocalAugmentOcr
from reco_engine import AugmentRecoEngine, CardEvaluation, ItemRecommendation
from ui_themes import (
    build_dialog_qss,
    build_main_window_qss,
    get_theme,
    load_saved_theme_id,
    save_theme_id,
)


APP_VERSION = "v2.1"

WM_HOTKEY = 0x0312
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
HOTKEY_ID_F8 = 8801
HOTKEY_ID_F9 = 8802
HOTKEY_ID_ALT1 = 8811
HOTKEY_ID_ALT2 = 8812
HOTKEY_ID_ALT3 = 8813
HOTKEY_ID_ALT4 = 8814
MOD_ALT = 0x0001
VK_F8 = 0x77
VK_F9 = 0x78
VK_1 = 0x31
VK_2 = 0x32
VK_3 = 0x33
VK_4 = 0x34
VK_LBUTTON = 0x01

# 清理底层引擎理由字符串中的花哨符号，保持极简纯文字阅读感
_SYMBOL_STRIP_RE = re.compile(r"[⚡🎯⏳★]+\s*")


def _fmt_sample_count(games: int) -> str:
    if games >= 10000:
        return f"{games / 10000:.1f}万场"
    if games > 0:
        return f"{games:,}场"
    return ""


def _fmt_short_patch(ver: str) -> str:
    p = normalize_patch_version(ver or "")
    if p:
        return f"v{p}"
    s = str(ver or "").strip()
    if not s:
        return "基础包"
    return f"v{s.split('+')[0][:12]}"


def _fmt_compact_num(n: int) -> str:
    v = int(n or 0)
    if v >= 10000:
        return f"{v / 10000:.1f}万"
    return f"{v:,}"


_PHASE_CN_MAP: Dict[str, str] = {
    "None": "在线",
    "Lobby": "大厅",
    "Matchmaking": "匹配中",
    "ReadyCheck": "准备确认",
    "ChampSelect": "选人",
    "GameStart": "载入中",
    "InProgress": "对局中",
    "Reconnect": "重连中",
    "WaitingForStats": "结算中",
    "PreEndOfGame": "结算中",
    "EndOfGame": "结算",
}

# 查询人本局组队段（左侧战绩卡片胶囊配色：text, bg, fg, border）
_PARTY_SIZE_STYLE: Dict[int, Tuple[str, str, str, str]] = {
    1: ("单排", "rgba(148, 163, 184, 18)", "#8B949E", "rgba(148, 163, 184, 48)"),
    2: ("双排", "rgba(96, 165, 250, 36)", "#93C5FD", "rgba(96, 165, 250, 125)"),
    3: ("三排", "rgba(245, 185, 66, 40)", "#FDE08D", "rgba(245, 185, 66, 140)"),
    4: ("四排", "rgba(192, 132, 252, 42)", "#E9D5FF", "rgba(192, 132, 252, 145)"),
    5: ("五排", "rgba(244, 114, 182, 42)", "#FBCFE8", "rgba(244, 114, 182, 145)"),
}

# 右侧对局详情同阵营车队胶囊配色（队一=琥珀金, 队二=亮紫罗兰）
_DETAIL_PARTY_PALETTES: Dict[int, Tuple[str, str, str]] = {
    1: ("rgba(245, 185, 66, 42)", "#FDE08D", "rgba(245, 185, 66, 150)"),
    2: ("rgba(192, 132, 252, 42)", "#E9D5FF", "rgba(192, 132, 252, 150)"),
}


def clean_reason_text(s: str) -> str:
    return _SYMBOL_STRIP_RE.sub("", s).strip()


def phys_to_logical_rect(px: int, py: int, pw: int, ph: int) -> Tuple[int, int, int, int]:
    scr = QApplication.primaryScreen()
    dpr = scr.devicePixelRatio() if scr else 1.0
    if dpr <= 0:
        dpr = 1.0
    return (
        int(round(px / dpr)),
        int(round(py / dpr)),
        int(round(pw / dpr)),
        int(round(ph / dpr)),
    )


def make_shadow_label(text: str, style: str, word_wrap: bool = False, blur: int = 6) -> QLabel:
    """带深黑轮廓投影的纯透明底 HUD 字幕标签"""
    lbl = QLabel(text)
    lbl.setWordWrap(word_wrap)
    lbl.setStyleSheet(f"background: transparent; border: none; {style}")
    eff = QGraphicsDropShadowEffect(lbl)
    eff.setBlurRadius(blur)
    eff.setOffset(1, 1)
    eff.setColor(QColor(0, 0, 0, 240))
    lbl.setGraphicsEffect(eff)
    return lbl


class AsyncIconLabel(QLabel):
    """绑定本地资产管理器的非阻塞游戏图标控件（下载完成后自动热替换 PNG）"""

    def __init__(
        self,
        assets: Optional[GameAssetManager],
        category: str,
        key: str | int,
        size: int = 24,
        radius: int = 4,
        fallback_text: str = "",
        aug_name: str = "",
        tooltip: str = "",
        border_color: str = "#323946",
    ):
        super().__init__()
        self._assets = assets
        self._category = category
        self._key = str(key or "").strip()
        self._size = size
        self._radius = radius
        self._fallback = fallback_text
        self._aug_name = aug_name

        self.setFixedSize(size + 2, size + 2)
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet(
            f"QLabel {{ background: #1A1E26; border: 1px solid {border_color}; border-radius: {radius + 1}px; padding: 0px; }}"
        )
        if tooltip:
            self.setToolTip(tooltip)

        self._refresh_pixmap()
        if self._assets is not None:
            self._assets.icon_ready.connect(self._on_icon_ready)

    def _refresh_pixmap(self) -> None:
        if self._assets is not None:
            pix = self._assets.get_icon(
                self._category,
                self._key,
                size=self._size,
                radius=self._radius,
                fallback_text=self._fallback,
                aug_name=self._aug_name,
            )
            self.setPixmap(pix)
        else:
            self.setPixmap(
                GameAssetManager.make_placeholder(self._size, self._fallback, radius=self._radius)
            )

    def _on_icon_ready(self, cat: str, ready_key: str) -> None:
        if cat == "manifest":
            self._refresh_pixmap()
            return
        if cat != self._category:
            return
        eff_key = (
            self._assets.resolve_augment_id(self._key, self._aug_name)
            if (self._assets and self._category == "augment")
            else self._key
        )
        if ready_key == eff_key:
            self._refresh_pixmap()


class WinHotkeyFilter(QAbstractNativeEventFilter):
    def __init__(
        self,
        on_f8: Callable[[], None],
        on_f9: Callable[[], None],
        on_alt_slot: Callable[[int], None],
    ):
        super().__init__()
        self.on_f8 = on_f8
        self.on_f9 = on_f9
        self.on_alt_slot = on_alt_slot

    def nativeEventFilter(self, eventType, message):
        if eventType == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                wp = msg.wParam
                if wp == HOTKEY_ID_F8:
                    self.on_f8()
                    return True, 0
                if wp == HOTKEY_ID_F9:
                    self.on_f9()
                    return True, 0
                if wp in (HOTKEY_ID_ALT1, HOTKEY_ID_ALT2, HOTKEY_ID_ALT3, HOTKEY_ID_ALT4):
                    self.on_alt_slot(int(wp - HOTKEY_ID_ALT1))
                    return True, 0
        return False, 0


class ClickThroughHudBase(QWidget):
    """半透明 + 100% 鼠标点击穿透 + 无焦点抢占 + Win32 Topmost 强制置顶的 HUD 基类（选人浮窗用）"""

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFont(QFont("Microsoft YaHei UI", 9))

    def show_topmost(self) -> None:
        """显示并强制 Win32 HWND_TOPMOST 置顶，避免局内游戏窗口压住浮窗"""
        self.show()
        self.raise_()
        try:
            # HWND_TOPMOST = -1; SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE|SWP_SHOWWINDOW = 0x0053
            ctypes.windll.user32.SetWindowPos(
                int(self.winId()), -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040
            )
        except Exception:
            pass


class InteractiveHudBase(QWidget):
    """
    局内可交互半透明悬浮窗基类（双方隐藏分 & 选牌打分专用）：
    - 支持鼠标点击右上角 × 关闭按钮关闭显示；
    - 支持按住面板任意非按钮区域自由拖动，拖动后自动记忆位置；
    - 通过 Win32 WS_EX_NOACTIVATE + 拦截 WM_MOUSEACTIVATE 返回 MA_NOACTIVATE，
      确保点击关闭或拖动面板时绝不抢占英雄联盟游戏焦点、不切出全屏。
    """

    closed_by_user = pyqtSignal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFont(QFont("Microsoft YaHei UI", 9))
        self._drag_offset: Optional[QPoint] = None
        self._is_dragging: bool = False
        self._user_dragged: bool = False

    def _apply_noactivate_style(self) -> None:
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            ex = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
            if not (ex & WS_EX_NOACTIVATE):
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE)
        except Exception:
            pass

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_noactivate_style()

    def nativeEvent(self, eventType, message):
        if eventType == b"windows_generic_MSG":
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_MOUSEACTIVATE:
                    return True, MA_NOACTIVATE
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def show_topmost(self) -> None:
        """显示并强制 Win32 HWND_TOPMOST 置顶（不激活不抢焦点）"""
        self.show()
        self._apply_noactivate_style()
        self.raise_()
        try:
            ctypes.windll.user32.SetWindowPos(
                int(self.winId()), -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040
            )
        except Exception:
            pass

    def reset_user_position(self) -> None:
        self._user_dragged = False

    def _make_close_button(self, tooltip: str = "关闭面板") -> QPushButton:
        btn = QPushButton("×")
        btn.setFixedSize(20, 20)
        btn.setCursor(QCursor(Qt.PointingHandCursor))
        btn.setFocusPolicy(Qt.NoFocus)
        btn.setToolTip(tooltip)
        btn.setStyleSheet(
            "QPushButton {"
            "  font-family: 'Microsoft YaHei UI'; background: rgba(255, 255, 255, 18); color: #CBD5E1; border: none;"
            "  border-radius: 4px; font-size: 14px; font-weight: bold; padding: 0px 0px 2px 0px;"
            "}"
            "QPushButton:hover { background: rgba(217, 74, 92, 220); color: #FFFFFF; }"
            "QPushButton:pressed { background: rgba(185, 55, 72, 240); color: #FFFFFF; }"
        )
        btn.clicked.connect(self._on_close_btn_clicked)
        return btn

    def _on_close_btn_clicked(self) -> None:
        self._is_dragging = False
        self._drag_offset = None
        self.hide()
        self.closed_by_user.emit()

    def _clamp_to_virtual_screen(self, pos: QPoint) -> QPoint:
        scr = QApplication.screenAt(pos) or QApplication.primaryScreen()
        if not scr:
            return pos
        geo = scr.availableGeometry()
        max_x = max(geo.x(), geo.x() + geo.width() - max(80, self.width()))
        max_y = max(geo.y(), geo.y() + geo.height() - max(40, self.height()))
        nx = max(geo.x() - self.width() + 80, min(max_x + self.width() - 80, pos.x()))
        ny = max(geo.y(), min(max_y, pos.y()))
        return QPoint(nx, ny)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            child = self.childAt(event.pos())
            if isinstance(child, QPushButton):
                super().mousePressEvent(event)
                return
            self._is_dragging = True
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
            self.setCursor(QCursor(Qt.ClosedHandCursor))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._is_dragging and self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            target = self._clamp_to_virtual_screen(event.globalPos() - self._drag_offset)
            self.move(target)
            self._user_dragged = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._is_dragging:
            self._is_dragging = False
            self._drag_offset = None
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class MatchCardWidget(QFrame):
    """左侧近期对局列表定制卡片：支持深色科技 / 浅色奶霜双主题 + 胜负色条 + 38px 英雄头像 + 组队段胶囊"""

    def __init__(
        self,
        rec: AnalyzedMatchRecord,
        assets: Optional[GameAssetManager],
        store: HexDataStore,
        theme: Optional[dict] = None,
    ):
        super().__init__()
        t = theme or get_theme("tech_dark")
        mr = rec.my_row
        is_win = mr.win
        bar_col = t["mc_win_bar"] if is_win else t["mc_loss_bar"]
        card_bg = t["mc_win_bg"] if is_win else t["mc_loss_bg"]
        rc = t["radius_card"]

        self.setObjectName("MatchCard")
        self.setStyleSheet(
            f"QFrame#MatchCard {{ background: {card_bg}; border: 1px solid {t['mc_border']}; "
            f"border-left: 3.5px solid {bar_col}; border-radius: {rc}px; }}"
        )

        outer = QHBoxLayout(self)
        outer.setContentsMargins(9, 7, 10, 7)
        outer.setSpacing(9)

        outer.addWidget(
            AsyncIconLabel(
                assets, "champion", mr.hero_id, size=38, radius=6,
                fallback_text=mr.hero_name, tooltip=mr.hero_name,
                border_color=bar_col,
            )
        )

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(3)

        # 第 1 行：胜/负徽章 + 英雄名 + KDA + 参团 + 组队段 + MVP + 时间
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)

        res_badge = QLabel("胜" if is_win else "负")
        res_badge.setStyleSheet(
            f"background: {t['mc_win_badge_bg'] if is_win else t['mc_loss_badge_bg']}; "
            f"color: {t['mc_win_badge_fg'] if is_win else t['mc_loss_badge_fg']}; border: none; border-radius: 4px; "
            f"padding: 1px 5px; font-size: 8.3pt; font-weight: bold;"
        )
        row1.addWidget(res_badge)

        h_lbl = QLabel(mr.hero_name)
        h_lbl.setStyleSheet(
            f"background: transparent; border: none; font-size: 9.6pt; font-weight: bold; color: {t['fg_primary']};"
        )
        row1.addWidget(h_lbl)

        kda_lbl = QLabel(f"{mr.kills}/{mr.deaths}/{mr.assists}")
        kda_lbl.setStyleSheet(
            f"background: transparent; border: none; font-size: 9.4pt; font-weight: bold; color: {t['mc_kda_fg']};"
        )
        row1.addWidget(kda_lbl)

        if mr.kill_participation > 0:
            kp_pct = int(round(mr.kill_participation * 100))
            kp_lbl = QLabel(f"参团{kp_pct}%")
            kp_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 8.2pt; "
                f"color: {t['fg_gold'] if kp_pct >= 70 else t['fg_secondary']};"
            )
            row1.addWidget(kp_lbl)

        # 查询人本局组队段胶囊（单排 / 双排 / 三排 / 四排 / 五排）
        p_sz = max(1, min(5, int(getattr(rec, "target_party_size", 1) or 1)))
        pm_styles = t["party_size"]
        p_txt, p_bg, p_fg, p_bdr = pm_styles.get(p_sz, pm_styles[1])
        party_badge = QLabel(p_txt)
        party_badge.setStyleSheet(
            f"background: {p_bg}; color: {p_fg}; border: 1px solid {p_bdr}; "
            f"border-radius: 4px; padding: 0px 4px; font-size: 7.7pt; "
            f"font-weight: {'bold' if p_sz >= 2 else 'normal'};"
        )
        mates = getattr(rec, "target_party_mates", None) or []
        if mates:
            party_badge.setToolTip(f"本局{p_txt}搭档：" + "、".join(mates))
        else:
            party_badge.setToolTip("本局单排")
        row1.addWidget(party_badge)

        if rec.is_mvp:
            mvp_lbl = QLabel("MVP")
            mvp_lbl.setStyleSheet(
                f"background: {t['mc_mvp_bg']}; color: {t['mc_mvp_fg']}; border: 1px solid {t['mc_mvp_bdr']}; "
                f"border-radius: 4px; padding: 0px 4px; font-size: 7.8pt; font-weight: bold;"
            )
            row1.addWidget(mvp_lbl)

        row1.addStretch(1)
        t_lbl = QLabel(rec.time_str)
        t_lbl.setStyleSheet(f"background: transparent; border: none; font-size: 8.1pt; color: {t['fg_muted']};")
        row1.addWidget(t_lbl)
        body.addLayout(row1)

        # 第 2 行：醒目的双方队伍平均海斗分 + 对局模式/时长
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(5)
        a_avg = str(rec.ally_avg_mmr) if rec.ally_avg_mmr is not None else "--"
        e_avg = str(rec.enemy_avg_mmr) if rec.enemy_avg_mmr is not None else "--"
        mmr_lbl = QLabel(
            f"<span style='color:{t['fg_blue']}; font-weight:bold;'>己方 {a_avg}</span>"
            f"<span style='color:{t['fg_muted']};'> vs </span>"
            f"<span style='color:{t['fg_red']}; font-weight:bold;'>敌方 {e_avg}</span>"
        )
        mmr_lbl.setTextFormat(Qt.RichText)
        mmr_lbl.setStyleSheet("background: transparent; border: none; font-size: 8.7pt;")
        row2.addWidget(mmr_lbl)
        row2.addStretch(1)

        mode_short = rec.mode_label.replace("海克斯大乱斗", "海斗")
        m_lbl = QLabel(f"{mode_short} · {rec.duration_str}")
        m_lbl.setStyleSheet(f"background: transparent; border: none; font-size: 8.1pt; color: {t['fg_secondary']};")
        row2.addWidget(m_lbl)
        body.addLayout(row2)

        # 第 3 行：海克斯真实小图标 + 本局评分胶囊
        row3 = QHBoxLayout()
        row3.setContentsMargins(0, 0, 0, 0)
        row3.setSpacing(4)
        if mr.augment_ids or mr.augments:
            for idx_a, aname in enumerate(mr.augments[:4]):
                aid = mr.augment_ids[idx_a] if idx_a < len(mr.augment_ids) else ""
                aug_info = store.augments_by_name.get(aname)
                rbdr = {"棱彩": "#B784F2", "黄金": "#C9AD72", "白银": "#94A3B8"}.get(
                    aug_info.rarity if aug_info else "", t["tbl_item_bdr"]
                )
                row3.addWidget(
                    AsyncIconLabel(
                        assets, "augment", aid, size=18, radius=3,
                        fallback_text=aname, aug_name=aname,
                        tooltip=f"海克斯：{aname}", border_color=rbdr,
                    )
                )
        else:
            no_aug = QLabel("常规符文")
            no_aug.setStyleSheet(f"background: transparent; border: none; font-size: 8pt; color: {t['fg_muted']};")
            row3.addWidget(no_aug)

        row3.addStretch(1)
        sc_col = t["fg_gold"] if mr.hex_score >= 78 else (t["fg_primary"] if mr.hex_score >= 65 else t["fg_secondary"])
        sc_lbl = QLabel(f"评分 {mr.hex_score:.0f}")
        sc_lbl.setStyleSheet(
            f"background: {t['mc_score_bg']}; color: {sc_col}; border: none; "
            f"border-radius: 4px; padding: 1px 6px; font-size: 8.1pt; font-weight: bold;"
        )
        row3.addWidget(sc_lbl)
        body.addLayout(row3)

        outer.addLayout(body, 1)


class ChampSelectOverlayWindow(ClickThroughHudBase):
    """选英雄界面透明底胜率与评分等级 HUD（含英雄真实头像 + 纯数据分流派推荐出装图标）"""

    def __init__(
        self,
        store: HexDataStore,
        assets: Optional[GameAssetManager] = None,
        reco: Optional[AugmentRecoEngine] = None,
    ):
        super().__init__()
        self.store = store
        self.assets = assets
        self.reco = reco
        self.setWindowTitle("HexBox-Lite 选人胜率评级 HUD")
        self.setMinimumWidth(350)
        self.setMaximumWidth(450)

        self.root_lay = QVBoxLayout(self)
        self.root_lay.setContentsMargins(8, 8, 8, 8)
        self.root_lay.setSpacing(6)

    def sync_to_client_window(self) -> None:
        rect = LcuConnector.find_lol_client_window()
        if rect:
            lx, ly, lw, _lh = phys_to_logical_rect(*rect)
            w = self.width() or 350
            self.move(max(0, lx + lw - w - 18), max(0, ly + 92))
        else:
            scr = QApplication.primaryScreen()
            if scr:
                geo = scr.availableGeometry()
                self.move(geo.x() + geo.width() - (self.width() or 350) - 36, geo.y() + 90)

    def update_champ_select(
        self,
        snap: GameSessionSnapshot,
        ally_mmr_map: Optional[Dict[str, int]] = None,
    ) -> None:
        while self.root_lay.count():
            it = self.root_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()

        mmr_lookup = ally_mmr_map or {}
        my_hero = self.store.resolve_hero(snap.my_champion_id) or self.store.resolve_hero(snap.my_champion_name)

        # 1. 当前所选英雄
        my_box = QFrame()
        my_box.setStyleSheet(
            "QFrame { background: rgba(14, 18, 25, 204); border-radius: 8px; "
            "border: 1px solid rgba(148, 163, 184, 58); }"
        )
        mb_lay = QVBoxLayout(my_box)
        mb_lay.setContentsMargins(10, 7, 10, 7)
        mb_lay.setSpacing(3)

        if my_hero:
            is_low = not my_hero.can_recommend
            col = "#9CA3AF" if is_low else ("#DFC184" if my_hero.tier_grade in ("T0", "T1") else "#F3F4F6")
            g_str = _fmt_sample_count(my_hero.games)
            tier_tag = f" · {my_hero.sample_tier}" if my_hero.games > 0 else ""
            g_part = f" ({g_str}{tier_tag})" if g_str else ""

            head_row = QHBoxLayout()
            head_row.setContentsMargins(0, 0, 0, 0)
            head_row.setSpacing(8)
            head_row.addWidget(
                AsyncIconLabel(
                    self.assets, "champion", my_hero.id, size=30, radius=5,
                    fallback_text=my_hero.name, border_color="#4B5563"
                )
            )
            head_row.addWidget(
                make_shadow_label(
                    f"{my_hero.name}  [{my_hero.tier_grade} · HexScore {my_hero.strength_score:.0f} · {my_hero.data_source}]\n"
                    f"胜率 {my_hero.win_rate:.1%} (Wilson95下界 {my_hero.wilson_wr_low:.1%}){g_part}",
                    f"font-size: 9.6pt; font-weight: bold; color: {col};",
                    word_wrap=True,
                ),
                1,
            )
            mb_lay.addLayout(head_row)

            dyn_items = self.reco.recommend_items(my_hero, limit=4) if self.reco else []
            if dyn_items:
                rec_items = [
                    (
                        it.item_id,
                        it.display_name,
                        f"{it.display_name} [HexScore {it.score:.1f}]" + (f"\n{it.reason}" if it.reason else ""),
                    )
                    for it in dyn_items
                ]
                style_lbl = f"推荐({dyn_items[0].style_tag[:2]}):" if dyn_items[0].style_tag else "推荐装:"
            else:
                rec_items = self.store.get_hero_recommended_items(my_hero.id, limit=4)
                style_lbl = "推荐装:"
            if rec_items:
                item_row = QHBoxLayout()
                item_row.setContentsMargins(0, 2, 0, 0)
                item_row.setSpacing(5)
                item_row.addWidget(make_shadow_label(style_lbl, "font-size: 8.4pt; color: #9CA3AF;"))
                for iid, iname, tip_txt in rec_items:
                    item_row.addWidget(
                        AsyncIconLabel(
                            self.assets, "item", iid, size=22, radius=3,
                            fallback_text=iname, tooltip=tip_txt or iname, border_color="#3A4252"
                        )
                    )
                item_row.addWidget(
                    make_shadow_label(
                        " / ".join(nm for _, nm, _ in rec_items[:3]),
                        "font-size: 8.3pt; color: #CBD5E1;",
                        word_wrap=True,
                    ),
                    1,
                )
                mb_lay.addLayout(item_row)
        else:
            mb_lay.addWidget(
                make_shadow_label(
                    "等待选择英雄...",
                    "font-size: 10pt; font-weight: bold; color: #E5E7EB;",
                )
            )
        self.root_lay.addWidget(my_box)

        # 2. 替补席与候选池英雄排行
        pool_ids: List[str] = []
        for cid in snap.subset_champion_ids + snap.bench_champion_ids:
            if cid and cid != "0" and cid not in pool_ids:
                pool_ids.append(cid)

        pool_heroes = [h for cid in pool_ids if (h := self.store.resolve_hero(cid)) is not None]
        # 严格优先将可推荐英雄 (>=837场) 排在低样本 (<837场) 前面
        pool_heroes.sort(key=lambda h: (1 if h.can_recommend else 0, h.strength_score), reverse=True)

        # 分析己方已选队友（不含自己）的阵容结构短板，给替补席可补齐短板的英雄标注轻量提示（不篡改真实 HexScore）
        ally_other_heroes = [
            h for p in (snap.allies or [])
            if not p.is_self and (h := (self.store.resolve_hero(p.champion_id) or self.store.resolve_hero(p.champion_name))) is not None
        ]
        need_tank = False
        need_phys = False
        need_magic = False
        pub_hero_meta = getattr(self.store, "public_hero_meta", {}) or {}
        if len(ally_other_heroes) >= 3:
            a_tanks = sum(1 for h in ally_other_heroes if is_hero_tank(h, pub_hero_meta.get(h.id)))
            a_phys = sum(h.phys_ratio for h in ally_other_heroes) / float(len(ally_other_heroes))
            a_magic = sum(h.magic_ratio for h in ally_other_heroes) / float(len(ally_other_heroes))
            need_tank = a_tanks == 0
            need_phys = a_magic >= 0.68 and a_phys <= 0.30
            need_magic = a_phys >= 0.68 and a_magic <= 0.30

        if pool_heroes:
            bench_box = QFrame()
            bench_box.setStyleSheet(
                "QFrame { background: rgba(14, 18, 25, 198); border-radius: 8px; "
                "border: 1px solid rgba(148, 163, 184, 52); }"
            )
            bb_lay = QVBoxLayout(bench_box)
            bb_lay.setContentsMargins(10, 7, 10, 7)
            bb_lay.setSpacing(2)

            gap_hints = []
            if need_tank:
                gap_hints.append("缺前排")
            if need_phys:
                gap_hints.append("缺物理")
            if need_magic:
                gap_hints.append("缺法伤")
            gap_str = f" · 阵容{'/'.join(gap_hints)}" if gap_hints else ""
            bb_lay.addWidget(
                make_shadow_label(
                    f"可选池 / 替补席排行 ({len(pool_heroes)}){gap_str}",
                    "font-size: 9pt; font-weight: bold; color: #9CA3AF;",
                )
            )
            for bh in pool_heroes[:10]:
                is_low = not bh.can_recommend
                is_top = (not is_low) and (bh.tier_grade in ("T0", "T1"))
                bcol = "#9CA3AF" if (is_low or bh.tier_grade == "T5") else ("#DFC184" if is_top else "#F3F4F6")
                fit_tags: List[str] = []
                if need_tank and is_hero_tank(bh, pub_hero_meta.get(bh.id)):
                    fit_tags.append("补前排")
                if need_phys and bh.phys_ratio >= 0.65:
                    fit_tags.append("补物理")
                if need_magic and bh.magic_ratio >= 0.65:
                    fit_tags.append("补法伤")
                fit_part = f" [{'+'.join(fit_tags)}]" if fit_tags else ""
                if is_low:
                    tip = f"  [低样本·仅观察 {_fmt_sample_count(bh.games)}]{fit_part}"
                elif is_top:
                    tip = f"  [高置信优先]{fit_part}" if bh.is_high_conf else f"  [优先]{fit_part}"
                elif bh.is_high_conf:
                    tip = f"  [高置信]{fit_part}"
                else:
                    tip = fit_part
                brow = QHBoxLayout()
                brow.setContentsMargins(0, 1, 0, 1)
                brow.setSpacing(6)
                brow.addWidget(
                    AsyncIconLabel(
                        self.assets, "champion", bh.id, size=20, radius=4,
                        fallback_text=bh.name, border_color="#323946"
                    )
                )
                brow.addWidget(
                    make_shadow_label(
                        f"{bh.tier_grade} ({bh.strength_score:.0f})  {bh.name}  {bh.win_rate:.1%}{tip}",
                        f"font-size: 9pt; font-weight: {'bold' if is_top else 'normal'}; color: {bcol};",
                    ),
                    1,
                )
                bb_lay.addLayout(brow)
            self.root_lay.addWidget(bench_box)

        # 3. 己方阵容评级
        if snap.allies:
            team_box = QFrame()
            team_box.setStyleSheet(
                "QFrame { background: rgba(14, 18, 25, 198); border-radius: 8px; "
                "border: 1px solid rgba(148, 163, 184, 52); }"
            )
            tb_lay = QVBoxLayout(team_box)
            tb_lay.setContentsMargins(10, 7, 10, 7)
            tb_lay.setSpacing(2)

            ally_heroes: List[HeroInfo] = []
            tb_lay.addWidget(
                make_shadow_label(
                    "己方阵容",
                    "font-size: 9.2pt; font-weight: bold; color: #9CA3AF;",
                )
            )
            for ap in snap.allies:
                ah = self.store.resolve_hero(ap.champion_id) or self.store.resolve_hero(ap.champion_name)
                me_mark = "[我] " if ap.is_self else ""
                mmr_val = mmr_lookup.get(ap.puuid) or mmr_lookup.get(ap.display_name)
                mmr_tag = f" · 海斗{mmr_val}" if mmr_val else ""
                if ah:
                    ally_heroes.append(ah)
                    acol = "#DFC184" if ap.is_self else "#E5E7EB"
                    line_txt = f"{me_mark}{ah.tier_grade}  {ah.name}  ({ah.win_rate:.1%}{mmr_tag})"
                else:
                    acol = "#9CA3AF"
                    line_txt = f"{me_mark}选择中 ({ap.display_name.split('#')[0]}{mmr_tag})"
                tb_lay.addWidget(
                    make_shadow_label(line_txt, f"font-size: 9pt; color: {acol};")
                )

            if len(ally_heroes) >= 2:
                tot_dpm = sum(max(1000.0, x.dpm) for x in ally_heroes)
                p_share = sum(max(1000.0, x.dpm) * x.phys_ratio for x in ally_heroes) / tot_dpm
                m_share = sum(max(1000.0, x.dpm) * x.magic_ratio for x in ally_heroes) / tot_dpm
                warn = " (物理偏多)" if p_share >= 0.72 else (" (法伤偏多)" if m_share >= 0.72 else "")
                tb_lay.addWidget(
                    make_shadow_label(
                        f"队伍伤害结构：物理 {p_share:.0%} / 法伤 {m_share:.0%}{warn}",
                        "font-size: 8.5pt; color: #9CA3AF;",
                    )
                )
            self.root_lay.addWidget(team_box)

        self.root_lay.addWidget(
            make_shadow_label(
                "当前为艾欧尼亚抽样样本 · 进入推荐需 ≥837 场，高置信需 ≥3,347 场",
                "font-size: 8.2pt; color: #9CA3AF;",
            )
        )

        self.adjustSize()
        self.sync_to_client_window()
        if not self.isVisible():
            self.show()
        self.raise_()


class AugmentOverlayWindow(InteractiveHudBase):
    """局内三选一选牌半透明可拖动 HUD（支持点 × 关闭、按住拖动、真实海克斯图标与出装推荐）"""

    def __init__(self, store: Optional[HexDataStore] = None, assets: Optional[GameAssetManager] = None):
        super().__init__()
        self.store = store
        self.assets = assets
        self.setWindowTitle("HexBox-Lite 选牌推荐 HUD")
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 外壳全透明，让三张独立评分卡片之间的空隙透出游戏画面，与下方三张海克斯牌 1:1 严格对齐
        self.shell = QFrame()
        self.shell.setObjectName("AugShell")
        self.shell.setStyleSheet(
            "QFrame#AugShell {"
            "  font-family: 'Microsoft YaHei UI';"
            "  background-color: transparent;"
            "  border: none;"
            "}"
            "QLabel { font-family: 'Microsoft YaHei UI'; }"
        )
        shell_lay = QVBoxLayout(self.shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(5)

        # 顶部纤细高对比半透明拖拽标题栏 + 动态流派标签 + 核心装图标 + 关闭按钮
        header_bar = QFrame()
        header_bar.setObjectName("AugHeader")
        header_bar.setStyleSheet(
            "QFrame#AugHeader {"
            "  background-color: rgba(9, 13, 21, 240);"
            "  border: 1px solid rgba(148, 163, 184, 96);"
            "  border-radius: 7px;"
            "}"
        )
        top_row = QHBoxLayout(header_bar)
        top_row.setContentsMargins(11, 5, 9, 5)
        top_row.setSpacing(8)

        grip = QLabel("⋮⋮")
        grip.setStyleSheet("background: transparent; border: none; color: #94A3B8; font-size: 13px; font-weight: bold;")
        grip.setToolTip("按住面板可自由拖动位置")
        top_row.addWidget(grip)

        self.header_lbl = QLabel("")
        self.header_lbl.setMinimumWidth(0)
        self.header_lbl.setStyleSheet(
            "background: transparent; border: none; font-size: 13.5px; font-weight: bold; color: #F8FAFC;"
        )
        top_row.addWidget(self.header_lbl, 1)

        self.build_icons_row = QHBoxLayout()
        self.build_icons_row.setContentsMargins(0, 0, 0, 0)
        self.build_icons_row.setSpacing(4)
        top_row.addLayout(self.build_icons_row)

        hint_lbl = QLabel("可拖动 · F9")
        hint_lbl.setStyleSheet("background: transparent; border: none; font-size: 12px; color: #B8C4D4;")
        top_row.addWidget(hint_lbl)

        self.btn_close = self._make_close_button("关闭选牌面板（本轮不再弹出，按 F9 可重扫）")
        top_row.addWidget(self.btn_close)
        shell_lay.addWidget(header_bar)

        cards_wrap = QWidget()
        cards_wrap.setStyleSheet("background: transparent;")
        self.cards_layout = QHBoxLayout(cards_wrap)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(48)
        shell_lay.addWidget(cards_wrap)

        outer.addWidget(self.shell)

    def align_above_game_cards(self, phys_win_rect: Optional[Tuple[int, int, int, int]]) -> None:
        """
        将评分卡片的宽度、间距与中心横坐标 1:1 自适应对齐下方 3 张（常规）或 4 张（烬模式）海克斯卡：
        - 实机 3 卡与 4 卡单卡宽与步距完全一致 (16:9 下单卡宽 16.50% eff_w、透明卡缝 2.69% eff_w、步距 19.19% eff_w)；
        - 3 卡外包总宽 54.88% eff_w (中心 30.83%/50.00%/69.22%)；
        - 4 卡外包总宽 74.07% eff_w (中心 21.21%/40.40%/59.60%/78.79%)；
        - 垂直紧贴实机游戏卡片银白上缘 (y ≈ 18.6%) 正上方，绝不遮挡卡面与大图标且上下一一对应。
        """
        n_cards = max(1, self.cards_layout.count())
        is_four = n_cards >= 4
        w_ratio = 0.165
        gap_ratio = 0.0269

        if phys_win_rect:
            lx, ly, lw, lh = phys_to_logical_rect(*phys_win_rect)
            eff_w = min(float(lw), float(lh) * (16.0 / 9.0))
            x_off = (float(lw) - eff_w) * 0.5
            card_w = max(155 if is_four else 175, int(round(eff_w * w_ratio)))
            card_gap = max(10, int(round(eff_w * gap_ratio)))
            ideal_w = card_w * n_cards + card_gap * max(0, n_cards - 1)
            hud_w = min(max(560, lw - 28), ideal_w)
            if n_cards >= 2 and hud_w < ideal_w:
                eff_gap = max(8, (hud_w - card_w * n_cards) // (n_cards - 1))
                self.cards_layout.setSpacing(eff_gap)
            else:
                self.cards_layout.setSpacing(card_gap)
            self.setFixedWidth(hud_w)
            self.adjustSize()
            if not self._user_dragged:
                hud_h = self.height()
                cx = lx + int(round(x_off + eff_w * 0.5))
                card_top_y = ly + int(round(lh * 0.186))
                target_y = max(ly + 6, card_top_y - hud_h - 4)
                self.move(max(lx + 6, cx - self.width() // 2), target_y)
        else:
            scr = QApplication.primaryScreen()
            if scr:
                geo = scr.availableGeometry()
                eff_w = min(float(geo.width()), float(geo.height()) * (16.0 / 9.0))
                card_w = max(165 if is_four else 190, int(round(eff_w * w_ratio)))
                card_gap = max(12, int(round(eff_w * gap_ratio)))
                self.cards_layout.setSpacing(card_gap)
                self.setFixedWidth(min(geo.width() - 32, card_w * n_cards + card_gap * max(0, n_cards - 1)))
                self.adjustSize()
                if not self._user_dragged:
                    self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 24)

    def update_evaluations(
        self,
        evals: List[CardEvaluation],
        my_hero: Optional[HeroInfo],
        picked_augments: List[str],
        stage: int,
        ocr_ms: Optional[float] = None,
        phys_win_rect: Optional[Tuple[int, int, int, int]] = None,
        live_level: Optional[int] = None,
        rec_items: Optional[List[ItemRecommendation]] = None,
    ) -> None:
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        while self.build_icons_row.count():
            item = self.build_icons_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        hname = my_hero.name if my_hero else "当前英雄"
        style_tag = next((e.build_style_tag for e in evals if e.build_style_tag), "")
        style_str = f" [{style_tag}]" if style_tag else ""
        lv_str = f"Lv.{live_level} " if live_level else ""
        picked_str = " / ".join(picked_augments) if picked_augments else "无"
        mode_4_str = " [四选一]" if len(evals) >= 4 else ""
        keys_str = "/".join(str(i + 1) for i in range(max(3, len(evals))))
        self.header_lbl.setText(
            f"{hname}{style_str} · {lv_str}第{stage}轮{mode_4_str}  |  已选：{picked_str}  (Alt+{keys_str})"
        )

        # 顶栏紧凑展示动态实时推荐的下一步成装（自动剔除已出/互斥，联动流派/海克斯/敌方阵容）
        if rec_items:
            lbl_b = QLabel("下步出装:")
            lbl_b.setStyleSheet("background: transparent; border: none; font-size: 12px; font-weight: bold; color: #CBD5E1;")
            self.build_icons_row.addWidget(lbl_b)
            for it in rec_items[:4]:
                tip_txt = f"{it.display_name} [HexScore {it.score:.1f}]" + (f"\n{it.reason}" if it.reason else "")
                bdr_c = "#F6C867" if it.is_aug_bound else ("#64748B" if it.is_low_sample else "#4B5568")
                self.build_icons_row.addWidget(
                    AsyncIconLabel(
                        self.assets, "item", it.item_id, size=22, radius=3,
                        fallback_text=it.display_name, tooltip=tip_txt, border_color=bdr_c
                    )
                )
        elif my_hero and self.store:
            fallback_items = self.store.get_hero_recommended_items(my_hero.id, limit=4)
            if fallback_items:
                lbl_b = QLabel("出装:")
                lbl_b.setStyleSheet("background: transparent; border: none; font-size: 12px; font-weight: bold; color: #CBD5E1;")
                self.build_icons_row.addWidget(lbl_b)
                for iid, iname, _note in fallback_items:
                    self.build_icons_row.addWidget(
                        AsyncIconLabel(
                            self.assets, "item", iid, size=22, radius=3,
                            fallback_text=iname, tooltip=iname, border_color="#4B5568"
                        )
                    )

        for ev in evals:
            col_box = QFrame()
            if ev.is_best and not ev.is_low_sample:
                top_bdr = "border: 1.5px solid rgba(246, 200, 103, 215); border-top: 3px solid #F6C867;"
                card_bg = "rgba(18, 22, 32, 242)"
            elif ev.is_low_sample:
                top_bdr = "border: 1px solid rgba(118, 134, 158, 128);"
                card_bg = "rgba(12, 16, 24, 226)"
            else:
                top_bdr = "border: 1px solid rgba(118, 140, 172, 140);"
                card_bg = "rgba(12, 16, 25, 236)"
            col_box.setStyleSheet(
                f"QFrame {{ background-color: {card_bg}; border-radius: 8px; {top_bdr} }}"
            )
            cl = QVBoxLayout(col_box)
            cl.setContentsMargins(11, 9, 11, 9)
            cl.setSpacing(5)

            if ev.is_low_sample:
                sc_col = "#CBD5E1"
                best_tag = ""
            else:
                if ev.is_best:
                    sc_col = "#FFD97D"
                elif ev.grade == "陷阱慎选":
                    sc_col = "#FF8A96"
                elif ev.grade == "保守(样本偏少)":
                    sc_col = "#CBD5E1"
                elif ev.final_score >= 70:
                    sc_col = "#7DD3FC"
                else:
                    sc_col = "#FFFFFF"
                best_tag = "首选 · " if ev.is_best else ""

            # 顶部：真实海克斯图标 + 大号分数/等级 + 名称与快捷键
            top_line = QHBoxLayout()
            top_line.setContentsMargins(0, 0, 0, 0)
            top_line.setSpacing(8)
            rarity_bdr = {"棱彩": "#D8B4FE", "黄金": "#F6C867", "白银": "#CBD5E1"}.get(ev.rarity, "#64748B")
            top_line.addWidget(
                AsyncIconLabel(
                    self.assets, "augment", ev.augment_id, size=36, radius=5,
                    fallback_text=ev.augment_name, aug_name=ev.augment_name,
                    tooltip=f"{ev.augment_name} ({ev.rarity})", border_color=rarity_bdr
                )
            )
            title_col = QVBoxLayout()
            title_col.setContentsMargins(0, 0, 0, 0)
            title_col.setSpacing(2)
            sc_lbl = QLabel(f"{best_tag}{ev.final_score:.1f}  [{ev.grade}]")
            sc_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 18px; font-weight: bold; color: {sc_col};"
            )
            title_col.addWidget(sc_lbl)

            slot_key = f"Alt+{ev.slot_index + 1}"
            sample_tag = f" · {_fmt_sample_count(ev.games)}" if ev.games > 0 else ""
            nm_lbl = QLabel(
                f"<span style='color:#FFFFFF;'>{ev.augment_name}</span>"
                f"<span style='color:#CBD5E1; font-weight:normal;'> [{slot_key}]{sample_tag}</span>"
            )
            nm_lbl.setTextFormat(Qt.RichText)
            nm_lbl.setWordWrap(True)
            nm_lbl.setStyleSheet(
                "background: transparent; border: none; font-size: 13.5px; font-weight: bold; color: #FFFFFF;"
            )
            title_col.addWidget(nm_lbl)
            top_line.addLayout(title_col, 1)
            cl.addLayout(top_line)

            # 四维分解 + 相对基准摘要（高对比清晰配色）
            meta_parts = [
                f"英雄{ev.hero_delta:+.0f}",
                f"轮次{ev.stage_delta:+.0f}",
                f"联动{ev.synergy_delta:+.0f}",
                f"克制{ev.matchup_delta:+.0f}",
            ]
            if ev.vs_base_lift is not None:
                meta_parts.insert(0, f"基准{ev.vs_base_lift:+.1f}%")
            meta_lbl = QLabel(" · ".join(meta_parts))
            meta_lbl.setWordWrap(True)
            meta_lbl.setStyleSheet(
                "background: transparent; border: none; font-size: 12.5px; color: #D6E0EC;"
            )
            cl.addWidget(meta_lbl)

            for raw_r in ev.reasons[:2]:
                r_txt = clean_reason_text(raw_r).replace("⚠", "[冲突]").strip()
                rc = (
                    "#FF8A96"
                    if ("冲突" in raw_r or "⚠" in raw_r)
                    else ("#CBD5E1" if "低样本" in raw_r else ("#FDE68A" if ev.is_best else "#F1F5F9"))
                )
                r_lbl = QLabel(r_txt)
                r_lbl.setWordWrap(True)
                r_lbl.setStyleSheet(f"background: transparent; border: none; font-size: 13px; color: {rc};")
                cl.addWidget(r_lbl)

            self.cards_layout.addWidget(col_box, 1)

        self.align_above_game_cards(phys_win_rect)
        self.show_topmost()


class RosterOverlayWindow(InteractiveHudBase):
    """
    进局双方 10 人预估海斗分紧凑侧边半透明 HUD (F8 显隐)：
    - 窄幅上下双阵营（宽 350~378px），默认停靠游戏窗口左上角偏下，与屏幕中央选牌面板彻底零重叠；
    - 82% 半透明深色磨砂底板，清晰不花眼；支持右上角 × 关闭与按住面板自由拖动；
    - 冷蓝（己方）vs 珊瑚红（敌方）鲜明阵营配色，同开黑车队聚拢相邻并用琥珀金/紫罗兰边条+实心胶囊凸显。
    """

    def __init__(self, assets: Optional[GameAssetManager] = None):
        super().__init__()
        self.assets = assets
        self.setWindowTitle("HexBox-Lite 双方预估海斗分 HUD")
        target_w = 372
        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            target_w = max(344, min(384, int(geo.width() * 0.20)))
        self.setFixedWidth(target_w)
        self._build_ui()
        self._position_left_hud()

    def _position_left_hud(self, phys_win_rect: Optional[Tuple[int, int, int, int]] = None) -> None:
        """
        默认定位到游戏窗口左上角偏下（y ≈ 26% 窗口高，紧接上方选牌面板下缘且靠最左侧），
        与屏幕上方选牌推荐面板及正中海克斯卡横纵双轴物理隔离、零重叠；
        用户手动拖动后严格尊重自定义位置。
        """
        if self._user_dragged:
            return
        rect = phys_win_rect
        if rect is None:
            win_info = LocalAugmentOcr.find_lol_game_window()
            if win_info:
                _hwnd, rect = win_info
        if rect:
            lx, ly, lw, lh = phys_to_logical_rect(*rect)
            # 按游戏窗口逻辑宽度动态适配清晰舒适宽度，兼顾放大字体与左卡安全边界
            fit_w = max(344, min(384, int(round(lw * 0.20))))
            if fit_w != self.width():
                self.setFixedWidth(fit_w)
                self.adjustSize()
            tx = lx + 12
            ty = ly + max(196, int(round(lh * 0.265)))
            max_y = ly + max(110, lh - max(200, self.height()) - 14)
            self.move(max(0, tx), max(ly + 80, min(ty, max_y)))
            return

        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            tx = geo.x() + 14
            ty = geo.y() + max(196, int(round(geo.height() * 0.26)))
            max_y = geo.y() + max(110, geo.height() - max(200, self.height()) - 16)
            self.move(tx, max(geo.y() + 80, min(ty, max_y)))

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.shell = QFrame()
        self.shell.setObjectName("RosterShell")
        self.shell.setStyleSheet(
            "QFrame#RosterShell {"
            "  font-family: 'Microsoft YaHei UI';"
            "  background-color: rgba(11, 15, 22, 232);"
            "  border: 1px solid rgba(148, 163, 184, 92);"
            "  border-radius: 9px;"
            "}"
            "QLabel { font-family: 'Microsoft YaHei UI'; }"
        )
        shell_lay = QVBoxLayout(self.shell)
        shell_lay.setContentsMargins(0, 0, 0, 8)
        shell_lay.setSpacing(6)

        # 顶栏：拖拽抓手 + 双方均分对比摘要 + F8提示 + ×关闭按钮
        header = QFrame()
        header.setObjectName("RosterHeader")
        header.setStyleSheet(
            "QFrame#RosterHeader {"
            "  background-color: rgba(8, 11, 18, 242);"
            "  border-bottom: 1px solid rgba(148, 163, 184, 58);"
            "  border-top-left-radius: 8px; border-top-right-radius: 8px;"
            "}"
        )
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(9, 6, 7, 6)
        h_lay.setSpacing(6)

        grip = QLabel("⋮⋮")
        grip.setStyleSheet("background: transparent; border: none; color: #94A3B8; font-size: 13px; font-weight: bold;")
        grip.setToolTip("按住面板可自由拖动位置")
        h_lay.addWidget(grip)

        self.summary_lbl = QLabel("双方海斗分 · 等待进局")
        self.summary_lbl.setTextFormat(Qt.RichText)
        self.summary_lbl.setMinimumWidth(0)
        self.summary_lbl.setStyleSheet(
            "background: transparent; border: none; font-size: 14px; font-weight: bold; color: #F8FAFC;"
        )
        h_lay.addWidget(self.summary_lbl, 1)

        f8_lbl = QLabel("F8")
        f8_lbl.setStyleSheet(
            "background: rgba(255, 255, 255, 20); color: #CBD5E1; border: none; "
            "border-radius: 3px; padding: 1px 5px; font-size: 11px; font-weight: bold;"
        )
        h_lay.addWidget(f8_lbl)

        self.btn_close = self._make_close_button("关闭隐藏分面板（按 F8 可随时重新唤出）")
        h_lay.addWidget(self.btn_close)
        shell_lay.addWidget(header)

        # 上下双阵营紧凑主体
        body = QWidget()
        body.setStyleSheet("background: transparent;")
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(8, 0, 8, 0)
        body_lay.setSpacing(7)

        self.ally_box = QVBoxLayout()
        self.ally_box.setContentsMargins(0, 0, 0, 0)
        self.ally_box.setSpacing(3)
        self.enemy_box = QVBoxLayout()
        self.enemy_box.setContentsMargins(0, 0, 0, 0)
        self.enemy_box.setSpacing(3)

        body_lay.addLayout(self.ally_box)
        body_lay.addLayout(self.enemy_box)
        shell_lay.addWidget(body)

        # 底部紧凑「下一步动态出装」单行条（按 F8 逛商店随时查看，无推荐时自动隐藏零占位）
        self.next_items_frame = QFrame()
        self.next_items_frame.setStyleSheet(
            "QFrame { background: rgba(16, 22, 34, 210); border-top: 1px solid rgba(148, 163, 184, 52); "
            "border-bottom-left-radius: 8px; border-bottom-right-radius: 8px; }"
        )
        ni_lay = QHBoxLayout(self.next_items_frame)
        ni_lay.setContentsMargins(9, 5, 9, 5)
        ni_lay.setSpacing(6)
        self.next_items_lbl = QLabel("下步出装")
        self.next_items_lbl.setStyleSheet(
            "background: transparent; border: none; font-size: 11.5px; font-weight: bold; color: #CBD5E1;"
        )
        ni_lay.addWidget(self.next_items_lbl)
        self.next_items_row = QHBoxLayout()
        self.next_items_row.setContentsMargins(0, 0, 0, 0)
        self.next_items_row.setSpacing(5)
        ni_lay.addLayout(self.next_items_row)
        ni_lay.addStretch(1)
        self.next_items_frame.hide()
        shell_lay.addWidget(self.next_items_frame)

        outer.addWidget(self.shell)

    @staticmethod
    def _summarize_team_parties(players: List[PlayerEstimate]) -> List[Tuple[int, str]]:
        seen: Dict[int, str] = {}
        for p in players:
            if p.premade_group > 0 and p.premade_label and p.premade_group not in seen:
                seen[p.premade_group] = p.premade_label
        return sorted(seen.items())

    def _fill_team_section(
        self, layout: QVBoxLayout, side_name: str, avg_mmr: int, players: List[PlayerEstimate], is_ally: bool
    ) -> None:
        while layout.count():
            it = layout.takeAt(0)
            if it.widget():
                it.widget().deleteLater()

        # 阵营标题栏（蓝方冷蓝 / 红方珊瑚红）+ 开黑构成汇总胶囊
        if is_ally:
            hdr_bg = "rgba(21, 50, 88, 238)"
            hdr_bar = "#58A6FF"
            hdr_col = "#A5D6FF"
            row_base_bg = "rgba(17, 34, 58, 226)"
            row_border = "#4486D4"
            icon_bdr = "#4A7BB2"
        else:
            hdr_bg = "rgba(78, 24, 36, 238)"
            hdr_bar = "#F06A7E"
            hdr_col = "#FFB3BE"
            row_base_bg = "rgba(55, 20, 30, 226)"
            row_border = "#C95567"
            icon_bdr = "#A34C5A"

        sec_hdr = QFrame()
        sec_hdr.setStyleSheet(
            f"QFrame {{ background-color: {hdr_bg}; border-left: 3.5px solid {hdr_bar}; "
            f"border-radius: 5px; }}"
        )
        sh_lay = QHBoxLayout(sec_hdr)
        sh_lay.setContentsMargins(8, 4, 8, 4)
        sh_lay.setSpacing(6)

        scored_cnt = sum(1 for p in players if p.estimated_mmr is not None)
        avg_txt = str(avg_mmr) if avg_mmr is not None else "--"
        title_txt = f"{side_name} 均分 {avg_txt}" if players else f"{side_name}"
        t_lbl = QLabel(title_txt)
        t_lbl.setStyleSheet(
            f"background: transparent; border: none; font-size: 13.5px; font-weight: bold; color: {hdr_col};"
        )
        sh_lay.addWidget(t_lbl)

        if players:
            cnt_lbl = QLabel(f"{scored_cnt}/{len(players)}")
            cnt_lbl.setStyleSheet("background: transparent; border: none; font-size: 11.5px; color: #CBD5E1;")
            sh_lay.addWidget(cnt_lbl)

        sh_lay.addStretch(1)

        # 队内车队配色：车队1=琥珀金, 车队2=亮紫罗兰
        party_palettes = {
            1: ("#F6C867", "rgba(246, 200, 103, 62)", "#FDE68A", "rgba(246, 200, 103, 195)"),
            2: ("#C084FC", "rgba(192, 132, 252, 62)", "#F3E8FF", "rgba(192, 132, 252, 195)"),
        }
        party_summary = self._summarize_team_parties(players)
        if party_summary:
            for grp_id, p_lbl in party_summary:
                _bar, p_bg, p_fg, p_bdr = party_palettes.get(grp_id, party_palettes[1])
                pill = QLabel(p_lbl)
                pill.setStyleSheet(
                    f"background: {p_bg}; color: {p_fg}; border: 1px solid {p_bdr}; "
                    f"border-radius: 3px; padding: 1px 6px; font-size: 11px; font-weight: bold;"
                )
                sh_lay.addWidget(pill)
        elif players:
            solo_lbl = QLabel("全单排")
            solo_lbl.setStyleSheet("background: transparent; border: none; font-size: 11px; color: #A6B4C6;")
            sh_lay.addWidget(solo_lbl)

        layout.addWidget(sec_hdr)

        if not players:
            wait_lbl = QLabel("等待进入对局读条获取双方名单...")
            wait_lbl.setStyleSheet(
                "background: transparent; border: none; font-size: 12px; color: #CBD5E1; padding: 5px 7px;"
            )
            layout.addWidget(wait_lbl)
            return

        for p in players:
            grp_id = int(getattr(p, "premade_group", 0) or 0)
            pm_lbl = (p.premade_label or "").strip()
            if grp_id <= 0 and pm_lbl:
                grp_id = 1

            row_frame = QFrame()
            if grp_id > 0:
                p_bar, p_pill_bg, p_pill_fg, p_pill_bdr = party_palettes.get(grp_id, party_palettes[1])
                if p.is_self:
                    bg = "rgba(58, 49, 26, 236)"
                elif grp_id == 1:
                    bg = "rgba(32, 46, 66, 232)" if is_ally else "rgba(70, 31, 36, 232)"
                else:
                    bg = "rgba(38, 35, 68, 232)" if is_ally else "rgba(66, 26, 52, 232)"
                left_css = f"border-left: 3.5px solid {p_bar};"
                avatar_bdr = p_bar
            else:
                p_pill_bg = p_pill_fg = p_pill_bdr = ""
                bg = "rgba(54, 47, 26, 234)" if p.is_self else row_base_bg
                left_css = f"border-left: 3px solid {'#F6C867' if p.is_self else row_border};"
                avatar_bdr = "#F6C867" if p.is_self else icon_bdr

            row_frame.setStyleSheet(
                f"QFrame {{ background-color: {bg}; border-radius: 5px; {left_css} }}"
            )
            mmr_tip = str(p.estimated_mmr) if p.estimated_mmr is not None else "暂无"
            row_frame.setToolTip(
                f"{p.hero_name} · {p.display_name}\n"
                f"海斗分：{mmr_tip} ({p.top_percent_text})  {p.tag}\n"
                f"{p.anchor_source}"
            )

            outer = QHBoxLayout(row_frame)
            outer.setContentsMargins(7, 4, 8, 4)
            outer.setSpacing(7)

            outer.addWidget(
                AsyncIconLabel(
                    self.assets, "champion", p.hero_id, size=28, radius=5,
                    fallback_text=p.hero_name, border_color=avatar_bdr
                )
            )

            rl = QVBoxLayout()
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(2)

            # 第一行：[我] + 英雄·简名 + 醒目开黑胶囊 + 右对齐大号海斗分
            line1 = QHBoxLayout()
            line1.setContentsMargins(0, 0, 0, 0)
            line1.setSpacing(5)

            if p.is_self:
                me_pill = QLabel("我")
                me_pill.setStyleSheet(
                    "background: rgba(246, 200, 103, 62); color: #FDE68A; border: 1px solid rgba(246, 200, 103, 185); "
                    "border-radius: 3px; padding: 0px 4px; font-size: 11px; font-weight: bold;"
                )
                line1.addWidget(me_pill)

            short_name = (p.display_name or "").split("#")[0]
            max_nm_len = 5 if (grp_id > 0 or p.is_self) else 7
            if len(short_name) > max_nm_len:
                short_name = short_name[: max_nm_len - 1] + "…"
            nm_lbl = QLabel(f"{p.hero_name} · {short_name}")
            nm_lbl.setMinimumWidth(0)
            nm_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 13.5px; font-weight: bold; "
                f"color: {'#FDE68A' if p.is_self else '#FFFFFF'};"
            )
            line1.addWidget(nm_lbl, 1)

            if grp_id > 0 and pm_lbl:
                pm_pill = QLabel(pm_lbl)
                pm_pill.setStyleSheet(
                    f"background: {p_pill_bg}; color: {p_pill_fg}; border: 1px solid {p_pill_bdr}; "
                    f"border-radius: 3px; padding: 0px 5px; font-size: 11px; font-weight: bold;"
                )
                line1.addWidget(pm_pill)

            if p.estimated_mmr is not None:
                if p.is_historical:
                    sc_str = f"~{p.estimated_mmr}"
                    sc_col = "#E2E8F0"
                else:
                    sc_str = str(p.estimated_mmr)
                    sc_col = (
                        "#FFD97D"
                        if p.estimated_mmr >= 2600
                        else ("#8CCBFF" if p.estimated_mmr >= 2000 else "#FFFFFF")
                    )
            else:
                sc_str = "--"
                sc_col = "#94A3B8"

            sc_lbl = QLabel(sc_str)
            sc_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 15.5px; font-weight: bold; color: {sc_col};"
            )
            line1.addWidget(sc_lbl)
            rl.addLayout(line1)

            # 第二行：场次/胜率/KDA/评分 + 右对齐百分位/状态
            line2 = QHBoxLayout()
            line2.setContentsMargins(0, 0, 0, 0)
            line2.setSpacing(5)
            g_prefix = "史" if p.is_historical else ""
            stat_lbl = QLabel(
                f"{g_prefix}{p.recent_games}场 · 胜{p.win_rate:.0%} · KDA {p.avg_kda:.1f} · 评{p.hex_perf_score:.0f}"
            )
            stat_lbl.setMinimumWidth(0)
            stat_lbl.setStyleSheet("background: transparent; border: none; font-size: 11.5px; color: #C8D3E0;")
            line2.addWidget(stat_lbl, 1)

            pct_txt = "历史参考" if (p.is_historical and p.estimated_mmr is not None) else (
                p.top_percent_text.replace(" ", "") if p.estimated_mmr is not None else "暂无分"
            )
            pct_lbl = QLabel(pct_txt)
            pct_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 11.5px; font-weight: bold; "
                f"color: {'#F3D99B' if (p.estimated_mmr or 0) >= 2600 else '#C8D3E0'};"
            )
            line2.addWidget(pct_lbl)
            rl.addLayout(line2)

            outer.addLayout(rl, 1)
            layout.addWidget(row_frame)

    def update_report(self, report: MatchMmrReport) -> None:
        a_txt = str(report.ally_avg_mmr) if report.ally_avg_mmr is not None else "--"
        e_txt = str(report.enemy_avg_mmr) if report.enemy_avg_mmr is not None else "--"
        if report.enemies:
            if report.ally_avg_mmr is not None and report.enemy_avg_mmr is not None:
                diff = int(report.ally_avg_mmr - report.enemy_avg_mmr)
                diff_col = "#6EE7B7" if diff >= 0 else "#F7A1AC"
                sign = "+" if diff >= 0 else ""
                diff_html = (
                    f"<span style='color:#64748B;'> (</span>"
                    f"<span style='color:{diff_col};'>{sign}{diff}</span>"
                    f"<span style='color:#64748B;'>)</span>"
                )
            else:
                diff_html = ""
            self.summary_lbl.setText(
                f"<span style='color:#7CC0FF;'>己 {a_txt}</span>"
                f"<span style='color:#64748B;'> vs </span>"
                f"<span style='color:#F7A1AC;'>敌 {e_txt}</span>"
                f"{diff_html}"
            )
        else:
            self.summary_lbl.setText(
                f"<span style='color:#7CC0FF;'>选人 · 己方均分 {a_txt}</span>"
            )

        self._fill_team_section(self.ally_box, "己方", report.ally_avg_mmr, report.allies, True)
        self._fill_team_section(self.enemy_box, "敌方", report.enemy_avg_mmr, report.enemies, False)
        self.adjustSize()
        self._position_left_hud()

    def update_next_items(self, rec_items: List[ItemRecommendation]) -> None:
        """在 F8 侧边栏底部紧凑刷新「下一步动态出装」图标栏（悬停展示流派/海克斯/敌方针对理由）"""
        while self.next_items_row.count():
            it = self.next_items_row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        if not rec_items:
            self.next_items_frame.hide()
            return
        st_tag = rec_items[0].style_tag
        short_st = f"({st_tag[:2]})" if st_tag else ""
        self.next_items_lbl.setText(f"下步出装{short_st}:")
        for rec in rec_items[:5]:
            tip = f"{rec.display_name} [HexScore {rec.score:.1f}]" + (f"\n{rec.reason}" if rec.reason else "")
            bdr = "#F6C867" if rec.is_aug_bound else ("#64748B" if rec.is_low_sample else "#4B5568")
            self.next_items_row.addWidget(
                AsyncIconLabel(
                    self.assets, "item", rec.item_id, size=24, radius=4,
                    fallback_text=rec.display_name, tooltip=tip, border_color=bdr
                )
            )
        self.next_items_frame.show()
        self.adjustSize()


class FeatureSwitchCard(QFrame):
    """支持深色科技 / 浅色奶霜双主题的功能开关卡片"""

    toggled = pyqtSignal(bool)

    def __init__(
        self,
        title: str,
        subtitle: str,
        initial: bool = True,
        action_label: str = "",
        on_action: Optional[Callable[[], None]] = None,
        theme: Optional[dict] = None,
    ):
        super().__init__()
        self.enabled = initial
        self._theme = theme or get_theme("tech_dark")
        self.btn_act: Optional[QPushButton] = None
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 11, 14, 11)
        lay.setSpacing(10)

        text_box = QVBoxLayout()
        text_box.setSpacing(3)
        self.lbl_title = QLabel(title)
        self.lbl_title.setWordWrap(True)
        self.lbl_sub = QLabel(subtitle)
        self.lbl_sub.setWordWrap(True)
        text_box.addWidget(self.lbl_title)
        text_box.addWidget(self.lbl_sub)
        lay.addLayout(text_box, 1)

        if action_label and on_action:
            self.btn_act = QPushButton(action_label)
            self.btn_act.setCursor(QCursor(Qt.PointingHandCursor))
            self.btn_act.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
            self.btn_act.clicked.connect(on_action)
            lay.addWidget(self.btn_act)

        self.btn_toggle = QPushButton()
        self.btn_toggle.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_toggle.setMinimumWidth(84)
        self.btn_toggle.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        self.btn_toggle.clicked.connect(self.flip)
        lay.addWidget(self.btn_toggle)

        self._apply_visual()

    def apply_theme(self, theme: dict) -> None:
        self._theme = theme
        self._apply_visual()

    def flip(self) -> None:
        self.enabled = not self.enabled
        self._apply_visual()
        self.toggled.emit(self.enabled)

    def _apply_visual(self) -> None:
        t = self._theme
        rp = t["radius_panel"]
        rb = t["radius_btn"]
        self.lbl_title.setStyleSheet(
            f"font-size: 10.2pt; font-weight: bold; color: {t['fg_primary']}; border: none; background: transparent;"
        )
        self.lbl_sub.setStyleSheet(
            f"font-size: 8.6pt; color: {t['fg_secondary']}; border: none; background: transparent;"
        )
        if self.btn_act is not None:
            self.btn_act.setStyleSheet(
                f"QPushButton {{ background: {t['btn_sec_bg']}; color: {t['btn_sec_fg']}; "
                f"border: 1px solid {t['btn_sec_border']}; border-radius: {rb}px; padding: 6px 11px; font-size: 8.8pt; }}"
                f"QPushButton:hover {{ background: {t['btn_sec_hover']}; }}"
            )
        if self.enabled:
            self.setStyleSheet(
                f"FeatureSwitchCard {{ background-color: {t['sw_on_bg']}; "
                f"border: 1px solid {t['sw_on_border']}; border-radius: {rp}px; }}"
            )
            self.btn_toggle.setText("已开启")
            self.btn_toggle.setStyleSheet(
                f"QPushButton {{ background-color: {t['sw_on_btn_bg']}; color: {t['sw_on_btn_fg']}; border: none; "
                f"border-radius: {rb}px; padding: 6px 14px; font-size: 9.1pt; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {t['sw_on_btn_hover']}; }}"
            )
        else:
            self.setStyleSheet(
                f"FeatureSwitchCard {{ background-color: {t['sw_off_bg']}; "
                f"border: 1px solid {t['sw_off_border']}; border-radius: {rp}px; }}"
            )
            self.btn_toggle.setText("已关闭")
            self.btn_toggle.setStyleSheet(
                f"QPushButton {{ background-color: {t['sw_off_btn_bg']}; color: {t['sw_off_btn_fg']}; border: none; "
                f"border-radius: {rb}px; padding: 6px 14px; font-size: 9.1pt; }}"
                f"QPushButton:hover {{ background-color: {t['sw_off_btn_hover']}; }}"
            )


class LcuPollWorker(QThread):
    session_updated = pyqtSignal(object)
    mmr_ready = pyqtSignal(object)

    def __init__(self, lcu: LcuConnector, estimator: MmrEstimator):
        super().__init__()
        self.lcu = lcu
        self.estimator = estimator
        self._running = True
        self._last_roster_sig = ""

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        while self._running:
            phase = "Disconnected"
            try:
                snap = self.lcu.fetch_session_snapshot()
                phase = snap.phase
                self.session_updated.emit(snap)

                if snap.connected and (snap.allies or snap.enemies):
                    sig = (
                        snap.phase
                        + "|"
                        + ",".join(p.puuid or p.display_name for p in snap.allies)
                        + "|"
                        + ",".join(p.puuid or p.display_name for p in snap.enemies)
                    )
                    if sig != self._last_roster_sig:
                        self._last_roster_sig = sig
                        report = self.estimator.evaluate_session(snap)
                        self.mmr_ready.emit(report)
            except Exception:
                pass

            wait_ticks = 10 if phase == "ChampSelect" else 28
            for _ in range(wait_ticks):
                if not self._running:
                    break
                self.msleep(100)


class SnapshotRebuildWorker(QThread):
    progress_msg = pyqtSignal(str)
    finished_ok = pyqtSignal(dict)
    failed_err = pyqtSignal(str)

    def __init__(self, estimator: MmrEstimator, region: str = "HN1"):
        super().__init__()
        self.estimator = estimator
        self.region = region

    def run(self) -> None:
        try:
            meta = self.estimator.rebuild_region_snapshot(
                self.region,
                progress_cb=lambda m: self.progress_msg.emit(str(m)),
            )
            self.finished_ok.emit(meta)
        except Exception as e:
            self.failed_err.emit(str(e))


class VersionSyncWorker(QThread):
    finished_ok = pyqtSignal(bool, str)

    def __init__(self, store: HexDataStore, lcu: LcuConnector, silent_if_unchanged: bool = True):
        super().__init__()
        self.store = store
        self.lcu = lcu
        self.silent_if_unchanged = silent_if_unchanged

    def run(self) -> None:
        try:
            ok, msg = self.store.sync_from_lcu(
                self.lcu, silent_if_unchanged=self.silent_if_unchanged
            )
            self.finished_ok.emit(ok, msg)
        except Exception as e:
            if not self.silent_if_unchanged:
                self.finished_ok.emit(False, f"同步异常：{e}")


class MatchPartyWorker(QThread):
    """右侧选中单场战绩后异步补齐蓝红双方车队分组 + 顺手刷新低采样/满1天单排路人分（~0.3~0.5s）"""
    finished_ok = pyqtSignal(str, int, object)

    def __init__(self, lcu: LcuConnector, estimator: MmrEstimator, profile_puuid: str, rec: AnalyzedMatchRecord):
        super().__init__()
        self.lcu = lcu
        self.estimator = estimator
        self.profile_puuid = profile_puuid
        self.rec = rec

    def run(self) -> None:
        try:
            if not self.lcu.discover():
                return
            updated = self.estimator.resolve_match_parties(self.rec)
            self.finished_ok.emit(self.profile_puuid, int(updated.game_id), updated)
        except Exception:
            pass


class ProfileQueryWorker(QThread):
    finished_ok = pyqtSignal(object)
    failed_err = pyqtSignal(str)

    def __init__(
        self,
        lcu: LcuConnector,
        estimator: MmrEstimator,
        query_name: str,
        puuid: str = "",
        force_refresh: bool = False,
    ):
        super().__init__()
        self.lcu = lcu
        self.estimator = estimator
        self.query_name = query_name.strip()
        self.puuid = puuid.strip()
        self.force_refresh = force_refresh

    def run(self) -> None:
        try:
            if not self.lcu.discover():
                self.failed_err.emit("未检测到运行中的英雄联盟客户端，请先启动客户端后查询。")
                return

            target_puuid = self.puuid
            target_name = self.query_name

            if not target_puuid:
                info = self.lcu.lookup_player_by_name(self.query_name)
                if not info or not info.get("puuid"):
                    hint = (
                        f"未找到玩家「{self.query_name}」，请确认输入完整 游戏名#编号，且属于本大区。"
                        if self.query_name
                        else "暂未读取到当前登录召唤师信息。"
                    )
                    self.failed_err.emit(hint)
                    return
                target_puuid = info["puuid"]
                target_name = info["display_name"]

            analysis = self.estimator.analyze_player_profile(
                target_puuid, target_name, force_refresh=self.force_refresh
            )
            self.finished_ok.emit(analysis)
        except Exception as e:
            self.failed_err.emit(f"查询异常：{e}")


class MainControlWindow(QMainWindow):
    """极简护眼主界面 + 纯无监督艾欧尼亚海克斯大乱斗超图谱分解工作台"""

    crawler_status_sig = pyqtSignal(object)
    crawler_goal_sig = pyqtSignal(int)

    def __init__(
        self,
        store: HexDataStore,
        reco: AugmentRecoEngine,
        ocr: LocalAugmentOcr,
        lcu: LcuConnector,
        estimator: MmrEstimator,
    ):
        super().__init__()
        self.store = store
        self.reco = reco
        self.ocr = ocr
        self.lcu = lcu
        self.estimator = estimator
        self.store.sync_cache_meta_context(self.lcu.cache_db)

        self.setWindowTitle(f"HexBox-Lite {APP_VERSION}")
        self._apply_responsive_window_geometry()

        self.current_my_hero: Optional[HeroInfo] = None
        self.current_enemies: List[HeroInfo] = []
        self.picked_augments: List[str] = []
        self.latest_mmr_report: Optional[MatchMmrReport] = None
        self.latest_snap: Optional[GameSessionSnapshot] = None
        self.ally_mmr_cache: Dict[str, int] = {}
        self.current_analysis: Optional[PlayerProfileAnalysis] = None
        self._query_worker: Optional[ProfileQueryWorker] = None

        self._active_game_id: int = 0
        self._auto_loaded_self = False
        self._last_ocr_sig = ""
        self._dismissed_offer_names: set[str] = set()
        self._active_offer_names: List[str] = []
        self._last_offer_phys_rect: Optional[Tuple[int, int, int, int]] = None
        self._pending_clicked_slot: Optional[int] = None
        self._miss_streak = 0
        self._last_f8_ts: float = 0.0
        self._f8_was_down: bool = False
        self._snapshot_worker: Optional[SnapshotRebuildWorker] = None
        self._version_worker: Optional[VersionSyncWorker] = None
        self._party_workers: set[MatchPartyWorker] = set()
        self._party_pending_gids: set[int] = set()
        self._party_debounce_target: Optional[Tuple[str, AnalyzedMatchRecord]] = None
        self._party_debounce_timer = QTimer(self)
        self._party_debounce_timer.setSingleShot(True)
        self._party_debounce_timer.setInterval(200)
        self._party_debounce_timer.timeout.connect(self._flush_pending_party_resolve)
        self._auto_synced_version: bool = False
        self._crawler_resume_after_rebuild: bool = False
        self._ui_snap_meta_cache: Optional[dict] = None
        self._ui_snap_meta_ts: float = 0.0
        self._ui_patch_prog_cache: Optional[dict] = None
        self._ui_patch_prog_ts: float = 0.0
        self._ui_last_known_edges: int = 0
        self._ui_last_known_active: int = 0
        self._meta_refresh_pending_edges: int = 0
        self._last_meta_refresh_ts: float = time.monotonic()
        self._meta_refreshing: bool = False
        self._theme_id: str = load_saved_theme_id()
        self._theme: dict = get_theme(self._theme_id)
        self.daily_mgr = DailyUpdateManager()

        self.crawler_status_sig.connect(self._on_crawler_status)
        self.crawler_goal_sig.connect(self._on_crawler_goal_reached)
        self.crawler = Hn1HexCrawler(
            lcu=self.lcu,
            cache_db=self.lcu.cache_db,
            region="HN1",
            on_status=lambda st: self.crawler_status_sig.emit(st),
            on_edges_added=self._on_crawler_edges_added,
            on_goal_reached=lambda cnt: self.crawler_goal_sig.emit(int(cnt)),
        )

        self.assets = GameAssetManager(self.lcu)
        self.assets.icon_ready.connect(self._on_asset_icon_ready)
        self.assets.ensure_manifest_async()
        # 后台异步执行旧数据迁移与本地 65/35 装备 HexScore 聚合，彻底不阻塞窗口秒开
        threading.Thread(
            target=self._background_startup_warmup,
            daemon=True,
        ).start()

        self.champ_select_overlay = ChampSelectOverlayWindow(self.store, self.assets, self.reco)
        self.augment_overlay = AugmentOverlayWindow(self.store, self.assets)
        self.augment_overlay.closed_by_user.connect(self._on_augment_closed_by_user)
        self.roster_overlay = RosterOverlayWindow(self.assets)

        self._build_ui()
        self._refresh_pool_status_label()
        self._register_hotkeys()

        self.worker = LcuPollWorker(self.lcu, self.estimator)
        self.worker.session_updated.connect(self._on_lcu_snapshot)
        self.worker.mmr_ready.connect(self._on_mmr_report)
        self.worker.start()

        self.ocr_timer = QTimer(self)
        self.ocr_timer.setInterval(1000)
        self.ocr_timer.timeout.connect(self._auto_ocr_tick)
        self.ocr_timer.start()

        self.click_watch_timer = QTimer(self)
        self.click_watch_timer.setInterval(80)
        self.click_watch_timer.timeout.connect(self._watch_offer_card_click)
        self.click_watch_timer.start()

        self.daily_timer = QTimer(self)
        self.daily_timer.setInterval(30_000)
        self.daily_timer.timeout.connect(self._daily_update_tick)
        self.daily_timer.start()
        QTimer.singleShot(6000, self._daily_update_tick)

    def _apply_responsive_window_geometry(self) -> None:
        self.setMinimumSize(1060, 680)
        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            w = max(1220, min(1880, int(geo.width() * 0.76)))
            h = max(780, min(1140, int(geo.height() * 0.82)))
            self.resize(w, h)
            self.move(geo.x() + (geo.width() - w) // 2, geo.y() + (geo.height() - h) // 2)
        else:
            self.resize(1380, 860)

    def _register_hotkeys(self) -> None:
        user32 = ctypes.windll.user32
        user32.RegisterHotKey(None, HOTKEY_ID_F8, 0, VK_F8)
        user32.RegisterHotKey(None, HOTKEY_ID_F9, 0, VK_F9)
        user32.RegisterHotKey(None, HOTKEY_ID_ALT1, MOD_ALT, VK_1)
        user32.RegisterHotKey(None, HOTKEY_ID_ALT2, MOD_ALT, VK_2)
        user32.RegisterHotKey(None, HOTKEY_ID_ALT3, MOD_ALT, VK_3)
        user32.RegisterHotKey(None, HOTKEY_ID_ALT4, MOD_ALT, VK_4)
        self._hk_filter = WinHotkeyFilter(
            self.toggle_roster_overlay, self.manual_ocr_scan, self._on_alt_pick_slot
        )
        app = QApplication.instance()
        if app:
            app.installNativeEventFilter(self._hk_filter)

    def closeEvent(self, event):
        user32 = ctypes.windll.user32
        for hk_id in (HOTKEY_ID_F8, HOTKEY_ID_F9, HOTKEY_ID_ALT1, HOTKEY_ID_ALT2, HOTKEY_ID_ALT3, HOTKEY_ID_ALT4):
            user32.UnregisterHotKey(None, hk_id)
        self.ocr_timer.stop()
        self.click_watch_timer.stop()
        self.daily_timer.stop()
        self._party_debounce_timer.stop()
        self.crawler.stop()
        self.worker.stop()
        self.worker.wait(1500)
        if self._version_worker is not None and self._version_worker.isRunning():
            self._version_worker.wait(800)
        for pw in list(self._party_workers):
            if pw.isRunning():
                pw.wait(500)
        self.champ_select_overlay.close()
        self.augment_overlay.close()
        self.roster_overlay.close()
        self.assets.shutdown()
        self.lcu.cache_db.close()
        super().closeEvent(event)

    def _on_asset_icon_ready(self, _cat: str, _key: str) -> None:
        """图标由各 AsyncIconLabel 信号自动热刷新，此处保留钩子兼容"""
        return

    def _build_ui(self) -> None:
        central = QWidget()
        self.central_widget = central
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(12)

        # 1. 顶部软件版本标识、客户端状态与主题一键切换
        top_status_row = QHBoxLayout()
        top_status_row.setSpacing(8)
        self.app_ver_badge = QLabel(f"HexBox-Lite {APP_VERSION}")
        top_status_row.addWidget(self.app_ver_badge)

        self.lcu_status_lbl = QLabel("未连接客户端")
        top_status_row.addWidget(self.lcu_status_lbl, 1)

        self.picked_status_lbl = QLabel("")
        top_status_row.addWidget(self.picked_status_lbl)

        self.btn_reset_picked = QPushButton("清空已选")
        self.btn_reset_picked.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_reset_picked.clicked.connect(self._clear_picked_augments)
        self.btn_reset_picked.hide()
        top_status_row.addWidget(self.btn_reset_picked)

        self.btn_theme = QPushButton()
        self.btn_theme.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_theme.clicked.connect(self._on_toggle_theme)
        top_status_row.addWidget(self.btn_theme)
        root.addLayout(top_status_row)

        # 2. 三大功能开关卡片
        switches_row = QHBoxLayout()
        switches_row.setSpacing(12)

        self.sw_champ = FeatureSwitchCard(
            title="选人胜率评级",
            subtitle="悬浮当前与替补席胜率、T级",
            initial=True,
            theme=self._theme,
        )
        self.sw_champ.toggled.connect(self._on_champ_switch_toggled)

        self.sw_roster = FeatureSwitchCard(
            title="局内双方隐藏分",
            subtitle="悬浮10人海斗分与车队 · F8",
            initial=True,
            action_label="F8",
            on_action=self.toggle_roster_overlay,
            theme=self._theme,
        )
        self.sw_roster.toggled.connect(self._on_roster_switch_toggled)

        self.sw_ocr = FeatureSwitchCard(
            title="局内选牌打分",
            subtitle="卡片上方悬浮评分 · F9",
            initial=True,
            action_label="F9",
            on_action=self.manual_ocr_scan,
            theme=self._theme,
        )

        switches_row.addWidget(self.sw_champ, 1)
        switches_row.addWidget(self.sw_roster, 1)
        switches_row.addWidget(self.sw_ocr, 1)
        root.addLayout(switches_row)

        # 2.5 极简艾欧尼亚海斗数据池控制条（版本同步已改为启动后后台静默执行）
        pool_bar = QFrame()
        pool_bar.setObjectName("TeamBanner")
        pb_lay = QHBoxLayout(pool_bar)
        pb_lay.setContentsMargins(14, 7, 14, 7)
        pb_lay.setSpacing(8)

        self.lbl_pool_status = QLabel("HN1 读取中...")
        pb_lay.addWidget(self.lbl_pool_status, 1)

        self.btn_crawl = QPushButton("开始采集")
        self.btn_crawl.setObjectName("CompactBtn")
        self.btn_crawl.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_crawl.clicked.connect(self._on_toggle_crawler)
        pb_lay.addWidget(self.btn_crawl)

        self.btn_rebuild = QPushButton("重建快照")
        self.btn_rebuild.setObjectName("CompactBtn")
        self.btn_rebuild.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_rebuild.clicked.connect(self._on_rebuild_snapshot_clicked)
        pb_lay.addWidget(self.btn_rebuild)

        self.btn_daily_auto = QPushButton("日更:开")
        self.btn_daily_auto.setObjectName("CompactBtn")
        self.btn_daily_auto.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_daily_auto.clicked.connect(self._on_open_daily_dialog)
        pb_lay.addWidget(self.btn_daily_auto)
        root.addWidget(pool_bar)

        # 3. 隐藏分查询与总览面板
        search_panel = QFrame()
        search_panel.setObjectName("Panel")
        sp_lay = QVBoxLayout(search_panel)
        sp_lay.setContentsMargins(16, 13, 16, 13)
        sp_lay.setSpacing(11)

        s_bar = QHBoxLayout()
        s_bar.setSpacing(10)
        self.s_title = QLabel("海斗分与战绩")
        s_bar.addWidget(self.s_title)

        self.inp_search = QLineEdit()
        self.inp_search.setPlaceholderText("游戏名#编号（回车查询）")
        self.inp_search.returnPressed.connect(self.on_search_clicked)
        s_bar.addWidget(self.inp_search, 1)

        self.btn_search = QPushButton("查询")
        self.btn_search.setObjectName("PrimaryBtn")
        self.btn_search.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_search.clicked.connect(self.on_search_clicked)
        s_bar.addWidget(self.btn_search)

        self.btn_me = QPushButton("查自己")
        self.btn_me.setObjectName("SecondaryBtn")
        self.btn_me.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_me.clicked.connect(lambda: self.trigger_profile_query("", force_refresh=True))
        s_bar.addWidget(self.btn_me)

        sp_lay.addLayout(s_bar)

        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(12)

        # 卡 1：主视觉焦点卡（超大号预估海斗分 + 右上分段胶囊）
        self.box_mmr = QFrame()
        b1_lay = QVBoxLayout(self.box_mmr)
        b1_lay.setContentsMargins(15, 11, 14, 11)
        b1_lay.setSpacing(5)
        b1_top = QHBoxLayout()
        b1_top.setSpacing(6)
        self.m1_title = QLabel("预估海斗分")
        self.m1_badge = QLabel("待查询")
        b1_top.addWidget(self.m1_title, 1)
        b1_top.addWidget(self.m1_badge)
        b1_lay.addLayout(b1_top)

        self.m1_val = QLabel("--")
        b1_lay.addWidget(self.m1_val)

        self.m1_sub = QLabel("近30天海斗谱分解")
        self.m1_sub.setWordWrap(True)
        b1_lay.addWidget(self.m1_sub)
        b1_lay.addStretch(1)

        # 卡 2：参考区间与同队
        self.box_ci = QFrame()
        self.box_ci.setObjectName("MetricBox")
        b2_lay = QVBoxLayout(self.box_ci)
        b2_lay.setContentsMargins(14, 11, 14, 11)
        b2_lay.setSpacing(5)
        b2_top = QHBoxLayout()
        self.m2_title = QLabel("参考区间")
        self.m2_badge = QLabel("--")
        b2_top.addWidget(self.m2_title, 1)
        b2_top.addWidget(self.m2_badge)
        b2_lay.addLayout(b2_top)

        self.m2_val = QLabel("--")
        b2_lay.addWidget(self.m2_val)

        self.m2_sub = QLabel("5折重采样波动")
        self.m2_sub.setWordWrap(True)
        b2_lay.addWidget(self.m2_sub)
        b2_lay.addStretch(1)

        # 卡 3：近期胜率与评分
        self.box_perf = QFrame()
        self.box_perf.setObjectName("MetricBox")
        b3_lay = QVBoxLayout(self.box_perf)
        b3_lay.setContentsMargins(14, 11, 14, 11)
        b3_lay.setSpacing(5)
        b3_top = QHBoxLayout()
        self.m3_title = QLabel("近期表现")
        self.m3_badge = QLabel("评分 --")
        b3_top.addWidget(self.m3_title, 1)
        b3_top.addWidget(self.m3_badge)
        b3_lay.addLayout(b3_top)

        self.m3_val = QLabel("--")
        self.m3_val.setTextFormat(Qt.RichText)
        b3_lay.addWidget(self.m3_val)

        self.m3_sub = QLabel("胜率 · KDA · 参团 · 伤占")
        self.m3_sub.setTextFormat(Qt.RichText)
        self.m3_sub.setWordWrap(True)
        b3_lay.addWidget(self.m3_sub)
        b3_lay.addStretch(1)

        # 卡 4：常用英雄
        self.box_heroes = QFrame()
        self.box_heroes.setObjectName("MetricBox")
        b4_lay = QVBoxLayout(self.box_heroes)
        b4_lay.setContentsMargins(14, 10, 14, 10)
        b4_lay.setSpacing(4)
        self.m4_title = QLabel("常用英雄")
        b4_lay.addWidget(self.m4_title)

        self.top_heroes_lay = QVBoxLayout()
        self.top_heroes_lay.setContentsMargins(0, 0, 0, 0)
        self.top_heroes_lay.setSpacing(4)
        self.m4_empty_lbl = QLabel("查分后展示")
        self.top_heroes_lay.addWidget(self.m4_empty_lbl)
        b4_lay.addLayout(self.top_heroes_lay)
        b4_lay.addStretch(1)

        metrics_row.addWidget(self.box_mmr, 14)
        metrics_row.addWidget(self.box_ci, 10)
        metrics_row.addWidget(self.box_perf, 11)
        metrics_row.addWidget(self.box_heroes, 12)
        sp_lay.addLayout(metrics_row)

        root.addWidget(search_panel)

        # 4. 下半部：左侧近期对局列表 + 右侧单场 10 人详单
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(9)

        left_wrap = QWidget()
        lw_lay = QVBoxLayout(left_wrap)
        lw_lay.setContentsMargins(0, 0, 0, 0)
        lw_lay.setSpacing(6)
        self.lbl_list_head = QLabel("近期对局")
        lw_lay.addWidget(self.lbl_list_head)

        self.match_list = QListWidget()
        self.match_list.setWordWrap(True)
        self.match_list.setSpacing(2)
        self.match_list.setIconSize(QSize(34, 34))
        self.match_list.currentRowChanged.connect(self._on_match_selected)
        lw_lay.addWidget(self.match_list, 1)
        splitter.addWidget(left_wrap)

        right_wrap = QWidget()
        rw_lay = QVBoxLayout(right_wrap)
        rw_lay.setContentsMargins(0, 0, 0, 0)
        rw_lay.setSpacing(8)

        self.team_banner = QFrame()
        self.team_banner.setObjectName("TeamBanner")
        tb_lay = QHBoxLayout(self.team_banner)
        tb_lay.setContentsMargins(14, 8, 14, 8)
        self.lbl_team_avg = QLabel("选择左侧对局查看双方均分与车队详情（双击玩家查分）")
        self.lbl_team_avg.setWordWrap(True)
        self.lbl_team_avg.setTextFormat(Qt.RichText)
        tb_lay.addWidget(self.lbl_team_avg, 1)

        rw_lay.addWidget(self.team_banner)

        self.detail_table = QTableWidget(0, 8)
        self.detail_table.setHorizontalHeaderLabels([
            "阵营", "召唤师", "英雄", "海斗分", "KDA · 参团", "伤害", "评分", "符文 / 装备"
        ])
        self.detail_table.setShowGrid(False)
        self.detail_table.verticalHeader().setVisible(False)
        self.detail_table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.detail_table.verticalHeader().setDefaultSectionSize(44)
        self.detail_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.detail_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.detail_table.setSelectionMode(QAbstractItemView.SingleSelection)

        hdr = self.detail_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Interactive)
        self.detail_table.setColumnWidth(1, 192)
        hdr.setSectionResizeMode(2, QHeaderView.Interactive)
        self.detail_table.setColumnWidth(2, 124)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.Interactive)
        self.detail_table.setColumnWidth(4, 124)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(7, QHeaderView.Stretch)

        self.detail_table.cellDoubleClicked.connect(self._on_table_player_double_clicked)
        rw_lay.addWidget(self.detail_table, 1)
        splitter.addWidget(right_wrap)

        total_w = self.width()
        splitter.setSizes([int(total_w * 0.35), int(total_w * 0.65)])
        root.addWidget(splitter, 1)

        self.apply_theme(self._theme_id, persist=False)

    # ---------------- 主界面双主题实时切换 ----------------
    def _on_toggle_theme(self) -> None:
        next_tid = "soft_light" if self._theme_id == "tech_dark" else "tech_dark"
        self.apply_theme(next_tid, persist=True)

    def apply_theme(self, theme_id: str, persist: bool = True) -> None:
        """实时无缝切换「深色科技感 / 浅色可爱不花哨」全套主界面皮肤并持久化记忆"""
        t = get_theme(theme_id)
        self._theme_id = t["id"]
        self._theme = t
        if persist:
            save_theme_id(self._theme_id)

        self.central_widget.setStyleSheet(build_main_window_qss(t))
        rc = t["radius_card"]
        rb = t["radius_btn"]

        self.app_ver_badge.setStyleSheet(
            f"background: {t['badge_ver_bg']}; color: {t['badge_ver_fg']}; "
            f"border: 1px solid {t['badge_ver_border']}; border-radius: {rb}px; "
            f"padding: 2px 8px; font-size: 8.6pt; font-weight: bold;"
        )
        connected = bool(self.latest_snap and self.latest_snap.connected)
        self.lcu_status_lbl.setStyleSheet(
            f"font-size: 9.4pt; color: {t['fg_primary'] if connected else t['fg_secondary']}; background: transparent;"
        )
        self.picked_status_lbl.setStyleSheet(
            f"font-size: 9.2pt; color: {t['fg_primary']}; background: transparent;"
        )
        self.btn_reset_picked.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {t['fg_secondary']}; border: 1px solid {t['btn_sec_border']}; "
            f"border-radius: {rb}px; padding: 2px 9px; font-size: 8.6pt; }}"
            f"QPushButton:hover {{ color: {t['fg_primary']}; border-color: {t['bg_input_focus']}; }}"
        )
        self.btn_theme.setText(t["switch_btn_text"])
        self.btn_theme.setToolTip(t["switch_btn_tip"])
        self.btn_theme.setStyleSheet(
            f"QPushButton {{ background: {t['badge_theme_bg']}; color: {t['badge_theme_fg']}; "
            f"border: 1px solid {t['badge_theme_border']}; border-radius: {rb}px; "
            f"padding: 2px 10px; font-size: 8.6pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background: {t['badge_theme_hover']}; }}"
        )

        self.sw_champ.apply_theme(t)
        self.sw_roster.apply_theme(t)
        self.sw_ocr.apply_theme(t)

        self.lbl_pool_status.setStyleSheet(f"font-size: 9pt; color: {t['fg_secondary']}; border: none; background: transparent;")
        self.s_title.setStyleSheet(f"font-size: 10.6pt; font-weight: bold; color: {t['fg_primary']}; border: none; background: transparent;")
        self.lbl_list_head.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {t['fg_secondary']}; background: transparent;")
        self.lbl_team_avg.setStyleSheet(f"font-size: 9.6pt; font-weight: bold; color: {t['fg_primary']}; border: none; background: transparent;")

        for lbl_t in (self.m2_title, self.m3_title, self.m4_title):
            lbl_t.setStyleSheet(f"font-size: 8.8pt; color: {t['fg_secondary']}; border: none; background: transparent;")
        self.m1_title.setStyleSheet(f"font-size: 8.9pt; font-weight: bold; color: {t['fg_secondary']}; border: none; background: transparent;")
        self.m1_sub.setStyleSheet(f"font-size: 8.4pt; color: {t['fg_secondary']}; border: none; background: transparent;")
        self.m2_val.setStyleSheet(f"font-size: 15.5pt; font-weight: bold; color: {t['fg_primary']}; border: none; background: transparent;")
        self.m2_sub.setStyleSheet(f"font-size: 8.4pt; color: {t['fg_secondary']}; border: none; background: transparent;")
        self.m3_val.setStyleSheet(f"font-size: 15.5pt; font-weight: bold; color: {t['fg_primary']}; border: none; background: transparent;")
        self.m3_sub.setStyleSheet(f"font-size: 8.5pt; color: {t['fg_secondary']}; border: none; background: transparent;")

        if not self.current_analysis:
            acc, bg_c, bdr_c, b_bg, b_fg, v_fg = t["mmr_wait"]
            self.box_mmr.setStyleSheet(
                f"QFrame {{ background-color: {bg_c}; border: 1px solid {bdr_c}; "
                f"border-left: 3.5px solid {acc}; border-radius: {rc}px; }}"
            )
            self.m1_badge.setStyleSheet(
                f"background: {b_bg}; color: {b_fg}; border: none; border-radius: 5px; "
                f"padding: 2px 8px; font-size: 8.2pt; font-weight: bold;"
            )
            self.m1_val.setStyleSheet(
                f"font-size: 21pt; font-weight: bold; color: {v_fg}; border: none; background: transparent;"
            )
            self.m2_badge.setStyleSheet(
                f"background: {t['badge_neutral_bg']}; color: {t['badge_neutral_fg']}; border: none; "
                f"border-radius: 5px; padding: 2px 7px; font-size: 8.1pt; font-weight: bold;"
            )
            self.m3_badge.setStyleSheet(
                f"background: {t['badge_neutral_bg']}; color: {t['fg_secondary']}; border: none; "
                f"border-radius: 5px; padding: 2px 7px; font-size: 8.1pt; font-weight: bold;"
            )
            if self.m4_empty_lbl is not None:
                try:
                    self.m4_empty_lbl.setStyleSheet(
                        f"font-size: 8.6pt; color: {t['fg_muted']}; border: none; background: transparent;"
                    )
                except RuntimeError:
                    pass
        else:
            keep_row = self.match_list.currentRow()
            self._render_profile_views(self.current_analysis, keep_selected_row=keep_row)

        self._refresh_daily_button_style()

    # ---------------- 已选海克斯管理 ----------------
    def _add_picked_augment(self, aug_name: str) -> None:
        if aug_name and aug_name in self.store.augments_by_name and aug_name not in self.picked_augments:
            self.picked_augments.append(aug_name)
            self._refresh_picked_status()

    def _clear_picked_augments(self) -> None:
        self.picked_augments.clear()
        self._last_ocr_sig = ""
        self._active_offer_names.clear()
        self._pending_clicked_slot = None
        self._refresh_picked_status()

    def _refresh_picked_status(self) -> None:
        if not self.picked_augments:
            self.picked_status_lbl.setText("")
            self.btn_reset_picked.hide()
        else:
            joined = " / ".join(self.picked_augments)
            self.picked_status_lbl.setText(f"本局已选海克斯：{joined}")
            self.btn_reset_picked.show()
        self._refresh_roster_next_items()

    def _refresh_roster_next_items(self, live_state: Optional[object] = None, query_live: bool = False) -> None:
        """结合 2999 实时背包、已选海克斯与敌方 5 人刷新 F8 底部下一步推荐出装条"""
        if not self.current_my_hero:
            self.roster_overlay.update_next_items([])
            return
        ls = live_state
        if ls is None and query_live:
            try:
                ls = self.lcu.get_live_active_player_state(item_prices=self.store.item_prices)
            except Exception:
                ls = None
        try:
            rec_it = self.reco.recommend_items(
                self.current_my_hero,
                selected_augments=self.picked_augments,
                enemy_heroes=self.current_enemies,
                live_state=ls,
                limit=5,
            )
            self.roster_overlay.update_next_items(rec_it)
        except Exception:
            pass

    def _on_alt_pick_slot(self, slot_idx: int) -> None:
        if 0 <= slot_idx < len(self._active_offer_names):
            chosen = self._active_offer_names[slot_idx]
            self._add_picked_augment(chosen)
            self._pending_clicked_slot = None
            self.augment_overlay.hide()

    def _watch_offer_card_click(self) -> None:
        # 局内 F8 全局物理按键上升沿兜底检测（防止游戏窗口前台吞掉 WM_HOTKEY）
        try:
            f8_down = (ctypes.windll.user32.GetAsyncKeyState(VK_F8) & 0x8000) != 0
            if f8_down and not self._f8_was_down:
                self.toggle_roster_overlay()
            self._f8_was_down = f8_down
        except Exception:
            pass

        if not self.augment_overlay.isVisible() or not self._active_offer_names or not self._last_offer_phys_rect:
            return
        if self.augment_overlay._is_dragging or self.roster_overlay._is_dragging:
            return
        if (ctypes.windll.user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000) == 0:
            return
        try:
            # 鼠标落在悬浮窗自身内部（点 × 或拖动面板）时，严禁误判为点击底下游戏海克斯卡
            cur_qt = QCursor.pos()
            if self.augment_overlay.isVisible() and self.augment_overlay.frameGeometry().contains(cur_qt):
                return
            if self.roster_overlay.isVisible() and self.roster_overlay.frameGeometry().contains(cur_qt):
                return
            cx, cy = win32api.GetCursorPos()
            wx, wy, ww, wh = self._last_offer_phys_rect
            if ww <= 0 or wh <= 0:
                return
            rel_y = (cy - wy) / float(wh)
            if not (0.17 <= rel_y <= 0.78):
                return
            eff_w = min(float(ww), float(wh) * (16.0 / 9.0))
            x_off = (float(ww) - eff_w) * 0.5
            norm_x = (cx - wx - x_off) / max(1.0, eff_w)
            if len(self._active_offer_names) >= 4:
                if 0.115 <= norm_x < 0.308:
                    self._pending_clicked_slot = 0
                elif 0.308 <= norm_x < 0.500:
                    self._pending_clicked_slot = 1
                elif 0.500 <= norm_x < 0.692:
                    self._pending_clicked_slot = 2
                elif 0.692 <= norm_x <= 0.885:
                    self._pending_clicked_slot = 3
            else:
                if 0.19 <= norm_x < 0.405:
                    self._pending_clicked_slot = 0
                elif 0.405 <= norm_x < 0.595:
                    self._pending_clicked_slot = 1
                elif 0.595 <= norm_x <= 0.81:
                    self._pending_clicked_slot = 2
        except Exception:
            pass

    def _on_champ_switch_toggled(self, enabled: bool) -> None:
        if not enabled:
            self.champ_select_overlay.hide()
        elif self.latest_snap and self.latest_snap.phase == "ChampSelect":
            self.champ_select_overlay.update_champ_select(self.latest_snap, self.ally_mmr_cache)

    def _on_roster_switch_toggled(self, enabled: bool) -> None:
        if not enabled:
            self.roster_overlay.hide()
        elif self.latest_mmr_report and self.latest_mmr_report.enemies:
            self.roster_overlay.show_topmost()

    # ---------------- 艾欧尼亚海斗数据池、快照重建与版本同步 ----------------
    def _background_startup_warmup(self) -> None:
        try:
            self.lcu.cache_db.migrate_legacy_games_to_hyperedges("HN1")
        except Exception:
            pass
        try:
            self.store.refresh_local_meta_rankings(self.lcu.cache_db, "HN1")
        except Exception:
            pass

    def _refresh_meta_rankings_async(self) -> None:
        if self._meta_refreshing:
            return
        self._meta_refreshing = True
        self._meta_refresh_pending_edges = 0
        self._last_meta_refresh_ts = time.monotonic()

        def _worker() -> None:
            try:
                self.store.refresh_local_meta_rankings(self.lcu.cache_db, "HN1")
            except Exception:
                pass
            finally:
                self._meta_refreshing = False

        threading.Thread(target=_worker, name="MetaRankRefresh", daemon=True).start()

    def _get_ui_snap_meta(self, force: bool = False) -> Optional[dict]:
        """UI 主线程极速元数据读取：跳过 20,000 点数组解析 + 30 秒内存缓存 + WAL 无锁"""
        now_m = time.monotonic()
        if not force and self._ui_snap_meta_cache is not None and (now_m - self._ui_snap_meta_ts) < 30.0:
            return self._ui_snap_meta_cache
        try:
            meta = self.lcu.cache_db.get_snapshot_meta("HN1", include_axes=False)
            self._ui_snap_meta_cache = meta
            self._ui_snap_meta_ts = now_m
            return meta
        except Exception:
            return self._ui_snap_meta_cache

    def _get_ui_patch_progress(self, force: bool = False) -> dict:
        """UI 主线程极速读取当季补丁聚合表 patch_* 实时场次与达标进度（5 秒内存节流 + WAL 无锁）"""
        now_m = time.monotonic()
        if not force and self._ui_patch_prog_cache is not None and (now_m - self._ui_patch_prog_ts) < 5.0:
            return self._ui_patch_prog_cache
        try:
            prog = self.lcu.cache_db.get_patch_meta_progress_fast("HN1", target_patch=self.store.game_version)
            self._ui_patch_prog_cache = prog
            self._ui_patch_prog_ts = now_m
            return prog
        except Exception:
            return self._ui_patch_prog_cache or {}

    def _format_pool_summary_and_tip(
        self,
        total_edges: int,
        active_players: int,
        meta: Optional[dict],
        tail_msg: str,
        force_patch: bool = False,
    ) -> Tuple[str, str]:
        ver_short = _fmt_short_patch(self.store.game_version)
        if meta:
            snap_short = f"快照 {_fmt_compact_num(meta['scored_players'])}人"
            ts_str = datetime.fromtimestamp(meta["built_at"]).strftime("%m-%d %H:%M")
            snap_tip = (
                f"当前快照：{meta['scored_players']:,} 有分人 | "
                f"LCC {meta.get('lcc_ratio', 1.0):.0%} · λ2={meta['lambda2']:.3f} · "
                f"win_t={meta.get('win_t_stat', 0.0):.1f} · 收敛 {meta.get('axis_agreement', 0.0):.2f} ({ts_str})"
            )
        else:
            snap_short = "未建快照"
            snap_tip = "当前快照：尚未构建"

        line = f"HN1 {_fmt_compact_num(total_edges)}场 · {snap_short} · {ver_short}"
        if tail_msg:
            line += f" · {tail_msg}"

        prog = self._get_ui_patch_progress(force=force_patch)
        p_ver = prog.get("patch") or self.store.active_meta_patch or normalize_patch_version(self.store.game_version)
        p_is_hi = str(p_ver).endswith("@H")
        p_ver_disp = f"{str(p_ver)[:-2]} · 中高分正常局≥1500" if p_is_hi else str(p_ver)
        p_games = int(prog.get("patch_games") or 0)
        if p_games > 0:
            h_rec = int(prog.get("heroes_rec") or 0)
            h_tot = int(prog.get("heroes_total") or 0)
            h_hi = int(prog.get("heroes_hi") or 0)
            a_tot = int(prog.get("augs_total") or 0)
            a_rec = int(prog.get("augs_rec") or 0)
            a_hi = int(prog.get("augs_hi") or 0)
            a_disp = f"{a_rec}/{a_tot}" if a_tot > 0 else f"{a_rec}"
            base_g = int(prog.get("base_games") or 0)
            fallback_note = ""
            if p_is_hi and p_games < META_HIGH_MMR_MIN_GAMES and base_g >= 500:
                base_p = str(p_ver)[:-2]
                fallback_note = (
                    f"\n生效兜底：暂用 v{base_p} ({_fmt_compact_num(base_g)}场)，"
                    f"满 {_fmt_compact_num(META_HIGH_MMR_MIN_GAMES)}场 自动切换"
                )
            patch_tip = (
                f"【当季补丁聚合 patch_* (v{p_ver_disp})】\n"
                f"实时聚合：{p_games:,} 场（{_fmt_compact_num(p_games)}场）\n"
                f"达标进度：英雄 {h_rec}/{h_tot} (高置信 {h_hi}) · 海克斯 {a_disp} 达标 (高置信 {a_hi})"
                f"{fallback_note}"
            )
        elif self.store.active_meta_patch and self.store.active_meta_games > 0:
            s_augs = sum(1 for a in self.store.augments_by_name.values() if a.games >= 837)
            ap_disp = (
                f"{self.store.active_meta_patch[:-2]} · 中高分离线包"
                if self.store.active_meta_patch.endswith("@H")
                else f"{self.store.active_meta_patch} · 离线精简包"
            )
            patch_tip = (
                f"【当季补丁聚合 patch_* (v{ap_disp})】\n"
                f"内置聚合：{self.store.active_meta_games:,} 场（{_fmt_compact_num(self.store.active_meta_games)}场）\n"
                f"达标进度：英雄 {self.store.live_heroes_count}/{len(self.store.heroes_by_id)} · 海克斯 {s_augs} 张"
            )
        else:
            patch_tip = f"【当季补丁聚合 patch_* ({ver_short})】\n实时聚合：0 场（采集后自动实时累加）"

        tip = (
            f"【全服超图池 hyperedges_v1 (近30天 · 隐藏分)】\n"
            f"近30天对局：{total_edges:,} 场（{_fmt_compact_num(total_edges)}场） / {active_players:,} 活跃人\n"
            f"{snap_tip}\n\n"
            f"{patch_tip}\n"
            f"客户端版本：{self.store.game_version or '基础包'}"
        )
        return line, tip

    def _refresh_pool_status_label(self, extra_msg: str = "", force_meta: bool = False) -> None:
        cutoff_ms = int(time.time() * 1000) - 30 * 24 * 3600 * 1000
        try:
            st = self.lcu.cache_db.get_hyperedge_stats_fast("HN1", cutoff_ms)
            meta = self._get_ui_snap_meta(force=force_meta)
        except Exception:
            st = {"total_edges": 0, "active_players_ge3": 0}
            meta = self._ui_snap_meta_cache

        st_c = self.crawler.get_status()
        rb_run = bool(self._snapshot_worker is not None and self._snapshot_worker.isRunning())
        conn = bool(self.latest_snap and self.latest_snap.connected)
        phase = self.latest_snap.phase if self.latest_snap else "Disconnected"
        daily_badge = self.daily_mgr.format_status_badge(
            snap_built_at=int(meta["built_at"]) if meta else 0,
            crawler_running=bool(st_c.running and not st_c.paused),
            rebuild_running=rb_run,
            connected=conn,
            phase=phase,
        )
        tail = extra_msg if extra_msg else daily_badge
        tot_e = int(st.get("total_edges") or 0)
        act_p = int(st.get("active_players_ge3") or 0)
        if tot_e > 0:
            self._ui_last_known_edges = tot_e
        if act_p > 0:
            self._ui_last_known_active = act_p
        line, tip = self._format_pool_summary_and_tip(
            tot_e,
            act_p,
            meta,
            tail,
            force_patch=force_meta,
        )
        self.lbl_pool_status.setText(line)
        self.lbl_pool_status.setToolTip(tip)
        if hasattr(self, "btn_crawl"):
            self.btn_crawl.setToolTip(tip)
        self._refresh_daily_button_style()

    def _refresh_daily_button_style(self) -> None:
        if not hasattr(self, "btn_daily_auto"):
            return
        cfg = self.daily_mgr.get_config()
        meta = self._get_ui_snap_meta()
        snap_ts = int(meta["built_at"]) if meta else 0
        eff_target, gap_days = self.daily_mgr.compute_effective_target(snap_ts)
        t = self._theme
        rb = t["radius_btn"]
        if cfg.enabled:
            self.btn_daily_auto.setText("日更:开")
            self.btn_daily_auto.setStyleSheet(
                f"QPushButton {{ background-color: {t['daily_on_bg']}; color: {t['daily_on_fg']}; "
                f"border: 1px solid {t['daily_on_border']}; border-radius: {rb}px; padding: 4px 10px; "
                f"font-size: 8.9pt; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {t['daily_on_hover']}; }}"
            )
        else:
            self.btn_daily_auto.setText("日更:关")
            self.btn_daily_auto.setStyleSheet(
                f"QPushButton {{ background-color: {t['btn_sec_bg']}; color: {t['fg_secondary']}; "
                f"border: 1px solid {t['btn_sec_border']}; border-radius: {rb}px; padding: 4px 10px; font-size: 8.9pt; }}"
                f"QPushButton:hover {{ background-color: {t['btn_sec_hover']}; }}"
            )
        self.btn_daily_auto.setToolTip(
            f"今日新增：{cfg.today_added_edges:,} / 本次目标 {eff_target:,} 场"
            f"（基础 {cfg.daily_target_edges:,}，距上次重建 {gap_days} 天）\n"
            f"采满后仅在客户端空闲时自动后台重建快照，点击设置。"
        )

    def _on_crawler_edges_added(self, delta: int) -> None:
        d_int = int(delta)
        self.daily_mgr.record_added_edges(d_int, force_save=False)
        if d_int > 0:
            self._meta_refresh_pending_edges += d_int
            elapsed = time.monotonic() - self._last_meta_refresh_ts
            # 边采边玩自动热刷新英雄/成装/海克斯内存榜单（每新增 >=2000 场且间隔 >=2 分钟，或满 10 分钟），零卡顿无需重建
            if (self._meta_refresh_pending_edges >= 2000 and elapsed >= 120.0) or elapsed >= 600.0:
                self._refresh_meta_rankings_async()

    def _on_crawler_goal_reached(self, _sess_added: int) -> None:
        self.daily_mgr.record_added_edges(0, force_save=True)
        self._refresh_meta_rankings_async()
        self._refresh_pool_status_label()
        QTimer.singleShot(1500, self._daily_update_tick)

    def _start_auto_daily_crawl(self, target: int, already_added: int) -> None:
        rem = max(1, int(target) - int(already_added))
        anchor_pus: List[str] = []
        if self.daily_mgr.needs_anchor_refresh_today():
            anchor_pus = [
                str(a.get("puuid") or "").strip()
                for a in self.estimator.load_calibration_anchors("HN1")
                if a.get("puuid")
            ]
            self.daily_mgr.mark_anchor_refreshed()
        due_recrawl = self.lcu.cache_db.get_due_recrawl_puuids("HN1", limit=800)
        self.crawler.start(
            edge_goal=rem,
            priority_puuids=anchor_pus,
            recrawl_puuids=due_recrawl,
            auto_mode=True,
        )
        self.btn_crawl.setText("暂停采集")
        self._refresh_daily_button_style()

    def _daily_update_tick(self) -> None:
        if not self.daily_mgr.get_config().enabled:
            return
        meta = self._get_ui_snap_meta()
        snap_ts = int(meta["built_at"]) if meta else 0
        st_c = self.crawler.get_status()
        rb_run = bool(self._snapshot_worker is not None and self._snapshot_worker.isRunning())
        conn = bool(self.latest_snap and self.latest_snap.connected)
        phase = self.latest_snap.phase if self.latest_snap else "Disconnected"

        act, added, target = self.daily_mgr.evaluate_action(
            connected=conn,
            phase=phase,
            snap_built_at=snap_ts,
            crawler_running=st_c.running,
            crawler_paused=st_c.paused,
            rebuild_running=rb_run,
        )
        if act == "start_crawl":
            self._start_auto_daily_crawl(target, added)
        elif act == "start_rebuild":
            self._trigger_snapshot_rebuild(is_auto=True)
        elif act == "wait_idle_rebuild":
            self._refresh_pool_status_label("日更达标 · 对局后重建")
        else:
            self._refresh_daily_button_style()

    def _on_toggle_crawler(self) -> None:
        st = self.crawler.get_status()
        if st.running and not st.paused:
            self.crawler.pause()
            self.daily_mgr.set_manual_paused_today(True)
            self._refresh_meta_rankings_async()
            self.btn_crawl.setText("继续采集")
            self._refresh_daily_button_style()
        else:
            self.daily_mgr.set_manual_paused_today(False)
            self.crawler.start(edge_goal=0, auto_mode=False)
            self.btn_crawl.setText("暂停采集")
            self._refresh_daily_button_style()

    def _on_crawler_status(self, st: CrawlerStatus) -> None:
        if st.running and not st.paused:
            self.btn_crawl.setText("暂停采集")
        elif st.paused:
            self.btn_crawl.setText("继续采集")
        else:
            self.btn_crawl.setText("开始采集")
        meta = self._get_ui_snap_meta()
        tot_e = int(st.total_edges or 0) or self._ui_last_known_edges
        act_p = int(st.active_players_ge3 or 0) or self._ui_last_known_active
        if st.total_edges > 0:
            self._ui_last_known_edges = int(st.total_edges)
        if st.active_players_ge3 > 0:
            self._ui_last_known_active = int(st.active_players_ge3)
        line, tip = self._format_pool_summary_and_tip(
            tot_e,
            act_p,
            meta,
            st.message,
        )
        self.lbl_pool_status.setText(line)
        self.lbl_pool_status.setToolTip(tip)
        if hasattr(self, "btn_crawl"):
            self.btn_crawl.setToolTip(tip)
        self._refresh_daily_button_style()

    def _trigger_snapshot_rebuild(self, is_auto: bool = False) -> None:
        if self._snapshot_worker is not None and self._snapshot_worker.isRunning():
            return
        st_c = self.crawler.get_status()
        # 重建最后落盘会短时持写锁：若采集器正在跑则先自动暂停，手动模式重建完自动恢复
        self._crawler_resume_after_rebuild = bool(st_c.running and not st_c.paused and not st_c.auto_mode)
        if st_c.running and not st_c.paused:
            self.crawler.pause()
        self.btn_rebuild.setEnabled(False)
        self.btn_rebuild.setText("重建中...")
        prefix = "自动日更" if is_auto else "手动"
        self._refresh_pool_status_label(f"{prefix}重建快照中...")
        self._snapshot_worker = SnapshotRebuildWorker(self.estimator, region="HN1")
        self._snapshot_worker.progress_msg.connect(self._on_snapshot_progress)
        self._snapshot_worker.finished_ok.connect(self._on_snapshot_rebuilt)
        self._snapshot_worker.failed_err.connect(self._on_snapshot_failed)
        self._snapshot_worker.start()

    def _on_snapshot_progress(self, msg: str) -> None:
        self._refresh_pool_status_label(msg)
        self.btn_rebuild.setToolTip(msg)

    def _on_rebuild_snapshot_clicked(self) -> None:
        self._trigger_snapshot_rebuild(is_auto=False)

    def _on_snapshot_rebuilt(self, meta: dict) -> None:
        self.btn_rebuild.setEnabled(True)
        self.btn_rebuild.setText("重建快照")
        warns = self.daily_mgr.mark_rebuild_completed(meta)
        warn_txt = f" ⚠{'；'.join(warns)}" if warns else ""
        self._refresh_pool_status_label(
            f"快照已更新 (t={meta.get('win_t_stat', 0.0):.0f} · 收敛{meta.get('axis_agreement', 0.0):.2f}){warn_txt}",
            force_meta=True,
        )
        if self._crawler_resume_after_rebuild:
            self._crawler_resume_after_rebuild = False
            self.crawler.start(edge_goal=0, auto_mode=False)

    def _on_snapshot_failed(self, err: str) -> None:
        self.btn_rebuild.setEnabled(True)
        self.btn_rebuild.setText("重建快照")
        self._refresh_pool_status_label(f"重建失败：{err}")
        if self._crawler_resume_after_rebuild:
            self._crawler_resume_after_rebuild = False
            self.crawler.start(edge_goal=0, auto_mode=False)

    def _on_open_daily_dialog(self) -> None:
        """极简每日自动更新配置弹窗"""
        cfg = self.daily_mgr.get_config()
        meta = self._get_ui_snap_meta(force=True)
        snap_ts = int(meta["built_at"]) if meta else 0
        eff_target, gap_days = self.daily_mgr.compute_effective_target(snap_ts)

        dlg = QDialog(self)
        dlg.setWindowTitle("自动更新与定额采集设置")
        dlg.setMinimumWidth(460)
        dlg.setStyleSheet(build_dialog_qss(self._theme))
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        chk_enable = QCheckBox("开启自动更新（客户端在线时自动保鲜补采 + 空闲重建）")
        chk_enable.setChecked(cfg.enabled)
        lay.addWidget(chk_enable)

        row_tgt = QHBoxLayout()
        row_tgt.addWidget(QLabel("单次基础采集目标（场）："))
        sp_target = QSpinBox()
        sp_target.setRange(5_000, 300_000)
        sp_target.setSingleStep(5_000)
        sp_target.setValue(cfg.daily_target_edges)
        row_tgt.addWidget(sp_target)
        row_tgt.addStretch(1)
        lay.addLayout(row_tgt)

        chk_catchup = QCheckBox("多日未上线自动补额（按缺口温和补齐，上限 160,000 场）")
        chk_catchup.setChecked(cfg.catchup_enabled)
        lay.addWidget(chk_catchup)

        chk_rebuild = QCheckBox("采满达标后自动重建快照（严格避开选人/对局，仅大厅空闲执行）")
        chk_rebuild.setChecked(cfg.auto_rebuild)
        lay.addWidget(chk_rebuild)

        last_ts = max(int(cfg.last_rebuild_at or 0), snap_ts)
        last_str = datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M") if last_ts > 0 else "暂无"
        info_lbl = QLabel(
            f"今日累计新增：{cfg.today_added_edges:,} 场  |  本次生效目标：{eff_target:,} 场（距上次重建 {gap_days} 天）\n"
            f"最近快照时间：{last_str}（20 小时内不重复自动重算；另支持 daily_update.py 命令行定时）"
        )
        info_lbl.setStyleSheet(f"color: {self._theme['fg_secondary']}; font-size: 8.8pt; padding-top: 4px;")
        lay.addWidget(info_lbl)

        btn_row = QHBoxLayout()
        btn_run_now = QPushButton("立即补采一轮")
        btn_cancel = QPushButton("关闭")
        btn_save = QPushButton("保存")
        btn_save.setStyleSheet(
            f"background-color: {self._theme['btn_pri_bg']}; color: {self._theme['btn_pri_fg']}; "
            f"border: none; border-radius: {self._theme['radius_btn']}px; padding: 6px 16px; font-weight: bold;"
        )
        btn_row.addWidget(btn_run_now)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_save)
        lay.addLayout(btn_row)

        def _apply_settings() -> None:
            self.daily_mgr.update_settings(
                enabled=chk_enable.isChecked(),
                daily_target_edges=sp_target.value(),
                catchup_enabled=chk_catchup.isChecked(),
                auto_rebuild=chk_rebuild.isChecked(),
            )
            self._refresh_pool_status_label()

        def _on_save() -> None:
            _apply_settings()
            dlg.accept()
            QTimer.singleShot(500, self._daily_update_tick)

        def _on_run_now() -> None:
            _apply_settings()
            self.daily_mgr.set_manual_paused_today(False)
            eff_t, _ = self.daily_mgr.compute_effective_target(snap_ts)
            self._start_auto_daily_crawl(eff_t, 0)
            dlg.accept()

        btn_cancel.clicked.connect(dlg.reject)
        btn_save.clicked.connect(_on_save)
        btn_run_now.clicked.connect(_on_run_now)
        dlg.exec_()

    def _trigger_auto_version_sync(self) -> None:
        """启动/连上客户端后后台自动静默同步最新版本号与资产（版本一致且 24h 内已同步则零打扰跳过）"""
        if self._auto_synced_version:
            return
        if self._version_worker is not None and self._version_worker.isRunning():
            return
        self._auto_synced_version = True
        self._version_worker = VersionSyncWorker(self.store, self.lcu, silent_if_unchanged=True)
        self._version_worker.finished_ok.connect(self._on_version_synced)
        self._version_worker.start()

    def _on_version_synced(self, ok: bool, msg: str) -> None:
        if ok:
            self.store.sync_cache_meta_context(self.lcu.cache_db)
            self.ocr.refresh_vocab()
            self.assets.ensure_manifest_async(force=True)
            self._refresh_meta_rankings_async()
            self._refresh_pool_status_label(msg)
        elif msg:
            self._refresh_pool_status_label(msg)

    # ---------------- 隐藏分查询与极简战绩渲染 ----------------
    def on_search_clicked(self) -> None:
        q = self.inp_search.text().strip()
        is_same = bool(
            self.current_analysis
            and q
            and q.lower() == self.current_analysis.display_name.lower()
        )
        self.trigger_profile_query(q, force_refresh=is_same)

    def trigger_profile_query(self, query_name: str, puuid: str = "", force_refresh: bool = False) -> None:
        if self._query_worker is not None and self._query_worker.isRunning():
            return
        self.btn_search.setEnabled(False)
        self.btn_search.setText("计算中...")
        self.btn_me.setEnabled(False)

        self._query_worker = ProfileQueryWorker(
            self.lcu, self.estimator, query_name=query_name, puuid=puuid, force_refresh=force_refresh
        )
        self.lbl_team_avg.setText("正在查询战绩与计算海斗分...")
        self._query_worker.finished_ok.connect(self._on_profile_loaded)
        self._query_worker.failed_err.connect(self._on_profile_failed)
        self._query_worker.start()

    def _on_profile_failed(self, err_msg: str) -> None:
        self.btn_search.setEnabled(True)
        self.btn_search.setText("查询")
        self.btn_me.setEnabled(True)
        self.m1_title.setText("查询提示")
        self.m1_badge.setText("未获取")
        self.m1_val.setText("--")
        self.m1_sub.setText(err_msg)
        self.lbl_team_avg.setText(err_msg)

    def _on_profile_loaded(self, prof: PlayerProfileAnalysis) -> None:
        self._party_debounce_timer.stop()
        self._party_debounce_target = None
        self.btn_search.setEnabled(True)
        self.btn_search.setText("查询")
        self.btn_me.setEnabled(True)
        self.current_analysis = prof
        self.inp_search.setText(prof.display_name)
        self._render_profile_views(prof, keep_selected_row=0)

    def _render_profile_views(
        self, prof: PlayerProfileAnalysis, keep_selected_row: Optional[int] = 0
    ) -> None:
        t = self._theme
        rc = t["radius_card"]
        est = prof.estimate
        reg_badge = f" [{prof.region}]" if prof.region and prof.region != "LOCAL" else ""
        self.m1_title.setText(f"{prof.display_name}{reg_badge}")

        # 卡 1：超大主视觉海斗分 + 分段胶囊徽章 + 自适应左侧强调色条
        if est.estimated_mmr is not None:
            mmr = est.estimated_mmr
            if est.is_historical:
                accent, bg_c, bdr_c, badge_bg, badge_fg, val_col = t["mmr_hist"]
                badge_txt = f"历史参考 · {est.top_percent_text}"
                val_txt = f"~{mmr}"
            elif mmr >= 2600:
                accent, bg_c, bdr_c, badge_bg, badge_fg, val_col = t["mmr_top"]
                badge_txt = f"{est.top_percent_text} · {est.tag}"
                val_txt = f"{mmr}"
            elif mmr >= 2000:
                accent, bg_c, bdr_c, badge_bg, badge_fg, val_col = t["mmr_high"]
                badge_txt = f"{est.top_percent_text} · {est.tag}"
                val_txt = f"{mmr}"
            else:
                accent, bg_c, bdr_c, badge_bg, badge_fg, val_col = t["mmr_mid"]
                badge_txt = f"{est.top_percent_text} · {est.tag}"
                val_txt = f"{mmr}"

            self.box_mmr.setStyleSheet(
                f"QFrame {{ background-color: {bg_c}; border: 1px solid {bdr_c}; "
                f"border-left: 3.5px solid {accent}; border-radius: {rc}px; }}"
            )
            self.m1_badge.setText(badge_txt)
            self.m1_badge.setStyleSheet(
                f"background: {badge_bg}; color: {badge_fg}; border: none; "
                f"border-radius: 5px; padding: 2px 8px; font-size: 8.3pt; font-weight: bold;"
            )
            self.m1_val.setText(f"{val_txt} 分")
            self.m1_val.setStyleSheet(
                f"font-size: 21pt; font-weight: bold; color: {val_col}; border: none; background: transparent;"
            )
            sub_main = prof.lobby_rank_text if prof.lobby_rank_text else f"近30天有效海斗 {prof.aram_eval_matches} 场"
            if est.is_historical:
                sub_main = f"近30天不活跃 · 基于30天前 {est.recent_games} 场海斗参考"
            self.m1_sub.setText(sub_main)
            self.box_mmr.setToolTip(est.anchor_source)
        else:
            accent, bg_c, bdr_c, badge_bg, badge_fg, val_col = t["mmr_none"]
            self.box_mmr.setStyleSheet(
                f"QFrame {{ background-color: {bg_c}; border: 1px solid {bdr_c}; "
                f"border-left: 3.5px solid {accent}; border-radius: {rc}px; }}"
            )
            self.m1_badge.setText("样本不足")
            self.m1_badge.setStyleSheet(
                f"background: {badge_bg}; color: {badge_fg}; border: none; border-radius: 5px; padding: 2px 7px; font-size: 8.2pt;"
            )
            self.m1_val.setText("暂无评分")
            self.m1_val.setStyleSheet(f"font-size: 18pt; font-weight: bold; color: {val_col}; border: none; background: transparent;")
            self.m1_sub.setText(est.anchor_source)
            self.box_mmr.setToolTip(est.anchor_source)

        # 卡 2：参考区间 + 置信度胶囊 + 同队开黑信息
        if est.estimated_mmr is not None and est.ci_high > 0:
            self.m2_val.setText(f"{est.ci_low} ~ {est.ci_high}")
            conf_lbl = est.confidence_label
            if conf_lbl == "较充足":
                cbg, cfg = t["conf_high"]
            elif conf_lbl == "历史参考":
                cbg, cfg = t["conf_hist"]
            elif conf_lbl == "一般":
                cbg, cfg = t["conf_mid"]
            else:
                cbg, cfg = t["conf_low"]
            self.m2_badge.setText(f"数据{conf_lbl}")
            self.m2_badge.setStyleSheet(
                f"background: {cbg}; color: {cfg}; border: none; border-radius: 5px; "
                f"padding: 2px 7px; font-size: 8.1pt; font-weight: bold;"
            )
            mates_txt = "常同队：" + "、".join(prof.frequent_mates[:2]) if prof.frequent_mates else "近期单排为主"
            self.m2_sub.setText(f"近30天活跃海斗 {prof.aram_eval_matches} 场\n{mates_txt}")
        else:
            self.m2_val.setText("--")
            self.m2_badge.setText("不足")
            cbg, cfg = t["conf_low"]
            self.m2_badge.setStyleSheet(
                f"background: {cbg}; color: {cfg}; border: none; border-radius: 5px; padding: 2px 7px; font-size: 8.1pt;"
            )
            self.m2_sub.setText("近 30 天及历史海斗有效场次过少或位置抖动过大")

        # 卡 3：大号胜率着色 + 胜负场 + KDA/参团/伤占 + 场均评分胶囊
        wr_col = t["fg_win"] if prof.win_rate >= 0.55 else (t["fg_loss"] if prof.win_rate < 0.45 else t["fg_primary"])
        self.m3_val.setText(
            f"<span style='color:{wr_col}; font-size:17pt;'>{prof.win_rate:.0%}</span>"
            f"<span style='color:{t['fg_secondary']}; font-size:10pt; font-weight:normal;'>  &nbsp;{prof.wins}胜 {prof.losses}负</span>"
        )
        sc_col = t["fg_gold"] if prof.avg_hex_score >= 75 else (t["fg_blue"] if prof.avg_hex_score >= 65 else t["fg_secondary"])
        self.m3_badge.setText(f"场均评分 {prof.avg_hex_score:.1f}")
        self.m3_badge.setStyleSheet(
            f"background: {t['mc_score_bg']}; color: {sc_col}; border: none; "
            f"border-radius: 5px; padding: 2px 7px; font-size: 8.2pt; font-weight: bold;"
        )
        if prof.avg_kp > 0:
            kp_c = t["fg_gold"] if prof.avg_kp >= 0.70 else t["fg_primary"]
            self.m3_sub.setText(
                f"KDA <b style='color:{t['fg_primary']};'>{prof.avg_kda:.2f}</b> &nbsp;·&nbsp; "
                f"参团 <b style='color:{kp_c};'>{prof.avg_kp:.0%}</b> &nbsp;·&nbsp; "
                f"伤占 <b style='color:{t['fg_primary']};'>{prof.avg_dmg_share:.0%}</b>"
            )
        else:
            self.m3_sub.setText(f"场均 KDA <b style='color:{t['fg_primary']};'>{prof.avg_kda:.2f}</b> &nbsp;·&nbsp; 摘要模式")

        # 卡 4：近期常用英雄（带真实圆角头像的 3 行紧凑列表）
        while self.top_heroes_lay.count():
            it = self.top_heroes_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                sub_l = it.layout()
                while sub_l.count():
                    sit = sub_l.takeAt(0)
                    if sit.widget():
                        sit.widget().deleteLater()

        if prof.top_heroes:
            for hn, g_cnt, w_cnt, hs in prof.top_heroes[:3]:
                hinfo = self.store.resolve_hero(hn)
                hid = hinfo.id if hinfo else ""
                h_wr = (w_cnt / float(g_cnt)) if g_cnt > 0 else 0.0
                row_w = QWidget()
                row_w.setStyleSheet("background: transparent; border: none;")
                rl = QHBoxLayout(row_w)
                rl.setContentsMargins(0, 0, 0, 0)
                rl.setSpacing(6)
                rl.addWidget(
                    AsyncIconLabel(
                        self.assets, "champion", hid, size=22, radius=4,
                        fallback_text=hn, tooltip=hn, border_color=t["tbl_item_bdr"],
                    )
                )
                n_lbl = QLabel(hn)
                n_lbl.setStyleSheet(f"font-size: 9pt; font-weight: bold; color: {t['fg_primary']}; background: transparent; border: none;")
                rl.addWidget(n_lbl, 1)
                w_col = t["fg_win"] if h_wr >= 0.60 else (t["fg_loss"] if h_wr < 0.40 else t["fg_secondary"])
                s_lbl = QLabel(f"{g_cnt}场{w_cnt}胜 · 评{hs:.0f}")
                s_lbl.setStyleSheet(f"font-size: 8.3pt; color: {w_col}; background: transparent; border: none;")
                rl.addWidget(s_lbl)
                self.top_heroes_lay.addWidget(row_w)
        else:
            empty_l = QLabel("近期无公开英雄记录")
            empty_l.setStyleSheet(f"font-size: 8.6pt; color: {t['fg_muted']}; background: transparent; border: none;")
            self.top_heroes_lay.addWidget(empty_l)

        self.lbl_list_head.setText(
            f"近期 {len(prof.matches)} 场（30天海斗 {prof.aram_eval_matches} 场）"
        )

        # 左侧近期对局定制卡片列表
        self.match_list.blockSignals(True)
        self.match_list.clear()
        for rec in prof.matches:
            card = MatchCardWidget(rec, self.assets, self.store, theme=t)
            item = QListWidgetItem(self.match_list)
            item.setSizeHint(QSize(260, 82))
            self.match_list.addItem(item)
            self.match_list.setItemWidget(item, card)
        self.match_list.blockSignals(False)

        if prof.matches:
            sel = 0 if (keep_selected_row is None or keep_selected_row < 0 or keep_selected_row >= len(prof.matches)) else keep_selected_row
            self.match_list.setCurrentRow(sel)
            self._on_match_selected(sel)
        else:
            self.detail_table.setRowCount(0)
            self.lbl_team_avg.setText("暂无可展示的单场 10 人详单")

    def _on_match_selected(self, idx: int) -> None:
        if not self.current_analysis or idx < 0 or idx >= len(self.current_analysis.matches):
            return
        rec: AnalyzedMatchRecord = self.current_analysis.matches[idx]
        self._render_match_detail_table(rec)

        # 若尚未解析本局红蓝双方完整车队与路人分且客户端在线，200ms 防抖后后台静默补全并原位刷新
        gid_int = int(rec.game_id or 0)
        if (
            gid_int > 0
            and not rec.parties_resolved
            and gid_int not in self._party_pending_gids
            and self.latest_snap
            and self.latest_snap.connected
        ):
            self._party_debounce_target = (self.current_analysis.puuid, rec)
            self._party_debounce_timer.start(200)
        else:
            self._party_debounce_timer.stop()
            self._party_debounce_target = None

    def _flush_pending_party_resolve(self) -> None:
        pending = self._party_debounce_target
        self._party_debounce_target = None
        if not pending or not self.current_analysis:
            return
        profile_puuid, rec = pending
        if self.current_analysis.puuid != profile_puuid:
            return
        gid_int = int(rec.game_id or 0)
        if (
            gid_int <= 0
            or rec.parties_resolved
            or gid_int in self._party_pending_gids
            or not self.latest_snap
            or not self.latest_snap.connected
        ):
            return
        self._party_pending_gids.add(gid_int)
        pw = MatchPartyWorker(
            self.lcu, self.estimator, profile_puuid, rec
        )
        self._party_workers.add(pw)
        pw.finished_ok.connect(self._on_match_parties_resolved)
        pw.finished.connect(
            lambda _w=pw, _g=gid_int: (
                self._party_workers.discard(_w),
                self._party_pending_gids.discard(_g),
            )
        )
        pw.start()

    def _on_match_parties_resolved(
        self, profile_puuid: str, game_id: int, updated_rec: AnalyzedMatchRecord
    ) -> None:
        if not self.current_analysis or self.current_analysis.puuid != profile_puuid:
            return
        target_idx = -1
        for i, m in enumerate(self.current_analysis.matches):
            if int(m.game_id) == int(game_id):
                target_idx = i
                break
        if target_idx < 0:
            return
        self.current_analysis.matches[target_idx] = updated_rec
        # 刷新左侧对应卡片的组队段胶囊（例如发现朋友带第三方组成三排）
        item = self.match_list.item(target_idx)
        if item is not None:
            self.match_list.setItemWidget(item, MatchCardWidget(updated_rec, self.assets, self.store, theme=self._theme))
        if self.match_list.currentRow() == target_idx:
            self._render_match_detail_table(updated_rec)

    @staticmethod
    def _summarize_detail_parties(rows: List[MatchParticipantRow]) -> str:
        """精简总结单侧阵营的车队构成（如 '队一3人·队二2人'）"""
        seen: Dict[int, Tuple[str, int]] = {}
        for r in rows:
            gid = int(getattr(r, "party_group_id", 0) or 0)
            if gid > 0 and gid not in seen:
                lbl = r.party_label or f"队{gid}"
                seen[gid] = (lbl, int(getattr(r, "party_size", 2) or 2))
        if not seen:
            return ""
        parts = [f"{lbl}({sz}人)" for _g, (lbl, sz) in sorted(seen.items())]
        return "·".join(parts)

    def _render_match_detail_table(self, rec: AnalyzedMatchRecord) -> None:
        t = self._theme
        all_rows: List[MatchParticipantRow] = rec.team_100 + rec.team_200

        blue_win = any(r.win for r in rec.team_100)
        win_col = t["fg_blue"] if blue_win else t["fg_red"]
        win_side_txt = "蓝胜" if blue_win else "红胜"
        b_avg_txt = str(rec.blue_avg_mmr) if rec.blue_avg_mmr is not None else "--"
        r_avg_txt = str(rec.red_avg_mmr) if rec.red_avg_mmr is not None else "--"
        b_cov = f"({rec.blue_scored_count}/{len(rec.team_100)})" if rec.team_100 else ""
        r_cov = f"({rec.red_scored_count}/{len(rec.team_200)})" if rec.team_200 else ""

        diff_txt = ""
        if rec.blue_avg_mmr is not None and rec.red_avg_mmr is not None:
            d = rec.blue_avg_mmr - rec.red_avg_mmr
            diff_txt = f"<span style='color:{t['fg_secondary']}; font-weight:normal;'> ({'+' if d >= 0 else ''}{d})</span>"

        mode_short = rec.mode_label.replace("海克斯大乱斗", "海斗")
        b_pm = self._summarize_detail_parties(rec.team_100)
        r_pm = self._summarize_detail_parties(rec.team_200)
        pm_bits = []
        if b_pm:
            pm_bits.append(f"<span style='color:{t['fg_blue']};'>蓝:{b_pm}</span>")
        if r_pm:
            pm_bits.append(f"<span style='color:{t['fg_red']};'>红:{r_pm}</span>")
        pm_html = (
            f"<span style='color:{t['fg_muted']};'>  &nbsp;|&nbsp;  </span>"
            + f"<span style='color:{t['fg_muted']};'> · </span>".join(pm_bits)
            if pm_bits else ""
        )

        self.lbl_team_avg.setText(
            f"<span style='color:{t['fg_blue']}; font-size:10.6pt;'>蓝 {b_avg_txt}</span>"
            f"<span style='color:{t['fg_secondary']}; font-weight:normal;'> {b_cov}</span>"
            f"<span style='color:{t['fg_muted']};'> &nbsp;vs&nbsp; </span>"
            f"<span style='color:{t['fg_red']}; font-size:10.6pt;'>红 {r_avg_txt}</span>"
            f"<span style='color:{t['fg_secondary']}; font-weight:normal;'> {r_cov}</span>{diff_txt}"
            f"<span style='color:{t['fg_muted']};'>  &nbsp;|&nbsp;  </span>"
            f"<span style='color:{win_col};'>{win_side_txt}</span>"
            f"<span style='color:{t['fg_secondary']}; font-weight:normal;'> · {mode_short} · {rec.duration_str}</span>"
            f"{pm_html}"
        )

        self.detail_table.clearContents()
        self.detail_table.setRowCount(len(all_rows))
        bold_font = QFont("Microsoft YaHei UI", 9, QFont.Bold)
        mmr_font = QFont("Microsoft YaHei UI", 10, QFont.Bold)

        # 按当前主题适配红蓝方与本人高亮配色
        bg_blue = QColor(*t["tbl_blue_bg"])
        bg_red = QColor(*t["tbl_red_bg"])
        bg_self_blue = QColor(*t["tbl_self_blue_bg"])
        bg_self_red = QColor(*t["tbl_self_red_bg"])

        col_blue_txt = QColor(t["fg_blue"])
        col_red_txt = QColor(t["fg_red"])
        col_main = QColor(t["fg_primary"])
        col_muted = QColor(t["fg_secondary"])
        col_weak = QColor(t["fg_muted"])
        col_gold = QColor(t["fg_gold"])

        for r_i, p in enumerate(all_rows):
            self.detail_table.setRowHeight(r_i, 45)
            is_blue = (p.team_id == 100)
            if p.is_target:
                row_bg = bg_self_blue if is_blue else bg_self_red
            else:
                row_bg = bg_blue if is_blue else bg_red

            side_txt = "蓝" if is_blue else "红"
            res_txt = f"{side_txt}·{'胜' if p.win else '负'}"
            c0 = QTableWidgetItem(res_txt)
            c0.setTextAlignment(Qt.AlignCenter)
            c0.setForeground(QBrush(col_blue_txt if is_blue else col_red_txt))
            if p.win:
                c0.setFont(bold_font)

            # 第 1 列：召唤师名 + 双方开黑车队分组胶囊（队一 / 队二），同时保留 UserRole 支持双击查分
            p_grp = int(getattr(p, "party_group_id", 0) or 0)
            p_lbl = str(getattr(p, "party_label", "") or "")
            p_sz = int(getattr(p, "party_size", 1) or 1)
            c1 = QTableWidgetItem("")
            c1.setData(Qt.UserRole, (p.puuid, p.display_name))
            tip_party = f"\n同阵营开黑：{p_lbl} ({p_sz}人)" if (p_grp > 0 and p_lbl) else "\n本局单排"
            c1.setToolTip(f"双击查询 {p.display_name}{tip_party}")

            name_cell = QWidget()
            name_cell.setStyleSheet("background: transparent;")
            name_cell.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            nl = QHBoxLayout(name_cell)
            nl.setContentsMargins(6, 2, 4, 2)
            nl.setSpacing(5)

            if p.is_target:
                me_tag = QLabel("我")
                me_tag.setStyleSheet(
                    f"background: {t['tbl_me_bg']}; color: {t['tbl_me_fg']}; "
                    f"border: 1px solid {t['tbl_me_bdr']}; border-radius: 4px; "
                    f"padding: 0px 3px; font-size: 7.8pt; font-weight: bold;"
                )
                nl.addWidget(me_tag)

            nm_lbl = QLabel(p.display_name)
            nm_lbl.setMinimumWidth(0)
            nm_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 9pt; "
                f"font-weight: {'bold' if p.is_target else 'normal'}; "
                f"color: {t['fg_gold'] if p.is_target else t['fg_primary']};"
            )
            nl.addWidget(nm_lbl, 1)

            if p_grp > 0 and p_lbl:
                dp = t["detail_party"]
                p_bg, p_fg, p_bdr = dp.get(p_grp, dp[1])
                pm_pill = QLabel(p_lbl)
                pm_pill.setStyleSheet(
                    f"background: {p_bg}; color: {p_fg}; border: 1px solid {p_bdr}; "
                    f"border-radius: 4px; padding: 0px 5px; font-size: 7.8pt; font-weight: bold;"
                )
                nl.addWidget(pm_pill)

            # 第 2 列：真实英雄头像 + 英雄名
            c2 = QTableWidgetItem("")
            hero_cell = QWidget()
            hero_cell.setStyleSheet("background: transparent;")
            hl = QHBoxLayout(hero_cell)
            hl.setContentsMargins(6, 2, 4, 2)
            hl.setSpacing(6)
            hl.addWidget(
                AsyncIconLabel(
                    self.assets, "champion", p.hero_id, size=28, radius=5,
                    fallback_text=p.hero_name, tooltip=p.hero_name,
                    border_color=t["tbl_blue_icon_bdr"] if is_blue else t["tbl_red_icon_bdr"],
                )
            )
            h_lbl = QLabel(p.hero_name)
            h_lbl.setStyleSheet(
                f"background: transparent; border: none; font-size: 9pt; "
                f"font-weight: {'bold' if p.is_target else 'normal'}; color: {t['fg_primary']};"
            )
            hl.addWidget(h_lbl, 1)

            # 第 3 列：醒目分级海斗分（加粗大字 + 段位色彩分层 + 低样本静态快照浅标区分）
            if p.estimated_mmr is not None and p.has_direct_anchor:
                if p.is_low_sample:
                    c3 = QTableWidgetItem(f"{p.estimated_mmr} ·少")
                    c3.setTextAlignment(Qt.AlignCenter)
                    c3.setFont(bold_font)
                    c3.setForeground(QBrush(col_muted))
                    c3.setToolTip(
                        f"离线静态快照仅采到 {p.snapshot_games} 场（小样本，若开黑可能未拆开）。\n"
                        f"双击该玩家或点击右上角「重算本局」拉取 40 场深度联立反解。"
                    )
                else:
                    c3 = QTableWidgetItem(str(p.estimated_mmr))
                    c3.setTextAlignment(Qt.AlignCenter)
                    c3.setFont(mmr_font)
                    if p.estimated_mmr >= 2600:
                        c3.setForeground(QBrush(col_gold))
                    elif p.estimated_mmr >= 2000:
                        c3.setForeground(QBrush(col_blue_txt))
                    else:
                        c3.setForeground(QBrush(col_main))
                    g_hint = f"（{p.snapshot_games}场）" if p.snapshot_games > 0 else ""
                    c3.setToolTip(f"已锁定正式分{g_hint}：未打新对局前在任何视图中保持不变")
            elif p.estimated_mmr is not None:
                c3 = QTableWidgetItem(f"~{p.estimated_mmr}")
                c3.setTextAlignment(Qt.AlignCenter)
                c3.setFont(bold_font)
                c3.setForeground(QBrush(col_muted))
                c3.setToolTip("初估或历史参考分，双击查询可深查")
            else:
                c3 = QTableWidgetItem("暂无")
                c3.setTextAlignment(Qt.AlignCenter)
                c3.setForeground(QBrush(col_weak))

            # 第 4 列：K/D/A + 参团率 KP%
            c4 = QTableWidgetItem("")
            kda_cell = QWidget()
            kda_cell.setStyleSheet("background: transparent;")
            kl = QVBoxLayout(kda_cell)
            kl.setContentsMargins(4, 3, 4, 3)
            kl.setSpacing(1)
            k_top = QLabel(f"{p.kills} / {p.deaths} / {p.assists}")
            k_top.setAlignment(Qt.AlignCenter)
            k_top.setStyleSheet(f"background: transparent; border: none; font-size: 9.3pt; font-weight: bold; color: {t['fg_primary']};")
            kp_pct = int(round(p.kill_participation * 100))
            kp_col = t["fg_gold"] if kp_pct >= 70 else t["fg_secondary"]
            kp_sub = QLabel(f"参团 {kp_pct}% · {p.kda_ratio:.1f}")
            kp_sub.setAlignment(Qt.AlignCenter)
            kp_sub.setStyleSheet(f"background: transparent; border: none; font-size: 8.1pt; color: {kp_col};")
            kl.addWidget(k_top)
            kl.addWidget(kp_sub)

            dmg_txt = f"{p.damage:,}\n({p.damage_share:.0%})" if p.damage_share > 0 else f"{p.damage:,}"
            c5 = QTableWidgetItem(dmg_txt)
            c5.setTextAlignment(Qt.AlignCenter)
            c5.setForeground(QBrush(col_main if p.damage_share >= 0.28 else col_muted))

            # 第 6 列：醒目圆角评分徽章
            c6 = QTableWidgetItem("")
            score_cell = QWidget()
            score_cell.setStyleSheet("background: transparent;")
            sl = QHBoxLayout(score_cell)
            sl.setContentsMargins(4, 0, 4, 0)
            sl.setAlignment(Qt.AlignCenter)
            if p.hex_score >= 78:
                s_bg, s_fg = t["tbl_score_hi"]
            elif p.hex_score >= 65:
                s_bg, s_fg = t["tbl_score_mid"]
            else:
                s_bg, s_fg = t["tbl_score_lo"]
            sc_pill = QLabel(f"{p.hex_score:.0f}")
            sc_pill.setAlignment(Qt.AlignCenter)
            sc_pill.setFixedWidth(34)
            sc_pill.setStyleSheet(
                f"background: {s_bg}; color: {s_fg}; border: none; border-radius: 5px; "
                f"padding: 2px 0px; font-size: 9.2pt; font-weight: bold;"
            )
            sl.addWidget(sc_pill)

            # 第 7 列：海克斯符文真实图标 + 6 格装备真实图标
            c7 = QTableWidgetItem("")
            build_cell = QWidget()
            build_cell.setStyleSheet("background: transparent;")
            bl = QHBoxLayout(build_cell)
            bl.setContentsMargins(6, 2, 6, 2)
            bl.setSpacing(4)

            if p.augment_ids or p.augments:
                for idx_a, aname in enumerate(p.augments[:6]):
                    aid = p.augment_ids[idx_a] if idx_a < len(p.augment_ids) else ""
                    aug_info = self.store.augments_by_name.get(aname)
                    rbdr = {"棱彩": "#B784F2", "黄金": "#C9AD72", "白银": "#94A3B8"}.get(
                        aug_info.rarity if aug_info else "", t["tbl_item_bdr"]
                    )
                    bl.addWidget(
                        AsyncIconLabel(
                            self.assets, "augment", aid, size=24, radius=4,
                            fallback_text=aname, aug_name=aname,
                            tooltip=f"海克斯：{aname}", border_color=rbdr,
                        )
                    )
            if (p.augment_ids or p.augments) and (p.item_ids or p.items):
                sep = QFrame()
                sep.setFixedSize(1, 20)
                sep.setStyleSheet(f"background: {t['tbl_sep']}; border: none;")
                bl.addWidget(sep)
            if p.item_ids or p.items:
                for idx_i, iname in enumerate(p.items[:6]):
                    iid = p.item_ids[idx_i] if idx_i < len(p.item_ids) else ""
                    bl.addWidget(
                        AsyncIconLabel(
                            self.assets, "item", iid, size=24, radius=3,
                            fallback_text=iname, tooltip=f"装备：{iname}",
                            border_color=t["tbl_item_bdr"],
                        )
                    )
            if not p.augments and not p.items:
                dash = QLabel("-")
                dash.setStyleSheet(f"background: transparent; color: {t['fg_muted']}; border: none;")
                bl.addWidget(dash)
            bl.addStretch(1)

            cells = [c0, c1, c2, c3, c4, c5, c6, c7]
            for col_i, cell in enumerate(cells):
                cell.setBackground(QBrush(row_bg))
                if p.is_target and col_i in (0, 1):
                    cell.setFont(bold_font)
                self.detail_table.setItem(r_i, col_i, cell)

            self.detail_table.setCellWidget(r_i, 1, name_cell)
            self.detail_table.setCellWidget(r_i, 2, hero_cell)
            self.detail_table.setCellWidget(r_i, 4, kda_cell)
            self.detail_table.setCellWidget(r_i, 6, score_cell)
            self.detail_table.setCellWidget(r_i, 7, build_cell)

    def _on_table_player_double_clicked(self, row: int, _col: int) -> None:
        item = self.detail_table.item(row, 1)
        if not item:
            return
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and len(data) == 2:
            puuid, disp_name = data
            if puuid or disp_name:
                self.trigger_profile_query(disp_name, puuid=puuid, force_refresh=False)

    # ---------------- LCU 实时状态联动 ----------------
    def _on_lcu_snapshot(self, snap: GameSessionSnapshot) -> None:
        self.latest_snap = snap
        if not snap.connected:
            self.lcu_status_lbl.setText("未连接客户端")
            self.lcu_status_lbl.setStyleSheet(f"font-size: 9.4pt; color: {self._theme['fg_secondary']}; background: transparent;")
            if self.champ_select_overlay.isVisible():
                self.champ_select_overlay.hide()
            return

        # 启动首次连上客户端后，后台自动静默检查并同步游戏版本与英雄/装备/海克斯资产
        if not self._auto_synced_version:
            self._trigger_auto_version_sync()

        if not self._auto_loaded_self and snap.my_puuid:
            self._auto_loaded_self = True
            self.trigger_profile_query(snap.my_name, puuid=snap.my_puuid, force_refresh=False)

        if snap.game_id and snap.game_id != self._active_game_id:
            self._active_game_id = snap.game_id
            self._dismissed_offer_names.clear()
            if self.picked_augments:
                self._clear_picked_augments()

        my_h = self.store.resolve_hero(snap.my_champion_id) or self.store.resolve_hero(snap.my_champion_name)
        if my_h:
            self.current_my_hero = my_h

        if snap.enemies:
            real_enemies = [
                eh for ep in snap.enemies
                if (eh := (self.store.resolve_hero(ep.champion_id) or self.store.resolve_hero(ep.champion_name)))
            ]
            if real_enemies:
                self.current_enemies = real_enemies

        if snap.phase == "ChampSelect":
            if self.roster_overlay.isVisible():
                self.roster_overlay.hide()
            if self.sw_champ.enabled:
                self.champ_select_overlay.update_champ_select(snap, self.ally_mmr_cache)
        else:
            if self.champ_select_overlay.isVisible():
                self.champ_select_overlay.hide()
            if snap.phase in ("Lobby", "Matchmaking") and self.roster_overlay.isVisible():
                self.roster_overlay.hide()

        phase_cn = _PHASE_CN_MAP.get(snap.phase, snap.phase)
        h_txt = (
            f" · {self.current_my_hero.name} ({self.current_my_hero.tier_grade} {self.current_my_hero.win_rate:.1%})"
            if self.current_my_hero
            else ""
        )
        self.lcu_status_lbl.setText(
            f"{snap.my_name or '已连接'} · {phase_cn}{h_txt}"
        )
        self.lcu_status_lbl.setStyleSheet(f"font-size: 9.4pt; color: {self._theme['fg_primary']}; background: transparent;")

    def _on_mmr_report(self, report: MatchMmrReport) -> None:
        self.latest_mmr_report = report
        for ap in report.allies:
            if ap.estimated_mmr is not None:
                self.ally_mmr_cache[ap.display_name] = ap.estimated_mmr
        if self.latest_snap and self.latest_snap.phase == "ChampSelect" and self.sw_champ.enabled:
            self.champ_select_overlay.update_champ_select(self.latest_snap, self.ally_mmr_cache)

        self.roster_overlay.update_report(report)
        self._refresh_roster_next_items(query_live=bool(report.enemies))
        if self.sw_roster.enabled and report.enemies:
            self.roster_overlay.show_topmost()

    def toggle_roster_overlay(self) -> None:
        """无论主界面自动弹出开关是否关闭，F8 均可随时在局内强制置顶唤出/隐藏隐藏分面板（并实时刷新下一步出装）"""
        now = time.monotonic()
        if (now - self._last_f8_ts) < 0.35:
            return
        self._last_f8_ts = now
        if self.roster_overlay.isVisible():
            self.roster_overlay.hide()
        else:
            self._refresh_roster_next_items(query_live=True)
            self.roster_overlay._position_left_hud()
            self.roster_overlay.show_topmost()

    def _on_augment_closed_by_user(self) -> None:
        """用户点击选牌面板 × 关闭：记录当前轮次卡面，避免每秒 OCR 自动弹回"""
        self._dismissed_offer_names = {x for x in self._active_offer_names if x and x != "未识别"}
        self._pending_clicked_slot = None

    def _auto_ocr_tick(self) -> None:
        if not self.sw_ocr.enabled:
            return
        res = self.ocr.capture_and_scan_game(allow_fullscreen_fallback=False)
        if res is None:
            return
        if res.is_offer_screen:
            self._miss_streak = 0
            names = [s.matched_name or "" for s in res.slots]
            new_set = {x for x in names if x}
            if self._dismissed_offer_names and len(self._dismissed_offer_names & new_set) >= 2:
                return
            sig = "|".join(names)
            if sig != self._last_ocr_sig:
                # 区分单卡刷新 (Reroll) 与选牌：3 卡剩 2 张同、4 卡剩 3 张同即为单卡刷新
                prev_set = {x for x in self._active_offer_names if x and x != "未识别"}
                overlap = len(prev_set & new_set)
                reroll_thr = max(2, len(new_set) - 1)
                if overlap >= reroll_thr:
                    # 明确属于单卡刷新，清空待确认点击槽位防误记
                    self._pending_clicked_slot = None
                self._dismissed_offer_names.clear()
                self._last_ocr_sig = sig
                self._pending_clicked_slot = None
                self._present_scan_result(res)
        else:
            self._miss_streak += 1
            if self._miss_streak == 2:
                if self.augment_overlay.isVisible():
                    if self._pending_clicked_slot is not None and 0 <= self._pending_clicked_slot < len(self._active_offer_names):
                        picked_name = self._active_offer_names[self._pending_clicked_slot]
                        self._add_picked_augment(picked_name)
                    self.augment_overlay.hide()
                self._pending_clicked_slot = None
                self._last_ocr_sig = ""
                self._dismissed_offer_names.clear()

    def manual_ocr_scan(self) -> None:
        self._dismissed_offer_names.clear()
        res = self.ocr.capture_and_scan_game(allow_fullscreen_fallback=True)
        if res and res.is_offer_screen:
            self._present_scan_result(res)

    def _present_scan_result(self, res: AugmentScanResult) -> None:
        cand_names = [s.matched_name or (s.raw_text or "未识别") for s in res.slots]
        self._active_offer_names = list(cand_names)
        self._last_offer_phys_rect = res.window_rect
        # 官方只读 2999 实时读取等级/装备/面板，精确判断轮次与识别特殊流派（非局内自动返回 None）
        live_state = None
        try:
            live_state = self.lcu.get_live_active_player_state(item_prices=self.store.item_prices)
        except Exception:
            live_state = None
        if live_state is not None:
            stage = live_state.stage_from_level()
        else:
            stage = min(4, len(self.picked_augments) + 1)
        evals = self.reco.evaluate_cards(
            cand_names,
            my_hero=self.current_my_hero,
            selected_augments=self.picked_augments,
            enemy_heroes=self.current_enemies,
            stage=stage,
            live_state=live_state,
        )
        dyn_rec_items = self.reco.recommend_items(
            self.current_my_hero,
            selected_augments=self.picked_augments,
            enemy_heroes=self.current_enemies,
            live_state=live_state,
            limit=4,
        ) if self.current_my_hero else []
        self._refresh_roster_next_items(live_state=live_state, query_live=False)
        self.augment_overlay.update_evaluations(
            evals,
            my_hero=self.current_my_hero,
            picked_augments=self.picked_augments,
            stage=stage,
            ocr_ms=res.elapsed_ms,
            phys_win_rect=res.window_rect,
            live_level=(live_state.level if live_state is not None else None),
            rec_items=dyn_rec_items,
        )
        if self.roster_overlay.isVisible() and not self.roster_overlay._user_dragged:
            self.roster_overlay._position_left_hud(res.window_rect)
            # 最终硬兜底：若极小分辨率下纵轴仍擦边，将隐藏分面板顺移至选牌面板下缘 + 8px
            a_geo = self.augment_overlay.frameGeometry()
            r_geo = self.roster_overlay.frameGeometry()
            if r_geo.intersects(a_geo):
                self.roster_overlay.move(r_geo.x(), a_geo.bottom() + 8)
