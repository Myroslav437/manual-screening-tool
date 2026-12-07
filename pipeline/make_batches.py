"""F1: split the 120 records into 8 batches of 15, in display order.

Display order (spec 7.8): shared, then spot-check, then screening; record_id
within each group. Reads corpus/records_input.json, writes corpus/batches.json.
Prints a one-line JSON summary with counts only.

Usage: make_batches.py [--all]
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import json
import os
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
CORPUS = pathlib.Path(os.environ.get('SOTA_CORPUS_DIR') or ROOT / 'corpus')
GROUP_ORDER = ('shared', 'spotcheck', 'screening')
N_BATCHES, BATCH_SIZE = 8, 15


def id_key(record_id):
    """Natural sort key: prefix, then the number (R0002 < R0010 < R1171)."""
    m = re.fullmatch(r'([A-Za-z]*)(\d+)', record_id)
    return (m.group(1), int(m.group(2)), record_id) if m else (record_id, -1, record_id)


def display_order(records):
    return sorted(records, key=lambda r: (GROUP_ORDER.index(r['group']), id_key(r['record_id'])))


def make_batches(records, n_batches=N_BATCHES, size=BATCH_SIZE):
    ordered = [r['record_id'] for r in display_order(records)]
    assert len(ordered) == n_batches * size, f'{len(ordered)} records, expected {n_batches * size}'
    return [{'id': f'b{i + 1}', 'ids': ordered[i * size:(i + 1) * size]} for i in range(n_batches)]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--all', action='store_true', help='accepted for interface symmetry; always all 120')
    ap.parse_args(argv)
    with open(CORPUS / 'records_input.json', encoding='utf-8') as f:
        records = json.load(f)
    batches = make_batches(records)
    out = CORPUS / 'batches.json'
    tmp = out.with_name(out.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(batches, f, ensure_ascii=False, indent=1)
        f.write('\n')
    os.replace(tmp, out)
    print(json.dumps({'batches': len(batches), 'per_batch': [len(b['ids']) for b in batches],
                      'records': sum(len(b['ids']) for b in batches)}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
