"""Privacy / forensic audit over *metadata fields* (never over compressed media bytes).

Each finding names the exact field or container structure responsible and states whether
it is confirmed (the field is by definition that kind of information, or the value
matches an unambiguous pattern) or heuristic (a guess from a name or a text preview).
"""
from __future__ import annotations

import re

from app.core.models import Finding, Inspection, MetaField
from app.formats.base import ET_INFO_GROUPS

RX_WIN_USER = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([^\\/:*?\"<>|\r\n]+)", re.I)
RX_WIN_PATH = re.compile(r"(?<![A-Za-z])[A-Za-z]:\\[^\s\"<>|*?]{3,}")
RX_UNC = re.compile(r"\\\\([A-Za-z0-9._\-]{2,})\\[^\s\"<>|]+")
RX_MAC_USER = re.compile(r"/Users/([^/\s\"<>]+)/")
RX_NIX_USER = re.compile(r"/home/([^/\s\"<>]+)/")
RX_VOLUME = re.compile(r"/Volumes/[^\s\"<>]+")
RX_FILE_URL = re.compile(r"file://[^\s\"<>]+", re.I)
RX_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
RX_PROJECT = re.compile(r"[^\s\\/\"<>|]+\.(aep|aepx|prproj|psd|psb|ai|indd|blend|drp|fcpxml|veg|sesx|mogrt)\b", re.I)
RX_GPS_NAME = re.compile(r"(gps(?!version)|latitude|longitude|iso6709|©xyz|\bloci\b)", re.I)
RX_SERIAL_NAME = re.compile(r"(serial|imageuniqueid|cameraid|deviceid)", re.I)
RX_HOST_NAME = re.compile(r"(hostname|computername|machinename|\bhost\b)", re.I)
RX_USER_NAME = re.compile(r"(username|\buser\b|ownername|loginname)", re.I)
PRIVATE_PATH_REGEX = r"([A-Za-z]:[\\/]+Users[\\/]|/Users/[^/\s]+/|/home/[^/\s]+/|\\\\[A-Za-z0-9._\-]{2,}\\)"

SYSTEM_USERS = {"public", "default", "all users", "shared"}


def _short(text: str, limit: int = 120) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "..."


def audit(insp: Inspection) -> list[Finding]:
    out: list[Finding] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, severity: str, confidence: str, f: MetaField, excerpt: str, why: str) -> None:
        if (kind, f.id) in seen:
            return
        seen.add((kind, f.id))
        out.append(Finding(kind, severity, confidence, f.id, f.name, f.location or f.group, _short(excerpt), why))

    for f in insp.fields:
        if f.backend == "exiftool" and f.group in ET_INFO_GROUPS:
            continue            # filesystem facts, not embedded metadata
        v = f.value or ""
        opaque = f.datatype == "binary"
        conf = "heuristic" if opaque else "confirmed"
        if f.datatype != "container" and not f.id.endswith("-packet"):
            for m in RX_WIN_USER.finditer(v):
                user = m.group(1).strip()
                if user.lower() not in SYSTEM_USERS:
                    add("username", "high", conf, f, user, "Windows account name embedded in a file path")
            for rx in (RX_MAC_USER, RX_NIX_USER):
                for m in rx.finditer(v):
                    if m.group(1).lower() not in SYSTEM_USERS:
                        add("username", "high", conf, f, m.group(1), "Account name embedded in a file path")
            m = RX_WIN_PATH.search(v) or RX_VOLUME.search(v) or RX_FILE_URL.search(v) or RX_MAC_USER.search(v) \
                or RX_NIX_USER.search(v)
            if m:
                add("filesystem path", "high", conf, f, m.group(0), "Absolute filesystem path from the authoring computer")
            m = RX_UNC.search(v)
            if m:
                add("computer name", "high", conf, f, m.group(1), "Network host name embedded in a UNC path")
            m = RX_EMAIL.search(v)
            if m:
                add("email address", "high", conf, f, m.group(0), "Email address")
            m = RX_PROJECT.search(v)
            if m:
                add("project reference", "medium", conf, f, m.group(0), "Reference to a source project file")
        if f.protected and f.category in ("technical", "structure"):
            continue
        name = f.name
        if f.category in ("location", "device") and f.backend == "box" and ":Track (" in name:
            add("telemetry track", "high" if f.category == "location" else "medium", "heuristic", f, v,
                "Timed metadata track recorded by the camera; such tracks can contain GPS positions and sensor data")
        elif f.category == "location" and v.strip():
            if RX_GPS_NAME.search(name):
                add("GPS coordinates", "high", "confirmed", f, v, "Geographic coordinates")
            elif re.search(r"(timezone|offsettime)", name, re.I):
                add("timezone", "medium", "confirmed", f, v, "Explicit timezone / UTC offset")
            else:
                add("location name", "high", "confirmed", f, v, "Named place")
        if RX_SERIAL_NAME.search(name) and v.strip():
            add("device serial number", "high", "confirmed", f, v, "Unique hardware identifier")
        elif f.category == "device" and v.strip() and not opaque:
            add("device model", "low", "confirmed", f, v, "Identifies the capture device type")
        if RX_HOST_NAME.search(name) and v.strip():
            add("computer name", "high", "confirmed", f, v, "Host name field")
        if RX_USER_NAME.search(name) and v.strip():
            add("username", "high", "confirmed", f, v, "User name field")
        if f.category == "identity" and v.strip() and f.datatype not in ("container", "binary"):
            add("personal name", "medium", "heuristic", f, v, "Author / creator field; may contain a personal name")
        if f.category == "identifier" and v.strip() and f.datatype != "container":
            add("document identifier", "medium", "confirmed", f, v, "Unique ID that can link files to each other")
        if f.category == "history" and f.datatype == "container" and "/" not in f.name:
            add("editing history", "medium", "confirmed", f, v, "Record of editing steps and software")
        if f.category == "thumbnail":
            add("embedded preview", "medium", "confirmed", f, v, "Thumbnail/preview may show content cropped from the main image")
        if f.category == "provenance":
            add("content credentials", "low", "confirmed", f, v, "Signed provenance manifest (C2PA)")
        if f.category == "padding" and "contains data" in v:
            add("hidden data", "low", "heuristic", f, v, "Free-space box contains non-zero bytes")
    order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda x: (order.get(x.severity, 3), x.kind))
    return out


DISCLAIMER = ("Removing metadata does not make a file anonymous. The picture and sound themselves, visible "
              "watermarks, codec/encoder characteristics and file naming can still identify a source.")
