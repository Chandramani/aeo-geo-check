"""Check whether a web page can be found, quoted and acted on by AI agents.

Four questions, each answered with fixed rules:

- Access:   can AI search crawlers and agents fetch the page and quote it?
- Answers:  is the content shaped so an answer engine can lift and cite it?
- Identity: can an agent tell who is behind the page?
- Catalog:  can an agent read what is for sale, at what price?

Every check is deterministic, so the same page always gets the same result.
Standard library only.

Usage:
    python agent_readiness.py https://example.com
    python agent_readiness.py https://example.com/a https://example.com/b --min-score 70
    python agent_readiness.py https://shop.example/item --expect product --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

# AI crawlers and agents, grouped by what blocking them costs. Vendors rename
# these, so check their documentation before relying on this list.
AI_AGENTS = {
    # Build the indexes that AI answers are drawn from. Blocked here, a page
    # can't be cited. Googlebot and Bingbot are included because Google's and
    # Microsoft's AI answers are drawn from their search indexes.
    "search": ["OAI-SearchBot", "Claude-SearchBot", "PerplexityBot", "Googlebot", "Bingbot"],
    # Fetch a page live because a person asked their assistant about it.
    "user": ["ChatGPT-User", "Claude-User", "Perplexity-User"],
    # Collect training data. Blocking these is a policy choice and is reported
    # but not scored.
    "training": ["GPTBot", "ClaudeBot", "Google-Extended", "CCBot", "Applebot-Extended"],
}

USER_AGENT = "agent-readiness-check/0.2"
MIN_WORDS_WITHOUT_JS = 100
QUESTION = re.compile(r"(\?\s*$)|^(how|what|why|when|where|which|who|can|does|do|is|are|should)\b",
                      re.I)
ARTICLE_TYPES = {"Article", "NewsArticle", "BlogPosting", "TechArticle", "Report"}
ANSWER_TYPES = {"FAQPage", "QAPage", "HowTo"}
ORGANIZATION_TYPES = {"Organization", "Corporation", "LocalBusiness", "OnlineStore", "Brand"}
SKIPPED_TAGS = {"script", "style", "noscript", "template", "svg"}


def fetch_response(url: str, timeout: float = 10.0) -> tuple[str, dict] | None:
    """Return (body, headers) for a URL, or None if it can't be read."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            headers = {key.lower(): value for key, value in response.headers.items()}
            return response.read().decode("utf-8", errors="replace"), headers
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def fetch(url: str, timeout: float = 10.0) -> str | None:
    response = fetch_response(url, timeout)
    return response[0] if response else None


class _PageParser(HTMLParser):
    """Collects what the checks need from the HTML the server returns."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.lang = ""
        self.meta: dict[str, str] = {}
        self.canonical = ""
        self.jsonld_blocks: list[str] = []
        self.headings: list[tuple[int, str]] = []
        self.words = 0
        self._in_title = False
        self._in_jsonld = False
        self._heading_level = 0
        self._skip_depth = 0
        self._buffer: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang", "")
        elif tag == "title":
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
        elif tag in ("h1", "h2", "h3"):
            self._heading_level = int(tag[1])
            self._buffer = []
        if tag in SKIPPED_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in SKIPPED_TAGS and self._skip_depth:
            self._skip_depth -= 1
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld_blocks.append("".join(self._buffer))
        elif tag in ("h1", "h2", "h3") and self._heading_level:
            self.headings.append((self._heading_level, " ".join("".join(self._buffer).split())))
            self._heading_level = 0

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._in_jsonld:
            self._buffer.append(data)
        elif not self._skip_depth:
            self.words += len(data.split())
            if self._heading_level:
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


def _looks_like_html(text: str | None) -> bool:
    """A site that answers every path with a web page isn't serving the file asked for."""
    return bool(text) and text.lstrip()[:15].lower().startswith(("<!doctype", "<html"))


