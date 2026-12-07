/* node tests/logic.test.js : rules of spec 3, key map of spec 7.9, panel state, rule card. */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const L = require(path.join(__dirname, '..', 'app', 'logic.js'));

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; }
  catch (e) { failed++; console.log('FAIL ' + name + ': ' + (e && e.message)); }
}

/* ---------- derive: independent restatement of the spec 3 table ---------- */
function expected(s1, s2, s3) {
  const answered = [s1, s2, s3];
  // rows in table order; first matching row wins
  if (s1 === 'no') return ['exclude', 'E2', null];
  if (s1 === 'yes' && s2 === 'no') return ['exclude', 'E4', null];
  if (s1 === 'cant_tell' && s2 === 'no') return ['exclude', null, 'E1orE4'];
  if (s1 && s1 !== 'no' && s2 && s2 !== 'no' && s3 === 'no') return ['exclude', 'E3', null];
  if (answered.every(Boolean) && !answered.includes('no')) {
    return answered.every((a) => a === 'yes') ? ['include', null, null] : ['unsure', null, null];
  }
  return [null, null, null];
}

const VALUES = [null, 'yes', 'no', 'cant_tell'];
test('derive: all 64 combinations of null/Yes/No/Can\'t tell', () => {
  let n = 0;
  for (const a of VALUES) for (const b of VALUES) for (const c of VALUES) {
    const got = L.derive({ S1: a, S2: b, S3: c });
    const exp = expected(a, b, c);
    assert.deepStrictEqual([got.decision, got.code, got.pending], exp, JSON.stringify([a, b, c]));
    n++;
  }
  assert.strictEqual(n, 64);
});

test('derive: explicit table rows', () => {
  const cases = [
    [['no', null, null], ['exclude', 'E2', null]],
    [['no', 'yes', 'yes'], ['exclude', 'E2', null]],
    [['yes', 'no', null], ['exclude', 'E4', null]],
    [['yes', 'no', 'yes'], ['exclude', 'E4', null]],
    [['cant_tell', 'no', null], ['exclude', null, 'E1orE4']],
    [['yes', 'yes', 'no'], ['exclude', 'E3', null]],
    [['cant_tell', 'cant_tell', 'no'], ['exclude', 'E3', null]],
    [['yes', 'cant_tell', 'no'], ['exclude', 'E3', null]],
    [['yes', 'yes', 'yes'], ['include', null, null]],
    [['cant_tell', 'yes', 'yes'], ['unsure', null, null]],
    [['yes', 'cant_tell', 'yes'], ['unsure', null, null]],
    [['yes', 'yes', 'cant_tell'], ['unsure', null, null]],
    [['cant_tell', 'cant_tell', 'cant_tell'], ['unsure', null, null]],
    [[null, null, null], [null, null, null]],
    [['yes', null, null], [null, null, null]],
    [['yes', 'yes', null], [null, null, null]],
    [['cant_tell', null, null], [null, null, null]],
    [[null, null, 'no'], [null, null, null]],
    [['yes', null, 'no'], [null, null, null]]
  ];
  for (const [[a, b, c], exp] of cases) {
    const g = L.derive({ S1: a, S2: b, S3: c });
    assert.deepStrictEqual([g.decision, g.code, g.pending], exp, JSON.stringify([a, b, c]));
  }
});

test('derive: missing or invalid input gives no decision', () => {
  assert.deepStrictEqual(L.derive(null), { decision: null, code: null, pending: null });
  assert.deepStrictEqual(L.derive({}), { decision: null, code: null, pending: null });
  assert.deepStrictEqual(L.derive({ S1: 'YES', S2: 'yes', S3: 'yes' }), { decision: null, code: null, pending: null });
});

/* ---------- keyAction ---------- */
function k(code, extra) { return L.keyAction(Object.assign({ code, shiftKey: false, ctrlKey: false, altKey: false, metaKey: false, inInput: false }, extra || {})); }

