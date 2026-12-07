"""arXiv source (S5): the arXiv API (export.arxiv.org/api/query). Owner: S5.

What it fetches for a record (all HTTP through httpraw, R5/R8):

- a 10.48550 DOI: ``id_list=<arXiv id>`` (matched_by "doi");
- every other record: an exact-title search ``ti:"<title words>"`` (matched_by
  "title_search"); an entry is accepted only through the identity gate of 7.1
  (compare.identity_gate), or when the entry's own ``arxiv:doi`` equals the
  record's DOI (matched_by "doi");
- ``--id R --arxiv-id X`` (for P agents): ``id_list=X`` for record R; the
  identity gate runs in code (matched_by "arxiv").

The gate needs a first author. The input file has none, so the reference
family names come from the other sources' candidates of the same record
(corpus/candidates/<id>/<source>.json) whose identity is by DOI, URL or arXiv id,
or from ``record['reference_authors']`` / ``record['authors']`` when given.
No reference means the gate fails ("no_reference"), and the entry is rejected
and logged in the candidate's ``rejected`` list.

Pointers are XPath expressions into the saved Atom file, with the prefixes
``atom`` = http://www.w3.org/2005/Atom and ``arxiv`` = http://arxiv.org/schemas/atom
(also stored in the candidate as ``pointer_namespaces``). They work with
ElementTree: ``ET.parse(raw).getroot().find(pointer[len('/atom:feed/'):], NS)``.
Title, abstract and venue text: the element text after XML parsing (entities
decoded once by the parser), then textcanon.canonicalise(text, "text").

CLI (prints one JSON line of counts):
    arxiv.py --all | --ids R0001,R0002 [--no-cache]
    arxiv.py --id R0001 --arxiv-id 2401.01234
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import hashlib
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET

import httpraw
import textcanon
import compare

SOURCE = 'arxiv'
ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
CORPUS = ROOT / 'corpus'
API = 'https://export.arxiv.org/api/query'
MAX_RESULTS = 10

NS = {'atom': 'http://www.w3.org/2005/Atom',
      'arxiv': 'http://arxiv.org/schemas/atom',
      'opensearch': 'http://a9.com/-/spec/opensearch/1.1/'}
POINTER_NS = {'atom': NS['atom'], 'arxiv': NS['arxiv']}

# Sources whose authors may serve as the gate's reference (only their candidates
# identified by doi, url or arxiv id; never another title search).
REFERENCE_SOURCES = ('crossref', 'datacite', 'publisher', 'europepmc', 'openalex',
                     'semanticscholar', 'zenodo', 'repository')
REFERENCE_MATCH = ('doi', 'url', 'arxiv')

PARTICLES = {'van', 'von', 'de', 'der', 'den', 'da', 'di', 'du', 'la', 'le', 'del',
             'della', 'dos', 'das', 'ten', 'ter', 'de la', 'van der', 'van den', 'zu', 'af'}
SUFFIXES = {'jr', 'jr.', 'sr', 'sr.', 'ii', 'iii', 'iv'}

_META_RE = re.compile(r'^arxiv(?:_(\d+))?\.([A-Za-z0-9]+)\.meta\.json$')
_NEW_ID_RE = re.compile(r'^\d{4}\.\d{4,5}$')
_OLD_ID_RE = re.compile(r'^[a-z][a-z.-]*/\d{7}$', re.I)

MATCH_RANK = {'doi': 0, 'arxiv': 1, 'title_search': 2}


# --------------------------------------------------------------------------- helpers

def raw_dir(record_id):
    return CORPUS / 'raw' / record_id


def _fields_of(record):
    return record.get('file_fields') or record


def record_doi(record):
    return compare.normalise_doi(_fields_of(record).get('doi') or '') or ''


def arxiv_id_from_doi(doi):
    """'10.48550/arXiv.2307.08494' -> '2307.08494'; None for other DOIs."""
    d = (doi or '').strip().lower()
    if not d.startswith('10.48550/'):
        return None
    rest = d[len('10.48550/'):]
    if rest.startswith('arxiv.'):
        rest = rest[len('arxiv.'):]
    return rest or None


def valid_arxiv_id(x):
    x = re.sub(r'v\d+$', '', (x or '').strip())
    return bool(_NEW_ID_RE.match(x) or _OLD_ID_RE.match(x))


def strip_version(x):
    return re.sub(r'v\d+$', '', x or '')


def id_url(arxiv_id):
    return API + '?' + urllib.parse.urlencode({'id_list': arxiv_id, 'max_results': 1})


def title_words(title):
    """Words of the title for the ti: phrase (letters and digits; the rest are separators)."""
    return ' '.join(re.findall(r'[^\W_]+', title or ''))


def search_url(title):
    words = title_words(title)
    if not words:
        return None
    return API + '?' + urllib.parse.urlencode(
        {'search_query': f'ti:"{words}"', 'start': 0, 'max_results': MAX_RESULTS})


def split_name(name):
    """'Given Middle Family' -> {family, given} (arXiv gives one display string).

    Lower-case particles (van, de, ...) before the last word join the family name;
    a trailing Jr./Sr./II/III/IV is kept in 'suffix'. Values are substrings of
    the source string, nothing is retyped."""
    toks = (name or '').split()
    out = {}
    if toks and len(toks) > 1 and toks[-1].lower().rstrip(',') in SUFFIXES:
        out['suffix'] = toks[-1]
        toks = toks[:-1]
        if toks and toks[-1].endswith(','):
            toks[-1] = toks[-1][:-1]
    if not toks:
        return {'family': '', 'given': '', **out}
    i = len(toks) - 1
    while i > 0 and toks[i - 1] in PARTICLES:
        i -= 1
    res = {'family': ' '.join(toks[i:]), 'given': ' '.join(toks[:i])}
    res.update(out)
    return res


def _text(el):
    return None if el is None else (el.text or '')


def _canon(raw):
    text, tr = textcanon.canonicalise(raw, 'text')
    return text, ['parse_xml'] + tr


def _sha_file(p):
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


def _load_meta(raw_path):
    mp = pathlib.Path(str(raw_path) + '.meta.json')
    try:
        return json.loads(mp.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _is_api_meta(meta):
    u = (meta or {}).get('url') or ''
    return u.startswith(API + '?')


def _request_kind(meta):
    """('id', arxiv_id) or ('search', None) from the sidecar URL."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(meta.get('url') or '').query)
    if q.get('id_list'):
        return 'id', q['id_list'][0]
    return 'search', None


