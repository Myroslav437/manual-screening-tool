"""Fresh fetch for verifiers (spec 5.3, 7.5). Owner: T3.

    verify_fetch.py --id R0001 --source crossref [--field abstract] [--raw PATH]
    verify_fetch.py --id R0001 --url https://... [--as extra]

Fetches without the cache, through ``httpraw.get(..., use_cache=False)``, into
``corpus/verify/<id>/raw/`` and prints one JSON line with the path and SHA-256:
``{record_id, source, url, path, sha256, classification, http_status, bytes, url_from}``.
Exit 0 when a response (of any classification) was saved, 2 when no URL could
be determined or the arguments are wrong.

Which URL ``--source NAME`` fetches (``url_from`` in the output says which):

1. ``--raw PATH``: the request saved in that raw file's sidecar;
2. ``display``: the raw file of the display field from that source
   (``--field`` first, then abstract, title, the other fields, links);
3. ``candidate``: the raw file named in ``corpus/candidates/<id>/<NAME>.json``;
4. ``raw``: the first ``corpus/raw/<id>/<NAME>[_n].*.meta.json``;
5. ``built``: a URL built here from the record's DOI or arXiv id.

A saved request is reused only when it was a GET with a single-record URL.
A POST (Semantic Scholar batch) or an OpenAlex ``filter=`` batch is replaced by
the built single-record URL. The saved ``Accept`` header is reused.

It imports ``httpraw`` (and through it ``ratelimit``) only: never ``textcanon``,
``compare`` or ``sources`` (a test checks that). ``SOTA_CORPUS_DIR`` moves the
corpus folder (tests only).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import json
import os
import re
import urllib.parse

import httpraw

ROOT = pathlib.Path(__file__).resolve().parent.parent

S2_FIELDS = ('title,abstract,authors,year,venue,publicationVenue,externalIds,'
             'openAccessPdf,publicationTypes')

KNOWN_SOURCES = ('crossref', 'datacite', 'europepmc', 'openalex', 'semanticscholar',
                 'arxiv', 'zenodo', 'publisher', 'repository', 'extra')

FIELD_ORDER = ('abstract', 'title', 'authors', 'year', 'venue', 'doi')

_ARXIV_DOI = re.compile(r'^10\.48550/arxiv\.(.+)$', re.I)
_ZENODO_DOI = re.compile(r'^10\.5281/zenodo\.(\d+)$', re.I)
_ARXIV_URL = re.compile(r'arxiv\.org/(?:abs|pdf|html)/([^?#\s]+?)(?:\.pdf)?(?:[?#]|$)', re.I)


def corpus_dir():
    d = os.environ.get('SOTA_CORPUS_DIR')
    if not d:
        return ROOT / 'corpus'
    p = pathlib.Path(d)
    return p if p.is_absolute() else ROOT / p


def _load_json(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _resolve(path_str):
    """A raw_path as stored (relative to sota_screening/ or absolute)."""
    if not path_str:
        return None
    p = pathlib.Path(path_str)
    if p.is_absolute():
        return p
    for base in (ROOT, corpus_dir().parent, corpus_dir()):
        q = base / p
        if q.exists():
            return q
    return ROOT / p


def norm_doi(doi):
    if not isinstance(doi, str):
        return None
    d = doi.strip()
    d = re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', '', d, flags=re.I)
    d = urllib.parse.unquote(d).strip()
    return d if d.startswith('10.') else None


def arxiv_id_of(text):
    if not isinstance(text, str):
        return None
    m = _ARXIV_DOI.match(text.strip())
    if m:
        return m.group(1)
    m = _ARXIV_URL.search(text)
    if m:
        return m.group(1)
    t = text.strip()
    if re.fullmatch(r'(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?', t, re.I):
        return t
    return None


def record_ids(record_id):
    """{doi, arxiv_id, url} for a record from display, candidates and inputs."""
    cdir = corpus_dir()
    doi = arxiv = url = None
    disp = _load_json(cdir / 'display' / f'{record_id}.json') or {}
    f = (disp.get('fields') or {}).get('doi') or {}
    doi = norm_doi(f.get('value'))
    links = disp.get('links') or {}
    arxiv = arxiv_id_of(links.get('arxiv_url'))
    cand_dir = cdir / 'candidates' / record_id
    if cand_dir.is_dir():
        for cp in sorted(cand_dir.glob('*.json')):
            c = _load_json(cp) or {}
            fields = c.get('fields') or {}
            if not doi:
                doi = norm_doi((fields.get('doi') or {}).get('value'))
            if not arxiv:
                arxiv = arxiv_id_of((fields.get('arxiv_id') or {}).get('value'))
    recs = _load_json(cdir / 'records_input.json') or []
    for r in recs if isinstance(recs, list) else []:
        if isinstance(r, dict) and r.get('record_id') == record_id:
            ff = r.get('file_fields') or {}
            if not doi:
                doi = norm_doi(ff.get('doi'))
            u = ff.get('url')
            if isinstance(u, str) and u.strip():
                url = u.strip()
            break
    if not arxiv and doi:
        arxiv = arxiv_id_of(doi)
    return {'doi': doi, 'arxiv_id': arxiv, 'url': url}


def build_url(source, ids):
    """(url, accept) for one record from a source, or (None, None)."""
    doi, arxiv = ids.get('doi'), ids.get('arxiv_id')
    q = lambda s: urllib.parse.quote(s, safe='/:;()._-')
    if source == 'crossref' and doi:
        return f'https://api.crossref.org/works/{q(doi)}', 'application/json'
    if source == 'datacite' and doi:
        return f'https://api.datacite.org/dois/{q(doi)}', 'application/vnd.api+json'
    if source == 'europepmc' and doi:
        query = urllib.parse.quote(f'DOI:"{doi}"', safe='')
        return ('https://www.ebi.ac.uk/europepmc/webservices/rest/search?query='
                f'{query}&resultType=core&format=json', 'application/json')
    if source == 'openalex' and doi:
        return f'https://api.openalex.org/works/doi:{q(doi)}', 'application/json'
    if source == 'semanticscholar' and doi:
        return (f'https://api.semanticscholar.org/graph/v1/paper/DOI:{q(doi)}'
                f'?fields={S2_FIELDS}', 'application/json')
    if source == 'arxiv' and arxiv:
        return (f'https://export.arxiv.org/api/query?id_list={urllib.parse.quote(arxiv, safe="/.")}',
                'application/atom+xml')
    if source == 'zenodo' and doi:
        m = _ZENODO_DOI.match(doi)
        if m:
            return f'https://zenodo.org/api/records/{m.group(1)}', 'application/json'
    if source == 'publisher' and doi:
        return f'https://doi.org/{q(doi)}', 'text/html,application/xhtml+xml'
    if source in ('publisher', 'repository') and ids.get('url'):
        u = ids['url']
        if urllib.parse.urlsplit(u).scheme in ('http', 'https') and not httpraw.is_forbidden(u):
            return u, 'text/html,application/xhtml+xml'
    return None, None


def _reusable(meta, source):
    """(url, accept) of a saved request that can be fetched again, or None."""
    if not isinstance(meta, dict):
        return None
    url = meta.get('url')
    if not isinstance(url, str) or urllib.parse.urlsplit(url).scheme not in ('http', 'https'):
        return None
    if (meta.get('method') or 'GET').upper() != 'GET':
        return None
    if source == 'openalex' and 'filter=' in url:
        return None
    return url, meta.get('accept')


def _meta_of(raw_path):
    if raw_path is None:
        return None
    return _load_json(str(raw_path) + '.meta.json')


def _source_from_raw_name(name):
    m = re.match(r'^([a-z][a-z0-9-]*?)(?:_\d+)?\.', name)
    return m.group(1) if m else None


def find_request(record_id, source, field=None, raw=None):
    """(url, accept, url_from) for a fresh fetch of a source for a record."""
    cdir = corpus_dir()
    tried = []
    if raw:
        tried.append(('raw_arg', _resolve(raw)))
    disp = _load_json(cdir / 'display' / f'{record_id}.json') or {}
    fields = disp.get('fields') or {}
    names = ([field] if field else []) + [n for n in FIELD_ORDER if n != field] + \
        [n for n in fields if n not in FIELD_ORDER and n != field]
    for n in names:
        f = fields.get(n)
        if isinstance(f, dict) and f.get('source') == source and f.get('raw_path'):
            tried.append(('display', _resolve(f['raw_path'])))
    cand = _load_json(cdir / 'candidates' / record_id / f'{source}.json') or {}
    if cand.get('raw_path'):
        tried.append(('candidate', _resolve(cand['raw_path'])))
    rdir = cdir / 'raw' / record_id
    if rdir.is_dir():
        for mp in sorted(rdir.glob(f'{source}*.meta.json')):
            body = mp.with_name(mp.name[:-len('.meta.json')])
            if _source_from_raw_name(body.name) == source:
                tried.append(('raw', body))
    for how, path in tried:
        r = _reusable(_meta_of(path), source)
        if r:
            return r[0], r[1], how
    url, accept = build_url(source, record_ids(record_id))
    if url:
        return url, accept, 'built'
    return None, None, None


def fetch(record_id, *, source=None, url=None, as_name=None, field=None, raw=None):
    """Fresh fetch into corpus/verify/<id>/raw/. Returns the summary dict."""
    dest = corpus_dir() / 'verify' / record_id / 'raw'
    accept = None
    if url:
        name = as_name or 'url'
        url_from = 'url_arg'
    else:
        name = source
        url, accept, url_from = find_request(record_id, source, field=field, raw=raw)
        if not url:
            return {'record_id': record_id, 'source': name, 'url': None, 'path': None,
                    'sha256': None, 'classification': None, 'http_status': None,
                    'bytes': 0, 'url_from': None, 'error': 'no URL for this source and record'}
    res = httpraw.get(url, record_id=record_id, source=name, dest_dir=dest,
                      use_cache=False, accept=accept)
    meta = res['meta']
    return {'record_id': record_id, 'source': name, 'url': url,
            'path': httpraw.relpath(res['path']), 'sha256': meta.get('sha256'),
            'classification': meta.get('classification'), 'http_status': meta.get('http_status'),
            'bytes': meta.get('bytes'), 'url_from': url_from, 'error': meta.get('error')}


def main(argv=None):
    ap = argparse.ArgumentParser(description='Fresh (no-cache) fetch into corpus/verify/<id>/raw/.')
    ap.add_argument('--id', required=True, dest='record_id')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--source', help='source name, e.g. crossref, openalex, publisher')
    g.add_argument('--url', help='an explicit http(s) URL')
    ap.add_argument('--as', dest='as_name', help='file name for --url (default: url)')
    ap.add_argument('--field', help='prefer the raw file of this display field (--source)')
    ap.add_argument('--raw', help='refetch the request saved with this raw file (--source)')
    a = ap.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', a.record_id):
        ap.error('bad --id')
    name = a.source or a.as_name or 'url'
    if not re.fullmatch(r'[a-z][a-z0-9_-]*', name) or re.search(r'_\d+$', name):
        ap.error('bad source name')
    if a.url and urllib.parse.urlsplit(a.url).scheme not in ('http', 'https'):
        ap.error('--url must be http(s)')
    out = fetch(a.record_id, source=a.source, url=a.url, as_name=a.as_name,
                field=a.field, raw=a.raw)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get('path') else 2


if __name__ == '__main__':
    sys.exit(main())
