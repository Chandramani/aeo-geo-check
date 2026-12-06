"""Whether the pages assistants cite most mention the brand.

Assistants answer "best tools for X" questions from a few list articles and
comparison pages. A page cited in dozens of answers that never mentions the brand
is a specific target for outreach or for content of your own. This takes the pages
cited in a visibility run's answers, fetches the most cited ones, and checks
whether each names the brand and which tracked competitors it names.

The pages are fetched now, after the answers were given, so a page may have
changed since. A page that needs JavaScript to show its text, or refuses the
request, is marked unknown rather than "doesn't mention". Gemini cites through
redirect links that name only the site, so its citations count towards sites,
not pages.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

USER_AGENT = "aeo-geo-check/1.0 cited-pages"
TRACKING = {"gclid", "fbclid", "msclkid", "ref", "ref_src", "source", "srsltid"}
MIN_WORDS = 150     # fewer words than this and the page probably needs JavaScript


def page_url(url):
    """A cited address without tracking parameters, fragment, trailing slash or www; None for a bare site."""
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.netloc or not parts.path.strip("/"):
        return None
    host = parts.netloc.lower().removeprefix("www.")
    # Keep the query (youtube.com/watch?v=... names the page) but drop tracking parameters.
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query)
                             if not k.lower().startswith("utm_") and k.lower() not in TRACKING))
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), query, ""))


def tally(results, include_branded=False):
    """Pages cited, with the answers citing each, leaving out the brand's own sites."""
    from aeo_geo_check.visibility.metrics import domain
    from aeo_geo_check.visibility.tracker import first_mention

    config = results["config"]
    brand = config["brand"]
    roots = {d.lower().removeprefix("www.") for d in brand.get("domains", [])}
    branded = {p["id"] for p in config["prompts"] if first_mention(p["text"], brand) is not None}
    pages, engines, named, sites_only = Counter(), {}, Counter(), Counter()
    answers = 0
    for response in results["responses"]:
        if response["error"] or (response["prompt_id"] in branded and not include_branded):
            continue
        answers += 1
        mentioned = first_mention(response["text"], brand) is not None
        seen = set()
        for source in response["sources"]:
            host = domain(source)
            if not host or any(host == r or host.endswith("." + r) for r in roots):
                continue
            url = page_url(source.get("url"))
            if url is None or urlsplit(url).hostname != host:
                sites_only[host] += 1      # a redirect link or bare site: the page isn't known
                continue
            if url in seen:
                continue
            seen.add(url)
            pages[url] += 1
            engines.setdefault(url, Counter())[response["engine"]] += 1
            named[url] += mentioned
    return {"answers": answers, "pages": pages, "engines": engines, "answers_naming_brand": named,
            "site_only_citations": sites_only}


def fetch(url, timeout=15):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(3_000_000).decode(response.headers.get_content_charset() or "utf-8", "replace")
            return {"status": response.status, "final_url": response.geturl(), "body": body,
                    "content_type": response.headers.get("content-type", "")}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "final_url": url, "body": ""}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        return {"status": None, "final_url": url, "body": "", "error": type(error).__name__}


def allowed_by_robots(url, get, cache):
    from aeo_geo_check.audit.snapshots import robots_allow

    root = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    if root not in cache:
        got = get(root + "/robots.txt")
        cache[root] = got["body"] if got.get("status") == 200 and not got["body"].lstrip().startswith("<") else ""
    return robots_allow(cache[root], url, USER_AGENT)


def check(url, config, get):
    from aeo_geo_check.audit import core as ar
    from aeo_geo_check.visibility.tracker import first_mention

    got = get(url)
    if got.get("status") != 200:
        return {"state": "unknown", "detail": got.get("error") or f"HTTP {got.get('status')}"}
    kind = got.get("content_type", "text/html")
    if "html" not in kind.lower():
        return {"state": "unknown", "detail": f"not a web page ({kind.split(';')[0] or 'unknown type'}); not read"}
    page = ar.parse_page(got["body"])
    text = page.title + "\n" + " ".join(page.text)
    if page.words < MIN_WORDS:
        return {"state": "unknown", "detail": f"only {page.words} words without JavaScript",
                "title": page.title.strip()[:160]}
    brand = config["brand"]
    return {"state": "mentions" if first_mention(text, brand) is not None else "doesn't mention",
            "title": page.title.strip()[:160], "words": page.words, "final_url": got["final_url"],
            "competitors_named": [c["name"] for c in config.get("competitors", [])
                                  if first_mention(text, c) is not None]}


