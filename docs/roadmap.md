# Roadmap

Checks planned for aeo-geo-check, in the order they are worth building. Most come from auditing a real help centre, where the problem turned out to be discovery: crawlers could read the articles, but couldn't find them.

Already built: the crawler parity check, the reachability walk, links between sites, expected pages on visibility prompts (`draft-questions`), `facts`, `cited-pages`, and error pages served with HTTP 200.

## Next: three discovery checks

These are cheap, need no API keys, and use data the site audit already collects. Build them together.

### 1. Orphan articles, and links from product pages to their guides

The audit records every audited page's links but doesn't yet say which pages nothing links to.

- **Orphan articles.** List help articles that no audited page links to, on either site, in the HTML a crawler is served. Report how they were found (sitemap only, seeds) so it's clear a crawler following links has no way in.
- **Product page to setup guide.** For each marketing page about an integration or feature, check whether it links to the help article on the same subject. Match on the subject name in the URL and title ("Salesforce" in `/integrations/salesforce` and in "How to connect Northwind to Salesforce"). Report the pairs that exist without a link between them.
- Output: a section in `report.html`, rows in `report.json`, and a fix for each site. The fix is high severity when there is no discoverable sitemap either.
- Done when: a test site with one orphan article and one unlinked integration page reports both, and a fully linked site reports none.

### 2. Titles that match how people ask

Assistants match a question against page titles and opening lines. "Northwind - Slack Integration" matches fewer questions than "How to connect Northwind to Slack".

- Flag help-article titles that are labels (brand, dash, noun phrase) and not a task or a question.
- Suggest the question form, reusing the wording in `visibility/findability.py` (`draft_question`).
- Also flag articles whose first paragraph doesn't say what the article does in one or two sentences.
- Advice severity: a heuristic, not a measured effect. Done when label titles are flagged, task titles pass, and the suggestion appears in the fix.

### 3. Structured data on help articles

So assistants can tell what a page is and which version is current.

- Check help articles for `Article`, `TechArticle` or `HowTo` markup, `BreadcrumbList`, and `dateModified` (or `datePublished`).
- Check the date isn't in the future and isn't older than the page's own "last updated" text when it shows one.
- Extend the existing JSON-LD checks in `audit/policies.py` for the `help_article` page type. Bump `POLICY_VERSION`.

## Later

### 4. Render Googlebot's view

Googlebot runs JavaScript, so a shortfall in what it is served is reported as unconfirmed. Render the page in headless Chrome as Googlebot and compare the rendered text and links, to settle the result.

- Optional dependency: run only when Chrome (or Playwright) is installed and `render_googlebot` is set. Otherwise keep today's "unconfirmed".
- Capture the rendered HTML as a snapshot so `--replay` still works offline.

### 5. Crawler visits from server logs

Whether OAI-SearchBot or Claude-SearchBot actually fetched an article is stronger evidence than anything inferred from outside.

- Import an access log export (CDN or host; common and JSON log formats). Count requests per AI crawler per page, with first and last visit.
- Verify crawler identity against the vendors' published IP ranges, and report unverified traffic separately.
- Join with the audit: audited pages no AI crawler has visited, and pages visited but never cited in a visibility run.
- Build when a sample log file is available. Help-desk platforms often don't export logs.

### 6. Draft questions with a model

`draft-questions` writes questions from page titles. A model reading the title and opening paragraph would write questions closer to how users ask. It costs money per article and still needs a person to review the questions, so it is optional.

## After building: measure

The checks show whether fixes are in place. Visibility shows whether they work. After fixing a site, wait for it to be recrawled (two to four weeks), then rerun the visibility prompts with `runs_per_prompt: 3`, including prompts with `expect`. One answer per question can't tell a real change from run-to-run variation.
