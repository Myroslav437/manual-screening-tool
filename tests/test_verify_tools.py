"""Tests for pipeline/verify_fetch.py and pipeline/verify_check.py. Owner: T3.

All texts are synthetic filler (R1, R3). verify_fetch is exercised against a
local ThreadingHTTPServer on a port from 8800 up, with a temporary corpus
(SOTA_CORPUS_DIR) and temporary rate-limit locks (SOTA_RATELIMIT_DIR).
"""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / 'pipeline'))
sys.path.insert(0, str(_HERE.parent / 'app'))
import ast
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

PIPELINE = _HERE.parent / 'pipeline'
ROOT = _HERE.parent

import verify_check as vc  # noqa: E402  (standard library only)


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _imports(path):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                names.add(a.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                names.add('.')
            elif node.module:
                names.add(node.module.split('.')[0])
        elif isinstance(node, ast.Call) and getattr(node.func, 'attr', '') == 'import_module':
            names.add('<dynamic>')
        elif isinstance(node, ast.Call) and getattr(node.func, 'id', '') == '__import__':
            names.add('<dynamic>')
    return names


def _pipeline_modules():
    mods = {p.stem for p in PIPELINE.glob('*.py')}
    mods.add('sources')
    return mods


class ImportTests(unittest.TestCase):
    def test_verify_check_imports_only_stdlib(self):
        names = _imports(PIPELINE / 'verify_check.py')
        self.assertNotIn('<dynamic>', names)
        self.assertNotIn('.', names)
        self.assertFalse(names & _pipeline_modules(), sorted(names & _pipeline_modules()))
        self.assertTrue(names <= set(sys.stdlib_module_names), sorted(names - set(sys.stdlib_module_names)))

    def test_verify_fetch_imports_httpraw_only(self):
        names = _imports(PIPELINE / 'verify_fetch.py')
        self.assertNotIn('<dynamic>', names)
        for bad in ('textcanon', 'compare', 'sources'):
            self.assertNotIn(bad, names)
        self.assertTrue(names - set(sys.stdlib_module_names) <= {'httpraw', 'ratelimit'},
                        sorted(names - set(sys.stdlib_module_names)))

    def test_loaded_modules_at_run_time(self):
        """Importing each tool loads no forbidden pipeline module (transitively)."""
        code = ('import sys, pathlib, json; sys.path.insert(0, sys.argv[1]); '
                'import importlib; importlib.import_module(sys.argv[2]); '
                'print(json.dumps(sorted(sys.modules)))')
        for mod, forbidden in (('verify_check', _pipeline_modules() - {'verify_check'}),
                               ('verify_fetch', {'textcanon', 'compare', 'sources'})):
            out = subprocess.run([sys.executable, '-X', 'utf8', '-I', '-c', code, str(PIPELINE), mod],
                                 capture_output=True, text=True, encoding='utf-8', timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr[-500:])
            loaded = {m.split('.')[0] for m in json.loads(out.stdout)}
            self.assertFalse(loaded & forbidden, (mod, sorted(loaded & forbidden)))


class CanonicaliseTests(unittest.TestCase):
    """verify_check's own 7.2 on hand-written synthetic fragments."""

    def c(self, raw, kind):
        return vc.canonicalise(raw, kind)[0]

    def test_jats_alternatives_keep_mml(self):
        raw = ('<jats:p>Filler value <jats:inline-formula><jats:alternatives>'
               '<jats:tex-math>x^{2}</jats:tex-math><mml:math><mml:msup><mml:mi>x</mml:mi>'
               '<mml:mn>2</mml:mn></mml:msup></mml:math></jats:alternatives></jats:inline-formula>'
               ' holds.</jats:p>')
        self.assertEqual(self.c(raw, 'jats'), 'Filler value x2 holds.')

    def test_jats_inline_tex_math(self):
        raw = '<p>Filler <inline-formula><tex-math>\\alpha &lt; 1</tex-math></inline-formula> end.</p>'
        self.assertEqual(self.c(raw, 'jats'), 'Filler \\alpha < 1 end.')

    def test_abstract_title_and_section_titles(self):
        raw = ('<jats:title>ABSTRACT</jats:title><jats:sec><jats:title>Background</jats:title>'
               '<jats:p>Filler one.</jats:p></jats:sec><jats:sec><jats:title>Methods</jats:title>'
               '<jats:p>Filler two.</jats:p></jats:sec>')
        self.assertEqual(self.c(raw, 'jats'), 'Background: Filler one.\n\nMethods: Filler two.')

    def test_leading_label_regex(self):
        self.assertEqual(self.c('Abstract—Filler text here.', 'text'), 'Filler text here.')
        self.assertEqual(self.c('  Abstract: Filler.', 'text'), 'Filler.')

    def test_inline_removed_without_space_and_sub(self):
        raw = '<jats:p>CO<jats:sub>2</jats:sub> and <jats:italic>in</jats:italic>line</jats:p>'
        self.assertEqual(self.c(raw, 'jats'), 'CO2 and inline')

    def test_entities_decoded_once(self):
        self.assertEqual(self.c('<p>a &amp;amp; b &amp;lt; c</p>', 'html'), 'a &amp; b &lt; c')

    def test_double_escaped_tags_removed_once(self):
        # after one parse the text holds literal <i>..</i>, removed once (step 5)
        self.assertEqual(self.c('<p>Filler &lt;i&gt;term&lt;/i&gt; end.</p>', 'html'),
                         'Filler term end.')

    def test_latexml_alttext(self):
        raw = ('<p class="ltx_p">Value <math alttext="\\alpha+1" display="inline">'
               '<semantics><mi>α</mi></semantics></math> holds.</p>')
        self.assertEqual(self.c(raw, 'latexml'), 'Value \\alpha+1 holds.')

    def test_blocks_and_whitespace(self):
        raw = '<div>  Filler   one.<br/>Filler\n two. </div><ul><li>Item</li></ul>'
        self.assertEqual(self.c(raw, 'html'), 'Filler one.\n\nFiller two.\n\nItem')

    def test_no_nfkc_no_quote_or_dash_change(self):
        raw = '<p>“Filler” – x ≥ 1 ﬁne</p>'
        self.assertEqual(self.c(raw, 'html'), '“Filler” – x ≥ 1 ﬁne')

    def test_script_and_style_skipped(self):
        self.assertEqual(self.c('<p>Filler</p><script>var x = 1;</script><style>p{}</style>', 'html'),
                         'Filler')


class OpenAlexRebuildTests(unittest.TestCase):
    def test_rebuild_ok(self):
        self.assertEqual(vc.rebuild_inverted_index({'Filler': [0], 'text': [1, 3], 'more': [2]}),
                         ('Filler text more text', None))

    def test_gap(self):
        self.assertEqual(vc.rebuild_inverted_index({'Filler': [0], 'text': [2]})[1],
                         'openalex_positions_gap')

    def test_duplicate(self):
        self.assertEqual(vc.rebuild_inverted_index({'Filler': [0], 'text': [0, 1]})[1],
                         'openalex_positions_duplicate')

    def test_malformed(self):
        self.assertEqual(vc.rebuild_inverted_index({'Filler': ['0']})[1], 'openalex_index_malformed')


class CheckTests(unittest.TestCase):
    """check(): display field vs raw file, on synthetic files."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='t3_check_'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_raw(self, name, data):
        p = self.tmp / name
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False)
        p.write_text(data, encoding='utf-8')
        return p

    def display(self, fields):
        p = self.tmp / 'T9001.json'
        p.write_text(json.dumps({'record_id': 'T9001', 'fields': fields}, ensure_ascii=False),
                     encoding='utf-8')
        return p

    def run_check(self, fields, field, raw, kind):
        return vc.check(self.display(fields), field, raw, kind)

    CROSSREF = {'message': {
        'title': ['Filler heading on lattice terms'],
        'subtitle': ['a synthetic subtitle'],
        'abstract': ('<jats:title>Abstract</jats:title><jats:p>Filler sentence with CO<jats:sub>2'
                     '</jats:sub> and <jats:italic>flow</jats:italic> terms &amp; more.</jats:p>'
                     '<jats:sec><jats:title>Methods</jats:title><jats:p>More filler '
                     '≥ one.</jats:p></jats:sec>'),
        'author': [{'family': 'Müller', 'given': 'A.'}, {'family': 'Ng', 'given': 'B.'}],
        'DOI': '10.9999/Synthetic.0001',
        'issued': {'date-parts': [[2021, 3]]},
    }}
    ABSTRACT = ('Filler sentence with CO2 and flow terms & more.\n\n'
                'Methods: More filler ≥ one.')

    def test_crossref_abstract_pointer_exact(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        r = self.run_check({'abstract': {'value': self.ABSTRACT, 'pointer': '$.message.abstract'}},
                           'abstract', raw, 'jats')
        self.assertTrue(r['contained'], r)
        self.assertEqual(r['method'], 'pointer:jats:exact')
        self.assertEqual(r['text_sha256'], _sha(self.ABSTRACT.encode('utf-8')))
        self.assertEqual(r['raw_sha256'], _sha(raw.read_bytes()))

    def test_scan_without_pointer(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        r = self.run_check({'abstract': {'value': self.ABSTRACT}}, 'abstract', raw, 'jats')
        self.assertTrue(r['contained'], r)
        self.assertTrue(r['method'].startswith('scan:jats:'), r)

    def test_one_character_mutation_fails(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        for mutated in (self.ABSTRACT.replace('flow', 'flaw'),
                        self.ABSTRACT.replace('≥', '>='),
                        self.ABSTRACT.replace('&', '&amp;'),
                        self.ABSTRACT + 'x'):
            r = self.run_check({'abstract': {'value': mutated, 'pointer': '$.message.abstract'}},
                               'abstract', raw, 'jats')
            self.assertFalse(r['contained'], r)

    def test_whitespace_tiers(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        r = self.run_check({'abstract': {'value': self.ABSTRACT.replace('\n\n', ' ')}},
                           'abstract', raw, 'jats')
        self.assertTrue(r['contained'], r)
        self.assertTrue(r['method'].endswith(':ws_normalised'), r)

    def test_title_with_subtitle(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        r = self.run_check({'title': {'value': 'Filler heading on lattice terms: a synthetic subtitle'}},
                           'title', raw, 'jats')
        self.assertTrue(r['contained'], r)
        self.assertTrue(r['method'].endswith(':exact'), r)

    def test_authors_year_doi(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        fields = {'authors': {'value': [{'family': 'Müller', 'given': 'A.'},
                                        {'family': 'Ng', 'given': 'B.'}]},
                  'year': {'value': 2021}, 'doi': {'value': '10.9999/synthetic.0001'}}
        self.assertTrue(self.run_check(fields, 'authors', raw, 'jats')['contained'])
        self.assertTrue(self.run_check(fields, 'year', raw, 'jats')['contained'])
        self.assertTrue(self.run_check(fields, 'doi', raw, 'jats')['contained'])
        fields['authors']['value'].append({'family': 'Absentname', 'given': 'C.'})
        r = self.run_check(fields, 'authors', raw, 'jats')
        self.assertFalse(r['contained'])
        self.assertEqual(r['method'], 'authors:families_found:2/3')
        fields['year']['value'] = 2019
        self.assertFalse(self.run_check(fields, 'year', raw, 'jats')['contained'])

    def test_html_meta_pointer_double_escaped(self):
        page = ('<!DOCTYPE html><html><head><title>Filler page</title>'
                '<meta name="citation_title" content="Filler heading &amp; terms">'
                '<meta name="citation_abstract" content="Filler &lt;i&gt;term&lt;/i&gt; sentence.">'
                '</head><body><div class="abstract"><p>Other filler.</p></div></body></html>')
        raw = self.write_raw('publisher.html', page)
        fields = {'abstract': {'value': 'Filler term sentence.', 'pointer': 'citation_abstract'},
                  'title': {'value': 'Filler heading & terms',
                            'pointer': "//meta[@name='citation_title']/@content"}}
        r = self.run_check(fields, 'abstract', raw, 'html')
        self.assertTrue(r['contained'], r)
        self.assertEqual(r['method'], 'pointer:html:exact')
        r = self.run_check(fields, 'title', raw, 'html')
        self.assertTrue(r['contained'], r)
        self.assertEqual(r['method'], 'pointer:html:exact')
        r = self.run_check({'abstract': {'value': 'Other filler.'}}, 'abstract', raw, 'html')
        self.assertEqual(r['method'], 'scan:html:exact')

    def test_jsonld_in_page(self):
        ld = json.dumps({'@type': 'ScholarlyArticle', 'description': 'Filler ld text.'})
        page = f'<html><head><script type="application/ld+json">{ld}</script></head><body></body></html>'
        raw = self.write_raw('publisher.html', page)
        r = self.run_check({'abstract': {'value': 'Filler ld text.'}}, 'abstract', raw, 'html')
        self.assertTrue(r['contained'], r)
        self.assertTrue(r['method'].startswith('jsonld:'), r)

    def test_latexml_page(self):
        page = ('<html><body><div class="ltx_abstract"><h6>Abstract</h6><p class="ltx_p">Filler '
                '<math alttext="O(n^{2})" display="inline"><mi>O</mi></math> bound.</p></div>'
                '</body></html>')
        raw = self.write_raw('arxiv.html', page)
        r = self.run_check({'abstract': {'value': 'Filler O(n^{2}) bound.'}}, 'abstract', raw, 'latexml')
        self.assertTrue(r['contained'], r)
        self.assertEqual(r['method'], 'scan:latexml:exact')

    def test_arxiv_atom_text(self):
        atom = ('<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">'
                '<entry><title>Filler\n  heading</title><summary>  Filler line one\nline two &amp; '
                'three.\n</summary></entry></feed>')
        raw = self.write_raw('arxiv.xml', atom)
        r = self.run_check({'abstract': {'value': 'Filler line one line two & three.'},
                            'title': {'value': 'Filler heading'}}, 'abstract', raw, 'text')
        self.assertTrue(r['contained'], r)
        self.assertTrue(r['method'].endswith(':exact'), r)

    def test_openalex_rebuild(self):
        data = {'results': [{'title': 'Filler', 'abstract_inverted_index':
                             {'Filler': [0], 'text': [1, 3], 'more': [2], 'end.': [4]}}]}
        raw = self.write_raw('openalex.json', data)
        f = {'abstract': {'value': 'Filler text more text end.',
                          'pointer': 'results[0].abstract_inverted_index'}}
        r = self.run_check(f, 'abstract', raw, 'text')
        self.assertTrue(r['contained'], r)
        self.assertEqual(r['method'], 'pointer_openalex_rebuild:text:exact')
        f['abstract'].pop('pointer')
        r = self.run_check(f, 'abstract', raw, 'text')
        self.assertEqual(r['method'], 'openalex_rebuild:text:exact')

    def test_openalex_gap_rejected(self):
        data = {'abstract_inverted_index': {'Filler': [0], 'text': [2]}}
        raw = self.write_raw('openalex.json', data)
        r = self.run_check({'abstract': {'value': 'Filler text',
                                         'pointer': 'abstract_inverted_index'}}, 'abstract', raw, 'text')
        self.assertFalse(r['contained'], r)
        self.assertIn('openalex_positions_gap', r['method'])

    def test_alt_kind_reported(self):
        raw = self.write_raw('europepmc.json', {'abstractText': '<p>Filler <i>x</i>y.</p><p>Two.</p>'})
        r = self.run_check({'abstract': {'value': 'Filler xy.\n\nTwo.'}}, 'abstract', raw, 'text')
        self.assertTrue(r['contained'], r)
        self.assertTrue(r['method'].startswith('alt_kind:'), r)

    def test_missing_field_raw_and_pdf(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        r = self.run_check({}, 'abstract', raw, 'jats')
        self.assertFalse(r['contained'])
        self.assertEqual(r['method'], 'no_display_field:abstract')
        r = self.run_check({'abstract': {'value': 'x'}}, 'abstract', self.tmp / 'nope.json', 'jats')
        self.assertEqual(r['method'], 'raw_missing')
        pdf = self.tmp / 'pub.pdf'
        pdf.write_bytes(b'%PDF-1.4\n%synthetic\n')
        r = self.run_check({'abstract': {'value': 'x'}}, 'abstract', pdf, 'text')
        self.assertEqual(r['method'], 'unsupported_raw:pdf')

    def test_cli_prints_counts_only(self):
        raw = self.write_raw('crossref.json', self.CROSSREF)
        disp = self.display({'abstract': {'value': self.ABSTRACT, 'pointer': '$.message.abstract'}})
        out = subprocess.run([sys.executable, '-X', 'utf8', '-I', str(PIPELINE / 'verify_check.py'),
                              '--display', str(disp), '--field', 'abstract', '--raw', str(raw),
                              '--kind', 'jats'], capture_output=True, text=True, encoding='utf-8',
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-500:])
        res = json.loads(out.stdout)
        self.assertEqual(set(res), {'contained', 'method', 'text_sha256', 'raw_sha256'})
        self.assertTrue(res['contained'])
        self.assertNotIn('Filler', out.stdout)            # no publication text printed


# --------------------------------------------------------------------------- verify_fetch

class _Handler(http.server.BaseHTTPRequestHandler):
    hits = {}
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def do_GET(self):
        with self.lock:
            self.hits[self.path] = self.hits.get(self.path, 0) + 1
            n = self.hits[self.path]
        if self.path.startswith('/works/'):
            body = json.dumps({'message': {'title': ['Filler'], 'n': n}}).encode('utf-8')
            ctype = 'application/json'
        elif self.path.startswith('/page'):
            body = b'<html><head><title>Filler page</title></head><body><p>Filler</p></body></html>'
            ctype = 'text/html; charset=utf-8'
        else:
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_server():
    for port in range(8800, 8900):
        try:
            srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), _Handler)
        except OSError:
            continue
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, port
    raise RuntimeError('no free port in 8800-8899')


class VerifyFetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.port = _start_server()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='t3_fetch_'))
        self.corpus = self.tmp / 'corpus'
        self.locks = self.tmp / 'locks'
        self.locks.mkdir(parents=True)
        _Handler.hits = {}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_fetch(self, *args):
        env = dict(os.environ, SOTA_CORPUS_DIR=str(self.corpus), SOTA_RATELIMIT_DIR=str(self.locks))
        out = subprocess.run([sys.executable, '-X', 'utf8', '-I', str(PIPELINE / 'verify_fetch.py'),
                              *args], capture_output=True, text=True, encoding='utf-8',
                             env=env, timeout=120)
        return out.returncode, (json.loads(out.stdout) if out.stdout.strip() else None), out.stderr

    def make_original(self, rid, source, url, method='GET', name=None):
        rdir = self.corpus / 'raw' / rid
        rdir.mkdir(parents=True, exist_ok=True)
        body = rdir / (name or f'{source}.json')
        body.write_bytes(b'{}')
        meta = {'url': url, 'final_url': url, 'http_status': 200, 'headers': {}, 'sha256': _sha(b'{}'),
                'classification': 'OK', 'method': method, 'accept': 'application/json'}
        (rdir / (body.name + '.meta.json')).write_text(json.dumps(meta), encoding='utf-8')
        return body

    def test_source_from_display_no_cache(self):
        url = f'http://127.0.0.1:{self.port}/works/10.9999/x'
        body = self.make_original('T9001', 'crossref', url)
        (self.corpus / 'display').mkdir(parents=True)
        (self.corpus / 'display' / 'T9001.json').write_text(json.dumps(
            {'record_id': 'T9001', 'fields': {'abstract': {'source': 'crossref', 'value': 'x',
                                                           'raw_path': str(body)}}}), encoding='utf-8')
        code, res, err = self.run_fetch('--id', 'T9001', '--source', 'crossref')
        self.assertEqual(code, 0, err[-500:])
        self.assertEqual(res['url_from'], 'display')
        self.assertEqual(res['classification'], 'OK')
        saved = self.corpus / 'verify' / 'T9001' / 'raw' / 'crossref.json'
        self.assertTrue(saved.is_file())
        self.assertEqual(res['sha256'], _sha(saved.read_bytes()))
        self.assertTrue(res['path'].endswith('verify/T9001/raw/crossref.json'), res['path'])
        first = saved.read_bytes()
        code, res2, err = self.run_fetch('--id', 'T9001', '--source', 'crossref')
        self.assertEqual(code, 0, err[-500:])
        self.assertEqual(_Handler.hits.get('/works/10.9999/x'), 2)          # no cache
        self.assertNotEqual(saved.read_bytes(), first)                       # overwritten
        self.assertEqual(sorted(p.name for p in saved.parent.iterdir()),
                         ['crossref.json', 'crossref.json.meta.json'])
        # the original raw file is untouched
        self.assertEqual(body.read_bytes(), b'{}')

    def test_source_from_raw_folder_and_candidate(self):
        url = f'http://127.0.0.1:{self.port}/works/cand'
        body = self.make_original('T9002', 'europepmc', url)
        cdir = self.corpus / 'candidates' / 'T9002'
        cdir.mkdir(parents=True)
        (cdir / 'europepmc.json').write_text(json.dumps({'raw_path': str(body)}), encoding='utf-8')
        code, res, err = self.run_fetch('--id', 'T9002', '--source', 'europepmc')
        self.assertEqual(code, 0, err[-500:])
        self.assertEqual(res['url_from'], 'candidate')
        (cdir / 'europepmc.json').unlink()
        code, res, err = self.run_fetch('--id', 'T9002', '--source', 'europepmc')
        self.assertEqual(res['url_from'], 'raw')

    def test_url_mode(self):
        code, res, err = self.run_fetch('--id', 'T9003', '--url',
                                        f'http://127.0.0.1:{self.port}/page1', '--as', 'extra')
        self.assertEqual(code, 0, err[-500:])
        self.assertEqual(res['classification'], 'OK')
        self.assertTrue(res['path'].endswith('verify/T9003/raw/extra.html'), res['path'])

    def test_not_found_is_saved(self):
        code, res, err = self.run_fetch('--id', 'T9004', '--url', f'http://127.0.0.1:{self.port}/missing')
        self.assertEqual(code, 0, err[-500:])
        self.assertEqual(res['classification'], 'NOT_FOUND')

    def test_scopus_refused(self):
        code, res, err = self.run_fetch('--id', 'T9005', '--url', 'https://www.scopus.com/record/x')
        self.assertEqual(res['classification'], 'ERROR')
        self.assertIsNone(res['http_status'])

    def test_no_url_exit_2(self):
        code, res, err = self.run_fetch('--id', 'T9006', '--source', 'zenodo')
        self.assertEqual(code, 2)
        self.assertIsNone(res['path'])

    def test_bad_arguments(self):
        code, res, err = self.run_fetch('--id', '../x', '--source', 'crossref')
        self.assertEqual(code, 2)
        code, res, err = self.run_fetch('--id', 'T9007', '--source', 'crossref_2')
        self.assertEqual(code, 2)


class BuildUrlTests(unittest.TestCase):
    """URL building and request reuse (pure functions; no HTTP)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='t3_locks_')
        cls.old = os.environ.get('SOTA_RATELIMIT_DIR')
        if cls.old is None:          # ratelimit reads it at import; never the real lock dir
            os.environ['SOTA_RATELIMIT_DIR'] = cls.tmp
        import verify_fetch
        cls.vf = verify_fetch

    @classmethod
    def tearDownClass(cls):
        if cls.old is None:
            os.environ.pop('SOTA_RATELIMIT_DIR', None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_builders(self):
        b = self.vf.build_url
        ids = {'doi': '10.9999/abc(1)2', 'arxiv_id': None, 'url': None}
        self.assertEqual(b('crossref', ids)[0], 'https://api.crossref.org/works/10.9999/abc(1)2')
        self.assertEqual(b('openalex', ids)[0], 'https://api.openalex.org/works/doi:10.9999/abc(1)2')
        self.assertEqual(b('publisher', ids)[0], 'https://doi.org/10.9999/abc(1)2')
        self.assertIn('query=DOI%3A%2210.9999%2Fabc%281%292%22&resultType=core&format=json',
                      b('europepmc', ids)[0])
        self.assertTrue(b('semanticscholar', ids)[0].startswith(
            'https://api.semanticscholar.org/graph/v1/paper/DOI:10.9999/abc(1)2?fields=title,abstract'))
        self.assertEqual(b('zenodo', ids), (None, None))
        self.assertEqual(b('zenodo', {'doi': '10.5281/zenodo.123'})[0], 'https://zenodo.org/api/records/123')
        self.assertEqual(b('arxiv', {'arxiv_id': '2101.00001v2'})[0],
                         'https://export.arxiv.org/api/query?id_list=2101.00001v2')
        self.assertEqual(b('repository', {'url': 'https://www.scopus.com/x'}), (None, None))

    def test_ids_helpers(self):
        self.assertEqual(self.vf.norm_doi('https://doi.org/10.1/X%2FY'), '10.1/X/Y')
        self.assertIsNone(self.vf.norm_doi('not a doi'))
        self.assertEqual(self.vf.arxiv_id_of('10.48550/arXiv.2101.00001'), '2101.00001')
        self.assertEqual(self.vf.arxiv_id_of('https://arxiv.org/pdf/2101.00001v3.pdf'), '2101.00001v3')
        self.assertEqual(self.vf.arxiv_id_of('https://arxiv.org/html/2101.00001v1'), '2101.00001v1')

    def test_reuse_rules(self):
        r = self.vf._reusable
        self.assertEqual(r({'url': 'https://api.crossref.org/works/10.1/x', 'method': 'GET',
                            'accept': 'application/json'}, 'crossref'),
                         ('https://api.crossref.org/works/10.1/x', 'application/json'))
        self.assertIsNone(r({'url': 'https://api.semanticscholar.org/graph/v1/paper/batch',
                             'method': 'POST'}, 'semanticscholar'))
        self.assertIsNone(r({'url': 'https://api.openalex.org/works?filter=doi:a|b',
                             'method': 'GET'}, 'openalex'))
        self.assertIsNone(r(None, 'crossref'))


if __name__ == '__main__':
    unittest.main()
