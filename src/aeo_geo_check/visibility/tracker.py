"""Measure how often AI assistants mention a brand, and report on it.

The readiness check (aeo-geo audit) asks whether a page could be cited.
This asks whether the brand is: it puts the questions buyers ask to ChatGPT,
Claude and Gemini, keeps every answer, counts where the brand and its
competitors appear, and writes a one-page report plus a workbook of the answers.

    python -m aeo_geo_check visibility demo                                   # sample report, no keys needed
    python -m aeo_geo_check visibility run --config workspace/config/visibility.json --dry-run
    python -m aeo_geo_check visibility run --config workspace/config/visibility.json
    python -m aeo_geo_check visibility report --results workspace/visibility/<run>/results.json

How it is put together:

- Counting is done by rules. Whether an answer names a brand, and which brand it
  names first, are exact string questions, so the same answers always give the
  same numbers and every number can be traced to a row in the workbook.
- Interpretation is done by a model. How the brand was described, and what the
  pattern across answers means, need judgment. One model call reads every answer
  and the computed numbers and writes the narrative.
- The narrative is then checked by rules. Any figure it states must appear in
  the computed numbers or in an answer. A paragraph with a figure that can't be
  found is replaced by a rule-written one, and the report says so.

API keys are read from environment variables or a .env file, never from the
config file. See examples/visibility.json and examples/env.example.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlparse

PROVIDER_DEFAULTS = {
    "openai": {"model": "gpt-6.2-astra", "api_key_env": "OPENAI_API_KEY"},
    "anthropic": {"model": "claude-opus-5-5", "api_key_env": "ANTHROPIC_API_KEY"},
    "google": {"model": "gemini-4-hydrogen", "api_key_env": "GEMINI_API_KEY"},
}
TIMEOUT_SECONDS = 180


class ConfigError(ValueError):
    pass


class EngineError(RuntimeError):
    """An assistant's API could not give an answer. The message never contains a key."""


# ----------------------------------------------------------------- configuration

def load_env(path: str | Path = ".env") -> list[str]:
    """Read KEY=VALUE lines into the environment without overriding what is already set."""
    path = Path(path)
    loaded = []
    if not path.is_file():
        return loaded
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def load_config(path: str | Path) -> dict:
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"No config file at {path}. Copy examples/visibility.json and edit it.") from None
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}") from None
    return validate_config(config)


def validate_config(config: dict) -> dict:
    brand = config.get("brand") or {}
    if not brand.get("name"):
        raise ConfigError("brand.name is required.")
    for entry in [brand] + config.get("competitors", []):
        if not entry.get("name"):
            raise ConfigError("Every competitor needs a name.")
        entry.setdefault("aliases", [])
        entry.setdefault("domains", [])
    for competitor in config.setdefault("competitors", []):
        competitor.setdefault("group", "leader")
        if competitor["group"] not in ("leader", "peer"):
            raise ConfigError(f"{competitor['name']}: group must be \"leader\" or \"peer\".")
    prompts = config.get("prompts") or []
    if not prompts:
        raise ConfigError("At least one prompt is required.")
    # Prompts that name the brand are numbered last: they are asked and judged, but not counted.
    names_brand = [first_mention(p if isinstance(p, str) else str(p.get("text", "")), config["brand"]) is not None for p in prompts]
    prompts = [p for p, named in zip(prompts, names_brand) if not named] + [p for p, named in zip(prompts, names_brand) if named]
    # A prompt is a string, or {"text": ..., "dimension": ...} to say what kind of question it is.
    # "expect" names the page that should answer it; the key is kept only when given, so
    # results from before it existed still compare.
    config["prompts"] = [{"id": n, "text": p if isinstance(p, str) else p["text"],
                          "dimension": "" if isinstance(p, str) else str(p.get("dimension", "")).strip()}
                         | ({"expect": _expected(p["expect"])} if isinstance(p, dict) and p.get("expect") else {})
                         for n, p in enumerate(prompts, start=1)]
    if any(not p["text"].strip() for p in config["prompts"]):
        raise ConfigError("A prompt is empty.")
    repeated = [text for text, count in Counter(p["text"].strip().lower() for p in config["prompts"]).items() if count > 1]
    if repeated:
        raise ConfigError(f"The same prompt appears more than once: {repeated[0]!r}")
    engines = config.get("engines") or []
    if not engines:
        raise ConfigError("At least one engine is required.")
    labels = set()
    for engine in engines:
        provider = engine.get("provider")
        if provider not in PROVIDER_DEFAULTS:
            raise ConfigError(f"Engine provider must be one of {sorted(PROVIDER_DEFAULTS)}, not {provider!r}.")
        for key, value in PROVIDER_DEFAULTS[provider].items():
            engine.setdefault(key, value)
        engine.setdefault("label", provider)
        engine.setdefault("web_search", True)
        if engine["label"] in labels:
            raise ConfigError(f"Two engines are both labelled {engine['label']!r}.")
        labels.add(engine["label"])
        if any(secret in json.dumps(engine) for secret in ("sk-", "AIza")) or "api_key" in engine:
            raise ConfigError("Put API keys in the environment or a .env file, not in the config. "
                              "The config only names the variable, as api_key_env.")
    config.setdefault("runs_per_prompt", 1)
    if not 1 <= int(config["runs_per_prompt"]) <= 10:
        raise ConfigError("runs_per_prompt must be between 1 and 10.")
    analysis = config.setdefault("analysis", {})
    analysis.setdefault("enabled", True)
    for key, value in PROVIDER_DEFAULTS["anthropic"].items():
        analysis.setdefault(key, value)
    config.setdefault("report", {})
    return config


def _expected(value) -> list[str]:
    from aeo_geo_check.visibility.findability import expected_urls
    try:
        return expected_urls(value)
    except ValueError as error:
        raise ConfigError(str(error)) from None


def select_prompts(config: dict, spec: str) -> dict:
    """Keep only the prompts named in a spec such as "3,20-25". Prompts keep their numbers."""
    wanted = set()
    for part in filter(None, (piece.strip() for piece in spec.split(","))):
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        if not match:
            raise ConfigError(f"--prompts takes numbers and ranges such as 3,20-25, not {part!r}.")
        wanted.update(range(int(match[1]), int(match[2] or match[1]) + 1))
    unknown = sorted(wanted - {p["id"] for p in config["prompts"]})
    if unknown or not wanted:
        raise ConfigError(f"--prompts names prompts that are not in the config: {unknown}. It has 1 to {len(config['prompts'])}.")
    config["prompts"] = [p for p in config["prompts"] if p["id"] in wanted]
    return config


def merge_results(base: dict, extra: dict) -> dict:
    """Add another run's prompts and answers to a saved run. A prompt asked in both takes the newer answers."""
    if base["config"]["brand"]["name"] != extra["config"]["brand"]["name"]:
        raise ConfigError("The two result files are for different brands.")
    if [e["label"] for e in base["config"]["engines"]] != [e["label"] for e in extra["config"]["engines"]]:
        raise ConfigError("The two result files asked different engines, so their answers can't be counted together.")
    prompts = {p["id"]: p for p in base["config"]["prompts"]}
    for prompt in extra["config"]["prompts"]:
        clash = prompts.get(prompt["id"])
        if clash and clash["text"] != prompt["text"]:
            raise ConfigError(f"Prompt {prompt['id']} is a different question in the two files.")
        prompts[prompt["id"]] = prompt
    added = {p["id"] for p in extra["config"]["prompts"]}
    base["config"]["prompts"] = [prompts[number] for number in sorted(prompts)]
    base["responses"] = sorted([r for r in base["responses"] if r["prompt_id"] not in added] + extra["responses"],
                               key=lambda r: r["prompt_id"])      # stable, so the engine order within a prompt is kept
    base.setdefault("merged", []).append({"prompts": sorted(added), "asked": extra["created"]})
    base["analysis"] = None        # it described the answers before the merge
    return base


def planned_calls(config: dict) -> int:
    return len(config["prompts"]) * len(config["engines"]) * int(config["runs_per_prompt"])


# ----------------------------------------------------------- asking the assistants

