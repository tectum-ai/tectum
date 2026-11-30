#!/usr/bin/env bash
# Build the public release of a repository as ONE fresh commit, scan it, and (only when
# asked) push it. The private history never leaves this machine.
#
#   scripts/publish-public.sh --repo tectum|tectum-loom [--dry-run]          (default)
#   scripts/publish-public.sh --repo NAME --push --key DEPLOY_KEY [--remote URL]
#   scripts/publish-public.sh --repo NAME --push --update --message "Release v1.2.0" --key K
#
# Steps:
#   1. export   tectum: scripts/public-export.sh (its exclusions and checks);
#               tectum-loom: `git archive` of the ref minus .reports/.
#               Either way every file under .github/workflows/ must be in the export.
#   2. commit   a new repository in a temp dir with exactly one commit (or, with
#               --update, one commit on top of the public main), authored and committed
#               as GITHUB_USER <ID+GITHUB_USER@users.noreply.github.com>, dated with the
#               source commit's date. Same source + same message = same commit hash, so
#               the hash a dry run prints is the hash --push publishes.
#   3. scan     gitleaks on that commit; site terms in file contents, file names and the
#               commit metadata; private IPv4 addresses (test fixtures listed in
#               tests/public-export-allowed-addresses.txt, inside tests/ or testing.py,
#               excepted); paths that must
#               never ship (.reports/, .env, site config, keys).
#   4. dry run  print the file count and the commit hash, remove the temp dir, stop.
#   5. push     to --remote with --key ONLY: ssh runs with -F /dev/null, IdentitiesOnly,
#               no agent, so ~/.ssh/config and loaded keys can never be used instead.
#               Never forced. A first push needs an empty remote; later releases need
#               --update (see docs/maintainers/PUBLISHING.md).
#
# Options:
#   --repo NAME        tectum | tectum-loom                                    (required)
#   --source DIR       the private checkout to export (default: tectum = this repository;
#                      tectum-loom = $TECTUM_LOOM_SOURCE, else ../tectum-loom beside it)
#   --ref REF          what to publish (default: origin/main if it exists, else main)
#   --message TEXT     commit message (default: "Initial public release")
#   --terms FILE       site terms, one per line (default: .site-terms of this repository,
#                      plus .site-terms of --source if it has one; TECTUM_SITE_TERMS adds
#                      more, comma separated). At least one term is required.
#   --author-id N      GitHub numeric user id (skips the lookup below)
#   --keep             keep the temp directory and print its path
#   --dry-run          the default: build and scan, never touch the network for pushing
#   --push             push the scanned commit (needs --key)
#   --update           a later release: fetch the public main and commit on top of it
#                      (needs --key, also in a dry run, because it fetches)
#   --remote URL       default git@github.com:$GITHUB_USER/<repo>.git
#   --key FILE         the deploy key for that remote. Refused when it is the same key as
#                      any ~/.ssh/id_*.pub, or listed in $PUBLISH_FORBIDDEN_KEYS
#                      (space-separated SHA256 fingerprints).
#
# The GitHub id: --author-id, else the cache file (only the number is stored there), else
# GET https://api.github.com/user with the PAT from the vault, piped straight from
# `sudo tectum-secret get` into curl's header input. The token is never in argv, a
# variable, a file or the output; the response must name $GITHUB_USER.
#
# Environment: GITHUB_USER (default tectum-ai), GITHUB_PAT_ITEM (default Github-pat),
# TECTUM_SITE_TERMS, TECTUM_LOOM_SOURCE, PUBLISH_FORBIDDEN_KEYS, PUBLISH_ID_CACHE.
#
# Exit status: 0 ok, 1 a scan or push failed, 2 usage or setup error.
set -euo pipefail
umask 077

PROG=publish-public
die()  { printf '%s: %s\n' "$PROG" "$*" >&2; exit 2; }
fail() { printf '%s: FAILED: %s\n' "$PROG" "$*" >&2; exit 1; }
say()  { printf '%s\n' "$*"; }
usage() { sed -n '2,52p' "$0" | sed 's/^# \{0,1\}//'; }

GITHUB_USER=${GITHUB_USER:-tectum-ai}
GITHUB_PAT_ITEM=${GITHUB_PAT_ITEM:-Github-pat}
ID_CACHE=${PUBLISH_ID_CACHE:-${XDG_CONFIG_HOME:-$HOME/.config}/tectum/github-id.$GITHUB_USER}

