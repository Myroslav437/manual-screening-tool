/* node tests/highlight.test.js : spec 7.10 and 7.12. Never prints corpus text. */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const H = require(path.join(__dirname, '..', 'app', 'highlight.js'));
const ROOT = path.join(__dirname, '..');
const LEX = JSON.parse(fs.readFileSync(path.join(ROOT, 'app', 'lexicon.json'), 'utf8'));

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; }
  catch (e) { failed++; console.log('FAIL ' + name + ': ' + (e && e.message ? e.message.slice(0, 200) : e)); }
}

function unmark(html) {
  return html.replace(/<\/?mark>/g, '')
    .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');
}
function marks(html) { return (html.match(/<mark>([\s\S]*?)<\/mark>/g) || []).map((m) => unmark(m)); }
function onlyMarkTags(html) { return (html.match(/<[^>]*>/g) || []).every((t) => t === '<mark>' || t === '</mark>'); }
function roundTrip(text) {
  const out = H.highlight(text, LEX);
  return unmark(out) === text && onlyMarkTags(out) && !/[<>]/.test(out.replace(/<\/?mark>/g, ''));
}

/* ---------- lexicon content (spec 7.10 table) ---------- */
test('lexicon holds exactly the spec 7.10 terms', () => {
  const exp = {
    'Block A': ['visual analytics', 'interactive visualization', 'visualization system', 'visual exploration'],
    'Block B': ['explainab*', 'interpretab*', 'attribution', 'saliency', 'SHAP', 'feature importance', 'explanation*'],
    'Block C': ['time series', 'time-series', 'temporal', 'sequential', 'multivariate', 'sensor*', 'electronic health record*', 'multimodal', 'multi-modal'],
    'Block D': ['deep learning', 'neural network*', 'recurrent', 'LSTM', 'transformer', 'machine learning'],
    "Milad's wording": ['counterfactual*', 'interactive', 'dashboard', 'user study', 'expert case study', 'case study', 'user interface', 'interactive tool', 'EHR', 'event log*', 'forecasting']
  };
  assert.deepStrictEqual(Object.fromEntries(LEX.groups.map((g) => [g.name, g.terms])), exp);
  assert.strictEqual(LEX.legend, 'Bold = search-query and protocol terms. A missing term is not evidence either way.');
});

/* ---------- matching rules ---------- */
test('whole words, case-insensitive', () => {
  assert.deepStrictEqual(marks(H.highlight('Shap and SHAP and shap', LEX)), ['Shap', 'SHAP', 'shap']);
  assert.deepStrictEqual(marks(H.highlight('SHAPE shapes reshap', LEX)), []);
  assert.deepStrictEqual(marks(H.highlight('a Transformer, transformers, LSTMs.', LEX)), ['Transformer']);
  assert.deepStrictEqual(marks(H.highlight('spatio-temporal (temporal)', LEX)), ['temporal', 'temporal']);
  assert.deepStrictEqual(marks(H.highlight('nontemporal EHRs EHR', LEX)), ['EHR']);
});

test('wildcards extend to the end of the word only', () => {
  assert.deepStrictEqual(marks(H.highlight('sensor sensors sensory', LEX)), ['sensor', 'sensors', 'sensory']);
  assert.deepStrictEqual(marks(H.highlight('Explainability, explainable; interpretable', LEX)), ['Explainability', 'explainable', 'interpretable']);
  assert.deepStrictEqual(marks(H.highlight('electronic health records and event logs', LEX)), ['electronic health records', 'event logs']);
  assert.deepStrictEqual(marks(H.highlight('neural networks', LEX)), ['neural networks']);
  assert.deepStrictEqual(marks(H.highlight('explanation explanations', LEX)), ['explanation', 'explanations']);
  assert.deepStrictEqual(marks(H.highlight('multisensor', LEX)), []);
});

test('longest match wins', () => {
  assert.deepStrictEqual(marks(H.highlight('an interactive tool here', LEX)), ['interactive tool']);
  assert.deepStrictEqual(marks(H.highlight('an interactive visualization', LEX)), ['interactive visualization']);
  assert.deepStrictEqual(marks(H.highlight('an expert case study', LEX)), ['expert case study']);
  assert.deepStrictEqual(marks(H.highlight('a case study', LEX)), ['case study']);
  assert.deepStrictEqual(marks(H.highlight('interactive dashboard', LEX)), ['interactive', 'dashboard']);
});

