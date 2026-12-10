"""Tests for lib/code-scanning.sh, the step that writes the SARIF file.

Run with:  python -m pytest tests

The script is run as the action runs it, with eyalsec-cli replaced by a small
stand-in that records its arguments, so no account and no network are needed.
"""
import hashlib
import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "lib" / "code-scanning.sh"

SARIF = {
    "version": "2.1.0",
    "runs": [{"tool": {"driver": {"name": "es-python"}}, "results": []}],
}

STUB = """#!/usr/bin/env bash
# Stand-in for eyalsec-cli: record the call, write the file named after -O.
printf '%s\\n' "$@" > "$STUB_ARGS"
printf '%s' "${EYALSEC_URL:-}" > "$STUB_ARGS.url"
[ "${STUB_FAIL:-0}" = 1 ] && { echo "eyalsec-cli: HTTP 403" >&2; exit 1; }
while [ $# -gt 0 ]; do
    if [ "$1" = "-O" ]; then printf '%s' "$STUB_SARIF" > "$2"; fi
    shift
done
"""


def write_stub(path):
    path.write_text(STUB)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def run(tmp_path):
    def _run(**extra):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path / "runner-temp"),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "EYALSEC_API_KEY": "test-key",
            "EYALSEC_URL": "https://eyalsec.example",
            "EYALSEC_MACHINE": "ci-myrepo",
            "SARIF_SINCE": "2026-10-07T12:00:00Z",
            "SARIF_SOURCE_ROOT": "/home/runner/work/myrepo/myrepo",
            "STUB_ARGS": str(tmp_path / "args"),
            "STUB_SARIF": json.dumps(SARIF),
        }
        if "ES_PYTHON_ACTION_CLI_URL" not in extra:
            env["ES_PYTHON_ACTION_CLI"] = str(write_stub(tmp_path / "eyalsec-cli-stub"))
        env.update(extra)
        (tmp_path / "runner-temp").mkdir(exist_ok=True)
        (tmp_path / "output").write_text("")
        proc = subprocess.run(
            ["bash", str(SCRIPT)], env=env, cwd=str(tmp_path), text=True, capture_output=True, timeout=60,
        )
        args_file = tmp_path / "args"
        args = args_file.read_text().splitlines() if args_file.exists() else None
        return proc, args, (tmp_path / "output").read_text()

    return _run


def option(args, name):
    return args[args.index(name) + 1]


def test_writes_the_file_and_names_it_in_the_outputs(run, tmp_path):
    proc, args, output = run()
    assert proc.returncode == 0, proc.stderr
    sarif = tmp_path / "runner-temp" / "es-python.sarif"
    assert output == f"sarif-file={sarif}\n"
    assert json.loads(sarif.read_text()) == SARIF
    assert "::warning" not in proc.stdout


def test_asks_for_this_machine_since_the_run_began(run, tmp_path):
    _, args, _ = run()
    assert args[:2] == ["events", "export"]
    assert option(args, "--format") == "sarif"
    assert option(args, "--view") == "python"
    assert option(args, "--machine") == "ci-myrepo"
    assert option(args, "--from") == "2026-10-07T12:00:00Z"
    assert option(args, "--source-root") == "/home/runner/work/myrepo/myrepo"
    assert option(args, "--category") == "es-python/ci-myrepo"
    assert (tmp_path / "args.url").read_text() == "https://eyalsec.example"
    # The key reaches the command through the environment, never as an argument.
    assert "test-key" not in args


@pytest.mark.parametrize(
    "since",
    ["Wed, 07 Oct 2026 12:00:00 GMT", "1791374400"],
    ids=["http-date", "unix-seconds"],
)
def test_other_spellings_of_the_start_become_rfc3339(run, since):
    _, args, _ = run(SARIF_SINCE=since)
    assert option(args, "--from") == "2026-10-07T12:00:00Z"


