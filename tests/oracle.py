"""Fidelity oracle (spec 7.6). Owner: C1.

For every display field of corpus.json: open raw_path with the standard library,
take the value at pointer, apply this module's own implementation of spec 7.2,
and assert equality with the display text. OpenAlex abstracts are rebuilt here
from the inverted index, with the positions checked (0..n-1, no gap, no
duplicate).

This module imports nothing from pipeline/ (a test checks that). It is the third
implementation of 7.2, written from the spec only.

    oracle.py [--corpus-dir DIR] [--corpus-json PATH] [--ids R1,R2]

prints one JSON line: counts and failures (record_id, field, source, reason,
position). It never prints publication text.

Pointer forms understood:
  $.a.b[0]['@graph'][*].c          JSON path; [*] expands; 'x|y.z' = alternatives
                                    relative to the last [*] (first non-empty wins)
  P1 | P2 , P1 + P2                several pointers (values concatenated)
  (//meta[@name='N'])[k]/@content  HTML meta tag (k-th tag of that exact name)
  //meta[@name='N']/@content       every such tag, in page order
  (//script[@type='application/ld+json'])[k]#<JSON path>
  /prefix:a/prefix:b[1]/@attr      XPath subset into an XML file (local names)
  sidecar:<key>                    a key of the raw file's .meta.json
  records_input.json:<id>.file_fields.<f>   the screening file text (FILE_ONLY)
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import hashlib
import html
import html.entities
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY_FIELDS = ('title', 'abstract', 'authors', 'year', 'venue', 'doi')
KINDS = ('jats', 'html', 'latexml', 'text')
FILE_SOURCE_PREFIX = 'screening file'


class OracleError(Exception):
    """A raw value cannot be read at its pointer."""


# =========================================================================== 7.2

BLOCK = frozenset({'p', 'sec', 'div', 'li', 'br'})
HTML_TITLES = frozenset({'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})
VOID = frozenset({'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
                  'param', 'source', 'track', 'wbr'})
XML_ENTITIES = frozenset({'amp', 'lt', 'gt', 'quot', 'apos'})
DOUBLE_ESCAPED_RE = re.compile(r'</?(?:p|i|b|em|sub|sup|br|span)\b[^<>]*>', re.I)
LEADING_LABEL_RE = re.compile(r'^\s*Abstract(?![a-z])\s*[:.—–-]?\s*')
_ENTITY_RE = re.compile(r'&([A-Za-z][A-Za-z0-9]*);')
_PREFIX_TAG_RE = re.compile(r'</?([A-Za-z_][\w.-]*):[A-Za-z_]')
_PREFIX_ATTR_RE = re.compile(r'\s([A-Za-z_][\w.-]*):[A-Za-z_][\w.-]*\s*=')
_XML_DECL_RE = re.compile(r'^\s*<\?xml[^>]*\?>', re.I)
_DOCTYPE_RE = re.compile(r'<!DOCTYPE[^>]*>', re.I)


def _local(name):
    name = name.rsplit('}', 1)[-1]
    return name.rsplit(':', 1)[-1].lower()


class Node:
    __slots__ = ('tag', 'attrs', 'children')

    def __init__(self, tag, attrs=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []


def _from_et(el):
    node = Node(_local(el.tag) if isinstance(el.tag, str) else '#other',
                {_local(k): v for k, v in el.attrib.items()})
    if el.text:
        node.children.append(el.text)
    for ch in el:
        if isinstance(ch.tag, str):
            node.children.append(_from_et(ch))
        if ch.tail:
            node.children.append(ch.tail)
    return node


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node('#root')
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        a = {}
        for k, v in attrs:
            k = _local(k)
            if k not in a:
                a[k] = v if v is not None else ''
        node = Node(_local(tag), a)
        self.stack[-1].children.append(node)
        if node.tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        t = _local(tag)
        if t not in VOID and len(self.stack) > 1 and self.stack[-1].tag == t:
            self.stack.pop()

    def handle_endtag(self, tag):
        t = _local(tag)
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == t:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _parse_html(raw):
    b = _TreeBuilder()
    b.feed(raw)
    b.close()
    return b.root


def _parse_jats(raw):
    """(root Node, how) for a JATS fragment; falls back to the HTML parser."""
    s = _XML_DECL_RE.sub('', raw)
    s = _DOCTYPE_RE.sub('', s)

    def ent(m):
        name = m.group(1)
        if name in XML_ENTITIES:
            return m.group(0)
        val = html.entities.html5.get(name + ';')
        if val is None:
            return m.group(0)
        return ''.join('&#x%x;' % ord(c) for c in val)

    s = _ENTITY_RE.sub(ent, s)
    prefixes = set(_PREFIX_TAG_RE.findall(s)) | set(_PREFIX_ATTR_RE.findall(s))
    prefixes -= {'xml', 'xmlns'}
    decl = ''.join(' xmlns:%s="urn:x-oracle:%s"' % (p, p) for p in sorted(prefixes))
    try:
        el = ET.fromstring('<oraclewrap%s>%s</oraclewrap>' % (decl, s))
    except ET.ParseError:
        return _parse_html(raw), 'jats_html_fallback'
    return _from_et(el), 'jats_xml'


def _itertext(node):
    for ch in node.children:
        if isinstance(ch, str):
            yield ch
        else:
            yield from _itertext(ch)


class _Assembler:
    def __init__(self):
        self.parts = []
        self.join = False
        self.steps = set()

    def text(self, s):
        if s:
            self.parts.append(s)
            if s.strip():
                self.join = False

    def brk(self):
        if not self.join:
            self.parts.append('\n\n')

    def title(self, t):
        t = t.strip()
        if not t:
            return
        self.brk()
        self.parts.append(t + (' ' if t.endswith(':') else ': '))
        self.join = True
        self.steps.add('section_title')

    def result(self):
        return ''.join(self.parts)


def _walk(node, kind, out, titles):
    seen = False
    for ch in node.children:
        if isinstance(ch, str):
            out.text(ch)
            if ch.strip():
                seen = True
            continue
        first = not seen
        seen = True
        t = ch.tag
        if t in ('script', 'style') and kind in ('html', 'latexml'):
            continue
        if t == 'math' and kind == 'latexml' and 'alttext' in ch.attrs:
            out.text(ch.attrs['alttext'])
            out.steps.add('math_alttext')
            continue
        if t == 'alternatives':
            m = next((c for c in ch.children if isinstance(c, Node) and c.tag == 'math'), None)
            if m is None:
                m = next((c for c in ch.children if isinstance(c, Node) and c.tag == 'tex-math'), None)
            if m is not None:
                out.text(''.join(_itertext(m)))
                out.steps.add('math_alternatives')
            else:
                _walk(ch, kind, out, titles)
            continue
        if t == 'tex-math':
            out.text(''.join(_itertext(ch)))
            out.steps.add('math_tex')
            continue
        if t in titles:
            sub = _Assembler()
            _walk(ch, kind, sub, titles)
            tt = sub.result()
            if first and tt.strip().casefold() == 'abstract':
                out.steps.add('abstract_title_removed')
                continue
            out.title(tt)
            continue
        if t in BLOCK:
            out.brk()
            _walk(ch, kind, out, titles)
            out.brk()
            out.steps.add('block')
            continue
        _walk(ch, kind, out, titles)


def _collapse(s):
    paras = (re.sub(r'\s+', ' ', p).strip() for p in re.split(r'\n\s*\n', s))
    return '\n\n'.join(p for p in paras if p)


def canonicalise(raw, kind):
    """(text, steps): spec 7.2 applied to raw (kind: jats, html, latexml or text)."""
    if kind not in KINDS:
        raise ValueError('unknown kind %r' % (kind,))
    if raw is None:
        return None, []
    steps = []
    if isinstance(raw, Node):
        # an element already parsed out of a page (HTML element pointer): walk its content
        if kind == 'text':
            s = ''.join(_itertext(raw))
        else:
            asm = _Assembler()
            _walk(raw, kind, asm, frozenset({'title'}) if kind == 'jats' else HTML_TITLES)
            s = asm.result()
            steps.append('element_' + kind)
            steps.extend(sorted(asm.steps))
    elif kind == 'text':
        s = raw
    else:
        if kind == 'jats':
            root, how = _parse_jats(raw)
            titles = frozenset({'title'})
        else:
            root, how = _parse_html(raw), kind
            titles = HTML_TITLES
        steps.append('parse_' + how)
        asm = _Assembler()
        _walk(root, kind, asm, titles)
        s = asm.result()
        steps.extend(sorted(asm.steps))
    s2 = LEADING_LABEL_RE.sub('', s, count=1)
    if s2 != s:
        steps.append('leading_label')
    s = s2
    if DOUBLE_ESCAPED_RE.search(s):
        s = DOUBLE_ESCAPED_RE.sub('', s)
        steps.append('double_escaped_tags')
    s2 = _collapse(s)
    if s2 != s:
        steps.append('whitespace')
    return s2, steps


def rebuild_inverted_index(inv):
    """Abstract text from an OpenAlex inverted index; positions must be 0..n-1, each once."""
    if not isinstance(inv, dict) or not inv:
        raise OracleError('inverted index empty or not an object')
    slots = {}
    for word, positions in inv.items():
        if not isinstance(positions, list):
            raise OracleError('inverted index: positions not a list')
        for p in positions:
            if type(p) is not int or p < 0:
                raise OracleError('inverted index: bad position')
            if p in slots:
                raise OracleError('inverted index: duplicate position %d' % p)
            slots[p] = word
    n = len(slots)
    if n == 0 or set(slots) != set(range(n)):
        raise OracleError('inverted index: gap in positions')
    return ' '.join(slots[i] for i in range(n))


# =========================================================================== raw access

def corpus_dir_default():
    d = os.environ.get('SOTA_CORPUS_DIR')
    if not d:
        return ROOT / 'corpus'
    p = pathlib.Path(d)
    return p if p.is_absolute() else (ROOT / p)


def resolve_raw(corpus_dir, raw_path):
    """Absolute path of a raw_path (relative to the corpus dir, sota_screening/ or its parent)."""
    if not raw_path:
        return None
    p = pathlib.Path(raw_path)
    cdir = pathlib.Path(corpus_dir)
    tries = [p] if p.is_absolute() else [cdir / p, ROOT / p, cdir.parent / p]
    for t in tries:
        if t.is_file():
            return t
    return None


def read_sidecar(path):
    mp = pathlib.Path(str(path) + '.meta.json')
    if not mp.is_file():
        return None
    with open(mp, encoding='utf-8') as f:
        return json.load(f)


def _charset(content_type, body):
    m = re.search(r'charset\s*=\s*["\']?([A-Za-z0-9_.:-]+)', content_type or '', re.I)
    if m:
        return m.group(1)
    m = re.search(rb'<meta[^>]+charset\s*=\s*["\']?\s*([A-Za-z0-9_.:-]+)', body[:4096], re.I)
    if m:
        return m.group(1).decode('ascii', 'replace')
    return None


def decode_body(body, meta):
    cs = _charset(((meta or {}).get('headers') or {}).get('content-type'), body)
    if body.startswith(b'\xef\xbb\xbf'):
        body, cs = body[3:], 'utf-8'
    try:
        return body.decode(cs or 'utf-8')
    except (LookupError, UnicodeDecodeError):
        return body.decode(cs or 'utf-8', 'replace') if cs else body.decode('utf-8', 'replace')


class _PageScan(HTMLParser):
    """Meta tags and JSON-LD scripts of an HTML page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.metas = []      # dicts of attributes (first occurrence of a name wins)
        self.jsonld = []
        self._ld = None

    def handle_starttag(self, tag, attrs):
        a = {}
        for k, v in attrs:
            if k not in a:
                a[k] = v
        if tag == 'meta' and a.get('content') is not None:
            self.metas.append(a)
        elif tag == 'script' and (a.get('type') or '').strip().lower() == 'application/ld+json':
            self._ld = []

    def handle_startendtag(self, tag, attrs):
        if tag == 'meta':
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == 'script' and self._ld is not None:
            self.jsonld.append(''.join(self._ld))
            self._ld = None

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)


