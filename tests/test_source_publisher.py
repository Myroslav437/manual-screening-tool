"""Tests for the S6 sources: pipeline/sources/publisher.py, repository.py, extra.py.

Real responses: tests/fixtures/raw/publisher/<case>/ (body + .meta.json sidecar, copied by
code from corpus/raw/) with records.json (record_id, title, year, doi, url copied by code from
corpus/records_input.json). Everything else is synthetic. No network.
"""
import sys, pathlib
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'pipeline'))

import hashlib
import json
import os
import shutil
import tempfile
import unittest

import textcanon
from sources import publisher as P
from sources import repository as R
from sources import extra as X

FIX = HERE / 'fixtures' / 'raw' / 'publisher'


def fixture_records():
    p = FIX / 'records.json'
    if not p.is_file():
        return {}
    with open(p, encoding='utf-8') as f:
        return {r['record_id']: r for r in json.load(f)}


def write_raw(d, name, body, *, url='https://example.org/p', final_url=None, status=200,
              classification='OK', ctype='text/html; charset=utf-8'):
    d.mkdir(parents=True, exist_ok=True)
    if isinstance(body, str):
        body = body.encode('utf-8')
    (d / name).write_bytes(body)
    meta = {'url': url, 'final_url': final_url or url, 'http_status': status,
            'headers': {'content-type': ctype, 'x-amzn-waf-action': None, 'cf-mitigated': None,
                        'retry-after': None},
            'fetched_at': '2026-12-04T00:00:00Z', 'sha256': hashlib.sha256(body).hexdigest(),
            'classification': classification}
    (d / (name + '.meta.json')).write_text(json.dumps(meta), encoding='utf-8')
    return d / name


def rec(rid='T9001', title='A Synthetic Study of Glyph Layouts for Streams', year='2024',
        doi='10.9999/synthetic.1', url='https://example.org/p', reference=None):
    r = {'record_id': rid, 'file_fields': {'title': title, 'year': year, 'doi': doi, 'url': url,
                                           'abstract': None, 'venue': None}}
    if reference is not None:
        r['reference'] = reference
    return r


PAGE = """<!DOCTYPE html><html><head><title>Landing</title>
<meta name="citation_title" content="A Synthetic Study of Glyph Layouts for Streams">
<meta name="citation_author" content="Kowalski, Anna">
<meta name="citation_author" content="Smith,  Bob">
<meta name="citation_publication_date" content="2024/03/01">
<meta name="citation_journal_title" content="Journal of Synthetic Things &amp; Stuff">
<meta name="citation_issn" content="1234-567x">
<meta name="citation_doi" content="doi:10.9999/SYNTHETIC.1">
<meta name="citation_abstract" content="Abstract: We lay out &lt;i&gt;glyphs&lt;/i&gt; for CO&lt;sub&gt;2&lt;/sub&gt;   streams &amp; more.">
<meta name="citation_pdf_url" content="/pdf/1.pdf">
</head><body></body></html>"""


