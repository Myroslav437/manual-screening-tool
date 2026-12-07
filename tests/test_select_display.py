"""Tests for pipeline/select_display.py (T1), on the synthetic fixture tests/fixtures/t1/corpus."""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / 'pipeline'))
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest

import select_display as sd
import sources

FIXTURE = _HERE / 'fixtures' / 't1' / 'corpus'
SCRIPT = _HERE.parent / 'pipeline' / 'select_display.py'


def h(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def make_copy():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='t1_sd_'))
    shutil.copytree(FIXTURE, tmp / 'corpus')
    return tmp, tmp / 'corpus'


class SelectDisplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.cdir = make_copy()
        cls.summary = sd.run(None, cls.cdir)
        cls.d = {}
        for p in (cls.cdir / 'display').glob('*.json'):
            with open(p, encoding='utf-8') as f:
                cls.d[p.stem] = json.load(f)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # --- schema (5.2)
    def test_every_record_written_with_schema(self):
        self.assertEqual(sorted(self.d), ['X000%d' % i for i in range(1, 9)])
        for rid, d in self.d.items():
            self.assertEqual(set(d), {'record_id', 'fields', 'abstract_state', 'file_comparison', 'links'})
            self.assertEqual(d['record_id'], rid)
            self.assertEqual(set(d['fields']), set(sd.DISPLAY_FIELDS))
            for name, f in d['fields'].items():
                self.assertEqual(set(f), {'value', 'source', 'url', 'raw_path', 'pointer',
                                          'transforms', 'text_sha256', 'basis'}, (rid, name))
                self.assertIn(f['basis'], (None, 'version_of_record', 'publisher_supplied_index', 'index', 'file'))
                self.assertEqual(f['text_sha256'], sd.value_sha256(f['value']))
                if f['raw_path']:
                    self.assertTrue((self.cdir / f['raw_path']).is_file(), (rid, name))
                    self.assertFalse(f['raw_path'].startswith('corpus/'))
            self.assertIn(d['abstract_state'], ('web', 'FILE_ONLY', 'none'))
            self.assertIn(d['file_comparison']['abstract'], ('same', 'minor', 'differs', 'n/a'))
            self.assertEqual(set(d['links']), set(sd.LINK_KEYS))

    def test_summary_counts(self):
        s = self.summary
        self.assertEqual((s['records'], s['abstract_web'], s['abstract_file_only'], s['abstract_none']), (8, 5, 2, 1))
        sk = s['candidates_skipped']
        self.assertEqual(sk.get('skipped_not_ok'), 1)
        self.assertEqual(sk.get('skipped_identity'), 1)
        self.assertEqual(sk.get('skipped_raw_missing'), 1)
        self.assertEqual(sk.get('skipped_markup'), 2)
        self.assertEqual(sk.get('skipped_rejected'), 3)

    def test_source_rejections_honoured(self):
        # X0003: repository gate failed -> FILE_ONLY abstract stays
        self.assertEqual(self.d['X0003']['fields']['abstract']['basis'], 'file')
        # X0006: Europe PMC top-level rejected -> title not from europepmc
        self.assertNotEqual(self.d['X0006']['fields']['title']['source'], 'europepmc')
        # X0007: publisher DOI mismatch -> abstract not from publisher
        self.assertEqual(self.d['X0007']['fields']['abstract']['source'], 'arxiv')
        # X0005: a 'rejected' list names other entries; the candidate is used
        self.assertEqual(self.d['X0005']['fields']['year']['source'], 'datacite')

    def test_rejected_by_source(self):
        self.assertTrue(sd.rejected_by_source({'rejected': True}, {}))
        self.assertFalse(sd.rejected_by_source({'rejected': ['x']}, {}))
        self.assertTrue(sd.rejected_by_source({}, {'rejected': True}))
        self.assertTrue(sd.rejected_by_source({}, {'doi_match': False}))
        self.assertFalse(sd.rejected_by_source({}, {'doi_match': True}))
        self.assertTrue(sd.rejected_by_source({}, {'gate': {'title_ok': True, 'year_ok': False}}))
        self.assertFalse(sd.rejected_by_source({}, {'gate': {'title_ok': True, 'first_author_ok': True, 'year_ok': True}}))

    # --- source order (7.3)
    def test_publisher_wins(self):
        f = self.d['X0001']['fields']
        for name in sd.DISPLAY_FIELDS:
            self.assertEqual(f[name]['source'], 'publisher', name)
            self.assertEqual(f[name]['basis'], 'version_of_record')
        self.assertEqual(f['year']['value'], 2024)
        self.assertEqual(f['year']['text_sha256'], h('2024'))
        self.assertEqual(f['authors']['text_sha256'],
                         h(json.dumps(f['authors']['value'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))))
        self.assertEqual(f['abstract']['url'], 'https://doi.org/10.5555/t1.x0001')
        self.assertEqual(f['abstract']['pointer'], '$.abstract')
        self.assertEqual(f['abstract']['transforms'], ['parse_jats', 'whitespace_collapsed'])
        self.assertIn('\n\n', f['abstract']['value'])        # verbatim, paragraph break kept

    def test_blocked_publisher_and_markup_skipped(self):
        f = self.d['X0002']['fields']
        self.assertEqual(f['abstract']['source'], 'europepmc')
        self.assertEqual(f['abstract']['basis'], 'publisher_supplied_index')
        self.assertEqual(f['abstract']['value'], 'Filler text from an index & a x < y "quoted" part.')
        # Europe PMC title has an entity -> skipped; next in title order with a title is S2
        self.assertEqual(f['title']['source'], 'semanticscholar')
        self.assertEqual(f['title']['basis'], 'index')
        # other fields follow the abstract order: crossref before europepmc
        self.assertEqual(f['year']['source'], 'crossref')
        self.assertEqual(f['year']['value'], 2023)
        self.assertEqual(f['venue']['source'], 'europepmc')

    def test_title_order_semanticscholar_before_openalex(self):
        self.assertEqual(self.d['X0003']['fields']['title']['source'], 'semanticscholar')
        self.assertEqual(self.d['X0003']['fields']['title']['value'], 'Third fixture title')

    def test_identity_gate_rejects_low_similarity(self):
        f = self.d['X0004']['fields']
        self.assertEqual(f['title']['source'], 'semanticscholar')
        self.assertIsNone(f['abstract']['value'])
        self.assertEqual(self.d['X0004']['abstract_state'], 'none')

    def test_arxiv_only(self):
        f = self.d['X0005']['fields']
        self.assertEqual(f['abstract']['source'], 'arxiv')
        self.assertEqual(f['abstract']['basis'], 'version_of_record')
        self.assertEqual(f['venue']['source'], 'openalex')
        self.assertEqual(f['abstract']['raw_path'], 'raw/X0005/arxiv.json')   # 'corpus/...' normalised
        self.assertEqual(self.d['X0005']['links']['arxiv_url'], 'https://arxiv.org/abs/2501.00005')
        self.assertEqual(self.d['X0005']['links']['oa_pdf_url'], 'https://arxiv.org/pdf/2501.00005')

    def test_arxiv_not_used_before_ranked_sources_for_published_paper(self):
        f = self.d['X0006']['fields']
        self.assertEqual(f['abstract']['source'], 'openalex')
        self.assertEqual(f['abstract']['basis'], 'index')
        self.assertEqual(self.d['X0006']['links']['arxiv_url'], 'https://arxiv.org/abs/2401.00006v3')

    def test_arxiv_last_resort_for_published_paper(self):
        f = self.d['X0007']['fields']
        self.assertEqual(f['abstract']['source'], 'arxiv')
        self.assertEqual(f['abstract']['basis'], 'index')
        self.assertEqual(f['abstract']['value'], 'Preprint filler seven.')
        self.assertEqual(self.d['X0007']['abstract_state'], 'web')
        self.assertEqual(self.d['X0007']['file_comparison']['abstract'], 'n/a')

    # --- FILE_ONLY (7.3, R7)
    def test_file_only_abstract(self):
        d = self.d['X0003']
        self.assertEqual(d['abstract_state'], 'FILE_ONLY')
        a = d['fields']['abstract']
        self.assertEqual(a['source'], "screening file (Milad's export)")
        self.assertEqual(a['basis'], 'file')
        self.assertIsNone(a['raw_path'])
        self.assertEqual(a['value'], 'Placeholder file abstract three with a dashboard term.')
        self.assertEqual(a['transforms'], [])
        self.assertEqual(d['file_comparison'], {'abstract': 'n/a', 'classes': [], 'spans': []})

    def test_no_candidates_uses_file_fields(self):
        d = self.d['X0008']
        self.assertEqual(d['abstract_state'], 'FILE_ONLY')
        self.assertEqual(d['fields']['title']['basis'], 'file')
        self.assertIsNone(d['fields']['authors']['value'])
        self.assertIsNone(d['fields']['authors']['basis'])
        self.assertEqual(d['links']['doi_url'], 'https://doi.org/10.3390/t1.x0008')

    # --- file comparison
    def test_file_comparison(self):
        self.assertEqual(self.d['X0001']['file_comparison']['abstract'], 'same')
        fc = self.d['X0002']['file_comparison']
        self.assertEqual(fc['abstract'], 'differs')
        self.assertIn('SUBSTANTIVE', fc['classes'])
        self.assertTrue(all(set(s) == {'class', 'file', 'web'} for s in fc['spans']))
        fc5 = self.d['X0005']['file_comparison']
        self.assertEqual(fc5['abstract'], 'minor')
        self.assertNotIn('SUBSTANTIVE', fc5['classes'])

    # --- links
    def test_links(self):
        l1 = self.d['X0001']['links']
        self.assertEqual(l1['oa_pdf_url'], 'https://repo.example.org/x0001.pdf')   # ftp skipped
        self.assertEqual(l1['landing_url'], 'https://pub.example.org/x0001')
        self.assertEqual(l1['doi_url'], 'https://doi.org/10.5555/t1.x0001')
        l4 = self.d['X0004']['links']
        self.assertIsNone(l4['doi_url'])
        self.assertTrue(l4['file_url'].startswith('https://www.scopus.com/'))
        for d in self.d.values():
            for v in d['links'].values():
                self.assertTrue(v is None or sd.is_http(v))

    # --- helpers
    def test_markup_detector(self):
        for s in ('<jats:p>x</jats:p>', 'a <i>b</i>', 'x &amp; y', 'x &#160; y', 'line<br/>', 'a &lt;b'):
            self.assertTrue(sd.has_markup(s), s)
        for s in ('x < y & z', 'p<0.05', 'a "quoted" & b', '$x^2$', 'R&D', 'AT&T; cost'):
            self.assertFalse(sd.has_markup(s), s)

    def test_source_order_matches_registry(self):
        self.assertEqual(sd.source_order('abstract', True), list(sources.order('abstract', True)))
        o = sd.source_order('abstract', False)
        self.assertEqual(o[-1], 'arxiv')
        self.assertEqual(o[:-1], list(sources.order('abstract', False)))
        self.assertEqual(sd.source_order('title', False), list(sources.order('title', False)))

    def test_is_arxiv_only(self):
        r = {'file_fields': {'doi': 'https://doi.org/10.48550/arXiv.2501.1', 'url': None}}
        self.assertTrue(sd.is_arxiv_only(r, []))
        r = {'file_fields': {'doi': '10.1109/x', 'url': 'https://arxiv.org/abs/1'}}
        self.assertFalse(sd.is_arxiv_only(r, []))
        r = {'file_fields': {'doi': None, 'url': 'https://arxiv.org/abs/2501.1'}}
        self.assertTrue(sd.is_arxiv_only(r, []))
        c = [{'source': 'openalex', 'data': {'fields': {'doi': {'value': '10.1145/zz'}}}}]
        self.assertFalse(sd.is_arxiv_only(r, c))

    def test_value_and_links_hash(self):
        self.assertEqual(sd.value_sha256('abc'), h('abc'))
        self.assertEqual(sd.value_sha256(2024), h('2024'))
        self.assertIsNone(sd.value_sha256(None))
        links = {'doi_url': 'https://b', 'landing_url': 'https://a', 'oa_pdf_url': None,
                 'arxiv_url': None, 'file_url': 'https://b'}
        self.assertEqual(sd.links_sha256(links), h('["https://a","https://b"]'))


class SelectDisplayCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp, self.cdir = make_copy()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args):
        p = subprocess.run([sys.executable, '-X', 'utf8', '-I', str(SCRIPT), *args,
                            '--corpus-dir', str(self.cdir)], capture_output=True, text=True,
                           encoding='utf-8', timeout=120)
        return p.returncode, p.stdout, p.stderr

    def test_cli_all_idempotent(self):
        rc, out, err = self._run('--all')
        self.assertEqual(rc, 0, err)
        s = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertEqual((s['records'], s['written'], s['unchanged']), (8, 8, 0))
        before = {p.name: p.read_bytes() for p in (self.cdir / 'display').glob('*.json')}
        rc, out, err = self._run('--all')
        self.assertEqual(rc, 0, err)
        s = json.loads(out)
        self.assertEqual((s['written'], s['unchanged']), (0, 8))
        after = {p.name: p.read_bytes() for p in (self.cdir / 'display').glob('*.json')}
        self.assertEqual(before, after)

    def test_cli_ids(self):
        rc, out, err = self._run('--ids', 'X0002,X0005')
        self.assertEqual(rc, 0, err)
        self.assertEqual(sorted(p.stem for p in (self.cdir / 'display').glob('*.json')), ['X0002', 'X0005'])
        rc, out, err = self._run('--ids', 'X0002,NOPE')
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)['unknown_ids'], 1)

    def test_cli_requires_selection(self):
        rc, out, err = self._run()
        self.assertNotEqual(rc, 0)


if __name__ == '__main__':
    unittest.main()
