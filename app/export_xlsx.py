"""Export screening decisions into copies of Milad's two workbooks (spec section 7.11, step 3).

export(decisions, docs_dir, out_dir) -> {"ok": bool, "message": str}

- Loads the originals from docs_dir (read only; never written, R4).
- Sets only the decision cells, matched by the record_id in column A:
    Screening_Myroslav.xlsx / sheet Screening_Myroslav: K decision, L code, M notes
    SpotCheck_Exclusions.xlsx / sheet Myroslav:          M decision, N code, O notes
- Hides the AI columns in the copies (H-J and H-L); their values are untouched.
  Every other sheet (including sheet Milad) is carried through unchanged.
- Writes each copy to a temporary file in out_dir, then os.replace().
- A locked target (open in Excel) gives ok=False with a message; the caller keeps
  its JSON state and retries on the next save.

Messages hold only file names, record ids and counts (R1, R3).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import json
import os
import threading
import time

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

DECISIONS = ("include", "exclude", "unsure")
CODES = ("E1", "E2", "E3", "E4")
EXCEL_MAX_CELL = 32767

LOCKED_MESSAGE = "Close the file in Excel; the xlsx will update on the next save"

# file name -> (sheet, decision col, code col, notes col, header row, first data row, AI columns to hide)
WORKBOOKS = {
    "Screening_Myroslav.xlsx": {
        "sheet": "Screening_Myroslav",
        "cols": ("K", "L", "M"),
        "ai_cols": ("H", "I", "J"),
    },
    "SpotCheck_Exclusions.xlsx": {
        "sheet": "Myroslav",
        "cols": ("M", "N", "O"),
        "ai_cols": ("H", "I", "J", "K", "L"),
    },
}
HEADER_ROW = 2
FIRST_ROW = 3
EXPECTED_HEADERS = ("decision_titleabs", "exclusion_code", "notes")


def _blank(v):
    return v is None or (isinstance(v, str) and v.strip() == "")


def _validate(decisions):
    """Return (rows, errors). rows: {record_id: (decision, code, notes_raw)} for decided records."""
    rows, errors = {}, []
    if not isinstance(decisions, dict):
        return rows, ["decisions is not an object"]
    for rid, entry in decisions.items():
        if not isinstance(entry, dict):
            errors.append(f"{rid}: entry is not an object")
            continue
        decision = entry.get("decision")
        if _blank(decision):
            continue  # undecided: leave the row untouched
        code = entry.get("code")
        code = None if _blank(code) else code
        notes = entry.get("notes")
        if decision not in DECISIONS:
            errors.append(f"{rid}: decision not in {','.join(DECISIONS)}")
            continue
        if decision == "exclude" and code not in CODES:
            errors.append(f"{rid}: exclude needs one code of {','.join(CODES)}")
            continue
        if decision != "exclude" and code is not None:
            errors.append(f"{rid}: {decision} must not have a code")
            continue
        if notes is not None and not isinstance(notes, str):
            errors.append(f"{rid}: notes is not text")
            continue
        rows[rid] = (decision, code, notes)
    return rows, errors


def _clean_notes(text):
    """-> (value or None, removed_illegal_count, truncated)"""
    if text is None:
        return None, 0, False
    cleaned, n = ILLEGAL_CHARACTERS_RE.subn("", text)
    truncated = False
    if len(cleaned) > EXCEL_MAX_CELL:
        cleaned = cleaned[:EXCEL_MAX_CELL]
        truncated = True
    if cleaned.strip() == "":
        return None, n, truncated
    return cleaned, n, truncated


def _ids_in_sheet(ws):
    out = {}
    for r in range(FIRST_ROW, ws.max_row + 1):
        v = ws.cell(row=r, column=1).value
        if isinstance(v, str) and v.strip():
            out.setdefault(v.strip(), []).append(r)
    return out


def _replace_with_retry(tmp, target, attempts=3, wait=0.15):
    for i in range(attempts):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(wait)


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def export(decisions, docs_dir, out_dir):
    try:
        return _export(decisions, docs_dir, out_dir)
    except Exception as exc:  # never crash the caller; the JSON state stays the source of truth
        return {"ok": False, "message": f"xlsx export failed: {type(exc).__name__}: {exc}"}


def _export(decisions, docs_dir, out_dir):
    docs = pathlib.Path(docs_dir).resolve()
    out = pathlib.Path(out_dir).resolve()
    if docs == out:
        return {"ok": False, "message": "xlsx export refused: the output folder is the docs folder (inputs are read-only)"}

    rows, errors = _validate(decisions)
    if errors:
        shown = "; ".join(errors[:5]) + (f"; and {len(errors) - 5} more" if len(errors) > 5 else "")
        return {"ok": False, "message": f"xlsx not written: {len(errors)} invalid decision(s): {shown}"}

    for name in WORKBOOKS:
        if not (docs / name).is_file():
            return {"ok": False, "message": f"xlsx not written: {name} not found in the docs folder"}

    # Build both workbooks in memory first.
    books, seen = {}, set()
    removed = {}      # record_id -> count of removed characters
    truncated = []    # record_ids whose note was cut to the Excel limit
    for name, spec in WORKBOOKS.items():
        wb = openpyxl.load_workbook(docs / name)
        if spec["sheet"] not in wb.sheetnames:
            return {"ok": False, "message": f"xlsx not written: sheet {spec['sheet']} missing in {name}"}
        ws = wb[spec["sheet"]]
        for col, expected in zip(spec["cols"], EXPECTED_HEADERS):
            if ws[f"{col}{HEADER_ROW}"].value != expected:
                return {"ok": False, "message": f"xlsx not written: {name} column {col} is not {expected}"}
        index = _ids_in_sheet(ws)
        dcol, ccol, ncol = spec["cols"]
        for rid, (decision, code, notes_raw) in rows.items():
            if rid not in index:
                continue
            seen.add(rid)
            notes, n_removed, cut = _clean_notes(notes_raw)
            if n_removed:
                removed[rid] = n_removed
            if cut:
                truncated.append(rid)
            for r in index[rid]:
                ws[f"{dcol}{r}"].value = decision
                ws[f"{ccol}{r}"].value = code
                cell = ws[f"{ncol}{r}"]
                if notes is None:
                    cell.value = None
                else:
                    cell.value = notes
                    cell.data_type = "s"  # a note starting with "=" stays text
        for col in spec["ai_cols"]:
            ws.column_dimensions[col].hidden = True
        books[name] = wb

    unknown = sorted(set(rows) - seen)
    if unknown:
        shown = ", ".join(unknown[:5]) + (f" and {len(unknown) - 5} more" if len(unknown) > 5 else "")
        return {"ok": False, "message": f"xlsx not written: record id(s) not in the screening files: {shown}"}

    out.mkdir(parents=True, exist_ok=True)
    locked, tag = [], f"{os.getpid()}.{threading.get_ident()}"
    for name, wb in books.items():
        target = out / name
        tmp = out / f".{name}.{tag}.tmp"
        try:
            wb.save(tmp)
            _replace_with_retry(tmp, target)
        except PermissionError:
            locked.append(name)
        finally:
            _remove_quietly(tmp)

    notes_msg = ""
    if removed:
        ids = sorted(removed)
        notes_msg += (f"; removed {sum(removed.values())} character(s) Excel cannot store from the notes of "
                      f"{', '.join(ids)} (the JSON keeps the full text)")
    if truncated:
        notes_msg += (f"; notes of {', '.join(sorted(truncated))} cut to {EXCEL_MAX_CELL} characters in the xlsx "
                      f"(the JSON keeps the full text)")

    if locked:
        return {"ok": False, "message": f"{LOCKED_MESSAGE} ({', '.join(locked)} is locked){notes_msg}"}
    return {"ok": True, "message": f"xlsx updated: {len(rows)} decision(s) in {', '.join(WORKBOOKS)}{notes_msg}"}


def _main(argv):
    import argparse
    root = pathlib.Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(description="Export state/decisions.json to output/*.xlsx")
    p.add_argument("--state", default=os.path.join(os.environ.get("SOTA_STATE_DIR", str(root / "state")), "decisions.json"))
    p.add_argument("--docs", default=os.environ.get("SOTA_DOCS_DIR", str(root.parent / "docs")))
    p.add_argument("--out", default=os.environ.get("SOTA_OUTPUT_DIR", str(root / "output")))
    a = p.parse_args(argv)
    decisions = {}
    if os.path.exists(a.state):
        with open(a.state, encoding="utf-8") as f:
            decisions = json.load(f)
    res = export(decisions, a.docs, a.out)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
