import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent_readiness as ar

BODY = "<p>" + "Road shoes built for daily training on pavement. " * 20 + "</p>"

PRODUCT_PAGE = """
<html lang="en"><head>
<title>Acme Road Runner</title>
<meta name="description" content="Lightweight running shoes.">
<meta property="og:title" content="Acme Road Runner">
<link rel="canonical" href="https://acme.example/shoes">
<script type="application/ld+json">
{"@context": "https://schema.org", "@graph": [
  {"@type": "Organization", "name": "Acme", "url": "https://acme.example",
   "sameAs": ["https://www.linkedin.com/company/acme"]},
  {"@type": "Product", "name": "Road Runner", "sku": "RR-1", "brand": {"@type": "Brand", "name": "Acme"},
   "image": "https://acme.example/rr.jpg", "description": "A daily trainer.",
   "aggregateRating": {"@type": "AggregateRating", "ratingValue": 4.6, "reviewCount": 212},
   "offers": {"@type": "Offer", "price": "89.00", "priceCurrency": "USD",
              "availability": "https://schema.org/InStock"}},
  {"@type": "FAQPage", "mainEntity": []}
]}
</script>
</head><body>
<h1>Road Runner</h1>
<h2>Who is it for?</h2><p>Runners who want one cushioned shoe for daily miles on pavement.</p>%s
<h2>How does it fit?</h2><p>It runs true to size, with a roomy toe box.</p>
<ul><li>Weight: 240 g</li><li>Drop: 8 mm</li><li>Upper: mesh</li></ul>
<nav><a href="/shoes/trail">Trail</a> <a href="/shoes/track">Track</a> <a href="/returns">Returns</a></nav>
</body></html>
""" % BODY

ARTICLE_PAGE = """
<html lang="en"><head><title>How to choose running shoes</title>
<meta property="og:type" content="article">
<script type="application/ld+json">
{"@type": "Article", "headline": "How to choose running shoes"%s}
</script></head><body><h1>How to choose running shoes</h1>
<h2>What matters most?</h2>%s<h2>Sizing</h2><p>Go half a size up.</p></body></html>
"""

BARE_PAGE = "<html><head><title>Acme</title></head><body><div id='app'></div><script>render()</script></body></html>"

OPEN_ROBOTS = "User-agent: *\nAllow: /\nSitemap: https://acme.example/sitemap.xml\n"
LLMS = "# Acme\n\n> Running shoes.\n\n## Products\n- [Road Runner](https://acme.example/shoes)\n"
URL = "https://acme.example/shoes"


def audit(html, robots=OPEN_ROBOTS, llms=LLMS, sitemap=None, **kwargs):
    return ar.audit_content(URL, html, robots, llms, sitemap, **kwargs)


