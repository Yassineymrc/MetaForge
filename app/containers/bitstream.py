"""Metadata stored inside encoded video (not in the container), located and overwritten in place.

Three kinds are handled, in any container whose media bytes can be addressed:

* H.264 / HEVC ``user_data_unregistered`` SEI messages with a known UUID: the x264 / x265 settings string and the
  AVCHD camera record ("MDPM": recording date and time, GPS position, camera make) that camcorders write into
  every access unit.
* MPEG-1 / MPEG-2 ``user_data`` (start code ``00 00 01 B2``): encoder identification. Caption and format data
  (ATSC "GA94", "DTG1", DVD "CC") are recognised and never touched.

Occurrences are found with fast byte searches over the media ranges and then validated and measured in the
*elementary stream* domain through a segmenter, because transport-stream packets and program-stream PES packets
cut the stream into pieces. Nothing is ever inserted or removed: bytes are overwritten with filler that cannot
form a start code, emulation-prevention bytes and zero bytes stay where they are, so every size and offset is
unchanged and the decoded picture is identical. Callers verify that by comparing decoded frames, and by hashing
the media data with the overwritten bytes put back (``undo`` records).
"""
from __future__ import annotations

import bisect
import mmap
import struct
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

from app.core.models import Cancelled, MalformedFile, UnsupportedOperation

UUID_X264 = bytes.fromhex("dc45e9bde6d948b7962cd820d923eeef")
UUID_X265 = bytes.fromhex("2ca2de09b51747dbbb55a4fe7fc2fc4e")
UUID_MDPM = bytes.fromhex("17ee8c60f84d11d98cd60800200c9a66")
KNOWN_UUIDS = {UUID_X264: ("x264", "EncoderInfo (x264, bitstream SEI)"),
               UUID_X265: ("x265", "EncoderInfo (x265, bitstream SEI)"),
               UUID_MDPM: ("mdpm", "CameraRecord (AVCHD date / GPS, bitstream SEI)")}
USER_DATA = b"\x00\x00\x01\xb2"
SEQUENCE_HEADER = b"\x00\x00\x01\xb3"
PROTECTED_USER_DATA = (b"GA94", b"DTG1", b"CC\x01", b"CC\x00")       # captions, AFD, bar data: content, not metadata
FILL_TEXT, FILL_BINARY = 0x20, 0xFF
MAKERS = {0x0103: "Panasonic", 0x0108: "Sony", 0x1011: "Canon", 0x1104: "JVC"}
Pieces = list[tuple[int, int]]          # (file offset, length) runs, in elementary-stream order


# ====================================================================== segmenters (elementary-stream view)
class Linear:
    """Media bytes are contiguous inside each range (Matroska clusters, AVI 'movi', MXF essence, raw streams)."""
    split = False

    def __init__(self, mm, ranges: list[tuple[int, int]]):
        self.mm = mm
        self.ranges = sorted(ranges)
        self._starts = [r[0] for r in self.ranges]

    def _range(self, pos: int) -> Optional[tuple[int, int]]:
        i = bisect.bisect_right(self._starts, pos) - 1
        if i >= 0 and pos < self.ranges[i][1]:
            return self.ranges[i]
        return None

    def video(self, pos: int) -> bool:
        return self._range(pos) is not None

    def forward(self, pos: int, limit: int) -> Pieces:
        r = self._range(pos)
        return [(pos, min(limit, r[1] - pos))] if r is not None and limit > 0 else []

    def back(self, pos: int, n: int) -> Pieces:
        r = self._range(pos - 1) if pos > 0 else None
        return [(max(r[0], pos - n), pos - max(r[0], pos - n))] if r is not None else []

    def boundaries(self) -> Iterator[tuple[int, int]]:
        return iter(())