const KEYS = {
  KeyY: { type: 'answer', value: 'yes' },
  KeyN: { type: 'answer', value: 'no' },
  KeyC: { type: 'answer', value: 'cant_tell' },
  KeyI: { type: 'decide', value: 'include' },
  KeyU: { type: 'decide', value: 'unsure' },
  KeyX: { type: 'decide', value: 'exclude' },
  Digit1: { type: 'code', value: 'E1' }, Digit2: { type: 'code', value: 'E2' },
  Digit3: { type: 'code', value: 'E3' }, Digit4: { type: 'code', value: 'E4' },
  Numpad1: { type: 'code', value: 'E1' }, Numpad2: { type: 'code', value: 'E2' },
  Numpad3: { type: 'code', value: 'E3' }, Numpad4: { type: 'code', value: 'E4' },
  KeyO: { type: 'open_paper' }, KeyP: { type: 'open_pdf' }, KeyF: { type: 'figure' },
  KeyH: { type: 'toggle_highlight' },
  Slash: { type: 'focus_notes' },
  Tab: { type: 'focus_notes' },
  Enter: { type: 'save' }, NumpadEnter: { type: 'save' },
  ArrowLeft: { type: 'prev' }, ArrowRight: { type: 'next' },
  ArrowUp: { type: 'scroll', value: -1 }, ArrowDown: { type: 'scroll', value: 1 },
  Backspace: { type: 'clear_last' }, Escape: { type: 'escape' }
};

test('keyAction: every mapped key without modifiers', () => {
  for (const [code, exp] of Object.entries(KEYS)) assert.deepStrictEqual(k(code), exp, code);
});

test('keyAction: Shift+Slash opens the rule card; Shift keeps letter keys', () => {
  assert.deepStrictEqual(k('Slash', { shiftKey: true }), { type: 'rule_card' });
  assert.deepStrictEqual(k('KeyY', { shiftKey: true }), { type: 'answer', value: 'yes' });
  assert.deepStrictEqual(k('Digit4', { shiftKey: true }), { type: 'code', value: 'E4' });
  assert.strictEqual(k('Tab', { shiftKey: true }), null);
});

test('keyAction: Ctrl, Alt, Meta (and AltGr = Ctrl+Alt) are ignored for every key', () => {
  const all = Object.keys(KEYS).concat(['Slash']);
  for (const code of all) {
    for (const mod of [{ ctrlKey: true }, { altKey: true }, { metaKey: true }, { ctrlKey: true, altKey: true }, { ctrlKey: true, shiftKey: true }]) {
      assert.strictEqual(k(code, mod), null, code + ' ' + JSON.stringify(mod));
      assert.strictEqual(k(code, Object.assign({ inInput: true }, mod)), null, 'in input ' + code);
    }
  }
  assert.strictEqual(k('KeyC', { ctrlKey: true }), null); // Ctrl+C copies, never answers
});

test('keyAction: in an input only Enter and Esc act', () => {
  for (const code of Object.keys(KEYS)) {
    const got = k(code, { inInput: true });
    if (code === 'Enter' || code === 'NumpadEnter') assert.deepStrictEqual(got, { type: 'save' }, code);
    else if (code === 'Escape') assert.deepStrictEqual(got, { type: 'escape' });
    else assert.strictEqual(got, null, code);
  }
  assert.strictEqual(k('Slash', { inInput: true, shiftKey: true }), null);
  assert.strictEqual(k('Space', { inInput: true }), null);
});

test('keyAction: unknown keys and bad input give null', () => {
  for (const code of ['KeyA', 'KeyZ', 'Space', 'Digit5', 'Digit0', 'Numpad5', 'F5', 'Delete', 'Quote', 'Semicolon', '']) assert.strictEqual(k(code), null, code);
  assert.strictEqual(L.keyAction(null), null);
  assert.strictEqual(L.keyAction({}), null);
});

test('keyAction: result is a fresh object each call', () => {
  const a = k('KeyY'); a.value = 'no';
  assert.deepStrictEqual(k('KeyY'), { type: 'answer', value: 'yes' });
});

/* ---------- panel state ---------- */
function run(actions, start) {
  let st = start || L.emptyState();
  let msg = null;
  for (const a of actions) { const r = L.apply(st, a); st = r.state; msg = r.message; }
  return { st, msg };
}
const Y = { type: 'answer', value: 'yes' }, N = { type: 'answer', value: 'no' }, C = { type: 'answer', value: 'cant_tell' };
const BS = { type: 'clear_last' };
const dec = (v) => ({ type: 'decide', value: v });
const code = (v) => ({ type: 'code', value: v });

test('state: empty start, nothing pre-filled, cannot save', () => {
  const s = L.emptyState();
  assert.deepStrictEqual(s, { answers: { S1: null, S2: null, S3: null }, override: false, decision: null, code: null });
  assert.strictEqual(L.validate(s).ok, false);
});

