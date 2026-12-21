#!/usr/bin/env python3
"""Render one LAVA job YAML for a legacy-suite category.

Builds the entire LAVA job structure directly — no lava-test-plans dependency.
The legacy suite content is supplied pre-fetched as a base64-encoded JSON blob,
and group rules are supplied as a JSON string from the policy file.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

# ---------------------------------------------------------------------------
# Validation patterns
# ---------------------------------------------------------------------------

IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
SUITE_DIRECTORY = re.compile(
    r"Runner/suites/(?P<path>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
)
SUITE_CHANGE_DIRECTORY = re.compile(
    r"(?:^|\n)\s*cd\s+(?:[\"']?\$REPO_PATH/)?Runner/suites/"
)
EXPECTED_TESTCASE = re.compile(r"--expected-testcase-id\s+[\"']?([A-Za-z0-9_.-]+)")
LEGACY_TESTCASE = re.compile(r"--legacy-testcase-id\s+[\"']?([A-Za-z0-9_.-]+)")
RESULT_FILE = re.compile(r'send-to-lava\.sh"\s+"([A-Za-z0-9_.-]+)\.res"')

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEPLOY_DOWNLOAD_TIMEOUT_MINUTES = 40
DEPLOY_FLASHER_TIMEOUT_MINUTES = 20
BOOT_TIMEOUT_MINUTES = 15
CONNECTION_TIMEOUT_MINUTES = 2
FINALIZE_TIMEOUT_SECONDS = 60
TEST_CHARACTER_DELAY = 10

TEST_BINARIES_URL = "https://storage-lava-hyd.qualcomm.com/Test_binaries.tar.gz"
TEST_BINARIES_HEADERS = {"Authorization": "LAVA_BASIC_AUTH"}
ROOTFS_HEADERS = {"QLIAuthorization": "QLI_S3_TOKEN"}
POSTPROCESS_IMAGE = "ghcr.io/mwasilew/docker-mkbootimage:master"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def require_identifier(value: str, name: str) -> str:
    """Validate that *value* looks like a safe LAVA identifier."""
    if not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must contain only letters, digits, '.', '_', or '-'")
    return value


def require_url(value: str, name: str) -> tuple[str, str]:
    """Validate a rootfs URL and return ``(image_file_name, build_url)``."""
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.path:
        raise ValueError(f"{name} must be an absolute HTTP(S) URL")
    filename = Path(unquote(parsed.path)).name
    if not filename.endswith(".rootfs.qcomflash.tar.gz"):
        raise ValueError(f"{name} must point to a .rootfs.qcomflash.tar.gz archive")
    parent_path = str(Path(parsed.path).parent)
    build_url = urlunsplit((parsed.scheme, parsed.netloc, parent_path, "", ""))
    return filename, build_url


def yaml_dumper():
    """Return a ruamel.yaml YAML instance configured for block-style output."""
    try:
        from ruamel.yaml import YAML
    except ImportError as exc:
        raise SystemExit("ruamel.yaml is required but not installed") from exc
    yaml = YAML()
    yaml.default_flow_style = False
    # Prevent line-wrapping that would split URLs across lines.
    yaml.width = 4096
    return yaml


def yaml_safe_loader():
    """Return a safe ruamel.yaml loader for untrusted input."""
    try:
        from ruamel.yaml import YAML
    except ImportError as exc:
        raise SystemExit("ruamel.yaml is required but not installed") from exc
    return YAML(typ="safe")


# ---------------------------------------------------------------------------
# Legacy-suite splitting
# ---------------------------------------------------------------------------

def legacy_group(path: str, group_rules: dict[str, list[str]]) -> str:
    """Return the category group for a suite *path* using *group_rules*.

    ``group_rules`` maps category names (e.g. ``"audio"``) to a list of
    path prefixes.  The first matching rule wins; unmatched paths are
    assigned to ``"rest"``.
    """
    for group_name, prefixes in group_rules.items():
        for prefix in prefixes:
            if path.startswith(prefix) or path == prefix.rstrip("/"):
                return group_name
    return "rest"


def legacy_testcase_id(commands: list[str], suite_path: str) -> str:
    """Extract the testcase ID from a block of suite commands."""
    command_text = "\n".join(commands)
    expected = EXPECTED_TESTCASE.search(command_text)
    if expected is not None:
        return expected.group(1)
    legacy = LEGACY_TESTCASE.search(command_text)
    if legacy is not None:
        return legacy.group(1)
    result_file = RESULT_FILE.search(command_text)
    if result_file is not None:
        return result_file.group(1)
    raise ValueError(f"Unable to determine the testcase ID for Runner/suites/{suite_path}")


def legacy_blocks(suite: dict[str, object]) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split a legacy suite into a preamble and per-directory blocks.

    Returns ``(preamble, [(suite_path, commands), ...])``.
    """
    run = suite.get("run")
    if not isinstance(run, dict):
        raise ValueError("Legacy suite has no run section")
    steps = run.get("steps")
    if not isinstance(steps, list):
        raise ValueError("Legacy suite run section has invalid steps")

    preamble: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    current_path: str | None = None
    current_commands: list[str] = []
    for step in steps:
        if not isinstance(step, str):
            continue
        match = SUITE_DIRECTORY.search(step)
        if match is not None and SUITE_CHANGE_DIRECTORY.search(step) is not None:
            if current_path is not None:
                blocks.append((current_path, current_commands))
            current_path = match.group("path")
            current_commands = [step]
        elif current_path is not None:
            current_commands.append(step)
        else:
            preamble.append(step)
    if current_path is not None:
        blocks.append((current_path, current_commands))
    return preamble, blocks