REPO="" SOURCE="" REF="" MESSAGE="Initial public release" TERMS_FILE="" AUTHOR_ID=""
KEEP=0 MODE=dry-run UPDATE=0 REMOTE="" KEY=""
while [ $# -gt 0 ]; do
    case "$1" in
        --repo) REPO=${2:?--repo needs a name}; shift ;;
        --source) SOURCE=${2:?--source needs a directory}; shift ;;
        --ref) REF=${2:?--ref needs a ref}; shift ;;
        --message) MESSAGE=${2:?--message needs text}; shift ;;
        --terms) TERMS_FILE=${2:?--terms needs a file}; shift ;;
        --author-id) AUTHOR_ID=${2:?--author-id needs a number}; shift ;;
        --keep) KEEP=1 ;;
        --dry-run) MODE=dry-run ;;
        --push) MODE=push ;;
        --update) UPDATE=1 ;;
        --remote) REMOTE=${2:?--remote needs a URL}; shift ;;
        --key) KEY=${2:?--key needs a file}; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
    shift
done

case "$REPO" in tectum|tectum-loom) ;; '') die "--repo is required (tectum or tectum-loom)" ;;
    *) die "--repo must be tectum or tectum-loom, not $REPO" ;; esac
[ -z "$AUTHOR_ID" ] || [[ $AUTHOR_ID =~ ^[0-9]{1,12}$ ]] || die "--author-id must be a number"
[ -n "$MESSAGE" ] || die "--message must not be empty"
[ "$UPDATE" = 1 ] && [ "$MESSAGE" = "Initial public release" ] \
    && die "--update needs --message naming the release, e.g. \"Release v1.2.0\""
for tool in git tar sha256sum; do command -v "$tool" >/dev/null || die "$tool is required"; done
command -v gitleaks >/dev/null || die "gitleaks is required (step 3 scans the commit with it)"

HERE=$(git -C "$(dirname "$0")" rev-parse --show-toplevel 2>/dev/null) \
    || die "run this from inside the tectum repository"
if [ -z "$SOURCE" ]; then
    case "$REPO" in
        tectum) SOURCE=$HERE ;;
        tectum-loom) SOURCE=${TECTUM_LOOM_SOURCE:-$(dirname "$HERE")/tectum-loom} ;;
    esac
fi
SOURCE=$(git -C "$SOURCE" rev-parse --show-toplevel 2>/dev/null) || die "--source is not a git checkout: $SOURCE"
if [ -z "$REF" ]; then
    if git -C "$SOURCE" rev-parse --verify --quiet origin/main^{commit} >/dev/null; then REF=origin/main
    else REF=main; fi
fi
SRC_COMMIT=$(git -C "$SOURCE" rev-parse --verify --quiet "$REF^{commit}") || die "no such ref in $SOURCE: $REF"
SRC_DATE=$(git -C "$SOURCE" show -s --format=%cI "$SRC_COMMIT")
REMOTE=${REMOTE:-git@github.com:$GITHUB_USER/$REPO.git}

# ── the deploy key (checked before any work, so a bad key costs nothing) ──────────────
SSH_CMD=""
need_key() {
    [ -n "$KEY" ] || die "$1 needs --key DEPLOY_KEY (a key used only for this remote)"
    [ -f "$KEY" ] || die "no such key file: $KEY"
    KEY=$(cd "$(dirname "$KEY")" && pwd)/$(basename "$KEY")
    local fp forbidden=() f
    fp=$(ssh-keygen -lf "$KEY" 2>/dev/null | awk '{print $2}') || true
    [ -n "$fp" ] || die "cannot read a fingerprint from $KEY (is it an ssh private key?)"
    for f in "$HOME"/.ssh/id_*.pub; do
        [ -f "$f" ] && forbidden+=("$(ssh-keygen -lf "$f" 2>/dev/null | awk '{print $2}')")
    done
    # shellcheck disable=SC2206
    forbidden+=(${PUBLISH_FORBIDDEN_KEYS:-})
    for f in "${forbidden[@]}"; do
        [ -n "$f" ] && [ "$f" = "$fp" ] && die "refusing $KEY: it is the same key as a default key \
of this account ($fp). Use a deploy key made for the public repository only"
    done
    SSH_CMD="ssh -F /dev/null -i $KEY -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes \
-o StrictHostKeyChecking=yes -o UserKnownHostsFile=$HOME/.ssh/known_hosts"
    say "deploy key    $KEY ($fp)"
}
[ "$MODE" = push ] && need_key "--push"
[ "$UPDATE" = 1 ] && [ -z "$SSH_CMD" ] && need_key "--update"

