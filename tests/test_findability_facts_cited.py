import tempfile
import unittest
from pathlib import Path

from aeo_geo_check.audit import errors, facts
from aeo_geo_check.audit.site import run as site_run
from aeo_geo_check.audit.snapshots import FetchResult
from aeo_geo_check.visibility import cited, findability
from aeo_geo_check.visibility.tracker import ConfigError, validate_config

BODY = " ".join(["Northwind puts the right content in front of every rep."] * 20)


def page(title, text=BODY, links=()):
    anchors = "".join(f'<a href="{h}">{h}</a> ' for h in links)
    return f'<html lang="en"><head><title>{title}</title></head><body><h1>{title}</h1><p>{text}</p>{anchors}</body></html>'


def fetched(url, status=200, body="", kind="text/html"):
    return FetchResult(url, url, status, {"content-type": kind}, body)


class Sites:
    def __init__(self, mapping):
        self.mapping = mapping

    def fetch(self, url, user_agent=None):
        return self.mapping.get(url, fetched(url, 404, "", "text/plain"))


def results(prompts, responses):
    config = validate_config({
        "brand": {"name": "Northwind", "domains": ["northwind.example"]},
        "competitors": [{"name": "Contoso", "domains": ["contoso.example"]}],
        "prompts": prompts,
        "engines": [{"provider": "openai", "label": "ChatGPT"}, {"provider": "google", "label": "Gemini"}],
    })
    rows = []
    for prompt_id, engine, text, sources in responses:
        rows.append({"prompt_id": prompt_id, "engine": engine, "run": 1, "text": text, "error": "",
                     "sources": [{"url": u, "title": t} for u, t in sources]})
    return {"config": config, "responses": rows, "created": "2026-12-06T00:00:00Z"}


class ErrorPageTests(unittest.TestCase):
    def test_error_pages_with_200_are_found_and_reported(self):
        root = "https://northwind.example"
        missing = page("Page not found", "Sorry, the page you were looking for could not be found.")
        sites = Sites({
            root + "/robots.txt": fetched(root + "/robots.txt", 200, "User-agent: *\nAllow: /\n", "text/plain"),
            root + "/sitemap.xml": fetched(root + "/sitemap.xml", 200, page("Northwind")),
            root + errors.PROBE_PATH: fetched(root + errors.PROBE_PATH, 200, missing),
            root + "/": fetched(root + "/", 200, page("Northwind", links=["/old", "/pricing"])),
            root + "/old": fetched(root + "/old", 200, missing),
            root + "/pricing": fetched(root + "/pricing", 200, page("Pricing")),
        })
        with tempfile.TemporaryDirectory() as temp:
            report = site_run({"sites": [{"root": root}], "crawler_agents": [], "reachability_agent": None},
                              temp, sites, log=lambda _: None)
        states = {p["url"]: p["state"] for p in report["pages"]}
        self.assertEqual(states[root + "/old"], "error_page")
        self.assertEqual(states[root + "/pricing"], "assessed")
        self.assertEqual(states[root + "/"], "assessed")
        self.assertEqual(report["sites"][root]["error_page"], 1)
        discovery = report["discovery"][root]
        self.assertEqual(discovery["missing_page_probe"]["state"], "fail")
        self.assertEqual(discovery["sitemap_error_pages"], [root + "/sitemap.xml"])
        checks = [f["check"] for f in report["fixes"]]
        self.assertIn("Pages that show an error with HTTP 200", checks)
        self.assertIn("Sitemap address returns a web page", checks)
        self.assertIn("Missing addresses return HTTP 200", checks)
        home = next(p for p in report["pages"] if p["url"] == root + "/")
        self.assertIn("returns a web page with HTTP 200", home["checks"]["A crawler can find the sitemap"]["detail"])

    def test_a_site_that_returns_404_passes_and_an_app_shell_is_not_an_error(self):
        root = "https://northwind.example"
        self.assertEqual(errors.probe(Sites({}), root, True)[0]["state"], "pass")
        shell = page("Northwind", "Loading")
        info, compared = errors.probe(Sites({root + errors.PROBE_PATH: fetched(root + errors.PROBE_PATH, 200, shell)}),
                                      root, True)
        self.assertEqual(info["state"], "fail")
        self.assertIsNone(compared)   # no error text, so pages are not compared with it

    def test_error_wording_is_recognised_but_ordinary_pages_are_not(self):
        from aeo_geo_check.audit import core as ar
        self.assertTrue(errors.says_error(ar.parse_page(page("404 - Northwind"))))
        self.assertTrue(errors.says_error(ar.parse_page(page("Northwind", "This page doesn't exist."))))
        self.assertIsNone(errors.says_error(ar.parse_page(page("Fixing broken links", BODY))))


