"""Independent containment check for verifiers (spec 5.3, 7.2, 7.5). Owner: T3.

    verify_check.py --display corpus/display/<id>.json --field F --raw PATH --kind K

prints one JSON line ``{contained, method, text_sha256, raw_sha256}``:

- ``contained``: whether the display value of field F is contained in the raw
  file (a fresh fetch, usually from ``verify_fetch.py``);
- ``method``: how it was found (or why not), e.g.
  ``pointer:jats:exact`` or ``scan:html:ws_normalised`` or
  ``openalex_rebuild:text:exact``. Never any publication text.

This is its own implementation of spec 7.2. It imports nothing from
``pipeline/`` (no textcanon, compare, sources, httpraw or ratelimit): only the
standard library. A test checks that.

Kinds: ``jats`` | ``html`` | ``latexml`` | ``text``. For a JSON raw file the
kind says how each string value is canonicalised; for an XML or HTML raw file it
says how the whole document is canonicalised. When the given kind does not
contain the text, the other kinds are tried and the method says ``alt_kind``.

Containment tiers (the method names the first that matched):

1. ``exact``: the display text is a substring of a canonical text;
2. ``ws_normalised``: the same after every whitespace run (paragraph breaks,
   no-break spaces included) becomes one space;
3. ``ws_insensitive``: the same after all whitespace is removed.

Only tier 1 means "identical under 7.2"; tiers 2 and 3 differ in whitespace
only and are reported so that the verifier can decide.

Field handling: ``title``, ``abstract``, ``venue`` and other strings as above;
``authors`` (a list of {family, given}): every family name is found in the
raw text (ws_normalised, NFC); ``year``: the year string is found; ``doi``: the
DOI is found, case-insensitively. Lists of strings: every item is found.

An OpenAlex ``abstract_inverted_index`` anywhere in a JSON raw file is rebuilt
here by position; the positions must run 0..n-1 with no gap or duplicate,
otherwise that rebuild is rejected and the method says so.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import hashlib
import html.parser
import json
import re
import unicodedata
import urllib.parse

sys.setrecursionlimit(20000)

KINDS = ('jats', 'html', 'latexml', 'text')

BREAK = '\ue000'          # paragraph-break marker during rendering (private use)
TITLE_END = '\ue001'      # end of a kept section title: ": " then its first paragraph

BLOCK = {'p', 'sec', 'div', 'li', 'br'}                     # 7.2 step 2
VOID = {'br', 'img', 'meta', 'link', 'hr', 'input', 'col', 'area', 'base',
        'wbr', 'source', 'embed', 'param', 'track'}
SKIP = {'script', 'style'}

# 7.2 step 4
LEADING_ABSTRACT = re.compile(r'^\s*Abstract\s*[:.—–-]?\s*')
# 7.2 step 5: tags left in the text after one parse (double-escaped HTML)
LEFTOVER_TAG = re.compile(r'</?(?:p|i|b|em|sub|sup|br|span)(?:\s[^<>]*)?/?>', re.I)
# 7.2 step 6: runs of spaces (ASCII whitespace inside a paragraph)
SPACES = re.compile(r'[ \t\r\n\f\v]+')
ANY_WS = re.compile(r'\s+')


# --------------------------------------------------------------------------- parsing

class Node:
    __slots__ = ('tag', 'attrs', 'children', 'parent')

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent

    @property
    def local(self):
        return self.tag.rsplit(':', 1)[-1]

    def itertext(self):
        out = []
        stack = [self]
        while stack:
            n = stack.pop()
            if isinstance(n, str):
                out.append(n)
            else:
                stack.extend(reversed(n.children))
        return ''.join(out)

    def iter(self):
        stack = [self]
        while stack:
            n = stack.pop()
            if isinstance(n, Node):
                yield n
                stack.extend(reversed(n.children))


class _TreeBuilder(html.parser.HTMLParser):
    """A small tree from html.parser (a real parser; entities decoded once)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node('#root')
        self.stack = [self.root]

    def _append(self, tag, attrs, push):
        a = {}
        for k, v in attrs:
            if k not in a:
                a[k.lower()] = v if v is not None else ''
        n = Node(tag.lower(), a, self.stack[-1])
        self.stack[-1].children.append(n)
        if push:
            self.stack.append(n)

    def handle_starttag(self, tag, attrs):
        local = tag.lower().rsplit(':', 1)[-1]
        self._append(tag, attrs, local not in VOID)

    def handle_startendtag(self, tag, attrs):
        self._append(tag, attrs, False)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)

    def unknown_decl(self, data):
        if data.startswith('CDATA['):
            self.stack[-1].children.append(data[len('CDATA['):])


