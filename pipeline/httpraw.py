"""The only place in the pipeline that does HTTP (R5, R8, spec 7.1). Owner: F3.

    res = httpraw.get(url, record_id='R0001', source='crossref',
                      dest_dir='corpus/raw/R0001')
    res['path']   # absolute path of the saved body, <source>[_<n>].<ext>
    res['meta']   # the sidecar <same name>.meta.json, also on disk

What it does:

- sends only ``User-Agent: dva-sota-screening/1.0`` and ``Accept`` (no cookies,
  no Referer, no other identity); never contacts scopus.com;
- follows HTTP redirects by hand, each hop through ``ratelimit.slot(host)``;
- follows a meta-refresh page (e.g. Elsevier's "Redirecting") exactly once;
- classifies the final response: OK | BLOCKED | NOT_FOUND | UNREACHABLE | ERROR.
  BLOCKED (202 + x-amzn-waf-action: challenge; 403/503 + cf-mitigated:
  challenge; a page titled "Just a moment...") is saved and never retried;
- backs off on 429/503: up to 5 retries after 5, 10, 20, 40, 60 s; still failing
  means UNREACHABLE. A timeout or connection error is retried once, then
  UNREACHABLE;
- saves the body (even for BLOCKED/UNREACHABLE/ERROR; empty if there was none)
  and the sidecar atomically.

Cache: with ``use_cache=True`` a previous response for the same request
(method, URL, Accept, request body) in ``dest_dir`` under the same source name is
returned without any HTTP, provided its classification is OK, BLOCKED or
NOT_FOUND and its body still matches the stored SHA-256. UNREACHABLE and ERROR
are fetched again. ``use_cache=False`` always fetches and overwrites the
matching file (or writes a new one).

Extra keyword arguments ``data`` (bytes) and ``content_type`` allow a POST (for
Semantic Scholar's batch endpoint); ``method`` defaults to POST when data is
given. ``res['meta']['from_cache']`` is True for a cache hit (not stored on disk).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import hashlib
import html.parser
import http.client
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import ratelimit

ROOT = pathlib.Path(__file__).resolve().parent.parent
UA = ratelimit.UA

TIMEOUT = 30.0                 # seconds per socket operation
BACKOFF = [5, 10, 20, 40, 60]  # waits before the 1st..5th retry on 429/503 (R5)
NET_RETRIES = 1                # retries after a timeout or connection error
NET_WAIT = 5
MAX_REDIRECTS = 10
MAX_BYTES = 60 * 1024 * 1024
FORBIDDEN_HOSTS = ('scopus.com',)
CLASSES = ('OK', 'BLOCKED', 'NOT_FOUND', 'UNREACHABLE', 'ERROR')
CACHEABLE = ('OK', 'BLOCKED', 'NOT_FOUND')
META_HEADERS = ('content-type', 'x-amzn-waf-action', 'cf-mitigated', 'retry-after')

_sleep = time.sleep            # tests replace this to skip the waits
_SOURCE_RE = re.compile(r'^[a-z][a-z0-9_-]*$')
_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# No HTTPCookieProcessor: cookies are never stored or sent.
_OPENER = urllib.request.build_opener(_NoRedirect())


# --------------------------------------------------------------------------- helpers

def host_of(url):
    return (urllib.parse.urlsplit(url).hostname or '').lower()


def is_forbidden(url):
    h = host_of(url)
    return any(h == f or h.endswith('.' + f) for f in FORBIDDEN_HOSTS)


def relpath(path):
    """Path relative to sota_screening/, with forward slashes (for candidates)."""
    p = pathlib.Path(path).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return p.as_posix()


def _now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _charset(content_type):
    m = re.search(r'charset\s*=\s*["\']?([A-Za-z0-9._-]+)', content_type or '', re.I)
    return m.group(1) if m else 'utf-8'


def _looks_html(headers, body):
    ct = (headers.get('content-type') or '').lower()
    if 'html' in ct:
        return True
    head = body[:512].lstrip().lower()
    return head.startswith((b'<!doctype html', b'<html'))


class _HeadParser(html.parser.HTMLParser):
    """Collects the <title> text and the first meta refresh with a real parser."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = None
        self._in_title = False
        self._buf = []
        self.refresh = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or '') for k, v in attrs}
        if tag == 'title' and self.title is None:
            self._in_title = True
            self._buf = []
        elif tag == 'meta' and self.refresh is None:
            if a.get('http-equiv', '').strip().lower() == 'refresh':
                self.refresh = a.get('content', '')

    def handle_endtag(self, tag):
        if tag == 'title' and self._in_title:
            self._in_title = False
            self.title = ''.join(self._buf)

    def handle_data(self, data):
        if self._in_title:
            self._buf.append(data)


