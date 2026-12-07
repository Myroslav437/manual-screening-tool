"""Read a list of papers from JSON, CSV or Excel into one unified format.

load(path) -> (papers, warnings)

Each paper is a dict with these keys (missing values are None):
    id, title, abstract, authors, year, venue, type, doi, url, pdf_url,
    keywords, group, figure, figure_caption

Input formats
  .json        a list of objects, or {"papers": [...]} (also "records" or "items")
  .csv / .tsv  one row per paper, first row = column names (UTF-8, with or without BOM)
  .xlsx/.xlsm  the first sheet (or the sheet named "papers"), first row = column names

Column names are matched case-insensitively, ignoring spaces, dashes and dots, and the
usual names from Scopus, Web of Science, Zotero and Google Scholar exports are understood
(see ALIASES). Other columns are ignored and never shown in the app.

Rules
  - title is required for every row; rows with no title and no abstract are skipped as blank.
  - id is optional. Without an id column the papers are numbered P0001, P0002, ... in file
    order (decisions are stored by id, so keep the order fixed or add an id column).
  - ids must be unique and use only letters, digits, "_", "-" and ".", at most 64 characters.
  - authors may be a list (strings or {"given", "family"} objects) or one string.
  - keywords may be a list or one string.
  - figure is an optional path to a local image (png, jpg, gif, webp), relative to the papers file.

Problems that make the file unusable raise PapersError with a message that names the rows.
"""
import csv
import json
import pathlib
import re

FIELDS = ("id", "title", "abstract", "authors", "year", "venue", "type", "doi", "url", "pdf_url",
          "keywords", "group", "figure", "figure_caption")

ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}

# Normalised column name -> field. Normalising: lower case, drop everything except letters and digits.
ALIASES = {
    "id": ("id", "recordid", "paperid", "key", "itemkey", "ref", "refid", "eid", "ut", "uniquewosid",
           "accessionnumber", "an"),
    "title": ("title", "articletitle", "papertitle", "documenttitle", "ti"),
    "abstract": ("abstract", "abstractnote", "abstracttext", "summary", "ab"),
    "authors": ("authors", "author", "authorfullnames", "authornames", "au", "af"),
    "year": ("year", "publicationyear", "pubyear", "date", "publicationdate", "py"),
    "venue": ("venue", "journal", "sourcetitle", "publicationtitle", "booktitle", "conference",
              "journalname", "containertitle", "so"),
    "type": ("type", "itemtype", "documenttype", "publicationtype", "dt", "pt"),
    "doi": ("doi", "di"),
    "url": ("url", "link", "landingpage", "landingpageurl", "articleurl"),
    "pdf_url": ("pdfurl", "pdf", "pdflink", "fulltexturl", "oapdfurl", "openaccesspdf"),
    "keywords": ("keywords", "authorkeywords", "manualtags", "tags", "de", "kw"),
    "group": ("group", "batch", "screeninggroup"),
    "figure": ("figure", "figurepath", "image", "imagepath", "figure1"),
    "figure_caption": ("figurecaption", "caption"),
}
_LOOKUP = {alias: field for field, names in ALIASES.items() for alias in names}


class PapersError(Exception):
    """The papers file cannot be used; the message says why."""


def _norm_name(name):
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _text(v):
    """-> stripped string or None. Whole floats from Excel (2023.0) become "2023"."""
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if hasattr(v, "isoformat") and not isinstance(v, str):  # date / datetime from Excel
        v = v.isoformat()
    s = str(v).strip()
    return s or None


def _people(v):
    if isinstance(v, list):
        out = []
        for a in v:
            if isinstance(a, dict):
                name = a.get("name") or " ".join(x for x in (_text(a.get("given")), _text(a.get("family"))) if x)
                if _text(name):
                    out.append(_text(name))
            elif _text(a):
                out.append(_text(a))
        return "; ".join(out) or None
    return _text(v)


def _keywords(v):
    if isinstance(v, list):
        return "; ".join(x for x in (_text(k) for k in v) if x) or None
    return _text(v)


def _year(v):
    s = _text(v)
    if s is None:
        return None
    m = re.search(r"\b(1[5-9]\d\d|2\d\d\d)\b", s)
    return m.group(1) if m else s


def _doi(v):
    s = _text(v)
    if s is None:
        return None
    s = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", s, flags=re.IGNORECASE)
    return s or None


def _map_row(row):
    """Raw row (dict of column -> value) -> {field: raw value} using ALIASES. First column wins."""
    out = {}
    for col, value in row.items():
        field = _LOOKUP.get(_norm_name(col))
        if field and field not in out:
            out[field] = value
        elif field and _text(out.get(field)) is None:
            out[field] = value  # an earlier empty column of the same meaning does not hide a filled one
    return out


