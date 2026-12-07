"""Tests for pipeline/build_corpus.py (T1), on the synthetic fixture tests/fixtures/t1/corpus."""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / 'pipeline'))
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest

import build_corpus as bc
import select_display as sd

FIXTURE = _HERE / 'fixtures' / 't1' / 'corpus'
SCRIPT = _HERE.parent / 'pipeline' / 'build_corpus.py'
R1_RE = re.compile(r'\b(include|exclude|unsure|relevan\w*|in scope|out of scope|E[1-6])\b', re.I)
EVIDENCE_TOKEN = 'EVIDENCE-TOKEN-T1'


def h(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def make_built():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='t1_bc_'))
    cdir = tmp / 'corpus'
    shutil.copytree(FIXTURE, cdir)
    sd.run(None, cdir)
    return tmp, cdir


def load_corpus(cdir):
    with open(cdir / 'corpus.json', encoding='utf-8') as f:
        return json.load(f)


class BuildCorpusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.cdir = make_built()
        cls.summary = bc.run(cls.cdir)
        cls.corpus = load_corpus(cls.cdir)
        cls.r = {r['record_id']: r for r in cls.corpus['records']}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_shape_and_order(self):
        self.assertEqual(set(self.corpus), {'built_at', 'records'})
        ids = [r['record_id'] for r in self.corpus['records']]
        self.assertEqual(ids, ['X0001', 'X0002', 'X0003', 'X0004', 'X0005', 'X0006', 'X0007', 'X0008'])
        self.assertEqual([r['order'] for r in self.corpus['records']], list(range(1, 9)))
        self.assertEqual([r['group'] for r in self.corpus['records']],
                         ['shared'] * 2 + ['spotcheck'] * 2 + ['screening'] * 4)
        for r in self.corpus['records']:
            self.assertEqual(set(r), {'record_id', 'group', 'order', 'file_fields', 'fields',
                                      'abstract_state', 'file_comparison', 'links', 'figure', 'facts'})
            self.assertEqual(set(r['facts']), {'type', 'venue', 'year', 'arxiv_only', 'abstract_basis',
                                               'abstract_status', 'file_comparison', 'figure'})
            for f in r['fields'].values():
                self.assertIn('status', f)
                self.assertIn('verifier', f)
            self.assertIn('status', r['links'])
            self.assertIn('verifier', r['links'])
        self.assertTrue(self.summary['written'])
        self.assertTrue(self.summary['stats']['batches_order_matches'])

    def test_fields_equal_display(self):
        for rid, r in self.r.items():
            with open(self.cdir / 'display' / (rid + '.json'), encoding='utf-8') as f:
                d = json.load(f)
            for name, fd in d['fields'].items():
                cf = dict(r['fields'][name])
                cf.pop('status'); cf.pop('verifier')
                self.assertEqual(cf, fd, (rid, name))

    def test_status_precedence_reverify_over_first(self):
        a = self.r['X0001']['fields']['authors']
        self.assertEqual((a['status'], a['verifier']), ('VERIFIED_PUBLISHER', 'RV-b1-r1'))

    def test_status_precedence_round2_over_round1_reverify(self):
        a = self.r['X0002']['fields']['abstract']
        self.assertEqual((a['status'], a['verifier']), ('VERSIONS_DIFFER', 'VT-b1-r2'))

    def test_stale(self):
        self.assertEqual(self.r['X0002']['fields']['title']['status'], 'UNVERIFIED_STALE')
        self.assertEqual(self.r['X0004']['figure']['status'], 'UNVERIFIED_STALE')
        self.assertEqual(self.summary['stats']['stale'], 2)

    def test_alternative_hash_encodings_accepted(self):
        # year verdict hashed str(2024) == canonical; still VERIFIED
        self.assertEqual(self.r['X0001']['fields']['year']['status'], 'VERIFIED_PUBLISHER')
        self.assertEqual(self.r['X0001']['fields']['title']['status'], 'VERIFIED_PUBLISHER')

    def test_no_verdict_unverified_and_not_found(self):
        self.assertEqual(self.r['X0001']['fields']['venue']['status'], 'UNVERIFIED')
        self.assertIsNone(self.r['X0001']['fields']['venue']['verifier'])
        self.assertEqual(self.r['X0004']['fields']['abstract']['status'], 'NOT_FOUND')
        self.assertEqual(self.r['X0008']['fields']['authors']['status'], 'NOT_FOUND')

    def test_file_only_never_verified(self):
        a = self.r['X0003']['fields']['abstract']
        self.assertEqual(a['status'], 'FILE_ONLY')            # verdict claimed VERIFIED_INDEX
        self.assertEqual(self.r['X0003']['facts']['abstract_status'], 'FILE_ONLY')
        self.assertEqual(self.r['X0003']['facts']['abstract_basis'], 'file')
        self.assertEqual(self.r['X0008']['fields']['title']['status'], 'FILE_ONLY')
        for r in self.corpus['records']:
            for f in r['fields'].values():
                if f['basis'] == 'file':
                    self.assertEqual(f['status'], 'FILE_ONLY')

    def test_figure_and_links(self):
        f1 = self.r['X0001']['figure']
        self.assertEqual((f1['status'], f1['verifier'], f1['png']), ('VERIFIED_PUBLISHER', 'VF-b1-r1', 'figures/X0001/fig1.png'))
        self.assertEqual(f1['page'], 2)
        self.assertEqual(self.r['X0001']['facts']['figure'], 'OA PDF p. 2')
        self.assertEqual(self.r['X0005']['facts']['figure'], 'arXiv HTML v2')
        self.assertEqual(self.r['X0005']['figure']['caption'], 'Figure 1: Synthetic caption <x> & "y".')
        self.assertIsNone(self.r['X0002']['figure'])
        self.assertIsNone(self.r['X0002']['facts']['figure'])
        self.assertEqual(self.r['X0001']['links']['status'], 'VERIFIED_PUBLISHER')
        self.assertEqual(self.r['X0002']['links']['status'], 'UNVERIFIED')

    def test_facts(self):
        f = self.r['X0001']['facts']
        self.assertEqual(f, {'type': 'journal-article', 'venue': 'Journal of Fixtures', 'year': 2024,
                             'arxiv_only': False, 'abstract_basis': 'version_of_record',
                             'abstract_status': 'VERIFIED_PUBLISHER', 'file_comparison': 'same',
                             'figure': 'OA PDF p. 2'})
        self.assertTrue(self.r['X0005']['facts']['arxiv_only'])
        self.assertEqual(self.r['X0005']['facts']['type'], 'preprint')
        self.assertEqual(self.r['X0002']['facts']['type'], 'proceedings-article')
        self.assertEqual(self.r['X0002']['facts']['file_comparison'], 'differs')

    def test_no_agent_free_text(self):
        text = (self.cdir / 'corpus.json').read_text(encoding='utf-8')
        self.assertNotIn(EVIDENCE_TOKEN, text)
        self.assertNotIn('"evidence"', text)
        report = (self.cdir / 'VERIFICATION_REPORT.md').read_text(encoding='utf-8')
        self.assertNotIn(EVIDENCE_TOKEN, report)

    def test_report_r1_clean_and_contents(self):
        report = (self.cdir / 'VERIFICATION_REPORT.md').read_text(encoding='utf-8')
        self.assertIsNone(R1_RE.search(report))
        self.assertIn('| abstract |', report)
        self.assertIn('X0003, X0008', report)                       # FILE_ONLY ids
        self.assertIn('X0002, X0003, X0006, X0007, X0008', report)  # no-figure ids
        self.assertIn('| SUBSTANTIVE | 1 | 1 |', report)
        self.assertIn('Shared records whose displayed abstract differs: X0002', report)
        # agent-written labels in corpus.json are R1-clean too
        for r in self.corpus['records']:
            for f in r['fields'].values():
                self.assertIsNone(R1_RE.search(str(f['verifier'] or '')))

    def test_manifest(self):
        lines = (self.cdir / 'MANIFEST.sha256').read_text(encoding='utf-8').splitlines()
        self.assertTrue(lines[0].endswith('  corpus.json'))
        paths = []
        for line in lines:
            m = re.match(r'^([0-9a-f]{64})  (\S.*)$', line)
            self.assertIsNotNone(m, line)
            p = self.cdir / m.group(2)
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), m.group(1), m.group(2))
            paths.append(m.group(2))
        figs = sorted(p.relative_to(self.cdir).as_posix() for p in (self.cdir / 'figures').rglob('*') if p.is_file())
        self.assertEqual(paths[1:], figs)

    def test_strict_utf8(self):
        for name in ('corpus.json', 'VERIFICATION_REPORT.md', 'MANIFEST.sha256'):
            (self.cdir / name).read_bytes().decode('utf-8', 'strict')
        self.assertIn('Ząbek', (self.cdir / 'corpus.json').read_text(encoding='utf-8'))  # ensure_ascii=False


class BuildCorpusEdgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp, self.cdir = make_built()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cli(self, *args):
        p = subprocess.run([sys.executable, '-X', 'utf8', '-I', str(SCRIPT), *args, '--corpus-dir', str(self.cdir)],
                           capture_output=True, text=True, encoding='utf-8', timeout=120)
        return p.returncode, p.stdout, p.stderr

    def test_cli_and_rebuild_deterministic(self):
        rc, out, err = self._cli()
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(out.strip().splitlines()), 1)
        s = json.loads(out)
        self.assertEqual((s['records'], s['missing_display']), (8, 0))
        c1 = load_corpus(self.cdir)
        rc, out, err = self._cli('--all')
        self.assertEqual(rc, 0, err)
        c2 = load_corpus(self.cdir)
        self.assertEqual(c1['records'], c2['records'])

    def test_dry_run_ids_writes_nothing(self):
        rc, out, err = self._cli('--ids', 'X0001,X0002')
        self.assertEqual(rc, 0, err)
        s = json.loads(out)
        self.assertEqual((s['records'], s['written']), (2, False))
        self.assertFalse((self.cdir / 'corpus.json').exists())

    def test_missing_display_exit_1(self):
        (self.cdir / 'display' / 'X0004.json').unlink()
        rc, out, err = self._cli()
        self.assertEqual(rc, 1)
        s = json.loads(out)
        self.assertEqual((s['records'], s['missing_display'], s['written']), (7, 1, True))

    def test_display_change_makes_verdict_stale(self):
        p = self.cdir / 'display' / 'X0001.json'
        d = json.loads(p.read_text(encoding='utf-8'))
        d['fields']['abstract']['value'] += 'x'     # simulate a changed display text
        p.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
        bc.run(self.cdir)
        r = {x['record_id']: x for x in load_corpus(self.cdir)['records']}
        a = r['X0001']['fields']['abstract']
        self.assertEqual(a['status'], 'UNVERIFIED_STALE')
        self.assertEqual(a['text_sha256'], sd.value_sha256(a['value']))   # recomputed

    def test_figure_change_makes_verdict_stale(self):
        p = self.cdir / 'figures' / 'X0001' / 'fig1.png'
        p.write_bytes(p.read_bytes() + b'\x00')
        bc.run(self.cdir)
        r = {x['record_id']: x for x in load_corpus(self.cdir)['records']}
        self.assertEqual(r['X0001']['figure']['status'], 'UNVERIFIED_STALE')

    def test_link_change_makes_verdict_stale(self):
        p = self.cdir / 'display' / 'X0001.json'
        d = json.loads(p.read_text(encoding='utf-8'))
        d['links']['oa_pdf_url'] = 'https://repo.example.org/other.pdf'
        p.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
        bc.run(self.cdir)
        r = {x['record_id']: x for x in load_corpus(self.cdir)['records']}
        self.assertEqual(r['X0001']['links']['status'], 'UNVERIFIED_STALE')

    def test_bad_verifier_label_sanitised(self):
        p = self.cdir / 'verify' / 'X0001' / 'text.json'
        d = json.loads(p.read_text(encoding='utf-8'))
        d['verifier'] = 'some free text sentence about a paper'
        p.write_text(json.dumps(d), encoding='utf-8')
        bc.run(self.cdir)
        r = {x['record_id']: x for x in load_corpus(self.cdir)['records']}
        self.assertEqual(r['X0001']['fields']['title']['verifier'], 'unknown')

    def test_links_hashes_accepts_variants(self):
        links = {'doi_url': 'https://doi.org/x', 'landing_url': None, 'oa_pdf_url': 'https://a/p.pdf',
                 'arxiv_url': None, 'file_url': 'https://doi.org/x'}
        acc = bc.links_hashes(links)
        self.assertIn(sd.links_sha256(links), acc)
        self.assertIn(h('https://a/p.pdf\nhttps://doi.org/x'), acc)
        self.assertIn(h(json.dumps(['https://a/p.pdf', 'https://doi.org/x', 'https://doi.org/x'])), acc)


if __name__ == '__main__':
    unittest.main()
