"""Tests for pipeline/sources/semanticscholar.py (S4). No network.

Fixtures in tests/fixtures/raw/semanticscholar/: real saved responses (doi_*.json,
with their sidecars) and synthetic ones (synthetic_*.json). The tests never print
publication text.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import hashlib
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

import textcanon
from sources import semanticscholar as s2

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'raw' / 'semanticscholar'


def resolve(data, pointer):
    """Minimal JSON-path resolver for the pointers this source writes."""
    pointer = pointer.split(' + ')[0]
    assert pointer.startswith('$'), pointer
    toks = re.findall(r'\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+|\*)\]', pointer[1:])
    cur = [data]
    for name, idx in toks:
        nxt = []
        for c in cur:
            if name:
                nxt.append(c[name])
            elif idx == '*':
                nxt.extend(c)
            else:
                nxt.append(c[int(idx)])
        cur = nxt
    return cur if '[*]' in pointer else cur[0]


def kind_of(transforms):
    return 'jats' if transforms and transforms[0].startswith('parse_jats') else 'text'


def real_fixtures():
    return sorted(p for p in FIX.glob('doi_*.json') if not p.name.endswith('.meta.json'))


def record_for(raw_path, title=None, doi=None, year=None, rid='T9001'):
    return {'record_id': rid, 'group': 'screening',
            'file_fields': {'title': title or '', 'abstract': '', 'year': year or '',
                            'venue': '', 'doi': doi or '', 'url': ''}}


def make_raw(dirpath, name, payload, url, classification='OK', status=200):
    dirpath.mkdir(parents=True, exist_ok=True)
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
    p = dirpath / name
    p.write_bytes(body)
    meta = {'url': url, 'final_url': url, 'http_status': status,
            'headers': {'content-type': 'application/json'}, 'fetched_at': '2026-12-04T00:00:00Z',
            'sha256': hashlib.sha256(body).hexdigest(), 'classification': classification}
    pathlib.Path(str(p) + '.meta.json').write_text(json.dumps(meta), encoding='utf-8')
    return p


SYN_PAPER = {
    'paperId': 'x', 'title': 'Synthetic  Visual   Analytics Title',
    'abstract': 'Abstract: filler sentence one.\n\n\nfiller   sentence two.',
    'authors': [{'authorId': '1', 'name': 'Ada  Lovelace'}, {'authorId': '2', 'name': 'Plato'},
                {'authorId': '3', 'name': 'Jan van Dijk'}],
    'year': 2024, 'venue': 'Synthetic Venue',
    'publicationVenue': {'id': 'v', 'name': 'Synthetic Venue', 'issn': '1234-5678',
                         'alternate_issns': ['8765-4321']},
    'externalIds': {'DOI': '10.9999/SYN.1', 'ArXiv': '2401.00001', 'PubMed': 123},
    'openAccessPdf': {'url': 'https://example.org/a.pdf', 'status': 'GREEN'},
    'publicationTypes': ['JournalArticle', 'Review'],
}


class TestRequests(unittest.TestCase):
    def test_batch_body_and_url(self):
        self.assertEqual(s2.batch_body('10.1/abc'), b'{"ids": ["DOI:10.1/abc"]}')
        self.assertTrue(s2.BATCH_URL.startswith('https://api.semanticscholar.org/graph/v1/paper/batch?fields='))
        for f in ('title', 'abstract', 'authors', 'year', 'venue', 'publicationVenue',
                  'externalIds', 'openAccessPdf', 'publicationTypes'):
            self.assertIn(f, s2.FIELDS.split(','))

    def test_fetch_doi_uses_batch_post(self):
        calls = []

        def fake_get(url, **kw):
            calls.append((url, kw))
            return {'path': '/x/semanticscholar.json', 'meta': {}}
        with mock.patch.object(s2.httpraw, 'get', fake_get):
            out = s2.fetch(record_for(None, title='T', doi='10.1/abc', rid='R0001'), use_cache=False)
        self.assertEqual(out, ['/x/semanticscholar.json'])
        url, kw = calls[0]
        self.assertEqual(url, s2.BATCH_URL)
        self.assertEqual(kw['data'], b'{"ids": ["DOI:10.1/abc"]}')
        self.assertEqual(kw['source'], 'semanticscholar')
        self.assertEqual(kw['record_id'], 'R0001')
        self.assertFalse(kw['use_cache'])
        self.assertEqual(kw['content_type'], 'application/json')

    def test_fetch_no_doi_uses_search_match(self):
        calls = []

        def fake_get(url, **kw):
            calls.append((url, kw))
            return {'path': '/x/semanticscholar.json', 'meta': {}}
        with mock.patch.object(s2.httpraw, 'get', fake_get):
            s2.fetch(record_for(None, title='A b & c?', rid='R0002'))
        url, kw = calls[0]
        self.assertIn('/graph/v1/paper/search/match?query=A%20b%20%26%20c%3F&fields=', url)
        self.assertNotIn('data', kw)

    def test_arxiv_doi(self):
        self.assertEqual(s2.arxiv_id_of_doi('10.48550/arXiv.2401.00001'), '2401.00001')
        self.assertIsNone(s2.arxiv_id_of_doi('10.1109/x'))
        self.assertEqual(s2.arxiv_body('2401.00001'), b'{"ids": ["ARXIV:2401.00001"]}')

    def test_fetch_arxiv_fallback_only_when_no_paper(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix='s4test_'))
        try:
            for first, expect in (((400, 'ERROR', b'{"error":"No valid paper ids given"}'), 2),
                                  ((200, 'OK', b'[null]'), 2),
                                  ((200, 'OK', json.dumps([SYN_PAPER]).encode()), 1),
                                  ((429, 'UNREACHABLE', b''), 1)):
                calls = []

                def fake_get(url, **kw):
                    calls.append(kw['data'])
                    st, cls, body = first if len(calls) == 1 else (200, 'OK', b'[{}]')
                    p = make_raw(tmp, f'r{len(calls)}.json', body, url, cls, st)
                    return {'path': str(p), 'meta': {'http_status': st, 'classification': cls}}
                with mock.patch.object(s2.httpraw, 'get', fake_get):
                    out = s2.fetch(record_for(None, doi='10.48550/arXiv.2401.00001', rid='R0004'))
                self.assertEqual(len(out), expect, first[:2])
                if expect == 2:
                    self.assertEqual(calls[1], b'{"ids": ["ARXIV:2401.00001"]}')
            calls = []
            with mock.patch.object(s2.httpraw, 'get', lambda url, **kw: (calls.append(1), {
                    'path': str(make_raw(tmp, 'n.json', b'[null]', url)),
                    'meta': {'http_status': 200, 'classification': 'OK'}})[1]):
                self.assertEqual(len(s2.fetch(record_for(None, doi='10.1109/x', rid='R0005'))), 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fetch_title_fallback_when_doi_unknown(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix='s4test_'))
        try:
            cases = (
                # (doi, responses in order, expected requests)
                ('10.1016/x', [(400, 'ERROR', b'{"error":"No valid paper ids given"}')], ['post', 'get']),
                ('10.1016/x', [(200, 'OK', b'[null]')], ['post', 'get']),
                ('10.1016/x', [(200, 'OK', json.dumps([SYN_PAPER]).encode())], ['post']),
                ('10.1016/x', [(400, 'ERROR', b'{"error":"Unrecognized field"}')], ['post']),
                ('10.1016/x', [(429, 'UNREACHABLE', b'')], ['post']),
                ('10.48550/arXiv.2401.00001',
                 [(400, 'ERROR', b'{"error":"No valid paper ids given"}'),
                  (400, 'ERROR', b'{"error":"No valid paper ids given"}')], ['post', 'post', 'get']),
                ('10.48550/arXiv.2401.00001',
                 [(400, 'ERROR', b'{"error":"No valid paper ids given"}'), (200, 'OK', b'[{}]')],
                 ['post', 'post']),
            )
            for doi, responses, expect in cases:
                calls = []

                def fake_get(url, **kw):
                    calls.append('post' if 'data' in kw else 'get')
                    if calls[-1] == 'get':
                        self.assertIn('/paper/search/match?query=', url)
                    st, cls, body = responses[min(len(calls), len(responses)) - 1]
                    p = make_raw(tmp, f'r{len(calls)}.json', body, url, cls, st)
                    return {'path': str(p), 'meta': {'http_status': st, 'classification': cls}}
                with mock.patch.object(s2.httpraw, 'get', fake_get):
                    out = s2.fetch(record_for(None, title='Synthetic Visual Analytics Title',
                                              doi=doi, rid='R0006'))
                self.assertEqual(calls, expect, (doi, responses[0][:2]))
                self.assertEqual(len(out), len(expect))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fetch_nothing_without_doi_and_title(self):
        with mock.patch.object(s2.httpraw, 'get', side_effect=AssertionError('no HTTP')):
            self.assertEqual(s2.fetch(record_for(None, rid='R0003')), [])

    def test_imports_no_forbidden_http(self):
        src = (pathlib.Path(s2.__file__)).read_text(encoding='utf-8')
        self.assertNotIn('urllib.request', src)
        self.assertNotIn('import requests', src)
        self.assertNotIn('httpget', src)


class TestRealFixtures(unittest.TestCase):
    def setUp(self):
        self.files = real_fixtures()
        self.assertGreaterEqual(len(self.files), 3, 'need at least 3 real fixtures')

    def _parse(self, p):
        data = json.loads(p.read_text(encoding='utf-8'))
        doi = data[0]['externalIds']['DOI']
        return s2.parse(p, record_for(p, title=data[0]['title'], doi=doi)), data

    def test_pointers_and_canonicalisation(self):
        for p in self.files:
            cand, data = self._parse(p)
            self.assertEqual(cand['classification'], 'OK', p.name)
            self.assertEqual(cand['identity']['matched_by'], 'doi')
            self.assertEqual(cand['raw_sha256'], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertIn('title', cand['fields'])
            self.assertEqual(cand['identity']['title_similarity'], 1.0)
            for name in ('title', 'abstract', 'venue'):
                f = cand['fields'].get(name)
                if not f:
                    continue
                raw = resolve(data, f['pointer'])
                text, tr = textcanon.canonicalise(raw, kind_of(f['transforms']))
                self.assertEqual(text, f['value'], (p.name, name))
                self.assertEqual(tr, f['transforms'], (p.name, name))
            au = cand['fields']['authors']
            names = resolve(data, au['pointer'])
            self.assertEqual(len(names), len(au['value']))
            for n, a in zip(names, au['value']):
                canon = textcanon.canonicalise(n, 'text')[0]
                self.assertEqual(' '.join(x for x in (a['given'], a['family']) if x), canon)
            self.assertEqual(au['transforms'][-1], 'name_split_last_token')
            for name in ('year', 'doi', 'arxiv_id', 'type'):
                f = cand['fields'].get(name)
                if f:
                    self.assertEqual(resolve(data, f['pointer']), f['value'], (p.name, name))

    def test_deterministic(self):
        for p in self.files:
            a, _ = self._parse(p)
            b, _ = self._parse(p)
            self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))

    def test_utf8_no_mojibake(self):
        for p in self.files:
            cand, _ = self._parse(p)
            for f in cand['fields'].values():
                v = json.dumps(f['value'], ensure_ascii=False)
                for bad in ('�', 'Ã', 'â€'):
                    self.assertNotIn(bad, v)


class TestSynthetic(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='s4test_'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_all_fields(self):
        p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar.json', [SYN_PAPER], s2.BATCH_URL)
        c = s2.parse(p, record_for(p, title='Synthetic Visual Analytics Title', doi='10.9999/syn.1', rid='T1'))
        f = c['fields']
        self.assertEqual(f['title']['value'], 'Synthetic Visual Analytics Title')
        self.assertEqual(f['title']['transforms'], ['whitespace_collapsed'])
        self.assertEqual(f['abstract']['value'], 'filler sentence one.\n\nfiller sentence two.')
        self.assertIn('abstract_label_removed', f['abstract']['transforms'])
        self.assertEqual(f['authors']['value'], [{'family': 'Lovelace', 'given': 'Ada'},
                                                {'family': 'Plato', 'given': ''},
                                                {'family': 'Dijk', 'given': 'Jan van'}])
        self.assertEqual(f['authors']['pointer'], '$[0].authors[*].name')
        self.assertEqual(f['year']['value'], 2024)
        self.assertEqual(f['issn']['value'], ['1234-5678', '8765-4321'])
        self.assertEqual(f['oa_pdf_urls']['value'], ['https://example.org/a.pdf'])
        self.assertEqual(f['arxiv_id']['value'], '2401.00001')
        self.assertEqual(f['pmid']['value'], '123')
        self.assertEqual(f['type']['value'], 'JournalArticle')
        self.assertEqual(f['doi']['value'], '10.9999/SYN.1')
        self.assertNotIn('doi_mismatch', c['identity'])
        self.assertNotIn('landing_url', f)

    def test_jats_abstract(self):
        paper = dict(SYN_PAPER, abstract='<jats:p>filler <jats:italic>one</jats:italic></jats:p>')
        p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar.json', [paper], s2.BATCH_URL)
        f = s2.parse(p, record_for(p, rid='T1', doi='10.9999/syn.1'))['fields']['abstract']
        self.assertEqual(f['value'], 'filler one')
        self.assertEqual(f['transforms'][0], 'parse_jats')

    def test_null_and_empty(self):
        p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar.json', [None], s2.BATCH_URL)
        c = s2.parse(p, record_for(p, rid='T1', doi='10.9999/x'))
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['fields'], {})
        paper = dict(SYN_PAPER, abstract=None, openAccessPdf={'url': '', 'status': None},
                     publicationVenue=None, externalIds={}, publicationTypes=None)
        p = make_raw(self.tmp / 'raw' / 'T2', 'semanticscholar.json', [paper], s2.BATCH_URL)
        f = s2.parse(p, record_for(p, rid='T2', doi='10.9999/x'))['fields']
        for k in ('abstract', 'oa_pdf_urls', 'issn', 'doi', 'type', 'arxiv_id', 'pmid'):
            self.assertNotIn(k, f)

    def test_parse_arxiv_request(self):
        p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar_2.json', [SYN_PAPER], s2.BATCH_URL)
        mp = pathlib.Path(str(p) + '.meta.json')
        meta = json.loads(mp.read_text(encoding='utf-8'))
        meta['request_sha256'] = hashlib.sha256(s2.arxiv_body('2401.00001')).hexdigest()
        mp.write_text(json.dumps(meta), encoding='utf-8')
        c = s2.parse(p, record_for(p, rid='T1', doi='10.48550/arXiv.2401.00001'))
        self.assertEqual(c['identity']['matched_by'], 'arxiv')
        self.assertNotIn('arxiv_mismatch', c['identity'])
        self.assertEqual(c['fields']['abstract']['pointer'], '$[0].abstract')
        c = s2.parse(p, record_for(p, rid='T1', doi='10.48550/arXiv.2401.99999'))
        self.assertEqual(c['identity']['matched_by'], 'doi')   # body does not match this record

    def test_doi_mismatch_flag(self):
        p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar.json', [SYN_PAPER], s2.BATCH_URL)
        c = s2.parse(p, record_for(p, rid='T1', doi='10.9999/other'))
        self.assertTrue(c['identity']['doi_mismatch'])

    def test_not_ok_classifications(self):
        for cls, status in (('BLOCKED', 403), ('UNREACHABLE', 429), ('NOT_FOUND', 404), ('ERROR', 500)):
            p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar.json', b'{"error": "x"}',
                         s2.BATCH_URL, cls, status)
            c = s2.parse(p, record_for(p, rid='T1', doi='10.9999/x'))
            self.assertEqual(c['classification'], cls)
            self.assertEqual(c['fields'], {})

    def _match(self, rid, year=2024, ref=None, title='Synthetic Visual Analytics Title'):
        url = s2.match_url(title)
        p = make_raw(self.tmp / 'raw' / rid, 'semanticscholar.json',
                     {'data': [dict(SYN_PAPER, matchScore=99.0)]}, url)
        if ref is not None:
            d = self.tmp / 'candidates' / rid
            d.mkdir(parents=True, exist_ok=True)
            (d / 'publisher.json').write_text(json.dumps({
                'record_id': rid, 'source': 'publisher', 'classification': 'OK',
                'identity': {'matched_by': 'url', 'title_similarity': 1.0},
                'fields': {'authors': {'value': [{'family': ref, 'given': 'A'}]}}}), encoding='utf-8')
        return s2.parse(p, record_for(p, title=title, year=str(year), rid=rid))

    def test_title_search_gate_pass(self):
        c = self._match('T1', ref='Lovelace')
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertNotIn('rejected', c)
        self.assertEqual(c['fields']['title']['pointer'], '$.data[0].title')
        self.assertEqual(c['identity']['gate']['reference_author_source'], 'publisher')

    def test_title_search_gate_wrong_author(self):
        c = self._match('T2', ref='Babbage')
        self.assertTrue(c['rejected'])
        self.assertEqual(c['fields'], {})

    def test_title_search_gate_no_reference(self):
        c = self._match('T3')
        self.assertTrue(c['rejected'])
        self.assertIn('no reference first author', c['reject_reason'])

    def test_title_search_gate_year(self):
        self.assertNotIn('rejected', self._match('T4', year=2025, ref='Lovelace'))
        self.assertTrue(self._match('T5', year=2022, ref='Lovelace')['rejected'])

    def test_title_search_gate_title(self):
        c = self._match('T6', ref='Lovelace', title='A completely different synthetic heading')
        self.assertTrue(c['rejected'])

    def test_unknown_id_400_real_fixture_is_not_found(self):
        p = FIX / 'unknown_R0702.json'
        meta = json.loads((FIX / 'unknown_R0702.json.meta.json').read_text(encoding='utf-8'))
        self.assertEqual((meta['http_status'], meta['classification']), (400, 'ERROR'))
        c = s2.parse(p, record_for(p, doi='10.1016/b978-0-44-332908-1.00012-x', rid='R0702'))
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['identity']['matched_by'], 'doi')
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['raw_sha256'], meta['sha256'])

    def test_other_400_stays_error(self):
        p = make_raw(self.tmp / 'raw' / 'T1', 'semanticscholar.json', b'{"error":"Unrecognized field"}',
                     s2.BATCH_URL, 'ERROR', 400)
        c = s2.parse(p, record_for(p, rid='T1', doi='10.9999/x'))
        self.assertEqual(c['classification'], 'ERROR')

    def _fallback_match(self, rid, paper_doi, record_doi='10.9999/syn.1'):
        url = s2.match_url('Synthetic Visual Analytics Title')
        paper = dict(SYN_PAPER, externalIds=({'DOI': paper_doi} if paper_doi else {}))
        p = make_raw(self.tmp / 'raw' / rid, 'semanticscholar_2.json', {'data': [paper]}, url)
        d = self.tmp / 'candidates' / rid
        d.mkdir(parents=True, exist_ok=True)
        (d / 'crossref.json').write_text(json.dumps({
            'record_id': rid, 'source': 'crossref', 'classification': 'OK',
            'identity': {'matched_by': 'doi', 'title_similarity': 1.0},
            'fields': {'authors': {'value': [{'family': 'Lovelace', 'given': 'A'}]}}}), encoding='utf-8')
        return s2.parse(p, record_for(p, title='Synthetic Visual Analytics Title', year='2024',
                                      doi=record_doi, rid=rid))

    def test_fallback_title_search_same_doi(self):
        c = self._fallback_match('T1', '10.9999/SYN.1')
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertNotIn('rejected', c)
        self.assertTrue(c['identity']['doi_match'])
        self.assertIn('title', c['fields'])

    def test_fallback_title_search_no_doi(self):
        c = self._fallback_match('T2', None)
        self.assertNotIn('rejected', c)
        self.assertNotIn('doi_match', c['identity'])
        self.assertIn('title', c['fields'])

    def test_fallback_title_search_other_doi_rejected(self):
        c = self._fallback_match('T3', '10.9999/preprint.1')
        self.assertTrue(c['rejected'])
        self.assertIs(c['identity']['doi_match'], False)
        self.assertEqual(c['fields'], {})

    def test_title_search_404(self):
        p = make_raw(self.tmp / 'raw' / 'T7', 'semanticscholar.json', b'{"error":"Title match not found"}',
                     s2.match_url('x'), 'NOT_FOUND', 404)
        c = s2.parse(p, record_for(p, title='x', rid='T7'))
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['identity']['matched_by'], 'title_search')

    def test_cli_run_writes_candidate(self):
        (self.tmp / 'records_input.json').write_text(json.dumps(
            [record_for(None, title='Synthetic Visual Analytics Title', doi='10.9999/syn.1', rid='T8')]),
            encoding='utf-8')

        def fake_get(url, **kw):
            p = make_raw(pathlib.Path(kw['dest_dir']), 'semanticscholar.json', [SYN_PAPER], url)
            return {'path': str(p), 'meta': {'from_cache': False}}
        with mock.patch.dict(os.environ, {'SOTA_CORPUS_DIR': str(self.tmp)}), \
                mock.patch.object(s2.httpraw, 'get', fake_get):
            s = s2.run(s2.load_records(['T8']))
        self.assertEqual((s['records'], s['OK'], s['abstract']), (1, 1, 1))
        c = json.loads((self.tmp / 'candidates' / 'T8' / 'semanticscholar.json').read_text(encoding='utf-8'))
        self.assertEqual(c['source'], 'semanticscholar')
        self.assertEqual(set(c), {'record_id', 'source', 'raw_path', 'raw_sha256', 'classification',
                                  'identity', 'fields'})


if __name__ == '__main__':
    unittest.main()
