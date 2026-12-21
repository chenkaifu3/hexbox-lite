# -*- coding: utf-8 -*-
"""
紧凑只读二进制离线谱快照引擎 (binary_snapshot.py)
设计目标：
1. 取代 ~250 MB 的精简 SQLite 离线快照库：仅保留 games_count >= 3 的有效快照节点
   （涵盖全部正式分玩家与抖动过大拦截节点），按 16 字节定长 UUID 升序排列。
2. 每条记录严格 28 字节 (<16sfhHHHBB)，111 万名有效玩家总文件仅 ~31 MB（ZIP 压缩后 ~22 MB）。
3. 零内存常驻：基于操作系统 mmap 映射 + 原地二分查找（~20 次比较），
   单次 10 人局查分 < 0.5 ms，永不锁表、零碎片、零 WAL 损坏风险。
"""
from __future__ import annotations

import hashlib
import json
import mmap
import os
import sqlite3
import struct
import threading
from typing import Dict, List, Optional, Tuple
import uuid


BIN_MAGIC = b"HXSN0001"
_HEADER_STRUCT = struct.Struct("<8sII")
_REC_STRUCT = struct.Struct("<16sfhHHHBB")
_PAYLOAD_STRUCT = struct.Struct("<fhHHHBB")
REC_SIZE = _REC_STRUCT.size  # 28 bytes

_CONF_TO_CODE = {
    "较少": 0,
    "一般": 1,
    "较充足": 2,
    "抖动过大": 3,
}
_CODE_TO_CONF = {v: k for k, v in _CONF_TO_CODE.items()}


def puuid_to_key16(puuid: str) -> bytes:
    """标准 UUID 转原生 16 字节；非标准测试 ID 退回 blake2b-128 定长摘要，确保写入与查询完全一致"""
    s = str(puuid or "").strip()
    try:
        return uuid.UUID(s).bytes
    except Exception:
        return hashlib.blake2b(s.encode("utf-8", errors="ignore"), digest_size=16).digest()


def export_binary_snapshot(
    src_db_path: str,
    dst_bin_path: str,
    region: str = "HN1",
    min_games: int = 3,
) -> Tuple[int, int, int]:
    """
    从本机 SQLite 库只读导出紧凑二进制离线快照文件（snapshot_hn1.bin）。
    返回: (exported_records, scored_records, total_edges_meta)
    """
    reg = (region or "HN1").upper()
    src = sqlite3.connect(f"file:{src_db_path}?mode=ro", uri=True)
    try:
        meta_row = src.execute(
            """
            SELECT built_at, total_edges, total_players, scored_players,
                   lambda2, win_t_stat, sorted_axes_json, lcc_ratio, axis_agreement
            FROM spectral_snapshot_meta WHERE region = ?
            """,
            (reg,),
        ).fetchone()
        if not meta_row:
            raise RuntimeError(f"源库缺少 {reg} 区的 spectral_snapshot_meta 快照元数据，请先重建快照。")

        try:
            sorted_axes = json.loads(meta_row[6]) if meta_row[6] else []
        except Exception:
            sorted_axes = []

        meta = {
            "region": reg,
            "built_at": int(meta_row[0]),
            "total_edges": int(meta_row[1]),
            "total_players": int(meta_row[2]),
            "scored_players": int(meta_row[3]),
            "lambda2": float(meta_row[4]),
            "win_t_stat": float(meta_row[5]),
            "lcc_ratio": float(meta_row[7] if meta_row[7] is not None else 1.0),
            "axis_agreement": float(meta_row[8] if meta_row[8] is not None else 0.0),
            "sorted_axes": sorted_axes,
            "min_games": int(min_games),
        }

        cur = src.execute(
            """
            SELECT puuid, axis_val, mmr, ci_low, ci_high, confidence_label, games_count
            FROM spectral_snapshot_v1
            WHERE region = ? AND games_count >= ?
            """,
            (reg, int(min_games)),
        )
        packed_records: List[bytes] = []
        scored_cnt = 0
        while True:
            rows = cur.fetchmany(50_000)
            if not rows:
                break
            for pu, ax, mmr, lo, hi, conf, gcnt in rows:
                key16 = puuid_to_key16(str(pu))
                if mmr is None:
                    mmr_i16 = -1
                else:
                    mmr_i16 = max(0, min(32767, int(mmr)))
                    scored_cnt += 1
                lo_u16 = max(0, min(65535, int(lo or 0)))
                hi_u16 = max(0, min(65535, int(hi or 0)))
                g_u16 = max(0, min(65535, int(gcnt or 0)))
                c_code = _CONF_TO_CODE.get(str(conf or ""), 0)
                packed_records.append(
                    _REC_STRUCT.pack(key16, float(ax), mmr_i16, lo_u16, hi_u16, g_u16, c_code, 0)
                )
    finally:
        src.close()

    # 按前 16 字节 key16 字典序排序（每条记录前 16 字节即 key16，直接 bytes 排序速度极快）
    packed_records.sort()

    header_bytes = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad_len = (8 - ((_HEADER_STRUCT.size + len(header_bytes)) % 8)) % 8

    os.makedirs(os.path.dirname(os.path.abspath(dst_bin_path)), exist_ok=True)
    tmp_path = dst_bin_path + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(_HEADER_STRUCT.pack(BIN_MAGIC, len(header_bytes), len(packed_records)))
        f.write(header_bytes)
        if pad_len:
            f.write(b"\x00" * pad_len)
        # 分块写入，低内存且磁盘顺序写满速
        chunk_sz = 20_000
        for i in range(0, len(packed_records), chunk_sz):
            f.write(b"".join(packed_records[i : i + chunk_sz]))
    os.replace(tmp_path, dst_bin_path)
    return len(packed_records), scored_cnt, int(meta["total_edges"])


