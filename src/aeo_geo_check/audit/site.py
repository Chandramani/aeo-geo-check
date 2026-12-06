"""Bounded site-wide audit with explicit uncertainty and captured evidence.

python -m aeo_geo_check site --config workspace/config/site.json --output workspace/audits/baseline
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

from aeo_geo_check.audit import core as ar
from aeo_geo_check.audit import crawlers, errors
from aeo_geo_check.audit.policies import (
    POLICY_VERSION,
    apply_policy,
    page_type,
    summarize_checks,
)
from aeo_geo_check.audit.report import aggregate, compare, write_report
from aeo_geo_check.audit.snapshots import (
    Fetcher,
    SnapshotFetcher,
    dump,
    normalize,
    origin,
    robots_allow,
)

DEFAULT_EXCLUDES = [
    r"(?i)/(login|signin|sign-in|logout|signup|register|search|user|account|cart|checkout)(/|\?|$)",
    r"(?i)\.(pdf|png|jpe?g|gif|webp|svg|zip|mp4|woff2?|css|js)(\?|$)",
    r"(?i)[?&](token|session|auth|password|code)=",
]
PAGE_TYPES = {
    "marketing_home",
    "marketing_page",
    "customer_story",
    "article",
    "help_article",
    "help_category",
    "legal",
    "transactional_product",
}


def validate_config(config):
    config = dict(config)
    if not isinstance(config.get("sites"), list) or not config["sites"]:
        raise ValueError("Provide at least one site")
    seen = set()
    for site in config["sites"]:
        root = origin(site["root"])
        if root in seen:
            raise ValueError("Duplicate site origin")
        seen.add(root)
        if site.get("role", "marketing") not in ("marketing", "help"):
            raise ValueError("Site role must be marketing or help")
        for url in site.get("seeds", []) + site.get("sitemaps", []):
            if origin(url) != root:
                raise ValueError(
                    "Seeds and sitemaps must belong to their configured origin"
                )
        for rule in site.get("page_rules", []):
            re.compile(rule["pattern"])
            if rule["type"] not in PAGE_TYPES:
                raise ValueError("Unknown page type")
    defaults = {
        "max_pages_per_site": 20,
        "max_discovery_requests": 10,
        "delay_seconds": 0.2,
        "timeout_seconds": 12,
        "max_bytes": 2_000_000,
        "exclude_patterns": DEFAULT_EXCLUDES,
        "crawler_agents": crawlers.DEFAULT_AGENTS,
        "reachability_agent": "OAI-SearchBot",
        "reachability_limit": 50,
    }
    for key, value in defaults.items():
        config.setdefault(key, value)
    if (
        type(config["max_pages_per_site"]) is not int
        or not 1 <= config["max_pages_per_site"] <= 500
    ):
        raise ValueError("Page limit must be 1–500")
    if (
        type(config["max_discovery_requests"]) is not int
        or not 1 <= config["max_discovery_requests"] <= 100
    ):
        raise ValueError("Discovery limit must be 1–100")
    if (
        not 0 <= config["delay_seconds"] <= 60
        or not 1 <= config["timeout_seconds"] <= 60
    ):
        raise ValueError("Invalid delay or timeout")
    if not 1000 <= config["max_bytes"] <= 10_000_000:
        raise ValueError("Body limit must be 1 KB–10 MB")
    for pattern in config["exclude_patterns"]:
        re.compile(pattern)
    agents = config["crawler_agents"]
    if not isinstance(agents, list) or set(agents) - crawlers.known_agents():
        raise ValueError(
            "crawler_agents must list AI search or user agents: "
            + ", ".join(sorted(crawlers.known_agents()))
        )
    if config["reachability_agent"] not in crawlers.known_agents() | {None}:
        raise ValueError("reachability_agent must be an AI search or user agent, or null")
    if (
        type(config["reachability_limit"]) is not int
        or not 1 <= config["reachability_limit"] <= 500
    ):
        raise ValueError("Reachability limit must be 1–500")
    for site in config["sites"]:
        if (
            site.get("brand_identity_url")
            and origin(site["brand_identity_url"]) not in seen
        ):
            raise ValueError("Brand identity must come from a configured site")
    return config


def robots_state(result):
    if result.status_code in (404, 410) and not result.error_type:
        return "absent"
    if not result.available or ar._looks_like_html(result.body):
        return "unknown"
    return "known"


def permitted(result, url):
    state = robots_state(result)
    if state == "unknown":
        return None
    if state == "absent":
        return True
    return robots_allow(result.body, url)


def sitemap_urls(text):
    if "<!DOCTYPE" in text.upper():
        raise ValueError("DTD is not supported")
    tree = ET.fromstring(text)
    kind = tree.tag.rsplit("}", 1)[-1]
    if kind not in ("urlset", "sitemapindex"):
        raise ValueError("Not a sitemap")
    urls = [
        node.text.strip()
        for node in tree.iter()
        if node.tag.rsplit("}", 1)[-1] == "loc" and node.text
    ]
    return kind, urls[:10000]


def evidence_state(result, probe_page=None):
    if result.error_type or result.status_code not in (200, 401, 403, 404, 410):
        return "unknown"
    if result.status_code != 200:
        return "blocked"
    if "html" not in result.headers.get("content-type", "").lower():
        return "unknown"
    page = ar.parse_page(result.body)
    if re.search(
        r"(?i)^(just a moment|access denied|sign in|log in|login)",
        page.title.strip(),
    ):
        return "blocked"
    if errors.page_error(page, probe_page):
        return "error_page"
    return "assessed"


def crawler_views(fetcher, robots, url, agents):
    """What each named crawler is served for `url`, respecting its robots rules."""
    views = {}
    for agent in agents:
        state = robots_state(robots)
        if state == "unknown":
            views[agent] = {"state": "unknown", "error": "robots.txt unreadable"}
        elif state == "known" and not robots_allow(robots.body, url, agent):
            views[agent] = {"state": "skipped", "reason": "disallowed by robots.txt"}
        else:
            views[agent] = crawlers.served(fetcher.fetch(url, agent), url)
    return views


def run(config, output, fetcher=None, log=print):
    config = validate_config(config)
    output = Path(output)
    allowed = {origin(s["root"]) for s in config["sites"]}
    patterns = [re.compile(p) for p in config["exclude_patterns"]]

    def excluded(url):
        return any(p.search(url) for p in patterns)

    fetcher = fetcher or Fetcher(
        allowed,
        output,
        config["timeout_seconds"],
        config["delay_seconds"],
        config["max_bytes"],
        excluded,
    )
    pages, discovery, site_files, sitemap_ok = [], {}, {}, {}
    # Keep each host's robots policy and auxiliary responses separate.
    for site in config["sites"]:
        root = origin(site["root"])
        site_files[root] = {
            name: fetcher.fetch(root + "/" + name)
            for name in ("robots.txt", "llms.txt")
        }
    identities = {}
    for site in config["sites"]:
        url = normalize(site.get("brand_identity_url", site["root"]))
        if (
            url not in identities
            and permitted(site_files[origin(url)]["robots.txt"], url) is True
        ):
            result = fetcher.fetch(url)
            if evidence_state(result) == "assessed":
                items = ar.jsonld_items(ar.parse_page(result.body).jsonld_blocks)
                if ar.check_identity(items)["passed"]:
                    identities[url] = result.snapshot
    for site in config["sites"]:
        root = origin(site["root"])
        robots = site_files[root]["robots.txt"]
        llms = site_files[root]["llms.txt"]
        probe_info, probe_page = errors.probe(
            fetcher, root, permitted(robots, root + errors.PROBE_PATH)
        )
        declared = (
            re.findall(r"(?im)^\s*Sitemap:\s*(\S+)", robots.body)
            if robots_state(robots) == "known"
            else []
        )
        candidates = list(
            dict.fromkeys(declared + site.get("sitemaps", []) + [root + "/sitemap.xml"])
        )
        pending_maps = deque(
            (url, url in declared or url == root + "/sitemap.xml") for url in candidates
        )
        seen_maps, found, map_results, html_maps = set(), [], [], []
        valid_discoverable, unknown_maps = False, False
        while pending_maps and len(seen_maps) < config["max_discovery_requests"]:
            url, discoverable = pending_maps.popleft()
            try:
                url = normalize(url)
                if origin(url) != root or excluded(url) or url in seen_maps:
                    continue
            except ValueError:
                continue
            seen_maps.add(url)
            access = permitted(robots, url)
            if access is not True:
                unknown_maps |= access is None
                continue
            result = fetcher.fetch(url)
            map_results.append(result.metadata())
            if result.available and ar._looks_like_html(result.body):
                html_maps.append(url)   # an error page served with HTTP 200, not a sitemap
            elif result.available:
                try:
                    kind, locations = sitemap_urls(result.body)
                    valid_discoverable |= discoverable
                    if kind == "sitemapindex":
                        pending_maps.extend((u, discoverable) for u in locations)
                    else:
                        found.extend(locations)
                except (ValueError, ET.ParseError):
                    unknown_maps = True
            elif result.status_code not in (404, 410):
                unknown_maps = True
        sitemap_status = (
            {
                "state": "pass",
                "passed": True,
                "detail": "A valid sitemap is discoverable through robots.txt or /sitemap.xml.",
            }
            if valid_discoverable
            else {
                "state": "unknown",
                "passed": None,
                "detail": "Sitemap discovery was inconclusive.",
            }
            if unknown_maps
            else {
                "state": "fail",
                "passed": False,
                "detail": "No valid publicly discoverable sitemap found in the checked locations."
                + (
                    f" {html_maps[0]} returns a web page with HTTP 200, not a sitemap."
                    if html_maps
                    else ""
                ),
            }
        )
        sitemap_ok[root] = valid_discoverable
        queue = deque(site.get("seeds", [site["root"]]) + found)
        seen, attempts = set(), 0
        discovery[root] = {
            "sitemap_pages_discovered": len(set(found)),
            "sitemap_fetches": map_results,
            "robots_state": robots_state(robots),
            "robots": robots.metadata(),
            "llms": llms.metadata(),
            "max_pages": config["max_pages_per_site"],
            "missing_page_probe": probe_info,
            "sitemap_error_pages": html_maps,
        }
        while queue and attempts < config["max_pages_per_site"]:
            url = queue.popleft()
            try:
                url = normalize(url)
                if origin(url) != root or url in seen or excluded(url):
                    continue
            except ValueError:
                continue
            seen.add(url)
            attempts += 1
            access = permitted(robots, url)
            if access is not True:
                pages.append(
                    {
                        "url": url,
                        "state": "unknown" if access is None else "blocked",
                        "reason": "Robots policy is unreadable; not fetched"
                        if access is None
                        else "Disallowed by robots policy; not fetched",
                        "checks": {},
                        "coverage": 0,
                        "page_type": "unclassified",
                    }
                )
                continue
            result = fetcher.fetch(url)
            state = evidence_state(result, probe_page)
            record = {
                "url": url,
                "state": state,
                "fetch": result.metadata(),
                "checks": {},
                "coverage": 0,
                "page_type": "unclassified",
            }
            if state == "error_page":
                record["reason"] = "Error page served with HTTP 200: " + errors.page_error(
                    ar.parse_page(result.body), probe_page
                )
            if state == "assessed":
                final = normalize(result.final_url)
                seen.add(final)
                page = ar.parse_page(result.body)
                kind = page_type(
                    final,
                    page,
                    site.get("role", "marketing"),
                    site.get("page_rules", []),
                )
                raw = ar.audit_content(
                    final,
                    result.body,
                    robots.body if robots.available else None,
                    llms.body if llms.available else None,
                    None,
                    result.headers,
                    "product" if kind == "transactional_product" else None,
                )
                identity_url = normalize(site.get("brand_identity_url", site["root"]))
                policy = apply_policy(
                    final,
                    page,
                    raw,
                    kind,
                    robots,
                    llms,
                    sitemap_status,
                    identity_url if identity_url in identities else None,
                )
                record.update(policy, final_url=final, title=page.title)
                for name, check in record["checks"].items():
                    inherited = check.get("inherited_from")
                    check["evidence"]["source_url"] = inherited or final
                    check["evidence"]["snapshot"] = (
                        fetcher.fetch(inherited).snapshot
                        if inherited
                        else result.snapshot
                    )
                if config["crawler_agents"]:
                    row = crawlers.parity_check(
                        crawlers.served(result, final),
                        crawler_views(fetcher, robots, final, config["crawler_agents"]),
                    )
                    row["evidence"].update(source_url=final, snapshot=result.snapshot)
                    record["checks"][crawlers.PARITY_CHECK] = row
                    record.update(summarize_checks(record["checks"]))
                record["_links"] = sorted(crawlers.links_on(page, final))
                for href, _ in page.links:
                    if href and not href.startswith(
                        ("#", "mailto:", "tel:", "javascript:")
                    ):
                        queue.append(urljoin(final, href))
            pages.append(record)
            log(f"{state}: {url}")
        discovery[root]["pages_attempted"] = attempts
        discovery[root]["remaining_queue_entries"] = len(queue)
        discovery[root]["limit_reached"] = bool(
            queue and attempts >= config["max_pages_per_site"]
        )
    links_between = crawlers.cross_site_links(pages, config["sites"])
    reachability = None
    if config["reachability_agent"]:
        robots_text = {
            root: (
                files["robots.txt"].body
                if robots_state(files["robots.txt"]) == "known"
                else "" if robots_state(files["robots.txt"]) == "absent" else None
            )
            for root, files in site_files.items()
        }
        reachability = crawlers.reachability(
            config,
            config["sites"],
            pages,
            fetcher.fetch,
            robots_text,
            excluded,
            sitemap_ok,
        )
        log(f"reachability: followed links as {config['reachability_agent']}")
    sites, fixes = aggregate(pages)
    if reachability:
        fixes = crawlers.reach_fixes(reachability) + fixes
    fixes = errors.fixes(discovery, pages) + fixes
    report = {
        "schema_version": 1,
        "policy_version": POLICY_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": config,
        "discovery": discovery,
        "pages": pages,
        "sites": sites,
        "fixes": fixes,
        "reachability": reachability,
        "links_between_sites": links_between,
    }
    write_report(report, output)
    dump(
        output / "inventory.json",
        [{"url": p["url"], "state": p["state"], "type": p["page_type"]} for p in pages],
    )
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="aeo-geo site", description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True)
    parser.add_argument("--output", default="workspace/audits/latest")
    parser.add_argument("--baseline")
    parser.add_argument(
        "--replay", help="Replay a captured audit directory without network access"
    )
    parser.add_argument("--min-coverage", type=float, default=0)
    args = parser.parse_args(argv)
    if not 0 <= args.min_coverage <= 1:
        parser.error("Coverage must be between zero and one")
    try:
        snapshots = SnapshotFetcher(args.replay, args.output) if args.replay else None
        report = run(
            json.loads(Path(args.config).read_text()), args.output, fetcher=snapshots
        )
        if args.baseline:
            dump(
                Path(args.output) / "changes.json",
                compare(json.loads(Path(args.baseline).read_text()), report),
            )
        pages = report["pages"]
        coverage = sum(p["coverage"] for p in pages) / len(pages) if pages else 0
        print(
            f"Report: {Path(args.output) / 'report.html'}; {len(pages)} pages, {coverage:.0%} mean check coverage"
        )
        return 1 if coverage < args.min_coverage else 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"Audit failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
