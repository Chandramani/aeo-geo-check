"""Single entry point; each workflow keeps its own argument parser."""

from __future__ import annotations

import importlib
import sys

COMMANDS = {
    "audit": ("audit.core", "Audit individual pages"),
    "site": ("audit.site", "Crawl and audit configured sites"),
    "visibility": (
        "visibility.tracker",
        "Measure visibility, generate reports or run the offline demo",
    ),
    "visibility-compare": (
        "visibility.metrics",
        "Inspect or compare saved visibility evidence",
    ),
    "draft-questions": (
        "visibility.findability",
        "Draft one visibility prompt per help article, with that article expected",
    ),
    "facts": ("audit.facts", "Check the site states the facts buyers ask about"),
    "cited-pages": (
        "visibility.cited",
        "Check whether the pages assistants cite most mention the brand",
    ),
    "evaluate": ("evaluation.tasks", "Draft, export or score reviewed page tasks"),
}


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print("Usage: aeo-geo COMMAND [options]\n")
        for name, (_, description) in COMMANDS.items():
            print(f"  {name:<20} {description}")
        print("\nUse COMMAND --help for workflow options.")
        return 0
    command = args.pop(0)
    if command not in COMMANDS:
        print(
            f"Unknown command: {command}. Use --help to list commands.", file=sys.stderr
        )
        return 2
    module = importlib.import_module("aeo_geo_check." + COMMANDS[command][0])
    result = module.main(args)
    return result if isinstance(result, int) else 0