test('state: answers fill the first unanswered question', () => {
  const { st } = run([Y, C]);
  assert.deepStrictEqual(st.answers, { S1: 'yes', S2: 'cant_tell', S3: null });
  assert.strictEqual(st.decision, null);
  const r2 = run([Y, Y, Y]);
  assert.strictEqual(r2.st.decision, 'include'); assert.strictEqual(r2.st.code, null);
  assert.strictEqual(L.validate(r2.st).ok, true);
  const r3 = run([Y, C, Y]);
  assert.strictEqual(r3.st.decision, 'unsure');
});

test('state: after a No the remaining questions are closed', () => {
  const { st, msg } = run([N, Y]);
  assert.deepStrictEqual(st.answers, { S1: 'no', S2: null, S3: null });
  assert.strictEqual(st.decision, 'exclude'); assert.strictEqual(st.code, 'E2');
  assert.ok(msg);
  assert.strictEqual(L.validate(st).ok, true);
  const r = run([Y, N, Y]);
  assert.deepStrictEqual(r.st.answers, { S1: 'yes', S2: 'no', S3: null });
  assert.strictEqual(r.st.code, 'E4');
  const r3 = run([Y, Y, N]);
  assert.strictEqual(r3.st.code, 'E3');
  const full = run([Y, Y, Y, N]);
  assert.deepStrictEqual(full.st.answers, { S1: 'yes', S2: 'yes', S3: 'yes' });
  assert.ok(full.msg);
});

test('state: S1 Can\'t tell + S2 No waits for 1 or 4', () => {
  const p = run([C, N]);
  assert.strictEqual(p.st.decision, 'exclude'); assert.strictEqual(p.st.code, null);
  assert.strictEqual(L.validate(p.st).ok, false);
  assert.ok(/1.*4/.test(L.validate(p.st).message));
  const e1 = run([code('E1')], p.st);
  assert.strictEqual(e1.st.code, 'E1'); assert.strictEqual(e1.st.override, false);
  assert.strictEqual(L.validate(e1.st).ok, true);
  const e4 = run([code('E4')], p.st);
  assert.strictEqual(e4.st.code, 'E4'); assert.strictEqual(e4.st.override, false);
  const e2 = run([code('E2')], p.st);
  assert.strictEqual(e2.st.code, 'E2'); assert.strictEqual(e2.st.override, true);
});

test('state: Backspace clears the last answer and re-derives', () => {
  const r = run([Y, N, BS]);
  assert.deepStrictEqual(r.st.answers, { S1: 'yes', S2: null, S3: null });
  assert.strictEqual(r.st.decision, null);
  const r2 = run([Y, Y, Y, BS, BS, BS, BS]);
  assert.deepStrictEqual(r2.st, L.emptyState());
  assert.ok(r2.msg);
  const r3 = run([C, N, code('E4'), BS]);
  assert.strictEqual(r3.st.code, null); assert.strictEqual(r3.st.decision, null);
});

test('state: direct decisions override and keep the answers', () => {
  const r = run([Y, Y, dec('include')]);
  assert.deepStrictEqual(r.st.answers, { S1: 'yes', S2: 'yes', S3: null });
  assert.strictEqual(r.st.decision, 'include'); assert.strictEqual(r.st.override, true); assert.strictEqual(r.st.code, null);
  assert.strictEqual(L.validate(r.st).ok, true);
  const u = run([N, dec('unsure')]);
  assert.strictEqual(u.st.decision, 'unsure'); assert.strictEqual(u.st.code, null); assert.strictEqual(u.st.override, true);
  assert.deepStrictEqual(u.st.answers, { S1: 'no', S2: null, S3: null });
  const x = run([dec('exclude')]);
  assert.strictEqual(x.st.decision, 'exclude'); assert.strictEqual(x.st.code, null);
  assert.strictEqual(L.validate(x.st).ok, false);
  const x3 = run([dec('exclude'), code('E3')]);
  assert.strictEqual(x3.st.code, 'E3'); assert.strictEqual(L.validate(x3.st).ok, true);
  const d2 = run([code('E2')]);
  assert.strictEqual(d2.st.decision, 'exclude'); assert.strictEqual(d2.st.code, 'E2'); assert.strictEqual(d2.st.override, true);
  const iu = run([code('E2'), dec('include')]);
  assert.strictEqual(iu.st.code, null); // include clears the code
  const back = run([Y, Y, Y, dec('exclude'), code('E1'), BS]);
  assert.strictEqual(back.st.override, false); assert.strictEqual(back.st.decision, null);
  const onlyOverride = run([dec('unsure'), BS]);
  assert.deepStrictEqual(onlyOverride.st, L.emptyState());
});