_JP_TOKEN = re.compile(r"\.([^.\[\]|]+)|\[(\d+)\]|\[(\*)\]|\['([^']*)'\]|\[\"([^\"]*)\"\]")


def _jp_tokens(path):
    if not path.startswith('$'):
        raise OracleError('not a JSON path')
    toks, i = [], 1
    while i < len(path):
        m = _JP_TOKEN.match(path, i)
        if not m:
            raise OracleError('bad JSON path')
        key, idx, star, q1, q2 = m.groups()
        if idx is not None:
            toks.append(int(idx))
        elif star is not None:
            toks.append('*')
        else:
            toks.append(key if key is not None else (q1 if q1 is not None else q2))
        i = m.end()
    return toks


def _jp_eval(obj, toks):
    cur = [obj]
    for t in toks:
        nxt = []
        for c in cur:
            if t == '*':
                if isinstance(c, list):
                    nxt.extend(c)
                elif isinstance(c, dict):
                    nxt.extend(c.values())
            elif isinstance(t, int):
                if isinstance(c, list) and t < len(c):
                    nxt.append(c[t])
            elif isinstance(c, dict) and t in c:
                nxt.append(c[t])
        cur = nxt
    return cur


_KEYLIST_TAIL = re.compile(r"\.[^.\[\]|,]+(?:,[^.\[\]|,]+)+$")