class TsSegmenter:
    """MPEG transport stream: 188-byte packets (192 with the M2TS time-code prefix, 204 with FEC)."""
    split = True

    def __init__(self, mm, psize: int, shift: int):
        self.mm, self.psize, self.shift, self.size = mm, psize, shift, len(mm)

    def _packet(self, k: int) -> Optional[tuple[int, bool, int, int]]:
        """(pid, payload unit start, payload start, payload end) of packet k; None when k is not a packet."""
        start = k * self.psize + self.shift
        if k < 0 or start + 188 > self.size or self.mm[start] != 0x47:
            return None
        b1, b2, b3 = self.mm[start + 1], self.mm[start + 2], self.mm[start + 3]
        afc = (b3 >> 4) & 3
        end = start + 188
        p = start + 4
        if afc == 3:
            p = min(end, p + 1 + self.mm[p])
        elif afc != 1:
            p = end
        return ((b1 & 0x1F) << 8) | b2, bool(b1 & 0x40), p, end

    def _same_pid(self, k: int, pid: int, step: int) -> Optional[int]:
        for _ in range(50000):
            k += step
            if k < 0 or k * self.psize + self.shift + 188 > self.size:
                return None
            pk = self._packet(k)
            if pk is not None and pk[0] == pid:
                return k
        return None

    def _locate(self, pos: int) -> Optional[tuple[int, tuple[int, bool, int, int]]]:
        k = pos // self.psize
        pk = self._packet(k)
        if pk is None or not pk[2] <= pos < pk[3]:
            return None
        return k, pk

    def video(self, pos: int) -> bool:
        loc = self._locate(pos)
        if loc is None:
            return False
        k, pk = loc
        pid = pk[0]
        for _ in range(200000):                        # back to the packet that starts this PES packet
            if pk[1]:
                head = bytes(self.mm[pk[2]:pk[2] + 4])
                return head[:3] == b"\x00\x00\x01" and 0xE0 <= head[3] <= 0xEF
            k = self._same_pid(k, pid, -1)
            if k is None:
                return False
            pk = self._packet(k)
        return False

    def forward(self, pos: int, limit: int) -> Pieces:
        loc = self._locate(pos)
        if loc is None or limit <= 0:
            return []
        k, pk = loc
        pid = pk[0]
        out = [(pos, min(limit, pk[3] - pos))]
        limit -= out[0][1]
        while limit > 0:
            k = self._same_pid(k, pid, 1)
            if k is None:
                break
            pk = self._packet(k)
            if pk[1]:                                  # a new PES packet starts here: the access unit is over
                break
            n = min(limit, pk[3] - pk[2])
            if n > 0:
                out.append((pk[2], n))
                limit -= n
        return out

    def back(self, pos: int, n: int) -> Pieces:
        loc = self._locate(pos - 1) if pos > 0 else None
        if loc is None:
            return []
        k, pk = loc
        pid = pk[0]
        start = max(pk[2], pos - n)
        out = [(start, pos - start)]
        got = pos - start
        while got < n and not pk[1]:
            k = self._same_pid(k, pid, -1)
            if k is None:
                break
            pk = self._packet(k)
            take = min(n - got, pk[3] - pk[2])
            if take > 0:
                out.insert(0, (pk[3] - take, take))
                got += take
        return out

    def boundaries(self) -> Iterator[tuple[int, int]]:
        """(end of a payload, start of the next payload of the same PID) wherever a payload ends with a byte
        that could begin a start code that is cut in two."""
        psize, last = self.psize, self.shift + 187
        block = psize * 65536
        pos = 0
        while pos < self.size:
            tail = self.mm[pos:pos + block][last::psize]
            for value in (b"\x00", b"\x01"):
                i = tail.find(value)
                while i >= 0:
                    k = pos // psize + i
                    pk = self._packet(k)
                    if pk is not None and pk[3] > pk[2]:
                        nxt = self._same_pid(k, pk[0], 1)
                        if nxt is not None:
                            npk = self._packet(nxt)
                            if not npk[1] and npk[3] > npk[2]:
                                yield pk[3], npk[2]
                    i = tail.find(value, i + 1)
            pos += block


