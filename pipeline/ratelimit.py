"""Cross-process per-host rate limit (R5). Owner: F3.

Every HTTP request in the pipeline goes through ``slot(host)``:

    with ratelimit.slot('api.crossref.org'):
        ...send one request...

``slot`` takes an exclusive lock on ``corpus/.ratelimit/<host>.lock`` (shared by
all processes on this machine), waits until the minimum gap since the previous
request to that host has passed, stamps the start time, and keeps the lock
until the request is finished. So the next request to the same host starts at
the earliest ``max(previous start + gap, previous end)``.

The lock directory can be moved with the environment variable
``SOTA_RATELIMIT_DIR`` (tests only); real runs always share ``corpus/.ratelimit``.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import contextlib
import os
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOCKDIR = pathlib.Path(os.environ.get('SOTA_RATELIMIT_DIR') or (ROOT / 'corpus' / '.ratelimit'))

UA = 'dva-sota-screening/1.0'

# Minimum gap in seconds between two requests to the same host (R5).
GAPS = {
    'arxiv.org': 3.0,
    'export.arxiv.org': 3.0,
    'api.semanticscholar.org': 1.1,
    'api.openalex.org': 0.2,
    'api.crossref.org': 0.2,
    'www.ebi.ac.uk': 0.2,
    'doi.org': 2.0,
}
DEFAULT_GAP = 2.0          # doi.org, publisher hosts and every host not listed above

_LOCK_OFFSET = 4096        # byte range used for the OS lock; the stamp lives at bytes 0..63
_STAMP_LEN = 64
_POLL = 0.05

_thread_locks = {}
_thread_locks_guard = threading.Lock()


def normalise_host(host):
    host = (host or '').strip().lower().rstrip('.')
    if host.startswith('[') and ']' in host:          # [::1]:8800
        return host[1:host.index(']')]
    if host.count(':') == 1:                          # host:port
        host = host.split(':', 1)[0]
    return host or 'unknown'


def gap_for(host):
    """The minimum gap for host. Subdomains of arxiv.org share arXiv's 3 s."""
    h = normalise_host(host)
    if h in GAPS:
        return GAPS[h]
    if h.endswith('.arxiv.org'):
        return GAPS['arxiv.org']
    return DEFAULT_GAP


def _lockfile(name):
    safe = ''.join(c if (c.isalnum() or c in '.-_') else '_' for c in name)
    d = pathlib.Path(LOCKDIR)
    d.mkdir(parents=True, exist_ok=True)
    return d / (safe + '.lock')


def _thread_lock(key):
    with _thread_locks_guard:
        lk = _thread_locks.get(key)
        if lk is None:
            lk = _thread_locks[key] = threading.Lock()
        return lk


if os.name == 'nt':
    import msvcrt

    def _os_lock(fd):
        while True:
            try:
                os.lseek(fd, _LOCK_OFFSET, 0)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(_POLL)

    def _os_unlock(fd):
        os.lseek(fd, _LOCK_OFFSET, 0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:  # pragma: no cover - the project runs on Windows
    import fcntl

    def _os_lock(fd):
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _os_unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(name):
    """Exclusive cross-process (and cross-thread) lock on LOCKDIR/<name>.lock.

    Yields the open file descriptor (positioned nowhere in particular)."""
    path = _lockfile(name)
    tl = _thread_lock(str(path))
    with tl:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0), 0o644)
        try:
            _os_lock(fd)
            try:
                yield fd
            finally:
                _os_unlock(fd)
        finally:
            os.close(fd)


def _read_stamp(fd):
    os.lseek(fd, 0, 0)
    raw = os.read(fd, _STAMP_LEN).split(b'\0')[0].strip()
    try:
        return float(raw) if raw else 0.0
    except ValueError:
        return 0.0


def _write_stamp(fd, t):
    os.lseek(fd, 0, 0)
    os.write(fd, f'{t:.6f}'.encode('ascii').ljust(_STAMP_LEN, b'\0'))


@contextlib.contextmanager
def slot(host):
    """Hold the per-host lock and the minimum gap for one request to host."""
    h = normalise_host(host)
    gap = gap_for(h)
    with file_lock(h) as fd:
        last = _read_stamp(fd)
        now = time.time()
        if last > now + 3600:            # corrupt or future stamp: ignore it
            last = 0.0
        wait = last + gap - now
        if wait > 0:
            time.sleep(wait)
        _write_stamp(fd, time.time())
        yield


def wait_turn(host):
    """Compatibility helper: wait for host's slot, then release it at once."""
    with slot(host):
        pass