def json_path(obj, pointer):
    """(values, multi): the values at a JSON path; multi is True when [*] or '|' was used.

    A last step that lists several keys ('.familyName,givenName') selects the objects
    that hold them."""
    pointer = _KEYLIST_TAIL.sub('', pointer.strip())
    if '|' in pointer:
        head, *alts = pointer.split('|')
        star = head.rfind('[*]')
        if star >= 0:
            base, tail = head[:star + 3], head[star + 3:]
        else:
            cut = max(head.rfind('.'), head.rfind('['))
            base, tail = head[:cut], head[cut:]
        tails = ['$' + (tail if tail.startswith(('.', '[')) else '.' + tail)]
        tails += ['$' + (a if a.startswith(('.', '[')) else '.' + a) for a in alts]
        out = []
        for item in _jp_eval(obj, _jp_tokens(base)):
            for tl in tails:
                vals = [v for v in _jp_eval(item, _jp_tokens(tl)) if v not in (None, '', [])]
                if vals:
                    out.append(vals[0])
                    break
        return out, True
    toks = _jp_tokens(pointer)
    return _jp_eval(obj, toks), '*' in toks


_META_PTR = re.compile(r"^\(?//meta\[@([A-Za-z_:.-]+)=(['\"])(.*?)\2\]\)?(?:\[(\d+)\])?/@content$")
_LD_PTR = re.compile(r"^\(//script\[@type=(['\"])application/ld\+json\1\]\)\[(\d+)\]#(\$.*)$")