@dataclass
class PsStream:
    stream_id: int
    sub_id: Optional[int] = None        # sub-stream id inside private stream 1
    packets: int = 0
    bytes: int = 0
    first: int = 0                      # file offset of its first PES packet


class PsIndex:
    """MPEG program stream (MPG, VOB, MPEG-1 system stream): packs, system headers and PES packets."""

    def __init__(self, path: str, cancel=None):
        self.path = str(path)
        self.payloads: list[tuple[int, int, int]] = []          # (start, end, stream id) of video PES payloads
        self.streams: dict[tuple[int, Optional[int]], PsStream] = {}
        self.packs = 0
        self.mpeg2 = False
        self.mux_rate = 0
        self.system_headers = 0
        self.padding = 0                                        # bytes in padding-stream packets
        self.psm: list[tuple[int, int]] = []                    # program stream maps: (offset, size)
        self.start = 0
        self.end = 0                                            # end of the last parsed structure
        with open(self.path, "rb") as f:
            self.size = f.seek(0, 2)
            if self.size < 12:
                raise MalformedFile("Not an MPEG program stream")
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                self._walk(mm, cancel)
            finally:
                mm.close()
        if not self.packs or not self.streams:
            raise MalformedFile("Not an MPEG program stream")
        self._starts = [p[0] for p in self.payloads]

    def _walk(self, mm, cancel) -> None:
        size = self.size
        pos = mm.find(b"\x00\x00\x01\xba", 0, min(size, 1 << 20))
        if pos < 0:
            raise MalformedFile("Not an MPEG program stream")
        self.start = pos
        n = 0
        while pos + 4 <= size:
            if mm[pos] or mm[pos + 1] or mm[pos + 2] != 1:
                nxt = mm.find(b"\x00\x00\x01", pos + 1)       # resynchronise, however far the next start code is
                if nxt < 0:
                    break
                pos = nxt
                continue
            code = mm[pos + 3]
            if code == 0xBA:
                if pos + 14 > size:
                    break
                if mm[pos + 4] & 0xC0 == 0x40:
                    self.mpeg2 = True
                    if not self.mux_rate:
                        self.mux_rate = (int.from_bytes(mm[pos + 10:pos + 13], "big") >> 2) * 50
                    pos += 14 + (mm[pos + 13] & 7)
                else:
                    if not self.mux_rate:
                        self.mux_rate = ((int.from_bytes(mm[pos + 9:pos + 12], "big") >> 1) & 0x3FFFFF) * 50
                    pos += 12
                self.packs += 1
            elif code == 0xB9:
                pos += 4
            elif code >= 0xBB:
                if pos + 6 > size:
                    break
                end = pos + 6 + struct.unpack_from(">H", mm, pos + 4)[0]
                if end > size:
                    break
                if code == 0xBB:
                    self.system_headers += 1
                elif code == 0xBC:
                    self.psm.append((pos, end - pos))
                elif code == 0xBE:
                    self.padding += end - pos
                else:
                    start = self._payload_start(mm, pos, end, code)
                    sub = mm[start] if code == 0xBD and start < end else None
                    st = self.streams.get((code, sub))
                    if st is None:
                        st = self.streams[(code, sub)] = PsStream(code, sub, first=pos)
                    st.packets += 1
                    st.bytes += max(0, end - start)
                    if 0xE0 <= code <= 0xEF and start < end:
                        self.payloads.append((start, end, code))
                pos = end
            else:
                pos += 4                      # a video start code outside a PES packet: skip it
            self.end = pos
            n += 1
            if cancel and not n & 0x3FFF and cancel():
                raise Cancelled("Operation cancelled")

    @staticmethod
    def _payload_start(mm, pos: int, end: int, code: int) -> int:
        p = pos + 6
        if code == 0xBF:                                  # private stream 2: no PES header fields
            return p
        if p + 3 <= end and mm[p] & 0xC0 == 0x80:         # MPEG-2 PES header
            return min(end, p + 3 + mm[p + 2])
        while p < end and mm[p] == 0xFF:                  # MPEG-1: stuffing
            p += 1
        if p < end and mm[p] & 0xC0 == 0x40:              # STD buffer size
            p += 2
        if p < end:
            if mm[p] & 0xF0 == 0x20:
                p += 5
            elif mm[p] & 0xF0 == 0x30:
                p += 10
            else:
                p += 1
        return min(p, end)


