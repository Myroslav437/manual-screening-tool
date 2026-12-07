"""Figure 1 for each record (spec 7.4). Owner: T2.

    figures.py --ids R0001,R0002 | --all [--refresh] [--details]

For every record:

1. arXiv HTML (``https://arxiv.org/html/<id>``; 404 = no HTML version). The
   first ``figure.ltx_figure`` (never ``ltx_table``) whose own
   ``.ltx_tag_figure`` matches ``^\\s*(Fig\\.|Figure)\\s*1\\b``. If it holds
   exactly one raster ``<img>`` (and no ``<svg>``), its bytes are saved (URL built
   with ``urljoin``) and the caption is the raw ``<figcaption>`` canonicalised by
   ``textcanon`` (kind ``latexml``). ``source_version`` = the arXiv vN. Several
   images or an SVG go to step 2.
2. Open-access PDF with PyMuPDF. In page order, the first page with a text block
   (``page.get_text('blocks')``) starting with
   ``^\\s*(Fig\\.|Figure)\\s*1\\s*[.:|]``. The whole page is rendered at 130 dpi;
   the caption block's bounding box is stored. No caption text.
3. No match, or no open-access copy: no figure (stale fig1.* are removed, unless
   a fetch was UNREACHABLE, in which case existing files are kept).

Where the inputs come from (read only):

- ``display/<id>.json`` ``links.arxiv_url`` and ``links.oa_pdf_url``;
- ``candidates/<id>/<source>.json`` (classification OK only) ``fields.arxiv_id``,
  ``fields.doi`` (10.48550/arXiv.*) and ``fields.oa_pdf_urls``, in display rank
  order (``sources.rank``, arXiv included);
- the arXiv PDF ``https://arxiv.org/pdf/<id>`` is the last PDF tried.

All HTTP goes through ``httpraw.get`` (R5, R8). Raw responses are saved in
``<corpus>/raw/<id>/`` under the source names ``figure-html``, ``figure-img`` and
``figure-pdf``. Output: ``<corpus>/figures/<id>/fig1.png`` and ``fig1.json``
(5.2 keys, plus ``raw_path``, ``image_sha256``, ``caption_pointer`` and
``caption_transforms``). ``<corpus>`` is ``SOTA_CORPUS_DIR`` or ``corpus/``.

Prints one JSON line with counts only. ``--details`` adds one JSON line per
record on stderr (record id, result, step, URL, classification; no text).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import hashlib
import html.parser
import json
import os
import re
import urllib.parse

import httpraw
import textcanon
import sources

ROOT = pathlib.Path(__file__).resolve().parent.parent

ARXIV_HTML_URL = 'https://arxiv.org/html/{id}'
ARXIV_PDF_URL = 'https://arxiv.org/pdf/{id}'
DPI = 130
MAX_PDFS = 4

SRC_HTML = 'figure-html'
SRC_IMG = 'figure-img'
SRC_PDF = 'figure-pdf'

TAG_RE = re.compile(r'^\s*(Fig\.|Figure)\s*1\b')
PDF_CAPTION_RE = re.compile(r'^\s*(Fig\.|Figure)\s*1\s*[.:|]')

ARXIV_ID_RE = re.compile(r'(\d{4}\.\d{4,5}(?:v\d+)?|[a-z][a-zA-Z.\-]*/\d{7}(?:v\d+)?)')
ARXIV_VERSION_RE = re.compile(r'(?:\d{4}\.\d{4,5}|[a-z][a-zA-Z.\-]*/\d{7})(v\d+)')
RASTER_EXT = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}
RASTER_CT = ('image/png', 'image/jpeg', 'image/jpg', 'image/gif', 'image/webp', 'image/bmp')

VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
        'param', 'source', 'track', 'wbr'}


def corpus_dir():
    d = pathlib.Path(os.environ.get('SOTA_CORPUS_DIR') or (ROOT / 'corpus'))
    return d if d.is_absolute() else (ROOT / d)


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _rel(path):
    """Path relative to sota_screening/ (posix) when possible, else absolute."""
    p = pathlib.Path(path).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return p.as_posix()


# --------------------------------------------------------------------------- small HTML tree

class Node:
    __slots__ = ('tag', 'attrs', 'children', 'parent', 'start', 'end')

    def __init__(self, tag, attrs, parent, start):
        self.tag = tag
        self.attrs = attrs
        self.children = []
        self.parent = parent
        self.start = start
        self.end = None

    def classes(self):
        return (self.attrs.get('class') or '').split()

    def iter(self):
        """Element descendants (self first), document order."""
        stack = [self]
        while stack:
            n = stack.pop()
            yield n
            stack.extend(reversed([c for c in n.children if isinstance(c, Node)]))

    def text(self):
        out = []
        for c in self.children:
            out.append(c if isinstance(c, str) else c.text())
        return ''.join(out)


class _TreeBuilder(html.parser.HTMLParser):
    def __init__(self, raw):
        super().__init__(convert_charrefs=True)
        self.raw = raw
        self.line_starts = [0]
        for m in re.finditer('\n', raw):
            self.line_starts.append(m.end())
        self.root = Node('#root', {}, None, 0)
        self.stack = [self.root]

    def _offset(self):
        line, col = self.getpos()
        return self.line_starts[line - 1] + col

    def handle_starttag(self, tag, attrs):
        start = self._offset()
        node = Node(tag, {k: (v if v is not None else '') for k, v in attrs}, self.stack[-1], start)
        self.stack[-1].children.append(node)
        if tag in VOID:
            node.end = start + len(self.get_starttag_text() or '')
        else:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        start = self._offset()
        node = Node(tag, {k: (v if v is not None else '') for k, v in attrs}, self.stack[-1], start)
        node.end = start + len(self.get_starttag_text() or '')
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        start = self._offset()
        gt = self.raw.find('>', start)
        end = gt + 1 if gt >= 0 else len(self.raw)
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                for n in self.stack[i:]:
                    n.end = end
                del self.stack[i:]
                return
        # stray end tag: ignored

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    def finish(self):
        self.close()
        for n in self.stack[1:]:
            n.end = len(self.raw)
        self.root.end = len(self.raw)
        return self.root


def parse_html(raw):
    b = _TreeBuilder(raw)
    b.feed(raw)
    return b.finish()


def _inside(node, tag, stop):
    """True if node has an ancestor `tag` below `stop`."""
    p = node.parent
    while p is not None and p is not stop:
        if p.tag == tag:
            return True
        p = p.parent
    return False


def _own_captions(fig):
    """figcaption elements of fig that are not inside a nested figure."""
    return [n for n in fig.iter() if n is not fig and n.tag == 'figcaption'
            and not _inside(n, 'figure', fig)]


def _tag_text(caption):
    for n in caption.iter():
        if 'ltx_tag_figure' in n.classes():
            return n.text()
    return None


def select_arxiv_figure(raw_html, base_url):
    """Pick Figure 1 in LaTeXML HTML (7.4 step 1).

    Returns a dict with 'result':
      'ok'       -> also 'img_url', 'caption_raw', 'caption_pointer', 'figure_id'
      'no_match' -> no figure.ltx_figure tagged Figure 1
      'multi'    -> Figure 1 has several images, an SVG, a non-raster or no image
    """
    root = parse_html(raw_html)
    base = base_url
    for n in root.iter():
        if n.tag == 'base' and n.attrs.get('href'):
            base = urllib.parse.urljoin(base_url, n.attrs['href'])
            break
    for fig in root.iter():
        if fig.tag != 'figure':
            continue
        cls = fig.classes()
        if 'ltx_figure' not in cls or 'ltx_table' in cls:
            continue
        caps = _own_captions(fig)
        if not caps:
            continue
        tag = _tag_text(caps[0])
        if tag is None or not TAG_RE.match(tag):
            continue
        # this is Figure 1
        imgs, others = [], 0
        for n in fig.iter():
            if n is fig or _inside(n, 'figcaption', fig) or n.tag == 'figcaption':
                continue
            if n.tag == 'img':
                imgs.append(n)
            elif n.tag in ('svg', 'object', 'embed', 'canvas', 'iframe', 'video'):
                others += 1
        fid = fig.attrs.get('id')
        pointer = (f'figure#{fid}' if fid else 'figure.ltx_figure') + ' > figcaption'
        info = {'figure_id': fid, 'images': len(imgs), 'other_media': others}
        if len(imgs) != 1 or others:
            return dict(info, result='multi')
        src = (imgs[0].attrs.get('src') or '').strip()
        if not src or src.startswith('data:'):
            return dict(info, result='multi')
        ext = urllib.parse.urlsplit(src).path.rsplit('.', 1)
        ext = ext[1].lower() if len(ext) == 2 and '/' not in ext[1] else ''
        if ext and ext not in RASTER_EXT:
            return dict(info, result='multi')
        cap = caps[0]
        return dict(info, result='ok', img_url=urllib.parse.urljoin(base, src),
                    caption_raw=raw_html[cap.start:cap.end], caption_pointer=pointer)
    return {'result': 'no_match'}


def arxiv_version(*texts):
    for t in texts:
        if t:
            m = ARXIV_VERSION_RE.search(t)
            if m:
                return m.group(1)
    return None


def normalise_arxiv_id(value):
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    v = re.sub(r'^(?:https?://)?(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/', '', v, flags=re.I)
    v = re.sub(r'^(?:10\.48550/)?arxiv[:.]', '', v, flags=re.I)
    v = re.sub(r'\.pdf$', '', v)
    m = ARXIV_ID_RE.fullmatch(v)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- PDF

def find_pdf_caption(doc):
    """(page_number_1_based, bbox) of the first text block matching the caption
    regex, in page order; None if there is none."""
    for pno in range(doc.page_count):
        page = doc.load_page(pno)
        for b in page.get_text('blocks'):
            x0, y0, x1, y1, text = b[0], b[1], b[2], b[3], b[4]
            btype = b[6] if len(b) > 6 else 0
            if btype != 0:
                continue
            if PDF_CAPTION_RE.match(text or ''):
                return pno + 1, [round(float(x0), 2), round(float(y0), 2),
                                 round(float(x1), 2), round(float(y1), 2)]
    return None


def render_page(doc, page_no):
    page = doc.load_page(page_no - 1)
    pix = page.get_pixmap(dpi=DPI)
    return pix.tobytes('png')


def _pymupdf():
    import pymupdf
    return pymupdf


def to_png(data):
    """PNG bytes for raster image bytes: PNG kept verbatim, others converted."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return data, 'png'
    pymupdf = _pymupdf()
    pix = pymupdf.Pixmap(data)
    if pix.alpha and pix.colorspace and pix.colorspace.n > 3:
        pix = pymupdf.Pixmap(pix, 0)
    if pix.colorspace and pix.colorspace.n > 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    return pix.tobytes('png'), 'converted'


