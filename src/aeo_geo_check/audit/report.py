"""Site summaries, template-level recommendations and saved-run comparisons."""

from __future__ import annotations

import html
from collections import defaultdict
from pathlib import Path

from aeo_geo_check.audit.snapshots import dump, origin


def aggregate(pages):
    sites, groups = {}, defaultdict(list)
    for page in pages:
        host = origin(page["url"])
        site = sites.setdefault(
            host,
            {"pages": 0, "assessed": 0, "blocked": 0, "unknown": 0, "error_page": 0, "failed_checks": 0},
        )
        site["pages"] += 1
        site[page["state"]] += 1
        site["failed_checks"] += page.get("failed_checks", 0)
        for name, check in page.get("checks", {}).items():
            if check["state"] == "fail":
                groups[(host, page["page_type"], name)].append(page)
    fixes = []
    for (host, kind, name), affected in groups.items():
        check = affected[0]["checks"][name]
        fixes.append(
            {
                "site": host,
                "page_type": kind,
                "check": name,
                "affected_pages": len(affected),
                "severity": check["severity"],
                "basis": check["basis"],
                "fix": check["fix"],
                "owner": "help portal/content"
                if kind.startswith("help")
                else "website CMS/content",
                "urls": [p["url"] for p in affected],
            }
        )
    fixes.sort(
        key=lambda r: (
            r["severity"] != "high",
            r["basis"] == "experimental_convention",
            -r["affected_pages"],
            r["site"],
            r["check"],
        )
    )
    return sites, fixes


def compare(previous, current):
    if (
        previous["policy_version"] != current["policy_version"]
        or previous["config"] != current["config"]
    ):
        raise ValueError(
            "Compare runs with identical policy versions and crawl configuration"
        )
    a, b = ({p["url"]: p for p in report["pages"]} for report in (previous, current))
    changed = []
    for url in sorted(a.keys() & b.keys()):
        for name in a[url].get("checks", {}).keys() & b[url].get("checks", {}).keys():
            before, after = (
                a[url]["checks"][name]["state"],
                b[url]["checks"][name]["state"],
            )
            if before != after:
                changed.append(
                    {"url": url, "check": name, "before": before, "after": after}
                )
        if a[url]["state"] != b[url]["state"]:
            changed.append(
                {
                    "url": url,
                    "check": "page_access",
                    "before": a[url]["state"],
                    "after": b[url]["state"],
                }
            )
    return {
        "changed": changed,
        "new_pages": sorted(b.keys() - a.keys()),
        "missing_pages": sorted(a.keys() - b.keys()),
        "note": "Live sites may change between runs. Differences are observations, not causal estimates.",
    }


