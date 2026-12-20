#!/usr/bin/env python3
"""Render one pinned lava-test-plans category job without changing testkit."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit


IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
PLAN = re.compile(r"^meta-qcom/qcom-distro/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.yaml$")
AUDIO_CONFIG = re.compile(
    r"^Runner/suites/Multimedia/Audio/(AudioRecord|AudioPlayback)/\1_Config([0-9]+)\.yaml$"
)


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


def normalize_audio_definitions(job_path: Path, category: str) -> None:
    """Use parameterized audio definitions so LAVA receives config-specific IDs."""

    if category != "multimedia-audio":
        return

    try:
        from ruamel.yaml import YAML
    except ImportError as error:
        raise ValueError("lava-test-plans dependencies are not installed") from error

    yaml = YAML()
    with job_path.open(encoding="utf-8") as source:
        job = yaml.load(source)
    if not isinstance(job, dict):
        raise ValueError(f"Rendered job {job_path} is not a YAML object")

    for action in job.get("actions", []):
        if not isinstance(action, dict) or not isinstance(action.get("test"), dict):
            continue
        definitions = action["test"].get("definitions", [])
        if not isinstance(definitions, list):
            raise ValueError(f"Rendered job {job_path} has invalid test definitions")
        for definition in definitions:
            if not isinstance(definition, dict):
                raise ValueError(f"Rendered job {job_path} has an invalid test definition")
            path = definition.get("path")
            if not isinstance(path, str):
                continue
            match = AUDIO_CONFIG.fullmatch(path)
            if match is None:
                continue
            suite, config_number = match.groups()
            expected = definition.get("expected")
            testcase_id = f"{suite}_Config{config_number}"
            if expected != [testcase_id]:
                raise ValueError(
                    f"Rendered audio definition {path} has unexpected testcase ID {expected!r}"
                )
            params = definition.setdefault("params", {})
            if not isinstance(params, dict):
                raise ValueError(f"Rendered audio definition {path} has invalid parameters")
            config_index = str(int(config_number))
            definition["path"] = f"Runner/suites/Multimedia/Audio/{suite}/{suite}.yaml"
            if suite == "AudioRecord":
                params["CONFIG_NAMES"] = f"record_config{config_index}"
            else:
                params["CLIP_NAMES"] = f"playback_config{config_index}"
            params["RES_SUFFIX"] = f"Config{config_number}"
            params["LAVA_TESTCASE_ID"] = testcase_id

    with job_path.open("w", encoding="utf-8") as destination:
        yaml.dump(job, destination)


def test_definitions(job_path: Path) -> tuple[int, list[str]]:
    try:
        from ruamel.yaml import YAML
    except ImportError as error:
        raise ValueError("lava-test-plans dependencies are not installed") from error

    job = YAML(typ="safe").load(job_path)
    if not isinstance(job, dict):
        raise ValueError(f"Rendered job {job_path} is not a YAML object")
    actions = job.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError(f"Rendered job {job_path} has invalid actions")
    count = 0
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
            count += 1
            name = definition.get("name")
            expected = definition.get("expected")
            if not isinstance(expected, list) or not expected:
                expected = [name]
            if any(not isinstance(test, str) or not test for test in expected):
                raise ValueError(f"Rendered job {job_path} has an invalid expected testcase")
            expected_tests.extend(expected)
    if len(set(expected_tests)) != len(expected_tests):
        raise ValueError(f"Rendered job {job_path} has duplicate expected testcase names")
    return count, expected_tests


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--category", required=True)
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
    parser.add_argument("--audio-clips-url", default="")
    parser.add_argument("--lava-job-priority", default="50")
    args = parser.parse_args()

    try:
        if not PLAN.fullmatch(args.plan):
            raise ValueError("plan must be a meta-qcom/qcom-distro YAML path")
        device = require_identifier(args.device, "device")
        category = require_identifier(args.category, "category")
        image_file_name, build_url = require_url(args.rootfs_url, "rootfs-url")
        if not args.build_number:
            raise ValueError("build-number must not be empty")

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
            "AUDIO_CLIPS_URL": args.audio_clips_url,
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
        normalize_audio_definitions(candidates[0], category)
        test_count, expected_tests = test_definitions(candidates[0])
        if test_count == 0:
            raise ValueError(
                f"Rendered category {category} for {device} has no test definitions after exclusions"
            )

        manifest = {
            "category": category,
            "device": device,
            "job_path": str(candidates[0].resolve()),
            "plan": args.plan,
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