def _check(passed: bool | None, detail: str, fix: str = "", **extra) -> dict:
    return {"passed": passed, "detail": detail, "fix": "" if passed else fix, **extra}


# --- Access -----------------------------------------------------------------

def check_ai_access(robots_txt: str | None, url: str) -> dict:
    """AI search crawlers and user-triggered agents may fetch the URL.
    Training crawlers are reported separately and don't affect the result."""
    if robots_txt is None or _looks_like_html(robots_txt):
        return _check(True, "No robots.txt, so nothing is blocked.", blocked=[], training_blocked=[])
    parser = RobotFileParser()
    parser.parse(robots_txt.splitlines())

    def blocked(group: str) -> list[str]:
        return [agent for agent in AI_AGENTS[group] if not parser.can_fetch(agent, url)]

    scored, training = blocked("search") + blocked("user"), blocked("training")
    note = f" Training crawlers blocked (not scored): {', '.join(training)}." if training else ""
    if scored:
        return _check(False, "Blocked: " + ", ".join(scored) + "." + note,
                      "Allow these agents in robots.txt, or the page can't appear in their answers.",
                      blocked=scored, training_blocked=training)
    return _check(True, "AI search crawlers and user agents may fetch the page." + note,
                  blocked=[], training_blocked=training)


def check_quotable(page: _PageParser, headers: dict | None = None) -> dict:
    """Nothing tells crawlers to keep the page out of the index or out of snippets."""
    directives = ",".join([page.meta.get("robots", ""), (headers or {}).get("x-robots-tag", "")])
    tokens = {token.strip().lower() for token in directives.split(",") if token.strip()}
    problems = sorted(tokens & {"noindex", "nosnippet", "none", "max-snippet:0"})
    if problems:
        return _check(False, "Restricted by: " + ", ".join(problems),
                      "Remove these directives from the robots meta tag or X-Robots-Tag header. "
                      "An engine that can't index or quote the page can't cite it.")
    return _check(True, "No noindex or snippet restrictions.")


def check_text_without_js(page: _PageParser) -> dict:
    """The content is in the HTML the server sends. Most AI crawlers don't run JavaScript."""
    if page.words >= MIN_WORDS_WITHOUT_JS:
        return _check(True, f"{page.words} words of text in the server's HTML.")
    return _check(False, f"Only {page.words} words of text in the server's HTML.",
                  "Render the main content on the server. Text added by JavaScript is "
                  "invisible to most AI crawlers.")


def check_sitemap(robots_txt: str | None, sitemap_xml: str | None) -> dict:
    declared = (bool(robots_txt) and not _looks_like_html(robots_txt)
                and "sitemap:" in robots_txt.lower())
    present = bool(sitemap_xml) and ("<urlset" in sitemap_xml or "<sitemapindex" in sitemap_xml)
    if declared or present:
        return _check(True, "Sitemap found.")
    return _check(False, "No sitemap found.",
                  "Publish a sitemap.xml and declare it in robots.txt.")


# --- Answers ----------------------------------------------------------------

def check_structure(page: _PageParser) -> dict:
    """One main heading and sections under it, so a passage can be lifted with its topic."""
    h1 = [text for level, text in page.headings if level == 1 and text]
    sections = [text for level, text in page.headings if level > 1 and text]
    problems = []
    if len(h1) != 1:
        problems.append(f"{len(h1)} h1 headings (expected 1)")
    if len(sections) < 2:
        problems.append(f"{len(sections)} section headings (expected at least 2)")
    if problems:
        return _check(False, "; ".join(problems),
                      "Use one h1 for the page topic and h2/h3 headings for each section.")
    return _check(True, f"One h1 and {len(sections)} section headings.")