class ScoreTests(unittest.TestCase):
    def test_good_product_page_scores_full_marks(self):
        report = audit(PRODUCT_PAGE)
        failed = [n for n, r in report["checks"].items() if r["passed"] is False]
        self.assertEqual(failed, [])
        self.assertEqual(report["score"], 100)
        self.assertIsNone(report["checks"]["Articles are dated and attributed"]["passed"])
        self.assertEqual(report["categories"]["Catalog"], {"earned": 20, "possible": 20})
        self.assertIn("ratings", report["checks"]["Product detail for matching and comparison"]["detail"])

    def test_weights_add_up_to_100(self):
        self.assertEqual(sum(ar.WEIGHTS.values()), 100)

    def test_checks_that_do_not_apply_are_left_out_of_the_score(self):
        report = audit(ARTICLE_PAGE % (', "author": {"name": "Sam"}, "dateModified": "2026-01-05"', BODY))
        self.assertNotIn("Catalog", report["categories"])
        self.assertIsNone(report["checks"]["Products readable by agents"]["passed"])
        possible = sum(c["possible"] for c in report["categories"].values())
        self.assertEqual(possible, 76)  # no catalog (20) and no FAQ or product names to compare (4)
        failed = {n: ar.WEIGHTS[n] for n, r in report["checks"].items() if r["passed"] is False}
        self.assertEqual(failed, {"Links a crawler can follow": 4,
                                  "Questions are asked and answered": 6,
                                  "Sections open with a direct answer": 8,
                                  "Lists or tables that can be lifted": 4,
                                  "Claims backed by figures and sources": 4,
                                  "Page metadata": 3, "Organization identity": 10})
        self.assertEqual(report["score"], round(100 * (76 - 39) / 76))

    def test_javascript_only_page(self):
        report = audit(BARE_PAGE, robots=None, llms=None)
        checks = report["checks"]
        self.assertFalse(checks["Content readable without JavaScript"]["passed"])
        self.assertFalse(checks["Headings give the page a clear structure"]["passed"])
        self.assertTrue(checks["AI search and user agents can fetch the page"]["passed"])
        self.assertIsNone(checks["Sections open with a direct answer"]["passed"])
        self.assertFalse(checks["Links a crawler can follow"]["passed"])
        self.assertEqual(report["categories"]["Access"], {"earned": 18, "possible": 30})
        self.assertEqual(report["categories"]["Answers"], {"earned": 0, "possible": 25})
        self.assertEqual(report["score"], round(100 * 18 / 65))

    def test_expect_product_makes_missing_product_data_fail(self):
        self.assertIsNone(audit(BARE_PAGE)["checks"]["Products readable by agents"]["passed"])
        report = audit(BARE_PAGE, expect="product")
        self.assertFalse(report["checks"]["Products readable by agents"]["passed"])
        self.assertFalse(report["checks"]["Product detail for matching and comparison"]["passed"])
        self.assertEqual(report["categories"]["Catalog"], {"earned": 0, "possible": 20})


class AccessTests(unittest.TestCase):
    def test_blocked_search_crawler_fails(self):
        result = ar.check_ai_access("User-agent: OAI-SearchBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n", URL)
        self.assertFalse(result["passed"])
        self.assertEqual(result["blocked"], ["OAI-SearchBot"])

    def test_blocking_only_training_crawlers_passes_but_is_reported(self):
        result = ar.check_ai_access("User-agent: GPTBot\nDisallow: /\n\nUser-agent: CCBot\nDisallow: /\n", URL)
        self.assertTrue(result["passed"])
        self.assertEqual(result["training_blocked"], ["GPTBot", "CCBot"])
        self.assertIn("not scored", result["detail"])

    def test_blocking_everything_lists_search_and_user_agents(self):
        result = ar.check_ai_access("User-agent: *\nDisallow: /\n", URL)
        self.assertEqual(result["blocked"], ar.AI_AGENTS["search"] + ar.AI_AGENTS["user"])

    def test_html_served_as_robots_or_llms_is_not_the_real_file(self):
        self.assertTrue(ar.check_ai_access("<!DOCTYPE html><html>Not found</html>", URL)["passed"])
        self.assertFalse(ar.check_llms_txt("<html><body>Not found</body></html>")["passed"])
        self.assertFalse(ar.check_sitemap("<html>Sitemap: none</html>", "<html>Not found</html>")["passed"])
        self.assertTrue(ar.check_sitemap(None, "<?xml version='1.0'?><urlset></urlset>")["passed"])

    def test_noindex_and_nosnippet(self):
        page = ar.parse_page('<html><head><meta name="robots" content="index, NoSnippet"></head></html>')
        self.assertIn("nosnippet", ar.check_quotable(page)["detail"])
        clean = ar.parse_page("<html></html>")
        self.assertTrue(ar.check_quotable(clean)["passed"])
        header = ar.check_quotable(clean, {"x-robots-tag": "noindex, max-snippet:0"})
        self.assertFalse(header["passed"])
        self.assertIn("max-snippet:0", header["detail"])
        self.assertTrue(ar.check_quotable(clean, {"x-robots-tag": "max-snippet:50"})["passed"])

    def test_script_and_style_text_is_not_counted(self):
        page = ar.parse_page("<body><script>" + "word " * 500 + "</script><style>a b c</style><p>two words</p></body>")
        self.assertEqual(page.words, 2)