# --------------------------------------------------------------------------- inputs

def _read_json(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return None


def _field_value(cand, name):
    f = (cand.get('fields') or {}).get(name)
    if isinstance(f, dict):
        return f.get('value')
    return None


def gather_inputs(record_id, cdir):
    """(arxiv_ids, pdf_urls) in preference order, without duplicates."""
    arxiv_ids, pdfs = [], []

    def add(lst, v):
        if v and v not in lst:
            lst.append(v)

    disp = _read_json(cdir / 'display' / f'{record_id}.json') or {}
    links = disp.get('links') or {}
    add(arxiv_ids, normalise_arxiv_id(links.get('arxiv_url')))
    if isinstance(links.get('oa_pdf_url'), str):
        add(pdfs, links['oa_pdf_url'].strip())

    cands = []
    cand_dir = cdir / 'candidates' / record_id
    if cand_dir.is_dir():
        for p in sorted(cand_dir.glob('*.json')):
            c = _read_json(p)
            if not isinstance(c, dict) or c.get('classification', 'OK') != 'OK':
                continue
            name = c.get('source') or p.stem
            r = sources.rank(name, 'abstract', arxiv_only=True)
            cands.append((r if r is not None else 999, name, c))
    cands.sort(key=lambda t: (t[0], t[1]))
    for _, _, c in cands:
        add(arxiv_ids, normalise_arxiv_id(_field_value(c, 'arxiv_id')))
        doi = _field_value(c, 'doi')
        if isinstance(doi, str) and doi.lower().startswith('10.48550/'):
            add(arxiv_ids, normalise_arxiv_id(doi))
    for _, _, c in cands:
        urls = _field_value(c, 'oa_pdf_urls')
        if isinstance(urls, str):
            urls = [urls]
        for u in urls or []:
            if isinstance(u, str) and urllib.parse.urlsplit(u.strip()).scheme in ('http', 'https'):
                add(pdfs, u.strip())
    seen = set()
    for a in arxiv_ids:
        base_id = re.sub(r'v\d+$', '', a)
        if base_id not in seen:
            seen.add(base_id)
            add(pdfs, ARXIV_PDF_URL.format(id=a))
    pdfs = [u for u in pdfs if not httpraw.is_forbidden(u)]
    return arxiv_ids, pdfs


# --------------------------------------------------------------------------- output

def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f'.{os.getpid()}.part')
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


