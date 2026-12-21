#!/usr/bin/env python3
"""Render one pinned Yocto legacy-suite LAVA category job without changing testkit."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit


IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
PLAN = re.compile(r"^meta-qcom/qcom-distro/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.yaml$")
LEGACY_SUITE = re.compile(r"^Runner/plans/[A-Za-z0-9_.-]+\.yaml$")
SUITE_DIRECTORY = re.compile(
    r"Runner/suites/(?P<path>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
)
SUITE_CHANGE_DIRECTORY = re.compile(
    r"(?:^|\n)\s*cd\s+(?:[\"']?\$REPO_PATH/)?Runner/suites/"
)
ARCHIVE_URL = re.compile(
    r"^https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repository>[A-Za-z0-9_.-]+)"
    r"/archive/(?P<revision>[0-9a-f]{40})\.tar\.gz$"
)
EXPECTED_TESTCASE = re.compile(r"--expected-testcase-id\s+[\"']?([A-Za-z0-9_.-]+)")
LEGACY_TESTCASE = re.compile(r"--legacy-testcase-id\s+[\"']?([A-Za-z0-9_.-]+)")
RESULT_FILE = re.compile(r"([A-Za-z0-9_.-]+)\.res")

LEGACY_TEST_BINARIES_URL = "https://storage-lava-hyd.qualcomm.com/Test_binaries.tar.gz"
LEGACY_TEST_BINARIES_HEADERS = {"Authorization": "LAVA_BASIC_AUTH"}
LEGACY_ROOTFS_HEADERS = {"QLIAuthorization": "QLI_S3_TOKEN"}
LEGACY_POSTPROCESS_IMAGE = "ghcr.io/mwasilew/docker-mkbootimage:master"


def require_identifier(value: str, name: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must contain only letters, digits, '.', '_', or '-'")
    return value


def require_url(value: str, name: str) -> tuple[str, str]:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.path:
        raise ValueError(f"{name} must be an absolute HTTP(S) URL")
    filename = Path(unquote(parsed.path)).name
    if not filename.endswith(".rootfs.qcomflash.tar.gz"):
        raise ValueError(f"{name} must point to a .rootfs.qcomflash.tar.gz archive")
    parent_path = str(Path(parsed.path).parent)
    build_url = urlunsplit((parsed.scheme, parsed.netloc, parent_path, "", ""))
    return filename, build_url


def write_variables(path: Path, variables: dict[str, str]) -> None:
    for key, value in variables.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} must not contain a newline")
    path.write_text("".join(f"{key}={value}\n" for key, value in variables.items()), encoding="utf-8")


def yaml_loader(safe: bool = False):
    try:
        from ruamel.yaml import YAML
    except ImportError as error:
        raise ValueError("lava-test-plans dependencies are not installed") from error
    return YAML(typ="safe") if safe else YAML()


def test_action(job: dict[str, object]) -> dict[str, object]:
    actions = job.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError("Rendered job has invalid actions")
    for action in actions:
        if not isinstance(action, dict):
            continue
        test = action.get("test")
        if isinstance(test, dict):
            definitions = test.get("definitions")
            if isinstance(definitions, list) and definitions:
                return test
    raise ValueError("Rendered job has no test definitions to use as a source")


def test_definition_source(test: dict[str, object]) -> tuple[str, str]:
    definitions = test.get("definitions")
    if not isinstance(definitions, list):
        raise ValueError("Rendered job has invalid test definitions")
    for definition in definitions:
        if not isinstance(definition, dict):
            continue
        repository = definition.get("repository")
        if not isinstance(repository, str):
            continue
        match = ARCHIVE_URL.fullmatch(repository)
        if match is None:
            continue
        if definition.get("from") != "url":
            continue
        repository_url = (
            f"https://github.com/{match['owner']}/{match['repository']}.git"
        )
        return repository_url, match["revision"]
    raise ValueError("Rendered job has no pinned GitHub test-definition source")


def fetch_legacy_suite(
    repository_url: str, revision: str, legacy_suite: str
) -> dict[str, object]:
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        with tempfile.TemporaryDirectory(prefix="kernel-config-testkit-") as temporary:
            repository = Path(temporary) / "testkit.git"
            subprocess.run(
                ["git", "init", "--bare", str(repository)],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=environment,
            )
            subprocess.run(
                ["git", "-C", str(repository), "fetch", "--depth=1", repository_url, revision],
                check=True,
                capture_output=True,
                text=True,
                timeout=90,
                env=environment,
            )
            result = subprocess.run(
                ["git", "-C", str(repository), "show", f"FETCH_HEAD:{legacy_suite}"],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=environment,
            )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"Unable to load pinned legacy suite {legacy_suite}: {error}") from error

    suite = yaml_loader(safe=True).load(result.stdout)
    if not isinstance(suite, dict):
        raise ValueError(f"Legacy suite {legacy_suite} is not a YAML object")
    return suite


def legacy_group(path: str) -> str:
    if path.startswith("Multimedia/Audio/") or path.startswith("Multimedia/GSTreamer/Audio/"):
        return "audio"
    if path == "Multimedia/DSP_AudioPD":
        return "audio"
    if path.startswith("Multimedia/Video/") or path.startswith("Multimedia/GSTreamer/Video/"):
        return "video"
    if path.startswith("Multimedia/Display/") or path.startswith("Multimedia/Graphics/"):
        return "display"
    return "rest"


def legacy_testcase_id(commands: list[str], suite_path: str) -> str:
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
    repository_url: str,
    testkit_revision: str,
    revision: str,
) -> dict[str, object]:
    metadata = suite.get("metadata")
    if not isinstance(metadata, dict):
        raise ValueError("Legacy suite has invalid metadata")

    preamble, blocks = legacy_blocks(suite)
    expected_tests: list[str] = []
    selected_steps: list[str] = []
    for suite_path, commands in blocks:
        if legacy_group(suite_path) != category:
            continue
        testcase_id = legacy_testcase_id(commands, suite_path)
        if testcase_id in expected_tests:
            raise ValueError(f"Legacy suite defines duplicate testcase ID {testcase_id}")
        expected_tests.append(testcase_id)
        selected_steps.extend(commands)

    if not selected_steps:
        raise ValueError(f"Legacy suite has no {category} test definitions")

    # The inline definition starts in its own LAVA overlay directory. Clone the
    # pinned testkit there, then retain the legacy suite commands verbatim.
    rewritten_preamble = [
        step
        for step in preamble
        if step.strip() not in {"REPO_PATH=\"$PWD\"", "REPO_PATH=$(pwd)", "export REPO_PATH"}
    ]
    inline_metadata = dict(metadata)
    inline_metadata["name"] = f"legacy-{category}"
    inline_steps = [
        'REPO_PATH="$PWD/testkit"',
        "export REPO_PATH",
        'actual_testkit_revision="$(git -C \"$REPO_PATH\" rev-parse HEAD)"',
        (
            f'[ "$actual_testkit_revision" = "{revision}" ] || '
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
                        "url": repository_url,
                        "branch": testkit_revision,
                        "destination": "testkit",
                    }
                ]
            },
            "run": {"steps": inline_steps},
        },
    }


def replace_qdl_deployment(job: dict[str, object], image_file_name: str) -> int:
    actions = job.get("actions")
    if not isinstance(actions, list):
        raise ValueError("Rendered job has invalid actions")

    qdl_deployments = [
        action.get("deploy")
        for action in actions
        if isinstance(action, dict)
        and isinstance(action.get("deploy"), dict)
        and action["deploy"].get("to") == "qdl"
    ]
    if len(qdl_deployments) != 1:
        raise ValueError("Legacy deployment requires one qdl deployment")

    qdl_deployment = qdl_deployments[0]
    qcomflash = qdl_deployment.get("qcomflash")
    if not isinstance(qcomflash, dict):
        raise ValueError("QDL deployment has no qcomflash configuration")
    rootfs_url = qcomflash.get("url")
    if not isinstance(rootfs_url, str):
        raise ValueError("QDL deployment has invalid qcomflash URL")
    rootfs_headers = qcomflash.get("headers")
    if rootfs_headers is not None and not isinstance(rootfs_headers, dict):
        raise ValueError("QDL deployment has invalid qcomflash headers")
    deploy_timeout = qdl_deployment.get("timeout")
    if not isinstance(deploy_timeout, dict) or not isinstance(deploy_timeout.get("minutes"), int):
        raise ValueError("QDL deployment has invalid timeout")
    device_type = job.get("device_type")
    if not isinstance(device_type, str):
        raise ValueError("Rendered job has invalid device type")

    image: dict[str, object] = {
        "url": rootfs_url,
        # Preserve the authentication used by the proven legacy flasher jobs.
        "headers": dict(LEGACY_ROOTFS_HEADERS),
    }
    if rootfs_headers:
        image["headers"].update(rootfs_headers)
    download_deployment = {
        "deploy": {
            "images": {
                "image": image,
                "test": {
                    "url": LEGACY_TEST_BINARIES_URL,
                    "headers": dict(LEGACY_TEST_BINARIES_HEADERS),
                },
            },
            "postprocess": {
                "docker": {
                    "image": LEGACY_POSTPROCESS_IMAGE,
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
                        f'echo "DEVICE_TYPE={device_type}" >> $IMAGE_PATH/flash.settings',
                        'echo "PORT=0" >> $IMAGE_PATH/flash.settings',
                        "cat $IMAGE_PATH/flash.settings",
                    ],
                }
            },
            "timeout": dict(deploy_timeout),
            "to": "downloads",
        }
    }
    flasher_deployment = {
        "deploy": {
            "images": {
                "image": {"url": f"downloads://{image_file_name}"},
                "overlay": {"url": "downloads://overlay.tar.gz"},
                "settings": {"url": "downloads://flash.settings"},
            },
            "timeout": {"minutes": 20},
            "to": "flasher",
        }
    }

    rewritten_actions: list[object] = []
    for action in actions:
        if isinstance(action, dict) and action.get("deploy") is qdl_deployment:
            rewritten_actions.extend((download_deployment, flasher_deployment))
            continue
        boot = action.get("boot") if isinstance(action, dict) else None
        if isinstance(boot, dict) and boot.get("method") == "qdl":
            continue
        rewritten_actions.append(action)
    job["actions"] = rewritten_actions
    return deploy_timeout["minutes"] + 20


def replace_test_definitions(
    job_path: Path,
    legacy_suite: str,
    category: str,
    test_timeout_minutes: int,
    testkit_revision: str,
    image_file_name: str,
) -> None:
    yaml = yaml_loader()
    with job_path.open(encoding="utf-8") as source_file:
        job = yaml.load(source_file)
    if not isinstance(job, dict):
        raise ValueError(f"Rendered job {job_path} is not a YAML object")

    test = test_action(job)
    repository_url, revision = test_definition_source(test)
    suite = fetch_legacy_suite(repository_url, revision, legacy_suite)
    test["definitions"] = [
        legacy_inline_definition(
            suite, category, repository_url, testkit_revision, revision
        )
    ]
    test["timeout"] = {"minutes": test_timeout_minutes}
    fixed_timeout = replace_qdl_deployment(job, image_file_name)

    timeouts = job.get("timeouts")
    if not isinstance(timeouts, dict):
        raise ValueError("Rendered job has invalid timeouts")
    timeouts["job"] = {"minutes": fixed_timeout + test_timeout_minutes}

    job_name = job.get("job_name")
    if isinstance(job_name, str):
        job["job_name"] = f"{job_name}-{category}"

    with job_path.open("w", encoding="utf-8") as destination:
        yaml.dump(job, destination)


def test_definitions(job_path: Path) -> tuple[int, list[str]]:
    try:
        yaml = yaml_loader(safe=True)
    except ValueError:
        raise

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
            if any(not isinstance(test, str) or not test for test in expected):
                raise ValueError(f"Rendered job {job_path} has an invalid expected testcase")
            expected_tests.extend(expected)
    if len(set(expected_tests)) != len(expected_tests):
        raise ValueError(f"Rendered job {job_path} has duplicate expected testcase names")
    return len(expected_tests), expected_tests


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--category", required=True)
    parser.add_argument("--legacy-suite", required=True)
    parser.add_argument("--test-timeout-minutes", type=int, required=True)
    parser.add_argument("--rootfs-url", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--build-number", required=True)
    parser.add_argument("--testkit-revision", required=True)
    parser.add_argument(
        "--test-definitions-repository",
        default="https://github.com/qualcomm-linux/qcom-linux-testkit.git",
    )
    parser.add_argument("--branch", default="")
    parser.add_argument("--pr-number", default="")
    parser.add_argument("--pr-url", default="")
    parser.add_argument("--workflow-url", default="")
    parser.add_argument("--workflow-run-id", default="")
    parser.add_argument("--workflow-run-attempt", default="")
    parser.add_argument("--lava-job-priority", default="50")
    args = parser.parse_args()

    try:
        if not PLAN.fullmatch(args.plan):
            raise ValueError("plan must be a meta-qcom/qcom-distro YAML path")
        if not LEGACY_SUITE.fullmatch(args.legacy_suite):
            raise ValueError("legacy-suite must be a Runner/plans YAML path")
        device = require_identifier(args.device, "device")
        category = require_identifier(args.category, "category")
        testkit_revision = require_identifier(args.testkit_revision, "testkit-revision")
        image_file_name, build_url = require_url(args.rootfs_url, "rootfs-url")
        if not args.build_number:
            raise ValueError("build-number must not be empty")
        if args.test_timeout_minutes <= 0:
            raise ValueError("test-timeout-minutes must be positive")

        args.output_dir.mkdir(parents=True, exist_ok=True)
        variables_path = args.output_dir / "variables.ini"
        variables = {
            "PROJECT_NAME": "kernel-config",
            "PROJECT": "projects/meta-qcom/",
            "OS_INFO": "qcom-distro",
            "LAVA_JOB_PRIORITY": args.lava_job_priority,
            "BUILD_NUMBER": args.build_number,
            "BUILD_URL": build_url,
            "BUILD_DOWNLOAD_URL": f"{build_url.rstrip('/')}/",
            "ROOTFS_URL": args.rootfs_url,
            "IMAGE_FILE_NAME": image_file_name,
            "TEST_DEFINITIONS_REPOSITORY": args.test_definitions_repository,
            "TEST_DEFINITIONS_REVISION": args.testkit_revision,
            "AUTO_LOGIN_PASSWORD_PROMPT": "Password",
            "AUTO_LOGIN_PASSWORD": "oelinux123",
        }
        optional_variables = {
            "KERNEL_BRANCH": args.branch,
            "PR_NUMBER": args.pr_number,
            "PR_URL": args.pr_url,
            "GITHUB_WORKFLOW_URL": args.workflow_url,
            "GITHUB_WORKFLOW_RUN_ID": args.workflow_run_id,
            "GITHUB_WORKFLOW_RUN_ATTEMPT": args.workflow_run_attempt,
        }
        variables.update({key: value for key, value in optional_variables.items() if value})
        write_variables(variables_path, variables)

        device_template = f"projects/meta-qcom/devices/{device}"
        command = [
            sys.executable,
            "-m",
            "lava_test_plans",
            "--dry-run",
            "--variables",
            str(variables_path),
            "--test-case",
            args.plan,
            "--device-type",
            device_template,
            "--dry-run-path",
            str(args.output_dir),
        ]
        subprocess.run(command, check=True)

        candidates = sorted(args.output_dir.rglob(Path(args.plan).name))
        if len(candidates) != 1:
            raise ValueError(
                f"Expected one rendered {Path(args.plan).name} job, found {len(candidates)}"
            )
        replace_test_definitions(
            candidates[0],
            args.legacy_suite,
            category,
            args.test_timeout_minutes,
            testkit_revision,
            image_file_name,
        )
        test_count, expected_tests = test_definitions(candidates[0])
        if test_count == 0:
            raise ValueError(
                f"Rendered category {category} for {device} has no legacy testcases"
            )

        manifest = {
            "category": category,
            "device": device,
            "job_path": str(candidates[0].resolve()),
            "plan": args.plan,
            "legacy_suite": args.legacy_suite,
            "test_count": test_count,
            "expected_tests": expected_tests,
        }
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        return 0
    except (ValueError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