class AnswerTests(unittest.TestCase):
    def test_structure_needs_one_h1_and_sections(self):
        two_h1 = ar.parse_page("<h1>A</h1><h1>B</h1><h2>x</h2><h2>y</h2>")
        self.assertIn("2 h1", ar.check_structure(two_h1)["detail"])
        flat = ar.parse_page("<h1>A</h1><p>text</p>")
        self.assertIn("0 section headings", ar.check_structure(flat)["detail"])

    def test_question_headings_or_markup(self):
        headings = ar.parse_page("<h1>Shoes</h1><h2>How do they fit?</h2><h3>What about returns</h3>")
        self.assertTrue(ar.check_questions(headings, [])["passed"])
        statements = ar.parse_page("<h1>Shoes</h1><h2>Fit</h2><h2>Returns</h2>")
        self.assertFalse(ar.check_questions(statements, [])["passed"])
        self.assertTrue(ar.check_questions(statements, [{"@type": "HowTo"}])["passed"])
        self.assertEqual(headings.headings[1], (2, "How do they fit?"))

    def test_llms_txt_shape(self):
        self.assertTrue(ar.check_llms_txt(LLMS)["passed"])
        self.assertIn("no links", ar.check_llms_txt("# Acme\nWe sell shoes.")["detail"])
        self.assertIn("first line", ar.check_llms_txt("Acme\n[Shoes](https://acme.example)")["detail"])
        self.assertFalse(ar.check_llms_txt("  \n")["passed"])

    def test_articles_need_a_date_and_an_author(self):
        undated = audit(ARTICLE_PAGE % ("", BODY))["checks"]["Articles are dated and attributed"]
        self.assertFalse(undated["passed"])
        self.assertIn("a date and an author", undated["detail"])
        dated = audit(ARTICLE_PAGE % (', "datePublished": "2026-01-05"', BODY))
        self.assertIn("an author", dated["checks"]["Articles are dated and attributed"]["detail"])

    def test_metadata_includes_language(self):
        page = ar.parse_page(PRODUCT_PAGE.replace('<html lang="en">', "<html>"))
        self.assertEqual(ar.check_metadata(page)["detail"], "No html lang.")

    def test_description_that_repeats_the_title_fails(self):
        head = ('<title>Acme | Home</title><meta name="description" content="%s">'
                '<meta property="og:title" content="%s"><link rel="canonical" href="https://acme.example/">')
        html = '<html lang="en"><head>' + head + '</head><body></body></html>'
        repeated = ar.check_metadata(ar.parse_page(html % ("Acme | Home", "Acme | Home")))
        self.assertFalse(repeated["passed"])
        self.assertIn("only repeats the title", repeated["detail"])
        stale = ar.check_metadata(ar.parse_page(html % ("Running shoes and gear.", "Acme")))
        self.assertTrue(stale["passed"])
        self.assertIn("og:title ('Acme') differs", stale["detail"])


def page_with(body, head=""):
    return ar.parse_page(f"<html><head>{head}</head><body>{body}</body></html>")


SHORT = "It runs true to size, with a roomy toe box."          # 10 words
LONG = "word " * 120


class DirectAnswerTests(unittest.TestCase):
    def test_first_block_under_each_heading_is_measured(self):
        page = page_with(f"<h1>T</h1><h2>Fit</h2><p>{SHORT}</p><p>{LONG}</p><h2>Care</h2><div>{LONG}</div>")
        self.assertEqual([s["first_block"] for s in page.sections], [10, 120])

    def test_passes_when_half_the_sections_open_with_a_short_answer(self):
        page = page_with(f"<h1>T</h1><h2>Fit</h2><p>{SHORT}</p><h2>Care</h2><p>{LONG}</p>")
        self.assertTrue(ar.check_direct_answers(page)["passed"])

    def test_long_or_missing_openings_fail_and_name_a_section(self):
        page = page_with(f"<h1>T</h1><h2>Fit</h2><p>{LONG}</p><h2>Care</h2><h2>Returns</h2><p>{SHORT}</p>")
        result = ar.check_direct_answers(page)
        self.assertFalse(result["passed"])
        self.assertIn("1 of 3 sections", result["detail"])
        self.assertIn("'Fit' opens with 120 words", result["detail"])

    def test_only_question_sections_are_judged_when_there_are_any(self):
        page = page_with(f"<h1>T</h1><h2>How does it fit?</h2><p>{SHORT}</p>"
                         f"<h2>Story</h2><p>{LONG}</p><h2>Team</h2><p>{LONG}</p>")
        result = ar.check_direct_answers(page)
        self.assertTrue(result["passed"])
        self.assertIn("1 of 1 question sections", result["detail"])

    def test_text_without_block_tags_and_at_end_of_page_counts(self):
        page = page_with(f"<h1>T</h1><h2>Fit</h2>{SHORT}")
        self.assertEqual(page.sections[0]["first_block"], 10)

    def test_no_sections_is_not_applicable(self):
        self.assertIsNone(ar.check_direct_answers(page_with("<h1>T</h1><p>text</p>"))["passed"])