# ── site terms ───────────────────────────────────────────────────────────────────────
TERMS=()
read_terms() {
    local line
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line%$'\r'}
        line=$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        case "$line" in ''|'#'*) continue ;; esac
        TERMS+=("$line")
    done < "$1"
}
if [ -n "$TERMS_FILE" ]; then
    [ -f "$TERMS_FILE" ] || die "no such terms file: $TERMS_FILE"
    read_terms "$TERMS_FILE"
else
    [ -f "$HERE/.site-terms" ] && read_terms "$HERE/.site-terms"
    [ "$SOURCE" != "$HERE" ] && [ -f "$SOURCE/.site-terms" ] && read_terms "$SOURCE/.site-terms"
fi
if [ -n "${TECTUM_SITE_TERMS:-}" ]; then
    IFS=',' read -r -a extra <<< "$TECTUM_SITE_TERMS"
    for t in "${extra[@]}"; do
        t=$(printf '%s' "$t" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        [ -n "$t" ] && TERMS+=("$t")
    done
fi
[ ${#TERMS[@]} -gt 0 ] || die "no site terms (.site-terms or TECTUM_SITE_TERMS); refusing to publish unchecked"

# ── the GitHub id: the only thing cached ─────────────────────────────────────────────
github_id() {
    if [ -n "$AUTHOR_ID" ]; then return; fi
    if [ -f "$ID_CACHE" ] && [[ $(<"$ID_CACHE") =~ ^[0-9]{1,12}$ ]]; then AUTHOR_ID=$(<"$ID_CACHE"); return; fi
    command -v curl >/dev/null || die "curl is required to look up the GitHub id (or pass --author-id)"
    command -v tectum-secret >/dev/null || die "tectum-secret not found (or pass --author-id)"
    local resp parsed
    # The token flows: vault -> tectum-secret stdout -> pipe -> curl's header input (-H @-).
    resp=$( { printf 'Authorization: Bearer '; sudo -n tectum-secret get "$GITHUB_PAT_ITEM"; printf '\n'; } \
        | curl -sS --fail --max-time 20 -H @- -H 'Accept: application/vnd.github+json' \
               -H 'X-GitHub-Api-Version: 2022-11-28' https://api.github.com/user ) \
        || die "GET /user failed (vault item $GITHUB_PAT_ITEM, sudo, or network); or pass --author-id"
    parsed=$(printf '%s' "$resp" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(d.get("login",""), d.get("id",""))') \
        || die "GET /user returned something that is not JSON"
    unset resp
    [ "${parsed%% *}" = "$GITHUB_USER" ] || die "the PAT belongs to ${parsed%% *:-nobody}, not $GITHUB_USER"
    AUTHOR_ID=${parsed#* }
    [[ $AUTHOR_ID =~ ^[0-9]{1,12}$ ]] || die "GET /user gave no numeric id"
    install -d -m 700 "$(dirname "$ID_CACHE")"
    printf '%s\n' "$AUTHOR_ID" > "$ID_CACHE"; chmod 600 "$ID_CACHE"
    say "github id     looked up for $GITHUB_USER and cached in $ID_CACHE (the id only)"
}
github_id
EMAIL="$AUTHOR_ID+$GITHUB_USER@users.noreply.github.com"

# ── 1. export ────────────────────────────────────────────────────────────────────────
WORK=$(mktemp -d "${TMPDIR:-/tmp}/publish-$REPO.XXXXXX")
cleanup() { [ "$KEEP" = 1 ] || rm -rf -- "$WORK"; }
trap cleanup EXIT
TREE=$WORK/tree
say "source        $SOURCE @ $REF ($(git -C "$SOURCE" rev-parse --short "$SRC_COMMIT"), $SRC_DATE)"
case "$REPO" in
    tectum)
        [ -x "$SOURCE/scripts/public-export.sh" ] || [ -f "$SOURCE/scripts/public-export.sh" ] \
            || die "$SOURCE has no scripts/public-export.sh"
        targs=(--ref "$SRC_COMMIT")
        [ -n "$TERMS_FILE" ] && targs+=(--terms "$TERMS_FILE")
        if ! bash "$SOURCE/scripts/public-export.sh" "${targs[@]}" "$TREE" > "$WORK/export.log" 2>&1; then
            sed 's/^/  export: /' "$WORK/export.log" >&2
            fail "scripts/public-export.sh refused the tree"
        fi
        ;;
    tectum-loom)
        mkdir -p "$TREE"
        git -C "$SOURCE" archive --format=tar "$SRC_COMMIT" -- . ':(exclude).reports' ':(exclude).reports/**' \
            | tar -x -C "$TREE"
        ;;
esac
EXPORTED=$(find "$TREE" -type f | wc -l)
# CI and the image workflow ship with the code: every file under .github/workflows/ at the
# ref must be in the exported tree (an export rule that drops one fails here, not on GitHub).
while IFS= read -r wf; do
    [ -f "$TREE/$wf" ] || fail "the export left out $wf (.github/workflows/ must ship)"
done < <(git -C "$SOURCE" ls-tree -r --name-only "$SRC_COMMIT" -- .github/workflows)

# ── 2. one commit, isolated from every local git setting ─────────────────────────────
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
G=(git -C "$TREE" -c core.hooksPath=/dev/null -c commit.gpgsign=false -c core.autocrlf=false
   -c user.name="$GITHUB_USER" -c user.email="$EMAIL")
git init -q -b main --template= "$TREE"
"${G[@]}" add -A -f
export GIT_AUTHOR_NAME=$GITHUB_USER GIT_AUTHOR_EMAIL=$EMAIL GIT_AUTHOR_DATE=$SRC_DATE
export GIT_COMMITTER_NAME=$GITHUB_USER GIT_COMMITTER_EMAIL=$EMAIL GIT_COMMITTER_DATE=$SRC_DATE
PARENT=""
if [ "$UPDATE" = 1 ]; then
    GIT_SSH_COMMAND=$SSH_CMD "${G[@]}" fetch -q "$REMOTE" refs/heads/main \
        || fail "could not fetch main from $REMOTE (for a first release, leave out --update)"
    PARENT=$("${G[@]}" rev-parse FETCH_HEAD)
fi
NEWTREE=$("${G[@]}" write-tree)
if [ -n "$PARENT" ]; then
    [ "$("${G[@]}" rev-parse "$PARENT^{tree}")" != "$NEWTREE" ] || fail "nothing to release: the public main already has this tree"
    COMMIT=$(printf '%s\n' "$MESSAGE" | "${G[@]}" commit-tree "$NEWTREE" -p "$PARENT")
else
    COMMIT=$(printf '%s\n' "$MESSAGE" | "${G[@]}" commit-tree "$NEWTREE")
fi
"${G[@]}" update-ref refs/heads/main "$COMMIT"
COMMITTED=$("${G[@]}" ls-tree -r --name-only "$COMMIT" | wc -l)
[ "$COMMITTED" = "$EXPORTED" ] || fail "the commit has $COMMITTED files but the export has $EXPORTED"

# ── 3. scans on the commit ───────────────────────────────────────────────────────────
bad=0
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
hit() { printf '  %s\n' "$(redact "$*")" >&2; bad=1; }
say "scan          gitleaks, site terms (${#TERMS[@]}, reported by number), private addresses, forbidden paths"

# 3a. gitleaks, on exactly the new commit (with --update, only what it adds)
range=$COMMIT; [ -n "$PARENT" ] && range="$PARENT..$COMMIT"
if ! gitleaks git "$TREE" --log-opts="$range" --redact --no-banner --log-level error \
        --report-path "$WORK/gitleaks.json" >/dev/null 2>&1; then
    n=$(python3 -I -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$WORK/gitleaks.json" 2>/dev/null || echo "?")
    hit "gitleaks: $n finding(s); rerun with --keep and: gitleaks git <dir> --redact"
fi

# 3b. site terms: contents, names, and the commit's own metadata
i=0
for t in "${TERMS[@]}"; do
    i=$((i + 1))
    while IFS= read -r f; do hit "$f: site term #$i"; done \
        < <("${G[@]}" grep -I -i -F -l -e "$t" "$COMMIT" -- 2>/dev/null | sed "s/^$COMMIT://" || true)
    while IFS= read -r f; do hit "$f: site term #$i in the file name"; done \
        < <("${G[@]}" ls-tree -r --name-only "$COMMIT" | grep -i -F -e "$t" || true)
    "${G[@]}" log -1 --format='%an%n%ae%n%cn%n%ce%n%B' "$COMMIT" | grep -qiF -e "$t" \
        && hit "commit metadata: site term #$i"
done

# 3c. private IPv4 addresses, except listed test vectors inside tests/
ALLOWED=()
if "${G[@]}" cat-file -e "$COMMIT:tests/public-export-allowed-addresses.txt" 2>/dev/null; then
    while IFS= read -r a; do a=${a%%#*}; a=${a//[[:space:]]/}; [ -n "$a" ] && ALLOWED+=("$a"); done \
        < <("${G[@]}" show "$COMMIT:tests/public-export-allowed-addresses.txt")
fi
PRIVATE='(^|[^0-9.])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3})([^0-9]|$)'
while IFS= read -r line; do
    file=${line#"$COMMIT":}; file=${file%%:*}
    while IFS= read -r addr; do
        ok=0
        # Same fixture rule as scripts/public-export.sh: tests/ and testing.py modules.
        case "/$file" in */tests/*|*/testing.py) for a in "${ALLOWED[@]}"; do [ "$a" = "$addr" ] && ok=1; done ;; esac
        [ $ok = 1 ] || hit "$file: private address $addr"
    done < <(printf '%s\n' "$line" | grep -oE "$PRIVATE" | grep -oE '[0-9]+(\.[0-9]+){3}')
done < <("${G[@]}" grep -I -n -E -e "$PRIVATE" "$COMMIT" -- 2>/dev/null || true)

# 3d. paths that must never ship, whatever the export rules say
while IFS= read -r f; do
    case "$f" in
        .reports/*|.env|.env.*.sops|.env.sops|.site-terms|loom.yaml|config/tectum.yaml|*.pem|*.key|id_rsa*|id_ed25519*|AUDIT-*.md|kuma_tokens.json)
            hit "$f: this path must never be published" ;;
        .env.*) [ "$f" = .env.example ] || hit "$f: this path must never be published" ;;
    esac
done < <("${G[@]}" ls-tree -r --name-only "$COMMIT")

[ $bad = 0 ] || fail "the release commit did not pass its scans (nothing was pushed)"

# ── 4. dry run ends here ─────────────────────────────────────────────────────────────
say "files         $COMMITTED"
say "commit        $COMMIT"
say "author        $GITHUB_USER <$EMAIL>, $SRC_DATE"
say "message       $MESSAGE"
[ -n "$PARENT" ] && say "parent        $PARENT (public main)"
say "remote        $REMOTE"
[ "$KEEP" = 1 ] && say "kept          $TREE"
if [ "$MODE" = dry-run ]; then
    say "DRY RUN: scanned and ready; nothing was pushed. Publish with --push --key DEPLOY_KEY"
    exit 0
fi

# ── 5. push: never forced; the first one needs an empty remote ───────────────────────
current=$(GIT_SSH_COMMAND=$SSH_CMD git ls-remote "$REMOTE" refs/heads/main | awk '{print $1}') \
    || fail "cannot reach $REMOTE with $KEY"
if [ -z "$PARENT" ] && [ -n "$current" ]; then
    fail "$REMOTE already has a main branch: a later release needs --update (see docs/maintainers/PUBLISHING.md)"
fi
if [ -n "$PARENT" ] && [ "$current" != "$PARENT" ]; then
    fail "the public main moved while this ran ($PARENT -> $current); run again"
fi
GIT_SSH_COMMAND=$SSH_CMD "${G[@]}" push -q "$REMOTE" "$COMMIT:refs/heads/main" || fail "push to $REMOTE failed"
after=$(GIT_SSH_COMMAND=$SSH_CMD git ls-remote "$REMOTE" refs/heads/main | awk '{print $1}')
[ "$after" = "$COMMIT" ] || fail "pushed, but $REMOTE main is $after, not $COMMIT"
say "PUSHED: $REMOTE main = $COMMIT"