def _post_json(url: str, headers: dict, body: dict) -> dict:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:300]
        raise EngineError(f"HTTP {error.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise EngineError(f"{type(error).__name__}: {error}") from None


def ask_openai(prompt: str, engine: dict, api_key: str) -> dict:
    """ChatGPT's model through the Responses API, with its web search tool."""
    body = {"model": engine["model"], "input": prompt}
    if engine["web_search"]:
        body["tools"] = [{"type": "web_search"}]
        body["include"] = ["web_search_call.action.sources"]
    data = _post_json("https://api.openai.com/v1/responses", {"Authorization": f"Bearer {api_key}"}, body)
    texts, sources = [], []
    for item in data.get("output", []):
        if item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    texts.append(part.get("text", ""))
                    sources += [{"url": a.get("url", ""), "title": a.get("title", "")}
                                for a in part.get("annotations", []) if a.get("type") == "url_citation"]
        elif item.get("type") == "web_search_call":
            sources += [{"url": s.get("url", ""), "title": s.get("title", "")}
                        for s in (item.get("action") or {}).get("sources") or [] if isinstance(s, dict)]
    return {"text": "\n".join(texts).strip(), "sources": sources, "model": data.get("model", engine["model"])}


def ask_google(prompt: str, engine: dict, api_key: str) -> dict:
    """Gemini through generateContent, grounded with Google Search."""
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if engine["web_search"]:
        body["tools"] = [{"google_search": {}}]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{engine['model']}:generateContent"
    data = _post_json(url, {"x-goog-api-key": api_key}, body)
    candidates = data.get("candidates") or [{}]
    parts = (candidates[0].get("content") or {}).get("parts") or []
    chunks = (candidates[0].get("groundingMetadata") or {}).get("groundingChunks") or []
    # Gemini returns a redirect address as the uri and the publisher's domain as the title.
    sources = [{"url": (c.get("web") or {}).get("uri", ""), "title": (c.get("web") or {}).get("title", "")} for c in chunks]
    return {"text": "\n".join(p.get("text", "") for p in parts).strip(), "sources": sources,
            "model": data.get("modelVersion", engine["model"])}


def ask_anthropic(prompt: str, engine: dict, api_key: str, client=None) -> dict:
    """Claude through the Messages API, with its web search tool."""
    if client is None:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)
    request = {"model": engine["model"], "max_tokens": 16000,
               # If a safety classifier declines, the API retries on a fallback model in the same
               # call. The model that actually answered is recorded with the response.
               "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    if engine["web_search"]:
        request["tools"] = [{"type": "web_search_20260209", "name": "web_search", "max_uses": engine.get("max_searches", 10)}]
    messages = [{"role": "user", "content": prompt}]
    response = client.beta.messages.create(messages=messages, **request)
    for _ in range(4):   # a long search turn can pause; sending it back resumes it
        if response.stop_reason != "pause_turn":
            break
        messages = [{"role": "user", "content": prompt}, {"role": "assistant", "content": response.content}]
        response = client.beta.messages.create(messages=messages, **request)
    if response.stop_reason == "refusal":
        raise EngineError("The model declined to answer.")
    texts, sources = [], []
    for block in response.content:
        kind = getattr(block, "type", "")
        if kind == "text":
            texts.append(block.text)
            sources += [{"url": getattr(c, "url", "") or "", "title": getattr(c, "title", "") or ""}
                        for c in getattr(block, "citations", None) or [] if getattr(c, "url", None)]
        elif kind == "web_search_tool_result" and isinstance(block.content, list):   # an error is an object, not a list
            sources += [{"url": getattr(r, "url", "") or "", "title": getattr(r, "title", "") or ""} for r in block.content]
    return {"text": "".join(texts).strip(), "sources": sources, "model": response.model}


PROVIDERS = {"openai": ask_openai, "anthropic": ask_anthropic, "google": ask_google}


def run(config: dict, ask=None, pause_seconds: float = 0.0, log=print) -> dict:
    """Ask every prompt of every engine and return the results, answers included."""
    responses = []
    for engine in config["engines"]:
        key = os.environ.get(engine["api_key_env"], "")
        for prompt in config["prompts"]:
            for attempt in range(1, int(config["runs_per_prompt"]) + 1):
                row = {"prompt_id": prompt["id"], "engine": engine["label"], "run": attempt,
                       "model": engine["model"], "text": "", "sources": [], "error": ""}
                try:
                    if ask is None and not key:
                        raise EngineError(f"{engine['api_key_env']} is not set.")
                    answer = ask(prompt["text"], engine) if ask else PROVIDERS[engine["provider"]](prompt["text"], engine, key)
                    row.update(text=answer["text"], sources=answer.get("sources", []), model=answer.get("model", engine["model"]))
                    if not row["text"]:
                        row["error"] = "The answer was empty."
                except EngineError as error:
                    row["error"] = str(error)
                except Exception as error:   # one failed call must not lose the rest of a paid run
                    row["error"] = f"{type(error).__name__}: {error}"
                responses.append(row)
                log(f"  {engine['label']:<10} prompt {prompt['id']:>2} run {attempt}: "
                    + (f"error: {row['error'][:80]}" if row["error"] else f"{len(row['text'].split())} words"))
                if pause_seconds:
                    time.sleep(pause_seconds)
    return {"created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "config": _public_config(config), "responses": responses, "analysis": None}


def _public_config(config: dict) -> dict:
    """The config as stored with the results: everything needed to rebuild the report, and no secrets."""
    return {key: config[key] for key in ("brand", "competitors", "prompts", "engines", "runs_per_prompt", "report")} | {
        "category": config.get("category", ""), "analysis": config.get("analysis", {})}


# ------------------------------------------------------------------------ counting

def _pattern(names: list[str]) -> re.Pattern | None:
    parts = [r"\s+".join(re.escape(word) for word in name.split()) for name in names if name and name.strip()]
    if not parts:
        return None
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(sorted(parts, key=len, reverse=True)) + r")(?![A-Za-z0-9])", re.I)


def first_mention(text: str, entry: dict) -> int | None:
    """Where a brand is first named in the text, or None. Names, aliases and domains all count."""
    pattern = _pattern([entry["name"], *entry.get("aliases", []), *entry.get("domains", [])])
    match = pattern.search(text) if pattern else None
    return match.start() if match else None


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """The range the true rate plausibly lies in, given this many observations."""
    if not total:
        return 0.0, 0.0
    rate = successes / total
    centre = (rate + z * z / (2 * total)) / (1 + z * z / total)
    margin = z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return max(0.0, centre - margin), min(1.0, centre + margin)


def source_domain(source: dict) -> str:
    title = (source.get("title") or "").strip().lower()
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", title):   # Gemini gives the domain as the title
        return title.removeprefix("www.")
    return urlparse(source.get("url") or "").netloc.lower().removeprefix("www.")


def _compute_legacy(results: dict) -> dict:
    """Every number in the report, from the stored answers."""
    config = results["config"]
    brand, competitors = config["brand"], config["competitors"]
    tracked = [brand] + competitors
    engines = [engine["label"] for engine in config["engines"]]

    prompts = {}
    for prompt in config["prompts"]:
        prompts[prompt["id"]] = {
            "id": prompt["id"], "text": prompt["text"], "dimension": prompt.get("dimension", ""),
            "branded": first_mention(prompt["text"], brand) is not None,
            "names": [c["name"] for c in competitors if first_mention(prompt["text"], c) is not None],
            "cells": {label: {"answers": 0, "mentioned": 0, "first": 0, "errors": 0} for label in engines},
            "answers": 0, "named": {entry["name"]: 0 for entry in tracked}}   # answers naming each tracked brand

    rows = []
    for response in results["responses"]:
        prompt = prompts[response["prompt_id"]]
        cell = prompt["cells"][response["engine"]]
        positions = {entry["name"]: first_mention(response["text"], entry) for entry in tracked}
        named = sorted((name for name, position in positions.items() if position is not None), key=positions.get)
        row = dict(response, counted=not response["error"] and not prompt["branded"],
                   mentioned=brand["name"] in named, first=bool(named) and named[0] == brand["name"], brands=named)
        rows.append(row)
        if response["error"]:
            cell["errors"] += 1
            continue
        cell["answers"] += 1
        cell["mentioned"] += row["mentioned"]
        cell["first"] += row["first"]
        prompt["answers"] += 1
        for name in named:
            prompt["named"][name] += 1

    counted = [row for row in rows if row["counted"]]
    appeared = [row for row in counted if row["mentioned"]]
    counted_prompts = [p for p in prompts.values() if not p["branded"]]
    low, high = wilson_interval(len(appeared), len(counted))

    def tally(entry: dict) -> dict:
        naming = {p["id"] for p in counted_prompts if entry["name"] in p["names"]}
        hits = [row for row in counted if entry["name"] in row["brands"]]
        outside = [row for row in counted if row["prompt_id"] not in naming]
        return {"name": entry["name"], "group": entry.get("group", "brand"), "responses": len(hits),
                "rate": len(hits) / len(counted) if counted else 0.0,
                "prompts_naming_it": sorted(naming),
                "responses_excluding_those": sum(entry["name"] in row["brands"] for row in outside),
                "counted_excluding_those": len(outside)}

    dimensions = []
    for name in dict.fromkeys(p["dimension"] for p in counted_prompts if p["dimension"]):
        ids = [p["id"] for p in counted_prompts if p["dimension"] == name]
        rows_in = [row for row in counted if row["prompt_id"] in ids]
        hits = sum(row["mentioned"] for row in rows_in)
        dimensions.append({"dimension": name, "prompts": ids, "counted": len(rows_in), "appeared": hits,
                           "rate": hits / len(rows_in) if rows_in else 0.0})

    domains, when_missing = Counter(), Counter()
    cited_by, pages = {}, {}
    brand_domains = {d.lower().removeprefix("www.") for d in brand.get("domains", [])}
    brand_cited = 0
    for row in counted:
        found = {source_domain(source) for source in row["sources"]} - {""}
        domains.update(found)
        if not row["mentioned"]:
            when_missing.update(found)
        brand_cited += bool(found & brand_domains)
        for domain in found:
            cited_by.setdefault(domain, Counter())[row["engine"]] += 1
        for url in {source.get("url") or "" for source in row["sources"]}:
            host = urlparse(url).netloc.lower().removeprefix("www.")
            if host in found and urlparse(url).path.strip("/"):      # Gemini's redirect links carry no page address
                pages.setdefault(host, Counter())[urlparse(url).path.rstrip("/")] += 1

    def source_row(domain: str, count: int) -> dict:
        label = _pattern([domain.split(".")[-2] if "." in domain else domain])
        return {"domain": domain, "responses": count, "when_brand_missing": when_missing[domain],
                "named_in": sum(1 for row in counted if label.search(row["text"])),
                "by_engine": {e: cited_by[domain][e] for e in engines if cited_by[domain][e]},
                "pages": [{"path": path, "responses": n} for path, n in pages.get(domain, Counter()).most_common(3)],
                "tracked": next((c["name"] for c in [brand] + competitors
                                 if domain in {d.lower().removeprefix("www.") for d in c.get("domains", [])}), "")}

    return {
        "brand": brand["name"], "engines": engines, "runs_per_prompt": config["runs_per_prompt"],
        "counted": len(counted), "appeared": len(appeared), "missed": len(counted) - len(appeared),
        "appearance_rate": len(appeared) / len(counted) if counted else 0.0, "interval": (low, high),
        "listed_first": sum(row["first"] for row in counted),
        "prompts_counted": len(counted_prompts),
        "prompts_with_appearance": len({row["prompt_id"] for row in appeared}),
        "prompts_excluded": [p["id"] for p in prompts.values() if p["branded"]],
        "errors": sum(bool(row["error"]) for row in rows), "total_responses": len(rows),
        "brand_row": tally(brand), "competitors": sorted((tally(c) for c in competitors), key=lambda c: -c["responses"]),
        "by_engine": {label: {"counted": sum(r["engine"] == label for r in counted),
                              "appeared": sum(r["engine"] == label for r in appeared),
                              "first": sum(r["engine"] == label and r["first"] for r in counted)} for label in engines},
        "by_dimension": dimensions,
        "brand_domains": [d.lower().removeprefix("www.") for d in results["config"]["brand"].get("domains", [])],
        "prompts": list(prompts.values()), "rows": rows,
        "top_competitors": [c["name"] for c in sorted(competitors, key=lambda c: -sum(
            c["name"] in row["brands"] for row in counted))][:int(config.get("report", {}).get("competitor_columns", 3))],
        "sources": [source_row(domain, count) for domain, count in domains.most_common(15)],
        "brand_domain_cited": brand_cited,
    }


# ----------------------------------------------------------------- rule-written text

def compute(results: dict) -> dict:
    """Legacy counts plus explicit citation evidence and prompt-cluster uncertainty."""
    from aeo_geo_check.visibility.metrics import enrich
    metrics = _compute_legacy(results)
    metrics['visibility_evidence'] = enrich(results, metrics)
    metrics['interval_method'] = 'prompt_cluster_bootstrap'
    metrics['interval'] = metrics['visibility_evidence']['prompt_cluster_interval'] or (0.0, 1.0)
    return metrics


def _percent(value: float, digits: int = 1) -> str:
    return f"{value * 100:.{digits}f}%"


def _ids(ids: list[int]) -> str:
    return ", ".join(f"Q{n}" for n in ids) or "none"


def appearance_in_words(metrics: dict) -> str:
    """The brand's count with what it is out of, for a reader who has not seen the method."""
    runs = f", {metrics['runs_per_prompt']} times each" if metrics["runs_per_prompt"] > 1 else ""
    return (f"{metrics['appeared']} of {metrics['counted']} answers, in {metrics['prompts_with_appearance']} of the "
            f"{metrics['prompts_counted']} questions asked (each question put to {len(metrics['engines'])} AI assistants{runs})")


def rule_headline(metrics: dict) -> str:
    brand, missed_rate = metrics["brand"], 1 - metrics["appearance_rate"]
    if not metrics["counted"]:
        return f"No answers could be counted for {brand}."
    if missed_rate >= 0.5:
        floor = int(missed_rate * 10) * 10
        word = "from" if abs(missed_rate * 100 - floor) < 0.05 else "from over"
        return f"{brand} is missing {word} {floor}% of AI responses."
    return f"{brand} appears in {_percent(metrics['appearance_rate'], 0)} of AI responses."


def rule_alert(metrics: dict) -> str:
    text = f"{metrics['brand']} appeared in {appearance_in_words(metrics)}"
    leaders = [c for c in metrics["competitors"] if c["responses"] > metrics["appeared"]][:2]
    if leaders:
        text += ", while " + " and ".join(f"{c['name']} appeared in {c['responses']}" for c in leaders)
    return text + "."


def rule_insights(metrics: dict) -> dict:
    brand = metrics["brand"]
    counted = [p for p in metrics["prompts"] if not p["branded"]]
    absent = [p["id"] for p in counted if not any(cell["mentioned"] for cell in p["cells"].values())]
    everywhere = [p["id"] for p in counted if all(cell["mentioned"] for cell in p["cells"].values() if cell["answers"])
                  and any(cell["answers"] for cell in p["cells"].values())]
    gap = f"{brand} is absent from every engine on {len(absent)} of {len(counted)} prompts ({_ids(absent)})."
    if everywhere:
        gap += f" It appears on every engine for {_ids(everywhere)}."
    ranked = sorted(metrics["by_dimension"], key=lambda d: d["rate"])
    if len(ranked) >= 2:
        weakest, strongest = ranked[0], ranked[-1]
        gap += (f" By kind of question it is weakest on {weakest['dimension']} ({weakest['appeared']} of {weakest['counted']}) "
                f"and strongest on {strongest['dimension']} ({strongest['appeared']} of {strongest['counted']}).")
    proof_parts = []
    for c in metrics["competitors"][:3]:
        part = f"{c['name']} appears in {c['responses']} of {metrics['counted']} responses"
        if c["prompts_naming_it"]:
            part += (f" ({c['responses_excluding_those']} of {c['counted_excluding_those']} excluding "
                     f"{_ids(c['prompts_naming_it'])}, which names it)")
        proof_parts.append(part)
    proof = ("; ".join(proof_parts) + f". {brand} appears in {metrics['appeared']}.") if proof_parts else \
        f"No competitors were tracked. {brand} appears in {metrics['appeared']} of {metrics['counted']} responses."
    per_engine = ", ".join(f"{label} {e['appeared']} of {e['counted']}" for label, e in metrics["by_engine"].items())
    signal = f"By engine, {brand} appears in: {per_engine}. It is named first in {metrics['listed_first']} responses."
    return {"positioning_gap": gap, "competitor_proof": proof, "peer_signal": signal}


def rule_summary(metrics: dict) -> list[str]:
    """The executive summary written from the counts alone."""
    brand, low_high = metrics["brand"], metrics["interval"]
    points = [f"{brand} was named in {appearance_in_words(metrics)}. That is {_percent(metrics['appearance_rate'])} of answers, "
              f"and it was named first in {metrics['listed_first']}. The questions do not name {brand}. "
              f"Variation across sampled prompts spans {_percent(low_high[0], 0)} to {_percent(low_high[1], 0)}; limited or constant samples do not establish certainty."]
    ranked = sorted(metrics["by_dimension"], key=lambda d: -d["rate"])
    present = [d for d in ranked if d["appeared"]]
    absent = [d["dimension"] for d in ranked if not d["appeared"]]
    if present:
        points.append("It appears on " + "; ".join(f"{d['dimension']} ({d['appeared']} of {d['counted']})" for d in present) + ".")
    if absent:
        points.append(f"It is absent from every answer on {len(absent)} of {len(ranked)} kinds of question: {', '.join(absent)}.")
    if metrics["competitors"]:
        top = sorted(metrics["competitors"], key=lambda c: -c["responses"])[:3]
        points.append("The same answers name " + ", ".join(f"{c['name']} in {c['responses']}" for c in top) + f" of {metrics['counted']}.")
    points.append("By assistant: " + ", ".join(f"{label} {e['appeared']} of {e['counted']}" for label, e in metrics["by_engine"].items()) + ".")
    if metrics["sources"]:
        points.append("Most cited sources: " + ", ".join(f"{x['domain']} ({x['responses']})" for x in metrics["sources"][:4])
                      + f". The brand's own site was cited in {metrics['brand_domain_cited']} counted answers.")
    return points


def rule_source_notes(metrics: dict) -> list[str]:
    """What the cited sources show, from the counts alone."""
    brand, notes = metrics["brand"], []
    for source in metrics["sources"][:5]:
        if source["tracked"] or source["responses"] < 4 or source["named_in"] * 4 > source["responses"]:
            continue
        notes.append(f"{source['domain']} is cited in {source['responses']} answers but its own name appears in only "
                     f"{source['named_in']}: the assistants use it as a reference for who to recommend. Check whether {brand} "
                     f"is covered on the pages they cite, and publish pages that answer the same questions.")
        break
    notes.append(f"{brand}'s own site is cited in {metrics['brand_domain_cited']} of {metrics['counted']} answers."
                 if metrics["brand_domains"] else f"No domain is set for {brand}, so citations of its own site are not counted.")
    return notes


def facts(metrics: dict) -> str:
    """The computed numbers as text: what the model is given, and what its figures are checked against."""
    lines = [f"Brand: {metrics['brand']}",
             f"The brand's count, in words: {appearance_in_words(metrics)}",
             f"Counted responses: {metrics['counted']} ({metrics['prompts_counted']} unbranded prompts x "
             f"{len(metrics['engines'])} engines x {metrics['runs_per_prompt']} run(s))",
             f"Responses naming the brand: {metrics['appeared']} ({_percent(metrics['appearance_rate'])}, "
             f"rounded {_percent(metrics['appearance_rate'], 0)})",
             f"Responses not naming the brand: {metrics['missed']} ({_percent(1 - metrics['appearance_rate'])}, "
             f"rounded {_percent(1 - metrics['appearance_rate'], 0)}, over {int((1 - metrics['appearance_rate']) * 10) * 10}%)",
             f"Prompts where the brand appears at least once: {metrics['prompts_with_appearance']} of {metrics['prompts_counted']}",
             f"Responses naming the brand first: {metrics['listed_first']}",
             f"Prompts excluded because they name the brand: {_ids(metrics['prompts_excluded'])}"]
    for c in metrics["competitors"]:
        lines.append(f"Competitor {c['name']} ({c['group']}): {c['responses']} responses ({_percent(c['rate'])}); "
                     f"excluding prompts naming it ({_ids(c['prompts_naming_it'])}): "
                     f"{c['responses_excluding_those']} of {c['counted_excluding_those']}")
    for label, e in metrics["by_engine"].items():
        lines.append(f"Engine {label}: brand in {e['appeared']} of {e['counted']} responses, named first in {e['first']}")
    for d in metrics["by_dimension"]:
        lines.append(f"Dimension \"{d['dimension']}\" ({_ids(d['prompts'])}): brand in {d['appeared']} of {d['counted']} "
                     f"responses ({_percent(d['rate'], 0)})")
    for source in metrics["sources"][:8]:
        engines_citing = ", ".join(f"{label} {n}" for label, n in source["by_engine"].items())
        cited_pages = "; ".join(f"{page['path']} ({page['responses']})" for page in source["pages"])
        lines.append(f"Source {source['domain']}{' (' + source['tracked'] + ')' if source['tracked'] else ''}: cited in "
                     f"{source['responses']} counted responses ({engines_citing}), {source['when_brand_missing']} of them not naming "
                     f"the brand; the site's own name appears in {source['named_in']} answers"
                     + (f"; pages cited most: {cited_pages}" if cited_pages else ""))
    lines.append(f"Counted responses citing the brand's own site: {metrics['brand_domain_cited']}")
    for p in metrics["prompts"]:
        cells = ", ".join(f"{label} {'M' if c['mentioned'] else 'NM'}" for label, c in p["cells"].items())
        kind = f" [{p['dimension']}]" if p["dimension"] else ""
        lines.append(f"Q{p['id']}{kind}{' (excluded, names the brand)' if p['branded'] else ''}: {cells}")
    return "\n".join(lines)


# -------------------------------------------------------------- model interpretation

NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[str]:
    return {match.replace(",", "").rstrip(".") for match in NUMBER.findall(text)}


def unverified_figures(text: str, allowed_text: str) -> list[str]:
    """Figures in `text` that appear nowhere in the computed numbers or the answers."""
    return sorted(_numbers(text) - _numbers(allowed_text), key=lambda n: (len(n), n))


ANALYSIS_PROMPT = """You are writing the narrative for an AI brand visibility report on {brand}{category}.

Below are the computed counts, which are exact, followed by every answer the AI assistants gave.
Write for a marketing leader at {brand}. Be specific and plain. Do not flatter and do not dramatize.

Rules:
- Every count, percentage and price you state must come from the computed counts or from an answer, unchanged. Do not calculate new figures.
- Refer to prompts as Q1, Q2 and so on.
- A bare "5 of 66" means little to a reader. The headline, the alert and the first summary point must each give both the
  answers and the questions, using the wording given under "The brand's count, in words", for example
  "named in 5 of 66 answers, in 4 of the 22 questions asked (each question put to 3 AI assistants)".
- Describe what the answers show. Do not speculate about why an assistant chose its answer.
- If the answers support no clear point for a section, say what was observed in one sentence.

Sections:
- summary: 5 to 7 takeaways for an executive who reads nothing else, one sentence each, most important first. Cover the
  overall appearance rate, where the brand does appear, the kinds of question it is absent from, which products the
  assistants name instead (including products that are not tracked competitors, when the answers show them), how the
  engines differ, and which sources the assistants cite. Findings only: no recommendations.
- headline: one sentence, the single most important finding, under 150 characters.
- alert: one sentence with the key count for the brand against the leading competitors.
- positioning_gap: 2 to 3 sentences on which kinds of question the brand is absent from and where it is strongest. Use the dimension counts when they are given.
- competitor_proof: 2 to 3 sentences on which competitors appear most, including the figures that exclude prompts naming them.
- peer_signal: 2 to 3 sentences on how the engines differ, where the brand is named first, and how it is described (including pricing if answers state it).
- products_named: one entry per counted prompt, listing up to 8 products or vendors the answers to that prompt recommend
  or shortlist, most prominent first. Include products that are not tracked competitors. Use each product's name exactly
  as the answers write it. Leave out {brand} itself, and leave out review sites and other sources.
- products_notes: 2 to 4 one-sentence observations about who is named instead of {brand}: for example which kinds of
  question go to specialist tools, where no tracked competitor is named, and any notable claim about a competitor
  (such as an acquisition or merger) that an answer makes and that should be checked before it is repeated.
- source_notes: 2 to 4 sentences about the sources the assistants cite, using the "Source" lines above. Say which sites are
  cited far more often than their own product is named (they are being used as references), what kind of pages are cited,
  and how often {brand}'s own site is cited. This is the one section where recommendations belong: end with one or two
  concrete actions for {brand} that follow from the cited sources, such as getting covered on the pages cited or
  publishing pages that answer the same questions.
- response_notes: one entry per counted response, with how the brand was described in a few words (or "not mentioned") and whether it was recommended.

COMPUTED COUNTS
{facts}

ANSWERS
{answers}"""


def analyze(results: dict, metrics: dict, client=None) -> dict:
    """Ask a model to interpret the answers. Returns the narrative, with unverifiable paragraphs replaced."""
    from typing import Literal

    from pydantic import BaseModel

    class ResponseNote(BaseModel):
        prompt_id: int
        engine: str
        how_described: str
        recommendation: Literal["recommended", "mentioned", "not_mentioned"]

    class PromptProducts(BaseModel):
        prompt_id: int
        products: list[str]

    class Narrative(BaseModel):
        summary: list[str]
        products_named: list[PromptProducts]
        products_notes: list[str]
        source_notes: list[str]
        headline: str
        alert: str
        positioning_gap: str
        competitor_proof: str
        peer_signal: str
        response_notes: list[ResponseNote]

    settings = results["config"].get("analysis", {})
    if client is None:
        import anthropic
        key = os.environ.get(settings.get("api_key_env", "ANTHROPIC_API_KEY"), "")
        if not key:
            raise EngineError(f"{settings.get('api_key_env', 'ANTHROPIC_API_KEY')} is not set, so the answers can't be interpreted.")
        client = anthropic.Anthropic(api_key=key)
    counted = [row for row in metrics["rows"] if row["counted"]]
    answers = "\n\n".join(f"--- Q{row['prompt_id']} / {row['engine']} (run {row['run']}) ---\n{row['text']}" for row in counted)
    computed = facts(metrics)
    category = f", in the category of {results['config']['category']}" if results["config"].get("category") else ""
    response = client.messages.parse(
        model=settings.get("model", "claude-opus-5-5"), max_tokens=16000, output_format=Narrative,
        messages=[{"role": "user", "content": ANALYSIS_PROMPT.format(brand=metrics["brand"], category=category,
                                                                    facts=computed, answers=answers)}])
    if response.stop_reason == "refusal" or response.parsed_output is None:
        raise EngineError("The model did not return an interpretation.")
    narrative = response.parsed_output.model_dump()

    allowed = computed + "\n" + answers
    fallback = {"headline": rule_headline(metrics), "alert": rule_alert(metrics), **rule_insights(metrics)}
    replaced = []
    for field in ("headline", "alert", "positioning_gap", "competitor_proof", "peer_signal"):
        strays = unverified_figures(narrative[field], allowed)
        if strays:
            replaced.append({"section": field, "figures": strays, "model_text": narrative[field]})
            narrative[field] = fallback[field]
    narrative["named_instead"] = _named_instead(narrative.pop("products_named"), counted, metrics)
    narrative["named_instead_notes"] = [note for note in narrative.pop("products_notes") if not unverified_figures(note, allowed)]
    if not narrative["source_notes"] or any(unverified_figures(note, allowed) for note in narrative["source_notes"]):
        narrative["source_notes"] = rule_source_notes(metrics)
    strays = sorted({figure for point in narrative["summary"] for figure in unverified_figures(point, allowed)})
    if strays or not narrative["summary"]:
        replaced.append({"section": "summary", "figures": strays, "model_text": " ".join(narrative["summary"])})
        narrative["summary"] = rule_summary(metrics)
    narrative.update(source="model", model=response.model, replaced=replaced)
    return narrative


JUDGE_PROMPT = """You are reviewing what AI assistants tell a buyer who asks directly about {brand}{category}.

Each answer below replies to a question that names {brand}. Judge every answer on its own, from its text alone.
Write for a marketing leader at {brand}. Be specific and plain. Do not flatter and do not dramatize.

For each answer:
- knowledge: "full" if it answers the question about {brand} with specifics, "partial" if it is vague or hedged,
  "none" if it does not know the brand or confuses it with something else.
- sentiment: the overall impression a buyer is left with: "positive", "mixed", "negative" or "neutral".
- verdict: one sentence saying what a buyer would conclude about {brand} from this answer.
- strengths: up to 4 short phrases, the strengths the answer attributes to {brand}.
- concerns: up to 4 short phrases, the weaknesses, limits or complaints the answer attributes to {brand}.
- pricing: what the answer says {brand} costs, quoted as stated, or an empty string if it gives no price.
- steers_to: other products the answer recommends instead of, or ahead of, {brand}.
- claims_to_check: up to 4 specific factual claims about {brand} (prices, customer counts, ratings, integrations,
  features, funding, founding details) that the company should confirm are correct. Quote figures unchanged.

Then write a summary of 2 to 3 sentences across all the answers: how {brand} is described, where the assistants
agree or contradict each other, and the most important concern. You cannot tell whether a claim is true, so do
not call any claim right or wrong. State figures only as they appear in the answers.

ANSWERS
{answers}"""


def _branded_rows(metrics: dict) -> list[dict]:
    branded = {p["id"] for p in metrics["prompts"] if p["branded"]}
    return [row for row in metrics["rows"] if row["prompt_id"] in branded and not row["error"]]


def judge_branded(results: dict, metrics: dict, client=None) -> dict:
    """Ask a model how the answers to prompts naming the brand describe it. One call for all of them."""
    from typing import Literal

    from pydantic import BaseModel

    class Judgment(BaseModel):
        prompt_id: int
        engine: str
        run: int
        knowledge: Literal["full", "partial", "none"]
        sentiment: Literal["positive", "mixed", "negative", "neutral"]
        verdict: str
        strengths: list[str]
        concerns: list[str]
        pricing: str
        steers_to: list[str]
        claims_to_check: list[str]

    class Review(BaseModel):
        summary: str
        judgments: list[Judgment]

    rows = _branded_rows(metrics)
    if not rows:
        raise EngineError(f"No prompt names {metrics['brand']}, so there is nothing to judge.")
    settings = results["config"].get("analysis", {})
    if client is None:
        import anthropic
        key = os.environ.get(settings.get("api_key_env", "ANTHROPIC_API_KEY"), "")
        if not key:
            raise EngineError(f"{settings.get('api_key_env', 'ANTHROPIC_API_KEY')} is not set, so the answers can't be judged.")
        client = anthropic.Anthropic(api_key=key)
    prompt_text = {p["id"]: p["text"] for p in metrics["prompts"]}
    answers = "\n\n".join(f"--- Q{row['prompt_id']} / {row['engine']} (run {row['run']}) ---\n"
                          f"Question: {prompt_text[row['prompt_id']]}\n{row['text']}" for row in rows)
    category = f", in the category of {results['config']['category']}" if results["config"].get("category") else ""
    response = client.messages.parse(
        model=settings.get("model", "claude-opus-5-5"), max_tokens=16000, output_format=Review,
        messages=[{"role": "user", "content": JUDGE_PROMPT.format(brand=metrics["brand"], category=category, answers=answers)}])
    if response.stop_reason == "refusal" or response.parsed_output is None:
        raise EngineError("The model did not return a judgment.")
    review = response.parsed_output.model_dump()

    known = {(row["prompt_id"], row["engine"], row["run"]): row for row in rows}
    judgments = []
    for item in review["judgments"]:
        row = known.pop((item["prompt_id"], item["engine"], item["run"]), None)
        if row is None:      # not an answer we sent, or judged twice
            continue
        if item["pricing"] and unverified_figures(item["pricing"], row["text"]):
            item["pricing"] = ""          # a price the answer does not contain
        item["claims_to_check"] = [c for c in item["claims_to_check"] if not unverified_figures(c, row["text"])]
        item["cites_brand_site"] = any(source_domain(s) in metrics["brand_domains"] for s in row["sources"])
        judgments.append(item)
    counts = Counter(item["sentiment"] for item in judgments)
    tally = ", ".join(f"{counts[name]} {name}" for name in ("positive", "mixed", "negative", "neutral") if counts[name])
    summary = review["summary"]
    if unverified_figures(summary, answers + f" {len(judgments)} {len(rows)}"):
        summary = f"Of {len(judgments)} answers to questions naming {metrics['brand']}: {tally}."
    return {"summary": summary, "tally": tally, "judgments": judgments, "not_judged": len(known), "model": response.model}


def _named_instead(listed: list[dict], counted: list[dict], metrics: dict) -> list[dict]:
    """Keep only products that an answer to that prompt really names, with how many of its answers name each."""
    brand = _pattern([metrics["brand"]])
    by_prompt = {}
    for item in listed:
        texts = [row["text"] for row in counted if row["prompt_id"] == item["prompt_id"]]
        products = by_prompt.setdefault(item["prompt_id"], {})
        for name in dict.fromkeys(n.strip() for n in item["products"] if n.strip()):
            pattern = _pattern([name])
            hits = sum(1 for text in texts if pattern.search(text))
            if hits and not brand.search(name) and name.lower() not in {k.lower() for k in products}:
                products[name] = hits
    return [{"prompt_id": number, "answers": sum(1 for row in counted if row["prompt_id"] == number),
             "products": [{"name": name, "answers": hits} for name, hits in sorted(products.items(), key=lambda kv: -kv[1])]}
            for number, products in sorted(by_prompt.items()) if products]


def rule_narrative(metrics: dict, reason: str = "") -> dict:
    return {"source_notes": rule_source_notes(metrics), "summary": rule_summary(metrics), "headline": rule_headline(metrics), "alert": rule_alert(metrics), **rule_insights(metrics),
            "response_notes": [], "source": "rules", "model": "", "replaced": [], "reason": reason}


# ------------------------------------------------------------------------- report

def methodology(results: dict, metrics: dict, narrative: dict) -> list[str]:
    low, high = metrics["interval"]
    engines = results["config"]["engines"]
    models = "; ".join(f"{e['label']}: {e['model']}{'' if e.get('web_search', True) else ' (no web search)'}" for e in engines)
    notes = [
        f"{len(results['config']['prompts'])} prompts on {', '.join(metrics['engines'])} "
        f"({metrics['total_responses']} responses). {metrics['counted']} counted"
        + (f"; {_ids(metrics['prompts_excluded'])} excluded because they name {metrics['brand']}." if metrics["prompts_excluded"] else "."),
        "One mention per brand per answer. A brand that appears only in a cited source, and not in the answer text, is not counted.",
        "Named first means the earliest of the tracked brands in the answer text. It is not a verdict on which is best.",
        f"Appearance rate {_percent(metrics['appearance_rate'])}; variation across sampled prompts "
        f"{_percent(low, 0)} to {_percent(high, 0)}. Prompts are resampled with their engines and repeated answers together. "
        "Few prompts and constant observed outcomes limit what this interval can establish.",
        f"Answers came from each provider's API ({models}) on {results['created'][:10]}. "
        "The consumer apps can answer differently from the APIs.",
        "Zero means no appearance in this sample, not absence everywhere.",
    ]
    if metrics["errors"]:
        notes.append(f"{metrics['errors']} of {metrics['total_responses']} requests failed and are not counted. See the workbook.")
    if narrative["source"] == "model":
        notes.append(f"Counts are computed by rules. The headline, alert and insights were written by {narrative['model']} "
                     "from those counts and the answers, and every figure in them was checked against both.")
        for item in narrative["replaced"]:
            notes.append(f"The model's {item['section'].replace('_', ' ')} stated a figure that could not be found "
                         f"({', '.join(item['figures'])}), so that section was written by rule instead.")
    else:
        notes.append("Counts and text are computed by rules. No model interpreted the answers"
                     + (f" ({narrative['reason']})." if narrative.get("reason") else "."))
    for item in results.get("merged", []):
        notes.append(f"{_ids(item['prompts'])} {'was' if len(item['prompts']) == 1 else 'were'} asked separately on "
                     f"{item['asked'][:10]} and merged into this report.")
    if narrative.get("branded"):
        review = narrative["branded"]
        notes.append(f"Answers to prompts naming {metrics['brand']} were judged by {review['model']} from the answer text alone. "
                     "It cannot tell whether a claim is true: claims to check are listed for the company to confirm. "
                     "Prices and figures it quoted were checked against the answer and dropped if not found there.")
    return notes


CSS = """
:root{--ink:#16233a;--muted:#5d6b82;--line:#dfe4ec;--panel:#f3f5f9;--bad:#c0392b;--good:#1f8a5b;--a:#3b6fb6;--b:#c98a1b;--c:#2a8f7e}
*{box-sizing:border-box}body{margin:0;background:#fff;color:var(--ink);font:13px/1.45 -apple-system,"Segoe UI",Helvetica,Arial,sans-serif}
.page{max-width:900px;margin:0 auto;padding:28px 32px}
.top{display:flex;justify-content:space-between;font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
h1{font-size:26px;font-weight:500;margin:10px 0 2px;line-height:1.2}.sub{color:var(--muted);font-size:12px;margin-bottom:14px}
.alert{border:1px solid #f0c4be;background:#fdf1ef;border-radius:8px;padding:10px 14px;margin-bottom:18px}
.alert b{display:block;font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--bad);font-weight:600}
.sample{background:#fff7d6;border:1px solid #e6cf6b;border-radius:8px;padding:8px 14px;margin-bottom:14px;font-weight:600}
h2{font-size:13px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;margin:20px 0 8px;display:flex;gap:14px;align-items:baseline}
h2 i{font-style:normal;color:var(--bad);font-size:11px}h2 span{margin-left:auto;font-weight:400;text-transform:none;letter-spacing:0;color:var(--muted);font-size:11px}
.tiles{display:grid;grid-template-columns:repeat(3,1fr);background:var(--panel);border:1px solid var(--line);border-radius:10px}
.tile{padding:14px;text-align:center;border-left:1px solid var(--line)}.tile:first-child{border-left:0}
.tile .n{font-size:28px;line-height:1.1}.tile .l{font-size:10px;letter-spacing:.06em;text-transform:uppercase;font-weight:600;margin-top:4px}
.tile .d{font-size:11px;color:var(--muted);margin-top:3px}.bad{color:var(--bad)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:14px}.card{border:1px solid var(--line);border-radius:10px;padding:14px}
.card h3{margin:0;font-size:11px;letter-spacing:.05em;text-transform:uppercase}.card p{margin:2px 0 10px;font-size:11px;color:var(--muted)}
.bar{display:grid;grid-template-columns:150px 1fr 104px;gap:10px;align-items:center;margin:7px 0;font-size:12px}
.track{height:8px;border-radius:5px;background:#e8ebf1;overflow:hidden}.fill{height:100%;border-radius:5px}
.bar .v{text-align:right;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-size:12px}th{background:var(--ink);color:#fff;font-size:10px;letter-spacing:.05em;text-transform:uppercase;padding:7px 8px;text-align:left}
th.e,td.e{text-align:center;width:74px}th.c{background:#3a4a66}td.c{color:var(--muted);font-variant-numeric:tabular-nums}td{padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}tr:nth-child(even) td{background:#fafbfd}
.num{display:inline-block;width:18px;height:18px;line-height:18px;border-radius:50%;background:var(--bad);color:#fff;font-size:10px;text-align:center}
.num.x{background:#7c8798}
.pg{font-size:11px;color:var(--muted);word-break:break-all}
ul.notes{margin:10px 0 0;padding-left:18px;font-size:12px}ul.notes li{margin:3px 0}
.summary{border:1px solid var(--line);border-left:4px solid #16233a;border-radius:8px;padding:12px 16px;margin-top:12px}
.summary b{font-size:11px;letter-spacing:.06em;text-transform:uppercase}.summary ol{margin:6px 0 0;padding-left:20px}.summary li{margin:3px 0}
.judge{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-top:10px;break-inside:avoid}
.jh{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.jv{margin:6px 0 8px}.js{font-size:13px!important;color:var(--ink)!important}
.jq{display:flex;gap:8px;align-items:baseline;font-size:12px;margin-top:4px}
.jg{display:grid;grid-template-columns:1fr 1fr 1fr;gap:14px;font-size:12px}.jg b,.jl b{font-size:10px;letter-spacing:.05em;text-transform:uppercase;color:var(--muted)}
.jg ul{margin:3px 0 0;padding-left:16px}.jl{font-size:12px;margin-top:8px}.none{display:block;color:var(--muted);font-size:12px}
.chip{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;padding:2px 8px;border-radius:99px;background:#e8ebf0;color:#3d4757}
.chip.positive{background:#dcf3e4;color:#17603a}.chip.negative{background:#fbe0de;color:#8f251c}.chip.mixed{background:#fdefd0;color:#7a5200}
@media(max-width:640px){.jg{grid-template-columns:1fr}}.dim{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;margin-top:2px}.m{color:var(--good);font-weight:600}.nm{color:var(--bad);font-weight:600}.ex{color:var(--muted);font-size:11px;text-align:center}
.three{display:grid;grid-template-columns:repeat(3,1fr);background:var(--panel);border:1px solid var(--line);border-radius:10px}
.three div{padding:14px;border-left:1px solid var(--line)}.three div:first-child{border-left:0}
.three h3{margin:0 0 6px;font-size:11px;letter-spacing:.05em;text-transform:uppercase}.three p{margin:0;font-size:12px;color:#3d4a61}
.method{margin-top:18px;font-size:10.5px;color:var(--muted)}.method b{color:var(--ink);font-size:10px;letter-spacing:.06em;text-transform:uppercase}
.method ul{margin:4px 0 0;padding-left:16px}.foot{margin-top:14px;padding-top:8px;border-top:1px solid var(--line);display:flex;justify-content:space-between;font-size:10px;color:var(--muted)}
.answers{page-break-before:always;margin-top:34px}details{border:1px solid var(--line);border-radius:8px;margin:6px 0;padding:8px 12px}
summary{cursor:pointer;font-size:12px}summary b{font-weight:600}pre{white-space:pre-wrap;word-wrap:break-word;font:12px/1.5 inherit;margin:8px 0 4px}
.src{font-size:11px;color:var(--muted)}
@media print{.page{padding:0}details{break-inside:avoid}}@page{size:A4;margin:14mm}
@media (max-width:700px){.two,.three,.tiles{grid-template-columns:1fr}.tile,.three div{border-left:0;border-top:1px solid var(--line)}}
"""


def _cell(cell: dict, runs: int) -> str:
    if not cell["answers"]:
        return '<td class="e ex">no answer</td>'
    if runs == 1:
        return '<td class="e m">M</td>' if cell["mentioned"] else '<td class="e nm">NM</td>'
    style = "m" if cell["mentioned"] * 2 >= cell["answers"] else "nm"
    return f'<td class="e {style}">{cell["mentioned"]}/{cell["answers"]}</td>'


def _bars(rows: list[tuple[str, float, str]], colours: list[str], highlight: str) -> str:
    out = []
    for position, (name, share, label) in enumerate(rows):
        colour = "var(--bad)" if name == highlight else colours[position % len(colours)]
        out.append(f'<div class="bar"><span>{html.escape(name)}</span><div class="track"><div class="fill" '
                   f'style="width:{max(share, 0) * 100:.1f}%;background:{colour}"></div></div>'
                   f'<span class="v" style="color:{colour}">{label}</span></div>')
    return "".join(out)


def build_html(results: dict, metrics: dict, narrative: dict, sample: bool = False) -> str:
    esc = html.escape
    brand, report = metrics["brand"], results["config"].get("report", {})
    engines, runs, counted = metrics["engines"], metrics["runs_per_prompt"], metrics["counted"] or 1
    colours = ["var(--a)", "var(--b)", "var(--c)", "#7a5bb5", "#4c8c3f"]
    share_rows = [(brand, metrics["appearance_rate"], f"{metrics['appeared']} of {metrics['counted']} · {_percent(metrics['appearance_rate'], 0)}")]
    for c in metrics["competitors"]:
        base = c["counted_excluding_those"]
        share = c["responses_excluding_those"] / base if base else 0.0
        share_rows.append((c["name"], share, f"{c['responses_excluding_those']} of {base} · {_percent(share, 0)}"))
    share_bars = _bars(sorted(share_rows, key=lambda row: -row[1]), colours, brand)

    top = metrics["top_competitors"]
    prompt_rows = []
    for p in metrics["prompts"]:
        if p["branded"]:
            prompt_rows.append(f'<tr><td><span class="num x">{p["id"]}</span></td><td>{esc(p["text"])}</td>'
                               f'<td class="ex" colspan="{len(engines) + len(top)}">Names {esc(brand)} in prompt, excluded</td></tr>')
        else:
            cells = "".join(_cell(p["cells"][label], runs) for label in engines)
            rivals = "".join(f'<td class="e c">{p["named"][name]}/{p["answers"]}</td>' if p["answers"] else '<td class="e c"></td>'
                             for name in top)
            kind = f'<div class="dim">{esc(p["dimension"])}</div>' if p["dimension"] else ""
            prompt_rows.append(f'<tr><td><span class="num">{p["id"]}</span></td><td>{esc(p["text"])}{kind}</td>{cells}{rivals}</tr>')

    notes = {(n["prompt_id"], n["engine"]): n for n in narrative.get("response_notes", [])}
    def run_suffix(row):
        return " · run {}".format(row["run"]) if runs > 1 else ""

    answers = []
    for row in metrics["rows"]:
        if row["error"]:
            status = f"error: {esc(row['error'][:120])}"
        elif not row["counted"]:
            status = "excluded"
        else:
            status = "mentioned" + (", named first" if row["first"] else "") if row["mentioned"] else "not mentioned"
        note = notes.get((row["prompt_id"], row["engine"]))
        described = f' · {esc(note["how_described"])}' if note and row["mentioned"] else ""
        sources = ", ".join(sorted({source_domain(s) for s in row["sources"]} - {""}))
        answers.append(f'<details><summary><b>Q{row["prompt_id"]} · {esc(row["engine"])}</b>'
                       f'{run_suffix(row)} · {status}{described}</summary>'
                       f'<pre>{esc(row["text"]) or "(no answer)"}</pre>'
                       + (f'<div class="src">Sources: {esc(sources)}</div>' if sources else "") + "</details>")

    review = narrative.get("branded") or {}
    judged = ""
    if review.get("judgments"):
        def items(values):
            return "<ul>" + "".join(f"<li>{esc(v)}</li>" for v in values) + "</ul>" if values else '<span class="none">none stated</span>'
        cards = []
        for j in sorted(review["judgments"], key=lambda j: (j["prompt_id"], engines.index(j["engine"]) if j["engine"] in engines else 99, j["run"])):
            steer = f'<div class="jl"><b>Steers to</b> {esc(", ".join(j["steers_to"]))}</div>' if j["steers_to"] else ""
            brand_badge = '<span class="chip k">cites brand site</span>' if j.get("cites_brand_site") else ""
            cards.append(
                f'<div class="judge"><div class="jh"><b>Q{j["prompt_id"]} · {esc(j["engine"])}</b>'
                f'{run_suffix(j)}<span class="chip {esc(j["sentiment"])}">{esc(j["sentiment"])}</span>'
                f'<span class="chip k">knowledge: {esc(j["knowledge"])}</span>'
                f'{brand_badge}</div>'
                f'<p class="jv">{esc(j["verdict"])}</p><div class="jg"><div><b>Strengths stated</b>{items(j["strengths"])}</div>'
                f'<div><b>Concerns stated</b>{items(j["concerns"])}</div><div><b>Claims to check</b>{items(j["claims_to_check"])}</div></div>'
                f'<div class="jl"><b>Pricing stated</b> {esc(j["pricing"]) or "none"}</div>{steer}</div>')
        questions = "".join(f'<div class="jq"><span class="num x">{p["id"]}</span>{esc(p["text"])}</div>'
                            for p in metrics["prompts"] if p["branded"])
        review_tally = " · " + esc(review["tally"]) if review.get("tally") else ""
        judged = (f'<h2><i>05</i>When buyers ask about {esc(brand)} by name<span>{len(review["judgments"])} answers judged'
                  f'{review_tally}</span></h2>'
                  f'<div class="card"><p class="js">{esc(review["summary"])}</p>{questions}</div>{"".join(cards)}')

    instead = ""
    if narrative.get("named_instead"):
        by_id = {p["id"]: p for p in metrics["prompts"]}
        lines = []
        for item in narrative["named_instead"]:
            prompt = by_id.get(item["prompt_id"])
            if not prompt or prompt["branded"]:
                continue
            hits = sum(c["mentioned"] for c in prompt["cells"].values())
            names = ", ".join(esc(x["name"]) + (" ({})".format(x["answers"]) if item["answers"] > 1 else "") for x in item["products"])
            lines.append(f'<tr><td><span class="num">{prompt["id"]}</span></td><td>{esc(prompt["dimension"] or prompt["text"][:60])}</td>'
                         f'<td class="e"><span class="{"m" if hits else "nm"}">{hits} of {prompt["answers"]}</span></td><td>{names}</td></tr>')
        notes = "".join(f"<li>{esc(note)}</li>" for note in narrative.get("named_instead_notes", []))
        instead = (f'<div class="card" style="margin-top:14px"><h3>Who the assistants named instead</h3>'
                   f'<p>Products the answers to each prompt recommend, with the number of that prompt\'s answers naming each. '
                   f'Includes products that are not tracked competitors.</p>'
                   f'<table><tr><th style="width:38px">No.</th><th style="width:150px">Kind of question</th>'
                   f'<th class="e" style="width:90px">{esc(brand)}</th><th>Products named in the answers</th></tr>{"".join(lines)}</table>'
                   f'{f"<ul class=notes>{notes}</ul>" if notes else ""}</div>')

    cited = ""
    if metrics["sources"]:
        def pages(source):
            return "<br>".join(f'<span class="pg">{esc(page["path"][:70])}</span>' for page in source["pages"][:2])
        lines = "".join(
            f'<tr><td><b>{esc(x["domain"])}</b>{" · " + esc(x["tracked"]) if x["tracked"] else ""}</td><td class="e">{x["responses"]}</td>'
            f'<td class="e">{x["when_brand_missing"]}</td><td class="e">{x["named_in"]}</td><td>{pages(x)}</td></tr>'
            for x in metrics["sources"][:8])
        notes = "".join(f"<li>{esc(note)}</li>" for note in (narrative.get("source_notes") or rule_source_notes(metrics)))
        cited = (f'<div class="card" style="margin-top:14px"><h3>Sources the assistants cite</h3>'
                 f'<p>Out of {metrics["counted"]} counted answers. A site cited often but rarely named is being used as a reference '
                 f'for who to recommend.</p><table><tr><th>Site</th><th class="e" style="width:70px">Answers citing it</th>'
                 f'<th class="e" style="width:80px">Of which {esc(brand)} absent</th><th class="e" style="width:80px">Answers naming the site</th>'
                 f'<th>Pages cited most</th></tr>{lines}</table><ul class="notes">{notes}</ul></div>')

    prepared = esc(report.get("prepared_by", ""))
    contact = esc(report.get("contact", ""))
    engine_line = " · ".join(esc(e) for e in engines)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(brand)} AI visibility snapshot</title><style>{CSS}</style></head><body><div class="page">
