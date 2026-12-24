# -*- coding: utf-8 -*-
"""
主界面双主题视觉系统 (ui_themes.py)
- tech_dark  : 星耀科技（默认深色科技感，星夜深蓝黑 + 海克斯冰青蓝 + 暖金点缀）
- soft_light : 奶霜晴空（浅色可爱但不花哨，柔云暖白 + 温润大圆角 + 晴空蓝/樱桃粉轻点缀）
- 统一重绘现代细长无箭头胶囊滚动条 (QScrollBar)、分割线 (QSplitter) 与全部主界面卡片/表格/弹窗。
- 游戏内 3 个局内 HUD 浮窗保持独立高对比深墨底色，避免叠在暗色游戏画面上刺眼。
"""
from __future__ import annotations

import json
import os
from typing import Dict, Tuple

from data_loader import LOCAL_UPDATES_DIR


UI_PREFS_FILE = os.path.join(LOCAL_UPDATES_DIR, "ui_prefs.json")

THEMES: Dict[str, dict] = {
    "tech_dark": {
        "id": "tech_dark",
        "label": "科技深",
        "switch_btn_text": "浅色奶霜",
        "switch_btn_tip": "切换至「浅色可爱 · 奶霜晴空」主题",
        "is_dark": True,
        "radius_panel": 10,
        "radius_card": 8,
        "radius_btn": 6,
        # 基底与面板
        "bg_window": "#0B1018",
        "bg_panel": "#111827",
        "bg_panel_border": "#1F2C40",
        "bg_metric": "#151F30",
        "bg_metric_border": "#24344D",
        "bg_input": "#0E1522",
        "bg_input_border": "#263752",
        "bg_input_focus": "#38BDF8",
        "bg_list": "#0E1522",
        "bg_list_border": "#1E2B40",
        "bg_list_sel": "rgba(56, 189, 248, 42)",
        "bg_list_hover": "rgba(255, 255, 255, 10)",
        "bg_table": "#0F1724",
        "bg_table_header": "#151F30",
        "bg_table_header_border": "#24344D",
        "bg_table_sel": "rgba(56, 189, 248, 46)",
        # 文字层级
        "fg_primary": "#F1F5F9",
        "fg_secondary": "#94A3B8",
        "fg_muted": "#64748B",
        "fg_gold": "#F5C96B",
        "fg_blue": "#7CC4FF",
        "fg_red": "#FB8094",
        "fg_win": "#34D399",
        "fg_loss": "#FB7185",
        # 按钮与徽章
        "btn_pri_bg": "#1D6FB8",
        "btn_pri_hover": "#2684D6",
        "btn_pri_fg": "#F8FAFC",
        "btn_sec_bg": "#182334",
        "btn_sec_hover": "#213047",
        "btn_sec_border": "#2A3C57",
        "btn_sec_fg": "#DCE6F2",
        "btn_dis_bg": "#131B29",
        "btn_dis_fg": "#52627A",
        "badge_ver_bg": "rgba(56, 189, 248, 30)",
        "badge_ver_fg": "#7DD3FC",
        "badge_ver_border": "rgba(56, 189, 248, 105)",
        "badge_theme_bg": "rgba(245, 201, 107, 26)",
        "badge_theme_fg": "#FDE68A",
        "badge_theme_border": "rgba(245, 201, 107, 100)",
        "badge_theme_hover": "rgba(245, 201, 107, 46)",
        "badge_neutral_bg": "#1E2A3D",
        "badge_neutral_fg": "#94A3B8",
        # 功能开关卡
        "sw_on_bg": "#121C2D",
        "sw_on_border": "#2A5480",
        "sw_on_btn_bg": "#1D6FB8",
        "sw_on_btn_hover": "#2684D6",
        "sw_on_btn_fg": "#F8FAFC",
        "sw_off_bg": "#101724",
        "sw_off_border": "#1F2B3E",
        "sw_off_btn_bg": "#1B2536",
        "sw_off_btn_hover": "#253349",
        "sw_off_btn_fg": "#8B9BB0",
        # 日更按钮开态
        "daily_on_bg": "#153252",
        "daily_on_hover": "#1D426B",
        "daily_on_border": "#3375B8",
        "daily_on_fg": "#DCEEFF",
        # 滚动条 & 分割线
        "scroll_handle": "rgba(148, 163, 184, 72)",
        "scroll_handle_hover": "rgba(56, 189, 248, 165)",
        "splitter_handle": "rgba(56, 189, 248, 22)",
        "splitter_hover": "rgba(56, 189, 248, 110)",
        # 主海斗分卡分段配色: (accent, bg, border, badge_bg, badge_fg, val_fg)
        "mmr_wait": ("#38BDF8", "#131F32", "#243E5E", "rgba(56, 189, 248, 30)", "#7DD3FC", "#F8FAFC"),
        "mmr_hist": ("#D4B26A", "#1E1B16", "#4A3F2B", "rgba(212, 178, 106, 36)", "#F3D99B", "#F3D99B"),
        "mmr_top":  ("#F5C96B", "#1F1C15", "#544628", "rgba(245, 201, 107, 42)", "#FDE68A", "#FDE68A"),
        "mmr_high": ("#38BDF8", "#122135", "#25496E", "rgba(56, 189, 248, 36)", "#7DD3FC", "#F8FAFC"),
        "mmr_mid":  ("#34D399", "#11221F", "#234940", "rgba(52, 211, 153, 34)", "#6EE7B7", "#F1F5F9"),
        "mmr_none": ("#64748B", "#151F30", "#24344D", "#1E2A3D", "#94A3B8", "#94A3B8"),
        # 置信度胶囊: (bg, fg)
        "conf_high": ("rgba(52, 211, 153, 34)", "#6EE7B7"),
        "conf_hist": ("rgba(212, 178, 106, 36)", "#F3D99B"),
        "conf_mid":  ("rgba(56, 189, 248, 34)", "#7DD3FC"),
        "conf_low":  ("#1E2A3D", "#94A3B8"),
        # 左侧战绩卡片
        "mc_win_bar": "#34D399",
        "mc_win_bg": "rgba(18, 46, 40, 145)",
        "mc_win_badge_bg": "rgba(52, 211, 153, 42)",
        "mc_win_badge_fg": "#6EE7B7",
        "mc_loss_bar": "#FB7185",
        "mc_loss_bg": "rgba(48, 22, 32, 145)",
        "mc_loss_badge_bg": "rgba(251, 113, 133, 42)",
        "mc_loss_badge_fg": "#FDA4AF",
        "mc_border": "#223149",
        "mc_kda_fg": "#F5C96B",
        "mc_mvp_bg": "rgba(245, 201, 107, 44)",
        "mc_mvp_fg": "#FDE68A",
        "mc_mvp_bdr": "rgba(245, 201, 107, 115)",
        "mc_score_bg": "rgba(255, 255, 255, 12)",
        # 右侧单场详情表行底色 (r, g, b)
        "tbl_blue_bg": (18, 35, 56),
        "tbl_red_bg": (44, 22, 33),
        "tbl_self_blue_bg": (34, 52, 68),
        "tbl_self_red_bg": (62, 38, 36),
        "tbl_blue_icon_bdr": "#3B7BC2",
        "tbl_red_icon_bdr": "#B54D62",
        "tbl_me_bg": "rgba(245, 201, 107, 46)",
        "tbl_me_fg": "#FDE68A",
        "tbl_me_bdr": "rgba(245, 201, 107, 135)",
        "tbl_sep": "#2A3B54",
        "tbl_item_bdr": "#2D3D56",
        "tbl_score_hi": ("rgba(245, 201, 107, 42)", "#FDE68A"),
        "tbl_score_mid": ("rgba(56, 189, 248, 32)", "#7DD3FC"),
        "tbl_score_lo": ("rgba(148, 163, 184, 22)", "#94A3B8"),
        # 左侧组队段胶囊: size -> (text, bg, fg, bdr)
        "party_size": {
            1: ("单排", "rgba(148, 163, 184, 18)", "#94A3B8", "rgba(148, 163, 184, 48)"),
            2: ("双排", "rgba(56, 189, 248, 34)", "#7DD3FC", "rgba(56, 189, 248, 125)"),
            3: ("三排", "rgba(245, 201, 107, 38)", "#FDE68A", "rgba(245, 201, 107, 140)"),
            4: ("四排", "rgba(192, 132, 252, 40)", "#E9D5FF", "rgba(192, 132, 252, 145)"),
            5: ("五排", "rgba(244, 114, 182, 40)", "#FBCFE8", "rgba(244, 114, 182, 145)"),
        },
        # 右侧车队胶囊: group_id -> (bg, fg, bdr)
        "detail_party": {
            1: ("rgba(245, 201, 107, 40)", "#FDE68A", "rgba(245, 201, 107, 150)"),
            2: ("rgba(192, 132, 252, 40)", "#E9D5FF", "rgba(192, 132, 252, 150)"),
        },
    },
    "soft_light": {
        "id": "soft_light",
        "label": "晴空浅",
        "switch_btn_text": "深色科技",
        "switch_btn_tip": "切换至「深色科技 · 星耀蓝」主题",
        "is_dark": False,
        "radius_panel": 12,
        "radius_card": 10,
        "radius_btn": 8,
        # 基底与面板（柔和云朵奶霜白 + 极细浅蓝灰描边，不刺眼不花哨）
        "bg_window": "#F4F6FB",
        "bg_panel": "#FFFFFF",
        "bg_panel_border": "#E3E9F4",
        "bg_metric": "#F9FAFE",
        "bg_metric_border": "#E5EBF5",
        "bg_input": "#F7F9FD",
        "bg_input_border": "#D6E0F0",
        "bg_input_focus": "#60A5FA",
        "bg_list": "#FAFBFF",
        "bg_list_border": "#E3E9F4",
        "bg_list_sel": "rgba(96, 165, 250, 40)",
        "bg_list_hover": "rgba(96, 165, 250, 18)",
        "bg_table": "#FFFFFF",
        "bg_table_header": "#F2F5FB",
        "bg_table_header_border": "#E2E8F3",
        "bg_table_sel": "rgba(96, 165, 250, 42)",
        # 文字层级（深炭墨字保证高可读性）
        "fg_primary": "#1E293B",
        "fg_secondary": "#52637A",
        "fg_muted": "#8797AD",
        "fg_gold": "#C67A12",
        "fg_blue": "#2B74D6",
        "fg_red": "#D64560",
        "fg_win": "#129362",
        "fg_loss": "#D64560",
        # 按钮与徽章
        "btn_pri_bg": "#5A9AF8",
        "btn_pri_hover": "#4689EE",
        "btn_pri_fg": "#FFFFFF",
        "btn_sec_bg": "#F2F6FC",
        "btn_sec_hover": "#E6EFFB",
        "btn_sec_border": "#D7E2F2",
        "btn_sec_fg": "#33455E",
        "btn_dis_bg": "#F1F4F9",
        "btn_dis_fg": "#A3B1C6",
        "badge_ver_bg": "#EBF4FF",
        "badge_ver_fg": "#2E74D4",
        "badge_ver_border": "#BFDBFE",
        "badge_theme_bg": "#FFF1F5",
        "badge_theme_fg": "#C94B76",
        "badge_theme_border": "#FBCFE8",
        "badge_theme_hover": "#FFE4EE",
        "badge_neutral_bg": "#EEF2F8",
        "badge_neutral_fg": "#64748B",
        # 功能开关卡（圆润柔和蓝白）
        "sw_on_bg": "#FFFFFF",
        "sw_on_border": "#BDD7FC",
        "sw_on_btn_bg": "#5A9AF8",
        "sw_on_btn_hover": "#4689EE",
        "sw_on_btn_fg": "#FFFFFF",
        "sw_off_bg": "#F8FAFD",
        "sw_off_border": "#E3E9F4",
        "sw_off_btn_bg": "#E9EEF6",
        "sw_off_btn_hover": "#DCE4F0",
        "sw_off_btn_fg": "#64748B",
        # 日更按钮开态
        "daily_on_bg": "#EBF4FF",
        "daily_on_hover": "#DCEBFF",
        "daily_on_border": "#93C5FD",
        "daily_on_fg": "#2466C2",
        # 滚动条 & 分割线（淡奶蓝细长悬浮胶囊）
        "scroll_handle": "rgba(148, 163, 184, 105)",
        "scroll_handle_hover": "rgba(90, 154, 248, 190)",
        "splitter_handle": "rgba(148, 163, 184, 48)",
        "splitter_hover": "rgba(90, 154, 248, 145)",
        # 主海斗分卡分段配色: (accent, bg, border, badge_bg, badge_fg, val_fg)
        "mmr_wait": ("#60A5FA", "#F2F8FF", "#CDE3FE", "#E0EEFF", "#2B74D6", "#1E293B"),
        "mmr_hist": ("#E0A243", "#FFFBF2", "#F5DFB5", "#FEF3C7", "#B4690E", "#B4690E"),
        "mmr_top":  ("#E5A336", "#FFFBEB", "#F5DC9F", "#FEF3C7", "#B4690E", "#B4690E"),
        "mmr_high": ("#5A9AF8", "#F0F7FF", "#C4DDFE", "#DBEAFE", "#2364C2", "#1D4ED8"),
        "mmr_mid":  ("#34B88A", "#F0FDF7", "#BCEAD5", "#D1FAE5", "#0F7A52", "#1E293B"),
        "mmr_none": ("#94A3B8", "#F8FAFC", "#E2E8F0", "#EEF2F7", "#64748B", "#64748B"),
        # 置信度胶囊: (bg, fg)
        "conf_high": ("#DCFCE7", "#15803D"),
        "conf_hist": ("#FEF3C7", "#B4690E"),
        "conf_mid":  ("#DBEAFE", "#1D65C1"),
        "conf_low":  ("#EEF2F7", "#64748B"),
        # 左侧战绩卡片（极柔薄荷绿 / 淡樱花粉，清晰耐看）
        "mc_win_bar": "#34C38F",
        "mc_win_bg": "#F1FCF7",
        "mc_win_badge_bg": "#D1FAE5",
        "mc_win_badge_fg": "#0F7A52",
        "mc_loss_bar": "#F2798F",
        "mc_loss_bg": "#FFF4F6",
        "mc_loss_badge_bg": "#FFE4E9",
        "mc_loss_badge_fg": "#C93B57",
        "mc_border": "#E5EBF5",
        "mc_kda_fg": "#C27512",
        "mc_mvp_bg": "#FEF3C7",
        "mc_mvp_fg": "#B4690E",
        "mc_mvp_bdr": "#F5D08A",
        "mc_score_bg": "rgba(30, 41, 59, 14)",
        # 右侧单场详情表行底色 (r, g, b)
        "tbl_blue_bg": (239, 246, 255),
        "tbl_red_bg": (255, 241, 244),
        "tbl_self_blue_bg": (254, 248, 226),
        "tbl_self_red_bg": (254, 241, 224),
        "tbl_blue_icon_bdr": "#60A5FA",
        "tbl_red_icon_bdr": "#F48FA2",
        "tbl_me_bg": "#FEF3C7",
        "tbl_me_fg": "#B4690E",
        "tbl_me_bdr": "#F3CB7A",
        "tbl_sep": "#D5DFEE",
        "tbl_item_bdr": "#CBD7E9",
        "tbl_score_hi": ("#FEF3C7", "#B4690E"),
        "tbl_score_mid": ("#DBEAFE", "#2364C2"),
        "tbl_score_lo": ("#EDF2F7", "#64748B"),
        # 左侧组队段胶囊: size -> (text, bg, fg, bdr)
        "party_size": {
            1: ("单排", "#EFF3F9", "#74859C", "#DCE4F0"),
            2: ("双排", "#E0F0FF", "#2368C4", "#A9D1FC"),
            3: ("三排", "#FEF3C7", "#B4690E", "#F5CF7E"),
            4: ("四排", "#F3E8FF", "#7E3AF2", "#D8B4FE"),
            5: ("五排", "#FCE7F3", "#BE185D", "#F9A8D4"),
        },
        # 右侧车队胶囊: group_id -> (bg, fg, bdr)
        "detail_party": {
            1: ("#FEF3C7", "#B4690E", "#F3CB7A"),
            2: ("#F3E8FF", "#7E3AF2", "#D8B4FE"),
        },
    },
}


