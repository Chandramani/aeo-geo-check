"""Citation evidence, prompt-cluster uncertainty and comparable saved-run changes."""

from __future__ import annotations

import argparse
import json
import random
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from agent_readiness_check.audit.snapshots import dump


def domain(source):
    title = (source.get("title") or "").lower().strip()
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", title):
        return title.removeprefix("www.")
    return (
        (urlsplit(source.get("url") or "").hostname or "").lower().removeprefix("www.")
    )


def cluster_interval(groups, samples=2000, seed=42):
    if len(groups) < 2:
        return None
    rng = random.Random(seed)
    values = list(groups.values())
    estimates = []
    for _ in range(samples):
        selected = rng.choices(values, k=len(values))
        total = sum(v[1] for v in selected)
        if total:
            estimates.append(sum(v[0] for v in selected) / total)
    estimates.sort()
    if not estimates:
        return None
    return [estimates[int((len(estimates) - 1) * p)] for p in (0.025, 0.975)]


def enrich(results, metrics):
    config = results["config"]
    eligible = {p["id"] for p in metrics["prompts"] if not p["branded"]}
    engines = {e["label"] for e in config["engines"]}
    runs = int(config["runs_per_prompt"])
    slots = set()
    for row in results["responses"]:
        slot = (row["prompt_id"], row["engine"], row.get("run", 1))
        if slot in slots:
            raise ValueError("Duplicate response slot")
        slots.add(slot)
    expected = {
        (pid, engine, n)
        for pid in eligible
        for engine in engines
        for n in range(1, runs + 1)
    }
    relevant = [
        r
        for r in metrics["rows"]
        if (r["prompt_id"], r["engine"], r.get("run", 1)) in expected
    ]
    complete = [r for r in relevant if not r["error"]]
    roots = {d.lower().removeprefix("www.") for d in config["brand"].get("domains", [])}
    groups = {pid: [0, 0] for pid in eligible}
    counts, owned_citations = defaultdict(int), 0
    reviewed = []
    for row in complete:
        groups[row["prompt_id"]][0] += bool(row["mentioned"])
        groups[row["prompt_id"]][1] += 1
        hosts = {domain(s) for s in row["sources"]}
        owned = {
            h
            for h in hosts
            if any(h == root or h.endswith("." + root) for root in roots)
        }
        owned_citations += bool(owned)
        for host in owned:
            counts[host] += 1
        label = row.get("recommendation")
        if (
            isinstance(label, dict)
            and label.get("review_status") == "reviewed"
            and label.get("reviewer")
            and type(label.get("value")) is bool
        ):
            reviewed.append(label["value"])
    coverage = len(complete) / len(expected) if expected else None
    interval = cluster_interval(groups)
    return {
        "expected_unbranded_responses": len(expected),
        "completed_unbranded_responses": len(complete),
        "completion_coverage": coverage,
        "missing_or_failed": len(expected) - len(complete),
        "citation_rate": owned_citations / len(complete) if complete else None,
        "responses_citing_owned_domain": owned_citations,
        "citations_by_exact_host": dict(sorted(counts.items())),
        "recommendation_rate_reviewed": sum(reviewed) / len(reviewed)
        if reviewed
        else None,
        "recommendation_review_coverage": len(reviewed) / len(complete)
        if complete
        else 0,
        "prompt_cluster_interval": interval,
        "distinct_prompts": len(groups),
        "bootstrap_samples": 2000,
        "seed": 42,
        "trend_sample_ready": coverage is not None
        and coverage >= 0.9
        and len(groups) >= 5,
        "interval_note": "Empirical resampling by prompt, retaining engines and repeats together. Conditional on these prompts and observed outputs; degenerate intervals do not establish certainty.",
    }


def signature(results):
    config = results["config"]
    return {
        "brand": config["brand"],
        "prompts": config["prompts"],
        "engines": config["engines"],
        "runs_per_prompt": config["runs_per_prompt"],
    }


def compare_runs(before, after):
    from agent_readiness_check.visibility import tracker as av

    if signature(before) != signature(after):
        raise ValueError(
            "Compare identical brands, prompts, engines, model IDs, search settings and repeat counts"
        )
    a, b = av.compute(before), av.compute(after)
    if (
        not a["visibility_evidence"]["trend_sample_ready"]
        or not b["visibility_evidence"]["trend_sample_ready"]
    ):
        raise ValueError(
            "Trend comparison requires at least five prompts and 90% completed responses in both runs"
        )
    for label in a["engines"]:
        actual_a = {
            r.get("model")
            for r in before["responses"]
            if r["engine"] == label and not r["error"]
        }
        actual_b = {
            r.get("model")
            for r in after["responses"]
            if r["engine"] == label and not r["error"]
        }
        if actual_a != actual_b:
            raise ValueError(
                "Actual answering models changed, including provider fallbacks"
            )

    def prompt_rates(metrics):
        values = defaultdict(list)
        for row in metrics["rows"]:
            if row["counted"]:
                values[row["prompt_id"]].append(bool(row["mentioned"]))
        return {pid: sum(v) / len(v) for pid, v in values.items()}

    pa, pb = prompt_rates(a), prompt_rates(b)
    if pa.keys() != pb.keys():
        raise ValueError("Prompt completion sets differ")
    deltas = [pb[pid] - pa[pid] for pid in sorted(pa)]
    rng = random.Random(42)
    estimates = sorted(
        sum(rng.choices(deltas, k=len(deltas))) / len(deltas) for _ in range(2000)
    )
    return {
        "appearance_change_prompt_mean": sum(deltas) / len(deltas),
        "paired_prompt_bootstrap_ci95": [estimates[49], estimates[1949]],
        "citation_rate_before": a["visibility_evidence"]["citation_rate"],
        "citation_rate_after": b["visibility_evidence"]["citation_rate"],
        "prompts": len(deltas),
        "seed": 42,
        "samples": 2000,
        "note": "Observed API changes under matching settings, not proof a website edit caused them.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-readiness visibility-compare", description=__doc__.splitlines()[0])
    parser.add_argument("--results", required=True)
    parser.add_argument("--baseline")
    parser.add_argument("--output", default="workspace/visibility/evidence.json")
    args = parser.parse_args(argv)
    from agent_readiness_check.visibility import tracker as av

    result = json.loads(Path(args.results).read_text())
    evidence = (
        compare_runs(json.loads(Path(args.baseline).read_text()), result)
        if args.baseline
        else av.compute(result)["visibility_evidence"]
    )
    dump(args.output, evidence)
    print(json.dumps(evidence, indent=2))


def html_summary(evidence):
    import html

    def percent(value):
        return "Not measured" if value is None else f"{value:.1%}"

    hosts = "".join(
        f"<li>{html.escape(host)}: {count} responses</li>"
        for host, count in evidence["citations_by_exact_host"].items()
    )
    return (
        '<section style="margin:24px 0;padding:18px;border:1px solid #ddd;border-radius:8px">'
        "<h2>Citation and recommendation evidence</h2>"
        f"<p>Responses citing your domains: <strong>{percent(evidence['citation_rate'])}</strong>. "
        f"Completed response coverage: {percent(evidence['completion_coverage'])}.</p>"
        f"<ul>{hosts}</ul><p>Recommendation rate among reviewed answers: "
        f"{percent(evidence['recommendation_rate_reviewed'])}; review coverage "
        f"{percent(evidence['recommendation_review_coverage'])}.</p>"
        "<p>Mentions and citations do not establish a recommendation. Unreviewed recommendations are unmeasured.</p></section>"
    )


if __name__ == "__main__":
    main()
