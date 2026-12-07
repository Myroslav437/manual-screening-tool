"""Source S6 'publisher': the landing page a DOI resolves to (doi.org), parsed from
citation_*, dc.*, prism.* meta tags and JSON-LD (spec 5.3, 7.1, 7.2).

Also the shared page parser for the S6 sources 'repository' (the record's own URL)
and 'extra' (URLs added by P agents in corpus/extra_sources/<id>.json).

CLI:
  publisher.py --ids R1,R2 | --all          fetch doi.org/<doi> and write candidates
  publisher.py --id R --url U               fetch U as source 'extra' (identity gate in code)
  publisher.py ... --no-cache               refetch instead of using saved responses
  publisher.py ... --parse-only             rebuild candidates from saved raw files only

Pointers (see notes/S6.md):
  (//meta[@name='citation_title'])[1]/@content     meta tag value, as decoded once by html.parser
  //meta[@name='citation_author']/@content          every such tag, in page order (authors)
  (//script[@type='application/ld+json'])[1]#$.x   JSON value inside the Nth JSON-LD script
  sidecar:final_url                                 the final URL in the .meta.json sidecar
Meta values are canonicalised with kind 'text' (html.parser already decoded the entities
once); JSON-LD strings with kind 'html'.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import json
import os
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

import httpraw
import textcanon
import compare

SOURCE = 'publisher'
ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
ACCEPT_HTML = 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8'
WORKERS = 6

# Sources whose candidates may give the reference first author for the identity gate,
# in this order. S6's own sources are never a reference for themselves.
REFERENCE_SOURCES = ('crossref', 'datacite', 'europepmc', 'openalex', 'semanticscholar',
                     'arxiv', 'zenodo')


# --------------------------------------------------------------------------- paths

def corpus_dir():
    d = os.environ.get('SOTA_CORPUS_DIR')
    if d:
        p = pathlib.Path(d)
        return p if p.is_absolute() else (ROOT / p)
    return ROOT / 'corpus'


def raw_dir(record_id):
    return corpus_dir() / 'raw' / record_id


def candidates_path(record_id, source):
    return corpus_dir() / 'candidates' / record_id / f'{source}.json'


def rel(path):
    """raw_path for candidates: relative to sota_screening/ when inside it."""
    return httpraw.relpath(path)


def load_records():
    p = corpus_dir() / 'records_input.json'
    if not p.is_file():
        p = ROOT / 'corpus' / 'records_input.json'
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def select_records(records, ids=None, all_=False):
    if all_:
        return list(records)
    want = [i.strip() for i in (ids or '').split(',') if i.strip()]
    by = {r['record_id']: r for r in records}
    missing = [i for i in want if i not in by]
    if missing:
        raise SystemExit(json.dumps({'error': 'unknown ids', 'ids': missing}))
    return [by[i] for i in want]


def raw_files(record_id, source, base=None):
    """[(body_path, meta)] of saved responses of source for record_id, in file order."""
    d = pathlib.Path(base) if base else raw_dir(record_id)
    rx = re.compile(r'^' + re.escape(source) + r'(?:_(\d+))?\.([A-Za-z0-9]+)\.meta\.json$')
    out = []
    if not d.is_dir():
        return out
    for mp in d.iterdir():
        m = rx.match(mp.name)
        if not m:
            continue
        try:
            with open(mp, encoding='utf-8') as f:
                meta = json.load(f)
        except Exception:
            continue
        n = int(m.group(1)) if m.group(1) else 1
        out.append((n, mp.with_name(mp.name[:-len('.meta.json')]), meta))
    out.sort(key=lambda t: t[0])
    return [(bp, meta) for _, bp, meta in out]


def read_meta(raw_path):
    mp = pathlib.Path(str(raw_path) + '.meta.json')
    with open(mp, encoding='utf-8') as f:
        return json.load(f)


def abs_path(raw_path):
    p = pathlib.Path(raw_path)
    return p if p.is_absolute() else ROOT / p


# --------------------------------------------------------------------------- URLs

def doi_url(doi):
    d = compare.normalise_doi(doi)
    return 'https://doi.org/' + urllib.parse.quote(d, safe="/:;()._-,~[]")


def is_scopus(url):
    return httpraw.is_forbidden(url)


def norm_url(url):
    """Comparison form of a URL: no scheme, lower-case host, no trailing slash."""
    s = urllib.parse.urlsplit((url or '').strip())
    path = urllib.parse.unquote(s.path).rstrip('/')
    return ((s.hostname or '').lower().removeprefix('www.'), path, s.query)


def is_doi_url(url):
    h = httpraw.host_of(url or '')
    return h in ('doi.org', 'dx.doi.org', 'www.doi.org')


def doi_of_url(url):
    if not is_doi_url(url):
        return ''
    return compare.normalise_doi(urllib.parse.unquote(urllib.parse.urlsplit(url).path.lstrip('/')))


# --------------------------------------------------------------------------- HTML

class PageParser(HTMLParser):
    """Collects <meta> tags, JSON-LD scripts and the <title> of an HTML page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.metas = []          # [(attr, key, content)] in page order; attr is 'name' or 'property'
        self.jsonld = []         # raw text of each application/ld+json script
        self.title = None
        self._in_ld = False
        self._ld_buf = []
        self._in_title = False
        self._t_buf = []

    def metas_named(self, key):
        return [c for _, n, c in self.metas if n.strip().lower() == key]

    def handle_starttag(self, tag, attrs):
        a = {}
        for k, v in attrs:
            if k not in a:
                a[k] = v
        if tag == 'meta':
            content = a.get('content')
            if content is None:
                return
            for attr in ('name', 'property'):
                if a.get(attr):
                    self.metas.append((attr, a[attr], content))
                    break
        elif tag == 'script' and (a.get('type') or '').strip().lower() == 'application/ld+json':
            self._in_ld = True
            self._ld_buf = []
        elif tag == 'title' and self.title is None:
            self._in_title = True
            self._t_buf = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == 'script' and self._in_ld:
            self._in_ld = False
            self.jsonld.append(''.join(self._ld_buf))
        elif tag == 'title' and self._in_title:
            self._in_title = False
            self.title = ''.join(self._t_buf)

    def handle_data(self, data):
        if self._in_ld:
            self._ld_buf.append(data)
        elif self._in_title:
            self._t_buf.append(data)


