"""Shared data model used by every layer of MetaForge.

Nothing in this module touches the filesystem or the UI.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Optional

# ---- actions -------------------------------------------------------------
KEEP = "keep"
REMOVE = "remove"
EDIT = "edit"
ADD = "add"

# ---- verification states ---------------------------------------------------
V_PRESERVED = "preserved"        # green
V_REMOVED = "removed"            # red
V_EDITED = "edited"              # blue
V_ADDED = "added"                # blue
V_WARNING = "warning"            # orange
V_PROTECTED = "protected"        # grey
V_FAILED = "failed"
V_UNEXPECTED = "unexpected"

# ---- media preservation verdicts ------------------------------------------
M_BYTE_IDENTICAL = "byte_identical_streams"
M_DECODED_IDENTICAL = "identical_decoded_media"
M_CONTAINER_ONLY = "container_only_changes"
M_UNVERIFIED = "unverified_preservation"
M_REENCODED = "media_changed"

MEDIA_VERDICT_TEXT = {
    M_BYTE_IDENTICAL: "Encoded media streams are byte-identical",
    M_DECODED_IDENTICAL: "Decoded media is identical",
    M_CONTAINER_ONLY: "Container-only changes, media payload identical",
    M_UNVERIFIED: "Media preservation could not be verified",
    M_REENCODED: "Media data CHANGED",
}

# ---- overall status --------------------------------------------------------
S_SUCCESS = "success"
S_PARTIAL = "partial"
S_FAILED = "failed"
S_SKIPPED = "skipped"
S_CANCELLED = "cancelled"

# ---- strategies ------------------------------------------------------------
STRAT_NONE = "No changes"
STRAT_NATIVE = "Strategy 1 - native metadata editing"
STRAT_REBUILD = "Strategy 2 - lossless container reconstruction"
STRAT_REMUX = "Strategy 3 - FFmpeg stream-copy remux"


@dataclass
class MetaField:
    """One discovered piece of metadata."""
    id: str                      # stable identifier inside one file
    name: str                    # display name, e.g. "xmp:CreatorTool"
    value: str                   # display value
    group: str = ""              # XMP, EXIF, QuickTime, PNG ...
    namespace: str = ""          # namespace URI or sub-group
    category: str = "other"
    sensitivity: str = "none"    # high | medium | low | none
    removable: bool = True
    editable: bool = False
    protected: bool = False      # structural, never touched
    rendering_critical: bool = False
    backend: str = ""            # xmp | box | segment | chunk | exiftool | ffmeta
    location: str = ""           # container location
    offset: Optional[int] = None
    size: Optional[int] = None
    datatype: str = "text"       # text | date | integer | real | binary
    note: str = ""
    writable: bool = True        # individually writable (False: only removable with its whole block)
    stream_level: bool = False   # stored inside the encoded bitstream; changed only on explicit request
    tag_id: Optional[int] = None # numeric tag id (EXIF) used by the native in-place engine

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ApplyResult:
    strategy: str = STRAT_NATIVE
    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    extra: dict = field(default_factory=dict)      # facts the verifier needs (removed tracks, altered streams)


@dataclass
class Context:
    """Per-operation runtime context handed to adapters."""
    cancel: Any = None                 # callable -> bool
    progress: Any = None               # callable(stage: str, fraction: float | None)
    allow_remux: bool = False
    full_decode_check: bool = True
    decode_check_limit: int = 300 * 1024 * 1024
    compact_tracks: bool = True        # removed tracks: cut their data out (True) or overwrite it with zeros (False)
    scratch: dict = field(default_factory=dict)    # per-file data shared between apply and verify

    def cancelled(self) -> bool:
        return bool(self.cancel and self.cancel())

    def report(self, stage: str, fraction: Optional[float] = None) -> None:
        if self.progress:
            self.progress(stage, fraction)


@dataclass
class Operation:
    """A user (or preset) request applying to one field."""
    action: str                  # remove | edit | add
    field_id: str = ""           # for remove/edit
    value: str = ""              # for edit/add
    name: str = ""               # for add: e.g. "xmp:dc:title", "exif:Artist"
    backend: str = ""            # for add
    explicit: bool = False       # user set it by hand (may touch rendering-critical)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StructNode:
    """Node of the forensic structure tree (box / chunk / segment)."""
    label: str
    offset: Optional[int] = None
    size: Optional[int] = None
    detail: str = ""
    children: list["StructNode"] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"label": self.label, "offset": self.offset, "size": self.size,
                "detail": self.detail, "children": [c.to_dict() for c in self.children]}


@dataclass
class Finding:
    """A privacy audit finding."""
    kind: str                    # username, path, email, gps ...
    severity: str                # high | medium | low
    confidence: str              # confirmed | heuristic
    field_id: str
    field_name: str
    location: str
    excerpt: str
    explanation: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Inspection:
    path: str
    format: str = ""             # e.g. "MP4"
    kind: str = ""               # image | video
    adapter: str = ""
    size: int = 0
    fields: list[MetaField] = field(default_factory=list)
    structure: list[StructNode] = field(default_factory=list)
    xmp_packets: list[tuple[str, str]] = field(default_factory=list)  # (location, xml)
    exiftool: dict[str, Any] = field(default_factory=dict)             # raw tag dump
    technical: dict[str, Any] = field(default_factory=dict)            # ffprobe/pillow summary
    warnings: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    provenance: list[str] = field(default_factory=list)                # C2PA etc.
    real_ext: str = ""                                                 # extension matching the actual content

    def field_map(self) -> dict[str, MetaField]:
        return {f.id: f for f in self.fields}


@dataclass
class FieldResult:
    """One row of the before/after comparison."""
    field_id: str
    name: str
    group: str
    namespace: str
    category: str
    action: str
    original: Optional[str]
    proposed: Optional[str]
    actual: Optional[str]
    status: str
    message: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ProcessReport:
    source: str
    output: str = ""
    status: str = S_FAILED
    strategy: str = STRAT_NONE
    media_verdict: str = M_UNVERIFIED
    started: str = ""
    finished: str = ""
    preset: str = ""
    results: list[FieldResult] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)       # {name, ok, detail}
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    crosscheck: list[dict] = field(default_factory=list)   # ExifTool independent diff
    hashes: dict[str, Any] = field(default_factory=dict)
    findings_before: int = 0
    findings_after: int = 0

    def add_check(self, name: str, ok: Optional[bool], detail: str = "") -> None:
        self.checks.append({"name": name, "ok": ok, "detail": detail})

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.results:
            out[r.status] = out.get(r.status, 0) + 1
        return out

    def to_dict(self) -> dict:
        d = asdict(self)
        d["media_verdict_text"] = MEDIA_VERDICT_TEXT.get(self.media_verdict, self.media_verdict)
        d["counts"] = self.counts()
        return d


class MetaForgeError(Exception):
    """Base class for expected, user-presentable errors."""


class UnsupportedOperation(MetaForgeError):
    pass


class MalformedFile(MetaForgeError):
    pass


class Cancelled(MetaForgeError):
    pass