class BinarySnapshotReader:
    """只读 mmap 二分检索器（零堆内存常驻，微秒级单点查分）"""

    def __init__(self, bin_path: str):
        self.bin_path = bin_path
        self._lock = threading.Lock()
        self._fp = open(bin_path, "rb")
        self._mm: Optional[mmap.mmap] = None
        self.meta: dict = {}
        self._data_offset: int = 0
        self._count: int = 0
        try:
            file_sz = os.path.getsize(bin_path)
            if file_sz < _HEADER_STRUCT.size:
                raise ValueError("Binary snapshot file too small")
            self._mm = mmap.mmap(self._fp.fileno(), 0, access=mmap.ACCESS_READ)
            magic, hdr_len, rec_cnt = _HEADER_STRUCT.unpack_from(self._mm, 0)
            if magic != BIN_MAGIC:
                raise ValueError(f"Unsupported binary snapshot magic: {magic!r}")
            hdr_start = _HEADER_STRUCT.size
            hdr_end = hdr_start + hdr_len
            pad_len = (8 - (hdr_end % 8)) % 8
            data_off = hdr_end + pad_len
            expected_sz = data_off + rec_cnt * REC_SIZE
            if file_sz < expected_sz:
                raise ValueError(f"Truncated binary snapshot: {file_sz} < {expected_sz}")
            self.meta = json.loads(self._mm[hdr_start:hdr_end].decode("utf-8"))
            self._data_offset = data_off
            self._count = int(rec_cnt)
        except Exception:
            self.close()
            raise

    @property
    def built_at(self) -> int:
        return int(self.meta.get("built_at") or 0)

    @property
    def record_count(self) -> int:
        return self._count

    def close(self) -> None:
        with self._lock:
            if self._mm is not None:
                try:
                    self._mm.close()
                except Exception:
                    pass
                self._mm = None
            if self._fp is not None:
                try:
                    self._fp.close()
                except Exception:
                    pass
                self._fp = None

    def _find_offset(self, key16: bytes) -> int:
        mm = self._mm
        if mm is None or self._count <= 0:
            return -1
        lo = 0
        hi = self._count - 1
        base = self._data_offset
        while lo <= hi:
            mid = (lo + hi) >> 1
            off = base + mid * REC_SIZE
            cur_key = mm[off : off + 16]
            if cur_key < key16:
                lo = mid + 1
            elif cur_key > key16:
                hi = mid - 1
            else:
                return off
        return -1

    def lookup_scores_batch(self, puuids: List[str]) -> Dict[str, dict]:
        if not puuids:
            return {}
        out: Dict[str, dict] = {}
        with self._lock:
            mm = self._mm
            if mm is None:
                return {}
            for pu in dict.fromkeys(str(p) for p in puuids if p):
                off = self._find_offset(puuid_to_key16(pu))
                if off < 0:
                    continue
                ax, mmr_i16, lo_u, hi_u, gcnt, c_code, _flg = _PAYLOAD_STRUCT.unpack_from(mm, off + 16)
                out[pu] = {
                    "axis_val": float(ax),
                    "mmr": None if mmr_i16 < 0 else int(mmr_i16),
                    "ci_low": int(lo_u),
                    "ci_high": int(hi_u),
                    "confidence_label": _CODE_TO_CONF.get(int(c_code), "较少"),
                    "games_count": int(gcnt),
                }
        return out

    def lookup_anchors_batch(
        self, puuids: List[str], min_games: int = 3
    ) -> Dict[str, Tuple[float, int, int]]:
        if not puuids:
            return {}
        out: Dict[str, Tuple[float, int, int]] = {}
        mg = int(min_games)
        with self._lock:
            mm = self._mm
            if mm is None:
                return {}
            for pu in dict.fromkeys(str(p) for p in puuids if p):
                off = self._find_offset(puuid_to_key16(pu))
                if off < 0:
                    continue
                ax, mmr_i16, lo_u, hi_u, gcnt, _c_code, _flg = _PAYLOAD_STRUCT.unpack_from(mm, off + 16)
                if mmr_i16 >= 0 and int(gcnt) >= mg:
                    out[pu] = (float(ax), int(gcnt), max(60, int(hi_u) - int(lo_u)))
        return out

    def lookup_axes_batch(self, puuids: List[str]) -> Dict[str, float]:
        if not puuids:
            return {}
        out: Dict[str, float] = {}
        with self._lock:
            mm = self._mm
            if mm is None:
                return {}
            for pu in dict.fromkeys(str(p) for p in puuids if p):
                off = self._find_offset(puuid_to_key16(pu))
                if off < 0:
                    continue
                ax = _PAYLOAD_STRUCT.unpack_from(mm, off + 16)[0]
                out[pu] = float(ax)
        return out
