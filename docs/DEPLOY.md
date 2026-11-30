# Deploying Tectum for everyday use

`docs/INSTALL.md` takes a fresh host to one answered question. This page is what comes
after: running it as the stack people and agents actually use, reaching it from
elsewhere, and moving over from whatever you ran before. Every step here is optional.

## 1. A production stack

- **Its own checkout and project name.** Use a clean checkout of a release (or `main`) and
  a compose project name of its own, so a development stack on the same host never
  collides with it:

      ./tectum init                                   # fresh secrets for this stack
      docker compose -p tectum --profile "*" up -d    # or name the profiles you want

  Use the same `-p` on every later command. Do not reuse a development `.env`.
- **Config.** `config/tectum.yaml` (models, `gateway.external`, `gateway.access`, client
  profiles). It is picked up without a restart. Secrets never go there: they go in `.env`,
  or for gateway targets in `.env.gateway` through `scripts/set-secret` (`docs/SECRETS.md`).
- **Addresses.** Ports are published on `TECTUM_BIND` (default `127.0.0.1`). Leave it
  there until you have decided how the stack is reached (section 3).
- **Check.** Every module is healthy on `/health`, pulse's Status page lists them all,
  and `make test` passes on that checkout.

## 2. The model host

Tectum never assumes the model host is on, and it is happiest when that host is
predictable. `deploy/host/model-host/` installs optional pieces for it: ComfyUI as a system
unit, memory limits for Ollama, earlyoom, a network watchdog (dry-run until you enable
it), a read-only host agent for pulse's Hosts page, and the host control socket the
arbiter uses. Its README explains each one and how to undo it. Add `arbiter` to the stack
so Tectum waits its turn for the GPUs and says why (`modules/arbiter/README.md`).

If other programs on the model host run on a schedule, give each one a client profile
(`models.clients.<name>` with its model sizes, `exclusive_allowed` and `schedule`) so
pulse and the arbiter show when it is due and `reason` keeps out of its way.

## 3. Reaching it

| From | How | Read |
|---|---|---|
| this host | `127.0.0.1:<port>` with a key | `docs/GATEWAY.md` |
| your LAN, no keys | `./tectum lan open`: every module answers the LAN, calls are logged by caller | `docs/LAN.md` |
| another network, a browser | a TLS reverse proxy in front of `4760` (pulse) or `4710` (gateway) | below |
| claude.ai or another remote MCP client | a tunnel to the edge listener `4711`, behind Cloudflare Access | section 4 |

Behind a reverse proxy, terminate TLS there: the gateway key travels in a header and in
pulse's login form. Log in to pulse with a scoped, read-only gateway key
(`./tectum init --gateway-key <label>`), not the master key.

Clients on the LAN (Claude Code, Open WebUI, scripts) are set up in `docs/LAN.md`,
"Calling a module".

## 4. Public access through Cloudflare Access

The gateway's **edge listener**, `4711`, is the only port a tunnel may point at. It
answers only `/mcp`, and only with a valid Access JWT (`docs/LAN.md`, "The edge"). Every
other port answers `421` to anything that came through Cloudflare. The gateway needs no
key of its own for this: Access is the lock.

If you also use a Cloudflare **MCP server portal** as the single front door for remote
clients, there are two ways to put the gateway behind it.

### Design A: private-network upstream, no public host name

