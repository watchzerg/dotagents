#!/usr/bin/env python3
"""扫描视频文件中的损坏块（如 BT 下载时写错的 piece），不读完整个文件。

第二层：按固定字节间隔抽查容器与码流结构，标出可疑字节区间。
第三层：只对可疑区间用 ffmpeg 音视频一起解码一小段，统计错误数确认。

用法：
  scan_media_integrity.py scan ROOT [--out FILE] [--interval-kib N]
  scan_media_integrity.py report FILE
  scan_media_integrity.py census ROOT

只依赖 Python 3.14+ 标准库与 PATH 上的 ffmpeg。设计说明见本仓库
docs/skills/scan-media-integrity/design.md。
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

# 判定逻辑变化时加一，旧记录会在续扫时重扫。
SCANNER_VERSION = 1

MP4_EXTS = frozenset({".mp4", ".m4v", ".mov"})
MKV_EXTS = frozenset({".mkv"})
TS_EXTS = frozenset({".ts", ".m2ts", ".mts"})
WHITELIST = MP4_EXTS | MKV_EXTS | TS_EXTS

DEFAULT_INTERVAL_KIB = 1024
MAX_META_BYTES = 256 << 20  # moov、Tracks 等需要整块读入的元数据上限

DECODE_MARGIN_S = 2.0  # 第三层解码窗口前后各多留的秒数
DECODE_MAX_S = 60.0  # 单个解码窗口的上限
DECODE_ERROR_THRESHOLD = 1  # ffmpeg 错误行数达到即确认损坏；待用真实验收集定标
MAX_DECODE_RANGES = 5  # 每个文件最多复查的可疑区间数，有一个确认即停
DECODE_TIMEOUT_S = 300

VERDICT_ORDER = ["corrupt", "unreadable", "truncated", "suspect", "error", "unsupported", "ok"]


class Stop(Exception):
    """第二层提前得出最终判定（unreadable、truncated、unsupported）。"""

    def __init__(self, verdict: str, reason: str) -> None:
        super().__init__(reason)
        self.verdict = verdict
        self.reason = reason


@dataclass
class Probe:
    offset: int
    ok: bool
    zero: bool = False


@dataclass
class Range:
    start: int
    end: int
    failed_probes: int
    zero: bool
    decode_errors: int | None = None

    def as_dict(self) -> dict:
        return {
            "start": self.start,
            "end": self.end,
            "failed_probes": self.failed_probes,
            "zero": self.zero,
            "decode_errors": self.decode_errors,
        }


@dataclass
class ScanResult:
    container: str
    verdict: str = "ok"
    reason: str = ""
    ranges: list[Range] = field(default_factory=list)
    coverage: float | None = None
    nal_check: bool = False
    # (字节偏移, 秒) 按偏移排序，用于把可疑字节区间换算成解码时间窗口
    anchors: list[tuple[int, float]] = field(default_factory=list)
    # True 表示 anchors 里是绝对时间戳（TS 的 PTS），ffmpeg 需加 -seek_timestamp 1
    absolute_time: bool = False


class Reader:
    """只读、按偏移读取并统计读取字节数。关闭预读，避免网络文件系统多拉数据。"""

    def __init__(self, path: Path) -> None:
        self.fd = os.open(path, os.O_RDONLY)
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_RANDOM)
        self.size = os.fstat(self.fd).st_size
        self.bytes_read = 0

    def read(self, offset: int, n: int) -> bytes:
        if offset < 0 or offset >= self.size or n <= 0:
            return b""
        n = min(n, self.size - offset)
        parts = []
        got = 0
        while got < n:
            chunk = os.pread(self.fd, n - got, offset + got)
            if not chunk:
                break
            parts.append(chunk)
            got += len(chunk)
        self.bytes_read += got
        return b"".join(parts)

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> Reader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# ---------------------------------------------------------------- 通用工具


def nal_ok(buf: bytes, sample_size: int, lsz: int, hevc: bool) -> bool:
    """检查样本开头的长度前缀 NAL 链；只检查 buf 内能看到的 NAL。"""
    need = 2 if hevc else 1
    pos = 0
    while pos < sample_size and pos + lsz + need <= len(buf):
        n = int.from_bytes(buf[pos : pos + lsz])
        if n < need or pos + lsz + n > sample_size:
            return False
        h = buf[pos + lsz]
        if h & 0x80:  # forbidden_zero_bit
            return False
        if hevc:
            t = (h >> 1) & 0x3F
            tid_plus1 = buf[pos + lsz + 1] & 0x07
            if 41 <= t <= 47 or tid_plus1 == 0:  # 41-47 为保留类型
                return False
        elif not 1 <= (h & 0x1F) <= 23:
            return False
        pos += lsz + n
    return True


def build_ranges(probes: list[Probe], region_start: int, region_end: int) -> list[Range]:
    """把连续失败的抽查点合并成区间，边界取前后最近的通过点。"""
    ranges = []
    i = 0
    while i < len(probes):
        if probes[i].ok:
            i += 1
            continue
        j = i
        while j < len(probes) and not probes[j].ok:
            j += 1
        bad = probes[i:j]
        ranges.append(
            Range(
                start=probes[i - 1].offset if i > 0 else region_start,
                end=probes[j].offset if j < len(probes) else region_end,
                failed_probes=len(bad),
                zero=all(p.zero for p in bad),
            )
        )
        i = j
    return ranges


def merge_ranges(ranges: list[Range]) -> list[Range]:
    out: list[Range] = []
    for r in sorted(ranges, key=lambda r: r.start):
        if out and r.start <= out[-1].end:
            last = out[-1]
            last.end = max(last.end, r.end)
            last.failed_probes += r.failed_probes
            last.zero = last.zero and r.zero
        else:
            out.append(Range(r.start, r.end, r.failed_probes, r.zero))
    return out


def coverage(probed_buckets: set[int], start: int, end: int, interval: int) -> float | None:
    total = len(range(start // interval, (end - 1) // interval + 1)) if end > start else 0
    return round(len(probed_buckets) / total, 4) if total else None


# ---------------------------------------------------------------- MP4 / MOV


AVC_TYPES = {b"avc1", b"avc3"}
HEVC_TYPES = {b"hvc1", b"hev1", b"dvh1", b"dvhe"}
MP4_TABLES = {b"stsd", b"stts", b"stsc", b"stsz", b"stz2", b"stco", b"co64"}


def iter_boxes(buf: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    pos = start
    while pos < end:
        if pos + 8 > end:
            raise Stop("unreadable", "truncated box header inside moov")
        size = int.from_bytes(buf[pos : pos + 4])
        typ = bytes(buf[pos + 4 : pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                raise Stop("unreadable", "truncated box header inside moov")
            size = int.from_bytes(buf[pos + 8 : pos + 16])
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            raise Stop("unreadable", f"invalid box {typ!r} inside moov")
        yield typ, pos + hdr, pos + size
        pos += size


def _u32(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off : off + 4])


def _table(body: bytes, header: int, entry: int, count_at: int, name: str, track: int) -> int:
    """校验表的盒子长度与条目数一致，返回条目数。"""
    if len(body) < header:
        raise Stop("unreadable", f"track {track}: {name} too short")
    n = _u32(body, count_at)
    if len(body) != header + n * entry:
        raise Stop(
            "unreadable",
            f"track {track}: {name} declares {n} entries but box holds {len(body) - header} bytes",
        )
    return n


@dataclass
class Mp4Track:
    index: int
    handler: bytes = b""
    timescale: int = 0
    tables: dict[bytes, bytes] = field(default_factory=dict)


def _parse_trak(moov: bytes, start: int, end: int, index: int) -> Mp4Track:
    t = Mp4Track(index)

    def walk(s: int, e: int) -> None:
        for typ, bs, be in iter_boxes(moov, s, e):
            if typ in (b"mdia", b"minf", b"stbl"):
                walk(bs, be)
            elif typ == b"hdlr" and be - bs >= 12:
                t.handler = bytes(moov[bs + 8 : bs + 12])
            elif typ == b"mdhd" and be - bs >= 24:
                t.timescale = _u32(moov, bs + 12) if moov[bs] == 0 else _u32(moov, bs + 20)
            elif typ in MP4_TABLES:
                t.tables[typ] = moov[bs:be]

    walk(start, end)
    return t


def _sample_entry(track: Mp4Track) -> tuple[bytes, int | None]:
    """返回第一个样本描述的类型与 NAL 长度前缀字节数（非 H.264/HEVC 时为 None）。"""
    stsd = track.tables.get(b"stsd", b"")
    if len(stsd) < 16:
        raise Stop("unreadable", f"track {track.index}: stsd too short")
    size = _u32(stsd, 8)
    typ = bytes(stsd[12:16])
    if size < 8 or 8 + size > len(stsd):
        raise Stop("unreadable", f"track {track.index}: invalid stsd entry")
    if typ not in AVC_TYPES | HEVC_TYPES:
        return typ, None
    # VisualSampleEntry：8 字节盒头 + 78 字节固定字段，之后是子盒子
    entry_start, entry_end = 8, 8 + size
    for ctyp, bs, be in iter_boxes(stsd, entry_start + 86, entry_end):
        if ctyp == b"avcC" and be - bs >= 5:
            return typ, (stsd[bs + 4] & 3) + 1
        if ctyp == b"hvcC" and be - bs >= 22:
            return typ, (stsd[bs + 21] & 3) + 1
    raise Stop("unreadable", f"track {track.index}: missing avcC/hvcC")


def _samples(track: Mp4Track, mdats: list[tuple[int, int]], file_size: int):
    """展开样本表，返回 (offsets, sizes, dts)；校验各表互相一致、数据落在 mdat 内。"""
    tb = track.tables
    i = track.index
    if b"stz2" in tb:
        raise Stop("unsupported", f"track {i}: stz2 sample size table")
    for name in (b"stts", b"stsc", b"stsz"):
        if name not in tb:
            raise Stop("unreadable", f"track {i}: missing {name.decode()}")
    if b"stco" not in tb and b"co64" not in tb:
        raise Stop("unreadable", f"track {i}: missing chunk offset table")

    stsz = tb[b"stsz"]
    if len(stsz) < 12:
        raise Stop("unreadable", f"track {i}: stsz too short")
    const = _u32(stsz, 4)
    count = _u32(stsz, 8)
    if const:
        if len(stsz) != 12:
            raise Stop("unreadable", f"track {i}: stsz size mismatch")
        sizes = [const] * count
    else:
        _table(stsz, 12, 4, 8, "stsz", i)
        sizes = list(struct.unpack_from(f">{count}I", stsz, 12))

    if b"co64" in tb:
        n = _table(tb[b"co64"], 8, 8, 4, "co64", i)
        chunks = list(struct.unpack_from(f">{n}Q", tb[b"co64"], 8))
    else:
        n = _table(tb[b"stco"], 8, 4, 4, "stco", i)
        chunks = list(struct.unpack_from(f">{n}I", tb[b"stco"], 8))

    n = _table(tb[b"stsc"], 8, 12, 4, "stsc", i)
    stsc = [struct.unpack_from(">III", tb[b"stsc"], 8 + k * 12) for k in range(n)]
    n = _table(tb[b"stts"], 8, 8, 4, "stts", i)
    stts = [struct.unpack_from(">II", tb[b"stts"], 8 + k * 8) for k in range(n)]

    if sum(c for c, _ in stts) != count:
        raise Stop("unreadable", f"track {i}: stts sample count differs from stsz")
    if count and (not stsc or stsc[0][0] != 1):
        raise Stop("unreadable", f"track {i}: stsc does not start at chunk 1")

    offsets: list[int] = []
    idx = 0
    for k, (first, per_chunk, _) in enumerate(stsc):
        last = stsc[k + 1][0] - 1 if k + 1 < len(stsc) else len(chunks)
        if per_chunk == 0 or last < first or last > len(chunks):
            raise Stop("unreadable", f"track {i}: stsc entry {k} inconsistent with chunk table")
        for c in range(first - 1, last):
            off = chunks[c]
            start = off
            for _ in range(per_chunk):
                if idx >= count:
                    raise Stop("unreadable", f"track {i}: stsc describes more samples than stsz")
                offsets.append(off)
                off += sizes[idx]
                idx += 1
            if off > file_size:
                raise Stop("truncated", f"track {i}: sample data ends at {off} beyond file size")
            if not any(ms <= start and off <= me for ms, me in mdats):
                raise Stop("unreadable", f"track {i}: chunk at {start} lies outside mdat")
    if idx != count:
        raise Stop("unreadable", f"track {i}: stsc describes fewer samples than stsz")

    dts = []
    t = 0
    for c, delta in stts:
        for _ in range(c):
            dts.append(t)
            t += delta
    return offsets, sizes, dts


def scan_mp4(r: Reader, interval: int) -> ScanResult:
    res = ScanResult("mp4")
    size = r.size
    pos = 0
    moov: bytes | None = None
    mdats: list[tuple[int, int]] = []
    while pos + 8 <= size:
        h = r.read(pos, 16)
        box_size = _u32(h, 0)
        typ = h[4:8]
        hdr = 8
        if box_size == 1 and len(h) >= 16:
            box_size = int.from_bytes(h[8:16])
            hdr = 16
        elif box_size == 0:
            box_size = size - pos
        complete = moov is not None and bool(mdats)
        if box_size < hdr or not all(0x20 <= c < 0x7F for c in typ):
            if complete:
                break  # 文件尾的残余字节，不影响判定
            if pos == 0:
                raise Stop("unsupported", "content is not ISO BMFF")
            raise Stop("unreadable", f"invalid top-level box at {pos}")
        if typ == b"moof":
            raise Stop("unsupported", "fragmented MP4")
        end = pos + box_size
        if end > size:
            if complete:
                break
            raise Stop("truncated", f"box {typ.decode()} ends at {end} beyond file size {size}")
        if typ == b"moov":
            if box_size > MAX_META_BYTES:
                raise Stop("unreadable", "moov too large")
            moov = r.read(pos + hdr, box_size - hdr)
        elif typ == b"mdat":
            mdats.append((pos + hdr, end))
        pos = end
    if moov is None:
        raise Stop("unreadable", "no moov box")
    if not mdats:
        raise Stop("unreadable", "no mdat box")

    tracks = [
        _parse_trak(moov, s, e, k)
        for k, (typ, s, e) in enumerate(
            t for t in iter_boxes(moov, 0, len(moov)) if t[0] == b"trak"
        )
    ]
    video = None
    video_reason = "no video track"
    for t in tracks:
        if not t.tables:
            continue
        offsets, sizes, dts = _samples(t, mdats, size)  # 每条轨都校验，音轨索引损坏也能发现
        if t.handler == b"vide" and video is None:
            typ, lsz = _sample_entry(t)
            if lsz is None:
                video_reason = f"video codec {typ.decode(errors='replace')} not supported"
            elif not t.timescale:
                raise Stop("unreadable", f"track {t.index}: zero timescale")
            else:
                video = (typ in HEVC_TYPES, lsz, t.timescale, offsets, sizes, dts)
    if video is None:
        raise Stop("unsupported", video_reason)

    hevc, lsz, timescale, offsets, sizes, dts = video
    order = sorted(range(len(offsets)), key=offsets.__getitem__)
    res.nal_check = True
    res.anchors = [(offsets[k], dts[k] / timescale) for k in order]

    probes: list[Probe] = []
    probed: set[int] = set()
    for k in order:
        off, sz = offsets[k], sizes[k]
        bucket = off // interval
        if bucket in probed or sz < lsz + 2:
            continue
        probed.add(bucket)
        buf = r.read(off, min(sz, 256))
        probes.append(Probe(off, nal_ok(buf, sz, lsz, hevc), zero=not any(buf)))

    region = (min(s for s, _ in mdats), max(e for _, e in mdats))
    res.ranges = build_ranges(probes, *region)
    res.coverage = coverage(probed, *region, interval)
    return res


# ---------------------------------------------------------------- Matroska


EBML_ID = 0x1A45DFA3
SEGMENT_ID = 0x18538067
CLUSTER_ID = 0x1F43B675
INFO_ID = 0x1549A966
TRACKS_ID = 0x1654AE6B
TOP_IDS = {
    0x114D9B74,  # SeekHead
    INFO_ID,
    TRACKS_ID,
    0x1C53BB6B,  # Cues
    CLUSTER_ID,
    0x1254C367,  # Tags
    0x1941A469,  # Attachments
    0x1043A770,  # Chapters
    0xEC,  # Void
    0xBF,  # CRC-32
}
SIMPLEBLOCK_ID = 0xA3
BLOCKGROUP_ID = 0xA0
UNKNOWN = -1
MKV_CHUNK = 16384
CHAIN_HOPS = 4  # 候选块头要连续成立的块数；每块约有 1e-4 的概率被随机数据凑出


def read_vint(buf: bytes, pos: int, keep_marker: bool) -> tuple[int, int] | None:
    """读 EBML 变长整数，返回 (值, 字节数)；大小全 1 时值为 UNKNOWN。"""
    if pos >= len(buf) or buf[pos] == 0:
        return None
    length = 9 - buf[pos].bit_length()
    if pos + length > len(buf):
        return None
    raw = int.from_bytes(buf[pos : pos + length])
    if keep_marker:
        return raw, length
    value = raw & ((1 << (7 * length)) - 1)
    if value == (1 << (7 * length)) - 1:
        value = UNKNOWN
    return value, length


def read_element(buf: bytes, pos: int) -> tuple[int, int, int] | None:
    """返回 (id, size, 头长度)；无效时为 None。"""
    eid = read_vint(buf, pos, keep_marker=True)
    if eid is None or eid[1] > 4:
        return None
    size = read_vint(buf, pos + eid[1], keep_marker=False)
    if size is None:
        return None
    return eid[0], size[0], eid[1] + size[1]


def iter_children(buf: bytes, start: int, end: int) -> Iterator[tuple[int, int, int]]:
    pos = start
    while pos < end:
        e = read_element(buf, pos)
        if e is None or e[1] == UNKNOWN or pos + e[2] + e[1] > end:
            raise Stop("unreadable", "invalid element inside Matroska header")
        yield e[0], pos + e[2], pos + e[2] + e[1]
        pos += e[2] + e[1]


@dataclass
class Cluster:
    start: int
    data_start: int
    end: int
    timecode: int | None


@dataclass
class MkvTrack:
    kind: int = 0
    codec: str = ""
    private: bytes = b""
    encoded: bool = False


def _parse_tracks(body: bytes) -> dict[int, MkvTrack]:
    tracks = {}
    for eid, s, e in iter_children(body, 0, len(body)):
        if eid != 0xAE:  # TrackEntry
            continue
        number = 0
        t = MkvTrack()
        for cid, cs, ce in iter_children(body, s, e):
            if cid == 0xD7:
                number = int.from_bytes(body[cs:ce])
            elif cid == 0x83:
                t.kind = int.from_bytes(body[cs:ce])
            elif cid == 0x86:
                t.codec = body[cs:ce].decode("ascii", errors="replace")
            elif cid == 0x63A2:
                t.private = bytes(body[cs:ce])
            elif cid == 0x6D80:
                t.encoded = True
        tracks[number] = t
    return tracks


def _resync_cluster(r: Reader, start: int, end: int) -> int | None:
    """从 start 起向后找下一个结构有效的 Cluster。"""
    pattern = CLUSTER_ID.to_bytes(4)
    pos = start
    while pos < end:
        buf = r.read(pos, min(1 << 20, end - pos) + 3)
        k = buf.find(pattern)
        while k != -1:
            c = pos + k
            h = r.read(c, 48)
            e = read_element(h, 0)
            if e and e[1] != UNKNOWN and c + e[2] + e[1] <= end:
                child = read_element(h, e[2])
                if child and child[0] in (0xE7, 0xBF):
                    return c
            k = buf.find(pattern, k + 1)
        pos += 1 << 20
    return None


def _cluster_timecode(h: bytes, hl: int) -> int | None:
    pos = hl
    for _ in range(2):  # 允许先出现一个 CRC-32
        e = read_element(h, pos)
        if e is None:
            return None
        eid, size, ehl = e
        if eid == 0xE7 and 0 < size <= 8 and pos + ehl + size <= len(h):
            return int.from_bytes(h[pos + ehl : pos + ehl + size])
        if eid != 0xBF:
            return None
        pos += ehl + size
    return None


class _MkvProber:
    def __init__(
        self, r: Reader, tracks: dict[int, MkvTrack], video: tuple[int, int, bool] | None
    ) -> None:
        self.r = r
        self.tracks = tracks
        self.video = video  # (轨道号, NAL 长度前缀字节数, 是否 HEVC)
        self.buf_start = 0
        self.buf = b""

    def get(self, pos: int, n: int) -> bytes:
        if self.buf_start <= pos and pos + n <= self.buf_start + len(self.buf):
            return self.buf[pos - self.buf_start : pos - self.buf_start + n]
        return self.r.read(pos, n)

    def _block_ok(self, h: bytes, pos: int, block_size: int) -> bool:
        """校验 Block 头的轨道号；视频块再做 NAL 检查。"""
        tn = read_vint(h, pos, keep_marker=False)
        if tn is None or tn[0] not in self.tracks or pos + tn[1] + 3 > len(h):
            return False
        if self.video and tn[0] == self.video[0] and not h[pos + tn[1] + 2] & 0x06:
            payload = h[pos + tn[1] + 3 :]
            return nal_ok(payload, block_size - tn[1] - 3, self.video[1], self.video[2])
        return True

    def chain(self, c: int, cl: Cluster) -> bool:
        """从候选位置 c 起连跳 CHAIN_HOPS 个块（或正好跳到 Cluster 结尾），每块都校验轨道号与 NAL。

        随机数据偶尔能凑出一两个像块头的字节，所以链上任何一处不成立都只说明 c 不是块头，
        不说明数据损坏；找不到任何有效链才算抽查失败。
        """
        pos = c
        for _ in range(CHAIN_HOPS):
            if pos == cl.end:
                return True
            h = self.get(pos, 64)
            e = read_element(h, 0)
            if e is None:
                return False
            eid, size, hl = e
            if size == UNKNOWN or pos + hl + size > cl.end:
                return False
            if eid == SIMPLEBLOCK_ID:
                ok = self._block_ok(h, hl, size)
            elif eid == BLOCKGROUP_ID:
                child = read_element(h, hl)
                if child is None or child[0] != 0xA1:
                    return False
                ok = self._block_ok(h, hl + child[2], child[1])
            else:
                return False
            if not ok:
                return False
            pos += hl + size
        return True

    def probe(self, p: int, cl: Cluster, interval: int) -> Probe | None:
        stop = min(p + interval, cl.end)
        pos = p
        all_zero = True
        while pos < stop:
            n = min(MKV_CHUNK, stop - pos)
            self.buf_start, self.buf = pos, self.r.read(pos, n + 64)
            if any(self.buf[:n]):
                all_zero = False
            for m in re.finditer(rb"[\xa0\xa3]", self.buf[:n]):
                if self.chain(pos + m.start(), cl):
                    return Probe(p, True)
            pos += n
        if stop == cl.end and stop - p < interval:
            return None  # 抽查点之后到 Cluster 结尾没有块头，无法判断
        return Probe(p, False, zero=all_zero)


def scan_mkv(r: Reader, interval: int) -> ScanResult:
    res = ScanResult("mkv")
    size = r.size
    head = r.read(0, 64)
    e = read_element(head, 0)
    if e is None or e[0] != EBML_ID or e[1] == UNKNOWN:
        raise Stop("unsupported", "content is not Matroska")
    seg_pos = e[2] + e[1]
    e = read_element(r.read(seg_pos, 16), 0)
    if e is None or e[0] != SEGMENT_ID:
        raise Stop("unreadable", "missing Segment")
    seg_data = seg_pos + e[2]
    seg_end = size if e[1] == UNKNOWN else seg_data + e[1]
    if seg_end > size:
        raise Stop("truncated", f"Segment ends at {seg_end} beyond file size {size}")

    clusters: list[Cluster] = []
    breaks: list[Range] = []
    timecode_scale = 1_000_000
    tracks: dict[int, MkvTrack] | None = None
    pos = seg_data
    while pos + 2 <= seg_end:
        h = r.read(pos, 48)
        e = read_element(h, 0)
        if e and e[0] == CLUSTER_ID and e[1] == UNKNOWN:
            raise Stop("unsupported", "unknown-size Cluster")
        if e and e[0] in TOP_IDS and e[1] != UNKNOWN and pos + e[2] + e[1] > size:
            raise Stop("truncated", f"element at {pos} ends beyond file size {size}")
        if e is None or e[0] not in TOP_IDS or e[1] == UNKNOWN or pos + e[2] + e[1] > seg_end:
            if not clusters:
                raise Stop("unreadable", f"invalid top-level element at {pos}")
            nxt = _resync_cluster(r, pos + 1, seg_end)
            breaks.append(Range(pos, nxt if nxt is not None else seg_end, 1, zero=not any(h)))
            if nxt is None:
                break
            pos = nxt
            continue
        eid, esize, hl = e
        end = pos + hl + esize
        if eid == CLUSTER_ID:
            clusters.append(Cluster(pos, pos + hl, end, _cluster_timecode(h, hl)))
        elif eid in (INFO_ID, TRACKS_ID) and not clusters:
            if esize > MAX_META_BYTES:
                raise Stop("unreadable", "Matroska header element too large")
            body = r.read(pos + hl, esize)
            if eid == TRACKS_ID:
                tracks = _parse_tracks(body)
            else:
                for cid, cs, ce in iter_children(body, 0, len(body)):
                    if cid == 0x2AD7B1:
                        timecode_scale = int.from_bytes(body[cs:ce])
        pos = end
    if tracks is None:
        raise Stop("unsupported", "no Tracks before first Cluster")
    if not clusters:
        raise Stop("unreadable", "no Cluster")

    video = None
    for number, t in tracks.items():
        if t.kind != 1 or t.encoded:
            continue
        if t.codec == "V_MPEG4/ISO/AVC" and len(t.private) >= 5:
            video = (number, (t.private[4] & 3) + 1, False)
        elif t.codec == "V_MPEGH/ISO/HEVC" and len(t.private) >= 22:
            video = (number, (t.private[21] & 3) + 1, True)
        if video:
            break
    res.nal_check = video is not None
    res.anchors = [
        (c.start, c.timecode * timecode_scale / 1e9) for c in clusters if c.timecode is not None
    ]

    prober = _MkvProber(r, tracks, video)
    starts = [c.start for c in clusters]
    first, last_end = clusters[0].start, clusters[-1].end
    probes: list[Probe] = []
    probed: set[int] = set()
    for b in range(first - first % interval, last_end, interval):
        p = max(b, first)
        cl = clusters[bisect.bisect_right(starts, p) - 1]
        if p >= cl.end:
            continue  # 落在 Cluster 之间的其他元素里
        p = max(p, cl.data_start)
        probe = prober.probe(p, cl, interval)
        if probe is not None:
            probes.append(probe)
            probed.add(b // interval)

    res.ranges = merge_ranges(build_ranges(probes, first, last_end) + breaks)
    res.coverage = coverage(probed, first, last_end, interval)
    return res


# ---------------------------------------------------------------- MPEG-TS


TS_PROBE_PACKETS = 32  # 每个抽查点读取的包数，约 6 KiB


def _ts_window(buf: bytes, base: int, packet: int) -> tuple[bool, list[tuple[int, float]]]:
    """检查一段包：同步字节、错误标志、各 PID 的连续计数器；顺带取 PES 的 PTS。"""
    last_cc: dict[int, int] = {}
    pts = []
    for q in range(0, len(buf) - 187, packet):
        if buf[q] != 0x47:
            return False, []
        b1, b2, b3 = buf[q + 1], buf[q + 2], buf[q + 3]
        if b1 & 0x80:  # transport_error_indicator
            return False, []
        pid = ((b1 & 0x1F) << 8) | b2
        afc = (b3 >> 4) & 3
        if afc == 0:
            return False, []
        payload = q + 4
        discontinuity = False
        if afc & 2:
            af_len = buf[q + 4]
            if af_len > 183:
                return False, []
            discontinuity = af_len > 0 and bool(buf[q + 5] & 0x80)
            payload += 1 + af_len
        if pid == 0x1FFF or not afc & 1:
            continue
        cc = b3 & 0x0F
        prev = last_cc.get(pid)
        if prev is not None and not discontinuity and cc not in (prev, (prev + 1) & 0x0F):
            return False, []
        last_cc[pid] = cc
        if (
            b1 & 0x40
            and payload + 14 <= q + 188
            and buf[payload : payload + 3] == b"\x00\x00\x01"
            and 0xC0 <= buf[payload + 3] <= 0xEF
            and buf[payload + 7] & 0x80
        ):
            p = buf[payload + 9 : payload + 14]
            value = ((p[0] >> 1) & 7) << 30 | p[1] << 22 | (p[2] >> 1) << 15 | p[3] << 7 | p[4] >> 1
            pts.append((base + q, value / 90000))
    return True, pts


def scan_ts(r: Reader, interval: int) -> ScanResult:
    res = ScanResult("ts", absolute_time=True)
    head = r.read(0, 192 * 9)
    align = None
    for packet in (188, 192):
        for o in range(packet):
            idx = [o + k * packet for k in range(8)]
            if idx[-1] < len(head) and all(head[i] == 0x47 for i in idx):
                align = (o, packet)
                break
        if align:
            break
    if align is None:
        raise Stop("unsupported", "content is not MPEG-TS")
    o, packet = align
    total = (r.size - o) // packet
    probes: list[Probe] = []
    probed: set[int] = set()
    for b in range(0, r.size, interval):
        k0 = max(0, -(-(b - o) // packet))
        if k0 >= total:
            break
        k1 = min(k0 + TS_PROBE_PACKETS, total)
        start = o + k0 * packet
        buf = r.read(start, (k1 - k0) * packet)
        ok, pts = _ts_window(buf, start, packet)
        probes.append(Probe(start, ok, zero=not ok and not any(buf)))
        probed.add(b // interval)
        res.anchors.extend(pts)
    res.anchors.sort()
    res.nal_check = False
    res.ranges = build_ranges(probes, o, o + total * packet)
    res.coverage = coverage(probed, 0, r.size, interval)
    return res


# ---------------------------------------------------------------- 第三层


def decode_window(res: ScanResult, rg: Range) -> tuple[float, float] | None:
    if not res.anchors:
        return None
    offsets = [a[0] for a in res.anchors]
    i = bisect.bisect_right(offsets, rg.start) - 1
    t0 = res.anchors[max(i, 0)][1]
    j = bisect.bisect_left(offsets, rg.end)
    t1 = res.anchors[j][1] if j < len(res.anchors) else t0 + DECODE_MAX_S
    if t1 < t0:  # PTS 回绕等情况
        t1 = t0 + DECODE_MAX_S
    ss = max(0.0, t0 - DECODE_MARGIN_S)
    return ss, min(t1 - t0 + 2 * DECODE_MARGIN_S, DECODE_MAX_S)


def count_decode_errors(path: Path, ss: float, dur: float, absolute: bool) -> int:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
    if absolute:
        cmd += ["-seek_timestamp", "1"]
    cmd += ["-ss", f"{ss:.3f}", "-i", str(path), "-t", f"{dur:.3f}"]
    cmd += ["-map", "0:v?", "-map", "0:a?", "-f", "null", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT_S)
    lines = [ln for ln in p.stderr.decode(errors="replace").splitlines() if ln.strip()]
    return max(len(lines), 1 if p.returncode else 0)


def confirm(path: Path, res: ScanResult) -> None:
    """第三层：逐个复查可疑区间，有一个确认即判 corrupt。"""
    n = len(res.ranges)
    zero = sum(r.zero for r in res.ranges)
    summary = f"{n} suspicious range(s)" + (f", {zero} zero-filled" if zero else "")
    for rg in res.ranges[:MAX_DECODE_RANGES]:
        window = decode_window(res, rg)
        if window is None:
            res.verdict, res.reason = "suspect", f"{summary}; no timestamps for decode check"
            return
        try:
            rg.decode_errors = count_decode_errors(path, *window, res.absolute_time)
        except subprocess.TimeoutExpired:
            res.verdict, res.reason = "error", f"{summary}; ffmpeg decode timed out"
            return
        if rg.decode_errors >= DECODE_ERROR_THRESHOLD:
            res.verdict = "corrupt"
            res.reason = f"{summary}; decode errors at {rg.start}-{rg.end}"
            return
    res.verdict, res.reason = "suspect", f"{summary}; decode check found no errors"


# ---------------------------------------------------------------- 扫描主流程


SCANNERS = {**dict.fromkeys(MP4_EXTS, scan_mp4), **dict.fromkeys(MKV_EXTS, scan_mkv)}
SCANNERS.update(dict.fromkeys(TS_EXTS, scan_ts))


def scan_file(path: Path, interval: int) -> tuple[ScanResult, int]:
    scanner = SCANNERS[path.suffix.lower()]
    bytes_read = 0
    try:
        with Reader(path) as r:
            try:
                res = scanner(r, interval)
            except Stop as s:
                res = ScanResult(scanner.__name__.removeprefix("scan_"), s.verdict, s.reason)
            bytes_read = r.bytes_read
    except OSError as e:
        return ScanResult("", "error", f"{type(e).__name__}: {e}"), bytes_read
    if res.ranges:
        confirm(path, res)
    elif res.verdict == "ok" and not res.nal_check and res.container != "ts":
        res.reason = "container-level check only"
    return res, bytes_read


def iter_files(root: Path, whitelist_only: bool) -> Iterator[Path]:
    """递归列出文件，跳过隐藏项与符号链接，按名称排序。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name.startswith(".") or p.is_symlink():
                continue
            if not whitelist_only or p.suffix.lower() in WHITELIST:
                yield p


