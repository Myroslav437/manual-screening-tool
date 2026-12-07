"""F1 tests: real inputs (records_input.json, batches.json, input_hashes.json)
and the synthetic app-test corpus in tests/fixtures/corpus/ (spec 5.2).

The fixture is generated deterministically by build_fixture() in this file:
    .venv\\Scripts\\python.exe -X utf8 -I tests\\test_inputs.py --write-fixture
Its text is synthetic filler containing lexicon terms; it is not taken from
any publication and holds no value from the screening files.

Run: .venv\\Scripts\\python.exe -X utf8 -I -m unittest discover -s tests -t .
"""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / 'pipeline'))
sys.path.insert(0, str(_HERE.parent / 'app'))

import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import unittest
import zlib

ROOT = _HERE.parent                                # sota_screening/
FIXTURE_DIR = _HERE / 'fixtures' / 'corpus'
REAL_CORPUS = ROOT / 'corpus'
DOCS = ROOT.parent / 'docs'

GROUPS = ('shared', 'spotcheck', 'screening')
FIELD_NAMES = ('title', 'abstract', 'authors', 'year', 'venue', 'doi')
FIELD_KEYS = {'value', 'source', 'url', 'raw_path', 'pointer', 'transforms', 'text_sha256', 'basis',
              'status', 'verifier'}
BASES = {'version_of_record', 'publisher_supplied_index', 'index', 'file'}
STATUSES = {'VERIFIED_PUBLISHER', 'VERIFIED_INDEX', 'VERSIONS_DIFFER', 'SINGLE_SOURCE', 'FILE_ONLY',
            'NOT_FOUND', 'FAILED', 'UNVERIFIED_STALE'}
ABSTRACT_STATES = {'web', 'FILE_ONLY', 'none'}
COMPARISON_RESULTS = {'same', 'minor', 'differs', 'n/a'}
SPAN_CLASSES = {'whitespace', 'punctuation_spacing', 'quote_dash', 'case', 'math', 'leading_label',
                'trailing_copyright', 'SUBSTANTIVE'}
LINK_KEYS = {'doi_url', 'landing_url', 'oa_pdf_url', 'arxiv_url', 'file_url', 'status', 'verifier'}
FIG_JSON_KEYS = {'source_url', 'source_version', 'page', 'dpi', 'caption_bbox', 'caption', 'pdf_sha256',
                 'pymupdf_version', 'png_sha256'}
FACT_KEYS = {'type', 'venue', 'year', 'arxiv_only', 'abstract_basis', 'abstract_status', 'file_comparison',
             'figure'}
RECORD_KEYS = {'record_id', 'group', 'order', 'file_fields', 'fields', 'abstract_state', 'file_comparison',
               'links', 'figure', 'facts'}
FILE_FIELD_KEYS = {'title', 'abstract', 'year', 'venue', 'doi', 'url'}
RAW_META_KEYS = {'url', 'final_url', 'http_status', 'headers', 'fetched_at', 'sha256', 'classification'}
FILE_SOURCE = "screening file (Milad's export)"
BUILT_AT = '2026-12-04T00:00:00Z'
FETCHED_AT = '2026-12-04T00:00:00Z'


# ---------------------------------------------------------------- helpers

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    with open(path, 'rb') as f:
        return sha256_bytes(f.read())


def text_sha256(value):
    """SHA-256 of a display value: UTF-8 of the string itself; for non-strings
    (year, authors list) the compact JSON with sorted keys."""
    if value is None:
        return None
    if isinstance(value, str):
        return sha256_bytes(value.encode('utf-8'))
    return sha256_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8'))


def json_pointer_get(obj, pointer):
    """Resolve the simple JSON paths the fixture uses: $.key, $.key[0], $.a.b."""
    assert pointer.startswith('$'), pointer
    for name, idx in re.findall(r'\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]', pointer[1:]):
        obj = obj[name] if name else obj[int(idx)]
    return obj


