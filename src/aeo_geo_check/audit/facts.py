"""Whether a site states the facts buyers ask about, where crawlers can read them.

When a brand's own site is silent on its pricing model, free trial, integrations,
supported file formats or security, assistants answer from third-party pages, and
often disagree. This reads the pages captured by a site audit, finds sentences that
state each fact, and notes whether crawlers can reach those pages and are served
them in full. Given a visibility run, it also shows what the assistants said about
each fact and which sites they cited for it.

Facts are matched by pattern, sentence by sentence, so a menu item that only says
"Pricing" doesn't count. A match says the subject is covered, not that the
statement is right or current: a person reads the excerpts.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path

DEFAULT_FACTS = [
    {"name": "Pricing model",
     "patterns": [r"[$€£₹]\s?\d[\d,.]*\s*(?:/\s*(?:mo|month|yr|year|user|seat)|per\b|a (?:month|year|user|seat)"
                  r"|(?:USD )?(?:monthly|annually))",
                  r"\b(?:pric|cost|billed|plan|subscription)\w*\b.{0,80}\bper (?:user|seat|licen[cs]e)\b",
                  r"\b(?:pricing|prices?|plans?) (?:starts?|begins?) (?:at|from)\b",
                  r"\bcontact (?:us|sales|our team) for (?:pricing|a quote)\b",
                  r"\bpricing (?:is )?(?:based on|depends on)\b"]},
    {"name": "Free trial",
     "patterns": [r"\bfree trial\b", r"\btry (?:it )?(?:for )?free\b", r"\bfree (?:plan|tier|version)\b",
                  r"\bfreemium\b", r"\bno free trial\b"]},
    {"name": "Integrations",
     "patterns": [r"\bintegrat(?:es|ion|ions) (?:with|for)\b", r"\bconnects? (?:to|with)\b",
                  r"\b(?:native|built-in|two-way) (?:integration|sync)\b"]},
    {"name": "Supported file formats",
     "patterns": [r"\b(?:supported )?file (?:formats?|types?)\b", r"\bsupported formats?\b",
                  r"\b(?:PDF|DOCX?|PPTX?|XLSX?|MP4)\b(?:,| and| or).{0,40}\b(?:PDF|DOCX?|PPTX?|XLSX?|MP4|CSV|PNG)\b"]},
    {"name": "Security and compliance",
     "patterns": [r"\bSOC ?2\b", r"\bISO ?27001\b", r"\bGDPR\b", r"\bHIPAA\b",
                  r"\bencrypt(?:ed|ion)\b", r"\b(?:SSO|SAML|single sign-on)\b"]},
]
INLINE_TAGS = re.compile(r"(?i)</?(?:a|abbr|b|code|em|i|mark|small|span|strong|sub|sup|u)\b[^>]*>")
# Blog posts and customer stories discuss prices and results in general, not the brand's own terms.
OTHER_PEOPLES_WORDS = {"article", "customer_story"}
MIN_WORDS = 6       # a sentence shorter than this is a menu item or a label
EXCERPTS = 3         # per fact: pages on the site, answers from the assistants


def validate_facts(facts):
    if not isinstance(facts, list) or not facts:
        raise ValueError("facts must be a non-empty list")
    out = []
    for fact in facts:
        if not fact.get("name") or not fact.get("patterns"):
            raise ValueError("every fact needs a name and a list of patterns")
        out.append({"name": fact["name"], "patterns": [re.compile(p, re.I) for p in fact["patterns"]]})
    return out


def sentences(text):
    for part in re.split(r"(?<=[.!?])\s+|\n+", text):
        part = " ".join(part.split())
        if len(part.split()) >= MIN_WORDS:
            yield part


def stating(text, fact):
    for sentence in sentences(text):
        if any(p.search(sentence) for p in fact["patterns"]):
            return sentence[:300]
    return None


def page_texts(report, audit_dir):
    """Visible text of every assessed page, from the audit's snapshots."""
    from aeo_geo_check.audit import core as ar

    for page in report["pages"]:
        snapshot = (page.get("fetch") or {}).get("snapshot")
        if page.get("state") != "assessed" or not snapshot or page.get("page_type") in OTHER_PEOPLES_WORDS:
            continue
        path = Path(audit_dir) / snapshot
        if path.is_file():
            # Drop inline tags first, so "costs <b>$10</b> per user" stays one sentence.
            parsed = ar.parse_page(re.sub(INLINE_TAGS, "", path.read_text()))
            # Keep block boundaries: each text node becomes its own line.
            yield page, "\n".join(t.strip() for t in parsed.text if t.strip())


def crawler_access(page, report):
    """Whether a crawler following links reaches the page, and is served it in full."""
    reach = report.get("reachability") or {}
    missing = {u for row in (reach.get("sites") or {}).values() for u in row.get("audited_pages_not_reached", [])}
    reached = None if not reach else page["url"] not in missing
    parity = (page.get("checks", {}).get("Crawlers are served the same page") or {}).get("state")
    return reached, parity


def site_side(report, audit_dir, facts):
    found = {fact["name"]: [] for fact in facts}
    for page, text in page_texts(report, audit_dir):
        for fact in facts:
            excerpt = stating(text, fact)
            if excerpt:
                reached, parity = crawler_access(page, report)
                found[fact["name"]].append({"url": page.get("final_url") or page["url"], "excerpt": excerpt,
                                            "reached_by_links": reached, "crawlers_served": parity})
    rows = []
    for fact in facts:
        pages = found[fact["name"]]
        readable = [p for p in pages if p["reached_by_links"] is not False and p["crawlers_served"] != "fail"]
        state = ("stated" if readable else "hidden from crawlers" if pages else "not stated")
        rows.append({"fact": fact["name"], "state": state, "pages": len(pages),
                     "pages_crawlers_can_read": len(readable), "examples": (readable or pages)[:EXCERPTS]})
    return rows


