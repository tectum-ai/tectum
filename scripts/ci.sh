#!/usr/bin/env bash
# Everything CI checks, in one script that runs the same on a laptop, a Forgejo runner and
# GitHub Actions. The workflow files only check out the code and run this.
#
#   scripts/ci.sh
#
# Steps (every step runs; the script exits 1 if any failed, and says which):
#   venv      make venv: the virtualenv with every package and its test extras
#   test      make test: unit tests, including the no-secrets and no-site-data checks
#   leaks     gitleaks over the whole git history, and over the files git would commit
#   export    scripts/public-export.sh into a temporary directory (removed afterwards)
#   compose   the compose file is valid for every profile       (only where docker runs)
#   db        make test-db in a throwaway compose project        (only where docker runs)
#
# Settings (environment):
#   TECTUM_SITE_TERMS       site terms for the export check, comma separated; .site-terms
#                           in the repository root is read too. CI gets them from a secret.
#   CI_REQUIRE_SITE_TERMS=1 fail when there are no site terms at all. Without it, a run
#                           with none (a fork, a stranger's clone) still runs the export
#                           and its other checks, and says that the term check had nothing
#                           to look for.
#   CI_SKIP_DOCKER=1        skip the compose and db steps even where docker runs.
#   GITLEAKS_VERSION        gitleaks to use when it is not installed (default 8.30.1).
#
# Nothing here writes to the checkout: secrets for the compose steps go to a temporary
# .env, and the export goes to a temporary directory. No secret value is printed.
set -uo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

GITLEAKS_VERSION=${GITLEAKS_VERSION:-8.30.1}

TMP=$(mktemp -d "${TMPDIR:-/tmp}/tectum-ci.XXXXXX")
PROJECT="tectum-ci-$$"
cleanup() {
    if [ -n "${DB_STARTED:-}" ]; then
        docker compose -p "$PROJECT" --env-file "$TMP/.env" down -v >/dev/null 2>&1 || true
    fi
    rm -rf -- "$TMP"
}
trap cleanup EXIT

PASSED=() FAILED=() SKIPPED=()
section() { printf '\n==== %s\n' "$*"; }
step() {   # step NAME COMMAND...: run it, record the outcome, never stop the script
    local name=$1; shift
    section "$name"
    local start=$SECONDS
    if "$@"; then PASSED+=("$name ($((SECONDS - start))s)")
    else FAILED+=("$name (exit $?)"); fi
}
skip() { section "$1"; echo "skipped: $2"; SKIPPED+=("$1: $2"); }

# ── venv and tests ───────────────────────────────────────────────────────────────
python_ok() {
    command -v python3 >/dev/null || { echo "python3 is not installed"; return 1; }
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
        || { echo "python3 is $(python3 -V 2>&1); 3.11 or later is needed"; return 1; }
    command -v uv >/dev/null || python3 -c 'import venv, ensurepip' 2>/dev/null \
        || { echo "python3 has no venv/ensurepip (Debian/Ubuntu: apt install python3-venv)"; return 1; }
}
venv() { python_ok && make venv; }
tests() { make test; }

