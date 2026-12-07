"""R1 and R3 checks (spec 7.6, test_r1.py). Owner: C1.

1. Agent-written text in corpus/verify/**, corpus.json, VERIFICATION_REPORT.md and
   notes/*.md has no match of
   /\\b(include|exclude|unsure|relevan\\w*|in scope|out of scope|E[1-6])\\b/i.
   The E[1-6] part does not apply to notes/FIX-*.md and notes/B4.md on a line that
   names a test case. Publication text in corpus.json (field values, file fields,
   captions, diff spans, the venue fact) and URLs are not agent-written and are skipped.
2. No AI-column value of either input file (Screening_Myroslav H-J, Myroslav H-L,
   rows 3-62) appears in corpus/, app/, state/ or the /api/records payload. The test
   reads the values itself and never prints them: messages give file names and counts.
   Only values of at least MIN_LEN characters are searched (short categorical values
   such as a decision word or a code also occur in the app's own code).

Environment: SOTA_CORPUS_DIR [corpus/], SOTA_STATE_DIR [state/], SOTA_DOCS_DIR [../docs/],
SOTA_NOTES_DIR [notes/]. The payload check starts app/server.py on a port from 8800 up
with temporary state and output folders, and stops it.
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parent
R1_RE = re.compile(r'\b(include|exclude|unsure|relevan\w*|in scope|out of scope|E[1-6])\b', re.I)
CODE_RE = re.compile(r'^E[1-6]$', re.I)
TEST_CASE_RE = re.compile(r'test', re.I)
MIN_LEN = 20
BINARY_EXT = {'.pdf', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bin', '.zip', '.gz', '.ico', '.pyc',
              '.xlsx', '.lock', '.woff', '.woff2', '.ttf'}
AI_COLUMNS = (('Screening_Myroslav.xlsx', 'Screening_Myroslav', 8, 10),   # H-J
              ('SpotCheck_Exclusions.xlsx', 'Myroslav', 8, 12))            # H-L
SKIP_KEYS = {'value', 'file_fields', 'caption', 'spans'}


def env_dir(name, default):
    d = os.environ.get(name)
    if not d:
        return (ROOT / default).resolve()
    p = pathlib.Path(d)
    return p if p.is_absolute() else (ROOT / p).resolve()


def corpus_dir():
    return env_dir('SOTA_CORPUS_DIR', 'corpus')


def norm(s):
    return ' '.join(s.split())


# =========================================================================== R1 words

def r1_matches(text, allow_codes_on_test_lines=False):
    """[(line number, matched word)] of R1_RE in text."""
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        for m in R1_RE.finditer(line):
            if allow_codes_on_test_lines and CODE_RE.match(m.group(1)) and TEST_CASE_RE.search(line):
                continue
            out.append((i, m.group(1)))
    return out


def json_strings(obj, path=(), skip=None):
    """(path, string) for every string (and key) in obj, minus paths skip(path, key) rejects."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if skip and skip(path, k):
                continue
            yield path + (k,), str(k)
            yield from json_strings(v, path + (k,), skip)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from json_strings(v, path + (i,), skip)
    elif isinstance(obj, str):
        yield path, obj


def corpus_skip(path, key):
    """Publication text and URLs in corpus.json are not agent-written."""
    k = str(key)
    if k in SKIP_KEYS or k.endswith('url') or k.endswith('_url'):
        return True
    if path and path[-1] == 'facts' and k == 'venue':
        return True
    if path and path[-1] == 'links':
        return True
    return False


def verify_files(cdir):
    vdir = pathlib.Path(cdir) / 'verify'
    if not vdir.is_dir():
        return []
    out = []
    for p in sorted(vdir.rglob('*')):
        rel = p.relative_to(vdir).parts
        if not p.is_file() or (len(rel) >= 2 and rel[1] == 'raw') or p.suffix.lower() in BINARY_EXT:
            continue
        out.append(p)
    return out


def r1_hits_in_file(p, base, skip=None, allow_codes=False):
    rel = p.relative_to(base).as_posix() if base in p.parents else p.name
    text = p.read_text(encoding='utf-8', errors='replace')
    hits = []
    if p.suffix.lower() == '.json':
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if data is not None:
            for path, s in json_strings(data, skip=skip):
                for _, w in r1_matches(s):
                    hits.append((rel, '/'.join(map(str, path)), w))
            return hits
    for ln, w in r1_matches(text, allow_codes):
        hits.append((rel, 'line %d' % ln, w))
    return hits


# =========================================================================== AI columns (R3)

def ai_values(docs_dir):
    """Normalised AI-column strings of both input files (at least MIN_LEN characters).

    Read-only; never printed. Returns (set of values, {file: cells read})."""
    import openpyxl
    vals, counts = set(), {}
    for fname, sheet, c0, c1 in AI_COLUMNS:
        path = pathlib.Path(docs_dir) / fname
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb[sheet]
            n = 0
            for row in ws.iter_rows(min_row=3, max_row=62, min_col=c0, max_col=c1, values_only=True):
                for v in row:
                    if isinstance(v, str) and v.strip():
                        n += 1
                        s = norm(v)
                        if len(s) >= MIN_LEN:
                            vals.add(s)
            counts[fname] = n
        finally:
            wb.close()
    return vals, counts


