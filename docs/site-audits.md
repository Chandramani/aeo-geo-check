# Site audits and evidence-based evaluation

Use `aeo-geo audit` for the single-page heuristic audit and `aeo-geo site` for a bounded site crawl with explicit fetch uncertainty, page-specific policies and preserved response evidence. Neither score predicts whether an AI assistant will cite a page.

## First site audit

```sh
pip install -e .
mkdir -p workspace/config
cp examples/site.json workspace/config/site.json
# Edit the two example roots, roles and limits.
python -m aeo_geo_check site --config workspace/config/site.json --output workspace/audits/baseline
```

The new audit uses only Python 3.10+ standard-library dependencies. The config is for trusted operators: every permitted origin must be explicitly listed. It has no cookies, sign-in or authentication workflow. It reads public HTTP(S) content and does not submit forms or modify the audited sites.

A site entry supports:

```json
{
  "root": "https://help.example.com",
  "role": "help",
  "seeds": ["https://help.example.com/portal/en/home"],
  "sitemaps": [],
  "brand_identity_url": "https://example.com",
  "page_rules": [{"pattern": "/articles/", "type": "help_article"}]
}
```

The brand identity URL must belong to a configured origin. Explicit rules override inferred page types. Roles are `marketing` or `help`; page types are marketing home/page, customer story, article, help article/category, legal or transactional product.

Discovery follows declared sitemaps, bounded sitemap indexes, a conventional `/sitemap.xml` and internal links. Explicit custom sitemaps can supply crawl inventory, but are not credited as discoverable unless declared or at the conventional location. Each origin has its own robots policy. Wildcards, longest-rule precedence and specific user-agent groups are supported for crawl decisions; these are observations from this machine, not vendor-network crawler verification.

Defaults: 20 attempted pages per origin, 10 sitemap discovery requests per origin, a 12-second request timeout, 2 MB per response and a 0.2-second minimum delay. Per-site auxiliary files and identity roots are additional bounded requests. URLs for authentication, search, downloads and common tracking parameters are filtered. Redirects outside the configured origins or into excluded paths stop before the destination is fetched. If you override `exclude_patterns`, supply the complete intended exclusion list.

The crawl is a deterministic bounded sample, not an exhaustive or statistically representative inventory. `discovery` records the queue remaining and whether a limit was reached. Authenticated or robots-disallowed content is not bypassed. HTTP 200 login/challenge detection is heuristic; review suspicious captures.

## Output and interpretation

- `report.html`: site-level summary, grouped recommendations and per-page evidence.
- `report.json`: structured audit, configuration, policies and discovery coverage.
- `inventory.json`: attempted URLs, states and inferred page types.
- `snapshots/`: captured response bodies, including error responses.
- `fetches/`: status, final URL, safe headers, timing and body hashes. Cookies are not exported.

A missing auxiliary file (404/410), a denied request (403), rate limiting (429), a timeout and an HTML error response are different observations. Unreadable robots rules stop content discovery conservatively. Unknown check results stay unknown. Applicable checks yield a **heuristic score range** reflecting unresolved points plus check coverage, rather than granting unknown checks a pass. Coverage means the selected checks could be assessed, not that every site page was found.

Findings identify their basis: documented control, observed consistency, heuristic or experimental convention. For example, noindex/snippet controls have engine-specific documented meaning; a count of headings is an editorial heuristic; `llms.txt` is optional and experimental. Experimental recommendations are placed after other advice. Static HTML content-shape checks do not establish answer quality or what a JavaScript-capable agent can see.

Catalog/checkout checks apply to explicitly transactional product pages. A help article is not required to publish prices, marketing statistics, FAQ phrasing or duplicate Organization markup. Brand identity can be inherited from its configured source; the evidence points to that source snapshot. Legal/category pages omit inappropriate answer-format suggestions. These policies are editorial, versioned and extensible—not learned rankings.

Fixes are grouped by origin, page type and failed check. This identifies possible template fixes without claiming all pages share a proven underlying cause. The report names a general website-CMS or help-portal/content owner; review actual publishing settings before changing them.

## What crawlers are served, and what they can reach

Many sites recognise AI crawlers by the name in the User-Agent header and serve them a different page: a pre-rendered copy, or sometimes an empty shell. The audit's own fetch can then score a page no crawler ever receives. Two additions cover this.

