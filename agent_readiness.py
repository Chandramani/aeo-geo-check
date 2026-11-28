"""Check whether a website is readable and usable by AI agents.

Every check here is a fixed rule, so the same site always gets the same result.
Standard library only.

Usage:
    python agent_readiness.py https://example.com
    python agent_readiness.py https://example.com --json
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

# Crawlers and agents run by AI companies. Vendors change these names,
# so check their documentation before relying on this list.
AI_AGENTS = [
    "GPTBot", "OAI-SearchBot", "ChatGPT-User",
    "ClaudeBot", "Claude-SearchBot", "Claude-User",
    "PerplexityBot", "Perplexity-User",
    "Google-Extended", "CCBot",
]

USER_AGENT = "agent-readiness-check/0.1"


def fetch(url: str, timeout: float = 10.0) -> str | None:
    """Return the body of a URL as text, or None if it can't be read."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            return response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


class _PageParser(HTMLParser):
    """Collects the title, meta tags, canonical link and JSON-LD blocks."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.meta: dict[str, str] = {}
        self.canonical = ""
        self.jsonld_blocks: list[str] = []
        self._in_title = False
        self._in_jsonld = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key:
                self.meta[key] = a.get("content", "")
        elif tag == "link" and "canonical" in a.get("rel", "").lower():
            self.canonical = a.get("href", "")
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_jsonld = True
            self._buffer = []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld_blocks.append("".join(self._buffer))

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._in_jsonld:
            self._buffer.append(data)


def parse_page(html: str) -> _PageParser:
    parser = _PageParser()
    parser.feed(html)
    return parser


def jsonld_items(blocks: list[str]) -> list[dict]:
    """Flatten JSON-LD blocks into a list of objects. Bad JSON is skipped."""
    items: list[dict] = []

    def add(node):
        if isinstance(node, list):
            for child in node:
                add(child)
        elif isinstance(node, dict):
            if "@graph" in node:
                add(node["@graph"])
            else:
                items.append(node)

    for block in blocks:
        try:
            add(json.loads(block))
        except json.JSONDecodeError:
            continue
    return items


def _types(item: dict) -> set[str]:
    value = item.get("@type", [])
    return set(value if isinstance(value, list) else [value])


def check_ai_access(robots_txt: str | None, url: str) -> dict:
    """Which AI agents may fetch the URL, according to robots.txt."""
    if robots_txt is None:
        return {"passed": True, "detail": "No robots.txt, so nothing is blocked.", "blocked": []}
    parser = RobotFileParser()
    parser.parse(robots_txt.splitlines())
    blocked = [agent for agent in AI_AGENTS if not parser.can_fetch(agent, url)]
    if blocked:
        return {"passed": False, "detail": "Blocked: " + ", ".join(blocked), "blocked": blocked}
    return {"passed": True, "detail": "All listed AI agents may fetch the page.", "blocked": []}


def check_llms_txt(llms_txt: str | None) -> dict:
    found = bool(llms_txt and llms_txt.strip())
    return {"passed": found, "detail": "llms.txt found." if found else "No llms.txt."}


def check_sitemap(robots_txt: str | None, sitemap_xml: str | None) -> dict:
    declared = bool(robots_txt) and "sitemap:" in robots_txt.lower()
    found = declared or bool(sitemap_xml)
    return {"passed": found, "detail": "Sitemap found." if found else "No sitemap found."}


def check_metadata(page: _PageParser) -> dict:
    missing = []
    if not page.title.strip():
        missing.append("title")
    if not page.meta.get("description", "").strip():
        missing.append("meta description")
    if not page.canonical:
        missing.append("canonical link")
    if not page.meta.get("og:title", "").strip():
        missing.append("og:title")
    detail = "Missing: " + ", ".join(missing) if missing else "Title, description, canonical and og:title present."
    return {"passed": not missing, "detail": detail}


def check_identity(items: list[dict]) -> dict:
    """An Organization with a name, URL and links to its other profiles."""
    for item in items:
        if _types(item) & {"Organization", "Corporation", "LocalBusiness", "OnlineStore"}:
            missing = [f for f in ("name", "url", "sameAs") if not item.get(f)]
            if not missing:
                return {"passed": True, "detail": "Organization data has name, url and sameAs."}
            return {"passed": False, "detail": "Organization data is missing: " + ", ".join(missing)}
    return {"passed": False, "detail": "No Organization structured data."}


def check_products(items: list[dict]) -> dict:
    """Products with a price, currency and availability an agent can read."""
    products = [i for i in items if "Product" in _types(i)]
    if not products:
        return {"passed": False, "detail": "No Product structured data on this page."}
    problems = []
    for product in products:
        offers = product.get("offers")
        offers = offers if isinstance(offers, list) else [offers] if offers else []
        name = product.get("name", "unnamed product")
        if not offers:
            problems.append(f"{name}: no offers")
            continue
        for offer in offers:
            missing = [f for f in ("price", "priceCurrency", "availability") if not offer.get(f)]
            if missing:
                problems.append(f"{name}: offer missing " + ", ".join(missing))
    if problems:
        return {"passed": False, "detail": "; ".join(problems)}
    return {"passed": True, "detail": f"{len(products)} product(s) with price, currency and availability."}


# (name, weight). Weights add up to 100.
WEIGHTS = {
    "AI agents can fetch the page": 25,
    "Products readable by agents": 25,
    "Organization identity": 20,
    "Page metadata": 10,
    "Sitemap": 10,
    "llms.txt": 10,
}


def audit_content(url: str, html: str, robots_txt: str | None,
                  llms_txt: str | None, sitemap_xml: str | None) -> dict:
    """Run every check on content that has already been fetched."""
    page = parse_page(html)
    items = jsonld_items(page.jsonld_blocks)
    results = {
        "AI agents can fetch the page": check_ai_access(robots_txt, url),
        "Products readable by agents": check_products(items),
        "Organization identity": check_identity(items),
        "Page metadata": check_metadata(page),
        "Sitemap": check_sitemap(robots_txt, sitemap_xml),
        "llms.txt": check_llms_txt(llms_txt),
    }
    score = sum(WEIGHTS[name] for name, result in results.items() if result["passed"])
    return {"url": url, "score": score, "checks": results}


def audit(url: str) -> dict:
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("Give a full URL, such as https://example.com")
    html = fetch(url)
    if html is None:
        raise RuntimeError(f"Could not fetch {url}")
    root = f"{parts.scheme}://{parts.netloc}/"
    return audit_content(
        url, html,
        robots_txt=fetch(urljoin(root, "robots.txt")),
        llms_txt=fetch(urljoin(root, "llms.txt")),
        sitemap_xml=fetch(urljoin(root, "sitemap.xml")),
    )


def format_report(report: dict) -> str:
    lines = [f"Agent readiness for {report['url']}: {report['score']}/100", ""]
    for name, result in report["checks"].items():
        mark = "PASS" if result["passed"] else "FAIL"
        lines.append(f"[{mark}] {name} ({WEIGHTS[name]}): {result['detail']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        report = audit(args.url)
    except (ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
