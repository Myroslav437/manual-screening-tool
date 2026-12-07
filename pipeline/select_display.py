"""Display selection (spec 7.3). Owner: T1.

For each record, reads corpus/candidates/<id>/*.json and writes
corpus/display/<id>.json (spec 5.2): one display value per field, chosen by the
source order of the registry (pipeline/sources/__init__.py), the FILE_ONLY
fallback (R7), the comparison of the displayed abstract with the file text
(compare.diff) and the links.

Usage: select_display.py --ids R0001,R0002 | --all  [--corpus-dir DIR]
Prints a one-line JSON summary with counts only.

Rules applied (spec 7.3; decisions where it is silent are in notes/T1.md):
- A candidate the source's own code rejected (rejected_by_source) is skipped.
- A candidate counts only if its classification is OK, its raw file exists, and,
  when it was matched by title search or URL, its title similarity is >= 0.95.
- Abstract and title: a value that still contains markup (a tag or an HTML
  entity) is skipped.
- Abstract and other fields follow the abstract order, with arXiv only for
  arXiv-only papers; for other papers arXiv is a last resort after every
  ranked source (basis 'index'). Title follows the title order.
- No web value: the file value is shown with basis 'file' (title, abstract,
  year, venue, doi; the file has no authors).
- text_sha256 = SHA-256 of the UTF-8 value; for a list or a number, of
  json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(',', ':')).
- raw_path is relative to the corpus dir (posix), as in tests/fixtures/corpus.
This module never judges a record; it only selects text that code parsed.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import hashlib
import json
import os
import re

import compare
import sources

ROOT = pathlib.Path(__file__).resolve().parent.parent

DISPLAY_FIELDS = ('title', 'abstract', 'authors', 'year', 'venue', 'doi')
FILE_FALLBACK_FIELDS = ('title', 'abstract', 'year', 'venue', 'doi')
LINK_KEYS = ('doi_url', 'landing_url', 'oa_pdf_url', 'arxiv_url', 'file_url')
GROUP_ORDER = {'shared': 0, 'spotcheck': 1, 'screening': 2}
ARXIV_DOI_PREFIX = '10.48550/'
IDENTITY_MIN = 0.95

_TAG_RE = re.compile(r'</?[A-Za-z][A-Za-z0-9:._-]*(?:\s[^<>]*)?/?>')
_ENTITY_RE = re.compile(r'&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});')
_ARXIV_ID_RE = re.compile(r'^(?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?$')


# ------------------------------------------------------------------ helpers

def corpus_dir_default():
    env = os.environ.get('SOTA_CORPUS_DIR')
    if env:
        p = pathlib.Path(env)
        return p if p.is_absolute() else (ROOT / p)
    return ROOT / 'corpus'


def read_json(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def dump_json(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1) + '\n'


def write_if_changed(path, text):
    """Atomic write; returns True if the content changed."""
    path = pathlib.Path(path)
    if path.exists():
        with open(path, encoding='utf-8') as f:
            if f.read() == text:
                return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.replace(tmp, path)
    return True


def value_text(v):
    """The string whose SHA-256 is text_sha256 (see module doc)."""
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def value_sha256(v):
    s = value_text(v)
    return None if s is None else hashlib.sha256(s.encode('utf-8')).hexdigest()


def link_list(links):
    """Sorted, de-duplicated list of the non-empty link URLs."""
    return sorted({links.get(k) for k in LINK_KEYS if links.get(k)})


def links_sha256(links):
    """Canonical hash of the sorted link list (VF's text_sha256 for links)."""
    s = json.dumps(link_list(links), ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def has_markup(text):
    return bool(_TAG_RE.search(text) or _ENTITY_RE.search(text))


def is_empty(v):
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    if isinstance(v, (list, dict)):
        return len(v) == 0
    return False


def is_http(u):
    return isinstance(u, str) and re.match(r'^https?://[^\s<>"]+$', u.strip()) is not None


def base_source(name):
    return re.sub(r'_\d+$', '', name or '')


def file_doi(record):
    return compare.normalise_doi((record.get('file_fields') or {}).get('doi') or '')


def load_records(cdir):
    recs = read_json(pathlib.Path(cdir) / 'records_input.json')
    return {r['record_id']: r for r in recs}


def display_order(records):
    """Record ids in display order: shared, spotcheck, screening; record_id within."""
    return [r['record_id'] for r in sorted(records.values(),
            key=lambda r: (GROUP_ORDER.get(r.get('group'), 9), r['record_id']))]


def resolve_raw(cdir, raw_path):
    """Return (absolute Path or None, corpus-relative posix path or None)."""
    if not raw_path:
        return None, None
    cdir = pathlib.Path(cdir).resolve()
    p = pathlib.Path(raw_path)
    tries = [p] if p.is_absolute() else [cdir / p, ROOT / p, cdir.parent / p]
    for t in tries:
        if t.is_file():
            t = t.resolve()
            try:
                return t, t.relative_to(cdir).as_posix()
            except ValueError:
                return t, t.as_posix()
    return None, None


def sidecar_url(abs_raw):
    mp = abs_raw.with_name(abs_raw.name + '.meta.json')
    if not mp.is_file():
        return None
    try:
        m = read_json(mp)
    except (OSError, ValueError):
        return None
    for k in ('url', 'final_url'):
        if is_http(m.get(k)):
            return m[k]
    return None


# --------------------------------------------------------------- candidates

def rejected_by_source(data, ident):
    """True when the source's own code rejected the candidate: top-level
    rejected == True, identity.rejected == True, identity.doi_match == False, or
    an identity.gate dict with a failing title/author/year check. (A top-level
    'rejected' list names other, rejected entries, not this candidate.)"""
    if data.get('rejected') is True or ident.get('rejected') is True:
        return True
    if ident.get('doi_match') is False:
        return True
    gate = ident.get('gate')
    if isinstance(gate, dict):
        for k in ('title_ok', 'first_author_ok', 'year_ok', 'ok'):
            if gate.get(k) is False:
                return True
    return False


def load_candidates(cdir, rid, stats=None):
    """Usable candidates of a record: list of dicts with keys source, data, abs_raw, raw_rel."""
    stats = stats if stats is not None else {}
    d = pathlib.Path(cdir) / 'candidates' / rid
    out = []
    if not d.is_dir():
        return out
    for fp in sorted(d.glob('*.json')):
        try:
            data = read_json(fp)
        except (OSError, ValueError):
            stats['skipped_unreadable'] = stats.get('skipped_unreadable', 0) + 1
            continue
        if not isinstance(data, dict):
            stats['skipped_unreadable'] = stats.get('skipped_unreadable', 0) + 1
            continue
        src = base_source(data.get('source') or fp.stem)
        if src not in sources.REGISTRY:
            stats['skipped_unknown_source'] = stats.get('skipped_unknown_source', 0) + 1
            continue
        if data.get('record_id') not in (None, rid):
            stats['skipped_wrong_record'] = stats.get('skipped_wrong_record', 0) + 1
            continue
        if data.get('classification') != 'OK':
            stats['skipped_not_ok'] = stats.get('skipped_not_ok', 0) + 1
            continue
        ident = data.get('identity') or {}
        if not isinstance(ident, dict):
            ident = {}
        if rejected_by_source(data, ident):
            stats['skipped_rejected'] = stats.get('skipped_rejected', 0) + 1
            continue
        sim = ident.get('title_similarity')
        if ident.get('matched_by') in ('title_search', 'url'):
            if not isinstance(sim, (int, float)) or sim < IDENTITY_MIN:
                stats['skipped_identity'] = stats.get('skipped_identity', 0) + 1
                continue
        abs_raw, raw_rel = resolve_raw(cdir, data.get('raw_path'))
        if abs_raw is None:
            stats['skipped_raw_missing'] = stats.get('skipped_raw_missing', 0) + 1
            continue
        out.append({'source': src, 'file': fp.name, 'data': data, 'cdir': cdir,
                    'abs_raw': abs_raw, 'raw_rel': raw_rel})
    return out


def field_of(cand, field):
    f = ((cand['data'].get('fields') or {}).get(field))
    return f if isinstance(f, dict) else None


def is_arxiv_only(record, cands):
    """arXiv-only paper: the record's DOI is an arXiv DOI (10.48550), or it has no
    DOI, its file URL is on arxiv.org, and no usable candidate carries a non-arXiv DOI."""
    doi = file_doi(record)
    if doi:
        return doi.startswith(ARXIV_DOI_PREFIX)
    url = ((record.get('file_fields') or {}).get('url') or '')
    if 'arxiv.org/' not in url.lower():
        return False
    for c in cands:
        f = field_of(c, 'doi')
        v = compare.normalise_doi(f.get('value')) if f and isinstance(f.get('value'), str) else ''
        if v and not v.startswith(ARXIV_DOI_PREFIX):
            return False
    return True


def source_order(field, arxiv_only):
    kind = field if field in ('title', 'abstract') else 'other'
    order = list(sources.order(kind, arxiv_only))
    if 'arxiv' not in order:
        order.append('arxiv')           # last resort for papers that are not arXiv-only
    return order


def _usable(field, value):
    if is_empty(value):
        return False
    if field == 'authors':
        if not isinstance(value, list):
            return False
        return all(isinstance(a, dict) and (a.get('family') or a.get('given')) for a in value)
    if field in ('title', 'abstract'):
        return isinstance(value, str) and not has_markup(value)
    if field == 'year':
        return isinstance(value, (int, str)) and re.search(r'\d{4}', str(value)) is not None
    if field == 'type':
        return isinstance(value, (str, list))
    return isinstance(value, str)


def pick(cands, field, arxiv_only, stats=None):
    """First usable candidate field in the source order: (cand, fielddict) or (None, None)."""
    for src in source_order(field, arxiv_only):
        for c in cands:
            if c['source'] != src:
                continue
            f = field_of(c, field)
            if f is None:
                continue
            v = f.get('value')
            if _usable(field, v):
                return c, f
            if stats is not None and field in ('title', 'abstract') and isinstance(v, str) \
                    and v.strip() and has_markup(v):
                stats['skipped_markup'] = stats.get('skipped_markup', 0) + 1
    return None, None


def first_value(cands, field, arxiv_only):
    c, f = pick(cands, field, arxiv_only)
    return None if f is None else f.get('value')


def record_type(cands, arxiv_only):
    v = first_value(cands, 'type', arxiv_only)
    if isinstance(v, list):
        v = ', '.join(str(x) for x in v if x) or None
    return v


# ------------------------------------------------------------------ display

def empty_field():
    return {'value': None, 'source': None, 'url': None, 'raw_path': None, 'pointer': None,
            'transforms': [], 'text_sha256': None, 'basis': None}


def web_field(cand, f, arxiv_only):
    abs_raw, raw_rel = cand['abs_raw'], cand['raw_rel']
    if f.get('raw_path'):                      # a field-level raw file, if a source used one
        a2, r2 = resolve_raw_from(cand, f['raw_path'])
        if a2 is not None:
            abs_raw, raw_rel = a2, r2
    v = f.get('value')
    return {'value': v, 'source': cand['source'], 'url': sidecar_url(abs_raw),
            'raw_path': raw_rel, 'pointer': f.get('pointer'),
            'transforms': list(f.get('transforms') or []),
            'text_sha256': value_sha256(v),
            'basis': sources.basis_for(cand['source'], arxiv_only)}


def resolve_raw_from(cand, raw_path):
    cdir = cand.get('cdir')
    return resolve_raw(cdir, raw_path) if cdir else (None, None)


def file_field(rid, field, value):
    return {'value': value, 'source': sources.FILE_SOURCE_LABEL, 'url': None, 'raw_path': None,
            'pointer': 'records_input.json:%s.file_fields.%s' % (rid, field),
            'transforms': [], 'text_sha256': value_sha256(value), 'basis': 'file'}


def make_links(record, cands, fields, arxiv_only):
    ff = record.get('file_fields') or {}
    doi = fields['doi']['value'] if isinstance(fields['doi']['value'], str) else ''
    doi = compare.normalise_doi(doi) or file_doi(record)
    links = {k: None for k in LINK_KEYS}
    if doi:
        links['doi_url'] = 'https://doi.org/' + doi
    full = list(sources.order('other', True))
    for src in full:
        for c in cands:
            if c['source'] != src:
                continue
            f = field_of(c, 'landing_url')
            if links['landing_url'] is None and f and is_http(f.get('value')):
                links['landing_url'] = f['value'].strip()
            f = field_of(c, 'oa_pdf_urls')
            if links['oa_pdf_url'] is None and f and isinstance(f.get('value'), list):
                for u in f['value']:
                    if is_http(u):
                        links['oa_pdf_url'] = u.strip()
                        break
            f = field_of(c, 'arxiv_id')
            if links['arxiv_url'] is None and f and isinstance(f.get('value'), str):
                aid = re.sub(r'^(?:arxiv:)', '', f['value'].strip(), flags=re.I)
                if _ARXIV_ID_RE.match(aid):
                    links['arxiv_url'] = 'https://arxiv.org/abs/' + aid
    if is_http(ff.get('url')):
        links['file_url'] = ff['url'].strip()
    return links


def build_display(record, cands, stats=None):
    stats = stats if stats is not None else {}
    rid = record['record_id']
    ff = record.get('file_fields') or {}
    arxiv_only = is_arxiv_only(record, cands)
    fields = {}
    for field in DISPLAY_FIELDS:
        c, f = pick(cands, field, arxiv_only, stats)
        if f is not None:
            fields[field] = web_field(c, f, arxiv_only)
        elif field in FILE_FALLBACK_FIELDS and not is_empty(ff.get(field)):
            fields[field] = file_field(rid, field, ff.get(field))
        else:
            fields[field] = empty_field()

    ab = fields['abstract']
    if ab['value'] is None:
        abstract_state = 'none'
    elif ab['basis'] == 'file':
        abstract_state = 'FILE_ONLY'
    else:
        abstract_state = 'web'

    file_abs = ff.get('abstract')
    if abstract_state == 'web' and isinstance(file_abs, str) and file_abs.strip():
        d = compare.diff(ab['value'], file_abs)
        file_comparison = {'abstract': d['result'], 'classes': list(d['classes']),
                           'spans': [{'class': s['class'], 'file': s['file'], 'web': s['web']}
                                     for s in d['spans']]}
    else:
        file_comparison = {'abstract': 'n/a', 'classes': [], 'spans': []}

    return {'record_id': rid, 'fields': fields, 'abstract_state': abstract_state,
            'file_comparison': file_comparison,
            'links': make_links(record, cands, fields, arxiv_only)}


def run(ids=None, corpus_dir=None):
    cdir = pathlib.Path(corpus_dir) if corpus_dir else corpus_dir_default()
    records = load_records(cdir)
    order = display_order(records)
    if ids is None:
        ids = order
    unknown = [i for i in ids if i not in records]
    stats = {}
    summary = {'records': 0, 'written': 0, 'unchanged': 0, 'unknown_ids': len(unknown),
               'abstract_web': 0, 'abstract_file_only': 0, 'abstract_none': 0,
               'title_file_only': 0, 'file_comparison': {}, 'with_candidates': 0}
    for rid in ids:
        if rid not in records:
            continue
        rec = records[rid]
        cands = load_candidates(cdir, rid, stats)
        if cands:
            summary['with_candidates'] += 1
        disp = build_display(rec, cands, stats)
        changed = write_if_changed(cdir / 'display' / (rid + '.json'), dump_json(disp))
        summary['records'] += 1
        summary['written' if changed else 'unchanged'] += 1
        st = disp['abstract_state']
        summary['abstract_web' if st == 'web' else
                'abstract_file_only' if st == 'FILE_ONLY' else 'abstract_none'] += 1
        if disp['fields']['title']['basis'] == 'file':
            summary['title_file_only'] += 1
        fc = disp['file_comparison']['abstract']
        summary['file_comparison'][fc] = summary['file_comparison'].get(fc, 0) + 1
    summary['candidates_skipped'] = stats
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description='Write corpus/display/<id>.json (spec 7.3).')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids', help='comma-separated record ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--corpus-dir', help='default: SOTA_CORPUS_DIR or corpus/')
    a = ap.parse_args(argv)
    ids = None if a.all else [x.strip() for x in a.ids.split(',') if x.strip()]
    summary = run(ids, a.corpus_dir)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0 if summary['unknown_ids'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
