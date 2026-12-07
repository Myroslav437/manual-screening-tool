"""Tests for pipeline/textcanon.py (spec section 7.2). Hand-written synthetic cases only."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "pipeline"))

import unittest

from textcanon import canonicalise, CanonError, TRANSFORM_NAMES


class TestJats(unittest.TestCase):
    def test_alternatives_keeps_mathml_only(self):
        raw = (r'<jats:p>Value <jats:inline-formula><jats:alternatives>'
               r'<jats:tex-math>$\alpha = 1$</jats:tex-math>'
               r'<mml:math><mml:mi>&#x03B1;</mml:mi><mml:mo>=</mml:mo><mml:mn>1</mml:mn></mml:math>'
               r'<jats:inline-graphic xlink:href="x.gif"/>'
               r'</jats:alternatives></jats:inline-formula> holds.</jats:p>')
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "Value α=1 holds.")
        self.assertIn("parse_jats", tr)
        self.assertIn("math_mathml", tr)
        self.assertNotIn("math_tex", tr)
        self.assertNotIn("parse_jats_html_fallback", tr)

    def test_alternatives_unprefixed_with_mathml(self):
        raw = (r'<p>Let <inline-formula><alternatives><tex-math>\beta</tex-math>'
               r'<mml:math><mml:msub><mml:mi>x</mml:mi><mml:mn>2</mml:mn></mml:msub></mml:math>'
               r'</alternatives></inline-formula>.</p>')
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "Let x2.")
        self.assertIn("math_mathml", tr)

    def test_ieee_tex_math_kept_verbatim(self):
        raw = (r'<p>Abstract—We bound <inline-formula><tex-math notation="LaTeX">$\mathcal{O}(n^{2})$'
               r'</tex-math></inline-formula> steps.</p>')
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, r"We bound $\mathcal{O}(n^{2})$ steps.")
        self.assertIn("math_tex", tr)
        self.assertIn("abstract_label_removed", tr)

    def test_first_child_title_abstract_removed(self):
        raw = "<jats:title>ABSTRACT</jats:title><jats:p>Body text.</jats:p>"
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "Body text.")
        self.assertIn("abstract_title_removed", tr)

    def test_title_abstract_not_first_child_is_kept(self):
        raw = "<jats:p>Intro.</jats:p><jats:title>Abstract</jats:title><jats:p>Body.</jats:p>"
        text, _ = canonicalise(raw, "jats")
        self.assertEqual(text, "Intro.\n\nAbstract: Body.")

    def test_structured_abstract_section_titles(self):
        raw = ("<jats:title>Abstract</jats:title>"
               "<jats:sec>\n  <jats:title>Background</jats:title>\n  <jats:p>First part.</jats:p>\n</jats:sec>"
               "<jats:sec><jats:title>Methods:</jats:title><jats:p>Second part.</jats:p>"
               "<jats:p>Second paragraph.</jats:p></jats:sec>")
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "Background: First part.\n\nMethods: Second part.\n\nSecond paragraph.")
        self.assertIn("section_title", tr)
        self.assertIn("abstract_title_removed", tr)

    def test_sub_and_inline_italics_no_space(self):
        raw = ("<jats:p>Emissions of CO<jats:sub>2</jats:sub> in <jats:italic>Escherichia</jats:italic>"
               " and <jats:bold>bold</jats:bold>x<jats:sup>2</jats:sup>.</jats:p>")
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "Emissions of CO2 in Escherichia and boldx2.")
        self.assertIn("inline_unwrapped", tr)

    def test_entities_decoded_exactly_once(self):
        raw = "<jats:p>A &amp; B, x &lt; y, literal &amp;lt; stays, nbsp&nbsp;here, &#233;</jats:p>"
        text, _ = canonicalise(raw, "jats")
        self.assertEqual(text, "A & B, x < y, literal &lt; stays, nbsp here, é")

    def test_paragraphs(self):
        raw = "<jats:p>One.</jats:p>\n\n\n<jats:p>  Two\n  lines. </jats:p><jats:p></jats:p>"
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "One.\n\nTwo lines.")
        self.assertIn("block_to_paragraph", tr)
        self.assertIn("whitespace_collapsed", tr)

    def test_xml_declaration_and_namespaced_document(self):
        raw = ('<?xml version="1.0"?><abstract xmlns="http://jats.nlm.nih.gov" '
               'xmlns:mml="http://www.w3.org/1998/Math/MathML"><p>Hello <italic>w</italic>orld.</p></abstract>')
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "Hello world.")
        self.assertIn("parse_jats", tr)

    def test_not_well_formed_falls_back(self):
        raw = "<jats:p>a < b and c &amp; d</jats:p>"
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "a < b and c & d")
        self.assertIn("parse_jats_html_fallback", tr)

    def test_double_escaped_inside_jats(self):
        raw = "<jats:p>The &lt;i&gt;in vitro&lt;/i&gt; H&lt;sub&gt;2&lt;/sub&gt;O test.</jats:p>"
        text, tr = canonicalise(raw, "jats")
        self.assertEqual(text, "The in vitro H2O test.")
        self.assertIn("double_escaped_tags_removed", tr)


class TestHtml(unittest.TestCase):
    def test_double_escaped_html(self):
        raw = "<p>We &lt;i&gt;measure&lt;/i&gt; CO&lt;sub&gt;2&lt;/sub&gt; &amp;amp; more.</p>"
        text, tr = canonicalise(raw, "html")
        self.assertEqual(text, "We measure CO2 &amp; more.")
        self.assertIn("double_escaped_tags_removed", tr)
        self.assertIn("parse_html", tr)

    def test_html_sub_and_br(self):
        raw = "<div>CO<sub>2</sub> uptake<br>next line<br/>third</div>"
        text, _ = canonicalise(raw, "html")
        self.assertEqual(text, "CO2 uptake\n\nnext line\n\nthird")

    def test_html_inline_no_space_added(self):
        raw = "<p><b>Bold</b><i>italic</i> <em>em</em><span class='x'>span</span></p>"
        text, _ = canonicalise(raw, "html")
        self.assertEqual(text, "Bolditalic emspan")

    def test_html_headings_as_section_titles(self):
        raw = "<h4>Background</h4>Some text.<h4>Methods</h4>More text."
        text, tr = canonicalise(raw, "html")
        self.assertEqual(text, "Background: Some text.\n\nMethods: More text.")
        self.assertIn("section_title", tr)

    def test_html_script_dropped_and_list(self):
        raw = "<ul><li>One</li><li>Two</li></ul><script>var x=1;</script>"
        text, _ = canonicalise(raw, "html")
        self.assertEqual(text, "One\n\nTwo")

    def test_html_math_without_latexml_keeps_text(self):
        raw = '<p>x <math alttext="y"><mi>z</mi></math></p>'
        text, _ = canonicalise(raw, "html")
        self.assertEqual(text, "x z")

    def test_no_nfkc_no_quote_or_dash_change(self):
        raw = "<p>“Quoted” — en–dash, ﬁne, x², µm, ALL CAPS</p>"
        text, _ = canonicalise(raw, "html")
        self.assertEqual(text, "“Quoted” — en–dash, ﬁne, x², µm, ALL CAPS")

    def test_tex_and_specials_kept(self):
        raw = r"<p>Use $\sum_{i} x_i$ &lt;tag&gt; &quot;q&quot; &#39;s&#39;</p>"
        text, _ = canonicalise(raw, "html")
        self.assertEqual(text, r"""Use $\sum_{i} x_i$ <tag> "q" 's'""")


class TestLatexml(unittest.TestCase):
    def test_alttext_and_abstract_heading(self):
        raw = ('<div class="ltx_abstract"><h6 class="ltx_title ltx_title_abstract">Abstract</h6>'
               '<p class="ltx_p">Let <math alttext="x^{2}+\\alpha" class="ltx_Math"><semantics>'
               '<mi>x</mi></semantics></math> be &amp; stay.</p></div>')
        text, tr = canonicalise(raw, "latexml")
        self.assertEqual(text, "Let x^{2}+\\alpha be & stay.")
        self.assertIn("math_alttext", tr)
        self.assertIn("abstract_title_removed", tr)
        self.assertIn("parse_latexml", tr)


class TestText(unittest.TestCase):
    def test_abstract_dash_prefix(self):
        for raw in ("Abstract—We show.", "Abstract: We show.", "  Abstract. We show.",
                    "Abstract–We show.", "Abstract - We show.", "AbstractWe show."):
            text, tr = canonicalise(raw, "text")
            self.assertEqual(text, "We show.", raw)
            self.assertIn("abstract_label_removed", tr)

    def test_abstraction_word_not_stripped(self):
        text, tr = canonicalise("Abstractions help.", "text")
        self.assertEqual(text, "Abstractions help.")
        self.assertNotIn("abstract_label_removed", tr)

    def test_hard_wrapped_text(self):
        text, tr = canonicalise("  We study\n  wrapped   lines.\n\nSecond  para.\n", "text")
        self.assertEqual(text, "We study wrapped lines.\n\nSecond para.")
        self.assertEqual(tr, ["whitespace_collapsed"])

    def test_text_entities_not_decoded(self):
        text, tr = canonicalise("A &amp; B", "text")
        self.assertEqual(text, "A &amp; B")
        self.assertEqual(tr, [])

    def test_text_double_escaped_tags_removed(self):
        text, tr = canonicalise("<p>We <i>see</i> H<sub>2</sub>O.</p>", "text")
        self.assertEqual(text, "We see H2O.")
        self.assertIn("double_escaped_tags_removed", tr)

    def test_other_tags_not_removed_in_step5(self):
        text, _ = canonicalise("a <pre>b</pre> <sup>c</sup>", "text")
        self.assertEqual(text, "a <pre>b</pre> c")

    def test_none_and_bad_kind(self):
        self.assertEqual(canonicalise(None, "text"), ("", []))
        with self.assertRaises(CanonError):
            canonicalise("x", "markdown")

    def test_transform_names_known(self):
        raw = "<jats:title>Abstract</jats:title><jats:p>A <jats:italic>b</jats:italic>.</jats:p>"
        _, tr = canonicalise(raw, "jats")
        for name in tr:
            self.assertIn(name, TRANSFORM_NAMES)
        self.assertEqual(tr, [n for n in TRANSFORM_NAMES if n in tr])

    def test_idempotent_on_output(self):
        raw = "<jats:sec><jats:title>Aims</jats:title><jats:p>X  y.</jats:p></jats:sec><jats:p>Z.</jats:p>"
        text, _ = canonicalise(raw, "jats")
        again, _ = canonicalise(text, "text")
        self.assertEqual(text, again)


if __name__ == "__main__":
    unittest.main()
