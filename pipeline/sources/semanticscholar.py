"""Semantic Scholar source (S4; spec 5.3, 6 S4, 7.1).

    fetch(record, use_cache=True) -> [raw paths]
    parse(raw_path, record) -> candidates dict (5.2)
    CLI: --ids R0001,R0002 | --all  [--no-cache]

Requests (all through httpraw, host api.semanticscholar.org, gap 1.1 s):

- Record with a DOI: ``POST /graph/v1/paper/batch?fields=<FIELDS>`` with the JSON
  body ``{"ids": ["DOI:<doi>"]}`` (exactly ``json.dumps`` default separators,
  UTF-8; one DOI per request so that every record's raw file is self-contained
  and can be re-fetched alone). Response: a JSON list with one element, the
  paper object or ``null`` (unknown DOI).
- arXiv DataCite DOI (10.48550/arXiv.<id>) that S2 does not resolve (HTTP 400
  "No valid paper ids given" or ``[null]``): a second batch request with
  ``{"ids": ["ARXIV:<id>"]}``; its candidate has matched_by 'arxiv' (recognised
  in parse() by the sidecar's request_sha256).
- DOI (and, for arXiv DOIs, arXiv id) unknown to S2 (HTTP 400 "No valid paper
  ids given" or ``[null]``): a ``search/match`` request with the file title, as
  for a record without a DOI (identity gate below). A matched paper whose
  externalIds.DOI differs from the record's DOI is rejected (``doi_match``
  false), since it is another version or another work.
- parse() of a saved HTTP 400 whose body is exactly the S2 error
  ``{"error": "No valid paper ids given"}`` gives a NOT_FOUND candidate (S2 has
  no paper for that id); the sidecar keeps httpraw's ERROR classification.
- Record without a DOI: ``GET /graph/v1/paper/search/match?query=<file title>
  &fields=<FIELDS>``. Response: ``{"data": [paper]}`` or HTTP 404 ("Title match
  not found"). The candidate passes only through the 7.1 identity gate
  (compare.identity_gate): title similarity >= 0.95 against the file title,
  year within +-1 of the file year, and the same first-author family name as a
  reference author taken from another source's (non-rejected) candidate for the
  same record (the screening file has no authors). A failed gate is written as a
  candidate with ``rejected: true``, no fields, and the gate details.

Field values are taken from the saved JSON only:

- title, abstract, venue: the JSON string through textcanon.canonicalise(kind
  'text'), or kind 'jats' when the string holds ``<jats:`` tags (then the first
  transform is ``parse_jats``).
- authors: ``authors[*].name`` (canonicalised as text), split at the last space:
  family = last token, given = the rest (transform ``name_split_last_token``).
- year (int), doi (externalIds.DOI), arxiv_id (externalIds.ArXiv), pmid
  (externalIds.PubMed), type (publicationTypes[0]), issn (publicationVenue.issn
  plus publicationVenue.alternate_issns), oa_pdf_urls ([openAccessPdf.url]):
  as given, transforms [].

Pointers are JSON paths such as ``$[0].abstract`` (batch) or
``$.data[0].abstract`` (search/match); for authors ``$[0].authors[*].name``.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import hashlib
import json
import os
import re
import urllib.parse

import httpraw
import textcanon
import compare

SOURCE = 'semanticscholar'
API = 'https://api.semanticscholar.org/graph/v1'
FIELDS = ('title,abstract,authors,year,venue,publicationVenue,externalIds,'
          'openAccessPdf,publicationTypes')
BATCH_URL = API + '/paper/batch?fields=' + FIELDS
ACCEPT = 'application/json'

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
REF_MATCH_ORDER = ('doi', 'arxiv', 'url', 'title_search')


def corpus_dir():
    d = pathlib.Path(os.environ.get('SOTA_CORPUS_DIR') or 'corpus')
    return d if d.is_absolute() else ROOT / d


# --------------------------------------------------------------------------- requests

def batch_body(doi):
    return json.dumps({'ids': ['DOI:' + doi.strip()]}).encode('utf-8')


def arxiv_id_of_doi(doi):
    """'2401.00001' for an arXiv DataCite DOI 10.48550/arXiv.2401.00001, else None."""
    m = re.match(r'^10\.48550/arxiv\.(.+)$', (doi or '').strip(), re.I)
    return m.group(1) if m else None


def arxiv_body(arxiv_id):
    return json.dumps({'ids': ['ARXIV:' + arxiv_id.strip()]}).encode('utf-8')


UNKNOWN_ID_ERROR = 'No valid paper ids given'


def _unknown_id_400(meta, raw_path):
    """True when a saved response is S2's HTTP 400 'No valid paper ids given'."""
    if meta.get('http_status') != 400:
        return False
    try:
        data = json.loads(pathlib.Path(raw_path).read_text(encoding='utf-8'))
    except Exception:
        return False
    return isinstance(data, dict) and data.get('error') == UNKNOWN_ID_ERROR


