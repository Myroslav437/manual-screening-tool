"""Shared HTTP layer for fetch.py and figures.py (verify_fetch.py has its own).

Every hop of a redirect chain waits for its host's slot (ratelimit.py).
Responses are classified; a BLOCKED response is saved and never worked around (R5).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import hashlib
import html
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import ratelimit

UA = ratelimit.UA
MAX_BYTES = 40 * 1024 * 1024
BACKOFF = [5, 10, 20, 40, 60]
KEEP_HEADERS = ('content-type', 'content-length', 'location', 'x-amzn-waf-action', 'cf-mitigated',
                'server', 'retry-after', 'last-modified', 'etag', 'content-disposition', 'refresh')
FORBIDDEN_HOSTS = ('scopus.com',)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


class Resp:
    def __init__(self):
        self.url = None
        self.final_url = None
        self.status = None
        self.headers = {}
        self.body = b''
        self.chain = []
        self.classification = None
        self.error = None


def _host(url):
    return (urllib.parse.urlsplit(url).hostname or '').lower()


def _is_forbidden(url):
    h = _host(url)
    return any(h == f or h.endswith('.' + f) for f in FORBIDDEN_HOSTS)


def _one(url, method='GET', data=None, accept=None, ctype=None, timeout=60):
    """One request without redirects. Returns (status, headers(lower), body) or raises."""
    hdrs = {'User-Agent': UA, 'Accept': accept or '*/*'}
    if ctype:
        hdrs['Content-Type'] = ctype
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    ratelimit.wait_turn(_host(url))
    try:
        r = _OPENER.open(req, timeout=timeout)
        status, headers, fp = r.status, r.headers, r
    except urllib.error.HTTPError as e:
        status, headers, fp = e.code, e.headers, e
    h = {k.lower(): v for k, v in headers.items()}
    body = b''
    if fp is not None:
        try:
            body = fp.read(MAX_BYTES + 1)
        except Exception:
            body = b''
        finally:
            try:
                fp.close()
            except Exception:
                pass
    return status, h, body


_TITLE_RE = re.compile(rb'<title[^>]*>(.*?)</title>', re.I | re.S)
_REFRESH_RE = re.compile(rb'<meta[^>]+http-equiv\s*=\s*["\']?refresh["\']?[^>]*>', re.I)
_CONTENT_RE = re.compile(rb'content\s*=\s*["\']([^"\']*)["\']', re.I)


def page_title(body):
    m = _TITLE_RE.search(body[:200000])
    if not m:
        return ''
    try:
        return html.unescape(m.group(1).decode('utf-8', 'replace')).strip()
    except Exception:
        return ''


def classify(status, headers, body):
    waf = (headers.get('x-amzn-waf-action') or '').lower()
    cf = (headers.get('cf-mitigated') or '').lower()
    if status == 202 and waf == 'challenge':
        return 'BLOCKED'
    if status in (403, 503) and cf == 'challenge':
        return 'BLOCKED'
    ctype = (headers.get('content-type') or '').lower()
    if 'html' in ctype or body[:200].lstrip().lower().startswith((b'<!doctype html', b'<html')):
        if page_title(body).lower().startswith('just a moment'):
            return 'BLOCKED'
    if 200 <= status < 300:
        return 'OK'
    if status in (404, 410):
        return 'NOT_FOUND'
    if status == 403:
        return 'FORBIDDEN'
    return f'HTTP_{status}'


def meta_refresh_target(body, base):
    m = _REFRESH_RE.search(body[:200000])
    if not m:
        return None
    c = _CONTENT_RE.search(m.group(0))
    if not c:
        return None
    val = html.unescape(c.group(1).decode('utf-8', 'replace'))
    mm = re.search(r'url\s*=\s*[\'"]?([^\'"]+)', val, re.I)
    if not mm:
        return None
    return urllib.parse.urljoin(base, mm.group(1).strip())


def get(url, method='GET', data=None, accept=None, ctype=None, follow_refresh=False, max_hops=12):
    """Fetch url following redirects by hand; back off on 429/503 (not on a challenge)."""
    resp = Resp()
    resp.url = url
    cur = url
    refreshed = False
    hops = 0
    while True:
        if _is_forbidden(cur):
            resp.final_url, resp.classification, resp.error = cur, 'SKIPPED_FORBIDDEN_HOST', 'scopus'
            return resp
        attempt = 0
        while True:
            try:
                status, h, body = _one(cur, method=method, data=data, accept=accept, ctype=ctype)
                err = None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
                status, h, body, err = None, {}, b'', f'{type(e).__name__}: {str(e)[:120]}'
            retry = False
            if err is not None:
                retry = attempt < 2
            elif status in (429, 503) and classify(status, h, body) != 'BLOCKED':
                retry = attempt < len(BACKOFF)
            if not retry:
                break
            ra = h.get('retry-after') if h else None
            wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            if ra and ra.isdigit():
                wait = max(wait, min(int(ra), 60))
            time.sleep(wait)
            attempt += 1
        resp.chain.append({'url': cur, 'status': status, 'error': err})
        if err is not None:
            resp.final_url, resp.classification, resp.error = cur, 'UNREACHABLE', err
            return resp
        if status in (429, 503) and classify(status, h, body) != 'BLOCKED':
            resp.final_url, resp.status, resp.headers, resp.body = cur, status, h, body
            resp.classification = 'UNREACHABLE'
            return resp
        if status in (301, 302, 303, 307, 308) and h.get('location') and hops < max_hops:
            nxt = urllib.parse.urljoin(cur, h['location'])
            if status == 303:
                method, data, ctype = 'GET', None, None
            cur = nxt
            hops += 1
            continue
        cls = classify(status, h, body)
        if follow_refresh and not refreshed and cls == 'OK' and len(body) < 200000:
            tgt = meta_refresh_target(body, cur)
            if tgt and tgt != cur:
                resp.chain[-1]['meta_refresh'] = tgt
                refreshed = True
                cur = tgt
                hops += 1
                continue
        if len(body) > MAX_BYTES:
            body = body[:MAX_BYTES]
            cls = 'TOO_LARGE'
        resp.final_url, resp.status, resp.headers, resp.body, resp.classification = cur, status, h, body, cls
        return resp


def ext_for(resp, default='bin'):
    ct = (resp.headers.get('content-type') or '').lower()
    b = resp.body[:16].lstrip()
    if 'pdf' in ct or b.startswith(b'%PDF'):
        return 'pdf'
    if 'json' in ct:
        return 'json'
    if 'xml' in ct and 'html' not in ct:
        return 'xml'
    if 'html' in ct or b.lower().startswith((b'<!doctype', b'<html')):
        return 'html'
    if ct.startswith('image/png'):
        return 'png'
    if ct.startswith(('image/jpeg', 'image/jpg')):
        return 'jpg'
    if ct.startswith('image/gif'):
        return 'gif'
    if ct.startswith('image/webp'):
        return 'webp'
    return default


def save(resp, path_no_ext, ext=None):
    """Save body to <path>.<ext> and a sidecar <path>.<ext>.meta.json. Returns the body path."""
    ext = ext or ext_for(resp)
    p = pathlib.Path(f'{path_no_ext}.{ext}')
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.part')
    tmp.write_bytes(resp.body or b'')
    tmp.replace(p)
    meta = {
        'url': resp.url,
        'final_url': resp.final_url,
        'http_status': resp.status,
        'headers_subset': {k: resp.headers.get(k) for k in KEEP_HEADERS if resp.headers.get(k) is not None},
        'fetched_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'sha256': hashlib.sha256(resp.body or b'').hexdigest(),
        'classification': resp.classification,
        'chain': resp.chain,
        'error': resp.error,
        'bytes': len(resp.body or b''),
    }
    mp = p.with_name(p.name + '.meta.json')
    mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding='utf-8')
    return p
