"""Check whether a web page can be found, quoted and acted on by AI agents.

Four questions, each answered with fixed rules:

- Access:   can AI search crawlers and agents fetch the page and quote it?
- Answers:  is the content shaped so an answer engine can lift and cite it?
- Identity: can an agent tell who is behind the page?
- Catalog:  can an agent read what is for sale, at what price?

Every check is deterministic, so the same page always gets the same result.
Standard library only.

Usage:
    python -m agent_readiness_check audit https://example.com
    python -m agent_readiness_check audit https://example.com/a https://example.com/b --min-score 70
    python -m agent_readiness_check audit https://shop.example/item --expect product --json
    python -m agent_readiness_check audit https://example.com --as OAI-SearchBot
    python -m agent_readiness_check audit https://example.com --assistants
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

# AI crawlers and agents, grouped by what blocking them costs. Names checked
# against OpenAI's, Anthropic's, Perplexity's and Google's crawler documentation
# in November 2026. Vendors rename these, so check again before relying on it.
AI_AGENTS = {
    # Build the indexes that AI answers are drawn from. Blocked here, a page
    # can't be cited. Googlebot and Bingbot are included because Google's and
    # Microsoft's AI answers are drawn from their search indexes.
    "search": ["OAI-SearchBot", "Claude-SearchBot", "PerplexityBot", "Googlebot", "Bingbot"],
    # Fetch a page live because a person asked their assistant about it. OpenAI
    # and Perplexity say these fetches may not follow robots.txt, so a block
    # here states a preference more than it enforces one.
    "user": ["ChatGPT-User", "Claude-User", "Perplexity-User"],
    # Collect training data. Blocking these is a policy choice and is reported
    # but not scored. Google-Extended is a robots.txt token, not a crawler: it
    # controls Gemini training and grounding and has no effect on Google Search.
    "training": ["GPTBot", "ClaudeBot", "Google-Extended", "CCBot", "Applebot-Extended"],
}

# The assistants people ask, and the crawlers each depends on. "search" builds
# the index its answers are drawn from. "user" fetches a page live when a person
# asks about it. "training" collects training data. "grounding" is Google's
# robots.txt token for using a page to ground answers in the Gemini app.
# "renders_javascript" marks a crawler that runs scripts, so an empty page in the
# server's HTML doesn't show what it ends up seeing.
ASSISTANTS = [
    {"name": "ChatGPT", "search": "OAI-SearchBot", "user": "ChatGPT-User", "training": "GPTBot"},
    {"name": "Gemini and Google AI answers", "search": "Googlebot", "grounding": "Google-Extended",
     "renders_javascript": True},
    {"name": "Claude", "search": "Claude-SearchBot", "user": "Claude-User", "training": "ClaudeBot"},
    {"name": "Perplexity", "search": "PerplexityBot", "user": "Perplexity-User"},
    {"name": "Microsoft Copilot", "search": "Bingbot"},
]

USER_AGENT = "agent-readiness-check/0.5"


def crawler_user_agent(name: str) -> str:
    """A User-Agent header that names an AI crawler, for sites that serve crawlers
    a different page. It carries the crawler's token, which is what sites match
    on, but it is not the vendor's exact string, and the request doesn't come
    from the vendor's network. A site that verifies crawlers by IP address will
    not be fooled, so treat the result as a close guess at what the crawler sees.
    """
    return f"Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; {name}/1.0)"
MIN_WORDS_WITHOUT_JS = 100
MIN_INTERNAL_LINKS = 3
QUESTION = re.compile(r"(\?\s*$)|^(how|what|why|when|where|which|who|can|does|do|is|are|should)\b",
                      re.I)
ARTICLE_TYPES = {"Article", "NewsArticle", "BlogPosting", "TechArticle", "Report"}
ANSWER_TYPES = {"FAQPage", "QAPage", "HowTo"}
ORGANIZATION_TYPES = {"Organization", "Corporation", "LocalBusiness", "OnlineStore", "Brand"}
SKIPPED_TAGS = {"script", "style", "noscript", "template", "svg"}
BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "table", "section", "blockquote", "dd"}
ANSWER_WORDS = (8, 80)   # a direct answer: long enough to say something, short enough to quote
FIGURE = re.compile(r"(?<![\w.])\d[\d,.]*%?")


def fetch_response(url: str, timeout: float = 10.0,
                   user_agent: str | None = None) -> tuple[str, dict] | None:
    """Return (body, headers) for a URL, or None if it can't be read."""
    request = urllib.request.Request(url, headers={"User-Agent": user_agent or USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            headers = {key.lower(): value for key, value in response.headers.items()}
            return response.read().decode("utf-8", errors="replace"), headers
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def fetch(url: str, timeout: float = 10.0, user_agent: str | None = None) -> str | None:
    response = fetch_response(url, timeout, **({"user_agent": user_agent} if user_agent else {}))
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
        self.text: list[str] = []           # visible text, for matching against structured data
        self.sections: list[dict] = []      # one per h2/h3: heading and size of its first block
        self.list_items = 0
        self.table_rows = 0
        self.links: list[tuple[str, bool]] = []   # (href, inside main or article)
        self.has_main = False
        self._main_depth = 0
        self._block_words = 0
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
            self._close_block()
            self._heading_level = int(tag[1])
            self._buffer = []
        elif tag in ("main", "article"):
            self.has_main = True
            self._main_depth += 1
        elif tag == "li":
            self.list_items += 1
        elif tag == "tr":
            self.table_rows += 1
        elif tag == "a" and a.get("href"):
            self.links.append((a["href"], self._main_depth > 0))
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
            text = " ".join("".join(self._buffer).split())
            self.headings.append((self._heading_level, text))
            if self._heading_level > 1:
                self.sections.append({"heading": text, "first_block": None})
            self._heading_level = 0
            self._block_words = 0
        elif tag in ("main", "article") and self._main_depth:
            self._main_depth -= 1
        elif tag in BLOCK_TAGS:
            self._close_block()

    def _close_block(self) -> None:
        """Record the size of the first block of text under the current section heading."""
        if self.sections and self.sections[-1]["first_block"] is None and self._block_words:
            self.sections[-1]["first_block"] = self._block_words
        self._block_words = 0

    def close(self) -> None:
        super().close()
        self._close_block()

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._in_jsonld:
            self._buffer.append(data)
        elif not self._skip_depth:
            self.words += len(data.split())
            self.text.append(data)
            if self._heading_level:
                self._buffer.append(data)
            else:
                self._block_words += len(data.split())


def parse_page(html: str) -> _PageParser:
    parser = _PageParser()
    parser.feed(html)
    parser.close()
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


def _allowed(robots_txt: str | None, agent: str, url: str) -> bool:
    if robots_txt is None or _looks_like_html(robots_txt):
        return True
    parser = RobotFileParser()
    parser.parse(robots_txt.splitlines())
    return parser.can_fetch(agent, url)


def _directives(page: _PageParser, headers: dict | None = None) -> set[str]:
    """Indexing directives from the robots meta tag and the X-Robots-Tag header."""
    combined = ",".join([page.meta.get("robots", ""), (headers or {}).get("x-robots-tag", "")])
    return {token.strip().lower() for token in combined.split(",") if token.strip()}


def check_quotable(page: _PageParser, headers: dict | None = None) -> dict:
    """Nothing tells crawlers to keep the page out of the index or out of snippets."""
    problems = sorted(_directives(page, headers) & {"noindex", "nosnippet", "none", "max-snippet:0"})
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


def check_links(page: _PageParser, url: str) -> dict:
    """The page gives a crawler links to the rest of the site. Most AI crawlers
    have no console to submit pages to, so links are how they find them."""
    host = urlparse(url).netloc.lower()
    internal = set()
    for href, _ in page.links:
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        target = urlparse(urljoin(url, href))
        if target.netloc.lower() == host and target.path.rstrip("/") != urlparse(url).path.rstrip("/"):
            internal.add(target.path + ("?" + target.query if target.query else ""))
    if len(internal) >= MIN_INTERNAL_LINKS:
        return _check(True, f"{len(internal)} links to other pages on the site.")
    return _check(False, f"{len(internal)} links to other pages on the site in the server's HTML "
                         f"(expected at least {MIN_INTERNAL_LINKS}).",
                  "Put plain <a href> links to related pages in the HTML the server sends. "
                  "A page with no links is a dead end for a crawler.")


def _is_sitemap(text: str | None) -> bool:
    return bool(text) and ("<urlset" in text or "<sitemapindex" in text)


def check_sitemap(robots_txt: str | None, sitemap_xml: str | None,
                  elsewhere: tuple[str, str | None] | None = None) -> dict:
    """A crawler can find the sitemap by itself: robots.txt declares it, or it is at /sitemap.xml.

    `elsewhere` is (url, body) for a sitemap the site keeps at another address.
    Submitting that to Google and Bing reaches those two. Other AI crawlers have
    nowhere to submit it, so if they can't find it, it doesn't exist for them.
    """
    declared = (bool(robots_txt) and not _looks_like_html(robots_txt)
                and "sitemap:" in robots_txt.lower())
    if declared:
        return _check(True, "Sitemap declared in robots.txt.")
    if _is_sitemap(sitemap_xml):
        return _check(True, "Sitemap found at /sitemap.xml.")
    fix = "Publish a sitemap and declare it in robots.txt with a 'Sitemap:' line."
    if elsewhere and _is_sitemap(elsewhere[1]):
        return _check(False, f"A sitemap exists at {elsewhere[0]}, but a crawler can't find it: "
                             "robots.txt doesn't declare it and it isn't at /sitemap.xml.",
                      f"Add 'Sitemap: {elsewhere[0]}' to robots.txt. Submitting it to Google and "
                      "Bing covers only those two.")
    if elsewhere:
        return _check(False, f"{elsewhere[0]} is not a sitemap, and none was found.", fix)
    return _check(False, "No sitemap found.", fix)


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
    incomplete = [q for q in _faq_questions(items, complete_only=False)
                  if q not in _faq_questions(items)]
    if incomplete:
        return _check(False, f"FAQPage data has {len(incomplete)} question(s) with no name or no answer text.",
                      "Give every Question a name and an acceptedAnswer with text.")
    if marked_up:
        return _check(True, "Structured data: " + ", ".join(marked_up) + ".")
    if len(questions) >= 2:
        return _check(True, f"{len(questions)} question headings, such as: {questions[0]!r}.")
    return _check(False, f"No FAQPage, QAPage or HowTo data, and {len(questions)} question headings.",
                  "Phrase section headings as the questions people ask and answer each directly "
                  "underneath, or add FAQPage structured data.")


def _faq_questions(items: list[dict], complete_only: bool = True) -> list[str]:
    """Question names from FAQPage data. With complete_only, just those that also have answer text."""
    names = []
    for item in items:
        if "FAQPage" not in _types(item):
            continue
        entities = item.get("mainEntity") or []
        for question in entities if isinstance(entities, list) else [entities]:
            if not isinstance(question, dict):
                continue
            answer = question.get("acceptedAnswer")
            answer = answer[0] if isinstance(answer, list) and answer else answer
            complete = bool(question.get("name")) and isinstance(answer, dict) and bool(answer.get("text"))
            if complete or not complete_only:
                names.append(str(question.get("name") or ""))
    return names


def check_direct_answers(page: _PageParser) -> dict:
    """Sections open with a short, direct answer that can be quoted on its own.

    Looks at the first block of text under each h2/h3. If the page has question
    headings, only those sections are judged. Passes when at least half open
    with a block of 8 to 80 words. Not applicable to a page with no sections.
    """
    sections = [s for s in page.sections if s["heading"]]
    asked = [s for s in sections if QUESTION.search(s["heading"])]
    judged = asked or sections
    if not judged:
        return _check(None, "No sections to judge.")
    low, high = ANSWER_WORDS
    direct = [s for s in judged if s["first_block"] is not None and low <= s["first_block"] <= high]
    kind = "question sections" if asked else "sections"
    detail = f"{len(direct)} of {len(judged)} {kind} open with an answer of {low} to {high} words."
    if 2 * len(direct) >= len(judged):
        return _check(True, detail)
    slow = next(s for s in judged if s not in direct)
    size = "no text" if slow["first_block"] is None else f"{slow['first_block']} words"
    return _check(False, detail + f" For example, {slow['heading']!r} opens with {size}.",
                  f"Start each section with an answer of {low} to {high} words, then add the detail. "
                  "Answer engines quote the passage right under the heading.")


def check_extractable_formats(page: _PageParser) -> dict:
    """The page has a list or a table, which answer engines lift as steps and comparisons."""
    found = []
    if page.list_items >= 3:
        found.append(f"{page.list_items} list items")
    if page.table_rows >= 2:
        found.append(f"{page.table_rows} table rows")
    if found:
        return _check(True, "Found " + " and ".join(found) + ".")
    return _check(False, "No list with 3 or more items, and no table.",
                  "Put steps in a numbered list and comparisons in a table.")


def check_evidence(page: _PageParser, url: str, is_product: bool) -> dict:
    """Claims are backed by figures and by links to sources. Not applicable to product pages."""
    if is_product:
        return _check(None, "Not applicable to product pages.")
    host = urlparse(url).netloc.lower().removeprefix("www.")
    links = [href for href, in_main in page.links if in_main or not page.has_main]
    external = {urlparse(href).netloc.lower().removeprefix("www.") for href in links
                if href.startswith(("http://", "https://"))} - {host, ""}
    figures = len(FIGURE.findall(" ".join(page.text)))
    missing = []
    if not external:
        missing.append("no links to outside sources")
    if figures < 3:
        missing.append(f"{figures} figures (expected at least 3)")
    where = " in the main content" if page.has_main else ""
    if missing:
        return _check(False, "; ".join(missing).capitalize() + where + ".",
                      "Support claims with specific numbers and link to the sources. Pages that "
                      "cite sources and give statistics are quoted more often in AI answers.")
    return _check(True, f"Links to {len(external)} outside source(s) and {figures} figures{where}.")


def check_markup_matches_page(page: _PageParser, items: list[dict]) -> dict:
    """What the structured data says is also in the visible text.

    Checks FAQ question names and product names. Not applicable when the page
    has neither.
    """
    claimed = [name for name in _faq_questions(items) if name]
    claimed += [str(p["name"]) for p in _products(items) if p.get("name")]
    if not claimed:
        return _check(None, "No FAQ or product data to compare.")
    visible = " ".join(" ".join(page.text).split()).lower()
    hidden = [name for name in claimed if " ".join(name.split()).lower() not in visible]
    if hidden:
        return _check(False, f"{len(hidden)} of {len(claimed)} names in the structured data are not "
                             f"in the visible text, such as {hidden[0]!r}.",
                      "Show on the page what the structured data says. Search engines ignore "
                      "structured data that doesn't match the visible content.")
    return _check(True, f"All {len(claimed)} FAQ and product names appear in the visible text.")


def check_metadata(page: _PageParser) -> dict:
    title, description = page.title.strip(), page.meta.get("description", "").strip()
    og_title = page.meta.get("og:title", "").strip()
    problems = []
    if not title:
        problems.append("no title")
    if not description:
        problems.append("no meta description")
    elif description.lower() == title.lower():
        problems.append("meta description only repeats the title")
    if not page.canonical:
        problems.append("no canonical link")
    if not og_title:
        problems.append("no og:title")
    if not page.lang.strip():
        problems.append("no html lang")
    if problems:
        return _check(False, "; ".join(problems).capitalize() + ".",
                      "Add the missing tags, and write a description that says what the page "
                      "covers. It is the summary shown in search results and link previews.")
    note = "" if og_title.lower() == title.lower() else f" Note: og:title ({og_title!r}) differs from the title."
    return _check(True, "Title, description, canonical, og:title and language present." + note)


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
    ("Access", "AI search and user agents can fetch the page", 10),
    ("Access", "Page can be indexed and quoted", 8),
    ("Access", "Content readable without JavaScript", 4),
    ("Access", "Links a crawler can follow", 4),
    ("Access", "A crawler can find the sitemap", 4),
    ("Answers", "Headings give the page a clear structure", 6),
    ("Answers", "Questions are asked and answered", 6),
    ("Answers", "Sections open with a direct answer", 8),
    ("Answers", "Lists or tables that can be lifted", 4),
    ("Answers", "Claims backed by figures and sources", 4),
    ("Answers", "Structured data matches the visible page", 4),
    ("Answers", "Page metadata", 3),
    ("Answers", "llms.txt", 2),
    ("Answers", "Articles are dated and attributed", 3),
    ("Identity", "Organization identity", 10),
    ("Catalog", "Products readable by agents", 15),
    ("Catalog", "Product detail for matching and comparison", 5),
]
WEIGHTS = {name: points for _, name, points in CHECKS}
CATEGORY = {name: category for category, name, _ in CHECKS}


def audit_content(url: str, html: str, robots_txt: str | None, llms_txt: str | None,
                  sitemap_xml: str | None, headers: dict | None = None,
                  expect: str | None = None,
                  sitemap_elsewhere: tuple[str, str | None] | None = None) -> dict:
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
        check_links(page, url),
        check_sitemap(robots_txt, sitemap_xml, sitemap_elsewhere),
        check_structure(page),
        check_questions(page, items),
        check_direct_answers(page),
        check_extractable_formats(page),
        check_evidence(page, url, _is_product_page(page, items, expect)),
        check_markup_matches_page(page, items),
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


def assistant_readiness(robots_txt: str | None, url: str, directives: set[str],
                        words_served: dict[str, int | None]) -> list[dict]:
    """For each assistant, whether this page can show up in its answers.

    `words_served` maps a search crawler's name to the words of text the site
    sent when the page was fetched under that name, or None if the fetch failed.

    - blocked: the assistant's search crawler may not crawl the page, the page
      says noindex, or the fetch failed. The page can't be in its answers.
    - limited: it can be indexed, but something holds it back.
    - unconfirmed: nothing blocks it, but the request made under its crawler's
      name got an empty page, and that crawler runs JavaScript, so this tool
      can't see what it sees.
    - ready:   nothing found in the way.
    """
    rows = []
    for assistant in ASSISTANTS:
        search = assistant["search"]
        blocked, limits, notes, unconfirmed = [], [], [], ""
        words = words_served.get(search)
        if not _allowed(robots_txt, search, url):
            blocked.append(f"robots.txt blocks {search}")
        if directives & {"noindex", "none"}:
            blocked.append("the page says noindex")
        if words is None:
            blocked.append(f"the page could not be fetched as {search}")
        elif words < MIN_WORDS_WITHOUT_JS and assistant.get("renders_javascript"):
            unconfirmed = (f"a request naming {search} was served only {words} words, but {search} runs "
                           "JavaScript and is often verified by address; confirm with the search "
                           "engine's own URL inspection tool")
        elif words < MIN_WORDS_WITHOUT_JS:
            limits.append(f"only {words} words are served to {search}")
        if directives & {"nosnippet", "max-snippet:0"}:
            limits.append("snippet restrictions stop it being quoted")
        user = assistant.get("user")
        if user and not _allowed(robots_txt, user, url):
            limits.append(f"robots.txt blocks {user}, used when a person asks about the page")
        grounding = assistant.get("grounding")
        if grounding and not _allowed(robots_txt, grounding, url):
            limits.append(f"robots.txt blocks {grounding}, so the Gemini app can't ground answers on it")
        training = assistant.get("training")
        if training and not _allowed(robots_txt, training, url):
            notes.append(f"{training} is blocked, which keeps the page out of training and not out of answers")
        status = "blocked" if blocked else "limited" if limits else "unconfirmed" if unconfirmed else "ready"
        reasons = (blocked + limits or ([unconfirmed] if unconfirmed else
                                        [f"{search} may crawl it and is served {words} words"]))
        rows.append({"assistant": assistant["name"], "status": status, "crawler": search,
                     "words_served": words, "reasons": reasons, "notes": notes})
    return rows


class _Site:
    """Fetches robots.txt, llms.txt and sitemap.xml once per site."""

    def __init__(self, user_agent: str | None = None) -> None:
        self.user_agent = user_agent
        self._cache: dict[str, tuple] = {}

    def files(self, root: str) -> tuple:
        if root not in self._cache:
            extra = {"user_agent": self.user_agent} if self.user_agent else {}
            self._cache[root] = tuple(fetch(urljoin(root, name), **extra)
                                      for name in ("robots.txt", "llms.txt", "sitemap.xml"))
        return self._cache[root]


def audit(url: str, expect: str | None = None, site: _Site | None = None,
          fetch_as: str | None = None, assistants: bool = False,
          sitemap_url: str | None = None) -> dict:
    """Fetch a page and audit it.

    `fetch_as` names an AI crawler to identify as. `assistants` adds a row per
    assistant, fetching the page once more under each one's search crawler.
    `sitemap_url` is the sitemap's address when it isn't at /sitemap.xml.
    """
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("Give a full URL, such as https://example.com")
    user_agent = crawler_user_agent(fetch_as) if fetch_as else None
    extra = {"user_agent": user_agent} if user_agent else {}
    response = fetch_response(url, **extra)
    if response is None:
        raise RuntimeError(f"Could not fetch {url}")
    html, headers = response
    site = site or _Site(user_agent)
    robots_txt, llms_txt, sitemap_xml = site.files(f"{parts.scheme}://{parts.netloc}/")
    elsewhere = (sitemap_url, fetch(sitemap_url, **extra)) if sitemap_url else None
    report = audit_content(url, html, robots_txt, llms_txt, sitemap_xml, headers, expect, elsewhere)
    report["fetched_as"] = fetch_as or "agent-readiness-check"
    if assistants:
        words_served = {}
        for assistant in ASSISTANTS:
            served = fetch_response(url, user_agent=crawler_user_agent(assistant["search"]))
            words_served[assistant["search"]] = parse_page(served[0]).words if served else None
        report["assistants"] = assistant_readiness(
            robots_txt, url, _directives(parse_page(html), headers), words_served)
    return report


def recommendations(report: dict) -> list[dict]:
    """Failed checks, most points first: what to fix next."""
    failed = [{"check": name, "points": WEIGHTS[name], "fix": result["fix"]}
              for name, result in report["checks"].items() if result["passed"] is False]
    return sorted(failed, key=lambda row: -row["points"])


def format_report(report: dict) -> str:
    as_crawler = report.get("fetched_as") not in (None, "agent-readiness-check")
    lines = [f"Agent readiness for {report['url']}: {report['score']}/100"
             + (f" (fetched as {report['fetched_as']})" if as_crawler else ""), ""]
    for category in dict.fromkeys(CATEGORY.values()):
        totals = report["categories"].get(category)
        lines.append(f"{category}: {totals['earned']}/{totals['possible']}" if totals
                     else f"{category}: not applicable")
        for name, result in report["checks"].items():
            if CATEGORY[name] != category:
                continue
            mark = {True: "PASS", False: "FAIL", None: " N/A"}[result["passed"]]
            lines.append(f"  [{mark}] {name} ({WEIGHTS[name]}): {result['detail']}")
    if report.get("assistants"):
        lines += ["", "By assistant:"]
        for row in report["assistants"]:
            lines.append(f"  [{row['status'].upper():>11}] {row['assistant']}: " + "; ".join(row["reasons"]) + ".")
            lines += [f"                Note: {note}." for note in row["notes"]]
    fixes = recommendations(report)
    if fixes:
        lines += ["", "Fix next:"]
        lines += [f"  {n}. (+{row['points']}) {row['fix']}" for n, row in enumerate(fixes[:3], start=1)]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-readiness audit", description=__doc__.splitlines()[0])
    parser.add_argument("urls", nargs="+", metavar="url")
    parser.add_argument("--json", action="store_true", help="print the reports as JSON")
    parser.add_argument("--expect", choices=["product"],
                        help="treat every URL as a product page, so missing product data fails")
    parser.add_argument("--as", dest="fetch_as", metavar="CRAWLER",
                        choices=[name for group in AI_AGENTS.values() for name in group],
                        help="identify as this AI crawler, to see what a site serves it "
                             "(for example OAI-SearchBot or PerplexityBot)")
    parser.add_argument("--assistants", action="store_true",
                        help="add a row per assistant (ChatGPT, Gemini, Claude and others), "
                             "fetching the page as each one's search crawler")
    parser.add_argument("--sitemap", metavar="URL",
                        help="the sitemap's address, when it isn't at /sitemap.xml")
    parser.add_argument("--min-score", type=int, default=0,
                        help="exit with status 1 if any page scores below this")
    args = parser.parse_args(argv)

    site = _Site(crawler_user_agent(args.fetch_as) if args.fetch_as else None)
    reports, status = [], 0
    for url in args.urls:
        try:
            reports.append(audit(url, args.expect, site, args.fetch_as, args.assistants, args.sitemap))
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
