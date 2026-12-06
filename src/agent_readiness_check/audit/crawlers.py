"""What named AI crawlers are served, and what they can reach by following links.

Sites often recognise crawlers by the name in the User-Agent header and serve them
a different page: a pre-rendered copy, or sometimes an empty shell. An audit that
fetches only as itself can score a page no crawler ever receives. These checks fetch
each page again under each crawler's name and compare, then follow the links a
crawler is served from each site's home page to see which pages it can find.

The requests carry the crawler's name but come from this machine, not the vendor's
network, so a site that verifies crawlers by IP address will treat them as ordinary
visitors. The results are a close guess at what the crawler sees, not proof.
"""

from __future__ import annotations

from collections import deque
from urllib.parse import urljoin

from agent_readiness_check.audit import core as ar
from agent_readiness_check.audit.snapshots import normalize, origin, robots_allow

DEFAULT_AGENTS = ["OAI-SearchBot", "Claude-SearchBot", "Googlebot"]
PARITY_CHECK = "Crawlers are served the same page"
PARITY_WEIGHT = 4
SHORTFALL = 0.5   # a crawler served under half the generic page's words is missing content
RENDERS_JAVASCRIPT = {a["search"] for a in ar.ASSISTANTS if a.get("renders_javascript")}
ASSISTANT_OF = {a["search"]: a["name"] for a in ar.ASSISTANTS}


def known_agents():
    return set(ar.AI_AGENTS["search"]) | set(ar.AI_AGENTS["user"])


def links_on(page, url):
    """Distinct absolute URLs the page links to, other than itself."""
    own = normalize(url)
    found = set()
    for href, _ in page.links:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        try:
            target = normalize(urljoin(url, href))
        except ValueError:
            continue
        if target != own:
            found.add(target)
    return found


def served(result, url):
    """Words of text and same-site links in a response, or why there are none."""
    if result.error_type:
        return {"state": "unknown", "status": result.status_code, "error": result.error_type}
    if result.status_code != 200:
        return {"state": "refused", "status": result.status_code}
    page = ar.parse_page(result.body)
    site = origin(url)
    links = links_on(page, result.final_url or url)
    return {"state": "served", "status": 200, "words": page.words,
            "links": sum(origin(u) == site for u in links)}


def parity_check(generic, views):
    """Compare what each crawler was served with the generic fetch of the same page.

    `generic` and each value of `views` come from `served`. A crawler fails when it
    is refused, or is served under half the words or fewer than three same-site links
    where the generic fetch had them. Googlebot runs JavaScript, so a shortfall there
    is unconfirmed rather than failed.
    """
    words, links = generic.get("words", 0), generic.get("links", 0)
    failed, unconfirmed, unknown, notes = [], [], [], []
    for agent, view in views.items():
        if view["state"] == "skipped":
            continue
        if view["state"] == "unknown":
            unknown.append(agent)
            notes.append(f"{agent}: could not be fetched ({view.get('error')})")
            continue
        if view["state"] == "refused":
            failed.append(agent)
            notes.append(f"{agent}: refused with HTTP {view['status']}")
            continue
        short = []
        if words >= ar.MIN_WORDS_WITHOUT_JS and view["words"] < max(ar.MIN_WORDS_WITHOUT_JS, SHORTFALL * words):
            short.append(f"{view['words']} words against {words}")
        if links >= ar.MIN_INTERNAL_LINKS and view["links"] < ar.MIN_INTERNAL_LINKS:
            short.append(f"{view['links']} links to the site against {links}")
        if short:
            (unconfirmed if agent in RENDERS_JAVASCRIPT else failed).append(agent)
            notes.append(f"{agent}: " + "; ".join(short))
        elif view["words"] >= ar.MIN_WORDS_WITHOUT_JS > words:
            notes.append(f"{agent}: served {view['words']} words where the generic fetch got {words}")
    if failed:
        state = "fail"
        detail = "Crawlers are served less than the generic fetch. " + ". ".join(notes) + "."
    elif unknown or unconfirmed:
        state = "unknown"
        detail = ("Not confirmed. " + ". ".join(notes) + "."
                  + (" Googlebot runs JavaScript, so check it with URL Inspection in Search Console."
                     if unconfirmed else ""))
    else:
        state = "pass"
        detail = "Every crawler checked is served the page's text and links." + (
            " " + ". ".join(notes) + "." if notes else "")
    return {
        "state": state,
        "passed": {"pass": True, "fail": False}.get(state),
        "detail": detail,
        "fix": "" if state == "pass" else (
            "Serve AI crawlers the same text and plain links a browser gets. If the site "
            "pre-renders pages for crawlers it recognises by name, make sure every page "
            "type is pre-rendered, and that the rendered copy keeps its navigation links."),
        "weight": PARITY_WEIGHT,
        "basis": "observed_consistency",
        "severity": "high" if failed else "advice",
        "failed_agents": failed,
        "unconfirmed_agents": unconfirmed,
        "views": views,
        "evidence": {"observed": detail, "generic": generic, "crawlers": views},
    }


