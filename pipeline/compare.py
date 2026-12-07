"""Comparison keys, span classes (spec section 7.3) and field criteria (section 7.5).

Public interface (section 5.3):
  key(text) -> str
  diff(a, b) -> {"result": "same"|"minor"|"differs", "classes": [...], "spans": [{class, file, web}]}
      a is the web / display text, b is the file (or other source) text.
  title_similarity(a, b) -> float
  same_authors(a, b) -> bool
  same_venue(a, b) -> bool          (by ISSN or OpenAlex source id)

Extra helpers for the field criteria and the identity gate:
  same_title(a, b, subtitle_b=None) -> bool
  year_match(a, b) -> "same" | "online vs print" | None
  family_key(name) -> str
  identity_gate(candidate, record) -> (bool, info)
  normalise_doi(doi) -> str
  normalise_issn(issn) -> str

These normalisations are for comparison only; display text is never changed here.
Standard library only.
"""
import difflib
import re
import unicodedata

__all__ = [
    "key", "diff", "title_similarity", "same_authors", "same_venue", "same_title",
    "year_match", "family_key", "identity_gate", "normalise_doi", "normalise_issn",
    "SPAN_CLASSES", "WHITESPACE", "PUNCT_SPACING", "QUOTE_DASH", "CASE", "MATH",
    "LEADING_LABEL", "TRAILING_COPYRIGHT", "SUBSTANTIVE",
]

WHITESPACE = "whitespace"
PUNCT_SPACING = "punctuation spacing"
QUOTE_DASH = "quote or dash variant"
CASE = "case"
MATH = "math rendering"
LEADING_LABEL = "leading label"
TRAILING_COPYRIGHT = "trailing copyright line"
SUBSTANTIVE = "SUBSTANTIVE"
SPAN_CLASSES = (WHITESPACE, PUNCT_SPACING, QUOTE_DASH, CASE, MATH, LEADING_LABEL,
                TRAILING_COPYRIGHT, SUBSTANTIVE)


# ----------------------------------------------------------------------- keys

def key(text):
    """NFKC + casefold + alphanumerics only."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in t if ch.isalnum())


def _words_norm(text):
    """NFKC + casefold, alphanumeric runs joined by single spaces."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).casefold()
    out = []
    cur = []
    for ch in t:
        if ch.isalnum():
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return " ".join(out)


def title_similarity(a, b):
    """SequenceMatcher ratio of the normalised titles (1.0 when the keys are equal)."""
    na, nb = _words_norm(a), _words_norm(b)
    if not na or not nb:
        return 0.0
    if key(a) == key(b):
        return 1.0
    return difflib.SequenceMatcher(None, na, nb, autojunk=False).ratio()


def same_title(a, b, subtitle_b=None):
    """Title criterion: equal comparison keys; a subtitle of b is appended after ': '."""
    if not a or not b:
        return False
    if key(a) == key(b):
        return True
    if subtitle_b:
        return key(a) == key(b + ": " + subtitle_b)
    return False


def family_key(name):
    """NFKD, diacritics removed, casefolded, alphanumerics only."""
    if not name:
        return ""
    t = unicodedata.normalize("NFKD", name)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = t.casefold()
    return "".join(ch for ch in t if ch.isalnum())


def _family_of(author):
    if author is None:
        return ""
    if isinstance(author, str):
        return author
    if isinstance(author, dict):
        for k in ("family", "name", "literal", "given"):
            v = author.get(k)
            if v:
                return v
    return ""


def same_authors(a, b):
    """Same ordered family names; if one list is shorter (cut), its N names must match the first N."""
    if not a or not b:
        return False
    ka = [family_key(_family_of(x)) for x in a]
    kb = [family_key(_family_of(x)) for x in b]
    n = min(len(ka), len(kb))
    if n == 0:
        return False
    for x, y in zip(ka[:n], kb[:n]):
        if not x or not y or x != y:
            return False
    return True


def normalise_issn(issn):
    if not issn:
        return ""
    s = re.sub(r"[^0-9Xx]", "", str(issn)).upper()
    return s if len(s) == 8 else ""


def _source_id(v):
    if not v:
        return ""
    s = str(v).strip().rstrip("/")
    s = s.rsplit("/", 1)[-1]
    return s.upper()


def _issns(v):
    if not v:
        return set()
    if isinstance(v, str):
        v = [v]
    return {normalise_issn(x) for x in v if normalise_issn(x)}


def same_venue(a, b):
    """Venue criterion: same ISSN (any overlap) or same OpenAlex source id.

    a and b are dicts with optional keys `issn` (str or list) and `openalex_source_id`.
    Different spellings of the venue name are not compared.
    """
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if _issns(a.get("issn")) & _issns(b.get("issn")):
        return True
    sa, sb = _source_id(a.get("openalex_source_id")), _source_id(b.get("openalex_source_id"))
    return bool(sa) and sa == sb