def check_questions(page: _PageParser, items: list[dict]) -> dict:
    """The page states questions and answers them, in markup or in its headings."""
    marked_up = sorted({t for item in items for t in _types(item) & ANSWER_TYPES})
    questions = [text for level, text in page.headings if level > 1 and QUESTION.search(text)]
    if marked_up:
        return _check(True, "Structured data: " + ", ".join(marked_up) + ".")
    if len(questions) >= 2:
        return _check(True, f"{len(questions)} question headings, such as: {questions[0]!r}.")
    return _check(False, f"No FAQPage, QAPage or HowTo data, and {len(questions)} question headings.",
                  "Phrase section headings as the questions people ask and answer each directly "
                  "underneath, or add FAQPage structured data.")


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
    if not page.lang.strip():
        missing.append("html lang")
    if missing:
        return _check(False, "Missing: " + ", ".join(missing), "Add the missing tags.")
    return _check(True, "Title, description, canonical, og:title and language present.")


def check_llms_txt(llms_txt: str | None) -> dict:
    """llms.txt exists and has the expected shape: a title line and links."""
    if not llms_txt or not llms_txt.strip() or _looks_like_html(llms_txt):
        return _check(False, "No llms.txt.",
                      "Publish /llms.txt: a title, a short summary and links to the key pages.")
    lines = [line.strip() for line in llms_txt.splitlines() if line.strip()]
    problems = []
    if not lines[0].startswith("# "):
        problems.append("first line is not a '# Title'")
    if not re.search(r"\[[^\]]+\]\(https?://[^)]+\)", llms_txt):
        problems.append("no links to pages")
    if problems:
        return _check(False, "llms.txt found, but " + " and ".join(problems) + ".",
                      "Start llms.txt with '# Name' and list key pages as [title](url) links.")
    return _check(True, "llms.txt found, with a title and links.")


def check_dated_and_attributed(page: _PageParser, items: list[dict]) -> dict:
    """Articles say who wrote them and when. Not applicable to other pages."""
    articles = [item for item in items if _types(item) & ARTICLE_TYPES]
    is_article = bool(articles) or page.meta.get("og:type", "").lower() == "article"
    if not is_article:
        return _check(None, "Not an article.")
    dated = (any(a.get("dateModified") or a.get("datePublished") for a in articles)
             or bool(page.meta.get("article:modified_time") or page.meta.get("article:published_time")))
    authored = any(a.get("author") for a in articles) or bool(page.meta.get("author"))
    missing = [name for name, present in (("a date", dated), ("an author", authored)) if not present]
    if missing:
        return _check(False, "Article is missing " + " and ".join(missing) + ".",
                      "Add Article structured data with author and dateModified. Answer engines "
                      "prefer sources they can date and attribute.")
    return _check(True, "Article has a date and an author.")


# --- Identity ---------------------------------------------------------------

def check_identity(items: list[dict]) -> dict:
    """An Organization with a name, URL and links to its other profiles."""
    for item in items:
        if _types(item) & ORGANIZATION_TYPES:
            missing = [f for f in ("name", "url", "sameAs") if not item.get(f)]
            if not missing:
                return _check(True, "Organization data has name, url and sameAs.")
            return _check(False, "Organization data is missing: " + ", ".join(missing),
                          "Complete the Organization data. sameAs links to official profiles "
                          "let an agent confirm the brand is who it says it is.")
    return _check(False, "No Organization structured data.",
                  "Add Organization structured data with name, url and sameAs.")


# --- Catalog ----------------------------------------------------------------

def _products(items: list[dict]) -> list[dict]:
    return [item for item in items if "Product" in _types(item)]


def _is_product_page(page: _PageParser, items: list[dict], expect: str | None) -> bool:
    return (expect == "product" or bool(_products(items))
            or page.meta.get("og:type", "").lower().startswith("product"))