_CHARSET_META_RE = re.compile(rb'<meta[^>]+charset\s*=\s*["\']?\s*([A-Za-z0-9_.:-]+)', re.I)


def decode_html(body, content_type):
    """Decode an HTML body: header charset, else <meta charset>, else UTF-8 (BOM aware)."""
    cs = None
    m = re.search(r'charset\s*=\s*["\']?([A-Za-z0-9_.:-]+)', content_type or '', re.I)
    if m:
        cs = m.group(1)
    if not cs:
        m = _CHARSET_META_RE.search(body[:4096])
        if m:
            cs = m.group(1).decode('ascii', 'replace')
    if body.startswith(b'\xef\xbb\xbf'):
        cs, body = 'utf-8', body[3:]
    try:
        return body.decode(cs or 'utf-8', 'replace')
    except LookupError:
        return body.decode('utf-8', 'replace')


def parse_html_page(text):
    p = PageParser()
    try:
        p.feed(text)
        p.close()
    except Exception:
        pass
    p.raw = text
    return p


CHALLENGE_TITLE_RE = re.compile(r'^\s*(client challenge|just a moment|attention required|'
                                r'please verify you are a human|are you a robot|bot verification|'
                                r"making sure you(?:'|’)?re not a bot)", re.I)


def is_challenge(page):
    return bool(page.title and CHALLENGE_TITLE_RE.match(page.title)) and not page.metas_named('citation_title')


# A 2xx block page that names itself as such in its body text (e.g. open.library.ubc.ca:
# "Your request was blocked because our system detected unusual activity").
BLOCK_TEXT_RE = re.compile(r'your request (?:was|has been) blocked', re.I)
BLOCK_PAGE_MAX_BYTES = 20000


def is_block_page(page, body_len):
    if body_len > BLOCK_PAGE_MAX_BYTES or page.metas_named('citation_title'):
        return False
    return bool(BLOCK_TEXT_RE.search(_visible_text(page.raw or '')))


def _visible_text(raw):
    """Text content of an HTML page outside script/style (for block-page phrases only)."""
    out = []

    class _T(HTMLParser):
        skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ('script', 'style'):
                self.skip += 1

        def handle_endtag(self, tag):
            if tag in ('script', 'style') and self.skip:
                self.skip -= 1

        def handle_data(self, data):
            if not self.skip:
                out.append(data)
    try:
        t = _T(convert_charrefs=True)
        t.feed(raw)
        t.close()
    except Exception:
        pass
    return re.sub(r'\s+', ' ', ' '.join(out))


# HTTP statuses that refuse an automated client without a 7.1 challenge marker; the raw
# sidecar (httpraw, F3) says ERROR, the S6 candidate says BLOCKED (never worked around, R5).
REFUSAL_STATUSES = (403, 418)


def blocked_reason(meta, page=None, body_len=0):
    """Why an S6 response counts as BLOCKED although its sidecar does not say so, or None."""
    cls = meta.get('classification')
    if cls == 'ERROR' and meta.get('http_status') in REFUSAL_STATUSES:
        return 'http_%d' % meta['http_status']
    if cls == 'OK' and page is not None:
        if is_challenge(page):
            return 'challenge_page'
        if is_block_page(page, body_len):
            return 'block_page'
    return None


# --------------------------------------------------------------------------- field extraction

# Meta names per field, most preferred first. Matching is case-insensitive; the pointer
# records the name exactly as it appears in the page.
TITLE_KEYS = ('citation_title', 'dc.title', 'prism.title')
ABSTRACT_KEYS = ('citation_abstract', 'dc.description', 'dcterms.abstract', 'dc.description.abstract',
                 'prism.description')
AUTHOR_KEYS = ('citation_author', 'dc.creator')
DATE_KEYS = ('citation_publication_date', 'citation_date', 'citation_cover_date',
             'citation_online_date', 'citation_year', 'dc.date', 'dc.date.issued',
             'prism.publicationdate', 'prism.coverdate')
VENUE_KEYS = ('citation_journal_title', 'citation_conference_title', 'citation_inbook_title',
              'citation_book_title', 'prism.publicationname', 'citation_series_title')
ISSN_KEYS = ('citation_issn', 'prism.issn', 'prism.eissn', 'citation_eissn')
DOI_KEYS = ('citation_doi', 'dc.identifier', 'prism.doi', 'dc.identifier.doi')
PDF_KEYS = ('citation_pdf_url',)
ARXIV_KEYS = ('citation_arxiv_id',)
PMID_KEYS = ('citation_pmid',)

TRUNCATED_RE = re.compile(r'(\.\.\.|…)\s*$')
_DOI_IN_RE = re.compile(r'10\.\d{4,9}/\S+')
_YEAR_RE = re.compile(r'(?<!\d)(1[89]\d\d|20\d\d)(?!\d)')
_ISSN_RE = re.compile(r'^\s*(\d{4})-?(\d{3}[\dXx])\s*$')
_ARXIV_ID_RE = re.compile(r'^(?:arXiv:)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)$', re.I)


def _metas(page, key):
    """[(index_among_same_name, exact_name, attr, content)] for a meta name, case-insensitive."""
    out = []
    counts = {}
    for attr, name, content in page.metas:
        if name.strip().lower() == key:
            k = (attr, name)
            counts[k] = counts.get(k, 0) + 1
            out.append((counts[k], name, attr, content))
    return out


def _ptr(attr, name, idx=None):
    base = f"//meta[@{attr}='{name}']"
    if idx is None:
        return base + '/@content'
    return f'({base})[{idx}]/@content'


def _first_meta(page, keys):
    """(value, pointer, key) of the first non-empty meta among keys."""
    for key in keys:
        for idx, name, attr, content in _metas(page, key):
            if content and content.strip():
                return content, _ptr(attr, name, idx), key
    return None, None, None


def _canon_text(raw, kind='text'):
    text, transforms = textcanon.canonicalise(raw, kind)
    return text, transforms


def _ok_text(text):
    return bool(text) and '�' not in text


