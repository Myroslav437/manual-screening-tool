"""Source S6 'extra': URLs that P agents add for a record in
corpus/extra_sources/<id>.json (repository copies, PubMed Central, author-hosted PDFs).

Every page or PDF must pass the 7.1 identity gate in code (publisher.parse with
source 'extra'); a page that fails is rejected and listed under 'rejected' in
corpus/candidates/<id>/extra.json. The candidate file holds the best accepted response:
an HTML page with an abstract, else one with a title, else a PDF.

extra_sources/<id>.json may be a list of URLs, a list of {"url": ...}, or
{"urls": [...]} (either form inside).

CLI:
  extra.py --ids R1,R2 | --all [--no-cache] [--parse-only]
  extra.py --id R --url U     (same as publisher.py --id R --url U)
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import json

from sources import publisher as P

SOURCE = 'extra'


def listed_urls(record):
    p = P.corpus_dir() / 'extra_sources' / f"{record['record_id']}.json"
    if not p.is_file():
        return []
    try:
        with open(p, encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get('urls') or data.get('sources') or []
    out = []
    for item in data if isinstance(data, list) else []:
        u = item.get('url') if isinstance(item, dict) else item
        if isinstance(u, str) and u.strip().lower().startswith(('http://', 'https://')) and u.strip() not in out:
            out.append(u.strip())
    return out


def _fetch_one(record, url, use_cache=True):
    if P.is_scopus(url):
        return []
    return P.fetch_url(url, record, SOURCE, use_cache=use_cache)


def fetch(record, use_cache=True):
    paths = []
    for u in listed_urls(record):
        paths += _fetch_one(record, u, use_cache)
    return paths


def parse(raw_path, record):
    return P.parse(raw_path, record, SOURCE)


def _primary_files(record):
    """Extra responses that are not the citation_pdf_url follow-up of another extra page."""
    files = P.raw_files(record['record_id'], SOURCE)
    follow = set()
    for bp, m in files:
        if bp.is_file():
            try:
                follow.update(P._pdf_urls_of(bp, m))
            except Exception:
                pass
    listed = set(listed_urls(record))
    return [bp for bp, m in files if m.get('url') not in follow or m.get('url') in listed]


def _score(c):
    f = c.get('fields') or {}
    if (c.get('identity') or {}).get('rejected') or c.get('classification') != 'OK':
        return -1
    if 'abstract' in f:
        return 3
    if 'title' in f:
        return 2
    if 'oa_pdf_urls' in f:
        return 1
    return 0


def build(record):
    """Parse every primary extra response and write the best accepted candidate."""
    cands = [parse(bp, record) for bp in _primary_files(record) if bp.is_file()]
    if not cands:
        return None
    best = max(cands, key=_score)        # max keeps the first of equal scores
    if _score(best) < 0:
        best = dict(cands[0])
        best['fields'] = {}
        best['identity'] = dict(best.get('identity') or {}, rejected=True)
    best = dict(best)
    best['rejected'] = [{'raw_path': c['raw_path'], 'classification': c.get('classification'),
                         'title_similarity': (c.get('identity') or {}).get('title_similarity'),
                         'gate': (c.get('identity') or {}).get('gate')}
                        for c in cands if c is not best and _score(c) < 0]
    P.write_candidates(record, best, SOURCE)
    return best


def add_url(record, url, use_cache=True):
    """--id R --url U: fetch U (identity gate in parse) and rebuild the record's candidate."""
    if P.is_scopus(url):
        return {'record_id': record['record_id'], 'source': SOURCE, 'error': 'scopus refused (R5)'}
    paths = _fetch_one(record, url, use_cache)
    main = paths[0] if paths else None
    single = parse(main, record) if main else None
    best = build(record)
    return {'record_id': record['record_id'], 'source': SOURCE, 'url': url,
            'raw_path': single and single['raw_path'],
            'classification': single and single.get('classification'),
            'accepted': bool(single) and not (single.get('identity') or {}).get('rejected')
            and single.get('classification') == 'OK',
            'title_similarity': single and (single.get('identity') or {}).get('title_similarity'),
            'fields': sorted((single or {}).get('fields') or {}),
            'candidate_fields': sorted((best or {}).get('fields') or {})}


def run_one(record, use_cache=True, parse_only=False):
    if not parse_only:
        fetch(record, use_cache=use_cache)
    return build(record)


def main(argv=None):
    ap = argparse.ArgumentParser(description='S6 extra URLs from corpus/extra_sources/')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    g.add_argument('--id')
    ap.add_argument('--url')
    ap.add_argument('--no-cache', action='store_true')
    ap.add_argument('--parse-only', action='store_true')
    a = ap.parse_args(argv)
    if a.id:
        if not a.url:
            ap.error('--id needs --url')
        rec = P.select_records(P.load_records(), a.id)[0]
        print(json.dumps(add_url(rec, a.url, use_cache=not a.no_cache), ensure_ascii=False))
        return 0
    recs = P.select_records(P.load_records(), a.ids, a.all)
    cands, errors = P.run_many(recs, lambda r: run_one(r, not a.no_cache, a.parse_only), workers=3)
    s = P.summarise(cands, len(recs))
    s['source'] = SOURCE
    s['errors'] = errors
    print(json.dumps(s))
    return 0 if errors == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
