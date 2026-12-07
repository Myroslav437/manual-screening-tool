"""Canonicalisation of publication text (spec section 7.2).

canonicalise(raw, kind) -> (text, transforms)

kind is one of "jats", "html", "latexml", "text".

Steps (only these; no NFKC, no case change, no quote or dash replacement):
 1. Parse XML / HTML with a real parser (entities decoded exactly once).
    JATS fragments get a namespace wrapper before parsing.
 2. Block elements (p, sec, div, li, br) become one paragraph break ("\\n\\n");
    inline elements are removed without adding a space.
 3. Math: in <alternatives> keep only the MathML <math> text; <tex-math> keeps the
    TeX string; in LaTeXML (arXiv HTML) <math> keeps its alttext.
 4. Remove a first-child title whose text is exactly "Abstract" (any case), or a
    leading match of ^\\s*Abstract\\s*[:.—–-]?\\s* . Keep every other section
    title, followed by ": ".
 5. If tags from {p, i, b, em, sub, sup, br, span} are still present (double-escaped
    HTML), remove them once.
 6. Collapse whitespace runs to one space, keep paragraph breaks, trim.

Implementation notes (choices where the spec is silent; see notes/F2.md):
 - HTML headings h1-h6 (html / latexml kinds) are treated as section titles, like
   jats:title.
 - A section title that already ends with ":" gets only a space appended.
 - A title is joined to the first paragraph that follows it ("Methods: text").
 - The leading-label regex does not fire when "Abstract" is followed by a lowercase
   letter (protects words such as "Abstractions").
 - Paragraphs are split on a newline / whitespace / newline sequence; inside a
   paragraph every whitespace run (Python \\s) becomes one space.
 - If a JATS fragment is not well-formed XML, it is parsed with the HTML parser
   instead and the transform "parse_jats_html_fallback" is recorded.
 - <script> and <style> content is dropped in the HTML kinds.

Standard library only.
"""
import html
import html.entities
import html.parser
import re
import xml.etree.ElementTree as ET

__all__ = ["canonicalise", "KINDS", "TRANSFORM_NAMES", "CanonError"]

KINDS = ("jats", "html", "latexml", "text")

# Names recorded in `transforms`, in the order the steps run.
TRANSFORM_NAMES = (
    "parse_jats",                 # step 1 (XML parser with namespace wrapper)
    "parse_jats_html_fallback",   # step 1 (fragment was not well-formed XML)
    "parse_html",                 # step 1
    "parse_latexml",              # step 1
    "block_to_paragraph",         # step 2
    "inline_unwrapped",           # step 2
    "math_mathml",                # step 3
    "math_tex",                   # step 3
    "math_alttext",               # step 3
    "abstract_title_removed",     # step 4 (first-child title "Abstract")
    "abstract_label_removed",     # step 4 (leading regex)
    "section_title",              # step 4 (other titles kept, followed by ": ")
    "double_escaped_tags_removed",  # step 5
    "whitespace_collapsed",       # step 6
)


class CanonError(ValueError):
    pass


BLOCK_TAGS = frozenset({"p", "sec", "div", "li", "br"})
HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
DROP_TAGS_HTML = frozenset({"script", "style"})
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
})

LEADING_LABEL_RE = re.compile("^\\s*Abstract(?![a-z])\\s*[:.—–-]?\\s*")
DOUBLE_ESCAPED_RE = re.compile(r"</?(?:p|i|b|em|sub|sup|br|span)\b[^<>]*>", re.IGNORECASE)
PARA_SPLIT_RE = re.compile(r"\n\s*\n")
WS_RE = re.compile(r"\s+")

_XML_PREDEFINED = {"amp", "lt", "gt", "quot", "apos"}
_KNOWN_NS = {
    "jats": "http://www.ncbi.nlm.nih.gov/JATS1",
    "mml": "http://www.w3.org/1998/Math/MathML",
    "xlink": "http://www.w3.org/1999/xlink",
    "ali": "http://www.niso.org/schemas/ali/1.0/",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "xml": None,  # predefined, never declared
}


