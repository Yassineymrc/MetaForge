"""Reusable presets: explicit, ordered rules that turn an inspection into a list of operations.

Rule evaluation is deterministic: every rule whose ``match`` fits a field is applied in
order and the last one wins. Fields that are protected, not removable, or
rendering-critical (unless the rule says ``"force": true``) are never touched.
"""
from __future__ import annotations

import copy
import fnmatch
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.core.models import ADD, EDIT, KEEP, REMOVE, Inspection, MetaField, MetaForgeError, Operation
from app.core.settings import data_dir
from app.security.audit import PRIVATE_PATH_REGEX

FORMAT_TAG = "metaforge_preset"
FORMAT_VERSION = 1


@dataclass
class Preset:
    name: str
    description: str = ""
    rules: list[dict[str, Any]] = field(default_factory=list)
    additions: list[dict[str, str]] = field(default_factory=list)    # {backend, name, value}
    builtin: bool = False

    def to_json(self) -> dict:
        return {FORMAT_TAG: FORMAT_VERSION, "name": self.name, "description": self.description,
                "rules": self.rules, "additions": self.additions}

    @classmethod
    def from_json(cls, data: dict) -> "Preset":
        if not isinstance(data, dict) or FORMAT_TAG not in data:
            raise MetaForgeError("Not a MetaForge preset file")
        rules = data.get("rules", [])
        if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
            raise MetaForgeError("Preset rules are malformed")
        for r in rules:
            if r.get("action") not in (KEEP, REMOVE, EDIT):
                raise MetaForgeError(f"Unknown preset action: {r.get('action')!r}")
            rx = (r.get("match") or {}).get("value_regex")
            if rx:
                try:
                    re.compile(rx)
                except re.error as exc:
                    raise MetaForgeError(f"Invalid regular expression in preset: {exc}") from None
        return cls(name=str(data.get("name", "Imported preset")), description=str(data.get("description", "")),
                   rules=rules, additions=[a for a in data.get("additions", []) if isinstance(a, dict)])


def _as_list(v) -> list:
    return v if isinstance(v, list) else [v]


def rule_matches(match: dict, f: MetaField) -> bool:
    for key, want in (match or {}).items():
        if key == "category":
            if f.category not in _as_list(want):
                return False
        elif key == "sensitivity":
            if f.sensitivity not in _as_list(want):
                return False
        elif key == "group":
            if not any(fnmatch.fnmatchcase(f.group.lower(), w.lower()) for w in _as_list(want)):
                return False
        elif key == "backend":
            if f.backend not in _as_list(want):
                return False
        elif key == "name":
            if not any(fnmatch.fnmatchcase(f.name.lower(), w.lower()) for w in _as_list(want)):
                return False
        elif key == "namespace":
            if not any(fnmatch.fnmatchcase(f.namespace.lower(), w.lower()) for w in _as_list(want)):
                return False
        elif key == "value_regex":
            if f.datatype == "container" or not re.search(want, f.value or "", re.I):
                return False
        else:
            return False        # unknown criteria never match (fail closed)
    return True


def plan(preset: Preset, insp: Inspection) -> list[Operation]:
    """Resolve a preset against an inspection into explicit operations."""
    ops: list[Operation] = []
    for f in insp.fields:
        if f.protected:
            continue
        action, value, forced = KEEP, "", False
        for rule in preset.rules:
            if rule_matches(rule.get("match", {}), f):
                action, value, forced = rule["action"], str(rule.get("value", "")), bool(rule.get("force"))
        if action == REMOVE:
            if not f.removable or ((f.rendering_critical or f.stream_level) and not forced):
                continue
            ops.append(Operation(REMOVE, f.id, explicit=forced))
        elif action == EDIT:
            if f.editable and f.value != value and (forced or not f.stream_level):
                ops.append(Operation(EDIT, f.id, value, explicit=forced))
    for a in preset.additions:
        if a.get("name") and a.get("backend"):
            ops.append(Operation(ADD, value=str(a.get("value", "")), name=a["name"], backend=a["backend"]))
    return prune_redundant(ops, insp)


