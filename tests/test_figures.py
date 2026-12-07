"""Tests for pipeline/figures.py (spec 7.4). Owner: T2.

Synthetic fixtures only: tests/fixtures/t2/*.html (LaTeXML-like pages with
filler text) and PDFs/PNGs generated here with PyMuPDF. End-to-end tests use a
local ThreadingHTTPServer on port 8800+ and temporary corpus, raw and lock dirs.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'pipeline'))
import contextlib
import hashlib
import http.server
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

import figures
import httpraw
import ratelimit
import textcanon
import pymupdf

FIX = pathlib.Path(__file__).resolve().parent / 'fixtures' / 't2'


def _fixture(name):
    return (FIX / name).read_text(encoding='utf-8')


def make_png(w=20, h=10, value=200):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, w, h), 0)
    pix.clear_with(value)
    return pix.tobytes('png')


def make_jpeg(w=20, h=10, value=120):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, w, h), 0)
    pix.clear_with(value)
    return pix.tobytes('jpg')


CAPTION_RECT = (72, 300, 540, 340)


def make_pdf():
    """Page 1: a body reference "as shown in Fig. 1" and a "Fig. 10." block;
    page 2: the Figure 1 caption block; page 3: Figure 2. Letter size."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((72, 100), 'Synthetic filler sentence, as shown in Fig. 1 of this placeholder.')
    p1.insert_text((72, 300), 'Fig. 1 shows nothing; a filler line without punctuation after the number.')
    p1.insert_text((72, 500), 'Fig. 10. Synthetic caption of a later figure.')
    p2 = doc.new_page(width=612, height=792)
    p2.draw_rect(pymupdf.Rect(72, 80, 540, 280), color=(0, 0, 0), fill=(0.8, 0.8, 0.8))
    p2.insert_textbox(pymupdf.Rect(*CAPTION_RECT), 'Fig. 1. Synthetic caption of the first figure.',
                      fontsize=11)
    p2.insert_text((72, 500), 'Filler body text on page two.')
    p3 = doc.new_page(width=612, height=792)
    p3.insert_text((72, 300), 'Figure 2: Synthetic caption of the second figure.')
    data = doc.tobytes()
    doc.close()
    return data


def make_pdf_no_caption():
    doc = pymupdf.open()
    p = doc.new_page(width=612, height=792)
    p.insert_text((72, 100), 'Synthetic filler page without a figure caption, see Fig. 1 elsewhere.')
    data = doc.tobytes()
    doc.close()
    return data


# --------------------------------------------------------------------------- unit tests

