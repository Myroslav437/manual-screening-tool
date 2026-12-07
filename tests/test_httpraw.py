"""Tests for pipeline/ratelimit.py, pipeline/httpraw.py and pipeline/sources/__init__.py (F3).

A local ThreadingHTTPServer (port 8800 or the next free one) simulates the
responses of spec 7.1. No real site is contacted.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

import ratelimit
import httpraw
import sources

PIPELINE = pathlib.Path(__file__).resolve().parent.parent / 'pipeline'


class _State:
    lock = threading.Lock()
    hits = {}
    flaky = {}

    @classmethod
    def hit(cls, path):
        with cls.lock:
            cls.hits[path] = cls.hits.get(path, 0) + 1
            return cls.hits[path]


def _html(title, extra_head=''):
    return (f'<!DOCTYPE html><html><head><title>{title}</title>{extra_head}</head>'
            f'<body><p>page</p></body></html>').encode('utf-8')


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *a):
        pass

    def _send(self, status, body=b'', ctype='text/html; charset=utf-8', headers=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        path = self.path.split('?')[0]
        _State.hit(path)
        n = int(self.headers.get('Content-Length') or 0)
        data = self.rfile.read(n)
        body = json.dumps({'sha256': hashlib.sha256(data).hexdigest(),
                           'content_type': self.headers.get('Content-Type')}).encode()
        self._send(200, body, 'application/json')

    def do_GET(self):
        path = self.path.split('?')[0]
        n = _State.hit(path)
        if path == '/ok':
            self._send(200, b'{"ok": true}', 'application/json')
        elif path == '/waf':
            self._send(202, b'', 'text/html', {'x-amzn-waf-action': 'challenge'})
        elif path == '/cf':
            self._send(403, _html('Attention Required'), headers={'cf-mitigated': 'challenge'})
        elif path == '/cf503':
            self._send(503, _html('Wait'), headers={'cf-mitigated': 'challenge'})
        elif path == '/jam':
            self._send(200, _html('Just a moment...'))
        elif path == '/refresh':
            self._send(200, _html('Redirecting', '<meta HTTP-EQUIV="REFRESH" '
                                  'content="2; url=\'/ok?from=refresh&amp;x=1\'">'))
        elif path == '/refresh-blocked':
            self._send(200, _html('Redirecting', '<meta http-equiv="refresh" content="0;URL=/cf">'))
        elif path == '/refresh-twice':
            self._send(200, _html('Redirecting', '<meta http-equiv="refresh" content="0; url=/refresh">'))
        elif path == '/flaky':
            if n == 1:
                self._send(429, b'slow down', 'text/plain')
            else:
                self._send(200, b'{"ok": "after 429"}', 'application/json')
        elif path == '/always503':
            self._send(503, b'busy', 'text/plain')
        elif path == '/slow':
            time.sleep(1.5)
            try:
                self._send(200, b'late', 'text/plain')
            except Exception:
                pass
        elif path == '/redir':
            self._send(302, b'', headers={'Location': '/redir2', 'Set-Cookie': 'sid=abc; Path=/'})
        elif path == '/redir2':
            self._send(301, b'', headers={'Location': '/echo'})
        elif path == '/echo':
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            self._send(200, json.dumps(hdrs).encode(), 'application/json')
        elif path == '/notfound':
            self._send(404, b'no', 'text/plain')
        elif path == '/gone':
            self._send(410, b'gone', 'text/plain')
        elif path == '/err':
            self._send(500, b'oops', 'text/plain')
        elif path == '/plain403':
            self._send(403, b'forbidden', 'text/plain')
        elif path == '/empty':
            self._send(200, b'', 'text/html')
        elif path == '/pdf':
            self._send(200, b'%PDF-1.4\n%fake\n', 'application/pdf')
        elif path == '/xml':
            self._send(200, b'<?xml version="1.0"?><feed/>', 'application/atom+xml; charset=utf-8')
        elif path == '/changes':
            self._send(200, json.dumps({'n': n}).encode(), 'application/json')
        else:
            self._send(404, b'unknown', 'text/plain')


def _start_server():
    for port in range(8800, 8900):
        try:
            srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), Handler)
        except OSError:
            continue
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, port
    raise RuntimeError('no free port in 8800-8899')


class HttpRawTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.port = _start_server()
        cls.base = f'http://127.0.0.1:{cls.port}'
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix='f3_httpraw_'))
        cls._saved = (ratelimit.LOCKDIR, dict(ratelimit.GAPS), httpraw._sleep, httpraw.TIMEOUT)
        ratelimit.LOCKDIR = cls.tmp / 'locks'
        ratelimit.GAPS['127.0.0.1'] = 0.0
        cls.waits = []
        httpraw._sleep = lambda s: cls.waits.append(s)
        httpraw.TIMEOUT = 0.5

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        ratelimit.LOCKDIR, gaps, httpraw._sleep, httpraw.TIMEOUT = cls._saved
        ratelimit.GAPS.clear()
        ratelimit.GAPS.update(gaps)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.waits.clear()
        with _State.lock:
            _State.hits.clear()
        self.dest = self.tmp / f'raw_{self._testMethodName}'

    def get(self, path, source='src', **kw):
        return httpraw.get(self.base + path, record_id='T0001', source=source,
                           dest_dir=self.dest, **kw)

    def hits(self, path):
        return _State.hits.get(path, 0)

    # ---- classification -------------------------------------------------
    def test_ok_and_sidecar(self):
        r = self.get('/ok')
        m = r['meta']
        self.assertEqual(m['classification'], 'OK')
        self.assertEqual(m['http_status'], 200)
        p = pathlib.Path(r['path'])
        self.assertEqual(p.name, 'src.json')
        self.assertEqual(p.parent, self.dest)
        side = json.loads((self.dest / 'src.json.meta.json').read_text(encoding='utf-8'))
        for k in ('url', 'final_url', 'http_status', 'headers', 'fetched_at', 'sha256', 'classification'):
            self.assertIn(k, side)
        self.assertEqual(set(side['headers']), {'content-type', 'x-amzn-waf-action',
                                                 'cf-mitigated', 'retry-after'})
        self.assertEqual(side['sha256'], hashlib.sha256(p.read_bytes()).hexdigest())
        self.assertEqual(side['url'], self.base + '/ok')
        self.assertTrue(side['fetched_at'].endswith('Z'))
        self.assertIn(side['classification'], httpraw.CLASSES)

    def test_waf_202_blocked_not_retried(self):
        r = self.get('/waf')
        self.assertEqual(r['meta']['classification'], 'BLOCKED')
        self.assertEqual(r['meta']['http_status'], 202)
        self.assertEqual(r['meta']['headers']['x-amzn-waf-action'], 'challenge')
        self.assertEqual(self.hits('/waf'), 1)
        self.assertEqual(self.waits, [])
        self.assertTrue(pathlib.Path(r['path']).is_file())

    def test_cf_403_blocked(self):
        r = self.get('/cf')
        self.assertEqual(r['meta']['classification'], 'BLOCKED')
        self.assertEqual(r['meta']['headers']['cf-mitigated'], 'challenge')
        self.assertEqual(self.hits('/cf'), 1)
        self.assertEqual(pathlib.Path(r['path']).suffix, '.html')

    def test_cf_503_blocked_without_backoff(self):
        r = self.get('/cf503')
        self.assertEqual(r['meta']['classification'], 'BLOCKED')
        self.assertEqual(self.hits('/cf503'), 1)
        self.assertEqual(self.waits, [])

    def test_just_a_moment_page_blocked_despite_200(self):
        r = self.get('/jam')
        self.assertEqual(r['meta']['http_status'], 200)
        self.assertEqual(r['meta']['classification'], 'BLOCKED')

    def test_meta_refresh_followed_once(self):
        r = self.get('/refresh')
        m = r['meta']
        self.assertEqual(m['classification'], 'OK')
        self.assertEqual(m['final_url'], self.base + '/ok?from=refresh&x=1')
        self.assertEqual(m['meta_refresh'], self.base + '/ok?from=refresh&x=1')
        self.assertEqual(self.hits('/ok'), 1)
        self.assertEqual(pathlib.Path(r['path']).read_bytes(), b'{"ok": true}')

    def test_meta_refresh_to_challenge_is_blocked(self):
        r = self.get('/refresh-blocked')
        self.assertEqual(r['meta']['classification'], 'BLOCKED')
        self.assertEqual(r['meta']['final_url'], self.base + '/cf')

    def test_meta_refresh_not_followed_twice(self):
        r = self.get('/refresh-twice')
        self.assertEqual(r['meta']['final_url'], self.base + '/refresh')
        self.assertEqual(self.hits('/refresh'), 1)
        self.assertEqual(self.hits('/ok'), 0)

    def test_429_then_200(self):
        r = self.get('/flaky')
        self.assertEqual(r['meta']['classification'], 'OK')
        self.assertEqual(self.hits('/flaky'), 2)
        self.assertEqual(self.waits, [5])
        self.assertEqual(pathlib.Path(r['path']).read_bytes(), b'{"ok": "after 429"}')

    def test_503_backoff_then_unreachable(self):
        r = self.get('/always503')
        self.assertEqual(r['meta']['classification'], 'UNREACHABLE')
        self.assertEqual(self.hits('/always503'), 6)
        self.assertEqual(self.waits, [5, 10, 20, 40, 60])

    def test_timeout_unreachable(self):
        r = self.get('/slow')
        self.assertEqual(r['meta']['classification'], 'UNREACHABLE')
        self.assertIsNone(r['meta']['http_status'])
        self.assertTrue(r['meta']['error'])
        self.assertEqual(self.waits, [httpraw.NET_WAIT] * httpraw.NET_RETRIES)
        self.assertTrue(pathlib.Path(r['path']).is_file())

    def test_unreachable_host(self):
        r = httpraw.get('http://127.0.0.1:1/x', record_id='T0001', source='src', dest_dir=self.dest)
        self.assertEqual(r['meta']['classification'], 'UNREACHABLE')

    def test_not_found_and_errors(self):
        self.assertEqual(self.get('/notfound')['meta']['classification'], 'NOT_FOUND')
        self.assertEqual(self.get('/gone')['meta']['classification'], 'NOT_FOUND')
        self.assertEqual(self.get('/err')['meta']['classification'], 'ERROR')
        self.assertEqual(self.get('/plain403')['meta']['classification'], 'ERROR')
        self.assertEqual(self.get('/empty')['meta']['classification'], 'ERROR')

    def test_redirects_identity_and_no_cookies(self):
        r = self.get('/redir')
        m = r['meta']
        self.assertEqual(m['classification'], 'OK')
        self.assertEqual(m['final_url'], self.base + '/echo')
        self.assertEqual([h['url'] for h in m['redirect_chain']],
                         [self.base + '/redir', self.base + '/redir2', self.base + '/echo'])
        sent = json.loads(pathlib.Path(r['path']).read_text(encoding='utf-8'))
        self.assertEqual(sent['user-agent'], 'dva-sota-screening/1.0')
        self.assertNotIn('cookie', sent)
        self.assertNotIn('referer', sent)
        self.assertNotIn('authorization', sent)
        self.assertNotIn('from', sent)

    def test_accept_header(self):
        r = self.get('/echo', accept='application/json')
        self.assertEqual(json.loads(pathlib.Path(r['path']).read_text(encoding='utf-8'))['accept'],
                         'application/json')

    def test_scopus_refused_without_request(self):
        def boom(*a, **k):
            raise AssertionError('no request may be sent')
        saved = httpraw._request
        httpraw._request = boom
        try:
            r = httpraw.get('https://www.scopus.com/record/display.uri?eid=1', record_id='T0001',
                            source='src', dest_dir=self.dest)
        finally:
            httpraw._request = saved
        self.assertEqual(r['meta']['classification'], 'ERROR')
        self.assertIn('forbidden', r['meta']['error'])

    # ---- cache ------------------------------------------------------------
    def test_cache_hit_vs_no_cache(self):
        r1 = self.get('/changes')
        self.assertFalse(r1['meta']['from_cache'])
        self.assertEqual(self.hits('/changes'), 1)
        r2 = self.get('/changes')
        self.assertTrue(r2['meta']['from_cache'])
        self.assertEqual(r2['path'], r1['path'])
        self.assertEqual(self.hits('/changes'), 1)
        r3 = self.get('/changes', use_cache=False)
        self.assertFalse(r3['meta']['from_cache'])
        self.assertEqual(self.hits('/changes'), 2)
        self.assertEqual(r3['path'], r1['path'])
        self.assertEqual(json.loads(pathlib.Path(r3['path']).read_text(encoding='utf-8')), {'n': 2})
        side = json.loads(pathlib.Path(r3['path'] + '.meta.json').read_text(encoding='utf-8'))
        self.assertNotIn('from_cache', side)
        self.assertEqual(side['sha256'], hashlib.sha256(pathlib.Path(r3['path']).read_bytes()).hexdigest())

    def test_numbering_per_request(self):
        a = self.get('/ok')
        b = self.get('/pdf')
        c = self.get('/xml')
        d = self.get('/ok', source='other')
        self.assertEqual(pathlib.Path(a['path']).name, 'src.json')
        self.assertEqual(pathlib.Path(b['path']).name, 'src_2.pdf')
        self.assertEqual(pathlib.Path(c['path']).name, 'src_3.xml')
        self.assertEqual(pathlib.Path(d['path']).name, 'other.json')
        self.assertTrue(self.get('/pdf')['meta']['from_cache'])

    def test_unreachable_not_cached(self):
        self.get('/always503')
        self.get('/always503')
        self.assertEqual(self.hits('/always503'), 12)
        self.assertEqual(len(list(self.dest.glob('src*.meta.json'))), 1)

    def test_tampered_cache_refetched(self):
        r = self.get('/ok')
        pathlib.Path(r['path']).write_bytes(b'changed')
        r2 = self.get('/ok')
        self.assertFalse(r2['meta']['from_cache'])
        self.assertEqual(self.hits('/ok'), 2)

    def test_post_body_is_part_of_cache_key(self):
        a = self.get('/post', data=b'{"ids": [1]}', content_type='application/json')
        b = self.get('/post', data=b'{"ids": [2]}', content_type='application/json')
        c = self.get('/post', data=b'{"ids": [1]}', content_type='application/json')
        self.assertEqual(a['meta']['method'], 'POST')
        self.assertNotEqual(a['path'], b['path'])
        self.assertTrue(c['meta']['from_cache'])
        self.assertEqual(self.hits('/post'), 2)
        got = json.loads(pathlib.Path(a['path']).read_text(encoding='utf-8'))
        self.assertEqual(got['sha256'], hashlib.sha256(b'{"ids": [1]}').hexdigest())
        self.assertEqual(got['content_type'], 'application/json')

    def test_bad_arguments(self):
        with self.assertRaises(ValueError):
            httpraw.get('ftp://x/y', record_id='T0001', source='src', dest_dir=self.dest)
        with self.assertRaises(ValueError):
            httpraw.get(self.base + '/ok', record_id='T0001', source='../x', dest_dir=self.dest)
        with self.assertRaises(ValueError):
            httpraw.get(self.base + '/ok', record_id='a/b', source='src', dest_dir=self.dest)

    def test_relpath(self):
        p = httpraw.ROOT / 'corpus' / 'raw' / 'R0001' / 'crossref.json'
        self.assertEqual(httpraw.relpath(p), 'corpus/raw/R0001/crossref.json')


class RateLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='f3_rl_'))
        self._saved = (ratelimit.LOCKDIR, dict(ratelimit.GAPS))
        ratelimit.LOCKDIR = self.tmp

    def tearDown(self):
        ratelimit.LOCKDIR = self._saved[0]
        ratelimit.GAPS.clear()
        ratelimit.GAPS.update(self._saved[1])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gap_table(self):
        g = ratelimit.gap_for
        self.assertEqual(g('arxiv.org'), 3.0)
        self.assertEqual(g('export.arxiv.org'), 3.0)
        self.assertEqual(g('api.semanticscholar.org'), 1.1)
        self.assertEqual(g('api.openalex.org'), 0.2)
        self.assertEqual(g('api.crossref.org'), 0.2)
        self.assertEqual(g('www.ebi.ac.uk'), 0.2)
        self.assertEqual(g('doi.org'), 2.0)
        self.assertEqual(g('ieeexplore.ieee.org'), 2.0)
        self.assertEqual(g('link.springer.com'), 2.0)
        self.assertEqual(g('API.Crossref.org:443'), 0.2)

    def test_gap_in_process(self):
        ratelimit.GAPS['gap.test'] = 0.3
        starts = []
        for _ in range(3):
            with ratelimit.slot('gap.test'):
                starts.append(time.time())
        self.assertGreaterEqual(starts[1] - starts[0], 0.29)
        self.assertGreaterEqual(starts[2] - starts[1], 0.29)

    def test_threads_are_serialised(self):
        ratelimit.GAPS['thr.test'] = 0.15
        starts = []
        lk = threading.Lock()

        def work():
            with ratelimit.slot('thr.test'):
                with lk:
                    starts.append(time.time())
        ts = [threading.Thread(target=work) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        starts.sort()
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, 0.14)

    def test_gap_across_processes(self):
        code = (
            'import sys, time; sys.path.insert(0, sys.argv[1]); import ratelimit\n'
            'ratelimit.GAPS["xproc.test"] = 0.4\n'
            'for _ in range(2):\n'
            '    with ratelimit.slot("xproc.test"):\n'
            '        print(repr(time.time()), flush=True)\n')
        env = dict(os.environ, SOTA_RATELIMIT_DIR=str(self.tmp))
        procs = [subprocess.Popen([sys.executable, '-X', 'utf8', '-I', '-c', code, str(PIPELINE)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                 for _ in range(2)]
        starts = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err.decode('utf-8', 'replace'))
            starts += [float(x) for x in out.decode().split()]
        starts.sort()
        self.assertEqual(len(starts), 4)
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, 0.39)

    def test_lock_held_during_request(self):
        ratelimit.GAPS['hold.test'] = 0.0
        events = []

        def first():
            with ratelimit.slot('hold.test'):
                events.append(('a_in', time.time()))
                time.sleep(0.3)
                events.append(('a_out', time.time()))

        t = threading.Thread(target=first)
        t.start()
        time.sleep(0.05)
        with ratelimit.slot('hold.test'):
            events.append(('b_in', time.time()))
        t.join()
        d = dict(events)
        self.assertGreaterEqual(d['b_in'], d['a_out'])


class RegistryTest(unittest.TestCase):
    def test_names_and_owners(self):
        expected = {'crossref': 'S1', 'datacite': 'S1', 'europepmc': 'S2', 'openalex': 'S3',
                    'semanticscholar': 'S4', 'arxiv': 'S5', 'zenodo': 'S5',
                    'publisher': 'S6', 'repository': 'S6', 'extra': 'S6'}
        self.assertEqual({n: sources.owner(n) for n in sources.NAMES}, expected)
        for n in sources.NAMES:
            self.assertEqual(sources.REGISTRY[n]['module'], f'sources.{n}')
            self.assertTrue(sources.hosts(n))

    def _sub(self, seq, names):
        return [n for n in seq if n in names]

    def test_abstract_order_spec(self):
        spec = ['publisher', 'crossref', 'datacite', 'arxiv', 'europepmc', 'openalex', 'semanticscholar']
        self.assertEqual(self._sub(sources.order('abstract', arxiv_only=True), spec), spec)
        not_only = [n for n in spec if n != 'arxiv']
        self.assertEqual(self._sub(sources.order('abstract'), spec), not_only)
        self.assertIsNone(sources.rank('arxiv', 'abstract'))
        self.assertEqual(self._sub(sources.ABSTRACT_ORDER, spec), spec)

    def test_title_order_spec(self):
        spec = ['publisher', 'europepmc', 'datacite', 'arxiv', 'semanticscholar', 'openalex', 'crossref']
        self.assertEqual(self._sub(sources.order('title'), spec), spec)
        self.assertEqual(self._sub(sources.TITLE_ORDER, spec), spec)

    def test_other_fields_follow_abstract_order(self):
        for only in (False, True):
            self.assertEqual(sources.order('year', only), sources.order('abstract', only))

    def test_basis(self):
        b = sources.basis_for
        for n in ('publisher', 'crossref', 'datacite'):
            self.assertEqual(b(n), 'version_of_record')
        self.assertEqual(b('arxiv', arxiv_only=True), 'version_of_record')
        self.assertEqual(b('europepmc'), 'publisher_supplied_index')
        self.assertEqual(b('openalex'), 'index')
        self.assertEqual(b('semanticscholar'), 'index')
        self.assertEqual(b('file'), 'file')
        allowed = {'version_of_record', 'publisher_supplied_index', 'index', 'file'}
        for n in sources.NAMES:
            self.assertIn(b(n), allowed)
            self.assertIn(b(n, True), allowed)

    def test_registry_does_not_import_source_modules(self):
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import sources, httpraw\n'
                'print(sorted(m for m in sys.modules if m.startswith("sources.")), '
                '"textcanon" in sys.modules, "compare" in sys.modules)')
        out = subprocess.run([sys.executable, '-X', 'utf8', '-I', '-c', code, str(PIPELINE)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), '[] False False')

    def test_httpraw_does_not_import_sources(self):
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import httpraw\n'
                'print("sources" in sys.modules)')
        out = subprocess.run([sys.executable, '-X', 'utf8', '-I', '-c', code, str(PIPELINE)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), 'False')


if __name__ == '__main__':
    unittest.main()