test('phrases match across any whitespace run, hyphenated forms are separate terms', () => {
  assert.deepStrictEqual(marks(H.highlight('time  series\ttime\nseries time-series multi-modal', LEX)), ['time  series', 'time\nseries', 'time-series', 'multi-modal']);
  assert.deepStrictEqual(marks(H.highlight('timeseries', LEX)), []);
});

test('non-ASCII word boundaries', () => {
  assert.deepStrictEqual(marks(H.highlight('ätemporal temporalé temporal—x', LEX)), ['temporal']);
  assert.ok(roundTrip('Zażółć gęślą jaźń: time series, 𝑥 SHAP 😀 interactive'));
});

/* ---------- safety ---------- */
test('markup in text shows as text', () => {
  const t = 'a <b>bold</b> & "quoted" \'single\' <script>alert(1)</script> SHAP<SHAP>&amp; x<y';
  const out = H.highlight(t, LEX);
  assert.ok(onlyMarkTags(out));
  assert.ok(!out.includes('<b>') && !out.includes('<script>'));
  assert.ok(out.includes('&lt;b&gt;') && out.includes('&amp;amp;') && out.includes('&quot;') && out.includes('&#39;'));
  assert.strictEqual(unmark(out), t);
  assert.deepStrictEqual(marks(out), ['SHAP', 'SHAP']);
});

test('TeX, entities-like text and empty input', () => {
  for (const t of ['$\\mathcal{L}_{SHAP}$ and $x<y$', '&lt;temporal&gt;', '', ' ', 'temporal', 'μ-SHAP', '\n\ntime series\n\n']) assert.ok(roundTrip(t), JSON.stringify(t.length));
  assert.strictEqual(H.highlight(null, LEX), '');
  assert.strictEqual(H.highlight(undefined, LEX), '');
  assert.strictEqual(H.highlight('a <b>', null), 'a &lt;b&gt;');
  assert.strictEqual(H.highlight('SHAP', { groups: [] }), 'SHAP');
});

test('the 3,000-character case and determinism', () => {
  const base = 'Filler with time series, SHAP and a dashboard <x> & "y". ';
  let t = '';
  while (t.length < 3000) t += base;
  const a = H.highlight(t, LEX);
  assert.strictEqual(a, H.highlight(t, LEX));
  assert.ok(roundTrip(t));
});

/* ---------- every title and abstract of the corpus ---------- */
function corpusPath() {
  const env = process.env.SOTA_CORPUS_DIR;
  const cands = [];
  if (env) cands.push(path.resolve(ROOT, env, 'corpus.json'));
  cands.push(path.join(ROOT, 'corpus', 'corpus.json'));
  cands.push(path.join(ROOT, 'tests', 'fixtures', 'corpus', 'corpus.json'));
  return cands.find((p) => fs.existsSync(p));
}

test('round trip on every title, abstract and caption of the corpus', () => {
  const p = corpusPath();
  assert.ok(p, 'no corpus.json (real or fixture)');
  const data = JSON.parse(fs.readFileSync(p, 'utf8'));
  const recs = data.records || [];
  assert.ok(recs.length > 0);
  let checked = 0, bad = [];
  for (const r of recs) {
    const items = [];
    const f = r.fields || {};
    for (const name of ['title', 'abstract']) if (f[name] && typeof f[name].value === 'string') items.push([name, f[name].value]);
    if (r.figure && typeof r.figure.caption === 'string') items.push(['caption', r.figure.caption]);
    for (const [name, text] of items) {
      checked++;
      if (!roundTrip(text)) bad.push(r.record_id + ':' + name);
    }
  }
  console.log(JSON.stringify({ corpus: path.relative(ROOT, p), records: recs.length, texts_checked: checked, failures: bad.length }));
  assert.deepStrictEqual(bad, []);
  assert.ok(checked >= recs.length);
});

console.log(JSON.stringify({ suite: 'highlight', passed, failed }));
process.exit(failed ? 1 : 0);