def _split_xpath(path):
    steps, buf, depth, quote = [], '', 0, None
    for ch in path:
        if quote:
            buf += ch
            if ch == quote:
                quote = None
            continue
        if ch in '\'"':
            quote = ch
        elif ch == '[':
            depth += 1
        elif ch == ']':
            depth -= 1
        if ch == '/' and depth == 0:
            steps.append(buf)
            buf = ''
        else:
            buf += ch
    steps.append(buf)
    return steps


_STEP_RE = re.compile(r'^([^\[]+)((?:\[[^\]]*\])*)$')
_PRED_RE = re.compile(r"\[([^\]]*)\]")


class _EtAdapter:
    @staticmethod
    def children(n):
        return [c for c in n if isinstance(c.tag, str)]

    @staticmethod
    def tag(n):
        return _local(n.tag)

    @staticmethod
    def attrs(n):
        return {_local(k): v for k, v in n.attrib.items()}

    @staticmethod
    def descendants(n):
        return [d for d in n.iter() if d is not n and isinstance(d.tag, str)]

    @staticmethod
    def own_text(n):
        return n.text or ''

    @staticmethod
    def value(n):
        return ''.join(n.itertext())


class _NodeAdapter:
    @staticmethod
    def children(n):
        return [c for c in n.children if isinstance(c, Node)]

    @staticmethod
    def tag(n):
        return n.tag

    @staticmethod
    def attrs(n):
        return n.attrs

    @staticmethod
    def descendants(n):
        out = []
        for c in _NodeAdapter.children(n):
            out.append(c)
            out.extend(_NodeAdapter.descendants(c))
        return out

    @staticmethod
    def own_text(n):
        return ''.join(c for c in n.children if isinstance(c, str))

    @staticmethod
    def value(n):
        return n        # canonicalised later as an element (HTML kind)


