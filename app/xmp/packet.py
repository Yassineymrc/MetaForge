"""Dedicated XMP packet parser / editor - surgical, byte-exact.

The packet text is never re-serialised. Every operation is a *span edit* on the original
text: removing a property deletes exactly the characters of that attribute or element,
editing a value replaces exactly the characters of that value. Everything else - other
properties, namespace declarations, quoting style, whitespace, the xpacket wrapper and
its padding, the toolkit string - stays byte-for-byte identical.

Safety: DTDs and entity declarations are refused, the result of every edit is validated
with a hardened XML parser (no entity resolution, no network, no DTD loading).

Property paths look like::

    xmp:CreatorTool
    xmpMM:History[2]/stEvt:softwareAgent
    creatorAtom:aeProjectLink/creatorAtom:fullPath
    dc:title[1]
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Optional

from lxml import etree

from app.core.models import MalformedFile, UnsupportedOperation

RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XML_NS = "http://www.w3.org/XML/1998/namespace"
X_NS = "adobe:ns:meta/"

KNOWN_NAMESPACES = {
    "dc": "http://purl.org/dc/elements/1.1/",
    "xmp": "http://ns.adobe.com/xap/1.0/",
    "xmpMM": "http://ns.adobe.com/xap/1.0/mm/",
    "xmpRights": "http://ns.adobe.com/xap/1.0/rights/",
    "xmpDM": "http://ns.adobe.com/xmp/1.0/DynamicMedia/",
    "xmpTPg": "http://ns.adobe.com/xap/1.0/t/pg/",
    "xmpBJ": "http://ns.adobe.com/xap/1.0/bj/",
    "xmpGImg": "http://ns.adobe.com/xap/1.0/g/img/",
    "xmpNote": "http://ns.adobe.com/xmp/note/",
    "stEvt": "http://ns.adobe.com/xap/1.0/sType/ResourceEvent#",
    "stRef": "http://ns.adobe.com/xap/1.0/sType/ResourceRef#",
    "stDim": "http://ns.adobe.com/xap/1.0/sType/Dimensions#",
    "creatorAtom": "http://ns.adobe.com/creatorAtom/1.0/",
    "photoshop": "http://ns.adobe.com/photoshop/1.0/",
    "tiff": "http://ns.adobe.com/tiff/1.0/",
    "exif": "http://ns.adobe.com/exif/1.0/",
    "exifEX": "http://cipa.jp/exif/1.0/",
    "aux": "http://ns.adobe.com/exif/1.0/aux/",
    "crs": "http://ns.adobe.com/camera-raw-settings/1.0/",
    "pdf": "http://ns.adobe.com/pdf/1.3/",
    "Iptc4xmpCore": "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/",
    "Iptc4xmpExt": "http://iptc.org/std/Iptc4xmpExt/2008-02-29/",
    "plus": "http://ns.useplus.org/ldf/xmp/1.0/",
    "GPano": "http://ns.google.com/photos/1.0/panorama/",
    "premierePrivateProjectMetaData": "http://ns.adobe.com/premierePrivateProjectMetaData/1.0/",
    "bext": "http://ns.adobe.com/bwf/bext/1.0/",
    "rdf": RDF_NS,
    "x": X_NS,
}

# RDF array form used when *adding* well-known properties.
ARRAY_FORMS = {
    "dc:title": "Alt", "dc:description": "Alt", "dc:rights": "Alt", "xmpRights:UsageTerms": "Alt",
    "dc:creator": "Seq", "dc:subject": "Bag", "dc:contributor": "Bag", "dc:publisher": "Bag",
    "dc:language": "Bag", "dc:date": "Seq", "dc:relation": "Bag", "dc:type": "Bag",
}

_PARSER_KW = dict(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False,
                  huge_tree=True, remove_blank_text=False, recover=False)
_RX_ATTR = re.compile(r"""([^\s=/<>"']+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_RX_NAME = re.compile(r"[^\s/>]+")


def _unescape(s: str) -> str:
    return html.unescape(s) if "&" in s else s


def _esc_text(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _esc_attr(s: str, quote: str) -> str:
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "&#xA;").replace("\r", "&#xD;").replace("\t", "&#x9;")
    return s.replace('"', "&quot;") if quote == '"' else s.replace("'", "&apos;")


class _Attr:
    __slots__ = ("name", "value", "start", "end", "vstart", "vend", "quote")

    def __init__(self, name, value, start, end, vstart, vend, quote):
        self.name, self.value, self.start, self.end = name, value, start, end
        self.vstart, self.vend, self.quote = vstart, vend, quote


class _Node:
    __slots__ = ("name", "start", "tag_end", "content_end", "end", "self_closing", "attrs", "children",
                 "parent", "ns")

    def __init__(self, name: str, start: int, parent: Optional["_Node"]):
        self.name, self.start, self.parent = name, start, parent
        self.tag_end = self.content_end = self.end = start
        self.self_closing = False
        self.attrs: list[_Attr] = []
        self.children: list[_Node] = []
        self.ns: dict[str, str] = {}

    def resolve(self, prefix: str) -> Optional[str]:
        node: Optional[_Node] = self
        while node is not None:
            if prefix in node.ns:
                return node.ns[prefix]
            node = node.parent
        return XML_NS if prefix == "xml" else None

    def qname(self, name: str, is_attr: bool = False) -> tuple[str, str]:
        if ":" in name:
            prefix, local = name.split(":", 1)
            return self.resolve(prefix) or "", local
        return ("" if is_attr else (self.resolve("") or "")), name

    def index_path(self) -> list[int]:
        out: list[int] = []
        node = self
        while node.parent is not None:
            out.append(node.parent.children.index(node))
            node = node.parent
        return out[::-1]


def _tokenize(text: str) -> _Node:
    """Build a span-annotated element tree. Raises MalformedFile on anything unexpected."""
    root = _Node("#document", 0, None)
    cur = root
    pos, n = 0, len(text)
    while True:
        lt = text.find("<", pos)
        if lt < 0:
            break
        if text.startswith("<?", lt):
            e = text.find("?>", lt)
            if e < 0:
                raise MalformedFile("XMP: unterminated processing instruction")
            pos = e + 2
        elif text.startswith("<!--", lt):
            e = text.find("-->", lt)
            if e < 0:
                raise MalformedFile("XMP: unterminated comment")
            pos = e + 3
        elif text.startswith("<![CDATA[", lt):
            e = text.find("]]>", lt)
            if e < 0:
                raise MalformedFile("XMP: unterminated CDATA section")
            pos = e + 3
        elif text.startswith("<!", lt):
            raise MalformedFile("XMP packet contains a DTD/entity declaration; refused for safety")
        elif text.startswith("</", lt):
            e = text.find(">", lt)
            if e < 0 or cur is root:
                raise MalformedFile("XMP: unexpected closing tag")
            name = text[lt + 2:e].strip()
            if name != cur.name:
                raise MalformedFile(f"XMP is not well-formed XML: </{name}> closes <{cur.name}>")
            cur.content_end, cur.end = lt, e + 1
            cur = cur.parent
            pos = e + 1
        else:
            # find the end of the start tag, honouring quoted '>' characters
            i, quote = lt + 1, ""
            while i < n:
                ch = text[i]
                if quote:
                    if ch == quote:
                        quote = ""
                elif ch in "\"'":
                    quote = ch
                elif ch == ">":
                    break
                i += 1
            if i >= n:
                raise MalformedFile("XMP is not well-formed XML: unterminated tag")
            m = _RX_NAME.match(text, lt + 1)
            if not m or m.start() != lt + 1:
                raise MalformedFile("XMP is not well-formed XML: invalid tag")
            node = _Node(m.group(0).rstrip("/"), lt, cur)
            node.self_closing = text[i - 1] == "/"
            body_end = i - 1 if node.self_closing else i
            for am in _RX_ATTR.finditer(text, m.end(), body_end):
                dq = am.group(2) is not None
                grp = 2 if dq else 3
                a = _Attr(am.group(1), _unescape(am.group(grp)), am.start(1), am.end(), am.start(grp), am.end(grp),
                          '"' if dq else "'")
                node.attrs.append(a)
                if a.name == "xmlns":
                    node.ns[""] = a.value
                elif a.name.startswith("xmlns:"):
                    node.ns[a.name[6:]] = a.value
            node.tag_end = i + 1
            cur.children.append(node)
            if node.self_closing:
                node.content_end = node.end = i + 1
            else:
                cur = node
            pos = i + 1
    if cur is not root:
        raise MalformedFile(f"XMP is not well-formed XML: <{cur.name}> is never closed")
    return root


@dataclass
class XmpProp:
    path: str
    value: str
    namespace: str
    kind: str            # simple | struct | array | toolkit
    _ref: tuple          # ('attr', node, attr) | ('text', node) | ('node', node)

    @property
    def is_container(self) -> bool:
        return self.kind in ("struct", "array")


class XmpPacket:
    """An XMP packet held as text plus a span-annotated parse tree."""

    def __init__(self, text: str, encoding: str = "utf-8", bom: bytes = b"", trailing: bytes = b""):
        self.text, self.encoding, self._bom, self._trailing = text, encoding, bom, trailing
        self._parse()

    # ------------------------------------------------------------------ parsing
    @classmethod
    def parse(cls, data: bytes | str) -> "XmpPacket":
        encoding, bom, trailing = "utf-8", b"", b""
        if isinstance(data, bytes):
            stripped = data
            unit = 2
            if stripped[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
                encoding = "utf-32-le" if stripped[:2] == b"\xff\xfe" else "utf-32-be"
                bom, stripped, unit = stripped[:4], stripped[4:], 4
            elif stripped[:8] in (b"<\x00\x00\x00?\x00\x00\x00", b"<\x00\x00\x00x\x00\x00\x00"):
                encoding, unit = "utf-32-le", 4
            elif stripped[:8] in (b"\x00\x00\x00<\x00\x00\x00?", b"\x00\x00\x00<\x00\x00\x00x"):
                encoding, unit = "utf-32-be", 4
            elif stripped[:2] in (b"\xff\xfe", b"\xfe\xff"):
                encoding = "utf-16-le" if stripped[:2] == b"\xff\xfe" else "utf-16-be"
                bom, stripped = stripped[:2], stripped[2:]
            elif stripped[:4] == b"<\x00?\x00" or stripped[:4] == b"<\x00x\x00":
                encoding = "utf-16-le"
            elif stripped[:4] == b"\x00<\x00?" or stripped[:4] == b"\x00<\x00x":
                encoding = "utf-16-be"
            if encoding == "utf-8":                 # NUL padding after the packet is kept verbatim
                body = stripped.rstrip(b"\x00")
            else:
                body = stripped[:len(stripped) - len(stripped) % unit]
                while body.endswith(bytes(unit)):
                    body = body[:-unit]
            trailing, stripped = stripped[len(body):], body
            try:
                text = stripped.decode(encoding, errors="surrogateescape" if encoding == "utf-8" else "strict")
            except UnicodeDecodeError:
                raise MalformedFile("XMP packet is not valid text") from None
        else:
            text = data
        return cls(text, encoding, bom, trailing)

    def _parse(self) -> None:
        low = self.text.lower()
        if "<!doctype" in low or "<!entity" in low:
            raise MalformedFile("XMP packet contains a DTD/entity declaration; refused for safety")
        self._doc = _tokenize(self.text)
        self._meta = self._find(self._doc, X_NS, "xmpmeta")
        self._rdf_node = self._find(self._meta or self._doc, RDF_NS, "RDF")
        if self._rdf_node is None:
            raise MalformedFile("No rdf:RDF element found in XMP packet")

    @staticmethod
    def _find(start: _Node, uri: str, local: str) -> Optional[_Node]:
        level = list(start.children)
        for _depth in range(4):                 # wrapper elements are at most a few levels deep
            for node in level:
                if node.qname(node.name) == (uri, local):
                    return node
            level = [c for node in level for c in node.children]
        return None

    @classmethod
    def new(cls) -> "XmpPacket":
        return cls('<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
                   '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n <rdf:RDF xmlns:rdf="%s">\n'
                   '  <rdf:Description rdf:about="">\n  </rdf:Description>\n </rdf:RDF>\n</x:xmpmeta>\n'
                   '<?xpacket end="w"?>' % RDF_NS)

    @staticmethod
    def validate(text: str) -> Optional[str]:
        """Return None if `text` is an acceptable packet, else an error message."""
        try:
            XmpPacket(text)._check_wellformed()
            return None
        except MalformedFile as exc:
            return str(exc)

    def _check_wellformed(self) -> None:
        body = self.text[(self._meta or self._rdf_node).start:(self._meta or self._rdf_node).end]
        try:
            etree.fromstring(body.encode("utf-8", errors="surrogatepass"), etree.XMLParser(**_PARSER_KW))
        except (etree.XMLSyntaxError, ValueError) as exc:
            raise MalformedFile(f"XMP is not well-formed XML: {exc}") from None

    # ------------------------------------------------------------ serialisation
    def to_text(self) -> str:
        return self.text

    def serialize(self) -> bytes:
        errors = "surrogateescape" if self.encoding == "utf-8" else "strict"
        return self._bom + self.text.encode(self.encoding, errors=errors) + self._trailing

    # ------------------------------------------------------------------ walking
    def _descriptions(self) -> list[_Node]:
        return [d for d in self._rdf_node.children if d.qname(d.name) == (RDF_NS, "Description")]

    @staticmethod
    def _is_prop_attr(node: _Node, a: _Attr) -> bool:
        if a.name == "xmlns" or a.name.startswith("xmlns:") or a.name.startswith("xml:"):
            return False
        return node.qname(a.name, True)[0] != RDF_NS

    def props(self) -> list[XmpProp]:
        out: list[XmpProp] = []
        if self._meta is not None:
            for a in self._meta.attrs:
                if self._meta.qname(a.name, True) == (X_NS, "xmptk"):
                    out.append(XmpProp("x:xmptk", a.value, X_NS, "toolkit", ("attr", self._meta, a)))
        seen: dict[str, int] = {}
        for desc in self._descriptions():
            self._walk_members(desc, "", out, seen)
        return out

    def _walk_members(self, el: _Node, base: str, out: list[XmpProp], seen: dict[str, int]) -> None:
        for a in el.attrs:
            if self._is_prop_attr(el, a):
                path = self._unique(base, a.name, seen)
                out.append(XmpProp(path, a.value, el.qname(a.name, True)[0], "simple", ("attr", el, a)))
        for child in el.children:
            self._walk_value(child, self._unique(base, child.name, seen), out)

    @staticmethod
    def _unique(base: str, name: str, seen: dict[str, int]) -> str:
        path = f"{base}/{name}" if base else name
        n = seen.get(path, 0) + 1
        seen[path] = n
        return path if n == 1 else f"{path}#{n}"

    def _attr(self, node: _Node, uri: str, local: str) -> Optional[_Attr]:
        return next((a for a in node.attrs if node.qname(a.name, True) == (uri, local)), None)

    def _text_of(self, node: _Node) -> str:
        raw = self.text[node.tag_end:node.content_end]
        if "<![CDATA[" in raw:
            return re.sub(r"<!\[CDATA\[(.*?)\]\]>", lambda m: m.group(1), raw, flags=re.S)
        return _unescape(raw)

    def _walk_value(self, el: _Node, path: str, out: list[XmpProp]) -> None:
        ns = el.qname(el.name)[0]
        kids = el.children
        seen: dict[str, int] = {}
        first = kids[0].qname(kids[0].name) if kids else None
        resource = self._attr(el, RDF_NS, "resource")
        parse_type = self._attr(el, RDF_NS, "parseType")
        if first and first[0] == RDF_NS and first[1] in ("Seq", "Bag", "Alt"):
            items = kids[0].children
            out.append(XmpProp(path, f"({first[1]}, {len(items)} item{'s' if len(items) != 1 else ''})", ns, "array",
                               ("node", el)))
            for i, li in enumerate(items, 1):
                self._walk_value(li, f"{path}[{i}]", out)
        elif first == (RDF_NS, "Description"):
            out.append(XmpProp(path, "(struct)", ns, "struct", ("node", el)))
            self._walk_members(kids[0], path, out, seen)
        elif kids or (parse_type is not None and parse_type.value == "Resource") or \
                any(self._is_prop_attr(el, a) for a in el.attrs):
            out.append(XmpProp(path, "(struct)", ns, "struct", ("node", el)))
            self._walk_members(el, path, out, seen)
        elif resource is not None:
            out.append(XmpProp(path, resource.value, ns, "simple", ("attr", el, resource)))
        else:
            out.append(XmpProp(path, self._text_of(el), ns, "simple", ("text", el)))

    def prop_map(self) -> dict[str, XmpProp]:
        return {p.path: p for p in self.props()}

    # ------------------------------------------------------------- span editing
    def _splice(self, start: int, end: int, replacement: str) -> None:
        self.text = self.text[:start] + replacement + self.text[end:]
        self._parse()

    def _node_at(self, index_path: list[int]) -> Optional[_Node]:
        node = self._doc
        for i in index_path:
            if i >= len(node.children):
                return None
            node = node.children[i]
        return node

    def _line_start(self, pos: int) -> int:
        """Start of the removal span for something that begins at `pos` on its own line."""
        i = pos
        while i > 0 and self.text[i - 1] in " \t":
            i -= 1
        if i > 0 and self.text[i - 1] == "\n":
            i -= 1
            if i > 0 and self.text[i - 1] == "\r":
                i -= 1
            return i
        return pos

    def _set(self, ref: tuple, value: str) -> None:
        if ref[0] == "attr":
            a: _Attr = ref[2]
            self._splice(a.vstart, a.vend, _esc_attr(value, a.quote))
        else:
            node: _Node = ref[1]
            if node.self_closing:
                cut = node.tag_end - 2
                while cut > node.start and self.text[cut - 1] in " \t\r\n":
                    cut -= 1
                self._splice(cut, node.tag_end, f">{_esc_text(value)}</{node.name}>")
            else:
                self._splice(node.tag_end, node.content_end, _esc_text(value))

    def _remove(self, ref: tuple) -> None:
        node: _Node = ref[1]
        if ref[0] == "attr":
            a: _Attr = ref[2]
            start = a.start
            while start > 0 and self.text[start - 1] in " \t\r\n":
                start -= 1
            owner = node.index_path()
            self._splice(start, a.end, "")
            self._prune(owner)
        else:
            parent = node.index_path()[:-1]
            self._splice(self._line_start(node.start), node.end, "")
            self._prune(parent)

    def _prune(self, index_path: list[int]) -> None:
        """Remove containers that became empty; top-level rdf:Description elements are always kept."""
        while index_path:
            node = self._node_at(index_path)
            if node is None or node is self._rdf_node or node is self._meta or node.parent is self._rdf_node:
                return
            if node.children or any(self._is_prop_attr(node, a) for a in node.attrs) \
                    or self._attr(node, RDF_NS, "resource") is not None \
                    or self.text[node.tag_end:node.content_end].strip():
                return
            self._splice(self._line_start(node.start), node.end, "")
            index_path = index_path[:-1]

    # ------------------------------------------------------------------ editing
    def apply(self, removals: list[str], edits: dict[str, str], additions: dict[str, str]) -> list[str]:
        """Apply a batch of operations. Returns a list of problems (empty when all applied)."""
        problems: list[str] = []
        initial = self.prop_map()
        for path, value in edits.items():
            p = self.prop_map().get(path)
            if p is None:
                problems.append(f"XMP property not found: {path}")
            elif p.is_container:
                problems.append(f"XMP property {path} is a structure and cannot be set to a text value")
            else:
                self._set(p._ref, value)
        # later document positions first, so index renumbering never invalidates a pending path
        order = sorted((p for p in removals if p in initial), key=lambda k: initial[k]._ref[1].start
                       if initial[k]._ref[0] != "attr" else initial[k]._ref[2].start, reverse=True)
        problems += [f"XMP property not found: {p}" for p in removals if p not in initial]
        for path in order:
            p = self.prop_map().get(path)
            if p is not None:              # may already be gone with a removed ancestor
                self._remove(p._ref)
        for name, value in additions.items():
            try:
                self.add(name, value)
            except UnsupportedOperation as exc:
                problems.append(str(exc))
        self._check_wellformed()
        return problems

    def _prefix_for(self, uri: str, node: _Node) -> Optional[str]:
        cur: Optional[_Node] = node
        while cur is not None:
            for prefix, u in cur.ns.items():
                if u == uri and prefix and node.resolve(prefix) == uri:
                    return prefix
            cur = cur.parent
        return None

    def add(self, name: str, value: str) -> None:
        """Add (or set) a top-level property such as ``dc:title`` or ``xmp:CreatorTool``."""
        name = name.strip()
        pmap = self.prop_map()
        existing = pmap.get(name)
        if existing is not None:
            if existing.is_container:
                first = pmap.get(name + "[1]")
                if first is None or first.is_container:
                    raise UnsupportedOperation(f"{name} already exists as a structure; edit its members instead")
                bag = existing._ref[1].children[0] if existing._ref[0] == "node" and existing._ref[1].children else None
                if bag is not None and bag.name.endswith(":Bag") and bag.children:
                    # an unordered list (keywords ...): the new value joins the existing ones
                    items = [p.value for k, p in pmap.items() if k.startswith(name + "[") and not p.is_container]
                    if value in items:
                        return
                    last = bag.children[-1]
                    i = last.start
                    while i > 0 and self.text[i - 1] in " \t":
                        i -= 1
                    lead = self.text[i:last.start] if i > 0 and self.text[i - 1] == "\n" else ""
                    nl = ("\r\n" if "\r\n" in self.text else "\n") if lead or "\n" in self.text[bag.start:bag.end] else ""
                    li = last.name
                    self._splice(last.end, last.end, f"{nl}{lead}<{li}>{_esc_text(value)}</{li}>")
                    return
                existing = first
            self._set(existing._ref, value)
            return
        m = re.fullmatch(r"([A-Za-z_][\w.\-]*):([A-Za-z_][\w.\-]*)", name)
        if not m:
            raise UnsupportedOperation(f"'{name}' is not a valid top-level XMP property name (prefix:Name)")
        prefix, local = m.group(1), m.group(2)
        descs = self._descriptions()
        if not descs:
            rdf = self._rdf_node
            rp = rdf.name.split(":")[0] if ":" in rdf.name else "rdf"
            block = f'<{rp}:Description {rp}:about="">\n  </{rp}:Description>\n '
            if rdf.self_closing:
                self._splice(rdf.tag_end - 2, rdf.tag_end, f">\n  {block}</{rdf.name}>")
            else:
                self._splice(rdf.content_end, rdf.content_end, block)
            descs = self._descriptions()
        desc = descs[0]
        uri = desc.resolve(prefix)
        decl = ""
        if uri is None:
            uri = KNOWN_NAMESPACES.get(prefix)
            if uri is None:
                raise UnsupportedOperation(
                    f"Unknown XMP namespace prefix '{prefix}'. Use a prefix that is declared in the packet or a "
                    "well-known one (dc, xmp, xmpMM, photoshop, Iptc4xmpCore, exif, tiff ...).")
            decl = f' xmlns:{prefix}="{uri}"'
        rp = self._prefix_for(RDF_NS, desc) or "rdf"
        form = ARRAY_FORMS.get(name)
        nl = "\r\n" if "\r\n" in self.text else "\n"
        indent = self._child_indent(desc)
        if form:
            lang = ' xml:lang="x-default"' if form == "Alt" else ""
            body = (f"{nl}{indent} <{rp}:{form}>{nl}{indent}  <{rp}:li{lang}>{_esc_text(value)}</{rp}:li>"
                    f"{nl}{indent} </{rp}:{form}>{nl}{indent}")
        else:
            body = _esc_text(value)
        self.insert_raw(f"<{name}{decl}>{body}</{name}>")

    def _child_indent(self, desc: _Node) -> str:
        if desc.children:
            ls = desc.children[-1].start
            i = ls
            while i > 0 and self.text[i - 1] in " \t":
                i -= 1
            return self.text[i:ls] if i > 0 and self.text[i - 1] == "\n" else "   "
        i = desc.start
        while i > 0 and self.text[i - 1] in " \t":
            i -= 1
        return self.text[i:desc.start] + " "

    def insert_raw(self, xml: str) -> None:
        """Insert a serialised property element as the last child of the first rdf:Description."""
        desc = self._descriptions()[0]
        if desc.self_closing:
            cut = desc.tag_end - 2
            while cut > desc.start and self.text[cut - 1] in " \t\r\n":
                cut -= 1
            self._splice(cut, desc.tag_end, f">\n  </{desc.name}>")
            desc = self._descriptions()[0]
        nl = "\r\n" if "\r\n" in self.text else "\n"
        at = desc.content_end
        while at > desc.tag_end and self.text[at - 1] in " \t\r\n":
            at -= 1
        self._splice(at, at, f"{nl}{self._child_indent(desc)}{xml}")

    def element_props(self) -> list[tuple[int, str]]:
        """(serialised size, path) of the top-level properties stored as elements (movable as a unit)."""
        out = []
        for p in self.props():
            if "/" not in p.path and "[" not in p.path and p._ref[0] in ("text", "node"):
                node = p._ref[1]
                out.append((node.end - node.start, p.path))
        return sorted(out, reverse=True)

    def extract_property(self, path: str) -> str:
        """Remove a top-level element property and return its XML, self-contained with namespace declarations."""
        p = self.prop_map().get(path)
        if p is None or p._ref[0] not in ("text", "node"):
            raise UnsupportedOperation(f"{path} cannot be moved")
        node: _Node = p._ref[1]
        xml = self.text[node.start:node.end]
        prefixes = set(re.findall(r"[<\s/]([A-Za-z_][\w.\-]*):[A-Za-z_]", xml))
        decl = ""
        for pf in sorted(prefixes - {"xml", "xmlns"}):
            uri = node.resolve(pf)
            if uri and f"xmlns:{pf}=" not in xml:
                decl += f' xmlns:{pf}="{uri}"'
        cut = 1 + len(node.name)
        self._remove(p._ref)
        return xml[:cut] + decl + xml[cut:]

    def trim_padding(self, target: int) -> None:
        """Shrink the whitespace padding before the xpacket trailer until the packet fits `target` bytes."""
        excess = len(self.serialize()) - target
        m = re.search(r"([ \t\r\n]{2,})(<\?xpacket end)", self.text)
        if excess > 0 and m:
            cut = min(excess, len(m.group(1)) - 1)
            self._splice(m.start(1), m.start(1) + cut, "")


def find_packets(blob: bytes, limit: int = 8) -> list[tuple[int, int]]:
    """Locate XMP packets inside a metadata blob (never call this on compressed media data)."""
    out = []
    pos = 0
    while len(out) < limit:
        start = blob.find(b"<x:xmpmeta", pos)
        if start < 0:
            break
        end = blob.find(b"</x:xmpmeta>", start)
        if end < 0:
            break
        end += len(b"</x:xmpmeta>")
        ps = blob.rfind(b"<?xpacket begin", max(0, start - 512), start)
        if ps >= 0:
            start = ps
        pe = blob.find(b"<?xpacket end", end, end + 65536)
        if pe >= 0:
            close = blob.find(b"?>", pe)
            if close >= 0:
                end = close + 2
        out.append((start, end))
        pos = end
    return out