def assistant_side(results, facts):
    """What the answers say about each fact, in paragraphs that name the brand."""
    from aeo_geo_check.visibility.metrics import domain
    from aeo_geo_check.visibility.tracker import first_mention

    config = results["config"]
    brand = config["brand"]
    roots = {d.lower().removeprefix("www.") for d in brand.get("domains", [])}
    out = {fact["name"]: [] for fact in facts}
    for response in results["responses"]:
        if response["error"]:
            continue
        prompt = next((p["text"] for p in config["prompts"] if p["id"] == response["prompt_id"]), "")
        hosts = sorted({domain(s) for s in response["sources"]} - {""})
        own = [h for h in hosts if any(h == r or h.endswith("." + r) for r in roots)]
        for paragraph in response["text"].split("\n"):
            if first_mention(paragraph, brand) is None and first_mention(prompt, brand) is None:
                continue
            for fact in facts:
                excerpt = stating(paragraph, fact)
                if excerpt and len(out[fact["name"]]) < 50:
                    out[fact["name"]].append({"engine": response["engine"], "prompt_id": response["prompt_id"],
                                              "excerpt": excerpt, "cited_brand_site": bool(own),
                                              "cited": hosts[:6]})
    return out


def run(report, audit_dir, facts, results=None):
    rows = site_side(report, audit_dir, facts)
    said = assistant_side(results, facts) if results else None
    for row in rows:
        if said is not None:
            answers = said[row["fact"]]
            row["assistant_answers"] = len(answers)
            row["assistant_answers_citing_brand_site"] = sum(a["cited_brand_site"] for a in answers)
            row["assistant_examples"] = answers[:EXCERPTS]
    return {"facts": rows, "audit_created": report.get("created_at"),
            "visibility_created": results.get("created") if results else None,
            "note": "Matched by pattern, sentence by sentence. A match says the subject is covered, not that the "
                    "statement is right or current."}


def write_html(summary, path):
    esc = html.escape
    labels = {"stated": "Stated where crawlers can read it", "hidden from crawlers":
              "Stated only on pages crawlers can't reach or are served less of", "not stated": "Not stated on the audited pages"}
    blocks = []
    for row in summary["facts"]:
        site = "".join(f"<li><a href='{esc(e['url'])}'>{esc(e['url'])}</a>: “{esc(e['excerpt'])}”</li>"
                       for e in row["examples"]) or "<li>No audited page states it.</li>"
        said = ""
        if "assistant_answers" in row:
            items = "".join(
                f"<li>{esc(e['engine'])}, Q{e['prompt_id']}: “{esc(e['excerpt'])}” <small>cited "
                f"{esc(', '.join(e['cited']) or 'nothing')}</small></li>" for e in row["assistant_examples"])
            said = (f"<p>Assistants: {row['assistant_answers']} passages about it, "
                    f"{row['assistant_answers_citing_brand_site']} in answers citing the brand's own site.</p>"
                    f"<ul>{items}</ul>")
        blocks.append(f"<section><h2>{esc(row['fact'])}: {esc(labels[row['state']])}</h2>"
                      f"<p>{row['pages']} audited pages state it; {row['pages_crawlers_can_read']} of them "
                      f"crawlers can reach and are served in full.</p><ul>{site}</ul>{said}</section>")
    Path(path).write_text(
        "<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
        "initial-scale=1'><title>Brand facts</title><style>body{font:16px/1.6 system-ui;max-width:1000px;"
        "margin:30px auto;padding:24px;background:#f5f7fb;color:#17243c}section{background:white;padding:16px;"
        "margin:12px 0;border-radius:8px}a,li{overflow-wrap:anywhere}</style><h1>Brand facts</h1>"
        f"<p>{esc(summary['note'])}</p>{''.join(blocks)}</html>", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="aeo-geo facts", description=__doc__.splitlines()[0])
    parser.add_argument("--audit", required=True, help="report.json from aeo-geo site")
    parser.add_argument("--facts", help="JSON list of {name, patterns}; defaults to pricing, free trial, "
                                        "integrations, file formats and security")
    parser.add_argument("--results", help="results.json from a visibility run, to show what assistants said")
    parser.add_argument("--output", help="folder for facts.json and facts.html; defaults to the audit's folder")
    args = parser.parse_args(argv)
    try:
        audit = Path(args.audit)
        report = json.loads(audit.read_text(encoding="utf-8"))
        facts = validate_facts(json.loads(Path(args.facts).read_text(encoding="utf-8")) if args.facts else DEFAULT_FACTS)
        results = json.loads(Path(args.results).read_text(encoding="utf-8")) if args.results else None
    except (OSError, json.JSONDecodeError, ValueError, re.error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    summary = run(report, audit.parent, facts, results)
    output = Path(args.output or audit.parent)
    output.mkdir(parents=True, exist_ok=True)
    from aeo_geo_check.audit.snapshots import dump
    dump(output / "facts.json", summary)
    write_html(summary, output / "facts.html")
    for row in summary["facts"]:
        extra = f"; assistants: {row['assistant_answers']} passages" if "assistant_answers" in row else ""
        print(f"{row['fact']}: {row['state']} ({row['pages']} pages{extra})")
    print(f"Report: {output / 'facts.html'}")
    return 0