def legacy_inline_definition(
    suite: dict[str, object],
    category: str,
    test_definitions_repository: str,
    testkit_revision: str,
    testkit_pinned_sha: str,
    group_rules: dict[str, list[str]],
) -> dict[str, object]:
    """Build a single LAVA inline test definition for *category*.

    Parameters
    ----------
    suite:
        Parsed legacy suite YAML (must contain ``metadata`` and ``run``).
    category:
        Test category to filter blocks for (e.g. ``"video"``).
    test_definitions_repository:
        Git clone URL for the testkit repository.
    testkit_revision:
        Human-readable branch/tag name (e.g. ``"testkit-2026.12.02"``).
    testkit_pinned_sha:
        Full 40-hex-char SHA that *testkit_revision* resolved to.
    group_rules:
        Mapping from category name to list of suite-path prefixes.
    """
    metadata = suite.get("metadata")
    if not isinstance(metadata, dict):
        raise ValueError("Legacy suite has invalid metadata")

    preamble, blocks = legacy_blocks(suite)
    expected_tests: list[str] = []
    selected_steps: list[str] = []
    for suite_path, commands in blocks:
        if legacy_group(suite_path, group_rules) != category:
            continue
        testcase_id = legacy_testcase_id(commands, suite_path)
        if testcase_id in expected_tests:
            raise ValueError(f"Legacy suite defines duplicate testcase ID {testcase_id}")
        expected_tests.append(testcase_id)
        selected_steps.extend(commands)

    if not selected_steps:
        raise ValueError(f"Legacy suite has no {category} test definitions")

    # Strip the original REPO_PATH setup — we provide our own.
    rewritten_preamble = [
        step
        for step in preamble
        if step.strip() not in {
            'REPO_PATH="$PWD"',
            "REPO_PATH=$(pwd)",
            "export REPO_PATH",
        }
    ]
    inline_metadata = dict(metadata)
    inline_metadata["name"] = f"legacy-{category}"

    inline_steps = [
        'REPO_PATH="$PWD/testkit"',
        "export REPO_PATH",
        'actual_testkit_revision="$(git -C \\"$REPO_PATH\\" rev-parse HEAD)"',
        (
            f'[ "$actual_testkit_revision" = "{testkit_pinned_sha}" ] || '
            '{ echo "Unexpected qcom-linux-testkit revision: $actual_testkit_revision" >&2; exit 1; }'
        ),
        *rewritten_preamble,
        *selected_steps,
    ]
    return {
        "from": "inline",
        "name": f"legacy-{category}",
        "path": f"inline/legacy-{category}.yaml",
        "expected": expected_tests,
        "repository": {
            "metadata": inline_metadata,
            "install": {
                "git-repos": [
                    {
                        "url": test_definitions_repository,
                        "branch": testkit_revision,
                        "destination": "testkit",
                    }
                ]
            },
            "run": {"steps": inline_steps},
        },
    }


