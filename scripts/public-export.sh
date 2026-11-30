#!/usr/bin/env bash
# Build the public tree of this repository into an empty directory, and refuse it if
# anything site-specific is left in it.
#
#   scripts/public-export.sh [--ref REF] [--terms FILE] [--keep-on-fail] TARGET_DIR
#
#   --ref REF        what to export (default HEAD). Only committed content is exported:
#                    `git archive` never sees uncommitted edits or ignored files.
#   --terms FILE     the site terms to look for, one per line (default: .site-terms in
#                    the repository root). TECTUM_SITE_TERMS (comma separated) adds more.
#                    At least one term is required: without any, the export stops.
#   --keep-on-fail   leave TARGET_DIR in place when a check fails (default: empty it,
#                    so a failed export can never be published by mistake).
#
# What is left out (EXCLUDE below): internal reports, the site's cutover plan, and the
# site-only files that are gitignored anyway, in case one was ever force-added.
#
# Checks on the exported tree; any hit fails the export with file and line:
#   1. a private (RFC 1918) IPv4 address, except the documented test vectors listed in
#      tests/public-export-allowed-addresses.txt, and those only inside test fixtures;
#   2. any site term, in file contents or in file names, case-insensitive (the terms
#      are reported by their number in the list, never printed);
#   3. a reference to an excluded doc outside the tests (a link that would dangle);
#   4. a secret, when gitleaks is installed (a warning, not a failure, when it is not).
#
# The site terms are not written in this script on purpose: this file is public, and
# naming them here would publish them. Keep them in .site-terms (gitignored).
set -euo pipefail

EXCLUDE=(
    ".reports"                # internal audit and cleanup reports
    "docs/CUTOVER.md"         # the site's own migration plan (generic parts: docs/DEPLOY.md)
    "CLAUDE.local.md"         # site rules for agents (gitignored)
    "docs/*.local.md"         # site companions of public docs (gitignored)
    ".site-terms"             # the terms this script looks for (gitignored)
    "config/tectum.yaml"      # a site's configuration (gitignored)
    "config/*.json"           # local bias label files (gitignored)
    ".env.sops"               # sealed secrets: encrypted, but still this site's values
    ".env.gateway.sops"
    "_ref"                    # earlier private code, read for behaviour (gitignored)
)

# Excluded files that the public tree must not link to (they would dangle there).
NOT_REFERENCED=("docs/CUTOVER.md")
SELF="scripts/public-export.sh"   # names the excluded files

# Private addresses the tests use as vectors are listed in ALLOWED_FILE (read from the
# exported tree, so it matches the ref), and are accepted only inside test fixtures.
ALLOWED_FILE="tests/public-export-allowed-addresses.txt"

die() { printf 'public-export: %s\n' "$*" >&2; exit 2; }
usage() { sed -n '2,27p' "$0"; }

REF=HEAD TERMS_FILE="" KEEP=0 TARGET=""
while [ $# -gt 0 ]; do
    case "$1" in
        --ref) REF=${2:?--ref needs a ref}; shift ;;
        --terms) TERMS_FILE=${2:?--terms needs a file}; shift ;;
        --keep-on-fail) KEEP=1 ;;
        -h|--help) usage; exit 0 ;;
        -*) die "unknown option: $1 (see --help)" ;;
        *) [ -z "$TARGET" ] || die "one target directory only"; TARGET=$1 ;;
    esac
    shift
done
[ -n "$TARGET" ] || { usage >&2; exit 2; }

ROOT=$(git -C "$(dirname "$0")" rev-parse --show-toplevel 2>/dev/null) \
    || die "run this from inside the git repository"
git -C "$ROOT" rev-parse --verify --quiet "$REF^{commit}" >/dev/null || die "no such ref: $REF"

# ── site terms ───────────────────────────────────────────────────────────────────
TERMS=()
TERMS_FILE=${TERMS_FILE:-$ROOT/.site-terms}
if [ -f "$TERMS_FILE" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line%$'\r'}
        line=$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        case "$line" in ''|'#'*) continue ;; esac
        TERMS+=("$line")
    done < "$TERMS_FILE"