# --------------------------------------------------------------------------- reference for the gate

def reference_families(record):
    """[(source, first_family)] usable as the gate's first author."""
    out = []
    given = record.get('reference_authors') or record.get('authors')
    if given:
        fam = given[0].get('family') if isinstance(given[0], dict) else str(given[0])
        if fam:
            out.append(('record', fam))
        return out
    rid = record.get('record_id')
    cdir = CORPUS / 'candidates' / (rid or '')
    if not rid or not cdir.is_dir():
        return out
    for src in REFERENCE_SOURCES:
        p = cdir / f'{src}.json'
        if not p.is_file():
            continue
        try:
            c = json.loads(p.read_text(encoding='utf-8'))
        except Exception:
            continue
        if (c.get('identity') or {}).get('matched_by') not in REFERENCE_MATCH:
            continue
        au = ((c.get('fields') or {}).get('authors') or {}).get('value') or []
        if au and isinstance(au[0], dict) and au[0].get('family'):
            out.append((src, au[0]['family']))
    return out


def _norm_arxiv(v):
    s = str(v or '').strip()
    m = re.search(r'(\d{4}\.\d{4,5})(v\d+)?', s) or re.search(r'([a-z][a-z.-]*/\d{7})(v\d+)?', s, re.I)
    return m.group(1).lower() if m else ''


def linked_arxiv_ids(record):
    """{arxiv_id: source} named by other sources' candidates identified by DOI, URL or
    arXiv id (e.g. OpenAlex locations, DataCite related identifiers)."""
    out = {}
    for x in record.get('linked_arxiv_ids') or []:
        if _norm_arxiv(x):
            out.setdefault(_norm_arxiv(x), 'record')
    rid = record.get('record_id')
    cdir = CORPUS / 'candidates' / (rid or '')
    if not rid or not cdir.is_dir():
        return out
    for src in REFERENCE_SOURCES:
        p = cdir / f'{src}.json'
        if not p.is_file():
            continue
        try:
            c = json.loads(p.read_text(encoding='utf-8'))
        except Exception:
            continue
        if (c.get('identity') or {}).get('matched_by') not in REFERENCE_MATCH:
            continue
        v = ((c.get('fields') or {}).get('arxiv_id') or {}).get('value')
        for x in (v if isinstance(v, list) else [v]):
            if _norm_arxiv(x):
                out.setdefault(_norm_arxiv(x), src)
    return out