def write_report(report, output):
    output = Path(output)
    dump(output / "report.json", report)

    def esc(value):
        return html.escape(str(value))

    sections = []
    reach = report.get("reachability")
    parity_rows = []
    for site in report["sites"]:
        assessed = [
            p for p in report["pages"]
            if origin(p["url"]) == site and "Crawlers are served the same page" in p.get("checks", {})
        ]
        if not assessed:
            continue
        counts = {"pass": 0, "fail": 0, "unknown": 0}
        for p in assessed:
            counts[p["checks"]["Crawlers are served the same page"]["state"]] += 1
        parity_rows.append(
            f"<tr><td>{esc(site)}</td><td>{len(assessed)}</td><td>{counts['pass']}</td>"
            f"<td>{counts['fail']}</td><td>{counts['unknown']}</td></tr>"
        )
    if parity_rows:
        agents = ", ".join(report["config"].get("crawler_agents", []))
        sections.append(
            "<h2>What crawlers are served</h2><p>Each audited page was fetched again under the name of "
            f"{esc(agents)} and compared with the audit's own fetch. A crawler fails when it is refused, "
            "or served under half the text or fewer than three links to the site. Googlebot runs "
            "JavaScript, so a shortfall there is unconfirmed.</p><table><tr><th>Site</th><th>Pages</th>"
            "<th>Same page</th><th>Crawlers get less</th><th>Unconfirmed</th></tr>"
            + "".join(parity_rows) + "</table>"
        )
    if reach:
        rows = []
        for site, row in reach["sites"].items():
            depths = ", ".join(f"{n} at {d} click{'s' if d != 1 else ''}" for d, n in row["depths"].items()) or "none"
            rows.append(
                f"<tr><td>{esc(site)}</td><td>{esc(row['home_state'])}</td><td>{row['pages_served']}</td>"
                f"<td>{esc(depths)}</td><td>{row['audited_pages'] - len(row['audited_pages_not_reached'])}"
                f" of {row['audited_pages']}</td><td>{'yes' if row['sitemap_discoverable'] else 'no'}</td>"
                f"<td>{esc(', '.join(row['linked_from_other_sites']) or 'none')}</td></tr>"
            )
        sections.append(
            f"<h2>What a crawler can reach</h2><p>Starting at each site's home page as {esc(reach['agent'])}, "
            f"following only the links it is served, up to {reach['limit_per_site']} pages per site. A page not "
            "reached may still be found through a sitemap or links from elsewhere on the web.</p>"
            "<table><tr><th>Site</th><th>Home page</th><th>Pages reached</th><th>Clicks from home</th>"
            "<th>Audited pages reached</th><th>Sitemap</th><th>Linked from</th></tr>"
            + "".join(rows) + "</table>"
        )
    between = report.get("links_between_sites") or {}
    pairs = [
        f"<li>{esc(a)} → {esc(b)}: {v['pages_linking']} audited pages link to {v['distinct_targets']} distinct pages</li>"
        for a, row in between.items() for b, v in row.items()
    ]
    if pairs:
        sections.append("<h2>Links between the sites</h2><ul>" + "".join(pairs) + "</ul>")
    for site, summary in report["sites"].items():
        sections.append(
            f"<h2>{esc(site)}</h2><p>{summary['pages']} pages: {summary['assessed']} assessed, "
            f"{summary['blocked']} blocked, {summary['unknown']} unknown"
            + (f", {summary['error_page']} error pages served with HTTP 200" if summary.get("error_page") else "")
            + ". "
            f"{summary['failed_checks']} failed checks, grouped below by the fix that would clear them.</p>"
        )
        for fix in report["fixes"]:
            if fix["site"] == site:
                sections.append(
                    f"<details><summary>{esc(fix['severity'])} · {esc(fix['check'])} · "
                    f"{fix['affected_pages']} pages ({esc(fix['page_type'])})</summary><p>{esc(fix['basis'])}: "
                    f"{esc(fix['fix'])}</p><p>Owner: {esc(fix['owner'])}</p><ul>"
                    + "".join(
                        f"<li><a href='{esc(url)}'>{esc(url)}</a></li>"
                        for url in fix["urls"]
                    )
                    + "</ul></details>"
                )
    for page in report["pages"]:
        sections.append(
            f"<details><summary>{esc(page['state'])} · {esc(page['url'])}</summary>"
            f"<p>{esc(page.get('page_type', 'unclassified'))} · coverage {page.get('coverage', 0):.0%}</p>"
            f"<p>Heuristic score range: {esc(page.get('heuristic_score_bounds'))}. "
            "Weights are editorial, not calibrated visibility predictions.</p>"
        )
        observed = page.get("fetch", {})
        sections.append(
            f"<p>Fetch: HTTP {esc(observed.get('status_code', 'not fetched'))}; "
            f"{esc(observed.get('error_type') or page.get('reason') or 'response captured')}.</p>"
        )
        snapshot = page.get("fetch", {}).get("snapshot")
        if snapshot:
            sections.append(f"<a href='{esc(snapshot)}'>Captured response</a>")
        sections.append(
            "<ul>"
            + "".join(
                f"<li><strong>{esc(name)}: {esc(row['state'])}</strong> "
                f"({esc(row['basis'])})<br>{esc(row['detail'])}</li>"
                for name, row in page.get("checks", {}).items()
            )
            + "</ul></details>"
        )
    page = f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Website AEO/GEO audit</title><style>body{{font:16px/1.6 system-ui;max-width:1100px;margin:30px auto;padding:24px;background:#f5f7fb;color:#17243c}}
details{{background:white;padding:16px;margin:12px 0;border-radius:8px}}table{{border-collapse:collapse;background:white;width:100%;margin:12px 0}}td,th{{border-bottom:1px solid #dde3ee;padding:8px;text-align:left;vertical-align:top}}summary{{cursor:pointer}}a{{overflow-wrap:anywhere}}p{{overflow-wrap:anywhere}}</style>
<h1>Website AEO/GEO audit</h1><p>{esc(report["created_at"])} · bounded public crawl</p>
<p>This report describes observed access, content consistency and heuristic suggestions. It does not predict citations or prove vendor-crawler access.
Unknown fetches remain unknown. Scope and coverage are recorded; this is not a complete index of either site.</p>
{"".join(sections)}</html>"""
    (output / "report.html").write_text(page)
