import tempfile
import unittest
from pathlib import Path

from agent_readiness_check.audit import core as ar
from agent_readiness_check.audit.policies import apply_policy, page_type
from agent_readiness_check.audit.report import compare
from agent_readiness_check.audit.site import (
    evidence_state,
    permitted,
    run,
    sitemap_urls,
    validate_config,
)
from agent_readiness_check.audit.snapshots import (
    FetchResult,
    SnapshotFetcher,
    dump,
    normalize,
    robots_allow,
)

HTML = '<html lang="en"><head><title>Guide</title></head><body><h1>Guide</h1><h2>Setup</h2><p>Use the documented configuration steps for your integration.</p></body></html>'


def result(url, status=200, body=HTML, error=None, content_type="text/html"):
    return FetchResult(url, url, status, {"content-type": content_type}, body, error)


class Stub:
    def __init__(self, mapping):
        self.mapping, self.called = mapping, []

    def fetch(self, url, user_agent=None):
        # A crawler gets its own entry when the test gives one, else the same page.
        self.called.append(url)
        if user_agent and (url, user_agent) in self.mapping:
            return self.mapping[(url, user_agent)]
        return self.mapping.get(url, result(url, 404, "", content_type="text/plain"))


class AuditTests(unittest.TestCase):
    def test_missing_robots_is_different_from_unreadable(self):
        url = "https://example.com/page"
        self.assertTrue(permitted(result(url, 404, ""), url))
        self.assertIsNone(permitted(result(url, 403, ""), url))
        self.assertIsNone(permitted(result(url, None, "", error="TimeoutError"), url))
        self.assertIsNone(permitted(result(url, 200, "<html>Not found</html>"), url))

    def test_robots_wildcards_precedence_and_user_agent_groups(self):
        robots = "User-agent: *\nDisallow: /private*\nAllow: /private/public$\nUser-agent: SomeBot\nAllow: /\n"
        self.assertFalse(robots_allow(robots, "https://example.com/private/x"))
        self.assertTrue(robots_allow(robots, "https://example.com/private/public"))
        self.assertFalse(robots_allow(robots, "https://example.com/private/public/x"))
        self.assertTrue(
            robots_allow(robots, "https://example.com/private/x", "SomeBot")
        )

    def test_normalization_and_sitemap_namespaces(self):
        self.assertEqual(
            normalize("https://EXAMPLE.com/a?utm_source=x&b=2#section"),
            "https://example.com/a?b=2",
        )
        kind, urls = sitemap_urls(
            '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://example.com/one.xml</loc></sitemap></sitemapindex>'
        )
        self.assertEqual(
            (kind, urls), ("sitemapindex", ["https://example.com/one.xml"])
        )
        with self.assertRaises(ValueError):
            sitemap_urls("<!DOCTYPE test><urlset/>")

    def test_help_policy_does_not_require_catalog_or_statistics(self):
        url = "https://help.example.com/portal/en/kb/articles/setup"
        parsed = ar.parse_page(HTML)
        raw = ar.audit_content(url, HTML, None, None, None)
        policy = apply_policy(
            url,
            parsed,
            raw,
            "help_article",
            result(url, 403, ""),
            result(url, 404, ""),
            {"state": "unknown", "passed": None, "detail": "unavailable"},
            "https://example.com/",
        )
        self.assertEqual(
            policy["checks"]["Products readable by agents"]["state"], "not_applicable"
        )
        self.assertEqual(
            policy["checks"]["Claims backed by figures and sources"]["state"],
            "not_applicable",
        )
        self.assertEqual(
            policy["checks"]["Organization identity"]["inherited_from"],
            "https://example.com/",
        )
        self.assertEqual(
            policy["checks"]["AI search and user agents can fetch the page"]["state"],
            "unknown",
        )
        self.assertTrue(policy["score_provisional"])
        self.assertLess(policy["coverage"], 1)

    def test_unknown_robots_prevents_content_fetch(self):
        root = "https://example.com"
        stub = Stub({root + "/robots.txt": result(root + "/robots.txt", 503, "")})
        with tempfile.TemporaryDirectory() as temp:
            report = run(
                {"sites": [{"root": root}], "max_pages_per_site": 1},
                temp,
                stub,
                log=lambda _: None,
            )
            self.assertEqual(report["pages"][0]["state"], "unknown")
            self.assertNotIn(root + "/", stub.called)
            self.assertEqual(report["pages"][0]["coverage"], 0)

    def test_bounded_discovery_and_report_escaping(self):
        root = "https://example.com"
        html = (
            HTML.replace("Guide</title>", "&lt;script&gt;unsafe&lt;/script&gt;</title>")
            + '<a href="/two">Two</a><a href="https://outside.example">Outside</a>'
        )
        stub = Stub(
            {
                root + "/robots.txt": result(
                    root + "/robots.txt",
                    200,
                    "User-agent: *\nAllow: /",
                    content_type="text/plain",
                ),
                root + "/": result(root + "/", body=html),
                root + "/two": result(root + "/two"),
            }
        )
        with tempfile.TemporaryDirectory() as temp:
            config = {"sites": [{"root": root}], "max_pages_per_site": 2}
            report = run(config, temp, stub, log=lambda _: None)
            self.assertEqual(len(report["pages"]), 2)
            self.assertFalse(any("outside.example" in url for url in stub.called))
            self.assertNotIn(
                "<script>unsafe</script>", Path(temp, "report.html").read_text()
            )
            self.assertFalse(compare(report, report)["changed"])
            modified = dict(report, policy_version=99)
            with self.assertRaises(ValueError):
                compare(report, modified)

    def test_scoped_config_and_page_types(self):
        with self.assertRaises(ValueError):
            validate_config(
                {
                    "sites": [
                        {
                            "root": "https://example.com",
                            "seeds": ["https://elsewhere.example/"],
                        }
                    ]
                }
            )
        self.assertEqual(
            page_type(
                "https://help.example.com/portal/en/kb/articles/a",
                ar.parse_page(HTML),
                "help",
            ),
            "help_article",
        )
        self.assertEqual(
            evidence_state(
                result("https://example.com/", body="<title>Sign in</title>")
            ),
            "blocked",
        )

    def test_replay_rejects_changed_snapshots(self):
        import hashlib

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp, "source")
            snap = source / "snapshots/a.txt"
            snap.parent.mkdir(parents=True)
            snap.write_text(HTML)
            record = result("https://example.com/")
            record.snapshot = "snapshots/a.txt"
            record.sha256 = hashlib.sha256(snap.read_bytes()).hexdigest()
            dump(source / "fetches/a.json", record.metadata())
            replay = SnapshotFetcher(source, Path(temp, "out"))
            self.assertEqual(replay.fetch("https://example.com/").body, HTML)
            self.assertEqual(
                replay.fetch("https://example.com/missing").error_type,
                "not_in_snapshot",
            )
            snap.write_text("changed")
            with self.assertRaises(ValueError):
                SnapshotFetcher(source, Path(temp, "other"))