def _jsonld_items(page):
    """[(script_index (1-based), json_path, obj)] for every JSON-LD object (top level,
    list members and @graph members)."""
    out = []
    for i, raw in enumerate(page.jsonld, 1):
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = [('$', data)]
        while stack:
            path, obj = stack.pop(0)
            if isinstance(obj, list):
                for j, o in enumerate(obj):
                    stack.append((f'{path}[{j}]', o))
            elif isinstance(obj, dict):
                out.append((i, path, obj))
                if isinstance(obj.get('@graph'), list):
                    for j, o in enumerate(obj['@graph']):
                        stack.append((f"{path}['@graph'][{j}]", o))
    return out


_ARTICLE_TYPES = {'scholarlyarticle', 'article', 'techarticle', 'report', 'chapter',
                  'publicationissue', 'creativework', 'dataset', 'thesis', 'book'}


def _ld_type(obj):
    t = obj.get('@type')
    ts = t if isinstance(t, list) else [t]
    return {re.split(r'[/#]', str(x).rstrip('/'))[-1].lower() for x in ts if x}


def _jsonld_article(page):
    for i, path, obj in _jsonld_items(page):
        if _ld_type(obj) & _ARTICLE_TYPES:
            return i, path, obj
    return None


def _ld_ptr(i, path, key):
    return f"(//script[@type='application/ld+json'])[{i}]#{path}.{key}"


def split_author(name):
    """{family, given} from 'Family, Given'. A name without a comma is ambiguous
    ('Given Family' or a multi-word family name) and is not split: returns None."""
    s = (name or '').strip()
    if ',' not in s:
        return None
    fam, given = s.split(',', 1)
    fam, given = fam.strip(), given.strip()
    if not fam:
        return None
    return {'family': fam, 'given': given}


def _year_of(s):
    m = _YEAR_RE.search(s or '')
    return int(m.group(1)) if m else None


def _issn_norm(s):
    m = _ISSN_RE.match(s or '')
    return f'{m.group(1)}-{m.group(2).upper()}' if m else None


BODY_ABSTRACT_IDS = ('abstract', 'Abs1-content')
MIN_DESCRIPTION_LEN = 200
_VOID = frozenset({'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
                   'param', 'source', 'track', 'wbr'})


class _InnerById(HTMLParser):
    def __init__(self, el_id):
        super().__init__(convert_charrefs=True)
        self.el_id = el_id
        self.start = None     # (line, col) just after the element's start tag
        self.end = None       # (line, col) of the element's end tag
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        if self.end is not None:
            return
        if self.start is None:
            if dict(attrs).get('id') == self.el_id and tag not in _VOID:
                line, col = self.getpos()
                txt = self.get_starttag_text() or ''
                nl = txt.count('\n')
                self.start = (line + nl, (len(txt) - txt.rfind('\n') - 1) if nl else col + len(txt))
                self.depth = 1
        elif tag not in _VOID:
            self.depth += 1

    def handle_endtag(self, tag):
        if self.start is None or self.end is not None or tag in _VOID:
            return
        self.depth -= 1
        if self.depth == 0:
            self.end = self.getpos()


class _ElementTree(HTMLParser):
    """Elements of an HTML page with their raw inner-HTML offsets (no text decoding is
    used for the values; the inner HTML goes to textcanon as kind 'html')."""

    def __init__(self, raw):
        super().__init__(convert_charrefs=True)
        self.raw = raw
        self._starts = [0]
        for i, ch in enumerate(raw):
            if ch == '\n':
                self._starts.append(i + 1)
        self.els = []          # dicts: tag, attrs, parent, start, end, text
        self._stack = []

    def _off(self, pos):
        return self._starts[pos[0] - 1] + pos[1]

    def handle_starttag(self, tag, attrs):
        a = {}
        for k, v in attrs:
            if k not in a:
                a[k] = v if v is not None else ''
        start = self._off(self.getpos()) + len(self.get_starttag_text() or '')
        el = {'tag': tag, 'attrs': a, 'parent': self._stack[-1] if self._stack else None,
              'start': start, 'end': None, 'text': []}
        self.els.append(el)
        if tag not in _VOID:
            self._stack.append(len(self.els) - 1)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID and self._stack and self.els[self._stack[-1]]['tag'] == tag:
            i = self._stack.pop()
            self.els[i]['end'] = self.els[i]['start']

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        for k in range(len(self._stack) - 1, -1, -1):
            if self.els[self._stack[k]]['tag'] == tag:
                end = self._off(self.getpos())
                for i in self._stack[k:]:
                    if self.els[i]['end'] is None:
                        self.els[i]['end'] = end
                del self._stack[k:]
                return

    def handle_data(self, data):
        if self._stack:
            self.els[self._stack[-1]]['text'].append(data)

    def classes(self, i):
        return (self.els[i]['attrs'].get('class') or '').split()

    def ancestors(self, i):
        p = self.els[i]['parent']
        while p is not None:
            yield p
            p = self.els[p]['parent']

    def inner(self, i):
        el = self.els[i]
        if el['end'] is None:
            return None
        return self.raw[el['start']:el['end']]

    def all_text(self, i):
        """Decoded text of element i and its descendants, in page order."""
        kids = {}
        for j, e in enumerate(self.els):
            if e['parent'] is not None:
                kids.setdefault(e['parent'], []).append(j)
        out = []

        def walk(k):
            out.extend(self.els[k]['text'])
            for c in kids.get(k, []):
                walk(c)
        walk(i)
        return ' '.join(' '.join(out).split())


def element_tree(raw):
    t = _ElementTree(raw)
    try:
        t.feed(raw)
        t.close()
    except Exception:
        return None
    return t


def _class_ptr_ok(cls):
    return "'" not in cls and ']' not in cls and '[' not in cls


