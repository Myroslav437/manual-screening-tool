"""Crossref source (S1; spec 5.3, 6 S1, 7.1, 7.2).

    fetch(record, use_cache=True) -> [raw paths]
    parse(raw_path, record) -> candidates dict (5.2)
    CLI: --ids R0001,R0002 | --all  [--no-cache]

Records with a DOI: ``GET https://api.crossref.org/works/<doi>`` -> corpus/raw/<id>/crossref.json.

Records without a DOI: ``GET /works?query.bibliographic=<file title>&rows=5`` (saved as
crossref.json), then the 7.1 identity gate on every item (title similarity >= 0.95, same
first-author family name, year within +-1). The reference first author comes from the
record itself or, because Milad's file has no author column, from another source's
candidate for the same record that was matched by DOI, URL or arXiv id (never by a title
search). The gate inputs and outcome are saved in corpus/raw/<id>/crossref_gate.json, so
that ``parse`` is deterministic. Only a passing item is fetched as ``/works/<doi>``
(crossref_2.json) and becomes a candidate with ``matched_by: "title_search"``; otherwise
the candidate is written with empty ``fields`` and ``identity.rejected: true``.

Pointers are JSON paths into the raw file (``$.message.title[0]``,
``$.message.issued.date-parts[0][0]``); keys never contain dots, so a plain split on
``.`` and ``[n]`` resolves them. ``raw_path`` is relative to sota_screening/.

The helpers in this module are shared with sources/datacite.py (same owner).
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

SOURCE = 'crossref'
API = 'https://api.crossref.org/works/'
ACCEPT = 'application/json'
ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
SEARCH_ROWS = 5

# DOI prefixes registered with DataCite, not Crossref (handled by datacite.py).
DATACITE_PREFIXES = ('10.48550', '10.5281')


# --------------------------------------------------------------------------- shared helpers

def corpus_dir():
    """The corpus directory written by the source scripts (env override for tests)."""
    d = os.environ.get('SOTA_PIPELINE_CORPUS_DIR')
    return pathlib.Path(d) if d else ROOT / 'corpus'


def raw_dir(record_id):
    return corpus_dir() / 'raw' / record_id


def cand_path(record_id, source):
    return corpus_dir() / 'candidates' / record_id / f'{source}.json'


def load_records():
    p = corpus_dir() / 'records_input.json'
    if not p.is_file():
        p = ROOT / 'corpus' / 'records_input.json'
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def record_doi(record):
    return compare.normalise_doi((record.get('file_fields') or {}).get('doi') or '')


def quote_doi(doi):
    return urllib.parse.quote(doi, safe='/:;()[]._-')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            h.update(chunk)
    return h.hexdigest()


def read_meta(raw_path):
    p = pathlib.Path(str(raw_path) + '.meta.json')
    if not p.is_file():
        return {}
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def read_json(raw_path):
    with open(raw_path, encoding='utf-8') as f:
        return json.load(f)


def resolve(obj, pointer):
    """Value at a JSON path such as $.message.title[0] or $.data.attributes.date-parts[0][0]."""
    if not pointer.startswith('$'):
        raise ValueError(pointer)
    cur = obj
    for part in re.findall(r'\.([^.\[\]]+)|\[(\d+)\]', pointer[1:]):
        k, i = part
        if k:
            cur = cur[k]
        else:
            cur = cur[int(i)]
    return cur


def write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f'.{os.getpid()}.part')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write('\n')
    os.replace(tmp, path)


def text_field(raw, pointer, kind):
    """{value, pointer, transforms} for a text value, or None if it is empty."""
    if not isinstance(raw, str):
        return None
    text, transforms = textcanon.canonicalise(raw, kind)
    if not text:
        return None
    return {'value': text, 'pointer': pointer, 'transforms': [f'kind:{kind}'] + transforms}


def name_part(raw):
    """A name part: whitespace collapsed only (7.2 step 6)."""
    if not isinstance(raw, str):
        return None, []
    text, tr = textcanon.canonicalise(raw, 'text')
    return (text or None), tr


_MARKUP_RE = re.compile(r'</?(?:p|i|b|em|strong|sub|sup|br|span|div|a|ul|ol|li|h[1-6])\b[^<>]*>'
                        r'|&(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#x[0-9A-Fa-f]+);')


def kind_for_plain(raw):
    """'html' when a plain-text API value carries HTML tags or entities, else 'text'."""
    return 'html' if isinstance(raw, str) and _MARKUP_RE.search(raw) else 'text'


def classification_of(raw_path):
    return read_meta(raw_path).get('classification') or 'ERROR'


def empty_candidate(record, source, raw_path, classification, identity):
    return {
        'record_id': record['record_id'],
        'source': source,
        'raw_path': httpraw.relpath(raw_path) if raw_path else None,
        'raw_sha256': sha256_file(raw_path) if raw_path and pathlib.Path(raw_path).is_file() else None,
        'classification': classification,
        'identity': identity,
        'fields': {},
    }


def reference_for_gate(record, own_source):
    """Reference for the 7.1 identity gate: the file's title and year, and a first author.

    The first author comes from the record (if it carries ``authors``) or from another
    source's candidate for the same record matched by doi/url/arxiv (never by a title
    search), in a fixed source order, so that the choice is reproducible."""
    ff = record.get('file_fields') or {}
    ref = {'title': ff.get('title') or '', 'year': ff.get('year'), 'first_family': None,
           'first_author_from': None}
    if record.get('authors'):
        a = record['authors'][0]
        ref['first_family'] = compare._family_of(a)
        ref['first_author_from'] = 'record'
        return ref
    cdir = corpus_dir() / 'candidates' / record['record_id']
    if not cdir.is_dir():
        return ref
    for p in sorted(cdir.glob('*.json')):
        src = p.stem
        if src in (own_source, 'crossref', 'datacite'):
            continue
        try:
            with open(p, encoding='utf-8') as f:
                c = json.load(f)
        except Exception:
            continue
        ident = c.get('identity') or {}
        if ident.get('matched_by') not in ('doi', 'url', 'arxiv') or ident.get('rejected'):
            continue
        au = ((c.get('fields') or {}).get('authors') or {}).get('value') or []
        fam = compare._family_of(au[0]) if au else ''
        if fam:
            ref['first_family'] = fam
            ref['first_author_from'] = src
            return ref
    return ref


def cli(fetch_fn, parse_fn, source, select=None, argv=None):
    """Shared CLI: --ids|--all [--no-cache]; prints a one-line JSON summary of counts."""
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--no-cache', action='store_true')
    a = ap.parse_args(argv)
    records = load_records()
    if a.ids:
        want = [x.strip() for x in a.ids.split(',') if x.strip()]
        by_id = {r['record_id']: r for r in records}
        missing = [x for x in want if x not in by_id]
        if missing:
            print(json.dumps({'source': source, 'error': 'unknown ids', 'count': len(missing)}))
            return 2
        records = [by_id[x] for x in want]
    counts = {'source': source, 'records': len(records), 'attempted': 0, 'skipped': 0,
              'OK': 0, 'BLOCKED': 0, 'NOT_FOUND': 0, 'UNREACHABLE': 0, 'ERROR': 0,
              'rejected_by_gate': 0, 'with_title': 0, 'with_abstract': 0, 'with_authors': 0,
              'with_oa_pdf': 0, 'errors': 0}
    for rec in records:
        if select is not None and not select(rec):
            counts['skipped'] += 1
            continue
        counts['attempted'] += 1
        try:
            cand = run_record(rec, fetch_fn, parse_fn, source, use_cache=not a.no_cache)
        except Exception as e:                      # noqa: BLE001 - report and continue
            counts['errors'] += 1
            sys.stderr.write(f'{rec["record_id"]}: {type(e).__name__}: {str(e)[:160]}\n')
            continue
        cls = cand.get('classification') or 'ERROR'
        counts[cls] = counts.get(cls, 0) + 1
        if (cand.get('identity') or {}).get('rejected'):
            counts['rejected_by_gate'] += 1
        f = cand.get('fields') or {}
        counts['with_title'] += 'title' in f
        counts['with_abstract'] += 'abstract' in f
        counts['with_authors'] += 'authors' in f
        counts['with_oa_pdf'] += bool((f.get('oa_pdf_urls') or {}).get('value'))
    print(json.dumps(counts, ensure_ascii=False))
    return 0 if counts['errors'] == 0 else 1


def run_record(record, fetch_fn, parse_fn, source, use_cache=True):
    """Fetch, parse the main raw file and write corpus/candidates/<id>/<source>.json."""
    paths = fetch_fn(record, use_cache=use_cache)
    main = main_raw(paths, source)
    if main is None:
        cand = empty_candidate(record, source, None, 'ERROR',
                               {'matched_by': None, 'title_similarity': None})
    else:
        cand = parse_fn(main, record)
    write_json(cand_path(record['record_id'], source), cand)
    return cand


def main_raw(paths, source):
    """The raw file a candidate is built from: the last single-work response fetched."""
    for p in reversed(paths or []):
        name = pathlib.Path(p).name
        if name.startswith(source) and not name.endswith('_gate.json'):
            return p
    return None


# --------------------------------------------------------------------------- Crossref

def work_url(doi):
    return API + quote_doi(doi)


def search_url(title):
    q = urllib.parse.urlencode({'query.bibliographic': title, 'rows': str(SEARCH_ROWS)})
    return 'https://api.crossref.org/works?' + q


def _gate_path(record_id):
    return raw_dir(record_id) / 'crossref_gate.json'


def _item_ident(item):
    """(title, authors, year) of a Crossref work item, canonicalised for the gate."""
    t = (item.get('title') or [None])[0]
    title = textcanon.canonicalise(t, 'jats')[0] if isinstance(t, str) else ''
    authors = [{'family': a.get('family') or a.get('name') or '', 'given': a.get('given') or ''}
               for a in (item.get('author') or [])]
    year = _year_of(item)[0]
    return title, authors, year


def _year_of(msg):
    for k in ('issued', 'published', 'published-print', 'published-online', 'created'):
        dp = ((msg.get(k) or {}).get('date-parts') or [[None]])
        if dp and dp[0] and isinstance(dp[0][0], int):
            return dp[0][0], k
    return None, None


def fetch(record, use_cache=True):
    rid = record['record_id']
    dest = raw_dir(rid)
    doi = record_doi(record)
    if doi:
        r = httpraw.get(work_url(doi), record_id=rid, source=SOURCE, dest_dir=dest,
                        use_cache=use_cache, accept=ACCEPT)
        return [r['path']]
    title = (record.get('file_fields') or {}).get('title') or ''
    if not title.strip():
        return []
    r = httpraw.get(search_url(title), record_id=rid, source=SOURCE, dest_dir=dest,
                    use_cache=use_cache, accept=ACCEPT)
    paths = [r['path']]
    ref = reference_for_gate(record, SOURCE)
    gate = {'record_id': rid, 'search_raw_path': httpraw.relpath(r['path']),
            'search_raw_sha256': r['meta'].get('sha256'),
            'reference': {'first_author_from': ref['first_author_from'],
                          'first_family_key': compare.family_key(ref['first_family'] or ''),
                          'year': ref['year']},
            'items': [], 'chosen_doi': None}
    if r['meta'].get('classification') == 'OK':
        try:
            items = (read_json(r['path']).get('message') or {}).get('items') or []
        except Exception:
            items = []
        best = None
        for i, item in enumerate(items):
            t, au, y = _item_ident(item)
            ok, info = compare.identity_gate(
                {'title': t, 'authors': au, 'year': y},
                {'title': ref['title'], 'first_family': ref['first_family'], 'year': ref['year']})
            d = compare.normalise_doi(item.get('DOI') or '')
            gate['items'].append({'index': i, 'doi': d, 'ok': ok, **info})
            if ok and d and (best is None or info['title_similarity'] > best[0]):
                best = (info['title_similarity'], d)
        if best:
            gate['chosen_doi'] = best[1]
    write_json(_gate_path(rid), gate)
    paths.append(str(_gate_path(rid)))
    if gate['chosen_doi']:
        r2 = httpraw.get(work_url(gate['chosen_doi']), record_id=rid, source=SOURCE, dest_dir=dest,
                         use_cache=use_cache, accept=ACCEPT)
        paths.append(r2['path'])
    return paths


def _identity(record, msg_doi, raw_path):
    doi = record_doi(record)
    if doi:
        return {'matched_by': 'doi', 'title_similarity': None}
    gp = pathlib.Path(raw_path).parent / 'crossref_gate.json'
    gate = read_json(gp) if gp.is_file() else {}
    item = next((it for it in gate.get('items') or [] if it.get('doi') == msg_doi), None)
    ident = {'matched_by': 'title_search',
             'title_similarity': item.get('title_similarity') if item else None}
    if not item or not item.get('ok') or gate.get('chosen_doi') != msg_doi:
        ident['rejected'] = True
    ident['gate'] = {'first_author_from': (gate.get('reference') or {}).get('first_author_from'),
                     'title_ok': item.get('title_ok') if item else None,
                     'first_author_ok': item.get('first_author_ok') if item else None,
                     'year_ok': item.get('year_ok') if item else None}
    return ident


def _search_rejection(record, raw_path):
    gp = pathlib.Path(raw_path).parent / 'crossref_gate.json'
    gate = read_json(gp) if gp.is_file() else {}
    sims = [it.get('title_similarity') or 0 for it in gate.get('items') or []]
    return {'matched_by': 'title_search', 'title_similarity': max(sims) if sims else None,
            'rejected': True,
            'gate': {'items': len(sims),
                     'first_author_from': (gate.get('reference') or {}).get('first_author_from')}}


def parse(raw_path, record):
    raw_path = str(raw_path)
    cls = classification_of(raw_path)
    if cls != 'OK':
        ident = ({'matched_by': 'doi', 'title_similarity': None} if record_doi(record)
                 else _search_rejection(record, raw_path))
        return empty_candidate(record, SOURCE, raw_path, cls, ident)
    data = read_json(raw_path)
    msg = data.get('message') or {}
    if data.get('message-type') == 'work-list':
        # a search with no item passing the identity gate
        return empty_candidate(record, SOURCE, raw_path, cls, _search_rejection(record, raw_path))
    msg_doi = compare.normalise_doi(msg.get('DOI') or '')
    ident = _identity(record, msg_doi, raw_path)
    cand = empty_candidate(record, SOURCE, raw_path, cls, ident)
    if ident.get('rejected'):
        return cand
    fields = cand['fields']

    titles = msg.get('title') or []
    if titles and isinstance(titles[0], str):
        f = text_field(titles[0], '$.message.title[0]', 'jats')
        if f:
            fields['title'] = f
    subs = msg.get('subtitle') or []
    if subs and isinstance(subs[0], str):
        f = text_field(subs[0], '$.message.subtitle[0]', 'jats')
        if f:
            fields['subtitle'] = f
    if isinstance(msg.get('abstract'), str):
        f = text_field(msg['abstract'], '$.message.abstract', 'jats')
        if f:
            fields['abstract'] = f

    authors, tr = [], set()
    for a in msg.get('author') or []:
        if a.get('family'):
            fam, t1 = name_part(a.get('family'))
            giv, t2 = name_part(a.get('given'))
        else:
            fam, t1 = name_part(a.get('name'))
            giv, t2 = None, []
        if fam is None and giv is None:
            continue
        tr.update(t1)
        tr.update(t2)
        authors.append({'family': fam, 'given': giv})
    if authors:
        fields['authors'] = {'value': authors, 'pointer': '$.message.author',
                             'transforms': ['author_family_given_or_name'] + sorted(tr)}

    y, ykey = _year_of(msg)
    if y is not None:
        fields['year'] = {'value': y, 'pointer': f'$.message.{ykey}.date-parts[0][0]',
                          'transforms': []}
    ct = msg.get('container-title') or []
    if ct and isinstance(ct[0], str):
        f = text_field(ct[0], '$.message.container-title[0]', 'jats')
        if f:
            fields['venue'] = f
    issn = [x for x in (msg.get('ISSN') or []) if isinstance(x, str)]
    if issn:
        fields['issn'] = {'value': issn, 'pointer': '$.message.ISSN', 'transforms': []}
    if isinstance(msg.get('type'), str):
        fields['type'] = {'value': msg['type'], 'pointer': '$.message.type', 'transforms': []}
    if msg.get('DOI'):
        fields['doi'] = {'value': msg['DOI'], 'pointer': '$.message.DOI', 'transforms': []}
    url = ((msg.get('resource') or {}).get('primary') or {}).get('URL') or msg.get('URL')
    if url:
        ptr = '$.message.resource.primary.URL' if ((msg.get('resource') or {}).get('primary') or {}).get('URL') \
            else '$.message.URL'
        fields['landing_url'] = {'value': url, 'pointer': ptr, 'transforms': []}

    # Open-access PDF links: only when the work carries a Creative Commons licence.
    cc = any('creativecommons.org' in (lic.get('URL') or '') for lic in msg.get('license') or [])
    if cc:
        pdfs, ptrs = [], []
        for i, ln in enumerate(msg.get('link') or []):
            if (ln.get('content-type') or '').lower() == 'application/pdf' and ln.get('URL'):
                if ln['URL'] not in pdfs:
                    pdfs.append(ln['URL'])
                    ptrs.append(f'$.message.link[{i}].URL')
        if pdfs:
            fields['oa_pdf_urls'] = {'value': pdfs, 'pointer': ptrs[0] if len(ptrs) == 1 else ptrs,
                                     'transforms': ['creative_commons_licence_pdf_links']}
    return cand


def main(argv=None):
    return cli(fetch, parse, SOURCE, select=None, argv=argv)


if __name__ == '__main__':
    sys.exit(main())
