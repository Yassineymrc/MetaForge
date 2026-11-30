"""Recursive handling of files embedded in other files.

A secondary picture stored behind a JPEG's main image, the video of a motion photo, a document embedded in a
Photoshop smart object, cover art in a video: each is a complete file with metadata of its own. The parent adapter
hands such items over as bytes; here every item is inspected and edited by the adapter of its own format (which
may again find embedded items), and the results are folded back into the parent:

* fields get the id ``emb:<item key>|<field id>`` and a name prefixed with the item's label,
* operations on those fields are applied to the item with the item format's own lossless engine,
* the encoded payload of every item is hashed with the item format's own payload hash, so the parent's
  verification proves that the embedded picture / video itself was not altered.
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from typing import Optional

from app.core.models import (ADD, ApplyResult, Context, Inspection, MetaField, MetaForgeError, Operation, StructNode)

MAX_DEPTH = 4                      # embedded files inside embedded files inside ... (guards against crafted loops)
_local = threading.local()


@dataclass
class EmbeddedItem:
    key: str                       # stable id inside the parent, e.g. "picture[1]", "smartobject[2]"
    label: str                     # how the item is called in field names
    data: bytes
    ext: str = ""                  # extension hint (the content decides anyway)


def _depth() -> int:
    return getattr(_local, "depth", 0)


class _Temp:
    """A private scratch folder holding one embedded item as a file."""

    def __init__(self, item: EmbeddedItem):
        from app.formats import registry
        self.dir = tempfile.mkdtemp(prefix="mf_emb_")
        ext = item.ext if item.ext and len(item.ext) <= 6 and item.ext[1:].isalnum() else ".bin"
        self.path = os.path.join(self.dir, "item" + ext)
        with open(self.path, "wb") as f:
            f.write(item.data)
        real = registry.sniff(self.path)
        if real and real != ext:
            better = os.path.join(self.dir, "item" + real)
            os.replace(self.path, better)
            self.path = better
        self.adapter = registry.resolve(self.path)[0] if item.data else None

    def __enter__(self) -> "_Temp":
        _local.depth = _depth() + 1
        return self

    def __exit__(self, *exc) -> None:
        _local.depth = _depth() - 1
        shutil.rmtree(self.dir, ignore_errors=True)


def prefix(item: EmbeddedItem) -> str:
    return f"emb:{item.key}|"


def inspect_items(items: list[EmbeddedItem], insp: Inspection, ctx: Context) -> None:
    """Add the metadata fields of every embedded item to the parent's inspection."""
    if _depth() >= MAX_DEPTH:
        if items:
            insp.warnings.append("Embedded files are nested too deeply; the innermost ones are not inspected")
        return
    from app.core import engine
    for item in items:
        with _Temp(item) as tmp:
            if tmp.adapter is None:
                insp.warnings.append(f"{item.label}: its format is not one MetaForge can inspect; it is kept as it is")
                insp.structure.append(StructNode(f"embedded: {item.label}", None, len(item.data), "format not supported"))
                continue
            try:
                sub = engine.inspect_file(tmp.path, ctx, use_cache=False)
            except MetaForgeError as exc:
                insp.warnings.append(f"{item.label}: could not be inspected ({exc})")
                continue
        shown = 0
        for f in sub.fields:
            if f.protected:
                continue                # structure of the embedded file: nothing the user can act on
            shown += 1
            insp.fields.append(dataclasses.replace(
                f, id=prefix(item) + f.id, name=f"{item.label} > {f.name}", offset=None,
                location=f"{item.label} ({sub.format}): {f.location}"))
        insp.structure.append(StructNode(f"embedded: {item.label}", None, len(item.data),
                                         f"{sub.format}, {shown} metadata field(s)"))
        for w in sub.warnings:
            if "does not match the content" not in w:
                insp.warnings.append(f"{item.label}: {w}")
        insp.provenance += [f"{item.label}: {p}" for p in sub.provenance]


