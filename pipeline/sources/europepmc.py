"""Europe PMC source (work package S2; spec 5.3, 7.1, 7.2).

    fetch(record, use_cache=True) -> [raw paths]
    parse(raw_path, record)       -> candidates dict (spec 5.2)
    CLI: --ids R0001,R0002 | --all     (prints a one-line JSON summary, counts only)

Requests (all through httpraw, host www.ebi.ac.uk):
- a record with a DOI:   search?query=DOI:"<doi>"&resultType=core&format=json
- a record without one:  search?query=TITLE:"<title>"&resultType=core&format=json,
  every hit passed through the identity gate (7.1) in code.

Parsing: the JSON is read with json; ``title`` and ``abstractText`` are HTML
fragments and go through ``textcanon.canonicalise(..., 'html')``. Other fields are
copied from the JSON values unchanged. Every field carries a JSON-path pointer into
the saved raw response and the transforms applied.

Identity gate for title-search hits: the record file has no authors, so the
reference first author is taken from another source's candidate of the same record
that was matched by DOI, arXiv id or URL (never by a title search). Without such a
reference the hit fails the gate and is rejected (listed under ``rejected``).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import json
import os
import re
import urllib.parse

import compare
import httpraw
import textcanon

SOURCE = 'europepmc'
HOST = 'www.ebi.ac.uk'
BASE = 'https://www.ebi.ac.uk/europepmc/webservices/rest/search'
ACCEPT = 'application/json'
ROOT = pathlib.Path(__file__).resolve().parent.parent.parent

# Preference among several hits for the same DOI: MEDLINE, then PMC, then the rest.
_SOURCE_PREF = {'MED': 0, 'PMC': 1}
OA_CODES = ('OA', 'F')
_ARXIV_DOI = re.compile(r'^10\.48550/arxiv\.(.+)$', re.I)


# --------------------------------------------------------------------------- paths

def corpus_dir():
    d = os.environ.get('SOTA_CORPUS_DIR')
    p = pathlib.Path(d) if d else ROOT / 'corpus'
    return p if p.is_absolute() else ROOT / p


def raw_dir(record_id):
    return corpus_dir() / 'raw' / record_id


def candidate_path(record_id):
    return corpus_dir() / 'candidates' / record_id / f'{SOURCE}.json'


# --------------------------------------------------------------------------- requests

def _file(record):
    return record.get('file_fields') or {}


def record_doi(record):
    return compare.normalise_doi(_file(record).get('doi'))


def doi_url(doi):
    q = 'DOI:"%s"' % doi
    return BASE + '?' + urllib.parse.urlencode(
        {'query': q, 'resultType': 'core', 'format': 'json'}, quote_via=urllib.parse.quote)


def _title_query_text(title):
    # Europe PMC phrase query: double quotes and backslashes cannot appear inside it
    t = re.sub(r'["\\]', ' ', title or '')
    return re.sub(r'\s+', ' ', t).strip()


def title_url(title):
    q = 'TITLE:"%s"' % _title_query_text(title)
    return BASE + '?' + urllib.parse.urlencode(
        {'query': q, 'resultType': 'core', 'format': 'json'}, quote_via=urllib.parse.quote)


def fetch(record, use_cache=True):
    """Fetch the Europe PMC search response for one record. Returns [raw paths]."""
    rid = record['record_id']
    doi = record_doi(record)
    if doi:
        url = doi_url(doi)
    else:
        title = _title_query_text(_file(record).get('title'))
        if not title:
            return []
        url = title_url(title)
    res = httpraw.get(url, record_id=rid, source=SOURCE, dest_dir=raw_dir(rid),
                      use_cache=use_cache, accept=ACCEPT)
    return [res['path']]


# --------------------------------------------------------------------------- parsing

def _meta(raw_path):
    mp = pathlib.Path(str(raw_path) + '.meta.json')
    try:
        return json.loads(mp.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _mode(meta):
    """'doi' or 'title_search', from the request URL in the sidecar."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(meta.get('url') or '').query).get('query', [''])[0]
    return 'title_search' if q.startswith('TITLE:') else 'doi'


def _results(data):
    rl = data.get('resultList') if isinstance(data, dict) else None
    res = rl.get('result') if isinstance(rl, dict) else None
    return res if isinstance(res, list) else []


def _year(v):
    try:
        return int(str(v).strip()[:4])
    except (TypeError, ValueError):
        return None


def _authors(hit):
    al = hit.get('authorList')
    lst = al.get('author') if isinstance(al, dict) else None
    out = []
    for a in lst or []:
        if not isinstance(a, dict):
            continue
        if a.get('lastName'):
            out.append({'family': a['lastName'], 'given': a.get('firstName') or ''})
        elif a.get('collectiveName'):
            out.append({'family': a['collectiveName'], 'given': ''})
        elif a.get('fullName'):
            out.append({'family': a['fullName'], 'given': ''})
    return out


