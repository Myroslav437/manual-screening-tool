"""Write the screening results as CSV (always) and Excel (when openpyxl is installed).

export(decisions, papers, out_dir, reviewer=None) -> {"ok": bool, "message": str}

One row per paper, in the order of the papers file; undecided papers have an empty decision.
Files are written to a temporary file first and then moved into place, so a crash never
leaves half a file. A file that is open in Excel cannot be replaced: the result is
ok=False with a message, and the next save tries again (decisions.json is the source of truth).

Run on its own:  python app/export.py PAPERS_FILE [--out DIR] [--reviewer NAME]
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import csv
import io
import json
import os
import threading
import time

CSV_NAME = "screening_results.csv"
XLSX_NAME = "screening_results.xlsx"
EXCEL_MAX_CELL = 32767
LOCKED_MESSAGE = "Close the file in Excel; it will update on the next save"

CODE_LABELS = {
    "E1": "not a VA system",
    "E2": "no model explained",
    "E3": "no time dimension",
    "E4": "explanation method without VA system",
}
ANSWER_TEXT = {"yes": "yes", "no": "no", "cant_tell": "can't tell"}

COLUMNS = (
    ("id", 12), ("title", 60), ("authors", 30), ("year", 6), ("venue", 30), ("doi", 26),
    ("group", 10), ("decision", 10), ("exclusion_code", 8), ("exclusion_reason", 30),
    ("S1_model_explained", 10), ("S2_interactive_system", 10), ("S3_time_dimension", 10),
    ("direct_decision", 8), ("notes", 50), ("reviewer", 12), ("saved_at", 20),
)


def rows(decisions, papers, reviewer=None):
    """-> list of row dicts with the keys of COLUMNS."""
    out = []
    for p in papers:
        d = decisions.get(p["id"]) if isinstance(decisions, dict) else None
        d = d if isinstance(d, dict) and d.get("decision") else {}
        a = d.get("answers") or {}
        code = d.get("code") or ""
        out.append({
            "id": p["id"],
            "title": p.get("title") or "",
            "authors": p.get("authors") or "",
            "year": p.get("year") or "",
            "venue": p.get("venue") or "",
            "doi": p.get("doi") or "",
            "group": p.get("group") or "",
            "decision": d.get("decision") or "",
            "exclusion_code": code,
            "exclusion_reason": CODE_LABELS.get(code, ""),
            "S1_model_explained": ANSWER_TEXT.get(a.get("S1"), ""),
            "S2_interactive_system": ANSWER_TEXT.get(a.get("S2"), ""),
            "S3_time_dimension": ANSWER_TEXT.get(a.get("S3"), ""),
            "direct_decision": ("yes" if d.get("override") else "no") if d else "",
            "notes": d.get("notes") or "",
            "reviewer": (reviewer or "") if d else "",
            "saved_at": d.get("saved_at") or "",
        })
    return out


def _replace(tmp, target, attempts=3, wait=0.15):
    for i in range(attempts):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(wait)


def _write_bytes(target, data):
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        _replace(tmp, target)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _csv_bytes(table):
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([c for c, _ in COLUMNS])
    for r in table:
        w.writerow([r[c] for c, _ in COLUMNS])
    return buf.getvalue().encode("utf-8-sig")  # the BOM makes Excel read UTF-8


def _xlsx_bytes(table):
    import openpyxl
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "screening"
    ws.append([c for c, _ in COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in table:
        values = []
        for c, _ in COLUMNS:
            v = r[c]
            if isinstance(v, str):
                v = ILLEGAL_CHARACTERS_RE.sub("", v)[:EXCEL_MAX_CELL]
            values.append(v)
        ws.append(values)
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"  # a note starting with "=" stays text
    for i, (_, width) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = width
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions

    summary = wb.create_sheet("summary")
    counts = {}
    for r in table:
        key = (r["decision"] or "undecided", r["exclusion_code"])
        counts[key] = counts.get(key, 0) + 1
    summary.append(["decision", "exclusion_code", "exclusion_reason", "papers"])
    for cell in summary[1]:
        cell.font = Font(bold=True)
    order = {"include": 0, "unsure": 1, "exclude": 2, "undecided": 3}
    for (dec, code), n in sorted(counts.items(), key=lambda kv: (order.get(kv[0][0], 9), kv[0][1])):
        summary.append([dec, code, CODE_LABELS.get(code, ""), n])
    summary.append(["total", "", "", len(table)])
    for col, width in zip("ABCD", (12, 14, 36, 8)):
        summary.column_dimensions[col].width = width

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export(decisions, papers, out_dir, reviewer=None):
    try:
        return _export(decisions, papers, out_dir, reviewer)
    except Exception as exc:  # never crash the caller; decisions.json stays the source of truth
        return {"ok": False, "message": f"export failed: {type(exc).__name__}: {exc}"}


def _export(decisions, papers, out_dir, reviewer):
    out = pathlib.Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    table = rows(decisions, papers, reviewer)
    files = [(out / CSV_NAME, _csv_bytes(table))]
    xlsx_note = ""
    try:
        files.append((out / XLSX_NAME, _xlsx_bytes(table)))
    except ImportError:
        xlsx_note = " (no Excel file: pip install openpyxl)"
    locked = []
    for target, data in files:
        try:
            _write_bytes(target, data)
        except PermissionError:
            locked.append(target.name)
    if locked:
        return {"ok": False, "message": f"{LOCKED_MESSAGE} ({', '.join(locked)} is locked)"}
    n = sum(1 for r in table if r["decision"])
    names = ", ".join(t.name for t, _ in files)
    return {"ok": True, "message": f"{n}/{len(table)} decided · {names}{xlsx_note}"}


def _main(argv):
    import argparse
    import papers as papers_mod
    import server
    p = argparse.ArgumentParser(description="Write screening_results.csv/.xlsx from the saved decisions.")
    p.add_argument("papers", help="the papers file (.json, .csv, .tsv or .xlsx)")
    p.add_argument("--out", help="the review folder (default: next to the papers file, as in the app)")
    p.add_argument("--reviewer", help="reviewer name (as given to the app)")
    a = p.parse_args(argv)
    cfg = server.make_config(a.papers, out=a.out, reviewer=a.reviewer)
    plist, _warnings = papers_mod.load(cfg["papers_path"])
    decisions = {}
    dpath = cfg["out_dir"] / "decisions.json"
    if dpath.is_file():
        with open(dpath, encoding="utf-8") as f:
            decisions = json.load(f)
    res = export(decisions, plist, cfg["out_dir"], cfg["reviewer"])
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