def gate(entry_fields, record):
    """Identity gate (7.1) of one parsed entry. Returns (ok, info)."""
    ff = _fields_of(record)
    cand = {'title': entry_fields.get('title', {}).get('value') or '',
            'authors': entry_fields.get('authors', {}).get('value') or [],
            'year': entry_fields.get('year', {}).get('value')}
    refs = reference_families(record)
    sim = round(compare.title_similarity(cand['title'], ff.get('title') or ''), 4)
    if not refs:
        _, info = compare.identity_gate(cand, {'title': ff.get('title') or '',
                                               'first_family': '', 'year': ff.get('year')})
        info['reference'] = None
        info['reason'] = 'no_reference'
        return False, info
    best = None
    for src, fam in refs:
        ok, info = compare.identity_gate(cand, {'title': ff.get('title') or '',
                                                'first_family': fam, 'year': ff.get('year')})
        info['reference'] = src
        if ok:
            return True, info
        if best is None:
            best = info
    best['reason'] = 'gate_failed'
    return False, best


# --------------------------------------------------------------------------- parsing

def parse_entries(raw_path):
    """List of (index, fields) for every real entry of an Atom response (1-based index)."""
    root = ET.parse(str(raw_path)).getroot()
    out = []
    for k, e in enumerate(root.findall('atom:entry', NS), start=1):
        base = f'/atom:feed/atom:entry[{k}]'
        id_el = e.find('atom:id', NS)
        idv = (_text(id_el) or '').strip()
        if '/api/errors' in idv or '/abs/' not in idv:
            continue
        f = {}
        aid = idv.split('/abs/', 1)[1].strip()
        f['arxiv_id'] = {'value': strip_version(aid), 'pointer': base + '/atom:id',
                         'transforms': ['parse_xml', 'abs_url_prefix_removed', 'version_removed'],
                         'version': (re.search(r'v(\d+)$', aid).group(0)
                                     if re.search(r'v(\d+)$', aid) else None)}
        t = e.find('atom:title', NS)
        if t is not None and (t.text or '').strip():
            v, tr = _canon(t.text)
            f['title'] = {'value': v, 'pointer': base + '/atom:title', 'transforms': tr}
        s = e.find('atom:summary', NS)
        if s is not None and (s.text or '').strip():
            v, tr = _canon(s.text)
            f['abstract'] = {'value': v, 'pointer': base + '/atom:summary', 'transforms': tr}
        names = [(_text(a.find('atom:name', NS)) or '').strip() for a in e.findall('atom:author', NS)]
        names = [n for n in names if n]
        if names:
            f['authors'] = {'value': [split_name(n) for n in names],
                            'pointer': base + '/atom:author/atom:name',
                            'transforms': ['parse_xml', 'name_split_last_word']}
        pub = (_text(e.find('atom:published', NS)) or '').strip()
        if re.match(r'^\d{4}', pub):
            f['year'] = {'value': pub[:4], 'pointer': base + '/atom:published',
                         'transforms': ['parse_xml', 'year_from_date']}
        jr = e.find('arxiv:journal_ref', NS)
        if jr is not None and (jr.text or '').strip():
            v, tr = _canon(jr.text)
            f['venue'] = {'value': v, 'pointer': base + '/arxiv:journal_ref', 'transforms': tr}
        d = e.find('arxiv:doi', NS)
        if d is not None and (d.text or '').strip():
            f['doi'] = {'value': d.text.strip(), 'pointer': base + '/arxiv:doi',
                        'transforms': ['parse_xml', 'trim']}
        for ln in e.findall('atom:link', NS):
            href = ln.get('href') or ''
            if ln.get('rel') == 'alternate' and href and 'landing_url' not in f:
                f['landing_url'] = {'value': href,
                                    'pointer': base + "/atom:link[@rel='alternate']/@href",
                                    'transforms': ['parse_xml']}
            if ln.get('title') == 'pdf' and href and 'oa_pdf_urls' not in f:
                f['oa_pdf_urls'] = {'value': [href],
                                    'pointer': base + "/atom:link[@title='pdf']/@href",
                                    'transforms': ['parse_xml']}
        out.append((k, f))
    return out


def _empty(record, raw_path, meta, classification, matched_by=None, sim=None):
    return {
        'record_id': record.get('record_id'),
        'source': SOURCE,
        'raw_path': httpraw.relpath(raw_path) if raw_path else None,
        'raw_sha256': meta.get('sha256') if meta else None,
        'classification': classification,
        'identity': {'matched_by': matched_by, 'title_similarity': sim},
        'fields': {},
        'pointer_namespaces': POINTER_NS,
        'rejected': [],
    }