def xpath(root, path, adapter=_EtAdapter):
    """Values for an XPath subset (absolute steps, //, [n], [@a='v'], /@attr, text()).

    XML (ElementTree): element values are their text. HTML (Node tree): element values
    are the Nodes themselves, so that 7.2 runs on the element's content."""
    A = adapter
    parts = _split_xpath(path.strip())
    if not parts or parts[0] != '':
        raise OracleError('XPath must be absolute')
    parts = parts[1:]
    ctx = [('doc', root)]
    descend = False
    for part in parts:
        if part == '':
            descend = True
            continue
        if part.startswith('@'):
            name = part[1:].rsplit(':', 1)[-1].lower()
            return [v for _, n in ctx for k, v in A.attrs(n).items() if k == name]
        if part == 'text()':
            return [A.own_text(n) for _, n in ctx]
        m = _STEP_RE.match(part)
        if not m:
            raise OracleError('bad XPath step')
        name = m.group(1).rsplit(':', 1)[-1].lower()
        preds = _PRED_RE.findall(m.group(2) or '')
        nxt = []
        for kind, n in ctx:
            if kind == 'doc':
                cands = ([n] + A.descendants(n)) if descend else [n]
                if adapter is _NodeAdapter and not descend:
                    cands = A.children(n)        # the Node tree has a synthetic #root
            else:
                cands = A.descendants(n) if descend else A.children(n)
            sel = [c for c in cands if name == '*' or A.tag(c) == name]
            for p in preds:
                p = p.strip()
                if p.isdigit():
                    k = int(p)
                    sel = sel[k - 1:k] if 0 < k <= len(sel) else []
                else:
                    pm = re.match(r"^@([\w:.-]+)\s*=\s*(['\"])(.*)\2$", p)
                    if not pm:
                        raise OracleError('unsupported XPath predicate')
                    an = pm.group(1).rsplit(':', 1)[-1].lower()
                    sel = [c for c in sel if A.attrs(c).get(an) == pm.group(3)]
            nxt.extend(('el', c) for c in sel)
        ctx = nxt
        descend = False
    return [A.value(n) for _, n in ctx]