def _parse_head(headers, body):
    """(title or None, meta-refresh content or None) of an HTML body."""
    if not _looks_html(headers, body):
        return None, None
    text = body[:512 * 1024].decode(_charset(headers.get('content-type')), 'replace')
    p = _HeadParser()
    try:
        p.feed(text)
        p.close()
    except Exception:
        pass
    if p._in_title and p.title is None:
        p.title = ''.join(p._buf)
    return p.title, p.refresh


def page_title(headers, body):
    return _parse_head(headers, body)[0]


def refresh_target(headers, body, base_url):
    """The URL of a meta refresh in body, resolved against base_url, or None."""
    _, content = _parse_head(headers, body)
    if not content:
        return None
    parts = content.split(';', 1)
    if len(parts) < 2:
        return None
    m = re.match(r'\s*url\s*=\s*(.+)$', parts[1], re.I | re.S)
    if not m:
        return None
    u = m.group(1).strip()
    if len(u) >= 2 and u[0] in '\'"' and u[-1] == u[0]:
        u = u[1:-1]
    elif u[:1] in '\'"':
        u = u[1:]
    u = u.strip()
    if not u:
        return None
    return urllib.parse.urljoin(base_url, u)


def is_blocked(status, headers, body):
    """Spec 7.1: a bot challenge, whatever the status code says."""
    waf = (headers.get('x-amzn-waf-action') or '').strip().lower()
    cf = (headers.get('cf-mitigated') or '').strip().lower()
    if status == 202 and waf == 'challenge':
        return True
    if status in (403, 503) and cf == 'challenge':
        return True
    title = page_title(headers, body)
    if title is not None and re.match(r'\s*just a moment\s*(\.\.\.|…)?', title, re.I):
        return True
    return False


def classify(status, headers, body):
    """Classification of one complete HTTP response (spec 7.1, 5.2)."""
    if status is None:
        return 'UNREACHABLE'
    if is_blocked(status, headers, body):
        return 'BLOCKED'
    if status in (404, 410):
        return 'NOT_FOUND'
    if status in (429, 503):
        return 'UNREACHABLE'
    if 200 <= status < 300:
        return 'OK' if body else 'ERROR'      # a 2xx alone is not success
    return 'ERROR'


def ext_for(headers, body):
    ct = (headers.get('content-type') or '').split(';')[0].strip().lower()
    head = body[:64].lstrip()
    low = head.lower()
    if 'pdf' in ct or body.startswith(b'%PDF'):
        return 'pdf'
    if ct.endswith('json') or ct.endswith('+json'):
        return 'json'
    if 'html' in ct:
        return 'html'
    if ct.endswith('xml') or ct.endswith('+xml'):
        return 'svg' if 'svg' in ct else 'xml'
    for prefix, ext in (('image/png', 'png'), ('image/jpeg', 'jpg'), ('image/jpg', 'jpg'),
                        ('image/gif', 'gif'), ('image/webp', 'webp')):
        if ct.startswith(prefix):
            return ext
    if body.startswith(b'\x89PNG'):
        return 'png'
    if body.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if low.startswith((b'<!doctype html', b'<html')):
        return 'html'
    if low.startswith(b'<?xml'):
        return 'xml'
    if head[:1] in (b'{', b'['):
        return 'json'
    if ct.startswith('text/'):
        return 'txt'
    return 'bin'


# --------------------------------------------------------------------------- one request