test('state: clicking an earlier question changes it and clears later answers', () => {
  const r = run([Y, Y, Y, { type: 'answer', value: 'no', index: 1 }]);
  assert.deepStrictEqual(r.st.answers, { S1: 'yes', S2: 'no', S3: null });
  assert.strictEqual(r.st.code, 'E4');
  const skip = run([{ type: 'answer', value: 'yes', index: 2 }]);
  assert.deepStrictEqual(skip.st.answers, { S1: null, S2: null, S3: null });
  assert.ok(skip.msg);
});

test('state: validate rejects include/unsure with a code and unknown values', () => {
  assert.strictEqual(L.validate({ answers: {}, override: true, decision: 'include', code: 'E1' }).ok, false);
  assert.strictEqual(L.validate({ answers: {}, override: true, decision: 'maybe', code: null }).ok, false);
  assert.strictEqual(L.validate({ answers: {}, override: true, decision: 'exclude', code: 'E5' }).ok, false);
});

test('state: fromSaved restores and sanitises; apply never mutates its input', () => {
  const s = L.fromSaved({ decision: 'exclude', code: 'E3', notes: 'x', answers: { S1: 'yes', S2: 'yes', S3: 'no' }, override: false });
  assert.deepStrictEqual(s, { answers: { S1: 'yes', S2: 'yes', S3: 'no' }, override: false, decision: 'exclude', code: 'E3' });
  assert.deepStrictEqual(L.fromSaved({ decision: 'bad', code: 'E9', answers: { S1: 'maybe' } }), L.emptyState());
  const before = JSON.stringify(s);
  L.apply(s, BS); L.apply(s, dec('include'));
  assert.strictEqual(JSON.stringify(s), before);
  assert.ok(L.sameState(s, L.fromSaved({ decision: 'exclude', code: 'E3', answers: { S1: 'yes', S2: 'yes', S3: 'no' } })));
  assert.ok(!L.sameState(s, L.emptyState()));
});

/* ---------- rule card: Appendix A verbatim ---------- */
test('rule card holds Appendix A verbatim', () => {
  const spec = path.join(__dirname, '..', '..', 'prompts', 'SOTA_screening_agent_prompt.md');
  const page = fs.readFileSync(path.join(__dirname, '..', 'app', 'index.html'), 'utf8');
  const m = page.match(/<div id="ruletext">([\s\S]*?)<\/div>/);
  assert.ok(m, 'ruletext element');
  const shown = m[1].replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  assert.ok(!/<[a-z!]/i.test(m[1]), 'plain text only');
  if (!fs.existsSync(spec)) { console.log('SKIP rule card comparison: spec file not found'); return; }
  const lines = fs.readFileSync(spec, 'utf8').split(/\r?\n/);
  const i = lines.findIndex((l) => l.startsWith('## Appendix A'));
  assert.ok(i >= 0);
  const body = [];
  for (const l of lines.slice(i + 1)) {
    if (l.startsWith('>')) body.push(l.startsWith('> ') ? l.slice(2) : l.slice(1));
    else if (body.length && l.trim() === '') break;
  }
  assert.strictEqual(shown, body.join('\n').replace(/^\n+|\n+$/g, ''));
});

/* ---------- the page uses only the spec 5.3 API ---------- */
test('page talks only to the spec API and loads no remote resources', () => {
  const page = fs.readFileSync(path.join(__dirname, '..', 'app', 'index.html'), 'utf8');
  const paths = page.match(/['"]\/(api|app|fig)\/[^'"]*['"]/g) || [];
  const allowed = new Set(['"/app/logic.js"', '"/app/highlight.js"', "'/app/lexicon.json'", "'/api/records'", "'/api/decision'", "'/api/export'", "'/fig/'"]);
  for (const p of paths) assert.ok(allowed.has(p), p);
  assert.ok(!/<(script|link|img)[^>]+(src|href)=["']https?:/i.test(page), 'no CDN');
  assert.ok(!/text-transform/i.test(page), 'no text-transform');
});

console.log(JSON.stringify({ suite: 'logic', passed, failed }));
process.exit(failed ? 1 : 0);