class RawFile:
    """A raw response file with lazy views (bytes, text, JSON, HTML scan, XML tree)."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.body = self.path.read_bytes()
        self.meta = read_sidecar(self.path)
        self._text = self._json = self._page = self._xml = self._tree = None

    @property
    def text(self):
        if self._text is None:
            self._text = decode_body(self.body, self.meta)
        return self._text

    def json(self):
        if self._json is None:
            body = self.body[3:] if self.body.startswith(b'\xef\xbb\xbf') else self.body
            try:
                self._json = json.loads(body.decode('utf-8'))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise OracleError('raw file is not JSON: %s' % type(e).__name__)
        return self._json

    def page(self):
        if self._page is None:
            p = _PageScan()
            p.feed(self.text)
            p.close()
            self._page = p
        return self._page

    def xml(self):
        if self._xml is None:
            try:
                self._xml = ET.fromstring(self.body)
            except ET.ParseError as e:
                raise OracleError('raw file is not XML: %s' % e)
        return self._xml

    def is_html(self):
        ct = (((self.meta or {}).get('headers') or {}).get('content-type') or '').lower()
        if 'html' in ct:
            return True
        if 'xml' in ct:
            return False
        return self.path.suffix.lower() in ('.html', '.htm')

    def html_tree(self):
        if self._tree is None:
            self._tree = _parse_html(self.text)
        return self._tree


def values_at(raw, pointer):
    """(values, multi, kind_hint) at pointer in raw (a RawFile)."""
    pointer = pointer.strip()
    if pointer.startswith('sidecar:'):
        key = pointer[len('sidecar:'):]
        if not raw.meta or key not in raw.meta:
            raise OracleError('sidecar key missing')
        return [raw.meta[key]], False, 'text'
    m = _LD_PTR.match(pointer)
    if m:
        scripts = raw.page().jsonld
        k = int(m.group(2))
        if not 0 < k <= len(scripts):
            raise OracleError('JSON-LD script %d missing' % k)
        try:
            data = json.loads(scripts[k - 1])
        except json.JSONDecodeError:
            raise OracleError('JSON-LD script %d is not JSON' % k)
        vals, multi = json_path(data, m.group(3))
        return vals, multi, 'html'
    m = _META_PTR.match(pointer)
    if m:
        attr, name, idx = m.group(1), m.group(3), m.group(4)
        tags = [a['content'] for a in raw.page().metas if a.get(attr) == name]
        if idx is not None:
            k = int(idx)
            return (tags[k - 1:k] if 0 < k <= len(tags) else []), False, 'text'
        return tags, True, 'text'
    for sep in (' | ', ' + '):
        if sep in pointer:
            out = []
            for p in pointer.split(sep):
                vals, _, hint = values_at(raw, p)
                out.extend(vals)
            return out, True, hint
    if pointer.startswith('$'):
        vals, multi = json_path(raw.json(), pointer)
        return vals, multi, None
    if pointer.startswith('/') and raw.is_html():
        return xpath(raw.html_tree(), pointer, _NodeAdapter), True, 'html'
    if pointer.startswith('/'):
        return xpath(raw.xml(), pointer), True, 'text'
    raise OracleError('unknown pointer form')


# =========================================================================== field checks

def kinds_for(field, hint):
    """Kinds to try, from the field's recorded transforms (spec 5.2), else from the pointer."""
    if field.get('kind') in KINDS:
        return [field['kind']]
    tr = [t for t in (field.get('transforms') or []) if isinstance(t, str)]
    for t in tr:
        if t.startswith('kind:') and t[5:] in KINDS:
            return [t[5:]]
    if any(t.startswith('parse_jats') for t in tr):
        return ['jats']
    if 'parse_latexml' in tr:
        return ['latexml']
    if 'parse_html' in tr:
        return ['html']
    if hint:
        return [hint]
    return ['text', 'html', 'jats']


def _first_diff(a, b):
    n = min(len(a), len(b))
    i = next((k for k in range(n) if a[k] != b[k]), n)
    # positions only: failure reports never carry publication text
    return {'at': i, 'display_len': len(a), 'oracle_len': len(b)}


def _text_value(raw_vals, field, hint, fname, joined=False):
    """Candidate oracle texts for a title/abstract/venue field."""
    vals = [v for v in raw_vals if v is not None]
    if not vals:
        raise OracleError('no value at pointer')
    tr = field.get('transforms') or []
    if isinstance(vals[0], dict):
        if 'inverted_index_rebuilt' in tr or fname == 'abstract':
            vals = [rebuild_inverted_index(vals[0])]
            if hint is None and 'parse_html' not in tr:
                hint = 'text'
        else:
            raise OracleError('value at pointer is an object')
    elif isinstance(vals[0], list):
        vals = [x for x in vals[0] if isinstance(x, str)][:1]
    strs = [v for v in vals if isinstance(v, (str, Node))]
    if not strs:
        raise OracleError('value at pointer is not a string')
    if not joined:
        strs = strs[:1]
    outs = []
    for kind in kinds_for(field, hint):
        parts = [canonicalise(s, kind)[0] for s in strs]
        outs.append(': '.join(p for p in parts if p))
    return outs


def _name_forms(s):
    s = s if isinstance(s, str) else ''
    forms = {s, s.strip()}
    for k in ('text', 'html'):
        forms.add(canonicalise(s, k)[0])
    return {f for f in forms if f is not None}