def _request(url, method, data, accept, content_type):
    """One request, no redirects, inside the host's rate-limit slot.

    Returns (status, headers, body, error)."""
    hdrs = {'User-Agent': UA, 'Accept': accept or '*/*'}
    if data is not None:
        hdrs['Content-Type'] = content_type or 'application/octet-stream'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with ratelimit.slot(host_of(url)):
        try:
            try:
                r = _OPENER.open(req, timeout=TIMEOUT)
                status, raw_headers, fp = r.status, r.headers, r
            except urllib.error.HTTPError as e:
                status, raw_headers, fp = e.code, e.headers, e
            headers = {k.lower(): v for k, v in (raw_headers.items() if raw_headers else [])}
            body = b''
            if fp is not None:
                try:
                    body = fp.read(MAX_BYTES + 1) or b''
                finally:
                    try:
                        fp.close()
                    except Exception:
                        pass
            return status, headers, body, None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                ssl.SSLError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, 'reason', None)
            msg = f'{type(e).__name__}: {reason if reason is not None else e}'
            return None, {}, b'', msg[:200]


def _request_with_backoff(url, method, data, accept, content_type, chain):
    """One hop with the R5 backoff. Returns (status, headers, body, error)."""
    attempt = 0       # retries done for 429/503
    net = 0           # retries done for network errors
    while True:
        status, headers, body, err = _request(url, method, data, accept, content_type)
        chain.append({'url': url, 'status': status, 'error': err})
        if err is not None:
            if net < NET_RETRIES:
                net += 1
                _sleep(NET_WAIT)
                continue
            return status, headers, body, err
        if status in (429, 503) and not is_blocked(status, headers, body):
            if attempt < len(BACKOFF):
                wait = BACKOFF[attempt]
                ra = (headers.get('retry-after') or '').strip()
                if ra.isdigit():
                    wait = max(wait, min(int(ra), max(BACKOFF)))
                attempt += 1
                _sleep(wait)
                continue
        return status, headers, body, err


def _fetch(url, method, data, accept, content_type):
    """Follow redirects and one meta refresh. Returns a response dict."""
    chain = []
    cur = url
    hops = 0
    refreshed = None
    while True:
        if is_forbidden(cur):
            return dict(final_url=cur, status=None, headers={}, body=b'', chain=chain,
                        meta_refresh=refreshed, classification='ERROR',
                        error='refused: forbidden host (R5)')
        status, headers, body, err = _request_with_backoff(cur, method, data, accept,
                                                          content_type, chain)
        res = dict(final_url=cur, status=status, headers=headers, body=body, chain=chain,
                   meta_refresh=refreshed, error=err)
        if err is not None:
            res['classification'] = 'UNREACHABLE'
            return res
        if len(body) > MAX_BYTES:
            res['body'] = body[:MAX_BYTES]
            res['classification'] = 'ERROR'
            res['error'] = f'body larger than {MAX_BYTES} bytes, truncated'
            return res
        if status in (301, 302, 303, 307, 308) and not is_blocked(status, headers, body):
            loc = headers.get('location')
            if not loc:
                res['classification'] = 'ERROR'
                res['error'] = f'HTTP {status} without Location'
                return res
            if hops >= MAX_REDIRECTS:
                res['classification'] = 'ERROR'
                res['error'] = f'more than {MAX_REDIRECTS} redirects'
                return res
            hops += 1
            cur = urllib.parse.urljoin(cur, loc.strip())
            if status == 303 or (status in (301, 302) and method == 'POST'):
                method, data, content_type = 'GET', None, None
            continue
        cls = classify(status, headers, body)
        if cls == 'OK' and refreshed is None:
            tgt = refresh_target(headers, body, cur)
            if tgt and tgt != cur and urllib.parse.urlsplit(tgt).scheme in ('http', 'https'):
                refreshed = tgt
                chain[-1]['meta_refresh'] = tgt
                hops += 1
                cur = tgt
                method, data, content_type = 'GET', None, None
                continue
        res['classification'] = cls
        if cls == 'ERROR' and not res['error']:
            res['error'] = 'empty body' if (status and 200 <= status < 300) else f'HTTP {status}'
        if cls == 'UNREACHABLE' and not res['error']:
            res['error'] = f'HTTP {status} after {len(BACKOFF)} retries'
        return res


# --------------------------------------------------------------------------- cache and saving

def _name_re(source):
    return re.compile(r'^' + re.escape(source) + r'(?:_(\d+))?\.([A-Za-z0-9]+)\.meta\.json$')


def _existing(dest, source):
    """[(n, body_path, meta_path, meta)] for this source in dest."""
    out = []
    if not dest.is_dir():
        return out
    rx = _name_re(source)
    for mp in dest.iterdir():
        m = rx.match(mp.name)
        if not m:
            continue
        n = int(m.group(1)) if m.group(1) else 1
        try:
            meta = json.loads(mp.read_text(encoding='utf-8'))
        except Exception:
            meta = None
        out.append((n, mp.with_name(mp.name[:-len('.meta.json')]), mp, meta))
    out.sort(key=lambda t: t[0])
    return out