class FindabilityTests(unittest.TestCase):
    def test_outcomes_for_each_kind_of_citation(self):
        article = "https://help.northwind.example/kb/salesforce"
        data = results(
            [{"text": "How do I connect Northwind to Salesforce?", "expect": article}, "Best enablement tools?"],
            # Prompts naming the brand are numbered last, so the Salesforce question is 2.
            [(1, "ChatGPT", "Contoso and others.", []),
             (2, "ChatGPT", "Use the guide.", [(article + "/?utm_source=chatgpt.com", "")]),
             (2, "Gemini", "Northwind connects.", [("https://vertexaisearch.cloud.google.com/grounding-api-redirect/x",
                                                    "help.northwind.example")])])
        found = findability.assess(data)
        self.assertEqual(found["questions"], 1)
        outcomes = {r["engine"]: r["outcome"] for r in found["rows"]}
        self.assertEqual(outcomes, {"ChatGPT": "expected", "Gemini": "site_only"})
        self.assertEqual(found["expected_cited"], 1)
        self.assertIn("Was the expected page found?", findability.html_section(found))

    def test_other_page_named_and_missed(self):
        article = "https://help.northwind.example/kb/slack"
        data = results(
            [{"text": "How do I connect Northwind to Slack?", "expect": [article]}],
            [(1, "ChatGPT", "See Northwind.", [("https://help.northwind.example/kb/home", "")]),
             (1, "Gemini", "Northwind does this.", [])])
        self.assertEqual([r["outcome"] for r in findability.assess(data)["rows"]], ["other_page", "named"])
        data["responses"][1]["text"] = "No idea."
        self.assertEqual(findability.assess(data)["rows"][1]["outcome"], "missed")

    def test_expect_is_validated_and_absent_when_not_given(self):
        with self.assertRaises(ConfigError):
            results([{"text": "How?", "expect": "help/page"}], [])
        self.assertNotIn("expect", results(["Plain question?"], [])["config"]["prompts"][0])
        self.assertIsNone(findability.assess(results(["Plain question?"], [])))

    def test_questions_are_drafted_from_titles(self):
        q = findability.draft_question
        self.assertEqual(q("Northwind - Slack Integration", "Northwind"), "How do I set up the Slack integration in Northwind?")
        self.assertEqual(q("How to import from Google Drive", "Northwind"), "How do I import from Google Drive in Northwind?")
        self.assertEqual(q("Creating an Event", "Northwind"), "What are the steps for creating an Event in Northwind?")
        self.assertEqual(q("AI-Powered Search", "Northwind"), "How does AI-Powered Search work in Northwind?")
        self.assertEqual(q("Introduction to Events", "Northwind"), "What can I do with Events in Northwind?")
        self.assertIsNone(q("Release Notes - 25 May 2026", "Northwind"))


