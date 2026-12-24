# -*- coding: utf-8 -*-
"""
本地游戏图标资产管理器 (asset_manager.py)
- 优先从运行中的 LOL 客户端本地 LCU 接口极速拉取英雄头像、装备图标、海克斯符文图标原生 PNG
- 落盘持久化至 asset_cache/{champions,items,augments}/，离线/二次打开 0ms 秒加载
- 全异步后台线程池拉取 + Qt 信号回推刷新，彻底不阻塞主界面与局内浮窗
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sys
import threading
from typing import Dict, Optional, Set, Tuple

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPainterPath, QPixmap


_BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
ASSET_CACHE_DIR = os.path.join(_BASE_DIR, "asset_cache")
MANIFEST_PATHS_FILE = os.path.join(ASSET_CACHE_DIR, "manifest_paths.json")


class GameAssetManager(QObject):
    """英雄头像 / 装备图标 / 海克斯强化符文图标 本地缓存与异步拉取器"""

    icon_ready = pyqtSignal(str, str)  # (category: "champion"|"item"|"augment", key_id_str)

    def __init__(self, lcu, cache_dir: str = ASSET_CACHE_DIR):
        super().__init__()
        self.lcu = lcu
        self.cache_dir = cache_dir
        self._lock = threading.RLock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="asset-dl")

        # 相对 LCU 资产路径索引
        self._item_paths: Dict[str, str] = {}
        self._aug_paths: Dict[str, str] = {}
        self._aug_name_to_id: Dict[str, str] = {}
        self._champ_paths: Dict[str, str] = {}
        self._manifest_loaded = False
        self._manifest_syncing = False

        # 内存 QPixmap 有界 LRU 缓存 & 下载中集合（防止长期使用无限增长）
        self._pix_cache: OrderedDict[Tuple[str, str, int, int], QPixmap] = OrderedDict()
        self._pix_cache_cap: int = 400
        self._inflight: Set[Tuple[str, str]] = set()
        self._failed_once: Set[Tuple[str, str]] = set()

        for sub in ("champions", "items", "augments"):
            os.makedirs(os.path.join(self.cache_dir, sub), exist_ok=True)
        self._load_disk_manifest()

    def shutdown(self) -> None:
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _load_disk_manifest(self) -> None:
        mpath = os.path.join(self.cache_dir, "manifest_paths.json")
        if not os.path.exists(mpath):
            return
        try:
            with open(mpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                with self._lock:
                    self._item_paths.update({str(k): str(v) for k, v in (data.get("items") or {}).items()})
                    self._aug_paths.update({str(k): str(v) for k, v in (data.get("augments") or {}).items()})
                    self._aug_name_to_id.update({str(k): str(v) for k, v in (data.get("aug_name_to_id") or {}).items()})
                    self._champ_paths.update({str(k): str(v) for k, v in (data.get("champions") or {}).items()})
                    if self._item_paths and self._aug_paths:
                        self._manifest_loaded = True
        except Exception:
            pass

    def _save_disk_manifest(self) -> None:
        mpath = os.path.join(self.cache_dir, "manifest_paths.json")
        try:
            with self._lock:
                payload = {
                    "items": self._item_paths,
                    "augments": self._aug_paths,
                    "aug_name_to_id": self._aug_name_to_id,
                    "champions": self._champ_paths,
                }
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(mpath, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
        except Exception:
            pass

    def ensure_manifest_async(self, force: bool = False) -> None:
        """在后台线程拉取一次 LCU 装备/海克斯/英雄图标路径索引"""
        with self._lock:
            if self._manifest_syncing:
                return
            if self._manifest_loaded and not force:
                return
            self._manifest_syncing = True
        self._pool.submit(self._sync_manifest_worker)

    def _sync_manifest_worker(self) -> None:
        try:
            if not self.lcu or not self.lcu.discover():
                return
            changed = False

            c_raw = self.lcu.get_json("/lol-game-data/assets/v1/champion-summary.json")
            if isinstance(c_raw, list):
                c_map = {}
                for c in c_raw:
                    if isinstance(c, dict):
                        cid = int(c.get("id") or -1)
                        p = str(c.get("squarePortraitPath") or "").strip()
                        if cid > 0 and p:
                            c_map[str(cid)] = p
                if c_map:
                    with self._lock:
                        self._champ_paths.update(c_map)
                    changed = True

            i_raw = self.lcu.get_json("/lol-game-data/assets/v1/items.json")
            if isinstance(i_raw, list):
                i_map = {}
                for it in i_raw:
                    if isinstance(it, dict) and it.get("id"):
                        p = str(it.get("iconPath") or "").strip()
                        if p:
                            i_map[str(it["id"])] = p
                if i_map:
                    with self._lock:
                        self._item_paths.update(i_map)
                    changed = True

            a_raw = self.lcu.get_json("/lol-game-data/assets/v1/cherry-augments.json")
            if not isinstance(a_raw, list):
                a_raw = self.lcu.get_json("/lol-game-data/assets/v1/cherry-augments")
            if isinstance(a_raw, list):
                a_map = {}
                n_map = {}
                # 优先保留 ARAM_ / KIWI 专属海克斯 ID（如 1xxx）避免被斗魂竞技场同名旧 ID 覆盖
                for au in a_raw:
                    if not isinstance(au, dict) or not au.get("id"):
                        continue
                    aid = str(au["id"])
                    p = str(au.get("augmentSmallIconPath") or au.get("augmentLargeIconPath") or "").strip()
                    if p:
                        a_map[aid] = p
                    is_aram_aug = "ARAM" in str(au.get("augmentNameId") or "").upper()
                    for nk in ("nameTRA", "name", "simpleNameTRA"):
                        nm = str(au.get(nk) or "").strip()
                        if nm:
                            clean_nm = nm.replace("任务：", "").strip()
                            if is_aram_aug or nm not in n_map:
                                n_map[nm] = aid
                            if is_aram_aug or clean_nm not in n_map:
                                n_map[clean_nm] = aid
                if a_map:
                    with self._lock:
                        self._aug_paths.update(a_map)
                        self._aug_name_to_id.update(n_map)
                    changed = True

            if changed:
                with self._lock:
                    self._manifest_loaded = True
                    self._failed_once.clear()
                self._save_disk_manifest()
                self.icon_ready.emit("manifest", "")
        except Exception:
            pass
        finally:
            with self._lock:
                self._manifest_syncing = False

    def resolve_augment_id(self, aug_id: str | int = "", aug_name: str = "") -> str:
        sid = str(aug_id or "").strip()
        if sid and sid != "0" and not sid.startswith("local_"):
            return sid
        nm = (aug_name or "").strip()
        if not nm:
            return sid
        with self._lock:
            hit = self._aug_name_to_id.get(nm) or self._aug_name_to_id.get(nm.replace("任务：", "").strip())
            if hit:
                return hit
        return sid

    def _disk_path(self, category: str, key: str) -> str:
        folder = {"champion": "champions", "item": "items", "augment": "augments"}.get(category, "misc")
        safe_k = "".join(ch for ch in str(key) if ch.isalnum() or ch in ("_", "-"))
        return os.path.join(self.cache_dir, folder, f"{safe_k}.png")

    def _lcu_asset_path(self, category: str, key: str) -> str:
        with self._lock:
            if category == "champion":
                return self._champ_paths.get(key) or f"/lol-game-data/assets/v1/champion-icons/{key}.png"
            if category == "item":
                return self._item_paths.get(key, "")
            if category == "augment":
                return self._aug_paths.get(key, "")
        return ""

    @staticmethod
    def _scale_rounded(pix: QPixmap, size: int, radius: int) -> QPixmap:
        if pix.isNull():
            return pix
        scaled = pix.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        if radius <= 0:
            return scaled
        out = QPixmap(size, size)
        out.fill(Qt.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        path = QPainterPath()
        path.addRoundedRect(0, 0, size, size, radius, radius)
        painter.setClipPath(path)
        x = (size - scaled.width()) // 2
        y = (size - scaled.height()) // 2
        painter.drawPixmap(x, y, scaled)
        painter.end()
        return out

    @staticmethod
    def make_placeholder(size: int, text: str = "", bg_hex: str = "#222732", fg_hex: str = "#9CA3AF", radius: int = 4) -> QPixmap:
        out = QPixmap(size, size)
        out.fill(Qt.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(0.5, 0.5, size - 1, size - 1, radius, radius)
        painter.fillPath(path, QColor(bg_hex))
        painter.setPen(QColor("#333A48"))
        painter.drawPath(path)
        if text:
            painter.setPen(QColor(fg_hex))
            font = QFont("Microsoft YaHei UI", max(7, int(size * 0.36)), QFont.Bold)
            painter.setFont(font)
            painter.drawText(out.rect(), Qt.AlignCenter, text[:1])
        painter.end()
        return out

    def get_icon(
        self,
        category: str,
        key: str | int,
        size: int = 24,
        radius: int = 4,
        fallback_text: str = "",
        aug_name: str = "",
    ) -> QPixmap:
        """
        非阻塞获取图标：
        - 命中内存或磁盘缓存：直接返回高清缩放图；
        - 未命中：触发后台 LCU 本地极速拉取并返回简洁占位图，拉取完毕发射 icon_ready 信号。
        """
        k = self.resolve_augment_id(key, aug_name) if category == "augment" else str(key or "").strip()
        if not k or k == "0" or k.startswith("local_"):
            if category == "augment" and not self._manifest_loaded:
                self.ensure_manifest_async()
            return self.make_placeholder(size, fallback_text, radius=radius)

        cache_k = (category, k, size, radius)
        with self._lock:
            cached = self._pix_cache.get(cache_k)
            if cached is not None:
                self._pix_cache.move_to_end(cache_k)
                return cached

        fpath = self._disk_path(category, k)
        if os.path.exists(fpath) and os.path.getsize(fpath) > 64:
            raw = QPixmap(fpath)
            if not raw.isNull():
                pix = self._scale_rounded(raw, size, radius)
                with self._lock:
                    self._pix_cache[cache_k] = pix
                    self._pix_cache.move_to_end(cache_k)
                    while len(self._pix_cache) > self._pix_cache_cap:
                        self._pix_cache.popitem(last=False)
                return pix

        # 触发后台异步下载
        self._schedule_download(category, k)
        return self.make_placeholder(size, fallback_text, radius=radius)

    def _schedule_download(self, category: str, key: str) -> None:
        tk = (category, key)
        with self._lock:
            if tk in self._inflight or tk in self._failed_once:
                return
            if category in ("item", "augment") and not self._manifest_loaded:
                self.ensure_manifest_async()
                return
            self._inflight.add(tk)
        try:
            self._pool.submit(self._download_worker, category, key)
        except RuntimeError:
            with self._lock:
                self._inflight.discard(tk)

    def _download_worker(self, category: str, key: str) -> None:
        tk = (category, key)
        try:
            rel_path = self._lcu_asset_path(category, key)
            if not rel_path:
                with self._lock:
                    self._failed_once.add(tk)
                return
            raw_bytes = self.lcu.get_bytes(rel_path) if self.lcu else None
            if raw_bytes and len(raw_bytes) > 64:
                fpath = self._disk_path(category, key)
                tmp_path = fpath + ".tmp"
                with open(tmp_path, "wb") as f:
                    f.write(raw_bytes)
                os.replace(tmp_path, fpath)
                self.icon_ready.emit(category, key)
            else:
                with self._lock:
                    self._failed_once.add(tk)
        except Exception:
            with self._lock:
                self._failed_once.add(tk)
        finally:
            with self._lock:
                self._inflight.discard(tk)
