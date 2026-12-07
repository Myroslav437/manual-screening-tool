"""Tests for pipeline/sources/europepmc.py (work package S2). No network.

Real responses saved by httpraw are kept in tests/fixtures/raw/europepmc/ as
<name>.json + <name>.json.meta.json. Tests never print publication text; expected
values are derived from the raw responses through the pointers, not typed in.
"""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / 'pipeline'))
import json
import os
import shutil
import tempfile
import unittest
import urllib.parse
from unittest import mock

import textcanon
from sources import europepmc as E

FIX = _HERE / 'fixtures' / 'raw' / 'europepmc'
FIX_FOUND = 'doi_found'          # MEDLINE hit with an abstract
FIX_FOUND_PDF = 'doi_found_pdf'  # MEDLINE hit with a free PDF link
FIX_NOT_FOUND = 'doi_not_found'  # DOI query, hitCount 0
FIX_TITLE = 'title_no_hit'       # TITLE: query, hitCount 0


def resolve(data, pointer):
    """Resolve a '$.a.b[0].c' JSON path (one path; ' | ' joins several)."""
    cur = data
    for part in pointer[2:].split('.'):
        name, _, rest = part.partition('[')
        cur = cur[name]
        while rest:
            idx, _, rest = rest.partition(']')
            cur = cur[int(idx)]
            rest = rest.lstrip('[')
    return cur


def fixture_raw(name):
    return json.loads((FIX / f'{name}.json').read_text(encoding='utf-8'))


def fixture_meta(name):
    return json.loads((FIX / f'{name}.json.meta.json').read_text(encoding='utf-8'))