def get_theme(theme_id: str) -> dict:
    return THEMES.get(theme_id, THEMES["tech_dark"])


def load_saved_theme_id() -> str:
    try:
        if os.path.exists(UI_PREFS_FILE):
            with open(UI_PREFS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            tid = str(data.get("theme") or "").strip()
            if tid in THEMES:
                return tid
    except Exception:
        pass
    return "tech_dark"


def save_theme_id(theme_id: str) -> None:
    if theme_id not in THEMES:
        return
    try:
        os.makedirs(LOCAL_UPDATES_DIR, exist_ok=True)
        payload = {}
        if os.path.exists(UI_PREFS_FILE):
            try:
                with open(UI_PREFS_FILE, "r", encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict):
                    payload.update(old)
            except Exception:
                pass
        payload["theme"] = theme_id
        with open(UI_PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def build_scrollbar_qss(t: dict) -> str:
    """现代极细无箭头悬浮胶囊滚动条（彻底告别 Windows 原生粗滑条）"""
    return f"""
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 4px 1px 4px 1px;
        border: none;
    }}
    QScrollBar::handle:vertical {{
        background: {t['scroll_handle']};
        min-height: 32px;
        border-radius: 3px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {t['scroll_handle_hover']};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
        subcontrol-origin: margin;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 8px;
        margin: 1px 4px 1px 4px;
        border: none;
    }}
    QScrollBar::handle:horizontal {{
        background: {t['scroll_handle']};
        min-width: 32px;
        border-radius: 3px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: {t['scroll_handle_hover']};
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0px;
        subcontrol-origin: margin;
    }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: transparent;
    }}
    """


def build_main_window_qss(t: dict) -> str:
    """生成主界面完整主题 QSS（含面板、输入框、按钮、列表、表格、分割线与细长胶囊滑条）"""
    rp = t["radius_panel"]
    rc = t["radius_card"]
    rb = t["radius_btn"]
    return f"""
    QWidget {{
        background-color: {t['bg_window']};
        color: {t['fg_primary']};
        font-family: "Microsoft YaHei UI";
        font-size: 10pt;
    }}
    QFrame#Panel {{
        background-color: {t['bg_panel']};
        border: 1px solid {t['bg_panel_border']};
        border-radius: {rp}px;
    }}
    QFrame#MetricBox {{
        background-color: {t['bg_metric']};
        border: 1px solid {t['bg_metric_border']};
        border-radius: {rc}px;
    }}
    QFrame#TeamBanner {{
        background-color: {t['bg_panel']};
        border: 1px solid {t['bg_panel_border']};
        border-radius: {rc}px;
    }}
    QLineEdit {{
        background-color: {t['bg_input']};
        border: 1px solid {t['bg_input_border']};
        border-radius: {rb}px;
        padding: 7px 13px;
        font-size: 10pt;
        color: {t['fg_primary']};
    }}
    QLineEdit:focus {{
        border: 1.5px solid {t['bg_input_focus']};
    }}
    QPushButton#PrimaryBtn {{
        background-color: {t['btn_pri_bg']};
        color: {t['btn_pri_fg']};
        border: none;
        border-radius: {rb}px;
        padding: 7px 18px;
        font-weight: bold;
        font-size: 9.8pt;
    }}
    QPushButton#PrimaryBtn:hover {{
        background-color: {t['btn_pri_hover']};
    }}
    QPushButton#PrimaryBtn:disabled {{
        background-color: {t['btn_dis_bg']};
        color: {t['btn_dis_fg']};
    }}
    QPushButton#SecondaryBtn {{
        background-color: {t['btn_sec_bg']};
        color: {t['btn_sec_fg']};
        border: 1px solid {t['btn_sec_border']};
        border-radius: {rb}px;
        padding: 6px 14px;
        font-size: 9.4pt;
    }}
    QPushButton#SecondaryBtn:hover {{
        background-color: {t['btn_sec_hover']};
    }}
    QPushButton#SecondaryBtn:disabled {{
        background-color: {t['btn_dis_bg']};
        color: {t['btn_dis_fg']};
    }}
    QPushButton#CompactBtn {{
        background-color: {t['btn_sec_bg']};
        color: {t['btn_sec_fg']};
        border: 1px solid {t['btn_sec_border']};
        border-radius: {rb}px;
        padding: 4px 11px;
        font-size: 8.9pt;
    }}
    QPushButton#CompactBtn:hover {{
        background-color: {t['btn_sec_hover']};
    }}
    QPushButton#CompactBtn:disabled {{
        background-color: {t['btn_dis_bg']};
        color: {t['btn_dis_fg']};
    }}
    QListWidget {{
        background-color: {t['bg_list']};
        border: 1px solid {t['bg_list_border']};
        border-radius: {rp}px;
        outline: none;
        padding: 4px;
    }}
    QListWidget::item {{
        border: none;
        padding: 3px 2px;
        border-radius: {rc}px;
    }}
    QListWidget::item:selected {{
        background-color: {t['bg_list_sel']};
    }}
    QListWidget::item:hover:!selected {{
        background-color: {t['bg_list_hover']};
    }}
    QTableWidget {{
        background-color: {t['bg_table']};
        border: 1px solid {t['bg_list_border']};
        border-radius: {rp}px;
        gridline-color: transparent;
        outline: none;
        font-size: 9.3pt;
        color: {t['fg_primary']};
        selection-background-color: {t['bg_table_sel']};
    }}
    QHeaderView::section {{
        background-color: {t['bg_table_header']};
        color: {t['fg_secondary']};
        font-weight: bold;
        font-size: 8.9pt;
        border: none;
        border-bottom: 1px solid {t['bg_table_header_border']};
        padding: 8px 6px;
    }}
    QSplitter::handle {{
        background-color: {t['splitter_handle']};
        border-radius: 2px;
        margin: 14px 3px;
    }}
    QSplitter::handle:hover {{
        background-color: {t['splitter_hover']};
    }}
    QToolTip {{
        background-color: {t['bg_panel']};
        color: {t['fg_primary']};
        border: 1px solid {t['bg_panel_border']};
        border-radius: 6px;
        padding: 6px 8px;
        font-size: 9pt;
    }}
    {build_scrollbar_qss(t)}
    """


def build_dialog_qss(t: dict) -> str:
    rb = t["radius_btn"]
    return f"""
    QDialog {{
        background-color: {t['bg_window']};
        color: {t['fg_primary']};
        font-family: "Microsoft YaHei UI";
    }}
    QLabel {{
        color: {t['fg_primary']};
        font-size: 9.4pt;
        background: transparent;
    }}
    QCheckBox {{
        color: {t['fg_primary']};
        font-size: 9.5pt;
        spacing: 8px;
        background: transparent;
    }}
    QSpinBox, QPlainTextEdit {{
        background-color: {t['bg_input']};
        color: {t['fg_primary']};
        border: 1px solid {t['bg_input_border']};
        border-radius: {rb}px;
        padding: 6px 9px;
        font-size: 9.5pt;
    }}
    QPushButton {{
        background-color: {t['btn_sec_bg']};
        color: {t['btn_sec_fg']};
        border: 1px solid {t['btn_sec_border']};
        border-radius: {rb}px;
        padding: 6px 14px;
    }}
    QPushButton:hover {{
        background-color: {t['btn_sec_hover']};
    }}
    {build_scrollbar_qss(t)}
    """
