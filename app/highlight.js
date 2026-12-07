/* highlight.js: deterministic term highlighting (spec 7.10).
 * highlight(text, lexicon) -> safe HTML string.
 * The text is HTML-escaped segment by segment and every lexicon match is wrapped
 * in <mark>. Removing the <mark> tags and unescaping gives back exactly `text`.
 * Pure functions; UMD (window.Highlight and module.exports). */
(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module === 'object' && module.exports) { module.exports = api; }
  if (typeof window !== 'undefined') { window.Highlight = api; }
  else if (root) { root.Highlight = api; }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var WORD = '[\\p{L}\\p{N}\\p{M}_]';
  var WORD_START = new RegExp('(?<!' + WORD + ')' + WORD, 'gu');
  var SYNTAX = /[\\^$.*+?()[\]{}|\/]/g;

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function termSource(term) {
    var parts = String(term).trim().split('*');
    var src = parts.map(function (p) {
      return p.replace(SYNTAX, '\\$&').replace(/\s+/g, '\\s+');
    }).join(WORD + '*');
    return '(?<!' + WORD + ')(?:' + src + ')(?!' + WORD + ')';
  }

  function termsOf(lexicon) {
    if (!lexicon) { return []; }
    if (Array.isArray(lexicon)) { return lexicon.slice(); }
    var out = [];
    (lexicon.groups || []).forEach(function (g) {
      (g.terms || []).forEach(function (t) { out.push(t); });
    });
    if (Array.isArray(lexicon.terms)) { out = out.concat(lexicon.terms); }
    return out;
  }

  var cache = (typeof WeakMap === 'function') ? new WeakMap() : null;

  function compile(lexicon) {
    if (cache && lexicon && typeof lexicon === 'object' && cache.has(lexicon)) {
      return cache.get(lexicon);
    }
    var seen = {};
    var res = [];
    termsOf(lexicon).forEach(function (t) {
      if (typeof t !== 'string' || !t.trim()) { return; }
      var key = t.trim().toLowerCase();
      if (seen[key]) { return; }
      seen[key] = true;
      res.push(new RegExp(termSource(t), 'iuy'));
    });
    if (cache && lexicon && typeof lexicon === 'object') { cache.set(lexicon, res); }
    return res;
  }

  /* Returns [[start, end], ...], non-overlapping, in order. At each word start the
   * longest matching term wins; scanning resumes after the match. */
  function findMatches(text, lexicon) {
    var s = String(text);
    var res = compile(lexicon);
    var out = [];
    if (!res.length || !s) { return out; }
    var ws = new RegExp(WORD_START.source, 'gu');
    var m;
    var minPos = 0;
    while ((m = ws.exec(s)) !== null) {
      var i = m.index;
      if (i < minPos) { continue; }
      var best = -1;
      for (var k = 0; k < res.length; k++) {
        var re = res[k];
        re.lastIndex = i;
        var r = re.exec(s);
        if (r && r.index === i && r[0].length > 0 && i + r[0].length > best) {
          best = i + r[0].length;
        }
      }
      if (best > i) {
        out.push([i, best]);
        minPos = best;
        ws.lastIndex = best;
      }
    }
    return out;
  }

  function highlight(text, lexicon) {
    if (text === null || text === undefined) { return ''; }
    var s = String(text);
    var matches = findMatches(s, lexicon);
    var html = '';
    var pos = 0;
    for (var j = 0; j < matches.length; j++) {
      var a = matches[j][0];
      var b = matches[j][1];
      html += escapeHtml(s.slice(pos, a)) + '<mark>' + escapeHtml(s.slice(a, b)) + '</mark>';
      pos = b;
    }
    html += escapeHtml(s.slice(pos));
    return html;
  }

  return { highlight: highlight, escapeHtml: escapeHtml, findMatches: findMatches };
}));