def write_png(path, width, height, painter):
    """Write an 8-bit RGB PNG with zlib + struct only. painter(x, y) -> (r, g, b)
    is called per pixel row-wise; returns the PNG bytes."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)                                   # filter: none
        raw.extend(painter(y, width))
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
    png = (b'\x89PNG\r\n\x1a\n'
           + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
           + chunk(b'IDAT', zlib.compress(bytes(raw), 9))
           + chunk(b'IEND', b''))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return png


def read_png_header(data):
    """Validate PNG structure (signature, chunk CRCs, IDAT inflates to the right
    size). Returns (width, height)."""
    assert data[:8] == b'\x89PNG\r\n\x1a\n', 'bad PNG signature'
    pos, width, height, idat, seen_end = 8, None, None, b'', False
    while pos < len(data):
        (length,) = struct.unpack('>I', data[pos:pos + 4])
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        (crc,) = struct.unpack('>I', data[pos + 8 + length:pos + 12 + length])
        assert zlib.crc32(tag + body) & 0xffffffff == crc, f'bad CRC in {tag!r}'
        if tag == b'IHDR':
            width, height, depth, ctype = struct.unpack('>IIBB', body[:10])
            assert (depth, ctype) == (8, 2)
        elif tag == b'IDAT':
            idat += body
        elif tag == b'IEND':
            seen_end = True
        pos += 12 + length
    assert seen_end and width and height
    assert len(zlib.decompress(idat)) == height * (1 + 3 * width)
    return width, height


def _painter(seed, height, caption_rows=None):
    """Deterministic synthetic 'figure': white page, grey frame, five coloured
    bars, and a hatched dark band where the caption block is."""
    palette = [(66, 103, 178), (219, 112, 52), (76, 153, 92), (150, 90, 160), (200, 170, 40)]
    y0 = int(0.10 * height)
    y1 = (caption_rows[0] - int(0.02 * height)) if caption_rows else int(0.90 * height)

    def rows(y, w):
        line = bytearray(bytes([255]) * (3 * w))
        if caption_rows and caption_rows[0] <= y < caption_rows[1]:
            for x in range(int(w * 0.07), int(w * 0.93)):
                if (x // 7 + y // 5) % 3:
                    line[3 * x:3 * x + 3] = bytes([80, 80, 80])
            return bytes(line)
        if y in (2, 3, height - 3, height - 4):
            return bytes([160]) * (3 * w)
        if y0 <= y < y1:
            bw = max(1, int(w * 0.1))
            for i in range(5):
                x0 = int(w * (0.12 + 0.16 * i))
                bar_top = y0 + (seed * 37 + i * 53) % max(1, (y1 - y0) // 2)
                if y >= bar_top:
                    line[3 * x0:3 * (x0 + bw)] = bytes(palette[(seed + i) % 5]) * bw
        return bytes(line)
    return rows


# ---------------------------------------------------------------- fixture content (synthetic)

FILLER = [
    'This synthetic fixture sentence mentions visual analytics and time series for display testing.',
    'A second filler line refers to explainability, SHAP values and feature importance in a placeholder system.',
    'Placeholder text about an interactive visualization of multivariate sensor streams follows here.',
    'The neural network and LSTM terms appear only so that highlighting can be exercised.',
    'Filler: a dashboard, a user study and an expert case study are named without any meaning.',
    'Synthetic words: counterfactuals, saliency, attribution, temporal, sequential and forecasting.',
    'Electronic health records, EHR and event logs are listed here as lexicon probes only.',
    'Machine learning, deep learning and transformer appear in this artificial sentence.',
    'Neutral filler without lexicon terms keeps the paragraph long enough for layout checks.',
    'Multi-modal and multimodal spellings, time-series with a hyphen, and visual exploration close the set.',
]


def filler(start, n, numbered=False):
    out = []
    for k in range(n):
        s = FILLER[(start + k) % len(FILLER)]
        out.append(f'({start + k + 1}) {s}' if numbered else s)
    return ' '.join(out)


def long_abstract():
    paras, k = [], 0
    while sum(len(p) for p in paras) + 2 * max(0, len(paras) - 1) < 3000:
        paras.append(filler(k, 4, numbered=True))
        k += 4
    return '\n\n'.join(paras)


SPECIAL_TITLE = 'Fixture <b>markup</b> & "straight" and \u201ccurly\u201d quotes with $\\alpha < \\beta$ in a title'
SPECIAL_ABSTRACT = (
    'Literal markup must stay text: <script>alert(1)</script>, <i>not italic</i> and &amp; as typed. '
    'Comparisons x < y && y > z, the ampersand in R&D, \'single\' and "double" quotes, '
    '\u2018curly single\u2019 and \u201ccurly double\u201d quotes. '
    'TeX survives verbatim: $\\mathcal{O}(n^2)$, $\\sum_{i=1}^{N} \\phi_i$ and \\textbf{bold}. '
    'Dashes \u2013 en and \u2014 em, a non-breaking\u00a0space, and the lexicon terms saliency and time series.\n\n'
    'Second paragraph: interactive visualization with an LSTM on sensor data, 5 % < 10 % & so on.'
)
ARXIV_CAPTION = 'Figure 1: Synthetic overview of a placeholder dashboard; x < y & "quoted" label.'

AUTHORS = {
    'short': [{'family': 'Testerson', 'given': 'Ada'}, {'family': 'Kowalczyk', 'given': 'Zofia'}],
    'diacritics': [{'family': '\u0160imi\u0107', 'given': 'Ivo'}, {'family': '\u00d8stergaard', 'given': 'Lene'},
                   {'family': 'Kovalenko', 'given': 'Oksana'}, {'family': "O'Neil", 'given': 'Pat'},
                   {'family': 'van der Berg', 'given': 'Jan'},
                   {'family': 'M\u00fcller-L\u00fcdenscheidt', 'given': 'J\u00f6rg'},
                   {'family': 'Placeholder', 'given': 'A.'}, {'family': 'Placeholder', 'given': 'B.'},
                   {'family': 'Placeholder', 'given': 'C.'}, {'family': 'Placeholder', 'given': 'D.'},
                   {'family': 'Placeholder', 'given': 'E.'}, {'family': 'Placeholder', 'given': 'F.'}],
    'single': [{'family': 'Solo', 'given': 'Sam'}],
}

# One spec per synthetic record. Keys: group, type, venue, year, doi (None = no DOI), authors,
# title, abstract (web; None = no web abstract), file_abstract, abstract source/status/basis,
# comparison, spans, figure ('pdf', page) | ('arxiv', version) | None, plus per-field status overrides.
RECORDS = [
    dict(id='T0001', group='shared', type='journal-article', venue='Synthetic Journal of Fixtures', year=2024,
         doi='10.5555/fixture.t0001', authors='short', title='Fixture record one: visual analytics placeholder',
         abstract=filler(0, 5), file_abstract=filler(0, 5), src='publisher', status='VERIFIED_PUBLISHER',
         comparison='same', figure=('pdf', 2)),
    dict(id='T0002', group='shared', type='proceedings-article', venue='Proceedings of a Fixture Workshop', year=2023,
         doi='10.5555/fixture.t0002', authors='single', title='Fixture record two: text only in the file',
         abstract=None, file_abstract=filler(2, 3), src=None, status='FILE_ONLY', comparison='n/a',
         figure=None, title_status='VERIFIED_INDEX', title_src='openalex'),
    dict(id='T0003', group='shared', type='journal-article', venue='Synthetic Journal of Fixtures', year=2022,
         doi='10.5555/fixture.t0003', authors='short', title='Fixture record three: versions differ',
         abstract=filler(4, 3).replace('multivariate sensor streams', 'multivariate  sensor streams'),
         file_abstract=filler(4, 3).replace('multivariate sensor streams', 'multivariate signal streams'),
         src='crossref', status='VERSIONS_DIFFER', comparison='differs',
         spans=[{'class': 'SUBSTANTIVE', 'file': 'multivariate signal streams', 'web': 'multivariate  sensor streams'},
                {'class': 'whitespace', 'file': 'multivariate signal', 'web': 'multivariate  sensor'}],
         figure=('pdf', 1)),
    dict(id='T0004', group='spotcheck', type='journal-article', venue='Fixture Transactions on Placeholders',
         year=2021, doi='10.5555/fixture.t0004', authors='short',
         title='Fixture record four: \u201cminor\u201d differences \u2013 quotes and dashes',
         abstract='The \u201cfixture\u201d text uses curly quotes \u2013 and an en dash. ' + filler(1, 3),
         file_abstract='The "fixture" text uses curly quotes - and an en dash. ' + filler(1, 3),
         src='europepmc', status='VERIFIED_INDEX', comparison='minor',
         spans=[{'class': 'quote_dash', 'file': '"fixture"', 'web': '\u201cfixture\u201d'},
                {'class': 'quote_dash', 'file': 'quotes - and', 'web': 'quotes \u2013 and'}],
         figure=None),
    dict(id='T0005', group='spotcheck', type='proceedings-article', venue='Proceedings of a Fixture Workshop',
         year=2020, doi='10.5555/fixture.t0005', authors='single',
         title='Fixture record five: no abstract anywhere, figure only', abstract=None, file_abstract=None,
         src=None, status='NOT_FOUND', comparison='n/a', figure=('pdf', 3)),
    dict(id='T0006', group='spotcheck', type='proceedings-article', venue='Proceedings of <Fixture> & Co',
         year=2025, doi='10.5555/fixture.t0006', authors='diacritics', title=SPECIAL_TITLE,
         abstract=SPECIAL_ABSTRACT, file_abstract=SPECIAL_ABSTRACT, src='crossref', status='VERIFIED_PUBLISHER',
         comparison='same', figure=('arxiv', 'v3'), arxiv_id='2501.00006'),
    dict(id='T0007', group='spotcheck', type='journal-article', venue='Fixture Transactions on Placeholders',
         year=2019, doi='10.5555/fixture.t0007', authors='diacritics',
         title='Fixture record seven: index text, publisher blocked',
         abstract=filler(6, 4), file_abstract=filler(6, 4), src='openalex', status='VERIFIED_INDEX',
         comparison='same', figure=None),
    dict(id='T0008', group='spotcheck', type='book-chapter', venue=None, year=2018,
         doi='10.5555/fixture.t0008', authors='short', title='Fixture record eight: single source, no venue',
         abstract=filler(3, 2), file_abstract=filler(3, 2), src='semanticscholar', status='SINGLE_SOURCE',
         comparison='same', figure=('pdf', 1), venue_status='NOT_FOUND'),
    dict(id='T0009', group='screening', type='journal-article', venue='Synthetic Journal of Fixtures', year=2024,
         doi='10.5555/fixture.t0009', authors='diacritics', title='Fixture record nine: a very long abstract',
         abstract=long_abstract(), file_abstract=long_abstract(), src='crossref', status='VERIFIED_PUBLISHER',
         comparison='same', figure=('pdf', 2)),
    dict(id='T0010', group='screening', type='preprint', venue='arXiv', year=2025,
         doi='10.48550/arXiv.2501.00010', authors='short', title='Fixture record ten: arXiv-only preprint',
         abstract=filler(5, 4), file_abstract=filler(5, 4), src='arxiv', status='VERIFIED_PUBLISHER',
         comparison='same', figure=('arxiv', 'v2'), arxiv_id='2501.00010', arxiv_only=True),
    dict(id='T0011', group='screening', type='journal-article', venue='Fixture Transactions on Placeholders',
         year=2023, doi='10.5555/fixture.t0011', authors='short',
         title='Fixture record eleven: authors failed verification',
         abstract=filler(7, 3), file_abstract=filler(7, 3), src='datacite', status='VERIFIED_PUBLISHER',
         comparison='same', figure=None, authors_status='FAILED', year_status='UNVERIFIED_STALE'),
    dict(id='T0012', group='screening', type='journal-article', venue='Synthetic Journal of Fixtures', year=2022,
         doi=None, authors='single', title='Fixture record twelve: no DOI, leading label in the file',
         abstract=filler(8, 3), file_abstract='Abstract: ' + filler(8, 3), src='europepmc',
         status='VERIFIED_INDEX', comparison='minor',
         spans=[{'class': 'leading_label', 'file': 'Abstract: ', 'web': ''}], figure=None),
]

SOURCE_BASIS = {'publisher': 'version_of_record', 'crossref': 'version_of_record', 'datacite': 'version_of_record',
                'arxiv': 'version_of_record', 'europepmc': 'publisher_supplied_index', 'openalex': 'index',
                'semanticscholar': 'index'}
SOURCE_URL = {
    'publisher': 'https://publisher.example.org/article/{doi}',
    'crossref': 'https://api.crossref.org/works/{doi}',
    'datacite': 'https://api.datacite.org/dois/{doi}',
    'arxiv': 'http://export.arxiv.org/api/query?id_list={arxiv}',
    'europepmc': 'https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=DOI:{doi}',
    'openalex': 'https://api.openalex.org/works/doi:{doi}',
    'semanticscholar': 'https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}',
}


def _field(name, value, source, rec, status, verifier, transforms=None):
    if value is None:
        return {'value': None, 'source': None, 'url': None, 'raw_path': None, 'pointer': None, 'transforms': [],
                'text_sha256': None, 'basis': None, 'status': 'NOT_FOUND', 'verifier': verifier}
    if source == 'file':
        return {'value': value, 'source': FILE_SOURCE, 'url': None, 'raw_path': None,
                'pointer': f'records_input.json:{rec["id"]}.file_fields.{name}', 'transforms': [],
                'text_sha256': text_sha256(value), 'basis': 'file', 'status': status, 'verifier': verifier}
    doi = rec['doi'] or 'none'
    return {'value': value, 'source': source,
            'url': SOURCE_URL[source].format(doi=doi, arxiv=rec.get('arxiv_id', '')),
            'raw_path': f'raw/{rec["id"]}/{source}.json', 'pointer': f'$.{name}',
            'transforms': list(transforms or ['collapse_spaces', 'trim']),
            'text_sha256': text_sha256(value), 'basis': SOURCE_BASIS[source], 'status': status,
            'verifier': verifier}


def _figure_text(rec):
    fig = rec['figure']
    if fig is None:
        return None
    return f'OA PDF p. {fig[1]}' if fig[0] == 'pdf' else f'arXiv HTML {fig[1]}'


def build_fixture(out_dir):
    """Write the synthetic corpus to out_dir (corpus.json, raw/, figures/, MANIFEST.sha256)."""
    out_dir = pathlib.Path(out_dir)
    for sub in ('raw', 'figures'):
        if (out_dir / sub).exists():
            shutil.rmtree(out_dir / sub)
    out_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(RECORDS, key=lambda r: (GROUPS.index(r['group']), r['id']))
    records = []
    for order, rec in enumerate(ordered, start=1):
        rid = rec['id']
        batch = f'fx{1 + (order - 1) // 6}'
        vt, vf = f'VT-{batch}', f'VF-{batch}'
        main = rec['src'] or 'crossref'
        title_src = rec.get('title_src', main)
        file_doi = rec['doi']
        file_url = (f'https://doi.org/{file_doi}' if file_doi else f'https://repository.example.org/{rid.lower()}')
        file_fields = {'title': rec['title'], 'abstract': rec['file_abstract'], 'year': str(rec['year']),
                       'venue': rec['venue'], 'doi': file_doi, 'url': file_url}

        # raw responses (synthetic JSON, values verbatim) + sidecars
        per_source = {}
        def put(source, key, value):
            per_source.setdefault(source, {})[key] = value
        put(title_src, 'title', rec['title'])
        if rec['abstract'] is not None:
            put(main, 'abstract', rec['abstract'])
        authors = AUTHORS[rec['authors']]
        put(main, 'authors', authors)
        put(main, 'year', rec['year'])
        if rec['venue'] is not None and rec.get('venue_status') != 'NOT_FOUND':
            put(main, 'venue', rec['venue'])
        if file_doi:
            put(main, 'doi', file_doi)
        for source, body in per_source.items():
            data = json.dumps(body, ensure_ascii=False, indent=1).encode('utf-8')
            raw = out_dir / 'raw' / rid / f'{source}.json'
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_bytes(data)
            meta = {'url': SOURCE_URL[source].format(doi=file_doi or 'none', arxiv=rec.get('arxiv_id', '')),
                    'final_url': SOURCE_URL[source].format(doi=file_doi or 'none', arxiv=rec.get('arxiv_id', '')),
                    'http_status': 200,
                    'headers': {'content-type': 'application/json; charset=utf-8', 'x-amzn-waf-action': None,
                                'cf-mitigated': None, 'retry-after': None},
                    'fetched_at': FETCHED_AT, 'sha256': sha256_bytes(data), 'classification': 'OK'}
            (raw.parent / f'{source}.json.meta.json').write_text(
                json.dumps(meta, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')

        st = rec['status']
        if rec['status'] == 'FILE_ONLY':
            abstract = _field('abstract', rec['file_abstract'], 'file', rec, 'FILE_ONLY', vt)
            abstract_state = 'FILE_ONLY'
        elif rec['abstract'] is None:
            abstract = _field('abstract', None, None, rec, 'NOT_FOUND', vt)
            abstract_state = 'none'
        else:
            abstract = _field('abstract', rec['abstract'], main, rec, st, vt)
            abstract_state = 'web'
        default = 'VERIFIED_PUBLISHER' if SOURCE_BASIS.get(main) == 'version_of_record' else 'VERIFIED_INDEX'
        fields = {
            'title': _field('title', rec['title'], title_src, rec, rec.get('title_status', default), vt),
            'abstract': abstract,
            'authors': _field('authors', authors, main, rec, rec.get('authors_status', default), vt, transforms=[]),
            'year': _field('year', rec['year'], main, rec, rec.get('year_status', default), vt, transforms=[]),
            'venue': _field('venue', None if rec.get('venue_status') == 'NOT_FOUND' else rec['venue'], main, rec,
                            rec.get('venue_status', default), vt),
            'doi': _field('doi', file_doi, main, rec, default, vt, transforms=[]),
        }

        arxiv_id = rec.get('arxiv_id')
        links = {
            'doi_url': f'https://doi.org/{file_doi}' if file_doi else None,
            'landing_url': (f'https://publisher.example.org/article/{file_doi}' if file_doi and not rec.get('arxiv_only')
                            else (f'https://arxiv.org/abs/{arxiv_id}' if arxiv_id
                                  else f'https://repository.example.org/{rid.lower()}')),
            'oa_pdf_url': (f'https://arxiv.org/pdf/{arxiv_id}' if arxiv_id
                           else (f'https://repository.example.org/{rid.lower()}.pdf' if rec['figure'] else None)),
            'arxiv_url': f'https://arxiv.org/abs/{arxiv_id}' if arxiv_id else None,
            'file_url': file_url,
            'status': 'VERIFIED_PUBLISHER', 'verifier': vf,
        }

        figure = None
        if rec['figure']:
            kind, arg = rec['figure']
            seed = int(rid[1:])
            if kind == 'pdf':
                w, h = 1105, 1430                                  # US Letter at 130 dpi
                bbox = [72.0, 330.0 + 10 * seed, 540.0, 362.5 + 10 * seed]
                cap = (int(bbox[1] * 130 / 72), int(bbox[3] * 130 / 72))
                painter = _painter(seed, h, cap)
                png = write_png(out_dir / 'figures' / rid / 'fig1.png', w, h, painter)
                fig = {'source_url': links['oa_pdf_url'], 'source_version': None, 'page': arg, 'dpi': 130,
                       'caption_bbox': bbox, 'caption': None,
                       'pdf_sha256': sha256_bytes(f'synthetic pdf {rid}'.encode()), 'pymupdf_version': '1.28.2',
                       'png_sha256': sha256_bytes(png)}
            else:
                w, h = 640, 360
                painter = _painter(seed, h)
                png = write_png(out_dir / 'figures' / rid / 'fig1.png', w, h, painter)
                fig = {'source_url': f'https://arxiv.org/html/{arxiv_id}{arg}/x1.png', 'source_version': arg,
                       'page': None, 'dpi': None, 'caption_bbox': None, 'caption': ARXIV_CAPTION,
                       'pdf_sha256': None, 'pymupdf_version': None, 'png_sha256': sha256_bytes(png)}
            (out_dir / 'figures' / rid / 'fig1.json').write_text(
                json.dumps(fig, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
            figure = dict(fig, png=f'figures/{rid}/fig1.png', status='VERIFIED_PUBLISHER', verifier=vf)

        file_comparison = {'abstract': rec['comparison'],
                           'classes': sorted({s['class'] for s in rec.get('spans', [])}),
                           'spans': rec.get('spans', [])}
        facts = {'type': rec['type'], 'venue': fields['venue']['value'], 'year': rec['year'],
                 'arxiv_only': bool(rec.get('arxiv_only')), 'abstract_basis': abstract['basis'],
                 'abstract_status': abstract['status'], 'file_comparison': rec['comparison'],
                 'figure': _figure_text(rec)}
        records.append({'record_id': rid, 'group': rec['group'], 'order': order, 'file_fields': file_fields,
                        'fields': fields, 'abstract_state': abstract_state, 'file_comparison': file_comparison,
                        'links': links, 'figure': figure, 'facts': facts})

    corpus_bytes = (json.dumps({'built_at': BUILT_AT, 'records': records}, ensure_ascii=False, indent=1)
                    + '\n').encode('utf-8')
    (out_dir / 'corpus.json').write_bytes(corpus_bytes)
    manifest_files = ['corpus.json'] + sorted(
        p.relative_to(out_dir).as_posix() for p in (out_dir / 'figures').rglob('*') if p.is_file())
    lines = [f'{sha256_file(out_dir / rel)}  {rel}' for rel in manifest_files]
    (out_dir / 'MANIFEST.sha256').write_bytes(('\n'.join(lines) + '\n').encode('utf-8'))
    return out_dir


def tree_digest(root):
    root = pathlib.Path(root)
    return {p.relative_to(root).as_posix(): sha256_file(p)
            for p in sorted(root.rglob('*')) if p.is_file() and not p.name.startswith('.')}


# ---------------------------------------------------------------- fixture tests

def load_fixture():
    with open(FIXTURE_DIR / 'corpus.json', encoding='utf-8') as f:
        return json.load(f)


class TestFixtureCorpus(unittest.TestCase):
    """tests/fixtures/corpus/ is a valid spec-5.2 corpus covering the app's edge cases."""

    @classmethod
    def setUpClass(cls):
        if not (FIXTURE_DIR / 'corpus.json').exists():
            raise unittest.SkipTest('fixture corpus missing: run tests/test_inputs.py --write-fixture')
        cls.corpus = load_fixture()
        cls.records = cls.corpus['records']
        cls.by_id = {r['record_id']: r for r in cls.records}

    def test_strict_utf8_and_no_mojibake(self):
        for p in [FIXTURE_DIR / 'corpus.json', *FIXTURE_DIR.rglob('*.json')]:
            text = p.read_bytes().decode('utf-8', errors='strict')
            for bad in ('\ufffd', '\u00c3', '\u00e2\u20ac'):
                self.assertNotIn(bad, text, p.name)

    def test_top_level_and_ids(self):
        self.assertEqual(set(self.corpus), {'built_at', 'records'})
        self.assertEqual(len(self.records), 12)
        self.assertEqual(sorted(self.by_id), [f'T{i:04d}' for i in range(1, 13)])
        self.assertEqual({r['group'] for r in self.records}, set(GROUPS))

    def test_display_order(self):
        expected = sorted(self.records, key=lambda r: (GROUPS.index(r['group']), r['record_id']))
        self.assertEqual([r['record_id'] for r in self.records], [r['record_id'] for r in expected])
        self.assertEqual([r['order'] for r in self.records], list(range(1, 13)))

    def test_record_shape(self):
        for r in self.records:
            with self.subTest(r['record_id']):
                self.assertEqual(set(r), RECORD_KEYS)
                self.assertIn(r['group'], GROUPS)
                self.assertEqual(set(r['file_fields']), FILE_FIELD_KEYS)
                self.assertEqual(set(r['fields']), set(FIELD_NAMES))
                self.assertIn(r['abstract_state'], ABSTRACT_STATES)
                self.assertEqual(set(r['links']), LINK_KEYS)
                self.assertEqual(set(r['facts']), FACT_KEYS)
                self.assertIn(r['links']['status'], STATUSES)
                self.assertIsInstance(r['links']['verifier'], str)

    def test_fields(self):
        for r in self.records:
            for name, f in r['fields'].items():
                with self.subTest(r['record_id'], field=name):
                    self.assertEqual(set(f), FIELD_KEYS)
                    self.assertIn(f['status'], STATUSES)
                    self.assertIsInstance(f['verifier'], str)
                    self.assertIsInstance(f['transforms'], list)
                    self.assertEqual(f['text_sha256'], text_sha256(f['value']))
                    if f['value'] is None:
                        self.assertEqual(f['status'], 'NOT_FOUND')
                        continue
                    self.assertIn(f['basis'], BASES)
                    if name == 'authors':
                        self.assertIsInstance(f['value'], list)
                        for a in f['value']:
                            self.assertEqual(set(a), {'family', 'given'})
                    elif name == 'year':
                        self.assertIsInstance(f['value'], int)
                    else:
                        self.assertIsInstance(f['value'], str)
                    if f['basis'] == 'file':
                        self.assertEqual(f['source'], FILE_SOURCE)
                        self.assertIsNone(f['raw_path'])
                        self.assertEqual(f['value'], r['file_fields'][name])
                    else:
                        raw = FIXTURE_DIR / f['raw_path']
                        self.assertTrue(raw.is_file(), f['raw_path'])
                        with open(raw, encoding='utf-8') as fh:
                            self.assertEqual(json_pointer_get(json.load(fh), f['pointer']), f['value'])

    def test_raw_sidecars(self):
        raws = [p for p in (FIXTURE_DIR / 'raw').rglob('*') if p.is_file() and not p.name.endswith('.meta.json')]
        self.assertTrue(raws)
        for p in raws:
            meta_path = p.with_name(p.name + '.meta.json')
            with open(meta_path, encoding='utf-8') as f:
                meta = json.load(f)
            self.assertEqual(set(meta), RAW_META_KEYS)
            self.assertEqual(meta['sha256'], sha256_file(p))
            self.assertEqual(set(meta['headers']), {'content-type', 'x-amzn-waf-action', 'cf-mitigated', 'retry-after'})
            self.assertIn(meta['classification'], {'OK', 'BLOCKED', 'NOT_FOUND', 'UNREACHABLE', 'ERROR'})

    def test_abstract_state_consistency(self):
        for r in self.records:
            a, state = r['fields']['abstract'], r['abstract_state']
            with self.subTest(r['record_id']):
                if state == 'none':
                    self.assertIsNone(a['value'])
                    self.assertIsNone(r['file_fields']['abstract'])
                elif state == 'FILE_ONLY':
                    self.assertEqual((a['basis'], a['status']), ('file', 'FILE_ONLY'))
                    self.assertEqual(a['value'], r['file_fields']['abstract'])
                else:
                    self.assertNotEqual(a['basis'], 'file')
                if r['file_fields']['abstract']:
                    self.assertIsNotNone(a['value'], 'record with a file abstract must have a display abstract')

    def test_file_comparison(self):
        for r in self.records:
            fc = r['file_comparison']
            with self.subTest(r['record_id']):
                self.assertEqual(set(fc), {'abstract', 'classes', 'spans'})
                self.assertIn(fc['abstract'], COMPARISON_RESULTS)
                for s in fc['spans']:
                    self.assertEqual(set(s), {'class', 'file', 'web'})
                    self.assertIn(s['class'], SPAN_CLASSES)
                    self.assertLessEqual(max(len(s['file']), len(s['web'])), 80)
                self.assertEqual(sorted(set(fc['classes'])), sorted({s['class'] for s in fc['spans']}))
                self.assertEqual(fc['abstract'] == 'differs', 'SUBSTANTIVE' in fc['classes'])
                if fc['abstract'] in ('same', 'n/a'):
                    self.assertEqual(fc['spans'], [])

    def test_facts(self):
        for r in self.records:
            f = r['facts']
            with self.subTest(r['record_id']):
                self.assertEqual(f['abstract_basis'], r['fields']['abstract']['basis'])
                self.assertEqual(f['abstract_status'], r['fields']['abstract']['status'])
                self.assertEqual(f['file_comparison'], r['file_comparison']['abstract'])
                self.assertEqual(f['venue'], r['fields']['venue']['value'])
                self.assertIsInstance(f['arxiv_only'], bool)
                self.assertEqual(f['figure'] is None, r['figure'] is None)

    def test_figures(self):
        for r in self.records:
            fig = r['figure']
            if fig is None:
                continue
            with self.subTest(r['record_id']):
                self.assertEqual(set(fig), FIG_JSON_KEYS | {'png', 'status', 'verifier'})
                self.assertIn(fig['status'], STATUSES)
                png_path = FIXTURE_DIR / fig['png']
                data = png_path.read_bytes()
                self.assertEqual(sha256_bytes(data), fig['png_sha256'])
                read_png_header(data)
                with open(png_path.with_name('fig1.json'), encoding='utf-8') as f:
                    fj = json.load(f)
                self.assertEqual(set(fj), FIG_JSON_KEYS)
                self.assertEqual(fj, {k: fig[k] for k in FIG_JSON_KEYS})
                if fig['dpi'] is not None:                 # OA PDF: whole page, no caption text
                    self.assertEqual(fig['dpi'], 130)
                    self.assertIsNone(fig['caption'])
                    self.assertEqual(len(fig['caption_bbox']), 4)
                    self.assertIsInstance(fig['page'], int)
                else:                                      # arXiv HTML: caption text, version
                    self.assertIsInstance(fig['caption'], str)
                    self.assertRegex(fig['source_version'], r'^v\d+$')
        for d in (FIXTURE_DIR / 'figures').iterdir():
            self.assertIsNotNone(self.by_id[d.name]['figure'], f'stray figure dir {d.name}')

    def test_manifest(self):
        lines = (FIXTURE_DIR / 'MANIFEST.sha256').read_text(encoding='utf-8').splitlines()
        listed = {}
        for line in lines:
            m = re.fullmatch(r'([0-9a-f]{64})  (\S+)', line)
            self.assertIsNotNone(m, line)
            listed[m.group(2)] = m.group(1)
        expected = {'corpus.json'} | {p.relative_to(FIXTURE_DIR).as_posix()
                                      for p in (FIXTURE_DIR / 'figures').rglob('*') if p.is_file()}
        self.assertEqual(set(listed), expected)
        for rel, digest in listed.items():
            self.assertEqual(sha256_file(FIXTURE_DIR / rel), digest, rel)

    def test_required_coverage(self):
        recs = self.records
        groups = [r['group'] for r in recs]
        self.assertTrue(all(groups.count(g) >= 3 for g in GROUPS))
        self.assertTrue(any(r['abstract_state'] == 'FILE_ONLY' for r in recs), 'FILE_ONLY')
        self.assertTrue(any(r['abstract_state'] == 'none' and r['figure'] for r in recs), 'no abstract + figure')
        self.assertTrue(any(r['figure'] is None for r in recs), 'no figure')
        self.assertTrue(any(r['fields']['abstract']['status'] == 'VERSIONS_DIFFER'
                            and r['file_comparison']['abstract'] == 'differs' for r in recs), 'VERSIONS_DIFFER + diff')
        self.assertTrue(any(r['group'] == 'shared' and r['file_comparison']['abstract'] == 'differs' for r in recs))
        texts = [r['fields'][k]['value'] or '' for r in recs for k in ('title', 'abstract')]
        for needle in ('<', '&', '"', '\u201c', '$\\'):
            self.assertTrue(any(needle in t for t in texts), f'special text {needle!r}')
        self.assertTrue(any(len(r['fields']['abstract']['value'] or '') >= 3000 for r in recs), '3,000 chars')
        self.assertTrue(any(r['facts']['arxiv_only'] and r['facts']['type'] == 'preprint' for r in recs), 'arXiv only')
        self.assertTrue(any(r['figure'] and r['figure']['caption'] for r in recs), 'arXiv HTML caption')
        self.assertTrue(any(r['figure'] and r['figure']['dpi'] == 130 for r in recs), 'OA PDF figure')
        self.assertTrue(any(r['links']['doi_url'] is None for r in recs), 'no DOI')
        statuses = {f['status'] for r in recs for f in r['fields'].values()}
        self.assertTrue({'VERIFIED_PUBLISHER', 'VERIFIED_INDEX', 'FAILED', 'NOT_FOUND'} <= statuses)

    def test_text_is_synthetic_and_r1_clean(self):
        pattern = re.compile(r'\b(include|exclude|unsure|relevan\w*|in scope|out of scope|E[1-6])\b', re.I)
        text = (FIXTURE_DIR / 'corpus.json').read_text(encoding='utf-8')
        self.assertIsNone(pattern.search(text))
        for r in self.records:
            self.assertTrue(r['fields']['title']['value'].startswith('Fixture'), r['record_id'])

    def test_fixture_is_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_fixture(tmp)
            self.assertEqual(tree_digest(tmp), tree_digest(FIXTURE_DIR))