class FormatAndEvidenceTests(unittest.TestCase):
    def test_lists_and_tables(self):
        self.assertFalse(ar.check_extractable_formats(page_with("<ul><li>a</li><li>b</li></ul>"))["passed"])
        self.assertTrue(ar.check_extractable_formats(page_with("<ol><li>a</li><li>b</li><li>c</li></ol>"))["passed"])
        self.assertTrue(ar.check_extractable_formats(page_with("<table><tr><td>a</td></tr><tr><td>b</td></tr></table>"))["passed"])

    def test_evidence_needs_outside_links_and_figures(self):
        good = page_with('<p>Sales rose 12% to 3,400 units in 2025, says '
                         '<a href="https://stats.example.org/report">the report</a>.</p>')
        self.assertTrue(ar.check_evidence(good, URL, False)["passed"])
        own_links = page_with('<p>Sales rose 12% to 3,400 units in 2025. '
                              '<a href="https://www.acme.example/x">More</a> <a href="/y">More</a></p>')
        self.assertIn("No links to outside sources", ar.check_evidence(own_links, URL, False)["detail"])
        no_figures = page_with('<p>Sales rose a lot. <a href="https://stats.example.org">Source</a></p>')
        self.assertIn("0 figures", ar.check_evidence(no_figures, URL, False)["detail"])
        self.assertIsNone(ar.check_evidence(good, URL, True)["passed"])

    def test_links_outside_the_main_content_are_ignored_when_there_is_one(self):
        page = page_with('<main><p>Up 12% to 3,400 in 2025.</p></main>'
                         '<footer><a href="https://twitter.example.com/acme">Follow us</a></footer>')
        result = ar.check_evidence(page, URL, False)
        self.assertFalse(result["passed"])
        self.assertIn("in the main content", result["detail"])


FAQ = {"@type": "FAQPage", "mainEntity": [
    {"@type": "Question", "name": "How does it fit?",
     "acceptedAnswer": {"@type": "Answer", "text": "True to size."}}]}


class MarkupTests(unittest.TestCase):
    def test_faq_and_product_names_must_be_visible(self):
        product = {"@type": "Product", "name": "Road  Runner"}
        shown = page_with("<h1>Road Runner</h1><h2>How does it fit?</h2><p>True to size.</p>")
        self.assertTrue(ar.check_markup_matches_page(shown, [FAQ, product])["passed"])
        hidden = page_with("<h1>Road Runner</h1><p>Great shoe.</p>")
        result = ar.check_markup_matches_page(hidden, [FAQ, product])
        self.assertFalse(result["passed"])
        self.assertIn("1 of 2", result["detail"])
        self.assertIn("How does it fit?", result["detail"])
        self.assertIsNone(ar.check_markup_matches_page(hidden, [{"@type": "Organization"}])["passed"])

    def test_faq_without_answer_text_fails_the_questions_check(self):
        broken = {"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": "How does it fit?"}]}
        result = ar.check_questions(page_with("<h1>T</h1>"), [broken])
        self.assertFalse(result["passed"])
        self.assertIn("no answer text", result["detail"])
        self.assertTrue(ar.check_questions(page_with("<h1>T</h1>"), [FAQ])["passed"])