<div class="top"><span>{f"Prepared by {prepared}" if prepared else "AI brand visibility snapshot"}</span>
<span>{"Confidential · " if report.get("confidential") else ""}{esc(results["created"][:10])}</span></div>
<h1>{esc(narrative["headline"])}</h1>
<div class="sub">{esc(brand)} &nbsp;|&nbsp; {engine_line} &nbsp;|&nbsp; AI brand visibility snapshot</div>
{'<div class="sample">Sample data. These answers were written for the demo and are not real measurements.</div>' if sample else ''}
<div class="alert"><b>Visibility alert</b>{esc(narrative["alert"])}</div>
<div class="summary"><b>Summary</b><ol>{"".join(f"<li>{esc(point)}</li>" for point in (narrative.get("summary") or rule_summary(metrics)))}</ol></div>

<h2><i>01</i>AI visibility snapshot<span>{metrics["prompts_counted"]} unbranded prompts × {len(engines)} AI platforms{f" × {runs} runs" if runs > 1 else ""} ({metrics["counted"]} responses)</span></h2>
<div class="tiles">
<div class="tile"><div class="n bad">{_percent(metrics["appearance_rate"])}</div><div class="l">AI appearance rate</div>
<div class="d">{metrics["prompts_with_appearance"]} of {metrics["prompts_counted"]} prompts · {metrics["appeared"]} of {metrics["counted"]} responses</div></div>
<div class="tile"><div class="n">{metrics["listed_first"]}</div><div class="l">Times named first</div>
<div class="d">{_percent(metrics["listed_first"] / counted)} of all counted responses</div></div>
<div class="tile"><div class="n bad">{metrics["missed"]}</div><div class="l">Missed responses</div>
<div class="d">{_percent(metrics["missed"] / counted)} of all counted responses</div></div></div>

