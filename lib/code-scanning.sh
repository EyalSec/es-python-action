#!/usr/bin/env bash
# EyalSec es-python GitHub Action: write this run's findings as a SARIF 2.1.0
# file for GitHub code scanning.
#
# The file is written by eyalsec-cli (github.com/EyalSec/eyalsec-cli), in a
# fixed release that is checked against its SHA-256 before it runs. It holds
# the events this machine reported since the run began, with the tool named
# es-python, a rule per operation, the line in the repository and the call
# path as a code flow. action.yml then hands it to github/codeql-action.
#
# Reads:  EYALSEC_API_KEY, EYALSEC_URL, EYALSEC_MACHINE, SARIF_SINCE (RFC3339,
#         Unix seconds or an HTTP date), SARIF_FILE, SARIF_CATEGORY,
#         SARIF_SOURCE_ROOT, GITHUB_OUTPUT.
# Writes: the file, and sarif-file=<absolute path> to GITHUB_OUTPUT.
#
# It never fails the step: the run's own result stands, and a file that could
# not be written is a warning in the log.
set -uo pipefail

cli_version=0.2.0
# SHA-256 of eyalsec-cli_${cli_version}_linux_<arch>.tar.gz, from the release's checksums.txt.
cli_sha256_amd64=a5039050d2b8340d82c265e341100b9c66ef76fb812e8f59aaa34e30d8e762d8
cli_sha256_arm64=faf979413061a2d3a52fd11680b404ed846549fcc31f1bee99930424bab3b6bf

out="${GITHUB_OUTPUT:-/dev/null}"
note() { printf 'es-python: %s\n' "$*"; }
skip() {
    printf '::warning title=es-python code scanning::%s\n' "$*"
    exit 0
}

machine="${EYALSEC_MACHINE:?}"
since="${SARIF_SINCE:?}"

# The window starts at the same moment as the findings check, as RFC3339.
if [[ "$since" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T ]]; then
    from="$since"
elif [[ "$since" =~ ^[0-9]+$ ]]; then
    from="$(date -u -d "@$since" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)"
else
    from="$(date -u -d "$since" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)"
fi
[ -n "${from:-}" ] || skip "could not read the start of the run ($since), so no SARIF file was written."

file="${SARIF_FILE:-}"
[ -n "$file" ] || file="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/es-python.sarif"
case "$file" in
    /*) ;;
    *) file="$PWD/$file" ;;
esac
mkdir -p "$(dirname "$file")" || skip "could not create the folder for $file."

category="${SARIF_CATEGORY:-}"
[ -n "$category" ] || category="es-python/$machine"

# ── eyalsec-cli ─────────────────────────────────────────────────────────────
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cli="${ES_PYTHON_ACTION_CLI:-}"
if [ -z "$cli" ]; then
    case "$(uname -m)" in
        x86_64|amd64) cli_arch=amd64; want="$cli_sha256_amd64" ;;
        aarch64|arm64) cli_arch=arm64; want="$cli_sha256_arm64" ;;
        *) skip "eyalsec-cli is fetched for x86_64 and aarch64 runners; this one is $(uname -m)." ;;
    esac
    asset="eyalsec-cli_${cli_version}_linux_${cli_arch}.tar.gz"
    src="${ES_PYTHON_ACTION_CLI_URL:-https://github.com/EyalSec/eyalsec-cli/releases/download/v${cli_version}/${asset}}"
    curl -fsSL --retry 2 -o "$work/$asset" "$src" ||
        skip "could not download eyalsec-cli $cli_version ($src), so no SARIF file was written."
    printf '%s  %s\n' "$want" "$work/$asset" | sha256sum -c - >/dev/null 2>&1 ||
        skip "the eyalsec-cli $cli_version download does not match its published SHA-256, so it was not run."
    tar -xzf "$work/$asset" -C "$work" eyalsec-cli ||
        skip "could not unpack eyalsec-cli $cli_version."
    cli="$work/eyalsec-cli"
fi

# ── Export ──────────────────────────────────────────────────────────────────
args=(events export --format sarif --view python --machine "$machine" --from "$from"
    --category "$category" -O "$file")
[ -n "${SARIF_SOURCE_ROOT:-}" ] && args+=(--source-root "$SARIF_SOURCE_ROOT")
rm -f "$file"
if ! "$cli" "${args[@]}" || [ ! -s "$file" ]; then
    skip "the findings could not be exported as SARIF. The lines above say why."
fi

note "code scanning file: $file (category $category)"
printf 'sarif-file=%s\n' "$file" >> "$out"