# --------------------------------------------------------------------------- tree

class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []  # str or _Node


def _local(tag):
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        tag = tag.rsplit("}", 1)[1]
    if ":" in tag:
        tag = tag.rsplit(":", 1)[1]
    return tag.lower()


def _from_etree(el):
    node = _Node(_local(el.tag), {_local(k): v for k, v in el.attrib.items()})
    if el.text:
        node.children.append(el.text)
    for child in el:
        if not isinstance(child.tag, str):  # comments / PIs
            if child.tail:
                node.children.append(child.tail)
            continue
        node.children.append(_from_etree(child))
        if child.tail:
            node.children.append(child.tail)
    return node


class _HTMLTreeBuilder(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(_local(tag), {_local(k): (v if v is not None else "") for k, v in attrs})
        self.stack[-1].children.append(node)
        if node.tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = _Node(_local(tag), {_local(k): (v if v is not None else "") for k, v in attrs})
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        name = _local(tag)
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == name:
                del self.stack[i:]
                return
        # unmatched end tag: ignored

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _parse_html(raw):
    b = _HTMLTreeBuilder()
    b.feed(raw)
    b.close()
    return b.root


_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>", re.IGNORECASE)
_DOCTYPE_RE = re.compile(r"^\s*<!DOCTYPE[^>\[]*(\[[^\]]*\])?\s*>", re.IGNORECASE)
_PREFIX_RE = re.compile(r"</?([A-Za-z_][\w.\-]*):[A-Za-z_]|\s([A-Za-z_][\w.\-]*):[A-Za-z_][\w.\-]*\s*=")
_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")


def _parse_jats(raw):
    body = _XML_DECL_RE.sub("", raw, count=1)
    body = _DOCTYPE_RE.sub("", body, count=1)
    prefixes = set()
    for m in _PREFIX_RE.finditer(body):
        prefixes.add(m.group(1) or m.group(2))
    decls = []
    for p in sorted(prefixes | {"jats", "mml", "xlink"}):
        if p in ("xml", "xmlns"):
            continue
        uri = _KNOWN_NS.get(p) or ("urn:x-prefix:" + p)
        decls.append(' xmlns:%s="%s"' % (p, uri))
    ents = []
    for name in sorted(set(_ENTITY_RE.findall(body))):
        if name in _XML_PREDEFINED:
            continue
        value = html.entities.html5.get(name + ";")
        if value is None:
            continue  # expat will report it as undefined -> fallback
        ents.append('<!ENTITY %s "%s">' % (name, "".join("&#%d;" % ord(c) for c in value)))
    doctype = "<!DOCTYPE canonwrap [%s]>" % "".join(ents) if ents else ""
    doc = "%s<canonwrap%s>%s</canonwrap>" % (doctype, "".join(decls), body)
    root = ET.fromstring(doc)
    return _from_etree(root)


# ------------------------------------------------------------------------- render

class _Renderer:
    def __init__(self, kind):
        self.kind = kind
        self.tokens = []  # str, or the BREAK sentinel object
        self.used = set()
        self.suppress_break = False  # set after a section title

    BREAK = object()

    def text(self, s):
        if not s:
            return
        if self.suppress_break:
            if not s.strip():
                return
            self.suppress_break = False
        self.tokens.append(s)

    def brk(self):
        if self.suppress_break:
            return
        self.tokens.append(self.BREAK)

    def render(self, node):
        for idx, child in enumerate(node.children):
            if isinstance(child, str):
                self.text(child)
            else:
                self.element(child, node, idx)

    @staticmethod
    def _is_first_element_child(parent, idx):
        for c in parent.children[:idx]:
            if isinstance(c, str):
                if c.strip():
                    return False
            else:
                return False
        return True

    @staticmethod
    def _itertext(node):
        out = []
        for c in node.children:
            if isinstance(c, str):
                out.append(c)
            else:
                out.append(_Renderer._itertext(c))
        return "".join(out)

    def element(self, node, parent, idx):
        tag = node.tag
        kind = self.kind
        if kind in ("html", "latexml") and tag in DROP_TAGS_HTML:
            return
        # step 3: math
        if kind == "jats" and tag == "alternatives":
            maths = [c for c in node.children if not isinstance(c, str) and c.tag == "math"]
            if maths:
                self.used.add("math_mathml")
                self.text(self._itertext(maths[0]))
                return
            texs = [c for c in node.children if not isinstance(c, str) and c.tag == "tex-math"]
            if texs:
                self.used.add("math_tex")
                self.text(self._itertext(texs[0]))
                return
            self.render(node)
            return
        if kind == "jats" and tag == "tex-math":
            self.used.add("math_tex")
            self.text(self._itertext(node))
            return
        if tag == "math":
            if kind == "latexml" and "alttext" in node.attrs:
                self.used.add("math_alttext")
                self.text(node.attrs["alttext"])
                return
            self.used.add("math_mathml")
            self.text(self._itertext(node))
            return
        # step 4: titles
        is_title = (tag == "title" and kind == "jats") or (
            tag in HEADING_TAGS and kind in ("html", "latexml"))
        if is_title:
            inner = _Renderer(kind)
            inner.render(node)
            self.used |= inner.used
            title_text = WS_RE.sub(" ", "".join(t for t in inner.tokens if t is not inner.BREAK)).strip()
            if self._is_first_element_child(parent, idx) and title_text.casefold() == "abstract":
                self.used.add("abstract_title_removed")
                return
            if not title_text:
                return
            self.used.add("section_title")
            self.brk()
            self.text(title_text + (" " if title_text.endswith(":") else ": "))
            self.suppress_break = True
            return
        # step 2: blocks and inline elements
        if tag in BLOCK_TAGS:
            self.used.add("block_to_paragraph")
            self.brk()
            self.render(node)
            self.brk()
            return
        if parent is not None and tag not in ("#root", "canonwrap"):
            self.used.add("inline_unwrapped")
        self.render(node)

    def joined(self):
        out = []
        pending = False
        for t in self.tokens:
            if t is self.BREAK:
                if out:
                    pending = True
                continue
            if pending:
                if not t.strip():
                    continue
                out.append("\n\n")
                pending = False
            out.append(t)
        return "".join(out)


def _collapse(text):
    paras = []
    for p in PARA_SPLIT_RE.split(text):
        p = WS_RE.sub(" ", p).strip()
        if p:
            paras.append(p)
    return "\n\n".join(paras)


def canonicalise(raw, kind):
    """Return (text, transforms) for a raw value of the given kind (section 7.2)."""
    if kind not in KINDS:
        raise CanonError("unknown kind: %r" % (kind,))
    if raw is None:
        return "", []
    if not isinstance(raw, str):
        raise CanonError("raw must be str, got %s" % type(raw).__name__)
    transforms = []
    used = set()
    if kind == "text":
        text = raw
    else:
        if kind == "jats":
            try:
                tree = _parse_jats(raw)
                transforms.append("parse_jats")
            except ET.ParseError:
                tree = _parse_html(raw)
                transforms.append("parse_jats_html_fallback")
        else:
            tree = _parse_html(raw)
            transforms.append("parse_html" if kind == "html" else "parse_latexml")
        r = _Renderer(kind)
        r.render(tree)
        used = r.used
        text = r.joined()
    # step 4 (leading label)
    new = LEADING_LABEL_RE.sub("", text, count=1)
    if new != text:
        used = set(used) | {"abstract_label_removed"}
        text = new
    # step 5 (double-escaped tags)
    new = DOUBLE_ESCAPED_RE.sub("", text)
    if new != text:
        used = set(used) | {"double_escaped_tags_removed"}
        text = new
    # step 6
    new = _collapse(text)
    if new != text:
        used = set(used) | {"whitespace_collapsed"}
        text = new
    for name in TRANSFORM_NAMES:
        if name in used and name not in transforms:
            transforms.append(name)
    return text, transforms