def reach(starts, agent, fetch, robots, allowed, excluded, limit):
    """Breadth-first walk of the links `agent` is served, from each site's home page.

    `starts` lists the home pages, `robots` maps an origin to its robots.txt text (or
    None when unreadable), `allowed` is the set of origins the walk may enter, and
    `limit` bounds the pages fetched per origin. Returns, per URL reached, the number
    of clicks from the nearest home page and the page it was first linked from.
    """
    reached, fetched = {}, {}
    queue = deque()
    for start in starts:
        url = normalize(start)
        reached[url] = {"depth": 0, "from": None}
        queue.append(url)
    stopped = {o: False for o in allowed}
    while queue:
        url = queue.popleft()
        site = origin(url)
        if fetched.get(site, 0) >= limit:
            stopped[site] = True
            continue
        text = robots.get(site)
        if text is None or not robots_allow(text, url, agent):
            reached[url]["state"] = "not fetched (robots)" if text is not None else "not fetched (robots unreadable)"
            continue
        fetched[site] = fetched.get(site, 0) + 1
        result = fetch(url, agent)
        view = served(result, url)
        reached[url]["state"] = view["state"]
        if view["state"] != "served":
            continue
        final = normalize(result.final_url or url)
        if final != url:
            # Count the page once, under the address it redirected to.
            reached[url].update(state="redirected", to=final)
            if final in reached and reached[final].get("state") == "served":
                continue
            reached[final] = dict(reached[url], state="served")
        page = ar.parse_page(result.body)
        for target in sorted(links_on(page, final)):
            if target in reached or origin(target) not in allowed or excluded(target):
                continue
            reached[target] = {"depth": reached[url]["depth"] + 1, "from": final}
            queue.append(target)
    return reached, {o: fetched.get(o, 0) for o in allowed}, stopped


def reachability(config, sites, pages, fetch, robots, excluded, sitemap_ok):
    """Summarise, per site, which audited pages a crawler finds by following links."""
    agent = config["reachability_agent"]
    allowed = {origin(s["root"]) for s in sites}
    starts = [s["root"] for s in sites]
    reached, fetched, stopped = reach(starts, agent, fetch, robots, allowed, excluded,
                                      config["reachability_limit"])
    out = {"agent": agent, "limit_per_site": config["reachability_limit"], "sites": {}}
    for site in sites:
        root = origin(site["root"])
        mine = {u: r for u, r in reached.items() if origin(u) == root}
        served_here = [r for r in mine.values() if r.get("state") == "served"]
        depths = {}
        for r in served_here:
            depths[r["depth"]] = depths.get(r["depth"], 0) + 1
        audited = [p for p in pages if origin(p["url"]) == root and p["state"] == "assessed"]
        missing = [p["url"] for p in audited
                   if normalize(p.get("final_url") or p["url"]) not in mine and p["url"] not in mine]
        home = mine.get(normalize(site["root"]), {})
        if home.get("state") == "redirected":
            home = reached.get(home["to"], home)
        entered_from = sorted({origin(r["from"]) for r in mine.values()
                               if r.get("from") and origin(r["from"]) != root})
        out["sites"][root] = {
            "home_state": home.get("state"),
            "pages_found": len(mine),
            "pages_fetched": fetched[root],
            "pages_served": len(served_here),
            "depths": dict(sorted(depths.items())),
            "linked_from_other_sites": entered_from,
            "limit_reached": stopped[root],
            "audited_pages": len(audited),
            "audited_pages_not_reached": missing,
            "sitemap_discoverable": sitemap_ok.get(root, False),
        }
    return out


def reach_fixes(summary):
    fixes = []
    for root, row in summary["sites"].items():
        missing = row["audited_pages_not_reached"]
        if not missing:
            continue
        where = "within the walk's limit" if row["limit_reached"] else "at all"
        backup = ("A discoverable sitemap lists them, which helps crawlers that read it."
                  if row["sitemap_discoverable"] else
                  "There is no discoverable sitemap either, so a crawler has no other way to find them.")
        fixes.append({
            "site": root,
            "page_type": "site",
            "check": "Pages a crawler can reach by following links",
            "affected_pages": len(missing),
            "severity": "advice" if row["sitemap_discoverable"] else "high",
            "basis": "observed_reachability",
            "fix": (f"Following only the links served to {summary['agent']} from the home page, "
                    f"{len(missing)} of {row['audited_pages']} audited pages were not reached {where}. "
                    + backup + " Link to them from the home page, category pages or related-article "
                    "lists, in the HTML crawlers receive."),
            "owner": "help portal/content" if "help" in root else "website CMS/content",
            "urls": missing,
        })
    return fixes


def cross_site_links(pages, sites):
    """For each pair of configured sites, how many audited pages on one link to the other."""
    roots = [origin(s["root"]) for s in sites]
    table = {a: {b: {"pages": 0, "targets": set()} for b in roots if b != a} for a in roots}
    for page in pages:
        links = page.pop("_links", None)
        if not links:
            continue
        a = origin(page["url"])
        hit = {}
        for target in links:
            b = origin(target)
            if b != a and b in table.get(a, {}):
                hit.setdefault(b, set()).add(target)
        for b, targets in hit.items():
            table[a][b]["pages"] += 1
            table[a][b]["targets"] |= targets
    return {a: {b: {"pages_linking": v["pages"], "distinct_targets": len(v["targets"])}
                for b, v in row.items()} for a, row in table.items()}