1. **Route.** Zero Trust > Networks > Routes: add a route through your tunnel to the
   host (a private host name, or the host's address as a `/32`). Leave the tunnel's
   existing public host names alone.
2. **Expose the edge on that address.** In `.env`, set `TECTUM_EDGE_BIND` to the host's
   LAN address, then recreate the gateway. This is safe: the edge requires Access for
   everything.
3. **Network policy.** Make sure no Gateway network policy blocks the portal from
   `<private name or address>:4711`.
4. **Server entry.** Zero Trust > Access controls > MCP Portals > MCP servers > Add MCP
   server. Name and Server ID `tectum` (it prefixes every tool name). HTTP URL
   `http://<private name or address>:4711/mcp`. Turn on **Route traffic through
   Cloudflare Gateway**. Attach your Access policy. OAuth: none. Save, connect, and
   wait for **Ready**.
5. **Settings.** Copy the AUD tag of the Access application created for that entry. In
   `tectum.yaml`, set `gateway.access.team_domain` (`<team>.cloudflareaccess.com`),
   `audience` (that AUD) and `allowed_identities` (the identity in the JWT: a person's
   email, or a service token's client ID).
6. **The check that decides A.** Run one `tools/list` through the portal, then read
   `docker compose -p tectum logs gateway`:
   - the call succeeded, and `access assertion refused` is not in the log: a JWT arrives
     over the private path. Keep A;
   - the gateway answered 401 with "a Cloudflare Access assertion is required": no JWT
     arrives this way. Remove the entry and the route, and use B.

   Cloudflare does not document whether a private-network upstream receives the JWT,
   which is why this check exists.
7. **Add it to the portal.** MCP Portals > your portal > Edit > Servers: add `tectum`.

### Design B: its own self-hosted Access application with service auth

1. **Service token.** Zero Trust > Access controls > Service credentials > Service tokens:
   create one (for example `tectum-portal`). Its Client ID is an identifier. Its Client
   Secret is shown once and goes only into the portal's server entry, never into this
   repository, a chat or a command line.
2. **Access application.** Applications > Add > Self-hosted. Domain: a new public host
   name for the gateway. One policy: Action **Service Auth**, Include **Service Token** =
   that token. Copy the application's **AUD tag**.
3. **Tunnel route.** Your tunnel > Public hostnames > Add: the new host name, service HTTP
   `localhost:4711`.
4. **Settings.** In `tectum.yaml`: `gateway.access.team_domain`, `audience` (the AUD from
   step 2), `allowed_identities: [<Client ID from step 1>]`. A service token's JWT carries
   the Client ID as `common_name`, which the gateway matches.
5. **Check from outside your network.**
   - `curl -si https://<new name>/mcp` with no token: Cloudflare refuses it, and the
     gateway never sees it;
   - with `CF-Access-Client-Id` and `CF-Access-Client-Secret` set, an MCP `initialize`
     gets 200, and the gateway's log shows `access:<client id>`;
   - from the LAN, `curl -si http://<host>:4710/mcp -H 'CF-Ray: x'` gets `421`.
6. **Server entry.** MCP Portals > MCP servers > Add: Server ID `tectum`, HTTP URL
   `https://<new name>/mcp`, your Access policy, with the service token's two headers
   as its authentication. Save, connect, and wait for **Ready**.
7. **Add it to the portal.**

### Which one

B uses only documented behaviour. A is better in the end, because there is no public
host name and so no way around the portal by URL, but it depends on step 6. A
reasonable plan is to try A for fifteen minutes and fall back to B. Neither gives the
gateway a key.

Through a portal, tool names become `<server id>_<target>__<tool>`; directly, they are
`<target>__<tool>` (`docs/GATEWAY.md`). Never route `/oauth` or `/.well-known` on the
edge's host name to anything.

## 5. Syslog

To receive syslog from a router or other hosts, set `TECTUM_BIND` to the host's LAN
address (syslog is published there on UDP `TECTUM_SENSE_SYSLOG_PORT`, default 5140). Limit
senders with `sense.allowed_sources`, then point each device's remote syslog target at
that address and port. `sense__sense_recent` shows events within a minute. See
`modules/sense/README.md`.

## 6. Moving over from an existing setup

If Tectum replaces services you already run (another MCP gateway, a dashboard, a syslog
bridge), these rules keep the move boring:

- **One step at a time, old beside new.** Stop nothing old until the new path has served
  its clients for an agreed time. "Stop" means stopped, not removed, so the rollback is a
  start.
- **Write down each step's check and rollback before doing it,** and take the step's
  backup first.
- **Secrets move by name, never by value** in a chat, a commit or a command line:
  `scripts/set-secret` prompts and shows nothing.
- **Parity first.** Add each external target to `gateway.external` one at a time, and
  compare one read-only call against the old path before switching a client.
- **Tool names change.** Saved prompts, projects and agent instructions that name a tool
  must be updated after the switch.
- **Leave the neighbours alone.** List the services on the host that the move must not
  restart or reconfigure, and the quiet windows of anything scheduled, before you start.

## 7. Updating and backing up

    git pull
    ./tectum init                       # safe to re-run: adds only what is missing
    docker compose -p tectum up -d --build

`./tectum init` keeps every setting and secret. On an install from an older version it
moves `.env` into `secrets/` and adds `COMPOSE_PROFILES` and `COMPOSE_FILE`
(`compose.yaml`, plus `compose.gpu.yaml` on a host with an NVIDIA GPU and its container
toolkit) when they are missing, printing each line it added; without them a plain
`up -d` starts only the database. `docs/INSTALL.md` ("Stopping, updating, removing") has
the details.

Everything Tectum stores is in the `db-data` volume (and `arbiter-state`). Back up the
database with:

    docker compose -p tectum exec -T db pg_dump -U tectum -Fc tectum > tectum-$(date +%F).dump

Keep `.env` (or its sealed copy, `docs/SECRETS.md`) beside the dump: the database is of
no use without the secrets that match it.