class PsSegmenter:
    split = True

    def __init__(self, mm, index: PsIndex):
        self.mm, self.index = mm, index

    def _find(self, pos: int) -> int:
        i = bisect.bisect_right(self.index._starts, pos) - 1
        return i if i >= 0 and pos < self.index.payloads[i][1] else -1

    def video(self, pos: int) -> bool:
        return self._find(pos) >= 0

    def _next(self, i: int, step: int) -> int:
        sid = self.index.payloads[i][2]
        j = i + step
        while 0 <= j < len(self.index.payloads):
            if self.index.payloads[j][2] == sid:
                return j
            j += step
        return -1

    def forward(self, pos: int, limit: int) -> Pieces:
        i = self._find(pos)
        if i < 0 or limit <= 0:
            return []
        out = [(pos, min(limit, self.index.payloads[i][1] - pos))]
        limit -= out[0][1]
        while limit > 0:
            i = self._next(i, 1)
            if i < 0:
                break
            s, e, _sid = self.index.payloads[i]
            out.append((s, min(limit, e - s)))
            limit -= out[-1][1]
        return out

    def back(self, pos: int, n: int) -> Pieces:
        i = self._find(pos - 1) if pos > 0 else -1
        if i < 0:
            return []
        start = max(self.index.payloads[i][0], pos - n)
        out = [(start, pos - start)]
        got = pos - start
        while got < n:
            i = self._next(i, -1)
            if i < 0:
                break
            s, e, _sid = self.index.payloads[i]
            take = min(n - got, e - s)
            out.insert(0, (e - take, take))
            got += take
        return out

    def boundaries(self) -> Iterator[tuple[int, int]]:
        last: dict[int, int] = {}
        for i, (s, e, sid) in enumerate(self.index.payloads):
            if sid in last:
                pe = self.index.payloads[last[sid]][1]
                if self.mm[pe - 1] in (0, 1):
                    yield pe, s
            last[sid] = i


# ====================================================================== helpers on pieces
def _bytes(mm, pieces: Pieces) -> bytes:
    return b"".join(bytes(mm[o:o + n]) for o, n in pieces)


def _offset(pieces: Pieces, index: int) -> int:
    """File offset of elementary-stream byte `index` of `pieces`."""
    for o, n in pieces:
        if index < n:
            return o + index
        index -= n
    raise IndexError(index)


def _runs(pieces: Pieces, wanted: list[int]) -> Pieces:
    """File runs (offset, length) covering the elementary-stream byte indexes in `wanted` (ascending)."""
    out: Pieces = []
    base = 0
    it = iter(pieces)
    cur = next(it, None)
    for idx in wanted:
        while cur is not None and idx >= base + cur[1]:
            base += cur[1]
            cur = next(it, None)
        if cur is None:
            break
        off = cur[0] + idx - base
        if out and out[-1][0] + out[-1][1] == off:
            out[-1] = (out[-1][0], out[-1][1] + 1)
        else:
            out.append((off, 1))
    return out


def looks_like_mpeg_video(mm, pos: int) -> bool:
    """True when an MPEG-1 / MPEG-2 sequence header with plausible values starts at `pos`."""
    if bytes(mm[pos:pos + 4]) != SEQUENCE_HEADER or pos + 12 > len(mm):
        return False
    b = bytes(mm[pos + 4:pos + 12])
    width, height = (b[0] << 4) | (b[1] >> 4), ((b[1] & 15) << 8) | b[2]
    return width > 0 and height > 0 and 1 <= b[3] >> 4 <= 4 and 1 <= b[3] & 15 <= 8 and bool(b[6] & 0x20)


