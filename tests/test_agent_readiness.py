import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent_readiness as ar

GOOD_PAGE = """
<html><head>
<title>Acme Running Shoes</title>
<meta name="description" content="Lightweight running shoes.">
<meta property="og:title" content="Acme Running Shoes">
<link rel="canonical" href="https://acme.example/shoes">
<script type="application/ld+json">
{"@context": "https://schema.org", "@graph": [
  {"@type": "Organization", "name": "Acme", "url": "https://acme.example",
   "sameAs": ["https://www.linkedin.com/company/acme"]},
  {"@type": "Product", "name": "Road Runner",
   "offers": {"@type": "Offer", "price": "89.00", "priceCurrency": "USD",
              "availability": "https://schema.org/InStock"}}
]}
</script>
</head><body>Shoes</body></html>
"""

BARE_PAGE = "<html><head><title>Acme</title></head><body>Shoes</body></html>"

OPEN_ROBOTS = "User-agent: *\nAllow: /\nSitemap: https://acme.example/sitemap.xml\n"
BLOCKING_ROBOTS = "User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"


class AuditTests(unittest.TestCase):
    def test_good_page_scores_full_marks(self):
        report = ar.audit_content("https://acme.example/shoes", GOOD_PAGE,
                                  OPEN_ROBOTS, "# Acme\n", None)
        self.assertEqual(report["score"], 100)

    def test_bare_page_fails_structure_checks(self):
        report = ar.audit_content("https://acme.example/", BARE_PAGE, None, None, None)
        checks = report["checks"]
        self.assertTrue(checks["AI agents can fetch the page"]["passed"])
        self.assertFalse(checks["Products readable by agents"]["passed"])
        self.assertFalse(checks["Organization identity"]["passed"])
        self.assertFalse(checks["llms.txt"]["passed"])
        self.assertEqual(report["score"], 25)

    def test_blocked_agent_is_reported(self):
        result = ar.check_ai_access(BLOCKING_ROBOTS, "https://acme.example/")
        self.assertFalse(result["passed"])
        self.assertEqual(result["blocked"], ["GPTBot"])

    def test_offer_without_price_fails(self):
        items = [{"@type": "Product", "name": "Road Runner",
                  "offers": {"priceCurrency": "USD", "availability": "InStock"}}]
        result = ar.check_products(items)
        self.assertFalse(result["passed"])
        self.assertIn("price", result["detail"])

    def test_bad_jsonld_is_skipped(self):
        self.assertEqual(ar.jsonld_items(["{not json", '{"@type": "Product"}']),
                         [{"@type": "Product"}])

    def test_rejects_urls_without_scheme(self):
        with self.assertRaises(ValueError):
            ar.audit("acme.example")


if __name__ == "__main__":
    unittest.main()
