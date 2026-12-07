"""Source S6 'repository': the record's own URL from the screening file (spec 7.1:
"S6 fetches the record's own URL unless it is Scopus").

Skipped: no URL; a Scopus URL (never fetched, R5); a doi.org URL of the record's own DOI
(that is source 'publisher'). Identity: the page's DOI equals the record's DOI, else the
7.1 identity gate (publisher.parse). PDFs: the gate on page 1 (publisher.pdf_identity).

CLI: repository.py --ids R1,R2 | --all [--no-cache] [--parse-only]
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import argparse
import json

import compare
from sources import publisher as P

SOURCE = 'repository'


def target_url(record):
    """The URL to fetch for record, or (None, reason)."""
    ff = record['file_fields']
    url = (ff.get('url') or '').strip()
    if not url or not url.lower().startswith(('http://', 'https://')):
        return None, 'no_url'
    if P.is_scopus(url):
        return None, 'scopus'
    if P.is_doi_url(url):
        rd = compare.normalise_doi(ff.get('doi') or '')
        if rd and P.doi_of_url(url) == rd:
            return None, 'same_as_doi'
    return url, None


def fetch(record, use_cache=True):
    url, _ = target_url(record)
    if not url:
        return []
    return P.fetch_url(url, record, SOURCE, use_cache=use_cache)


def parse(raw_path, record):
    return P.parse(raw_path, record, SOURCE)


def run_one(record, use_cache=True, parse_only=False):
    url, _ = target_url(record)
    if not url:
        return None
    if not parse_only:
        fetch(record, use_cache=use_cache)
    rp = P.main_raw(record, SOURCE)
    if rp is None:
        return None
    cand = parse(rp, record)
    P.write_candidates(record, cand, SOURCE)
    return cand


def main(argv=None):
    ap = argparse.ArgumentParser(description="S6 repository: the record's own URL")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--no-cache', action='store_true')
    ap.add_argument('--parse-only', action='store_true')
    a = ap.parse_args(argv)
    recs = P.select_records(P.load_records(), a.ids, a.all)
    skipped = {}
    for r in recs:
        u, why = target_url(r)
        if not u:
            skipped[why] = skipped.get(why, 0) + 1
    cands, errors = P.run_many(recs, lambda r: run_one(r, not a.no_cache, a.parse_only))
    s = P.summarise(cands, len(recs))
    s['source'] = SOURCE
    s['skipped'] = skipped
    s['errors'] = errors
    print(json.dumps(s))
    return 0 if errors == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