def _author_ok(disp, entry):
    fam = disp.get('family') or ''
    giv = disp.get('given') or ''
    joined = {(giv + ' ' + fam).strip(), fam + ', ' + giv, fam + ',' + giv} if giv else {fam}

    def str_ok(s):
        for f in _name_forms(s):
            if f in joined:
                return True
            if ',' in f:
                a, b = f.split(',', 1)
                if a.strip() == fam and b.strip() == giv:
                    return True
        return False

    if isinstance(entry, str):
        return str_ok(entry)
    if not isinstance(entry, dict):
        return False
    for fk, gk in (('family', 'given'), ('familyName', 'givenName'), ('lastName', 'firstName')):
        if entry.get(fk):
            g = entry.get(gk) or ''
            if fam in _name_forms(entry[fk]) and (giv in _name_forms(g) or giv == g):
                return True
    singles = [entry.get(k) for k in ('name', 'fullName', 'collectiveName', 'raw_author_name',
                                      'display_name', 'literal')]
    if isinstance(entry.get('author'), dict):
        singles.append(entry['author'].get('display_name'))
    return any(isinstance(s, str) and s.strip() and str_ok(s) for s in singles)


_NAME_KEYS = ('family', 'familyName', 'lastName', 'name', 'fullName', 'collectiveName',
              'raw_author_name', 'display_name', 'literal', 'given', 'givenName', 'firstName')


def _has_name(entry):
    if isinstance(entry, str):
        return bool(entry.strip())
    if isinstance(entry, dict):
        if any(isinstance(entry.get(k), str) and entry[k].strip() for k in _NAME_KEYS):
            return True
        a = entry.get('author')
        return isinstance(a, dict) and bool((a.get('display_name') or '').strip())
    return False


def _author_entries(vals, multi):
    if not multi and len(vals) == 1 and isinstance(vals[0], list):
        vals = vals[0]
    return [v for v in vals if _has_name(v)]


_YEAR_RE = re.compile(r'(?<!\d)(1[89]\d\d|20\d\d)(?!\d)')