def check_products(page: _PageParser, items: list[dict], expect: str | None = None) -> dict:
    """Products with a price, currency and availability an agent can read."""
    if not _is_product_page(page, items, expect):
        return _check(None, "Not a product page.")
    products = _products(items)
    fix = ("Add Product structured data with an offer that has price, priceCurrency and "
           "availability. Without them an agent can't compare or buy.")
    if not products:
        return _check(False, "No Product structured data on this page.", fix)
    problems = []
    for product in products:
        offers = product.get("offers")
        offers = offers if isinstance(offers, list) else [offers] if offers else []
        name = product.get("name", "unnamed product")
        if not offers:
            problems.append(f"{name}: no offers")
            continue
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            is_range = "AggregateOffer" in _types(offer)
            needed = ("lowPrice", "priceCurrency") if is_range else ("price", "priceCurrency", "availability")
            missing = [f for f in needed if offer.get(f) in (None, "")]
            if missing:
                problems.append(f"{name}: offer missing " + ", ".join(missing))
    if problems:
        return _check(False, "; ".join(problems), fix)
    return _check(True, f"{len(products)} product(s) with price, currency and availability.")


def check_product_detail(page: _PageParser, items: list[dict], expect: str | None = None) -> dict:
    """Enough detail to match the product across sources and compare it."""
    products = _products(items)
    if not products:
        applicable = _is_product_page(page, items, expect)
        return _check(False if applicable else None,
                      "No Product structured data on this page." if applicable else "Not a product page.",
                      "Add Product structured data.")
    problems = []
    for product in products:
        missing = []
        if not any(product.get(f) for f in ("sku", "mpn", "gtin", "gtin8", "gtin12", "gtin13", "gtin14")):
            missing.append("an identifier (sku, mpn or gtin)")
        missing += [f for f in ("brand", "image", "description") if not product.get(f)]
        if missing:
            problems.append(f"{product.get('name', 'unnamed product')}: missing " + ", ".join(missing))
    if problems:
        return _check(False, "; ".join(problems),
                      "Add the missing fields. Identifiers let an agent match the same product "
                      "across sellers.")
    extras = [label for label, present in (
        ("ratings", any(p.get("aggregateRating") for p in products)),
        ("return policy", any(_offer_has(p, "hasMerchantReturnPolicy") for p in products)),
        ("shipping", any(_offer_has(p, "shippingDetails") for p in products))) if present]
    return _check(True, "Identifier, brand, image and description present."
                  + (f" Also found: {', '.join(extras)}." if extras else ""))


def _offer_has(product: dict, field: str) -> bool:
    offers = product.get("offers")
    offers = offers if isinstance(offers, list) else [offers] if offers else []
    return any(isinstance(offer, dict) and offer.get(field) for offer in offers)


# (category, check name, points). Points add up to 100 when every check applies.
CHECKS = [
    ("Access", "AI search and user agents can fetch the page", 15),
    ("Access", "Page can be indexed and quoted", 10),
    ("Access", "Content readable without JavaScript", 5),
    ("Access", "Sitemap", 5),
    ("Answers", "Headings give the page a clear structure", 10),
    ("Answers", "Questions are asked and answered", 10),
    ("Answers", "Page metadata", 5),
    ("Answers", "llms.txt", 5),
    ("Answers", "Articles are dated and attributed", 5),
    ("Identity", "Organization identity", 10),
    ("Catalog", "Products readable by agents", 15),
    ("Catalog", "Product detail for matching and comparison", 5),
]
WEIGHTS = {name: points for _, name, points in CHECKS}
CATEGORY = {name: category for category, name, _ in CHECKS}


