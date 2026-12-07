"""Tests for pipeline/sources/zenodo.py (S5). No network: real saved responses in
tests/fixtures/raw/zenodo/. Assertions never print publication text."""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import hashlib
import json
import unittest

import textcanon
from sources import zenodo

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'raw' / 'zenodo'


def jget(obj, pointer):
    """Values at a simple JSON path ($.a.b, $.a[*].b)."""
    assert pointer.startswith('$.')
    vals = [obj]
    for part in pointer[2:].split('.'):
        star = part.endswith('[*]')
        key = part[:-3] if star else part
        nxt = []
        for v in vals:
            v = v.get(key) if isinstance(v, dict) else None
            if v is None:
                continue
            nxt.extend(v if star else [v])
        vals = nxt
    return vals


class Helpers(unittest.TestCase):
    def test_recid(self):
        self.assertEqual(zenodo.zenodo_recid('10.5281/zenodo.24394321'), '24394321')
        self.assertEqual(zenodo.zenodo_recid('https://doi.org/10.5281/ZENODO.12'), '12')
        self.assertIsNone(zenodo.zenodo_recid('10.48550/arXiv.2401.00001'))
        self.assertIsNone(zenodo.zenodo_recid(''))
        self.assertEqual(zenodo.record_url('12'), 'https://zenodo.org/api/records/12')

    def test_split_creator(self):
        self.assertEqual(zenodo.split_creator('Lovelace, Ada'), {'family': 'Lovelace', 'given': 'Ada'})
        self.assertEqual(zenodo.split_creator('Ada Lovelace'), {'family': 'Lovelace', 'given': 'Ada'})
        self.assertEqual(zenodo.split_creator(''), {'family': '', 'given': ''})


class Fixtures(unittest.TestCase):
    def load(self, name):
        p = FIX / name
        return p, json.loads(p.read_text(encoding='utf-8'))

    def record(self, z, doi):
        return {'record_id': 'TEST1', 'file_fields': {'title': z['metadata']['title'],
                                                      'year': '2026', 'doi': doi}}

    def test_concept_doi_match_and_pointers(self):
        for name in ('concept.json', 'nopdf.json'):
            p, z = self.load(name)
            c = zenodo.parse(p, self.record(z, z['conceptdoi']))
            self.assertEqual(c['classification'], 'OK', name)
            self.assertEqual(c['identity']['matched_by'], 'doi')
            self.assertEqual(c['identity']['title_similarity'], 1.0)
            self.assertEqual(c['raw_sha256'], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertEqual(c['raw_path'], 'tests/fixtures/raw/zenodo/' + name)
            f = c['fields']
            self.assertEqual(f['doi']['pointer'], '$.conceptdoi')
            self.assertEqual(f['doi']['value'], z['conceptdoi'])
            t, _ = textcanon.canonicalise(jget(z, f['title']['pointer'])[0], 'text')
            self.assertTrue(t == f['title']['value'])
            a, _ = textcanon.canonicalise(jget(z, f['abstract']['pointer'])[0], 'html')
            self.assertTrue(a == f['abstract']['value'])
            self.assertTrue(a and '<' not in a.replace('&lt;', ''))
            names = jget(z, f['authors']['pointer'])
            self.assertEqual(len(names), len(f['authors']['value']))
            for n, au in zip(names, f['authors']['value']):
                self.assertTrue(n.startswith(au['family']))
            self.assertTrue(jget(z, f['year']['pointer'])[0].startswith(f['year']['value']))
            self.assertEqual(jget(z, f['landing_url']['pointer'])[0], f['landing_url']['value'])

    def test_version_doi_match(self):
        p, z = self.load('concept.json')
        c = zenodo.parse(p, self.record(z, z['doi'].upper()))
        self.assertEqual(c['fields']['doi']['pointer'], '$.doi')

    def test_pdfs_only_when_open_pdf(self):
        p, z = self.load('concept.json')
        c = zenodo.parse(p, self.record(z, z['conceptdoi']))
        self.assertEqual(c['fields']['oa_pdf_urls']['value'],
                         [x for x in jget(z, '$.files[*].links.self') if '.pdf' in x.lower()])
        p, z = self.load('nopdf.json')
        c = zenodo.parse(p, self.record(z, z['conceptdoi']))
        self.assertNotIn('oa_pdf_urls', c['fields'])

    def test_doi_mismatch_rejected(self):
        p, z = self.load('concept.json')
        c = zenodo.parse(p, self.record(z, '10.5281/zenodo.1'))
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['rejected'], [{'reason': 'doi_mismatch'}])

    def test_deterministic(self):
        p, z = self.load('concept.json')
        r = self.record(z, z['conceptdoi'])
        self.assertEqual(json.dumps(zenodo.parse(p, r), sort_keys=True),
                         json.dumps(zenodo.parse(p, r), sort_keys=True))

    def test_non_ok_classification_passes_through(self):
        import tempfile, shutil
        d = pathlib.Path(tempfile.mkdtemp(prefix='s5z_'))
        try:
            p = d / 'zenodo.bin'
            p.write_bytes(b'')
            (d / 'zenodo.bin.meta.json').write_text(json.dumps(
                {'classification': 'UNREACHABLE', 'sha256': hashlib.sha256(b'').hexdigest()}),
                encoding='utf-8')
            c = zenodo.parse(p, {'record_id': 'T', 'file_fields': {'doi': '10.5281/zenodo.1'}})
            self.assertEqual(c['classification'], 'UNREACHABLE')
            self.assertEqual(c['fields'], {})
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
