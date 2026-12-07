"""Local review server for the paper screening app.

Standard-library ThreadingHTTPServer on 127.0.0.1. One lock covers save, log and export.

Usage:
  python app/server.py PAPERS_FILE [--reviewer NAME] [--out DIR] [--port N] [--no-browser]

PAPERS_FILE is a .json, .csv, .tsv or .xlsx list of papers (see app/papers.py and README.md).
The review folder (default: <papers file name>_screening[_<reviewer>] next to the papers file)
holds decisions.json, decisions_log.jsonl and the exported screening_results.csv/.xlsx.

API:
  GET  /                -> app/index.html
  GET  /app/<file>      -> static files of the app folder (html, js, json, css, png, svg, ico)
  GET  /api/records     -> {records, decisions, export: {ok, message}, banner, reviewer, source}
  POST /api/decision    -> 200 {saved: true, export, decision} or 400 {error}
  POST /api/export      -> {ok, message}
  GET  /fig/<id>        -> the paper's figure image, if the papers file names one
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import argparse
import copy
import datetime
import errno
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import papers

APP_DIR = pathlib.Path(__file__).resolve().parent
ROOT = APP_DIR.parent

DECISIONS = ("include", "exclude", "unsure")
CODES = ("E1", "E2", "E3", "E4")
ANSWER_VALUES = ("yes", "no", "cant_tell")
QUESTIONS = ("S1", "S2", "S3")
POST_KEYS = {"record_id", "decision", "code", "notes", "answers", "override", "figure_opened"}
MAX_BODY = 256 * 1024
MAX_NOTES = 32767  # one Excel cell

LOCKED_MESSAGE = "Close the file in Excel; it will update on the next save"

# Only these fields of a paper are sent to the browser; every other column of the papers file
# (for example earlier screening results or AI suggestions) stays on the server.
SHOWN_FIELDS = ("title", "abstract", "authors", "year", "venue", "type", "doi", "keywords", "group")

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml; charset=utf-8",
    ".ico": "image/x-icon",
}
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
RECORD_ID_RE = papers.ID_RE

CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
)


def derive(answers):
    """The screening rules, the same as logic.derive in app/logic.js -> (decision, code, pending).

    pending is "E1orE4" when S1 is Can't tell and S2 is No (the reviewer picks E1 or E4)."""
    s1, s2, s3 = (answers.get(q) for q in QUESTIONS)
    if s1 == "no":
        return "exclude", "E2", None
    if s1 == "yes" and s2 == "no":
        return "exclude", "E4", None
    if s1 == "cant_tell" and s2 == "no":
        return "exclude", None, "E1orE4"
    if s1 is not None and s2 is not None and s3 == "no":
        return "exclude", "E3", None
    if s1 is not None and s2 is not None and s3 is not None:
        if s1 == "yes" and s2 == "yes" and s3 == "yes":
            return "include", None, None
        return "unsure", None, None
    return None, None, None


def _check_derived(answers, decision, code):
    """For a post with override false: the answers must be in order and stop at the first No,
    and decision/code must be what the screening rules give. -> error message or None."""
    seen_gap = False
    seen_no = False
    for q in QUESTIONS:
        a = answers.get(q)
        if a is None:
            seen_gap = True
            continue
        if seen_no:
            return f"answer {q} after a No (a No ends the questions)"
        if seen_gap:
            return f"answer {q} given before an earlier question was answered"
        if a == "no":
            seen_no = True
    exp_decision, exp_code, pending = derive(answers)
    if exp_decision is None:
        return "the answers give no decision yet; answer S1-S3 or make a direct decision (override)"
    if pending == "E1orE4":
        if decision != "exclude" or code not in ("E1", "E4"):
            return "these answers give exclude with E1 or E4; set override for a different decision"
        return None
    if decision != exp_decision or code != exp_code:
        want = exp_decision + (f" {exp_code}" if exp_code else "")
        return f"these answers give {want}; set override for a different decision"
    return None


class AlreadyRunning(Exception):
    """Another server holds the review folder's lock."""

    def __init__(self, info):
        super().__init__("another review server is already running on this review folder")
        self.info = info or {}


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_part(text):
    return re.sub(r"[^A-Za-z0-9_.\-]+", "_", text).strip("._") or "reviewer"


