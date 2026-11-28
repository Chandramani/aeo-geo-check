# agent-readiness-check

Checks whether a web page can be found, quoted and acted on by AI agents.

People now ask an assistant instead of searching, and assistants read, compare and buy on their behalf. A page built only for human visitors and classic search is often invisible or unusable to them. This tool audits a page for generative and answer engine optimization (GEO and AEO) and for agent commerce, and says what to fix first.

It asks four questions and scores each:

| Question | Points | Checks |
|---|---|---|
| **Access:** can AI crawlers and agents fetch the page and quote it? | 35 | AI search and user agents allowed in `robots.txt` (15), no `noindex` or snippet restrictions (10), content present without JavaScript (5), sitemap (5) |
| **Answers:** is the content shaped so an answer engine can lift and cite it? | 35 | One `h1` with section headings (10), questions asked and answered (10), page metadata (5), well-formed `llms.txt` (5), articles dated and attributed (5) |
| **Identity:** can an agent tell who is behind the page? | 10 | Organization data with name, URL and links to official profiles (10) |
| **Catalog:** can an agent read what is for sale, at what price? | 20 | Product data with price, currency and availability (15), identifier, brand, image and description (5) |

## Run it

Python 3.10 or later. No dependencies.

```
python agent_readiness.py https://example.com
python agent_readiness.py https://shop.example/item --expect product
python agent_readiness.py https://example.com/a https://example.com/b --min-score 70
python agent_readiness.py https://example.com --json
```

Output for `https://example.com`:

```
Agent readiness for https://example.com: 33/100

Access: 25/35
  [PASS] AI search and user agents can fetch the page (15): No robots.txt, so nothing is blocked.
  [PASS] Page can be indexed and quoted (10): No noindex or snippet restrictions.
  [FAIL] Content readable without JavaScript (5): Only 25 words of text in the server's HTML.
  [FAIL] Sitemap (5): No sitemap found.
Answers: 0/30
  [FAIL] Headings give the page a clear structure (10): 0 h1 headings (expected 1); 0 section headings (expected at least 2)
  [FAIL] Questions are asked and answered (10): No FAQPage, QAPage or HowTo data, and 0 question headings.
  [FAIL] Page metadata (5): Missing: meta description, canonical link, og:title
  [FAIL] llms.txt (5): No llms.txt.
  [ N/A] Articles are dated and attributed (5): Not an article.
Identity: 0/10
  [FAIL] Organization identity (10): No Organization structured data.
Catalog: not applicable
  [ N/A] Products readable by agents (15): Not a product page.
  [ N/A] Product detail for matching and comparison (5): Not a product page.

Fix next:
  1. (+10) Use one h1 for the page topic and h2/h3 headings for each section.
  2. (+10) Phrase section headings as the questions people ask and answer each directly underneath, or add FAQPage structured data.
  3. (+10) Add Organization structured data with name, url and sameAs.
```

## How the score works

**Checks that don't apply are left out.** A blog post isn't marked down for having no price, and a product page isn't marked down for having no author. The score is the share of the applicable points that were earned, out of 100.

**A product page is detected, or declared.** The catalog checks apply when the page has Product structured data or an `og:type` of product. A product page with neither looks like any other page, so pass `--expect product` to make missing product data a failure.

**AI agents are split into three groups.** Blocking a search crawler (such as `OAI-SearchBot` or `PerplexityBot`) or a user-triggered agent (such as `ChatGPT-User`) removes the page from AI answers, so it fails the check. Blocking a training crawler (such as `GPTBot`) is a policy choice. It's reported and not scored.

**"Fix next" is ordered by points.** The report ends with the three failed checks worth the most, each with what to change.

## Use it as a monitor

`--min-score` makes the command exit with status 1 when any page scores below the threshold, so it can run on a schedule or in a release pipeline and catch a regression, such as a `robots.txt` change that blocks AI search crawlers. `--json` gives the full report for dashboards. With several URLs on one site, `robots.txt`, `llms.txt` and the sitemap are fetched once.

## Design choices

**Fixed rules, no model.** Every check is deterministic, so the same page always gets the same score and a failure points to one specific thing to fix. A model would add cost and variation without making these checks better.

**Where a model would help.** Whether an answer under a heading is correct and complete, whether a returns policy is clear enough to act on, and whether the brand is actually recommended when someone asks an assistant, all need judgment or live measurement. Those belong in a second layer with their own evaluation set, and are not in this version.

**The server's HTML is what counts.** The tool reads what a crawler without JavaScript receives. Content and structured data added later in the browser are treated as missing, because for most AI crawlers they are.

**Wrong files are not accepted.** A site that answers `/llms.txt` or `/robots.txt` with its "not found" web page isn't credited with having the file.

**The weights are opinions.** Access and answer structure carry the most points, because a page that can't be fetched or quoted can't be recommended, whatever else it does well.

## Limits

- It measures readiness, not results. It doesn't ask any assistant whether the brand is cited or recommended.
- It doesn't check whether an agent can complete a purchase: no checkout, cart or agent payment protocol is tested.
- It reads one page at a time and doesn't crawl. Organization data that only appears on the home page won't be found on a product page.
- The heading and question checks are heuristics about shape. They can't tell a good answer from a bad one.
- It only reads JSON-LD structured data, not microdata or RDFa.
- It identifies itself as `agent-readiness-check`. A site that serves AI crawlers different content, or blocks them at a firewall and not in `robots.txt`, will look fine here.
- The list of AI agents in `agent_readiness.py` changes as vendors rename their crawlers. Check it against their documentation.

## Tests

```
python -m unittest discover -s tests
```