def _canon_html(value):
    text, transforms = textcanon.canonicalise(value, 'html')
    return text, transforms


def _plain(hit, i, key):
    """Title/abstract from the HTML fragment, or None."""
    v = hit.get(key)
    if not isinstance(v, str) or not v.strip():
        return None
    text, transforms = _canon_html(v)
    if not text:
        return None
    return {'value': text, 'pointer': f'$.resultList.result[{i}].{key}', 'transforms': transforms}


def _fields(hit, i):
    p = f'$.resultList.result[{i}]'
    f = {}
    for key, name in (('title', 'title'), ('abstractText', 'abstract')):
        v = _plain(hit, i, key)
        if v:
            f[name] = v
    au = _authors(hit)
    if au:
        f['authors'] = {'value': au, 'pointer': f'{p}.authorList.author', 'transforms': []}
    y = _year(hit.get('pubYear'))
    if y is not None:
        f['year'] = {'value': y, 'pointer': f'{p}.pubYear', 'transforms': ['int']}
    ji = hit.get('journalInfo') if isinstance(hit.get('journalInfo'), dict) else {}
    j = ji.get('journal') if isinstance(ji.get('journal'), dict) else {}
    if j.get('title'):
        f['venue'] = {'value': j['title'], 'pointer': f'{p}.journalInfo.journal.title',
                      'transforms': []}
    issn, ptrs = [], []
    for k in ('issn', 'essn'):
        if j.get(k) and j[k] not in issn:
            issn.append(j[k])
            ptrs.append(f'{p}.journalInfo.journal.{k}')
    if issn:
        f['issn'] = {'value': issn, 'pointer': ' | '.join(ptrs), 'transforms': []}
    ptl = hit.get('pubTypeList') if isinstance(hit.get('pubTypeList'), dict) else {}
    pts = ptl.get('pubType')
    if isinstance(pts, str):
        pts = [pts]
    if pts:
        f['type'] = {'value': pts[0], 'pointer': f'{p}.pubTypeList.pubType[0]', 'transforms': []}
    if hit.get('doi'):
        f['doi'] = {'value': hit['doi'], 'pointer': f'{p}.doi', 'transforms': []}
        m = _ARXIV_DOI.match(hit['doi'])
        if m:
            f['arxiv_id'] = {'value': m.group(1), 'pointer': f'{p}.doi',
                             'transforms': ['arxiv_id_from_doi']}
    if hit.get('pmid'):
        f['pmid'] = {'value': str(hit['pmid']), 'pointer': f'{p}.pmid', 'transforms': []}
    ful = hit.get('fullTextUrlList') if isinstance(hit.get('fullTextUrlList'), dict) else {}
    urls, uptr = [], []
    for k, u in enumerate(ful.get('fullTextUrl') or []):
        if not isinstance(u, dict):
            continue
        # OA = open access, F = free to read (Europe PMC availability codes)
        if (u.get('availabilityCode') in OA_CODES and (u.get('documentStyle') or '').lower() == 'pdf'
                and u.get('url') and u['url'] not in urls):
            urls.append(u['url'])
            uptr.append(f'{p}.fullTextUrlList.fullTextUrl[{k}].url')
    if urls:
        f['oa_pdf_urls'] = {'value': urls, 'pointer': ' | '.join(uptr), 'transforms': []}
    return f


