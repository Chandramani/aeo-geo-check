"""Whether assistants find the page that answers a question.

A visibility prompt can name the page that should answer it, with "expect": one
URL or a list. For each answer to such a prompt this records what was cited: that
exact page, another page on the brand's sites, the brand's site without a page
address (Gemini gives only the site), the brand named without a citation, or none
of these. The share of answers citing the expected page is a direct measure of a
help article or product page being found, and of a fix starting to work.

`aeo-geo draft-questions` drafts one prompt per help article from a site audit,
with the article as the expected page, for a person to edit before running.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

OUTCOMES = {
    "expected": "Expected page cited",
    "other_page": "Another brand page cited",
    "site_only": "Brand site cited, page not given",
    "named": "Brand named, no brand page cited",
    "missed": "Not found",
}


def page_key(url):
    """Host and path, without www, query, fragment or trailing slash."""
    parts = urlsplit(url or "")
    return parts.netloc.lower().removeprefix("www.") + (parts.path.rstrip("/") or "")


def expected_urls(value):
    """Validate a prompt's "expect" value: one URL or a list of them."""
    urls = [value] if isinstance(value, str) else value
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        raise ValueError("expect must be a URL or a list of URLs")
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"expect needs full http(s) addresses, not {url!r}")
    return urls


def assess(results):
    """Outcome of every answer to a prompt that names its expected page, or None if none do."""
    from aeo_geo_check.visibility.metrics import domain
    from aeo_geo_check.visibility.tracker import first_mention

    config = results["config"]
    prompts = [p for p in config["prompts"] if p.get("expect")]
    if not prompts:
        return None
    brand = config["brand"]
    roots = {d.lower().removeprefix("www.") for d in brand.get("domains", [])}

    def owned(host):
        return any(host == root or host.endswith("." + root) for root in roots)

    engines = [e["label"] for e in config["engines"]]
    rows = []
    for prompt in prompts:
        targets = {page_key(u) for u in prompt["expect"]}
        for response in results["responses"]:
            if response["prompt_id"] != prompt["id"] or response["error"]:
                continue
            pages, sites = set(), set()
            for source in response["sources"]:
                host = domain(source)
                if not owned(host):
                    continue
                key = page_key(source.get("url"))
                if key.startswith(host) and key != host:
                    pages.add(key)
                else:
                    sites.add(host)      # a redirect link or a bare site: the page isn't known
            if pages & targets:
                outcome = "expected"
            elif pages:
                outcome = "other_page"
            elif sites:
                outcome = "site_only"
            elif first_mention(response["text"], brand) is not None:
                outcome = "named"
            else:
                outcome = "missed"
            rows.append({"prompt_id": prompt["id"], "text": prompt["text"], "expect": prompt["expect"],
                         "engine": response["engine"], "run": response.get("run", 1), "outcome": outcome,
                         "brand_pages_cited": sorted(pages), "brand_sites_cited": sorted(sites)})
    by_engine = {}
    for label in engines:
        mine = [r for r in rows if r["engine"] == label]
        by_engine[label] = {"answers": len(mine), "expected": sum(r["outcome"] == "expected" for r in mine)}
    found = sum(r["outcome"] == "expected" for r in rows)
    return {
        "questions": len(prompts),
        "answers": len(rows),
        "expected_cited": found,
        "rate": found / len(rows) if rows else None,
        "outcomes": {key: sum(r["outcome"] == key for r in rows) for key in OUTCOMES},
        "by_engine": by_engine,
        "rows": rows,
        "note": "Gemini cites through redirect links that name only the site, so its answers can show "
                "'Brand site cited, page not given' where the expected page may have been used.",
    }


def html_section(found):
    if not found:
        return ""
    esc = html.escape

    def percent(n, d):
        return f"{n / d:.0%}" if d else "n/a"

    engines = "".join(
        f"<li>{esc(label)}: {row['expected']} of {row['answers']} ({percent(row['expected'], row['answers'])})</li>"
        for label, row in found["by_engine"].items())
    by_prompt = {}
    for row in found["rows"]:
        by_prompt.setdefault((row["prompt_id"], row["text"], tuple(row["expect"])), {})[row["engine"]] = row
    labels = list(found["by_engine"])
    lines = "".join(
        f"<tr><td>Q{pid}. {esc(text)}<br><small>{'<br>'.join(esc(u) for u in expect)}</small></td>"
        + "".join(f"<td>{esc(OUTCOMES[cells[e]['outcome']]) if e in cells else ''}</td>" for e in labels) + "</tr>"
        for (pid, text, expect), cells in by_prompt.items())
    return (
        '<section style="margin:24px 0;padding:18px;border:1px solid #ddd;border-radius:8px">'
        f"<h2>Was the expected page found?</h2><p>{found['questions']} questions name the page that should "
        f"answer them. The expected page was cited in <strong>{found['expected_cited']} of {found['answers']}"
        f"</strong> answers ({percent(found['expected_cited'], found['answers'])}).</p><ul>{engines}</ul>"
        "<table style='border-collapse:collapse;width:100%'><tr><th style='text-align:left'>Question and expected page</th>"
        + "".join(f"<th style='text-align:left'>{esc(e)}</th>" for e in labels) + f"</tr>{lines}</table>"
        f"<p><small>{esc(found['note'])}</small></p></section>"
    )