def _same_request(meta, method, url, accept, req_sha):
    return (isinstance(meta, dict)
            and meta.get('url') == url
            and (meta.get('method') or 'GET') == method
            and meta.get('accept') == accept
            and meta.get('request_sha256') == req_sha)


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _atomic_write(path, data):
    tmp = path.with_name(path.name + f'.{os.getpid()}.part')
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


def _stem(source, n):
    return source if n == 1 else f'{source}_{n}'


def get(url, *, record_id, source, dest_dir=None, use_cache=True, accept=None,
        method=None, data=None, content_type=None):
    """Fetch url (or reuse the cached response) and save it under dest_dir.

    Returns {'path': str (absolute), 'meta': dict}."""
    if not isinstance(url, str) or urllib.parse.urlsplit(url).scheme not in ('http', 'https'):
        raise ValueError('url must be http(s)')
    if not _SOURCE_RE.match(source or '') or re.search(r'_\d+$', source):
        raise ValueError(f'bad source name: {source!r}')
    if not _ID_RE.match(record_id or ''):
        raise ValueError(f'bad record_id: {record_id!r}')
    if data is not None and not isinstance(data, (bytes, bytearray)):
        raise TypeError('data must be bytes')
    method = (method or ('POST' if data is not None else 'GET')).upper()
    dest = pathlib.Path(dest_dir) if dest_dir is not None else ROOT / 'corpus' / 'raw' / record_id
    if not dest.is_absolute():
        dest = ROOT / dest
    req_sha = _sha(bytes(data)) if data is not None else None

    if use_cache:
        for n, bp, mp, meta in _existing(dest, source):
            if (_same_request(meta, method, url, accept, req_sha)
                    and meta.get('classification') in CACHEABLE and bp.is_file()):
                body = bp.read_bytes()
                if _sha(body) == meta.get('sha256'):
                    meta = dict(meta)
                    meta['from_cache'] = True
                    return {'path': str(bp), 'meta': meta}

    started = _now()
    if is_forbidden(url):
        res = dict(final_url=url, status=None, headers={}, body=b'', chain=[], meta_refresh=None,
                   classification='ERROR', error='refused: forbidden host (R5)')
    else:
        res = _fetch(url, method, bytes(data) if data is not None else None, accept, content_type)
    body = res['body'] or b''
    ext = ext_for(res['headers'], body) if body else 'bin'
    meta = {
        'url': url,
        'final_url': res['final_url'],
        'http_status': res['status'],
        'headers': {k: res['headers'].get(k) for k in META_HEADERS},
        'fetched_at': started,
        'sha256': _sha(body),
        'classification': res['classification'],
        'record_id': record_id,
        'source': source,
        'method': method,
        'accept': accept,
        'request_sha256': req_sha,
        'user_agent': UA,
        'bytes': len(body),
        'redirect_chain': res['chain'],
        'meta_refresh': res['meta_refresh'],
        'error': res['error'],
    }

    dest.mkdir(parents=True, exist_ok=True)
    with ratelimit.file_lock('_httpraw_save'):
        existing = _existing(dest, source)
        n = None
        for en, bp, mp, emeta in existing:
            if _same_request(emeta, method, url, accept, req_sha):
                n = en
                # same request saved before (maybe with another extension): replace it
                for old in (bp, mp):
                    if old.name != f'{_stem(source, en)}.{ext}' and \
                            old.name != f'{_stem(source, en)}.{ext}.meta.json':
                        try:
                            old.unlink()
                        except FileNotFoundError:
                            pass
                break
        if n is None:
            used = {en for en, _, _, _ in existing}
            n = 1
            while n in used or any(dest.glob(f'{_stem(source, n)}.*')):
                n += 1
        body_path = dest / f'{_stem(source, n)}.{ext}'
        meta_path = dest / f'{body_path.name}.meta.json'
        _atomic_write(body_path, body)
        _atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, indent=1).encode('utf-8'))
    out = dict(meta)
    out['from_cache'] = False
    return {'path': str(body_path), 'meta': out}