# ---------------------------------------------------------------------------
# Job assembly
# ---------------------------------------------------------------------------

def build_job(
    *,
    machine: str,
    category: str,
    build_number: str,
    rootfs_url: str,
    image_file_name: str,
    build_url: str,
    test_timeout_minutes: int,
    lava_job_priority: int,
    pr_url: str,
    pr_number: str,
    workflow_url: str,
    workflow_run_id: str,
    workflow_run_attempt: str,
    test_definition: dict[str, object],
) -> dict[str, object]:
    """Construct the complete LAVA job dict.

    The returned dict can be serialised directly to YAML.
    """
    deploy_total = DEPLOY_DOWNLOAD_TIMEOUT_MINUTES + DEPLOY_FLASHER_TIMEOUT_MINUTES
    job_timeout = deploy_total + BOOT_TIMEOUT_MINUTES + test_timeout_minutes

    job: dict[str, object] = {
        "timeouts": {
            "job": {"minutes": job_timeout},
            "connection": {"minutes": CONNECTION_TIMEOUT_MINUTES},
            "actions": {
                "finalize": {"seconds": FINALIZE_TIMEOUT_SECONDS},
            },
        },
        "context": {
            "test_character_delay": TEST_CHARACTER_DELAY,
        },
        "device_type": machine,
        "job_name": f"kernel-config-qcom-distro-{build_number}-{category}",
        "priority": lava_job_priority,
        "visibility": "public",
        "metadata": {
            "path": "projects/meta-qcom/",
            "build-url": build_url,
            "pr-url": pr_url,
            "pr-number": pr_number,
            "gh-workflow-url": workflow_url,
            "gh-workflow-run-id": workflow_run_id,
            "gh-workflow-run-attempt": workflow_run_attempt,
        },
        "actions": [
            # -- downloads deployment --
            {
                "deploy": {
                    "images": {
                        "image": {
                            "url": rootfs_url,
                            "headers": dict(ROOTFS_HEADERS),
                        },
                        "test": {
                            "url": TEST_BINARIES_URL,
                            "headers": dict(TEST_BINARIES_HEADERS),
                        },
                    },
                    "postprocess": {
                        "docker": {
                            "image": POSTPROCESS_IMAGE,
                            "steps": [
                                "export IMAGE_PATH=$PWD",
                                "cp overlay*.tar.gz overlay.tar.gz",
                                "mkdir overlay_root",
                                "tar -xzvf overlay.tar.gz -C overlay_root",
                                "tar -xzvf Test_binaries.tar.gz -C overlay_root",
                                "tar -cvzf overlay.tar.gz -C overlay_root .",
                                'echo "OVERLAY=overlay.tar.gz" >> $IMAGE_PATH/flash.settings',
                                'echo "OVERLAY_PATH=/" >> $IMAGE_PATH/flash.settings',
                                'echo "ROOTFS_IMAGE=rootfs.img" >> $IMAGE_PATH/flash.settings',
                                f'echo "DEVICE_TYPE={machine}" >> $IMAGE_PATH/flash.settings',
                                'echo "PORT=0" >> $IMAGE_PATH/flash.settings',
                                "cat $IMAGE_PATH/flash.settings",
                            ],
                        },
                    },
                    "timeout": {"minutes": DEPLOY_DOWNLOAD_TIMEOUT_MINUTES},
                    "to": "downloads",
                },
            },
            # -- flasher deployment --
            {
                "deploy": {
                    "images": {
                        "image": {"url": f"downloads://{image_file_name}"},
                        "overlay": {"url": "downloads://overlay.tar.gz"},
                        "settings": {"url": "downloads://flash.settings"},
                    },
                    "timeout": {"minutes": DEPLOY_FLASHER_TIMEOUT_MINUTES},
                    "to": "flasher",
                },
            },
            # -- boot --
            {
                "boot": {
                    "auto_login": {
                        "login_prompt": "login:",
                        "username": "root",
                        "password_prompt": "Password",
                        "password": "oelinux123",
                    },
                    "prompts": [
                        f"root@{machine}",
                        r"root@(.*):[/~]#",
                    ],
                    "timeout": {"minutes": BOOT_TIMEOUT_MINUTES},
                    "method": "minimal",
                },
            },
            # -- test --
            {
                "test": {
                    "timeout": {"minutes": test_timeout_minutes},
                    "definitions": [test_definition],
                },
            },
        ],
    }
    return job