def _read_json(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if isinstance(data, dict):
        for key in ("papers", "records", "items", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise PapersError("the JSON file must hold a list of papers, or an object with a \"papers\" list")
    rows = []
    for i, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise PapersError(f"item {i} of the JSON list is not an object")
        rows.append(item)
    return rows


def _read_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        sample = f.read(64 * 1024)
        f.seek(0)
        if path.suffix.lower() == ".tsv":
            dialect = csv.excel_tab
        else:
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
        return [dict(r) for r in csv.DictReader(f, dialect=dialect)]


def _read_xlsx(path):
    try:
        import openpyxl
    except ImportError as exc:
        raise PapersError("reading Excel files needs openpyxl: pip install openpyxl") from exc
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        names = {n.lower(): n for n in wb.sheetnames}
        ws = wb[names["papers"]] if "papers" in names else wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = None
        for r in rows:
            if any(_text(c) for c in r):
                header = [_text(c) or f"column{i + 1}" for i, c in enumerate(r)]
                break
        if header is None:
            return []
        out = []
        for r in rows:
            out.append({header[i]: r[i] for i in range(min(len(header), len(r)))})
        return out
    finally:
        wb.close()


def read_rows(path):
    path = pathlib.Path(path)
    ext = path.suffix.lower()
    if ext == ".json":
        return _read_json(path)
    if ext in (".csv", ".tsv", ".txt"):
        return _read_csv(path)
    if ext in (".xlsx", ".xlsm"):
        return _read_xlsx(path)
    raise PapersError(f"unsupported file type {ext or '(none)'}: use .json, .csv, .tsv or .xlsx")


def load(path):
    """-> (papers, warnings). Raises PapersError when the file cannot be used."""
    path = pathlib.Path(path)
    if not path.is_file():
        raise PapersError(f"papers file not found: {path}")
    try:
        raw_rows = read_rows(path)
    except PapersError:
        raise
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise PapersError(f"could not read {path.name}: {type(exc).__name__}: {exc}") from exc

    rows = [_map_row(r) for r in raw_rows]
    has_ids = any(_text(r.get("id")) for r in rows)
    warnings = []
    if not has_ids:
        warnings.append("the papers file has no id column: papers are numbered P0001, P0002, ... "
                        "in file order, so keep the order of the file fixed")

    papers, problems, seen = [], [], {}
    base = path.parent.resolve()
    for line, r in enumerate(rows, start=2 if path.suffix.lower() != ".json" else 1):
        where = f"row {line}" if path.suffix.lower() != ".json" else f"item {line}"
        title, abstract = _text(r.get("title")), _text(r.get("abstract"))
        if title is None and abstract is None and not _text(r.get("id")):
            continue  # blank row
        pid = _text(r.get("id")) if has_ids else f"P{len(papers) + 1:04d}"
        if pid is None:
            problems.append(f"{where}: no id")
            continue
        if not ID_RE.match(pid):
            problems.append(f"{where}: id {pid!r} may use only letters, digits, _ - . (max 64)")
            continue
        if pid in seen:
            problems.append(f"{where}: id {pid} is used twice (also {seen[pid]})")
            continue
        seen[pid] = where
        if title is None:
            problems.append(f"{where}: paper {pid} has no title")
            continue
        figure = _text(r.get("figure"))
        if figure:
            fp = (base / figure).resolve()
            if fp.suffix.lower() not in IMAGE_TYPES:
                warnings.append(f"{pid}: figure {figure} is not a png, jpg, gif or webp image; ignored")
                figure = None
            elif not fp.is_file():
                warnings.append(f"{pid}: figure {figure} not found; ignored")
                figure = None
            else:
                figure = str(fp)
        papers.append({
            "id": pid,
            "title": title,
            "abstract": abstract,
            "authors": _people(r.get("authors")),
            "year": _year(r.get("year")),
            "venue": _text(r.get("venue")),
            "type": _text(r.get("type")),
            "doi": _doi(r.get("doi")),
            "url": _text(r.get("url")),
            "pdf_url": _text(r.get("pdf_url")),
            "keywords": _keywords(r.get("keywords")),
            "group": _text(r.get("group")),
            "figure": figure,
            "figure_caption": _text(r.get("figure_caption")),
        })
    if problems:
        shown = "; ".join(problems[:8]) + (f"; and {len(problems) - 8} more" if len(problems) > 8 else "")
        raise PapersError(f"{path.name}: {shown}")
    if not papers:
        raise PapersError(f"{path.name} has no papers (is there a title column?)")
    return papers, warnings