**Crawlers are served the same page.** Every assessed page is fetched again under each name in `crawler_agents` (by default `OAI-SearchBot`, `Claude-SearchBot` and `Googlebot`) and compared with the audit's own fetch. A crawler fails when it is refused, or is served under half the words, or fewer than three links to the site where the audit's fetch had them. Googlebot runs JavaScript, so a shortfall there is marked unconfirmed rather than failed; confirm it with URL Inspection in Search Console. A crawler that `robots.txt` disallows is skipped, since the access check already reports that. This is a scored check (4 points, high severity when a crawler gets less), and it appears with the other fixes.

**What a crawler can reach.** Starting at each site's home page as `reachability_agent` (default `OAI-SearchBot`), the audit follows only the links that crawler is served, across the configured sites, up to `reachability_limit` pages per site (default 50). For each site it reports the pages reached and how many clicks from the home page, which audited pages were not reached, whether a sitemap is discoverable as a second route, and whether the other configured sites link to it. Audited pages that weren't reached become a fix, of high severity when there is no discoverable sitemap either. "Not reached" means not reached within the limit by following links from the home page; a crawler may still find a page through links from elsewhere on the web.

**Links between the sites.** For each pair of configured sites, how many audited pages on one link to the other. A help centre that nothing on the main site links to has to be found some other way.

| Setting | Default | Meaning |
|---|---|---|
| `crawler_agents` | `["OAI-SearchBot", "Claude-SearchBot", "Googlebot"]` | Crawlers to compare against the audit's own fetch. `[]` turns the check off. |
| `reachability_agent` | `"OAI-SearchBot"` | The crawler whose links are followed. `null` turns the walk off. |
| `reachability_limit` | `50` | Pages fetched per site during the walk, 1–500. |

The requests carry the crawler's name but come from this machine, not the vendor's network, so a site that verifies crawlers by IP address serves them its ordinary page. Each page fetched as a crawler adds one request per name, and the walk adds up to `reachability_limit` per site. Both are captured, so `--replay` reproduces them offline. Policy version 2 adds the parity check, so runs made before it can't be used as a `--baseline`.

## Error pages served with HTTP 200

A site that answers a missing address with its error page and status 200 tells crawlers the page exists. The audit asks each site for an address that can't exist (`/aeo-geo-check-missing-page-probe`) and reports what comes back. Each audited page is then checked for an error page behind a success status: its title or main heading says not found, a short page says so, or it matches what the site served for the made-up address. Those pages get the state `error_page` and are not scored. A sitemap address that returns a web page with status 200 is reported as such, not as an inconclusive sitemap.

Three fixes can result: pages that show an error with HTTP 200 (high), a sitemap address that returns a web page (high), and missing addresses that return HTTP 200 (advice). Recognising an error page is a heuristic. A single-page app that serves the same shell for every address, with no error text, can't be told apart from outside, so its pages are left as they are. Policy version 3 adds this check.

## Replay and monitor

```sh
# Re-evaluate captured bytes with no network requests.
python -m aeo_geo_check site --config workspace/config/site.json \
  --replay workspace/audits/baseline --output workspace/audits/replayed

# New live observation, compared with the saved baseline.
python -m aeo_geo_check site --config workspace/config/site.json \
  --baseline workspace/audits/baseline/report.json --output workspace/audits/current \
  --min-coverage 0.9
```

Replay verifies body hashes and rejects changed snapshots. Uncaptured URLs remain unknown. Comparisons require identical configuration and policy version; they report new/missing pages, check-state changes and access changes. A website can change independently between observations. There is no built-in scheduler; invoke the command through an existing scheduled job if desired.

Exit status: 0 completed and met the supplied coverage threshold; 1 insufficient coverage; 2 configuration/input failure. A completed run does not certify the website or automatically fail on every heuristic recommendation.

## Task-based page usability

Create a draft task set from the captured pages:

```sh
python -m aeo_geo_check evaluate --audit workspace/audits/baseline/report.json --draft \
  --limit 25 --output workspace/tasks/tasks.json
```

A sibling `.review.html` packet includes each question, requested fields, source links and captured excerpts. These are question suggestions, **not a labeled benchmark**. Review them, remove unsuitable questions, add unanswerable cases and define reference facts. Each reviewed case needs:

