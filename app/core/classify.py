"""Name-based classification of metadata fields into categories and privacy sensitivity.

These are explicit, documented rules - not learned heuristics. The privacy audit
(app.security.audit) additionally inspects the *values*.
"""
from __future__ import annotations

import re

CATEGORIES = [
    "software", "timestamp", "location", "identity", "rights", "device", "identifier",
    "history", "path", "description", "thumbnail", "provenance", "proprietary",
    "padding", "technical", "rendering", "structure", "other",
]

CATEGORY_LABELS = {
    "software": "Software & encoder", "timestamp": "Dates & times", "location": "GPS & location",
    "identity": "Author & people", "rights": "Copyright", "device": "Camera & device",
    "identifier": "Document identifiers", "history": "Editing history", "path": "Paths & project links",
    "description": "Titles & descriptions", "thumbnail": "Thumbnails & previews",
    "provenance": "Content Credentials", "proprietary": "Proprietary blocks", "padding": "Free space",
    "technical": "Technical properties", "rendering": "Rendering-critical", "structure": "Structure",
    "other": "Other",
}

DEFAULT_SENSITIVITY = {
    "software": "low", "timestamp": "medium", "location": "high", "identity": "high", "rights": "medium",
    "device": "medium", "identifier": "medium", "history": "medium", "path": "high",
    "description": "low", "thumbnail": "medium", "provenance": "medium", "proprietary": "low",
    "padding": "none", "technical": "none", "rendering": "none", "structure": "none", "other": "low",
}

# Ordered: first match wins. Patterns are matched against the lower-cased field name
# (with namespace prefix / group removed and separators normalised).
_RULES: list[tuple[str, str]] = [
    (r"(thumbnail|preview|jpgfromraw|otherimage|coverart|xmpgimg|\bcovr\b)", "thumbnail"),
    (r"(gps|latitude|longitude|altitude|location|\bcity\b|country|province|\bstate\b|sublocation|iso6709|"
     r"timezone|offsettime|geotag|\bxyz\b|\bloci\b)", "location"),
    (r"(serialnumber|serial|imageuniqueid|cameraid|internalserial|bodyserial|lensserial|deviceid|"
     r"uniquecameramodel)", "device"),
    (r"(fullpath|filepath|projectpath|projectlink|aeprojectlink|projectref|windowsatom|macatom|"
     r"derivedfrom|ingredients|pantry|manifest|sourcefile|originalfilename|\bpath\b|directory|"
     r"relativepath|tapename|reelname|\bclip\w*name)", "path"),
    (r"(history|stevt|xmpmm:versions)", "history"),
    (r"(documentid|instanceid|originaldocumentid|\buuid\b|\bguid\b|contentidentifier|mediauid|"
     r"\bumid\b|assetid|transmissionreference|digitalsourcefileid|\bmuid\b)", "identifier"),
    (r"(copyright|rights|usageterms|license|webstatement|\bcprt\b|marked)", "rights"),
    (r"(artist|author|creator(?!tool)|byline|by-line|credit|owner|username|\buser\b|hostname|"
     r"computername|\bperformer|\bcomposer|\bdirector|\bproducer(?!s?tool)|writer|contact|email|"
     r"\bperson|\bcaptionwriter|editorname|\bauth\b|©art|©wrt|©aut)", "identity"),
    (r"(creatortool|software|encoder|encodedby|encoding|toolkit|xmptk|softwareagent|handler|"
     r"muxingapp|writingapp|compressorname|vendor|producer|firmware|application|majorbrand|"
     r"processingsoftware|historysoftwareagent|©too|©swr|©enc|\bfirm\b|version)", "software"),
    (r"(date|time(?!scale|code|base)|\bwhen\b|©day|\byear\b|\btim\b)", "timestamp"),
    (r"(\bmake\b|model|lens|camera|device|©mak|©mod|manufacturer)", "device"),
    (r"(title|description|comment|caption|headline|subject|keyword|label|rating|genre|album|"
     r"\bname\b|synopsis|instructions|usercomment|©nam|©cmt|©des|©gen|©alb|\bdesc\b|\btitl\b|"
     r"\bdscp\b|logcomment|shot|scene|notes?)", "description"),
    (r"(orientation|rotation|colorspace|iccprofile|icc_profile|gamma|chromaticit|matrixstructure|"
     r"colrprimaries|transfercharacteristics|pixelaspect|resolutionunit|xresolution|yresolution)", "rendering"),
]
_COMPILED = [(re.compile(p), c) for p, c in _RULES]

RENDERING_NAMES = re.compile(
    r"(^|[:/])(orientation|colorspace|iccprofile|icc_profile|gamma|whitepoint|primarychromaticities|"
    r"xresolution|yresolution|resolutionunit|ycbcr\w*|photometricinterpretation|rotation|"
    r"matrixstructure)$", re.I)


def classify_name(name: str) -> str:
    n = name.lower()
    for rx, cat in _COMPILED:
        if rx.search(n):
            return cat
    return "other"


def sensitivity_for(category: str) -> str:
    return DEFAULT_SENSITIVITY.get(category, "low")


def is_rendering_name(name: str) -> bool:
    return bool(RENDERING_NAMES.search(name))


def guess_datatype(name: str, value: str) -> str:
    n = name.lower()
    if re.search(r"(date|\bwhen\b|creation_time|modification_time)", n) and "timezone" not in n:
        return "date"
    if re.fullmatch(r"-?\d+", value or ""):
        return "integer"
    if re.fullmatch(r"-?\d+\.\d+", value or ""):
        return "real"
    return "text"