def file_text(p):
    """Whitespace-normalised searchable text of a file (JSON: all strings, unescaped)."""
    raw = p.read_bytes()
    text = raw.decode('utf-8', errors='ignore')
    parts = [text]
    if p.suffix.lower() in ('.json', '.jsonl'):
        lines = text.splitlines() if p.suffix.lower() == '.jsonl' else [text]
        for ln in lines:
            try:
                data = json.loads(ln)
            except (json.JSONDecodeError, ValueError):
                continue
            parts.extend(s for _, s in json_strings(data))
    return norm('\n'.join(parts))


def leak_hits(values, roots):
    """{relative file: number of AI values found} over text files under roots."""
    hits = {}
    for root in roots:
        root = pathlib.Path(root)
        if not root.exists():
            continue
        files = [root] if root.is_file() else sorted(q for q in root.rglob('*') if q.is_file())
        for p in files:
            if p.suffix.lower() in BINARY_EXT or '__pycache__' in p.parts:
                continue
            t = file_text(p)
            n = sum(1 for v in values if v in t)
            if n:
                hits[p.as_posix()] = n
    return hits


def text_hits(values, text):
    t = norm(text)
    return sum(1 for v in values if v in t)


# =========================================================================== server

def free_port(start=8800, end=8899):
    for port in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', port))
                return port
            except OSError:
                continue
    raise RuntimeError('no free port in 8800-8899')


def fetch_records_payload(corpus, timeout=40):
    """Start app/server.py on the corpus with temporary state/output; return the
    /api/records body as text. The server is always stopped."""
    with tempfile.TemporaryDirectory() as td:
        state, out = pathlib.Path(td) / 'state', pathlib.Path(td) / 'output'
        state.mkdir()
        out.mkdir()
        port = free_port()
        env = dict(os.environ, SOTA_CORPUS_DIR=str(corpus), SOTA_STATE_DIR=str(state),
                   SOTA_OUTPUT_DIR=str(out), SOTA_PORT=str(port), SOTA_NO_BROWSER='1', PYTHONUTF8='1')
        proc = subprocess.Popen([sys.executable, '-X', 'utf8', '-I', str(ROOT / 'app' / 'server.py')],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline = time.time() + timeout
            last = None
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError('server exited with code %s' % proc.returncode)
                sj = state / 'server.json'
                p = port
                if sj.is_file():
                    try:
                        p = json.loads(sj.read_text(encoding='utf-8')).get('port') or port
                    except (json.JSONDecodeError, OSError):
                        pass
                try:
                    with opener.open('http://127.0.0.1:%d/api/records' % p, timeout=10) as r:
                        if r.status == 200:
                            return r.read().decode('utf-8')
                except Exception as e:      # not up yet
                    last = e
                time.sleep(0.3)
            raise RuntimeError('no answer from /api/records: %s' % type(last).__name__)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


# =========================================================================== tests

class R1SelfTest(unittest.TestCase):
    """The scanners on synthetic input (no real data)."""

    def test_pattern(self):
        self.assertEqual([w for _, w in r1_matches('a Relevance b; Unsure. e4 E7 E10 included')],
                         ['Relevance', 'Unsure', 'e4'])
        self.assertEqual(r1_matches('is IN SCOPE or out of scope'), [(1, 'IN SCOPE'), (1, 'out of scope')])
        self.assertEqual(r1_matches('test_post_code: E2 -> 400', True), [])
        self.assertEqual([w for _, w in r1_matches('test: exclude E2', True)], ['exclude'])
        self.assertEqual([w for _, w in r1_matches('a note on E2', True)], ['E2'])

    def test_corpus_skip(self):
        data = {'records': [{'file_fields': {'title': 'unsure'}, 'fields': {'title': {
            'value': 'exclude', 'url': 'https://x/E1', 'status': 'OK', 'verifier': 'relevant-agent'}},
            'figure': {'caption': 'include'}, 'file_comparison': {'spans': [{'web': 'E2'}]},
            'facts': {'venue': 'In Scope Journal', 'type': 'E3'}, 'links': {'doi_url': 'E4'}}]}
        found = sorted(w for _, s in json_strings(data, skip=corpus_skip) for _, w in r1_matches(s))
        self.assertEqual(found, ['E3', 'relevant'])

    def test_leak_scan(self):
        vals = {norm('Synthetic   marker sentence for the leak scanner')}
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / 'clean.txt').write_text('nothing here', encoding='utf-8')
            (d / 'a.json').write_text(json.dumps({'k': 'Synthetic marker\nsentence for the leak scanner'}),
                                      encoding='utf-8')
            (d / 'b.json').write_text(json.dumps({'k': 'Synthetic marker sentence for the leak scanner é'},
                                                 ensure_ascii=True), encoding='utf-8')
            (d / 'c.pdf').write_bytes(b'Synthetic marker sentence for the leak scanner')
            hits = leak_hits(vals, [d])
            self.assertEqual(sorted(pathlib.Path(k).name for k in hits), ['a.json', 'b.json'])
        self.assertEqual(text_hits(vals, '{"x": "Synthetic marker sentence for the leak scanner"}'), 1)

    def test_fixture_verify_and_report_clean(self):
        c1 = TESTS / 'fixtures' / 'c1'
        hits = [h for p in verify_files(c1) for h in r1_hits_in_file(p, c1)]
        hits += r1_hits_in_file(c1 / 'VERIFICATION_REPORT.md', c1)
        with open(c1 / 'corpus.json', encoding='utf-8') as f:
            data = json.load(f)
        hits += [w for _, s in json_strings(data, skip=corpus_skip) for _, w in r1_matches(s)]
        self.assertEqual(hits, [])