# ── gitleaks ─────────────────────────────────────────────────────────────────────
GITLEAKS=()
find_gitleaks() {
    if command -v gitleaks >/dev/null; then GITLEAKS=(gitleaks); return 0; fi
    local arch
    case "$(uname -m)" in x86_64|amd64) arch=x64 ;; aarch64|arm64) arch=arm64 ;; *) arch="" ;; esac
    if [ -n "$arch" ] && command -v curl >/dev/null && command -v sha256sum >/dev/null; then
        # Checked against the release's own checksums file. That catches a broken or
        # swapped download, not a compromised release; a pinned hash cannot live in this
        # repository, whose no-secrets check refuses any 64-hex string on purpose.
        local base="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}"
        local name="gitleaks_${GITLEAKS_VERSION}_linux_${arch}.tar.gz"
        if curl -fsSL --max-time 120 --retry 3 --retry-delay 5 -o "$TMP/$name" "$base/$name" \
            && curl -fsSL --max-time 60 --retry 3 --retry-delay 5 -o "$TMP/sums" \
                "$base/gitleaks_${GITLEAKS_VERSION}_checksums.txt" \
            && (cd "$TMP" && grep " $name\$" sums | sha256sum -c --status -) \
            && tar -xzf "$TMP/$name" -C "$TMP" gitleaks; then
            echo "using gitleaks $GITLEAKS_VERSION (downloaded, checksum verified)"
            GITLEAKS=("$TMP/gitleaks"); return 0
        fi
        echo "could not download or verify gitleaks $GITLEAKS_VERSION"
    fi
    if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
        echo "using gitleaks $GITLEAKS_VERSION from its container image"
        GITLEAKS=(docker run --rm -v "$ROOT:/repo:ro" -w /repo "ghcr.io/gitleaks/gitleaks:v$GITLEAKS_VERSION")
        return 0
    fi
    echo "gitleaks is not installed, and neither a download nor docker is available"
    return 1
}
leaks() {
    find_gitleaks || return 1
    local where=.
    [ "${GITLEAKS[0]}" = docker ] && where=/repo
    if [ "$(git rev-parse --is-shallow-repository 2>/dev/null)" = true ]; then
        echo "note: this is a shallow clone, so only its commits are scanned (check out with fetch-depth: 0)"
    fi
    local rc=0
    echo "-- history"
    "${GITLEAKS[@]}" git "$where" --redact --no-banner --log-level warn || rc=1
    # The files git would commit (tracked, and untracked but not ignored), copied out, so
    # a local run never scans .venv or a real .env, and uncommitted edits are covered.
    echo "-- working tree (files git would commit)"
    mkdir -p "$TMP/tree"
    git ls-files -z -co --exclude-standard | while IFS= read -r -d '' f; do
        [ -f "$f" ] && { mkdir -p "$TMP/tree/$(dirname "$f")"; cp -p "$f" "$TMP/tree/$f"; }
    done
    if [ "${GITLEAKS[0]}" = docker ]; then
        docker run --rm -v "$TMP/tree:/tree:ro" "ghcr.io/gitleaks/gitleaks:v$GITLEAKS_VERSION" \
            dir /tree --redact --no-banner --log-level warn || rc=1
    else
        "${GITLEAKS[@]}" dir "$TMP/tree" --redact --no-banner --log-level warn || rc=1
    fi
    [ "$rc" = 0 ] && echo "no leaks found"
    return "$rc"
}

# ── public export ────────────────────────────────────────────────────────────────
export_check() {
    local have_terms=0
    [ -s .site-terms ] && have_terms=1
    [ -n "${TECTUM_SITE_TERMS:-}" ] && have_terms=1
    if [ "$have_terms" = 0 ]; then
        if [ "${CI_REQUIRE_SITE_TERMS:-0}" = 1 ]; then
            echo "no site terms: set the TECTUM_SITE_TERMS secret (CI_REQUIRE_SITE_TERMS=1)"
            return 1
        fi
        echo "note: no site terms here (no .site-terms, no TECTUM_SITE_TERMS), so the export's"
        echo "      site-term check has nothing to look for; its other checks still run"
        # A term built here, so it is in no file: the export refuses to run with none.
        TECTUM_SITE_TERMS="ci-$(date +%s)-$$-no-terms" scripts/public-export.sh "$TMP/public"
    else
        scripts/public-export.sh "$TMP/public"
    fi
}

# ── docker: compose file and database tests ──────────────────────────────────────
docker_ok() { command -v docker >/dev/null && docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; }
ci_env() {   # throwaway secrets for the compose steps, never in the checkout
    [ -f "$TMP/.env" ] || ./tectum init --env-file "$TMP/.env" >/dev/null
}
compose_check() {
    ci_env && docker compose --env-file "$TMP/.env" --profile "*" config -q && echo "compose file is valid"
}
db_tests() {
    ci_env || return 1
    DB_STARTED=1
    TECTUM_TEST_ENV_FILE="$TMP/.env" make test-db SMOKE="docker compose -p $PROJECT --env-file $TMP/.env"
}

# ── run ──────────────────────────────────────────────────────────────────────────
echo "tectum ci at $(git rev-parse --short HEAD 2>/dev/null || echo '?') on $(uname -sm)"
step venv venv
if [ ${#FAILED[@]} -eq 0 ]; then
    step test tests
else
    skip test "the venv step failed"
fi
step leaks leaks
step export export_check
if [ "${CI_SKIP_DOCKER:-0}" = 1 ]; then
    skip compose "CI_SKIP_DOCKER=1"; skip db "CI_SKIP_DOCKER=1"
elif docker_ok; then
    step compose compose_check
    step db db_tests
else
    skip compose "docker with compose is not available here"
    skip db "docker with compose is not available here"
fi

section summary
for s in ${PASSED[@]+"${PASSED[@]}"}; do echo "  passed   $s"; done
for s in ${SKIPPED[@]+"${SKIPPED[@]}"}; do echo "  skipped  $s"; done
for s in ${FAILED[@]+"${FAILED[@]}"}; do echo "  FAILED   $s"; done
if [ ${#FAILED[@]} -gt 0 ]; then echo "ci: FAILED"; exit 1; fi
echo "ci: ok"