def prune_redundant(ops: list[Operation], insp: Inspection) -> list[Operation]:
    """Drop removals that are implied by the removal of a parent (keeps reports and tool calls small)."""
    removed = {op.field_id for op in ops if op.action == REMOVE}
    packets = {fid[:-7] for fid in removed if fid.endswith("-packet")}
    out = []
    for op in ops:
        if op.action in (REMOVE, EDIT) and op.field_id.startswith("xmp") and not op.field_id.endswith("-packet"):
            if op.field_id.split(":", 1)[0] in packets:
                continue
        if op.action == REMOVE and any(op.field_id != r and (op.field_id.startswith(r + "/") or
                                                               op.field_id.startswith(r + "[")) for r in removed):
            continue
        out.append(op)
    return out


_PRIVATE_NAMES = ["*creatorAtom:fullPath*", "*aeprojectlink*fullpath*", "*uncProjectPath*", "*posixProjectPath*",
                  "*projectpath*"]
_ID_NAMES = ["xmpMM:DocumentID", "xmpMM:InstanceID", "xmpMM:OriginalDocumentID", "*stRef:documentID",
             "*stRef:instanceID", "*stRef:originalDocumentID"]

BUILTINS: list[Preset] = [
    Preset("Full Deep Clean",
           "Removes every non-essential metadata field that can safely be removed. Keeps structural fields and "
           "anything that changes how the media is displayed (ICC profile, orientation).",
           rules=[{"match": {}, "action": REMOVE},
                  {"match": {"category": ["technical", "structure", "rendering"]}, "action": KEEP},
                  {"match": {"category": "padding", "value_regex": "all zero"}, "action": KEEP}],
           builtin=True),
    Preset("Original Preservation", "Keeps every original field unchanged. Useful as an inspection baseline.",
           rules=[], builtin=True),
    Preset("After Effects Privacy",
           "Keeps genuine After Effects / MainConcept export information (CreatorTool, XMP toolkit, handler names, "
           "history, technical properties). Removes private project paths, user names in paths and document identifiers.",
           rules=[{"match": {"value_regex": PRIVATE_PATH_REGEX}, "action": REMOVE},
                  {"match": {"name": _PRIVATE_NAMES}, "action": REMOVE},
                  {"match": {"name": _ID_NAMES}, "action": REMOVE}],
           builtin=True),
    Preset("Premiere Pro Privacy",
           "Keeps genuine Premiere Pro export information. Removes private project paths, user names in paths, "
           "private project metadata and document identifiers.",
           rules=[{"match": {"value_regex": PRIVATE_PATH_REGEX}, "action": REMOVE},
                  {"match": {"name": _PRIVATE_NAMES + ["premierePrivateProjectMetaData:*"]}, "action": REMOVE},
                  {"match": {"name": _ID_NAMES}, "action": REMOVE}],
           builtin=True),
    Preset("Anonymous Image",
           "Removes personal, device and geographical metadata (GPS, author, camera, serial numbers, identifiers, "
           "history, thumbnails, dates, software). Keeps colour profile and orientation so the picture looks the same.",
           rules=[{"match": {"category": ["location", "identity", "device", "identifier", "history", "path",
                                          "thumbnail", "timestamp", "software", "provenance"]}, "action": REMOVE},
                  {"match": {"group": "MakerNotes"}, "action": REMOVE},
                  {"match": {"value_regex": PRIVATE_PATH_REGEX}, "action": REMOVE}],
           builtin=True),
    Preset("Location Cleanup",
           "Removes GPS coordinates, named locations and explicit timezone fields. Everything else is kept.",
           rules=[{"match": {"category": "location"}, "action": REMOVE}],
           builtin=True),
    Preset("Custom", "Starts with every field preserved. Duplicate it and add your own rules.", rules=[], builtin=True),
]