class TestExtract(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_meta_fields(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE, url='https://doi.org/10.9999/synthetic.1',
                       final_url='https://example.org/article/1')
        c = P.parse(rp, rec(), 'publisher')
        f = c['fields']
        self.assertEqual(c['identity']['matched_by'], 'doi')
        self.assertTrue(c['identity']['doi_match'])
        self.assertEqual(f['title']['value'], 'A Synthetic Study of Glyph Layouts for Streams')
        self.assertEqual(f['abstract']['value'], 'We lay out glyphs for CO2 streams & more.')
        self.assertIn('abstract_label_removed', f['abstract']['transforms'])
        self.assertIn('double_escaped_tags_removed', f['abstract']['transforms'])
        self.assertEqual(f['abstract']['pointer'], "(//meta[@name='citation_abstract'])[1]/@content")
        self.assertEqual(f['authors']['value'], [{'family': 'Kowalski', 'given': 'Anna'},
                                                 {'family': 'Smith', 'given': 'Bob'}])
        self.assertEqual(f['year']['value'], 2024)
        self.assertEqual(f['venue']['value'], 'Journal of Synthetic Things & Stuff')
        self.assertEqual(f['issn']['value'], ['1234-567X'])
        self.assertEqual(f['doi']['value'], '10.9999/synthetic.1')
        self.assertEqual(f['landing_url']['value'], 'https://example.org/article/1')
        # citation_pdf_url without a saved PDF fetch is not an open-access link
        self.assertNotIn('oa_pdf_urls', f)

    def test_pdf_url_counts_when_saved_fetch_is_pdf(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE, final_url='https://example.org/article/1')
        write_raw(self.tmp, 'publisher_2.pdf', b'%PDF-1.7\n%synthetic\n', url='https://example.org/pdf/1.pdf',
                  ctype='application/pdf')
        c = P.parse(rp, rec(), 'publisher')
        self.assertEqual(c['fields']['oa_pdf_urls']['value'], ['https://example.org/pdf/1.pdf'])

    def test_pdf_url_paywall_html_not_counted(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE, final_url='https://example.org/article/1')
        write_raw(self.tmp, 'publisher_2.html', '<html><title>Log in</title></html>',
                  url='https://example.org/pdf/1.pdf')
        c = P.parse(rp, rec(), 'publisher')
        self.assertNotIn('oa_pdf_urls', c['fields'])

    def test_text_is_canonicalise_of_meta_value(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE)
        c = P.parse(rp, rec(), 'publisher')
        raw_value = 'Abstract: We lay out <i>glyphs</i> for CO<sub>2</sub>   streams & more.'
        self.assertEqual(c['fields']['abstract']['value'], textcanon.canonicalise(raw_value, 'text')[0])

    def test_truncated_abstract_skipped(self):
        page = PAGE.replace('streams &amp; more.', 'streams and…')
        rp = write_raw(self.tmp, 'publisher.html', page)
        self.assertNotIn('abstract', P.parse(rp, rec(), 'publisher')['fields'])

    def test_no_comma_authors_not_split(self):
        page = PAGE.replace('Kowalski, Anna', 'Anna van Kowalski')
        rp = write_raw(self.tmp, 'publisher.html', page)
        self.assertNotIn('authors', P.parse(rp, rec(), 'publisher')['fields'])

    def test_jsonld_fallback_with_schema_url_type(self):
        ld = {'@context': 'https://schema.org', '@type': 'https://schema.org/ScholarlyArticle',
              'name': 'A Synthetic Study of Glyph Layouts for Streams',
              'description': '<p>First para.</p><p>Second &amp; last.</p>',
              'datePublished': '2024-05-01',
              'author': [{'familyName': 'Kowalski', 'givenName': 'Anna'}]}
        page = ('<html><head><script type="application/ld+json">' + json.dumps(ld)
                + '</script></head></html>')
        rp = write_raw(self.tmp, 'publisher.html', page)
        f = P.parse(rp, rec(), 'publisher')['fields']
        self.assertEqual(f['abstract']['value'], 'First para.\n\nSecond & last.')
        self.assertEqual(f['abstract']['pointer'], "(//script[@type='application/ld+json'])[1]#$.description")
        self.assertEqual(f['title']['value'], 'A Synthetic Study of Glyph Layouts for Streams')
        self.assertEqual(f['authors']['value'], [{'family': 'Kowalski', 'given': 'Anna'}])
        self.assertEqual(f['year']['value'], 2024)

    def test_doi_mismatch_and_other_title_rejected(self):
        page = PAGE.replace('10.9999/SYNTHETIC.1', '10.9999/other').replace(
            'A Synthetic Study of Glyph Layouts for Streams', 'Proceedings front matter')
        rp = write_raw(self.tmp, 'publisher.html', page)
        c = P.parse(rp, rec(), 'publisher')
        self.assertTrue(c['identity']['rejected'])
        self.assertEqual(c['fields'], {})

    def test_version_doi_with_same_title_accepted_without_doi_field(self):
        page = PAGE.replace('10.9999/SYNTHETIC.1', '10.9999/synthetic.2')
        rp = write_raw(self.tmp, 'publisher.html', page)
        c = P.parse(rp, rec(), 'publisher')
        self.assertFalse(c['identity']['doi_match'])
        self.assertNotIn('rejected', c['identity'])
        self.assertNotIn('doi', c['fields'])
        self.assertIn('abstract', c['fields'])

    def test_challenge_page(self):
        page = '<html><head><title>Client Challenge</title></head><body>enable JavaScript</body></html>'
        rp = write_raw(self.tmp, 'publisher.html', page, final_url='https://example.org/landing')
        c = P.parse(rp, rec(), 'publisher')
        self.assertEqual(c['page'], 'challenge')
        self.assertEqual(c['classification'], 'BLOCKED')
        self.assertEqual(c['raw_classification'], 'OK')
        self.assertEqual(c['blocked_reason'], 'challenge_page')
        self.assertEqual(sorted(c['fields']), ['landing_url'])
        # the same for repository and extra pages
        rp = write_raw(self.tmp, 'extra.html', page, final_url='https://example.org/landing')
        c = P.parse(rp, rec(reference={'title': 'x', 'year': 2024, 'first_family': 'K'}), 'extra')
        self.assertEqual(c['classification'], 'BLOCKED')
        self.assertEqual(sorted(c['fields']), ['landing_url'])

    def test_block_page_text(self):
        page = ('<html><head><title>UBC</title><meta name="description" content=""></head><body>'
                '<p>Sorry for the inconvenience. Your request was blocked because our system '
                'detected unusual activity.</p><script>var a = 1;</script></body></html>')
        rp = write_raw(self.tmp, 'extra.html', page, url='https://repo.example.org/media/download/pdf/1')
        c = P.parse(rp, rec(reference={'title': 'x', 'year': 2024, 'first_family': 'K'}), 'extra')
        self.assertEqual(c['classification'], 'BLOCKED')
        self.assertEqual(c['blocked_reason'], 'block_page')
        self.assertEqual(c['page'], 'blocked')
        # the phrase inside a script, or on a real article page, is not a block page
        page2 = ('<html><head><title>T</title></head><body><script>"your request was blocked"'
                 '</script></body></html>')
        rp = write_raw(self.tmp, 'extra_2.html', page2)
        self.assertEqual(P.parse(rp, rec(reference={'title': 'x', 'year': 2024, 'first_family': 'K'}),
                                 'extra')['classification'], 'OK')
        rp = write_raw(self.tmp, 'publisher.html', PAGE.replace('</head>', '</head>Your request was blocked'))
        self.assertEqual(P.parse(rp, rec(), 'publisher')['classification'], 'OK')

    def test_refusal_status_is_blocked(self):
        for status in (403, 418):
            rp = write_raw(self.tmp, 'repository.html', '<html>Error Code: %d</html>' % status,
                           status=status, classification='ERROR', final_url='https://example.org/stamp')
            c = P.parse(rp, rec(), 'repository')
            self.assertEqual(c['classification'], 'BLOCKED', status)
            self.assertEqual(c['raw_classification'], 'ERROR')
            self.assertEqual(c['blocked_reason'], 'http_%d' % status)
            self.assertEqual(sorted(c['fields']), ['landing_url'])

    def test_blocked_keeps_only_landing_url(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE, status=202, classification='BLOCKED',
                       final_url='https://example.org/landing')
        c = P.parse(rp, rec(), 'publisher')
        self.assertEqual(c['classification'], 'BLOCKED')
        self.assertEqual(sorted(c['fields']), ['landing_url'])

    def test_error_has_no_fields(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE, status=500, classification='ERROR')
        c = P.parse(rp, rec(), 'publisher')
        self.assertEqual(c['fields'], {})
        self.assertEqual(c['classification'], 'ERROR')
        self.assertNotIn('raw_classification', c)

    def test_pure_portal_abstract(self):
        cls = 'rendering rendering_researchoutput  rendering_researchoutput_abstractportal rendering_abstractportal'
        body = ('Filler sentence about glyph layouts for streams. ' * 6).strip()
        page = PAGE.replace('<meta name="citation_abstract"', '<meta name="x_unused"').replace(
            '<body></body>', '<body><div class="%s"><div class="textblock"><p>%s &amp; more.</p></div></div>'
            '<div class="textblock"><p>other</p></div></body>' % (cls, body))
        rp = write_raw(self.tmp, 'extra.html', page)
        f = P.parse(rp, rec(), 'publisher')['fields']
        self.assertEqual(f['abstract']['value'], body + ' & more.')
        self.assertEqual(f['abstract']['pointer'], "//div[@class='%s']/div[@class='textblock']" % cls)
        self.assertIn('parse_html', f['abstract']['transforms'])

    def test_deterministic(self):
        rp = write_raw(self.tmp, 'publisher.html', PAGE)
        self.assertEqual(P.parse(rp, rec(), 'publisher'), P.parse(rp, rec(), 'publisher'))


class TestIdentityGate(unittest.TestCase):
    """7.1: title >= 0.95, same first-author family name, year +-1 (extra URLs; repository
    pages without the record's DOI)."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.page = PAGE.replace('<meta name="citation_doi" content="doi:10.9999/SYNTHETIC.1">', '')
        self.ref = {'title': 'A Synthetic Study of Glyph Layouts for Streams', 'year': 2024,
                    'first_family': 'Kowalski', 'first_family_source': 'crossref'}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extra_pass(self):
        rp = write_raw(self.tmp, 'extra.html', self.page)
        c = P.parse(rp, rec(reference=self.ref), 'extra')
        self.assertNotIn('rejected', c['identity'])
        self.assertTrue(c['identity']['gate']['title_ok'])
        self.assertIn('abstract', c['fields'])

    def test_extra_wrong_author(self):
        rp = write_raw(self.tmp, 'extra.html', self.page)
        ref = dict(self.ref, first_family='Nowak')
        c = P.parse(rp, rec(reference=ref), 'extra')
        self.assertTrue(c['identity']['rejected'])
        self.assertFalse(c['identity']['gate']['first_author_ok'])
        self.assertEqual(c['fields'], {})

    def test_extra_year_out_of_range(self):
        rp = write_raw(self.tmp, 'extra.html', self.page)
        c = P.parse(rp, rec(reference=dict(self.ref, year=2020)), 'extra')
        self.assertTrue(c['identity']['rejected'])

    def test_extra_title_differs(self):
        rp = write_raw(self.tmp, 'extra.html', self.page)
        ref = dict(self.ref, title='A Synthetic Study of Glyph Layouts for Graphs and Trees')
        c = P.parse(rp, rec(reference=ref), 'extra')
        self.assertTrue(c['identity']['rejected'])
        self.assertFalse(c['identity']['gate']['title_ok'])

    def test_extra_no_reference_author_fails(self):
        rp = write_raw(self.tmp, 'extra.html', self.page)
        c = P.parse(rp, rec(reference=dict(self.ref, first_family='')), 'extra')
        self.assertTrue(c['identity']['rejected'])

    def test_extra_never_accepted_on_doi_alone(self):
        # an extra page that carries the record's DOI still has to pass the gate
        rp = write_raw(self.tmp, 'extra.html', PAGE)
        c = P.parse(rp, rec(reference=dict(self.ref, first_family='Nowak')), 'extra')
        self.assertTrue(c['identity']['rejected'])

    def test_given_family_author_matches_reference(self):
        page = self.page.replace('Kowalski, Anna', 'Anna Kowalski')
        rp = write_raw(self.tmp, 'extra.html', page)
        c = P.parse(rp, rec(reference=self.ref), 'extra')
        self.assertNotIn('rejected', c['identity'])
        self.assertNotIn('authors', c['fields'])

    def test_given_family_split_by_reference_families(self):
        page = self.page.replace('Kowalski, Anna', 'Anna van Kowalski').replace('Smith,  Bob', 'Bob  Smith')
        rp = write_raw(self.tmp, 'extra.html', page)
        ref = dict(self.ref, first_family='van Kowalski', families=['van Kowalski', 'Smith'])
        c = P.parse(rp, rec(reference=ref), 'extra')
        self.assertNotIn('rejected', c['identity'])
        a = c['fields']['authors']
        self.assertEqual(a['value'], [{'family': 'van Kowalski', 'given': 'Anna'},
                                      {'family': 'Smith', 'given': 'Bob'}])
        self.assertIn('split_given_family_by_reference', a['transforms'])
        self.assertEqual(a['pointer'], "//meta[@name='citation_author']/@content")
        # a count or name mismatch gives no authors field
        for fams in (['van Kowalski'], ['Kowalski', 'Smith'], ['van Kowalski', 'Jones']):
            c = P.parse(rp, rec(reference=dict(ref, families=fams)), 'extra')
            self.assertNotIn('authors', c['fields'], fams)
        # publisher pages are never split this way
        rp = write_raw(self.tmp, 'publisher.html', page)
        self.assertNotIn('authors', P.parse(rp, rec(reference=ref), 'publisher')['fields'])

    def test_pure_thesis_page_og_title_person_and_year(self):
        page = ('<html><head><title>Portal</title>'
                '<meta property="og:title" content="A Synthetic Study of Glyph Layouts for Streams"/></head>'
                '<body><ul class="relations persons"><li>Anna KOWALSKI</li></ul>'
                '<div class="rendering rendering_studentthesisdetails"><h3 class="subheader">Abstract</h3>'
                'text<table class="properties"><tbody><tr><th>Date of Award</th><td>'
                '<span class="date">2024</span></td></tr></tbody></table></div>'
                '<span class="date">1999</span></body></html>')
        rp = write_raw(self.tmp, 'extra.html', page)
        c = P.parse(rp, rec(reference=self.ref), 'extra')
        self.assertNotIn('rejected', c['identity'])
        f = c['fields']
        self.assertEqual(f['title']['pointer'], "(//meta[@property='og:title'])[1]/@content")
        self.assertEqual(f['year']['value'], 2024)
        self.assertEqual(f['year']['pointer'], "//table[@class='properties']//span[@class='date']/text()")
        self.assertNotIn('authors', f)
        # without the persons list the first-author check fails
        rp = write_raw(self.tmp, 'extra_2.html', page.replace('Anna KOWALSKI', 'Anna NOWAK'))
        self.assertTrue(P.parse(rp, rec(reference=self.ref), 'extra')['identity']['rejected'])
        # og:title is not used on publisher pages
        rp = write_raw(self.tmp, 'publisher.html', page)
        self.assertNotIn('title', P.parse(rp, rec(), 'publisher')['fields'])

    def test_pdf_date_year(self):
        self.assertEqual(P.pdf_date_year("D:20241008044606Z"), 2024)
        self.assertEqual(P.pdf_date_year("D:20241008004732-04'00'"), 2024)
        self.assertEqual(P.pdf_date_year('2023-05-01T10:00:00'), 2023)
        self.assertIsNone(P.pdf_date_year(''))
        self.assertIsNone(P.pdf_date_year(None))

    def test_extra_page_pdf_needs_its_own_gate(self):
        try:
            import pymupdf as fitz
        except Exception:
            import fitz

        def pdf(author):
            doc = fitz.open()
            pg = doc.new_page()
            pg.insert_text((72, 90), 'A Synthetic Study of Glyph Layouts for Streams', fontsize=12)
            pg.insert_text((72, 120), author + ' 2024', fontsize=10)
            b = doc.tobytes()
            doc.close()
            return b
        for author, expect in (('Anna Kowalski', ['https://example.org/pdf/1.pdf']), ('Jan Nowak', None)):
            d = self.tmp / author.split()[1]
            rp = write_raw(d, 'extra.html', self.page, final_url='https://example.org/article/1')
            write_raw(d, 'extra_2.pdf', pdf(author), url='https://example.org/pdf/1.pdf', ctype='application/pdf')
            c = P.parse(rp, rec(reference=self.ref), 'extra')
            self.assertNotIn('rejected', c['identity'])
            self.assertEqual((c['fields'].get('oa_pdf_urls') or {}).get('value'), expect, author)

    def test_repository_with_record_doi_is_doi_matched(self):
        rp = write_raw(self.tmp, 'repository.html', PAGE)
        c = P.parse(rp, rec(reference=dict(self.ref, first_family='Nowak')), 'repository')
        self.assertEqual(c['identity']['matched_by'], 'doi')
        self.assertNotIn('rejected', c['identity'])

    def test_repository_without_reference_author_needs_title_and_year(self):
        rp = write_raw(self.tmp, 'repository.html', self.page)
        c = P.parse(rp, rec(reference=dict(self.ref, first_family='')), 'repository')
        self.assertNotIn('rejected', c['identity'])
        self.assertEqual(c['identity']['gate']['author_check'], 'no_reference_author')
        c = P.parse(rp, rec(reference=dict(self.ref, first_family='', year=2019)), 'repository')
        self.assertTrue(c['identity']['rejected'])
        # with a reference author the full gate applies
        c = P.parse(rp, rec(reference=dict(self.ref, first_family='Nowak')), 'repository')
        self.assertTrue(c['identity']['rejected'])

    def test_pdf_gate(self):
        try:
            import pymupdf as fitz
        except Exception:
            import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 90), 'A Synthetic Study of Glyph', fontsize=14)
        page.insert_text((72, 110), 'Layouts for Streams', fontsize=14)
        page.insert_text((72, 140), 'Anna Kowalski and Bob Smith', fontsize=10)
        page.insert_text((72, 160), 'Workshop 2024', fontsize=10)
        pdf = doc.tobytes()
        doc.close()
        rp = write_raw(self.tmp, 'extra.pdf', pdf, url='https://example.org/a.pdf', ctype='application/pdf')
        c = P.parse(rp, rec(reference=self.ref), 'extra')
        self.assertNotIn('rejected', c['identity'])
        self.assertEqual(c['fields']['oa_pdf_urls']['value'], ['https://example.org/a.pdf'])
        c2 = P.parse(rp, rec(reference=dict(self.ref, first_family='Nowak')), 'extra')
        self.assertTrue(c2['identity']['rejected'])
        self.assertEqual(c2['fields'], {})


class TestRepositoryAndExtra(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.old = os.environ.get('SOTA_CORPUS_DIR')
        os.environ['SOTA_CORPUS_DIR'] = str(self.tmp)

    def tearDown(self):
        if self.old is None:
            os.environ.pop('SOTA_CORPUS_DIR', None)
        else:
            os.environ['SOTA_CORPUS_DIR'] = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_target_url_rules(self):
        self.assertEqual(R.target_url(rec(url='https://www.scopus.com/x?eid=1'))[1], 'scopus')
        self.assertEqual(R.target_url(rec(url='https://doi.org/10.9999/Synthetic.1'))[1], 'same_as_doi')
        self.assertEqual(R.target_url(rec(url=''))[1], 'no_url')
        self.assertEqual(R.target_url(rec(url='https://repo.example.org/h/1'))[0], 'https://repo.example.org/h/1')
        self.assertEqual(R.target_url(rec(doi=None, url='https://dx.doi.org/10.9999/x'))[0],
                         'https://dx.doi.org/10.9999/x')

    def test_scopus_never_fetched(self):
        self.assertEqual(R.fetch(rec(url='https://www.scopus.com/inward/record.uri?eid=2')), [])
        self.assertEqual(X.add_url(rec(), 'https://www.scopus.com/x')['error'], 'scopus refused (R5)')

    def test_doi_url(self):
        self.assertEqual(P.doi_url('https://doi.org/10.1109/TVCG.2024.1'), 'https://doi.org/10.1109/tvcg.2024.1')
        self.assertEqual(P.doi_url('10.1002/(SICI)1097<1::AID>3.0.CO;2-X'),
                         'https://doi.org/10.1002/(sici)1097%3C1::aid%3E3.0.co;2-x')

    def test_listed_urls_formats(self):
        d = self.tmp / 'extra_sources'
        d.mkdir()
        for i, data in enumerate((['https://a.example/1', 'https://a.example/1'],
                                  [{'url': 'https://a.example/1'}],
                                  {'urls': ['https://a.example/1', 'ftp://x']})):
            (d / 'T9001.json').write_text(json.dumps(data), encoding='utf-8')
            self.assertEqual(X.listed_urls(rec()), ['https://a.example/1'], i)

    def test_reference_from_other_candidates(self):
        cd = self.tmp / 'candidates' / 'T9001'
        cd.mkdir(parents=True)
        (cd / 'openalex.json').write_text(json.dumps({
            'identity': {'matched_by': 'doi'},
            'fields': {'authors': {'value': [{'family': 'Kowalski', 'given': 'A.'}]}}}), encoding='utf-8')
        (cd / 'crossref.json').write_text(json.dumps({
            'identity': {'matched_by': 'title_search', 'rejected': True},
            'fields': {'authors': {'value': [{'family': 'Wrong', 'given': 'C.'}]}}}), encoding='utf-8')
        (cd / 'extra.json').write_text(json.dumps({
            'identity': {'matched_by': 'url'},
            'fields': {'authors': {'value': [{'family': 'Nowak', 'given': 'B.'}]}}}), encoding='utf-8')
        ref = P.reference(rec())
        self.assertEqual(ref['first_family'], 'Kowalski')
        self.assertEqual(ref['first_family_source'], 'openalex')
        self.assertEqual(ref['year'], 2024)

    def test_build_picks_accepted_page_and_logs_rejected(self):
        ref = {'title': 'A Synthetic Study of Glyph Layouts for Streams', 'year': 2024,
               'first_family': 'Kowalski', 'first_family_source': 'crossref'}
        raw = self.tmp / 'raw' / 'T9001'
        bad = PAGE.replace('A Synthetic Study of Glyph Layouts for Streams', 'Completely different')
        write_raw(raw, 'extra.html', bad, url='https://a.example/wrong')
        write_raw(raw, 'extra_2.html', PAGE, url='https://a.example/right')
        best = X.build(rec(reference=ref))
        self.assertEqual(best['raw_path'].rsplit('/', 1)[-1], 'extra_2.html')
        self.assertEqual(len(best['rejected']), 1)
        saved = json.loads((self.tmp / 'candidates' / 'T9001' / 'extra.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['fields']['title']['value'], best['fields']['title']['value'])


class TestRealFixtures(unittest.TestCase):
    """3-5 real responses saved by httpraw (tests/fixtures/raw/publisher/<record_id>/)."""

    def setUp(self):
        self.records = fixture_records()
        if not self.records:
            self.skipTest('no real fixtures yet')

    def cases(self):
        for rid, r in sorted(self.records.items()):
            d = FIX / rid
            for mp in sorted(d.glob('*.meta.json')):
                yield rid, r, mp.with_name(mp.name[:-len('.meta.json')])

    def test_parse_real(self):
        expect = json.loads((FIX / 'expected.json').read_text(encoding='utf-8'))
        seen = 0
        for rid, r, bp in self.cases():
            source = bp.name.split('.')[0].split('_')[0]
            key = f'{rid}/{bp.name}'
            if key not in expect:
                continue
            seen += 1
            c = P.parse(bp, dict(r, reference=expect[key].get('reference')), source)
            e = expect[key]
            self.assertEqual(c['classification'], e['classification'], key)
            self.assertEqual(sorted(c['fields']), e['fields'], key)
            self.assertEqual(c.get('page'), e.get('page'), key)
            self.assertEqual(bool((c['identity'] or {}).get('rejected')), e.get('rejected', False), key)
            for f, h in e.get('sha256', {}).items():
                v = c['fields'][f]['value']
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True)
                self.assertEqual(hashlib.sha256(s.encode('utf-8')).hexdigest(), h, key + ' ' + f)
            # fidelity: a meta-tag value re-read with the standard library gives the same text
            for f in ('title', 'abstract'):
                if f in c['fields'] and c['fields'][f]['pointer'].startswith('(//meta'):
                    self.assertEqual(c['fields'][f]['value'], self._meta_value(bp, c['fields'][f]['pointer']), key)
        self.assertGreaterEqual(seen, 3)

    def _meta_value(self, bp, pointer):
        import re
        from html.parser import HTMLParser
        m = re.match(r"^\(//meta\[@(name|property)='([^']+)'\]\)\[(\d+)\]/@content$", pointer)
        attr, name, idx = m.group(1), m.group(2), int(m.group(3))
        vals = []

        class H(HTMLParser):
            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if tag == 'meta' and a.get(attr) == name and a.get('content') is not None:
                    vals.append(a['content'])
        meta = json.loads(pathlib.Path(str(bp) + '.meta.json').read_text(encoding='utf-8'))
        H(convert_charrefs=True).feed(P.decode_html(bp.read_bytes(), meta['headers']['content-type']))
        return textcanon.canonicalise(vals[idx - 1], 'text')[0]


if __name__ == '__main__':
    unittest.main()