def pure_abstract(tree):
    """Pure portal pages (Elsevier Pure, e.g. cris.*, scholar.*, research portals): the
    abstract is div.textblock directly inside the div whose class has
    'rendering_abstractportal'. Returns (inner_html, pointer) when exactly one such
    element exists; the pointer names the exact class attribute values."""
    hits = []
    for i, el in enumerate(tree.els):
        if el['tag'] != 'div' or 'textblock' not in tree.classes(i):
            continue
        p = el['parent']
        if p is None or tree.els[p]['tag'] != 'div' or not any(
                c.endswith('rendering_abstractportal') or c == 'rendering_abstractportal'
                for c in tree.classes(p)):
            continue
        hits.append((i, p))
    if len(hits) != 1:
        return None
    i, p = hits[0]
    oc, ic = tree.els[p]['attrs'].get('class') or '', tree.els[i]['attrs'].get('class') or ''
    if not (_class_ptr_ok(oc) and _class_ptr_ok(ic)):
        return None
    # the pointer must select this element only
    same = [j for j, e in enumerate(tree.els) if e['tag'] == 'div' and (e['attrs'].get('class') or '') == ic
            and e['parent'] is not None and tree.els[e['parent']]['tag'] == 'div'
            and (tree.els[e['parent']]['attrs'].get('class') or '') == oc]
    if same != [i]:
        return None
    inner = tree.inner(i)
    if inner is None:
        return None
    return inner, f"//div[@class='{oc}']/div[@class='{ic}']"


def pure_first_person(tree):
    """Text of the first <li> of the first <ul> whose class has 'persons' (Pure author
    list). Only used as the raw first-author string for the identity gate."""
    for i, el in enumerate(tree.els):
        if el['tag'] == 'ul' and 'persons' in tree.classes(i):
            for j in range(i + 1, len(tree.els)):
                if tree.els[j]['tag'] == 'li' and tree.els[j]['parent'] == i:
                    return tree.all_text(j)
            return ''
    return ''


def pure_details_year(tree):
    """(year, pointer) from the first span.date inside table.properties (Pure details
    table, e.g. 'Date of Award'), when that table is unique on the page."""
    tables = [i for i, e in enumerate(tree.els)
              if e['tag'] == 'table' and (e['attrs'].get('class') or '') == 'properties']
    if len(tables) != 1:
        return None
    t = tables[0]
    for j, e in enumerate(tree.els):
        if e['tag'] == 'span' and (e['attrs'].get('class') or '') == 'date' and t in tree.ancestors(j):
            y = _year_of(''.join(e['text']))
            if y:
                return y, "//table[@class='properties']//span[@class='date']/text()"
            return None
    return None


def element_inner_html(raw, el_id):
    """The raw inner HTML of the first non-void element with id el_id, or None."""
    if f'id="{el_id}"' not in raw and f"id='{el_id}'" not in raw and f'id={el_id}' not in raw:
        return None
    p = _InnerById(el_id)
    try:
        p.feed(raw)
        p.close()
    except Exception:
        return None
    if p.start is None or p.end is None:
        return None
    starts = [0]
    for i, ch in enumerate(raw):
        if ch == '\n':
            starts.append(i + 1)

    def off(pos):
        return starts[pos[0] - 1] + pos[1]
    return raw[off(p.start):off(p.end)]