def _year(v):
    if v is None:
        return None
    m = re.search(r"\d{4}", str(v))
    return int(m.group(0)) if m else None


def year_match(a, b):
    """'same', 'online vs print' (within +-1) or None."""
    ya, yb = _year(a), _year(b)
    if ya is None or yb is None:
        return None
    if ya == yb:
        return "same"
    if abs(ya - yb) == 1:
        return "online vs print"
    return None


def normalise_doi(doi):
    if not doi:
        return ""
    s = str(doi).strip()
    s = re.sub(r"^(?:https?://)?(?:dx\.)?doi\.org/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^doi:\s*", "", s, flags=re.IGNORECASE)
    return s.strip().lower()


def identity_gate(candidate, record):
    """Section 7.1 gate: title similarity >= 0.95, same first-author family name, year within +-1.

    candidate / record: dicts with `title`, `authors` (list of {family, given}) or
    `first_family`, and `year`. A missing first author or year on either side fails.
    Returns (ok, info) where info holds the similarity ratio and the three checks.
    """
    sim = title_similarity(candidate.get("title") or "", record.get("title") or "")

    def first(d):
        if d.get("first_family"):
            return d["first_family"]
        au = d.get("authors") or []
        return _family_of(au[0]) if au else ""

    fa, fb = family_key(first(candidate)), family_key(first(record))
    author_ok = bool(fa) and fa == fb
    yr = year_match(candidate.get("year"), record.get("year"))
    info = {"title_similarity": round(sim, 4), "title_ok": sim >= 0.95,
            "first_author_ok": author_ok, "year_ok": yr is not None}
    return (info["title_ok"] and author_ok and yr is not None), info


# ---------------------------------------------------------------------- diff

_QUOTE_DASH_MAP = {}
for _c in "‘’‚‛′ʼ`´":
    _QUOTE_DASH_MAP[ord(_c)] = "'"
for _c in "“”„‟″«»":
    _QUOTE_DASH_MAP[ord(_c)] = '"'
for _c in "‐‑‒–—―−⁃﹘﹣－":
    _QUOTE_DASH_MAP[ord(_c)] = "-"

_TEX_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "vartheta": "θ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π",
    "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ",
    "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    "times": "×", "pm": "±", "mp": "∓", "leq": "≤", "le": "≤",
    "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠", "approx": "≈",
    "sim": "~", "cdot": "·", "infty": "∞", "circ": "°", "degree": "°",
    "to": "→", "rightarrow": "→", "leftarrow": "←", "partial": "∂",
    "nabla": "∇", "sum": "∑", "prod": "∏", "int": "∫",
    "sqrt": "√", "ell": "ℓ", "in": "∈", "propto": "∝",
    "ll": "≪", "gg": "≫", "prime": "'", "ldots": "...", "dots": "...",
    "cdots": "...", "%": "%",
}
_TEX_CMD_RE = re.compile(r"\\([A-Za-z]+|.)")
_MARKUP_TAG_RE = re.compile(r"</?(?:inf|sup|sub|i|b|em|span|mml:[a-z]+|math)\b[^<>]*>", re.IGNORECASE)


def _tex_repl(m):
    name = m.group(1)
    if name in _TEX_SYMBOLS:
        return _TEX_SYMBOLS[name]
    if len(name) == 1 and not name.isalpha():
        return "" if name in ",;:! " else name
    return ""  # font / layout commands such as \mathrm, \text, \left


def _norm_ws(s):
    return re.sub(r"\s+", " ", s).strip()


def _norm_punct(s):
    return re.sub(r"\s*([^\w\s])\s*", r"\1", _norm_ws(s))


def _norm_case(s):
    return _norm_punct(s).casefold()


def _norm_quote(s):
    return _norm_case(s.translate(_QUOTE_DASH_MAP))


def _norm_math(s):
    t = _MARKUP_TAG_RE.sub("", s)
    t = _TEX_CMD_RE.sub(_tex_repl, t)
    t = unicodedata.normalize("NFKC", t)
    t = t.replace("∼", "~")
    t = re.sub(r"[${}^_]", "", t)
    t = re.sub(r"\s*([^\w\s])\s*", r"\1", _norm_ws(t))
    return t.translate(_QUOTE_DASH_MAP).casefold()


_CHAIN = ((WHITESPACE, _norm_ws), (PUNCT_SPACING, _norm_punct), (CASE, _norm_case),
          (QUOTE_DASH, _norm_quote), (MATH, _norm_math))


