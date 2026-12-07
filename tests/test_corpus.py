"""Corpus acceptance tests (spec 7.6). Owner: C1.

Two parts:
- OracleSelfTest: always runs; checks tests/oracle.py on hand-written 7.2 cases and
  on C1's synthetic corpus in tests/fixtures/c1/ (pass, mutations, stale, UTF-8).
- CorpusAcceptance: runs on SOTA_CORPUS_DIR (default corpus/); skips with a message
  while corpus.json does not exist.

Run: .venv\\Scripts\\python.exe -X utf8 -I -m unittest tests.test_corpus
Failure messages carry record ids, field names, sources, reasons and counts only.
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import ast
import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
import unittest

import oracle

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parent
C1 = TESTS / 'fixtures' / 'c1'
VERIFIED = ('VERIFIED_PUBLISHER', 'VERIFIED_INDEX')
GROUPS = ('shared', 'spotcheck', 'screening')
REAL_COUNTS = {'shared': 12, 'spotcheck': 60, 'screening': 48}
MOJIBAKE = ('�', 'Ã', 'â€')
BINARY_EXT = {'.pdf', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bin', '.zip', '.gz', '.ico', '.svgz'}
_FIELD_ALIASES = {'link': 'links', 'fig': 'figure', 'fig1': 'figure', 'figure1': 'figure',
                  'figure_1': 'figure', 'author': 'authors'}


# =========================================================================== helpers

def corpus_dir():
    return oracle.corpus_dir_default()


def is_real(cdir):
    try:
        return pathlib.Path(cdir).resolve() == (ROOT / 'corpus').resolve()
    except OSError:
        return False


def load_json(p):
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def slim(fails, n=25):
    keys = ('record_id', 'field', 'source', 'reason', 'at', 'index', 'error', 'display', 'oracle')
    out = [{k: f[k] for k in keys if f.get(k) is not None} for f in fails[:n]]
    more = len(fails) - n
    return json.dumps(out, ensure_ascii=False) + (' (+%d more)' % more if more > 0 else '')


def sha_text(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def accepted_hashes(v):
    """Hashes a verifier may have computed for the same display value."""
    if v is None:
        return set()
    out = set()
    if isinstance(v, str):
        out.add(sha_text(v))
        if v.strip().isdigit():
            out.add(sha_text(json.dumps(int(v.strip()))))
    else:
        out.add(sha_text(json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(',', ':'))))
        out.add(sha_text(json.dumps(v, ensure_ascii=False, sort_keys=True)))
        out.add(sha_text(json.dumps(v, ensure_ascii=False)))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.add(sha_text(str(v)))
    return out


def link_hashes(links):
    keys = ('doi_url', 'landing_url', 'oa_pdf_url', 'arxiv_url', 'file_url')
    lst = sorted({links.get(k) for k in keys if links.get(k)})
    return {sha_text(json.dumps(lst, ensure_ascii=False, separators=(',', ':'))),
            sha_text(json.dumps(lst, ensure_ascii=False)), sha_text('\n'.join(lst))}


def winning_verdicts(cdir, rid):
    """{field: item} by precedence: higher round first, then re-verify over text/figure."""
    vdir = pathlib.Path(cdir) / 'verify' / rid
    best = {}
    if not vdir.is_dir():
        return best
    for name, is_rv in (('text.json', 0), ('figure.json', 0), ('reverify.json', 1)):
        p = vdir / name
        if not p.is_file():
            continue
        d = load_json(p)
        rnd = d.get('round') if isinstance(d.get('round'), int) else 1
        for it in d.get('items') or []:
            if not isinstance(it, dict) or not isinstance(it.get('field'), str):
                continue
            f = it['field'].strip().lower()
            f = _FIELD_ALIASES.get(f, f)
            key = (rnd, is_rv)
            if f not in best or key >= best[f][0]:
                best[f] = (key, it)
    return {f: it for f, (_, it) in best.items()}


def stale_failures(cdir, data):
    """Fields shown as verified whose winning verdict does not hash the current value."""
    fails = []
    for rec in data.get('records') or []:
        rid = rec.get('record_id')
        wv = winning_verdicts(cdir, rid)
        shown = []
        for fname in oracle.DISPLAY_FIELDS:
            f = (rec.get('fields') or {}).get(fname) or {}
            if f.get('status') in VERIFIED:
                shown.append((fname, f.get('source'), accepted_hashes(f.get('value'))))
        fig = rec.get('figure')
        if isinstance(fig, dict) and fig.get('status') in VERIFIED:
            hs = {fig.get('png_sha256')} - {None}
            png = fig.get('png')
            if png and (pathlib.Path(cdir) / png).is_file():
                hs.add(hashlib.sha256((pathlib.Path(cdir) / png).read_bytes()).hexdigest())
            shown.append(('figure', None, hs))
        links = rec.get('links')
        if isinstance(links, dict) and links.get('status') in VERIFIED:
            shown.append(('links', None, link_hashes(links)))
        for fname, src, hs in shown:
            it = wv.get(fname)
            if it is None:
                fails.append({'record_id': rid, 'field': fname, 'source': src, 'reason': 'no_verdict'})
            elif it.get('status') not in VERIFIED:
                fails.append({'record_id': rid, 'field': fname, 'source': src, 'reason': 'verdict_not_verified'})
            elif it.get('text_sha256') not in hs:
                fails.append({'record_id': rid, 'field': fname, 'source': src, 'reason': 'stale_hash'})
    return fails


def _declared_charset(raw_file, body):
    meta = oracle.read_sidecar(raw_file) or {}
    ct = ((meta.get('headers') or {}).get('content-type')) or ''
    return oracle._charset(ct, body), ct.lower()


def utf8_failures(cdir):
    """corpus.json and every raw text file must decode as strict UTF-8.

    A raw page that declares another charset (header or <meta charset>) must decode
    strictly in that charset instead (see notes/C1.md)."""
    cdir = pathlib.Path(cdir)
    fails, counts = [], {'checked': 0, 'binary': 0, 'declared_other': 0}
    try:
        if (cdir / 'corpus.json').is_file():
            (cdir / 'corpus.json').read_bytes().decode('utf-8')
    except UnicodeDecodeError as e:
        fails.append({'file': 'corpus.json', 'reason': 'utf8', 'error': 'byte %d' % e.start})
    raw = cdir / 'raw'
    if not raw.is_dir():
        return fails, counts
    for p in sorted(raw.rglob('*')):
        if not p.is_file() or p.suffix.lower() in BINARY_EXT or p.suffix == '.lock':
            if p.is_file():
                counts['binary'] += 1
            continue
        body = p.read_bytes()
        cs, ct = (None, '') if p.name.endswith('.meta.json') else _declared_charset(p, body)
        if ct.startswith(('application/pdf', 'image/', 'application/octet-stream', 'application/zip')):
            counts['binary'] += 1
            continue
        counts['checked'] += 1
        enc = 'utf-8'
        if cs and cs.lower().replace('_', '-') not in ('utf-8', 'utf8'):
            enc = cs
            counts['declared_other'] += 1
        try:
            body.decode(enc)
        except LookupError:
            fails.append({'file': p.relative_to(cdir).as_posix(), 'reason': 'unknown_charset'})
        except UnicodeDecodeError as e:
            fails.append({'file': p.relative_to(cdir).as_posix(), 'reason': 'decode_' + enc,
                          'error': 'byte %d' % e.start})
    return fails, counts


def mojibake_failures(data):
    fails = []
    for rec in data.get('records') or []:
        texts = []
        for fname in ('title', 'abstract', 'venue'):
            v = ((rec.get('fields') or {}).get(fname) or {}).get('value')
            if isinstance(v, str):
                texts.append((fname, v))
        for a in ((rec.get('fields') or {}).get('authors') or {}).get('value') or []:
            if isinstance(a, dict):
                texts += [('authors', a.get('family') or ''), ('authors', a.get('given') or '')]
        cap = (rec.get('figure') or {}).get('caption')
        if isinstance(cap, str):
            texts.append(('figure', cap))
        for fname, t in texts:
            for bad in MOJIBAKE:
                if bad in t:
                    fails.append({'record_id': rec.get('record_id'), 'field': fname,
                                  'reason': 'U+%04X' % ord(bad[0])})
                    break
    return fails


def mutate_char(s):
    """s with one letter changed (case kept)."""
    for i, ch in enumerate(s):
        if 'a' <= ch.lower() <= 'z':
            rep = 'q' if ch.lower() != 'q' else 'z'
            rep = rep.upper() if ch.isupper() else rep
            return s[:i] + rep + s[i + 1:]
    for i, ch in enumerate(s):
        if ch.isalnum():
            return s[:i] + ('x' if ch != 'x' else 'y') + s[i + 1:]
    return s + 'x'


def mutation_results(cdir, data):
    """For one abstract, one title and one author name: (field, record_id, failed?)."""
    base = oracle.check_corpus(cdir, data=data)
    bad = {(f['record_id'], f['field']) for f in base['failures']}
    out = []
    for fname in ('abstract', 'title', 'authors'):
        target = None
        for i, rec in enumerate(data['records']):
            f = (rec.get('fields') or {}).get(fname) or {}
            v = f.get('value')
            if not v or (rec['record_id'], fname) in bad:
                continue
            if fname == 'authors' and not (isinstance(v, list) and isinstance(v[0], dict) and v[0].get('family')):
                continue
            if fname != 'authors' and f.get('basis') == 'file':
                continue
            target = i
            break
        if target is None:
            out.append((fname, None, None))
            continue
        mutated = copy.deepcopy(data)
        f = mutated['records'][target]['fields'][fname]
        if fname == 'authors':
            f['value'][0]['family'] = mutate_char(f['value'][0]['family'])
        else:
            f['value'] = mutate_char(f['value'])
        rid = mutated['records'][target]['record_id']
        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td) / 'corpus.json'
            tp.write_text(json.dumps(mutated, ensure_ascii=False), encoding='utf-8')
            res = oracle.check_corpus(cdir, corpus_path=tp, ids=[rid])
        out.append((fname, rid, any(x['field'] == fname for x in res['failures'])))
    return out


def determinism_failures(cdir, records_input):
    """Re-run each source's parse on its raw file; the candidate must come out the same."""
    import sources as registry
    cdir = pathlib.Path(cdir)
    recs = {r['record_id']: r for r in records_input}
    fails, counts = [], {'compared': 0, 'no_raw': 0, 'unknown_source': 0}
    mods = {}
    for cp in sorted((cdir / 'candidates').glob('*/*.json')):
        rid, name = cp.parent.name, cp.stem
        try:
            cand = load_json(cp)
        except Exception as e:
            fails.append({'record_id': rid, 'source': name, 'reason': 'unreadable', 'error': type(e).__name__})
            continue
        src = cand.get('source') or name
        if src not in registry.REGISTRY:
            counts['unknown_source'] += 1
            continue
        raw = oracle.resolve_raw(cdir, cand.get('raw_path'))
        if raw is None:
            counts['no_raw'] += 1
            continue
        try:
            mod = mods.get(src) or registry.load(src)
            mods[src] = mod
            again = mod.parse(str(raw), recs.get(rid) or {'record_id': rid, 'file_fields': {}})
        except Exception as e:
            fails.append({'record_id': rid, 'source': src, 'reason': 'parse_error',
                          'error': '%s: %s' % (type(e).__name__, str(e)[:80])})
            continue
        counts['compared'] += 1
        a = json.loads(json.dumps(cand.get('fields') or {}, ensure_ascii=False))
        b = json.loads(json.dumps((again or {}).get('fields') or {}, ensure_ascii=False))
        if a != b:
            diff = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
            fails.append({'record_id': rid, 'source': src, 'reason': 'fields_differ', 'error': ','.join(diff)})
        elif cand.get('classification') != (again or {}).get('classification'):
            fails.append({'record_id': rid, 'source': src, 'reason': 'classification_differs'})
    return fails, counts


