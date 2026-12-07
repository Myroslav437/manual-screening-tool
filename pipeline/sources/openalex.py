"""OpenAlex source (S3; spec 5.3, 6 S3, 7.1, 7.2, R5).

    fetch(record, use_cache=True) -> [raw paths]
    parse(raw_path, record) -> candidates dict (spec 5.2)
    CLI: --ids R0001,R0002 | --all  [--no-cache]  [--batched]

Requests (R5: OpenAlex only for /works/doi:<doi> and batched filter=doi:a|b|...):

- default: one single-work lookup per record, ``/works/doi:<doi>``. Single-work
  lookups are free; the response is saved per record under
  ``corpus/raw/<id>/openalex.json`` so every candidate points at its own raw file.
- ``--batched``: one ``/works?filter=doi:a|b|...&per-page=50`` call per 50 DOIs
  first (it draws on the small daily list budget). It is used only to learn which
  DOIs OpenAlex knows; the batch response is saved under the first record's raw
  folder as ``openalex_batch*.json``. Records it does not list are then not
  looked up singly; records it lists are looked up singly as above, so the
  evidence stays per record.
- No title search (it costs the daily budget), no key, no mailto, and any notice
  in the response asking for an email address is ignored (R5).

Parsing (R2): every text field comes from the saved raw JSON through
``textcanon.canonicalise``. The abstract is rebuilt from
``abstract_inverted_index`` by position; the positions must run 0..n-1 with no gap
and no duplicate, otherwise the abstract is not given (``abstract_error`` in the
candidate). The rebuilt string joins the words with single spaces (transform
``inverted_index_rebuilt``); canonicalisation kind is ``html`` when the string
contains a tag or an entity, otherwise ``text`` (the field's ``kind`` key).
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

SOURCE = 'openalex'
API = os.environ.get('SOTA_OPENALEX_API') or 'https://api.openalex.org'   # tests only
ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
CORPUS = pathlib.Path(os.environ.get('SOTA_CORPUS_DIR') or (ROOT / 'corpus'))
if not CORPUS.is_absolute():
    CORPUS = ROOT / CORPUS
ACCEPT = 'application/json'
BATCH_SIZE = 50

_MARKUP_RE = re.compile(r'<\s*/?\s*[A-Za-z][A-Za-z0-9:-]*\b[^<>]*>|&(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);')
_ARXIV_ABS_RE = re.compile(r'arxiv\.org/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})(v\d+)?', re.I)
_ARXIV_DOI_RE = re.compile(r'^10\.48550/arxiv\.(.+)$', re.I)
_SUFFIXES = {'jr', 'jr.', 'sr', 'sr.', 'ii', 'iii', 'iv'}


class InvertedIndexError(ValueError):
    pass


# --------------------------------------------------------------------------- helpers

def raw_dir(record_id):
    return CORPUS / 'raw' / record_id


def candidates_path(record_id):
    return CORPUS / 'candidates' / record_id / f'{SOURCE}.json'


def record_doi(record):
    return compare.normalise_doi((record.get('file_fields') or {}).get('doi') or '')


def work_url(doi):
    return f'{API}/works/doi:' + urllib.parse.quote(doi, safe='/')


def batch_url(dois):
    flt = 'doi:' + '|'.join(urllib.parse.quote(d, safe='/') for d in dois)
    return f'{API}/works?filter={flt}&per-page={BATCH_SIZE}'


def _sha(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def text_kind(s):
    """'html' when the string carries a tag or an entity, else 'text'."""
    return 'html' if _MARKUP_RE.search(s or '') else 'text'


def canon(raw):
    """(text, transforms, kind) of a plain JSON string value (spec 7.2)."""
    kind = text_kind(raw)
    text, transforms = textcanon.canonicalise(raw, kind)
    return text, transforms, kind


def rebuild_abstract(inv):
    """Rebuild the abstract text from an inverted index {word: [positions]}.

    Positions must run 0..n-1 with no gap or duplicate (raises InvertedIndexError).
    Words are joined with single spaces."""
    if not isinstance(inv, dict) or not inv:
        raise InvertedIndexError('empty or not an object')
    slots = {}
    for word, positions in inv.items():
        if not isinstance(positions, list) or not positions:
            raise InvertedIndexError('bad position list')
        for p in positions:
            if not isinstance(p, int) or isinstance(p, bool) or p < 0:
                raise InvertedIndexError(f'bad position {p!r}')
            if p in slots:
                raise InvertedIndexError(f'duplicate position {p}')
            slots[p] = word
    n = len(slots)
    if max(slots) != n - 1:
        missing = next(i for i in range(n) if i not in slots)
        raise InvertedIndexError(f'gap at position {missing} (n={n}, max={max(slots)})')
    return ' '.join(slots[i] for i in range(n))


def split_name(name):
    """{family, given} from one author name string (no text is changed).

    "Family, Given" splits at the comma; otherwise the last token is the family
    name (a trailing Jr./Sr./II/III/IV stays with it)."""
    name = (name or '').strip()
    if not name:
        return None, None
    if ',' in name:
        fam, given = name.split(',', 1)
        fam, given = fam.strip(), given.strip()
        if fam and given and given.lower() not in _SUFFIXES:
            return {'family': fam, 'given': given}, 'comma_split'
    toks = name.split()
    if len(toks) == 1:
        return {'family': toks[0], 'given': ''}, 'single_token'
    k = len(toks) - 1
    if toks[k].lower().rstrip(',') in _SUFFIXES and k >= 2:
        k -= 1
    return {'family': ' '.join(toks[k:]), 'given': ' '.join(toks[:k])}, 'last_token_family'


def arxiv_id_from(url):
    m = _ARXIV_ABS_RE.search(url or '')
    return m.group(1) if m else None


def _field(value, pointer, transforms=None, **extra):
    d = {'value': value, 'pointer': pointer, 'transforms': list(transforms or [])}
    d.update(extra)
    return d


def _short(oa_id):
    return (oa_id or '').rstrip('/').rsplit('/', 1)[-1] or None


# --------------------------------------------------------------------------- fetch

def fetch(record, use_cache=True):
    """Fetch the record's OpenAlex work by DOI. Returns [raw paths] ([] without DOI)."""
    doi = record_doi(record)
    if not doi:
        return []
    rid = record['record_id']
    res = httpraw.get(work_url(doi), record_id=rid, source=SOURCE, dest_dir=raw_dir(rid),
                      use_cache=use_cache, accept=ACCEPT)
    return [res['path']]