def _no_paper(res):
    """True when a batch response says S2 has no paper for the id."""
    m = res['meta']
    if m.get('http_status') == 400:
        return _unknown_id_400(m, res['path'])
    if m.get('classification') != 'OK':
        return False
    try:
        data = json.loads(pathlib.Path(res['path']).read_text(encoding='utf-8'))
    except Exception:
        return False
    return not (isinstance(data, list) and data and isinstance(data[0], dict))


def match_url(title):
    return (API + '/paper/search/match?query=' + urllib.parse.quote(title, safe='')
            + '&fields=' + FIELDS)


def _doi(record):
    return ((record.get('file_fields') or {}).get('doi') or '').strip()


def _file_title(record):
    return ((record.get('file_fields') or {}).get('title') or '').strip()


def fetch(record, use_cache=True):
    """Fetch the record's Semantic Scholar response; returns [raw path]."""
    return [r['path'] for r in _fetch(record, use_cache)]


def _fetch(record, use_cache=True):
    rid = record['record_id']
    dest = corpus_dir() / 'raw' / rid
    doi = _doi(record)
    if doi:
        res = httpraw.get(BATCH_URL, record_id=rid, source=SOURCE, dest_dir=dest,
                          use_cache=use_cache, accept=ACCEPT, data=batch_body(doi),
                          content_type='application/json')
        out = [res]
        aid = arxiv_id_of_doi(doi)
        if aid and _no_paper(res):
            # S2 does not resolve every arXiv DataCite DOI; ask by arXiv id instead
            out.append(httpraw.get(BATCH_URL, record_id=rid, source=SOURCE, dest_dir=dest,
                                   use_cache=use_cache, accept=ACCEPT, data=arxiv_body(aid),
                                   content_type='application/json'))
        title = _file_title(record)
        if title and _no_paper(out[-1]):
            # S2 has no paper for the id: title search, accepted only through the gate
            out.append(httpraw.get(match_url(title), record_id=rid, source=SOURCE, dest_dir=dest,
                                   use_cache=use_cache, accept=ACCEPT))
        return out
    title = _file_title(record)
    if not title:
        return []
    res = httpraw.get(match_url(title), record_id=rid, source=SOURCE, dest_dir=dest,
                      use_cache=use_cache, accept=ACCEPT)
    return [res]


# --------------------------------------------------------------------------- parsing

def _canon(value):
    kind = 'jats' if re.search(r'<jats:', value) else 'text'
    return textcanon.canonicalise(value, kind)