def has_mpeg_video(path: str, ranges: list[tuple[int, int]], make_segmenter: Optional[Callable] = None) -> bool:
    """True when the video in the given media ranges is MPEG-1 / MPEG-2 (searched in the first megabytes)."""
    with open(path, "rb") as f:
        if f.seek(0, 2) == 0:
            return False
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            seg = make_segmenter(mm) if make_segmenter else None
            budget = 16 << 20
            for start, end in ranges:
                stop = min(end, start + budget)
                p = mm.find(SEQUENCE_HEADER, start, stop)
                while p >= 0:
                    if looks_like_mpeg_video(mm, p) and (seg is None or seg.video(p)):
                        return True
                    p = mm.find(SEQUENCE_HEADER, p + 1, stop)
                budget -= stop - start
                if budget <= 0:
                    break
            return False
        finally:
            mm.close()


# ====================================================================== occurrences
@dataclass
class Found:
    key: str                           # x264 | x265 | mdpm | userdata | captions
    label: str
    value: str                         # display text of the first occurrence
    printable: bool
    anchors: list[int] = field(default_factory=list)       # file offset where each payload starts
    lengths: set = field(default_factory=set)              # overwritable payload bytes per occurrence
    category: str = "software"
    protected: bool = False


def _sei_payload(mm, seg, anchor: int) -> Optional[tuple[Pieces, bytes]]:
    """Validate a user-data SEI whose UUID starts at `anchor`.

    Returns (file runs of the payload bytes after the UUID that may be overwritten, all payload bytes after the
    UUID) or None. Emulation-prevention bytes (the 03 in 00 00 03) and zero bytes are not part of the runs.
    """
    before = _bytes(mm, seg.back(anchor, 8))
    if len(before) < 2 or before[-1] == 0xFF:
        return None
    k = 0
    while k + 2 < len(before) and before[-2 - k] == 0xFF:
        k += 1
    if before[-2 - k] != 0x05:
        return None
    size = 255 * k + before[-1]
    if size < 17:
        return None
    pieces = seg.forward(anchor, size + size // 2 + 8)
    raw = _bytes(mm, pieces)
    wanted: list[int] = []
    values = bytearray()
    zeros = consumed = 0
    for i, c in enumerate(raw):
        if zeros >= 2 and c == 3:
            zeros = 0
            continue                              # emulation prevention byte
        if zeros >= 2 and c <= 2:
            return None                           # a start code inside the payload: not a valid SEI
        consumed += 1
        zeros = zeros + 1 if c == 0 else 0
        if consumed > 16:
            values.append(c)
            if c != 0:
                wanted.append(i)
        if consumed == size:
            return _runs(pieces, wanted), bytes(values)
    return None


def _mdpm_summary(values: bytes) -> tuple[str, str]:
    """(display text, category) of an AVCHD 'MDPM' record."""
    if values[:4] != b"MDPM" or len(values) < 5:
        return f"(camera record, {len(values)} bytes)", "device"
    tags = {values[5 + 5 * i]: values[6 + 5 * i:10 + 5 * i] for i in range(values[4]) if 10 + 5 * i <= len(values)}
    parts = []

    def bcd(b: int) -> str:
        return f"{b >> 4:x}{b & 15:x}"
    if 0x18 in tags and 0x19 in tags:
        a, b = tags[0x18], tags[0x19]
        parts.append(f"recorded {bcd(a[1])}{bcd(a[2])}-{bcd(a[3])}-{bcd(b[0])} {bcd(b[1])}:{bcd(b[2])}:{bcd(b[3])}")
    gps = any(0xB0 <= t <= 0xC8 for t in tags)
    if gps:
        parts.append("GPS position present")
    if 0xE0 in tags:
        make = int.from_bytes(tags[0xE0][:2], "big")
        parts.append("camera make " + MAKERS.get(make, f"0x{make:04x}"))
    if not parts:
        parts.append(f"{len(tags)} camera setting(s)")
    return "; ".join(parts), "location" if gps else "timestamp"


def _user_data(mm, seg, anchor: int) -> Optional[tuple[Pieces, bytes]]:
    """File runs and bytes of an MPEG user-data block that starts at `anchor` (right after its start code)."""
    for budget in (4096, 65536, 1 << 20, 1 << 24):
        pieces = seg.forward(anchor, budget)
        raw = _bytes(mm, pieces)
        end = raw.find(b"\x00\x00\x01")
        if end >= 0 and end + 4 <= len(raw):
            break
        if len(raw) < budget:
            return None
    else:
        return None
    nxt = raw[end + 3]
    if not (nxt in (0x00, 0xB2, 0xB3, 0xB5, 0xB7, 0xB8) or 0x01 <= nxt <= 0xAF):
        return None                               # not followed by a video start code: a chance match
    body = raw[:end]
    while body.endswith(b"\x00"):                 # zero stuffing in front of the next start code
        body = body[:-1]
    return _runs(pieces, list(range(len(body)))), body


def scan(path: str, ranges: list[tuple[int, int]], make_segmenter: Optional[Callable] = None,
         cancel=None, mpeg2: bool = False, only: Optional[set] = None) -> list[Found]:
    """Find bitstream metadata in the media ranges of a file.

    `mpeg2` must only be set when the video is MPEG-1 / MPEG-2: its user-data start code is a meaningless byte
    pattern inside other codecs.
    """
    out: dict[str, Found] = {}
    with open(path, "rb") as f:
        if f.seek(0, 2) == 0:
            return []
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            seg = make_segmenter(mm) if make_segmenter else Linear(mm, ranges)
            ticks = 0

            def tick() -> None:
                nonlocal ticks
                ticks += 1
                if cancel and not ticks & 0x3FF and cancel():
                    raise Cancelled("Operation cancelled")

            def hits(pattern: bytes) -> Iterator[int]:
                for start, end in ranges:
                    p = mm.find(pattern, start, end)
                    while p >= 0:
                        yield p
                        p = mm.find(pattern, p + 1, end)

            for uuid, (key, label) in KNOWN_UUIDS.items():
                if only is not None and key not in only:
                    continue
                if seg.split:
                    # a UUID cut in two by a packet boundary keeps one whole half on one side
                    anchors: set[int] = set()
                    for p in hits(uuid[:8]):
                        if _bytes(mm, seg.forward(p, 16)) == uuid:
                            anchors.add(p)
                    for p in hits(uuid[8:]):
                        back = seg.back(p, 8)
                        if _bytes(mm, back) == uuid[:8]:
                            anchors.add(back[0][0])
                else:
                    anchors = set(hits(uuid))
                for anchor in sorted(anchors):
                    tick()
                    got = _sei_payload(mm, seg, anchor)
                    if got is None:
                        continue
                    runs, values = got
                    if not runs or all(c in (FILL_TEXT, FILL_BINARY, 0) for c in values):
                        continue                  # nothing there, or already blank
                    fnd = out.get(key)
                    if fnd is None:
                        if key == "mdpm":
                            text, cat = _mdpm_summary(values)
                            fnd = Found(key, label, text, False, category=cat)
                        else:
                            body = values.rstrip(b"\x00")
                            ok = bool(body) and all(32 <= c < 127 or c in (9, 10, 13) for c in body)
                            fnd = Found(key, label, body.decode("latin-1") if ok else
                                        f"(binary user data, {len(values)} bytes)", ok)
                        out[key] = fnd
                    fnd.anchors.append(anchor)
                    fnd.lengths.add(sum(n for _o, n in runs))
            if mpeg2:
                anchors = set()
                for p in hits(USER_DATA):
                    nxt = seg.forward(p, 5)
                    if sum(n for _o, n in nxt) == 5:
                        anchors.add(_offset(nxt, 4))
                if seg.split:
                    for end, nxt_start in seg.boundaries():
                        tail = _bytes(mm, seg.back(end, 3))
                        pieces = seg.forward(nxt_start, 4)
                        head = _bytes(mm, pieces)
                        for cut in (1, 2, 3):
                            if len(tail) >= cut and len(head) > 4 - cut and tail[-cut:] + head[:4 - cut] == USER_DATA:
                                anchors.add(_offset(pieces, 4 - cut))
                for anchor in sorted(anchors):
                    tick()
                    if not seg.video(anchor):
                        continue
                    got2 = _user_data(mm, seg, anchor)
                    if got2 is None:
                        continue
                    runs, body = got2
                    if not body or all(c in (FILL_TEXT, 0) for c in body):
                        continue
                    protected = body.startswith(PROTECTED_USER_DATA)
                    key = "captions" if protected else "userdata"
                    fnd = out.get(key)
                    if fnd is None:
                        ok = all(32 <= c < 127 or c in (9, 10, 13) for c in body)
                        if protected:
                            kind = body[:4].decode("latin-1").strip("\x00\x01")
                            fnd = Found(key, "Captions / format data (MPEG user data)", f"{kind} data", False,
                                        category="rendering", protected=True)
                        else:
                            fnd = Found(key, "EncoderInfo (MPEG user data)", body.decode("latin-1") if ok else
                                        f"(binary user data, {len(body)} bytes)", ok)
                        out[key] = fnd
                    fnd.anchors.append(anchor)
                    fnd.lengths.add(len(body))
        finally:
            mm.close()
    return list(out.values())


def overwrite(path: str, found: Found, ranges: list[tuple[int, int]], make_segmenter: Optional[Callable] = None,
              text: Optional[str] = None, cancel=None) -> list[tuple[int, bytes]]:
    """Blank (text None) or replace the payload of every occurrence, in place.

    Returns undo records ``(file offset, original bytes)`` for exactly the bytes that were changed.
    """
    if found.protected:
        raise UnsupportedOperation("Caption and format data are part of the programme and are not modified")
    new: Optional[bytes] = None
    if text is not None:
        if not found.printable or len(found.lengths) != 1:
            raise UnsupportedOperation("Only a text payload of one fixed length can be replaced")
        new = text.encode("latin-1", errors="replace")
        length = next(iter(found.lengths))
        if len(new) > length or any(c < 32 or c > 126 for c in new):
            raise UnsupportedOperation(f"Bitstream text can only be replaced by printable ASCII of at most {length} "
                                       "characters (the encoded stream cannot change size)")
    fill = FILL_BINARY if found.key == "mdpm" else FILL_TEXT
    undo: list[tuple[int, bytes]] = []
    with open(path, "r+b") as f:
        mm = mmap.mmap(f.fileno(), 0)
        try:
            seg = make_segmenter(mm) if make_segmenter else Linear(mm, ranges)
            for n, anchor in enumerate(found.anchors):
                if cancel and not n & 0x3FF and cancel():
                    raise Cancelled("Operation cancelled")
                got = _user_data(mm, seg, anchor) if found.key == "userdata" else _sei_payload(mm, seg, anchor)
                if got is None:
                    continue
                runs, values = got
                total = sum(k for _o, k in runs)
                if not total:
                    continue
                if new is not None and total != len(values.rstrip(b"\x00")):
                    raise UnsupportedOperation("This payload contains escaped bytes and can only be blanked")
                data = new.ljust(total, bytes([fill])) if new is not None else bytes([fill]) * total
                p = 0
                for off, k in runs:
                    old = bytes(mm[off:off + k])
                    if old != data[p:p + k]:
                        undo.append((off, old))
                        mm[off:off + k] = data[p:p + k]
                    p += k
            mm.flush()
        finally:
            mm.close()
    return undo


def swap(path: str, records: list[tuple[int, bytes]]) -> list[tuple[int, bytes]]:
    """Write the recorded bytes into the file and return records that undo this call."""
    back: list[tuple[int, bytes]] = []
    with open(path, "r+b") as f:
        for off, data in records:
            f.seek(off)
            back.append((off, f.read(len(data))))
            f.seek(off)
            f.write(data)
    return back