def run(results, top=20, include_branded=False, get=fetch, delay=1.0, log=print):
    counts = tally(results, include_branded)
    robots, rows = {}, []
    for n, (url, cited) in enumerate(counts["pages"].most_common(top)):
        if n and delay:
            time.sleep(delay)
        if not allowed_by_robots(url, get, robots):
            found = {"state": "unknown", "detail": "robots.txt disallows fetching it"}
        else:
            found = check(url, results["config"], get)
        rows.append({"url": url, "domain": urlsplit(url).hostname, "answers_citing": cited,
                     "answers_citing_that_name_brand": counts["answers_naming_brand"][url],
                     "by_engine": dict(counts["engines"][url])} | found)
        log(f"{found['state']}: {url} (cited in {cited})")
    return {"brand": results["config"]["brand"]["name"], "answers": counts["answers"],
            "branded_prompts_included": include_branded, "pages": rows,
            "sites_cited_without_a_page": dict(counts["site_only_citations"].most_common(15)),
            "note": "Pages were fetched after the answers were given and may have changed. Unknown means the page "
                    "couldn't be read without JavaScript, refused the request, or robots.txt disallows it."}


def write(summary, output):
    from aeo_geo_check.audit.snapshots import dump

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    dump(output / "cited-pages.json", summary)
    with open(output / "cited-pages.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["url", "answers citing", "of those naming the brand", "state", "title", "competitors named"])
        for row in summary["pages"]:
            writer.writerow([row["url"], row["answers_citing"], row["answers_citing_that_name_brand"], row["state"],
                             row.get("title", ""), "; ".join(row.get("competitors_named", []))])
    esc = html.escape
    brand = summary["brand"]
    lines = "".join(
        f"<tr class='{'miss' if r['state'] == 'doesn' + chr(39) + 't mention' else ''}'><td><a href='{esc(r['url'])}'>"
        f"{esc(r.get('title') or r['url'])}</a><br><small>{esc(r['domain'])}</small></td><td>{r['answers_citing']}</td>"
        f"<td>{r['answers_citing_that_name_brand']}</td><td>{esc(r['state'])}"
        f"{'<br><small>' + esc(r['detail']) + '</small>' if r.get('detail') else ''}</td>"
        f"<td>{esc(', '.join(r.get('competitors_named', [])))}</td></tr>" for r in summary["pages"])
    missing = [r for r in summary["pages"] if r["state"] == "doesn't mention"]
    (output / "cited-pages.html").write_text(
        "<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
        "initial-scale=1'><title>Cited pages</title><style>body{font:16px/1.5 system-ui;max-width:1100px;margin:30px "
        "auto;padding:24px;background:#f5f7fb;color:#17243c}table{border-collapse:collapse;background:white;width:100%}"
        "td,th{border-bottom:1px solid #dde3ee;padding:8px;text-align:left;vertical-align:top}tr.miss td:first-child"
        "{border-left:4px solid #d14}a{overflow-wrap:anywhere}</style>"
        f"<h1>Pages the assistants cite, and whether they mention {esc(brand)}</h1>"
        f"<p>The {len(summary['pages'])} pages cited most often across {summary['answers']} answers"
        f"{'' if summary['branded_prompts_included'] else ' to questions that do not name the brand'}. "
        f"{len(missing)} of them don't mention {esc(brand)}: each is a page to get onto, or to answer with a page "
        f"of your own.</p><table><tr><th>Page</th><th>Answers citing it</th><th>Of those, naming {esc(brand)}</th>"
        f"<th>Mentions {esc(brand)}?</th><th>Competitors it names</th></tr>{lines}</table>"
        f"<p><small>{esc(summary['note'])}</small></p></html>", encoding="utf-8")
    return output / "cited-pages.html"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="aeo-geo cited-pages", description=__doc__.splitlines()[0])
    parser.add_argument("--results", required=True, help="results.json from a visibility run")
    parser.add_argument("--top", type=int, default=20, help="how many of the most cited pages to fetch")
    parser.add_argument("--include-branded", action="store_true",
                        help="count answers to prompts that name the brand too")
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between fetches")
    parser.add_argument("--output", help="folder for the report; defaults to the run's folder")
    args = parser.parse_args(argv)
    try:
        path = Path(args.results)
        results = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    if not 1 <= args.top <= 100:
        print("Error: --top must be 1 to 100", file=sys.stderr)
        return 2
    summary = run(results, args.top, args.include_branded, delay=args.delay)
    print(f"Report: {write(summary, args.output or path.parent)}")
    return 0
