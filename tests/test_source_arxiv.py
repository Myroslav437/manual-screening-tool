"""Tests for pipeline/sources/arxiv.py (S5). No network: real saved responses in
tests/fixtures/raw/arxiv/ plus small synthetic Atom files in a temp folder.
Assertions never print publication text (assertTrue on comparisons)."""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import hashlib
import json
import shutil
import tempfile
import unittest
import urllib.parse
import xml.etree.ElementTree as ET

import textcanon
from sources import arxiv

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'raw' / 'arxiv'
NS = arxiv.POINTER_NS


def resolve(raw_path, pointer):
    """Element(s) or attribute values at a candidate pointer (stdlib ElementTree)."""
    root = ET.parse(str(raw_path)).getroot()
    assert pointer.startswith('/atom:feed/')
    rel = pointer[len('/atom:feed/'):]
    attr = None
    if '/@' in rel:
        rel, attr = rel.rsplit('/@', 1)
    els = root.findall(rel, NS)
    return [e.get(attr) for e in els] if attr else els


def first_entry(path):
    return arxiv.parse_entries(path)[0][1]


class _Iso(unittest.TestCase):
    """Points arxiv.CORPUS at an empty temp folder, so no real candidate is read."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='s5test_'))
        self._corpus = arxiv.CORPUS
        arxiv.CORPUS = self.tmp

    def tearDown(self):
        arxiv.CORPUS = self._corpus
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_atom(self, name, body, url, classification='OK'):
        p = self.tmp / name
        data = body.encode('utf-8')
        p.write_bytes(data)
        meta = {'url': url, 'final_url': url, 'http_status': 200, 'headers': {},
                'fetched_at': '2026-12-04T00:00:00Z',
                'sha256': hashlib.sha256(data).hexdigest(), 'classification': classification}
        (self.tmp / (name + '.meta.json')).write_text(json.dumps(meta), encoding='utf-8')
        return p


class Helpers(unittest.TestCase):
    def test_arxiv_id_from_doi(self):
        self.assertEqual(arxiv.arxiv_id_from_doi('10.48550/arXiv.2307.08494'), '2307.08494')
        self.assertEqual(arxiv.arxiv_id_from_doi('10.48550/ARXIV.2307.08494'), '2307.08494')
        self.assertIsNone(arxiv.arxiv_id_from_doi('10.1109/TVCG.2020.1'))
        self.assertIsNone(arxiv.arxiv_id_from_doi(''))

    def test_valid_and_strip(self):
        for ok in ('2307.08494', '2307.08494v2', '2412.1609', 'cs/0101001', 'math.GT/0309136v1'):
            self.assertTrue(arxiv.valid_arxiv_id(ok), ok)
        for bad in ('', '2307', 'abc', '10.48550/arXiv.2307.08494', '2307.08494;rm'):
            self.assertFalse(arxiv.valid_arxiv_id(bad), bad)
        self.assertEqual(arxiv.strip_version('2307.08494v3'), '2307.08494')

    def test_search_url_is_exact_title_phrase(self):
        u = arxiv.search_url('Visual Analytics: a "Test" -- of X-ray (2D) data')
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
        self.assertTrue(u.startswith('https://export.arxiv.org/api/query?'))
        self.assertEqual(q['search_query'], ['ti:"Visual Analytics a Test of X ray 2D data"'])
        self.assertEqual(q['max_results'], [str(arxiv.MAX_RESULTS)])
        self.assertIsNone(arxiv.search_url('  -- '))

    def test_id_url(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(arxiv.id_url('2307.08494')).query)
        self.assertEqual(q['id_list'], ['2307.08494'])

    def test_split_name(self):
        self.assertEqual(arxiv.split_name('Ada Lovelace'), {'family': 'Lovelace', 'given': 'Ada'})
        self.assertEqual(arxiv.split_name('Jan van der Berg'),
                         {'family': 'van der Berg', 'given': 'Jan'})
        self.assertEqual(arxiv.split_name('John Q. Smith Jr.'),
                         {'family': 'Smith', 'given': 'John Q.', 'suffix': 'Jr.'})
        self.assertEqual(arxiv.split_name('Plato'), {'family': 'Plato', 'given': ''})
        self.assertEqual(arxiv.split_name(''), {'family': '', 'given': ''})


class IdListFixture(_Iso):
    path = FIX / 'id_list.xml'

    def record(self, **kw):
        e = first_entry(self.path)
        rec = {'record_id': 'TEST1', 'file_fields': {
            'title': e['title']['value'], 'year': e['year']['value'],
            'doi': '10.48550/arXiv.' + e['arxiv_id']['value']}}
        rec['file_fields'].update(kw)
        return rec

    def test_parse_doi_match(self):
        c = arxiv.parse(self.path, self.record())
        self.assertEqual(c['classification'], 'OK')
        self.assertEqual(c['identity']['matched_by'], 'doi')
        self.assertEqual(c['identity']['title_similarity'], 1.0)
        self.assertEqual(c['source'], 'arxiv')
        self.assertEqual(c['raw_path'], 'tests/fixtures/raw/arxiv/id_list.xml')
        self.assertEqual(c['raw_sha256'], hashlib.sha256(self.path.read_bytes()).hexdigest())
        for k in ('title', 'abstract', 'authors', 'year', 'arxiv_id', 'landing_url', 'oa_pdf_urls'):
            self.assertIn(k, c['fields'])
            self.assertIn('pointer', c['fields'][k])
            self.assertIn('transforms', c['fields'][k])

    def test_pointers_resolve_to_values(self):
        c = arxiv.parse(self.path, self.record())
        f = c['fields']
        for k in ('title', 'abstract'):
            els = resolve(self.path, f[k]['pointer'])
            self.assertEqual(len(els), 1)
            text, _ = textcanon.canonicalise(els[0].text, 'text')
            self.assertTrue(text == f[k]['value'], k)
            self.assertNotIn('\n', f[k]['value'].replace('\n\n', ''))
            self.assertNotIn('  ', f[k]['value'])
            self.assertEqual(f[k]['transforms'][0], 'parse_xml')
        names = [e.text.strip() for e in resolve(self.path, f['authors']['pointer'])]
        self.assertEqual(len(names), len(f['authors']['value']))
        for n, a in zip(names, f['authors']['value']):
            self.assertTrue(n.endswith(a['family']))
            self.assertTrue(n.startswith(a['given']))
        self.assertEqual(resolve(self.path, f['oa_pdf_urls']['pointer']), f['oa_pdf_urls']['value'])
        self.assertEqual(resolve(self.path, f['landing_url']['pointer'])[0], f['landing_url']['value'])
        pub = resolve(self.path, f['year']['pointer'])[0].text
        self.assertTrue(pub.startswith(f['year']['value']))
        self.assertTrue(resolve(self.path, f['arxiv_id']['pointer'])[0].text.strip()
                        .split('/abs/')[1].startswith(f['arxiv_id']['value']))

    def test_deterministic_and_json_stable(self):
        a = arxiv.parse(self.path, self.record())
        b = arxiv.parse(self.path, self.record())
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        self.assertEqual(json.loads(json.dumps(a, ensure_ascii=False)), a)

    def test_id_mode_without_doi_needs_gate(self):
        rec = self.record(doi='10.1109/TEST.2020.1')   # explicit --arxiv-id, no reference
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['rejected'][0]['reason'], 'no_reference')
        fam = first_entry(self.path)['authors']['value'][0]['family']
        rec['reference_authors'] = [{'family': fam, 'given': ''}]
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'OK')
        self.assertEqual(c['identity']['matched_by'], 'arxiv')
        self.assertTrue(c['identity']['gate']['first_author_ok'])


class SearchFixture(_Iso):
    path = FIX / 'search_hit.xml'

    def record(self, year_shift=0, title=None, **extra):
        e = first_entry(self.path)
        rec = {'record_id': 'TEST2', 'file_fields': {
            'title': title if title is not None else e['title']['value'],
            'year': str(int(e['year']['value']) + year_shift), 'doi': '10.9999/test.1'}}
        rec.update(extra)
        return rec, e

    def test_gate_passes_with_reference_author(self):
        rec, e = self.record(year_shift=1)
        rec['reference_authors'] = [{'family': e['authors']['value'][0]['family'], 'given': 'x'}]
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'OK')
        self.assertEqual(c['identity']['matched_by'], 'title_search')
        self.assertTrue(c['identity']['gate']['year_ok'])
        self.assertEqual(c['entry'], 1)
        self.assertTrue(c['fields']['title']['pointer'].startswith('/atom:feed/atom:entry[1]/'))

    def test_gate_rejects_wrong_author(self):
        rec, _ = self.record()
        rec['reference_authors'] = [{'family': 'Zzyzxqwerty', 'given': ''}]
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['fields'], {})
        r = c['rejected'][0]
        self.assertFalse(r['first_author_ok'])
        self.assertEqual(r['reason'], 'gate_failed')

    def test_gate_rejects_year_two_off(self):
        rec, e = self.record(year_shift=2)
        rec['reference_authors'] = [{'family': e['authors']['value'][0]['family']}]
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertFalse(c['rejected'][0]['year_ok'])

    def test_gate_rejects_other_title(self):
        rec, e = self.record(title='A completely different synthetic title about nothing')
        rec['reference_authors'] = [{'family': e['authors']['value'][0]['family']}]
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertFalse(c['rejected'][0]['title_ok'])

    def test_no_reference_is_rejected(self):
        rec, _ = self.record()
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['rejected'][0]['reason'], 'no_reference')

    def test_linked_arxiv_id_accepts(self):
        rec, e = self.record(year_shift=3)
        rec['linked_arxiv_ids'] = ['arXiv:' + e['arxiv_id']['value'] + 'v2']
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'OK')
        self.assertEqual(c['identity']['matched_by'], 'arxiv')
        self.assertEqual(c['identity']['linked_by'], 'record')

    def test_reference_from_candidates(self):
        rec, e = self.record()
        d = self.tmp / 'candidates' / 'TEST2'
        d.mkdir(parents=True)
        fam = e['authors']['value'][0]['family']
        good = {'identity': {'matched_by': 'doi'},
                'fields': {'authors': {'value': [{'family': fam, 'given': ''}]}}}
        title_only = {'identity': {'matched_by': 'title_search'},
                      'fields': {'authors': {'value': [{'family': fam, 'given': ''}]}}}
        (d / 'semanticscholar.json').write_text(json.dumps(title_only), encoding='utf-8')
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')      # title-search refs not used
        (d / 'crossref.json').write_text(json.dumps(good), encoding='utf-8')
        c = arxiv.parse(self.path, rec)
        self.assertEqual(c['classification'], 'OK')
        self.assertEqual(c['identity']['gate']['reference'], 'crossref')


ATOM = ('<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:arxiv="http://arxiv.org/schemas/atom">{}</feed>')
ENTRY = ('<entry><id>http://arxiv.org/abs/{id}</id><title>{t}</title>'
         '<summary>  Line one of\n  filler text &amp; a &lt;tag&gt;.\n\n  Second para.  </summary>'
         '<published>2024-01-02T00:00:00Z</published><author><name>Ann Example</name></author>'
         '{extra}<link href="https://arxiv.org/abs/{id}" rel="alternate" type="text/html"/>'
         '<link title="pdf" href="https://arxiv.org/pdf/{id}" rel="related" type="application/pdf"/>'
         '</entry>')
SURL = arxiv.search_url('Synthetic Filler Title')


class Synthetic(_Iso):
    def rec(self, **kw):
        r = {'record_id': 'TEST3', 'file_fields': {'title': 'Synthetic Filler Title',
                                                    'year': '2024', 'doi': '10.9999/x.1'},
             'reference_authors': [{'family': 'Example'}]}
        r['file_fields'].update(kw)
        return r

    def test_zero_results_and_error_entry(self):
        p = self.write_atom('arxiv.xml', ATOM.format(''), SURL)
        c = arxiv.parse(p, self.rec())
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['entries'], 0)
        err = '<entry><id>http://arxiv.org/api/errors#bad</id><title>Error</title></entry>'
        p = self.write_atom('arxiv_2.xml', ATOM.format(err), SURL + '&x=1')
        self.assertEqual(arxiv.parse(p, self.rec())['entries'], 0)

    def test_text_canonicalised_entities_once(self):
        body = ATOM.format(ENTRY.format(id='2401.00001v2', t='Synthetic\n  Filler   Title',
                                        extra=''))
        p = self.write_atom('arxiv.xml', body, SURL)
        c = arxiv.parse(p, self.rec())
        self.assertEqual(c['classification'], 'OK')
        f = c['fields']
        self.assertEqual(f['title']['value'], 'Synthetic Filler Title')
        self.assertEqual(f['abstract']['value'],
                         'Line one of filler text & a <tag>.\n\nSecond para.')
        self.assertEqual(f['arxiv_id']['value'], '2401.00001')
        self.assertEqual(f['arxiv_id']['version'], 'v2')
        self.assertEqual(f['year']['value'], '2024')

    def test_entry_doi_equal_to_record_doi(self):
        extra = '<arxiv:doi>10.9999/X.1</arxiv:doi><arxiv:journal_ref>Proc.  Synth 2024</arxiv:journal_ref>'
        body = ATOM.format(ENTRY.format(id='2401.00002v1', t='Other words entirely', extra=extra))
        p = self.write_atom('arxiv.xml', body, SURL)
        r = self.rec()
        del r['reference_authors']
        c = arxiv.parse(p, r)
        self.assertEqual(c['identity']['matched_by'], 'doi')
        self.assertEqual(c['fields']['venue']['value'], 'Proc. Synth 2024')
        self.assertEqual(c['fields']['doi']['value'], '10.9999/X.1')

    def test_best_of_several_entries(self):
        e1 = ENTRY.format(id='2401.00003v1', t='Unrelated synthetic heading', extra='')
        e2 = ENTRY.format(id='2401.00004v1', t='Synthetic Filler Title', extra='')
        p = self.write_atom('arxiv.xml', ATOM.format(e1 + e2), SURL)
        c = arxiv.parse(p, self.rec())
        self.assertEqual(c['entry'], 2)
        self.assertEqual(c['fields']['arxiv_id']['value'], '2401.00004')
        self.assertEqual(len(c['rejected']), 1)

    def test_non_ok_and_bad_xml(self):
        p = self.write_atom('arxiv.bin', '', SURL, classification='UNREACHABLE')
        self.assertEqual(arxiv.parse(p, self.rec())['classification'], 'UNREACHABLE')
        p = self.write_atom('arxiv.xml', '<feed><entry>', SURL)
        self.assertEqual(arxiv.parse(p, self.rec())['classification'], 'ERROR')

    def test_existing_raw_and_choose(self):
        d = self.tmp / 'raw' / 'TEST3'
        d.mkdir(parents=True)
        hit_body = ATOM.format(ENTRY.format(id='2401.00005v1', t='Synthetic Filler Title', extra=''))
        for name, body, url in (('arxiv.xml', ATOM.format(''), SURL),
                                ('arxiv_2.xml', hit_body, arxiv.id_url('2401.00005')),
                                ('arxiv_3.html', '<html></html>', 'https://arxiv.org/html/2401.00005')):
            p = self.write_atom(name, body, url)
            shutil.move(str(p), str(d / name))
            shutil.move(str(p) + '.meta.json', str(d / (name + '.meta.json')))
        paths = arxiv.existing_raw('TEST3')
        self.assertEqual([p.name for p in paths], ['arxiv.xml', 'arxiv_2.xml'])
        cands = [arxiv.parse(p, self.rec()) for p in paths]
        best = arxiv.choose(cands)
        self.assertEqual(best['identity']['matched_by'], 'arxiv')
        self.assertTrue(best['raw_path'].endswith('arxiv_2.xml'))


class SearchNoneFixture(_Iso):
    def test_real_zero_result_search(self):
        p = FIX / 'search_none.xml'
        rec = {'record_id': 'TEST4', 'file_fields': {'title': 'x', 'year': '2024', 'doi': ''},
               'reference_authors': [{'family': 'Example'}]}
        c = arxiv.parse(p, rec)
        self.assertEqual(c['classification'], 'NOT_FOUND')
        self.assertEqual(c['entries'], 0)
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['raw_path'], 'tests/fixtures/raw/arxiv/search_none.xml')


class CliArgs(unittest.TestCase):
    def test_arxiv_id_needs_id(self):
        with self.assertRaises(SystemExit):
            arxiv.main(['--all', '--arxiv-id', '2401.00001'])
        with self.assertRaises(SystemExit):
            arxiv.main(['--id', 'R0001'])


if __name__ == '__main__':
    unittest.main()