def extract_fields(page, final_url):
    """Candidate fields from a parsed HTML page (no identity decision here)."""
    fields = {}

    v, ptr, _ = _first_meta(page, TITLE_KEYS)
    if v is not None:
        text, tr = _canon_text(v)
        if _ok_text(text):
            fields['title'] = {'value': text, 'pointer': ptr, 'transforms': tr}

    # abstract: meta tags first, then a JSON-LD article; truncated values are skipped
    for key in ABSTRACT_KEYS:
        done = False
        for idx, name, attr, content in _metas(page, key):
            if not (content and content.strip()):
                continue
            text, tr = _canon_text(content)
            if _ok_text(text) and not TRUNCATED_RE.search(text):
                fields['abstract'] = {'value': text, 'pointer': _ptr(attr, name, idx), 'transforms': tr}
                done = True
                break
        if done:
            break
    ld = _jsonld_article(page)
    if 'abstract' not in fields and ld:
        i, path, obj = ld
        for key in ('abstract', 'description'):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                text, tr = _canon_text(val, 'html')
                if _ok_text(text) and not TRUNCATED_RE.search(text):
                    fields['abstract'] = {'value': text, 'pointer': _ld_ptr(i, path, key), 'transforms': tr}
                    break
    if 'abstract' not in fields and getattr(page, 'raw', None):
        # a body element with a known abstract id (e.g. PMLR div#abstract)
        for el_id in BODY_ABSTRACT_IDS:
            inner = element_inner_html(page.raw, el_id)
            if inner is None or not inner.strip():
                continue
            text, tr = _canon_text(inner, 'html')
            if _ok_text(text) and len(text) >= MIN_DESCRIPTION_LEN and not TRUNCATED_RE.search(text):
                fields['abstract'] = {'value': text, 'pointer': f"//*[@id='{el_id}']", 'transforms': tr}
                break
    if 'abstract' not in fields and getattr(page, 'raw', None) and 'rendering_abstractportal' in page.raw:
        # a Pure portal page: div.rendering_abstractportal > div.textblock
        tree = element_tree(page.raw)
        got = pure_abstract(tree) if tree else None
        if got:
            text, tr = _canon_text(got[0], 'html')
            if _ok_text(text) and not TRUNCATED_RE.search(text):
                fields['abstract'] = {'value': text, 'pointer': got[1], 'transforms': tr}
    if 'abstract' not in fields:
        # last resort: the plain 'description' meta, when it is long and not cut off
        for idx, name, attr, content in _metas(page, 'description'):
            text, tr = _canon_text(content or '')
            if _ok_text(text) and len(text) >= MIN_DESCRIPTION_LEN and not TRUNCATED_RE.search(text):
                fields['abstract'] = {'value': text, 'pointer': _ptr(attr, name, idx), 'transforms': tr}
            break
    if 'title' not in fields and ld:
        i, path, obj = ld
        for key in ('headline', 'name'):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                text, tr = _canon_text(val, 'html')
                if _ok_text(text):
                    fields['title'] = {'value': text, 'pointer': _ld_ptr(i, path, key), 'transforms': tr}
                    break

    # authors: only 'Family, Given' forms (all tags of the first key that has any),
    # else JSON-LD authors with familyName
    for key in AUTHOR_KEYS:
        tags = _metas(page, key)
        if not tags:
            continue
        names, trs = [], set()
        for _, _, _, c in tags:
            if c and c.strip():
                t, tr = _canon_text(c)
                trs.update(tr)
                names.append(split_author(t))
        if names and all(names) and all(_ok_text(n['family']) and '�' not in n['given'] for n in names):
            _, name, attr, _ = tags[0]
            fields['authors'] = {'value': names, 'pointer': f"//meta[@{attr}='{name}']/@content",
                                 'transforms': [t for t in textcanon.TRANSFORM_NAMES if t in trs]
                                 + ['split_family_given_at_comma']}
        break
    if 'authors' not in fields and ld:
        i, path, obj = ld
        au = obj.get('author')
        au = au if isinstance(au, list) else [au] if isinstance(au, dict) else []
        names, trs = [], set()
        for a in au:
            if not (isinstance(a, dict) and isinstance(a.get('familyName'), str) and a['familyName'].strip()):
                names = []
                break
            fam, tr1 = _canon_text(a['familyName'], 'html')
            giv, tr2 = _canon_text(a.get('givenName') if isinstance(a.get('givenName'), str) else '', 'html')
            trs.update(tr1, tr2)
            names.append({'family': fam, 'given': giv})
        if names and all(_ok_text(n['family']) and '�' not in n['given'] for n in names):
            fields['authors'] = {'value': names,
                                 'pointer': _ld_ptr(i, path, 'author') + '[*].familyName,givenName',
                                 'transforms': [t for t in textcanon.TRANSFORM_NAMES if t in trs]}

    v, ptr, _ = _first_meta(page, DATE_KEYS)
    if v is not None and _year_of(v):
        fields['year'] = {'value': _year_of(v), 'pointer': ptr, 'transforms': ['year_from_date']}
    elif ld and isinstance(ld[2].get('datePublished'), str) and _year_of(ld[2]['datePublished']):
        fields['year'] = {'value': _year_of(ld[2]['datePublished']),
                          'pointer': _ld_ptr(ld[0], ld[1], 'datePublished'), 'transforms': ['year_from_date']}

    v, ptr, _ = _first_meta(page, VENUE_KEYS)
    if v is not None:
        text, tr = _canon_text(v)
        if _ok_text(text):
            fields['venue'] = {'value': text, 'pointer': ptr, 'transforms': tr}

    issns, ptrs = [], []
    for key in ISSN_KEYS:
        for idx, name, attr, content in _metas(page, key):
            n = _issn_norm(content)
            if n and n not in issns:
                issns.append(n)
                ptrs.append(_ptr(attr, name, idx))
    if issns:
        fields['issn'] = {'value': issns, 'pointer': ' | '.join(ptrs), 'transforms': ['issn_normalised']}

    for key in DOI_KEYS:
        found = False
        for idx, name, attr, content in _metas(page, key):
            m = _DOI_IN_RE.search(content or '')
            if m:
                fields['doi'] = {'value': compare.normalise_doi(m.group(0)), 'pointer': _ptr(attr, name, idx),
                                 'transforms': ['doi_normalised']}
                found = True
                break
        if found:
            break

    v, ptr, _ = _first_meta(page, ARXIV_KEYS)
    if v is not None:
        m = _ARXIV_ID_RE.match(v.strip())
        if m:
            fields['arxiv_id'] = {'value': m.group(1), 'pointer': ptr, 'transforms': []}

    v, ptr, _ = _first_meta(page, PMID_KEYS)
    if v is not None and v.strip().isdigit():
        fields['pmid'] = {'value': v.strip(), 'pointer': ptr, 'transforms': []}

    pdfs = []
    for idx, name, attr, content in _metas(page, 'citation_pdf_url'):
        u = urllib.parse.urljoin(final_url or '', (content or '').strip())
        if u.startswith(('http://', 'https://')) and u not in pdfs:
            pdfs.append((u, _ptr(attr, name, idx)))
    return fields, pdfs


# --------------------------------------------------------------------------- PDF

def pdf_first_page(path):
    """(text of page 1, metadata dict) via PyMuPDF; (None, {}) if it cannot be read."""
    try:
        import pymupdf as fitz
    except Exception:
        try:
            import fitz
        except Exception:
            return None, {}
    try:
        doc = fitz.open(str(path))
        try:
            if doc.page_count < 1:
                return None, {}
            return doc[0].get_text('text'), dict(doc.metadata or {})
        finally:
            doc.close()
    except Exception:
        return None, {}


_PDF_DATE_RE = re.compile(r'^\s*(?:D:)?((?:1[89]|20)\d\d)')


def pdf_date_year(s):
    """Year of a PDF date string ('D:20241008044606Z', 'D:2024...', '2024-10-08'): the
    first four digits; the digits that follow (month, day, time) are part of the format."""
    s = s or ''
    m = _PDF_DATE_RE.match(s)
    if m:
        return int(m.group(1))
    return _year_of(s)


