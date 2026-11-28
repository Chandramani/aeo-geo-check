"""Site summaries, template-level recommendations and saved-run comparisons."""

from __future__ import annotations

import html
from collections import defaultdict
from pathlib import Path

from agent_readiness_check.audit.snapshots import dump, origin


def aggregate(pages):
    sites, groups = {}, defaultdict(list)
    for page in pages:
        host = origin(page["url"])
        site = sites.setdefault(
            host,
            {"pages": 0, "assessed": 0, "blocked": 0, "unknown": 0, "failed_checks": 0},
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
    for site, summary in report["sites"].items():
        sections.append(f"<h2>{esc(site)}</h2><p>{esc(summary)}</p>")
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
<title>Website agent-readiness audit</title><style>body{{font:16px/1.6 system-ui;max-width:1100px;margin:30px auto;padding:24px;background:#f5f7fb;color:#17243c}}
details{{background:white;padding:16px;margin:12px 0;border-radius:8px}}summary{{cursor:pointer}}a{{overflow-wrap:anywhere}}p{{overflow-wrap:anywhere}}</style>
<h1>Website agent-readiness audit</h1><p>{esc(report["created_at"])} · bounded public crawl</p>
<p>This report describes observed access, content consistency and heuristic suggestions. It does not predict citations or prove vendor-crawler access.
Unknown fetches remain unknown. Scope and coverage are recorded; this is not a complete index of either site.</p>
{"".join(sections)}</html>"""
    (output / "report.html").write_text(page)
