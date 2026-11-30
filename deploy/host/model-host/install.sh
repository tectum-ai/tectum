#!/usr/bin/env bash
# Install or update the model-host health pieces (deploy/host/model-host/README.md).
# Idempotent: a file is written only when its content changes, and a service is
# restarted only when something it uses changed. Run as root:
#
#   sudo deploy/host/model-host/install.sh [--check] [--env FILE] [--with-arp-fix]
#                                      [--no-comfyui-switch] [--no-ollama-restart]
#
#   --check              say what would change; change nothing
#   --env FILE           site settings (default /etc/tectum/model-host.env; created from
#                        model-host.env.example on the first run, then the script stops)
#   --with-arp-fix       also install and apply the ARP sysctls for two interfaces on one
#                        network (README: "Two interfaces on one network"). Off by default:
#                        it changes how this host answers ARP, so the owner decides.
#   --no-comfyui-switch  write the ComfyUI system unit, but leave the running one alone
#   --no-ollama-restart  write the Ollama drop-in, but do not restart Ollama
#
# Never touched: network interfaces, routes, NetworkManager's configuration, the
# bootloader, other services. Ollama is restarted only while no model is loaded, and
# ComfyUI is moved to its system unit only while its queue is empty and the arbiter
# holds no lease; otherwise the step is reported as pending and the next run does it.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ENV_FILE=/etc/tectum/model-host.env
LIB=/usr/local/lib/tectum-model-host
# Names before the folder was renamed to deploy/host/model-host. A host installed then
# keeps working: its settings file is copied to the new name on the next run, and the
# old program directory is reported once the units no longer use it.
OLD_ENV_FILE=/etc/tectum/ai-box.env
OLD_LIB=/usr/local/lib/tectum-aibox
CHECK=0 ARP_FIX=0 COMFY_SWITCH=1 OLLAMA_RESTART=1
PENDING=()

while [ $# -gt 0 ]; do
    case "$1" in
        --check) CHECK=1 ;;
        --env) ENV_FILE=${2:?--env needs a file}; shift ;;
        --with-arp-fix) ARP_FIX=1 ;;
        --no-comfyui-switch) COMFY_SWITCH=0 ;;
        --no-ollama-restart) OLLAMA_RESTART=0 ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die() { printf 'install: %s\n' "$*" >&2; exit 1; }
run() { if [ "$CHECK" = 1 ]; then say "  would run: $*"; else "$@"; fi; }

[ "$(id -u)" = 0 ] || die "run as root (sudo $0)"

# put SRC DEST MODE: install only when different. Prints "changed" on stdout when it
# wrote (callers capture that; it runs in a subshell), and what it did on stderr.
put() {
    local src=$1 dest=$2 mode=${3:-0644}
    if [ -f "$dest" ] && cmp -s "$src" "$dest"; then return 0; fi
    if [ "$CHECK" = 1 ]; then say "  would write $dest" >&2; else
        install -D -m "$mode" "$src" "$dest"; say "  wrote $dest" >&2; fi
    echo changed
}
put_text() {  # put_text DEST MODE <<< text
    local tmp; tmp=$(mktemp); cat > "$tmp"; put "$tmp" "$1" "${2:-0644}"; rm -f "$tmp"
}

# ── settings ──────────────────────────────────────────────────────────────────────
step "settings: $ENV_FILE"
if [ ! -f "$ENV_FILE" ] && [ "$ENV_FILE" = /etc/tectum/model-host.env ] && [ -f "$OLD_ENV_FILE" ]; then
    if [ "$CHECK" = 1 ]; then
        say "  would copy $OLD_ENV_FILE to $ENV_FILE (the old name; it is left in place)"
        ENV_FILE=$OLD_ENV_FILE
    else
        cp -p "$OLD_ENV_FILE" "$ENV_FILE"
        say "  copied $OLD_ENV_FILE to $ENV_FILE (the old name); edit $ENV_FILE from now on"
    fi
fi
if [ ! -f "$ENV_FILE" ]; then
    [ "$CHECK" = 1 ] && die "$ENV_FILE does not exist (a real run creates it from the example)"
    install -D -m 0644 "$HERE/model-host.env.example" "$ENV_FILE"
    die "created $ENV_FILE from the example: fill in the empty values, then run this again"
