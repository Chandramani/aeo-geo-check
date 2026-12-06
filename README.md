# aeo-geo-check

Answer engine optimisation (AEO) and generative engine optimisation (GEO) checks: whether AI assistants can find, quote and act on a website, and how often they actually name the brand behind it.

![Sample AI visibility report](docs/visibility-report-sample.png)

*A sample visibility report. The answers are made up for a made-up brand; `aeo-geo visibility demo` writes it without any API keys.*

People now ask an assistant instead of searching, and assistants read, compare and buy on their behalf. A site built only for human visitors and classic search is often invisible or unusable to them. This repository has four tools for that, from "could an assistant use this page?" to "does it recommend us?":

| Tool | Question it answers | Command |
|---|---|---|
| [AI visibility tracker](#ai-visibility-tracker) | Do ChatGPT, Claude and Gemini name the brand when buyers ask, who do they name instead, and which sites do they cite? | `visibility` |
| [Readiness audit](#readiness-audit) | Can AI crawlers fetch a page, can answer engines quote it, and can agents read who is behind it and what it sells? Scored out of 100 with what to fix first. | `audit` |
| [Site audit](#site-audits-and-task-evaluations) | The same questions across a bounded crawl of a site, plus what AI crawlers are actually served and which pages they can reach by following links | `site` |
| [Task evaluation](#site-audits-and-task-evaluations) | Can a model pull the right facts, with supporting quotes, from the captured pages? | `evaluate` |
| [Was the right page found?](#was-the-right-page-found) | For a question your help centre answers, do assistants cite that article, another page of yours, or nothing? | `draft-questions`, then `visibility` |
| [Brand facts](#brand-facts) | Does your site state your pricing model, free trial, integrations, file formats and security where crawlers can read them, and what do assistants say instead? | `facts` |
| [Cited pages](#cited-pages) | Which pages do assistants cite most, and do they mention you? | `cited-pages` |

## Install

Python 3.10 or later.

```sh
pip install -e .                 # audits and task scoring: standard library only
pip install -e '.[visibility]'   # the visibility tracker: API adapters and Excel reports
aeo-geo --help
```

The command is also available as `python -m aeo_geo_check`.

## Quick start

```sh
aeo-geo visibility demo                        # sample report, no keys needed
aeo-geo audit https://example.com              # score one page
aeo-geo audit https://example.com --assistants # and say which assistants can use it
aeo-geo visibility run --dry-run               # plan a real visibility run; calls nothing
```

## AI visibility tracker

The readiness audit asks whether a page *could* be cited. The tracker asks whether the brand *is*: it puts the questions buyers ask to ChatGPT, Claude and Gemini, keeps every answer, counts where the brand and its competitors appear, and writes the report shown above and a workbook of every answer.

### Try it without keys

```
pip install -e '.[visibility]'
aeo-geo visibility demo
```

That writes a sample report to `workspace/visibility/demo/`.

### Run it for your brand

1. **Copy the config** and edit it: your brand, competitors, prompts and which assistants to ask.

   ```
   mkdir -p workspace/config
   cp examples/visibility.json workspace/config/visibility.json
   ```

2. **Add your keys.** Copy `examples/env.example` to `.env` and fill in the keys for the assistants you use. Both `.env` and `workspace/config/visibility.json` are ignored by git. Keys are never read from the config file, and a config that contains one is refused.

   ```
   cp examples/env.example .env
   ```

3. **Check the plan.** This shows how many calls would be made and which keys were found, and calls nothing.

   ```
   python -m aeo_geo_check visibility run --dry-run
   ```

4. **Run it.**

   ```
   python -m aeo_geo_check visibility run
   ```

Each run writes three files to `workspace/visibility/<brand>-<date>/`:

| File | Contents |
|---|---|
| `report.html` | The snapshot, opening with a summary of five to seven findings, followed by every answer. Print it to PDF from a browser. |
| `answers.xlsx` | The full text of every answer, with a yes/no column for the brand and for each competitor, plus sheets for prompts, competitors, cited sources and methodology |
| `results.json` | The raw data. `python -m aeo_geo_check visibility report --results <file>` rebuilds the report from it without asking again; add `--judge` to judge the saved branded answers. |

### The config

| Setting | Meaning |
|---|---|
| `brand` | Name, other spellings (`aliases`) and `domains`. All three count as a mention in an answer. |
| `competitors` | Name, other spellings (`aliases`) and `domains`. Two companies that have merged can be one entry, with both names as aliases. The optional `group` (`leader` or `peer`) is a label carried into the workbook. |
| `prompts` | The questions to ask. A prompt that names your brand is asked but left out of the counts, since the answer is bound to mention it. Those prompts are numbered last, whatever their place in the file. Write them the way a buyer would type them, one question each. A prompt can be a string or `{"text": ..., "dimension": ..., "expect": ...}`; with a dimension (category, problem-led, alternatives and so on) the report also breaks the appearance rate down by kind of question, and `expect` names the page, or list of pages, that should answer it ([below](#was-the-right-page-found)). |
| `engines` | One entry per assistant: `provider` (`openai`, `anthropic` or `google`), `model`, the name of the environment variable holding its key, and whether to use web search. For Claude, `max_searches` caps the web searches per answer (10 by default). |
| `runs_per_prompt` | Ask each prompt this many times. Answers vary, so more runs give a steadier number at more cost. |
| `analysis` | The model that interprets the answers. Set `enabled` to `false` to write the report by rule, or `judge_branded` to `false` to skip judging the answers to prompts that name your brand. |
| `report` | `prepared_by`, `contact`, `confidential`, and how many competitors get a column in the prompt table |

### How it works

**Counting is done by rules.** Whether an answer names a brand, and which brand it names first, are exact string questions. The same answers always give the same numbers, and every number traces to a row in the workbook.

| Number | How it's counted |
|---|---|
| AI appearance rate | Counted responses whose answer text names the brand, over all counted responses |
| Times named first | Responses where the brand is the earliest of the tracked brands in the text |
| Missed responses | Counted responses that don't name the brand |
| Competitor mentions | The same count for each competitor, with a second figure that leaves out prompts naming that competitor |
| Cited sources | Domains the assistants cited, how often when the brand was missing, how many answers name the site itself, which assistants cite it and which pages. A site cited often but rarely named is being used as a reference for who to recommend; the report says so and suggests what to do about it. |

A brand that appears only in a cited source, and not in the answer text, is not counted as a mention.

**Branded answers are judged, not counted.** A prompt that names your brand tells you nothing about visibility, but its answers are what a buyer reads when they look you up. A second call judges each of those answers: whether the assistant knows the brand, the impression it leaves, the strengths and concerns it states, the price it quotes, the products it steers the buyer to, and the factual claims worth checking. The model can't tell whether a claim is true, so claims are listed for you to confirm. A price or figure the judge quotes that isn't in the answer is dropped. The report shows this as "When buyers ask about the brand by name", and the workbook has a `Branded answers` sheet.

**Who is named instead.** The interpretation also lists, per prompt, the products the answers recommend, including ones you don't track as competitors. Each name is kept only if an answer to that prompt contains it, and the count beside it is computed from the answers.

**Interpretation is done by a model.** How the brand was described, and what the pattern across answers means, need judgment. One call sends every answer and the computed numbers to Claude, which writes the headline, the alert, the three insight paragraphs and a note on each answer.

**The narrative is then checked by rules.** Every figure the model states must appear in the computed numbers or in an answer. A paragraph containing a figure that can't be found is replaced by a rule-written one, and the methodology note says which. If no model is available, the whole narrative is written by rule and the report still works.

**The report says how sure it is.** Intervals resample prompts, keeping engines and repeated answers to each prompt together. The report states coverage and the limits of the observed sample; narrow bounds do not establish certainty.

### Which models are asked

| Assistant | API | Default model | Web search |
|---|---|---|---|
| ChatGPT | OpenAI Responses API | `gpt-6.2-astra` | `web_search` tool |
| Claude | Anthropic Messages API, through the official SDK | `claude-opus-5-5` | `web_search_20260209` tool, up to 10 searches per answer (`max_searches`) |
| Gemini | Google `generateContent` | `gemini-4-hydrogen` | `google_search` grounding |

Change the models in the config. For Claude, server-side refusal fallbacks are on: if a safety classifier declines, the API retries on a fallback model in the same call, and the model that actually answered is recorded with the response.

### Track it over time

```
python -m aeo_geo_check visibility run --min-appearance-rate 0.3
python -m aeo_geo_check visibility-compare --results workspace/visibility/<new>/results.json --baseline workspace/visibility/<old>/results.json
```

The first command exits with status 1 when the appearance rate is below the minimum, so a scheduled run can raise an alarm. Keep the dated result folders: `visibility-compare` reports owned-domain citation rates, prompt-cluster uncertainty and what changed between two comparable runs. It refuses two runs that differ in brand, prompts, engines, models, search settings or repeat counts.

### What to know before trusting a number

- **APIs are not the apps.** The ChatGPT, Claude and Gemini apps can answer differently from their APIs: different system prompts, personalisation, location and search behaviour. This measures the API.
- **Answers vary.** One run per prompt is a snapshot. Use `runs_per_prompt` of 3 or more before drawing conclusions from small differences.
- **Name matching is literal.** A brand whose name is a common word ("Dock", "Notion") will match unrelated uses of that word. Check the workbook, and prefer distinctive aliases and domains.
- **A citation is not a mention.** Prompts that name your brand are left out of the counts, so citations of your own site in those answers, such as help-centre articles cited for a setup question, don't raise the appearance rate.
- **Being named is not being recommended.** The count says the brand appeared. The model's note on each answer says how it was described, and that note is a judgment, not a count.
- **It costs money.** Each prompt on each engine is a paid call, most with web search. Ten prompts on three engines is 30 calls plus one to interpret them. `--dry-run` shows the plan, and `--max-calls` (200 by default) refuses a bigger run. `--prompts 3,20-25` asks only those prompts and writes the report to its own folder, which is the cheap way to try new prompts. `report --results <main> --merge <other>` then adds those prompts and answers to an earlier run and interprets the combined set again.

## Readiness audit

It asks four questions of a page and scores each:

| Question | Points | Checks |
|---|---|---|
| **Access:** can AI crawlers and agents fetch the page and quote it? | 30 | AI search and user agents allowed in `robots.txt` (10), no `noindex` or snippet restrictions (8), content present without JavaScript (4), links a crawler can follow (4), a sitemap a crawler can find (4) |
| **Answers:** is the content shaped so an answer engine can lift and cite it? | 40 | Sections open with a direct answer (8), one `h1` with section headings (6), questions asked and answered (6), lists or tables (4), claims backed by figures and sources (4), structured data matches the visible page (4), page metadata (3), articles dated and attributed (3), well-formed `llms.txt` (2) |
| **Identity:** can an agent tell who is behind the page? | 10 | Organization data with name, URL and links to official profiles (10) |
| **Catalog:** can an agent read what is for sale, at what price? | 20 | Product data with price, currency and availability (15), identifier, brand, image and description (5) |

### Run it

```sh
python -m aeo_geo_check audit https://example.com
python -m aeo_geo_check audit https://shop.example/item --expect product
python -m aeo_geo_check audit https://example.com/a https://example.com/b --min-score 70
python -m aeo_geo_check audit https://example.com --json
python -m aeo_geo_check audit https://example.com --as OAI-SearchBot
python -m aeo_geo_check audit https://example.com --assistants
python -m aeo_geo_check audit https://example.com --sitemap https://example.com/files/sitemapindex.xml
```

Output for `https://example.com`:

```
Agent readiness for https://example.com: 28/100

Access: 18/30
  [PASS] AI search and user agents can fetch the page (10): No robots.txt, so nothing is blocked.
  [PASS] Page can be indexed and quoted (8): No noindex or snippet restrictions.
  [FAIL] Content readable without JavaScript (4): Only 25 words of text in the server's HTML.
  [FAIL] Links a crawler can follow (4): 0 links to other pages on the site in the server's HTML (expected at least 3).
  [FAIL] A crawler can find the sitemap (4): No sitemap found.
Answers: 0/25
  [FAIL] Headings give the page a clear structure (6): 0 h1 headings (expected 1); 0 section headings (expected at least 2)
  [FAIL] Questions are asked and answered (6): No FAQPage, QAPage or HowTo data, and 0 question headings.
  [ N/A] Sections open with a direct answer (8): No sections to judge.
  [FAIL] Lists or tables that can be lifted (4): No list with 3 or more items, and no table.
  [FAIL] Claims backed by figures and sources (4): No links to outside sources; 0 figures (expected at least 3).
  [ N/A] Structured data matches the visible page (4): No FAQ or product data to compare.
  [FAIL] Page metadata (3): No meta description; no canonical link; no og:title.
  [FAIL] llms.txt (2): No llms.txt.
  [ N/A] Articles are dated and attributed (3): Not an article.
Identity: 0/10
  [FAIL] Organization identity (10): No Organization structured data.
Catalog: not applicable
  [ N/A] Products readable by agents (15): Not a product page.
  [ N/A] Product detail for matching and comparison (5): Not a product page.

Fix next:
  1. (+10) Add Organization structured data with name, url and sameAs.
  2. (+6) Use one h1 for the page topic and h2/h3 headings for each section.
  3. (+6) Phrase section headings as the questions people ask and answer each directly underneath, or add FAQPage structured data.
```

### How each check works

Each check is one rule applied to the HTML the server returns, plus `robots.txt`, `llms.txt` and `sitemap.xml` from the site's root.

#### Access

| Check | Passes when | Why it matters |
|---|---|---|
| AI search and user agents can fetch the page | `robots.txt` allows the page for every search crawler (`OAI-SearchBot`, `Claude-SearchBot`, `PerplexityBot`, `Googlebot`, `Bingbot`) and every user-triggered agent (`ChatGPT-User`, `Claude-User`, `Perplexity-User`). No `robots.txt` counts as allowed. OpenAI and Perplexity say their user-triggered fetches may not follow `robots.txt`, so a block there states a preference more than it enforces one. | An engine that can't fetch a page can't cite it. `Googlebot` and `Bingbot` are included because Google's and Microsoft's AI answers draw on their search indexes. |
| Page can be indexed and quoted | Neither the robots meta tag nor the `X-Robots-Tag` header contains `noindex`, `nosnippet`, `none` or `max-snippet:0`. | These directives tell an engine to leave the page out or not to quote it, which removes it from answers even when it can be fetched. |
| Content readable without JavaScript | The server's HTML has at least 100 words of visible text. Text inside `script`, `style`, `noscript`, `template` and `svg` isn't counted. | Most AI crawlers don't run JavaScript. A page that builds its content in the browser reaches them empty. The threshold is low on purpose: it catches empty shells, not thin pages. |
| Links a crawler can follow | The server's HTML has at least 3 links to other pages on the same site. Links to the page itself, to other sites, and `#`, `mailto:` and `tel:` links don't count. | Google and Bing accept submitted pages. OpenAI's, Anthropic's and Perplexity's crawlers have no such console, so they find pages by following links. A page with none is a dead end. |
| A crawler can find the sitemap | `robots.txt` has a `Sitemap:` line, or `/sitemap.xml` contains a `urlset` or `sitemapindex`. A sitemap kept at another address and passed with `--sitemap` fails unless `robots.txt` declares it. | A sitemap only helps a crawler that knows where it is. One submitted to Google and Bing by hand, and declared nowhere, doesn't exist for every other crawler. |

#### Answers

| Check | Passes when | Why it matters |
|---|---|---|
| Headings give the page a clear structure | Exactly one `h1`, and at least two `h2` or `h3` headings. | Answer engines lift passages, not pages. Headings tell them where a passage starts and what it's about. |
| Questions are asked and answered | The page has `FAQPage`, `QAPage` or `HowTo` structured data, with a name and answer text for every question, or at least two `h2`/`h3` headings that end in "?" or start with a question word (how, what, why, when, where, which, who, can, does, do, is, are, should). | People ask assistants questions. A page that states the question and answers it underneath is the easiest kind to match and quote. |
| Sections open with a direct answer | Looks at the first block of text under each `h2`/`h3`. Passes when at least half of them are 8 to 80 words long. If the page has question headings, only those sections are judged. Not applicable to a page with no sections. | An answer engine quotes the passage right under the heading. A short answer first, with the detail after it, can be lifted whole. A 300-word run-up can't. |
| Lists or tables that can be lifted | The page has at least 3 list items, or a table with at least 2 rows. | Steps and comparisons are quoted as lists and tables, and are much easier to lift when the page already has them in that form. |
| Claims backed by figures and sources | The text has at least 3 figures, and at least one link to another site. If the page has a `main` or `article` element, only links inside it count. Not applicable to product pages. | The research that named GEO tested ways of rewriting content and reported that adding citations and statistics were among the changes that raised visibility in generative answers. Links in the footer don't count as citing a source. |
| Structured data matches the visible page | Every FAQ question name and every product name in the structured data also appears in the visible text. Not applicable when the page has neither. | Google's guidance for its AI features says structured data must match the visible text. Markup that describes content the visitor can't see doesn't meet that bar. |
| Page metadata | Title, meta description, canonical link, `og:title` and the `lang` attribute on `html` are all present, and the description doesn't just repeat the title. A differing `og:title` is noted. | These tell an engine what the page is, which URL is the real one and what language it's in. |
| `llms.txt` | `/llms.txt` exists, its first line is a `# Title`, and it has at least one `[title](url)` link. | The file is a short guide to a site written for language models. An empty or malformed one gives them nothing to follow. It carries the fewest points because adoption is uneven: Google says its AI features need no new machine-readable files. |
| Articles are dated and attributed | Applies only to pages with Article structured data or an `og:type` of article. Passes when there's a publication or modification date and an author, in the structured data or in meta tags. | Engines prefer sources they can date and attribute, and a stale or anonymous article is less likely to be cited. |

#### Identity

| Check | Passes when | Why it matters |
|---|---|---|
| Organization identity | The page has Organization structured data (or `Corporation`, `LocalBusiness`, `OnlineStore`, `Brand`) with `name`, `url` and `sameAs`. | `sameAs` links to official profiles let an agent confirm the brand is who it says it is, and connect the page to what it already knows about the brand. |

#### Catalog

Both checks apply only to product pages.

| Check | Passes when | Why it matters |
|---|---|---|
| Products readable by agents | Every Product has an offer with `price`, `priceCurrency` and `availability`. A price range (`AggregateOffer`) needs `lowPrice` and `priceCurrency`. | An agent comparing or buying needs the price and whether the item is in stock, as data and not as text in the page. |
| Product detail for matching and comparison | Every Product has an identifier (`sku`, `mpn` or a `gtin`), plus `brand`, `image` and `description`. Ratings, return policy and shipping details are reported when found but aren't required. | Identifiers let an agent recognise the same product across sellers, which is what makes a price comparison possible. |

Structured data means JSON-LD. Blocks that aren't valid JSON are skipped.

### How the score works

**Checks that don't apply are left out.** A blog post isn't marked down for having no price, and a product page isn't marked down for having no author. The score is the share of the applicable points that were earned, out of 100.

**A product page is detected, or declared.** The catalog checks apply when the page has Product structured data or an `og:type` of product. A product page with neither looks like any other page, so pass `--expect product` to make missing product data a failure.

**AI agents are split into three groups.** Blocking a search crawler (such as `OAI-SearchBot` or `PerplexityBot`) or a user-triggered agent (such as `ChatGPT-User`) removes the page from AI answers, so it fails the check. Blocking a training crawler (such as `GPTBot`) is a policy choice. It's reported and not scored.

**"Fix next" is ordered by points.** The report ends with the three failed checks worth the most, each with what to change.

### Readiness by assistant

`--assistants` adds one row per assistant, because being ready for one doesn't mean being ready for all. Each depends on its own crawlers:

| Assistant | Search crawler (builds the index its answers come from) | Live fetch for a user | Training |
|---|---|---|---|
| ChatGPT | `OAI-SearchBot` | `ChatGPT-User` | `GPTBot` |
| Gemini and Google AI answers | `Googlebot` | | `Google-Extended` also controls grounding in the Gemini app |
| Claude | `Claude-SearchBot` | `Claude-User` | `ClaudeBot` |
| Perplexity | `PerplexityBot` | `Perplexity-User` | |
| Microsoft Copilot | `Bingbot` | | |

For each one the tool reads `robots.txt` and the page's indexing directives, and fetches the page once more under that search crawler's name to count the words it is served. The result is one of four:

| Status | Meaning |
|---|---|
| `READY` | The search crawler may crawl the page and is served its content. |
| `LIMITED` | The page can be indexed, but something holds it back: the crawler is served a near-empty page, snippet restrictions stop it being quoted, the live-fetch agent is blocked, or `Google-Extended` is blocked. |
| `UNCONFIRMED` | Nothing blocks the crawler, but the request made under its name got a near-empty page and the crawler runs JavaScript. Only `Googlebot` is treated this way. Confirm with URL Inspection in Google Search Console. |
| `BLOCKED` | `robots.txt` blocks the search crawler, the page says `noindex`, or the fetch failed. The page can't appear in that assistant's answers. |

A blocked training crawler never changes the status. It is shown as a note, since it keeps a page out of training and not out of answers.

```
By assistant:
  [      READY] ChatGPT: OAI-SearchBot may crawl it and is served 1842 words.
  [UNCONFIRMED] Gemini and Google AI answers: a request naming Googlebot was served only 0 words, but Googlebot runs JavaScript and is often verified by address; confirm with the search engine's own URL inspection tool.
  [      READY] Claude: Claude-SearchBot may crawl it and is served 1842 words.
  [      READY] Perplexity: PerplexityBot may crawl it and is served 1842 words.
  [      READY] Microsoft Copilot: Bingbot may crawl it and is served 1842 words.
```

That output is from a help-centre article on a hosted platform that pre-renders pages for the crawlers it recognises by name.

### See what a crawler is served

Some sites send AI crawlers a different page from the one a browser gets. Many JavaScript applications serve crawlers a pre-rendered copy, and some sites serve them less. By default the tool identifies as itself, so on such a site it audits a page no crawler receives.

```
python -m aeo_geo_check audit https://example.com/help/article --as OAI-SearchBot
```

`--as` takes any crawler name from the list in `src/aeo_geo_check/audit/core.py` and sends it on every request, including the ones for `robots.txt`, `llms.txt` and the sitemap. Run the audit both ways and compare. A page that scores well as a crawler and badly by default depends on the site recognising each crawler by name, so a new or unlisted agent gets the empty version.

The request carries the crawler's name, which is what sites usually match on. It isn't the vendor's exact header and doesn't come from the vendor's network, so a site that verifies crawlers by IP address will treat it as an ordinary visitor.

### Use it as a monitor

`--min-score` makes the command exit with status 1 when any page scores below the threshold, so it can run on a schedule or in a release pipeline and catch a regression, such as a `robots.txt` change that blocks AI search crawlers. `--json` gives the full report for dashboards. With several URLs on one site, `robots.txt`, `llms.txt` and the sitemap are fetched once.

## Site audits and task evaluations

The [site audit workflow](docs/site-audits.md) runs the readiness checks across a bounded crawl of one or more sites, such as a marketing site and its help centre:

```sh
mkdir -p workspace/config
cp examples/site.json workspace/config/site.json
# Set your website and help-centre roots in the local config.
aeo-geo site --config workspace/config/site.json --output workspace/audits/baseline
```

It keeps the response evidence for every page, tells apart pages that were missing, blocked or couldn't be fetched, finds error pages served with a success status (including a sitemap address that returns a web page), applies rules per page type, and groups recommendations that come from a shared template. It also fetches every page again as the named AI crawlers and flags pages where they are served less text or fewer links, then follows the links a crawler is served from each home page to show which pages it can reach and in how many clicks, and whether the sites link to each other. Runs can be replayed offline from snapshots and compared. A check that couldn't be decided stays unknown, and the weights are heuristics, not predictions of citation.

![Sample site audit](docs/site-audit-sample.png)

*The top of a sample site audit, for two made-up sites. The help centre serves crawlers its articles without navigation links and its home page as an empty shell, so a crawler following links from the home page reaches one of its seven pages, and with no sitemap it has no other way in.*

`aeo-geo evaluate` drafts tasks from the captured pages for a person to review, and then scores a model's extracted fields and supporting quotes against them. It scores nothing until the references are reviewed and pinned to a snapshot. Site profiles, page snapshots and customer-specific task labels stay out of Git.

## Findability, facts and cited pages

Three checks that join the audit to what assistants actually say.

### Was the right page found?

Asking whether assistants name you misses a narrower question: when someone asks how to do something your help centre explains, do they find that article? Give a visibility prompt the page that should answer it, and the report adds a table of what each answer cited: the expected page, another page of yours, your site without a page address (Gemini gives only the site), your name without a citation, or nothing.

```json
{"text": "How do I connect Northwind to Salesforce?", "expect": "https://help.northwind.example/kb/salesforce"}
```

`draft-questions` writes a first draft of these from a site audit, one per help article, with the article expected:

```sh
aeo-geo draft-questions --audit workspace/audits/baseline/report.json --brand "Northwind" --out workspace/config/doc-questions.json
```

The drafts come from page titles ("Northwind - Slack Integration" becomes "How do I set up the Slack integration in Northwind?"), so edit each into the words a user would type and delete the ones nobody would ask, then add them to the prompts in your visibility config. The results also go to `findability.json`. Prompts without `expect` are unchanged, so earlier runs still compare.

### Brand facts

When your site is silent on a fact buyers ask about, assistants answer from marketplace listings, price trackers and reviews, and often contradict each other. `facts` reads the pages a site audit captured, finds sentences that state each fact, and says whether crawlers can reach those pages and are served them in full. Given a visibility run, it puts what the assistants said about each fact next to it, with the sites they cited.

```sh
aeo-geo facts --audit workspace/audits/baseline/report.json --results workspace/visibility/<run>/results.json
```

The default facts are pricing model, free trial, integrations, supported file formats, and security and compliance. Pass `--facts` with a JSON list of `{"name": ..., "patterns": [...]}` for your own. Facts are matched by pattern, sentence by sentence, so a menu item reading "Pricing" doesn't count, and blog posts and customer stories are left out. A match says the subject is covered, not that the statement is right: read the excerpts.

### Cited pages

A few list articles and comparison pages feed most answers to "best tools for X". `cited-pages` takes the pages cited in a visibility run's answers to questions that don't name you, fetches the most cited, and checks whether each mentions you and which tracked competitors it names. A page cited in dozens of answers that never mentions you is a specific target for outreach, or for a page of your own.

```sh
aeo-geo cited-pages --results workspace/visibility/<run>/results.json --top 20
```

It writes `cited-pages.html`, `.json` and `.csv` next to the run. The pages are fetched now, after the answers were given, so they may have changed. A page that needs JavaScript to show its text, a PDF, or a page that refuses the request is marked unknown, not "doesn't mention". Gemini's citations name only the site, so they count towards sites, not pages.

## Design choices

**The audit uses fixed rules, no model.** Every check is deterministic, so the same page always gets the same score and a failure points to one specific thing to fix. A model would add cost and variation without making these checks better.

**Models only where judgment is needed.** The readiness audit uses none. Whether the brand is actually named when someone asks an assistant is measured live by the visibility tracker, which uses a model only to interpret answers and checks every figure that model states against the counts. Whether an answer under a heading is correct and complete is what the task evaluation measures, against references a person has reviewed.

**The server's HTML is what counts.** The tool reads what a crawler without JavaScript receives. Content and structured data added later in the browser are treated as missing, because for most AI crawlers they are.

**Wrong files are not accepted.** A site that answers `/llms.txt` or `/robots.txt` with its "not found" web page isn't credited with having the file.

**The weights are opinions.** Access and answer structure carry the most points, because a page that can't be fetched or quoted can't be recommended, whatever else it does well.

## Where the rules come from

- **Which crawler feeds which assistant, and what `Google-Extended` controls:** the same vendor documentation as the crawler names below. Google's page says `Google-Extended` governs training and grounding for Gemini and has no effect on Google Search.
- **Crawler names and what each does:** the crawler documentation from [OpenAI](https://developers.openai.com/api/docs/bots), [Anthropic](https://support.claude.com/en/articles/8896518-does-anthropic-crawl-data-from-the-web-and-how-can-site-owners-block-the-crawler), [Perplexity](https://docs.perplexity.ai/guides/bots) and [Google](https://developers.google.com/search/docs/crawling-indexing/google-common-crawlers), checked in November 2026.
- **Indexing, snippets, text content and matching structured data:** Google's guidance on [AI features and your website](https://developers.google.com/search/docs/appearance/ai-features). It says a page needs to be indexed and eligible for a snippet, with important content as text and structured data that matches what's visible.
- **Figures and sources:** [GEO: Generative Engine Optimization](https://arxiv.org/abs/2311.09735) (Aggarwal et al., KDD 2024), which reports visibility gains of up to 40% in generative engine responses and notes that what works varies by domain.
- **Direct answers, question headings, lists and tables:** common answer engine optimization practice. These rest on practitioner experience more than published measurement, and their thresholds are judgment calls.

## Limits of the readiness audit

- The per-assistant rows say whether a page can be crawled and what it is served. They don't say whether the assistant will cite it. Assistants also draw on other search indexes that their documentation doesn't fully list.
- The per-assistant fetch has the same weakness as `--as`: it sends the crawler's name from an ordinary address, so a site that verifies crawlers by address serves it the ordinary page.
- The readiness check measures readiness, not results. To measure results, use the [AI visibility tracker](#ai-visibility-tracker).
- It doesn't check whether an agent can complete a purchase: no checkout, cart or agent payment protocol is tested.
- It reads one page at a time and doesn't crawl. Organization data that only appears on the home page won't be found on a product page.
- The heading, question, direct-answer and evidence checks are heuristics about shape. They can't tell a good answer from a bad one, a relevant figure from a phone number, or a real source from any other outside link.
- The direct-answer check measures the first block of text under a heading. On pages built from nested `div`s, that block may not be the paragraph a reader sees first.
- It only reads JSON-LD structured data, not microdata or RDFa.
- By default it identifies itself as `aeo-geo-check`. Use `--as` for a site that serves AI crawlers different content. A site that blocks crawlers at a firewall and not in `robots.txt`, or verifies them by IP address, can't be checked from outside.
- The list of AI agents in `src/aeo_geo_check/audit/core.py` changes as vendors rename their crawlers. Check it against their documentation.

## Repository layout

```text
src/aeo_geo_check/
  audit/          # page checks, site discovery, crawler views, error pages, brand facts and reports
  visibility/     # provider calls, visibility reports, run comparisons, expected pages and cited pages
  evaluation/     # task drafting, prompt export and field/quote scoring
  resources/      # packaged offline demo data
  cli.py          # the aeo-geo command
examples/         # sample site, visibility and environment configuration
requirements/     # optional dependency list
tests/            # automated checks
docs/             # workflow guides, sample reports and the roadmap (docs/roadmap.md)
workspace/        # ignored: local configuration, tasks and generated reports
```

Local configuration and every generated file go under `workspace/`, which Git ignores. API keys go in `.env` at the working-directory root, also ignored.

## Tests

```
python -m unittest discover -s tests
```
