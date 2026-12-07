"""Tests for app/server.py (spec 7.12): temporary dirs, ports from 8800 up, SOTA_NO_BROWSER=1.

Export mode: the real app/export_xlsx.py when it exists and the docs are present (then the fixture
record ids are mapped onto real record ids, ids only, so the real export can match them), otherwise
the SOTA_EXPORT=stub stand-in. Setting SOTA_EXPORT=stub forces the stub.
No test reads, prints or compares an AI column; xlsx checks read columns A and the decision columns only.
"""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "pipeline"))
sys.path.insert(0, str(_HERE.parent / "app"))

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import server

ROOT = _HERE.parent
FIXTURE = ROOT / "tests" / "fixtures" / "corpus"
DOCS = (ROOT.parent / "docs").resolve()
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
WORKBOOK_NAMES = ("Screening_Myroslav.xlsx", "SpotCheck_Exclusions.xlsx")


def _real_export_available():
    if os.environ.get("SOTA_EXPORT", "").strip().lower() == "stub":
        return False
    if not (ROOT / "app" / "export_xlsx.py").is_file():
        return False
    if not all((DOCS / n).is_file() for n in WORKBOOK_NAMES):
        return False
    if not (ROOT / "corpus" / "records_input.json").is_file():
        return False
    try:
        import openpyxl  # noqa: F401
        import export_xlsx  # noqa: F401
    except Exception:
        return False
    return True


REAL_EXPORT = _real_export_available()
EXPORT_MODE = "real" if REAL_EXPORT else "stub"
_PORT_BASE = 8800 + (os.getpid() % 40) * 20  # spread parallel runs; the server moves on if busy


def sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def write_manifest(corpus_dir):
    corpus_dir = pathlib.Path(corpus_dir)
    files = [corpus_dir / "corpus.json"] + sorted((corpus_dir / "figures").rglob("*"))
    lines = [f"{sha256(p)}  {p.relative_to(corpus_dir).as_posix()}" for p in files if p.is_file()]
    (corpus_dir / "MANIFEST.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")


def real_id_map():
    """Fixture id -> a real record id of the same group (ids only), in display order."""
    with open(ROOT / "corpus" / "records_input.json", "r", encoding="utf-8") as f:
        recs = json.load(f)
    by_group = {}
    for r in recs:
        by_group.setdefault(r["group"], []).append(r["record_id"])
    for g in by_group:
        by_group[g].sort()
    with open(FIXTURE / "corpus.json", "r", encoding="utf-8") as f:
        fx = json.load(f)["records"]
    used = {g: 0 for g in by_group}
    mapping = {}
    for r in sorted(fx, key=lambda r: (server.GROUP_ORDER[r["group"]], r["record_id"])):
        g = r["group"]
        mapping[r["record_id"]] = by_group[g][used[g]]
        used[g] += 1
    return mapping


