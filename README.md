# agent-readiness-check

Checks whether a website is readable and usable by AI agents.

AI assistants now read, compare and buy on people's behalf. A site built only for human visitors is often invisible or unusable to them. This tool runs six checks on a page and gives a score out of 100.

## What it checks

| Check | Points | What passes |
|---|---|---|
| AI agents can fetch the page | 25 | `robots.txt` doesn't block the main AI crawlers and agents |
| Products readable by agents | 25 | Product structured data with price, currency and availability |
| Organization identity | 20 | Organization structured data with name, URL and links to its other profiles |
| Page metadata | 10 | Title, description, canonical link and `og:title` |
| Sitemap | 10 | A sitemap is declared or present |
| `llms.txt` | 10 | The site publishes an `llms.txt` file |

## Run it

Python 3.10 or later. No dependencies.

```
python agent_readiness.py https://example.com
python agent_readiness.py https://example.com --json
```

Example output:

```
Agent readiness for https://example.com: 45/100

[PASS] AI agents can fetch the page (25): All listed AI agents may fetch the page.
[FAIL] Products readable by agents (25): No Product structured data on this page.
[FAIL] Organization identity (20): No Organization structured data.
[PASS] Page metadata (10): Title, description, canonical and og:title present.
[PASS] Sitemap (10): Sitemap found.
[FAIL] llms.txt (10): No llms.txt.
```

## Design choices

**Fixed rules, no model.** Every check is deterministic, so the same site always gets the same score and a failure points to one specific thing to fix. A model would add cost and variation without making these checks better.

**Where a model would help.** Judging whether a returns policy is clear enough for an agent to act on, or whether product descriptions answer the questions buyers ask, needs judgment. Those checks belong in a second layer, with their own evaluation set, and are not in this version.

**The weights are opinions.** Access and product data carry the most points, because an agent that can't fetch a page or read a price can't do anything else.

## Limits

- It reads one page. It doesn't crawl the site.
- It reads the HTML the server returns. Structured data added later by JavaScript is missed.
- The list of AI agents in `agent_readiness.py` changes as vendors rename their crawlers. Check it against their documentation.

## Tests

```
python -m unittest discover -s tests
```