# =========================================================================== self-tests

class OracleSelfTest(unittest.TestCase):
    """The oracle on hand-written 7.2 cases and on C1's synthetic corpus."""

    def canon(self, raw, kind):
        return oracle.canonicalise(raw, kind)[0]

    def test_jats_alternatives_keep_mathml(self):
        raw = ('<jats:p>a <jats:inline-formula><jats:alternatives><jats:tex-math>$y_1$</jats:tex-math>'
               '<mml:math><mml:msub><mml:mi>y</mml:mi><mml:mn>1</mml:mn></mml:msub></mml:math>'
               '</jats:alternatives></jats:inline-formula> b</jats:p>')
        self.assertEqual(self.canon(raw, 'jats'), 'a y1 b')

    def test_jats_tex_math(self):
        raw = '<p>IEEE <inline-formula><tex-math notation="LaTeX">$\\sigma^2$</tex-math></inline-formula> x</p>'
        self.assertEqual(self.canon(raw, 'jats'), 'IEEE $\\sigma^2$ x')

    def test_jats_entities_decoded_once(self):
        self.assertEqual(self.canon('<jats:p>A &amp;amp; B &lt; C &nbsp;D</jats:p>', 'jats'), 'A &amp; B < C D')

    def test_jats_abstract_title_and_sections(self):
        raw = ('<jats:title>ABSTRACT</jats:title><jats:sec><jats:title>Aim</jats:title><jats:p>One.</jats:p>'
               '</jats:sec><jats:sec><jats:title>Findings:</jats:title><jats:p>Two.</jats:p></jats:sec>')
        self.assertEqual(self.canon(raw, 'jats'), 'Aim: One.\n\nFindings: Two.')

    def test_abstract_title_not_first_is_kept(self):
        raw = '<jats:p>Lead.</jats:p><jats:title>Abstract</jats:title><jats:p>Body.</jats:p>'
        self.assertEqual(self.canon(raw, 'jats'), 'Lead.\n\nAbstract: Body.')

    def test_inline_no_space(self):
        self.assertEqual(self.canon('CO<sub>2</sub> and <i>in</i>line <em>x</em>', 'html'), 'CO2 and inline x')
        self.assertEqual(self.canon('<jats:p>CO<jats:sub>2</jats:sub> <jats:italic>it</jats:italic></jats:p>',
                                    'jats'), 'CO2 it')

    def test_block_breaks(self):
        self.assertEqual(self.canon('<p>a</p><p>b<br>c</p><ul><li>d</li></ul><div>e</div>', 'html'),
                         'a\n\nb\n\nc\n\nd\n\ne')

    def test_double_escaped_html(self):
        self.assertEqual(self.canon('&lt;p&gt;Text with &lt;i&gt;it&lt;/i&gt;&lt;/p&gt;', 'html'), 'Text with it')
        self.assertEqual(self.canon('Plain <i>x</i> and <bold>y</bold>', 'text'), 'Plain x and <bold>y</bold>')

    def test_leading_label(self):
        self.assertEqual(self.canon('Abstract—Dash text.', 'text'), 'Dash text.')
        self.assertEqual(self.canon('  Abstract: Colon.', 'text'), 'Colon.')
        self.assertEqual(self.canon('Abstraction stays.', 'text'), 'Abstraction stays.')
        self.assertEqual(self.canon('<p>Abstract. Inside p.</p>', 'html'), 'Inside p.')

    def test_html_heading_titles(self):
        self.assertEqual(self.canon('<h4>Background</h4>One.<h4>Results</h4>Two.', 'html'),
                         'Background: One.\n\nResults: Two.')
        self.assertEqual(self.canon('<div><h6>Abstract</h6><p>Only.</p></div>', 'latexml'), 'Only.')

    def test_latexml_alttext(self):
        raw = '<p>Loss <math alttext="\\mathcal{L}=1" display="inline"><mi>L</mi></math> here</p>'
        self.assertEqual(self.canon(raw, 'latexml'), 'Loss \\mathcal{L}=1 here')
        self.assertEqual(self.canon(raw, 'html'), 'Loss L here')

    def test_script_style_dropped_in_html(self):
        self.assertEqual(self.canon('<p>a<script>var x=1;</script><style>p{}</style>b</p>', 'html'), 'ab')

    def test_text_kind_keeps_entities_and_quotes(self):
        s = 'He said “no” – a &amp; b é'
        self.assertEqual(self.canon(s, 'text'), s)

    def test_whitespace_collapse_keeps_paragraphs(self):
        self.assertEqual(self.canon('  a \t b\n c\n\n\n  d  ', 'text'), 'a b c\n\nd')

    def test_no_other_normalisation(self):
        s = 'ﬁne Ångström CAPS ‘q’'
        self.assertEqual(self.canon(s, 'html'), s)

    def test_malformed_jats_falls_back(self):
        self.assertEqual(self.canon('<jats:p>a & b <unclosed></jats:p>', 'jats'), 'a & b')

    def test_inverted_index(self):
        self.assertEqual(oracle.rebuild_inverted_index({'b': [1], 'a': [0, 2]}), 'a b a')
        for bad in ({'a': [0], 'b': [2]}, {'a': [0, 1], 'b': [1]}, {}, {'a': [-1]}, {'a': ['0']}):
            with self.assertRaises(oracle.OracleError):
                oracle.rebuild_inverted_index(bad)

    def test_json_path_forms(self):
        obj = {'a': [{'x': '', 'y': {'z': 'Z1'}}, {'x': 'X2'}], '@g': {'k-1': [5, 6]}}
        self.assertEqual(oracle.json_path(obj, '$.a[*].x|y.z')[0], ['Z1', 'X2'])
        self.assertEqual(oracle.json_path(obj, "$['@g'].k-1[1]")[0], [6])

    def test_oracle_imports_nothing_from_pipeline(self):
        src = (TESTS / 'oracle.py').read_text(encoding='utf-8')
        tree = ast.parse(src)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split('.')[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                mods.add((node.module or '').split('.')[0] if node.level == 0 else '.')
        non_std = sorted(m for m in mods if m not in sys.stdlib_module_names)
        self.assertEqual(non_std, [], 'oracle.py imports non-standard modules')
        self.assertNotIn('pipeline', src.replace('pipeline/', ''), 'oracle.py names the pipeline package')
        for name in ('textcanon', 'compare', 'httpraw', 'select_display', 'build_corpus', 'verify_check',
                     'sources'):
            self.assertIsNone(re.search(r'^\s*(from|import)\s+%s\b' % name, src, re.M), name)

    # -- on the C1 fixture ------------------------------------------------------

    def fixture(self):
        return load_json(C1 / 'corpus.json')

    def test_fixture_passes(self):
        res = oracle.check_corpus(C1)
        self.assertEqual(res['failed'], 0, slim(res['failures']))
        self.assertGreaterEqual(res['checked'], 35)

    def test_fixture_mutations_fail(self):
        res = mutation_results(C1, self.fixture())
        self.assertEqual([f for f, _, _ in res], ['abstract', 'title', 'authors'])
        for fname, rid, failed in res:
            self.assertIsNotNone(rid, fname)
            self.assertTrue(failed, 'mutation of %s in %s not detected' % (fname, rid))

    def test_every_fixture_field_mutation_fails(self):
        data = self.fixture()
        for i, rec in enumerate(data['records']):
            for fname in oracle.DISPLAY_FIELDS:
                v = rec['fields'][fname]['value']
                if v is None:
                    continue
                m = copy.deepcopy(data)
                f = m['records'][i]['fields'][fname]
                if fname == 'authors':
                    f['value'][-1]['family'] = mutate_char(f['value'][-1]['family'])
                elif fname == 'year':
                    f['value'] = (int(v) + 3) if isinstance(v, int) else str(int(v) + 3)
                else:
                    f['value'] = mutate_char(v[::-1])[::-1]     # change the last letter
                res = oracle.check_corpus(C1, data=m, ids=[rec['record_id']])
                self.assertTrue(any(x['field'] == fname for x in res['failures']),
                                '%s %s mutation passed' % (rec['record_id'], fname))

    def test_fixture_raw_tamper_fails(self):
        with tempfile.TemporaryDirectory() as td:
            dst = pathlib.Path(td) / 'c1'
            shutil.copytree(C1, dst)
            p = dst / 'raw' / 'C0002' / 'europepmc.json'
            p.write_bytes(p.read_bytes().replace(b'dashboards', b'dashboard5'))
            res = oracle.check_corpus(dst, ids=['C0002'])
            self.assertIn('raw_sha256_mismatch', {f['reason'] for f in res['failures']})

    def test_fixture_wrong_kind_detected(self):
        data = self.fixture()
        rec = next(r for r in data['records'] if r['record_id'] == 'C0001')
        rec['fields']['title']['value'] = 'Synthetic <i>fixture</i> title with CO<sub>2</sub> &amp; more'
        res = oracle.check_corpus(C1, data=data, ids=['C0001'])
        self.assertTrue(any(f['field'] == 'title' for f in res['failures']))

    def test_fixture_stale(self):
        data = self.fixture()
        self.assertEqual(stale_failures(C1, data), [])
        m = copy.deepcopy(data)
        rec = next(r for r in m['records'] if r['record_id'] == 'C0007')
        rec['fields']['venue']['status'] = 'VERIFIED_PUBLISHER'      # stale verdict shown as verified
        fails = stale_failures(C1, m)
        self.assertEqual([(f['record_id'], f['field'], f['reason']) for f in fails],
                         [('C0007', 'venue', 'stale_hash')])
        m = copy.deepcopy(data)
        rec = next(r for r in m['records'] if r['record_id'] == 'C0002')
        rec['fields']['abstract']['status'] = 'VERIFIED_INDEX'       # re-verify said VERSIONS_DIFFER
        self.assertEqual([(f['record_id'], f['reason']) for f in stale_failures(C1, m)],
                         [('C0002', 'verdict_not_verified')])

    def test_fixture_utf8(self):
        fails, counts = utf8_failures(C1)
        self.assertEqual(fails, [])
        self.assertEqual(counts['declared_other'], 1)
        self.assertGreaterEqual(counts['binary'], 1)
        with tempfile.TemporaryDirectory() as td:
            dst = pathlib.Path(td) / 'c1'
            shutil.copytree(C1, dst)
            (dst / 'raw' / 'C0001' / 'extra.txt').write_bytes(b'caf\xe9')
            fails, _ = utf8_failures(dst)
            self.assertEqual([f['file'] for f in fails], ['raw/C0001/extra.txt'])

    def test_fixture_mojibake(self):
        data = self.fixture()
        self.assertEqual(mojibake_failures(data), [])
        data['records'][0]['fields']['title']['value'] += ' Ã©'
        self.assertEqual(len(mojibake_failures(data)), 1)


# =========================================================================== corpus acceptance

class CorpusAcceptance(unittest.TestCase):
    """Spec 7.6 acceptance on SOTA_CORPUS_DIR (run by A1, I1 and I2)."""

    @classmethod
    def setUpClass(cls):
        cls.cdir = corpus_dir()
        cp = cls.cdir / 'corpus.json'
        if not cp.is_file():
            raise unittest.SkipTest('corpus.json does not exist yet in %s (built by A1)' % cls.cdir)
        cls.data = load_json(cp)
        ri = cls.cdir / 'records_input.json'
        if not ri.is_file():
            raise unittest.SkipTest('records_input.json missing in %s' % cls.cdir)
        cls.inputs = load_json(ri)
        cls.real = is_real(cls.cdir)

    def test_records_ids_and_groups(self):
        recs = self.data.get('records') or []
        self.assertEqual(len(recs), len(self.inputs))
        if self.real:
            self.assertEqual(len(recs), 120)
            counts = {g: sum(1 for r in recs if r.get('group') == g) for g in GROUPS}
            self.assertEqual(counts, REAL_COUNTS)
        got = {r.get('record_id'): r.get('group') for r in recs}
        want = {r['record_id']: r['group'] for r in self.inputs}
        self.assertEqual(len(got), len(recs), 'duplicate record ids')
        self.assertEqual(got, want)

    def test_display_order(self):
        recs = self.data.get('records') or []
        keys = [(GROUPS.index(r['group']), r['record_id']) for r in recs]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual([r.get('order') for r in recs], list(range(1, len(recs) + 1)))

    def test_file_abstract_has_display_abstract(self):
        want = {r['record_id'] for r in self.inputs
                if isinstance((r.get('file_fields') or {}).get('abstract'), str)
                and r['file_fields']['abstract'].strip()}
        missing = [r['record_id'] for r in self.data['records'] if r['record_id'] in want
                   and not (((r.get('fields') or {}).get('abstract') or {}).get('value') or '').strip()]
        self.assertEqual(missing, [])

    def test_fidelity_oracle(self):
        res = oracle.check_corpus(self.cdir, data=self.data)
        self.assertGreater(res['checked'], 0)
        self.assertEqual(res['failed'], 0, 'oracle: %d of %d fields fail: %s'
                         % (res['failed'], res['checked'], slim(res['failures'])))

    def test_mutation(self):
        for fname, rid, failed in mutation_results(self.cdir, self.data):
            self.assertIsNotNone(rid, 'no field %s passes the oracle, nothing to mutate' % fname)
            self.assertTrue(failed, 'oracle missed a one-character change in %s of %s' % (fname, rid))

    def test_determinism(self):
        if not (self.cdir / 'candidates').is_dir():
            self.skipTest('no candidates/ in %s' % self.cdir)
        fails, counts = determinism_failures(self.cdir, self.inputs)
        self.assertGreater(counts['compared'], 0)
        self.assertEqual(fails, [], 'parse is not deterministic (%d): %s' % (len(fails), slim(fails)))

    def test_no_verified_field_is_stale(self):
        if not (self.cdir / 'verify').is_dir():
            self.skipTest('no verify/ in %s' % self.cdir)
        fails = stale_failures(self.cdir, self.data)
        self.assertEqual(fails, [], 'shown as verified without a current verdict (%d): %s'
                         % (len(fails), slim(fails)))

    def test_utf8(self):
        fails, counts = utf8_failures(self.cdir)
        self.assertGreater(counts['checked'] + 1, 0)
        self.assertEqual(fails, [], 'not strict UTF-8 (%d): %s' % (len(fails), json.dumps(fails[:25])))

    def test_no_mojibake_in_display_text(self):
        fails = mojibake_failures(self.data)
        self.assertEqual(fails, [], slim(fails))


if __name__ == '__main__':
    unittest.main()
