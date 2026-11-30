"""Export of comparison / processing reports as JSON, TXT, CSV and HTML."""
from __future__ import annotations

import csv
import html
import io
import json
from pathlib import Path

from app import APP_NAME, __version__
from app.core import models as M
from app.core.models import Inspection, ProcessReport
from app.security.audit import DISCLAIMER

STATUS_COLORS = {M.V_PRESERVED: "#3fb950", M.V_REMOVED: "#f85149", M.V_EDITED: "#58a6ff", M.V_ADDED: "#58a6ff",
                 M.V_WARNING: "#d29922", M.V_UNEXPECTED: "#d29922", M.V_FAILED: "#f85149", M.V_PROTECTED: "#8b949e"}
COLUMNS = ["file", "field", "group", "namespace", "category", "action", "original", "proposed", "actual",
           "status", "message"]


def _rows(reports: list[ProcessReport]):
    for r in reports:
        for fr in r.results:
            yield [Path(r.source).name, fr.name, fr.group, fr.namespace, fr.category, fr.action,
                   fr.original, fr.proposed, fr.actual, fr.status, fr.message]


def to_json(reports: list[ProcessReport]) -> str:
    return json.dumps({"generator": f"{APP_NAME} {__version__}", "reports": [r.to_dict() for r in reports]},
                      indent=2, ensure_ascii=False)


def to_csv(reports: list[ProcessReport]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COLUMNS)
    for row in _rows(reports):
        w.writerow(["" if c is None else c for c in row])
    return buf.getvalue()


def _mark(ok) -> str:
    return "PASS" if ok else ("FAIL" if ok is False else "N/A ")


def to_text(reports: list[ProcessReport]) -> str:
    out = [f"{APP_NAME} {__version__} processing report", "=" * 72]
    for r in reports:
        out += ["", f"File      : {r.source}", f"Output    : {r.output or '(none)'}", f"Status    : {r.status.upper()}",
                f"Preset    : {r.preset or '-'}", f"Strategy  : {r.strategy}",
                f"Media     : {M.MEDIA_VERDICT_TEXT.get(r.media_verdict, r.media_verdict)}",
                f"Started   : {r.started}", f"Finished  : {r.finished}",
                f"Privacy findings: {r.findings_before} before, {r.findings_after} after", "", "Checks:"]
        out += [f"  [{_mark(c['ok'])}] {c['name']}" + (f" - {c['detail']}" if c["detail"] else "") for c in r.checks]
        if r.errors:
            out += ["", "Problems:"] + [f"  ! {e}" for e in r.errors]
        if r.notes:
            out += ["", "Notes:"] + [f"  - {n}" for n in r.notes]
        changed = [fr for fr in r.results if fr.status not in (M.V_PRESERVED, M.V_PROTECTED)]
        out += ["", f"Fields: {len(r.results)} total, {len(changed)} changed/flagged"]
        for fr in changed:
            out.append(f"  [{fr.status:<10}] {fr.name}: {fr.original!r} -> {fr.actual!r}"
                       + (f"  ({fr.message})" if fr.message else ""))
        if r.crosscheck:
            out += ["", "Independent ExifTool cross-check:"]
            out += [f"  {c['change']:<8} {c['tag']}: {c['before']!r} -> {c['after']!r}" for c in r.crosscheck]
        out.append("-" * 72)
    out += ["", DISCLAIMER]
    return "\n".join(out)


def to_html(reports: list[ProcessReport]) -> str:
    e = lambda v: html.escape("" if v is None else str(v))
    parts = ["<!doctype html><html><head><meta charset='utf-8'><title>MetaForge report</title><style>",
             "body{font-family:Segoe UI,Arial,sans-serif;background:#0d1117;color:#e6edf3;margin:24px}",
             "h1{font-size:20px}h2{font-size:15px;margin-top:28px;word-break:break-all}",
             "table{border-collapse:collapse;width:100%;font-size:12px;margin-top:8px}",
             "td,th{border:1px solid #30363d;padding:4px 8px;text-align:left;vertical-align:top;word-break:break-word}",
             "th{background:#161b22}.meta{color:#8b949e;font-size:12px}.pill{padding:1px 8px;border-radius:10px;"
             "color:#0d1117;font-weight:600}</style></head><body>",
             f"<h1>{APP_NAME} {__version__} processing report</h1>"]
    for r in reports:
        col = {"success": "#3fb950", "partial": "#d29922", "failed": "#f85149"}.get(r.status, "#8b949e")
        parts.append(f"<h2>{e(Path(r.source).name)} <span class='pill' style='background:{col}'>{e(r.status)}</span></h2>")
        parts.append(f"<div class='meta'>Source: {e(r.source)}<br>Output: {e(r.output or '(none)')}<br>"
                     f"Strategy: {e(r.strategy)}<br>Media: {e(M.MEDIA_VERDICT_TEXT.get(r.media_verdict))}<br>"
                     f"Preset: {e(r.preset or '-')} &middot; {e(r.started)} &rarr; {e(r.finished)}</div>")
        parts.append("<table><tr><th>Check</th><th>Result</th><th>Detail</th></tr>")
        for c in r.checks:
            parts.append(f"<tr><td>{e(c['name'])}</td><td>{_mark(c['ok'])}</td><td>{e(c['detail'])}</td></tr>")
        parts.append("</table>")
        for title, items in (("Problems", r.errors), ("Notes", r.notes)):
            if items:
                parts.append(f"<p class='meta'><b>{title}:</b><br>" + "<br>".join(e(i) for i in items) + "</p>")
        parts.append("<table><tr><th>Field</th><th>Group</th><th>Category</th><th>Action</th><th>Original</th>"
                     "<th>Proposed</th><th>Actual</th><th>Status</th><th>Message</th></tr>")
        for fr in r.results:
            c = STATUS_COLORS.get(fr.status, "#8b949e")
            parts.append(f"<tr><td>{e(fr.name)}</td><td>{e(fr.group)}</td><td>{e(fr.category)}</td><td>{e(fr.action)}</td>"
                         f"<td>{e(fr.original)}</td><td>{e(fr.proposed)}</td><td>{e(fr.actual)}</td>"
                         f"<td style='color:{c};font-weight:600'>{e(fr.status)}</td><td>{e(fr.message)}</td></tr>")
        parts.append("</table>")
    parts.append(f"<p class='meta'>{e(DISCLAIMER)}</p></body></html>")
    return "".join(parts)


def export(reports: list[ProcessReport], path: str) -> None:
    ext = Path(path).suffix.lower()
    fn = {".json": to_json, ".csv": to_csv, ".html": to_html, ".htm": to_html}.get(ext, to_text)
    Path(path).write_text(fn(reports), encoding="utf-8-sig" if ext == ".csv" else "utf-8")


def inspection_to_json(insp: Inspection) -> str:
    return json.dumps({
        "generator": f"{APP_NAME} {__version__}", "file": Path(insp.path).name, "format": insp.format,
        "adapter": insp.adapter, "size": insp.size, "technical": insp.technical, "warnings": insp.warnings,
        "provenance": insp.provenance, "findings": [f.to_dict() for f in insp.findings],
        "fields": [f.to_dict() for f in insp.fields], "structure": [s.to_dict() for s in insp.structure],
        "xmp_packets": [{"location": loc, "xml": xml} for loc, xml in insp.xmp_packets],
        "exiftool": insp.exiftool}, indent=2, ensure_ascii=False)
