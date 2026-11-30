# Model-host health (`deploy/host/model-host`)

A model host shared by image generation, a model server and Tectum can be pushed over:
an idle image service sits on most of a card, a model then loads partly into system RAM,
swap fills, the desktop and the network stack stall, and the host has to be rebooted by
hand. These pieces keep that from happening, and when something does go wrong they say
what and where, on pulse's Hosts page.

| Piece | What it does | Changes the host? |
|---|---|---|
| `comfyui.service` | ComfyUI as a system unit: `MemoryHigh`/`MemoryMax`/`MemorySwapMax`, `Restart=on-failure`, same start command | runs it |
| `ollama.service.d/zz-tectum-limits.conf` | `KEEP_ALIVE`, `MAX_LOADED_MODELS`, `NUM_PARALLEL`, llama-server's context checkpoints and prompt cache (`LLAMA_ARG_CTX_CHECKPOINTS`, `LLAMA_ARG_CACHE_RAM`), `MemoryMax`/`MemorySwapMax` (no `MemoryHigh` by default), `OOMPolicy=continue`, `OOMScoreAdjust=300` | Ollama's limits |
| earlyoom | kills the biggest model process before the whole host stalls; never sshd, ttyd, tmux, systemd, docker, NetworkManager, the desktop | kills a process under memory pressure |
| `tectum-netwatch.timer` | network watchdog, once a minute (below) | **dry-run** until enabled |
| `tectum-hostagent.service` | read-only status on port 4780 for pulse (below) | no |
| `tectum-hostctl.socket` | lets the arbiter container stop/start ComfyUI and read its journal | stops/starts one unit |
| `sysctl/90-tectum-arp.conf` | ARP settings for two interfaces on one network | only with `--with-arp-fix` |

## Install

    sudo deploy/host/model-host/install.sh            # first run: creates /etc/tectum/model-host.env and stops
    sudo vim /etc/tectum/model-host.env               # fill in the empty values
    sudo deploy/host/model-host/install.sh --check    # what would change
    sudo deploy/host/model-host/install.sh            # do it; run again any time, it is idempotent

`/etc/tectum/model-host.env` holds this site's interface names and addresses (it is not in
the repository; `model-host.env.example` lists every setting). A host installed before this
folder was renamed (from `ai-box`) needs nothing done by hand: the next run copies
`/etc/tectum/ai-box.env` to the new name, rewrites the units to the new program
directory, and lists the two old paths under *pending* for you to remove. The script never touches
interfaces, routes, NetworkManager's settings or the bootloader. Two steps wait for a
quiet moment and are reported as *pending* otherwise; the next run does them:

