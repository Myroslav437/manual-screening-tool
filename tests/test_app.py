"""Tests for app/papers.py, app/export.py and app/server.py.

Run from the repository folder:  python -m unittest discover -s tests -v
Excel checks are skipped when openpyxl is not installed.
"""
import sys, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
ROOT = _HERE.parent
sys.path.insert(0, str(ROOT / "app"))

import csv
import json
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request

import export
import papers
import server

EXAMPLES = ROOT / "examples"
try:
    import openpyxl  # noqa: F401
    HAVE_XLSX = True
except ImportError:
    HAVE_XLSX = False

# 1x1 transparent PNG
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


class TempDir(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="screening-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        p = self.tmp / name
        p.write_text(text, encoding="utf-8")
        return p


class LoadPapers(TempDir):
    def test_example_files_give_the_same_papers(self):
        base, _ = papers.load(EXAMPLES / "papers.json")
        other, _ = papers.load(EXAMPLES / "papers_scopus_style.csv")
        keys = ("id", "title", "abstract", "authors", "year", "venue", "doi", "keywords")
        self.assertEqual([{k: p[k] for k in keys} for p in base], [{k: p[k] for k in keys} for p in other])
        self.assertEqual(len(base), 5)
        self.assertEqual(base[0]["authors"], "Ada Example; Ben Placeholder")
        self.assertEqual(base[0]["year"], "2024")
        self.assertIsNone(base[4]["abstract"])

    @unittest.skipUnless(HAVE_XLSX, "openpyxl not installed")
    def test_example_xlsx(self):
        base, _ = papers.load(EXAMPLES / "papers.json")
        ps, warnings = papers.load(EXAMPLES / "papers.xlsx")
        self.assertEqual(warnings, [])
        self.assertEqual([p["id"] for p in ps], [p["id"] for p in base])
        self.assertEqual([p["title"] for p in ps], [p["title"] for p in base])
        self.assertEqual([p["year"] for p in ps], [p["year"] for p in base])  # 2024.0 -> "2024"
        self.assertEqual(ps[0]["group"], "pilot")

    def test_aliases_and_cleanup(self):
        f = self.write("wos.tsv", "UT\tTI\tAB\tAU\tPY\tSO\tDI\n"
                                  "WOS:1\tA title\tAn abstract\tDoe, J; Roe, R\t2020\tSome Journal\thttps://doi.org/10.1/x\n")
        with self.assertRaises(papers.PapersError):  # "WOS:1" has a colon: not a valid id
            papers.load(f)
        f = self.write("wos.tsv", "UT\tTI\tAB\tAU\tPY\tSO\tDI\n"
                                  "WOS-1\tA title\tAn abstract\tDoe, J; Roe, R\t2020\tSome Journal\thttps://doi.org/10.1/x\n")
        (p,), _ = papers.load(f)
        self.assertEqual((p["id"], p["title"], p["venue"], p["doi"], p["year"]),
                         ("WOS-1", "A title", "Some Journal", "10.1/x", "2020"))

    def test_semicolon_csv_with_bom_and_dates(self):
        f = self.tmp / "z.csv"
        f.write_bytes("﻿Key;Title;Abstract Note;Publication Year;Date\nAB12CD;T;A;;2019-05-01\n".encode("utf-8"))
        (p,), _ = papers.load(f)
        self.assertEqual((p["id"], p["title"], p["abstract"], p["year"]), ("AB12CD", "T", "A", "2019"))

    def test_no_id_column_numbers_papers(self):
        f = self.write("p.json", json.dumps([{"title": "one"}, {"title": "two"}]))
        ps, warnings = papers.load(f)
        self.assertEqual([p["id"] for p in ps], ["P0001", "P0002"])
        self.assertTrue(any("no id column" in w for w in warnings))

    def test_blank_rows_are_skipped(self):
        f = self.write("p.csv", "id,title\nA1,first\n,\nA2,second\n")
        ps, _ = papers.load(f)
        self.assertEqual([p["id"] for p in ps], ["A1", "A2"])

    def test_errors_name_the_rows(self):
        cases = {
            "id,title\nA1,x\nA1,y\n": "used twice",
            "id,title\nA 1,x\n": "may use only",
            "id,title,abstract\nA1,,some text\n": "has no title",
            "id,abstract\n,\n": "has no papers",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                with self.assertRaises(papers.PapersError) as cm:
                    papers.load(self.write("bad.csv", text))
                self.assertIn(expected, str(cm.exception))

    def test_unsupported_and_missing(self):
        with self.assertRaises(papers.PapersError):
            papers.load(self.write("p.bib", "@article{x}"))
        with self.assertRaises(papers.PapersError):
            papers.load(self.tmp / "nope.json")

    def test_figure_paths(self):
        (self.tmp / "figs").mkdir()
        (self.tmp / "figs" / "a.png").write_bytes(PNG)
        f = self.write("p.json", json.dumps([
            {"id": "A", "title": "t", "figure": "figs/a.png", "figure_caption": "Fig. 1"},
            {"id": "B", "title": "t", "figure": "figs/missing.png"},
            {"id": "C", "title": "t", "figure": "figs/a.pdf"},
        ]))
        ps, warnings = papers.load(f)
        self.assertEqual(pathlib.Path(ps[0]["figure"]), (self.tmp / "figs" / "a.png").resolve())
        self.assertIsNone(ps[1]["figure"])
        self.assertIsNone(ps[2]["figure"])
        self.assertEqual(len(warnings), 2)


class Export(TempDir):
    def test_rows_and_files(self):
        ps, _ = papers.load(EXAMPLES / "papers.json")
        decisions = {
            "P001": {"decision": "include", "code": None, "notes": "=looks good", "override": False,
                     "answers": {"S1": "yes", "S2": "yes", "S3": "yes"}, "saved_at": "2026-01-01T00:00:00Z"},
            "P002": {"decision": "exclude", "code": "E4", "notes": None, "override": False,
                     "answers": {"S1": "yes", "S2": "no", "S3": None}, "saved_at": "2026-01-01T00:00:01Z"},
            "X999": {"decision": "include", "code": None, "answers": {}},  # not in the papers file
        }
        res = export.export(decisions, ps, self.tmp, reviewer="Ann")
        self.assertTrue(res["ok"], res)
        with open(self.tmp / export.CSV_NAME, encoding="utf-8-sig", newline="") as f:
            table = list(csv.DictReader(f))
        self.assertEqual([r["id"] for r in table], ["P001", "P002", "P003", "P004", "P005"])
        self.assertEqual(table[0]["decision"], "include")
        self.assertEqual(table[0]["S1_model_explained"], "yes")
        self.assertEqual(table[0]["reviewer"], "Ann")
        self.assertEqual(table[1]["exclusion_code"], "E4")
        self.assertEqual(table[1]["exclusion_reason"], "explanation method without VA system")
        self.assertEqual(table[1]["S3_time_dimension"], "")
        self.assertEqual(table[2]["decision"], "")
        self.assertEqual(table[2]["reviewer"], "")
        if HAVE_XLSX:
            wb = openpyxl.load_workbook(self.tmp / export.XLSX_NAME)
            ws = wb["screening"]
            self.assertEqual(ws["A2"].value, "P001")
            notes_col = [c for c, _ in export.COLUMNS].index("notes") + 1
            self.assertEqual(ws.cell(row=2, column=notes_col).value, "=looks good")
            self.assertEqual(ws.cell(row=2, column=notes_col).data_type, "s")
            summary = {(r[0], r[1]): r[3] for r in wb["summary"].iter_rows(min_row=2, values_only=True)}
            self.assertEqual(summary[("include", None)], 1)
            self.assertEqual(summary[("undecided", None)], 3)


class Server(TempDir):
    def setUp(self):
        super().setUp()
        self.papers_file = self.tmp / "papers.json"
        shutil.copy(EXAMPLES / "papers.json", self.papers_file)
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()
        super().tearDown()

    def start(self, **kw):
        cfg = server.make_config(self.papers_file, port=8800, no_browser=True, **kw)
        srv = server.RunningServer(cfg).start()
        self.servers.append(srv)
        return srv

    def call(self, srv, method, path, body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        h = {"Content-Type": "application/json"} if body is not None else {}
        h.update(headers or {})
        req = urllib.request.Request(srv.url.rstrip("/") + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(), r.headers.get("Content-Type")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read(), e.headers.get("Content-Type")

    def jcall(self, srv, method, path, body=None, headers=None):
        st, raw, _ = self.call(srv, method, path, body, headers)
        return st, json.loads(raw)

    def test_default_review_folder(self):
        cfg = server.make_config(self.papers_file, reviewer="Ann Lee")
        self.assertEqual(cfg["out_dir"], (self.tmp / "papers_screening_Ann_Lee").resolve())
        self.assertEqual(server.make_config(self.papers_file)["out_dir"], (self.tmp / "papers_screening").resolve())

    def test_records_only_show_paper_fields(self):
        data = json.loads(self.papers_file.read_text(encoding="utf-8"))
        data["papers"][0]["ai_decision"] = "include"
        data["papers"][0]["secret_column"] = "x"
        self.papers_file.write_text(json.dumps(data), encoding="utf-8")
        srv = self.start(reviewer="Ann")
        st, payload = self.jcall(srv, "GET", "/api/records")
        self.assertEqual(st, 200)
        self.assertEqual([r["record_id"] for r in payload["records"]], ["P001", "P002", "P003", "P004", "P005"])
        text = json.dumps(payload)
        self.assertNotIn("ai_decision", text)
        self.assertNotIn("secret_column", text)
        self.assertEqual(payload["records"][0]["links"]["doi_url"], "https://doi.org/10.5555/example.0001")
        self.assertEqual(payload["reviewer"], "Ann")
        self.assertEqual(payload["source"], "papers.json")

    def test_save_validate_export_and_reload(self):
        srv = self.start()
        good = {"record_id": "P002", "decision": "exclude", "code": "E4", "notes": "static figures only",
                "answers": {"S1": "yes", "S2": "no", "S3": None}, "override": False, "figure_opened": False}
        st, resp = self.jcall(srv, "POST", "/api/decision", good)
        self.assertEqual(st, 200, resp)
        self.assertTrue(resp["saved"])
        self.assertTrue(resp["export"]["ok"], resp["export"])

        bad_cases = [
            (dict(good, record_id="NOPE"), "unknown record_id"),
            (dict(good, code="E2"), "these answers give exclude E4"),
            (dict(good, decision="include", code=None), "these answers give exclude E4"),
            (dict(good, answers={"S1": None, "S2": "yes", "S3": None}), "before an earlier question"),
            (dict(good, decision="exclude", code=None, override=True), "exclude needs exactly one code"),
            (dict(good, extra=1), "unknown key"),
        ]
        for body, msg in bad_cases:
            with self.subTest(msg=msg):
                st, resp = self.jcall(srv, "POST", "/api/decision", body)
                self.assertEqual(st, 400)
                self.assertIn(msg, resp["error"])

        st, resp = self.jcall(srv, "POST", "/api/decision",
                              dict(good, record_id="P003", decision="unsure", code=None, override=True))
        self.assertEqual(st, 200, resp)

        out = srv.cfg["out_dir"]
        with open(out / export.CSV_NAME, encoding="utf-8-sig", newline="") as f:
            table = {r["id"]: r for r in csv.DictReader(f)}
        self.assertEqual(table["P002"]["decision"], "exclude")
        self.assertEqual(table["P002"]["notes"], "static figures only")
        self.assertEqual(table["P003"]["direct_decision"], "yes")
        self.assertEqual(len((out / "decisions_log.jsonl").read_text(encoding="utf-8").splitlines()), 2)

        srv.close()
        self.servers.remove(srv)
        srv2 = self.start()
        st, payload = self.jcall(srv2, "GET", "/api/records")
        self.assertEqual(set(payload["decisions"]), {"P002", "P003"})
        self.assertIsNone(payload["banner"])

    def test_broken_decisions_file_is_rebuilt_from_the_log(self):
        srv = self.start()
        body = {"record_id": "P001", "decision": "include", "code": None, "notes": None,
                "answers": {"S1": "yes", "S2": "yes", "S3": "yes"}, "override": False, "figure_opened": False}
        self.assertEqual(self.jcall(srv, "POST", "/api/decision", body)[0], 200)
        out = srv.cfg["out_dir"]
        srv.close()
        self.servers.remove(srv)
        (out / "decisions.json").write_text("{broken", encoding="utf-8")
        srv2 = self.start()
        st, payload = self.jcall(srv2, "GET", "/api/records")
        self.assertEqual(set(payload["decisions"]), {"P001"})
        self.assertIn("unreadable", payload["banner"])

    def test_orphan_decisions_give_a_banner(self):
        out = self.tmp / "papers_screening"
        out.mkdir()
        (out / "decisions.json").write_text(json.dumps({"OLD1": {"decision": "include"}}), encoding="utf-8")
        srv = self.start()
        st, payload = self.jcall(srv, "GET", "/api/records")
        self.assertIn("not in the papers file", payload["banner"])

    def test_second_server_on_the_same_folder_is_refused(self):
        self.start()
        cfg = server.make_config(self.papers_file, port=8800, no_browser=True)
        with self.assertRaises(server.AlreadyRunning):
            server.RunningServer(cfg)

    def test_host_check_static_files_and_figures(self):
        (self.tmp / "f.png").write_bytes(PNG)
        data = json.loads(self.papers_file.read_text(encoding="utf-8"))
        data["papers"][0]["figure"] = "f.png"
        self.papers_file.write_text(json.dumps(data), encoding="utf-8")
        srv = self.start()
        st, _, ctype = self.call(srv, "GET", "/")
        self.assertEqual((st, ctype), (200, "text/html; charset=utf-8"))
        self.assertEqual(self.call(srv, "GET", "/app/logic.js")[0], 200)
        self.assertEqual(self.call(srv, "GET", "/app/server.py")[0], 404)
        self.assertEqual(self.call(srv, "GET", "/app/..%2Fexamples%2Fpapers.json")[0], 404)
        st, raw, ctype = self.call(srv, "GET", "/fig/P001")
        self.assertEqual((st, raw, ctype), (200, PNG, "image/png"))
        self.assertEqual(self.call(srv, "GET", "/fig/P002")[0], 404)
        self.assertEqual(self.call(srv, "GET", "/api/records", headers={"Host": "evil.example"})[0], 403)
        st, _ = self.jcall(srv, "POST", "/api/export", {}, headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)

    def test_bad_papers_file_does_not_create_a_folder(self):
        bad = self.write("bad.csv", "id,title\nA1,x\nA1,y\n")
        rc = server.main([str(bad), "--no-browser"])
        self.assertEqual(rc, 1)
        self.assertFalse((self.tmp / "bad_screening").exists())


if __name__ == "__main__":
    unittest.main()