def _year_of(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        if v.strip().isdigit():
            return int(v.strip())
        m = _YEAR_RE.search(v)
        return int(m.group(1)) if m else None
    if isinstance(v, list) and v:
        return _year_of(v[0])
    return None


_DOI_RE = re.compile(r'10\.\d{4,9}/[^\s"<>]+')


def _doi_forms(s):
    if not isinstance(s, str):
        return set()
    out = set()
    for cand in (s, urllib.parse.unquote(s)):
        c = cand.strip()
        out.add(c.lower())
        m = _DOI_RE.search(c)
        if m:
            d = m.group(0)
            out.add(d.lower())
            out.add(d.rstrip('.,;').lower())
    return out


def _file_text(corpus_dir, rec, fname, pointer):
    """The screening-file value for a FILE_ONLY field (records_input.json, else file_fields)."""
    ri = pathlib.Path(corpus_dir) / 'records_input.json'
    if ri.is_file():
        with open(ri, encoding='utf-8') as f:
            recs = json.load(f)
        for r in recs:
            if r.get('record_id') == rec['record_id']:
                return (r.get('file_fields') or {}).get(fname)
        raise OracleError('record missing from records_input.json')
    return (rec.get('file_fields') or {}).get(fname)


def check_field(corpus_dir, rec, fname, field, cache=None):
    """None when the display value equals the oracle's value; else a failure dict."""
    rid = rec.get('record_id')
    value = field.get('value')
    src = field.get('source')
    fail = {'record_id': rid, 'field': fname, 'source': src}
    if value is None or value == '' or value == []:
        return None
    pointer = field.get('pointer')
    if field.get('basis') == 'file' or (isinstance(src, str) and src.startswith(FILE_SOURCE_PREFIX)):
        try:
            ft = _file_text(corpus_dir, rec, fname, pointer)
        except OracleError as e:
            return dict(fail, reason='file_text', error=str(e))
        if fname == 'year':
            ok = ft is not None and _year_of(ft) == _year_of(value)
        elif isinstance(ft, str):
            ok = value in (ft, canonicalise(ft, 'text')[0])
        else:
            ok = False
        return None if ok else dict(fail, reason='file_text_mismatch')
    if not pointer or not field.get('raw_path'):
        return dict(fail, reason='no_pointer_or_raw_path')
    path = resolve_raw(corpus_dir, field['raw_path'])
    if path is None:
        return dict(fail, reason='raw_missing')
    cache = cache if cache is not None else {}
    key = str(path.resolve())
    try:
        raw = cache.get(key) or RawFile(path)
        cache[key] = raw
        if raw.meta is not None:
            if raw.meta.get('sha256') and raw.meta['sha256'] != hashlib.sha256(raw.body).hexdigest():
                return dict(fail, reason='raw_sha256_mismatch')
            if raw.meta.get('classification') not in (None, 'OK'):
                return dict(fail, reason='raw_classification_' + str(raw.meta.get('classification')))
        vals, multi, hint = values_at(raw, pointer)
        if fname in ('title', 'abstract', 'venue'):
            if not isinstance(value, str):
                return dict(fail, reason='display_not_string')
            outs = _text_value(vals, field, hint, fname, joined=(' + ' in pointer or ' | ' in pointer))
            if value in outs:
                return None
            return dict(fail, reason='text_mismatch', **_first_diff(value, outs[0]))
        if fname == 'authors':
            if not isinstance(value, list):
                return dict(fail, reason='display_not_list')
            entries = _author_entries(vals, multi)
            if len(entries) != len(value):
                return dict(fail, reason='author_count', display=len(value), oracle=len(entries))
            for i, (d, e) in enumerate(zip(value, entries)):
                if not isinstance(d, dict) or not _author_ok(d, e):
                    return dict(fail, reason='author_mismatch', index=i)
            return None
        if fname == 'year':
            if not vals or _year_of(vals[0]) is None or _year_of(vals[0]) != _year_of(value):
                return dict(fail, reason='year_mismatch')
            return None
        if fname == 'doi':
            dv = value.strip().lower() if isinstance(value, str) else None
            if dv and any(dv in _doi_forms(v) for v in vals):
                return None
            return dict(fail, reason='doi_mismatch')
        return dict(fail, reason='unknown_field')
    except OracleError as e:
        return dict(fail, reason='pointer', error=str(e)[:120])
    except Exception as e:      # a crash on one field is a failure of that field
        return dict(fail, reason='exception', error='%s: %s' % (type(e).__name__, str(e)[:100]))


def load_corpus(corpus_dir, corpus_path=None):
    p = pathlib.Path(corpus_path) if corpus_path else pathlib.Path(corpus_dir) / 'corpus.json'
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def check_corpus(corpus_dir=None, corpus_path=None, ids=None, data=None):
    """{checked, passed, failed, empty, failures: [...]} over every display field."""
    corpus_dir = pathlib.Path(corpus_dir) if corpus_dir else corpus_dir_default()
    if data is None:
        data = load_corpus(corpus_dir, corpus_path)
    want = set(ids) if ids else None
    cache = {}
    res = {'checked': 0, 'passed': 0, 'failed': 0, 'empty': 0, 'failures': []}
    for rec in data.get('records') or []:
        if want is not None and rec.get('record_id') not in want:
            continue
        fields = rec.get('fields') or {}
        for fname in DISPLAY_FIELDS:
            f = fields.get(fname)
            if not isinstance(f, dict) or f.get('value') in (None, '', []):
                res['empty'] += 1
                continue
            res['checked'] += 1
            fail = check_field(corpus_dir, rec, fname, f, cache)
            if fail:
                res['failed'] += 1
                res['failures'].append(fail)
            else:
                res['passed'] += 1
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description='Fidelity oracle (spec 7.6); prints counts only.')
    ap.add_argument('--corpus-dir')
    ap.add_argument('--corpus-json')
    ap.add_argument('--ids')
    a = ap.parse_args(argv)
    cdir = pathlib.Path(a.corpus_dir) if a.corpus_dir else corpus_dir_default()
    ids = [x for x in (a.ids or '').split(',') if x] or None
    res = check_corpus(cdir, a.corpus_json, ids)
    slim = [{k: f.get(k) for k in ('record_id', 'field', 'source', 'reason', 'at', 'index', 'error')
             if f.get(k) is not None} for f in res['failures']]
    print(json.dumps({'checked': res['checked'], 'passed': res['passed'], 'failed': res['failed'],
                      'empty': res['empty'], 'failures': slim}, ensure_ascii=False))
    return 0 if res['failed'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
