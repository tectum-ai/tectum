#!/usr/bin/env bash
# One-time setup of vault access for agents on this host (README: "Secrets from the
# vault"). The owner runs it, once, and again to rotate a credential:
#
#   sudo deploy/host/model-host/vault-setup.sh
#
# It
#   1. installs jq and curl if missing, and the Bitwarden CLI (bw) if missing: from npm
#      when npm is there, else the official Linux build (BW_VERSION=x.y.z pins a release
#      and checks its published SHA-256);
#   2. asks for the server URL and organization (shown), then the API key's client_id,
#      client_secret and the master password (hidden; Enter keeps the current value on
#      a re-run). Nothing typed is echoed, logged, or passed to a command as an argument;
#   3. writes them to /etc/tectum/vault.env, owner root, mode 0600;
#   4. installs tectum-secret to /usr/local/bin (an earlier copy is kept once as
#      tectum-secret.orig), points bw at the server;
#   5. proves it: logs in with the API key, unlocks, syncs and lists item NAMES only.
set -euo pipefail
umask 077

HERE=$(cd "$(dirname "$0")" && pwd)
TEST=${VAULT_SETUP_TEST:-}                   # tests only: no root, no packages, no chown
ENV_FILE=${VAULT_SETUP_ENV:-/etc/tectum/vault.env}
TOOL_DEST=${VAULT_SETUP_TOOL_DEST:-/usr/local/bin/tectum-secret}
APPDATA=${VAULT_SETUP_APPDATA:-/var/lib/tectum-secret/bw}

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die() { printf 'vault-setup: %s\n' "$*" >&2; exit 1; }

case "${1:-}" in -h|--help) sed -n '2,18p' "$0"; exit 0 ;; '') ;; *) die "no options; see --help" ;; esac
[ -n "$TEST" ] || [ "$(id -u)" = 0 ] || die "run as root (sudo $0)"

# a terminal left with echo off would be a nasty surprise
restore_tty() { [ -t 0 ] && stty echo 2>/dev/null || true; }
trap restore_tty EXIT INT TERM

# ── packages ──────────────────────────────────────────────────────────────────────────
step "tools"
need=()
for t in jq curl; do command -v "$t" >/dev/null || need+=("$t"); done
if ! command -v bw >/dev/null && ! command -v npm >/dev/null; then
    command -v unzip >/dev/null || need+=(unzip)