<h2><i>02</i>Competitor landscape<span>Who the assistants name, and which sources they cite</span></h2>
<div class="card"><h3>Share of answers naming each brand</h3><p>Each brand is measured only on the questions that do not name it, so a question such as "alternatives to X" does not count towards X.</p>{share_bars}</div>

{instead}
{cited}

<h2><i>03</i>Customer prompts tested<span>{esc(brand)} per engine: M = mentioned, NM = not mentioned{" · competitors: answers naming them" if top else ""}</span></h2>
<table><tr><th style="width:38px">No.</th><th>Customer search prompt</th>{"".join(f'<th class="e">{esc(e)}</th>' for e in engines)}{"".join(f'<th class="e c">{esc(name)}</th>' for name in top)}</tr>
{"".join(prompt_rows)}</table>

<h2><i>04</i>Brand perception and key insights</h2>
<div class="three"><div><h3>Positioning gap</h3><p>{esc(narrative["positioning_gap"])}</p></div>
<div><h3>Competitor proof</h3><p>{esc(narrative["competitor_proof"])}</p></div>
<div><h3>Peer signal</h3><p>{esc(narrative["peer_signal"])}</p></div></div>

{judged}
<div class="method"><b>Methodology</b><ul>{"".join(f"<li>{esc(note)}</li>" for note in methodology(results, metrics, narrative))}</ul></div>
<div class="foot"><span>{esc(brand)}{f" | Prepared by {prepared}" if prepared else ""}{f" | {contact}" if contact else ""}</span>
<span>{"Confidential" if report.get("confidential") else ""}</span></div>