def parse(raw_path, record):
    """Candidates dict (5.2) from one saved arXiv API response for record."""
    raw_path = pathlib.Path(raw_path)
    meta = _load_meta(raw_path)
    cls = meta.get('classification') or 'ERROR'
    kind, req_id = _request_kind(meta)
    if cls != 'OK':
        return _empty(record, raw_path, meta, cls)
    try:
        entries = parse_entries(raw_path)
    except ET.ParseError:
        c = _empty(record, raw_path, meta, 'ERROR')
        c['error'] = 'Atom XML did not parse'
        return c
    rdoi = record_doi(record)
    doi_id = arxiv_id_from_doi(rdoi)
    ff = _fields_of(record)
    accepted = []
    rejected = []
    linked = None
    for k, f in entries:
        aid = f['arxiv_id']['value']
        sim = round(compare.title_similarity(f.get('title', {}).get('value') or '',
                                             ff.get('title') or ''), 4)
        edoi = compare.normalise_doi(f.get('doi', {}).get('value') or '') or ''
        if kind == 'id' and doi_id and strip_version(doi_id).lower() == aid.lower():
            accepted.append(('doi', sim, k, f, None))
            continue
        if rdoi and edoi and edoi == rdoi:
            accepted.append(('doi', sim, k, f, None))
            continue
        if linked is None:
            linked = linked_arxiv_ids(record)
        if aid.lower() in linked:
            accepted.append(('arxiv', sim, k, f, {'linked_by': linked[aid.lower()]}))
            continue
        ok, info = gate(f, record)
        if ok:
            accepted.append(('arxiv' if kind == 'id' else 'title_search', sim, k, f, info))
        else:
            rejected.append({'arxiv_id': aid, 'title_similarity': info.get('title_similarity'),
                             'title_ok': info.get('title_ok'),
                             'first_author_ok': info.get('first_author_ok'),
                             'year_ok': info.get('year_ok'),
                             'reference': info.get('reference'),
                             'reason': info.get('reason', 'gate_failed')})
    if not accepted:
        c = _empty(record, raw_path, meta, 'NOT_FOUND')
        c['rejected'] = rejected
        c['entries'] = len(entries)
        return c
    accepted.sort(key=lambda a: (MATCH_RANK[a[0]], -a[1], a[2]))
    matched_by, sim, k, f, info = accepted[0]
    c = _empty(record, raw_path, meta, 'OK', matched_by, sim)
    if info is not None and 'linked_by' in info:
        c['identity']['linked_by'] = info['linked_by']
    elif info is not None:
        c['identity']['gate'] = {kk: info.get(kk) for kk in
                                 ('title_similarity', 'title_ok', 'first_author_ok',
                                  'year_ok', 'reference')}
    c['fields'] = f
    c['entry'] = k
    c['entries'] = len(entries)
    c['rejected'] = rejected
    return c


# --------------------------------------------------------------------------- fetching

def _get(url, record_id, use_cache):
    return httpraw.get(url, record_id=record_id, source=SOURCE, dest_dir=raw_dir(record_id),
                       use_cache=use_cache, accept='application/atom+xml')


def fetch(record, use_cache=True):
    """Fetch the arXiv API responses for record. Returns [raw paths]."""
    rid = record['record_id']
    paths = []
    doi_id = arxiv_id_from_doi(record_doi(record))
    if doi_id:
        r = _get(id_url(doi_id), rid, use_cache)
        paths.append(r['path'])
        if r['meta']['classification'] == 'OK':
            return paths
    url = search_url(_fields_of(record).get('title') or '')
    if url:
        r = _get(url, rid, use_cache)
        paths.append(r['path'])
    return paths


def fetch_id(record, arxiv_id, use_cache=True):
    if not valid_arxiv_id(arxiv_id):
        raise ValueError('not an arXiv id')
    return [_get(id_url(strip_version(arxiv_id)), record['record_id'], use_cache)['path']]