def load_results(path: Path) -> dict[str, dict]:
    """读结果文件，同一路径以最后一行为准；解析失败的行（如中断写入的末行）忽略。"""
    results: dict[str, dict] = {}
    if not path.exists():
        return results
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
                results[rec["path"]] = rec
            except json.JSONDecodeError, KeyError, TypeError:
                continue
    return results


def is_current(rec: dict | None, st: os.stat_result) -> bool:
    return (
        rec is not None
        and rec.get("version") == SCANNER_VERSION
        and rec.get("size") == st.st_size
        and rec.get("mtime_ns") == st.st_mtime_ns
        and rec.get("verdict") != "error"
    )


def _fmt_duration(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def cmd_scan(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2
    if shutil.which("ffmpeg") is None:
        print("error: ffmpeg not found on PATH", file=sys.stderr)
        return 2
    out = Path(args.out or f"scan-media-integrity-{root.name}.jsonl").resolve()
    if out.is_relative_to(root):
        print(f"error: results file must be outside the target directory: {out}", file=sys.stderr)
        return 2
    interval = args.interval_kib * 1024
    previous = load_results(out)
    files = list(iter_files(root, whitelist_only=True))
    todo = []
    for p in files:
        rel = p.relative_to(root).as_posix()
        if not is_current(previous.get(rel), p.stat()):
            todo.append((p, rel))
    print(
        f"{len(files)} video file(s), {len(files) - len(todo)} already scanned, "
        f"{len(todo)} to scan; results: {out}",
        file=sys.stderr,
    )
    counts: dict[str, int] = {}
    started = time.monotonic()
    try:
        with out.open("a+b") as f:
            # 上次中断留下的残缺末行没有换行，先补上，免得新记录接在它后面一起作废
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            for i, (p, rel) in enumerate(todo, 1):
                st = p.stat()
                t = time.monotonic()
                res, bytes_read = scan_file(p, interval)
                elapsed = time.monotonic() - t
                rec = {
                    "path": rel,
                    "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "container": res.container,
                    "verdict": res.verdict,
                    "reason": res.reason,
                    "ranges": [rg.as_dict() for rg in res.ranges],
                    "interval": interval,
                    "coverage": res.coverage,
                    "nal_check": res.nal_check,
                    "bytes_read": bytes_read,
                    "elapsed_s": round(elapsed, 3),
                    "version": SCANNER_VERSION,
                    "scanned_at": datetime.datetime.now()
                    .astimezone()
                    .isoformat(timespec="seconds"),
                }
                f.write((json.dumps(rec, ensure_ascii=False) + "\n").encode())
                f.flush()
                counts[res.verdict] = counts.get(res.verdict, 0) + 1
                avg = (time.monotonic() - started) / i
                print(
                    f"[{i}/{len(todo)}] {res.verdict:<11} {rel} ({elapsed:.1f}s, "
                    f"ETA {_fmt_duration(avg * (len(todo) - i))})",
                    file=sys.stderr,
                )
    except KeyboardInterrupt:
        print("interrupted; finished files are saved, rerun to resume", file=sys.stderr)
        return 130
    summary = ", ".join(f"{v}={counts[v]}" for v in VERDICT_ORDER if v in counts)
    print(f"done: {summary or 'nothing to scan'}", file=sys.stderr)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    results = load_results(Path(args.file))
    if not results:
        print("no results")
        return 0
    counts: dict[str, int] = {}
    per_ext: dict[str, list[dict]] = {}
    for rec in results.values():
        counts[rec["verdict"]] = counts.get(rec["verdict"], 0) + 1
        per_ext.setdefault(Path(rec["path"]).suffix.lower(), []).append(rec)
    print("verdicts: " + ", ".join(f"{v}={counts[v]}" for v in VERDICT_ORDER if v in counts))
    print("\nprobe cost by extension (bytes_read / size, elapsed):")
    for ext, recs in sorted(per_ext.items()):
        sized = [r for r in recs if r["size"]]
        ratio = sum(r["bytes_read"] / r["size"] for r in sized) / len(sized) if sized else 0
        mean_t = sum(r["elapsed_s"] for r in recs) / len(recs)
        print(f"  {ext:<6} files={len(recs):<5} read={ratio:.3%} avg_time={mean_t:.1f}s")
    bad = [r for r in results.values() if r["verdict"] != "ok"]
    if bad:
        print("\nnon-ok files:")
    for rec in sorted(bad, key=lambda r: (VERDICT_ORDER.index(r["verdict"]), r["path"])):
        ranges = "; ".join(
            f"{g['start']}-{g['end']}{' zero' if g['zero'] else ''}" for g in rec["ranges"][:3]
        )
        more = f" (+{len(rec['ranges']) - 3} more)" if len(rec["ranges"]) > 3 else ""
        print(f"  {rec['verdict']:<11} {rec['path']}\n      {rec['reason']}")
        if ranges:
            print(f"      ranges: {ranges}{more}")
    return 0


def cmd_census(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    stats: dict[str, list[int]] = {}
    for p in iter_files(root, whitelist_only=False):
        ext = p.suffix.lower() or "(none)"
        s = stats.setdefault(ext, [0, 0])
        s[0] += 1
        s[1] += p.stat().st_size
    print("  ext       files        GiB  (* = scanned)")
    for ext, (n, total) in sorted(stats.items(), key=lambda kv: -kv[1][1]):
        mark = "*" if ext in WHITELIST else " "
        print(f"{mark} {ext:<8} {n:>6} {total / 2**30:>10.2f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("scan", help="scan whitelisted videos under ROOT")
    p.add_argument("root")
    p.add_argument("--out", help="results JSONL (default: ./scan-media-integrity-<root>.jsonl)")
    p.add_argument("--interval-kib", type=int, default=DEFAULT_INTERVAL_KIB)
    p.set_defaults(func=cmd_scan)
    p = sub.add_parser("report", help="summarize a results JSONL")
    p.add_argument("file")
    p.set_defaults(func=cmd_report)
    p = sub.add_parser("census", help="count files and sizes by extension under ROOT")
    p.add_argument("root")
    p.set_defaults(func=cmd_census)
    args = parser.parse_args(argv)
    if getattr(args, "interval_kib", 1) <= 0:
        parser.error("--interval-kib must be positive")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