<div class="answers"><h2><i>{"06" if judged else "05"}</i>Every answer<span>{metrics["total_responses"]} responses, as returned</span></h2>
{"".join(answers)}</div>
</div></body></html>
"""


def build_workbook(results: dict, metrics: dict, narrative: dict, path: str | Path) -> None:
    """Everything behind the report, one sheet each, with the full text of every answer."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()

    def sheet(title: str, header: list[str], rows: list[list], widths: list[int], wrap: tuple[int, ...] = ()):
        page = book.create_sheet(title)
        page.append(header)
        for cell in page[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="16233A")
        for row in rows:
            page.append([value if not isinstance(value, str) else value[:32000] for value in row])
        for index, width in enumerate(widths, start=1):
            page.column_dimensions[get_column_letter(index)].width = width
        for row in page.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=cell.column - 1 in wrap)
        page.freeze_panes = "A2"
        return page

    book.remove(book.active)
    low, high = metrics["interval"]
    sheet("Summary", ["Measure", "Value"], [
        ["Brand", metrics["brand"]], ["Date", results["created"][:10]], ["Headline", narrative["headline"]],
        ["Alert", narrative["alert"]],
        *[[f"Summary {n}", point] for n, point in enumerate(narrative.get("summary") or rule_summary(metrics), start=1)],
        *[[f"Named instead {n}", note] for n, note in enumerate(narrative.get("named_instead_notes", []), start=1)],
        ["Counted responses", metrics["counted"]],
        ["Responses naming the brand", metrics["appeared"]], ["AI appearance rate", round(metrics["appearance_rate"], 4)],
        ["Prompt-cluster range, low", round(low, 4)], ["Prompt-cluster range, high", round(high, 4)],
        ["Times named first", metrics["listed_first"]], ["Missed responses", metrics["missed"]],
        ["Prompts with an appearance", f"{metrics['prompts_with_appearance']} of {metrics['prompts_counted']}"],
        ["Failed requests", metrics["errors"]], ["Positioning gap", narrative["positioning_gap"]],
        ["Competitor proof", narrative["competitor_proof"]], ["Peer signal", narrative["peer_signal"]],
        ["Narrative written by", narrative["model"] or "rules"]], [30, 110], wrap=(1,))

    engines = metrics["engines"]
    rivals = [c["name"] for c in metrics["competitors"]]   # every competitor gets a column, most-mentioned first
    named_instead = {item["prompt_id"]: item["products"] for item in narrative.get("named_instead", [])}
    sheet("Prompts", ["No.", "Prompt", "Dimension", "Counted", *[f"{metrics['brand']} on {e}" for e in engines],
                      *[f"{name}: answers naming it" for name in rivals], "Products named in the answers"], [
        [p["id"], p["text"], p["dimension"], "no, names the brand" if p["branded"] else "yes",
         *[("" if p["branded"] else ("no answer" if not p["cells"][e]["answers"] else
            ("M" if p["cells"][e]["mentioned"] else "NM") if metrics["runs_per_prompt"] == 1 else
            f"{p['cells'][e]['mentioned']}/{p['cells'][e]['answers']}")) for e in engines],
         *[("" if p["branded"] or not p["answers"] else f"{p['named'][name]}/{p['answers']}") for name in rivals],
         ", ".join(f"{x['name']} ({x['answers']})" for x in named_instead.get(p["id"], []))]
        for p in metrics["prompts"]], [6, 90, 24, 20, *[16] * len(engines), *[18] * len(rivals), 80],
        wrap=(1, 4 + len(engines) + len(rivals)))
    sheet("Dimensions", ["Kind of question", "Prompts", "Counted responses", f"Responses naming {metrics['brand']}", "Appearance rate"],
          [[d["dimension"], _ids(d["prompts"]), d["counted"], d["appeared"], round(d["rate"], 4)]
           for d in sorted(metrics["by_dimension"], key=lambda d: d["rate"])], [34, 30, 20, 30, 18])

    notes = {(n["prompt_id"], n["engine"]): n for n in narrative.get("response_notes", [])}
    prompt_text = {p["id"]: p["text"] for p in metrics["prompts"]}
    sheet("Responses", ["No.", "Prompt", "Engine", "Model", "Run", "Counted", f"{metrics['brand']} mentioned", "Named first",
                        *[f"{name} mentioned" for name in rivals],
                        "Brands named, in order", "How the brand was described", "Recommendation", "Answer", "Sources", "Error"], [
        [row["prompt_id"], prompt_text[row["prompt_id"]], row["engine"], row["model"], row["run"],
         "yes" if row["counted"] else "no", "yes" if row["mentioned"] else "no", "yes" if row["first"] else "no",
         *[("" if row["error"] else "yes" if name in row["brands"] else "no") for name in rivals],
         ", ".join(row["brands"]), (notes.get((row["prompt_id"], row["engine"])) or {}).get("how_described", ""),
         (notes.get((row["prompt_id"], row["engine"])) or {}).get("recommendation", ""), row["text"],
         "\n".join(dict.fromkeys(s.get("url") or s.get("title", "") for s in row["sources"])), row["error"]]
        for row in metrics["rows"]],
        [6, 50, 12, 20, 6, 9, 12, 10, *[12] * len(rivals), 30, 36, 16, 110, 60, 30],
        wrap=(1, *[n + len(rivals) for n in (8, 9, 11, 12, 13)]))

    review = narrative.get("branded") or {}
    if review.get("judgments"):
        sheet("Branded answers", ["No.", "Prompt", "Engine", "Run", "Knowledge of the brand", "Sentiment", "Verdict", "Strengths stated",
                                  "Concerns stated", "Pricing stated", "Steers to", "Claims to check", "Cites brand site"], [
            [j["prompt_id"], prompt_text[j["prompt_id"]], j["engine"], j["run"], j["knowledge"], j["sentiment"], j["verdict"],
             "\n".join(j["strengths"]), "\n".join(j["concerns"]), j["pricing"], ", ".join(j["steers_to"]),
             "\n".join(j["claims_to_check"]), "yes" if j.get("cites_brand_site") else "no"]
            for j in review["judgments"]] + [["", "Summary", "", "", "", "", review["summary"]]],
            [6, 44, 12, 6, 14, 12, 60, 44, 44, 30, 26, 60, 12], wrap=(1, 6, 7, 8, 9, 11))

    def fair_share(c):
        return c["responses_excluding_those"] / c["counted_excluding_those"] if c["counted_excluding_those"] else 0.0
    sheet("Competitors", ["Brand", "Group", "Share of answers naming it", "Answers naming it", "Out of",
                          "Questions left out because they name it", "Answers naming it, all questions", "Share, all questions"], [
        [c["name"], c["group"], round(fair_share(c), 4), c["responses_excluding_those"], c["counted_excluding_those"],
         _ids(c["prompts_naming_it"]), c["responses"], round(c["rate"], 4)]
        for c in sorted([metrics["brand_row"]] + metrics["competitors"], key=lambda c: -fair_share(c))], [26, 10, 26, 18, 10, 38, 30, 20])

    sheet("Sources", ["Domain cited", "Tracked as", "Responses citing it", "Of which the brand was missing",
                      "Answers naming the site", "Cited by", "Pages cited most"],
          [[x["domain"], x["tracked"], x["responses"], x["when_brand_missing"], x["named_in"],
            ", ".join(f"{label} {n}" for label, n in x["by_engine"].items()),
            "\n".join(f"{page['path']} ({page['responses']})" for page in x["pages"])] for x in metrics["sources"]]
          + [["", "", "", "", "", "Note", note] for note in (narrative.get("source_notes") or rule_source_notes(metrics))],
          [34, 16, 18, 26, 22, 34, 110], wrap=(6,))
    sheet("Methodology", ["Note"], [[note] for note in methodology(results, metrics, narrative)], [150], wrap=(0,))
    evidence = metrics["visibility_evidence"]
    sheet("Visibility evidence", ["Measure", "Value"], [
        ["Owned-domain citation rate", evidence["citation_rate"]],
        ["Completed response coverage", evidence["completion_coverage"]],
        ["Missing or failed responses", evidence["missing_or_failed"]],
        ["Distinct unbranded prompts", evidence["distinct_prompts"]],
        ["Reviewed recommendation rate", evidence["recommendation_rate_reviewed"]],
        ["Recommendation review coverage", evidence["recommendation_review_coverage"]],
        *[[f"Cited host: {host}", count] for host, count in evidence["citations_by_exact_host"].items()]
    ], [48, 36])
    book.save(path)


