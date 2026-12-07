"""Tests for app/export_xlsx.py (spec 7.11 step 3, 7.12).

Reads the originals in docs/ read-only and writes only to temporary folders.
R3: no assertion message ever contains a cell value outside the decision columns;
differences are reported as sheet!coordinate lists only.
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import openpyxl

import export_xlsx

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = pathlib.Path(os.environ.get("SOTA_DOCS_DIR", str(ROOT.parent / "docs"))).resolve()
NAMES = ("Screening_Myroslav.xlsx", "SpotCheck_Exclusions.xlsx")
SHEETS = {"Screening_Myroslav.xlsx": "Screening_Myroslav", "SpotCheck_Exclusions.xlsx": "Myroslav"}
DEC_COLS = {"Screening_Myroslav.xlsx": ("K", "L", "M"), "SpotCheck_Exclusions.xlsx": ("M", "N", "O")}
AI_COLS = {"Screening_Myroslav.xlsx": ("H", "I", "J"), "SpotCheck_Exclusions.xlsx": ("H", "I", "J", "K", "L")}


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def have_docs():
    return all((DOCS / n).is_file() for n in NAMES)


def ids_by_file():
    out = {}
    for name in NAMES:
        wb = openpyxl.load_workbook(DOCS / name)
        ws = wb[SHEETS[name]]
        out[name] = [ws.cell(row=r, column=1).value for r in range(3, ws.max_row + 1)]
    return out


def style_tuple(c):
    # StyleProxy objects do not compare equal to each other; compare their serialised form.
    return (repr(c.font), repr(c.fill), repr(c.border), repr(c.alignment), c.number_format, repr(c.protection))


def sheet_diffs(a, b, sheet_name, allowed_cells=frozenset()):
    """Coordinates where values, types or styles differ (values never returned)."""
    diffs = []
    max_r = max(a.max_row, b.max_row)
    max_c = max(a.max_column, b.max_column)
    for r in range(1, max_r + 1):
        for c in range(1, max_c + 1):
            ca, cb = a.cell(row=r, column=c), b.cell(row=r, column=c)
            if ca.coordinate in allowed_cells:
                if style_tuple(ca) != style_tuple(cb):
                    diffs.append(f"{sheet_name}!{ca.coordinate}:style")
                continue
            # openpyxl drops empty unstyled cells (<c t="inlineStr"></c>) on save; both read as None,
            # so the data type is compared only for non-empty cells.
            if ca.value != cb.value or (ca.value is not None and ca.data_type != cb.data_type):
                diffs.append(f"{sheet_name}!{ca.coordinate}")
            elif style_tuple(ca) != style_tuple(cb):
                diffs.append(f"{sheet_name}!{ca.coordinate}:style")
    return diffs


def dims(ws):
    return {k: (v.width, bool(v.hidden), v.min, v.max) for k, v in ws.column_dimensions.items()}


def sheet_layout(ws):
    return {
        "freeze": ws.freeze_panes,
        "autofilter": ws.auto_filter.ref,
        "dv": sorted((dv.type, dv.formula1, str(dv.sqref), dv.allow_blank, dv.showDropDown)
                     for dv in ws.data_validations.dataValidation),
        "merged": sorted(str(m) for m in ws.merged_cells.ranges),
        "rows": {k: (v.height, bool(v.hidden)) for k, v in ws.row_dimensions.items()},
        "cf": len(ws.conditional_formatting),
        "state": ws.sheet_state,
    }


@unittest.skipUnless(have_docs(), "docs/*.xlsx not found; export tests need the originals (read-only)")
class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hashes_before = {n: sha256(DOCS / n) for n in NAMES}
        cls.ids = ids_by_file()
        cls.originals = {n: openpyxl.load_workbook(DOCS / n) for n in NAMES}

    @classmethod
    def tearDownClass(cls):
        after = {n: sha256(DOCS / n) for n in NAMES}
        assert after == cls.hashes_before, "docs/*.xlsx changed during the export tests (R4)"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sota_export_test_")
        self.out = os.path.join(self.tmp, "output")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- helpers ----------
    def run_export(self, decisions):
        res = export_xlsx.export(decisions, str(DOCS), self.out)
        self.assertIsInstance(res, dict)
        self.assertEqual(set(res), {"ok", "message"})
        self.assertIsInstance(res["message"], str)
        return res

    def load_out(self, name):
        return openpyxl.load_workbook(os.path.join(self.out, name))

    def assert_faithful_copy(self, decisions):
        """Cell-by-cell comparison with the originals; only decision cells and AI hidden flags may differ."""
        decided = {rid: e for rid, e in decisions.items() if e.get("decision")}
        for name in NAMES:
            orig = self.originals[name]
            out = self.load_out(name)
            self.assertEqual(out.sheetnames, orig.sheetnames, name)
            dcols = DEC_COLS[name]
            sheet = SHEETS[name]
            for ws_name in orig.sheetnames:
                a, b = orig[ws_name], out[ws_name]
                allowed = set()
                if ws_name == sheet:
                    for r in range(3, a.max_row + 1):
                        if a.cell(row=r, column=1).value in decided:
                            allowed.update(f"{c}{r}" for c in dcols)
                diffs = sheet_diffs(a, b, ws_name, frozenset(allowed))
                self.assertEqual(diffs, [], f"{name}: cells differ from the original")
                self.assertEqual(sheet_layout(a), sheet_layout(b), f"{name}!{ws_name}: layout changed")
                da, db = dims(a), dims(b)
                self.assertEqual(set(da), set(db), f"{name}!{ws_name}: column dimensions changed")
                for col in da:
                    wa, ha, mina, maxa = da[col]
                    wb_, hb, minb, maxb = db[col]
                    self.assertEqual((wa, mina, maxa), (wb_, minb, maxb), f"{name}!{ws_name}!{col}: width changed")
                    if ws_name == sheet and col in AI_COLS[name]:
                        self.assertTrue(hb, f"{name}!{ws_name}!{col}: AI column not hidden")
                    else:
                        self.assertEqual(ha, hb, f"{name}!{ws_name}!{col}: hidden flag changed")
            # decision cells
            ws = out[sheet]
            for r in range(3, ws.max_row + 1):
                rid = ws.cell(row=r, column=1).value
                d, c, n = (ws[f"{col}{r}"] for col in dcols)
                if rid not in decided:
                    self.assertIsNone(d.value, f"{name}!{d.coordinate} should be untouched")
                    self.assertIsNone(c.value, f"{name}!{c.coordinate} should be untouched")
                    self.assertIsNone(n.value, f"{name}!{n.coordinate} should be untouched")
                    continue
                e = decided[rid]
                self.assertIn(d.value, ("include", "exclude", "unsure"), d.coordinate)
                self.assertEqual(d.value, e["decision"], d.coordinate)
                if d.value == "exclude":
                    self.assertIn(c.value, ("E1", "E2", "E3", "E4"), c.coordinate)
                    self.assertEqual(c.value, e["code"], c.coordinate)
                else:
                    self.assertIsNone(c.value, f"{c.coordinate}: code on a non-exclude row")
                expected_note = e.get("notes") or None
                self.assertEqual(n.value, expected_note, n.coordinate)
                if n.value is not None:
                    self.assertEqual(n.data_type, "s", n.coordinate)
        self.assertEqual(sorted(os.listdir(self.out)), sorted(NAMES), "temporary files left in output")

    # ---------- tests ----------
    def test_partial_state(self):
        s = self.ids["Screening_Myroslav.xlsx"]
        p = self.ids["SpotCheck_Exclusions.xlsx"]
        decisions = {
            s[0]: {"decision": "include", "code": None, "notes": "Q1: attribution view",
                   "answers": {"S1": "yes", "S2": "yes", "S3": "yes"}, "override": False,
                   "figure_opened": False, "saved_at": "2026-12-04T15:00:00"},
            s[20]: {"decision": "unsure", "code": None, "notes": None,
                    "answers": {"S1": "cant_tell", "S2": "yes", "S3": "yes"}, "override": False},
            p[0]: {"decision": "exclude", "code": "E2", "notes": "",
                   "answers": {"S1": "no", "S2": None, "S3": None}, "override": False},
            p[30]: {"decision": "unsure", "code": None, "notes": "=SUM(A1:A3) check full text",
                    "answers": {"S1": None, "S2": None, "S3": None}, "override": True},
        }
        res = self.run_export(decisions)
        self.assertTrue(res["ok"], res["message"])
        self.assert_faithful_copy(decisions)
        # the "=" note stays text, not a formula
        ws = self.load_out("SpotCheck_Exclusions.xlsx")["Myroslav"]
        row = 3 + 30
        self.assertEqual(ws[f"O{row}"].value, "=SUM(A1:A3) check full text")
        self.assertEqual(ws[f"O{row}"].data_type, "s")
        # untouched: 116 records have all three decision cells None
        untouched = 0
        for name in NAMES:
            w = self.load_out(name)[SHEETS[name]]
            for r in range(3, w.max_row + 1):
                if all(w[f"{c}{r}"].value is None for c in DEC_COLS[name]):
                    untouched += 1
        # p[0] has an empty note but a decision, so it is not untouched
        self.assertEqual(untouched, 116)

    def test_full_state(self):
        decisions, k = {}, 0
        combos = [("include", None), ("unsure", None), ("exclude", "E1"), ("exclude", "E2"),
                  ("exclude", "E3"), ("exclude", "E4")]
        notes = [None, "", "static figures only", "Q5: нотатка ąęł", "=1+1", "arXiv only"]
        for name in NAMES:
            for rid in self.ids[name]:
                d, c = combos[k % len(combos)]
                decisions[rid] = {"decision": d, "code": c, "notes": notes[(k // 2) % len(notes)],
                                  "answers": {"S1": None, "S2": None, "S3": None}, "override": True}
                k += 1
        self.assertEqual(len(decisions), 120)
        res = self.run_export(decisions)
        self.assertTrue(res["ok"], res["message"])
        self.assert_faithful_copy(decisions)

    def test_empty_state_values_identical(self):
        res = self.run_export({})
        self.assertTrue(res["ok"], res["message"])
        self.assert_faithful_copy({})

    def test_reexport_starts_from_originals(self):
        rid = self.ids["Screening_Myroslav.xlsx"][5]
        self.assertTrue(self.run_export({rid: {"decision": "include", "code": None, "notes": "x"}})["ok"])
        self.assertTrue(self.run_export({})["ok"])
        self.assert_faithful_copy({})

    def test_undecided_entry_is_skipped(self):
        rid = self.ids["Screening_Myroslav.xlsx"][1]
        decisions = {rid: {"decision": None, "code": None, "notes": "draft"}}
        self.assertTrue(self.run_export(decisions)["ok"])
        self.assert_faithful_copy({})

    def test_invalid_decisions_write_nothing(self):
        rid = self.ids["Screening_Myroslav.xlsx"][0]
        bad = [
            {rid: {"decision": "exclude", "code": None}},
            {rid: {"decision": "exclude", "code": "E5"}},
            {rid: {"decision": "include", "code": "E1"}},
            {rid: {"decision": "maybe", "code": None}},
            {rid: {"decision": "include", "code": None, "notes": 5}},
            {"R9999": {"decision": "include", "code": None}},
        ]
        for decisions in bad:
            res = self.run_export(decisions)
            self.assertFalse(res["ok"])
            self.assertFalse(os.path.exists(self.out) and os.listdir(self.out), "files written on invalid input")

    def test_illegal_characters_removed_and_reported(self):
        rid = self.ids["SpotCheck_Exclusions.xlsx"][2]
        decisions = {rid: {"decision": "unsure", "code": None, "notes": "a\x01b\x0bc"}}
        res = self.run_export(decisions)
        self.assertTrue(res["ok"], res["message"])
        self.assertIn(rid, res["message"])
        self.assertIn("removed 2 character", res["message"])
        ws = self.load_out("SpotCheck_Exclusions.xlsx")["Myroslav"]
        self.assertEqual(ws["O5"].value, "abc")

    def test_locked_file_mocked(self):
        rid = self.ids["Screening_Myroslav.xlsx"][0]
        decisions = {rid: {"decision": "include", "code": None, "notes": None}}
        with mock.patch.object(export_xlsx.os, "replace", side_effect=PermissionError(13, "locked")):
            res = self.run_export(decisions)
        self.assertFalse(res["ok"])
        self.assertIn("Close the file in Excel", res["message"])
        self.assertEqual(os.listdir(self.out), [], "temporary files left after a locked export")
        # next save succeeds
        res = self.run_export(decisions)
        self.assertTrue(res["ok"], res["message"])

    @unittest.skipUnless(os.name == "nt", "real file lock is Windows-only")
    def test_locked_file_real_handle(self):
        rid = self.ids["SpotCheck_Exclusions.xlsx"][0]
        decisions = {rid: {"decision": "exclude", "code": "E3", "notes": None}}
        self.assertTrue(self.run_export({})["ok"])
        target = os.path.join(self.out, "SpotCheck_Exclusions.xlsx")
        before = sha256(target)
        with open(target, "rb"):  # an open handle without FILE_SHARE_DELETE blocks os.replace, like Excel
            res = self.run_export(decisions)
        self.assertFalse(res["ok"])
        self.assertIn("Close the file in Excel", res["message"])
        self.assertIn("SpotCheck_Exclusions.xlsx", res["message"])
        self.assertEqual(sha256(target), before)
        self.assertEqual(sorted(os.listdir(self.out)), sorted(NAMES))
        res = self.run_export(decisions)
        self.assertTrue(res["ok"], res["message"])
        self.assert_faithful_copy(decisions)

    def test_comparator_detects_changes(self):
        """The cell-by-cell check must fail when a non-decision cell, a style or a hidden flag changes."""
        self.assertTrue(self.run_export({})["ok"])
        path = os.path.join(self.out, "Screening_Myroslav.xlsx")
        wb = openpyxl.load_workbook(path)
        ws = wb["Screening_Myroslav"]
        ws["D3"].value = "mutated"
        ws["A4"].font = openpyxl.styles.Font(italic=True)
        wb.save(path)
        orig = self.originals["Screening_Myroslav.xlsx"]["Screening_Myroslav"]
        diffs = sheet_diffs(orig, openpyxl.load_workbook(path)["Screening_Myroslav"], "S")
        self.assertIn("S!D3", diffs)
        self.assertIn("S!A4:style", diffs)
        with self.assertRaises(AssertionError):
            self.assert_faithful_copy({})
        self.assertTrue(self.run_export({})["ok"])
        wb = openpyxl.load_workbook(path)
        wb["Screening_Myroslav"].column_dimensions["B"].hidden = True
        wb.save(path)
        with self.assertRaises(AssertionError):
            self.assert_faithful_copy({})

    def test_refuses_docs_as_output(self):
        res = export_xlsx.export({}, str(DOCS), str(DOCS))
        self.assertFalse(res["ok"])

    def test_missing_docs(self):
        res = export_xlsx.export({}, os.path.join(self.tmp, "nodocs"), self.out)
        self.assertFalse(res["ok"])
        self.assertIn("not found", res["message"])

    def test_cli(self):
        import subprocess
        state = os.path.join(self.tmp, "decisions.json")
        rid = self.ids["Screening_Myroslav.xlsx"][3]
        with open(state, "w", encoding="utf-8") as f:
            json.dump({rid: {"decision": "unsure", "code": None, "notes": "check full text"}}, f, ensure_ascii=False)
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-I", str(ROOT / "app" / "export_xlsx.py"),
             "--state", state, "--docs", str(DOCS), "--out", self.out],
            capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertTrue(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