def fetch_batch(records, use_cache=True):
    """Batched filter=doi: lookup (--batched). Returns (set of DOIs listed, [paths])."""
    with_doi = [(r, record_doi(r)) for r in records if record_doi(r)]
    listed, paths = set(), []
    for i in range(0, len(with_doi), BATCH_SIZE):
        chunk = with_doi[i:i + BATCH_SIZE]
        rid = chunk[0][0]['record_id']
        res = httpraw.get(batch_url([d for _, d in chunk]), record_id=rid,
                          source=SOURCE + '_batch', dest_dir=raw_dir(rid),
                          use_cache=use_cache, accept=ACCEPT)
        paths.append(res['path'])
        if res['meta'].get('classification') != 'OK':
            listed.update(d for _, d in chunk)        # unknown: fall back to single lookups
            continue
        try:
            data = json.loads(pathlib.Path(res['path']).read_text(encoding='utf-8'))
            for w in data.get('results') or []:
                listed.add(compare.normalise_doi(w.get('doi') or ''))
            if (data.get('meta') or {}).get('count', 0) > BATCH_SIZE:
                listed.update(d for _, d in chunk)
        except Exception:
            listed.update(d for _, d in chunk)
    return listed, paths


# --------------------------------------------------------------------------- parse

def _meta_of(raw_path):
    mp = pathlib.Path(str(raw_path) + '.meta.json')
    try:
        return json.loads(mp.read_text(encoding='utf-8'))
    except Exception:
        return {}