- **Ollama** is restarted for its new limits only while no model is loaded (a restart
  would unload someone's model).
- **ComfyUI** moves from a per-user unit to `comfyui.service` only while its queue is
  empty and the arbiter (`ARBITER_URL` in the env file, optional) holds no lease. If the
  system unit does not answer `GET /system_stats` within two minutes, the script prints
  its journal and goes back to the per-user unit. The per-user unit's files are left in
  place, disabled.

Then, on the Tectum side:

- `.env`: `TECTUM_HOSTCTL_GID=<gid the script printed>` and
  `COMPOSE_FILE=compose.yaml:compose.gpu.yaml:compose.hostctl.yaml` (cards readable by
  the arbiter, control socket mounted). Recreate the arbiter.
- `tectum.yaml`:

      arbiter:
        comfyui:
          url: http://host.docker.internal:8188
          control_socket: /run/tectum-hostctl/hostctl.sock
      pulse:
        hosts:
          - {name: <this host>, url: "http://host.docker.internal:4780", arbiter: true}

## Memory: why earlyoom, and what else

Three layers, from the inside out:

1. **Per-unit caps.** Ollama and ComfyUI each have `MemoryMax` (the kernel kills inside
   that unit only) and `MemorySwapMax` (so neither can fill swap and drag everything else
   down). ComfyUI also has `MemoryHigh` (reclaim pressure: its model files are page
   cache, which reclaim can drop). Their `OOMScoreAdjust` (+300, +500) makes them the
   kernel's first choice too.
2. **earlyoom**, for the whole host, including `system.slice` and the docker containers.
   It acts when free RAM *and* free swap are both low (6 %/10 % by default), sends
   SIGTERM first, prefers `ollama`, `llama-server` and Python model processes, and
   avoids sshd, ttyd, tmux, systemd, dockerd/containerd, NetworkManager, wpa_supplicant,
   dbus and the desktop.
3. **systemd-oomd** stays as the distribution set it: it watches the user sessions only.

### Ollama: a limit that kills, not one that throttles

What Ollama holds in system RAM is mostly anonymous memory that reclaim cannot drop:
model weights when Ollama loads them without mmap (it does under host memory
pressure), and per llama-server two things that grow while a model stays loaded:

- **Context checkpoints**, for models with a sliding-window attention cache. Each one
  copies that cache, a fixed size per model (0.8 GB for a 31B model with a 1024-token
  window), whatever the context length. llama-server keeps up to 32 per slot by default,
  so one long conversation can take 25 GB. `OLLAMA_CTX_CHECKPOINTS` (default 4) caps it.
  With fewer, a prompt that differs from the cached one earlier than the oldest kept
  checkpoint is processed again from the start: slower, never wrong.
- **The prompt cache** of idle conversations, up to 8 GiB by default.
  `OLLAMA_CACHE_RAM_MIB` (default 1024) caps it. A long conversation's entry (several GB)
  then is not kept, and going back to it costs a full prompt pass.

The context length (`num_ctx`) does not change a checkpoint's size: it sizes the
full-attention cache, which is on the GPU. Lowering it saves VRAM, not RAM, and cuts
off longer prompts.

`MemoryHigh` is left at infinity for Ollama. Past `MemoryHigh` the kernel does not kill,
it slows every allocation; with nothing to reclaim and no swap left, a request then
waits for an hour, Ollama answers nothing, and no unit fails. With only `MemoryMax`
the llama-server is OOM-killed instead, the request fails at once, `OOMPolicy=continue`
keeps Ollama running, and the next request loads the model again. The host agent
reports a unit held at its `MemoryHigh` as `throttled:<unit>` (red when its swap or the
host's is used up, or it spends a tenth of its time stalled), and the arbiter lists it
as `<unit>_throttled` under `degraded`. A process killed at `MemoryMax` while its unit stays
up (Ollama's llama-server, with `OOMPolicy=continue`) shows as `oom:<unit>` (amber) until
the unit restarts.

Why not systemd-oomd for `system.slice` as well: oomd kills a whole cgroup chosen by
memory pressure and usage, and cannot be told "never these". Under `system.slice` that
can be `docker.service` with every container in it, or NetworkManager. earlyoom works on
processes and takes a prefer and an avoid list, which is exactly the rule wanted here.

## The network watchdog

`tectum-netwatch.timer` runs one check a minute. It pings the gateway (and, for the
record, the file server) **through the wired interface only** and counts consecutive
failed checks. The ladder, one step per check, each at most once per incident:

| Failed checks | Step |
|---|---|
| 3 | `nmcli device reapply <wired>` |
| 6 | `systemctl restart NetworkManager` |
| 10 | `ip link set <wired> down`, then `up` (resets the link) |
| after that | reboot, only if **all** hold: the failure has lasted 15 min, uptime is over 30 min, the watchdog has not rebooted in the last 2 h, and `NETWATCH_REBOOT=on` |

Only the gateway decides: a file server that does not answer while the gateway does is
reported (`degraded`) and nothing is repaired. Each check writes
`/var/lib/tectum-netwatch/status.json` (what the host agent shows) and logs to the
journal: `journalctl -u tectum-netwatch`.

**Shipped in dry-run.** `NETWATCH_ACTIONS=dry-run` logs `DRY-RUN step reapply: would
run: ...` instead of running repairs, and `NETWATCH_REBOOT=off` never reboots. To turn
them on, after watching the dry-run log through a real outage:

    sudo sed -i 's/^NETWATCH_ACTIONS=.*/NETWATCH_ACTIONS=on/' /etc/tectum/model-host.env
    sudo sed -i 's/^NETWATCH_REBOOT=.*/NETWATCH_REBOOT=on/' /etc/tectum/model-host.env   # last
    sudo systemctl start tectum-netwatch.service; journalctl -u tectum-netwatch -n 5

Try the ladder without touching anything: `sudo python3
/usr/local/lib/tectum-model-host/netwatch.py --dry-run --print` (with the env file loaded),
or the tests (`make test`).

**Careful with two interfaces on one network.** Each repair step can trip the other
interface (next section): the watchdog records, after each live step, which other
interfaces lost their subnet route, so that shows in the log.

## Two interfaces on one network

A host with a wired and a wireless interface on the same subnet, both with DHCP
addresses, by default answers ARP for *either* address on *both* interfaces (Linux's
`arp_ignore=0`). What that looks like:

- NetworkManager's duplicate-address check logs `conflict detected for IP address <the
  wired address> with host <the wireless MAC>`: the host conflicting with itself. When it
  happens on an interface that is already up, NetworkManager can drop that interface's
  routes.
- The wired interface then carries an address but no routes, its connectivity check
  fails, it is marked *limited*, and all traffic (the file server's included) goes over
  wireless. When the wireless drops, everything drops, although the cable is fine.
- Re-applying either interface (`nmcli device reapply`) triggers the same check on the
  other one. Do not do that casually on a live host.

**The fix, in order, for the owner to do:**

1. **Move the well-known address to the wired interface** with a DHCP reservation on the
   router: reserve the address everyone uses for the host's *wired* MAC, and give the
   wireless interface another address (or no reservation). Renew the leases at a quiet
   moment, from the console, not over the network (`nmcli device reapply <wired>`, then
   the wireless one), and update DNS if the name points at an address.
2. **Then the ARP settings** (`install.sh --with-arp-fix`, which writes
   `/etc/sysctl.d/90-tectum-arp.conf` and applies it): `arp_ignore=1` (answer only on the
   interface that holds the address), `arp_announce=2` (use the outgoing interface's own
   address in ARP). This is the standard setting for multi-homed hosts. Apply it from the
   console too: neighbours with a cached wrong MAC can take a few minutes to re-learn.
3. **Then**, if the wireless is only a fallback, lower its priority: a higher route
   metric on the wireless connection (`nmcli connection modify <wifi> ipv4.route-metric
   600`, the default for wireless) keeps the wired default route first.

Also worth doing, independently:

- **Wireless power saving off** on a server: `wifi.powersave = 3` (on) is the desktop
  default and a common cause of a wireless link that goes quiet. In
  `/etc/NetworkManager/conf.d/`: `[connection]` `wifi.powersave = 2`, then reconnect the
  wireless at a quiet moment.
- **Intel I225/I226 (`igc`) link resets** (`igc ... Reset adapter`, repeated `NIC Link
  is Down/Up`): the usual remedy is to turn off PCIe ASPM for the card, either for the
  whole system (`pcie_aspm=off` on the kernel command line) or for that one device
  (`echo 0 > /sys/bus/pci/devices/<addr>/link/l1_aspm`, made persistent with a udev
  rule), plus the newest firmware and cable/switch-port checks. Changing the kernel
  command line is the owner's decision and needs a reboot; nothing here does it.

## Host agent

`GET http://<host>:4780/status`: RAM, swap, load; each physical interface with link,
addresses and whether it carries the default and subnet routes; the watchdog's last
report; each GPU with its processes, their VRAM, the systemd unit they belong to and,
for a model server process, the weights it loaded (`model`, the `sha256-` blob id);
Ollama's loaded models with how much of each is on the CPU (`split`); ComfyUI's unit,
queue and health; key units (state, restarts, memory and swap against their caps,
memory stall time from the unit's `memory.pressure`); and `problems`, each with a
severity (`red`, `amber`) and the unit to look at. `GET /unit?name=<unit>` adds the last
error lines and the journal tail; `GET /journal?unit=<unit>&n=<N>` the journal only.
Only the units in `HOSTAGENT_UNITS` are offered. It runs as the system account
`tectum-agent` (no shell, no home) in the `systemd-journal` group, refuses requests that came through Cloudflare, and has no
endpoint that changes anything.

## Secrets from the vault

Agents on this host read credentials from a Bitwarden-compatible vault (Vaultwarden or
Bitwarden) with `tectum-secret`, so no credential has to be pasted into a chat, a
`.env` in a checkout, or a unit file. The vault account is a dedicated one with a
personal API key, a member of one organization, with view access to the collections
agents may read.

**Setup, once, by the owner** (and again to rotate a credential):

    sudo deploy/host/model-host/vault-setup.sh

It installs `bw` if missing (`BW_VERSION=x.y.z` pins a release and checks its SHA-256),
asks for the server URL and organization, then for the API key's `client_id`,
`client_secret` and the master password with hidden prompts, and writes
`/etc/tectum/vault.env` (root, 0600). Nothing typed is echoed or passed to a command as
an argument; `bw` gets the values through its environment. It installs
`/usr/local/bin/tectum-secret` (keeping an earlier copy once as `tectum-secret.orig`)
and ends by logging in, unlocking, syncing and listing the item **names** it can see.

**Use** (as root, since only root can read the credentials):

    sudo tectum-secret list                              # item names
    TOKEN=$(sudo tectum-secret get GITHUB_TOKEN)         # password field
    sudo tectum-secret get db username                   # password, username, notes, uri, totp, or a custom field
    sudo tectum-secret env agent --out /etc/tectum/svc.env   # an EnvironmentFile, 0600
    sudo tectum-secret lock                              # forget the cached session now

`get` writes only the value to stdout. `env COLLECTION` renders `KEY=value` lines: each
custom field named like a variable, plus the item's password (or a secure note's text)
under the item's name when that name is a variable name; anything else is skipped with
a note on stderr that names the item, never the value. Exit status: 3 when the vault
does not answer within 8 s, 4 for an unknown or ambiguous item or collection, 5 when
login or unlock fails. Items are matched by exact name, within `VAULT_ORG` if set.

A service can render its environment file before it starts:

    [Service]
    RuntimeDirectory=<svc>
    # "+": runs as root even when the service has User=
    ExecStartPre=+/usr/local/bin/tectum-secret env <collection> --out /run/<svc>/env
    EnvironmentFile=/run/<svc>/env

**The session.** The unlocked session key lives only in `/run/tectum-secret/session`
(tmpfs, directory 0700, file 0600, root) for `VAULT_SESSION_TTL` seconds (300 by
default, set in `vault.env`); after that the vault is locked and unlocked again, with a
fresh sync. `bw` keeps its encrypted local copy in `/var/lib/tectum-secret/bw`. Calls
are serialised with a lock, and every `bw` call has a time limit.

**Letting an agent account use it** is the owner's choice. A sudoers drop-in that
allows only reading, for example `/etc/sudoers.d/tectum-secret` (edit with
`visudo -f`):

    <agent-user> ALL=(root) NOPASSWD: /usr/local/bin/tectum-secret get *, /usr/local/bin/tectum-secret list, /usr/local/bin/tectum-secret env *

**Rules for agents:** a value goes into a command substitution, a pipe or a 0600 file,
never into chat, a log, a commit or a command's output that someone reads. Run `list`
to find names; never run `get` on its own in a terminal or tool call whose output is
shown.

## Files

    install.sh                 the installer (idempotent; --check)
    vault-setup.sh             vault access for agents (run once by the owner)
    bin/tectum-secret          local secrets and vault reads (get, list, env)
    model-host.env.example         every setting; copied to /etc/tectum/model-host.env
    lib/netwatch.py            the watchdog (Python standard library only)
    lib/hostagent.py           the host agent
    lib/hostctl.py             the control socket
    lib/hostlib.py             shared read-only helpers
    units/                     tectum-netwatch.{service,timer}, tectum-hostagent.service,
                               tectum-hostctl.{socket,service}
    sysctl/90-tectum-arp.conf  only with --with-arp-fix
    tests/                     run by make test; no network, no root