def parse_markup(text):
    b = _TreeBuilder()
    b.feed(text)
    b.close()
    return b.root


# --------------------------------------------------------------------------- 7.2

def _first_element_child(node):
    for c in node.children:
        if isinstance(c, Node):
            return c
        if c.strip():
            return None
    return None


def _render(node, out, transforms, jats_titles):
    """Steps 2 and 3 (and the title part of step 4) into out (a list of str)."""
    for c in node.children:
        if isinstance(c, str):
            out.append(c)
            continue
        local = c.local
        if local in SKIP:
            continue
        if local == 'math':
            alt = c.attrs.get('alttext')
            if alt is not None:                        # LaTeXML
                out.append(alt)
                transforms.add('math_alttext')
            else:
                out.append(c.itertext())
                transforms.add('math_mml_text')
            continue
        if local == 'alternatives':
            maths = [x for x in c.iter() if x is not c and x.local == 'math']
            if maths:
                out.append(maths[0].itertext())
                transforms.add('math_alternatives_mml')
                continue
            texs = [x for x in c.iter() if x is not c and x.local == 'tex-math']
            if texs:
                out.append(texs[0].itertext())
                transforms.add('math_tex')
                continue
        if local == 'tex-math':
            out.append(c.itertext())
            transforms.add('math_tex')
            continue
        if local == 'title' and (jats_titles or ':' in c.tag):
            t = c.itertext()
            if _first_element_child(node) is c and t.strip().lower() == 'abstract':
                transforms.add('drop_abstract_title')
                continue
            out.append(BREAK)
            _render(c, out, transforms, jats_titles)
            out.append(TITLE_END)
            transforms.add('section_title')
            continue
        if local in BLOCK:
            out.append(BREAK)
            _render(c, out, transforms, jats_titles)
            out.append(BREAK)
            continue
        _render(c, out, transforms, jats_titles)


def _finish(text, transforms, step4=True, step5=True):
    """Steps 4 (leading label), 5 and 6 on rendered text with BREAK markers."""
    # a kept section title is followed by ": " and the text of its section
    text = re.sub(TITLE_END + r'[\s' + BREAK + r']*', ': ', text)
    if step4:
        lead = re.match(r'^[\s' + BREAK + r']*', text).group(0)
        rest = text[len(lead):]
        m = LEADING_ABSTRACT.match(rest)
        if m and m.group(0):
            text = rest[m.end():]
            transforms.add('drop_abstract_label')
    if step5 and LEFTOVER_TAG.search(text):
        text = LEFTOVER_TAG.sub('', text)
        transforms.add('strip_double_escaped_tags')
    paras = []
    for part in text.split(BREAK):
        p = SPACES.sub(' ', part).strip(' \t\r\n\f\v')
        if p:
            paras.append(p)
    return '\n\n'.join(paras)


def _rendered(raw, kind, transforms):
    """Steps 1-3: the text with BREAK markers."""
    if kind not in KINDS:
        raise ValueError(f'unknown kind {kind!r}')
    if kind == 'text':
        # plain text: a blank line is a paragraph break, other newlines are spaces
        transforms.add('text')
        return re.sub(r'\r?\n[ \t]*\r?\n', BREAK, raw)
    root = parse_markup(raw)
    transforms.add('parse_' + kind)
    out = []
    _render(root, out, transforms, jats_titles=(kind == 'jats'))
    return ''.join(out)


def canonicalise(raw, kind, step4=True, step5=True):
    """Spec 7.2 on one fragment or document. Returns (text, sorted transforms)."""
    transforms = set()
    text = _finish(_rendered(raw, kind, transforms), transforms, step4=step4, step5=step5)
    transforms.add('whitespace')
    return text, sorted(transforms)


def variants(raw, kind):
    """The canonical text plus the same without step 4 or step 5 (the source
    pipeline may have applied them differently; containment accepts any)."""
    rendered = _rendered(raw, kind, set())
    seen = []
    for s4, s5 in ((True, True), (False, True), (True, False), (False, False)):
        t = _finish(rendered, set(), step4=s4, step5=s5)
        if t not in seen:
            seen.append(t)
    return seen


# --------------------------------------------------------------------------- OpenAlex

