# -*- coding: utf-8 -*-
"""
屏幕海克斯三选一卡片截图与本地 ONNX OCR 识别器 (ocr_watcher.py)
- 纯外部非侵入式获取游戏客户区画面（无内存读取、无进程注入）
- 基于开源 PP-OCRv5_mobile_rec.onnx 执行毫秒级本地推理与封闭词表模糊纠偏
- 具备“至少命中 2 张高置信度海克斯卡”的防误触门控，正常作战画面绝不乱弹窗
"""
from __future__ import annotations

import difflib
import math
import os
import re
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageGrab, ImageOps
import win32gui

from data_loader import HexDataStore

_PIL_BILINEAR = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)


# 16:9 标准海克斯三选一卡片标题框归一化比例 (源自 1920x1080 / 2560x1440 / 3840x2160 实测锚点)
NORM_CARD_RECTS_16_9: List[Tuple[float, float, float, float]] = [
    (462 / 1920.0, 433 / 1080.0, 260 / 1920.0, 47 / 1080.0),   # 左卡标题
    (830 / 1920.0, 433 / 1080.0, 260 / 1920.0, 47 / 1080.0),   # 中卡标题
    (1199 / 1920.0, 433 / 1080.0, 260 / 1920.0, 47 / 1080.0),  # 右卡标题
]

# 16:9 「烬奇遇 / 四选一」4 张海克斯卡片标题框归一化比例（由实机 4 卡画面射影精测标定）
# 实机 4 卡与常规 3 卡同宽同距（步距 19.19% / 368.5px，外框宽 16.58% / 318px），
# 4 卡精确中心为 21.21% / 40.40% / 59.60% / 78.79% (407 / 776 / 1144 / 1513)；
# 标题白字位于 y=456..477，下方 12px (y=489+) 即为白底分类胶囊，故高度严控在 440..482 (加±4px pad=436..486) 绝不切入分类标签
NORM_CARD_RECTS_4_16_9: List[Tuple[float, float, float, float]] = [
    (271 / 1920.0, 440 / 1080.0, 272 / 1920.0, 42 / 1080.0),   # 卡 1 标题 (cx=407, 内框留白>20px)
    (640 / 1920.0, 440 / 1080.0, 272 / 1920.0, 42 / 1080.0),   # 卡 2 标题 (cx=776)
    (1008 / 1920.0, 440 / 1080.0, 272 / 1920.0, 42 / 1080.0),  # 卡 3 标题 (cx=1144)
    (1377 / 1920.0, 440 / 1080.0, 272 / 1920.0, 42 / 1080.0),  # 卡 4 标题 (cx=1513)
]

# 4 张卡紧凑缩放兜底模板（仅在 4 卡主模板部分命中或手动 F9 时启用，同样避开下方白底分类胶囊）
NORM_CARD_RECTS_4_COMPACT_16_9: List[Tuple[float, float, float, float]] = [
    (343 / 1920.0, 438 / 1080.0, 266 / 1920.0, 44 / 1080.0),
    (666 / 1920.0, 438 / 1080.0, 266 / 1920.0, 44 / 1080.0),
    (988 / 1920.0, 438 / 1080.0, 266 / 1920.0, 44 / 1080.0),
    (1311 / 1920.0, 438 / 1080.0, 266 / 1920.0, 44 / 1080.0),
]

_CLEAN_RE = re.compile(r"[\s·•:：!！?？\-—_,.，。'\"“”‘’()（）\[\]]+")
_PUNCT_UNIFY_TRANS = str.maketrans({
    ":": "：",
    "!": "！",
    "?": "？",
    ",": "，",
    "(": "（",
    ")": "）",
})


def _clean_text(s: str) -> str:
    return _CLEAN_RE.sub("", s).lower()


def _norm_exact_text(s: str) -> str:
    """保留构词标点（如 邦！ / ？？？），仅去空白并统一半角标点，供精确词典匹配优先命中。"""
    return re.sub(r"\s+", "", str(s or "")).translate(_PUNCT_UNIFY_TRANS).lower()


@dataclass
class SlotOcrResult:
    slot_index: int
    raw_text: str
    ocr_conf: float
    matched_name: Optional[str]
    match_score: float


@dataclass
class AugmentScanResult:
    is_offer_screen: bool
    slots: List[SlotOcrResult]
    elapsed_ms: float
    window_rect: Optional[Tuple[int, int, int, int]] = None
    card_count: int = 3