fi
if [ -n "${TECTUM_SITE_TERMS:-}" ]; then
    IFS=',' read -r -a extra <<< "$TECTUM_SITE_TERMS"
    for t in "${extra[@]}"; do
        t=$(printf '%s' "$t" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        [ -n "$t" ] && TERMS+=("$t")
    done
fi
[ ${#TERMS[@]} -gt 0 ] || die "no site terms: create $TERMS_FILE (one per line, gitignored) \
or set TECTUM_SITE_TERMS; refusing to export without checking for them"

# ── target ───────────────────────────────────────────────────────────────────────
CREATED=0
if [ -e "$TARGET" ]; then
    [ -d "$TARGET" ] || die "$TARGET exists and is not a directory"
    [ -z "$(ls -A "$TARGET")" ] || die "$TARGET is not empty; give a new or empty directory"
else
    mkdir -p "$TARGET"; CREATED=1
fi
TARGET=$(cd "$TARGET" && pwd)
case "$TARGET/" in "$ROOT/"*) die "the target must be outside the repository" ;; esac

# ── export ───────────────────────────────────────────────────────────────────────
pathspec=(.)
for e in "${EXCLUDE[@]}"; do pathspec+=(":(exclude,glob)$e" ":(exclude,glob)$e/**"); done
git -C "$ROOT" archive --format=tar "$REF" -- "${pathspec[@]}" | tar -x -C "$TARGET"
count=$(find "$TARGET" -type f | wc -l)
printf 'exported %s (%s) to %s: %s files\n' "$REF" "$(git -C "$ROOT" rev-parse --short "$REF^{commit}")" \
    "$TARGET" "$count"

# ── checks ───────────────────────────────────────────────────────────────────────
fail=0
# Every reported line has each site term replaced by its number, so no term is printed,
# not even inside a file name.
redact() {
    local text=$1 t i=0
    for t in "${TERMS[@]}"; do
        i=$((i + 1))
        text=$(awk -v t="$t" -v r="<site term #$i>" 'BEGIN { lt = tolower(t) }
            { s = $0; out = ""
              while ((p = index(tolower(s), lt)) > 0) { out = out substr(s, 1, p - 1) r; s = substr(s, p + length(t)) }
              print out s }' <<< "$text")
    done
    printf '%s' "$text"
}
report() { printf '  %s\n' "$(redact "$*")"; fail=1; }
is_fixture() { case "/$1" in */tests/*|*/testing.py) return 0 ;; esac; return 1; }
ALLOWED=()
if [ -f "$TARGET/$ALLOWED_FILE" ]; then
    while IFS= read -r a || [ -n "$a" ]; do
        a=${a%%#*}; a=${a//[[:space:]]/}
        [ -n "$a" ] && ALLOWED+=("$a")
    done < "$TARGET/$ALLOWED_FILE"
fi
allowed_address() {
    local a
    for a in "${ALLOWED[@]}"; do [ "$a" = "$1" ] && return 0; done
    return 1
}

echo "check 1: private addresses"
PRIVATE='(^|[^0-9.])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3})(\.?([^0-9]|$))'
while IFS= read -r hit; do
    file=${hit%%:*}; rest=${hit#*:}; line=${rest%%:*}; text=${rest#*:}
    rel=${file#"$TARGET"/}
    while IFS= read -r addr; do
        [ -n "$addr" ] || continue
        if is_fixture "$rel" && allowed_address "$addr"; then continue; fi
        report "$rel:$line: private address $addr"
    done < <(printf '%s\n' "$text" | grep -oE "$PRIVATE" | grep -oE '[0-9]+(\.[0-9]+){3}')
done < <(grep -rnIE "$PRIVATE" "$TARGET" || true)

echo "check 2: site terms (${#TERMS[@]}, reported by number)"
n=0
for t in "${TERMS[@]}"; do
    n=$((n + 1))
    while IFS= read -r hit; do
        file=${hit%%:*}; rest=${hit#*:}
        report "${file#"$TARGET"/}:${rest%%:*}: site term #$n"
    done < <(grep -rniIF -- "$t" "$TARGET" | cut -d: -f1,2 || true)
    while IFS= read -r path; do
        report "${path#"$TARGET"/}: site term #$n in the file name"
    done < <(find "$TARGET" -iname "*$t*" -print 2>/dev/null || true)
done

echo "check 3: references to excluded files"
for e in "${NOT_REFERENCED[@]}"; do
    while IFS= read -r hit; do
        hit=${hit#"$TARGET"/}
        [ "${hit%%:*}" = "$SELF" ] && continue
        is_fixture "${hit%%:*}" && continue     # tests may name it as data
        report "$hit: refers to $e, which is not exported"
    done < <(grep -rnIF -- "$e" "$TARGET" | cut -d: -f1,2 || true)
done

echo "check 4: secrets"
if command -v gitleaks >/dev/null 2>&1; then
    if ! gitleaks dir "$TARGET" --redact --no-banner --log-level error >/dev/null 2>&1; then
        report "gitleaks found something: run  gitleaks dir '$TARGET' --redact  to see where"
    fi
else
    echo "  gitleaks is not installed: secret scan skipped (CI runs it)"
fi

if [ "$fail" = 1 ]; then
    if [ "$KEEP" = 1 ]; then
        echo "FAILED: fix the above in the repository and export again ($TARGET kept)" >&2
    else
        if [ "$CREATED" = 1 ]; then rm -rf -- "$TARGET"; else find "$TARGET" -mindepth 1 -delete; fi
        echo "FAILED: fix the above in the repository and export again ($TARGET emptied)" >&2
    fi
    exit 1
fi
echo "OK: $TARGET is ready to publish"
