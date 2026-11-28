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
<h2>Who is it for?</h2>%s
<h2>How does it fit?</h2><p>True to size.</p>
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
        self.assertEqual(possible, 80)
        failed = {n for n, r in report["checks"].items() if r["passed"] is False}
        self.assertEqual(failed, {"Questions are asked and answered", "Page metadata",
                                  "Organization identity"})  # 10 + 5 + 10 points
        self.assertEqual(report["score"], round(100 * 55 / 80))

    def test_javascript_only_page(self):
        report = audit(BARE_PAGE, robots=None, llms=None)
        checks = report["checks"]
        self.assertFalse(checks["Content readable without JavaScript"]["passed"])
        self.assertFalse(checks["Headings give the page a clear structure"]["passed"])
        self.assertTrue(checks["AI search and user agents can fetch the page"]["passed"])
        self.assertEqual(report["score"], round(100 * 25 / 75))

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
        self.assertEqual(ar.check_metadata(page)["detail"], "Missing: html lang")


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
        self.assertEqual(fixes[0]["points"], 15)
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


if __name__ == "__main__":
    unittest.main()