def make_corpus(dest, mutate=None, reverse=False, manifest=True):
    """Copy the fixture corpus to dest; optionally remap ids (real export), mutate records, reverse order."""
    dest = pathlib.Path(dest)
    shutil.copytree(FIXTURE, dest)
    with open(dest / "corpus.json", "r", encoding="utf-8") as f:
        data = json.load(f)
    if REAL_EXPORT:
        mapping = real_id_map()
        for r in data["records"]:
            r["record_id"] = mapping[r["record_id"]]
    if reverse:
        data["records"].reverse()
    if mutate:
        mutate(data)
    with open(dest / "corpus.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    if manifest:
        write_manifest(dest)
    return [r["record_id"] for r in data["records"]], data


class Env:
    """Temporary corpus/state/output dirs and an in-process server on a port >= 8800."""

    def __init__(self, corpus_dir=None, **corpus_kwargs):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sota_b1_"))
        self.corpus = self.tmp / "corpus"
        if corpus_dir is None:
            self.ids, self.data = make_corpus(self.corpus, **corpus_kwargs)
        else:
            self.corpus = pathlib.Path(corpus_dir)
            self.ids, self.data = [], None
        self.state = self.tmp / "state"
        self.output = self.tmp / "output"
        self.srv = None

    def cfg(self):
        return server.load_config({
            "SOTA_CORPUS_DIR": str(self.corpus), "SOTA_STATE_DIR": str(self.state),
            "SOTA_OUTPUT_DIR": str(self.output), "SOTA_DOCS_DIR": str(DOCS),
            "SOTA_PORT": str(_PORT_BASE), "SOTA_NO_BROWSER": "1",
            "SOTA_EXPORT": "stub" if EXPORT_MODE == "stub" else "",
        })

    def start(self):
        self.srv = server.RunningServer(self.cfg()).start()
        return self

    def stop(self):
        if self.srv is not None:
            self.srv.close()
            self.srv = None

    def cleanup(self):
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.srv.port}"

    def request(self, method, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        h = {"Content-Type": "application/json"} if data is not None else {}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()

    def get_json(self, path):
        status, headers, body = self.request("GET", path)
        return status, json.loads(body.decode("utf-8"))

    def post(self, body, path="/api/decision"):
        status, headers, raw = self.request("POST", path, body=body)
        return status, json.loads(raw.decode("utf-8"))

    def decisions_file(self):
        p = self.state / "decisions.json"
        if not p.exists():
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def log_lines(self):
        p = self.state / "decisions_log.jsonl"
        if not p.exists():
            return []
        with open(p, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]


def by_group(env, group):
    return [r["record_id"] for r in sorted(env.data["records"], key=server.sort_key) if r["group"] == group]


def xlsx_decision(path, sheet, dcol, rid):
    """Read (decision, code, notes) for rid from column A + the three decision columns only."""
    import openpyxl
    from openpyxl.utils import column_index_from_string
    c0 = column_index_from_string(dcol)
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        ws = wb[sheet]
        found = None
        for i, (a,) in enumerate(ws.iter_rows(min_row=3, min_col=1, max_col=1, values_only=True), start=3):
            if a == rid:
                found = i
                break
        if found is None:
            return "missing"
        vals = next(ws.iter_rows(min_row=found, max_row=found, min_col=c0, max_col=c0 + 2, values_only=True))
        return tuple(vals)
    finally:
        wb.close()


class ServerTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.docs_hashes_before = {n: sha256(DOCS / n) for n in WORKBOOK_NAMES if (DOCS / n).is_file()}

    @classmethod
    def tearDownClass(cls):
        after = {n: sha256(DOCS / n) for n in WORKBOOK_NAMES if (DOCS / n).is_file()}
        assert after == cls.docs_hashes_before, "docs/*.xlsx changed during the server tests (R4)"

    def setUp(self):
        self.envs = []

    def tearDown(self):
        for e in self.envs:
            e.cleanup()

    def env(self, **kw):
        e = Env(**kw)
        self.envs.append(e)
        return e.start()

    # ------------------------------------------------------------ startup

    def test_server_json_and_port(self):
        e = self.env()
        info = json.loads((e.state / "server.json").read_text(encoding="utf-8"))
        self.assertEqual(set(info), {"port", "pid", "started_at"})
        self.assertEqual(info["port"], e.srv.port)
        self.assertGreaterEqual(info["port"], 8800)
        self.assertNotEqual(info["port"], 8765)
        self.assertEqual(info["pid"], os.getpid())

    def test_records_payload_shape_and_utf8(self):
        e = self.env()
        status, headers, body = e.request("GET", "/api/records")
        self.assertEqual(status, 200)
        self.assertIn("charset=utf-8", headers["Content-Type"].lower())
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(set(data), {"records", "decisions", "export", "banner"})
        self.assertEqual(len(data["records"]), 12)
        self.assertEqual(data["decisions"], {})
        self.assertIsNone(data["banner"])
        self.assertEqual(set(data["export"]), {"ok", "message"})
        for r in data["records"]:
            self.assertLessEqual(set(r), set(server.RECORD_KEYS))
        # corpus text is passed through unchanged (same values as corpus.json)
        src = {r["record_id"]: r for r in e.data["records"]}
        for r in data["records"]:
            for f, entry in r["fields"].items():
                self.assertEqual(entry.get("value"), src[r["record_id"]]["fields"][f].get("value"))

    def test_order_shared_spotcheck_screening_by_id(self):
        e = self.env(reverse=True)  # corpus.json in reverse order: the server must sort
        _, data = e.get_json("/api/records")
        got = [(r["group"], r["record_id"]) for r in data["records"]]
        expected = sorted(got, key=lambda t: (server.GROUP_ORDER[t[0]], t[1]))
        self.assertEqual(got, expected)
        self.assertEqual([g for g, _ in got], ["shared"] * 3 + ["spotcheck"] * 5 + ["screening"] * 4)

    def test_banner_when_corpus_changed(self):
        e = self.env()
        self.assertIsNone(e.get_json("/api/records")[1]["banner"])
        e.stop()
        png = sorted((e.corpus / "figures").rglob("fig1.png"))[0]
        b = bytearray(png.read_bytes())
        b[-1] ^= 0x01
        png.write_bytes(bytes(b))
        e.start()
        status, data = e.get_json("/api/records")
        self.assertEqual(status, 200)  # it still starts
        self.assertIn(server.BANNER_CHANGED, data["banner"] or "")
        self.assertEqual(len(data["records"]), 12)

    def test_banner_when_corpus_json_edited(self):
        def mutate(d):
            d["records"][0]["fields"]["title"]["value"] += " x"
        e = Env(mutate=mutate)
        self.envs.append(e)
        write_manifest(e.corpus)  # manifest of the edited file ...
        with open(e.corpus / "corpus.json", "a", encoding="utf-8") as f:
            f.write("\n")  # ... then the file changes again
        e.start()
        self.assertIn(server.BANNER_CHANGED, e.get_json("/api/records")[1]["banner"] or "")

    def test_missing_corpus_still_starts(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sota_b1_empty_"))
        e = Env(corpus_dir=tmp / "nocorpus")
        self.envs.append(e)
        e.start()
        status, data = e.get_json("/api/records")
        self.assertEqual(status, 200)
        self.assertEqual(data["records"], [])
        self.assertTrue(data["banner"])
        shutil.rmtree(tmp, ignore_errors=True)

    # ------------------------------------------------------------ R3 / free text

    def test_payload_has_no_ai_columns_or_agent_free_text(self):
        sentinels = {}

        def mutate(d):
            for i, r in enumerate(d["records"]):
                for key in ("ai_suggestion", "ai_reason", "ai_questions", "ai_basis", "ai_exclusion_code",
                            "evidence", "notes"):
                    s = f"SENTINEL_{key}_{i}_7f3a"
                    sentinels[s] = key
                    r[key] = s
                r["fields"]["title"]["evidence"] = f"SENTINEL_fieldevidence_{i}_7f3a"
                r["fields"]["abstract"]["problem"] = f"SENTINEL_problem_{i}_7f3a"
                r["links"]["evidence"] = f"SENTINEL_linkevidence_{i}_7f3a"
                r["file_fields"]["ai_suggestion"] = f"SENTINEL_fileai_{i}_7f3a"
                if isinstance(r.get("figure"), dict):
                    r["figure"]["notes"] = f"SENTINEL_fignotes_{i}_7f3a"
                r["facts"]["ai_reason"] = f"SENTINEL_factsai_{i}_7f3a"
        e = self.env(mutate=mutate)
        status, headers, body = e.request("GET", "/api/records")
        text = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertNotIn("SENTINEL_", text)  # assert without printing the payload
        self.assertNotIn('"ai_', text)
        self.assertNotIn('"evidence"', text)
        data = json.loads(text)
        self.assertIsNone(data["banner"])

    # ------------------------------------------------------------ validation

    def test_invalid_posts_are_400_and_change_nothing(self):
        e = self.env()
        rid = e.ids[0]
        bad = [
            {"record_id": rid, "decision": "exclude", "code": None},          # exclude without code
            {"record_id": rid, "decision": "exclude"},                        # exclude, code missing
            {"record_id": rid, "decision": "exclude", "code": ""},            # exclude, empty code
            {"record_id": rid, "decision": "include", "code": "E2"},          # include with code
            {"record_id": rid, "decision": "unsure", "code": "E1"},           # unsure with code
            {"record_id": "R9999", "decision": "include"},                    # unknown id
            {"record_id": None, "decision": "include"},
            {"decision": "include"},
            {"record_id": rid, "decision": "maybe"},                          # outside the list
            {"record_id": rid, "decision": "Include"},
            {"record_id": rid, "decision": None},
            {"record_id": rid, "decision": "exclude", "code": "E5"},
            {"record_id": rid, "decision": "exclude", "code": "e2"},
            {"record_id": rid, "decision": "include", "answers": {"S1": "maybe"}},
            {"record_id": rid, "decision": "include", "answers": {"S4": "yes"}},
            {"record_id": rid, "decision": "include", "answers": ["yes"]},
            {"record_id": rid, "decision": "include", "override": "yes"},
            {"record_id": rid, "decision": "include", "figure_opened": 1},
            {"record_id": rid, "decision": "include", "notes": 5},
            {"record_id": rid, "decision": "include", "extra": 1},
            {"record_id": rid, "decision": "include", "notes": "x" * 40000},
            [rid, "include"],
        ]
        for body in bad:
            with self.subTest(body=str(body)[:80]):
                status, resp = e.post(body)
                self.assertEqual(status, 400)
                self.assertIn("error", resp)
        # malformed bodies
        for raw, ctype in ((b"{not json", "application/json"), (b"\xff\xfe", "application/json"),
                           (json.dumps({"record_id": rid, "decision": "include"}).encode(), "text/plain")):
            status, _, _ = e.request("POST", "/api/decision", raw=raw, headers={"Content-Type": ctype})
            self.assertEqual(status, 400)
        self.assertIsNone(e.decisions_file())
        self.assertEqual(e.log_lines(), [])
        self.assertFalse(any(e.output.glob("*.xlsx")))

    def test_non_override_post_must_match_section3_rules(self):
        e = self.env()
        rid = e.ids[0]
        Y, N, C = "yes", "no", "cant_tell"
        bad = [
            # override false (explicit or by default) but the decision is not what the answers give
            {"decision": "include", "answers": {"S1": N}, "override": False},
            {"decision": "exclude", "code": "E1", "answers": {"S1": Y, "S2": Y, "S3": Y}, "override": False},
            {"decision": "exclude", "code": "E2", "answers": {"S1": N, "S2": Y, "S3": Y}, "override": False},
            {"decision": "unsure", "answers": {}},
            # answers out of order, or after a No
            {"decision": "include", "answers": {"S1": None, "S2": Y, "S3": Y}},
            {"decision": "include", "answers": {"S1": Y, "S2": None, "S3": Y}},
            {"decision": "exclude", "code": "E2", "answers": {"S1": N, "S2": N, "S3": None}},
            {"decision": "exclude", "code": "E4", "answers": {"S1": Y, "S2": N, "S3": N}},
            # wrong code for the derived exclude
            {"decision": "exclude", "code": "E3", "answers": {"S1": N}},
            {"decision": "exclude", "code": "E4", "answers": {"S1": Y, "S2": Y, "S3": N}},
            # S1 Can't tell + S2 No: only E1 or E4
            {"decision": "exclude", "code": "E2", "answers": {"S1": C, "S2": N}},
            {"decision": "unsure", "answers": {"S1": C, "S2": N}},
            # not all answered, no No: no decision yet
            {"decision": "include", "answers": {"S1": Y, "S2": Y}},
            {"decision": "include"},
        ]
        for body in bad:
            body = dict(body, record_id=rid)
            with self.subTest(body=str(body)[:100]):
                status, resp = e.post(body)
                self.assertEqual(status, 400, resp)
                self.assertIn("error", resp)
        self.assertIsNone(e.decisions_file())
        self.assertEqual(e.log_lines(), [])

        good = [
            {"decision": "exclude", "code": "E2", "answers": {"S1": N, "S2": None, "S3": None}},
            {"decision": "exclude", "code": "E4", "answers": {"S1": Y, "S2": N}},
            {"decision": "exclude", "code": "E1", "answers": {"S1": C, "S2": N}},
            {"decision": "exclude", "code": "E4", "answers": {"S1": C, "S2": N}},
            {"decision": "exclude", "code": "E3", "answers": {"S1": C, "S2": Y, "S3": N}},
            {"decision": "include", "answers": {"S1": Y, "S2": Y, "S3": Y}, "override": False},
            {"decision": "unsure", "answers": {"S1": Y, "S2": C, "S3": Y}},
            # a direct decision (override) keeps whatever answers there are
            {"decision": "include", "answers": {"S1": N}, "override": True},
            {"decision": "unsure", "answers": {}, "override": True},
            {"decision": "exclude", "code": "E1", "answers": {"S1": Y, "S2": Y, "S3": Y}, "override": True},
        ]
        for body in good:
            body = dict(body, record_id=rid)
            with self.subTest(body=str(body)[:100]):
                status, resp = e.post(body)
                self.assertEqual(status, 200, resp)
                self.assertEqual(e.decisions_file()[rid]["decision"], body["decision"])
        self.assertEqual(len(e.log_lines()), len(good))

    def test_server_derive_matches_section3_table(self):
        vals = (None, "yes", "no", "cant_tell")
        n = 0
        for s1 in vals:
            for s2 in vals:
                for s3 in vals:
                    a = {"S1": s1, "S2": s2, "S3": s3}
                    # independent statement of the section 3 table
                    if s1 == "no":
                        want = ("exclude", "E2", None)
                    elif s1 == "yes" and s2 == "no":
                        want = ("exclude", "E4", None)
                    elif s1 == "cant_tell" and s2 == "no":
                        want = ("exclude", None, "E1orE4")
                    elif s1 in ("yes", "cant_tell") and s2 in ("yes", "cant_tell") and s3 == "no":
                        want = ("exclude", "E3", None)
                    elif (s1, s2, s3) == ("yes", "yes", "yes"):
                        want = ("include", None, None)
                    elif None not in (s1, s2, s3):
                        want = ("unsure", None, None)
                    else:
                        want = (None, None, None)
                    with self.subTest(answers=a):
                        self.assertEqual(server.derive(a), want)
                    n += 1
        self.assertEqual(n, 64)

    def test_dropped_connection_prints_no_traceback(self):
        import contextlib
        import io
        e = self.env()
        for exc in (ConnectionResetError(10054, "reset"), ConnectionAbortedError(10053, "aborted"),
                    BrokenPipeError(32, "pipe")):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                try:
                    raise exc
                except OSError:
                    e.srv.httpd.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(buf.getvalue(), "", type(exc).__name__)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            try:
                raise ValueError("other")
            except ValueError:
                e.srv.httpd.handle_error(None, ("127.0.0.1", 1))
        self.assertIn("ValueError", buf.getvalue())  # other errors are still reported

    # ------------------------------------------------------------ saving

    def test_valid_post_updates_json_log_and_both_xlsx(self):
        e = self.env()
        shared, spot = by_group(e, "shared")[0], by_group(e, "spotcheck")[0]
        body = {"record_id": shared, "decision": "exclude", "code": "E2", "notes": "=Q1: note",
                "answers": {"S1": "no", "S2": None, "S3": None}, "override": False, "figure_opened": True}
        status, resp = e.post(body)
        self.assertEqual(status, 200, resp)
        self.assertIs(resp["saved"], True)
        self.assertEqual(set(resp["export"]), {"ok", "message"})
        self.assertTrue(resp["export"]["ok"], resp["export"]["message"])
        dec = e.decisions_file()
        self.assertEqual(set(dec), {shared})
        saved = dec[shared]
        self.assertEqual(set(saved), {"decision", "code", "notes", "answers", "override", "figure_opened", "saved_at"})
        self.assertEqual((saved["decision"], saved["code"], saved["notes"]), ("exclude", "E2", "=Q1: note"))
        self.assertEqual(saved["answers"], {"S1": "no", "S2": None, "S3": None})
        self.assertIs(saved["figure_opened"], True)
        log = e.log_lines()
        self.assertEqual(len(log), 1)
        self.assertEqual(set(log[0]), {"at", "record_id", "old", "new"})
        self.assertEqual((log[0]["record_id"], log[0]["old"], log[0]["new"]), (shared, None, saved))
        files = {n: e.output / n for n in WORKBOOK_NAMES}
        for p in files.values():
            self.assertTrue(p.is_file())
        def stamp(p):  # the export replaces each file (temp file + os.replace) on every save
            st = p.stat()
            return (st.st_ino, st.st_mtime_ns, sha256(p))
        h1 = {n: stamp(p) for n, p in files.items()}

        status, resp = e.post({"record_id": spot, "decision": "include", "code": None, "notes": None,
                               "answers": {"S1": "yes", "S2": "yes", "S3": "yes"}})
        self.assertEqual(status, 200, resp)
        self.assertTrue(resp["export"]["ok"], resp["export"]["message"])
        h2 = {n: stamp(p) for n, p in files.items()}
        for n in WORKBOOK_NAMES:
            self.assertNotEqual(h1[n], h2[n], n)
        log = e.log_lines()
        self.assertEqual(len(log), 2)
        self.assertEqual(e.decisions_file()[spot]["answers"], {"S1": "yes", "S2": "yes", "S3": "yes"})
        self.assertIs(e.decisions_file()[spot]["override"], False)

        _, data = e.get_json("/api/records")
        self.assertEqual(set(data["decisions"]), {shared, spot})
        self.assertTrue(data["export"]["ok"])

        if REAL_EXPORT:
            self.assertEqual(xlsx_decision(files["Screening_Myroslav.xlsx"], "Screening_Myroslav", "K", shared),
                             ("exclude", "E2", "=Q1: note"))
            self.assertEqual(xlsx_decision(files["SpotCheck_Exclusions.xlsx"], "Myroslav", "M", spot),
                             ("include", None, None))

        # change of mind: the log keeps old -> new
        status, resp = e.post({"record_id": shared, "decision": "unsure", "code": None, "override": True})
        self.assertEqual(status, 200)
        log = e.log_lines()
        self.assertEqual(log[-1]["old"]["decision"], "exclude")
        self.assertEqual(log[-1]["new"]["decision"], "unsure")
        self.assertIsNone(e.decisions_file()[shared]["code"])
        if REAL_EXPORT:
            self.assertEqual(xlsx_decision(files["Screening_Myroslav.xlsx"], "Screening_Myroslav", "K", shared),
                             ("unsure", None, None))

    def test_double_post_is_serialised(self):
        e = self.env()
        rid = e.ids[0]
        n_threads, per = 4, 3
        barrier = threading.Barrier(n_threads)
        results = []

        def worker(k):
            barrier.wait()
            for j in range(per):
                code = ("E1", "E2", "E3", "E4")[(k + j) % 4]
                results.append(e.post({"record_id": rid, "decision": "exclude", "code": code,
                                       "notes": f"t{k}-{j}", "override": True})[0])
        threads = [threading.Thread(target=worker, args=(k,)) for k in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        self.assertEqual(results, [200] * (n_threads * per))
        log = e.log_lines()
        self.assertEqual(len(log), n_threads * per)
        self.assertIsNone(log[0]["old"])
        for prev, cur in zip(log, log[1:]):
            self.assertEqual(cur["old"], prev["new"])  # each save saw the previous one
        self.assertEqual(e.decisions_file()[rid], log[-1]["new"])
        self.assertEqual(sorted(x["new"]["notes"] for x in log),
                         sorted(f"t{k}-{j}" for k in range(n_threads) for j in range(per)))
        self.assertTrue(e.get_json("/api/records")[1]["export"]["ok"])

    def test_restart_keeps_state(self):
        e = self.env()
        rid = by_group(e, "screening")[0]
        status, _ = e.post({"record_id": rid, "decision": "include", "answers": {"S1": "yes", "S2": "yes", "S3": "yes"}})
        self.assertEqual(status, 200)
        before = e.decisions_file()
        e.stop()
        e.start()
        _, data = e.get_json("/api/records")
        self.assertEqual(data["decisions"], before)
        status, _ = e.post({"record_id": rid, "decision": "unsure", "override": True})
        self.assertEqual(status, 200)
        log = e.log_lines()
        self.assertEqual(len(log), 2)
        self.assertEqual(log[1]["old"], before[rid])

    def test_unreadable_decisions_json_is_rebuilt_from_log(self):
        e = self.env()
        rid = e.ids[1]
        e.post({"record_id": rid, "decision": "exclude", "code": "E3", "override": True})
        e.stop()
        (e.state / "decisions.json").write_text("{broken", encoding="utf-8")
        e.start()
        _, data = e.get_json("/api/records")
        self.assertEqual(data["decisions"][rid]["code"], "E3")
        self.assertIn("decisions_log.jsonl", data["banner"] or "")
        self.assertTrue(list(e.state.glob("decisions.unreadable-*.json")))

    def test_second_instance_on_same_state_is_refused(self):
        e = self.env()
        with self.assertRaises(server.AlreadyRunning) as cm:
            server.RunningServer(e.cfg())
        self.assertEqual(cm.exception.info.get("port"), e.srv.port)

    @unittest.skipUnless(os.name == "nt", "file locking as in Excel is Windows behaviour")
    def test_locked_xlsx_keeps_json_and_flags_export(self):
        e = self.env()
        a, b = e.ids[0], e.ids[4]
        self.assertEqual(e.post({"record_id": a, "decision": "include", "override": True})[0], 200)
        target = e.output / "Screening_Myroslav.xlsx"
        self.assertTrue(target.is_file())
        before = sha256(target)
        with open(target, "rb"):  # held open: os.replace onto it fails, as with Excel
            status, resp = e.post({"record_id": b, "decision": "exclude", "code": "E4", "override": True})
            self.assertEqual(status, 200)
            self.assertIs(resp["saved"], True)
            self.assertFalse(resp["export"]["ok"])
            self.assertIn("Excel", resp["export"]["message"])
            self.assertEqual(e.decisions_file()[b]["code"], "E4")
            self.assertFalse(e.get_json("/api/records")[1]["export"]["ok"])
        self.assertEqual(sha256(target), before)
        st, _, raw = e.request("POST", "/api/export", raw=b"{}")
        res = json.loads(raw.decode("utf-8"))
        self.assertEqual(st, 200)
        self.assertEqual(set(res), {"ok", "message"})
        self.assertTrue(res["ok"], res["message"])
        self.assertNotEqual(sha256(target), before)
        self.assertTrue(e.get_json("/api/records")[1]["export"]["ok"])
        if REAL_EXPORT:
            self.assertEqual(xlsx_decision(e.output / "SpotCheck_Exclusions.xlsx", "Myroslav", "M", b),
                             ("exclude", "E4", None))

    def test_export_endpoint(self):
        e = self.env()
        st, headers, raw = e.request("POST", "/api/export")
        self.assertEqual(st, 200)
        self.assertIn("charset=utf-8", headers["Content-Type"].lower())
        self.assertEqual(set(json.loads(raw.decode("utf-8"))), {"ok", "message"})

    # ------------------------------------------------------------ static files, figures, hosts

    def test_static_and_figures(self):
        e = self.env()
        st, headers, body = e.request("GET", "/")
        if (ROOT / "app" / "index.html").is_file():
            self.assertEqual(st, 200)
            self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
            self.assertEqual(body, (ROOT / "app" / "index.html").read_bytes())
        else:
            self.assertEqual(st, 404)
        for name in ("server.py", "export_xlsx.py", "..%2Fcorpus%2Fcorpus.json", "%2E%2E/README.md",
                     "../tests/test_server.py", "nonexistent.js"):
            st, _, _ = e.request("GET", "/app/" + name)
            self.assertEqual(st, 404, name)
        if (ROOT / "app" / "lexicon.json").is_file():
            st, headers, _ = e.request("GET", "/app/lexicon.json")
            self.assertEqual(st, 200)
            self.assertIn("charset=utf-8", headers["Content-Type"])
        with_fig = [r for r in sorted(e.data["records"], key=server.sort_key) if r.get("figure")]
        no_fig = [r for r in e.data["records"] if not r.get("figure")]
        r = with_fig[0]
        st, headers, body = e.request("GET", "/fig/" + r["record_id"])
        self.assertEqual(st, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(body, (e.corpus / r["figure"]["png"]).read_bytes())
        self.assertEqual(st, 200)
        for rid in (no_fig[0]["record_id"], "R9999", "..%2Fcorpus.json"):
            st, _, _ = e.request("GET", "/fig/" + rid)
            self.assertEqual(st, 404, rid)

    def test_foreign_host_and_origin_refused(self):
        e = self.env()
        st, _, _ = e.request("GET", "/api/records", headers={"Host": "evil.example"})
        self.assertEqual(st, 403)
        st, _, _ = e.request("POST", "/api/decision", body={"record_id": e.ids[0], "decision": "include"},
                             headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        self.assertIsNone(e.decisions_file())
        st, _, _ = e.request("GET", "/api/records", headers={"Host": f"localhost:{e.srv.port}"})
        self.assertEqual(st, 200)

    def test_config_defaults(self):
        cfg = server.load_config({})
        self.assertEqual(cfg["corpus_dir"], (ROOT / "corpus").resolve())
        self.assertEqual(cfg["state_dir"], (ROOT / "state").resolve())
        self.assertEqual(cfg["output_dir"], (ROOT / "output").resolve())
        self.assertEqual(cfg["docs_dir"], DOCS)
        self.assertEqual(cfg["port"], 8765)
        self.assertFalse(cfg["no_browser"])
        self.assertEqual(cfg["export_mode"], "real")

    def test_start_review_bat(self):
        text = (ROOT / "START_REVIEW.bat").read_text(encoding="utf-8")
        self.assertIn("set PYTHONUTF8=1", text)
        self.assertIn(r'"%~dp0.venv\Scripts\python.exe"', text)
        self.assertIn(r'-I "%~dp0app\server.py"', text)


@unittest.skipUnless(VENV_PY.is_file(), "venv missing")
class SubprocessTests(unittest.TestCase):
    """Runs app/server.py as START_REVIEW.bat does (venv python -X utf8 -I) and stops it again."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sota_b1_proc_"))
        make_corpus(self.tmp / "corpus")
        self.env = dict(os.environ)
        self.env.update({
            "SOTA_CORPUS_DIR": str(self.tmp / "corpus"), "SOTA_STATE_DIR": str(self.tmp / "state"),
            "SOTA_OUTPUT_DIR": str(self.tmp / "output"), "SOTA_DOCS_DIR": str(DOCS),
            "SOTA_PORT": str(_PORT_BASE + 10), "SOTA_NO_BROWSER": "1",
            "SOTA_EXPORT": "" if REAL_EXPORT else "stub",
        })
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            self._kill(p)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _kill(self, proc, server_pid=None):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            pass
        if proc.stdout is not None:
            proc.stdout.close()
        if server_pid and server_pid != proc.pid:
            try:
                os.kill(server_pid, 9)
            except OSError:
                pass

    def _launch(self):
        p = subprocess.Popen([str(VENV_PY), "-X", "utf8", "-I", str(ROOT / "app" / "server.py")],
                             env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def _wait_info(self, proc, timeout=60):
        path = self.tmp / "state" / "server.json"
        end = time.time() + timeout
        while time.time() < end:
            if path.exists():
                try:
                    info = json.loads(path.read_text(encoding="utf-8"))
                    with urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/api/records", timeout=10) as r:
                        if r.status == 200:
                            return info
                except (ValueError, OSError):
                    pass
            if proc.poll() is not None:
                self.fail(f"server exited early with {proc.returncode}")
            time.sleep(0.2)
        self.fail("server did not start")

    def test_main_runs_and_stops(self):
        p = self._launch()
        info = self._wait_info(p)
        self.assertGreaterEqual(info["port"], 8800)
        # a second launch on the same state exits cleanly and does not start another server
        p2 = self._launch()
        out, _ = p2.communicate(timeout=60)
        self.assertEqual(p2.returncode, 0)
        self.assertIn(f"127.0.0.1:{info['port']}", out.decode("utf-8", "replace"))
        self._kill(p, info["pid"])
        time.sleep(0.5)
        with self.assertRaises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/api/records", timeout=3)


if __name__ == "__main__":
    unittest.main()
