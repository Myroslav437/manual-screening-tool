"""DOM fidelity and screenshots in headless Chrome (spec 7.12, work package B4).

Corpus: SOTA_CORPUS_DIR when set (I1 points it at corpus/), else tests/fixtures/corpus.
The server runs in-process on a port from 8800 up with temporary state and output folders and
SOTA_NO_BROWSER=1. Nothing is saved, so no export is written.

Screenshots go to SOTA_SCREENSHOT_DIR when set (kept), else to a temporary folder (removed).

Assertion messages carry record ids, element ids and lengths only, never corpus text.
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "pipeline"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))

import html.parser
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURE_CORPUS = ROOT / "tests" / "fixtures" / "corpus"
CHROME = pathlib.Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
        "track", "wbr"}
SPECIAL = ("<", "&", '"', "'", "\\", "$", ">")
N_DOM_RECORDS = 10


def corpus_dir():
    env = (os.environ.get("SOTA_CORPUS_DIR") or "").strip()
    if env:
        p = pathlib.Path(env)
        return (p if p.is_absolute() else ROOT / p).resolve()
    return FIXTURE_CORPUS


def chrome_path():
    if CHROME.is_file():
        return CHROME
    for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = pathlib.Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if p.is_file():
                return p
    return None


# ---------------------------------------------------------------- a small DOM tree
class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.children, self.parent = tag, dict(attrs), [], parent

    def text(self):
        out = []
        for c in self.children:
            out.append(c if isinstance(c, str) else c.text())
        return "".join(out)

    def elements(self):
        return [c for c in self.children if isinstance(c, Node)]

    def iter(self):
        yield self
        for c in self.elements():
            yield from c.iter()

    def classes(self):
        return set((self.attrs.get("class") or "").split())


class TreeBuilder(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {}, None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = Node(tag, attrs, self.cur)
        self.cur.children.append(n)
        if tag not in VOID:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def parse_dom(text):
    b = TreeBuilder()
    b.feed(text)
    b.close()
    ids = {}
    for n in b.root.iter():
        if "id" in n.attrs:
            ids.setdefault(n.attrs["id"], n)
    return b.root, ids


# ---------------------------------------------------------------- expected values (mirror index.html)
def field_val(rec, name):
    x = (rec.get("fields") or {}).get(name)
    if not isinstance(x, dict):
        return None
    v = x.get("value")
    return None if v is None or v == "" else v


def expected_title(rec):
    v = field_val(rec, "title")
    if v is None:
        v = (rec.get("file_fields") or {}).get("title")
    return "" if v is None else str(v)


def expected_authors(rec):
    v = field_val(rec, "authors")
    if v is None:
        return ""
    if not isinstance(v, list):
        return str(v)
    out = []
    for a in v:
        if isinstance(a, dict):
            out.append(" ".join(str(x) for x in (a.get("given"), a.get("family")) if x))
        else:
            out.append(str(a))
    return ", ".join(out)


def caption_of(rec):
    fig = rec.get("figure")
    if isinstance(fig, dict) and fig.get("caption"):
        return str(fig["caption"])
    return None


def norm_newlines(s):
    # The HTML parser turns CR and CRLF into LF; corpus text is compared after the same step.
    return s.replace("\r\n", "\n").replace("\r", "\n")


def has_special(rec):
    for s in (expected_title(rec), field_val(rec, "abstract") or "", caption_of(rec) or ""):
        if any(ch in str(s) for ch in SPECIAL):
            return True
    return False


def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", head[16:24])


# ---------------------------------------------------------------- the test case
@unittest.skipIf(os.name != "nt", "headless Chrome check is written for Windows")
class DomTest(unittest.TestCase):
    srv = None

    @classmethod
    def setUpClass(cls):
        cls.chrome_exe = chrome_path()
        if cls.chrome_exe is None:
            raise unittest.SkipTest("Google Chrome not found")
        cls.corpus = corpus_dir()
        cpath = cls.corpus / "corpus.json"
        if not cpath.is_file():
            raise unittest.SkipTest(f"no corpus.json in {cls.corpus} yet")
        with open(cpath, "r", encoding="utf-8") as f:
            cls.records = json.load(f)["records"]
        import server  # app/server.py
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sota_dom_"))
        cls.profile = cls.tmp / "chrome_profile"
        shot_env = (os.environ.get("SOTA_SCREENSHOT_DIR") or "").strip()
        cls.shots = pathlib.Path(shot_env).resolve() if shot_env else cls.tmp / "shots"
        cls.shots.mkdir(parents=True, exist_ok=True)
        env = {
            "SOTA_CORPUS_DIR": str(cls.corpus),
            "SOTA_STATE_DIR": str(cls.tmp / "state"),
            "SOTA_OUTPUT_DIR": str(cls.tmp / "output"),
            "SOTA_DOCS_DIR": str(ROOT.parent / "docs"),
            "SOTA_PORT": str(8800 + 300 + os.getpid() % 300),
            "SOTA_NO_BROWSER": "1",
        }
        cfg = server.load_config(env)
        cls.srv = server.RunningServer(cfg).start()
        cls.port = cls.srv.port
        assert cls.port >= 8800 and cls.port != 8765
        cls.base = f"http://127.0.0.1:{cls.port}/"
        cls.order = {r["record_id"]: i for i, r in enumerate(cls.records)}

    @classmethod
    def tearDownClass(cls):
        if cls.srv is not None:
            cls.srv.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------ chrome
    def chrome(self, url, extra):
        args = [str(self.chrome_exe), "--headless=new", f"--user-data-dir={self.profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                "--disable-background-networking", "--disable-component-update",
                "--virtual-time-budget=10000"] + extra + [url]
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL)
        try:
            out, _ = p.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            p.communicate()
            self.fail(f"Chrome timed out on {url}")
        return out

    def dump(self, rid, hl=True, fig=False, probe=False, size=None):
        q = []
        if not hl:
            q.append("hl=0")
        if fig:
            q.append("fig=1")
        if probe:
            q.append("probe=1")
        url = self.base + ("?" + "&".join(q) if q else "") + "#" + rid
        extra = ["--dump-dom"] + ([f"--window-size={size[0]},{size[1]}"] if size else [])
        # Chrome writes the dump to stdout in text mode on Windows (LF -> CRLF); undo that, as the
        # HTML parsing rules would (CR and CRLF become LF).
        out = norm_newlines(self.chrome(url, extra).decode("utf-8"))
        self.assertIn("<html", out[:500].lower(), f"{rid}: no DOM dumped")
        return parse_dom(out)

    # ------------------------------------------------------------ selection
    def pick_dom_records(self):
        recs = self.records
        chosen = []

        def add(r):
            if r is not None and r["record_id"] not in chosen and len(chosen) < N_DOM_RECORDS:
                chosen.append(r["record_id"])

        for pred in (has_special,
                     lambda r: caption_of(r) is not None,
                     lambda r: r.get("abstract_state") == "none",
                     lambda r: r.get("abstract_state") == "FILE_ONLY",
                     lambda r: (r.get("file_comparison") or {}).get("abstract") == "differs",
                     lambda r: len(str(field_val(r, "abstract") or "")) > 2000):
            add(next((r for r in recs if pred(r) and r["record_id"] not in chosen), None))
        for g in ("shared", "spotcheck", "screening"):
            add(next((r for r in recs if r["group"] == g and r["record_id"] not in chosen), None))
        for r in recs:
            add(r)
        return chosen

    # ------------------------------------------------------------ checks
    def check_rich(self, rid, ids, el_id, expected, hl):
        el = ids.get(el_id)
        self.assertIsNotNone(el, f"{rid}: #{el_id} missing")
        for child in el.elements():
            self.assertEqual(child.tag, "mark", f"{rid}: #{el_id} has a <{child.tag}> child")
            self.assertEqual(child.elements(), [], f"{rid}: #{el_id} <mark> has element children")
            self.assertEqual(child.attrs, {}, f"{rid}: #{el_id} <mark> has attributes")
        if not hl:
            self.assertEqual(el.elements(), [], f"{rid}: #{el_id} has <mark> with highlighting off")
        got = el.text()
        exp = norm_newlines(expected)
        if got != exp:
            i = next((k for k in range(min(len(got), len(exp))) if got[k] != exp[k]), min(len(got), len(exp)))
            self.fail(f"{rid}: #{el_id} text differs (hl={'on' if hl else 'off'}; lengths {len(got)} vs "
                      f"{len(exp)}; first difference at offset {i})")
        return len(el.elements())

    def check_plain(self, rid, ids, el_id, expected):
        el = ids.get(el_id)
        self.assertIsNotNone(el, f"{rid}: #{el_id} missing")
        self.assertEqual(el.elements(), [], f"{rid}: #{el_id} has element children")
        self.assertEqual(el.text(), norm_newlines(expected), f"{rid}: #{el_id} text differs")

    def check_record(self, rid, hl):
        rec = self.records[self.order[rid]]
        root, ids = self.dump(rid, hl=hl, fig=True)
        self.assertIn("hidden", ids["fatal"].classes(), f"{rid}: fatal message shown")
        self.assertEqual(ids["recid"].text(), rid, f"{rid}: page shows another record")
        self.assertEqual(ids["hlstate"].text(), "highlighting " + ("on" if hl else "off") + " (H)",
                         f"{rid}: highlighting state")
        marks = self.check_rich(rid, ids, "title", expected_title(rec), hl)
        abs_val = field_val(rec, "abstract")
        if abs_val is not None:
            marks += self.check_rich(rid, ids, "abstract", str(abs_val), hl)
        else:
            self.check_plain(rid, ids, "abstract", "No abstract.")
        cap = caption_of(rec)
        figov = ids["figov"]
        if rec.get("figure"):
            self.assertNotIn("hidden", figov.classes(), f"{rid}: figure overlay not open with ?fig=1")
            self.assertEqual(ids["figimg"].attrs.get("src"), "/fig/" + rid, f"{rid}: figure src")
        else:
            self.assertIn("hidden", figov.classes(), f"{rid}: figure overlay open without a figure")
        if cap is not None:
            marks += self.check_rich(rid, ids, "figcaption", cap, hl)
        else:
            self.assertEqual(ids["figcaption"].text(), "", f"{rid}: caption shown without a caption")
        self.check_plain(rid, ids, "authors", expected_authors(rec))
        self.check_plain(rid, ids, "facts", ids["facts"].text())  # no element children
        # Diff spans built from corpus text: plain text only, equal to the corpus spans.
        diff = ids.get("diff")
        if diff is not None:
            spans = [s for s in ((rec.get("file_comparison") or {}).get("spans") or [])
                     if isinstance(s, dict) and s.get("class") == "SUBSTANTIVE"]
            txts = [n for n in diff.iter() if "txt" in n.classes()]
            self.assertEqual(len(txts), 2 * len(spans), f"{rid}: diff span count")
            for k, s in enumerate(spans):
                for j, key in enumerate(("file", "web")):
                    n = txts[2 * k + j]
                    self.assertEqual(n.elements(), [], f"{rid}: diff span has element children")
                    exp = "" if s.get(key) is None else str(s.get(key))
                    self.assertEqual(n.text(), norm_newlines(exp), f"{rid}: diff span {k} {key} differs")
            if rec.get("group") == "shared":
                self.assertNotIn("hidden", diff.classes(), f"{rid}: shared diff not open by default")
        # No script or style element inside the rendered record panes.
        for pane in ("left", "figov"):
            for n in ids[pane].iter():
                self.assertNotIn(n.tag, ("script", "style", "iframe", "object", "embed"),
                                 f"{rid}: <{n.tag}> inside #{pane}")
        return marks

    def test_dom_fidelity(self):
        chosen = self.pick_dom_records()
        self.assertGreaterEqual(len(chosen), min(N_DOM_RECORDS, len(self.records)))
        if any(has_special(r) for r in self.records):
            self.assertTrue(any(has_special(self.records[self.order[r]]) for r in chosen),
                            "no record with <, &, quotes or math selected")
        marks_on = 0
        for rid in chosen:
            with self.subTest(record=rid, hl="on"):
                marks_on += self.check_record(rid, True)
            with self.subTest(record=rid, hl="off"):
                self.check_record(rid, False)
        self.assertGreater(marks_on, 0, "highlighting produced no <mark> at all")
        print(json.dumps({"dom_records": len(chosen), "ids": chosen, "marks": marks_on}))

    def test_initial_page_has_nothing_prefilled(self):
        rid = self.records[0]["record_id"]
        root, ids = self.dump(rid)
        self.assertEqual(ids["decline"].text(), "—", "decision line pre-filled")
        self.assertEqual(ids["notes"].attrs.get("value", ""), "", "notes pre-filled")
        for n in root.iter():
            if n.tag == "button" and "sel" in n.classes():
                self.fail(f"{rid}: a button is pre-selected")

    # ------------------------------------------------------------ screenshots and layout
    def screenshot_targets(self):
        recs = self.records

        def first(pred):
            return next((r["record_id"] for r in recs if pred(r)), None)

        t = [
            ("shared", first(lambda r: r["group"] == "shared")),
            ("spotcheck", first(lambda r: r["group"] == "spotcheck")),
            ("screening", first(lambda r: r["group"] == "screening")),
            ("file_only", first(lambda r: r.get("abstract_state") == "FILE_ONLY")),
            ("no_abstract_figure_open", first(lambda r: r.get("abstract_state") == "none" and r.get("figure"))),
            ("no_figure", first(lambda r: not r.get("figure"))),
        ]
        longest = max(recs, key=lambda r: len(str(field_val(r, "abstract") or "")) + len(expected_title(r)))
        t.append(("longest_text", longest["record_id"]))
        return t

    def probe(self, rid, window):
        root, ids = self.dump(rid, probe=True, size=window)
        body = next(n for n in root.iter() if n.tag == "body")
        raw = body.attrs.get("data-probe")
        self.assertTrue(raw, f"{rid}: no layout probe")
        return json.loads(raw)

    def check_layout(self, label, rid, size):
        # In --dump-dom mode headless Chrome reserves part of the window for its own frame, so the
        # window is enlarged by the measured difference until the page viewport is exactly `size`.
        window = size
        m = self.probe(rid, window)
        for _ in range(2):
            if (m["vw"], m["vh"]) == size:
                break
            window = (window[0] + size[0] - m["vw"], window[1] + size[1] - m["vh"])
            m = self.probe(rid, window)
        self.assertEqual((m["vw"], m["vh"]), size, f"{label} {rid}: viewport {m['vw']}x{m['vh']}")
        self.assertLessEqual(m["doc_sh"], m["doc_ch"], f"{label} {rid}: page taller than the window {m}")
        self.assertLessEqual(m["doc_sw"], m["doc_cw"], f"{label} {rid}: page wider than the window {m}")
        self.assertLessEqual(m["footer_bottom"], m["vh"], f"{label} {rid}: footer cut off {m}")
        self.assertLessEqual(m["header_sw"], m["header_cw"], f"{label} {rid}: header overflows {m}")
        self.assertLessEqual(m["right_sh"], m["right_ch"], f"{label} {rid}: decision panel needs scrolling {m}")
        self.assertGreaterEqual(m["abstract_h"], 60, f"{label} {rid}: abstract pane too small {m}")
        return m

    def take_screenshot(self, name, rid, size):
        path = self.shots / f"{name}_{rid}_{size[0]}x{size[1]}.png"
        if path.exists():
            path.unlink()
        self.chrome(self.base + "#" + rid, [f"--window-size={size[0]},{size[1]}", f"--screenshot={path}"])
        self.assertTrue(path.is_file(), f"{name} {rid}: no screenshot")
        self.assertEqual(png_size(path), size, f"{name} {rid}: screenshot size")
        return path

    def test_screenshots_and_layout(self):
        made = []
        for name, rid in self.screenshot_targets():
            if rid is None:
                continue
            with self.subTest(view=name, record=rid):
                made.append(str(self.take_screenshot(name, rid, (1536, 800))))
                self.check_layout(name, rid, (1536, 800))
        small = self.records[0]["record_id"]
        with self.subTest(view="small", record=small):
            made.append(str(self.take_screenshot("small", small, (1280, 680))))
            self.check_layout("small", small, (1280, 680))
        self.assertGreaterEqual(len(made), 4)
        print(json.dumps({"screenshots": len(made), "dir": str(self.shots),
                          "kept": bool((os.environ.get("SOTA_SCREENSHOT_DIR") or "").strip())}))


if __name__ == "__main__":
    unittest.main()