class FetchTests(unittest.TestCase):
    def test_http_error_status_and_snapshot_are_preserved(self):
        import io
        import urllib.error
        from email.message import Message
        from unittest.mock import Mock

        from agent_readiness_check.audit.snapshots import Fetcher

        headers = Message()
        headers["Content-Type"] = "text/plain; charset=utf-8"
        headers["Set-Cookie"] = "do-not-export=1"
        for status in (403, 404, 429, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                fetcher = Fetcher({"https://example.com"}, temp, delay=0)
                fetcher.opener.open = Mock(
                    side_effect=urllib.error.HTTPError(
                        "https://example.com/robots.txt",
                        status,
                        "test",
                        headers,
                        io.BytesIO(b"error body"),
                    )
                )
                response = fetcher.fetch("https://example.com/robots.txt")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.body, "error body")
                self.assertNotIn("set-cookie", response.headers)
                self.assertTrue(Path(temp, response.snapshot).exists())

    def test_scope_and_redirect_guard(self):
        from unittest.mock import Mock

        from agent_readiness_check.audit.snapshots import Fetcher, ScopedRedirects

        with tempfile.TemporaryDirectory() as temp:
            fetcher = Fetcher({"https://example.com"}, temp, delay=0)
            fetcher.opener.open = Mock()
            response = fetcher.fetch("https://elsewhere.example/private")
            self.assertIsNotNone(response.error_type)
            fetcher.opener.open.assert_not_called()
        redirect = ScopedRedirects({"https://example.com"}, lambda url: "/login" in url)
        for url in ("https://elsewhere.example/", "https://example.com/login"):
            with self.assertRaises(ValueError):
                redirect.redirect_request(None, None, 302, "redirect", {}, url)