# ---------------------------------------------------------------------------
# Post-render validation (also used by the caller workflow)
# ---------------------------------------------------------------------------

def test_definitions(job_path: Path) -> tuple[int, list[str]]:
    """Read a rendered job YAML and return ``(count, expected_tests)``."""
    yaml = yaml_safe_loader()
    job = yaml.load(job_path)
    if not isinstance(job, dict):
        raise ValueError(f"Rendered job {job_path} is not a YAML object")
    actions = job.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError(f"Rendered job {job_path} has invalid actions")
    expected_tests: list[str] = []
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get("test"), dict):
            continue
        definitions = action["test"].get("definitions", [])
        if not isinstance(definitions, list):
            raise ValueError(f"Rendered job {job_path} has invalid test definitions")
        for definition in definitions:
            if not isinstance(definition, dict):
                raise ValueError(f"Rendered job {job_path} has an invalid test definition")
            name = definition.get("name")
            expected = definition.get("expected")
            if not isinstance(expected, list) or not expected:
                expected = [name]
            if any(not isinstance(t, str) or not t for t in expected):
                raise ValueError(f"Rendered job {job_path} has an invalid expected testcase")
            expected_tests.extend(expected)
    if len(set(expected_tests)) != len(expected_tests):
        raise ValueError(f"Rendered job {job_path} has duplicate expected testcase names")
    return len(expected_tests), expected_tests


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Render one LAVA job YAML for a legacy-suite category."
    )
    parser.add_argument("--category", required=True,
                        help="Test category to render (e.g. video, audio, display, rest)")
    parser.add_argument("--device", required=True,
                        help="Rootfs device descriptor name (e.g. rb3gen2-core-kit)")
    parser.add_argument("--machine", required=True,
                        help="LAVA device_type (e.g. qcs6490-rb3gen2)")
    parser.add_argument("--rootfs-url", required=True,
                        help="Full URL to the .rootfs.qcomflash.tar.gz image")
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="Directory to write the rendered job YAML into")
    parser.add_argument("--manifest", type=Path, required=True,
                        help="Path to write the JSON manifest for downstream steps")
    parser.add_argument("--build-number", required=True,
                        help="CI build number for the LAVA job name")
    parser.add_argument("--testkit-revision", required=True,
                        help="Branch or tag name of qcom-linux-testkit (e.g. testkit-2026.12.02)")
    parser.add_argument("--testkit-pinned-sha", default="",
                        help="Full 40-char SHA that testkit-revision resolves to "
                             "(included in the verification guard)")
    parser.add_argument("--test-definitions-repository",
                        default="https://github.com/qualcomm-linux/qcom-linux-testkit.git",
                        help="Git clone URL for the testkit repository")
    parser.add_argument("--test-timeout-minutes", type=int, required=True,
                        help="Timeout in minutes for the test action")
    parser.add_argument("--legacy-suite-json-b64", required=True,
                        help="Base64-encoded JSON of the pre-fetched legacy suite")
    parser.add_argument("--group-rules-json", required=True,
                        help="JSON string of group rules (category → prefix list)")
    parser.add_argument("--branch", default="")
    parser.add_argument("--pr-number", default="")
    parser.add_argument("--pr-url", default="")
    parser.add_argument("--workflow-url", default="")
    parser.add_argument("--workflow-run-id", default="")
    parser.add_argument("--workflow-run-attempt", default="")
    parser.add_argument("--lava-job-priority", type=int, default=50)
    args = parser.parse_args()

    try:
        # -- validate inputs -------------------------------------------------
        category = require_identifier(args.category, "category")
        _device = require_identifier(args.device, "device")  # validated but only for manifest
        machine = require_identifier(args.machine, "machine")
        testkit_revision = require_identifier(args.testkit_revision, "testkit-revision")
        image_file_name, build_url = require_url(args.rootfs_url, "rootfs-url")
        if not args.build_number:
            raise ValueError("build-number must not be empty")
        if args.test_timeout_minutes <= 0:
            raise ValueError("test-timeout-minutes must be positive")

        # -- decode the pre-fetched legacy suite -----------------------------
        try:
            suite_yaml = base64.b64decode(args.legacy_suite_json_b64).decode("utf-8")
            suite: dict[str, object] = yaml_safe_loader().load(suite_yaml)
        except Exception as exc:
            raise ValueError(f"Unable to decode --legacy-suite-json-b64: {exc}") from exc
        if not isinstance(suite, dict):
            raise ValueError("Decoded legacy suite is not a YAML object")

        # -- decode group rules ----------------------------------------------
        try:
            group_rules: dict[str, list[str]] = json.loads(args.group_rules_json)
        except Exception as exc:
            raise ValueError(f"Unable to parse --group-rules-json: {exc}") from exc
        if not isinstance(group_rules, dict):
            raise ValueError("Group rules must be a JSON object")

        # -- resolve pinned SHA (may be empty if caller didn't supply it) ----
        testkit_pinned_sha = args.testkit_pinned_sha or ""
        if testkit_pinned_sha and not re.fullmatch(r"[0-9a-f]{40}", testkit_pinned_sha):
            raise ValueError("testkit-pinned-sha must be a 40-character lowercase hex string")

        # -- build the inline test definition --------------------------------
        test_def = legacy_inline_definition(
            suite,
            category,
            args.test_definitions_repository,
            testkit_revision,
            testkit_pinned_sha,
            group_rules,
        )

        # -- assemble the full job -------------------------------------------
        job = build_job(
            machine=machine,
            category=category,
            build_number=args.build_number,
            rootfs_url=args.rootfs_url,
            image_file_name=image_file_name,
            build_url=build_url,
            test_timeout_minutes=args.test_timeout_minutes,
            lava_job_priority=args.lava_job_priority,
            pr_url=args.pr_url,
            pr_number=args.pr_number,
            workflow_url=args.workflow_url,
            workflow_run_id=args.workflow_run_id,
            workflow_run_attempt=args.workflow_run_attempt,
            test_definition=test_def,
        )

        # -- write the job YAML ----------------------------------------------
        args.output_dir.mkdir(parents=True, exist_ok=True)
        job_path = args.output_dir / f"{category}.yaml"
        yaml = yaml_dumper()
        with job_path.open("w", encoding="utf-8") as fh:
            yaml.dump(job, fh)

        # -- validate what we wrote ------------------------------------------
        test_count, expected_tests = test_definitions(job_path)
        if test_count == 0:
            raise ValueError(
                f"Rendered category {category} for {machine} has no legacy testcases"
            )

        # -- write the manifest for downstream steps -------------------------
        manifest = {
            "category": category,
            "device": _device,
            "machine": machine,
            "job_path": str(job_path.resolve()),
            "test_count": test_count,
            "expected_tests": expected_tests,
        }
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        return 0

    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