def existing_raw(record_id):
    """Saved arXiv API responses of a record: [body path], in file-number order."""
    d = raw_dir(record_id)
    out = []
    if not d.is_dir():
        return out
    for mp in d.iterdir():
        m = _META_RE.match(mp.name)
        if not m:
            continue
        try:
            meta = json.loads(mp.read_text(encoding='utf-8'))
        except Exception:
            continue
        if not _is_api_meta(meta):
            continue
        bp = mp.with_name(mp.name[:-len('.meta.json')])
        if bp.is_file():
            out.append((int(m.group(1) or 1), bp))
    return [p for _, p in sorted(out)]


def choose(cands):
    """The candidate to save from the parses of all raw files of a record."""
    ok = [c for c in cands if c['classification'] == 'OK']
    if ok:
        ok.sort(key=lambda c: (MATCH_RANK[c['identity']['matched_by']],
                               -(c['identity']['title_similarity'] or 0), c['raw_path']))
        return ok[0]
    for cls in ('NOT_FOUND', 'BLOCKED', 'UNREACHABLE', 'ERROR'):
        same = [c for c in cands if c['classification'] == cls]
        if same:
            return same[-1]
    return None


def write_candidate(record, cand):
    d = CORPUS / 'candidates' / record['record_id']
    d.mkdir(parents=True, exist_ok=True)
    p = d / f'{SOURCE}.json'
    tmp = p.with_name(p.name + f'.{os.getpid()}.part')
    tmp.write_text(json.dumps(cand, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, p)
    return p


def process(record, use_cache=True, arxiv_id=None):
    if arxiv_id:
        fetch_id(record, arxiv_id, use_cache)
    else:
        fetch(record, use_cache)
    cands = [parse(p, record) for p in existing_raw(record['record_id'])]
    cand = choose(cands)
    if cand is None:
        cand = _empty(record, None, {}, 'ERROR')
    write_candidate(record, cand)
    return cand, cands


# --------------------------------------------------------------------------- CLI

def load_records():
    return json.loads((CORPUS / 'records_input.json').read_text(encoding='utf-8'))


def summarise(results):
    s = {'source': SOURCE, 'records': len(results), 'matched': 0, 'by_doi': 0, 'by_arxiv': 0,
         'by_title_search': 0, 'title': 0, 'abstract': 0, 'oa_pdf': 0, 'not_found': 0,
         'rejected_entries': 0, 'raw_blocked': 0, 'raw_unreachable': 0, 'raw_error': 0}
    for cand, cands in results:
        if cand['classification'] == 'OK':
            s['matched'] += 1
            s['by_' + cand['identity']['matched_by']] += 1
            f = cand['fields']
            s['title'] += 'title' in f
            s['abstract'] += 'abstract' in f
            s['oa_pdf'] += 'oa_pdf_urls' in f
        elif cand['classification'] == 'NOT_FOUND':
            s['not_found'] += 1
        for c in cands:
            s['rejected_entries'] += len(c.get('rejected') or [])
            s['raw_blocked'] += c['classification'] == 'BLOCKED'
            s['raw_unreachable'] += c['classification'] == 'UNREACHABLE'
            s['raw_error'] += c['classification'] == 'ERROR'
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description='arXiv API source (S5)')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--all', action='store_true')
    g.add_argument('--ids')
    g.add_argument('--id')
    ap.add_argument('--arxiv-id')
    ap.add_argument('--no-cache', action='store_true')
    a = ap.parse_args(argv)
    if a.arxiv_id and not a.id:
        ap.error('--arxiv-id needs --id')
    if a.id and not a.arxiv_id:
        ap.error('--id needs --arxiv-id (use --ids for a normal run)')
    recs = {r['record_id']: r for r in load_records()}
    if a.all:
        todo = list(recs)
    else:
        todo = [x.strip() for x in (a.ids or a.id).split(',') if x.strip()]
    missing = [x for x in todo if x not in recs]
    if missing:
        print(json.dumps({'source': SOURCE, 'error': 'unknown record ids', 'count': len(missing)}))
        return 2
    if a.arxiv_id and not valid_arxiv_id(a.arxiv_id):
        print(json.dumps({'source': SOURCE, 'error': 'not an arXiv id'}))
        return 2
    results = []
    errors = 0
    for rid in todo:
        try:
            results.append(process(recs[rid], use_cache=not a.no_cache, arxiv_id=a.arxiv_id))
        except Exception as e:  # keep going; count it
            errors += 1
            print(json.dumps({'source': SOURCE, 'record_id': rid,
                              'exception': type(e).__name__, 'message': str(e)[:200]}),
                  file=sys.stderr)
    s = summarise(results)
    s['exceptions'] = errors
    print(json.dumps(s))
    return 0 if errors == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