LONG = " ".join(["word"] * 150)


def page(links=(), words=LONG, title="Page"):
    anchors = "".join(f'<a href="{href}">{href}</a>' for href in links)
    return (
        f'<html lang="en"><head><title>{title}</title></head><body><h1>{title}</h1>'
        f"<h2>One</h2><p>{words}</p><h2>Two</h2>{anchors}</body></html>"
    )


SHELL = '<html><head><title>Help Center</title></head><body><div id="app">Help Center</div></body></html>'
ROBOTS = "User-agent: *\nAllow: /"


class CrawlerTests(unittest.TestCase):
    def site(self, root, mapping):
        mapping = {root + "/robots.txt": result(root + "/robots.txt", 200, ROBOTS, content_type="text/plain"), **mapping}
        return Stub(mapping)

    def test_crawler_served_a_shell_fails_parity_and_heads_the_fixes(self):
        root = "https://help.example.com"
        home = page(["/a", "/b", "/c"], title="Home")
        stub = self.site(root, {
            root + "/": result(root + "/", body=home),
            (root + "/", "OAI-SearchBot"): result(root + "/", body=SHELL),
            (root + "/", "Claude-SearchBot"): result(root + "/", body=SHELL),
            (root + "/", "Googlebot"): result(root + "/", body=SHELL),
            root + "/a": result(root + "/a", body=page(["/", "/b", "/c"])),
            root + "/b": result(root + "/b", body=page(["/", "/a", "/c"])),
            root + "/c": result(root + "/c", body=page(["/", "/a", "/b"])),
        })
        with tempfile.TemporaryDirectory() as temp:
            report = run({"sites": [{"root": root, "role": "help"}], "max_pages_per_site": 4},
                         temp, stub, log=lambda _: None)
            home_page = next(p for p in report["pages"] if p["url"] == root + "/")
            check = home_page["checks"]["Crawlers are served the same page"]
            self.assertEqual(check["state"], "fail")
            self.assertEqual(check["failed_agents"], ["OAI-SearchBot", "Claude-SearchBot"])
            self.assertEqual(check["unconfirmed_agents"], ["Googlebot"])
            self.assertEqual(check["severity"], "high")
            self.assertIn("2 words against", check["detail"])
            other = next(p for p in report["pages"] if p["url"] == root + "/a")
            self.assertEqual(other["checks"]["Crawlers are served the same page"]["state"], "pass")
            # The crawler's home page has no links, so nothing else is reached.
            row = report["reachability"]["sites"][root]
            self.assertEqual(row["pages_served"], 1)
            self.assertEqual(sorted(row["audited_pages_not_reached"]), [root + "/a", root + "/b", root + "/c"])
            self.assertEqual(report["fixes"][0]["check"], "Pages a crawler can reach by following links")
            self.assertEqual(report["fixes"][0]["severity"], "high")
            text = Path(temp, "report.html").read_text()
            self.assertIn("What crawlers are served", text)
            self.assertIn("What a crawler can reach", text)
            self.assertNotIn("_links", Path(temp, "report.json").read_text())

    def test_reachability_counts_clicks_and_links_between_sites(self):
        www, help_ = "https://example.com", "https://help.example.com"
        stub = Stub({
            www + "/robots.txt": result(www + "/robots.txt", 200, ROBOTS, content_type="text/plain"),
            help_ + "/robots.txt": result(help_ + "/robots.txt", 404, "", content_type="text/plain"),
            www + "/": result(www + "/", body=page(["/pricing", "/about", help_ + "/setup"])),
            www + "/pricing": result(www + "/pricing", body=page(["/", "/about", "/deep"])),
            www + "/about": result(www + "/about", body=page(["/", "/pricing"])),
            www + "/deep": result(www + "/deep", body=page(["/"])),
            help_ + "/": result(help_ + "/", body=page(["/setup"])),
            help_ + "/setup": result(help_ + "/setup", body=page(["/"])),
        })
        config = {"sites": [{"root": www}, {"root": help_, "role": "help"}],
                  "max_pages_per_site": 5, "crawler_agents": []}
        with tempfile.TemporaryDirectory() as temp:
            report = run(config, temp, stub, log=lambda _: None)
        site = report["reachability"]["sites"][www]
        self.assertEqual(site["depths"], {0: 1, 1: 2, 2: 1})
        self.assertEqual(site["audited_pages_not_reached"], [])
        self.assertEqual(report["reachability"]["sites"][help_]["linked_from_other_sites"], [www])
        between = report["links_between_sites"]
        self.assertEqual(between[www][help_], {"pages_linking": 1, "distinct_targets": 1})
        self.assertEqual(between[help_][www], {"pages_linking": 0, "distinct_targets": 0})
        self.assertNotIn("Crawlers are served the same page", report["pages"][0]["checks"])

    def test_robots_rules_apply_per_crawler(self):
        root = "https://example.com"
        stub = Stub({
            root + "/robots.txt": result(root + "/robots.txt", 200,
                                         "User-agent: OAI-SearchBot\nDisallow: /\n\nUser-agent: *\nAllow: /",
                                         content_type="text/plain"),
            root + "/": result(root + "/", body=page(["/a", "/b", "/c"])),
        })
        with tempfile.TemporaryDirectory() as temp:
            report = run({"sites": [{"root": root}], "max_pages_per_site": 1}, temp, stub, log=lambda _: None)
        views = report["pages"][0]["checks"]["Crawlers are served the same page"]["views"]
        self.assertEqual(views["OAI-SearchBot"]["state"], "skipped")
        self.assertEqual(views["Claude-SearchBot"]["state"], "served")
        self.assertEqual(report["reachability"]["sites"][root]["home_state"], "not fetched (robots)")

    def test_config_rejects_unknown_crawlers(self):
        with self.assertRaises(ValueError):
            validate_config({"sites": [{"root": "https://example.com"}], "crawler_agents": ["MadeUpBot"]})
        with self.assertRaises(ValueError):
            validate_config({"sites": [{"root": "https://example.com"}], "reachability_limit": 0})
        config = validate_config({"sites": [{"root": "https://example.com"}], "reachability_agent": None})
        self.assertIsNone(config["reachability_agent"])

    def test_replay_keeps_each_crawlers_capture_apart(self):
        from agent_readiness_check.audit.snapshots import snapshot_key

        url = "https://example.com/"
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as out:
            for agent, body in ((None, "<p>generic</p>"), ("OAI-SearchBot", "<p>crawler</p>")):
                import hashlib

                key = snapshot_key(url, agent)
                Path(source, "snapshots").mkdir(exist_ok=True)
                Path(source, "snapshots", key + ".txt").write_text(body)
                digest = hashlib.sha256(body.encode()).hexdigest()
                dump(Path(source, "fetches", key + ".json"), {
                    "requested_url": url, "final_url": url, "status_code": 200, "headers": {},
                    "sha256": digest, "snapshot": f"snapshots/{key}.txt", "snapshot_sha256": digest,
                    "user_agent": agent})
            replay = SnapshotFetcher(source, out)
            self.assertIn("generic", replay.fetch(url).body)
            self.assertIn("crawler", replay.fetch(url, "OAI-SearchBot").body)
            self.assertEqual(replay.fetch(url, "Googlebot").error_type, "not_in_snapshot")
            self.assertEqual(snapshot_key(url), hashlib.sha256(url.encode()).hexdigest())

    def test_a_redirecting_home_page_is_counted_once(self):
        root = "https://help.example.com"
        home = root + "/portal/home"
        redirect = FetchResult(root + "/", home, 200, {"content-type": "text/html"}, page(["/a"]), None)
        stub = Stub({
            root + "/robots.txt": result(root + "/robots.txt", 404, "", content_type="text/plain"),
            root + "/": redirect,
            home: result(home, body=page(["/a"])),
            root + "/a": result(root + "/a", body=page(["/portal/home"])),
        })
        config = {"sites": [{"root": root, "role": "help"}], "max_pages_per_site": 3, "crawler_agents": []}
        with tempfile.TemporaryDirectory() as temp:
            row = run(config, temp, stub, log=lambda _: None)["reachability"]["sites"][root]
        self.assertEqual(row["home_state"], "served")
        self.assertEqual(row["pages_served"], 2)
        self.assertEqual(row["depths"], {0: 1, 1: 1})