class DiscoveryTests(unittest.TestCase):
    def test_links_to_other_pages_on_the_site_are_counted(self):
        page = page_with('<a href="/a">A</a> <a href="b">B</a> <a href="https://acme.example/c?x=1">C</a>')
        self.assertTrue(ar.check_links(page, URL)["passed"])

    def test_links_that_lead_nowhere_new_do_not_count(self):
        page = page_with('<a href="#top">Top</a> <a href="mailto:hi@acme.example">Mail</a> '
                         '<a href="https://other.example/x">Out</a> <a href="/shoes">Self</a> '
                         '<a href="/a">A</a> <a href="/a">A again</a>')
        result = ar.check_links(page, URL)
        self.assertFalse(result["passed"])
        self.assertIn("1 links", result["detail"])

    def test_sitemap_must_be_findable_by_a_crawler(self):
        xml = "<?xml version='1.0'?><sitemapindex></sitemapindex>"
        self.assertEqual(ar.check_sitemap(OPEN_ROBOTS, None)["detail"], "Sitemap declared in robots.txt.")
        self.assertEqual(ar.check_sitemap(None, xml)["detail"], "Sitemap found at /sitemap.xml.")
        hidden = ar.check_sitemap("User-agent: *\nAllow: /\n", None,
                                  ("https://acme.example/portal/sitemapindex.xml", xml))
        self.assertFalse(hidden["passed"])
        self.assertIn("a crawler can't find it", hidden["detail"])
        self.assertIn("Sitemap: https://acme.example/portal/sitemapindex.xml", hidden["fix"])
        wrong = ar.check_sitemap(None, None, ("https://acme.example/x.xml", "<html>Not found</html>"))
        self.assertIn("is not a sitemap", wrong["detail"])
        declared = ar.check_sitemap(OPEN_ROBOTS, None, ("https://acme.example/x.xml", xml))
        self.assertTrue(declared["passed"])


ALL = {a["search"]: 900 for a in ar.ASSISTANTS}


def by_name(rows):
    return {row["assistant"]: row for row in rows}


