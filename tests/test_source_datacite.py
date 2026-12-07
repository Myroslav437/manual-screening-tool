"""Tests for pipeline/sources/datacite.py (S1). No network; nothing from the fixtures is printed."""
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
from sources import datacite as dc

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'raw' / 'datacite'


def _record_for(p):
    data = json.loads(p.read_text(encoding='utf-8'))
    return {'record_id': p.parent.name,
            'file_fields': {'doi': data['data']['attributes']['doi'], 'title': None, 'year': None}}


def _kind(f):
    k = [t[5:] for t in f['transforms'] if t.startswith('kind:')]
    return k[0] if k else None


class TestParseFixtures(unittest.TestCase):
    def setUp(self):
        self.files = sorted(FIX.glob('*/datacite.json'))
        self.assertGreaterEqual(len(self.files), 3)

    def test_shape(self):
        for p in self.files:
            c = dc.parse(p, _record_for(p))
            self.assertEqual(c['source'], 'datacite')
            self.assertEqual(c['classification'], 'OK')
            self.assertEqual(c['identity']['matched_by'], 'doi')
            self.assertEqual(c['raw_sha256'], hashlib.sha256(p.read_bytes()).hexdigest())
            for name in ('title', 'abstract', 'authors', 'year', 'doi', 'venue'):
                self.assertIn(name, c['fields'], name)
            self.assertIsInstance(c['fields']['year']['value'], int)
            for a in c['fields']['authors']['value']:
                self.assertEqual(set(a), {'family', 'given'})

    def test_pointers_reproduce_values(self):
        for p in self.files:
            c = dc.parse(p, _record_for(p))
            data = json.loads(p.read_text(encoding='utf-8'))
            for name, f in c['fields'].items():
                k = _kind(f)
                if k:
                    raw = cr.resolve(data, f['pointer'])
                    self.assertEqual(textcanon.canonicalise(raw, k)[0], f['value'], name)
                    self.assertEqual(k, cr.kind_for_plain(raw))
                elif name in ('doi', 'type', 'landing_url'):
                    self.assertEqual(cr.resolve(data, f['pointer']), f['value'], name)
                elif name == 'year':
                    self.assertEqual(int(cr.resolve(data, f['pointer'])), f['value'])

    def test_abstract_is_the_abstract_description(self):
        for p in self.files:
            c = dc.parse(p, _record_for(p))
            data = json.loads(p.read_text(encoding='utf-8'))
            d = cr.resolve(data, c['fields']['abstract']['pointer'].rsplit('.', 1)[0])
            self.assertEqual(d['descriptionType'], 'Abstract')

    def test_arxiv_id(self):
        p = FIX / 'R1171' / 'datacite.json'
        c = dc.parse(p, _record_for(p))
        aid = c['fields']['arxiv_id']['value']
        self.assertRegex(aid, r'^\d{4}\.\d{4,5}$')
        self.assertTrue(c['fields']['doi']['value'].lower().endswith(aid.lower()))
        p2 = FIX / 'R0440' / 'datacite.json'
        self.assertNotIn('arxiv_id', dc.parse(p2, _record_for(p2))['fields'])

    def test_deterministic(self):
        for p in self.files:
            rec = _record_for(p)
            self.assertEqual(dc.parse(p, rec), dc.parse(p, copy.deepcopy(rec)))


class TestKindAndSelection(unittest.TestCase):
    def test_kind_for_plain(self):
        self.assertEqual(cr.kind_for_plain('Plain text with $x<y$ math.'), 'text')
        self.assertEqual(cr.kind_for_plain('<p>Para</p>'), 'html')
        self.assertEqual(cr.kind_for_plain('A &amp; B'), 'html')
        self.assertEqual(cr.kind_for_plain('A & B'), 'text')

    def test_html_description(self):
        data = {'data': {'attributes': {
            'doi': '10.5281/zenodo.1', 'titles': [{'title': 'Synthetic heading'}],
            'descriptions': [{'descriptionType': 'Other', 'description': 'skip'},
                             {'descriptionType': 'Abstract',
                              'description': '<p>First filler.</p><p>Second &amp; <i>third</i>.</p>'}],
            'creators': [{'name': 'Org Name', 'nameType': 'Organizational'}],
            'publicationYear': '2024', 'publisher': {'name': 'Zenodo'},
            'types': {'resourceTypeGeneral': 'Software'}, 'url': 'https://zenodo.org/records/1'}}}
        tmp = tempfile.mkdtemp()
        try:
            p = pathlib.Path(tmp) / 'datacite.json'
            b = json.dumps(data).encode('utf-8')
            p.write_bytes(b)
            (pathlib.Path(tmp) / 'datacite.json.meta.json').write_text(
                json.dumps({'classification': 'OK', 'sha256': hashlib.sha256(b).hexdigest()}),
                encoding='utf-8')
            c = dc.parse(p, {'record_id': 'T0001', 'file_fields': {'doi': '10.5281/zenodo.1'}})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        f = c['fields']
        self.assertEqual(f['abstract']['value'], 'First filler.\n\nSecond & third.')
        self.assertEqual(f['abstract']['pointer'], '$.data.attributes.descriptions[1].description')
        self.assertEqual(_kind(f['abstract']), 'html')
        self.assertEqual(f['authors']['value'], [{'family': 'Org Name', 'given': None}])
        self.assertEqual(f['year']['value'], 2024)
        self.assertEqual(f['venue']['value'], 'Zenodo')
        self.assertEqual(f['type']['value'], 'Software')

    def test_wanted(self):
        tmp = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {'SOTA_PIPELINE_CORPUS_DIR': tmp}):
                self.assertTrue(dc.wanted({'record_id': 'T1', 'file_fields': {'doi': '10.48550/arXiv.1'}}))
                self.assertTrue(dc.wanted({'record_id': 'T1', 'file_fields': {'doi': '10.5281/zenodo.1'}}))
                self.assertFalse(dc.wanted({'record_id': 'T1', 'file_fields': {'doi': None}}))
                rec = {'record_id': 'T2', 'file_fields': {'doi': '10.1000/x'}}
                self.assertFalse(dc.wanted(rec))
                cr.write_json(cr.cand_path('T2', 'crossref'), {'classification': 'NOT_FOUND'})
                self.assertTrue(dc.wanted(rec))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