def parse(raw_path, record):
    """Candidates dict (spec 5.2) from a saved /works/doi: response."""
    raw_path = pathlib.Path(raw_path)
    meta = _meta_of(raw_path)
    body = raw_path.read_bytes() if raw_path.is_file() else b''
    cand = {
        'record_id': record['record_id'],
        'source': SOURCE,
        'raw_path': httpraw.relpath(raw_path),
        'raw_sha256': hashlib.sha256(body).hexdigest(),
        'classification': meta.get('classification') or ('OK' if body else 'ERROR'),
        'http_status': meta.get('http_status'),
        'url': meta.get('url'),
        'identity': {'matched_by': 'doi', 'title_similarity': None},
        'fields': {},
    }
    if cand['classification'] != 'OK':
        return cand
    try:
        w = json.loads(body.decode('utf-8'))
    except Exception as e:
        cand['classification'] = 'ERROR'
        cand['error'] = f'JSON: {type(e).__name__}'
        return cand
    if not isinstance(w, dict) or not w.get('id'):
        cand['classification'] = 'NOT_FOUND'
        return cand

    f = cand['fields']
    cand['openalex_id'] = _short(w.get('id'))

    # title
    raw_title = w.get('title') if w.get('title') is not None else w.get('display_name')
    ptr = '$.title' if w.get('title') is not None else '$.display_name'
    if isinstance(raw_title, str) and raw_title.strip():
        t, tr, kind = canon(raw_title)
        if t:
            f['title'] = _field(t, ptr, tr, kind=kind, text_sha256=_sha(t))

    # abstract
    inv = w.get('abstract_inverted_index')
    if inv:
        try:
            rebuilt = rebuild_abstract(inv)
            a, tr, kind = canon(rebuilt)
            if a:
                f['abstract'] = _field(a, '$.abstract_inverted_index',
                                       ['inverted_index_rebuilt'] + tr, kind=kind,
                                       text_sha256=_sha(a), words=len(rebuilt.split(' ')))
        except InvertedIndexError as e:
            cand['abstract_error'] = f'inverted index: {e}'

    # authors
    authors, a_tr = [], set()
    for i, au in enumerate(w.get('authorships') or []):
        raw_name = au.get('raw_author_name')
        key = 'raw_author_name'
        if not (isinstance(raw_name, str) and raw_name.strip()):
            raw_name = (au.get('author') or {}).get('display_name')
            key = 'author.display_name'
        if not (isinstance(raw_name, str) and raw_name.strip()):
            continue
        name, ntr = canon(raw_name)[:2]
        parts, how = split_name(name)
        if parts:
            authors.append(parts)
            a_tr.update(ntr)
            a_tr.add(how)
    if authors:
        f['authors'] = _field(authors, '$.authorships[*].raw_author_name|author.display_name',
                              sorted(a_tr))

    # year
    if isinstance(w.get('publication_year'), int):
        f['year'] = _field(w['publication_year'], '$.publication_year')

    # venue, issn, source id
    src = ((w.get('primary_location') or {}).get('source')) or {}
    if isinstance(src.get('display_name'), str) and src['display_name'].strip():
        v, tr, kind = canon(src['display_name'])
        if v:
            f['venue'] = _field(v, '$.primary_location.source.display_name', tr, kind=kind)
    issns = []
    for x in (src.get('issn') or []) + ([src['issn_l']] if src.get('issn_l') else []):
        if isinstance(x, str) and x and x not in issns:
            issns.append(x)
    if issns:
        f['issn'] = _field(issns, '$.primary_location.source.issn|issn_l')
    if src.get('id'):
        f['openalex_source_id'] = _field(_short(src['id']), '$.primary_location.source.id',
                                         ['last_url_segment'])

    # type
    if w.get('type'):
        f['type'] = _field(w['type'], '$.type')
        if w.get('type_crossref'):
            f['type']['type_crossref'] = w['type_crossref']

    # doi
    if w.get('doi'):
        f['doi'] = _field(compare.normalise_doi(w['doi']), '$.doi', ['doi_url_prefix_removed', 'lowercased'])

    # landing page
    pl = w.get('primary_location') or {}
    if pl.get('landing_page_url'):
        f['landing_url'] = _field(pl['landing_page_url'], '$.primary_location.landing_page_url')

    # open-access PDFs: best_oa_location first, then locations in order
    pdfs, ptrs = [], []
    best = w.get('best_oa_location') or {}
    if best.get('pdf_url'):
        pdfs.append(best['pdf_url'])
        ptrs.append('$.best_oa_location.pdf_url')
    for i, loc in enumerate(w.get('locations') or []):
        if loc.get('is_oa') and loc.get('pdf_url') and loc['pdf_url'] not in pdfs:
            pdfs.append(loc['pdf_url'])
            ptrs.append(f'$.locations[{i}].pdf_url')
    if pdfs:
        f['oa_pdf_urls'] = _field(pdfs, '|'.join(ptrs))

    # arXiv id
    arx, aptr = None, None
    m = _ARXIV_DOI_RE.match(compare.normalise_doi(w.get('doi') or ''))
    if m:
        arx, aptr = m.group(1), '$.doi'
    if not arx:
        for i, loc in enumerate(w.get('locations') or []):
            for k in ('landing_page_url', 'pdf_url'):
                a = arxiv_id_from(loc.get(k))
                if a:
                    arx, aptr = a, f'$.locations[{i}].{k}'
                    break
            if arx:
                break
    if arx:
        f['arxiv_id'] = _field(arx, aptr, ['arxiv_id_extracted'])

    # pmid
    pmid = (w.get('ids') or {}).get('pmid')
    if pmid:
        f['pmid'] = _field(_short(pmid), '$.ids.pmid', ['last_url_segment'])

    # identity: matched by DOI; similarity to the file title is recorded only
    file_title = (record.get('file_fields') or {}).get('title') or ''
    if 'title' in f and file_title:
        cand['identity']['title_similarity'] = round(compare.title_similarity(f['title']['value'], file_title), 4)
    return cand