def rebuild_inverted_index(inv):
    """(text, None) or (None, reason). Positions must run 0..n-1, no gap or duplicate."""
    if not isinstance(inv, dict) or not inv:
        return None, 'openalex_index_empty'
    pos = {}
    for word, places in inv.items():
        if not isinstance(places, list):
            return None, 'openalex_index_malformed'
        for p in places:
            if not isinstance(p, int) or isinstance(p, bool) or p < 0:
                return None, 'openalex_index_malformed'
            if p in pos:
                return None, 'openalex_positions_duplicate'
            pos[p] = word
    n = len(pos)
    if set(pos) != set(range(n)):
        return None, 'openalex_positions_gap'
    return ' '.join(pos[i] for i in range(n)), None


# --------------------------------------------------------------------------- raw files

def _read_meta(raw_path):
    mp = pathlib.Path(str(raw_path) + '.meta.json')
    if mp.is_file():
        try:
            return json.loads(mp.read_text(encoding='utf-8'))
        except Exception:
            return None
    return None


def _decode(body, meta):
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError:
        ct = ((meta or {}).get('headers') or {}).get('content-type') or ''
        m = re.search(r'charset\s*=\s*["\']?([A-Za-z0-9._-]+)', ct, re.I)
        if m:
            try:
                return body.decode(m.group(1))
            except (LookupError, UnicodeDecodeError):
                pass
        return body.decode('utf-8', 'replace')


def _raw_format(path, body):
    ext = pathlib.Path(path).suffix.lower()
    head = body[:64].lstrip()
    if ext == '.pdf' or body.startswith(b'%PDF'):
        return 'pdf'
    if ext in ('.png', '.jpg', '.gif', '.webp', '.bin'):
        return 'binary'
    if ext == '.json' or head[:1] in (b'{', b'['):
        return 'json'
    return 'markup'


def _json_strings(obj, path='$'):
    """(path, str) for every string in a JSON value, plus joined title lists."""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _json_strings(v, f'{path}[{i}]')
        strs = [v for v in obj if isinstance(v, str)]
        if len(strs) > 1:
            yield path + '[*]', ' '.join(strs)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _json_strings(v, f'{path}.{k}')
        # Crossref: the subtitle is appended after ": " (7.5)
        t, s = obj.get('title'), obj.get('subtitle')
        t = t[0] if isinstance(t, list) and t and isinstance(t[0], str) else t
        s = s[0] if isinstance(s, list) and s and isinstance(s[0], str) else s
        if isinstance(t, str) and isinstance(s, str) and s.strip():
            yield path + '.title+subtitle', t + ': ' + s


def _inverted_indexes(obj, path='$'):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == 'abstract_inverted_index' and isinstance(v, dict):
                yield f'{path}.{k}', v
            else:
                yield from _inverted_indexes(v, f'{path}.{k}')
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _inverted_indexes(v, f'{path}[{i}]')


_PTR_TOKEN = re.compile(r'([^.\[\]/]+)|\[(\d+)\]')


def resolve_json_pointer(obj, pointer):
    """Value at a JSON path ('$.a.b[0]', 'a.b[0]', '/a/b/0'), or raises KeyError."""
    p = (pointer or '').strip()
    if not p:
        raise KeyError('empty pointer')
    if p.startswith('$'):
        p = p[1:]
    if p.startswith('/'):
        toks = [t.replace('~1', '/').replace('~0', '~') for t in p.split('/')[1:]]
    else:
        toks = []
        for m in _PTR_TOKEN.finditer(p):
            toks.append(m.group(1) if m.group(1) is not None else m.group(2))
    cur = obj
    for t in toks:
        if isinstance(cur, list):
            if not re.fullmatch(r'\d+', t):
                raise KeyError(t)
            cur = cur[int(t)]
        elif isinstance(cur, dict):
            if t in cur:
                cur = cur[t]
            elif re.fullmatch(r'\d+', t) and int(t) in cur:
                cur = cur[int(t)]
            else:
                raise KeyError(t)
        else:
            raise KeyError(t)
    return cur


def _meta_name_from_pointer(pointer):
    p = (pointer or '').strip()
    m = (re.search(r'@(?:name|property)\s*=\s*["\']([^"\']+)["\']', p)
         or re.search(r'meta\[(?:name|property)\s*=\s*["\']?([^"\'\]]+)["\']?\]', p, re.I)
         or re.match(r'^meta[:/]([A-Za-z0-9_.:-]+)$', p, re.I)
         or re.match(r'^((?:citation|dc|DC|dcterms|og|prism|twitter)[._:][A-Za-z0-9_.:-]+|description)$', p))
    return m.group(1) if m else None