def pdf_identity(path, record, ref):
    """Identity gate (7.1) for a PDF: the best window of 1-4 consecutive lines of page 1
    is >= 0.95 similar to the record title, the reference first-author family name is a
    word of page 1, and a year within +-1 of the record year is on page 1 or in the
    PDF metadata dates."""
    text, md = pdf_first_page(path)
    info = {'title_similarity': 0.0, 'title_ok': False, 'first_author_ok': False, 'year_ok': False}
    if not text:
        info['reason'] = 'pdf_unreadable'
        return False, info
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:60]
    best = 0.0
    title = record['file_fields'].get('title') or ''
    for i in range(len(lines)):
        for k in range(1, 5):
            if i + k > len(lines):
                break
            best = max(best, compare.title_similarity(' '.join(lines[i:i + k]), title))
    info['title_similarity'] = round(best, 4)
    info['title_ok'] = best >= 0.95
    fam = compare.family_key(ref.get('first_family') or '')
    # letter-only words, so an affiliation mark ('Name1', 'Name*') does not stick to the name
    words = {compare.family_key(w) for w in re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", text)}
    page_key = compare.family_key(text)
    info['first_author_ok'] = bool(fam) and (fam in words or (len(fam) >= 6 and fam in page_key))
    yr = _year_of(str(record['file_fields'].get('year') or ''))
    years = {int(y) for y in _YEAR_RE.findall(text)}
    for k in ('creationDate', 'modDate'):
        y = pdf_date_year(md.get(k))
        if y:
            years.add(y)
    info['year_ok'] = yr is not None and any(abs(y - yr) <= 1 for y in years)
    return info['title_ok'] and info['first_author_ok'] and info['year_ok'], info


# --------------------------------------------------------------------------- identity

def reference(record, skip_sources=('publisher', 'repository', 'extra'), cand_dir=None):
    """Reference identity for the gate: the record's file title and year, and the first
    author family name from the first other source (REFERENCE_SOURCES order) whose
    candidate is DOI- or arXiv-matched and has authors. A record may carry 'reference'
    (tests) to override."""
    if record.get('reference'):
        return dict(record['reference'])
    ff = record.get('file_fields') or {}
    ref = {'title': ff.get('title') or '', 'year': _year_of(str(ff.get('year') or '')),
           'first_family': '', 'first_family_source': None}
    base = pathlib.Path(cand_dir) if cand_dir else corpus_dir() / 'candidates' / record['record_id']
    for src in REFERENCE_SOURCES + ('publisher',):
        if src in skip_sources:
            continue
        p = base / f'{src}.json'
        if not p.is_file():
            continue
        try:
            with open(p, encoding='utf-8') as f:
                c = json.load(f)
        except Exception:
            continue
        ident = c.get('identity') or {}
        if ident.get('matched_by') not in ('doi', 'arxiv', 'title_search', 'url') or ident.get('rejected'):
            continue
        au = (((c.get('fields') or {}).get('authors') or {}).get('value')) or []
        if au and isinstance(au[0], dict) and au[0].get('family'):
            ref['first_family'] = au[0]['family']
            ref['first_family_source'] = src
            if all(isinstance(a, dict) and isinstance(a.get('family'), str) and a['family'].strip()
                   for a in au):
                ref['families'] = [a['family'] for a in au]
            break
    return ref


def split_by_reference(names, families):
    """[{family, given}] for unsplit 'Given Family' page names, when there are as many
    names as reference family names and, for each i, the last k words of names[i]
    (k = words in families[i]) equal families[i] by comparison key. The family and
    given parts are the page's own words; else None."""
    if not names or not families or len(names) != len(families):
        return None
    out = []
    for name, fam in zip(names, families):
        if ',' in name:
            return None
        words = name.split(' ')
        k = len((fam or '').split())
        if k == 0 or len(words) <= k or any(not w for w in words):
            return None
        tail = ' '.join(words[-k:])
        if compare.family_key(tail) != compare.family_key(fam):
            return None
        out.append({'family': tail, 'given': ' '.join(words[:-k])})
    return out


def _authors_by_reference(page, ref):
    """Authors field from 'Given Family' citation_author / dc.creator tags, split with the
    reference family names (repository and extra pages only)."""
    fams = (ref or {}).get('families')
    if not fams:
        return None
    for key in AUTHOR_KEYS:
        tags = _metas(page, key)
        if not tags:
            continue
        names, trs = [], set()
        for _, _, _, c in tags:
            if not (c and c.strip()):
                return None
            t, tr = _canon_text(c)
            if not _ok_text(t):
                return None
            trs.update(tr)
            names.append(t)
        split = split_by_reference(names, fams)
        if not split:
            return None
        _, name, attr, _ = tags[0]
        return {'value': split, 'pointer': f"//meta[@{attr}='{name}']/@content",
                'transforms': [t for t in textcanon.TRANSFORM_NAMES if t in trs]
                + ['split_given_family_by_reference']}
    return None


def gate(fields, ref):
    """compare.identity_gate on a parsed page against the reference."""
    cand = {'title': (fields.get('title') or {}).get('value') or '',
            'authors': (fields.get('authors') or {}).get('value') or [],
            'year': (fields.get('year') or {}).get('value')}
    if not cand['authors']:
        # no 'Family, Given' authors on the page: try the raw first author tag as a
        # whole-word match against the reference family name
        cand['first_family'] = (fields.get('_first_author_raw') or '')
    return compare.identity_gate(cand, {'title': ref.get('title') or '',
                                        'first_family': ref.get('first_family') or '',
                                        'year': ref.get('year')})


def _first_author_raw(page, tree=None):
    for key in AUTHOR_KEYS:
        tags = _metas(page, key)
        if tags:
            return (tags[0][3] or '').strip()
    if tree is not None:
        return pure_first_person(tree)
    return ''


def _family_from_raw(raw, ref_family):
    """For an unsplit 'Given Family' author string: ref_family when it equals the last
    one, two or three words of raw (comparison keys), else ''."""
    words = (raw or '').split()
    rk = compare.family_key(ref_family or '')
    if not rk:
        return ''
    for k in (1, 2, 3):
        if len(words) >= k and compare.family_key(' '.join(words[-k:])) == rk:
            return ref_family
    return ''


def _record_url_rule(source, ok, info, ref):
    """The record's own URL (source 'repository') is not a title search or an extra URL,
    so the 7.1 gate's author check applies only when a reference first author exists;
    title >= 0.95 and year +-1 are always required. 'extra' always needs the full gate."""
    if ok or source != 'repository' or (ref.get('first_family') or '').strip():
        return ok, info
    info = dict(info)
    info['first_author_ok'] = None
    info['author_check'] = 'no_reference_author'
    return bool(info.get('title_ok') and info.get('year_ok')), info


# --------------------------------------------------------------------------- parse

def _empty(record, source, raw_path, meta, matched_by):
    return {
        'record_id': record['record_id'],
        'source': source,
        'raw_path': rel(raw_path) if raw_path else None,
        'raw_sha256': (meta or {}).get('sha256'),
        'classification': (meta or {}).get('classification'),
        'identity': {'matched_by': matched_by, 'title_similarity': None},
        'fields': {},
    }


def _mark_blocked(out, why):
    """Candidate classification BLOCKED for a refusal the sidecar does not call BLOCKED;
    the sidecar's own value stays in raw_classification."""
    if out.get('classification') != 'BLOCKED':
        out['raw_classification'] = out.get('classification')
        out['classification'] = 'BLOCKED'
    out['blocked_reason'] = why


def _extra_page_fields(page, tree, fields):
    """Fallbacks for repository and extra pages (never publisher pages): the og:title
    meta as title, and the year of a Pure details table (span.date)."""
    if 'title' not in fields:
        for idx, name, attr, content in _metas(page, 'og:title'):
            if content and content.strip():
                text, tr = _canon_text(content)
                if _ok_text(text):
                    fields['title'] = {'value': text, 'pointer': _ptr(attr, name, idx), 'transforms': tr}
            break
    if 'year' not in fields and tree is not None:
        got = pure_details_year(tree)
        if got:
            fields['year'] = {'value': got[0], 'pointer': got[1], 'transforms': ['year_from_date']}


def parse(raw_path, record, source=SOURCE, matched_by=None, ref=None):
    """Candidates dict (5.2) from one saved response of an S6 source.

    publisher: identity by DOI (the page's DOI equals the record's DOI, or the page has no
    DOI and its title is >= 0.95 similar to the record's title).
    repository: as publisher, else the 7.1 identity gate.
    extra: the 7.1 identity gate, always.
    """
    raw_path = abs_path(raw_path)
    meta = read_meta(raw_path)
    if matched_by is None:
        matched_by = 'doi' if source == 'publisher' else 'url'
    out = _empty(record, source, raw_path, meta, matched_by)
    cls = meta.get('classification')
    final_url = meta.get('final_url') or meta.get('url')
    if blocked_reason(meta):
        _mark_blocked(out, blocked_reason(meta))
        cls = 'BLOCKED'
    if cls in ('OK', 'BLOCKED') and final_url:
        out['fields']['landing_url'] = {'value': final_url, 'pointer': 'sidecar:final_url', 'transforms': []}
    if cls != 'OK':
        if cls != 'BLOCKED':
            out['fields'] = {}
        return out

    body = raw_path.read_bytes()
    rec_doi = compare.normalise_doi(record['file_fields'].get('doi') or '')
    rec_title = record['file_fields'].get('title') or ''

    if raw_path.suffix.lower() == '.pdf' or body.startswith(b'%PDF'):
        if source == 'publisher':
            # a DOI that resolves straight to a PDF: the PDF is the version of record
            out['identity']['title_similarity'] = None
            out['fields']['oa_pdf_urls'] = {'value': [final_url], 'pointer': 'sidecar:final_url',
                                            'transforms': []}
            out['fields'].pop('landing_url', None)
            return out
        ref = ref or reference(record)
        ok, info = pdf_identity(raw_path, record, ref)
        ok, info = _record_url_rule(source, ok, info, ref)
        out['identity'].update(title_similarity=info['title_similarity'], gate=info,
                               reference_author_source=ref.get('first_family_source'))
        if not ok:
            out['identity']['rejected'] = True
            out['fields'] = {}
            return out
        out['fields'] = {'oa_pdf_urls': {'value': [final_url], 'pointer': 'sidecar:final_url',
                                         'transforms': []}}
        return out

    ext = raw_path.suffix.lower()
    if ext not in ('.html', '.htm', '.xml', '.txt', '.bin') and b'<meta' not in body[:200000]:
        return out
    page = parse_html_page(decode_html(body, (meta.get('headers') or {}).get('content-type')))
    why = blocked_reason(meta, page, len(body))
    if why:
        # a bot-challenge or block page served with 2xx: no publication data; the
        # candidate is BLOCKED (keeps only landing_url, like any BLOCKED response) and
        # is never worked around (R5)
        out['page'] = 'challenge' if why == 'challenge_page' else 'blocked'
        _mark_blocked(out, why)
        return out
    fields, pdfs = extract_fields(page, final_url)
    tree = None
    if source != 'publisher':
        tree = element_tree(page.raw)
        _extra_page_fields(page, tree, fields)
    sim = compare.title_similarity(fields['title']['value'], rec_title) if 'title' in fields else None
    out['identity']['title_similarity'] = round(sim, 4) if sim is not None else None
    page_doi = (fields.get('doi') or {}).get('value')

    accepted = False
    if rec_doi and page_doi:
        out['identity']['doi_match'] = page_doi == rec_doi
    if source in ('publisher', 'repository') and rec_doi and page_doi == rec_doi:
        accepted = True
        if source == 'repository':
            out['identity']['matched_by'] = 'doi'
    elif source == 'publisher' and sim is not None and sim >= 0.95:
        # reached through doi.org/<record DOI>; the page's own DOI may be another
        # version's (e.g. a Zenodo version DOI under a concept DOI)
        accepted = True
    if source in ('repository', 'extra') and 'authors' not in fields:
        ref = ref or reference(record)
        au = _authors_by_reference(page, ref)
        if au:
            fields['authors'] = au
    if not accepted and source in ('repository', 'extra'):
        ref = ref or reference(record)
        raw_first = _first_author_raw(page, tree)
        gfields = dict(fields)
        if 'authors' not in fields:
            gfields['_first_author_raw'] = _family_from_raw(raw_first, ref.get('first_family'))
        ok, info = gate(gfields, ref)
        ok, info = _record_url_rule(source, ok, info, ref)
        out['identity'].update(gate=info, reference_author_source=ref.get('first_family_source'))
        accepted = ok
    if not accepted:
        out['identity']['rejected'] = True
        if out['identity'].get('gate'):
            reason = 'identity_gate_failed'
        elif rec_doi and page_doi and page_doi != rec_doi:
            reason = 'doi_mismatch'
        elif sim is None and not page_doi:
            reason = 'no_title_or_doi_on_page'
        else:
            reason = 'title_similarity_below_0.95'
        out['identity']['reason'] = reason
        keep = {}
        if source == 'publisher' and 'landing_url' in out['fields']:
            keep['landing_url'] = out['fields']['landing_url']
        out['fields'] = keep if source == 'publisher' and not page_doi else {}
        return out

    if rec_doi and page_doi and page_doi != rec_doi:
        fields.pop('doi', None)
    out['fields'].update(fields)
    # open-access PDF: a citation_pdf_url counts only when a saved fetch of it returned a PDF
    oa = []
    ptrs = []
    sibling = {m.get('url'): (bp, m) for bp, m in raw_files(None, source, base=raw_path.parent)}
    for u, p in pdfs:
        host = httpraw.host_of(u)
        if host.endswith('arxiv.org'):
            oa.append(u)
            ptrs.append(p)
            continue
        got = sibling.get(u)
        if got and got[1].get('classification') == 'OK' and got[0].is_file() \
                and got[0].read_bytes()[:5] == b'%PDF-':
            if source == 'extra' and not pdf_identity(got[0], record, ref or reference(record))[0]:
                # an extra page's PDF passes the 7.1 gate on its own, like any extra PDF
                continue
            oa.append(got[1].get('final_url') or u)
            ptrs.append(p)
    if source == 'extra':
        # other extra URLs that are PDFs of this paper (identity gate per PDF)
        for bp, m in raw_files(None, 'extra', base=raw_path.parent):
            if bp == raw_path or m.get('classification') != 'OK' or not bp.is_file():
                continue
            if bp.read_bytes()[:5] != b'%PDF-':
                continue
            u = m.get('final_url') or m.get('url')
            if u in oa:
                continue
            ok, _ = pdf_identity(bp, record, ref or reference(record))
            if ok:
                oa.append(u)
                ptrs.append(f'sibling:{bp.name}:final_url')
    if oa:
        out['fields']['oa_pdf_urls'] = {'value': oa, 'pointer': ' | '.join(ptrs),
                                        'transforms': ['pdf_url_checked']}
    return out


# --------------------------------------------------------------------------- fetch

def _pdf_urls_of(raw_path, meta):
    if meta.get('classification') != 'OK':
        return []
    body = pathlib.Path(raw_path).read_bytes()
    if body.startswith(b'%PDF'):
        return []
    page = parse_html_page(decode_html(body, (meta.get('headers') or {}).get('content-type')))
    _, pdfs = extract_fields(page, meta.get('final_url') or meta.get('url'))
    return [u for u, _ in pdfs if not httpraw.host_of(u).endswith('arxiv.org')]


def fetch_url(url, record, source, use_cache=True, follow_pdf=True):
    """Fetch url (and the page's citation_pdf_url, to see whether it is open) as source."""
    paths = []
    res = httpraw.get(url, record_id=record['record_id'], source=source,
                      dest_dir=raw_dir(record['record_id']), use_cache=use_cache, accept=ACCEPT_HTML)
    paths.append(res['path'])
    if follow_pdf:
        for u in _pdf_urls_of(res['path'], res['meta'])[:1]:
            if is_scopus(u):
                continue
            r2 = httpraw.get(u, record_id=record['record_id'], source=source,
                             dest_dir=raw_dir(record['record_id']), use_cache=use_cache,
                             accept='application/pdf,*/*;q=0.8')
            paths.append(r2['path'])
    return paths


def fetch(record, use_cache=True):
    """Resolve the record's DOI through doi.org. Records without a DOI: nothing (the
    record's own URL is source 'repository')."""
    doi = record['file_fields'].get('doi')
    if not doi:
        return []
    return fetch_url(doi_url(doi), record, SOURCE, use_cache=use_cache)


def main_raw(record, source):
    """The raw file a candidate is parsed from: the first saved response that is not the
    PDF follow-up of an earlier page."""
    files = raw_files(record['record_id'], source)
    return files[0][0] if files else None


def write_candidates(record, cand, source):
    p = candidates_path(record['record_id'], source)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f'.{os.getpid()}.part')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cand, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def run_one(record, use_cache=True, parse_only=False):
    if not parse_only:
        fetch(record, use_cache=use_cache)
    if not record['file_fields'].get('doi'):
        return None
    rp = main_raw(record, SOURCE)
    if rp is None:
        return None
    cand = parse(rp, record, SOURCE)
    write_candidates(record, cand, SOURCE)
    return cand