fi
set -a; . "$ENV_FILE"; set +a
missing=()
for v in NETWATCH_IFACE NETWATCH_GATEWAY COMFYUI_USER COMFYUI_DIR COMFYUI_EXEC COMFYUI_URL OLLAMA_URL; do
    [ -n "${!v:-}" ] || missing+=("$v")
done
[ ${#missing[@]} -eq 0 ] || die "set ${missing[*]} in $ENV_FILE"
id "$COMFYUI_USER" >/dev/null 2>&1 || die "COMFYUI_USER=$COMFYUI_USER is not an account here"
[ -d "$COMFYUI_DIR" ] || die "COMFYUI_DIR=$COMFYUI_DIR is not a directory"
[ -d "/sys/class/net/$NETWATCH_IFACE" ] || die "NETWATCH_IFACE=$NETWATCH_IFACE is not an interface here"
say "  ok"

# ── programs ──────────────────────────────────────────────────────────────────────
step "programs in $LIB"
lib_changed=""
for f in netwatch.py hostagent.py hostctl.py hostlib.py; do
    [ -n "$(put "$HERE/lib/$f" "$LIB/$f" 0644)" ] && lib_changed=1
done
readme_changed=$(put "$HERE/README.md" "$LIB/README.md" 0644)

# ── accounts ──────────────────────────────────────────────────────────────────────
step "group tectum-hostctl, user tectum-agent"
if ! getent group tectum-hostctl >/dev/null; then run groupadd --system tectum-hostctl; fi
if ! id tectum-agent >/dev/null 2>&1; then
    run useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin --comment "Tectum host agent (read-only)" tectum-agent
fi
say "  gid: $(getent group tectum-hostctl | cut -d: -f3 || echo '(not yet)')"

# ── earlyoom ──────────────────────────────────────────────────────────────────────
step "earlyoom"
if ! command -v earlyoom >/dev/null; then
    run apt-get install -y --no-install-recommends earlyoom
fi
earlyoom_changed=$(put_text /etc/default/earlyoom <<EOF
# Written by deploy/host/model-host/install.sh from $ENV_FILE. Edit there, not here.
# -m/-s: act when BOTH free RAM and free swap are below these percentages (TERM,KILL).
# --prefer: model processes go first. --avoid: never these (unless nothing else is left).
EARLYOOM_ARGS="-m ${EARLYOOM_MEM:-6,3} -s ${EARLYOOM_SWAP:-10,5} -r 3600 --prefer '${EARLYOOM_PREFER}' --avoid '${EARLYOOM_AVOID}'"
EOF
)
run systemctl enable --quiet earlyoom.service
if [ -n "$earlyoom_changed" ] || ! systemctl is-active --quiet earlyoom.service; then
    run systemctl restart earlyoom.service
fi

# ── Ollama ────────────────────────────────────────────────────────────────────────
step "ollama drop-in"
# zz-: drop-ins apply in name order and a later Environment= wins, so this sorts after
# an owner's override.conf.
# Ollama starts one llama-server per loaded model and hands it its own environment, so
# LLAMA_ARG_* set here reach every llama-server. Two of its host-RAM costs grow with use:
#   context checkpoints (models with a sliding window): a fixed size per model, at most
#     LLAMA_ARG_CTX_CHECKPOINTS of them per slot (llama-server's own default is 32);
#   the prompt cache: up to LLAMA_ARG_CACHE_RAM MiB (its default is 8192).
# MemoryHigh empty means infinity: past MemoryHigh the kernel throttles instead of
# killing, and a model server with nothing left to reclaim then hangs. MemoryMax ends
# an overrun with an OOM kill of the llama-server; OOMPolicy=continue keeps Ollama up.
ollama_changed=$(put_text /etc/systemd/system/ollama.service.d/zz-tectum-limits.conf <<EOF
# Written by deploy/host/model-host/install.sh from $ENV_FILE. Edit there, not here.
[Service]
Environment=OLLAMA_KEEP_ALIVE=${OLLAMA_KEEP_ALIVE:-2m}
Environment=OLLAMA_MAX_LOADED_MODELS=${OLLAMA_MAX_LOADED_MODELS:-1}
Environment=OLLAMA_NUM_PARALLEL=${OLLAMA_NUM_PARALLEL:-1}
Environment=LLAMA_ARG_CTX_CHECKPOINTS=${OLLAMA_CTX_CHECKPOINTS:-4}
Environment=LLAMA_ARG_CACHE_RAM=${OLLAMA_CACHE_RAM_MIB:-1024}
MemoryHigh=${OLLAMA_MEMORY_HIGH:-infinity}
MemoryMax=${OLLAMA_MEMORY_MAX:-10G}
MemorySwapMax=${OLLAMA_SWAP_MAX:-1G}
OOMPolicy=continue
OOMScoreAdjust=300
EOF
)

# ── ComfyUI ───────────────────────────────────────────────────────────────────────
step "comfyui.service (system unit)"
comfy_home=$(getent passwd "$COMFYUI_USER" | cut -d: -f6)
comfy_changed=$(put_text /etc/systemd/system/comfyui.service <<EOF
# Written by deploy/host/model-host/install.sh from $ENV_FILE. Edit there, not here.
[Unit]
Description=ComfyUI (image generation)
After=network-online.target remote-fs.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
User=$COMFYUI_USER
WorkingDirectory=$COMFYUI_DIR
Environment=HOME=$comfy_home
$( [ -n "${COMFYUI_CUDA_VISIBLE_DEVICES:-}" ] && echo "Environment=CUDA_VISIBLE_DEVICES=$COMFYUI_CUDA_VISIBLE_DEVICES" )
ExecStart=$COMFYUI_EXEC
Restart=on-failure
RestartSec=10
TimeoutStartSec=90
TimeoutStopSec=30
MemoryHigh=${COMFYUI_MEMORY_HIGH:-20G}
MemoryMax=${COMFYUI_MEMORY_MAX:-22G}
MemorySwapMax=${COMFYUI_SWAP_MAX:-2G}
OOMScoreAdjust=500
SyslogIdentifier=comfyui

[Install]
WantedBy=multi-user.target
EOF
)

# ── tectum units ──────────────────────────────────────────────────────────────────
step "tectum units"
units_changed=""
for u in tectum-netwatch.service tectum-netwatch.timer tectum-hostagent.service \
         tectum-hostctl.socket tectum-hostctl.service; do
    [ -n "$(put "$HERE/units/$u" "/etc/systemd/system/$u" 0644)" ] && units_changed=1
done

# ── ARP behaviour (opt-in) ────────────────────────────────────────────────────────
arp_file=/etc/sysctl.d/90-tectum-arp.conf
if [ "$ARP_FIX" = 1 ]; then
    step "ARP fix (asked for with --with-arp-fix)"
    if [ -n "$(put "$HERE/sysctl/90-tectum-arp.conf" "$arp_file" 0644)" ]; then
        run sysctl -p "$arp_file"
    fi
elif [ ! -f "$arp_file" ]; then
    PENDING+=("ARP fix not installed (opt-in: --with-arp-fix; README, 'Two interfaces on one network')")
fi

if [ -n "$ollama_changed$comfy_changed$units_changed" ]; then run systemctl daemon-reload; fi
: "${readme_changed:=}"

# ── start what is ours ────────────────────────────────────────────────────────────
step "tectum services"
run systemctl enable --quiet --now tectum-netwatch.timer tectum-hostctl.socket tectum-hostagent.service
if [ -n "$lib_changed$units_changed" ]; then
    run systemctl restart tectum-hostagent.service
    systemctl is-active --quiet tectum-hostctl.service && run systemctl restart tectum-hostctl.service
fi

# ── Ollama restart: only when idle ────────────────────────────────────────────────
loaded_models() {
    curl -fsS -m 5 "$OLLAMA_URL/api/ps" 2>/dev/null \
        | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("models") or []))' 2>/dev/null || echo "?"
}
step "ollama restart"
running_keep=$(tr '\0' '\n' < "/proc/$(systemctl show -p MainPID --value ollama.service)/environ" 2>/dev/null \
               | sed -n 's/^OLLAMA_KEEP_ALIVE=//p' || true)
