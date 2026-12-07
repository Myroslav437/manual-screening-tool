/* logic.js: screening rules and key map.
 * derive(answers) -> {decision, code, pending}
 * keyAction({code, shiftKey, ctrlKey, altKey, metaKey, inInput}) -> action | null
 * Pure functions; UMD (window.Logic and module.exports).
 * They only apply the screening rules to the reviewer's own answers; nothing is suggested. */
(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module === 'object' && module.exports) { module.exports = api; }
  if (typeof window !== 'undefined') { window.Logic = api; }
  else if (root) { root.Logic = api; }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var QUESTIONS = ['S1', 'S2', 'S3'];
  var ANSWERS = ['yes', 'no', 'cant_tell'];
  var DECISIONS = ['include', 'exclude', 'unsure'];
  var CODES = ['E1', 'E2', 'E3', 'E4'];
  var CODE_LABELS = {
    E1: 'not a VA system',
    E2: 'no model explained',
    E3: 'no time dimension',
    E4: 'explanation method without VA system'
  };

  function norm(v) {
    return (v === 'yes' || v === 'no' || v === 'cant_tell') ? v : null;
  }

  function result(decision, code, pending) {
    return { decision: decision, code: code, pending: pending };
  }

  /* The rule table (see the rule card); stops at the first No. */
  function derive(answers) {
    var a = answers || {};
    var s1 = norm(a.S1), s2 = norm(a.S2), s3 = norm(a.S3);
    if (s1 === 'no') { return result('exclude', 'E2', null); }
    if (s1 === 'yes' && s2 === 'no') { return result('exclude', 'E4', null); }
    if (s1 === 'cant_tell' && s2 === 'no') { return result('exclude', null, 'E1orE4'); }
    if (s1 !== null && s2 !== null && s3 === 'no') { return result('exclude', 'E3', null); }
    if (s1 !== null && s2 !== null && s3 !== null) {
      if (s1 === 'yes' && s2 === 'yes' && s3 === 'yes') { return result('include', null, null); }
      return result('unsure', null, null);
    }
    return result(null, null, null);
  }

  /* Index of the first unanswered question, or -1 when answering is closed
   * (all answered, or a No stops the sequence). */
  function nextQuestion(answers) {
    var a = answers || {};
    for (var i = 0; i < QUESTIONS.length; i++) {
      var v = norm(a[QUESTIONS[i]]);
      if (v === 'no') { return -1; }
      if (v === null) { return i; }
    }
    return -1;
  }

  /* Index of the last answered question, or -1. */
  function lastAnswered(answers) {
    var a = answers || {};
    var last = -1;
    for (var i = 0; i < QUESTIONS.length; i++) {
      if (norm(a[QUESTIONS[i]]) !== null) { last = i; }
    }
    return last;
  }

  var KEYMAP = {
    KeyY: { type: 'answer', value: 'yes' },
    KeyN: { type: 'answer', value: 'no' },
    KeyC: { type: 'answer', value: 'cant_tell' },
    KeyI: { type: 'decide', value: 'include' },
    KeyU: { type: 'decide', value: 'unsure' },
    KeyX: { type: 'decide', value: 'exclude' },
    Digit1: { type: 'code', value: 'E1' },
    Digit2: { type: 'code', value: 'E2' },
    Digit3: { type: 'code', value: 'E3' },
    Digit4: { type: 'code', value: 'E4' },
    Numpad1: { type: 'code', value: 'E1' },
    Numpad2: { type: 'code', value: 'E2' },
    Numpad3: { type: 'code', value: 'E3' },
    Numpad4: { type: 'code', value: 'E4' },
    KeyO: { type: 'open_paper' },
    KeyP: { type: 'open_pdf' },
    KeyF: { type: 'figure' },
    KeyH: { type: 'toggle_highlight' },
    Tab: { type: 'focus_notes' },
    Enter: { type: 'save' },
    NumpadEnter: { type: 'save' },
    ArrowLeft: { type: 'prev' },
    ArrowRight: { type: 'next' },
    ArrowUp: { type: 'scroll', value: -1 },
    ArrowDown: { type: 'scroll', value: 1 },
    Backspace: { type: 'clear_last' },
    Escape: { type: 'escape' }
  };

  function copy(o) {
    var r = {};
    for (var k in o) { if (Object.prototype.hasOwnProperty.call(o, k)) { r[k] = o[k]; } }
    return r;
  }

  /* Matches by event.code, so it works with any keyboard layout. */
  function keyAction(ev) {
    if (!ev || typeof ev.code !== 'string') { return null; }
    if (ev.ctrlKey || ev.altKey || ev.metaKey) { return null; }
    var code = ev.code;
    if (ev.inInput) {
      if (code === 'Enter' || code === 'NumpadEnter') { return { type: 'save' }; }
      if (code === 'Escape') { return { type: 'escape' }; }
      return null;
    }
    if (code === 'Slash') {
      return ev.shiftKey ? { type: 'rule_card' } : { type: 'focus_notes' };
    }
    if (code === 'Tab' && ev.shiftKey) { return null; }
    return KEYMAP[code] ? copy(KEYMAP[code]) : null;
  }

  /* ---- Decision-panel state (pure; the page keeps one per open record). ----
   * state = {answers: {S1, S2, S3}, override: bool, decision, code} */
  function emptyState() {
    return { answers: { S1: null, S2: null, S3: null }, override: false, decision: null, code: null };
  }

  function fromSaved(saved) {
    var s = emptyState();
    if (!saved) { return s; }
    var a = saved.answers || {};
    s.answers = { S1: norm(a.S1), S2: norm(a.S2), S3: norm(a.S3) };
    s.override = saved.override === true;
    s.decision = DECISIONS.indexOf(saved.decision) >= 0 ? saved.decision : null;
    s.code = CODES.indexOf(saved.code) >= 0 ? saved.code : null;
    return s;
  }

  function cloneState(st) {
    var a = (st && st.answers) || {};
    return {
      answers: { S1: norm(a.S1), S2: norm(a.S2), S3: norm(a.S3) },
      override: !!(st && st.override),
      decision: st ? st.decision : null,
      code: st ? st.code : null
    };
  }

  /* The derived result replaces decision and code (no override). */
  function rederive(s) {
    var d = derive(s.answers);
    s.override = false;
    s.decision = d.decision;
    s.code = d.code;
    return s;
  }

  /* apply(state, action) -> {state, message}. Actions: answer {value, index?},
   * clear_last, decide {value}, code {value}. Others leave the state unchanged. */
  function apply(state, action) {
    var s = cloneState(state);
    var msg = null;
    if (!action) { return { state: s, message: msg }; }
    var t = action.type;
    if (t === 'answer') {
      var v = norm(action.value);
      if (v === null) { return { state: s, message: msg }; }
      var nq = nextQuestion(s.answers);
      var idx = (typeof action.index === 'number') ? action.index : nq;
      var limit = nq < 0 ? lastAnswered(s.answers) : nq;
      if (idx < 0 || idx > 2 || idx > limit) {
        var hasNo = s.answers.S1 === 'no' || s.answers.S2 === 'no' || s.answers.S3 === 'no';
        msg = nq >= 0 ? 'Answer the questions in order.'
          : (hasNo ? 'A No ends the questions. Backspace clears the last answer.'
            : 'All three questions are answered. Backspace clears the last answer.');
        return { state: s, message: msg };
      }
      s.answers[QUESTIONS[idx]] = v;
      for (var j = idx + 1; j < QUESTIONS.length; j++) { s.answers[QUESTIONS[j]] = null; }
      rederive(s);
    } else if (t === 'clear_last') {
      var la = lastAnswered(s.answers);
      if (la >= 0) {
        s.answers[QUESTIONS[la]] = null;
        rederive(s);
      } else if (s.override || s.decision !== null) {
        rederive(s);
      } else {
        msg = 'Nothing to clear.';
      }
    } else if (t === 'decide') {
      if (DECISIONS.indexOf(action.value) < 0) { return { state: s, message: msg }; }
      s.override = true;
      s.decision = action.value;
      s.code = null;
      if (action.value === 'exclude') { msg = 'Exclude: press 1-4 for the code.'; }
    } else if (t === 'code') {
      if (CODES.indexOf(action.value) < 0) { return { state: s, message: msg }; }
      var d = derive(s.answers);
      if (!s.override && d.pending === 'E1orE4' && (action.value === 'E1' || action.value === 'E4')) {
        s.decision = 'exclude';
        s.code = action.value;
      } else {
        s.override = true;
        s.decision = 'exclude';
        s.code = action.value;
      }
    }
    return { state: s, message: msg };
  }

  /* validate(state) -> {ok, message}: may this state be saved? */
  function validate(state) {
    var s = state || emptyState();
    if (DECISIONS.indexOf(s.decision) < 0) {
      return { ok: false, message: 'No decision yet: answer S1-S3 (Y / N / C) or press I, U or X.' };
    }
    if (s.decision === 'exclude') {
      if (CODES.indexOf(s.code) < 0) {
        if (!s.override && derive(s.answers).pending === 'E1orE4') {
          return { ok: false, message: 'Pick the code: 1 (E1) or 4 (E4).' };
        }
        return { ok: false, message: 'Exclude needs exactly one code: press 1-4.' };
      }
      return { ok: true, message: null };
    }
    if (s.code !== null && s.code !== undefined) {
      return { ok: false, message: 'Include and unsure take no code.' };
    }
    return { ok: true, message: null };
  }

  function sameState(a, b) {
    var x = cloneState(a), y = cloneState(b);
    return x.answers.S1 === y.answers.S1 && x.answers.S2 === y.answers.S2 &&
      x.answers.S3 === y.answers.S3 && x.override === y.override &&
      (x.decision || null) === (y.decision || null) && (x.code || null) === (y.code || null);
  }

  return {
    emptyState: emptyState,
    fromSaved: fromSaved,
    apply: apply,
    validate: validate,
    sameState: sameState,
    QUESTIONS: QUESTIONS,
    ANSWERS: ANSWERS,
    DECISIONS: DECISIONS,
    CODES: CODES,
    CODE_LABELS: CODE_LABELS,
    derive: derive,
    nextQuestion: nextQuestion,
    lastAnswered: lastAnswered,
    keyAction: keyAction
  };
}));
