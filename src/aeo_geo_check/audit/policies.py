"""Page-type applicability and evidence labels, without claiming ranking guarantees."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from aeo_geo_check.audit import core as ar
from aeo_geo_check.audit.snapshots import robots_allow

POLICY_VERSION = 3  # 2: adds the crawler parity check; 3: error pages served with HTTP 200


def page_type(url, page, role, rules=()):
    for rule in rules:
        if re.search(rule["pattern"], url):
            return rule["type"]
    path = urlsplit(url).path.lower().rstrip("/")
    types = set().union(
        *(ar._types(item) for item in ar.jsonld_items(page.jsonld_blocks))
    )
    if "Product" in types or page.meta.get("og:type") == "product":
        return "transactional_product"
    if role == "help":
        return "help_article" if "/articles/" in path else "help_category"
    if path in ("", "/home"):
        return "marketing_home"
    if "/customers/" in path or "/case-studies/" in path:
        return "customer_story"
    if types & ar.ARTICLE_TYPES or "/blog/" in path:
        return "article"
    if any(x in path for x in ("privacy", "terms", "legal", "cookies")):
        return "legal"
    return "marketing_page"


def basis(name):
    if name in (
        "AI search and user agents can fetch the page",
        "Page can be indexed and quoted",
    ):
        return "documented_control"
    if name == "Structured data matches the visible page":
        return "observed_consistency"
    if name == "llms.txt":
        return "experimental_convention"
    return "heuristic"


def summarize_checks(checks):
    applicable = [r for r in checks.values() if r["state"] != "not_applicable"]
    known = [r for r in applicable if r["state"] != "unknown"]
    possible = sum(r["weight"] for r in applicable)
    unknown = sum(r["weight"] for r in applicable if r["state"] == "unknown")
    earned = sum(r["weight"] for r in applicable if r["state"] == "pass")
    return {
        "coverage": len(known) / len(applicable) if applicable else 0,
        "heuristic_score_bounds": [
            round(100 * earned / possible),
            round(100 * (earned + unknown) / possible),
        ]
        if possible
        else None,
        "score_provisional": bool(unknown),
        "failed_checks": sum(r["state"] == "fail" for r in applicable),
    }


def apply_policy(
    url,
    page,
    raw,
    kind,
    robots_result,
    llms_result,
    sitemap_status,
    identity_source=None,
):
    checks = {}
    informational = kind != "transactional_product"
    for name, original in raw["checks"].items():
        row = dict(original, weight=ar.WEIGHTS[name], basis=basis(name))
        row["state"] = (
            "not_applicable"
            if row["passed"] is None
            else ("pass" if row["passed"] else "fail")
        )
        row["severity"] = "advice"
        if name == "Page can be indexed and quoted":
            row["severity"] = "high"
            row["scope"] = (
                "Indexing/snippet controls for engines that honor these directives; not a universal citation prediction"
            )
        if name == "AI search and user agents can fetch the page":
            row["severity"] = "high"
            row["scope"] = (
                "Declared robots policy; user-agent preferences do not prove vendor-network access"
            )
            row["fix"] = (
                "Review intended crawler policy; change the specific disallow rule only if discoverability is desired. Training preferences remain separate."
            )
            if robots_result.status_code in (404, 410) and not robots_result.error_type:
                row.update(
                    state="pass",
                    passed=True,
                    detail="robots.txt is absent (HTTP 404/410); no declared rules.",
                )
            elif not robots_result.available or ar._looks_like_html(robots_result.body):
                row.update(
                    state="unknown",
                    passed=None,
                    detail="robots.txt could not be reliably read; access is not assumed allowed.",
                )
            else:
                blocked = [
                    agent
                    for group in ("search", "user")
                    for agent in ar.AI_AGENTS[group]
                    if not robots_allow(robots_result.body, url, agent)
                ]
                row.update(
                    state="fail" if blocked else "pass",
                    passed=not blocked,
                    blocked=blocked,
                    detail=(
                        "Declared search/user-agent restrictions: " + ", ".join(blocked)
                    )
                    if blocked
                    else "No declared search/user-agent restrictions matched this URL.",
                )
        if name == "llms.txt":
            if llms_result.status_code not in (200, 404, 410) or llms_result.error_type:
                row.update(
                    state="unknown",
                    passed=None,
                    detail="llms.txt could not be reliably read.",
                )
        if name == "A crawler can find the sitemap":
            row.update(sitemap_status)
        if (
            name
            in (
                "Products readable by agents",
                "Product detail for matching and comparison",
            )
            and informational
        ):
            row.update(
                state="not_applicable",
                passed=None,
                detail="Not a transactional product page; catalog/checkout data is not required.",
            )
        if kind != "marketing_home" and name == "Organization identity":
            if identity_source:
                row.update(
                    state="pass",
                    passed=True,
                    detail="Organization identity verified at configured brand root.",
                    inherited_from=identity_source,
                )
            else:
                row.update(
                    state="not_applicable",
                    passed=None,
                    detail="Identity is assessed at the configured brand root, not required in every help page.",
                )
        if kind in ("help_category", "legal") and name in (
            "Questions are asked and answered",
            "Sections open with a direct answer",
            "Claims backed by figures and sources",
            "Articles are dated and attributed",
        ):
            row.update(
                state="not_applicable",
                passed=None,
                detail="This content-shape suggestion is not applicable to this page type.",
            )
        if kind == "help_article" and name in (
            "Claims backed by figures and sources",
            "Questions are asked and answered",
        ):
            row.update(
                state="not_applicable",
                passed=None,
                detail="Help instructions do not require statistics, external citations or FAQ wording.",
            )
        if name == "llms.txt":
            row["fix"] = (
                "Optionally publish a site guide; this is not a requirement or demonstrated citation improvement."
            )
        if row["state"] == "not_applicable":
            row["fix"] = ""
        row["evidence"] = {
            "observed": row["detail"],
            "title": page.title,
            "headings": page.headings[:12],
            "meta": page.meta,
            "canonical": page.canonical,
            "visible_word_count": page.words,
        }
        checks[name] = row
    return {"page_type": kind, "checks": checks, **summarize_checks(checks)}