if [ -n "$ollama_changed" ] || [ "$running_keep" != "${OLLAMA_KEEP_ALIVE:-2m}" ]; then
    n=$(loaded_models)
    if [ "$OLLAMA_RESTART" = 0 ]; then
        PENDING+=("ollama restart (--no-ollama-restart): its new limits apply at its next restart")
    elif [ "$n" = 0 ]; then
        run systemctl restart ollama.service
    else
        PENDING+=("ollama restart: $n model(s) loaded now; not unloaded. Run this again when idle")
    fi
else
    say "  running with the current settings"
fi

# ── ComfyUI: from the per-user unit to the system unit, only when idle ───────────
step "comfyui switch"
user_unit=${COMFYUI_USER_UNIT:-comfyui.service}
as_user() { systemctl --user -M "$COMFYUI_USER@" "$@"; }
user_active=0; as_user is-active --quiet "$user_unit" 2>/dev/null && user_active=1
comfy_idle() {
    local q leases
    q=$(curl -fsS -m 5 "$COMFYUI_URL/queue" 2>/dev/null | python3 -c \
        'import json,sys; d=json.load(sys.stdin); print(len(d["queue_running"])+len(d["queue_pending"]))' 2>/dev/null || echo 0)
    [ "$q" = 0 ] || { say "  ComfyUI has $q job(s) running or waiting"; return 1; }
    if [ -n "${ARBITER_URL:-}" ]; then
        leases=$(curl -fsS -m 5 "$ARBITER_URL/health" 2>/dev/null | python3 -c \
            'import json,sys; d=json.load(sys.stdin); print(d.get("leases",0)+d.get("waiting",0))' 2>/dev/null || echo "?")
        [ "$leases" != "?" ] || { say "  the arbiter does not answer at $ARBITER_URL: cannot tell whether a lease is held"; return 1; }
        [ "$leases" = 0 ] || { say "  the arbiter holds or queues $leases lease(s)"; return 1; }
    fi
}
wait_healthy() {  # up to 120 s for GET /system_stats
    local i
    for i in $(seq 1 60); do
        curl -fsS -m 3 -o /dev/null "$COMFYUI_URL/system_stats" 2>/dev/null && return 0
        systemctl is-failed --quiet comfyui.service && return 1
        sleep 2
    done
    return 1
}
if [ "$COMFY_SWITCH" = 0 ]; then
    say "  skipped (--no-comfyui-switch)"