def write_figure(fig_dir, png, meta):
    meta = dict(meta)
    meta['png_sha256'] = _sha(png)
    _atomic_write(fig_dir / 'fig1.png', png)
    _atomic_write(fig_dir / 'fig1.json',
                  (json.dumps(meta, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))
    return meta


def remove_figure(fig_dir):
    removed = 0
    for name in ('fig1.png', 'fig1.json'):
        p = fig_dir / name
        if p.exists():
            p.unlink()
            removed += 1
    if fig_dir.is_dir() and not any(fig_dir.iterdir()):
        fig_dir.rmdir()
    return removed


# --------------------------------------------------------------------------- per record

def _try_arxiv(record_id, aid, raw_dir, use_cache, log):
    res = httpraw.get(ARXIV_HTML_URL.format(id=aid), record_id=record_id, source=SRC_HTML,
                      dest_dir=raw_dir, use_cache=use_cache)
    meta = res['meta']
    log.append({'step': 'arxiv_html', 'url': meta['url'], 'classification': meta['classification'],
                'http_status': meta['http_status']})
    if meta['classification'] != 'OK':
        return None, meta['classification']
    body = pathlib.Path(res['path']).read_bytes()
    try:
        raw_html = body.decode('utf-8')
    except UnicodeDecodeError:
        log[-1]['error'] = 'html not utf-8'
        return None, 'ERROR'
    base = meta.get('final_url') or meta['url']
    sel = select_arxiv_figure(raw_html, base)
    log[-1]['select'] = sel['result']
    if sel['result'] != 'ok':
        return None, sel['result']
    img = httpraw.get(sel['img_url'], record_id=record_id, source=SRC_IMG,
                      dest_dir=raw_dir, use_cache=use_cache)
    im = img['meta']
    log.append({'step': 'arxiv_img', 'url': im['url'], 'classification': im['classification'],
                'http_status': im['http_status']})
    if im['classification'] != 'OK':
        return None, im['classification']
    data = pathlib.Path(img['path']).read_bytes()
    ct = ((im.get('headers') or {}).get('content-type') or '').lower()
    is_raster = (data.startswith(b'\x89PNG') or data.startswith(b'\xff\xd8\xff')
                 or data[:6] in (b'GIF87a', b'GIF89a')
                 or (data[:4] == b'RIFF' and data[8:12] == b'WEBP')
                 or data[:2] == b'BM' or ct.startswith(RASTER_CT))
    if not is_raster or b'<svg' in data[:512]:
        log[-1]['select'] = 'not_raster'
        return None, 'multi'
    try:
        png, how = to_png(data)
    except Exception as e:  # noqa: BLE001 - unreadable image -> step 2
        log[-1]['error'] = f'image decode: {type(e).__name__}'
        return None, 'multi'
    caption, transforms = textcanon.canonicalise(sel['caption_raw'], 'latexml')
    out = {
        'source_url': sel['img_url'],
        'source_version': arxiv_version(meta.get('final_url'), sel['img_url'], aid),
        'page': None,
        'dpi': None,
        'caption_bbox': None,
        'caption': caption,
        'pdf_sha256': None,
        'pymupdf_version': _pymupdf().VersionBind if how == 'converted' else None,
        'raw_path': _rel(res['path']),
        'image_raw_path': _rel(img['path']),
        'image_sha256': im['sha256'],
        'caption_pointer': sel['caption_pointer'],
        'caption_transforms': transforms,
    }
    return (out, png), 'ok'


def _try_pdf(record_id, url, raw_dir, use_cache, log):
    res = httpraw.get(url, record_id=record_id, source=SRC_PDF, dest_dir=raw_dir,
                      use_cache=use_cache)
    meta = res['meta']
    log.append({'step': 'oa_pdf', 'url': url, 'classification': meta['classification'],
                'http_status': meta['http_status']})
    if meta['classification'] != 'OK':
        return None, meta['classification']
    data = pathlib.Path(res['path']).read_bytes()
    if b'%PDF' not in data[:1024]:
        log[-1]['select'] = 'not_pdf'
        return None, 'not_pdf'
    pymupdf = _pymupdf()
    try:
        doc = pymupdf.open(stream=data, filetype='pdf')
    except Exception as e:  # noqa: BLE001
        log[-1]['error'] = f'pdf open: {type(e).__name__}'
        return None, 'not_pdf'
    try:
        hit = find_pdf_caption(doc)
        if hit is None:
            log[-1]['select'] = 'no_match'
            return None, 'no_match'
        page_no, bbox = hit
        png = render_page(doc, page_no)
    finally:
        doc.close()
    log[-1]['select'] = 'ok'
    out = {
        'source_url': url,
        'source_version': arxiv_version(meta.get('final_url'), url)
        if 'arxiv.org' in urllib.parse.urlsplit(meta.get('final_url') or url).netloc else None,
        'page': page_no,
        'dpi': DPI,
        'caption_bbox': bbox,
        'caption': None,
        'pdf_sha256': meta['sha256'],
        'pymupdf_version': pymupdf.VersionBind,
        'raw_path': _rel(res['path']),
        'image_raw_path': None,
        'image_sha256': None,
        'caption_pointer': None,
        'caption_transforms': None,
    }
    return (out, png), 'ok'


def process_record(record_id, cdir=None, use_cache=True):
    """Find and write Figure 1 for one record. Returns a status dict (URLs and
    statuses only)."""
    cdir = pathlib.Path(cdir) if cdir else corpus_dir()
    raw_dir = cdir / 'raw' / record_id
    fig_dir = cdir / 'figures' / record_id
    arxiv_ids, pdfs = gather_inputs(record_id, cdir)
    log = []
    unreachable = False
    found = None
    step = None

    tried = set()
    for aid in arxiv_ids:
        base_id = re.sub(r'v\d+$', '', aid)
        if base_id in tried:
            continue
        tried.add(base_id)
        got, why = _try_arxiv(record_id, aid, raw_dir, use_cache, log)
        if why == 'UNREACHABLE':
            unreachable = True
        if got:
            found, step = got, 'arxiv_html'
        if why not in ('NOT_FOUND', 'UNREACHABLE', 'ERROR', 'BLOCKED'):
            break   # an HTML version was read: its Figure 1 decides step 1

    if found is None:
        for url in pdfs[:MAX_PDFS]:
            got, why = _try_pdf(record_id, url, raw_dir, use_cache, log)
            if why == 'UNREACHABLE':
                unreachable = True
            if got:
                found, step = got, 'oa_pdf'
                break

    if found is not None:
        meta, png = found
        meta = write_figure(fig_dir, png, meta)
        return {'record_id': record_id, 'result': 'figure', 'step': step,
                'source_url': meta['source_url'], 'png_sha256': meta['png_sha256'],
                'attempts': log}
    if unreachable:
        return {'record_id': record_id, 'result': 'unreachable', 'attempts': log}
    remove_figure(fig_dir)
    result = 'no_oa_copy' if not arxiv_ids and not pdfs else 'no_figure'
    return {'record_id': record_id, 'result': result, 'attempts': log}


# --------------------------------------------------------------------------- CLI

def _all_ids(cdir):
    recs = _read_json(cdir / 'records_input.json')
    if not isinstance(recs, list):
        raise SystemExit('records_input.json not found in ' + str(cdir))
    return [r['record_id'] for r in recs]


def main(argv=None):
    ap = argparse.ArgumentParser(description='Figure 1 per record (spec 7.4).')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--ids', help='comma-separated record ids')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--refresh', action='store_true', help='fetch again (use_cache=False)')
    ap.add_argument('--details', action='store_true',
                    help='one JSON line per record on stderr (ids, URLs, statuses)')
    a = ap.parse_args(argv)
    cdir = corpus_dir()
    ids = _all_ids(cdir) if a.all else [i.strip() for i in a.ids.split(',') if i.strip()]
    counts = {'records': len(ids), 'figure': 0, 'arxiv_html': 0, 'oa_pdf': 0,
              'no_figure': 0, 'no_oa_copy': 0, 'unreachable': 0, 'errors': 0}
    for rid in ids:
        try:
            st = process_record(rid, cdir, use_cache=not a.refresh)
        except Exception as e:  # noqa: BLE001 - count and continue
            counts['errors'] += 1
            st = {'record_id': rid, 'result': 'error', 'error': f'{type(e).__name__}: {e}'[:200]}
        else:
            counts[st['result']] += 1
            if st['result'] == 'figure':
                counts[st['step']] += 1
        if a.details:
            print(json.dumps(st, ensure_ascii=False), file=sys.stderr)
    print(json.dumps(counts, ensure_ascii=False))
    return 1 if counts['errors'] else 0


if __name__ == '__main__':
    sys.exit(main())