def audit_content(url: str, html: str, robots_txt: str | None, llms_txt: str | None,
                  sitemap_xml: str | None, headers: dict | None = None,
                  expect: str | None = None) -> dict:
    """Run every check on content that has already been fetched.

    A check that doesn't apply to the page (product checks on a page with no
    products, the article check on a non-article) is left out, and the score is
    the share of the applicable points that were earned.
    """
    page = parse_page(html)
    items = jsonld_items(page.jsonld_blocks)
    results = dict(zip(WEIGHTS, [
        check_ai_access(robots_txt, url),
        check_quotable(page, headers),
        check_text_without_js(page),
        check_sitemap(robots_txt, sitemap_xml),
        check_structure(page),
        check_questions(page, items),
        check_metadata(page),
        check_llms_txt(llms_txt),
        check_dated_and_attributed(page, items),
        check_identity(items),
        check_products(page, items, expect),
        check_product_detail(page, items, expect),
    ]))
    categories: dict[str, dict] = {}
    for name, result in results.items():
        if result["passed"] is None:
            continue
        totals = categories.setdefault(CATEGORY[name], {"earned": 0, "possible": 0})
        totals["possible"] += WEIGHTS[name]
        totals["earned"] += WEIGHTS[name] if result["passed"] else 0
    earned = sum(c["earned"] for c in categories.values())
    possible = sum(c["possible"] for c in categories.values())
    return {"url": url, "score": round(100 * earned / possible) if possible else 0,
            "categories": categories, "checks": results}


class _Site:
    """Fetches robots.txt, llms.txt and sitemap.xml once per site."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple] = {}

    def files(self, root: str) -> tuple:
        if root not in self._cache:
            self._cache[root] = tuple(fetch(urljoin(root, name))
                                      for name in ("robots.txt", "llms.txt", "sitemap.xml"))
        return self._cache[root]


def audit(url: str, expect: str | None = None, site: _Site | None = None) -> dict:
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("Give a full URL, such as https://example.com")
    response = fetch_response(url)
    if response is None:
        raise RuntimeError(f"Could not fetch {url}")
    html, headers = response
    robots_txt, llms_txt, sitemap_xml = (site or _Site()).files(f"{parts.scheme}://{parts.netloc}/")
    return audit_content(url, html, robots_txt, llms_txt, sitemap_xml, headers, expect)


def recommendations(report: dict) -> list[dict]:
    """Failed checks, most points first: what to fix next."""
    failed = [{"check": name, "points": WEIGHTS[name], "fix": result["fix"]}
              for name, result in report["checks"].items() if result["passed"] is False]
    return sorted(failed, key=lambda row: -row["points"])


def format_report(report: dict) -> str:
    lines = [f"Agent readiness for {report['url']}: {report['score']}/100", ""]
    for category in dict.fromkeys(CATEGORY.values()):
        totals = report["categories"].get(category)
        lines.append(f"{category}: {totals['earned']}/{totals['possible']}" if totals
                     else f"{category}: not applicable")
        for name, result in report["checks"].items():
            if CATEGORY[name] != category:
                continue
            mark = {True: "PASS", False: "FAIL", None: " N/A"}[result["passed"]]
            lines.append(f"  [{mark}] {name} ({WEIGHTS[name]}): {result['detail']}")
    fixes = recommendations(report)
    if fixes:
        lines += ["", "Fix next:"]
        lines += [f"  {n}. (+{row['points']}) {row['fix']}" for n, row in enumerate(fixes[:3], start=1)]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("urls", nargs="+", metavar="url")
    parser.add_argument("--json", action="store_true", help="print the reports as JSON")
    parser.add_argument("--expect", choices=["product"],
                        help="treat every URL as a product page, so missing product data fails")
    parser.add_argument("--min-score", type=int, default=0,
                        help="exit with status 1 if any page scores below this")
    args = parser.parse_args(argv)

    site, reports, status = _Site(), [], 0
    for url in args.urls:
        try:
            reports.append(audit(url, args.expect, site))
        except (ValueError, RuntimeError) as error:
            print(error, file=sys.stderr)
            status = 2
    if args.json:
        print(json.dumps(reports if len(args.urls) > 1 else (reports[0] if reports else None), indent=2))
    else:
        print("\n\n".join(format_report(report) for report in reports))
    low = [r for r in reports if r["score"] < args.min_score]
    if low:
        print(f"\n{len(low)} page(s) below the minimum score of {args.min_score}.", file=sys.stderr)
        status = status or 1
    return status


if __name__ == "__main__":
    sys.exit(main())
