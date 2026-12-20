#!/usr/bin/env python3
"""Validate and combine category LAVA results for one legacy target artifact."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any


class AggregationError(ValueError):
    """Raised when one expected category did not produce usable results."""


def load_json(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError as error:
        raise AggregationError(f"Missing artifact file: {path.name}") from error
    except json.JSONDecodeError as error:
        raise AggregationError(f"Invalid JSON in {path.name}: {error}") from error


def require_string(value: Any, description: str) -> str:
    if not isinstance(value, str) or not value:
        raise AggregationError(f"{description} must be a non-empty string")
    return value


def status_by_category(input_dir: Path) -> dict[str, dict[str, Any]]:
    statuses: dict[str, dict[str, Any]] = {}
    for path in sorted(input_dir.rglob("status-*.json")):
        data = load_json(path)
        if not isinstance(data, dict) or "category" not in data:
            continue
        category = require_string(data["category"], f"{path.name}.category")
        if category in statuses:
            raise AggregationError(f"Duplicate status artifacts for category {category}")
        statuses[category] = data
    return statuses


def result_file(input_dir: Path, name: str) -> Path:
    matches = sorted(input_dir.rglob(name))
    if len(matches) != 1:
        raise AggregationError(f"Expected one result artifact named {name}, found {len(matches)}")
    return matches[0]


def expected_categories(raw: str) -> list[str]:
    try:
        categories = json.loads(raw)
    except json.JSONDecodeError as error:
        raise AggregationError(f"Invalid expected category list: {error}") from error
    if not isinstance(categories, list) or not categories:
        raise AggregationError("Expected category list must be a non-empty array")
    if any(not isinstance(category, str) or not category for category in categories):
        raise AggregationError("Expected category list contains an invalid name")
    if len(set(categories)) != len(categories):
        raise AggregationError("Expected category list contains duplicates")
    return categories


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--expected-categories", required=True)
    parser.add_argument("--result-output", type=Path, required=True)
    parser.add_argument("--job-info-output", type=Path, required=True)
    parser.add_argument("--build-type", required=True)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--image-type", required=True)
    parser.add_argument("--workflow-url", required=True)
    args = parser.parse_args()

    try:
        categories = expected_categories(args.expected_categories)
        statuses = status_by_category(args.input_dir)
        results: list[dict[str, str]] = []
        job_lines: list[str] = []

        for category in categories:
            status = statuses.get(category)
            if status is None:
                raise AggregationError(f"{category} did not upload a status artifact")
            if status.get("state") != "complete":
                detail = status.get("state", "unknown")
                raise AggregationError(f"{category} did not complete: {detail}")
            result_name = require_string(status.get("result_file"), f"{category}.result_file")
            category_results = load_json(result_file(args.input_dir, result_name))
            if not isinstance(category_results, list) or not category_results:
                raise AggregationError(f"{category} result artifact is empty")
            for item in category_results:
                if not isinstance(item, dict):
                    raise AggregationError(f"{category} result artifact has an invalid entry")
                name = require_string(item.get("name"), f"{category} result name")
                result = require_string(item.get("result"), f"{category} result for {name}")
                results.append({"name": name, "result": result, "category": category})

            job_id = require_string(status.get("job_id"), f"{category}.job_id")
            job_url = require_string(status.get("job_url"), f"{category}.job_url")
            test_count = status.get("test_count", "unknown")
            job_lines.append(
                f"- {category}: [LAVA job {job_id}]({job_url}) ({test_count} test definitions)"
            )

        args.result_output.parent.mkdir(parents=True, exist_ok=True)
        args.result_output.write_text(json.dumps(results), encoding="utf-8")
        args.job_info_output.parent.mkdir(parents=True, exist_ok=True)
        args.job_info_output.write_text(
            "\n".join(
                [
                    f"- [{args.image_type} Job category jobs on {args.machine}]({args.workflow_url})",
                    *job_lines,
                    "",
                ]
            ),
            encoding="utf-8",
        )
        print(json.dumps({"categories": len(categories), "results": len(results)}))
        return 0
    except AggregationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