# ------------------------------------------------------------------ drafting questions

def topic_of(title, brand):
    """The article's subject, without the brand name or site name around it."""
    words = re.escape(brand)
    text = re.sub(rf"(?i)^\s*{words}\s*[-–—:|]\s*|\s*[-–—:|]\s*{words}\b.*$", "", title).strip()
    return re.sub(r"\s*[|–—]\s*[^|–—]*(help|support|knowledge base|docs?)\s*$", "", text, flags=re.I).strip()


ACTION = re.compile(r"(?i)(?:adding|assigning|building|configuring|connecting|creating|deleting|editing|enabling|"
                    r"importing|managing|publishing|scheduling|setting up|sharing|updating|uploading|using)\b")
SKIP_TITLES = re.compile(r"(?i)\b(release notes?|changelog|what's new|product updates?)\b")


def draft_question(title, brand):
    """A first draft of the question the page answers, or None for pages nobody asks about."""
    topic = topic_of(title, brand)
    if not topic or SKIP_TITLES.search(topic):
        return None
    first = topic.split()[0]
    # Lower-case the first word only when it is an ordinary capitalised word, not "AI" or "HubSpot".
    lower = topic[:1].lower() + topic[1:] if first[1:].islower() and first.isalpha() else topic
    if re.match(r"(?i)how to ", topic):
        return f"How do I {lower[7:]} in {brand}?"
    match = re.match(r"(?i)(.+?)\s+integrations?$", topic)
    if match:
        return f"How do I set up the {match.group(1)} integration in {brand}?"
    match = re.match(r"(?i)how (.+?) works?$", topic)
    if match:
        return f"How does {match.group(1)} work in {brand}?"
    if ACTION.match(topic):
        return f"What are the steps for {lower} in {brand}?"
    match = re.match(r"(?i)(?:an )?(?:introduction|intro|overview|guide) (?:to|of) (.+)$|(.+?) overview$", topic)
    if match:
        subject = (match.group(1) or match.group(2)).strip(" -–—:|")
        return f"What can I do with {subject} in {brand}?"
    if topic.endswith("?"):
        return topic if re.search(re.escape(brand), topic, re.I) else topic[:-1] + f" in {brand}?"
    return f"How does {topic} work in {brand}?"


def draft(report, audit_dir, brand, types=("help_article",), limit=50):
    """One question per audited page of the given types, with that page expected."""
    from aeo_geo_check.audit import core as ar

    prompts = []
    for page in report["pages"]:
        if page.get("state") != "assessed" or page.get("page_type") not in types:
            continue
        title = (page.get("title") or "").strip()
        if not title:
            continue
        context = ""
        snapshot = (page.get("fetch") or {}).get("snapshot")
        if snapshot and (Path(audit_dir) / snapshot).is_file():
            text = " ".join(" ".join(ar.parse_page((Path(audit_dir) / snapshot).read_text()).text).split())
            context = " ".join(text.split()[:40])
        question = draft_question(title, brand)
        if not question:
            continue
        prompts.append({"text": question, "dimension": "documentation",
                        "expect": [page.get("final_url") or page["url"]], "drafted_from": title,
                        "context": context})
        if len(prompts) >= limit:
            break
    return prompts


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="aeo-geo draft-questions",
        description="Draft one visibility prompt per help article in a site audit, with the article as the "
                    "expected page. Edit each into the words a user would type before running.")
    parser.add_argument("--audit", required=True, help="report.json from aeo-geo site")
    parser.add_argument("--brand", required=True, help="the product name to put in each question")
    parser.add_argument("--types", default="help_article", help="page types to draft from, comma-separated")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--out", default="-", help="file for the prompts as JSON; - prints them")
    args = parser.parse_args(argv)
    path = Path(args.audit)
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    prompts = draft(report, path.parent, args.brand, tuple(args.types.split(",")), args.limit)
    text = json.dumps({"prompts": prompts, "note": "Drafted from page titles. Edit each question into the words "
                       "a user would type, delete the ones nobody would ask, then add them to the prompts in "
                       "your visibility config."}, indent=2, ensure_ascii=False)
    if args.out == "-":
        print(text)
    else:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"{len(prompts)} questions drafted: {args.out}")
    return 0
