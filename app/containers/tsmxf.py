"""Native MPEG transport stream (TS / MTS / M2TS) and MXF metadata editors.

Both work strictly in place: no packet or essence byte moves.

* Transport streams carry descriptive text only in the Service Description Table. Its
  sections are rewritten inside their own packets (with stuffing and a new CRC).
* MXF keeps descriptive strings and dates in the header metadata sets. The sets are
  rewritten inside the header-metadata region and the KLV fill that follows absorbs the
  size difference, so partition offsets and the essence never change.
"""
from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass, field
from typing import Optional

from app.core.models import Cancelled, MalformedFile, UnsupportedOperation

CHUNK_PACKETS = 20000


# ================================================================================ TS
def _crc_table() -> list[int]:
    out = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if c & 0x80000000 else (c << 1) & 0xFFFFFFFF
        out.append(c)
    return out


_CRC = _crc_table()


def crc32_mpeg(data: bytes) -> int:
    c = 0xFFFFFFFF
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[((c >> 24) ^ b) & 0xFF]
    return c


def dvb_text(raw: bytes) -> str:
    if raw[:1] == b"\x15":
        return raw[1:].decode("utf-8", "replace")
    if raw[:1] and raw[0] < 0x20:
        return raw[1:].decode("latin-1", "replace")
    return raw.decode("latin-1", "replace")


def dvb_encode(text: str, like: bytes) -> bytes:
    if like[:1] == b"\x15":
        return b"\x15" + text.encode("utf-8")
    try:
        return text.encode("ascii")
    except UnicodeEncodeError:
        return b"\x15" + text.encode("utf-8")


@dataclass
class Service:
    service_id: int
    provider: bytes
    name: bytes
    head: bytes                 # service_id + flags bytes (3)
    status_bits: int            # running status / free CA bits of the descriptor-loop length word
    before: bytes               # descriptors before the service descriptor
    stype: int
    after: bytes                # descriptors after it
    has_descriptor: bool = True
    key: tuple = ()             # (table id, transport stream id, section number) of its section


class _PsiGroups:
    """Reassembles the sections carried by the packets of one PID.

    A group is a run of packets that starts with a packet in which a section begins at the first payload byte and
    ends with the packet in which the last started section is complete. Everything unusual (scrambling, transport
    errors, a continuation whose beginning was not seen) drops the packets concerned: they are never rewritten.
    """
    MAX_PACKETS = 4096

    def __init__(self, shift: int):
        self.shift = shift
        self.cur: Optional[dict] = None
        self.partial = b""

    def _need(self) -> Optional[int]:
        p = self.partial
        return 3 + (((p[1] & 0x0F) << 8) | p[2]) if len(p) >= 3 else None

    def _reset(self) -> None:
        self.cur, self.partial = None, b""

    def feed(self, off: int, pkt: bytes) -> Optional[dict]:
        """Add one packet; returns a group {"packets": [(offset, bytes, payload start)], "sections": [bytes]}."""
        s = self.shift
        flags, ctl = pkt[s + 1], pkt[s + 3]
        afc = (ctl >> 4) & 3
        p0 = s + 4
        if afc == 3:
            p0 += 1 + pkt[p0]
        end = s + 188
        if flags & 0x80 or ctl & 0xC0 or afc not in (1, 3) or p0 >= end:
            self._reset()
            return None
        payload = pkt[p0:end]
        pusi = bool(flags & 0x40)
        if self.cur is None:
            if not pusi or payload[0] != 0:
                return None                     # the rest of a section whose beginning lies outside this file
            self.cur, self.partial = {"packets": [], "sections": []}, b""
            rest = payload[1:]
        elif pusi:
            ptr = payload[0]
            self.partial += payload[1:1 + ptr]
            if 1 + ptr > len(payload) or self._need() != len(self.partial):
                self._reset()
                return None
            self.cur["sections"].append(self.partial)
            self.partial, rest = b"", payload[1 + ptr:]
        else:
            self.partial += payload
            rest = b""
            need = self._need()
            if need is not None and len(self.partial) >= need:
                extra = self.partial[need:]
                self.cur["sections"].append(self.partial[:need])
                self.partial = b""
                if extra.strip(b"\xff"):        # data behind a section without a new start marker
                    self._reset()
                    return None
        self.cur["packets"].append((off, pkt, p0))
        while rest and rest[0] != 0xFF:          # 0xFF: stuffing up to the end of the packet
            n = 3 + (((rest[1] & 0x0F) << 8) | rest[2]) if len(rest) >= 3 else None
            if n is None or len(rest) < n:
                self.partial = rest
                break
            self.cur["sections"].append(rest[:n])
            rest = rest[n:]
        if len(self.cur["packets"]) > self.MAX_PACKETS:
            self._reset()
            return None
        if not self.partial:
            group, self.cur = self.cur, None
            return group
        return None