def make_config(papers_path, out=None, reviewer=None, port=8765, no_browser=False):
    """-> config dict. out defaults to <papers stem>_screening[_<reviewer>] next to the papers file."""
    pp = pathlib.Path(papers_path).expanduser().resolve()
    reviewer = (reviewer or "").strip() or None
    if out:
        out_dir = pathlib.Path(out).expanduser().resolve()
    else:
        name = f"{pp.stem}_screening" + (f"_{_safe_part(reviewer)}" if reviewer else "")
        out_dir = pp.parent / name
    return {
        "papers_path": pp,
        "out_dir": out_dir,
        "reviewer": reviewer,
        "port": int(port),
        "no_browser": bool(no_browser),
    }


def public_record(p, order):
    """The part of a paper the browser sees."""
    rec = {"record_id": p["id"], "order": order}
    for k in SHOWN_FIELDS:
        rec[k] = p.get(k)
    doi_url = f"https://doi.org/{urllib.parse.quote(p['doi'], safe='/:;()._-')}" if p.get("doi") else None
    rec["links"] = {"doi_url": doi_url, "url": p.get("url"), "pdf_url": p.get("pdf_url")}
    rec["figure"] = {"caption": p.get("figure_caption")} if p.get("figure") else None
    return rec


def get_export_function():
    import export  # app/export.py
    return export.export


# ---------------------------------------------------------------- single instance lock

class StateLock:
    def __init__(self, out_dir):
        self.path = pathlib.Path(out_dir) / "server.lock"
        self.fh = None

    def acquire(self):
        self.fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            return False
        return True

    def release(self):
        if self.fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.fh.close()
        self.fh = None


# ---------------------------------------------------------------- application state

