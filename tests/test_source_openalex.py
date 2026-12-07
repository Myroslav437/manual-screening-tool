"""Tests for pipeline/sources/openalex.py (S3).

Real responses (saved by httpraw) live in tests/fixtures/raw/openalex/. The tests
check structure, hashes and counts only; they never print publication text.
Synthetic cases cover the inverted-index rebuild, name splitting, markup and the
fetch path against a local ThreadingHTTPServer (port 8800 or the next free one).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import hashlib
import http.server
import json
import re
import shutil
import tempfile
import threading
import unittest

import ratelimit
import httpraw
import textcanon
from sources import openalex

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'raw' / 'openalex'
FIXTURE_IDS = ('R0599', 'R0002', 'R0005', 'R0337')


def _record(rid, doi='', title=''):
    return {'record_id': rid, 'group': 'screening', 'file_fields': {
        'title': title, 'abstract': '', 'year': None, 'venue': '', 'doi': doi, 'url': ''}}


def _load(rid):
    p = FIX / f'{rid}.json'
    return p, json.loads(p.read_text(encoding='utf-8'))


def _sha(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


# --------------------------------------------------------------------------- real fixtures

class TestFixtures(unittest.TestCase):

    def test_fixtures_present(self):
        for rid in FIXTURE_IDS:
            self.assertTrue((FIX / f'{rid}.json').is_file(), rid)
            self.assertTrue((FIX / f'{rid}.json.meta.json').is_file(), rid)

    def test_sidecar_hash_matches_body(self):
        for rid in FIXTURE_IDS:
            p, _ = _load(rid)
            meta = json.loads((FIX / f'{rid}.json.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), meta['sha256'], rid)
            self.assertEqual(meta['classification'], 'OK')
            self.assertIn('/works/doi:', meta['url'])

    def test_parse_basic_fields(self):
        for rid in FIXTURE_IDS:
            p, w = _load(rid)
            c = openalex.parse(p, _record(rid, doi=w['doi']))
            self.assertEqual(c['classification'], 'OK', rid)
            self.assertEqual(c['source'], 'openalex')
            self.assertEqual(c['raw_sha256'], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertEqual(c['identity']['matched_by'], 'doi')
            f = c['fields']
            for k in ('title', 'authors', 'year', 'doi', 'type'):
                self.assertIn(k, f, (rid, k))
                self.assertIn('pointer', f[k])
                self.assertIsInstance(f[k]['transforms'], list)
            self.assertEqual(f['doi']['value'], w['doi'].lower().split('doi.org/', 1)[1])
            self.assertEqual(f['year']['value'], w['publication_year'])
            # title is exactly the canonicalised raw title
            kind = openalex.text_kind(w['title'])
            self.assertEqual(f['title']['value'], textcanon.canonicalise(w['title'], kind)[0])
            self.assertEqual(f['title']['text_sha256'], _sha(f['title']['value']))
            self.assertEqual(len(f['authors']['value']), len(w['authorships']))
            for a in f['authors']['value']:
                self.assertTrue(a['family'])

    def test_abstract_rebuilt_from_index(self):
        for rid in ('R0599', 'R0002', 'R0337'):
            p, w = _load(rid)
            c = openalex.parse(p, _record(rid, doi=w['doi']))
            a = c['fields']['abstract']
            n = sum(len(v) for v in w['abstract_inverted_index'].values())
            self.assertEqual(a['words'], n, rid)
            self.assertEqual(a['transforms'][0], 'inverted_index_rebuilt')
            self.assertEqual(a['pointer'], '$.abstract_inverted_index')
            self.assertEqual(a['text_sha256'], _sha(a['value']))
            # every word of the index occurs in the displayed text, in position order
            rebuilt = openalex.rebuild_abstract(w['abstract_inverted_index'])
            self.assertEqual(a['value'], textcanon.canonicalise(rebuilt, a['kind'])[0])

    def test_no_abstract(self):
        p, w = _load('R0005')
        self.assertFalse(w.get('abstract_inverted_index'))
        c = openalex.parse(p, _record('R0005', doi=w['doi']))
        self.assertNotIn('abstract', c['fields'])
        self.assertNotIn('abstract_error', c)

    def test_pmid_and_arxiv(self):
        p, w = _load('R0337')
        c = openalex.parse(p, _record('R0337', doi=w['doi']))
        self.assertRegex(c['fields']['pmid']['value'], r'^\d+$')
        p, w = _load('R0599')
        c = openalex.parse(p, _record('R0599', doi=w['doi']))
        self.assertRegex(c['fields']['arxiv_id']['value'], r'^\d{4}\.\d{4,5}$')
        self.assertTrue(c['fields']['oa_pdf_urls']['value'])
        self.assertTrue(c['fields']['venue']['value'])
        self.assertTrue(c['fields']['openalex_source_id']['value'].startswith('S'))

    def test_title_similarity_recorded(self):
        p, w = _load('R0599')
        c = openalex.parse(p, _record('R0599', doi=w['doi'], title=w['title']))
        self.assertEqual(c['identity']['title_similarity'], 1.0)
        c = openalex.parse(p, _record('R0599', doi=w['doi']))
        self.assertIsNone(c['identity']['title_similarity'])


# --------------------------------------------------------------------------- synthetic

class TestRebuild(unittest.TestCase):

    def test_order_by_position(self):
        inv = {'gamma': [2], 'alpha': [0, 3], 'beta': [1]}
        self.assertEqual(openalex.rebuild_abstract(inv), 'alpha beta gamma alpha')

    def test_gap_rejected(self):
        with self.assertRaisesRegex(openalex.InvertedIndexError, 'gap at position 1'):
            openalex.rebuild_abstract({'a': [0], 'b': [2]})

    def test_duplicate_rejected(self):
        with self.assertRaisesRegex(openalex.InvertedIndexError, 'duplicate'):
            openalex.rebuild_abstract({'a': [0, 1], 'b': [1]})

    def test_not_starting_at_zero_rejected(self):
        with self.assertRaises(openalex.InvertedIndexError):
            openalex.rebuild_abstract({'a': [1], 'b': [2]})

    def test_bad_values_rejected(self):
        for inv in ({}, None, {'a': []}, {'a': [-1]}, {'a': ['0']}, {'a': [True]}, {'a': 0}):
            with self.assertRaises(openalex.InvertedIndexError, msg=repr(inv)):
                openalex.rebuild_abstract(inv)


class TestHelpers(unittest.TestCase):

    def test_split_name(self):
        self.assertEqual(openalex.split_name('Ada Lovelace')[0], {'family': 'Lovelace', 'given': 'Ada'})
        self.assertEqual(openalex.split_name('Lovelace, Ada')[0], {'family': 'Lovelace', 'given': 'Ada'})
        self.assertEqual(openalex.split_name('Martin Luther King Jr.')[0],
                         {'family': 'King Jr.', 'given': 'Martin Luther'})
        self.assertEqual(openalex.split_name('Plato'), ({'family': 'Plato', 'given': ''}, 'single_token'))
        self.assertEqual(openalex.split_name('  '), (None, None))

    def test_text_kind(self):
        self.assertEqual(openalex.text_kind('plain words, 3 < 4'), 'text')
        self.assertEqual(openalex.text_kind('CO<sub>2</sub>'), 'html')
        self.assertEqual(openalex.text_kind('A &amp; B'), 'html')

    def test_arxiv_id_from(self):
        self.assertEqual(openalex.arxiv_id_from('https://arxiv.org/abs/2301.01234v2'), '2301.01234')
        self.assertEqual(openalex.arxiv_id_from('http://arxiv.org/pdf/2101.00001'), '2101.00001')
        self.assertIsNone(openalex.arxiv_id_from('https://example.org/abs/1'))

    def test_urls(self):
        self.assertTrue(openalex.work_url('10.1000/a(b)c').endswith('/works/doi:10.1000/a%28b%29c'))
        u = openalex.batch_url(['10.1/a', '10.2/b'])
        self.assertIn('filter=doi:10.1/a|10.2/b', u)
        self.assertNotIn('mailto', u)
        self.assertNotIn('api_key', u)


class TestParseSynthetic(unittest.TestCase):

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='s3oa_'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, obj, classification='OK', status=200):
        body = json.dumps(obj).encode('utf-8') if obj is not None else b''
        p = self.tmp / 'openalex.json'
        p.write_bytes(body)
        meta = {'url': 'http://x/works/doi:10.1/x', 'final_url': 'http://x', 'http_status': status,
                'headers': {}, 'fetched_at': '2026-12-04T00:00:00Z',
                'sha256': hashlib.sha256(body).hexdigest(), 'classification': classification}
        (self.tmp / 'openalex.json.meta.json').write_text(json.dumps(meta), encoding='utf-8')
        return p

    def _work(self, **kw):
        w = {'id': 'https://openalex.org/W1', 'doi': 'https://doi.org/10.1/X', 'title': 'Synthetic title',
             'publication_year': 2024, 'type': 'article',
             'authorships': [{'raw_author_name': 'Ada Lovelace', 'author': {'display_name': 'Ada Lovelace'}}],
             'abstract_inverted_index': {'Filler': [0], 'sentence.': [1]},
             'primary_location': {'landing_page_url': 'https://example.org/p',
                                  'source': {'id': 'https://openalex.org/S9', 'display_name': 'Venue',
                                             'issn': ['1234-5678'], 'issn_l': '1234-5678'}},
             'best_oa_location': None, 'locations': [], 'ids': {}}
        w.update(kw)
        return w

    def test_markup_title_and_abstract(self):
        p = self._write(self._work(title='CO<sub>2</sub> &amp; <i>things</i>',
                                   abstract_inverted_index={'<p>Abstract': [0], 'Filler': [1], 'text.</p>': [2]}))
        c = openalex.parse(p, _record('T1', doi='10.1/x'))
        t = c['fields']['title']
        self.assertEqual(t['kind'], 'html')
        self.assertEqual(t['value'], 'CO2 & things')
        a = c['fields']['abstract']
        self.assertEqual(a['value'], 'Filler text.')
        self.assertIn('abstract_label_removed', a['transforms'])

    def test_index_error_reported(self):
        p = self._write(self._work(abstract_inverted_index={'a': [0], 'b': [5]}))
        c = openalex.parse(p, _record('T1', doi='10.1/x'))
        self.assertNotIn('abstract', c['fields'])
        self.assertTrue(c['abstract_error'].startswith('inverted index: gap'))

    def test_other_fields(self):
        p = self._write(self._work(
            doi='https://doi.org/10.48550/arXiv.2401.00001', ids={'pmid': 'https://pubmed.ncbi.nlm.nih.gov/42'},
            best_oa_location={'pdf_url': 'https://example.org/a.pdf'},
            locations=[{'is_oa': True, 'pdf_url': 'https://example.org/a.pdf'},
                       {'is_oa': True, 'pdf_url': 'https://example.org/b.pdf'},
                       {'is_oa': False, 'pdf_url': 'https://example.org/c.pdf'}]))
        f = openalex.parse(p, _record('T1', doi='10.48550/arxiv.2401.00001'))['fields']
        self.assertEqual(f['arxiv_id']['value'], '2401.00001')
        self.assertEqual(f['pmid']['value'], '42')
        self.assertEqual(f['oa_pdf_urls']['value'], ['https://example.org/a.pdf', 'https://example.org/b.pdf'])
        self.assertEqual(f['issn']['value'], ['1234-5678'])
        self.assertEqual(f['openalex_source_id']['value'], 'S9')
        self.assertEqual(f['doi']['value'], '10.48550/arxiv.2401.00001')
        self.assertEqual(f['landing_url']['value'], 'https://example.org/p')
        self.assertEqual(f['authors']['value'], [{'family': 'Lovelace', 'given': 'Ada'}])

    def test_not_ok_gives_no_fields(self):
        for cls, st in (('NOT_FOUND', 404), ('BLOCKED', 403), ('UNREACHABLE', 429), ('ERROR', 500)):
            p = self._write({'error': 'x'}, classification=cls, status=st)
            c = openalex.parse(p, _record('T1', doi='10.1/x'))
            self.assertEqual(c['classification'], cls)
            self.assertEqual(c['fields'], {})

    def test_bad_json(self):
        p = self.tmp / 'openalex.json'
        p.write_bytes(b'{not json')
        meta = {'classification': 'OK', 'sha256': hashlib.sha256(b'{not json').hexdigest()}
        (self.tmp / 'openalex.json.meta.json').write_text(json.dumps(meta), encoding='utf-8')
        c = openalex.parse(p, _record('T1', doi='10.1/x'))
        self.assertEqual(c['classification'], 'ERROR')
        self.assertEqual(c['fields'], {})


# --------------------------------------------------------------------------- fetch via local server

class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    hits = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Handler.hits.append((self.path, self.headers.get('User-Agent'), self.headers.get('Accept')))
        if self.path.startswith('/works/doi:10.1/found'):
            body = json.dumps({'id': 'https://openalex.org/W5', 'doi': 'https://doi.org/10.1/found',
                               'title': 'Synthetic', 'publication_year': 2020, 'authorships': [],
                               'abstract_inverted_index': {'x': [0]}}).encode()
            st = 200
        elif self.path.startswith('/works?filter=doi:'):
            body = json.dumps({'meta': {'count': 1}, 'results': [{'doi': 'https://doi.org/10.1/found'}]}).encode()
            st = 200
        else:
            body, st = b'{"error":"not found"}', 404
        self.send_response(st)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestFetch(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = None
        for port in range(8800, 8900):
            try:
                cls.srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), _Handler)
                break
            except OSError:
                continue
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix='s3oa_fetch_'))
        cls.saved = (openalex.API, openalex.CORPUS, ratelimit.LOCKDIR)
        openalex.API = f'http://127.0.0.1:{cls.srv.server_address[1]}'
        openalex.CORPUS = cls.tmp / 'corpus'
        ratelimit.LOCKDIR = cls.tmp / 'locks'

    @classmethod
    def tearDownClass(cls):
        openalex.API, openalex.CORPUS, ratelimit.LOCKDIR = cls.saved
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_fetch_parse_write_and_cache(self):
        _Handler.hits.clear()
        rec = _record('T0101', doi='https://doi.org/10.1/FOUND')
        paths = openalex.fetch(rec)
        self.assertEqual(len(paths), 1)
        self.assertEqual(pathlib.Path(paths[0]).name, 'openalex.json')
        self.assertEqual(_Handler.hits[0][1], 'dva-sota-screening/1.0')
        self.assertEqual(_Handler.hits[0][2], 'application/json')
        openalex.fetch(rec)                       # cache hit: no second request
        self.assertEqual(len(_Handler.hits), 1)
        openalex.fetch(rec, use_cache=False)
        self.assertEqual(len(_Handler.hits), 2)
        s = openalex.run([rec, _record('T0102', doi='10.1/missing'), _record('T0103')])
        self.assertEqual((s['fetched'], s['OK'], s['NOT_FOUND'], s['no_doi'], s['abstract']), (2, 1, 1, 1, 1))
        c = json.loads(openalex.candidates_path('T0101').read_text(encoding='utf-8'))
        self.assertEqual(c['fields']['title']['value'], 'Synthetic')
        self.assertTrue(c['raw_path'].endswith('raw/T0101/openalex.json'))
        self.assertFalse(openalex.candidates_path('T0103').exists())

    def test_batched(self):
        recs = [_record('T0201', doi='10.1/found'), _record('T0202', doi='10.1/absent')]
        s = openalex.run(recs, batched=True)
        self.assertEqual((s['fetched'], s['not_in_batch'], s['OK']), (1, 1, 1))
        self.assertTrue((openalex.CORPUS / 'raw' / 'T0201' / 'openalex_batch.json').is_file())


if __name__ == '__main__':
    unittest.main()