class TsFile:
    SDT_TABLES = (0x42, 0x46)           # service description: this transport stream / other transport streams

    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        with open(self.path, "rb") as f:
            head = f.read(204 * 5)
        self.psize, self.shift = 0, 0
        for psize, shift in ((188, 0), (192, 4), (204, 0)):
            if len(head) >= shift + 3 * psize + 1 and all(head[shift + k * psize] == 0x47 for k in range(4)):
                self.psize, self.shift = psize, shift
                break
        if not self.psize:
            raise MalformedFile("Not an MPEG transport stream")
        self.services: list[Service] = []
        self.sdt_seen = False
        self.sections_seen = 0              # distinct service description sections
        self.spanning = False               # at least one section is spread over several packets
        self._orig: dict[tuple, tuple[bytes, bytes]] = {}
        self._find_sdt()

    def _packets(self, f, limit: Optional[int] = None):
        """Yield (file offset, bytes of whole blocks of packets)."""
        pos = 0
        block = self.psize * CHUNK_PACKETS
        whole = self.size - self.size % self.psize          # bytes behind the last whole packet are not packets
        while pos < whole:
            buf = f.read(min(block, whole - pos))
            if len(buf) < self.psize:
                return
            buf = buf[:len(buf) - len(buf) % self.psize]
            yield pos, buf
            pos += len(buf)
            if limit is not None and pos >= limit:
                return

    def _sdt_indices(self, buf: bytes) -> list[int]:
        """Indices of the packets in `buf` that belong to PID 0x0011."""
        lo = buf[self.shift + 2::self.psize]
        hi = buf[self.shift + 1::self.psize]
        out, i = [], lo.find(b"\x11")
        while i >= 0:
            if hi[i] & 0x1F == 0 and buf[i * self.psize + self.shift] == 0x47:
                out.append(i)
            i = lo.find(b"\x11", i + 1)
        return out

    def _groups(self, f, limit: Optional[int] = None, cancel=None):
        """Yield the section groups of PID 0x0011 in file order."""
        grouper = _PsiGroups(self.shift)
        for pos, buf in self._packets(f, limit):
            if cancel and cancel():
                raise Cancelled("Operation cancelled")
            for i in self._sdt_indices(buf):
                group = grouper.feed(pos + i * self.psize, buf[i * self.psize:(i + 1) * self.psize])
                if group is not None:
                    yield group

    @staticmethod
    def _key(sec: bytes) -> tuple:
        return sec[0], sec[3:5], sec[6]          # table, transport stream id, section number

    def _is_sdt(self, sec: bytes) -> bool:
        return len(sec) >= 15 and sec[0] in self.SDT_TABLES and bool(sec[1] & 0x80) and crc32_mpeg(sec) == 0

    def _find_sdt(self) -> None:
        seen: dict[tuple, int] = {}
        first = None
        with open(self.path, "rb") as f:
            for group in self._groups(f, limit=64 * 1024 * 1024):
                for sec in group["sections"]:
                    if not self._is_sdt(sec):
                        continue
                    key = self._key(sec)
                    first = first or key
                    seen[key] = seen.get(key, 0) + 1
                    if seen[key] > 1:
                        continue
                    self.sdt_seen = True
                    self.spanning = self.spanning or len(group["packets"]) > 1
                    for svc in self._parse(sec):
                        svc.key = key
                        self.services.append(svc)
                        self._orig[(key, svc.service_id)] = (svc.provider, svc.name)
                if first is not None and seen[first] >= 3:
                    break                        # two complete repetition cycles: every table has been seen
        self.sections_seen = len(seen)

    @staticmethod
    def _parse(sec: bytes) -> list[Service]:
        p, end = 11, len(sec) - 4
        out = []
        while p + 5 <= end:
            word = struct.unpack_from(">H", sec, p + 3)[0]
            dlen = word & 0x0FFF
            desc = sec[p + 5:p + 5 + dlen]
            svc = Service(struct.unpack_from(">H", sec, p)[0], b"", b"", sec[p:p + 3], word & 0xF000, desc, 1, b"", False)
            q = 0
            while q + 2 <= len(desc):
                tag, ln = desc[q], desc[q + 1]
                if tag == 0x48 and ln >= 3:
                    body = desc[q + 2:q + 2 + ln]
                    pl = body[1]
                    nl = body[2 + pl] if 2 + pl < len(body) else 0
                    svc = Service(svc.service_id, body[2:2 + pl], body[3 + pl:3 + pl + nl], svc.head, svc.status_bits,
                                  desc[:q], body[0], desc[q + 2 + ln:], True)
                    break
                q += 2 + ln
            out.append(svc)
            p += 5 + dlen
        return out

    @staticmethod
    def _build(sec: bytes, services: list[Service]) -> bytes:
        """The section `sec` with its services replaced (version number raised by one, CRC recomputed)."""
        body = b""
        for s in services:
            desc = s.before
            if s.has_descriptor:
                inner = bytes([s.stype, len(s.provider)]) + s.provider + bytes([len(s.name)]) + s.name
                if len(inner) > 255:
                    raise UnsupportedOperation("Service name / provider too long for one descriptor (255 bytes)")
                desc += bytes([0x48, len(inner)]) + inner
            desc += s.after
            if len(desc) > 0x0FFF:
                raise UnsupportedOperation("Service description too long")
            body += s.head + struct.pack(">H", s.status_bits | len(desc)) + desc
        prefix = bytearray(sec[3:11])               # tsid, version, section numbers, onid, reserved
        ver = ((prefix[2] >> 1) & 0x1F) + 1 & 0x1F
        prefix[2] = (prefix[2] & 0xC1) | (ver << 1)
        length = len(prefix) + len(body) + 4
        if length > 1021:
            raise UnsupportedOperation("The edited service description exceeds the maximum section size")
        out = bytes([sec[0]]) + struct.pack(">H", ((sec[1] & 0xF0) << 8) | length) + bytes(prefix) + body
        return out + struct.pack(">I", crc32_mpeg(out))

    def _edited(self, sec: bytes, edits: dict) -> bytes:
        if not self._is_sdt(sec):
            return sec                              # bouquet tables, stuffing tables, damaged sections: untouched
        key = self._key(sec)
        services = self._parse(sec)
        changed = False
        for svc in services:
            new = edits.get((key, svc.service_id))
            if new is not None and svc.has_descriptor and (svc.provider, svc.name) != new:
                svc.provider, svc.name = new
                changed = True
        return self._build(sec, services) if changed else sec

    def _packetise(self, group: dict, sections: list[bytes]) -> list[bytes]:
        """Lay the sections out again in the packets of their group (same packets, same continuity counters)."""
        stream = b"".join(sections)
        starts, at = [], 0
        for sec in sections:
            starts.append(at)
            at += len(sec)
        s, pos, out = self.shift, 0, []
        for _off, pkt, p0 in group["packets"]:
            head, tail = bytearray(pkt[:p0]), pkt[s + 188:]
            cap = s + 188 - p0
            nxt = next((x for x in starts if x >= pos), None)
            if pos >= len(stream):
                pusi, payload = True, b"\x00" + b"\xff" * (cap - 1)          # nothing left: a stuffing table
            elif nxt is not None and nxt - pos <= cap - 2:
                chunk = stream[pos:pos + cap - 1]
                pusi, payload = True, bytes([nxt - pos]) + chunk + b"\xff" * (cap - 1 - len(chunk))
                pos += len(chunk)
            else:
                if nxt is not None and nxt - pos == cap - 1:
                    # the next section would begin on the last byte: shorten the payload with an empty adaptation
                    # field so that it begins with the next packet instead
                    if (head[s + 3] >> 4) & 3 != 1:
                        raise UnsupportedOperation("The edited service description cannot be laid out in its packets")
                    head[s + 3] |= 0x20
                    head += b"\x00"
                    cap -= 1
                chunk = stream[pos:pos + cap]
                pusi, payload = False, chunk + b"\xff" * (cap - len(chunk))
                pos += len(chunk)
            head[s + 1] = (head[s + 1] & 0xBF) | (0x40 if pusi else 0)
            out.append(bytes(head) + payload + tail)
        if pos < len(stream):
            raise UnsupportedOperation(
                "The edited service description does not fit into the transport packets that carry it "
                f"({len(stream)} bytes needed)")
        return out

    def write(self, dst: str, cancel=None) -> int:
        """Copy the stream, rewriting every occurrence of the edited service description sections inside the
        packets that carry them. Returns the number of packets rewritten."""
        edits = {(s.key, s.service_id): (s.provider, s.name) for s in self.services
                 if self._orig.get((s.key, s.service_id)) != (s.provider, s.name)}
        patches: dict[int, bytes] = {}
        if edits:
            with open(self.path, "rb") as f:
                for group in self._groups(f, cancel=cancel):
                    new = [self._edited(sec, edits) for sec in group["sections"]]
                    if new == group["sections"]:
                        continue
                    for (off, _pkt, _p0), data in zip(group["packets"], self._packetise(group, new)):
                        patches[off] = data
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            for pos, buf in self._packets(src):
                if cancel and cancel():
                    raise Cancelled("Operation cancelled")
                hits = [i for i in self._sdt_indices(buf) if pos + i * self.psize in patches] if patches else []
                if hits:
                    ba = bytearray(buf)
                    for i in hits:
                        ba[i * self.psize:(i + 1) * self.psize] = patches[pos + i * self.psize]
                    buf = bytes(ba)
                out.write(buf)
            out.write(src.read())           # trailing partial packet, if any
        return len(patches)

    def media_sha256(self, cancel=None) -> str:
        """SHA-256 of every packet except the Service Description Table packets."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for _pos, buf in self._packets(f):
                if cancel and cancel():
                    raise Cancelled("Operation cancelled")
                lo, hi = buf[self.shift + 2::self.psize], buf[self.shift + 1::self.psize]
                cur, i = 0, lo.find(b"\x11")
                while i >= 0:
                    if hi[i] & 0x1F == 0:
                        h.update(buf[cur:i * self.psize])
                        cur = (i + 1) * self.psize
                    i = lo.find(b"\x11", i + 1)
                h.update(buf[cur:])
            h.update(f.read())
        return h.hexdigest()


# ================================================================================ MXF
UL = bytes.fromhex("060e2b34")
PARTITION = bytes.fromhex("060e2b34020501010d010201")
FILL_KEYS = (bytes.fromhex("060e2b34010101010301021001000000"), bytes.fromhex("060e2b34010101020301021001000000"))
SET_NAMES = {0x0130: "Identification", 0x012F: "Preface", 0x0136: "MaterialPackage", 0x0137: "SourcePackage",
             0x013B: "Track", 0x013A: "Track"}
# local tag: (name, kind, category)   kind: str | ts | hex
ITEMS = {
    0x3C01: ("CompanyName", "str", "software"), 0x3C02: ("ProductName", "str", "software"),
    0x3C04: ("VersionString", "str", "software"), 0x3C08: ("Platform", "str", "software"),
    0x3C06: ("ModificationDate", "ts", "timestamp"), 0x3C05: ("ProductUID", "hex", "identifier"),
    0x3B02: ("LastModifiedDate", "ts", "timestamp"), 0x4402: ("PackageName", "str", "description"),
    0x4405: ("PackageCreationDate", "ts", "timestamp"), 0x4404: ("PackageModifiedDate", "ts", "timestamp"),
    0x4802: ("TrackName", "str", "description"),
}
T_INSTANCE = 0x3C0A


def read_ber(buf, pos: int) -> tuple[int, int]:
    b = buf[pos]
    if b < 0x80:
        return b, 1
    n = b & 0x7F
    if n == 0 or n > 8 or pos + 1 + n > len(buf):
        raise MalformedFile("Invalid KLV length")
    return int.from_bytes(buf[pos + 1:pos + 1 + n], "big"), 1 + n


def enc_ber(value: int, size: int = 4) -> bytes:
    """BER length using exactly `size` bytes in total (size >= 2)."""
    return bytes([0x80 | (size - 1)]) + value.to_bytes(size - 1, "big")


def mxf_ts(raw: bytes) -> str:
    if len(raw) != 8 or not any(raw):
        return "0 (not set)"
    y, mo, d, h, mi, s, ms = struct.unpack(">HBBBBBB", raw)
    return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}Z"


def mxf_ts_bytes(text: str) -> bytes:
    from datetime import datetime, timezone
    t = text.strip()
    if t in ("", "0", "0 (not set)"):
        return bytes(8)
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        raise UnsupportedOperation(f"'{text}' is not a valid ISO-8601 date/time") from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return struct.pack(">HBBBBBB", dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, dt.microsecond // 4000)


@dataclass
class Klv:
    key: bytes
    value: bytes
    ber: int                                    # size of the length field in the source
    items: Optional[list[list]] = None          # [[tag, value], ...] for local sets

    def pack(self) -> bytes:
        value = self.value
        if self.items is not None:
            value = b"".join(struct.pack(">HH", t, len(v)) + v for t, v in self.items)
        if self.ber == 1 and len(value) < 0x80:
            return self.key + bytes([len(value)]) + value          # short form, as in the source
        size = max(self.ber, 2)
        while len(value) >= 1 << (8 * (size - 1)):
            size += 1
        return self.key + enc_ber(len(value), size) + value

    @property
    def set_id(self) -> int:
        return struct.unpack_from(">H", self.key, 13)[0]

    def item(self, tag: int) -> Optional[list]:
        return next((i for i in self.items or [] if i[0] == tag), None)


@dataclass
class Region:
    start: int                                  # absolute file offset of the header metadata
    size: int                                   # HeaderByteCount (metadata + trailing fill)
    klvs: list[Klv] = field(default_factory=list)
    original: bytes = b""                       # the bytes as read: written back untouched when nothing changed


RIP_KEY = bytes.fromhex("060e2b34020501010d01020101110100")       # Random Index Pack
MAX_PARTITIONS = 1_000_000


class MxfFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.regions: list[Region] = []
        with open(self.path, "rb") as f:
            head = f.read(65536 + 16)
            run_in = head.find(PARTITION)
            if run_in < 0:
                raise MalformedFile("Not an MXF file")
            self.run_in = run_in
            _prev, footer = self._region(f, run_in)
            if not self.regions:
                raise MalformedFile("MXF file has no header metadata")
            # every other partition may repeat the header metadata (footer, body partitions of long recordings).
            # They are found through the Random Index Pack and by walking back from the footer.
            queue = self._index_pack(f) + ([run_in + footer] if footer else [])
            visited = {run_in}
            while queue and len(visited) < MAX_PARTITIONS:
                pos = queue.pop()
                if pos in visited or not run_in < pos < self.size:
                    continue
                visited.add(pos)
                try:
                    prev, _footer = self._region(f, pos)
                except (MalformedFile, struct.error, IndexError):
                    continue                    # a broken copy never blocks work on the header
                if prev:
                    queue.append(run_in + prev)
            self.partitions = len(visited)
            self.regions[1:] = sorted(self.regions[1:], key=lambda r: r.start)

    def _index_pack(self, f) -> list[int]:
        """Absolute offsets of the partitions listed in the Random Index Pack at the end of the file."""
        if self.size < 32:
            return []
        f.seek(self.size - 4)
        total = struct.unpack(">I", f.read(4))[0]
        if not 28 <= total <= min(self.size, 16 * MAX_PARTITIONS):
            return []
        f.seek(self.size - total)
        rip = f.read(total)
        if rip[:16] != RIP_KEY:
            return []
        length, n = read_ber(rip, 16)
        body = rip[16 + n:16 + n + length - 4]
        return [self.run_in + struct.unpack_from(">Q", body, i + 4)[0] for i in range(0, len(body) - 11, 12)]

    def _region(self, f, pos: int) -> tuple[int, int]:
        """Parse the partition pack at `pos` and its header metadata.

        Returns the offsets of the previous partition and of the footer partition (relative to the header
        partition, as stored)."""
        f.seek(pos)
        h = f.read(32)
        if h[:12] != PARTITION:
            raise MalformedFile("Missing MXF partition pack")
        plen, n = read_ber(h, 16)
        f.seek(pos + 16 + n)
        pack = f.read(plen)
        if len(pack) < 40:
            raise MalformedFile("Truncated MXF partition pack")
        previous, footer, header_bytes = struct.unpack_from(">QQQ", pack, 16)
        cur = pos + 16 + n + plen
        if header_bytes == 0:
            return previous, footer
        f.seek(cur)
        probe = f.read(32)
        if probe[:16] in FILL_KEYS:              # fill between the partition pack and the metadata
            flen, fn = read_ber(probe, 16)
            cur += 16 + fn + flen
        if cur + header_bytes > self.size or header_bytes > 1 << 31:
            raise MalformedFile("MXF header metadata exceeds the file")
        f.seek(cur)
        buf = f.read(header_bytes)
        region = Region(cur, header_bytes, original=buf)
        p = 0
        while p + 17 <= len(buf):
            key = buf[p:p + 16]
            if key[:4] != UL:
                raise MalformedFile("Corrupt KLV key in MXF header metadata")
            length, n = read_ber(buf, p + 16)
            value = buf[p + 16 + n:p + 16 + n + length]
            if len(value) != length:
                raise MalformedFile("Truncated KLV in MXF header metadata")
            k = Klv(key, value, n)
            if key[4] == 0x02 and key[5] == 0x53:        # local set: 2-byte tags, 2-byte lengths
                items, q = [], 0
                while q + 4 <= len(value):
                    tag, ln = struct.unpack_from(">HH", value, q)
                    items.append([tag, value[q + 4:q + 4 + ln]])
                    q += 4 + ln
                k.items = items
            region.klvs.append(k)
            p += 16 + n + length
        self.regions.append(region)
        return previous, footer

    def sets(self, region: int = 0) -> list[Klv]:
        return [k for k in self.regions[region].klvs if k.items is not None and k.set_id in SET_NAMES]

    def render(self, region: Region) -> bytes:
        """Serialise a region to exactly its original size; the fill absorbs the difference."""
        body = [k for k in region.klvs if k.key not in FILL_KEYS]
        # trailing fill is regenerated; fills in the middle (KAG alignment between sets) are dropped with it
        data = b"".join(k.pack() for k in body)
        room = region.size - len(data)
        if room < 0:
            raise UnsupportedOperation(
                f"The edited MXF metadata needs {-room} more byte(s) than the header partition reserves "
                "(strings can grow only into the fill space that follows the metadata)")
        if 0 < room < 17:
            # too small for a fill item: lengthen BER length fields of the sets, one byte each, to absorb it
            for k in body:
                while room and k.ber < 9 and k.items is not None:
                    k.ber += 1
                    room -= 1
            data = b"".join(k.pack() for k in body)
            if region.size - len(data) != 0:
                raise UnsupportedOperation("Could not align the edited MXF metadata to its reserved space")
            return data
        if room == 0:
            return data
        if room == 17:
            return data + FILL_KEYS[1] + b"\x00"
        ber = min(4, room - 16)
        return data + FILL_KEYS[1] + enc_ber(room - 16 - ber, ber) + bytes(room - 16 - ber)

    def write(self, dst: str, cancel=None) -> None:
        # a copy in which nothing changed is written back exactly as it was read
        blobs = sorted((r.start, r.original if b"".join(k.pack() for k in r.klvs) == r.original else self.render(r))
                       for r in self.regions)
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            pos = 0
            for start, blob in blobs:
                self._copy(src, out, pos, start - pos, cancel)
                out.write(blob)
                pos = start + len(blob)
            self._copy(src, out, pos, self.size - pos, cancel)

    @staticmethod
    def _copy(src, out, start: int, size: int, cancel=None, sink=None) -> None:
        src.seek(start)
        left = size
        while left > 0:
            if cancel and cancel():
                raise Cancelled("Operation cancelled")
            chunk = src.read(min(4 * 1024 * 1024, left))
            if not chunk:
                raise MalformedFile("Unexpected end of file")
            (sink or out.write)(chunk)
            left -= len(chunk)

    def essence_ranges(self) -> list[tuple[int, int]]:
        out, pos = [], 0
        for r in sorted(self.regions, key=lambda x: x.start):
            if r.start > pos:
                out.append((pos, r.start))
            pos = r.start + r.size
        if pos < self.size:
            out.append((pos, self.size))
        return out

    def media_sha256(self, cancel=None) -> str:
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for s, e in self.essence_ranges():
                self._copy(f, None, s, e - s, cancel, h.update)
        return h.hexdigest()