class ReviewApp:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.out_dir = cfg["out_dir"]
        self.reviewer = cfg.get("reviewer")
        self.decisions_path = self.out_dir / "decisions.json"
        self.log_path = self.out_dir / "decisions_log.jsonl"
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self.papers, warnings = papers.load(cfg["papers_path"])  # PapersError stops the start
        self.records = [public_record(p, i) for i, p in enumerate(self.papers)]
        self.ids = {p["id"] for p in self.papers}
        self.figures = {p["id"]: p["figure"] for p in self.papers if p.get("figure")}

        banners = list(warnings)
        self.decisions, state_problem = self._load_decisions()
        if state_problem:
            banners.append(state_problem)
        orphans = sorted(k for k in self.decisions if k not in self.ids)
        if orphans:
            shown = ", ".join(orphans[:5]) + (" ..." if len(orphans) > 5 else "")
            banners.append(f"{len(orphans)} saved decision(s) are for ids that are not in the papers file "
                           f"({shown}); they stay in decisions.json but are not exported")
        self.banner = " · ".join(banners) if banners else None

        self.export_fn = get_export_function()
        if self._decided_count():
            # Catch up on an export that failed before a restart (e.g. file locked in Excel).
            self.export_status = self._run_export()
        else:
            self.export_status = {"ok": True, "message": "no decisions yet; nothing exported"}

    # -- state files

    def _decided_count(self):
        return sum(1 for v in self.decisions.values() if isinstance(v, dict) and v.get("decision"))

    def _load_decisions(self):
        if not self.decisions_path.is_file():
            return {}, None
        try:
            with open(self.decisions_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            return data, None
        except (OSError, ValueError) as exc:
            # Keep the unreadable file and rebuild from the append-only log.
            keep = self.decisions_path.with_name(
                f"decisions.unreadable-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
            try:
                shutil.copy2(self.decisions_path, keep)
            except OSError:
                pass
            rebuilt = self._replay_log()
            self._write_decisions(rebuilt)
            return rebuilt, (f"decisions.json was unreadable ({type(exc).__name__}); kept as {keep.name} "
                             f"and restored {len(rebuilt)} decision(s) from decisions_log.jsonl")

    def _replay_log(self):
        out = {}
        if not self.log_path.is_file():
            return out
        with open(self.log_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                rid = ev.get("record_id")
                if not rid:
                    continue
                if ev.get("new") is None:
                    out.pop(rid, None)
                else:
                    out[rid] = ev["new"]
        return out

    def _write_decisions(self, data):
        tmp = self.decisions_path.with_name(f".decisions.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        last = None
        for _ in range(10):  # a virus scanner or indexer may hold the file for a moment
            try:
                os.replace(tmp, self.decisions_path)
                return
            except PermissionError as exc:
                last = exc
                time.sleep(0.1)
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise last

    def _append_log(self, event):
        with open(self.log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _run_export(self):
        if self.export_fn is None:
            return dict(self.export_status)
        try:
            res = self.export_fn(copy.deepcopy(self.decisions), self.papers, self.out_dir, self.reviewer)
        except PermissionError:
            return {"ok": False, "message": LOCKED_MESSAGE}
        except Exception as exc:
            return {"ok": False, "message": f"export failed: {type(exc).__name__}: {exc}"}
        if not isinstance(res, dict):
            return {"ok": False, "message": "export returned no status"}
        return {"ok": bool(res.get("ok")), "message": str(res.get("message") or "")}

    # -- validation

    @staticmethod
    def _validate(body, ids):
        if not isinstance(body, dict):
            return None, "body must be a JSON object"
        extra = set(body) - POST_KEYS
        if extra:
            return None, f"unknown key(s): {', '.join(sorted(map(str, extra)))}"
        rid = body.get("record_id")
        if not isinstance(rid, str) or rid not in ids:
            return None, "unknown record_id"
        decision = body.get("decision")
        if decision not in DECISIONS:
            return None, f"decision must be one of {','.join(DECISIONS)}"
        code = body.get("code")
        if code == "":
            code = None
        if code is not None and code not in CODES:
            return None, f"code must be one of {','.join(CODES)} or null"
        if decision == "exclude" and code is None:
            return None, "exclude needs exactly one code (E1-E4)"
        if decision != "exclude" and code is not None:
            return None, f"{decision} must not have a code"
        notes = body.get("notes")
        if notes is not None and not isinstance(notes, str):
            return None, "notes must be text or null"
        if notes == "":
            notes = None
        if notes is not None and len(notes) > MAX_NOTES:
            return None, f"notes longer than {MAX_NOTES} characters"
        answers_in = body.get("answers")
        if answers_in is None:
            answers_in = {}
        if not isinstance(answers_in, dict):
            return None, "answers must be an object"
        bad = set(answers_in) - set(QUESTIONS)
        if bad:
            return None, f"unknown answer key(s): {', '.join(sorted(map(str, bad)))}"
        answers = {}
        for q in QUESTIONS:
            a = answers_in.get(q)
            if a is not None and a not in ANSWER_VALUES:
                return None, f"answer {q} must be one of {','.join(ANSWER_VALUES)} or null"
            answers[q] = a
        flags = {}
        for k in ("override", "figure_opened"):
            v = body.get(k, False)
            if v is None:
                v = False
            if not isinstance(v, bool):
                return None, f"{k} must be true or false"
            flags[k] = v
        if not flags["override"]:
            err = _check_derived(answers, decision, code)
            if err:
                return None, err
        return {"record_id": rid, "decision": decision, "code": code, "notes": notes,
                "answers": answers, "override": flags["override"],
                "figure_opened": flags["figure_opened"]}, None

    # -- operations

    def payload(self):
        with self.lock:
            return {
                "records": self.records,
                "decisions": copy.deepcopy(self.decisions),
                "export": dict(self.export_status),
                "banner": self.banner,
                "reviewer": self.reviewer,
                "source": self.cfg["papers_path"].name,
            }

    def save(self, body):
        """-> (http status, response dict)."""
        clean, err = self._validate(body, self.ids)
        if err:
            return 400, {"error": err}
        rid = clean.pop("record_id")
        with self.lock:
            old = self.decisions.get(rid)
            new = dict(clean)
            new["saved_at"] = now_iso()
            updated = dict(self.decisions)
            updated[rid] = new
            try:
                self._write_decisions(updated)
            except OSError as exc:
                return 500, {"error": f"could not write decisions.json: {type(exc).__name__}: {exc}"}
            self.decisions = updated
            log_error = None
            try:
                self._append_log({"at": new["saved_at"], "record_id": rid, "old": old, "new": new})
            except OSError as exc:
                log_error = f"decision saved, but the log line failed: {type(exc).__name__}"
            self.export_status = self._run_export()
            resp = {"saved": True, "export": dict(self.export_status), "decision": copy.deepcopy(new)}
            if log_error:
                resp["warning"] = log_error
            return 200, resp

    def export_now(self):
        with self.lock:
            self.export_status = self._run_export()
            return dict(self.export_status)

    def figure_path(self, rid):
        if not RECORD_ID_RE.match(rid or "") or rid not in self.ids:
            return None
        p = self.figures.get(rid)
        if not p:
            return None
        p = pathlib.Path(p)
        return p if p.is_file() and p.suffix.lower() in papers.IMAGE_TYPES else None

    def first_undecided(self):
        for r in self.records:
            d = self.decisions.get(r["record_id"])
            if not (isinstance(d, dict) and d.get("decision")):
                return r["record_id"]
        return None


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "ScreeningReview/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):  # quiet: no request lines in the console
        pass

    def _send(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _host_ok(self):
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if host not in allowed:
            return False
        origin = self.headers.get("Origin")
        if origin and origin.lower() not in {f"http://{h}" for h in allowed}:
            return False
        return True

    def _path(self):
        return urllib.parse.urlsplit(self.path).path

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "forbidden host"})
        path = self._path()
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/app/"):
            return self._static(urllib.parse.unquote(path[len("/app/"):]))
        if path == "/api/records":
            return self._json(200, self.app.payload())
        if path.startswith("/fig/"):
            rid = urllib.parse.unquote(path[len("/fig/"):])
            p = self.app.figure_path(rid)
            if p is None:
                return self._json(404, {"error": "no figure"})
            with open(p, "rb") as f:
                data = f.read()
            return self._send(200, data, papers.IMAGE_TYPES[p.suffix.lower()])
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        return self._json(404, {"error": "not found"})

    def _static(self, name):
        if not SAFE_NAME_RE.match(name or ""):
            return self._json(404, {"error": "not found"})
        ext = os.path.splitext(name)[1].lower()
        ctype = STATIC_TYPES.get(ext)
        if ctype is None:
            return self._json(404, {"error": "not found"})
        p = (APP_DIR / name).resolve()
        if p.parent != APP_DIR or not p.is_file():
            return self._json(404, {"error": "not found"})
        with open(p, "rb") as f:
            data = f.read()
        return self._send(200, data, ctype)

    def _read_body(self):
        """Read the whole request body (so the connection stays usable) -> bytes or None if too large."""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            return None
        return self.rfile.read(length) if length else b""

    def _read_json(self):
        raw = self._read_body()
        if raw is None:
            return None, "bad Content-Length or body too large"
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return None, "Content-Type must be application/json"
        if not raw:
            return None, "empty body"
        try:
            return json.loads(raw.decode("utf-8")), None
        except (UnicodeDecodeError, ValueError):
            return None, "body is not valid UTF-8 JSON"

    def do_POST(self):
        path = self._path()
        if path == "/api/decision":
            body, err = self._read_json()
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            if err:
                return self._json(400, {"error": err})
            status, resp = self.app.save(body)
            return self._json(status, resp)
        self._read_body()
        if not self._host_ok():
            return self._json(403, {"error": "forbidden host"})
        if path == "/api/export":
            return self._json(200, self.app.export_now())
        return self._json(404, {"error": "not found"})


class ReviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows SO_REUSEADDR would let two servers share a port

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # A browser that drops the connection (tab closed, Chrome killed, restart with a tab
        # open) is not a server fault: no traceback in the START_REVIEW console.
        exc_type = sys.exc_info()[0]
        if exc_type is not None and issubclass(
                exc_type, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _bind(start_port, attempts=50):
    last = None
    for port in range(start_port, start_port + attempts):
        try:
            return ReviewHTTPServer(("127.0.0.1", port), Handler)
        except OSError as exc:
            last = exc
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013) and \
                    getattr(exc, "winerror", None) not in (10048, 10013):
                raise
    raise OSError(f"no free port in {start_port}-{start_port + attempts - 1}: {last}")


def _read_server_json(state_dir):
    try:
        with open(pathlib.Path(state_dir) / "server.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_server_json(state_dir, info):
    path = pathlib.Path(state_dir) / "server.json"
    tmp = path.with_name(f".server.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False)
    os.replace(tmp, path)


class RunningServer:
    """A bound server plus its app state; start() serves in a thread (tests), main() in the foreground."""

    def __init__(self, cfg):
        self.cfg = cfg
        cfg["out_dir"].mkdir(parents=True, exist_ok=True)
        self.state_lock = StateLock(cfg["out_dir"])
        if not self.state_lock.acquire():
            raise AlreadyRunning(_read_server_json(cfg["out_dir"]))
        try:
            self.app = ReviewApp(cfg)
            self.httpd = _bind(cfg["port"])
        except BaseException:
            self.state_lock.release()
            raise
        self.httpd.app = self.app
        self.port = self.httpd.server_address[1]
        self.info = {"port": self.port, "pid": os.getpid(), "started_at": now_iso()}
        _write_server_json(cfg["out_dir"], self.info)
        self.thread = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/"

    def start(self):
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1},
                                       daemon=True)
        self.thread.start()
        return self

    def close(self):
        try:
            if self.thread is not None:
                self.httpd.shutdown()
                self.thread.join(timeout=5)
        finally:
            self.httpd.server_close()
            if _read_server_json(self.cfg["out_dir"]).get("pid") == os.getpid():
                try:
                    os.remove(pathlib.Path(self.cfg["out_dir"]) / "server.json")
                except OSError:
                    pass
            self.state_lock.release()


def open_browser(url):
    for chrome in CHROME_PATHS:
        if chrome and os.path.isfile(chrome):
            try:
                kwargs = {}
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | \
                        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen([chrome, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True, **kwargs)
                return "chrome"
            except OSError:
                break
    try:
        webbrowser.open(url)
        return "webbrowser"
    except Exception:
        return None


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="server.py",
        description="Screen papers (title and abstract) in the browser. Decisions are saved on every "
                    "Enter and exported to screening_results.csv/.xlsx.")
    p.add_argument("papers", help="papers file: .json, .csv, .tsv or .xlsx (see README.md)")
    p.add_argument("--reviewer", help="your name; written into the results and into the default folder name")
    p.add_argument("--out", help="review folder for decisions and results "
                                 "(default: <papers file name>_screening[_<reviewer>] next to the papers file)")
    p.add_argument("--port", type=int, default=8765, help="first port to try (default 8765)")
    p.add_argument("--no-browser", action="store_true", help="do not open the browser")
    return p.parse_args(argv)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    a = parse_args(sys.argv[1:] if argv is None else argv)
    cfg = make_config(a.papers, out=a.out, reviewer=a.reviewer, port=a.port, no_browser=a.no_browser)
    try:
        papers.load(cfg["papers_path"])  # check the file before a review folder is created
        srv = RunningServer(cfg)
    except AlreadyRunning as exc:
        port = exc.info.get("port")
        if port:
            url = f"http://127.0.0.1:{port}/"
            print(f"The review app is already running: {url}")
            if not cfg["no_browser"]:
                open_browser(url)
        else:
            print("Another review server holds the review folder lock; close it first.")
        return 0
    except papers.PapersError as exc:
        print(f"Cannot start: {exc}")
        return 1
    url = srv.url
    first = srv.app.first_undecided()
    open_url = url + (f"#{first}" if first else "")
    print(f"Paper screening app: {url}")
    print(f"Papers: {cfg['papers_path']} ({len(srv.app.papers)} papers)")
    print(f"Review folder: {cfg['out_dir']}")
    if srv.app.banner:
        print(f"WARNING: {srv.app.banner}")
    if not srv.app.export_status.get("ok"):
        print(f"Export: {srv.app.export_status.get('message')}")
    print("Keep this window open while you screen; close it (or press Ctrl+C) to stop.")
    sys.stdout.flush()
    if not cfg["no_browser"]:
        open_browser(open_url)
    try:
        srv.httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