def _meta_contents(root):
    """[(name, content)] of <meta name|property=... content=...>."""
    out = []
    for n in root.iter():
        if n.local == 'meta' and 'content' in n.attrs:
            name = n.attrs.get('name') or n.attrs.get('property') or n.attrs.get('itemprop') or ''
            out.append((name, n.attrs['content']))
    return out


def _jsonld(root):
    out = []
    for n in root.iter():
        if n.local == 'script' and 'ld+json' in (n.attrs.get('type') or '').lower():
            try:
                out.append(json.loads(n.itertext()))
            except Exception:
                pass
    return out


# --------------------------------------------------------------------------- candidates

class Candidates:
    """Canonical texts of one raw file under one kind: (label, text) pairs."""

    def __init__(self, raw_path, kind):
        self.raw_path = pathlib.Path(raw_path)
        self.kind = kind
        self.body = self.raw_path.read_bytes()
        self.meta = _read_meta(self.raw_path)
        self.format = _raw_format(self.raw_path, self.body)
        self.notes = []
        self._json = None
        self._root = None
        self._text = None
        self._scans = {}
        if self.format in ('json', 'markup'):
            self._text = _decode(self.body, self.meta)
        if self.format == 'json':
            try:
                self._json = json.loads(self._text)
            except Exception:
                self.format = 'markup'          # not JSON after all
        if self.format == 'markup':
            self._root = parse_markup(self._text)

    def _canon_string(self, s, kind):
        return variants(s, kind)

    def at_pointer(self, pointer, kind):
        """Canonical texts at the display pointer, or [] if it does not resolve."""
        if not pointer:
            return []
        out = []
        if self._json is not None:
            try:
                v = resolve_json_pointer(self._json, pointer)
            except (KeyError, IndexError, TypeError, ValueError):
                return []
            if isinstance(v, dict) and re.search(r'abstract_inverted_index\s*$', pointer):
                text, why = rebuild_inverted_index(v)
                if text is None:
                    self.notes.append(why)
                    return []
                return [('pointer_openalex_rebuild', t) for t in variants(text, 'text')]
            if isinstance(v, list):
                strs = [x for x in v if isinstance(x, str)]
                v = ' '.join(strs) if strs else None
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = str(v)
            if isinstance(v, str):
                out = [('pointer', t) for t in self._canon_string(v, kind)]
            return out
        if self._root is not None:
            name = _meta_name_from_pointer(pointer)
            if name:
                for n, c in _meta_contents(self._root):
                    if n.lower() == name.lower():
                        out += [('pointer', t) for t in variants(c, 'text')]
        return out

    def scan(self, kind):
        """Canonical texts of the whole raw file (computed once per kind)."""
        if kind not in self._scans:
            self._scans[kind] = self._scan(kind)
        return self._scans[kind]

    def _scan(self, kind):
        out = []
        if self._json is not None:
            for path, inv in _inverted_indexes(self._json):
                text, why = rebuild_inverted_index(inv)
                if text is None:
                    self.notes.append(why)
                else:
                    out += [('openalex_rebuild', t) for t in variants(text, 'text')]
            for path, s in _json_strings(self._json):
                out += [('scan', t) for t in self._canon_string(s, kind)]
        elif self._root is not None:
            # a markup file is always parsed; kind text then means html rules
            out += [('scan', t) for t in variants(self._text, 'html' if kind == 'text' else kind)]
            for name, c in _meta_contents(self._root):
                out += [('meta', t) for t in variants(c, 'text')]
            for obj in _jsonld(self._root):
                for path, s in _json_strings(obj):
                    out += [('jsonld', t) for t in variants(s, 'text')]
        return out


def _ws_norm(s):
    return ANY_WS.sub(' ', s).strip()


def _ws_none(s):
    return ANY_WS.sub('', s)


TIERS = (('exact', None), ('ws_normalised', _ws_norm), ('ws_insensitive', _ws_none))


def _contained(needle, cands, fn):
    """The label of the first candidate containing needle under fn, or None."""
    n = needle if fn is None else fn(needle)
    if not n:
        return None
    for label, text in cands:
        hay = text if fn is None else fn(text)
        if n in hay:
            return label
    return None


# --------------------------------------------------------------------------- fields

def _value_sha(value):
    if isinstance(value, str):
        b = value.encode('utf-8')
    else:
        b = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(b).hexdigest()