class PresetManager:
    def __init__(self, directory: Optional[Path] = None):
        self.dir = directory or (data_dir() / "presets")
        self.dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _file_name(name: str) -> str:
        import hashlib
        safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in name).strip(" .") or "preset"
        # the digest keeps long or look-alike names from colliding on disk
        return f"{safe[:80]}-{hashlib.sha1(name.encode('utf-8')).hexdigest()[:8]}.json"

    def list(self) -> list[Preset]:
        out = [copy.deepcopy(p) for p in BUILTINS]
        for f in sorted(self.dir.glob("*.json")):
            try:
                p = Preset.from_json(json.loads(f.read_text(encoding="utf-8")))
                if not any(p.name == b.name for b in out):
                    out.append(p)
            except (OSError, json.JSONDecodeError, MetaForgeError):
                continue
        return out

    def get(self, name: str) -> Optional[Preset]:
        return next((p for p in self.list() if p.name == name), None)

    def names(self) -> list[str]:
        return [p.name for p in self.list()]

    def save(self, preset: Preset) -> None:
        if any(b.name == preset.name for b in BUILTINS):
            raise MetaForgeError("Built-in presets cannot be overwritten; duplicate the preset under a new name")
        preset.builtin = False
        self.delete(preset.name)        # the name, not the file name, is the identity of a preset
        (self.dir / self._file_name(preset.name)).write_text(json.dumps(preset.to_json(), indent=2), encoding="utf-8")

    def delete(self, name: str) -> None:
        if any(b.name == name for b in BUILTINS):
            raise MetaForgeError("Built-in presets cannot be deleted")
        for f in self.dir.glob("*.json"):
            try:
                if json.loads(f.read_text(encoding="utf-8")).get("name") == name:
                    f.unlink()
            except (OSError, json.JSONDecodeError):
                continue

    def rename(self, old: str, new: str) -> None:
        p = self.get(old)
        if p is None or p.builtin:
            raise MetaForgeError("Only custom presets can be renamed")
        if self.get(new) is not None:
            raise MetaForgeError(f"A preset named '{new}' already exists")
        self.delete(old)
        p.name = new
        self.save(p)

    def unique_name(self, base: str) -> str:
        names = set(self.names())
        if base not in names:
            return base
        i = 2
        while f"{base} ({i})" in names:
            i += 1
        return f"{base} ({i})"

    def duplicate(self, name: str, new_name: Optional[str] = None) -> Preset:
        p = self.get(name)
        if p is None:
            raise MetaForgeError(f"Preset '{name}' not found")
        q = copy.deepcopy(p)
        q.name = self.unique_name(new_name or f"{name} copy")
        q.builtin = False
        self.save(q)
        return q

    def export(self, name: str, path: str) -> None:
        p = self.get(name)
        if p is None:
            raise MetaForgeError(f"Preset '{name}' not found")
        Path(path).write_text(json.dumps(p.to_json(), indent=2), encoding="utf-8")

    def import_file(self, path: str) -> Preset:
        if Path(path).stat().st_size > 4 * 1024 * 1024:
            raise MetaForgeError("Preset file is too large")
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MetaForgeError(f"Could not read preset: {exc}") from None
        p = Preset.from_json(data)
        p.name = self.unique_name(p.name)
        self.save(p)
        return p


def preset_from_operations(name: str, ops: list[Operation], insp: Inspection, description: str = "") -> Preset:
    """Turn a hand-made selection into a reusable preset (exact field-name rules)."""
    fmap = insp.field_map()
    rules: list[dict] = []
    additions: list[dict] = []
    for op in ops:
        f = fmap.get(op.field_id)
        if op.action == ADD:
            additions.append({"backend": op.backend, "name": op.name, "value": op.value})
        elif f is not None:
            # generalise array indices so the rule applies to files with a different item count
            pattern = re.sub(r"\[\d+\]", "[[]*]", f.name)
            rule = {"match": {"name": pattern, "group": f.group}, "action": op.action}
            if op.action == EDIT:
                rule["value"] = op.value
            if f.rendering_critical or f.stream_level:
                rule["force"] = True
            if rule not in rules:
                rules.append(rule)
    return Preset(name=name, description=description, rules=rules, additions=additions)