class R1Words(unittest.TestCase):
    """No screening words in agent-written text (spec 7.6)."""

    def test_verify_files(self):
        cdir = corpus_dir()
        files = verify_files(cdir)
        if not files:
            self.skipTest('no verify files yet in %s' % cdir)
        hits = [h for p in files for h in r1_hits_in_file(p, cdir)]
        self.assertEqual(hits, [], 'R1 words in verify/ (%d): %s' % (len(hits), hits[:30]))

    def test_corpus_json(self):
        cp = corpus_dir() / 'corpus.json'
        if not cp.is_file():
            self.skipTest('corpus.json does not exist yet in %s (built by A1)' % cp.parent)
        with open(cp, encoding='utf-8') as f:
            data = json.load(f)
        hits = [('/'.join(map(str, path)), w) for path, s in json_strings(data, skip=corpus_skip)
                for _, w in r1_matches(s)]
        self.assertEqual(hits, [], 'R1 words in agent-written corpus.json fields (%d): %s' % (len(hits), hits[:30]))

    def test_verification_report(self):
        p = corpus_dir() / 'VERIFICATION_REPORT.md'
        if not p.is_file():
            self.skipTest('VERIFICATION_REPORT.md does not exist yet (built by A1)')
        hits = r1_hits_in_file(p, p.parent)
        self.assertEqual(hits, [], 'R1 words in VERIFICATION_REPORT.md: %s' % hits[:30])

    def test_notes(self):
        ndir = env_dir('SOTA_NOTES_DIR', 'notes')
        files = sorted(ndir.glob('*.md')) if ndir.is_dir() else []
        if not files:
            self.skipTest('no notes/*.md yet')
        hits = []
        for p in files:
            allow = p.name.startswith('FIX-') or p.name == 'B4.md'
            hits += r1_hits_in_file(p, ndir, allow_codes=allow)
        self.assertEqual(hits, [], 'R1 words in notes (%d): %s' % (len(hits), hits[:30]))


class R3AiColumns(unittest.TestCase):
    """No AI-column value in corpus/, app/, state/ or /api/records (values never printed)."""

    @classmethod
    def setUpClass(cls):
        docs = env_dir('SOTA_DOCS_DIR', '../docs')
        if not all((docs / f).is_file() for f, *_ in AI_COLUMNS):
            raise unittest.SkipTest('input xlsx files not found in %s' % docs)
        try:
            cls.values, cls.counts = ai_values(docs)
        except ImportError:
            raise unittest.SkipTest('openpyxl not installed (run with the .venv python)')

    def test_values_were_read(self):
        self.assertGreater(sum(self.counts.values()), 0, 'no AI-column cells read')
        self.assertGreater(len(self.values), 0, 'no AI-column value long enough to search')

    def test_no_values_in_files(self):
        roots = [corpus_dir(), ROOT / 'app', env_dir('SOTA_STATE_DIR', 'state')]
        hits = leak_hits(self.values, roots)
        self.assertEqual(hits, {}, 'AI-column values found (file: count): %s' % hits)

    def test_no_values_in_api_records(self):
        cdir = corpus_dir()
        if not (cdir / 'corpus.json').is_file():
            self.skipTest('corpus.json does not exist yet in %s (built by A1)' % cdir)
        if not (ROOT / 'app' / 'server.py').is_file():
            self.skipTest('app/server.py does not exist yet')
        body = fetch_records_payload(cdir)
        n = text_hits(self.values, body)
        try:
            data = json.loads(body)
            n = max(n, text_hits(self.values, '\n'.join(s for _, s in json_strings(data))))
            self.assertIn('records', data)
        except json.JSONDecodeError:
            self.fail('/api/records did not return JSON')
        self.assertEqual(n, 0, '/api/records payload holds %d AI-column values' % n)


if __name__ == '__main__':
    unittest.main()