def write_candidates(cand):
    p = candidates_path(cand['record_id'])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f'.{os.getpid()}.part')
    tmp.write_text(json.dumps(cand, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, p)
    return p


# --------------------------------------------------------------------------- CLI

def load_records(path=None):
    path = path or (CORPUS / 'records_input.json')
    return json.loads(pathlib.Path(path).read_text(encoding='utf-8'))


def run(records, use_cache=True, batched=False):
    summary = {'source': SOURCE, 'records': len(records), 'no_doi': 0, 'fetched': 0,
               'OK': 0, 'BLOCKED': 0, 'NOT_FOUND': 0, 'UNREACHABLE': 0, 'ERROR': 0,
               'title': 0, 'abstract': 0, 'abstract_index_errors': 0, 'authors': 0,
               'oa_pdf': 0, 'arxiv_id': 0, 'pmid': 0, 'title_similarity_below_0_95': 0,
               'not_in_batch': 0}
    listed = None
    if batched:
        listed, _ = fetch_batch(records, use_cache=use_cache)
    for rec in records:
        doi = record_doi(rec)
        if not doi:
            summary['no_doi'] += 1
            continue
        if listed is not None and doi not in listed:
            summary['not_in_batch'] += 1
            continue
        paths = fetch(rec, use_cache=use_cache)
        summary['fetched'] += 1
        cand = parse(paths[0], rec)
        write_candidates(cand)
        cls = cand['classification']
        summary[cls] = summary.get(cls, 0) + 1
        f = cand['fields']
        for k, name in (('title', 'title'), ('abstract', 'abstract'), ('authors', 'authors'),
                        ('oa_pdf_urls', 'oa_pdf'), ('arxiv_id', 'arxiv_id'), ('pmid', 'pmid')):
            if k in f:
                summary[name] += 1
        if cand.get('abstract_error'):
            summary['abstract_index_errors'] += 1
        ts = cand['identity'].get('title_similarity')
        if ts is not None and ts < 0.95:
            summary['title_similarity_below_0_95'] += 1
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description='OpenAlex source (S3)')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--no-cache', action='store_true')
    ap.add_argument('--batched', action='store_true')
    ap.add_argument('--records', help='records_input.json (default corpus/records_input.json)')
    a = ap.parse_args(argv)
    records = load_records(a.records)
    if a.ids:
        want = [x.strip() for x in a.ids.split(',') if x.strip()]
        by_id = {r['record_id']: r for r in records}
        unknown = [x for x in want if x not in by_id]
        if unknown:
            print(json.dumps({'source': SOURCE, 'error': 'unknown ids', 'count': len(unknown)}))
            return 2
        records = [by_id[x] for x in want]
    summary = run(records, use_cache=not a.no_cache, batched=a.batched)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
