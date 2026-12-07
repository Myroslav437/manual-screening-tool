"""Zenodo source (S5): the Zenodo records API for 10.5281 DOIs. Owner: S5.

For a record whose DOI is 10.5281/zenodo.<n>, fetches
``https://zenodo.org/api/records/<n>`` (Zenodo redirects a concept record to
its latest version). The response is accepted (matched_by "doi") only when its
``doi`` or ``conceptdoi`` equals the record's DOI.

Pointers are JSON paths into the saved response ($.metadata.title, ...).
Title: canonicalise(text, "text"); description (abstract): canonicalise(html, "html").
Creators are "Family, Given" strings, split at the first comma.

CLI (prints one JSON line of counts):  zenodo.py --all | --ids R0001,R0002 [--no-cache]
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import json
import os
import re

import httpraw
import textcanon
import compare

SOURCE = 'zenodo'
ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
CORPUS = ROOT / 'corpus'
API = 'https://zenodo.org/api/records/'

_DOI_RE = re.compile(r'^10\.5281/zenodo\.(\d+)$')


def _fields_of(record):
    return record.get('file_fields') or record


def record_doi(record):
    return compare.normalise_doi(_fields_of(record).get('doi') or '') or ''


def zenodo_recid(doi):
    m = _DOI_RE.match(compare.normalise_doi(doi or ''))
    return m.group(1) if m else None


def record_url(recid):
    return API + recid


def split_creator(name):
    """'Family, Given' -> {family, given}; without a comma the last word is the family."""
    name = (name or '').strip()
    if ',' in name:
        fam, given = name.split(',', 1)
        return {'family': fam.strip(), 'given': given.strip()}
    toks = name.split()
    if not toks:
        return {'family': '', 'given': ''}
    return {'family': toks[-1], 'given': ' '.join(toks[:-1])}


def _load_meta(raw_path):
    try:
        return json.loads(pathlib.Path(str(raw_path) + '.meta.json').read_text(encoding='utf-8'))
    except Exception:
        return {}


def _empty(record, raw_path, meta, classification, matched_by=None, sim=None):
    return {
        'record_id': record.get('record_id'),
        'source': SOURCE,
        'raw_path': httpraw.relpath(raw_path) if raw_path else None,
        'raw_sha256': meta.get('sha256') if meta else None,
        'classification': classification,
        'identity': {'matched_by': matched_by, 'title_similarity': sim},
        'fields': {},
    }


def parse(raw_path, record):
    """Candidates dict (5.2) from one saved Zenodo API response for record."""
    raw_path = pathlib.Path(raw_path)
    meta = _load_meta(raw_path)
    cls = meta.get('classification') or 'ERROR'
    if cls != 'OK':
        return _empty(record, raw_path, meta, cls)
    try:
        z = json.loads(raw_path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeDecodeError):
        c = _empty(record, raw_path, meta, 'ERROR')
        c['error'] = 'JSON did not parse'
        return c
    md = z.get('metadata') or {}
    rdoi = record_doi(record)
    doi_ptr = None
    for ptr, v in (('$.doi', z.get('doi')), ('$.conceptdoi', z.get('conceptdoi')),
                   ('$.metadata.doi', md.get('doi'))):
        if v and compare.normalise_doi(v) == rdoi:
            doi_ptr = (ptr, v)
            break
    f = {}
    if isinstance(md.get('title'), str) and md['title'].strip():
        v, tr = textcanon.canonicalise(md['title'], 'text')
        f['title'] = {'value': v, 'pointer': '$.metadata.title', 'transforms': ['parse_json'] + tr}
    sim = round(compare.title_similarity(f.get('title', {}).get('value') or '',
                                         _fields_of(record).get('title') or ''), 4)
    if doi_ptr is None:
        c = _empty(record, raw_path, meta, 'NOT_FOUND', None, sim)
        c['rejected'] = [{'reason': 'doi_mismatch'}]
        return c
    if isinstance(md.get('description'), str) and md['description'].strip():
        v, tr = textcanon.canonicalise(md['description'], 'html')
        if v:
            f['abstract'] = {'value': v, 'pointer': '$.metadata.description',
                             'transforms': ['parse_json'] + tr}
    creators = [c for c in (md.get('creators') or []) if isinstance(c, dict) and c.get('name')]
    if creators:
        f['authors'] = {'value': [split_creator(c['name']) for c in creators],
                        'pointer': '$.metadata.creators[*].name',
                        'transforms': ['parse_json', 'name_split_comma']}
    pd = md.get('publication_date') or ''
    if re.match(r'^\d{4}', pd):
        f['year'] = {'value': pd[:4], 'pointer': '$.metadata.publication_date',
                     'transforms': ['parse_json', 'year_from_date']}
    for ptr, obj in (('$.metadata.journal.title', (md.get('journal') or {}).get('title')),
                     ('$.metadata.meeting.title', (md.get('meeting') or {}).get('title')),
                     ('$.metadata.imprint.publisher', (md.get('imprint') or {}).get('publisher'))):
        if isinstance(obj, str) and obj.strip():
            v, tr = textcanon.canonicalise(obj, 'text')
            f['venue'] = {'value': v, 'pointer': ptr, 'transforms': ['parse_json'] + tr}
            break
    rt = md.get('resource_type') or {}
    if isinstance(rt.get('title'), str) and rt['title']:
        f['type'] = {'value': rt['title'], 'pointer': '$.metadata.resource_type.title',
                     'transforms': ['parse_json']}
    f['doi'] = {'value': doi_ptr[1], 'pointer': doi_ptr[0], 'transforms': ['parse_json']}
    links = z.get('links') or {}
    if links.get('self_html'):
        f['landing_url'] = {'value': links['self_html'], 'pointer': '$.links.self_html',
                            'transforms': ['parse_json']}
    if (md.get('access_right') or '') == 'open':
        pdfs = []
        for i, fl in enumerate(z.get('files') or []):
            key = (fl or {}).get('key') or ''
            href = ((fl or {}).get('links') or {}).get('self')
            if key.lower().endswith('.pdf') and href:
                pdfs.append(href)
        if pdfs:
            f['oa_pdf_urls'] = {'value': pdfs, 'pointer': '$.files[*].links.self',
                                'transforms': ['parse_json', 'pdf_keys_only']}
    c = _empty(record, raw_path, meta, 'OK', 'doi', sim)
    c['fields'] = f
    return c


def fetch(record, use_cache=True):
    recid = zenodo_recid(record_doi(record))
    if not recid:
        return []
    r = httpraw.get(record_url(recid), record_id=record['record_id'], source=SOURCE,
                    dest_dir=CORPUS / 'raw' / record['record_id'], use_cache=use_cache,
                    accept='application/json')
    return [r['path']]


def write_candidate(record, cand):
    d = CORPUS / 'candidates' / record['record_id']
    d.mkdir(parents=True, exist_ok=True)
    p = d / f'{SOURCE}.json'
    tmp = p.with_name(p.name + f'.{os.getpid()}.part')
    tmp.write_text(json.dumps(cand, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, p)
    return p


def process(record, use_cache=True):
    paths = fetch(record, use_cache)
    if not paths:
        return None
    cand = parse(paths[-1], record)
    write_candidate(record, cand)
    return cand


def main(argv=None):
    ap = argparse.ArgumentParser(description='Zenodo source (S5)')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--all', action='store_true')
    g.add_argument('--ids')
    ap.add_argument('--no-cache', action='store_true')
    a = ap.parse_args(argv)
    recs = {r['record_id']: r for r in
            json.loads((CORPUS / 'records_input.json').read_text(encoding='utf-8'))}
    todo = list(recs) if a.all else [x.strip() for x in a.ids.split(',') if x.strip()]
    if any(x not in recs for x in todo):
        print(json.dumps({'source': SOURCE, 'error': 'unknown record ids'}))
        return 2
    s = {'source': SOURCE, 'records': len(todo), 'zenodo_dois': 0, 'matched': 0, 'title': 0,
         'abstract': 0, 'oa_pdf': 0, 'not_found': 0, 'blocked': 0, 'unreachable': 0,
         'error': 0, 'exceptions': 0}
    for rid in todo:
        try:
            c = process(recs[rid], use_cache=not a.no_cache)
        except Exception as e:
            s['exceptions'] += 1
            print(json.dumps({'source': SOURCE, 'record_id': rid, 'exception': type(e).__name__,
                              'message': str(e)[:200]}), file=sys.stderr)
            continue
        if c is None:
            continue
        s['zenodo_dois'] += 1
        cl = c['classification']
        if cl == 'OK':
            s['matched'] += 1
            s['title'] += 'title' in c['fields']
            s['abstract'] += 'abstract' in c['fields']
            s['oa_pdf'] += 'oa_pdf_urls' in c['fields']
        else:
            s[{'NOT_FOUND': 'not_found', 'BLOCKED': 'blocked',
               'UNREACHABLE': 'unreachable'}.get(cl, 'error')] += 1
    print(json.dumps(s))
    return 0 if s['exceptions'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