def _reference(record):
    """Reference for the identity gate: file title and year, and the first author of
    another source's candidate matched by DOI, arXiv id or URL."""
    ff = _file(record)
    ref = {'title': ff.get('title') or '', 'year': ff.get('year'), 'authors': []}
    cdir = candidate_path(record['record_id']).parent
    if cdir.is_dir():
        for cp in sorted(cdir.glob('*.json')):
            if cp.stem == SOURCE:
                continue
            try:
                c = json.loads(cp.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if (c.get('identity') or {}).get('matched_by') not in ('doi', 'arxiv', 'url'):
                continue
            au = ((c.get('fields') or {}).get('authors') or {}).get('value') or []
            if au and isinstance(au[0], dict) and au[0].get('family'):
                ref['authors'] = [au[0]]
                ref['author_source'] = c.get('source') or cp.stem
                break
    return ref


def parse(raw_path, record):
    """Candidates dict (spec 5.2) for one saved Europe PMC response."""
    raw_path = pathlib.Path(raw_path)
    meta = _meta(raw_path)
    mode = _mode(meta)
    cand = {
        'record_id': record['record_id'],
        'source': SOURCE,
        'raw_path': httpraw.relpath(raw_path),
        'raw_sha256': meta.get('sha256'),
        'classification': meta.get('classification') or 'ERROR',
        'identity': {'matched_by': mode, 'title_similarity': None},
        'fields': {},
    }
    if cand['classification'] != 'OK':
        return cand
    try:
        data = json.loads(raw_path.read_bytes().decode('utf-8'))
    except (OSError, ValueError) as e:
        cand['classification'] = 'ERROR'
        cand['error'] = f'unparseable JSON: {type(e).__name__}'
        return cand
    hits = _results(data)
    cand['hit_count'] = data.get('hitCount') if isinstance(data, dict) else None
    file_title = _file(record).get('title') or ''

    chosen = None
    if mode == 'doi':
        doi = record_doi(record)
        ok = [(i, h) for i, h in enumerate(hits)
              if isinstance(h, dict) and compare.normalise_doi(h.get('doi')) == doi]
        if ok:
            # prefer MEDLINE/PMC, then a hit with an abstract, then the first
            ok.sort(key=lambda t: (_SOURCE_PREF.get(t[1].get('source'), 9),
                                   0 if t[1].get('abstractText') else 1, t[0]))
            chosen = ok[0]
        cand['doi_hits'] = len(ok)
    else:
        ref = _reference(record)
        rejected = []
        for i, h in enumerate(hits):
            if not isinstance(h, dict):
                continue
            t = _plain(h, i, 'title')
            c = {'title': t['value'] if t else '', 'authors': _authors(h),
                 'year': _year(h.get('pubYear'))}
            passed, info = compare.identity_gate(c, ref)
            if passed and chosen is None:
                chosen = (i, h)
                cand['identity']['gate'] = info
            elif not passed:
                info = dict(info)
                info.update({'index': i, 'id': h.get('id'), 'src': h.get('source')})
                if not ref['authors']:
                    info['reason'] = 'no reference first author'
                rejected.append(info)
        if rejected:
            cand['rejected'] = rejected
        if ref.get('author_source'):
            cand['identity']['reference_author_source'] = ref['author_source']

    if chosen is None:
        cand['classification'] = 'NOT_FOUND'
        return cand
    i, hit = chosen
    cand['identity']['result_index'] = i
    cand['identity']['result_source'] = hit.get('source')
    cand['identity']['result_id'] = hit.get('id')
    cand['fields'] = _fields(hit, i)
    t = cand['fields'].get('title')
    if t and file_title:
        cand['identity']['title_similarity'] = round(compare.title_similarity(t['value'], file_title), 4)
    return cand


# --------------------------------------------------------------------------- CLI

def load_records(ids=None):
    p = ROOT / 'corpus' / 'records_input.json'
    recs = json.loads(p.read_text(encoding='utf-8'))
    if ids is None:
        return recs
    want = set(ids)
    out = [r for r in recs if r['record_id'] in want]
    missing = want - {r['record_id'] for r in out}
    if missing:
        raise SystemExit(json.dumps({'error': 'unknown ids', 'ids': sorted(missing)}))
    return out


def write_candidate(cand):
    p = candidate_path(cand['record_id'])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f'.{os.getpid()}.part')
    tmp.write_text(json.dumps(cand, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, p)


def run(records, use_cache=True):
    s = {'source': SOURCE, 'records': 0, 'doi_queries': 0, 'title_queries': 0,
         'with_title': 0, 'with_abstract': 0, 'with_oa_pdf': 0, 'found': 0,
         'not_found': 0, 'rejected_hits': 0, 'BLOCKED': 0, 'UNREACHABLE': 0, 'ERROR': 0,
         'skipped_no_query': 0}
    for rec in records:
        s['records'] += 1
        if record_doi(rec):
            s['doi_queries'] += 1
        paths = fetch(rec, use_cache=use_cache)
        if not paths:
            s['skipped_no_query'] += 1
            continue
        if not record_doi(rec):
            s['title_queries'] += 1
        cand = parse(paths[0], rec)
        write_candidate(cand)
        cls = cand['classification']
        if cls in ('BLOCKED', 'UNREACHABLE', 'ERROR'):
            s[cls] += 1
        elif cls == 'NOT_FOUND':
            s['not_found'] += 1
        else:
            s['found'] += 1
        s['rejected_hits'] += len(cand.get('rejected') or [])
        f = cand['fields']
        s['with_title'] += 'title' in f
        s['with_abstract'] += 'abstract' in f
        s['with_oa_pdf'] += 'oa_pdf_urls' in f
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description='Europe PMC source (S2)')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--no-cache', action='store_true')
    a = ap.parse_args(argv)
    ids = None if a.all else [x.strip() for x in a.ids.split(',') if x.strip()]
    print(json.dumps(run(load_records(ids), use_cache=not a.no_cache), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