def _sha_file(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _read_meta(raw_path):
    mp = pathlib.Path(str(raw_path) + '.meta.json')
    try:
        return json.loads(mp.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _split_name(name):
    parts = name.rsplit(' ', 1)
    if len(parts) == 2:
        return {'family': parts[1], 'given': parts[0]}
    return {'family': name, 'given': ''}


def _paper_fields(paper, prefix):
    """{field: {value, pointer, transforms}} from one paper object."""
    fields = {}

    def put(name, value, pointer, transforms=()):
        if value is None or value == '' or value == []:
            return
        fields[name] = {'value': value, 'pointer': pointer, 'transforms': list(transforms)}

    for name in ('title', 'abstract', 'venue'):
        v = paper.get(name)
        if isinstance(v, str) and v.strip():
            text, tr = _canon(v)
            put(name, text, f'{prefix}.{name}', tr)

    authors, au_tr = [], set()
    for a in paper.get('authors') or []:
        n = (a or {}).get('name')
        if not isinstance(n, str) or not n.strip():
            continue
        text, tr = textcanon.canonicalise(n, 'text')
        au_tr.update(tr)
        authors.append(_split_name(text))
    if authors:
        tr = [t for t in textcanon.TRANSFORM_NAMES if t in au_tr] + ['name_split_last_token']
        put('authors', authors, f'{prefix}.authors[*].name', tr)

    y = paper.get('year')
    if isinstance(y, int):
        put('year', y, f'{prefix}.year')

    ext = paper.get('externalIds') or {}
    if isinstance(ext.get('DOI'), str):
        put('doi', ext['DOI'], f'{prefix}.externalIds.DOI')
    if isinstance(ext.get('ArXiv'), str):
        put('arxiv_id', ext['ArXiv'], f'{prefix}.externalIds.ArXiv')
    if ext.get('PubMed') not in (None, ''):
        put('pmid', str(ext['PubMed']), f'{prefix}.externalIds.PubMed')

    pts = paper.get('publicationTypes') or []
    if pts and isinstance(pts[0], str):
        put('type', pts[0], f'{prefix}.publicationTypes[0]')

    pv = paper.get('publicationVenue') or {}
    issn = []
    if isinstance(pv.get('issn'), str) and pv['issn'].strip():
        issn.append(pv['issn'].strip())
    for x in pv.get('alternate_issns') or []:
        if isinstance(x, str) and x.strip() and x.strip() not in issn:
            issn.append(x.strip())
    if issn:
        ptr = f'{prefix}.publicationVenue.issn'
        if len(issn) > 1:
            ptr += f' + {prefix}.publicationVenue.alternate_issns'
        put('issn', issn, ptr)

    oa = paper.get('openAccessPdf') or {}
    if isinstance(oa.get('url'), str) and oa['url'].strip():
        put('oa_pdf_urls', [oa['url'].strip()], f'{prefix}.openAccessPdf.url')
    return fields


def _reference_author(raw_path, record_id):
    """(first family name, source) from another source's candidate, or (None, None)."""
    cdir = pathlib.Path(raw_path).resolve().parent.parent.parent / 'candidates' / record_id
    if not cdir.is_dir():
        return None, None
    found = []
    for p in sorted(cdir.glob('*.json')):
        if p.name == SOURCE + '.json':
            continue
        try:
            c = json.loads(p.read_text(encoding='utf-8'))
        except Exception:
            continue
        if c.get('rejected') or c.get('classification') != 'OK':
            continue
        au = ((c.get('fields') or {}).get('authors') or {}).get('value') or []
        if not au or not isinstance(au[0], dict) or not au[0].get('family'):
            continue
        mb = (c.get('identity') or {}).get('matched_by')
        rank = REF_MATCH_ORDER.index(mb) if mb in REF_MATCH_ORDER else len(REF_MATCH_ORDER)
        found.append((rank, p.stem, au[0]['family']))
    if not found:
        return None, None
    found.sort()
    return found[0][2], found[0][1]


def parse(raw_path, record):
    """Candidates dict (5.2) for one saved Semantic Scholar response."""
    raw_path = pathlib.Path(raw_path)
    meta = _read_meta(raw_path)
    rid = record['record_id']
    url = meta.get('url') or ''
    matched_by = 'title_search' if '/paper/search/match' in url else 'doi'
    aid = arxiv_id_of_doi(_doi(record))
    if (matched_by == 'doi' and aid and meta.get('request_sha256')
            == hashlib.sha256(arxiv_body(aid)).hexdigest()):
        matched_by = 'arxiv'
    cls = meta.get('classification') or 'ERROR'
    cand = {
        'record_id': rid,
        'source': SOURCE,
        'raw_path': httpraw.relpath(raw_path),
        'raw_sha256': _sha_file(raw_path) if raw_path.is_file() else None,
        'classification': cls,
        'identity': {'matched_by': matched_by, 'title_similarity': None},
        'fields': {},
    }
    if cls == 'ERROR' and matched_by in ('doi', 'arxiv') and _unknown_id_400(meta, raw_path):
        cand['classification'] = 'NOT_FOUND'
        cand['error'] = 'HTTP 400 ' + UNKNOWN_ID_ERROR
        return cand
    if cls != 'OK':
        return cand
    try:
        data = json.loads(raw_path.read_text(encoding='utf-8'))
    except Exception as e:
        cand['classification'] = 'ERROR'
        cand['error'] = f'JSON parse error: {type(e).__name__}'
        return cand
    paper, prefix = None, None
    if matched_by in ('doi', 'arxiv'):
        if isinstance(data, list) and data and isinstance(data[0], dict):
            paper, prefix = data[0], '$[0]'
    else:
        d = data.get('data') if isinstance(data, dict) else None
        if isinstance(d, list) and d and isinstance(d[0], dict):
            paper, prefix = d[0], '$.data[0]'
    if paper is None:
        cand['classification'] = 'NOT_FOUND'
        return cand

    fields = _paper_fields(paper, prefix)
    ftitle = _file_title(record)
    if 'title' in fields and ftitle:
        cand['identity']['title_similarity'] = round(
            compare.title_similarity(fields['title']['value'], ftitle), 4)

    if matched_by == 'title_search':
        ref_family, ref_source = _reference_author(raw_path, rid)
        ok, info = compare.identity_gate(
            {'title': (fields.get('title') or {}).get('value') or '',
             'authors': (fields.get('authors') or {}).get('value') or [],
             'year': (fields.get('year') or {}).get('value')},
            {'title': ftitle, 'year': (record.get('file_fields') or {}).get('year'),
             'first_family': ref_family or ''})
        cand['identity']['gate'] = dict(info, reference_author_source=ref_source)
        if not ok:
            cand['rejected'] = True
            cand['reject_reason'] = ('identity gate failed' if ref_family
                                     else 'identity gate failed: no reference first author')
            return cand
        rdoi = compare.normalise_doi(_doi(record))
        if rdoi:
            # fallback title search for a DOI S2 does not know
            got = compare.normalise_doi((fields.get('doi') or {}).get('value'))
            if got and got != rdoi:
                cand['identity']['doi_match'] = False
                cand['rejected'] = True
                cand['reject_reason'] = 'title search result has another DOI'
                return cand
            if got:
                cand['identity']['doi_match'] = True
    elif matched_by == 'doi':
        got = compare.normalise_doi((fields.get('doi') or {}).get('value'))
        if got and got != compare.normalise_doi(_doi(record)):
            cand['identity']['doi_mismatch'] = True
    else:
        got = ((fields.get('arxiv_id') or {}).get('value') or '').strip().lower()
        if got and got != aid.strip().lower():
            cand['identity']['arxiv_mismatch'] = True
    cand['fields'] = fields
    return cand


# --------------------------------------------------------------------------- CLI

def _write_candidate(cand):
    d = corpus_dir() / 'candidates' / cand['record_id']
    d.mkdir(parents=True, exist_ok=True)
    p = d / (SOURCE + '.json')
    tmp = p.with_name(p.name + f'.{os.getpid()}.part')
    tmp.write_text(json.dumps(cand, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, p)
    return p


def load_records(ids=None):
    recs = json.loads((corpus_dir() / 'records_input.json').read_text(encoding='utf-8'))
    if ids is None:
        return recs
    by = {r['record_id']: r for r in recs}
    missing = [i for i in ids if i not in by]
    if missing:
        raise SystemExit(json.dumps({'error': 'unknown ids', 'ids': missing}))
    return [by[i] for i in ids]


def run(records, use_cache=True):
    s = {'source': SOURCE, 'records': 0, 'OK': 0, 'BLOCKED': 0, 'NOT_FOUND': 0,
         'UNREACHABLE': 0, 'ERROR': 0, 'rejected': 0, 'title': 0, 'abstract': 0,
         'oa_pdf': 0, 'authors': 0, 'from_cache': 0, 'no_request': 0}
    for rec in records:
        s['records'] += 1
        results = _fetch(rec, use_cache=use_cache)
        if not results:
            s['no_request'] += 1
            continue
        if results[-1]['meta'].get('from_cache'):
            s['from_cache'] += 1
        cand = parse(results[-1]['path'], rec)
        _write_candidate(cand)
        s[cand['classification']] = s.get(cand['classification'], 0) + 1
        if cand.get('rejected'):
            s['rejected'] += 1
        f = cand['fields']
        s['title'] += 'title' in f
        s['abstract'] += 'abstract' in f
        s['oa_pdf'] += 'oa_pdf_urls' in f
        s['authors'] += 'authors' in f
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description='Semantic Scholar source (S4)')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--no-cache', action='store_true')
    a = ap.parse_args(argv)
    ids = None if a.all else [x.strip() for x in a.ids.split(',') if x.strip()]
    s = run(load_records(ids), use_cache=not a.no_cache)
    print(json.dumps(s, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