- `id`, `question`, public `source_urls` and pinned `snapshot_sha256` values.
- Explicit `requested_fields`, including for unanswerable cases. Requested fields do not depend on the answerability label.
- Boolean `answerable`, `review_status: "reviewed"` and a named `reviewer`.
- For answerable cases, `expected_facts`, each with a `field`, `accepted_values` and an allowed `source_url`.

Example fact: `{"field":"billing_period","accepted_values":["monthly","per month"],"source_url":"https://example.com/plans"}`. Review against the exact capture, not a newer live page. A new snapshot hash requires a new reference review.

Export prompts for any agent:

```sh
python -m aeo_geo_check evaluate --audit workspace/audits/baseline/report.json \
  --tasks workspace/tasks/tasks.json --export-prompts \
  --output workspace/evaluations/prompts.json
```

Prompts include the question, explicitly requested fields and captured source text. They exclude gold values, review notes and the current reference labels. This tests **direct page access**, not whether a search engine discovers the page. Raw HTML-to-text extraction can include navigation and boilerplate; that limitation is visible in the supplied sources. Source-size limits cause an explicit failure rather than silent truncation.

Provide predictions as a JSON object keyed by task ID:

```json
{
  "task-01": {
    "answerable": true,
    "facts": [{"field":"billing_period","value":"per month","source_url":"https://example.com/plans","quote":"The subscription is billed per month."}]
  }
}
```

```sh
python -m aeo_geo_check evaluate --audit workspace/audits/baseline/report.json \
  --tasks workspace/tasks/tasks.json --predictions workspace/tasks/predictions.json \
  --output workspace/evaluations/evaluation.json
```

Missing/malformed predictions are failures, never silently skipped. Extra or duplicate fields reduce precision. Task success requires the expected answerability, exact accepted facts, no extra facts and verifiable supporting quotes. Quote checks require the returned value to appear in an actual quote on the attributed captured page; this is a literal support proxy, not a semantic-entailment judge. The report includes field precision/recall, quote support, task success, errors and correct abstention.

Optionally run a single explicitly configured API engine using `--engine-config`, a JSON object with `provider`, `model`, `api_key_env` and `web_search: false`. It reuses the visibility provider adapters and their optional dependencies. Keys come from the process environment; no API calls happen during drafting, prompt export, replay or scoring external predictions. `--max-calls` defaults to 25. Provider requests send public captured text; recorded latency is wall time, not token or dollar accounting. This runner does not claim free-form answer faithfulness, autonomous action success or live citation gains.

## Visibility evidence

`src/aeo_geo_check/visibility/tracker.py` now adds `visibility-evidence.json`, an HTML section and a workbook sheet. The additions distinguish brand mentions from owned-domain citations, show exact citation hosts (including help subdomains) and expose completed-response coverage. Recommendation rates are unmeasured unless response rows have explicit reviewed labels:

```json
{"recommendation":{"review_status":"reviewed","reviewer":"Reviewer name","value":true}}
```

Recommendation review coverage is always shown. A mention or a cited link is not automatically a recommendation. Appearance intervals resample prompts, retaining engine responses and repeats within the prompt cluster. These are empirical sample intervals; few prompts and constant observed outcomes can give misleadingly narrow bounds. With fewer than two prompts the display uses an uninformative 0–100% range.

Compare saved visibility results:

```sh
python -m aeo_geo_check visibility-compare --results workspace/visibility/current/results.json \
  --baseline workspace/visibility/baseline/results.json \
  --output workspace/visibility/comparison.json
```

Comparison requires matching brands, prompts, engines, model IDs, search settings and repetition counts, at least five unbranded prompts, and 90% completed expected responses. It rejects changed actual model sets, including fallback changes. It reports paired prompt-level appearance changes and citation rates. Differences are observational, not proof that a site edit caused them. API responses remain distinct from consumer-app behavior.

## Tests and scope

```sh
pip install -e '.[visibility]'
python -m unittest discover -s tests -q
```

Tests cover fetch error preservation, redirects and scope, robots wildcards, sitemap parsing, bounded discovery, policy applicability, snapshot integrity, reference-review gates, field/quote scoring, missing predictions, citation accounting, coverage and comparable-run requirements. Tiny fixtures validate the machinery; they do not establish effectiveness on public pages.

No paid visibility experiment, rendered-browser audit, statistically validated readiness weighting, or controlled page-edit experiment is implied by a site crawl. Those are distinct follow-on measurements.