def test_file_and_category_can_be_chosen(run, tmp_path):
    proc, args, output = run(SARIF_FILE="reports/findings.sarif", SARIF_CATEGORY="nightly")
    assert proc.returncode == 0, proc.stderr
    # A relative path is relative to the working directory, and the output is absolute.
    sarif = tmp_path / "reports" / "findings.sarif"
    assert sarif.is_file()
    assert output == f"sarif-file={sarif}\n"
    assert option(args, "-O") == str(sarif)
    assert option(args, "--category") == "nightly"


def test_no_source_root_outside_a_workspace(run):
    _, args, _ = run(SARIF_SOURCE_ROOT="")
    assert "--source-root" not in args


def test_a_failed_export_is_a_warning_not_a_failure(run):
    proc, _, output = run(STUB_FAIL="1")
    assert proc.returncode == 0
    assert "::warning title=es-python code scanning::" in proc.stdout
    assert output == ""


def test_an_unreadable_start_is_a_warning(run):
    proc, args, output = run(SARIF_SINCE="not a time")
    assert proc.returncode == 0
    assert "::warning" in proc.stdout
    assert args is None
    assert output == ""


def make_release(tmp_path):
    """A release archive holding the stand-in, as the real one holds eyalsec-cli."""
    binary = write_stub(tmp_path / "eyalsec-cli")
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(str(archive), "w:gz") as tar:
        tar.add(str(binary), arcname="eyalsec-cli")
    binary.unlink()
    return archive


def test_a_download_that_does_not_match_its_checksum_is_not_run(run, tmp_path):
    archive = make_release(tmp_path)
    proc, args, output = run(ES_PYTHON_ACTION_CLI_URL=archive.as_uri())
    assert proc.returncode == 0
    assert "does not match its published SHA-256" in proc.stdout
    assert args is None, "the download must not have been run"
    assert output == ""


def test_a_download_that_matches_is_unpacked_and_run(run, tmp_path):
    archive = make_release(tmp_path)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    patched = tmp_path / "code-scanning.sh"
    text = SCRIPT.read_text()
    lines = [
        f"{line.split('=')[0]}={digest}" if line.startswith(("cli_sha256_amd64=", "cli_sha256_arm64=")) else line
        for line in text.splitlines()
    ]
    patched.write_text("\n".join(lines) + "\n")
    env = {
        "PATH": os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "EYALSEC_API_KEY": "test-key",
        "EYALSEC_MACHINE": "ci-myrepo",
        "SARIF_SINCE": "2026-10-07T12:00:00Z",
        "STUB_ARGS": str(tmp_path / "args"),
        "STUB_SARIF": json.dumps(SARIF),
        "ES_PYTHON_ACTION_CLI_URL": archive.as_uri(),
    }
    proc = subprocess.run(["bash", str(patched)], env=env, cwd=str(tmp_path), text=True, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "::warning" not in proc.stdout, proc.stdout
    assert (tmp_path / "output").read_text() == f"sarif-file={tmp_path / 'es-python.sarif'}\n"


def test_the_pinned_checksums_are_sha256(run):
    text = SCRIPT.read_text()
    for arch in ("amd64", "arm64"):
        line = next(l for l in text.splitlines() if l.startswith(f"cli_sha256_{arch}="))
        value = line.split("=", 1)[1]
        assert len(value) == 64 and all(c in "0123456789abcdef" for c in value), line


# ── lib/main.sh: the step as a whole, with the network and the installer replaced ──

MAIN = SCRIPT.parent / "main.sh"

DRIVER_STUB = """#!/bin/sh
# Stand-in for lib/es-python-ci.sh: "install" succeeds, "run" runs the command
# after "--" and then answers as the findings check would.
[ "$1" = install ] && exit 0
while [ $# -gt 0 ] && [ "$1" != "--" ]; do shift; done
shift
"$@" || exit $?
exit "${STUB_CHECK_STATUS:-0}"
"""

CURL_STUB = """#!/usr/bin/env bash
# Stand-in for curl: the two requests main.sh makes itself.
out=""
for a in "$@"; do
    case "$prev" in -o) out="$a" ;; esac
    prev="$a"
done
case "$*" in
    */healthz*) printf 'HTTP/2 200\\r\\nDate: Wed, 07 Oct 2026 12:00:00 GMT\\r\\n\\r\\n' ;;
    */api/ci/findings/*)
        printf 'machine=ci-myrepo\\nsince=2026-10-07T12:00:00Z\\ntotal=1\\nfindings=1\\nnew_findings=1\\ncritical=1\\nhigh=0\\nmedium=0\\nlow=0\\ninfo=0\\nurl=https://eyalsec.example/events\\nevent=7 critical new 1 2026-10-07T12:00:05Z os system\\n' > "$out"
        printf 200 ;;
esac
"""


def run_main(tmp_path, **extra):
    action = tmp_path / "action"
    (action / "lib").mkdir(parents=True)
    for name in ("main.sh", "code-scanning.sh"):
        (action / "lib" / name).write_text((SCRIPT.parent / name).read_text())
    (action / "lib" / "es-python-ci.sh").write_text(DRIVER_STUB)
    shims = tmp_path / "shims"
    shims.mkdir()
    curl = shims / "curl"
    curl.write_text(CURL_STUB)
    curl.chmod(0o755)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "runner-temp").mkdir()
    for name in ("output", "summary"):
        (tmp_path / name).write_text("")
    env = {
        "PATH": f"{shims}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path / "runner-temp"),
        "GITHUB_ACTION_PATH": str(action),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_REPOSITORY": "acme/myrepo",
        "REPO_NAME": "myrepo",
        "EYALSEC_API_KEY": "test-key",
        "INPUT_RUN": "true",
        "INPUT_URL": "https://eyalsec.example",
        "INPUT_DISTRO": "ubuntu_24_04",
        "INPUT_ARCH": "x86_64",
        "INPUT_PYTHON_VERSION": "3.13",
        "INPUT_WAIT": "0",
        "ES_PYTHON_ACTION_CLI": str(write_stub(tmp_path / "eyalsec-cli-stub")),
        "STUB_ARGS": str(tmp_path / "args"),
        "STUB_SARIF": json.dumps(SARIF),
    }
    env.update(extra)
    proc = subprocess.run(["bash", str(action / "lib" / "main.sh")], env=env, cwd=str(workspace), text=True,
                          capture_output=True, timeout=60)
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines() if "=" in line)
    args_file = tmp_path / "args"
    return proc, outputs, args_file.read_text().splitlines() if args_file.exists() else None