class SelectArxivFigureTest(unittest.TestCase):
    BASE = 'https://arxiv.org/html/2501.00001'

    def test_skips_table_and_fig10_and_takes_figure1(self):
        raw = _fixture('arxiv_fig1.html')
        sel = figures.select_arxiv_figure(raw, self.BASE)
        self.assertEqual(sel['result'], 'ok')
        self.assertEqual(sel['figure_id'], 'S2.F1')
        self.assertEqual(sel['img_url'], 'https://arxiv.org/html/2501.00001v2/x1.png')
        self.assertEqual(sel['caption_pointer'], 'figure#S2.F1 > figcaption')
        self.assertTrue(sel['caption_raw'].startswith('<figcaption'))
        self.assertTrue(sel['caption_raw'].endswith('</figcaption>'))
        text, transforms = textcanon.canonicalise(sel['caption_raw'], 'latexml')
        self.assertEqual(text, 'Figure 1: Synthetic overview. Placeholder panel with k\\times W cells; '
                               'x < y & "quoted" label.')
        self.assertIn('math_alttext', transforms)

    def test_caption_raw_is_exact_substring(self):
        raw = _fixture('arxiv_fig1.html')
        sel = figures.select_arxiv_figure(raw, self.BASE)
        self.assertIn(sel['caption_raw'], raw)
        self.assertEqual(raw.count(sel['caption_raw']), 1)

    def test_multi_image_goes_to_step2(self):
        sel = figures.select_arxiv_figure(_fixture('arxiv_multi.html'), self.BASE)
        self.assertEqual(sel['result'], 'multi')
        self.assertEqual(sel['images'], 2)

    def test_svg_goes_to_step2(self):
        sel = figures.select_arxiv_figure(_fixture('arxiv_svg.html'), self.BASE)
        self.assertEqual(sel['result'], 'multi')
        self.assertEqual(sel['images'], 0)
        self.assertEqual(sel['other_media'], 1)

    def test_svg_img_src_goes_to_step2(self):
        raw = _fixture('arxiv_fig1.html').replace('2501.00001v2/x1.png', '2501.00001v2/x1.svg')
        self.assertEqual(figures.select_arxiv_figure(raw, self.BASE)['result'], 'multi')

    def test_no_figure1(self):
        sel = figures.select_arxiv_figure(_fixture('arxiv_nomatch.html'), self.BASE)
        self.assertEqual(sel['result'], 'no_match')

    def test_base_href_is_used(self):
        raw = _fixture('arxiv_fig1.html').replace(
            '<head>', '<head><base href="/html/2501.00001v3/">').replace('2501.00001v2/x1.png', 'x1.png')
        sel = figures.select_arxiv_figure(raw, self.BASE)
        self.assertEqual(sel['img_url'], 'https://arxiv.org/html/2501.00001v3/x1.png')

    def test_tag_regex(self):
        for ok in ('Figure 1: ', 'Fig. 1', ' Figure 1.', 'Figure1:'):
            self.assertTrue(figures.TAG_RE.match(ok), ok)
        for bad in ('Figure 10: ', 'Fig. 12', 'Table 1: ', '(a) ', 'Figure 2'):
            self.assertFalse(figures.TAG_RE.match(bad), bad)


class ArxivIdTest(unittest.TestCase):
    def test_normalise(self):
        cases = {
            'https://arxiv.org/abs/2501.00001v2': '2501.00001v2',
            'arXiv:2501.00001': '2501.00001',
            '10.48550/arXiv.2501.00001': '2501.00001',
            'https://arxiv.org/pdf/2501.00001.pdf': '2501.00001',
            'math.GT/0309136v1': 'math.GT/0309136v1',
            'not an id': None,
            None: None,
        }
        for v, want in cases.items():
            self.assertEqual(figures.normalise_arxiv_id(v), want, v)

    def test_version(self):
        self.assertEqual(figures.arxiv_version(None, 'https://arxiv.org/html/2501.00001v3/x1.png'), 'v3')
        self.assertIsNone(figures.arxiv_version('https://arxiv.org/html/2501.00001'))


class PdfCaptionTest(unittest.TestCase):
    def test_caption_on_page2_not_body_reference_on_page1(self):
        doc = pymupdf.open(stream=make_pdf(), filetype='pdf')
        try:
            page, bbox = figures.find_pdf_caption(doc)
            self.assertEqual(page, 2)
            x0, y0, x1, y1 = bbox
            cx0, cy0, cx1, cy1 = CAPTION_RECT
            self.assertTrue(cx0 - 1 <= x0 and y0 >= cy0 - 1 and x1 <= cx1 + 1 and y1 <= cy1 + 1, bbox)
            png = figures.render_page(doc, page)
        finally:
            doc.close()
        pix = pymupdf.Pixmap(png)
        self.assertEqual((pix.width, pix.height), (1105, 1430))   # 612x792 pt at 130 dpi

    def test_no_caption(self):
        doc = pymupdf.open(stream=make_pdf_no_caption(), filetype='pdf')
        try:
            self.assertIsNone(figures.find_pdf_caption(doc))
        finally:
            doc.close()

    def test_pdf_regex(self):
        for ok in ('Fig. 1. x', 'Figure 1: x', 'FIG'[:0] + 'Fig. 1 | x', '  Figure 1. x'):
            self.assertTrue(figures.PDF_CAPTION_RE.match(ok), ok)
        for bad in ('Fig. 10. x', 'Fig. 1 shows', 'as shown in Fig. 1.', 'Figure 2: x'):
            self.assertFalse(figures.PDF_CAPTION_RE.match(bad), bad)

    def test_render_is_deterministic(self):
        data = make_pdf()
        out = []
        for _ in range(2):
            doc = pymupdf.open(stream=data, filetype='pdf')
            out.append(hashlib.sha256(figures.render_page(doc, 2)).hexdigest())
            doc.close()
        self.assertEqual(out[0], out[1])