def record_for(name, rid='R9001', **over):
    """A record whose DOI is the one queried in the fixture's sidecar URL."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(fixture_meta(name)['url']).query)['query'][0]
    ff = {'title': 'x', 'abstract': None, 'year': '2024', 'venue': None, 'doi': None, 'url': None}
    if q.startswith('DOI:'):
        ff['doi'] = q[len('DOI:"'):-1]
    ff.update(over)
    return {'record_id': rid, 'group': 'screening', 'file_fields': ff}


class TempCorpus(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='s2test_'))
        self.env = mock.patch.dict(os.environ, {'SOTA_CORPUS_DIR': str(self.tmp)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def copy_fixture(self, name, rid, meta_over=None, body=None):
        d = self.tmp / 'raw' / rid
        d.mkdir(parents=True, exist_ok=True)
        dst = d / 'europepmc.json'
        if body is None:
            shutil.copyfile(FIX / f'{name}.json', dst)
        else:
            dst.write_text(json.dumps(body, ensure_ascii=False), encoding='utf-8')
        meta = fixture_meta(name) if name else {}
        meta.update(meta_over or {})
        (d / 'europepmc.json.meta.json').write_text(json.dumps(meta), encoding='utf-8')
        return dst


class TestFixtures(unittest.TestCase):
    def test_fixtures_present_and_hashes_match(self):
        import hashlib
        names = [FIX_FOUND, FIX_FOUND_PDF, FIX_NOT_FOUND, FIX_TITLE]
        for n in names:
            body = (FIX / f'{n}.json').read_bytes()
            meta = fixture_meta(n)
            self.assertEqual(hashlib.sha256(body).hexdigest(), meta['sha256'], n)
            self.assertEqual(meta['classification'], 'OK', n)
            self.assertTrue(meta['url'].startswith(E.BASE), n)
        self.assertLessEqual(len(names), 5)


class TestUrls(unittest.TestCase):
    def test_doi_url(self):
        u = E.doi_url('10.1109/tvcg.2023.1234567')
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
        self.assertEqual(q['query'], ['DOI:"10.1109/tvcg.2023.1234567"'])
        self.assertEqual(q['resultType'], ['core'])
        self.assertEqual(q['format'], ['json'])
        self.assertTrue(u.startswith('https://www.ebi.ac.uk/europepmc/webservices/rest/search?'))
        self.assertNotIn(' ', u)

    def test_doi_url_special_chars(self):
        u = E.doi_url('10.1016/s0000-0000(23)00001-x')
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
        self.assertEqual(q['query'], ['DOI:"10.1016/s0000-0000(23)00001-x"'])

    def test_title_url_strips_quotes(self):
        u = E.title_url('A "quoted"  synthetic\\ title')
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
        self.assertEqual(q['query'], ['TITLE:"A quoted synthetic title"'])


class TestFetch(TempCorpus):
    def _fake_get(self, calls):
        def fake(url, **kw):
            calls.append((url, kw))
            return {'path': str(pathlib.Path(kw['dest_dir']) / 'europepmc.json'), 'meta': {}}
        return fake

    def test_fetch_doi_record(self):
        calls = []
        rec = {'record_id': 'R9002', 'file_fields': {'doi': 'https://doi.org/10.1109/TVCG.2023.1'}}
        with mock.patch.object(E.httpraw, 'get', self._fake_get(calls)):
            paths = E.fetch(rec, use_cache=False)
        self.assertEqual(len(calls), 1)
        url, kw = calls[0]
        self.assertEqual(url, E.doi_url('10.1109/tvcg.2023.1'))
        self.assertEqual(kw['source'], 'europepmc')
        self.assertEqual(kw['record_id'], 'R9002')
        self.assertEqual(kw['accept'], 'application/json')
        self.assertIs(kw['use_cache'], False)
        self.assertEqual(pathlib.Path(kw['dest_dir']), self.tmp / 'raw' / 'R9002')
        self.assertEqual(len(paths), 1)

    def test_fetch_title_record(self):
        calls = []
        rec = {'record_id': 'R9003', 'file_fields': {'doi': None, 'title': 'Synthetic title'}}
        with mock.patch.object(E.httpraw, 'get', self._fake_get(calls)):
            E.fetch(rec)
        self.assertEqual(calls[0][0], E.title_url('Synthetic title'))

    def test_fetch_nothing_to_query(self):
        calls = []
        rec = {'record_id': 'R9004', 'file_fields': {'doi': '', 'title': '  '}}
        with mock.patch.object(E.httpraw, 'get', self._fake_get(calls)):
            self.assertEqual(E.fetch(rec), [])
        self.assertEqual(calls, [])

    def test_only_httpraw_does_http(self):
        src = (pathlib.Path(E.__file__)).read_text(encoding='utf-8')
        for bad in ('urllib.request', 'http.client', 'requests', 'socket'):
            self.assertNotIn('import ' + bad, src)


class TestParseReal(TempCorpus):
    def _parse(self, name):
        rec = record_for(name)
        p = self.copy_fixture(name, rec['record_id'])
        return E.parse(p, rec), rec

    def test_found_fields_and_pointers(self):
        for name in (FIX_FOUND, FIX_FOUND_PDF):
            c, rec = self._parse(name)
            self.assertEqual(c['classification'], 'OK')
            self.assertEqual(c['source'], 'europepmc')
            self.assertEqual(c['identity']['matched_by'], 'doi')
            self.assertEqual(c['raw_sha256'], fixture_meta(name)['sha256'])
            f = c['fields']
            for k in ('title', 'abstract', 'authors', 'year', 'doi'):
                self.assertIn(k, f, (name, k))
            data = fixture_raw(name)
            for k in ('title', 'abstract'):
                raw = resolve(data, f[k]['pointer'])
                text, tr = textcanon.canonicalise(raw, 'html')
                self.assertEqual(f[k]['value'], text)
                self.assertEqual(f[k]['transforms'], tr)
                self.assertNotIn('<', f[k]['value'].replace('< ', ''))
                self.assertEqual(f[k]['value'], f[k]['value'].strip())
            self.assertEqual(f['doi']['value'], resolve(data, f['doi']['pointer']))
            self.assertEqual(E.compare.normalise_doi(f['doi']['value']), rec['file_fields']['doi'])
            self.assertEqual(str(f['year']['value']), resolve(data, f['year']['pointer']))
            au = resolve(data, f['authors']['pointer'])
            self.assertEqual([a['family'] for a in f['authors']['value']],
                             [a.get('lastName') or a.get('collectiveName') for a in au])
            for a in f['authors']['value']:
                self.assertEqual(set(a), {'family', 'given'})
            for k, v in f.items():
                self.assertEqual(set(v), {'value', 'pointer', 'transforms'}, k)
                self.assertTrue(v['pointer'].startswith('$.resultList.result['), k)
            self.assertIsInstance(f['issn']['value'], list)
            self.assertIsInstance(c['identity']['title_similarity'], float)

    def test_free_pdf_link(self):
        c, _ = self._parse(FIX_FOUND_PDF)
        urls = c['fields']['oa_pdf_urls']['value']
        self.assertTrue(urls and all(u.startswith('http') for u in urls))
        data = fixture_raw(FIX_FOUND_PDF)
        for ptr, u in zip(c['fields']['oa_pdf_urls']['pointer'].split(' | '), urls):
            self.assertEqual(resolve(data, ptr), u)
        c2, _ = self._parse(FIX_FOUND)
        self.assertNotIn('oa_pdf_urls', c2['fields'])

    def test_not_found(self):
        c, _ = self._parse(FIX_NOT_FOUND)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['hit_count'], 0)

    def test_title_search_no_hit(self):
        name = FIX_TITLE
        rec = record_for(name)
        p = self.copy_fixture(name, rec['record_id'])
        c = E.parse(p, rec)
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertEqual(c['classification'], 'NOT_FOUND')

    def test_doi_mismatch_rejected(self):
        rec = record_for(FIX_FOUND, doi='10.9999/other')
        p = self.copy_fixture(FIX_FOUND, rec['record_id'])
        c = E.parse(p, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['doi_hits'], 0)

    def test_non_ok_classification_propagates(self):
        for cls in ('BLOCKED', 'UNREACHABLE', 'ERROR'):
            rec = record_for(FIX_FOUND)
            p = self.copy_fixture(FIX_FOUND, rec['record_id'], {'classification': cls})
            c = E.parse(p, rec)
            self.assertEqual(c['classification'], cls)
            self.assertEqual(c['fields'], {})


class TestTitleGate(TempCorpus):
    """Identity gate (7.1) on a real hit served as a title-search response."""

    def setUp(self):
        super().setUp()
        rec = record_for(FIX_FOUND)
        c = E.parse(self.copy_fixture(FIX_FOUND, 'R9100'), dict(rec, record_id='R9100'))
        self.hit_title = c['fields']['title']['value']
        self.hit_year = c['fields']['year']['value']
        self.hit_first = c['fields']['authors']['value'][0]
        self.meta_over = {'url': E.title_url(self.hit_title)}

    def _rec(self, rid, **ff):
        base = {'title': self.hit_title, 'year': str(self.hit_year), 'doi': None}
        base.update(ff)
        return {'record_id': rid, 'file_fields': base}

    def _reference(self, rid, family, matched_by='url', source='publisher'):
        d = self.tmp / 'candidates' / rid
        d.mkdir(parents=True, exist_ok=True)
        (d / f'{source}.json').write_text(json.dumps({
            'record_id': rid, 'source': source, 'identity': {'matched_by': matched_by},
            'fields': {'authors': {'value': [{'family': family, 'given': ''}]}}}), encoding='utf-8')

    def test_passes_with_reference_author(self):
        rid = 'R9101'
        self._reference(rid, self.hit_first['family'])
        p = self.copy_fixture(FIX_FOUND, rid, self.meta_over)
        c = E.parse(p, self._rec(rid))
        self.assertEqual(c['classification'], 'OK')
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertTrue(c['identity']['gate']['title_ok'])
        self.assertEqual(c['identity']['reference_author_source'], 'publisher')
        self.assertIn('abstract', c['fields'])

    def test_rejected_without_reference_author(self):
        rid = 'R9102'
        p = self.copy_fixture(FIX_FOUND, rid, self.meta_over)
        c = E.parse(p, self._rec(rid))
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['rejected'][0]['reason'], 'no reference first author')

    def test_title_search_reference_not_used(self):
        rid = 'R9103'
        self._reference(rid, self.hit_first['family'], matched_by='title_search', source='crossref')
        p = self.copy_fixture(FIX_FOUND, rid, self.meta_over)
        self.assertEqual(E.parse(p, self._rec(rid))['classification'], 'NOT_FOUND')

    def test_rejected_on_author_year_title(self):
        cases = [
            ('R9104', {}, 'Zzzsynthetic'),
            ('R9105', {'year': str(self.hit_year + 3)}, None),
            ('R9106', {'title': 'Synthetic unrelated words for the gate test'}, None),
        ]
        for rid, ff, family in cases:
            self._reference(rid, family or self.hit_first['family'])
            p = self.copy_fixture(FIX_FOUND, rid, self.meta_over)
            c = E.parse(p, self._rec(rid, **ff))
            self.assertEqual(c['classification'], 'NOT_FOUND', rid)
            self.assertEqual(len(c['rejected']), 1, rid)

    def test_year_within_one(self):
        rid = 'R9107'
        self._reference(rid, self.hit_first['family'])
        p = self.copy_fixture(FIX_FOUND, rid, self.meta_over)
        c = E.parse(p, self._rec(rid, year=str(self.hit_year - 1)))
        self.assertEqual(c['classification'], 'OK')


class TestParseSynthetic(TempCorpus):
    """Synthetic responses (no real text) for choices the real fixtures do not show."""

    def _hit(self, src, doi, abstract=True, **kw):
        h = {'id': src + '1', 'source': src, 'doi': doi, 'title': f'Synthetic &amp; <i>title</i> {src}',
             'pubYear': '2024',
             'authorList': {'author': [{'lastName': 'Alpha', 'firstName': 'A.'},
                                       {'collectiveName': 'Synthetic Consortium'}]},
             'journalInfo': {'journal': {'title': 'Synthetic Journal', 'issn': '1234-5678',
                                         'essn': '8765-4321'}},
             'pubTypeList': {'pubType': ['research-article', 'Journal Article']},
             'fullTextUrlList': {'fullTextUrl': [
                 {'availabilityCode': 'OA', 'documentStyle': 'pdf', 'url': 'https://example.org/a.pdf'},
                 {'availabilityCode': 'S', 'documentStyle': 'pdf', 'url': 'https://example.org/s.pdf'},
                 {'availabilityCode': 'OA', 'documentStyle': 'html', 'url': 'https://example.org/a'}]}}
        if abstract:
            h['abstractText'] = '<h4>Background</h4>Synthetic CO<sub>2</sub> text.<br>Second.'
        h.update(kw)
        return h

    def _parse(self, hits, doi='10.1/x'):
        rec = {'record_id': 'R9200', 'file_fields': {'doi': doi, 'title': 'Synthetic', 'year': '2024'}}
        body = {'hitCount': len(hits), 'resultList': {'result': hits}}
        meta = {'url': E.doi_url(doi), 'classification': 'OK', 'sha256': 'x'}
        p = self.copy_fixture(None, 'R9200', meta, body=body)
        return E.parse(p, rec)

    def test_prefers_medline_and_exact_doi(self):
        c = self._parse([self._hit('PPR', '10.1/x'), self._hit('MED', '10.1/X'),
                         self._hit('MED', '10.1/xy')])
        self.assertEqual(c['identity']['result_source'], 'MED')
        self.assertEqual(c['identity']['result_index'], 1)
        self.assertEqual(c['doi_hits'], 2)

    def test_prefers_hit_with_abstract(self):
        c = self._parse([self._hit('AGR', '10.1/x', abstract=False), self._hit('CTX', '10.1/x')])
        self.assertEqual(c['identity']['result_index'], 1)

    def test_field_shapes(self):
        f = self._parse([self._hit('MED', '10.1/x', pmid='123')])['fields']
        self.assertEqual(f['title']['value'], 'Synthetic & title MED')
        self.assertIn('inline_unwrapped', f['title']['transforms'])
        self.assertEqual(f['abstract']['value'][:12], 'Background: ')
        self.assertIn('CO2', f['abstract']['value'])
        self.assertEqual(f['authors']['value'], [{'family': 'Alpha', 'given': 'A.'},
                                                 {'family': 'Synthetic Consortium', 'given': ''}])
        self.assertEqual(f['issn']['value'], ['1234-5678', '8765-4321'])
        self.assertEqual(f['oa_pdf_urls']['value'], ['https://example.org/a.pdf'])
        self.assertEqual(f['year']['value'], 2024)
        self.assertEqual(f['type']['value'], 'research-article')
        self.assertEqual(f['pmid']['value'], '123')
        self.assertNotIn('arxiv_id', f)

    def test_arxiv_doi(self):
        f = self._parse([self._hit('PPR', '10.48550/arXiv.2401.00001')],
                        doi='10.48550/arxiv.2401.00001')['fields']
        self.assertEqual(f['arxiv_id']['value'], '2401.00001')

    def test_empty_abstract_omitted(self):
        f = self._parse([self._hit('MED', '10.1/x', abstractText='  ')])['fields']
        self.assertNotIn('abstract', f)

    def test_bad_json(self):
        rec = {'record_id': 'R9201', 'file_fields': {'doi': '10.1/x'}}
        d = self.tmp / 'raw' / 'R9201'
        d.mkdir(parents=True)
        (d / 'europepmc.json').write_bytes(b'{not json')
        (d / 'europepmc.json.meta.json').write_text(json.dumps(
            {'url': E.doi_url('10.1/x'), 'classification': 'OK'}), encoding='utf-8')
        self.assertEqual(E.parse(d / 'europepmc.json', rec)['classification'], 'ERROR')


class TestRun(TempCorpus):
    def test_run_writes_candidates_and_counts(self):
        rec = record_for(FIX_FOUND, rid='R9300')
        p = self.copy_fixture(FIX_FOUND, 'R9300')
        with mock.patch.object(E.httpraw, 'get', lambda url, **kw: {'path': str(p), 'meta': {}}):
            s = E.run([rec])
        self.assertEqual((s['records'], s['found'], s['with_abstract']), (1, 1, 1))
        cp = self.tmp / 'candidates' / 'R9300' / 'europepmc.json'
        self.assertEqual(json.loads(cp.read_text(encoding='utf-8'))['classification'], 'OK')
        for v in s.values():
            self.assertIsInstance(v, (int, str))


if __name__ == '__main__':
    unittest.main()