class AssistantTests(unittest.TestCase):
    def test_everything_open_is_ready_for_all(self):
        rows = ar.assistant_readiness(OPEN_ROBOTS, URL, set(), ALL)
        self.assertEqual({row["status"] for row in rows}, {"ready"})
        self.assertEqual([row["assistant"] for row in rows][:3],
                         ["ChatGPT", "Gemini and Google AI answers", "Claude"])
        self.assertIn("OAI-SearchBot may crawl it and is served 900 words", rows[0]["reasons"][0])

    def test_blocking_one_search_crawler_blocks_only_that_assistant(self):
        robots = "User-agent: Claude-SearchBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
        rows = by_name(ar.assistant_readiness(robots, URL, set(), ALL))
        self.assertEqual(rows["Claude"]["status"], "blocked")
        self.assertEqual(rows["ChatGPT"]["status"], "ready")

    def test_training_block_is_a_note_not_a_limit(self):
        robots = "User-agent: GPTBot\nDisallow: /\n\nUser-agent: ClaudeBot\nDisallow: /\n"
        rows = by_name(ar.assistant_readiness(robots, URL, set(), ALL))
        self.assertEqual(rows["ChatGPT"]["status"], "ready")
        self.assertIn("GPTBot is blocked", rows["ChatGPT"]["notes"][0])
        self.assertEqual(rows["Perplexity"]["notes"], [])

    def test_user_agent_block_and_google_extended_limit(self):
        robots = ("User-agent: ChatGPT-User\nDisallow: /\n\n"
                  "User-agent: Google-Extended\nDisallow: /\n")
        rows = by_name(ar.assistant_readiness(robots, URL, set(), ALL))
        self.assertEqual(rows["ChatGPT"]["status"], "limited")
        self.assertEqual(rows["Gemini and Google AI answers"]["status"], "limited")
        self.assertIn("Gemini app", rows["Gemini and Google AI answers"]["reasons"][0])
        self.assertEqual(rows["Claude"]["status"], "ready")

    def test_empty_page_for_one_crawler_limits_that_assistant(self):
        served = dict(ALL, **{"Claude-SearchBot": 0, "PerplexityBot": None})
        rows = by_name(ar.assistant_readiness(OPEN_ROBOTS, URL, set(), served))
        self.assertEqual(rows["Claude"]["status"], "limited")
        self.assertIn("only 0 words are served to Claude-SearchBot", rows["Claude"]["reasons"])
        self.assertEqual(rows["Perplexity"]["status"], "blocked")
        self.assertEqual(rows["ChatGPT"]["status"], "ready")

    def test_empty_page_for_a_crawler_that_runs_javascript_is_unconfirmed(self):
        rows = by_name(ar.assistant_readiness(OPEN_ROBOTS, URL, set(), dict(ALL, Googlebot=0)))
        google = rows["Gemini and Google AI answers"]
        self.assertEqual(google["status"], "unconfirmed")
        self.assertIn("runs JavaScript", google["reasons"][0])
        blocked = by_name(ar.assistant_readiness("User-agent: Googlebot\nDisallow: /\n", URL, set(),
                                                 dict(ALL, Googlebot=0)))
        self.assertEqual(blocked["Gemini and Google AI answers"]["status"], "blocked")

    def test_noindex_blocks_everyone_and_nosnippet_limits_everyone(self):
        self.assertEqual({r["status"] for r in ar.assistant_readiness(None, URL, {"noindex"}, ALL)}, {"blocked"})
        self.assertEqual({r["status"] for r in ar.assistant_readiness(None, URL, {"nosnippet"}, ALL)}, {"limited"})

    def test_command_line_fetches_as_each_search_crawler(self):
        seen = []

        def fake_response(url, timeout=10.0, user_agent=None):
            seen.append(user_agent)
            shell = "<html><body><div id='app'></div></body></html>"
            return (PRODUCT_PAGE if user_agent and "OAI-SearchBot" in user_agent else shell, {})

        out = io.StringIO()
        with mock.patch.object(ar, "fetch_response", fake_response), \
             mock.patch.object(ar, "fetch", lambda url, **kw: None), \
             contextlib.redirect_stdout(out):
            self.assertEqual(ar.main([URL, "--assistants"]), 0)
        self.assertEqual(len(seen), 1 + len(ar.ASSISTANTS))
        text = out.getvalue()
        self.assertIn("By assistant:", text)
        self.assertRegex(text, r"\[ +READY\] ChatGPT: OAI-SearchBot may crawl it")
        self.assertRegex(text, r"\[ +LIMITED\] Claude: only 0 words are served to Claude-SearchBot")
        self.assertIn("[UNCONFIRMED] Gemini and Google AI answers", text)


class CatalogTests(unittest.TestCase):
    PAGE = ar.parse_page("<html></html>")

    def test_offer_without_price_fails(self):
        items = [{"@type": "Product", "name": "Road Runner",
                  "offers": {"priceCurrency": "USD", "availability": "InStock"}}]
        result = ar.check_products(self.PAGE, items)
        self.assertFalse(result["passed"])
        self.assertIn("price", result["detail"])

    def test_price_range_offer(self):
        items = [{"@type": "Product", "name": "Road Runner",
                  "offers": {"@type": "AggregateOffer", "lowPrice": "79", "priceCurrency": "USD"}}]
        self.assertTrue(ar.check_products(self.PAGE, items)["passed"])

    def test_zero_price_counts_as_a_price(self):
        items = [{"@type": "Product", "name": "Sample",
                  "offers": {"price": 0, "priceCurrency": "USD", "availability": "InStock"}}]
        self.assertTrue(ar.check_products(self.PAGE, items)["passed"])

    def test_product_detail_lists_what_is_missing(self):
        result = ar.check_product_detail(self.PAGE, [{"@type": "Product", "name": "Road Runner", "gtin13": "1"}])
        self.assertFalse(result["passed"])
        self.assertIn("brand, image, description", result["detail"])
        self.assertNotIn("identifier", result["detail"])

    def test_og_type_product_without_data_is_a_failure(self):
        page = ar.parse_page('<html><head><meta property="og:type" content="product"></head></html>')
        self.assertFalse(ar.check_products(page, [])["passed"])

    def test_bad_jsonld_is_skipped(self):
        self.assertEqual(ar.jsonld_items(["{not json", '{"@type": "Product"}']), [{"@type": "Product"}])


