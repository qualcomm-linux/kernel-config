#!/usr/bin/env python3
"""Resolve Yocto LAVA category jobs from the target policy."""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


class PolicyError(ValueError):
    """Raised when the policy or requested target selection is invalid."""


def load_json(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError as error:
        raise PolicyError(f"File not found: {path}") from error
    except json.JSONDecodeError as error:
        raise PolicyError(f"Invalid JSON in {path}: {error}") from error


def require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PolicyError(f"{name} must be an object")
    return value


def require_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise PolicyError(f"{name} must be a non-empty string")
    return value


def require_string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise PolicyError(f"{name} must be a list of non-empty strings")
    return value


def require_positive_integer(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise PolicyError(f"{name} must be a positive integer")
    return value


def fetch_legacy_suite(
    test_definitions_repository: str,
    testkit_revision: str,
    legacy_suite: str,
) -> str:
    """Fetch the legacy suite YAML from the test definitions repository.

    Creates a temporary bare git repo, shallow-fetches the requested revision,
    and reads the suite file content without a full clone.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        with tempfile.TemporaryDirectory(prefix="suite-fetch-") as tmpdir:
            subprocess.run(
                ["git", "init", "--bare"],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                check=True,
                timeout=30,
            )
            subprocess.run(
                [
                    "git",
                    "fetch",
                    "--depth=1",
                    test_definitions_repository,
                    testkit_revision,
                ],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                check=True,
                timeout=90,
            )
            result = subprocess.run(
                ["git", "show", f"FETCH_HEAD:{legacy_suite}"],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                check=True,
                timeout=30,
            )
            return result.stdout.decode("utf-8")
    except subprocess.CalledProcessError as error:
        stderr = error.stderr.decode("utf-8", errors="replace").strip() if error.stderr else ""
        raise PolicyError(
            f"Failed to fetch legacy suite {legacy_suite!r} at "
            f"{testkit_revision!r} from {test_definitions_repository!r}: {stderr}"
        ) from error
    except subprocess.TimeoutExpired as error:
        raise PolicyError(
            f"Timed out fetching legacy suite {legacy_suite!r} from "
            f"{test_definitions_repository!r}"
        ) from error


def machine_records(machines: dict[str, Any]) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for config_name, value in machines.items():
        record = require_mapping(value, f"MACHINES.json target {config_name}")
        machine = require_string(record.get("machine"), f"MACHINES.json target {config_name}.machine")
        rootfs = require_string(record.get("rootfs"), f"MACHINES.json target {config_name}.rootfs")
        if machine in records:
            raise PolicyError(f"MACHINES.json defines {machine} more than once")
        records[machine] = {
            "machine": machine,
            "rootfs": rootfs,
            "lavaname": record.get("lavaname", ""),
            "flash_type": record.get("flash_type", ""),
            "hypervisor": record.get("hypervisor", ""),
            "build_types": require_string_list(
                record.get("build_types", []), f"MACHINES.json target {config_name}.build_types"
            ),
        }
    return records


def validate_policy(policy: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    if policy.get("version") != 1:
        raise PolicyError("Unsupported LAVA category policy version")

    source = require_mapping(policy.get("source"), "source")
    for field in (
        "repository",
        "revision",
        "project",
        "test_definitions_repository",
        "testkit_revision",
    ):
        require_string(source.get(field), f"source.{field}")

    categories = require_mapping(policy.get("categories"), "categories")
    if not categories:
        raise PolicyError("categories must not be empty")
    for name, value in categories.items():
        category = require_mapping(value, f"categories.{name}")
        require_positive_integer(
            category.get("test_timeout_minutes"), f"categories.{name}.test_timeout_minutes"
        )
        requirements = category.get("requires", {})
        require_mapping(requirements, f"categories.{name}.requires")

    profiles = require_mapping(policy.get("profiles"), "profiles")
    if set(profiles) != {"yocto"}:
        raise PolicyError("profiles must contain only the yocto category profile")
    for build_type, selected in profiles.items():
        profile_categories = require_string_list(selected, f"profiles.{build_type}")
        if len(set(profile_categories)) != len(profile_categories):
            raise PolicyError(f"profiles.{build_type} contains duplicate categories")
        for category in profile_categories:
            if category not in categories:
                raise PolicyError(f"profiles.{build_type} references unknown category {category}")

    legacy_suites = require_mapping(policy.get("legacy_suites"), "legacy_suites")
    if set(legacy_suites) != set(profiles):
        raise PolicyError("legacy_suites must match the category profiles")
    for build_type in profiles:
        image_suites = require_mapping(legacy_suites.get(build_type), f"legacy_suites.{build_type}")
        for image_type in ("multimedia", "proprietary"):
            suite = require_string(
                image_suites.get(image_type), f"legacy_suites.{build_type}.{image_type}"
            )
            if not suite.startswith("Runner/plans/") or not suite.endswith(".yaml"):
                raise PolicyError(
                    f"legacy_suites.{build_type}.{image_type} must be a Runner/plans YAML path"
                )

    targets = require_mapping(policy.get("targets"), "targets")
    unknown_targets = sorted(set(targets) - set(records))
    missing_targets = sorted(set(records) - set(targets))
    if unknown_targets:
        raise PolicyError(f"Policy has unknown targets: {', '.join(unknown_targets)}")
    if missing_targets:
        raise PolicyError(f"Policy is missing targets: {', '.join(missing_targets)}")
    for machine, value in targets.items():
        target = require_mapping(value, f"targets.{machine}")
        for category in require_string_list(target.get("exclude", []), f"targets.{machine}.exclude"):
            if category not in categories:
                raise PolicyError(f"targets.{machine}.exclude references unknown category {category}")

    group_rules = require_mapping(policy.get("group_rules", {}), "group_rules")
    for group_name, prefixes in group_rules.items():
        if group_name not in categories:
            raise PolicyError(f"group_rules key {group_name!r} is not a known category")
        require_string_list(prefixes, f"group_rules.{group_name}")


def selected_records(
    records: dict[str, dict[str, Any]],
    requested_machines: list[str],
    rootfs_matrix: list[Any] | None,
) -> list[dict[str, Any]]:
    if requested_machines and rootfs_matrix is not None:
        raise PolicyError("Use either --machine or --rootfs-matrix, not both")
    if not requested_machines and rootfs_matrix is None:
        raise PolicyError("Specify at least one --machine or a --rootfs-matrix")

    if requested_machines:
        selected: list[dict[str, Any]] = []
        for machine in requested_machines:
            record = records.get(machine)
            if record is None:
                raise PolicyError(f"Unknown machine: {machine}")
            selected.append(record)
        return selected

    if not isinstance(rootfs_matrix, list):
        raise PolicyError("rootfs matrix must be an array")

    selected = []
    for item in rootfs_matrix:
        matrix_target = require_mapping(item, "rootfs matrix target")
        machine = require_string(matrix_target.get("machine"), "rootfs matrix target.machine")
        record = records.get(machine)
        if record is None:
            raise PolicyError(f"Rootfs matrix includes unknown machine: {machine}")
        rootfs = matrix_target.get("rootfs")
        if rootfs is not None and rootfs != record["rootfs"]:
            raise PolicyError(
                f"Rootfs matrix has {machine} rootfs {rootfs!r}, expected {record['rootfs']!r}"
            )
        selected.append(record)
    return selected


def requirement_matches(requirements: dict[str, Any], record: dict[str, Any]) -> bool:
    for field, wanted in requirements.items():
        actual = record.get(field)
        if isinstance(wanted, list):
            if actual not in wanted:
                return False
        elif actual != wanted:
            return False
    return True


def category_selection(
    policy: dict[str, Any],
    record: dict[str, Any],
    build_type: str,
    requested_categories: list[str],
) -> list[str]:
    categories = require_mapping(policy["categories"], "categories")
    profiles = require_mapping(policy["profiles"], "profiles")
    if build_type not in profiles:
        raise PolicyError(f"No category profile for build type {build_type}")
    if record["build_types"] and build_type not in record["build_types"]:
        if requested_categories:
            raise PolicyError(f"{record['machine']} does not support {build_type} builds")
        return []

    selected = require_string_list(profiles[build_type], f"profiles.{build_type}")
    excluded = set(require_string_list(policy["targets"][record["machine"]].get("exclude", []), "exclude"))
    selected = [
        category
        for category in selected
        if category not in excluded
        and requirement_matches(require_mapping(categories[category].get("requires", {}), "requires"), record)
    ]

    if requested_categories:
        unknown = sorted(set(requested_categories) - set(categories))
        if unknown:
            raise PolicyError(f"Unknown category: {', '.join(unknown)}")
        unavailable = [category for category in requested_categories if category not in selected]
        if unavailable:
            raise PolicyError(
                f"{record['machine']} does not support requested {build_type} categories: "
                f"{', '.join(unavailable)}"
            )
        requested = set(requested_categories)
        selected = [category for category in selected if category in requested]
    return selected


def parse_categories(values: list[str]) -> list[str]:
    categories: list[str] = []
    for value in values:
        categories.extend(item for item in value.split(",") if item)
    return categories


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--machines", type=Path, required=True)
    parser.add_argument("--machine", action="append", default=[])
    parser.add_argument("--rootfs-matrix", help="JSON array emitted by the loading action")
    parser.add_argument("--build-type", choices=("yocto",))
    parser.add_argument("--image-type", choices=("multimedia", "proprietary"), default="multimedia")
    parser.add_argument("--category", action="append", default=[])
    parser.add_argument("--check", action="store_true", help="Validate policy coverage without selecting jobs")
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args()

    try:
        policy = require_mapping(load_json(args.policy), "policy")
        records = machine_records(require_mapping(load_json(args.machines), "MACHINES.json"))
        validate_policy(policy, records)
        if args.check:
            return 0
        if not args.build_type:
            raise PolicyError("--build-type is required unless --check is used")
        matrix = json.loads(args.rootfs_matrix) if args.rootfs_matrix is not None else None
        targets = selected_records(records, args.machine, matrix)
        requested_categories = parse_categories(args.category)
        source = require_mapping(policy["source"], "source")
        categories = require_mapping(policy["categories"], "categories")
        legacy_suites = require_mapping(policy["legacy_suites"], "legacy_suites")
        image_suites = require_mapping(
            legacy_suites.get(args.build_type), f"legacy_suites.{args.build_type}"
        )
        legacy_suite = require_string(
            image_suites.get(args.image_type),
            f"legacy_suites.{args.build_type}.{args.image_type}",
        )
        suite_content = fetch_legacy_suite(
            source["test_definitions_repository"],
            source["testkit_revision"],
            legacy_suite,
        )
        legacy_suite_b64 = base64.b64encode(suite_content.encode("utf-8")).decode("ascii")
        group_rules = policy.get("group_rules", {})
        group_rules_json = json.dumps(group_rules, separators=(",", ":"))

        include: list[dict[str, Any]] = []
        target_include: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        seen_targets: set[str] = set()
        for target in targets:
            selected_categories = category_selection(policy, target, args.build_type, requested_categories)
            if selected_categories and target["flash_type"] != "qdl":
                raise PolicyError(
                    f"{target['machine']} uses unsupported flash type {target['flash_type']!r}; "
                    "category jobs require a qdl/qcomflash artifact"
                )
            if selected_categories and target["machine"] not in seen_targets:
                seen_targets.add(target["machine"])
                target_include.append(
                    {
                        "machine": target["machine"],
                        "categories_json": json.dumps(selected_categories, separators=(",", ":")),
                    }
                )
            for category in selected_categories:
                key = (target["machine"], category)
                if key in seen:
                    continue
                seen.add(key)
                include.append(
                    {
                        "machine": target["machine"],
                        "rootfs": target["rootfs"],
                        "category": category,
                        "legacy_suite": legacy_suite,
                        "legacy_suite_b64": legacy_suite_b64,
                        "test_timeout_minutes": categories[category]["test_timeout_minutes"],
                        "lava_test_plans_repository": source["repository"],
                        "lava_test_plans_ref": source["revision"],
                        "test_definitions_repository": source["test_definitions_repository"],
                        "testkit_revision": source["testkit_revision"],
                        "group_rules_json": group_rules_json,
                    }
                )
        result = {"include": include, "targets": {"include": target_include}}
        print(json.dumps(result, indent=2 if args.pretty else None, separators=None if args.pretty else (",", ":")))
        return 0
    except (PolicyError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