def write_outputs(results: dict, out_dir: str | Path, narrative: dict | None = None, sample: bool = False) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    metrics = compute(results)
    from aeo_geo_check.audit.snapshots import dump
    dump(out_dir / "visibility-evidence.json", metrics["visibility_evidence"])
    narrative = narrative or results.get("analysis") or rule_narrative(metrics)
    results["analysis"] = narrative
    paths = {"results": out_dir / "results.json", "report": out_dir / "report.html", "workbook": out_dir / "answers.xlsx"}
    paths["results"].write_text(json.dumps(results, indent=1), encoding="utf-8")
    from aeo_geo_check.visibility.findability import assess, html_section
    from aeo_geo_check.visibility.metrics import html_summary
    found = assess(results)
    if found:
        dump(out_dir / "findability.json", found)
    rendered = build_html(results, metrics, narrative, sample)
    rendered = rendered.replace("</body>", html_section(found) + html_summary(metrics["visibility_evidence"]) + "</body>")
    paths["report"].write_text(rendered, encoding="utf-8")
    try:
        build_workbook(results, metrics, narrative, paths["workbook"])
    except ImportError:
        paths["workbook"] = None   # openpyxl isn't installed; the answers are still in results.json and the report
    return {"paths": paths, "metrics": metrics, "narrative": narrative}