def apply_items(items: list[EmbeddedItem], ops: list[Operation], ctx: Context, res: ApplyResult) -> dict[str, bytes]:
    """Apply the operations that address embedded items. Returns {item key: new bytes} for changed items.

    Every item goes through the complete engine of its own format - inspection, lossless edit and independent
    verification (payload hashes, stream hashes, decode checks) - in a private scratch folder. Only a result
    that its own verification accepted is put back into the parent.
    """
    out: dict[str, bytes] = {}
    from app.core import engine
    from app.core import models as M
    from app.core.output import OutputOptions
    for item in items:
        pre = prefix(item)
        mine = [dataclasses.replace(op, field_id=op.field_id[len(pre):]) for op in ops
                if op.action != ADD and op.field_id.startswith(pre)]
        if not mine:
            continue
        with _Temp(item) as tmp:
            if tmp.adapter is None:
                res.problems.append(f"{item.label}: its format is not supported, nothing was changed in it")
                continue
            out_dir = os.path.join(tmp.dir, "out")
            child = Context(cancel=ctx.cancel, allow_remux=False, compact_tracks=ctx.compact_tracks,
                            full_decode_check=ctx.full_decode_check, decode_check_limit=ctx.decode_check_limit)
            report = engine.process_file(tmp.path, mine, OutputOptions(mode="directory", directory=out_dir, suffix=""),
                                         child)
            new = b""
            if report.output and os.path.isfile(report.output):
                with open(report.output, "rb") as f:
                    new = f.read()
        if report.status == M.S_CANCELLED:
            raise M.Cancelled("Operation cancelled")
        if report.status not in (M.S_SUCCESS, M.S_PARTIAL) or not new:
            why = report.errors + [c["name"] + (": " + c["detail"] if c["detail"] else "")
                                   for c in report.checks if c["ok"] is False]
            res.problems.append(f"{item.label}: left unchanged because its own verification did not pass ("
                                + ("; ".join(why)[:400] or report.status) + ")")
            continue
        res.notes += [f"{item.label}: {n}" for n in report.notes]
        res.notes.append(f"{item.label}: verified by the {tmp.adapter.name.split(' (')[0]} engine - "
                         f"{M.MEDIA_VERDICT_TEXT.get(report.media_verdict, report.media_verdict)}")
        if report.status == M.S_PARTIAL:
            res.problems += [f"{item.label}: {e}" for e in report.errors] or \
                [f"{item.label}: some of the requested changes could not be fully verified"]
        if new != item.data:
            out[item.key] = new
            # the item changed on request and was verified by its own engine: the parent compares that verdict
            ctx.scratch.setdefault("emb_verified", {})[item.key] = report.media_verdict
    return out


def item_hashes(items: list[EmbeddedItem], ctx: Context) -> dict[str, str]:
    """Payload hashes of the embedded items, computed by the adapter of each item's own format.

    An item whose format has no payload hash (or is not supported) is hashed as a whole. An item that was edited
    in this run was verified by its own engine (which may legitimately have removed a track from an embedded
    video, for example); it is represented by that verdict instead of a raw hash.
    """
    out: dict[str, str] = {}
    if _depth() >= MAX_DEPTH:
        return out
    verified = ctx.scratch.get("emb_verified", {})
    for item in items:
        if item.key in verified:
            out[f"embedded {item.key}"] = "verified by its own engine: " + str(verified[item.key])
            continue
        hashes: dict[str, str] = {}
        with _Temp(item) as tmp:
            if tmp.adapter is not None:
                try:
                    hashes = tmp.adapter.payload_hashes(tmp.path, Context(cancel=ctx.cancel), "embedded")
                except MetaForgeError:
                    hashes = {}
        if not hashes:
            hashes = {"bytes": hashlib.sha256(item.data).hexdigest()}
        for name, value in hashes.items():
            out[f"embedded {item.key} {name}"] = value
    return out


def item_exclusions(placed: list[tuple[EmbeddedItem, int]]) -> list[tuple[int, int]]:
    """Byte ranges of the parent file that hold encoded media of embedded items (item, offset in the parent)."""
    out: list[tuple[int, int]] = []
    if _depth() >= MAX_DEPTH:
        return [(base, base + len(item.data)) for item, base in placed]
    for item, base in placed:
        ranges = [(0, len(item.data))]
        with _Temp(item) as tmp:
            if tmp.adapter is not None:
                try:
                    ranges = tmp.adapter.scan_exclusions(tmp.path)
                except MetaForgeError:
                    pass
        out += [(base + s, base + e) for s, e in ranges]
    return out


def pad_to(data: bytes, size: int) -> Optional[bytes]:
    """`data` followed by zero bytes up to `size`; None when it is longer than that."""
    if len(data) > size:
        return None
    return data + bytes(size - len(data))
