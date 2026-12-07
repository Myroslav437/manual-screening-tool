"""Tests for pipeline/compare.py (sections 7.3 and 7.5). Hand-written synthetic cases only."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "pipeline"))

import unittest

import compare
from compare import (key, diff, title_similarity, same_authors, same_venue, same_title,
                     year_match, identity_gate, normalise_doi, family_key)


class TestKey(unittest.TestCase):
    def test_key(self):
        self.assertEqual(key("CO₂ Capture – A “Study”"), "co2captureastudy")
        self.assertEqual(key("ﬁne-Tuning"), "finetuning")
        self.assertEqual(key(""), "")
        self.assertEqual(key(None), "")


class TestDiff(unittest.TestCase):
    def assertDiff(self, web, file, result, classes):
        d = diff(web, file)
        self.assertEqual(d["result"], result, d)
        self.assertEqual(d["classes"], classes, d)
        for s in d["spans"]:
            self.assertEqual(set(s), {"class", "file", "web"})
            self.assertIn(s["class"], compare.SPAN_CLASSES)
        return d

    def test_same(self):
        d = self.assertDiff("We study x.", "We study x.", "same", [])
        self.assertEqual(d["spans"], [])

    def test_empty(self):
        self.assertDiff("", "", "same", [])
        self.assertDiff("A word.", "", "differs", ["SUBSTANTIVE"])

    def test_whitespace(self):
        self.assertDiff("First part.\n\nSecond  part.", "First part. Second part.", "minor", ["whitespace"])

    def test_punctuation_spacing(self):
        self.assertDiff("word, next (x) end.", "word , next ( x ) end .", "minor", ["punctuation spacing"])

    def test_quote_dash(self):
        self.assertDiff("the “model” in 1990–2000 isn’t", 'the "model" in 1990-2000 isn\'t',
                        "minor", ["quote or dash variant"])

    def test_case(self):
        self.assertDiff("Deep Learning for Images", "deep learning for images", "minor", ["case"])

    def test_math_tex_vs_unicode(self):
        self.assertDiff(r"with $\alpha$ = 0.5 and $x^{2}$ terms", "with α = 0.5 and x2 terms",
                        "minor", ["math rendering"])

    def test_math_inf_tags_and_subscript_digits(self):
        self.assertDiff("CO2 emissions", "CO<inf>2</inf> emissions", "minor", ["math rendering"])
        self.assertDiff("CO₂ emissions", "CO2 emissions", "minor", ["math rendering"])
        self.assertDiff(r"$\mathrm{CO}_2$ emissions", "CO2 emissions", "minor", ["math rendering"])

    def test_math_value_change_is_substantive(self):
        d = diff(r"$\alpha$ = 0.5", "α = 0.7")
        self.assertEqual(d["result"], "differs")
        self.assertIn("SUBSTANTIVE", d["classes"])
        self.assertDiff("α = 0.5", "α = 0.7", "differs", ["SUBSTANTIVE"])

    def test_leading_label(self):
        d = self.assertDiff("We study x.", "Abstract: We study x.", "minor", ["leading label"])
        self.assertEqual(d["spans"][0]["file"].strip(), "Abstract:")
        self.assertDiff("Abstract—We study x.", "We study x.", "minor", ["leading label"])
        self.assertDiff("ABSTRACT We study x.", "We study x.", "minor", ["leading label"])

    def test_abstraction_not_a_label(self):
        self.assertDiff("Abstractions help.", "help.", "differs", ["SUBSTANTIVE"])

    def test_trailing_copyright(self):
        web = "We study x. Results hold."
        file = "We study x. Results hold. © 2021 Elsevier Ltd. All rights reserved."
        d = self.assertDiff(web, file, "minor", ["trailing copyright line"])
        self.assertTrue(d["spans"][0]["file"].startswith("© 2021"))
        self.assertEqual(d["spans"][0]["web"], "")

    def test_trailing_copyright_variants(self):
        base = "We study x."
        for tail in (" Copyright © 2020 The Authors. Published by Elsevier B.V.",
                     " (c) 2019 Wiley Periodicals, Inc.",
                     " Crown Copyright 2018.",
                     " This article is protected by copyright. All rights reserved.",
                     " All rights reserved.",
                     "\n\n© 2022 IEEE."):
            self.assertDiff(base + tail, base, "minor", ["trailing copyright line"])

    def test_both_copyright_lines_differ(self):
        self.assertDiff("We study x. © 2020 The Authors.", "We study x. © 2021 Elsevier Ltd.",
                        "minor", ["trailing copyright line"])

    def test_published_by_sentence_is_content(self):
        d = diff("We study x. Published by X Press. All rights reserved.", "We study x.")
        self.assertEqual(d["result"], "differs")
        self.assertIn("trailing copyright line", d["classes"])

    def test_copyright_word_in_content_is_substantive(self):
        self.assertDiff("Copyright law matters. We study x.", "We study x.", "differs", ["SUBSTANTIVE"])

    def test_substantive_word_changed(self):
        d = self.assertDiff("Rates increase with load.", "Rates decrease with load.", "differs", ["SUBSTANTIVE"])
        self.assertEqual(d["spans"], [{"class": "SUBSTANTIVE", "file": "decrease", "web": "increase"}])

    def test_substantive_word_added_and_removed(self):
        self.assertDiff("We study the large x.", "We study the x.", "differs", ["SUBSTANTIVE"])
        self.assertDiff("We study x.", "We study x again.", "differs", ["SUBSTANTIVE"])

    def test_word_split_is_substantive(self):
        self.assertDiff("a data set here", "a dataset here", "differs", ["SUBSTANTIVE"])

    def test_mixed_classes(self):
        d = diff("Abstract: The “big” model improves results  here.",
                 "The \"big\" model worsens results here.")
        self.assertEqual(d["result"], "differs")
        for c in ("leading label", "quote or dash variant", "whitespace", "SUBSTANTIVE"):
            self.assertIn(c, d["classes"])
        self.assertEqual(d["classes"], [c for c in compare.SPAN_CLASSES if c in d["classes"]])

    def test_long_text_runs(self):
        a = " ".join("word%d" % i for i in range(600))
        b = a.replace("word300", "Word300")
        self.assertDiff(a, b, "minor", ["case"])


class TestTitleAuthorsVenue(unittest.TestCase):
    def test_title_similarity(self):
        self.assertEqual(title_similarity("Deep Learning: A Survey", "deep learning - a survey"), 1.0)
        self.assertGreaterEqual(title_similarity("A study of visual analytics for networks",
                                                 "A study of visual analytic for networks"), 0.95)
        self.assertLess(title_similarity("Visual analytics of graphs", "Sound synthesis on chips"), 0.95)
        self.assertEqual(title_similarity("", "x"), 0.0)

    def test_same_title_with_subtitle(self):
        self.assertTrue(same_title("Graphs: A Review", "graphs", subtitle_b="a review"))
        self.assertTrue(same_title("Graphs – a review", "Graphs: A Review"))
        self.assertFalse(same_title("Graphs", "Trees"))

    def test_family_key(self):
        self.assertEqual(family_key("Müller"), "muller")
        self.assertEqual(family_key("Müller"), "muller")
        self.assertEqual(family_key("O’Brien"), "obrien")

    def test_same_authors(self):
        a = [{"family": "Müller", "given": "A."}, {"family": "Smith", "given": "B"}, {"family": "Ng"}]
        b = [{"family": "Muller", "given": "Anna"}, {"family": "SMITH", "given": "Bo"}, {"family": "Ng"}]
        self.assertTrue(same_authors(a, b))
        self.assertTrue(same_authors(a, b[:2]))  # cut after N names
        self.assertFalse(same_authors(a, list(reversed(b))))
        self.assertFalse(same_authors(a, [{"family": "Miller"}]))
        self.assertFalse(same_authors([], b))
        self.assertTrue(same_authors(["Smith"], [{"family": "smith"}]))

    def test_same_venue(self):
        self.assertTrue(same_venue({"issn": "1234-567x"}, {"issn": ["0000-0000", "1234567X"]}))
        self.assertTrue(same_venue({"openalex_source_id": "https://openalex.org/S123"},
                                   {"openalex_source_id": "S123"}))
        self.assertFalse(same_venue({"issn": ["1111-1111"]}, {"issn": ["2222-2222"]}))
        self.assertFalse(same_venue({}, {}))
        self.assertFalse(same_venue({"venue": "J. X"}, {"venue": "J. X"}))

    def test_year_match(self):
        self.assertEqual(year_match(2020, "2020"), "same")
        self.assertEqual(year_match("2021-01-05", 2020), "online vs print")
        self.assertIsNone(year_match(2018, 2020))
        self.assertIsNone(year_match(None, 2020))

    def test_identity_gate(self):
        rec = {"title": "Visual analytics for sensor networks", "authors": [{"family": "Kováč"}], "year": 2021}
        ok, info = identity_gate({"title": "Visual Analytics for Sensor Networks.",
                                  "authors": [{"family": "Kovac"}], "year": "2022"}, rec)
        self.assertTrue(ok, info)
        ok, info = identity_gate({"title": "Visual analytics for sensor networks",
                                  "authors": [{"family": "Other"}], "year": 2021}, rec)
        self.assertFalse(ok)
        self.assertFalse(info["first_author_ok"])
        ok, _ = identity_gate({"title": "Visual analytics for sensor networks",
                               "first_family": "Kovac", "year": 2019}, rec)
        self.assertFalse(ok)
        ok, _ = identity_gate({"title": "Audio synthesis", "first_family": "Kovac", "year": 2021}, rec)
        self.assertFalse(ok)

    def test_normalise_doi(self):
        self.assertEqual(normalise_doi("https://doi.org/10.1000/ABC.1"), "10.1000/abc.1")
        self.assertEqual(normalise_doi("doi:10.1000/x"), "10.1000/x")
        self.assertEqual(normalise_doi(None), "")


if __name__ == "__main__":
    unittest.main()