fi
if [ ${#need[@]} -gt 0 ]; then
    [ -z "$TEST" ] || die "missing in test: ${need[*]}"
    command -v apt-get >/dev/null || die "install ${need[*]}, then run this again"
    say "  installing ${need[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${need[@]}" >/dev/null
fi

install_bw() {
    if command -v npm >/dev/null; then
        say "  installing bw from npm"
        npm install -g --silent "@bitwarden/cli${BW_VERSION:+@$BW_VERSION}" >/dev/null
        return
    fi
    local d; d=$(mktemp -d)
    if [ -n "${BW_VERSION:-}" ]; then
        local base="https://github.com/bitwarden/clients/releases/download/cli-v$BW_VERSION"
        say "  downloading bw $BW_VERSION"
        curl -fsSL --max-time 120 -o "$d/bw.zip" "$base/bw-linux-$BW_VERSION.zip"
        curl -fsSL --max-time 30 -o "$d/sum.txt" "$base/bw-linux-sha256-$BW_VERSION.txt"
        local want; want=$(tr -d ' \r\n' < "$d/sum.txt" | tr 'A-F' 'a-f' | grep -oE '[0-9a-f]{64}' | head -n1)
        [ -n "$want" ] && [ "$(sha256sum "$d/bw.zip" | cut -d' ' -f1)" = "$want" ] \
            || { rm -rf "$d"; die "bw download does not match its published SHA-256"; }
    else
        say "  downloading the current bw (set BW_VERSION=x.y.z to pin and verify a release)"
        curl -fsSL --max-time 120 -o "$d/bw.zip" "https://vault.bitwarden.com/download/?app=cli&platform=linux"
    fi
    unzip -q -o "$d/bw.zip" -d "$d"
    install -m 0755 "$d/bw" /usr/local/bin/bw
    rm -rf "$d"
}
if command -v bw >/dev/null; then
    say "  bw $(bw --version 2>/dev/null || echo '?') is installed"
else
    [ -z "$TEST" ] || die "no bw in test"
    install_bw
    command -v bw >/dev/null || die "bw did not install"
    say "  bw $(bw --version) installed"
fi
say "  ok"

# ── answers ───────────────────────────────────────────────────────────────────────────
# current values, read literally (never sourced)
declare -A cur=()
if [ -r "$ENV_FILE" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ''|'#'*) continue ;; esac
        cur[${line%%=*}]=${line#*=}
    done < "$ENV_FILE"
fi

ask() {  # ask VAR "prompt": shown input, Enter keeps the current value
    local var=$1 prompt=$2 def=${cur[$1]:-} v
    if [ -n "$def" ]; then printf '%s [%s]: ' "$prompt" "$def"; else printf '%s: ' "$prompt"; fi
    IFS= read -r v || true
    printf -v "$var" '%s' "${v:-$def}"
}
ask_hidden() {  # ask_hidden VAR "prompt": never echoed; Enter keeps the current value
    local var=$1 prompt=$2 has=${cur[$1]:+ (Enter keeps the current one)} v
    printf '%s%s: ' "$prompt" "$has"
    IFS= read -rs v || true
    printf '\n'
    printf -v "$var" '%s' "${v:-${cur[$1]:-}}"
    unset v
}

step "answers (secrets are not shown as you type)"
ask BW_SERVER_URL "vault server URL (https://...)"
BW_SERVER_URL=${BW_SERVER_URL%/}
case "$BW_SERVER_URL" in https://?*) ;; *) die "the server URL must start with https://" ;; esac
ask VAULT_ORG "organization to read from (empty: every item this account sees)"
ask_hidden BW_CLIENTID "API key client_id"
ask_hidden BW_CLIENTSECRET "API key client_secret"
ask_hidden BW_PASSWORD "master password"
for v in BW_CLIENTID BW_CLIENTSECRET BW_PASSWORD; do [ -n "${!v}" ] || die "$v is empty"; done
case "$BW_CLIENTID" in user.*) ;; *) die "the client_id must be a personal API key (it starts with \"user.\"), not an organization key" ;; esac
VAULT_SESSION_TTL=${cur[VAULT_SESSION_TTL]:-300}

# ── files ─────────────────────────────────────────────────────────────────────────────
step "files"
install -d -m 700 "$(dirname "$ENV_FILE")" 2>/dev/null || install -d "$(dirname "$ENV_FILE")"
install -d -m 700 "$APPDATA"
tmp=$(mktemp "$(dirname "$ENV_FILE")/.vault.env.XXXXXX")
{   # printf is a shell builtin: the values never appear in a process list
    printf '# Written by vault-setup.sh. Root only (0600). Read by tectum-secret.\n'
    printf 'BW_SERVER_URL=%s\n' "$BW_SERVER_URL"
    printf 'VAULT_ORG=%s\n' "$VAULT_ORG"
    printf 'VAULT_SESSION_TTL=%s\n' "$VAULT_SESSION_TTL"
    printf 'BITWARDENCLI_APPDATA_DIR=%s\n' "$APPDATA"
    printf 'BW_CLIENTID=%s\n' "$BW_CLIENTID"
    printf 'BW_CLIENTSECRET=%s\n' "$BW_CLIENTSECRET"
    printf 'BW_PASSWORD=%s\n' "$BW_PASSWORD"
} > "$tmp"
chmod 600 "$tmp"
[ -n "$TEST" ] || chown root:root "$tmp"
mv -f "$tmp" "$ENV_FILE"
unset BW_CLIENTID BW_CLIENTSECRET BW_PASSWORD
say "  wrote $ENV_FILE (0600)"

if [ -f "$TOOL_DEST" ] && ! cmp -s "$HERE/bin/tectum-secret" "$TOOL_DEST"; then
    [ -e "$TOOL_DEST.orig" ] || cp -p "$TOOL_DEST" "$TOOL_DEST.orig"
fi
install -m 0755 "$HERE/bin/tectum-secret" "$TOOL_DEST"
say "  installed $TOOL_DEST"

# ── point bw at the server, start from a clean login ─────────────────────────────────
step "server"
export BITWARDENCLI_APPDATA_DIR=$APPDATA BW_NOINTERACTION=true BW_NO_COLOR=true
# whatever it was logged in as before, log out: the proof below must use the new key
timeout 60 bw logout >/dev/null 2>&1 || true
timeout 60 bw config server "$BW_SERVER_URL" >/dev/null
say "  bw points at $BW_SERVER_URL"

# ── proof ─────────────────────────────────────────────────────────────────────────────
step "proof: log in, unlock, sync, list item names"
export TECTUM_VAULT_ENV=$ENV_FILE
"$TOOL_DEST" lock 2>/dev/null || true
names=$("$TOOL_DEST" list) || die "the check failed (message above); fix and run this again"
count=$(printf '%s' "$names" | grep -c . || true)
say "  $count item(s) visible:"
printf '%s\n' "$names" | sed 's/^/    /'
say ""
say "done. Try: sudo tectum-secret list"
