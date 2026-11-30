"""Mandatory post-processing verification.

The output file is re-inspected from scratch and compared with the original and with the
requested operations. Exit codes of external tools are never trusted on their own.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from app.core import models as M
from app.core.models import (ADD, EDIT, REMOVE, Context, FieldResult, Inspection, MetaField, Operation,
                             ProcessReport)
from app.containers.isobmff import iso_to_qt_time
from app.formats.base import ET_INFO_GROUPS, MANDATORY_TAGS, Adapter
from app.inspectors import exiftool, ffprobe
from app.verification import hashing

IDENTIFYING = {"software", "identity", "device", "path", "identifier", "location", "history", "rights"}
EMPTY_VALUES = {"", "0 (not set)"}
BENIGN_NEW = {"EnvelopeRecordVersion", "ApplicationRecordVersion", "CodedCharacterSet", "IPTCDigest",
              "GPSVersionID", "ExifVersion"}
PADDING_TAGS = {"QuickTime:Free", "QuickTime:Skip", "QuickTime:Wide"}     # unused space, reported by ExifTool
NUMERIC_TIFF_TYPES = {3, 4, 5, 8, 9, 10, 11, 12}
RX_INDEX = re.compile(r"\[(\d+)\]")
RX_HASHIDX = re.compile(r"#(\d+)$")
RX_VOLATILE = re.compile(r":(\w*Offsets?|\w*ByteCounts?|\w*ImageStart|\w*ImageLength|\w*RawStart|\w*RawLength|"
                         r"MediaData\w*|\w*DataSize|\w*DataOffset|SeekPosition|CueClusterPosition|\w*Position)$")
RX_META_BOX = re.compile(r"^(box:.*?/(?:udta|meta))(?:[/\[#]|$)")
RX_META_PART = re.compile(r"(/(?:udta|meta))(?=[/\[#]|$)")


def _carrier_of(fid: str) -> Optional[str]:
    """Key of the XMP packet a field id belongs to: 'xmp', 'xmp#1', or 'emb:<item>|xmp' for a packet inside an
    embedded file; None for anything that is not XMP."""
    scope, sep, sub = fid.rpartition("|")
    if not sub.startswith("xmp"):
        return None
    head = sub.split(":", 1)[0]
    if head.endswith("-packet"):
        head = head[:-7]
    return scope + sep + head if head == "xmp" or head.startswith("xmp#") else None


def _decoder_text(text: str, path: str) -> str:
    """Decoder messages without the parts that differ between two files (addresses, the file's own name)."""
    text = re.sub(r"0x[0-9a-fA-F]+|@ [0-9a-fA-F]+", "@", text or "")
    return text.replace(path, "").replace(os.path.basename(path), "").strip()


def _container_gone(fid: str, removed: set[str], amap: dict) -> bool:
    """True when a metadata container (udta / meta) around the field lost items on request and no longer exists:
    a container emptied of everything the user selected is pruned together with its bookkeeping (handler box)."""
    if not fid.startswith("box:"):
        return False

    def inside(key: str, prefix: str) -> bool:
        return key == prefix or (key.startswith(prefix) and key[len(prefix)] in "/[#")
    for m in reversed(list(RX_META_PART.finditer(fid))):
        prefix = fid[:m.end(1)]
        if any(inside(r, prefix) for r in removed) and not any(inside(k, prefix) for k in amap):
            return True
    return False


def _is_info(f: MetaField) -> bool:
    if f.backend != "exiftool":
        return False
    # filesystem facts and byte offsets legitimately change whenever a file is rewritten
    return f.group in ET_INFO_GROUPS or bool(RX_VOLATILE.search(f.name))


def _packet_text(insp: Inspection, fid: str) -> Optional[str]:
    """Text of one of the file's own XMP packets (by its '-packet' field id); None for other packets."""
    m = re.fullmatch(r"xmp(?:#(\d+))?-packet", fid)
    index = int(m.group(1) or 0) if m else -1
    return insp.xmp_packets[index][1] if 0 <= index < len(insp.xmp_packets) else None


def _xml_equal(a: str, b: str) -> bool:
    def norm(t: str) -> str:
        return re.sub(r"\s+", " ", t.replace("\ufeff", "")).strip()
    return norm(a) == norm(b)


def _same_value(requested: Optional[str], stored: Optional[str], f: Optional[MetaField]) -> bool:
    """True when the stored value means what was requested, even if a tool displays it differently
    (a coordinate typed as -33.8688 is shown as 33 deg 52' 7.68", 50 as 50.0 mm ...)."""
    a, b = (requested or "").strip(), (stored or "").strip()
    if a == b:
        return True
    if f is None or f.backend != "exiftool":
        return False
    from app.containers import tiffexif as T
    tag = f.name.split(":")[-1]
    if tag in ("GPSLatitude", "GPSLongitude", "GPSDestLatitude", "GPSDestLongitude"):
        letters = "NS" if "Lat" in tag else "EW"
        pa, pb = T.parse_coordinate(a, letters), T.parse_coordinate(b, letters)
        return pa is not None and pb is not None and abs(pa[0] - pb[0]) < T.Fraction(1, 100000)
    spec = T.TAGS.get(f.namespace, {}).get(tag)
    if spec is None or spec[1] not in NUMERIC_TIFF_TYPES:
        return False
    na, nb = T._fractions(a), T._fractions(b)
    if not na or not nb:
        return False
    if tag == "GPSAltitude":
        na, nb = [abs(na[0])], [abs(nb[0])]
    elif spec[2] == 1:
        na, nb = na[:1], nb[:1]
    return len(na) == len(nb) and all(abs(x - y) <= T.Fraction(1, 200) * max(1, abs(x)) for x, y in zip(na, nb))


def _under(child: str, parent: str) -> bool:
    return child.startswith(parent + "/") or child.startswith(parent + "[")


def _norm(value: Optional[str], field: Optional[MetaField]) -> str:
    v = (value or "").strip()
    if field is not None and field.datatype == "date" and field.backend == "box":
        try:
            return str(iso_to_qt_time(v))
        except M.MetaForgeError:
            return v
    return v


class _Remapper:
    """Predict the id a surviving field will have after sibling removals renumber indices."""

    def __init__(self, before: Inspection, removed: set[str]):
        self.ids = [f.id for f in before.fields]
        self.removed = removed
        self._gone_cache: dict[str, bool] = {}

    def gone(self, prefix: str) -> bool:
        """True when the element `prefix` (a field itself or a pure prefix) was entirely removed."""
        if prefix in self._gone_cache:
            return self._gone_cache[prefix]
        members = [i for i in self.ids if i == prefix or _under(i, prefix)]
        leaves = [i for i in members if not any(_under(j, i) for j in members)]
        res = bool(members) and (prefix in self.removed or all(
            i in self.removed or any(_under(i, r) or i == r for r in self.removed) for i in leaves))
        self._gone_cache[prefix] = res
        return res

    def remap(self, fid: str) -> str:
        out = fid
        shift_total = 0
        for m in list(RX_INDEX.finditer(fid)):
            idx = int(m.group(1))
            base = fid[:m.start()]
            dropped = sum(1 for j in range(1, idx) if self.gone(f"{base}[{j}]"))
            if dropped:
                s, e = m.start() + shift_total, m.end() + shift_total
                new = f"[{idx - dropped}]"
                out = out[:s] + new + out[e:]
                shift_total += len(new) - (e - s)
        m = RX_HASHIDX.search(out)
        if m and not out.startswith("xmp#"):
            idx = int(m.group(1))
            base = out[:m.start()]
            dropped = sum(1 for j in range(0, idx) if f"{base}#{j}" in self.removed)
            if dropped:
                out = f"{base}#{idx - dropped}"
        # an index that drops to 1 while it was the only duplicate loses its "[1]" in box paths
        return out


def _sibling_count_ok(f: MetaField, before_ids: list[str], amap: dict, removed: set[str],
                      remap: "_Remapper") -> Optional[bool]:
    """For an indexed item (History[2], COM#1 ...) check that the number of siblings dropped as requested.

    Indices are renumbered after a removal, so the id of a removed item may now belong to a survivor.
    """
    m = re.search(r"\[(\d+)\]$", f.id) or re.search(r"#(\d+)$", f.id)
    if not m:
        return None
    base = f.id[:m.start()]
    bracket = m.group(0).startswith("[")
    parent = base.rsplit("/", 1)[0] if "/" in base else ""
    if parent and RX_INDEX.search(parent) and remap.gone(parent):
        return True                     # the whole parent group is gone, and this item with it
    base_after = remap.remap(base)      # the parent may have been renumbered
    tail = r"\[\d+\]$" if bracket else r"#\d+$"
    pat, pat_after = re.compile(re.escape(base) + tail), re.compile(re.escape(base_after) + tail)
    nb = sum(1 for i in before_ids if pat.match(i))
    na = sum(1 for i in amap if pat_after.match(i))
    if bracket and f.backend == "box":          # a lone box has no index in its path
        nb += base in before_ids
        na += base_after in amap
    gone = sum(1 for i in before_ids if pat.match(i) and i in removed)
    if na == nb - gone:
        return True
    # siblings may also have been added in the same run: the removed item must not survive by name and value
    survivors = [amap[i] for i in amap if pat_after.match(i)]
    return not any(s.name == f.name and s.value == f.value for s in survivors)


def compare_fields(before: Inspection, after: Inspection, ops: list[Operation]) -> list[FieldResult]:
    opmap = {op.field_id: op for op in ops if op.action in (REMOVE, EDIT)}
    adds = [op for op in ops if op.action == ADD]
    removed = {fid for fid, op in opmap.items() if op.action == REMOVE}
    packet_removed = {_carrier_of(fid) for fid in removed if fid.endswith("-packet") and _carrier_of(fid)}
    packet_edited = {_carrier_of(fid) for fid, op in opmap.items() if fid.endswith("-packet") and op.action == EDIT
                     and _carrier_of(fid)}
    touched_carriers = {_carrier_of(fid) for fid in opmap if _carrier_of(fid) and not fid.endswith("-packet")}
    if any(op.backend == "xmp" for op in adds):
        touched_carriers.add("xmp")
    amap = after.field_map()
    remap = _Remapper(before, removed)
    # only the file's own packets are numbered in file order (and renumbered when one is removed)
    gone_carriers = sorted(int(c[4:]) if c != "xmp" else 0 for c in packet_removed if "|" not in c)
    packets_before = sum(1 for f in before.fields if f.id.endswith("-packet") and _carrier_of(f.id))
    packets_after = sum(1 for f in after.fields if f.id.endswith("-packet") and _carrier_of(f.id))
    maker_id_removed = any(fid.endswith((":Make", ":Model")) for fid in removed)

    def carrier_shift(fid: str) -> str:
        """XMP carriers are numbered in file order: removing one renumbers the following ones."""
        m = re.match(r"^xmp(?:#(\d+))?([:\-].*)$", fid)
        if not m or not gone_carriers:
            return fid
        idx = int(m.group(1) or 0)
        new = idx - sum(1 for r in gone_carriers if r < idx)
        return ("xmp" if new == 0 else f"xmp#{new}") + m.group(2)
    results: list[FieldResult] = []
    matched: set[str] = set()
    edited_gps = {op.field_id for op in opmap.values() if op.action == EDIT and "GPS" in op.field_id}
    edited_gps |= {f"et:{op.name}" for op in adds if "GPS" in op.name}

    def explains(op: Operation, a: MetaField) -> bool:
        """True when field `a` is what the ADD operation `op` writes."""
        if op.backend == "xmp":
            return a.backend == "xmp" and (a.name == op.name or a.name.startswith(op.name + "["))
        if op.backend == "exiftool":
            return a.id == f"et:{op.name}"
        if op.backend == "box":
            return a.backend == "box" and a.name.split(" ")[0] == op.name
        if op.backend == "chunk":
            return a.name == op.name
        if op.backend == "ffmeta":
            return a.backend == "ffmeta" and a.name.lower() == op.name.lower()
        if op.backend == "mkv" and op.name.startswith("Chapter:"):
            return a.backend == "mkv" and a.name.startswith("Chapter") and (
                (a.name.endswith(":Title") and a.value == op.value) or a.name.endswith(":Start"))
        if op.backend == "mkv" and op.name.startswith("Attachment:"):
            return a.backend == "mkv" and a.name.startswith("Attachment") and \
                a.name.split(":", 1)[-1] == op.name.split(":", 1)[-1]
        return op.backend == a.backend and a.name.split(":")[-1].split(" ")[0].lower() == op.name.split(":")[-1].lower()

    def row(f: MetaField, action: str, proposed, actual, status: str, msg: str = "") -> None:
        results.append(FieldResult(f.id, f.name, f.group, f.namespace, f.category, action, f.value, proposed,
                                   actual, status, msg))

    for f in before.fields:
        if _is_info(f):
            continue
        op = opmap.get(f.id)
        carrier = _carrier_of(f.id) if f.backend == "xmp" else None
        target_id = carrier_shift(remap.remap(f.id))
        a = amap.get(target_id)
        if a is None and target_id.endswith("[1]"):          # box path lost its index when a duplicate went away
            a = amap.get(target_id[:-3])
            if a is not None:
                target_id = target_id[:-3]
        parent_removed = any(_under(f.id, r) for r in removed) or \
            (carrier in packet_removed and not f.id.endswith("-packet"))
        if carrier in packet_edited and not f.id.endswith("-packet"):
            if a is not None:
                matched.add(target_id)
            same = a is not None and a.value == f.value
            row(f, EDIT, "(raw XMP replaced)", a.value if a else None, M.V_PRESERVED if same else M.V_EDITED,
                "" if same else "Changed by the raw XMP edit")
            continue
        if op is None and parent_removed:
            # the element itself is gone; a surviving sibling may now occupy the same index
            row(f, REMOVE, None, None, M.V_REMOVED, "Removed with its parent")
            continue
        if a is not None:
            matched.add(target_id)
        if op is None:
            if f.id.endswith("-packet"):
                members = [x for x in before.fields if x.id.startswith(carrier + ":") and x.datatype != "container"
                           and x.name != "x:xmptk"]
                if a is None and members and all(x.id in removed or any(_under(x.id, r) for r in removed)
                                                 for x in members):
                    row(f, REMOVE, None, None, M.V_REMOVED, "Every property was removed, so the empty packet was dropped")
                elif a is None:
                    row(f, "keep", f.value, None, M.V_UNEXPECTED, "XMP packet disappeared")
                elif (carrier in touched_carriers or (carrier == "xmp" and touched_carriers)) and a.value != f.value:
                    row(f, "keep", f.value, a.value, M.V_PRESERVED, "Packet kept; size changed by the requested property changes")
                elif a.value != f.value:
                    row(f, "keep", f.value, a.value, M.V_UNEXPECTED, "XMP packet changed without a request")
                else:
                    row(f, "keep", f.value, a.value, M.V_PRESERVED)
                continue
            child_touched = any(_under(k, f.id) for k in opmap) or \
                (f.backend == "xmp" and any(op2.name == f.name for op2 in adds))
            replaced = next((o for o in adds if a is not None and explains(o, a)), None)
            if replaced is not None and a.value != f.value:
                ok_value = _same_value(replaced.value, a.value, a) or f.datatype == "container"
                row(f, EDIT, replaced.value, a.value, M.V_EDITED if ok_value else M.V_FAILED,
                    "Existing value replaced by the added field")
            elif a is None and f.name == "xmpNote:HasExtendedXMP" and packets_after < packets_before:
                row(f, REMOVE, None, None, M.V_REMOVED, "Pointer removed together with the emptied extended XMP")
            elif a is None:
                if child_touched and f.datatype == "container":
                    row(f, REMOVE, None, None, M.V_REMOVED, "Container became empty and was pruned")
                elif _container_gone(f.id, removed, amap):
                    row(f, REMOVE, None, None, M.V_REMOVED, "Removed with its now-empty metadata container")
                elif f.backend == "exiftool" and f.group == "MakerNotes" and maker_id_removed:
                    row(f, "keep", f.value, None, M.V_WARNING,
                        "No longer decoded by ExifTool because Make/Model were removed; the maker-note bytes "
                        "themselves were not selected for removal")
                elif f.backend == "exiftool" and f.name.split(":")[-1] in MANDATORY_TAGS and not any(
                        x.backend == "exiftool" and x.namespace == f.namespace
                        and x.name.split(":")[-1] not in MANDATORY_TAGS for x in after.fields):
                    row(f, REMOVE, None, None, M.V_WARNING if f.rendering_critical else M.V_REMOVED,
                        "Placeholder tag dropped by ExifTool because its EXIF directory became empty")
                else:
                    row(f, "keep", f.value, None, M.V_UNEXPECTED, "Field disappeared although it was not selected")
            elif a.value != f.value:
                if child_touched and f.datatype == "container":
                    row(f, "keep", f.value, a.value, M.V_PRESERVED, "Container kept; item count changed as requested")
                elif f.protected and f.datatype == "layout":
                    row(f, "keep", f.value, a.value, M.V_PROTECTED, "Position / size value adjusted to the new file layout")
                elif f.id.replace("Ref", "") in edited_gps or any(f.id == g + "Ref" for g in edited_gps):
                    row(f, EDIT, a.value, a.value, M.V_EDITED, "Hemisphere reference updated with the coordinate")
                else:
                    row(f, "keep", f.value, a.value, M.V_UNEXPECTED, "Value changed although it was not selected")
            else:
                row(f, "keep", f.value, a.value, M.V_PROTECTED if f.protected else M.V_PRESERVED)
        elif op.action == REMOVE and f.id.endswith("-packet") and carrier:
            ok = packets_after == packets_before - len(packet_removed)
            row(f, REMOVE, None, None if ok else (a.value if a else None), M.V_REMOVED if ok else M.V_FAILED,
                "" if ok else "The XMP packet is still present after processing")
        elif op.action == REMOVE:
            sib = _sibling_count_ok(f, remap.ids, amap, removed, remap)
            if sib is True:
                row(f, REMOVE, None, None, M.V_REMOVED)
            elif sib is False:
                row(f, REMOVE, None, a.value if a else None, M.V_FAILED, "Item is still present after processing")
            elif a is None or a.value.strip() in EMPTY_VALUES or re.fullmatch(r"0{8,}", a.value.strip()):
                row(f, REMOVE, None, a.value if a else None, M.V_REMOVED)
            else:
                row(f, REMOVE, None, a.value, M.V_FAILED, "Still present after processing")
        else:   # EDIT
            if f.id.endswith("-packet"):
                stored = _packet_text(after, f.id)
                # property changes requested for the same packet are applied on top of the entered XML
                also = carrier in touched_carriers or (carrier == "xmp" and any(o.backend == "xmp" for o in adds))
                good = a is not None and (also or stored is None or _xml_equal(stored, op.value))
                row(f, EDIT, "(raw XMP)", a.value if a else None, M.V_EDITED if good else M.V_FAILED,
                    "The entered XML, with the other requested property changes applied to it" if good and also
                    else "" if good else "The stored packet differs from the XML that was entered")
            elif a is None:
                row(f, EDIT, op.value, None, M.V_FAILED, "Field is missing after processing")
            elif f.datatype == "binary":
                row(f, EDIT, op.value, a.value, M.V_EDITED, "Binary content replaced from the given file")
            elif _norm(a.value, f) == _norm(op.value, f) or _same_value(op.value, a.value, f):
                row(f, EDIT, op.value, a.value, M.V_EDITED)
            elif a.value != f.value and f.backend in ("exiftool", "ffmeta"):
                row(f, EDIT, op.value, a.value, M.V_WARNING,
                    "Value was changed but is displayed in a different format than requested; please review")
            else:
                row(f, EDIT, op.value, a.value, M.V_FAILED, "Stored value does not match the request")

    # ---- fields present only in the output
    fulfilled: set[int] = set()
    for a in after.fields:              # an added value may also have replaced an existing field
        for op in adds:
            if explains(op, a) and (a.datatype in ("container", "binary") or a.name.endswith(":Start")
                                    or _same_value(op.value, a.value, a) or a.backend == "exiftool"):
                fulfilled.add(id(op))
    for a in after.fields:
        if a.id in matched or _is_info(a):
            continue
        explained: Optional[Operation] = next((op for op in adds if explains(op, a)), None)
        if explained is None:
            # the adapter may name the new field differently: same engine and same value is the same field
            explained = next((op for op in adds if op.backend == a.backend and op.value.strip()
                              and op.value.strip() == a.value.strip()), None)
        if explained is not None:
            fulfilled.add(id(explained))
        fr = FieldResult(a.id, a.name, a.group, a.namespace, a.category, ADD, None, None, a.value, M.V_ADDED)
        if explained is not None:
            fr.proposed = explained.value
            if a.datatype not in ("container", "binary") and not a.name.endswith(":Start") \
                    and not _same_value(explained.value, a.value, a):
                fr.status = M.V_WARNING if a.backend == "exiftool" else M.V_FAILED
                fr.message = "Stored value differs from the requested value"
        elif a.id.endswith("-packet") and (adds or packet_edited):
            fr.message = "XMP packet created for the added properties"
        elif a.backend == "xmp" and (a.id.split(":", 1)[0] in packet_edited or
                                     a.id.split(":", 1)[0].replace("-packet", "") in packet_edited):
            fr.message = "Introduced by the raw XMP edit"
        elif a.backend == "exiftool" and a.id.endswith("Ref") and a.id[:-3] in edited_gps:
            fr.message = "Hemisphere reference written with the coordinate"
        elif a.backend == "exiftool" and a.name in PADDING_TAGS:
            fr.message = "Unused space left where removed data used to be (not metadata)"
        elif a.backend == "exiftool" and a.name.split(":")[-1] in BENIGN_NEW:
            fr.status = M.V_WARNING
            fr.message = "Mandatory version / record marker written together with the new metadata block"
        elif a.category in IDENTIFYING:
            fr.status = M.V_UNEXPECTED
            fr.message = "New potentially identifying metadata appeared in the output"
        else:
            fr.status = M.V_WARNING
            fr.message = "New technical field introduced by the metadata writer"
        results.append(fr)
    for op in adds:
        if id(op) in fulfilled:
            continue
        # asked for, but nothing in the output corresponds to it: the format (or its engine) has no place for it
        results.append(FieldResult("add:" + op.name, op.name, op.backend, "", "other", ADD, None, op.value, None,
                                   M.V_FAILED, "The field was not added: this file format has no place for it"))
    return results


def _track_id(value) -> Optional[int]:
    try:
        return int(str(value), 0)
    except (TypeError, ValueError):
        return None


def _media_streams(tech: Optional[dict], removed_ids: set[int], skip_types=()) -> list[tuple[int, dict]]:
    """(original index, stream) of the real media streams: cover art, removed tracks and stream types that only
    carry metadata in this container (FLV script data) are left out."""
    out = []
    for i, st in enumerate((tech or {}).get("streams", [])):
        if st.get("attached_pic") or _track_id(st.get("id")) in removed_ids or st.get("codec_type") in skip_types:
            continue
        out.append((i, st))
    return out


def _tech_diff(b: list[tuple[int, dict]], a: list[tuple[int, dict]], tb: dict, ta: dict, strict: bool,
               tracks_removed: bool = False, chapters_changed: bool = False) -> list[str]:
    diffs: list[str] = []
    loose_ignore = {"duration", "duration_ts", "time_base", "start_pts", "nb_frames", "codec_tag_string",
                    "bits_per_raw_sample", "has_b_frames", "level", "profile", "id"}
    if len(b) != len(a):
        diffs.append(f"media stream count {len(b)} -> {len(a)}")
    for n, ((_ib, sb), (_ia, sa)) in enumerate(zip(b, a)):
        for k in sorted(set(sb) | set(sa)):
            if not strict and k in loose_ignore:
                continue
            if sb.get(k) != sa.get(k):
                diffs.append(f"stream {n} {k}: {sb.get(k)} -> {sa.get(k)}")
    try:
        db, da = float(tb.get("duration") or 0), float(ta.get("duration") or 0)
        tol = 0.0005 if strict else 0.1
        if tracks_removed and da < db:
            # the removed track may have been the longest one: the container may get shorter, but never
            # shorter than the longest stream that remains
            longest = 0.0
            for _i, st in a:
                try:
                    longest = max(longest, float(st.get("duration") or 0))
                except (TypeError, ValueError):
                    pass
            if da + max(tol, 0.05) < longest:
                diffs.append(f"duration {db} -> {da} (shorter than a remaining stream: {longest})")
        elif abs(db - da) > tol:
            diffs.append(f"duration {db} -> {da}")
    except (TypeError, ValueError):
        pass
    if strict and not chapters_changed and tb.get("chapters") != ta.get("chapters"):
        diffs.append(f"chapters {tb.get('chapters')} -> {ta.get('chapters')}")
    return diffs


def _pick_hashes(hashes: dict[str, str], streams: list[tuple[int, dict]], skip_video: bool) -> list[tuple[str, str]]:
    """Stream hashes of the given streams in order, as (type letter, hash)."""
    by_index = {int(k.split(":")[0]): (k.split(":")[1], v) for k, v in hashes.items() if k.split(":")[0].isdigit()}
    out = []
    for idx, st in streams:
        if idx in by_index and not (skip_video and st.get("codec_type") == "video"):
            out.append(by_index[idx])
    return out


def verify(src: str, out: str, before: Inspection, after: Inspection, ops: list[Operation], adapter: Adapter,
           ctx: Context, report: ProcessReport, strategy: str, extra: Optional[dict] = None) -> None:
    """Fill `report` with comparison rows, checks, hashes and the final status."""
    extra = extra or {}
    removed_tracks = {int(t) for t in extra.get("removed_track_ids", [])}
    stream_altered = bool(extra.get("stream_altered"))
    meta_types = tuple(extra.get("metadata_stream_types", ()))
    report.results = compare_fields(before, after, ops)
    counts = report.counts()
    bad_fields = counts.get(M.V_FAILED, 0) + counts.get(M.V_UNEXPECTED, 0)
    report.add_check("Requested changes applied and unrelated metadata preserved", bad_fields == 0,
                     f"{counts.get(M.V_REMOVED, 0)} removed, {counts.get(M.V_EDITED, 0) + counts.get(M.V_ADDED, 0)} "
                     f"edited/added, {counts.get(M.V_PRESERVED, 0) + counts.get(M.V_PROTECTED, 0)} preserved, "
                     f"{counts.get(M.V_FAILED, 0)} failed, {counts.get(M.V_UNEXPECTED, 0)} unexpected")
    fatal = False

    # ---- structural validity
    structural_ok = not any("Malformed" in w for w in after.warnings)
    report.add_check("Output container parses cleanly", structural_ok,
                     "" if structural_ok else "; ".join(after.warnings)[:300])
    fatal |= not structural_ok

    # ---- residual strings of removed values (metadata regions only; never the compressed media)
    removed_values = [r.original for r in report.results
                      if r.status == M.V_REMOVED and r.original and not r.original.startswith("(")]
    edited_values = [r.original for r in report.results if r.status == M.V_EDITED and r.original
                     and r.original != r.actual]
    kept_text = "\n".join(f.value for f in after.fields if not _is_info(f))
    needles = [v for v in removed_values + edited_values if len(v) >= 8 and v not in kept_text
               and not re.fullmatch(r"[\d\s.,:/+\-]+", v)]
    if needles:
        ctx.report("Scanning output for residual values")
        hits = hashing.residual_scan(out, needles, adapter.scan_exclusions(out), cancel=ctx.cancel)
        report.add_check("Removed values no longer present anywhere in metadata regions", not hits,
                         f"{len(set(needles))} value(s) searched" if not hits else
                         "; ".join(f"'{v[:60]}' still found at byte {o}" for v, o in hits[:5]))
        if hits:
            found = {h[0] for h in hits}
            for r in report.results:
                if r.status == M.V_REMOVED and r.original in found:
                    r.status, r.message = M.V_FAILED, "Value is still present elsewhere in the file"

    # ---- technical parameters
    strict = strategy != M.STRAT_REMUX
    size = os.path.getsize(out)
    sb_list = sa_list = []
    if before.kind == "video" and ffprobe.available():
        tb, ta = before.technical.get("probe"), after.technical.get("probe")
        if tb and ta:
            sb_list, sa_list = _media_streams(tb, removed_tracks, meta_types), _media_streams(ta, set(), meta_types)
            diffs = _tech_diff(sb_list, sa_list, tb, ta, strict, bool(removed_tracks),
                               bool(removed_tracks) or bool(extra.get("chapters_changed")))
            report.add_check("Resolution, frame rate, timing, duration and audio parameters unchanged", not diffs,
                             "; ".join(diffs[:8]))
            fatal |= bool(diffs)
            if removed_tracks:
                gone = len(tb.get("streams", [])) - len(ta.get("streams", []))
                report.add_check(f"{len(removed_tracks)} metadata track(s) removed, all other streams kept",
                                 gone >= len(removed_tracks), f"{len(sa_list)} media stream(s) remain")
        perr = after.technical.get("probe_error")
        report.add_check("Output opens in FFprobe without errors", not perr, perr or "")
        fatal |= bool(perr) and not before.technical.get("probe_error")

    # ---- media payload
    verdicts: list[Optional[bool]] = []
    ctx.report("Hashing media payload")
    # Bytes that were overwritten inside the bitstream on request are put back for the duration of the hash:
    # the media data must then be identical to the original, which proves that nothing else was touched.
    undo = ctx.scratch.get("bs_undo")
    redo = None
    try:
        if undo:
            from app.containers import bitstream as BS
            redo = BS.swap(out, undo)
        hb, ha = adapter.payload_hashes(src, ctx, "before"), adapter.payload_hashes(out, ctx, "after")
    except M.Cancelled:
        raise
    except Exception as exc:            # pragma: no cover - defensive
        hb, ha = {}, {}
        report.add_check("Encoded media payload could be hashed", False, f"{type(exc).__name__}: {exc}")
        fatal = True
    finally:
        if redo:
            BS.swap(out, redo)
    payload_same: Optional[bool] = None
    partial_payload = bool(ctx.scratch.get("mp4_exclude")) or bool(undo)
    if hb and not ha:
        report.add_check("Encoded media payload SHA-256 identical (" + ", ".join(hb) + ")", False,
                         "the payload of the output could not be located")
        payload_same, fatal = False, True
        verdicts.append(False)
    if hb and ha:
        payload_same = hb == ha
        report.hashes["payload_before"], report.hashes["payload_after"] = hb, ha
        label = "Encoded media payload SHA-256 identical (" + ", ".join(hb) + ")"
        if partial_payload:
            label += " outside the deliberately overwritten ranges"
        report.add_check(label, payload_same, next(iter(ha.values())) if payload_same else f"{hb} != {ha}")
        verdicts.append(payload_same)
    cut = ctx.scratch.get("mp4_cut")
    if cut:
        from app.containers.isobmff import Mp4File
        try:
            left = sum(b.size - b.hdr for b in Mp4File(out).top if b.type == b"mdat")
        except (M.MetaForgeError, OSError):
            left = -1
        good = left == cut["media_before"] - cut["bytes"]
        report.add_check("Data of the removed track(s) cut out of the file", good,
                         f"{cut['bytes']} bytes removed, {left} bytes of media data remain")
        fatal |= not good
    wiped = ctx.scratch.get("mp4_wiped")
    if wiped:
        total = sum(n for _o, n in wiped)
        clean = True
        with open(out, "rb") as f:
            for off, n in wiped:
                f.seek(off)
                left = n
                while left > 0 and clean:
                    chunk = f.read(min(left, 4 * 1024 * 1024))
                    if not chunk:
                        clean = False
                    clean = clean and not any(chunk)
                    left -= len(chunk)
        report.add_check("Sample data of the removed track(s) overwritten with zeros", clean, f"{total} bytes verified")
        fatal |= not clean
    streams_same: Optional[bool] = None
    decoded_same: Optional[bool] = None
    if before.kind == "video" and ffprobe.available():
        ctx.report("Hashing encoded video and audio streams")
        sb, sa = ffprobe.stream_hashes(src, ctx.cancel), ffprobe.stream_hashes(out, ctx.cancel)
        if sb and sa:
            pb, pa = _pick_hashes(sb, sb_list, stream_altered), _pick_hashes(sa, sa_list, stream_altered)
            if not sb_list:                      # no probe summary: compare everything FFmpeg hashed
                pb, pa = sorted(sb.items()), sorted(sa.items())
            streams_same = pb == pa and bool(pb or stream_altered)
            report.hashes["streams_before"], report.hashes["streams_after"] = sb, sa
            what = "audio and other untouched streams" if stream_altered else "encoded packets"
            report.add_check(f"Per-stream SHA-256 of {what} identical ({len(pb)} stream(s))", streams_same,
                             "" if streams_same else f"{pb} != {pa}")
            verdicts.append(streams_same)
        elif sb and not sa:
            streams_same = False
            report.add_check("Per-stream SHA-256 of encoded packets identical", False,
                             "FFmpeg hashed the streams of the original but could not hash those of the output")
            verdicts.append(False)
        else:
            report.add_check("Per-stream SHA-256 of encoded packets identical", None, "FFmpeg could not hash the streams")
        if stream_altered:
            ctx.report("Decoding video to compare frames")
            db, da = ffprobe.decoded_video_hash(src, ctx.cancel), ffprobe.decoded_video_hash(out, ctx.cancel)
            decoded_same = bool(db) and db == da
            report.hashes["decoded_video_before"], report.hashes["decoded_video_after"] = db, da
            report.add_check("Decoded video frames identical after the bitstream-level change", decoded_same,
                             db or "FFmpeg could not decode the video")
            verdicts.append(decoded_same)
    if before.kind == "image":
        pb, pa = hashing.pixel_fingerprint(src), hashing.pixel_fingerprint(out)
        if pb and pa:
            aux_removed = bool(extra.get("aux_images_removed"))
            key = "first_sha256" if aux_removed else "sha256"
            decoded_same = pb[key] == pa[key]
            if aux_removed:      # secondary images were removed on request: only the main image is compared
                for k in ("frames", "durations"):
                    pa[k] = pb[k]
            report.hashes["pixels_before"], report.hashes["pixels_after"] = pb[key], pa[key]
            report.add_check(f"Decoded pixels identical ({pb['frames']} frame(s), {pb['size'][0]}x{pb['size'][1]}, {pb['mode']})",
                             decoded_same, "" if decoded_same else "decoded image data differs")
            geo = all(pb[k] == pa[k] for k in ("size", "mode", "frames", "durations", "loop", "has_transparency"))
            report.add_check("Resolution, colour mode, transparency, frame count and frame timing unchanged", geo,
                             "" if geo else f"{ {k: pb[k] for k in ('size', 'mode', 'frames', 'has_transparency')} } -> "
                                            f"{ {k: pa[k] for k in ('size', 'mode', 'frames', 'has_transparency')} }")
            fatal |= not geo
            icc_removed = any(op.action == REMOVE and ("ICC" in op.field_id or "iCCP" in op.field_id) for op in ops)
            if pb["has_icc"] != pa["has_icc"] and not icc_removed:
                report.add_check("ICC colour profile preserved", False, "profile presence changed")
                fatal = True
            elif pb["has_icc"]:
                report.add_check("ICC colour profile preserved", True if pa["has_icc"] else None,
                                 "" if pa["has_icc"] else "removed on explicit request; colours may render differently")
            verdicts.append(decoded_same)
        elif pb and not pa:
            decoded_same = False
            report.add_check("Decoded pixels identical", False, "the original decodes, the output does not")
            verdicts.append(False)
        elif ffprobe.available():
            db, da = ffprobe.decoded_hash(src, ctx.cancel), ffprobe.decoded_hash(out, ctx.cancel)
            if db and da:
                decoded_same = db == da
                report.add_check("Decoded pixels identical (FFmpeg)", decoded_same)
                verdicts.append(decoded_same)
            elif db and not da:
                decoded_same = False
                report.add_check("Decoded pixels identical (FFmpeg)", False, "the original decodes, the output does not")
                verdicts.append(False)
        if exiftool.available() and not hb:
            eb, ea = exiftool.image_data_hash(src), exiftool.image_data_hash(out)
            if eb and ea:
                report.add_check("ExifTool image-data hash identical", eb == ea)
                verdicts.append(eb == ea)
                payload_same = eb == ea if payload_same is None else payload_same
            elif eb and not ea:
                report.add_check("ExifTool image-data hash identical", False,
                                 "ExifTool hashed the image data of the original but not of the output")
                verdicts.append(False)
                payload_same = False

    if any(v is False for v in verdicts):
        report.media_verdict = M.M_REENCODED
        fatal = True
    elif stream_altered:
        report.media_verdict = M.M_DECODED_IDENTICAL
    elif streams_same or (before.kind == "image" and payload_same):
        report.media_verdict = M.M_BYTE_IDENTICAL
    elif payload_same:
        report.media_verdict = M.M_CONTAINER_ONLY
    elif decoded_same:
        report.media_verdict = M.M_DECODED_IDENTICAL
    else:
        report.media_verdict = M.M_UNVERIFIED

    # ---- playable / viewable
    if ctx.full_decode_check and ffprobe.available() and before.kind == "video":
        if size <= ctx.decode_check_limit:
            ctx.report("Decoding output to confirm it plays")
            ok, err = ffprobe.decode_check(out, ctx.cancel)
            if ok:
                report.add_check("Output decodes completely without errors", True)
            else:
                ok_before, err_before = ffprobe.decode_check(src, ctx.cancel)
                same = (not ok_before) and _decoder_text(err_before, src) == _decoder_text(err, out)
                if same:
                    report.add_check("Output decodes completely without errors", None,
                                     "the decoder reports exactly the same messages for the original file")
                else:
                    report.add_check("Output decodes completely without errors", False, err[:300])
                    fatal = True
        elif streams_same:
            report.add_check("Output decodes completely without errors", None,
                             "Skipped for large file (identical stream hashes already prove the media is unchanged)")
        else:
            report.add_check("Output decodes completely without errors", None,
                             "Skipped for large file; raise the size limit in Settings to run it")
    elif before.kind == "image" and decoded_same is not None:
        report.add_check("Output image opens and decodes", True)

    # ---- independent ExifTool cross-check
    if before.exiftool and after.exiftool:
        added = 0
        for key in sorted(set(before.exiftool) | set(after.exiftool)):
            if key.split(":")[0] in ET_INFO_GROUPS:
                continue
            vb, va = before.exiftool.get(key), after.exiftool.get(key)
            if vb != va:
                change = "added" if vb is None else "removed" if va is None else "changed"
                added += change == "added" and key.split(":")[-1] not in BENIGN_NEW and key not in PADDING_TAGS
                report.crosscheck.append({"tag": key, "before": vb, "after": va, "change": change})
        has_adds = any(op.action in (ADD, EDIT) for op in ops)
        # ExifTool sometimes cannot parse the source completely (it says so); what it then reads from the output
        # for the first time is not new metadata
        blind = any(before.exiftool.get(k) and before.exiftool.get(k) != after.exiftool.get(k)
                    for k in ("ExifTool:Warning", "ExifTool:Error"))
        report.add_check("Independent ExifTool comparison shows no unrequested new tags",
                         True if added == 0 else (None if has_adds or strategy == M.STRAT_REMUX or removed_tracks
                                                  or blind else False),
                         f"{len(report.crosscheck)} tag difference(s), {added} new" +
                         ("" if added == 0 else " - ExifTool could not read the source file completely, so it sees "
                          "these tags for the first time" if blind else " - review the cross-check list"))

    elif exiftool.available() and (before.exiftool or after.exiftool):
        report.add_check("Independent ExifTool comparison shows no unrequested new tags", None,
                         "ExifTool could read only one of the two files, so the comparison was not possible")

    report.findings_before, report.findings_after = len(before.findings), len(after.findings)
    counts = report.counts()
    bad_fields = counts.get(M.V_FAILED, 0) + counts.get(M.V_UNEXPECTED, 0)
    failed_checks = [c for c in report.checks if c["ok"] is False]
    if fatal:
        report.status = M.S_FAILED
    elif bad_fields or failed_checks or report.media_verdict == M.M_UNVERIFIED:
        report.status = M.S_PARTIAL
    else:
        report.status = M.S_SUCCESS
    if report.media_verdict == M.M_UNVERIFIED:
        report.notes.append("Media preservation could not be independently verified for this format")