def interpret(results: dict, metrics: dict, enabled: bool = True, client=None, log=print, branded: dict | None = None) -> dict:
    """The narrative: from a model when one is available, otherwise from rules. Never raises."""
    if not enabled or not results["config"].get("analysis", {}).get("enabled", True):
        return rule_narrative(metrics, "interpretation was turned off")
    if not metrics["counted"]:
        return rule_narrative(metrics, "there were no answers to interpret")
    try:
        narrative = analyze(results, metrics, client)
    except Exception as error:
        log(f"Interpretation by a model was skipped: {error}")
        return rule_narrative(metrics, str(error)[:160])
    if branded:
        narrative["branded"] = branded      # those answers have not changed, so the judgment stands
        return narrative
    return add_branded_review(results, metrics, narrative, client, log)


def add_branded_review(results: dict, metrics: dict, narrative: dict, client=None, log=print) -> dict:
    """Add the judgment of answers to prompts naming the brand, when there are any. Never raises."""
    if _branded_rows(metrics) and results["config"].get("analysis", {}).get("judge_branded", True):
        try:
            narrative["branded"] = judge_branded(results, metrics, client)
        except Exception as error:
            log(f"Judging the branded answers was skipped: {error}")
    return narrative


# --------------------------------------------------------------------------- demo