def _classify(ra, rb):
    for name, fn in _CHAIN:
        if fn(ra) == fn(rb):
            return name
    return SUBSTANTIVE


_TOKEN_RE = re.compile(r"[^\W_]+|\s+|.", re.DOTALL)


def _tokens(text):
    return _TOKEN_RE.findall(text)


def _tok_key(tok):
    if tok.isspace():
        return " "
    return unicodedata.normalize("NFKC", tok).translate(_QUOTE_DASH_MAP).casefold()


_LABEL_RE = re.compile("^\\s*abstract(?![a-z])\\s*[:.—–-]?\\s*", re.IGNORECASE)
_COPYRIGHT_START = (
    r"(?:©|Ⓒ|\(c\)\s*(?:19|20)\d\d|copyright\s*(?:©|\(c\)|(?:19|20)\d\d)"
    r"|crown copyright|all rights reserved|this article is protected by copyright)"
)
_COPYRIGHT_START_RE = re.compile(_COPYRIGHT_START, re.IGNORECASE)
_COPYRIGHT_MAX = 400


def _split_label(text):
    m = _LABEL_RE.match(text)
    if m and m.end() > 0 and m.group(0).strip():
        return m.group(0), text[m.end():]
    return "", text


def _split_copyright(text):
    """Split off a trailing copyright line: it starts at the text start, after a sentence end
    or after a newline, runs to the end of the text without a newline, and is at most
    _COPYRIGHT_MAX characters long. The earliest qualifying start wins."""
    for m in _COPYRIGHT_START_RE.finditer(text):
        st = m.start()
        before = text[:st].rstrip(" \t")
        if before and not (before.endswith("\n") or (before[-1] in ".!?" and st > len(before))):
            continue
        seg = text[st:]
        if "\n" in seg.rstrip() or len(seg.strip()) > _COPYRIGHT_MAX:
            continue
        return text[:st].rstrip(), seg.strip()
    # a single trailing sentence that contains "All rights reserved"
    m = re.search(r"(?:^|(?<=[.!?])\s+)([^.!?\n]*all rights reserved\.?)\s*$", text, re.IGNORECASE)
    if m and len(m.group(1)) <= _COPYRIGHT_MAX:
        return text[:m.start(1)].rstrip(), m.group(1).strip()
    return text, ""


def diff(a, b):
    """Compare web/display text a with file text b.

    Each differing span is classified as whitespace, punctuation spacing, quote or dash
    variant, case, math rendering, leading label, trailing copyright line, or
    SUBSTANTIVE (a word added, removed or changed). Only SUBSTANTIVE gives "differs".
    """
    a = a or ""
    b = b or ""
    spans = []

    la, a_rest = _split_label(a)
    lb, b_rest = _split_label(b)
    if la != lb:
        if _norm_ws(la).casefold() != _norm_ws(lb).casefold() or bool(la) != bool(lb):
            spans.append({"class": LEADING_LABEL, "file": lb, "web": la})
        a, b = a_rest, b_rest
    a_body, ca = _split_copyright(a)
    b_body, cb = _split_copyright(b)
    if _norm_ws(ca) != _norm_ws(cb):
        spans.append({"class": TRAILING_COPYRIGHT, "file": cb, "web": ca})
        a, b = a_body, b_body

    ta, tb = _tokens(a), _tokens(b)
    ka, kb = [_tok_key(t) for t in ta], [_tok_key(t) for t in tb]
    sm = difflib.SequenceMatcher(None, ka, kb, autojunk=False)

    def ctx(i1, i2, j1, j2):
        """Context: one token on each side, taken from a (equal on both sides by key)."""
        pre = ta[i1 - 1] if i1 > 0 else ""
        post = ta[i2] if i2 < len(ta) else ""
        return pre, post

    def add_span(i1, i2, j1, j2):
        ra, rb = "".join(ta[i1:i2]), "".join(tb[j1:j2])
        pre, post = ctx(i1, i2, j1, j2)
        cls = _classify(pre + ra + post, pre + rb + post)
        spans.append({"class": cls, "file": rb, "web": ra})

    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            k = 0
            n = i2 - i1
            while k < n:
                if ta[i1 + k] == tb[j1 + k]:
                    k += 1
                    continue
                s = k
                while k < n and ta[i1 + k] != tb[j1 + k]:
                    k += 1
                add_span(i1 + s, i1 + k, j1 + s, j1 + k)
        else:
            add_span(i1, i2, j1, j2)

    classes = []
    for c in SPAN_CLASSES:
        if any(s["class"] == c for s in spans):
            classes.append(c)
    if not spans:
        result = "same"
    elif SUBSTANTIVE in classes:
        result = "differs"
    else:
        result = "minor"
    return {"result": result, "classes": classes, "spans": spans}