class ReportTests(unittest.TestCase):
    def test_recommendations_are_ordered_by_points(self):
        report = audit(BARE_PAGE, robots="User-agent: *\nDisallow: /\n", llms=None)
        fixes = ar.recommendations(report)
        self.assertEqual(fixes[0]["points"], 10)
        self.assertEqual([f["points"] for f in fixes], sorted((f["points"] for f in fixes), reverse=True))
        text = ar.format_report(report)
        self.assertIn("Fix next:", text)
        self.assertIn("Catalog: not applicable", text)
        self.assertIn("[ N/A] Products readable by agents", text)
        self.assertNotIn("Fix next:", ar.format_report(audit(PRODUCT_PAGE)))

    def test_rejects_urls_without_scheme(self):
        with self.assertRaises(ValueError):
            ar.audit("acme.example")

    def test_command_line_gate_and_shared_site_files(self):
        pages = {"https://acme.example/shoes": PRODUCT_PAGE, "https://acme.example/app": BARE_PAGE}
        files = {"https://acme.example/robots.txt": OPEN_ROBOTS, "https://acme.example/llms.txt": LLMS}
        fetched = []

        def fake_response(url, timeout=10.0):
            return (pages[url], {}) if url in pages else None

        def fake_fetch(url, timeout=10.0):
            fetched.append(url)
            return files.get(url)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ar, "fetch_response", fake_response), \
             mock.patch.object(ar, "fetch", fake_fetch), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(ar.main(list(pages)), 0)
            self.assertEqual(ar.main(list(pages) + ["--min-score", "70"]), 1)
            self.assertEqual(ar.main(["https://acme.example/missing"]), 2)
        self.assertIn("1 page(s) below the minimum score of 70", err.getvalue())
        self.assertIn("Could not fetch https://acme.example/missing", err.getvalue())
        self.assertEqual(fetched.count("https://acme.example/robots.txt"), 2)  # once per run, not per page


class FetchAsTests(unittest.TestCase):
    SHELL = "<html><head></head><body><div id='app'></div></body></html>"

    def run_main(self, *argv):
        seen = []

        def fake_response(url, timeout=10.0, user_agent=None):
            seen.append(user_agent)
            return (PRODUCT_PAGE if user_agent and "OAI-SearchBot" in user_agent else self.SHELL, {})

        def fake_fetch(url, timeout=10.0, user_agent=None):
            seen.append(user_agent)
            return None

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ar, "fetch_response", fake_response), \
             mock.patch.object(ar, "fetch", fake_fetch), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = ar.main(list(argv))
        return status, out.getvalue(), seen

    def test_default_run_uses_the_tools_own_identity(self):
        status, out, seen = self.run_main(URL)
        self.assertEqual(status, 0)
        self.assertEqual(set(seen), {None})
        self.assertIn("Only 0 words", out)
        self.assertNotIn("fetched as", out)

    def test_as_crawler_sends_its_name_on_every_request_and_changes_the_result(self):
        status, out, seen = self.run_main(URL, "--as", "OAI-SearchBot")
        self.assertEqual(len(seen), 4)  # the page, robots.txt, llms.txt and sitemap.xml
        self.assertTrue(all("OAI-SearchBot/1.0" in agent for agent in seen))
        self.assertIn("(fetched as OAI-SearchBot)", out)
        self.assertNotIn("Only 0 words", out)

    def test_unknown_crawler_name_is_rejected(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ar.main([URL, "--as", "NotARealBot"])

    def test_report_records_who_it_was_fetched_as(self):
        with mock.patch.object(ar, "fetch_response", lambda url, **kw: (PRODUCT_PAGE, {})), \
             mock.patch.object(ar, "fetch", lambda url, **kw: None):
            self.assertEqual(ar.audit(URL)["fetched_as"], "agent-readiness-check")
            self.assertEqual(ar.audit(URL, fetch_as="PerplexityBot")["fetched_as"], "PerplexityBot")


if __name__ == "__main__":
    unittest.main()
