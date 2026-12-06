"""Error pages served with HTTP 200, often called soft 404s.

A site that answers a missing address with an error page and status 200 tells
crawlers the page exists. They may index the error page, spend their crawl on it,
or skip a sitemap that is really an error page. The audit asks each site for an
address that cannot exist, and checks every audited page and sitemap address for
an error page behind a success status.

Recognising an error page is a heuristic: the title, the main heading or a short
page says the page was not found, or the page matches what the site serves for
the made-up address. A single-page app that serves the same shell for every
address, with no error text, cannot be told apart from outside, and stays unknown.
"""

from __future__ import annotations

import re

from aeo_geo_check.audit import core as ar
from aeo_geo_check.audit.snapshots import normalize

PROBE_PATH = "/aeo-geo-check-missing-page-probe"
ERROR_TITLE = re.compile(
    r"(?i)^\s*(?:error\s*)?(?:404|410)\b|^\s*(?:page not found|not found|oops\b|sorry,? (?:that|this|the) page"
    r"|the page you|(?:this|that) page (?:does not|doesn't|cannot|can't|no longer)"
    r"|page (?:unavailable|does not exist|doesn't exist|no longer exists))"
)
ERROR_TEXT = re.compile(
    r"(?i)\b(?:404|page not found|(?:could ?n[o']t|cannot|can't|can not) be found|does ?n[o']t exist"
    r"|does not exist|no longer (?:exists|available)|page you (?:are|were) looking for)\b"
)
SHORT_PAGE = 150   # words: a page this short that says "not found" is an error page
SIMILAR = 0.9      # share of vocabulary shared with the made-up address's page


def vocabulary(page):
    return {w.lower() for w in " ".join(page.text).split()}


def similarity(a, b):
    return len(a & b) / len(a | b) if a | b else 1.0


def says_error(page):
    """Why the page reads as an error page, or None."""
    title = page.title.strip()
    if ERROR_TITLE.search(title):
        return f"its title is {title[:80]!r}"
    heading = next((text for level, text in page.headings if level == 1), "")
    if ERROR_TITLE.search(heading) or ERROR_TEXT.search(heading):
        return f"its main heading is {heading[:80]!r}"
    if page.words < SHORT_PAGE and ERROR_TEXT.search(" ".join(page.text)):
        return f"it has {page.words} words and says the page was not found"
    return None


def probe(fetcher, root, allowed):
    """Ask for an address that cannot exist. Returns what was found and the parsed page, if any."""
    url = root + PROBE_PATH
    if allowed is not True:
        return {"url": url, "state": "not fetched",
                "detail": "robots.txt is unreadable" if allowed is None else "robots.txt disallows it"}, None
    result = fetcher.fetch(url)
    if result.error_type:
        return {"url": url, "state": "unknown", "detail": result.error_type}, None
    if result.status_code != 200:
        return {"url": url, "state": "pass", "status": result.status_code,
                "detail": f"A made-up address returns HTTP {result.status_code}."}, None
    page = ar.parse_page(result.body)
    final = normalize(result.final_url or url)
    redirected = final != normalize(url)
    detail = (f"A made-up address redirects to {final}, which returns HTTP 200." if redirected
              else "A made-up address returns HTTP 200" + (f": {says_error(page)}." if says_error(page) else
                                                           ", with no error text the audit recognises."))
    info = {"url": url, "state": "fail", "status": 200, "final_url": final, "redirected": redirected,
            "title": page.title.strip()[:120], "detail": detail, "snapshot": result.snapshot}
    # Pages are compared with it only when it reads as an error page and was not redirected
    # elsewhere; otherwise a site's home page or app shell would match it.
    return info, (page if not redirected and says_error(page) else None)


def page_error(page, probe_page):
    """Why an HTTP 200 page is an error page, or None."""
    reason = says_error(page)
    if reason:
        return reason
    if probe_page is not None and similarity(vocabulary(page), vocabulary(probe_page)) >= SIMILAR:
        return "it matches the page the site serves for a made-up address"
    return None


def fixes(discovery, pages):
    """Site-level fixes for error pages served with HTTP 200."""
    rows = []
    for root, found in discovery.items():
        error_pages = [p for p in pages if p["state"] == "error_page" and p["url"].startswith(root)]
        if error_pages:
            rows.append(_row(root, "Pages that show an error with HTTP 200", len(error_pages), "high",
                             "These addresses were linked from the site or listed in its sitemap, but show an error "
                             "page with status 200. Crawlers treat them as real pages. Fix or remove the links, and "
                             "return 404 or 410 for pages that are gone.",
                             [p["url"] for p in error_pages]))
        maps = found.get("sitemap_error_pages") or []
        if maps:
            rows.append(_row(root, "Sitemap address returns a web page", len(maps), "high",
                             "The sitemap address returns an HTML page with HTTP 200 instead of a sitemap, so "
                             "crawlers that read it find no pages. Publish a sitemap there, or return 404 and list "
                             "the real sitemap in robots.txt.", maps))
        check = found.get("missing_page_probe") or {}
        if check.get("state") == "fail":
            rows.append(_row(root, "Missing addresses return HTTP 200", 1, "advice",
                             check["detail"] + " Return 404 for addresses that don't exist, so crawlers drop "
                             "dead links instead of indexing an error page.", [check["url"]]))
    return rows


def _row(root, check, affected, severity, fix, urls):
    return {"site": root, "page_type": "site", "check": check, "affected_pages": affected,
            "severity": severity, "basis": "observed_response", "fix": fix,
            "owner": "help portal/content" if "help" in root else "website CMS/content", "urls": urls}
