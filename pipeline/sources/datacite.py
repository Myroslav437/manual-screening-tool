"""DataCite source (S1; spec 5.3, 6 S1).

    fetch(record, use_cache=True) -> [raw paths]
    parse(raw_path, record) -> candidates dict (5.2)
    CLI: --ids R0001,R0002 | --all  [--no-cache]

``GET https://api.datacite.org/dois/<doi>`` -> corpus/raw/<id>/datacite.json for records
whose DOI has a DataCite prefix (10.48550 arXiv, 10.5281 Zenodo), and for any other DOI
whose Crossref candidate is NOT_FOUND (a DOI registered with another agency). Records
without a DOI are skipped (Crossref does the title search for S1).

Text values: titles and abstracts are plain text in DataCite; a value that carries HTML
tags or entities (e.g. a Zenodo description) is canonicalised as ``html``, otherwise as
``text`` (7.2). The kind is recorded as ``kind:<k>`` in ``transforms``.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import json
import re

import httpraw
import compare
from sources import crossref as cr

SOURCE = 'datacite'
API = 'https://api.datacite.org/dois/'
ACCEPT = 'application/vnd.api+json'


def _crossref_not_found(record):
    p = cr.cand_path(record['record_id'], 'crossref')
    if not p.is_file():
        return False
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f).get('classification') == 'NOT_FOUND'
    except Exception:
        return False


def wanted(record):
    doi = cr.record_doi(record)
    if not doi:
        return False
    if doi.startswith(tuple(p + '/' for p in cr.DATACITE_PREFIXES)):
        return True
    return _crossref_not_found(record)


def doi_url(doi):
    return API + cr.quote_doi(doi)


def fetch(record, use_cache=True):
    doi = cr.record_doi(record)
    if not doi:
        return []
    rid = record['record_id']
    r = httpraw.get(doi_url(doi), record_id=rid, source=SOURCE, dest_dir=cr.raw_dir(rid),
                    use_cache=use_cache, accept=ACCEPT)
    return [r['path']]


def _text(raw, pointer):
    return cr.text_field(raw, pointer, cr.kind_for_plain(raw))


def _publisher_name(attrs):
    p = attrs.get('publisher')
    if isinstance(p, dict):
        return p.get('name'), '$.data.attributes.publisher.name'
    if isinstance(p, str):
        return p, '$.data.attributes.publisher'
    return None, None


_ARXIV_DOI_RE = re.compile(r'^10\.48550/arxiv\.(.+)$', re.I)


def parse(raw_path, record):
    raw_path = str(raw_path)
    cls = cr.classification_of(raw_path)
    ident = {'matched_by': 'doi', 'title_similarity': None}
    cand = cr.empty_candidate(record, SOURCE, raw_path, cls, ident)
    if cls != 'OK':
        return cand
    data = cr.read_json(raw_path)
    attrs = (data.get('data') or {}).get('attributes') or {}
    fields = cand['fields']

    titles = attrs.get('titles') or []
    main_i = next((i for i, t in enumerate(titles) if not t.get('titleType')), None)
    if main_i is not None and isinstance(titles[main_i].get('title'), str):
        f = _text(titles[main_i]['title'], f'$.data.attributes.titles[{main_i}].title')
        if f:
            fields['title'] = f
    sub_i = next((i for i, t in enumerate(titles) if t.get('titleType') == 'Subtitle'), None)
    if sub_i is not None and isinstance(titles[sub_i].get('title'), str):
        f = _text(titles[sub_i]['title'], f'$.data.attributes.titles[{sub_i}].title')
        if f:
            fields['subtitle'] = f

    descs = attrs.get('descriptions') or []
    abs_i = next((i for i, d in enumerate(descs)
                  if d.get('descriptionType') == 'Abstract' and isinstance(d.get('description'), str)
                  and d['description'].strip()), None)
    if abs_i is not None:
        f = _text(descs[abs_i]['description'], f'$.data.attributes.descriptions[{abs_i}].description')
        if f:
            fields['abstract'] = f

    authors, tr = [], set()
    for c in attrs.get('creators') or []:
        if c.get('familyName'):
            fam, t1 = cr.name_part(c.get('familyName'))
            giv, t2 = cr.name_part(c.get('givenName'))
        else:
            fam, t1 = cr.name_part(c.get('name'))
            giv, t2 = None, []
        if fam is None and giv is None:
            continue
        tr.update(t1)
        tr.update(t2)
        authors.append({'family': fam, 'given': giv})
    if authors:
        fields['authors'] = {'value': authors, 'pointer': '$.data.attributes.creators',
                             'transforms': ['author_familyName_givenName_or_name'] + sorted(tr)}

    py = attrs.get('publicationYear')
    if isinstance(py, int) or (isinstance(py, str) and py.strip().isdigit()):
        fields['year'] = {'value': int(py), 'pointer': '$.data.attributes.publicationYear',
                          'transforms': [] if isinstance(py, int) else ['int']}

    cont = attrs.get('container') or {}
    if isinstance(cont.get('title'), str) and cont['title'].strip():
        f = _text(cont['title'], '$.data.attributes.container.title')
        if f:
            fields['venue'] = f
    if 'venue' not in fields:
        name, ptr = _publisher_name(attrs)
        if isinstance(name, str) and name.strip():
            f = _text(name, ptr)
            if f:
                f['transforms'] = ['publisher_as_venue'] + f['transforms']
                fields['venue'] = f

    issn = []
    if (cont.get('identifierType') or '').upper() in ('ISSN', 'EISSN') and cont.get('identifier'):
        issn.append(cont['identifier'])
    for ri in attrs.get('relatedIdentifiers') or []:
        if (ri.get('relatedIdentifierType') or '').upper() in ('ISSN', 'EISSN') \
                and ri.get('relationType') == 'IsPartOf' and ri.get('relatedIdentifier'):
            if ri['relatedIdentifier'] not in issn:
                issn.append(ri['relatedIdentifier'])
    if issn:
        fields['issn'] = {'value': issn, 'pointer': '$.data.attributes.container.identifier',
                          'transforms': ['issn_from_container_and_relatedIdentifiers']}

    types = attrs.get('types') or {}
    for k in ('citeproc', 'resourceTypeGeneral'):
        if isinstance(types.get(k), str) and types[k]:
            fields['type'] = {'value': types[k], 'pointer': f'$.data.attributes.types.{k}',
                              'transforms': []}
            break
    if attrs.get('doi'):
        fields['doi'] = {'value': attrs['doi'], 'pointer': '$.data.attributes.doi', 'transforms': []}
    if isinstance(attrs.get('url'), str) and attrs['url']:
        fields['landing_url'] = {'value': attrs['url'], 'pointer': '$.data.attributes.url',
                                 'transforms': []}

    m = _ARXIV_DOI_RE.match(attrs.get('doi') or '')
    if m:
        fields['arxiv_id'] = {'value': m.group(1), 'pointer': '$.data.attributes.doi',
                              'transforms': ['arxiv_id_from_doi_suffix']}
    return cand


def main(argv=None):
    return cr.cli(fetch, parse, SOURCE, select=wanted, argv=argv)


if __name__ == '__main__':
    sys.exit(main())