# ---------------------------------------------------------------- real-input tests

class TestRealInputs(unittest.TestCase):
    """corpus/records_input.json, batches.json and input_hashes.json (counts and hashes only)."""

    @classmethod
    def setUpClass(cls):
        p = REAL_CORPUS / 'records_input.json'
        if not p.exists():
            raise unittest.SkipTest('corpus/records_input.json not built yet (run pipeline/extract_records.py)')
        with open(p, encoding='utf-8') as f:
            cls.records = json.load(f)

    def test_counts_and_ids(self):
        groups = {g: sum(1 for r in self.records if r['group'] == g) for g in GROUPS}
        self.assertEqual(groups, {'shared': 12, 'spotcheck': 60, 'screening': 48})
        ids = [r['record_id'] for r in self.records]
        self.assertEqual(len(set(ids)), 120)
        self.assertTrue(all(re.fullmatch(r'R\d{4}', i) for i in ids))

    def test_shape_has_no_extra_columns(self):
        for r in self.records:
            self.assertEqual(set(r), {'record_id', 'group', 'source_file', 'sheet', 'row', 'file_fields'})
            self.assertEqual(list(r['file_fields']), ['title', 'abstract', 'year', 'venue', 'doi', 'url'])
            self.assertIn((r['source_file'], r['sheet']), {('Screening_Myroslav.xlsx', 'Screening_Myroslav'),
                                                           ('SpotCheck_Exclusions.xlsx', 'Myroslav')})
            self.assertTrue(3 <= r['row'] <= 62)
            self.assertEqual(r['source_file'] == 'SpotCheck_Exclusions.xlsx', r['group'] == 'spotcheck')

    def test_gaps_match_spec(self):
        no_abs = sum(1 for r in self.records if not r['file_fields']['abstract'])
        no_doi = sum(1 for r in self.records if not r['file_fields']['doi'])
        self.assertEqual((no_abs, no_doi), (8, 4))

    def test_extractor_reads_only_columns_a_to_g(self):
        src = (ROOT / 'pipeline' / 'extract_records.py').read_text(encoding='utf-8')
        self.assertTrue('read_only=True' in src, 'extractor must open workbooks read-only')
        self.assertTrue('max_col=MAX_COL' in src, 'extractor must bound columns')
        self.assertTrue(re.search(r'MAX_COL = 7\b', src), 'MAX_COL must be 7 (column G)')
        # the sheet 'Milad' is never opened, and no cell is addressed outside A-G
        self.assertIsNone(re.search(r"""\[\s*['"]Milad['"]\s*\]|get_sheet_by_name""", src))
        self.assertIsNone(re.search(r'\.(cell|iter_cols)\(|max_col\s*=\s*(?!MAX_COL)', src))

    def test_batches(self):
        p = REAL_CORPUS / 'batches.json'
        if not p.exists():
            self.skipTest('corpus/batches.json not built yet')
        with open(p, encoding='utf-8') as f:
            batches = json.load(f)
        self.assertEqual([b['id'] for b in batches], [f'b{i}' for i in range(1, 9)])
        self.assertTrue(all(len(b['ids']) == 15 for b in batches))
        flat = [i for b in batches for i in b['ids']]
        expected = [r['record_id'] for r in
                    sorted(self.records, key=lambda r: (GROUPS.index(r['group']), int(r['record_id'][1:])))]
        self.assertEqual(flat, expected)

    def test_input_hashes_unchanged(self):
        p = REAL_CORPUS / 'input_hashes.json'
        if not p.exists():
            self.skipTest('corpus/input_hashes.json not built yet')
        with open(p, encoding='utf-8') as f:
            hashes = json.load(f)
        self.assertEqual(set(hashes), {'Screening_Myroslav.xlsx', 'SpotCheck_Exclusions.xlsx'})
        for name, digest in hashes.items():
            self.assertRegex(digest, r'^[0-9a-f]{64}$')
            self.assertEqual(sha256_file(DOCS / name), digest, f'{name} changed (R4)')


if __name__ == '__main__':
    if '--write-fixture' in sys.argv:
        build_fixture(FIXTURE_DIR)
        print(json.dumps({'fixture_records': len(RECORDS), 'files': len(tree_digest(FIXTURE_DIR))}))
    else:
        unittest.main()