elif systemctl is-active --quiet comfyui.service && [ "$user_active" = 0 ]; then
    if [ -n "$comfy_changed" ]; then
        if comfy_idle; then run systemctl restart comfyui.service; else PENDING+=("comfyui restart for its new unit (busy now)"); fi
    else say "  already the system unit"; fi
elif comfy_idle; then
    if [ "$user_active" = 1 ]; then run as_user disable --now "$user_unit"; fi
    run systemctl enable --quiet --now comfyui.service
    if [ "$CHECK" = 0 ]; then
        if wait_healthy; then say "  comfyui.service answers $COMFYUI_URL/system_stats"
        else
            say "  comfyui.service did not come up healthy; its journal:"
            journalctl -u comfyui.service -n 30 --no-pager -q | sed 's/^/    /'
            if [ "$user_active" = 1 ]; then
                say "  rolling back to the per-user unit"
                systemctl disable --now comfyui.service || true
                as_user enable --now "$user_unit" || true
            fi
            die "ComfyUI switch failed and was rolled back"
        fi
    fi
else
    PENDING+=("comfyui switch to the system unit (busy now): run this again when idle")
fi

# ── the old names (before deploy/host/model-host) ─────────────────────────────────
# Reported, never removed: the owner deletes them once the new ones are in use.
if [ -d "$OLD_LIB" ]; then
    if grep -rqsF "$OLD_LIB" /etc/systemd/system; then
        PENDING+=("$OLD_LIB is still named by a unit in /etc/systemd/system; run this again")
    else
        PENDING+=("$OLD_LIB is no longer used (old name): remove it with  sudo rm -r $OLD_LIB")
    fi
fi
if [ -f "$OLD_ENV_FILE" ] && [ "$ENV_FILE" != "$OLD_ENV_FILE" ]; then
    PENDING+=("$OLD_ENV_FILE is no longer read (old name): settings are in $ENV_FILE; remove the old file when done")
fi

# ── summary ───────────────────────────────────────────────────────────────────────
step "summary"
say "  host control group gid: $(getent group tectum-hostctl | cut -d: -f3 || echo '?') (TECTUM_HOSTCTL_GID for compose.hostctl.yaml)"
say "  watchdog: repairs=${NETWATCH_ACTIONS:-dry-run} reboot=${NETWATCH_REBOOT:-off}"
if [ ${#PENDING[@]} -gt 0 ]; then
    say "  pending:"; for p in "${PENDING[@]}"; do say "   - $p"; done
fi
[ "$CHECK" = 1 ] && say "  (--check: nothing was changed)"
exit 0