class LocalAugmentOcr:
    """本地 ONNX Runtime 海克斯卡片文字识别与匹配引擎"""

    def __init__(self, store: HexDataStore):
        self.store = store
        model_path = os.path.join(store.models_dir, "PP-OCRv5_mobile_rec.onnx")
        keys_path = os.path.join(store.models_dir, "PP-OCRv5_mobile_rec_keys.txt")
        if not os.path.exists(model_path):
            model_path = os.path.join(store.models_dir, "ch_PP-OCRv4_rec_int8.onnx")
            keys_path = os.path.join(store.models_dir, "ppocr_keys_v1.txt")

        with open(keys_path, "r", encoding="utf-8") as f:
            raw_keys = f.read().splitlines()
        # PaddleOCR CTC 字典索引: 0 为 blank, 1..N 为字符表, N+1 为空格
        self.chars = [""] + raw_keys + [" "]

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = 2
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            model_path, sess_options=sess_opts, providers=["CPUExecutionProvider"]
        )
        self.input_name = self.session.get_inputs()[0].name

        # 预构建清洗后的海克斯检索表: raw_exact(保标点优先) + clean_exact(去标点)
        self._raw_exact: dict[str, str] = {}
        self._clean_exact: dict[str, str] = {}
        self._candidates: List[Tuple[str, str]] = []
        self.refresh_vocab()

    def refresh_vocab(self) -> None:
        """热刷新 OCR 封闭海克斯词表（同步游戏版本更新新海克斯后即时生效）"""
        raw_exact: dict[str, str] = {}
        exact: dict[str, str] = {}
        for alias, canonical in self.store.augment_aliases.items():
            rk = _norm_exact_text(alias)
            if rk:
                raw_exact[rk] = canonical
            ck = _clean_text(alias)
            if ck:
                exact[ck] = canonical
        # 正式卡名优先级高于别名，确保 邦！ / ？？？ / 罪恶快感 等原名 100% 精准自匹配
        for canonical in self.store.augments_by_name:
            rk = _norm_exact_text(canonical)
            if rk:
                raw_exact[rk] = canonical
            ck = _clean_text(canonical)
            if ck:
                exact[ck] = canonical
            # 兼容去除常见前缀（任务：/升级：/质变：）后的快速识别
            for prefix in ("任务：", "升级：", "质变："):
                if canonical.startswith(prefix):
                    stripped = _clean_text(canonical[len(prefix):])
                    if len(stripped) >= 2 and stripped not in exact:
                        exact[stripped] = canonical
        self._raw_exact = raw_exact
        self._clean_exact = exact
        self._candidates = [
            (_clean_text(name), name) for name in self.store.augments_by_name
        ]

    def _preprocess_batch(self, bgr_crops: List[np.ndarray]) -> np.ndarray:
        """将若干张 BGR 裁剪图统一缩放为高度 48 并右补零对齐为 Batch 张量"""
        target_h = 48
        resized_list: List[np.ndarray] = []
        max_w = 160
        for img in bgr_crops:
            h, w = img.shape[:2]
            if h <= 0 or w <= 0:
                img = np.zeros((target_h, 160, 3), dtype=np.uint8)
                h, w = target_h, 160
            new_w = max(48, min(640, int(math.ceil(target_h * (w / float(h))))))
            resized = np.asarray(
                Image.fromarray(img).resize((new_w, target_h), _PIL_BILINEAR),
                dtype=np.uint8,
            )
            resized_list.append(resized)
            if new_w > max_w:
                max_w = new_w

        batch = np.zeros((len(resized_list), 3, target_h, max_w), dtype=np.float32)
        for i, r_img in enumerate(resized_list):
            norm = (r_img.astype(np.float32) / 255.0 - 0.5) / 0.5
            norm = norm.transpose(2, 0, 1)  # CHW
            batch[i, :, :, : r_img.shape[1]] = norm
        return batch

    def _ctc_decode(self, probs: np.ndarray) -> List[Tuple[str, float]]:
        """贪心 CTC 解码: probs shape = [B, T, C]"""
        pred_idx = np.argmax(probs, axis=2)
        pred_prob = np.max(probs, axis=2)
        results: List[Tuple[str, float]] = []
        num_chars = len(self.chars)

        for b in range(pred_idx.shape[0]):
            seq = pred_idx[b]
            p_seq = pred_prob[b]
            chars_out: List[str] = []
            confs: List[float] = []
            prev = -1
            for t in range(seq.shape[0]):
                idx = int(seq[t])
                if idx != 0 and idx != prev and idx < num_chars:
                    chars_out.append(self.chars[idx])
                    confs.append(float(p_seq[t]))
                prev = idx
            text = "".join(chars_out).strip()
            conf = float(np.mean(confs)) if confs else 0.0
            results.append((text, conf))
        return results

    def match_augment_name(self, raw_text: str) -> Tuple[Optional[str], float]:
        """将 OCR 原始输出文本纠偏匹配到标准海克斯名（先保标点精确命中 邦！/？？？，再走去标点与模糊纠偏）"""
        rk = _norm_exact_text(raw_text)
        if not rk:
            return None, 0.0
        if rk in self._raw_exact:
            return self._raw_exact[rk], 1.0

        cleaned = _clean_text(raw_text)
        if not cleaned or len(cleaned) < 2:
            return None, 0.0

        # 1. 精确命中标准名或别名库
        if cleaned in self._clean_exact:
            return self._clean_exact[cleaned], 1.0

        # 2. 子串包含 + 编辑距离综合评分
        best_name: Optional[str] = None
        best_score = 0.0
        for cand_clean, canonical in self._candidates:
            if not cand_clean:
                continue
            ratio = difflib.SequenceMatcher(None, cleaned, cand_clean).ratio()
            # 若目标名完整出现在 OCR 串中，仅在长度>=3或高覆盖率(>=0.65)时给予子串奖励，防2字短词误触发
            if cand_clean in cleaned:
                cover = len(cand_clean) / max(len(cleaned), 1)
                if len(cand_clean) >= 3 or cover >= 0.65:
                    ratio = max(ratio, min(0.96, 0.72 + 0.28 * cover))
            if ratio > best_score:
                best_score = ratio
                best_name = canonical

        if best_score >= 0.62:
            return best_name, round(best_score, 3)
        return None, round(best_score, 3)

    def compute_card_rois(self, width: int, height: int) -> List[Tuple[int, int, int, int]]:
        """计算给定游戏画面尺寸下的 3 个海克斯卡片标题框 (x, y, w, h)"""
        # 优先精确匹配预设表
        for p in self.store.presets:
            if int(p["width"]) == width and int(p["height"]) == height:
                return [
                    (int(r["x"]), int(r["y"]), int(r["width"]), int(r["height"]))
                    for r in p["augment_rects"]
                ]

        # 通用自适应比例：超宽屏按高度对齐 16:9 居中 HUD 计算
        eff_w = min(float(width), float(height) * (16.0 / 9.0))
        x_offset = (float(width) - eff_w) * 0.5
        rois: List[Tuple[int, int, int, int]] = []
        for nx, ny, nw, nh in NORM_CARD_RECTS_16_9:
            rx = int(round(x_offset + nx * eff_w))
            ry = int(round(ny * height))
            rw = int(round(nw * eff_w))
            rh = int(round(nh * height))
            rois.append((rx, ry, rw, rh))
        return rois

    def compute_card_rois_4(
        self, width: int, height: int, compact: bool = False
    ) -> List[Tuple[int, int, int, int]]:
        """计算给定游戏画面尺寸下的 4 张海克斯卡片标题框 (x, y, w, h)（适配烬模式四选一）"""
        eff_w = min(float(width), float(height) * (16.0 / 9.0))
        x_offset = (float(width) - eff_w) * 0.5
        tpl = NORM_CARD_RECTS_4_COMPACT_16_9 if compact else NORM_CARD_RECTS_4_16_9
        rois: List[Tuple[int, int, int, int]] = []
        for nx, ny, nw, nh in tpl:
            rx = int(round(x_offset + nx * eff_w))
            ry = int(round(ny * height))
            rw = int(round(nw * eff_w))
            rh = int(round(nh * height))
            rois.append((rx, ry, rw, rh))
        return rois

    def _run_rois_ocr(
        self,
        frame_bgr: np.ndarray,
        rois: List[Tuple[int, int, int, int]],
    ) -> Tuple[bool, List[SlotOcrResult], int]:
        """对一组标题框执行批推理 + 局部 CLAHE 增强补救，返回 (is_offer, slots, unique_valid_count)"""
        h, w = frame_bgr.shape[:2]
        crops: List[np.ndarray] = []
        enh_crops: List[np.ndarray] = []

        for rx, ry, rw, rh in rois:
            y1 = max(0, ry - 4)
            y2 = min(h, ry + rh + 4)
            x1 = max(0, rx - 4)
            x2 = min(w, rx + rw + 4)
            crop = frame_bgr[y1:y2, x1:x2]
            crops.append(crop)

            if crop.size > 0:
                # 纯 PIL + numpy 局部灰度自适应对比度拉伸，100% 替代 cv2.CLAHE，零 OpenCV 体积负担
                gray_pil = Image.fromarray(crop[:, :, ::-1]).convert("L")
                eq_arr = np.asarray(ImageOps.autocontrast(gray_pil, cutoff=2), dtype=np.uint8)
                enh_crops.append(np.repeat(eq_arr[:, :, None], 3, axis=2))
            else:
                enh_crops.append(crop)

        batch = self._preprocess_batch(crops)
        probs = self.session.run(None, {self.input_name: batch})[0]
        decoded = self._ctc_decode(probs)

        slots: List[SlotOcrResult] = []
        need_rescue_indices: List[int] = []

        for i, (txt, conf) in enumerate(decoded):
            m_name, m_score = self.match_augment_name(txt)
            slots.append(
                SlotOcrResult(
                    slot_index=i,
                    raw_text=txt,
                    ocr_conf=round(conf, 3),
                    matched_name=m_name,
                    match_score=m_score,
                )
            )
            if m_name is None or m_score < 0.78:
                need_rescue_indices.append(i)

        # 若有部分卡槽未看清（例如鼠标流光遮挡），对未看清槽位跑一次对比度增强重试
        if 0 < len(need_rescue_indices) <= len(rois):
            sub_crops = [enh_crops[i] for i in need_rescue_indices]
            r_batch = self._preprocess_batch(sub_crops)
            r_probs = self.session.run(None, {self.input_name: r_batch})[0]
            r_decoded = self._ctc_decode(r_probs)
            for idx_in_sub, slot_i in enumerate(need_rescue_indices):
                r_txt, r_conf = r_decoded[idx_in_sub]
                rm_name, rm_score = self.match_augment_name(r_txt)
                if rm_name and rm_score > slots[slot_i].match_score:
                    slots[slot_i] = SlotOcrResult(
                        slot_index=slot_i,
                        raw_text=r_txt,
                        ocr_conf=round(r_conf, 3),
                        matched_name=rm_name,
                        match_score=rm_score,
                    )

        valid_names = [s.matched_name for s in slots if s.matched_name is not None]
        uniq_cnt = len(set(valid_names))
        return uniq_cnt >= 2, slots, uniq_cnt

    def recognize_from_bgr_frame(
        self,
        frame_bgr: np.ndarray,
        window_rect: Optional[Tuple[int, int, int, int]] = None,
        rois_override: Optional[List[Tuple[int, int, int, int]]] = None,
        rois_4_override: Optional[List[Tuple[int, int, int, int]]] = None,
        rois_4_compact_override: Optional[List[Tuple[int, int, int, int]]] = None,
        allow_compact_fallback: bool = False,
    ) -> AugmentScanResult:
        """
        从游戏画面（或局部标题条带）BGR 数组自适应识别海克斯卡片：
        - 优先识别常规 3 卡布局（95% 对局零额外耗时）；
        - 若 3 卡未达标，自动检测「烬模式 / 四选一」4 卡布局（含紧凑缩放兜底）。
        """
        t0 = time.perf_counter()
        h, w = frame_bgr.shape[:2]
        rois_3 = rois_override if rois_override is not None else self.compute_card_rois(w, h)
        is_offer_3, slots_3, cnt_3 = self._run_rois_ocr(frame_bgr, rois_3)
        if is_offer_3:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return AugmentScanResult(
                is_offer_screen=True,
                slots=slots_3,
                elapsed_ms=elapsed_ms,
                window_rect=window_rect,
                card_count=len(slots_3),
            )

        # 若外部显式只传了 rois_override 且未传 rois_4_override，按整帧尺寸才回落 4 卡
        rois_4 = rois_4_override if rois_4_override is not None else (
            self.compute_card_rois_4(w, h, compact=False) if rois_override is None else None
        )
        best_slots, best_cnt, best_offer = slots_3, cnt_3, False
        if rois_4:
            is_offer_4, slots_4, cnt_4 = self._run_rois_ocr(frame_bgr, rois_4)
            if is_offer_4:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                return AugmentScanResult(
                    is_offer_screen=True,
                    slots=slots_4,
                    elapsed_ms=elapsed_ms,
                    window_rect=window_rect,
                    card_count=len(slots_4),
                )
            if cnt_4 > best_cnt:
                best_slots, best_cnt = slots_4, cnt_4
            # 仅在主 4 卡已有疑似命中(>=1张)或手动按 F9 时，追加试一次紧凑 4 卡布局
            if cnt_4 >= 1 or allow_compact_fallback:
                rois_4c = rois_4_compact_override if rois_4_compact_override is not None else (
                    self.compute_card_rois_4(w, h, compact=True) if rois_override is None else None
                )
                if rois_4c:
                    is_offer_4c, slots_4c, cnt_4c = self._run_rois_ocr(frame_bgr, rois_4c)
                    if is_offer_4c:
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        return AugmentScanResult(
                            is_offer_screen=True,
                            slots=slots_4c,
                            elapsed_ms=elapsed_ms,
                            window_rect=window_rect,
                            card_count=len(slots_4c),
                        )
                    if cnt_4c > best_cnt:
                        best_slots, best_cnt = slots_4c, cnt_4c

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return AugmentScanResult(
            is_offer_screen=best_offer,
            slots=best_slots,
            elapsed_ms=elapsed_ms,
            window_rect=window_rect,
            card_count=len(best_slots),
        )

    def recognize_image_file(self, image_path: str) -> AugmentScanResult:
        """从本地图片文件识别（供离线测试台导入截图验证）"""
        pil_img = Image.open(image_path).convert("RGB")
        arr = np.array(pil_img, dtype=np.uint8)
        bgr = np.ascontiguousarray(arr[:, :, ::-1])
        return self.recognize_from_bgr_frame(bgr)

    @staticmethod
    def find_lol_game_window() -> Optional[Tuple[int, Tuple[int, int, int, int]]]:
        """查找英雄联盟局内游戏窗口句柄及屏幕客户区矩形 (left, top, width, height)"""
        hwnd = win32gui.FindWindow("RiotWindowClass", None)
        if not hwnd:
            hwnd = win32gui.FindWindow(None, "League of Legends (TM) Client")
        if not hwnd or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return None
        try:
            left, top, right, bottom = win32gui.GetClientRect(hwnd)
            w = right - left
            h = bottom - top
            if w < 640 or h < 480:
                return None
            scr_x, scr_y = win32gui.ClientToScreen(hwnd, (0, 0))
            return hwnd, (scr_x, scr_y, w, h)
        except Exception:
            return None

    def capture_and_scan_game(self, allow_fullscreen_fallback: bool = False) -> Optional[AugmentScanResult]:
        """仅截取包含 3 卡 / 4 卡（烬模式）全部海克斯标题框的最小横向条带并自适应识别"""
        win_info = self.find_lol_game_window()
        rel_rois_3 = None
        rel_rois_4 = None
        rel_rois_4c = None
        if win_info:
            _hwnd, (sx, sy, w, h) = win_info
            rect = (sx, sy, w, h)
            rois_3 = self.compute_card_rois(w, h)
            rois_4 = self.compute_card_rois_4(w, h, compact=False)
            rois_4c = self.compute_card_rois_4(w, h, compact=True)
            all_rois = rois_3 + rois_4 + rois_4c
            pad = 8
            min_x = max(0, min(r[0] for r in all_rois) - pad)
            min_y = max(0, min(r[1] for r in all_rois) - pad)
            max_x = min(w, max(r[0] + r[2] for r in all_rois) + pad)
            max_y = min(h, max(r[1] + r[3] for r in all_rois) + pad)
            if max_x > min_x and max_y > min_y:
                strip_bbox = (sx + min_x, sy + min_y, sx + max_x, sy + max_y)
                rel_rois_3 = [(r[0] - min_x, r[1] - min_y, r[2], r[3]) for r in rois_3]
                rel_rois_4 = [(r[0] - min_x, r[1] - min_y, r[2], r[3]) for r in rois_4]
                rel_rois_4c = [(r[0] - min_x, r[1] - min_y, r[2], r[3]) for r in rois_4c]
            else:
                strip_bbox = (sx, sy, sx + w, sy + h)
                rel_rois_3, rel_rois_4, rel_rois_4c = rois_3, rois_4, rois_4c
        elif allow_fullscreen_fallback:
            strip_bbox = None
            rect = None
        else:
            return None

        try:
            pil_shot = ImageGrab.grab(bbox=strip_bbox, all_screens=True) if strip_bbox else ImageGrab.grab()
            arr = np.array(pil_shot.convert("RGB"), dtype=np.uint8)
            if rect is None:
                rect = (0, 0, arr.shape[1], arr.shape[0])
            bgr = np.ascontiguousarray(arr[:, :, ::-1])
            return self.recognize_from_bgr_frame(
                bgr,
                window_rect=rect,
                rois_override=rel_rois_3,
                rois_4_override=rel_rois_4,
                rois_4_compact_override=rel_rois_4c,
                allow_compact_fallback=allow_fullscreen_fallback,
            )
        except Exception:
            return None