def demo_results() -> dict:
    """Made-up answers for a made-up brand, to show the report without any API keys."""
    config = validate_config(json.loads(files("aeo_geo_check.resources").joinpath("demo_visibility.json").read_text(encoding="utf-8")))
    brand = config["brand"]["name"]
    leaders = [c["name"] for c in config["competitors"] if c["group"] == "leader"]
    peers = [c["name"] for c in config["competitors"] if c["group"] == "peer"]
    plan = {  # which engines name the brand for each prompt; anything not listed does not
        2: {"ChatGPT": True, "Claude": True, "Gemini": True}, 3: {"ChatGPT": True}, 4: {"ChatGPT": True},
        7: {"ChatGPT": True, "Gemini": True}}

    def ask(prompt: str, engine: dict) -> dict:
        number = next(p["id"] for p in config["prompts"] if p["text"] == prompt)
        named = plan.get(number, {}).get(engine["label"], False) or brand.lower() in prompt.lower()
        first = named and number in (2, 4) and engine["label"] == "ChatGPT"
        names = leaders[: 3 if (number + len(engine["label"])) % 4 else 2]
        if (number + len(engine["label"])) % 2:
            names = names + peers[:1]
        if named:
            names = [brand] + names if first else names + [brand]
        lines = [f"{position}. {name}: a commonly cited option for this need." for position, name in enumerate(names, start=1)]
        return {"text": "Here are platforms often recommended for this:\n" + "\n".join(lines), "model": engine["model"],
                "sources": [{"url": f"https://www.{names[0].lower().replace(' ', '')}.example/product", "title": ""},
                            {"url": "https://reviews.example/best-platforms", "title": ""}]}

    return run(config, ask=ask, log=lambda line: None)


# ---------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aeo-geo visibility", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="ask the assistants and write the report")
    runner.add_argument("--config", default="workspace/config/visibility.json")
    runner.add_argument("--env", default=".env", help="file of KEY=VALUE lines holding the API keys")
    runner.add_argument("--out-dir", default="workspace/visibility")
    runner.add_argument("--prompts", default="", help="ask only these prompts, by number: for example 3,20-25. "
                        "The report goes to its own folder")
    runner.add_argument("--dry-run", action="store_true", help="show what would be asked, and call nothing")
    runner.add_argument("--max-calls", type=int, default=200, help="refuse to run if more calls than this are planned")
    runner.add_argument("--no-analysis", action="store_true", help="write the report by rules, without a model")
    runner.add_argument("--pause", type=float, default=0.5, help="seconds to wait between calls")
    runner.add_argument("--min-appearance-rate", type=float, default=0.0, help="exit with status 1 below this rate (0 to 1)")
    rebuild = commands.add_parser("report", help="rebuild the report from saved results, without asking again")
    rebuild.add_argument("--results", required=True)
    rebuild.add_argument("--env", default=".env")
    rebuild.add_argument("--analysis", action="store_true", help="interpret the saved answers again with a model")
    rebuild.add_argument("--merge", default="", help="another results.json to add to this one: its prompts and answers "
                         "join the report, which is then interpreted again")
    rebuild.add_argument("--judge", action="store_true",
                         help="judge the saved answers to prompts naming the brand, keeping the rest of the report")
    demo = commands.add_parser("demo", help="write a sample report from made-up answers")
    demo.add_argument("--out-dir", default="workspace/visibility/demo")
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            written = write_outputs(demo_results(), args.out_dir, sample=True)
        elif args.command == "report":
            load_env(args.env)
            results = json.loads(Path(args.results).read_text(encoding="utf-8"))
            kept = None if args.judge else (results.get("analysis") or {}).get("branded")
            narrative = interpret(results, compute(results), branded=kept) if args.analysis else None
            if args.merge:
                review = (results.get("analysis") or {}).get("branded")
                extra = json.loads(Path(args.merge).read_text(encoding="utf-8"))
                results = merge_results(results, extra)
                metrics = compute(results)
                rejudge = any(p["branded"] for p in metrics["prompts"] if p["id"] in results["merged"][-1]["prompts"])
                narrative = interpret(results, metrics, branded=None if rejudge else review)
            elif args.judge and not args.analysis:
                metrics = compute(results)
                narrative = add_branded_review(results, metrics, results.get("analysis") or rule_narrative(metrics))
            written = write_outputs(results, Path(args.results).parent, narrative)
        else:
            load_env(args.env)
            config = load_config(args.config)
            if args.prompts:
                select_prompts(config, args.prompts)
            calls = planned_calls(config)
            judged = config["analysis"].get("judge_branded", True) and any(
                first_mention(p["text"], config["brand"]) is not None for p in config["prompts"])
            interpreting = "2 calls" if judged else "1 call"
            missing = sorted({e["api_key_env"] for e in config["engines"] if not os.environ.get(e["api_key_env"])})
            print(f"{len(config['prompts'])} prompts x {len(config['engines'])} engines x "
                  f"{config['runs_per_prompt']} run(s) = {calls} calls"
                  + ("" if args.no_analysis or not config["analysis"]["enabled"] else f", plus {interpreting} to interpret the answers"))
            for engine in config["engines"]:
                state = "key found" if os.environ.get(engine["api_key_env"]) else f"{engine['api_key_env']} NOT SET"
                print(f"  {engine['label']:<10} {engine['provider']:<10} {engine['model']:<22} "
                      f"web search {'on' if engine['web_search'] else 'off'}  {state}")
            if args.dry_run:
                return 0
            if calls > args.max_calls:
                raise ConfigError(f"{calls} calls are planned, above --max-calls {args.max_calls}. Raise it to go ahead.")
            if missing:
                print(f"Warning: {', '.join(missing)} not set. Those engines will be recorded as failed.", file=sys.stderr)
            results = run(config, pause_seconds=args.pause)
            narrative = interpret(results, compute(results), enabled=not args.no_analysis)
            slug = re.sub(r"[^a-z0-9]+", "-", config["brand"]["name"].lower()).strip("-")
            subset = "-prompts-" + re.sub(r"[^0-9-]+", "_", args.prompts.replace(" ", "")) if args.prompts else ""
            written = write_outputs(results, Path(args.out_dir) / f"{slug}-{results['created'][:10]}{subset}", narrative)
    except (ConfigError, OSError, json.JSONDecodeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    metrics, paths = written["metrics"], written["paths"]
    print(f"\n{written['narrative']['headline']}")
    print(f"{metrics['brand']}: named in {appearance_in_words(metrics)} "
          f"({_percent(metrics['appearance_rate'])}), first in {metrics['listed_first']}.")
    print(f"Report:   {paths['report']}")
    print(f"Answers:  {paths['workbook'] or 'not written (pip install openpyxl); see results.json'}")
    print(f"Raw data: {paths['results']}")
    if args.command == "run" and metrics["appearance_rate"] < args.min_appearance_rate:
        print(f"Below the minimum appearance rate of {args.min_appearance_rate:.0%}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