def _check_string(value, pointer, cands_by_kind, kind):
    """(True, method) or (False, None). A stricter tier under any kind wins over
    a looser tier; within a tier the given kind comes first, and the pointer
    comes before the whole-file scan."""
    if not value:
        return False, None
    order = [kind] + [k for k in KINDS if k != kind]
    for tier, fn in TIERS:
        for k in order:
            c = cands_by_kind(k)
            label = _contained(value, c.at_pointer(pointer, k), fn)
            if label is None:
                label = _contained(value, c.scan(k), fn)
            if label is not None:
                prefix = 'alt_kind:' if k != kind else ''
                return True, f'{prefix}{label}:{k}:{tier}'
    return False, None


def _all_text(c, kind):
    """Every canonical text of the file plus the decoded file itself (JSON numbers)."""
    parts = [_ws_norm(t) for _, t in c.scan(kind)]
    if c._text is not None:
        parts.append(_ws_norm(c._text))
    return '\n'.join(parts)


def check(display_path, field, raw_path, kind):
    """The containment result for one display field in one raw file."""
    if kind not in KINDS:
        raise ValueError(f'unknown kind {kind!r}; use one of {", ".join(KINDS)}')
    disp = json.loads(pathlib.Path(display_path).read_text(encoding='utf-8'))
    f = (disp.get('fields') or {}).get(field)
    if not isinstance(f, dict) or 'value' not in f:
        return {'contained': False, 'method': f'no_display_field:{field}',
                'text_sha256': None, 'raw_sha256': None}
    value = f.get('value')
    pointer = f.get('pointer') if isinstance(f.get('pointer'), str) else None
    raw_path = pathlib.Path(raw_path)
    if not raw_path.is_file():
        return {'contained': False, 'method': 'raw_missing', 'text_sha256': _value_sha(value),
                'raw_sha256': None}

    cache = {}

    def by_kind(k):
        if k not in cache:
            cache[k] = Candidates(raw_path, k)
        return cache[k]

    first = by_kind(kind)
    res = {'contained': False, 'method': None, 'text_sha256': _value_sha(value),
           'raw_sha256': hashlib.sha256(first.body).hexdigest()}
    if first.format in ('pdf', 'binary'):
        res['method'] = f'unsupported_raw:{first.format}'
        return res
    if value is None or value == '' or value == []:
        res['method'] = 'empty_display_value'
        return res

    if field == 'authors' and isinstance(value, list):
        fams = []
        for a in value:
            if isinstance(a, dict):
                fam = a.get('family') or a.get('name') or ''
            else:
                fam = str(a)
            fam = unicodedata.normalize('NFC', fam.strip())
            if fam:
                fams.append(fam)
        if not fams:
            res['method'] = 'authors:no_family_names'
            return res
        hay = unicodedata.normalize('NFC', _all_text(first, kind))
        found = sum(1 for fam in fams if _ws_norm(fam) in hay)
        res['contained'] = found == len(fams)
        res['method'] = f'authors:families_found:{found}/{len(fams)}'
    elif field == 'year':
        y = str(value).strip()
        hay = _all_text(first, kind)
        res['contained'] = bool(re.search(r'(?<!\d)' + re.escape(y) + r'(?!\d)', hay))
        res['method'] = 'year:string'
    elif field == 'doi':
        d = str(value).strip().lower()
        hay = _all_text(first, kind).lower()
        hay2 = urllib.parse.unquote(hay)
        res['contained'] = d in hay or d in hay2
        res['method'] = 'doi:casefold'
    elif isinstance(value, list):
        items = [str(v) for v in value if str(v).strip()]
        ok = 0
        for it in items:
            if _check_string(it, None, by_kind, kind)[0]:
                ok += 1
        res['contained'] = bool(items) and ok == len(items)
        res['method'] = f'list:items_found:{ok}/{len(items)}'
    else:
        if not isinstance(value, str):
            value = str(value)
        ok, method = _check_string(value, pointer, by_kind, kind)
        res['contained'] = ok
        res['method'] = method or 'not_found'
    notes = sorted(set(first.notes))
    if notes and not res['contained']:
        res['method'] = (res['method'] or '') + ';' + ','.join(notes)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description='Is the display text contained in a raw file?')
    ap.add_argument('--display', required=True, help='corpus/display/<id>.json')
    ap.add_argument('--field', required=True)
    ap.add_argument('--raw', required=True, help='raw file, e.g. corpus/verify/<id>/raw/<source>.json')
    ap.add_argument('--kind', required=True, choices=KINDS)
    a = ap.parse_args(argv)
    try:
        res = check(a.display, a.field, a.raw, a.kind)
    except Exception as e:                       # report, never print publication text
        print(json.dumps({'contained': False, 'method': f'error:{type(e).__name__}'},
                         ensure_ascii=False))
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