class ToPngTest(unittest.TestCase):
    def test_png_verbatim(self):
        png = make_png()
        self.assertEqual(figures.to_png(png), (png, 'png'))

    def test_jpeg_converted(self):
        out, how = figures.to_png(make_jpeg())
        self.assertEqual(how, 'converted')
        self.assertTrue(out.startswith(b'\x89PNG'))


# --------------------------------------------------------------------------- end to end

class _Handler(http.server.BaseHTTPRequestHandler):
    routes = {}
    hits = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        type(self).hits.append(path)
        if path == '/slow':
            time.sleep(1.0)
        r = type(self).routes.get(path)
        if r is None:
            body, status, ct = b'not found', 404, 'text/plain'
        else:
            body, ct = r
            status = 200
        try:
            self.send_response(status)
            self.send_header('Content-Type', ct)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, OSError):
            pass


def _start_server():
    for port in range(8800, 8900):
        try:
            srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), _Handler)
        except OSError:
            continue
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, port
    raise RuntimeError('no free port in 8800-8899')


class EndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.port = _start_server()
        cls.base = f'http://127.0.0.1:{cls.port}'
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix='t2_figures_'))
        cls._saved = (ratelimit.LOCKDIR, dict(ratelimit.GAPS), httpraw._sleep, httpraw.TIMEOUT,
                      figures.ARXIV_HTML_URL, figures.ARXIV_PDF_URL, os.environ.get('SOTA_CORPUS_DIR'))
        ratelimit.LOCKDIR = cls.tmp / 'locks'
        ratelimit.GAPS['127.0.0.1'] = 0.0
        httpraw._sleep = lambda s: None
        httpraw.TIMEOUT = 0.3
        figures.ARXIV_HTML_URL = cls.base + '/html/{id}'
        figures.ARXIV_PDF_URL = cls.base + '/pdf/{id}'
        cls.png = make_png()
        cls.pdf = make_pdf()
        _Handler.routes = {
            '/html/2501.00001v2': (_fixture('arxiv_fig1.html').encode('utf-8'), 'text/html; charset=utf-8'),
            '/html/2501.00001v2/x1.png': (cls.png, 'image/png'),
            '/html/2501.00002': (_fixture('arxiv_multi.html').encode('utf-8'), 'text/html; charset=utf-8'),
            '/files/b.pdf': (cls.pdf, 'application/pdf'),
            '/files/nocap.pdf': (make_pdf_no_caption(), 'application/pdf'),
            '/pdf/2501.00003': (cls.pdf, 'application/pdf'),
            '/files/landing.html': (b'<html><head><title>x</title></head><body>page</body></html>',
                                    'text/html'),
        }

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        (ratelimit.LOCKDIR, gaps, httpraw._sleep, httpraw.TIMEOUT,
         figures.ARXIV_HTML_URL, figures.ARXIV_PDF_URL, env) = cls._saved
        ratelimit.GAPS.clear()
        ratelimit.GAPS.update(gaps)
        if env is None:
            os.environ.pop('SOTA_CORPUS_DIR', None)
        else:
            os.environ['SOTA_CORPUS_DIR'] = env
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.cdir = pathlib.Path(tempfile.mkdtemp(prefix='corpus_', dir=self.tmp))
        os.environ['SOTA_CORPUS_DIR'] = str(self.cdir)
        _Handler.hits = []

    def _candidate(self, rid, source, **fields):
        d = self.cdir / 'candidates' / rid
        d.mkdir(parents=True, exist_ok=True)
        c = {'record_id': rid, 'source': source, 'raw_path': None, 'raw_sha256': None,
             'classification': 'OK', 'identity': {'matched_by': 'doi', 'title_similarity': 1.0},
             'fields': {k: {'value': v, 'pointer': '$', 'transforms': []} for k, v in fields.items()}}
        (d / f'{source}.json').write_text(json.dumps(c), encoding='utf-8')

    def _display(self, rid, **links):
        d = self.cdir / 'display'
        d.mkdir(parents=True, exist_ok=True)
        base = {'doi_url': None, 'landing_url': None, 'oa_pdf_url': None, 'arxiv_url': None, 'file_url': None}
        base.update(links)
        (d / f'{rid}.json').write_text(json.dumps({'record_id': rid, 'links': base}), encoding='utf-8')

    def _fig(self, rid):
        d = self.cdir / 'figures' / rid
        return json.loads((d / 'fig1.json').read_text(encoding='utf-8')), (d / 'fig1.png').read_bytes()

    def test_arxiv_html_figure_and_idempotent(self):
        self._candidate('T2A', 'arxiv', arxiv_id='2501.00001v2')
        st = figures.process_record('T2A')
        self.assertEqual((st['result'], st['step']), ('figure', 'arxiv_html'))
        meta, png = self._fig('T2A')
        self.assertEqual(png, self.png)                       # bytes saved verbatim
        self.assertEqual(meta['png_sha256'], hashlib.sha256(self.png).hexdigest())
        self.assertEqual(meta['image_sha256'], meta['png_sha256'])
        self.assertEqual(meta['source_url'], self.base + '/html/2501.00001v2/x1.png')
        self.assertEqual(meta['source_version'], 'v2')
        self.assertIsNone(meta['page'])
        self.assertIsNone(meta['dpi'])
        self.assertIsNone(meta['pdf_sha256'])
        self.assertTrue(meta['caption'].startswith('Figure 1: Synthetic overview.'))
        for k in ('source_url', 'source_version', 'page', 'dpi', 'caption_bbox', 'caption',
                  'pdf_sha256', 'pymupdf_version', 'png_sha256'):
            self.assertIn(k, meta)
        raw = self.cdir / 'raw' / 'T2A'
        self.assertTrue((raw / 'figure-html.html').is_file())
        self.assertTrue((raw / 'figure-html.html.meta.json').is_file())
        self.assertTrue((raw / 'figure-img.png').is_file())
        # caption is reproducible from the saved raw response
        sel = figures.select_arxiv_figure((raw / 'figure-html.html').read_text(encoding='utf-8'),
                                          self.base + '/html/2501.00001v2')
        self.assertEqual(textcanon.canonicalise(sel['caption_raw'], 'latexml')[0], meta['caption'])
        hits = len(_Handler.hits)
        st2 = figures.process_record('T2A')
        self.assertEqual(len(_Handler.hits), hits)            # cache, no new requests
        self.assertEqual(st2['png_sha256'], st['png_sha256'])
        self.assertEqual(self._fig('T2A')[0], meta)

    def test_multi_image_falls_back_to_oa_pdf(self):
        self._candidate('T2B', 'semanticscholar', arxiv_id='2501.00002')
        self._display('T2B', oa_pdf_url=self.base + '/files/b.pdf')
        st = figures.process_record('T2B')
        self.assertEqual((st['result'], st['step']), ('figure', 'oa_pdf'))
        self.assertEqual(st['attempts'][0]['select'], 'multi')
        meta, png = self._fig('T2B')
        self.assertEqual(meta['page'], 2)
        self.assertEqual(meta['dpi'], 130)
        self.assertIsNone(meta['caption'])
        self.assertEqual(meta['pdf_sha256'], hashlib.sha256(self.pdf).hexdigest())
        self.assertEqual(meta['pymupdf_version'], pymupdf.VersionBind)
        self.assertEqual(meta['source_url'], self.base + '/files/b.pdf')
        self.assertEqual(len(meta['caption_bbox']), 4)
        pix = pymupdf.Pixmap(png)
        self.assertEqual((pix.width, pix.height), (1105, 1430))
        self.assertTrue((self.cdir / 'raw' / 'T2B' / 'figure-pdf.pdf').is_file())

    def test_pdf_order_skips_landing_page_and_no_caption(self):
        self._candidate('T2E', 'openalex', oa_pdf_urls=[self.base + '/files/landing.html',
                                                        self.base + '/files/nocap.pdf'],
                        arxiv_id='2501.00003')
        st = figures.process_record('T2E')
        self.assertEqual(st['result'], 'figure')
        steps = [(a['step'], a.get('select')) for a in st['attempts']]
        # arXiv HTML 404 -> no HTML version; landing page is not a PDF; no caption; arXiv PDF
        self.assertEqual(steps, [('arxiv_html', None), ('oa_pdf', 'not_pdf'),
                                 ('oa_pdf', 'no_match'), ('oa_pdf', 'ok')])
        self.assertEqual(st['attempts'][0]['classification'], 'NOT_FOUND')
        self.assertEqual(self._fig('T2E')[0]['source_url'], self.base + '/pdf/2501.00003')

    def test_no_oa_copy_removes_stale_figure(self):
        d = self.cdir / 'figures' / 'T2C'
        d.mkdir(parents=True)
        (d / 'fig1.json').write_text('{}', encoding='utf-8')
        (d / 'fig1.png').write_bytes(self.png)
        st = figures.process_record('T2C')
        self.assertEqual(st['result'], 'no_oa_copy')
        self.assertFalse((d / 'fig1.json').exists())
        self.assertFalse((d / 'fig1.png').exists())

    def test_not_found_pdf_is_no_figure(self):
        self._display('T2D', oa_pdf_url=self.base + '/files/missing.pdf')
        st = figures.process_record('T2D')
        self.assertEqual(st['result'], 'no_figure')
        self.assertFalse((self.cdir / 'figures' / 'T2D').exists())

    def test_unreachable_keeps_existing_figure(self):
        d = self.cdir / 'figures' / 'T2F'
        d.mkdir(parents=True)
        (d / 'fig1.json').write_text('{}', encoding='utf-8')
        (d / 'fig1.png').write_bytes(self.png)
        self._display('T2F', oa_pdf_url=self.base + '/slow')
        st = figures.process_record('T2F')
        self.assertEqual(st['result'], 'unreachable')
        self.assertTrue((d / 'fig1.png').exists())

    def test_blocked_candidate_ignored(self):
        self._candidate('T2G', 'publisher', oa_pdf_urls=[self.base + '/files/b.pdf'])
        p = self.cdir / 'candidates' / 'T2G' / 'publisher.json'
        c = json.loads(p.read_text(encoding='utf-8'))
        c['classification'] = 'BLOCKED'
        p.write_text(json.dumps(c), encoding='utf-8')
        self.assertEqual(figures.gather_inputs('T2G', self.cdir), ([], []))

    def test_cli_counts_only(self):
        self._candidate('T2A', 'arxiv', arxiv_id='2501.00001v2')
        (self.cdir / 'records_input.json').write_text(
            json.dumps([{'record_id': 'T2A'}, {'record_id': 'T2C'}]), encoding='utf-8')
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = figures.main(['--all'])
        self.assertEqual(rc, 0)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        counts = json.loads(lines[0])
        self.assertEqual(counts['records'], 2)
        self.assertEqual(counts['figure'], 1)
        self.assertEqual(counts['arxiv_html'], 1)
        self.assertEqual(counts['no_oa_copy'], 1)
        self.assertTrue(all(isinstance(v, int) for v in counts.values()))
        self.assertEqual(err.getvalue(), '')


class ImportTest(unittest.TestCase):
    def test_no_compare_or_source_modules(self):
        src = (pathlib.Path(figures.__file__)).read_text(encoding='utf-8')
        self.assertNotIn('import compare', src)
        self.assertNotIn('httpget', src)


if __name__ == '__main__':
    unittest.main()