class FactsTests(unittest.TestCase):
    def test_facts_need_a_sentence_and_skip_blog_posts(self):
        rules = facts.validate_facts(facts.DEFAULT_FACTS)
        pricing = rules[0]
        self.assertIsNone(facts.stating("Pricing\nCustomers\nBlog", pricing))
        self.assertIsNone(facts.stating("Reps reclaim five hours of selling time per rep each week.", pricing))
        self.assertTrue(facts.stating("Plans start at $30 per user per month, billed annually.", pricing))
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, "snapshots").mkdir()
            Path(temp, "snapshots/a.txt").write_text(
                page("Pricing", "Plans start at <b>$30</b> per user per month, billed annually."))
            Path(temp, "snapshots/b.txt").write_text(page("Blog", "Token pricing starts at $5 per user for everyone."))
            report = {"pages": [
                {"url": "https://northwind.example/pricing", "state": "assessed", "page_type": "marketing_page",
                 "fetch": {"snapshot": "snapshots/a.txt"},
                 "checks": {"Crawlers are served the same page": {"state": "fail"}}},
                {"url": "https://northwind.example/blog/x", "state": "assessed", "page_type": "article",
                 "fetch": {"snapshot": "snapshots/b.txt"}}],
                "reachability": {"sites": {"https://northwind.example": {"audited_pages_not_reached": []}}}}
            data = results(["What does Northwind cost?"],
                           [(1, "ChatGPT", "Northwind costs $50 per month on a marketplace listing.",
                             [("https://marketplace.example/northwind", "")])])
            summary = facts.run(report, temp, rules, data)
        row = summary["facts"][0]
        self.assertEqual(row["pages"], 1)                    # the blog post is not counted
        self.assertEqual(row["state"], "hidden from crawlers")   # crawlers are served less of that page
        self.assertEqual(row["assistant_answers"], 1)
        self.assertEqual(row["assistant_answers_citing_brand_site"], 0)
        self.assertEqual(summary["facts"][1]["state"], "not stated")


class CitedPagesTests(unittest.TestCase):
    def test_counts_pages_not_sites_and_checks_mentions(self):
        listicle = "https://reviews.example/best-tools"
        data = results(
            ["Best enablement tools?", "Top tools for reps?", "Is Northwind good?"],
            [(1, "ChatGPT", "Contoso.", [(listicle + "?utm_source=chatgpt.com", ""), ("https://northwind.example/x", "")]),
             (2, "ChatGPT", "Northwind and Contoso.", [(listicle, ""), ("https://youtube.com/watch?v=a", "")]),
             (2, "Gemini", "Contoso.", [("https://vertexaisearch.cloud.google.com/grounding-api-redirect/y",
                                         "reviews.example")]),
             (3, "ChatGPT", "Yes.", [(listicle, "")])])
        counts = cited.tally(data)
        self.assertEqual(counts["pages"][listicle], 2)          # the branded prompt is left out
        self.assertEqual(counts["answers_naming_brand"][listicle], 1)
        self.assertEqual(counts["site_only_citations"]["reviews.example"], 1)
        self.assertNotIn("https://northwind.example/x", counts["pages"])
        self.assertIn("https://youtube.com/watch?v=a", counts["pages"])

        filler = " ".join(["Enablement tools help sales teams find content quickly."] * 20)
        bodies = {listicle: page("Best tools", filler + " Contoso leads the list.")}

        def get(url):
            if url.endswith("/robots.txt"):
                return {"status": 404, "body": ""}
            if url.endswith(".pdf"):
                return {"status": 200, "body": "%PDF", "content_type": "application/pdf", "final_url": url}
            return {"status": 200, "body": bodies.get(url, page("Video", "Short")), "final_url": url,
                    "content_type": "text/html"}

        summary = cited.run(data, top=5, get=get, delay=0, log=lambda _: None)
        top = summary["pages"][0]
        self.assertEqual((top["url"], top["state"], top["competitors_named"]), (listicle, "doesn't mention", ["Contoso"]))
        self.assertEqual(summary["pages"][1]["state"], "unknown")   # too short to read without JavaScript
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(cited.write(summary, temp).is_file())
            self.assertTrue(Path(temp, "cited-pages.csv").is_file())


if __name__ == "__main__":
    unittest.main()
