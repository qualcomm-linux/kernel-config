#!/usr/bin/env python3
"""Helpers for qcom-next candidate builds.

Subcommands:

  diff BEFORE AFTER
      Print the topic branches whose sha or tag differs between two
      qcom-next.yaml revisions, one per line. Used to work out which topics a
      given kernel-config PR promotes.

  promotion-table BEFORE AFTER
      Print a Markdown table of changed baseline and topic branch pins from
      two qcom-next/topics.yaml manifests. Used by kernel tag promotions.

  blame --prs PRS_JSON [--conflicts TOPIC_CONFLICT] [--merge-log MERGE_LOG]
      Map the topics that automerge reported as conflicting back to the PRs
      that promoted them. Emits JSON on stdout:

        {
          "conflicts":    ["tech/mm/drm", ...],
          "blamed":       [{"number": 12, "topics": ["tech/mm/drm"]}, ...],
          "unattributed": ["tech/all/config", ...]
        }

      Conflicting topics are collected from two sources, so the result is the
      same whichever way automerge is invoked:

        topic_conflict   written by log-parser.sh from "Merge conflict : ..."
                         lines, which automerge only emits with --pass.
        merge.log        "Merge failed, <topic> <url> <branch>" lines, which
                         automerge emits in both modes. Without --pass it then
                         aborts the merge and exits non-zero, so this is the
                         only source available in that mode.

      `unattributed` lists conflicting topics that no PR in the batch touched.
      Those cannot be fixed by dropping a PR and must fail the run, otherwise
      the candidate would silently ship without them.
"""

from __future__ import annotations

import argparse
import json
import re
import sys


def load_yaml(path: str):
    try:
        import yaml
    except ImportError:
        print("::error title=qcom-next::PyYAML is required", file=sys.stderr)
        sys.exit(1)
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def manifest_of(path: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    data = load_yaml(path)
    if not isinstance(data, dict):
        return {}, {}

    baseline_data = data.get("baseline")
    baseline = {
        "tag": str(baseline_data.get("tag") or ""),
        "sha": str(baseline_data.get("sha") or ""),
    } if isinstance(baseline_data, dict) else {}

    topics = {}
    for item in data.get("topics") or []:
        if not isinstance(item, dict):
            continue
        branch = item.get("branch") or item.get("name")
        if not branch:
            continue
        topics[str(branch)] = {
            "sha": str(item.get("sha") or ""),
            "tag": str(item.get("tag") or ""),
        }
    return baseline, topics


def topics_of(path: str) -> dict[str, dict[str, str]]:
    return manifest_of(path)[1]


def cmd_diff(args) -> int:
    before = topics_of(args.before)
    after = topics_of(args.after)

    changed = set()
    for branch, entry in after.items():
        if before.get(branch) != entry:
            changed.add(branch)
    changed.update(set(before) - set(after))

    for branch in sorted(changed):
        print(branch)
    return 0


def markdown_revision(entry: dict[str, str]) -> str:
    tag = entry.get("tag", "")
    sha = entry.get("sha", "")
    values = [tag] if tag else []
    if sha:
        values.append(f"`{sha}`")
    return " ".join(values) or "-"


def cmd_promotion_table(args) -> int:
    before_baseline, before_topics = manifest_of(args.before)
    after_baseline, after_topics = manifest_of(args.after)

    rows = []
    if before_baseline != after_baseline:
        rows.append(("Baseline", markdown_revision(before_baseline), markdown_revision(after_baseline)))

    for branch in sorted(set(before_topics) | set(after_topics)):
        before = before_topics.get(branch, {})
        after = after_topics.get(branch, {})
        if before != after:
            rows.append((f"`{branch}`", markdown_revision(before), markdown_revision(after)))

    print("| Baseline / topic branch | Old | New |")
    print("| --- | --- | --- |")
    if rows:
        for row in rows:
            print("| " + " | ".join(row) + " |")
    else:
        print("| No manifest changes | - | - |")
    return 0


def read_conflicts(path: str | None) -> list[str]:
    """Parse automerge's topic_conflict file.

    Format written by log-parser.sh:

        Name                           SHA
        --------------------------------------------------------
        tech/mm/drm                    <sha>
    """
    topics: list[str] = []
    if not path:
        return topics
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return topics

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("-") or stripped.startswith("Name"):
            continue
        topics.append(stripped.split()[0])
    return topics


def read_merge_failures(path: str | None) -> list[str]:
    """Topics from automerge's "Merge failed, <topic> <url> <branch>" lines.

    Only the three-field form names a topic. The interactive variants
    ("Merge failed, manual merge" and "Merge failed before creating
    MERGE_HEAD...") carry no topic and are ignored.
    """
    if not path:
        return []
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except FileNotFoundError:
        return []

    topics = []
    pattern = re.compile(r"^Merge failed,\s+(\S+)\s+(\S+)\s+(\S+)\s*$", re.M)
    for match in pattern.finditer(text):
        topics.append(match.group(1))
    return topics


def cmd_blame(args) -> int:
    conflicts = read_conflicts(args.conflicts) + read_merge_failures(args.merge_log)

    with open(args.prs, encoding="utf-8") as handle:
        prs = json.load(handle)

    blamed = []
    claimed = set()
    for pr in prs:
        owned = sorted(set(pr.get("topics") or []) & set(conflicts))
        if owned:
            blamed.append({"number": pr["number"], "topics": owned})
            claimed.update(owned)

    unattributed = sorted(set(conflicts) - claimed)

    json.dump(
        {
            "conflicts": sorted(set(conflicts)),
            "blamed": sorted(blamed, key=lambda item: item["number"]),
            "unattributed": unattributed,
        },
        sys.stdout,
        indent=2,
    )
    print()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    diff = sub.add_parser("diff", help="topics changed between two qcom-next.yaml")
    diff.add_argument("before")
    diff.add_argument("after")
    diff.set_defaults(func=cmd_diff)

    promotion_table = sub.add_parser(
        "promotion-table",
        help="Markdown table of changed qcom-next/topics.yaml pins",
    )
    promotion_table.add_argument("before")
    promotion_table.add_argument("after")
    promotion_table.set_defaults(func=cmd_promotion_table)

    blame = sub.add_parser("blame", help="map conflicting topics back to PRs")
    blame.add_argument("--prs", required=True)
    blame.add_argument("--conflicts", help="automerge topic_conflict file")
    blame.add_argument("--merge-log", help="automerge merge.log")
    blame.set_defaults(func=cmd_blame)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
