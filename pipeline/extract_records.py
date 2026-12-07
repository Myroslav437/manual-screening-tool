"""F1: extract the 120 records (columns A-G only) from Milad's two workbooks.

Writes corpus/records_input.json and corpus/input_hashes.json.

R3: the workbooks are opened in openpyxl read-only mode and every row is read
    bounded to MAX_COL (column G), so the AI columns (screening H-J, spot-check H-L) and the
    sheet 'Milad' are never loaded into Python, let alone printed.
R4: docs/ is only read; the SHA-256 of each xlsx is checked before and after.
Prints a one-line JSON summary with counts only.

Usage: extract_records.py [--all]
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import hashlib
import json
import os

ROOT = pathlib.Path(__file__).resolve().parent.parent          # sota_screening/
CORPUS = pathlib.Path(os.environ.get('SOTA_CORPUS_DIR') or ROOT / 'corpus')
DOCS = pathlib.Path(os.environ.get('SOTA_DOCS_DIR') or ROOT.parent / 'docs')

SCREENING = ('Screening_Myroslav.xlsx', 'Screening_Myroslav')
SPOTCHECK = ('SpotCheck_Exclusions.xlsx', 'Myroslav')
XLSX_FILES = (SCREENING[0], SPOTCHECK[0])
SHARED_FILL = '00E4DFEC'
FIELDS = ['title', 'abstract', 'year', 'venue', 'doi', 'url']   # columns B..G
HEADER = ['record_id'] + FIELDS                                 # columns A..G
MAX_COL = 7                                                     # never read column H or later
HEADER_ROW, FIRST_ROW, LAST_ROW = 2, 3, 62
EXPECTED = {'shared': 12, 'spotcheck': 60, 'screening': 48}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def input_hashes(docs_dir=DOCS):
    return {name: sha256_file(pathlib.Path(docs_dir) / name) for name in XLSX_FILES}


def _norm(v):
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v)
    return s if s.strip() else None


def read_sheet(docs_dir, fname, sheet, group_for_fill):
    import openpyxl
    wb = openpyxl.load_workbook(pathlib.Path(docs_dir) / fname, read_only=True, data_only=True)
    try:
        ws = wb[sheet]
        rows = ws.iter_rows(min_row=HEADER_ROW, max_row=LAST_ROW, min_col=1, max_col=MAX_COL)
        header = next(rows)
        assert [c.value for c in header] == HEADER, f'unexpected header A-G in {fname}/{sheet}'
        out = []
        for r, cells in enumerate(rows, start=FIRST_ROW):
            assert len(cells) <= MAX_COL
            rid = _norm(cells[0].value)
            assert rid, f'empty record_id in {fname} row {r}'
            fill = cells[0].fill.fgColor.rgb if cells[0].fill is not None else None
            values = [c.value for c in cells] + [None] * (MAX_COL - len(cells))
            out.append({
                'record_id': rid.strip(),
                'group': group_for_fill(fill),
                'source_file': fname,
                'sheet': sheet,
                'row': r,
                'file_fields': {f: _norm(values[1 + i]) for i, f in enumerate(FIELDS)},
            })
        assert len(out) == LAST_ROW - FIRST_ROW + 1, f'unexpected row count in {fname}'
        return out
    finally:
        wb.close()


def extract(docs_dir=DOCS):
    recs = read_sheet(docs_dir, *SCREENING, lambda fill: 'shared' if fill == SHARED_FILL else 'screening')
    recs += read_sheet(docs_dir, *SPOTCHECK, lambda fill: 'spotcheck')
    groups = {g: sum(1 for r in recs if r['group'] == g) for g in EXPECTED}
    assert groups == EXPECTED, f'group counts {groups} != {EXPECTED}'
    ids = [r['record_id'] for r in recs]
    assert len(set(ids)) == len(ids) == 120, 'record ids not unique'
    return recs, groups


def write_json(path, obj):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write('\n')
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--all', action='store_true', help='accepted for interface symmetry; always all 120')
    ap.parse_args(argv)
    before = input_hashes()
    recs, groups = extract()
    after = input_hashes()
    assert before == after, 'docs/*.xlsx changed during extraction (R4)'
    write_json(CORPUS / 'input_hashes.json', after)
    write_json(CORPUS / 'records_input.json', recs)
    print(json.dumps({
        'records': len(recs), **groups,
        'missing_abstract': sum(1 for r in recs if not r['file_fields']['abstract']),
        'missing_doi': sum(1 for r in recs if not r['file_fields']['doi']),
        'input_files_hashed': len(after),
    }))
    return 0


if __name__ == '__main__':
    sys.exit(main())
