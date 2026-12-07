"""Corpus assembly (spec 7.6). Owner: T1 (A1 may fix assembly bugs).

Reads records_input.json, display/<id>.json, figures/<id>/fig1.{json,png},
verify/<id>/*.json and the candidates (for facts.type), and writes
corpus.json, MANIFEST.sha256 and VERIFICATION_REPORT.md into the corpus dir.

Usage: build_corpus.py [--all] [--corpus-dir DIR]
       build_corpus.py --ids R0001,R0002   (dry run: prints counts for those ids,
                                            writes nothing)
Prints a one-line JSON summary with counts only. Exit 0 when written and every
record has a display file; 1 otherwise (the files are still written).

Status of each displayed field, figure and link set:
- value null -> NOT_FOUND; basis 'file' -> FILE_ONLY (never verified, R7);
- else the winning verdict: highest (round, kind) with kind reverify > text|figure
  (re-verify over the first verdict, round 2 over round 1);
- no verdict -> UNVERIFIED;
- verdict text_sha256 not the hash of the current value -> UNVERIFIED_STALE.
Verdict 'evidence' never enters corpus.json (no agent free text).
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timezone

import select_display as sd

GROUPS = ('shared', 'spotcheck', 'screening')
STATUSES = ('VERIFIED_PUBLISHER', 'VERIFIED_INDEX', 'VERSIONS_DIFFER', 'SINGLE_SOURCE',
            'FILE_ONLY', 'NOT_FOUND', 'FAILED', 'UNVERIFIED_STALE', 'UNVERIFIED')
VERIFIED = ('VERIFIED_PUBLISHER', 'VERIFIED_INDEX')
_STATUS_RE = re.compile(r'^[A-Z][A-Z_]{1,40}$')
_LABEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,39}$')
_FIELD_ALIASES = {'link': 'links', 'fig': 'figure', 'fig1': 'figure', 'figure1': 'figure',
                  'figure_1': 'figure', 'author': 'authors'}


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _h(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


# ------------------------------------------------------- accepted hashes

def value_hashes(v):
    """Hashes a verifier may have computed for the same value (stale check)."""
    if v is None:
        return set()
    out = {sd.value_sha256(v)}
    if isinstance(v, str):
        return out
    out.add(_h(json.dumps(v, ensure_ascii=False)))
    out.add(_h(json.dumps(v, ensure_ascii=False, sort_keys=True)))
    out.add(_h(json.dumps(v, ensure_ascii=False, separators=(',', ':'))))
    if isinstance(v, (int, float)):
        out.add(_h(str(v)))
    return out


def links_hashes(links):
    """Hashes of the sorted link list, in the encodings a verifier may have used."""
    out = set()
    lists = [sd.link_list(links),
             sorted(links.get(k) for k in sd.LINK_KEYS if links.get(k)),
             sorted({links.get(k) for k in sd.LINK_KEYS if links.get(k) and k != 'file_url'})]
    for lst in lists:
        out.add(_h(json.dumps(lst, ensure_ascii=False, separators=(',', ':'))))
        out.add(_h(json.dumps(lst, ensure_ascii=False)))
        out.add(_h('\n'.join(lst)))
        out.add(_h('\n'.join(lst) + '\n'))
    return out


# --------------------------------------------------------------- verdicts

def norm_field(name):
    n = str(name or '').strip().lower()
    return _FIELD_ALIASES.get(n, n)


def load_verdicts(cdir, rid, stats):
    """{field: (rank, verdict item, verifier label)} with the winning verdict per field."""
    d = pathlib.Path(cdir) / 'verify' / rid
    best = {}
    if not d.is_dir():
        return best
    for fp in sorted(d.glob('*.json')):
        try:
            with open(fp, encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            stats['verdict_unreadable'] = stats.get('verdict_unreadable', 0) + 1
            continue
        if not isinstance(data, dict) or data.get('record_id') not in (None, rid):
            stats['verdict_unreadable'] = stats.get('verdict_unreadable', 0) + 1
            continue
        kind = 1 if fp.name.startswith('reverify') else 0
        try:
            rnd = int(data.get('round') or 1)
        except (TypeError, ValueError):
            rnd = 1
        label = data.get('verifier')
        label = label if isinstance(label, str) and _LABEL_RE.match(label) else 'unknown'
        for pos, item in enumerate(data.get('items') or []):
            if not isinstance(item, dict):
                continue
            field = norm_field(item.get('field'))
            rank = (rnd, kind)
            if field not in best or rank >= best[field][0]:
                best[field] = (rank, item, label)
    return best


def status_of(value, basis, verdict, accepted, stats, field):
    """(status, verifier) for one displayed item."""
    label = verdict[2] if verdict else None
    if value is None:
        return 'NOT_FOUND', label
    if basis == 'file':
        return 'FILE_ONLY', label
    if verdict is None:
        return 'UNVERIFIED', None
    item = verdict[1]
    st = item.get('status')
    if not isinstance(st, str) or not _STATUS_RE.match(st):
        stats['verdict_bad_status'] = stats.get('verdict_bad_status', 0) + 1
        return 'UNVERIFIED', label
    h = item.get('text_sha256')
    if not isinstance(h, str) or h.lower() not in accepted:
        stats['stale'] = stats.get('stale', 0) + 1
        stats.setdefault('stale_by_field', {})
        stats['stale_by_field'][field] = stats['stale_by_field'].get(field, 0) + 1
        return 'UNVERIFIED_STALE', label
    return st, label


# ---------------------------------------------------------------- records

def figure_entry(cdir, rid, verdicts, stats):
    fdir = pathlib.Path(cdir) / 'figures' / rid
    jp, pp = fdir / 'fig1.json', fdir / 'fig1.png'
    if not jp.is_file():
        return None
    if not pp.is_file():
        stats['figure_png_missing'] = stats.get('figure_png_missing', 0) + 1
        return None
    with open(jp, encoding='utf-8') as f:
        fig = json.load(f)
    if not isinstance(fig, dict):
        return None
    png_hash = sha256_file(pp)
    if fig.get('png_sha256') and fig.get('png_sha256') != png_hash:
        stats['figure_png_hash_mismatch'] = stats.get('figure_png_hash_mismatch', 0) + 1
    out = dict(fig)
    out['png'] = 'figures/%s/fig1.png' % rid
    st, label = status_of(png_hash, None, verdicts.get('figure'), {png_hash}, stats, 'figure')
    out['status'], out['verifier'] = st, label
    return out


def figure_fact(fig):
    if not fig:
        return None
    ver = fig.get('source_version')
    if fig.get('page') is None and (ver or fig.get('caption') is not None):
        return ('arXiv HTML %s' % ver).strip() if ver else 'arXiv HTML'
    if fig.get('page') is not None:
        return 'OA PDF p. %s' % fig.get('page')
    return None


def build_record(cdir, rec, order, stats):
    rid = rec['record_id']
    dp = pathlib.Path(cdir) / 'display' / (rid + '.json')
    if not dp.is_file():
        stats['missing_display'] = stats.get('missing_display', 0) + 1
        return None
    with open(dp, encoding='utf-8') as f:
        disp = json.load(f)
    if disp.get('record_id') != rid:
        stats['display_id_mismatch'] = stats.get('display_id_mismatch', 0) + 1
        return None
    verdicts = load_verdicts(cdir, rid, stats)

    fields = {}
    for name in sd.DISPLAY_FIELDS:
        f = dict(disp.get('fields', {}).get(name) or sd.empty_field())
        v = f.get('value')
        if sd.value_sha256(v) != f.get('text_sha256'):
            stats['display_hash_mismatch'] = stats.get('display_hash_mismatch', 0) + 1
            f['text_sha256'] = sd.value_sha256(v)
        st, label = status_of(v, f.get('basis'), verdicts.get(name), value_hashes(v), stats, name)
        f['status'], f['verifier'] = st, label
        fields[name] = f

    links = {k: (disp.get('links') or {}).get(k) for k in sd.LINK_KEYS}
    any_link = any(links.values())
    st, label = status_of('x' if any_link else None, None, verdicts.get('links'),
                          links_hashes(links), stats, 'links')
    links['status'], links['verifier'] = st, label

    figure = figure_entry(cdir, rid, verdicts, stats)

    cands = sd.load_candidates(cdir, rid)
    arxiv_only = sd.is_arxiv_only(rec, cands)
    fc = disp.get('file_comparison') or {'abstract': 'n/a', 'classes': [], 'spans': []}
    facts = {
        'type': sd.record_type(cands, arxiv_only),
        'venue': fields['venue']['value'],
        'year': fields['year']['value'],
        'arxiv_only': arxiv_only,
        'abstract_basis': fields['abstract'].get('basis'),
        'abstract_status': fields['abstract']['status'],
        'file_comparison': fc.get('abstract'),
        'figure': figure_fact(figure),
    }
    return {'record_id': rid, 'group': rec.get('group'), 'order': order,
            'file_fields': rec.get('file_fields'), 'fields': fields,
            'abstract_state': disp.get('abstract_state'), 'file_comparison': fc,
            'links': links, 'figure': figure, 'facts': facts}


# ----------------------------------------------------------------- outputs

def manifest_text(cdir):
    cdir = pathlib.Path(cdir)
    lines = ['%s  corpus.json' % sha256_file(cdir / 'corpus.json')]
    figs = cdir / 'figures'
    if figs.is_dir():
        for p in sorted(x for x in figs.rglob('*') if x.is_file() and not x.name.endswith('.tmp')):
            lines.append('%s  %s' % (sha256_file(p), p.relative_to(cdir).as_posix()))
    return '\n'.join(lines) + '\n'


def report_text(records, built_at, stats):
    fields = list(sd.DISPLAY_FIELDS) + ['figure', 'links']
    counts = {f: {} for f in fields}
    for r in records:
        for f in sd.DISPLAY_FIELDS:
            s = r['fields'][f]['status']
            counts[f][s] = counts[f].get(s, 0) + 1
        s = r['figure']['status'] if r['figure'] else 'NO_FIGURE'
        counts['figure'][s] = counts['figure'].get(s, 0) + 1
        s = r['links']['status']
        counts['links'][s] = counts['links'].get(s, 0) + 1
    cols = list(STATUSES) + ['NO_FIGURE']
    extra = sorted({s for c in counts.values() for s in c} - set(cols))
    cols = [c for c in cols + extra if any(c in counts[f] for f in fields)]

    L = ['# Verification report', '',
         'Built: %s. Records: %d (%s).' % (built_at, len(records), ', '.join(
             '%s %d' % (g, sum(1 for r in records if r['group'] == g)) for g in GROUPS)), '',
         'Generated by pipeline/build_corpus.py from corpus/display, corpus/figures and '
         'corpus/verify. Counts, statuses and record ids only.', '',
         '## Status per field', '',
         '| Field | ' + ' | '.join(cols) + ' |',
         '|---|' + '---|' * len(cols)]
    for f in fields:
        L.append('| %s | ' % f + ' | '.join(str(counts[f].get(c, 0)) for c in cols) + ' |')

    st = {}
    for r in records:
        st[r['abstract_state']] = st.get(r['abstract_state'], 0) + 1
    L += ['', '## Abstract state', '',
          ', '.join('%s %d' % (k, st.get(k, 0)) for k in ('web', 'FILE_ONLY', 'none')), '']
    basis = {}
    for r in records:
        b = r['fields']['abstract'].get('basis') or 'null'
        basis[b] = basis.get(b, 0) + 1
    L += ['Abstract basis: ' + ', '.join('%s %d' % kv for kv in sorted(basis.items())), '']

    def ids(pred):
        x = [r['record_id'] for r in records if pred(r)]
        return ', '.join(x) if x else '(none)'

    L += ['## FILE_ONLY records (abstract)', '', ids(lambda r: r['abstract_state'] == 'FILE_ONLY'), '',
          '## Records without an abstract', '', ids(lambda r: r['abstract_state'] == 'none'), '',
          '## Records with a title from the file', '',
          ids(lambda r: r['fields']['title'].get('basis') == 'file'), '',
          '## Records without Figure 1', '', ids(lambda r: not r['figure']), '',
          '## Records with a stale verdict (UNVERIFIED_STALE)', '',
          ids(lambda r: any(r['fields'][f]['status'] == 'UNVERIFIED_STALE' for f in sd.DISPLAY_FIELDS)
              or r['links']['status'] == 'UNVERIFIED_STALE'
              or (r['figure'] and r['figure']['status'] == 'UNVERIFIED_STALE')), '',
          '## Records with a FAILED status', '',
          ids(lambda r: any(r['fields'][f]['status'] == 'FAILED' for f in sd.DISPLAY_FIELDS)
              or r['links']['status'] == 'FAILED'
              or (r['figure'] and r['figure']['status'] == 'FAILED')), '']

    res, cls_recs, cls_spans = {}, {}, {}
    for r in records:
        fc = r['file_comparison']
        res[fc.get('abstract')] = res.get(fc.get('abstract'), 0) + 1
        seen = set()
        for s in fc.get('spans') or []:
            c = s.get('class')
            cls_spans[c] = cls_spans.get(c, 0) + 1
            seen.add(c)
        for c in seen:
            cls_recs[c] = cls_recs.get(c, 0) + 1
    L += ['## Differences from the screening file (displayed abstract vs file abstract)', '',
          'Result: ' + ', '.join('%s %d' % (k, res.get(k, 0)) for k in ('same', 'minor', 'differs', 'n/a')),
          '', '| Class | Records | Spans |', '|---|---|---|']
    for c in sorted(cls_recs, key=lambda c: (c == 'SUBSTANTIVE', c)):
        L.append('| %s | %d | %d |' % (c, cls_recs[c], cls_spans.get(c, 0)))
    L += ['', 'Records whose displayed abstract differs (SUBSTANTIVE): ' +
          ids(lambda r: r['file_comparison'].get('abstract') == 'differs'), '',
          'Shared records whose displayed abstract differs: ' +
          ids(lambda r: r['group'] == 'shared' and r['file_comparison'].get('abstract') == 'differs'), '']
    return '\n'.join(L)


def _atomic_write(path, text):
    path = pathlib.Path(path)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.replace(tmp, path)


def run(corpus_dir=None, ids=None):
    cdir = pathlib.Path(corpus_dir) if corpus_dir else sd.corpus_dir_default()
    records_in = sd.load_records(cdir)
    order = sd.display_order(records_in)
    stats = {}
    bp = cdir / 'batches.json'
    if bp.is_file():
        with open(bp, encoding='utf-8') as f:
            flat = [i for b in json.load(f) for i in b.get('ids', [])]
        stats['batches_order_matches'] = flat == order

    dry = ids is not None
    wanted = order if not dry else [i for i in order if i in set(ids)]
    if dry:
        stats['unknown_ids'] = len([i for i in ids if i not in records_in])
    records = []
    for rid in wanted:
        r = build_record(cdir, records_in[rid], order.index(rid) + 1, stats)
        if r is not None:
            records.append(r)

    built_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    summary = {'records_input': len(records_in), 'records': len(records), 'written': False,
               'missing_display': stats.pop('missing_display', 0)}
    status_counts = {}
    for r in records:
        for f in sd.DISPLAY_FIELDS:
            s = r['fields'][f]['status']
            status_counts.setdefault(f, {})
            status_counts[f][s] = status_counts[f].get(s, 0) + 1
    summary['status_counts'] = status_counts
    summary['figures'] = sum(1 for r in records if r['figure'])
    summary['stats'] = stats
    if not dry:
        corpus = {'built_at': built_at, 'records': records}
        _atomic_write(cdir / 'corpus.json', json.dumps(corpus, ensure_ascii=False, indent=1) + '\n')
        _atomic_write(cdir / 'VERIFICATION_REPORT.md', report_text(records, built_at, stats) + '\n')
        _atomic_write(cdir / 'MANIFEST.sha256', manifest_text(cdir))
        summary['written'] = True
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description='Write corpus.json, MANIFEST.sha256, VERIFICATION_REPORT.md.')
    g = ap.add_mutually_exclusive_group()
    g.add_argument('--all', action='store_true', help='(default) build the whole corpus')
    g.add_argument('--ids', help='dry run for these ids: counts only, nothing written')
    ap.add_argument('--corpus-dir', help='default: SOTA_CORPUS_DIR or corpus/')
    a = ap.parse_args(argv)
    ids = [x.strip() for x in a.ids.split(',') if x.strip()] if a.ids else None
    summary = run(a.corpus_dir, ids)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    ok = summary['missing_display'] == 0 and summary['records'] == (
        summary['records_input'] if ids is None else summary['records'])
    if ids is not None:
        ok = ok and summary['stats'].get('unknown_ids', 0) == 0
    return 0 if ok and (ids is not None or summary['written']) else 1


if __name__ == '__main__':
    sys.exit(main())