def test_main_without_code_scanning_writes_no_file(tmp_path):
    proc, outputs, args = run_main(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert outputs["result"] == "pass" and outputs["total"] == "1"
    assert "sarif-file" not in outputs and "sarif-upload" not in outputs
    assert args is None


def test_main_with_code_scanning_writes_the_file_and_asks_for_the_upload(tmp_path):
    proc, outputs, args = run_main(tmp_path, INPUT_CODE_SCANNING="true")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert outputs["sarif-upload"] == "true"
    assert outputs["sarif-file"] == str(tmp_path / "runner-temp" / "es-python.sarif")
    assert option(args, "--machine") == "ci-myrepo"
    assert option(args, "--from") == "2026-10-07T12:00:00Z"
    assert option(args, "--source-root") == str(tmp_path / "workspace")


def test_main_keeps_the_result_of_the_check_when_the_file_is_written(tmp_path):
    # Findings at the threshold: the step still fails with the check's status, and the file is still written.
    proc, outputs, _ = run_main(tmp_path, INPUT_CODE_SCANNING="true", STUB_CHECK_STATUS="3")
    assert proc.returncode == 3
    assert outputs["result"] == "fail"
    assert outputs["sarif-upload"] == "true" and outputs["sarif-file"]


def test_main_sarif_file_alone_writes_the_file_without_the_upload(tmp_path):
    proc, outputs, _ = run_main(tmp_path, INPUT_SARIF_FILE="out/findings.sarif")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert outputs["sarif-file"] == str(tmp_path / "workspace" / "out" / "findings.sarif")
    assert "sarif-upload" not in outputs


def test_main_refuses_an_unknown_code_scanning_value(tmp_path):
    proc, outputs, _ = run_main(tmp_path, INPUT_CODE_SCANNING="maybe")
    assert proc.returncode == 4
    assert outputs["result"] == "error"