def summarise(cands, n_records):
    s = {'records': n_records, 'candidates': 0, 'title': 0, 'abstract': 0, 'authors': 0,
         'oa_pdf': 0, 'OK': 0, 'BLOCKED': 0, 'NOT_FOUND': 0, 'UNREACHABLE': 0, 'ERROR': 0,
         'rejected': 0}
    for c in cands:
        if not c:
            continue
        s['candidates'] += 1
        s[c.get('classification') or 'ERROR'] = s.get(c.get('classification') or 'ERROR', 0) + 1
        f = c.get('fields') or {}
        for k, name in (('title', 'title'), ('abstract', 'abstract'), ('authors', 'authors'),
                        ('oa_pdf_urls', 'oa_pdf')):
            if k in f:
                s[name] += 1
        if (c.get('identity') or {}).get('rejected'):
            s['rejected'] += 1
    return s


def run_many(records, fn, workers=WORKERS):
    out = []
    errors = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fn, r) for r in records]
        for f in futs:
            try:
                out.append(f.result())
            except Exception as e:
                errors += 1
                print(json.dumps({'error': type(e).__name__, 'message': str(e)[:200]}), file=sys.stderr)
                out.append(None)
    return out, errors


def main(argv=None):
    ap = argparse.ArgumentParser(description='S6 publisher pages via doi.org')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    g.add_argument('--id')
    ap.add_argument('--url', help="with --id: fetch this URL as source 'extra'")
    ap.add_argument('--no-cache', action='store_true')
    ap.add_argument('--parse-only', action='store_true')
    a = ap.parse_args(argv)
    records = load_records()
    if a.id:
        if not a.url:
            ap.error('--id needs --url')
        from sources import extra
        rec = select_records(records, a.id)[0]
        res = extra.add_url(rec, a.url, use_cache=not a.no_cache)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if a.url:
        ap.error('--url needs --id')
    recs = select_records(records, a.ids, a.all)
    cands, errors = run_many(recs, lambda r: run_one(r, not a.no_cache, a.parse_only))
    s = summarise(cands, len(recs))
    s['source'] = SOURCE
    s['errors'] = errors
    print(json.dumps(s))
    return 0 if errors == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
