"""Tests for pipeline/sources/crossref.py (S1). No network; nothing from the fixtures is printed."""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import copy
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import textcanon
from sources import crossref as cr

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'raw' / 'crossref'
FIELD_NAMES = {'title', 'subtitle', 'abstract', 'authors', 'year', 'venue', 'issn',
               'openalex_source_id', 'type', 'doi', 'landing_url', 'oa_pdf_urls', 'arxiv_id', 'pmid'}


def _record_for(raw_path, rid):
    """A synthetic record carrying only the id and the DOI of the saved response."""
    data = json.loads(pathlib.Path(raw_path).read_text(encoding='utf-8'))
    return {'record_id': rid, 'file_fields': {'doi': data['message']['DOI'], 'title': None,
                                              'year': None}}


def _kind(f):
    k = [t[5:] for t in f['transforms'] if t.startswith('kind:')]
    return k[0] if k else None


class TestParseFixtures(unittest.TestCase):
    def setUp(self):
        self.works = [FIX / 'R0735' / 'crossref.json', FIX / 'R0599' / 'crossref.json']

    def test_shape_and_identity(self):
        for p in self.works:
            rid = p.parent.name
            c = cr.parse(p, _record_for(p, rid))
            self.assertEqual(c['record_id'], rid)
            self.assertEqual(c['source'], 'crossref')
            self.assertEqual(c['classification'], 'OK')
            self.assertEqual(c['identity']['matched_by'], 'doi')
            self.assertEqual(c['raw_sha256'], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertTrue(set(c['fields']) <= FIELD_NAMES)
            for name in ('title', 'authors', 'year', 'doi'):
                self.assertIn(name, c['fields'])
            for f in c['fields'].values():
                self.assertEqual(set(f), {'value', 'pointer', 'transforms'})

    def test_abstract_from_jats(self):
        p = FIX / 'R0735' / 'crossref.json'
        c = cr.parse(p, _record_for(p, 'R0735'))
        a = c['fields']['abstract']
        self.assertEqual(a['pointer'], '$.message.abstract')
        self.assertEqual(_kind(a), 'jats')
        self.assertIn('parse_jats', a['transforms'])
        self.assertNotRegex(a['value'], r'</?jats:')
        self.assertEqual(a['value'], a['value'].strip())

    def test_pointers_reproduce_values(self):
        """Every text field equals canonicalise(value at pointer), as the oracle will check."""
        for p in self.works:
            c = cr.parse(p, _record_for(p, p.parent.name))
            data = json.loads(p.read_text(encoding='utf-8'))
            for name, f in c['fields'].items():
                k = _kind(f)
                if k:
                    raw = cr.resolve(data, f['pointer'])
                    self.assertEqual(textcanon.canonicalise(raw, k)[0], f['value'], name)
                elif name in ('year', 'doi', 'type', 'landing_url'):
                    self.assertEqual(cr.resolve(data, f['pointer']), f['value'], name)
                elif name == 'authors':
                    au = cr.resolve(data, f['pointer'])
                    fams = [a.get('family') or a.get('name') for a in au]
                    self.assertEqual([x['family'] for x in f['value']],
                                     [textcanon.canonicalise(x, 'text')[0] for x in fams if x])

    def test_oa_pdf_only_with_cc_licence(self):
        for p in self.works:
            c = cr.parse(p, _record_for(p, p.parent.name))
            msg = json.loads(p.read_text(encoding='utf-8'))['message']
            cc = any('creativecommons.org' in (l.get('URL') or '') for l in msg.get('license') or [])
            if not cc:
                self.assertNotIn('oa_pdf_urls', c['fields'])
            if 'oa_pdf_urls' in c['fields']:
                self.assertTrue(cc)
                self.assertTrue(all(u.startswith('http') for u in c['fields']['oa_pdf_urls']['value']))

    def test_deterministic(self):
        for p in self.works:
            rec = _record_for(p, p.parent.name)
            self.assertEqual(cr.parse(p, rec), cr.parse(p, copy.deepcopy(rec)))

    def test_not_found(self):
        p = FIX / 'R1171' / 'crossref.txt'
        rec = {'record_id': 'R1171', 'file_fields': {'doi': '10.48550/arxiv.0000.00000'}}
        c = cr.parse(p, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['identity']['matched_by'], 'doi')

    def test_search_rejected_by_gate(self):
        p = FIX / 'R1011' / 'crossref.json'
        rec = {'record_id': 'R1011', 'file_fields': {'doi': None, 'title': 'x', 'year': '2024'}}
        c = cr.parse(p, rec)
        self.assertEqual(c['fields'], {})
        self.assertTrue(c['identity']['rejected'])
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertLess(c['identity']['title_similarity'], 0.95)


class TestResolve(unittest.TestCase):
    def test_paths(self):
        d = {'message': {'issued': {'date-parts': [[2021, 3]]}, 'title': ['a', 'b']}}
        self.assertEqual(cr.resolve(d, '$.message.issued.date-parts[0][0]'), 2021)
        self.assertEqual(cr.resolve(d, '$.message.title[1]'), 'b')

    def test_doi_quoting(self):
        self.assertEqual(cr.work_url('10.1000/abc(1)'), 'https://api.crossref.org/works/10.1000/abc(1)')
        self.assertNotIn('#', cr.work_url('10.1000/a#b'))
        self.assertNotIn(' ', cr.work_url('10.1000/a b'))


def _work(doi, title, family, year, abstract=None):
    m = {'DOI': doi, 'title': [title], 'author': [{'family': family, 'given': 'A.'}],
         'issued': {'date-parts': [[year]]}, 'type': 'journal-article',
         'container-title': ['Synthetic Journal'], 'ISSN': ['0000-0000']}
    if abstract:
        m['abstract'] = abstract
    return m


class TestTitleSearchGate(unittest.TestCase):
    """Synthetic search responses; httpraw.get is replaced by a local writer."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {'SOTA_PIPELINE_CORPUS_DIR': self.tmp})
        self.env.start()
        self.title = 'Synthetic Fixture Title About Lexicon Terms Only'
        self.rec = {'record_id': 'T0100', 'group': 'screening',
                    'file_fields': {'doi': None, 'title': self.title, 'year': '2024'}}
        self.items = [_work('10.5555/other', 'Completely Unrelated Synthetic Heading', 'Smith', 2024),
                      _work('10.5555/match', self.title, 'Testerson', 2023,
                            '<jats:p>Synthetic filler sentence.</jats:p>')]
        self.calls = []

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_get(self, url, *, record_id, source, dest_dir, use_cache=True, accept=None):
        self.calls.append(url)
        dest = pathlib.Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        if '/works?' in url:
            body = {'status': 'ok', 'message-type': 'work-list', 'message': {'items': self.items}}
            name = 'crossref.json'
        else:
            doi = url.rsplit('/works/', 1)[1]
            msg = next(i for i in self.items if i['DOI'] == doi)
            body = {'status': 'ok', 'message-type': 'work', 'message': msg}
            name = 'crossref_2.json'
        b = json.dumps(body).encode('utf-8')
        (dest / name).write_bytes(b)
        meta = {'url': url, 'final_url': url, 'http_status': 200, 'headers': {},
                'fetched_at': '2026-12-04T00:00:00Z', 'sha256': hashlib.sha256(b).hexdigest(),
                'classification': 'OK'}
        (dest / (name + '.meta.json')).write_text(json.dumps(meta), encoding='utf-8')
        return {'path': str(dest / name), 'meta': meta}

    def _reference(self, family, matched_by='url'):
        p = cr.cand_path('T0100', 'publisher')
        cr.write_json(p, {'record_id': 'T0100', 'source': 'publisher',
                          'identity': {'matched_by': matched_by, 'title_similarity': None},
                          'fields': {'authors': {'value': [{'family': family, 'given': 'A.'}],
                                                 'pointer': '$', 'transforms': []}}})

    def _run(self):
        with mock.patch.object(cr.httpraw, 'get', self._fake_get):
            return cr.run_record(self.rec, cr.fetch, cr.parse, 'crossref')

    def test_gate_passes_with_reference_author(self):
        self._reference('Testerson')
        c = self._run()
        self.assertFalse(c['identity'].get('rejected', False))
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertEqual(c['identity']['title_similarity'], 1.0)
        self.assertEqual(c['fields']['doi']['value'], '10.5555/match')
        self.assertEqual(c['fields']['abstract']['value'], 'Synthetic filler sentence.')
        self.assertTrue(c['raw_path'].endswith('crossref_2.json'))
        self.assertEqual(len(self.calls), 2)
        on_disk = json.loads(cr.cand_path('T0100', 'crossref').read_text(encoding='utf-8'))
        self.assertEqual(on_disk, c)
        # parse alone (determinism check) gives the same candidate
        self.assertEqual(cr.parse(c['raw_path'] if os.path.isabs(c['raw_path'])
                                  else cr.ROOT / c['raw_path'], self.rec), c)

    def test_gate_rejects_without_reference_author(self):
        c = self._run()
        self.assertTrue(c['identity']['rejected'])
        self.assertEqual(c['fields'], {})
        self.assertEqual(len(self.calls), 1)

    def test_gate_rejects_other_first_author(self):
        self._reference('Someoneelse')
        c = self._run()
        self.assertTrue(c['identity']['rejected'])
        self.assertEqual(c['fields'], {})

    def test_title_search_reference_not_used(self):
        self._reference('Testerson', matched_by='title_search')
        c = self._run()
        self.assertTrue(c['identity']['rejected'])

    def test_gate_rejects_year_out_of_range(self):
        self._reference('Testerson')
        self.items[1]['issued'] = {'date-parts': [[2020]]}
        c = self._run()
        self.assertTrue(c['identity']['rejected'])

    def test_gate_file_has_no_text(self):
        self._reference('Testerson')
        self._run()
        g = json.loads((cr.raw_dir('T0100') / 'crossref_gate.json').read_text(encoding='utf-8'))
        self.assertNotIn(self.title, json.dumps(g, ensure_ascii=False))
        self.assertEqual(g['chosen_doi'], '10.5555/match')


if __name__ == '__main__':
    unittest.main()
