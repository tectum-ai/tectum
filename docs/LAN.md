# Open LAN and the edge

The rule: **everything is locked from the outside, and nothing limits the inside.**

* **The LAN listeners.** Every module's own port. With `TECTUM_LAN=open`, anything that
  can reach the port uses it with no key, no registration and no enrolment of any kind.
  That includes the admin actions: token issue, registry changes, config reads, call-log
  writes. A brand-new app sending no headers at all (plain curl, a browser, any MCP
  client) gets exactly the answers a labelled one gets. Nobody is refused, rate-limited
  harder or degraded for being unknown.
* **The edge listener.** The gateway's second port, `4711`. It is the only thing a
  Cloudflare tunnel may point at. Every request on it needs a valid Cloudflare Access
  assertion, in either mode, and it serves `/mcp` only. With Access not configured it
  refuses everything.
* **The tripwire.** Every LAN listener refuses (`421`) any request carrying
  `Cf-Access-Jwt-Assertion`, `Cf-Connecting-Ip` or `CF-Ray`, in either mode. A tunnel
  pointed at an open port by mistake therefore gets nothing, rather than an open door.

The network is the boundary. Anything that can route to the host's LAN address (other
VLANs, a VPN, a guest network, if the router lets them) is "the inside". Decide that at
the router, not here.

`TECTUM_LAN=keyed` (the default for a fresh install) keeps the bearer rules of
`docs/MODULE_CONTRACT.md` section 5 and the gateway's keys. The edge and the tripwire are
the same in both modes.

## Turning it on

    ./tectum lan open --host tectum-host.example   # TECTUM_LAN=open, TECTUM_BIND=0.0.0.0,
                                                    # TECTUM_LAN_HOST=tectum-host.example
    docker compose -p <project> --profile ... up -d # recreate, so the new binding applies
    ./tectum lan status
    ./tectum lan keyed                              # back to keys, on 127.0.0.1

Without `--bind` the module ports are published on every address of the host
(`0.0.0.0`). That is deliberate: a host with two interfaces (wired and wireless on the
same network, say) can lose the address of one of them, and ports bound to that one
address then answer nowhere, although the host is still on the network by the other.
`--bind ADDRESS` pins them to one address when that is what you want. The edge listener
is not affected: it stays on `TECTUM_EDGE_BIND` (loopback by default).

What it sets (in `.env`; none of them is a secret):

| Variable | Meaning | Default |
|---|---|---|
| `TECTUM_LAN` | `open` or `keyed` | `keyed` |
| `TECTUM_BIND` | the address every module port is published on | `127.0.0.1` (keyed); `0.0.0.0` after `lan open` |
| `TECTUM_LAN_HOST` | the name LAN callers use; core's `/registry` builds URLs from it | none |
| `TECTUM_EDGE_BIND` | the address of the edge listener (`4711`) | `127.0.0.1` |

## Ports

| Module | Port | MCP |
|---|---|---|
| core | 4700 | (none; `GET /registry` for discovery) |
| gateway, LAN listener | 4710 | `/mcp`: every module's tools and the external targets, as `<target>__<tool>` |
| gateway, edge listener | 4711 | `/mcp`, Cloudflare Access only; bound to loopback by default |
| reason | 4720 | `/mcp` |
| fetch | 4730 | `/mcp` |
| memory | 4740 | `/mcp` |
| sense | 4750 (and syslog on 5140/udp) | `/mcp` |
| pulse | 4760 | web UI; no login on an open LAN |
| arbiter | 4770 | `/mcp` |

## Finding things

    curl -s http://tectum-host.example:4700/registry

lists every registered module, with:

* `url`: its address inside the compose network;
* `port`, `lan_url` and `lan_mcp_url`: where a LAN caller reaches it (built from
  `TECTUM_LAN_HOST`);
* `mcp`: its MCP path, or null;
* `endpoints`: every route it serves, as `{"method", "path"}`;
* `status`, `health` and `manifest`, as before.

`GET /registry/<name>` gives one module. Each module's own `GET /manifest` and
`GET /health` work too.

## Who called

A caller may send `X-Tectum-Caller: <name>`: letters, digits and `._@:+-`, up to 64
characters. The call log and pulse then show `lan:<name>`. Without it, or with a
malformed one, they show `lan@<source address>`. It is a label, not a credential. It is
never checked against anything, and it changes nothing but the label.

What is logged:

* Calls through the gateway: every tool call, as before. The caller is `lan:<name>`,
  `lan@<address>`, `master`, a scoped key's label or `access:<identity>`.
* Calls made straight to a module on its own port: one call-log record per tool call or
  API request, with `target` set to that module. MCP `initialize`, `tools/list` and
  pings are not counted as calls. Each module also writes a `lan call` line to its own
  log, with the source address.

A key a caller still sends keeps working: the master key, a scoped key (which limits that
caller to its namespaces, as before), or a core-issued token. A key that is wrong or
stale is not refused on an open LAN: the call goes ahead as a LAN caller.

## Calling a module

### curl

    H=http://tectum-host.example
    curl -s $H:4730/fetch -H 'Content-Type: application/json' \
         -d '{"query": "rust 1.90 release notes", "mode": "quick"}'          # -> {"request_id": ...}
    curl -s $H:4730/fetch/<request_id>/context
    curl -s $H:4740/memory/recall -H 'Content-Type: application/json' -d '{"query": "backup schedule"}'
    curl -s $H:4740/memory -H 'Content-Type: application/json' \
         -d '{"query": "backup schedule", "content": "Nightly at 02:00", "intent": "reference"}'
    curl -s $H:4720/ask -H 'Content-Type: application/json' \
         -H 'X-Tectum-Caller: my-script' -d '{"question": "Is the backup job healthy?"}'

MCP over plain HTTP: one JSON-RPC message per `POST`, no session needed on a module:

    curl -s $H:4740/mcp -H 'Content-Type: application/json' \
         -H 'Accept: application/json, text/event-stream' \
         -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'

### Python

    import httpx
    H = "http://tectum-host.example"
    r = httpx.post(f"{H}:4740/memory/recall", json={"query": "backup schedule"},
                   headers={"X-Tectum-Caller": "notebook"}, timeout=30)

With the MCP SDK (1.x), against the gateway or any module's `/mcp`:

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async with streamablehttp_client("http://tectum-host.example:4710/mcp") as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            result = await session.call_tool("memory__memory_recall", {"query": "backup schedule"})

### Claude Code

    claude mcp add --transport http tectum http://tectum-host.example:4710/mcp

No header is needed. Add `--header "X-Tectum-Caller: claude-code"` to be named in the
call log. A single module can be added the same way, for example
`claude mcp add --transport http tectum-memory http://tectum-host.example:4740/mcp`.

### Open WebUI

Admin Panel > Settings > Tools (or Connections > MCP), add a tool server:

* Type: MCP (Streamable HTTP)
* URL: `http://tectum-host.example:4710/mcp`, using the host's LAN name or address. Not
  `127.0.0.1`: inside its container that is the container itself.
* Auth: None. Optionally add a header `X-Tectum-Caller: open-webui`.

The gateway is not an OpenAI-compatible model source. Do not add it under
Connections > OpenAI.

## Write tools on external targets

UniFi restarts and blocks, Home Assistant service calls and the like are offered to
anyone on the LAN, like everything else. If a target should offer fewer tools, say so in
`tectum.yaml` on that target's entry:

    deny_tools: ["*restart*"]      # shell-style patterns; deny wins. Default: empty
    # allow_tools: ["*list_*"]     # or offer only these

That applies to every caller, LAN and edge alike. Keys play no part in it. A Home
Assistant target offers `call_service` only for the domains in its `service_domains`.

## Keys that remain

* `TECTUM_GATEWAY_KEY` (the master key) and the scoped keys still work for whoever sends
  one, and are what a keyed install uses. No endpoint ever returns the master key, and it
  is never logged.
* `TECTUM_ROOT_KEY` and the module secrets are how modules prove who they are to each
  other and to the database. On an open LAN no client needs them.
* Rotating any of them is still `./tectum secrets rotate` on the host (`docs/SECRETS.md`).

## The edge

The edge listener (`4711`) answers only `/mcp`, only with a valid
`Cf-Access-Jwt-Assertion`. It checks RS256, the team's keys, the exact issuer, the
application AUD, expiry, and an identity on `gateway.access.allowed_identities`.
Configure it in `tectum.yaml`:

    gateway:
      access:
        team_domain: <team>.cloudflareaccess.com
        audience: <the Access application's AUD tag>
        allowed_identities: [<email or service-token client id>]
        namespaces: []          # empty = every target

The gateway needs no key of its own for this: Access is the lock. The master key does
not open the edge. Point the tunnel's service at `http://localhost:4711`, and never at
`4710` or any other module port: those refuse tunnelled requests anyway. For putting an
MCP server portal in front, see `docs/DEPLOY.md`, section 4.

## DNS names

Today each module is reached as `<host name>:<port>`. A proposed per-module naming,
which nothing in Tectum depends on:

| Name | Points at |
|---|---|
| `tectum.<lan domain>` | the host: core and discovery (`:4700`) |
| `mcp.tectum.<lan domain>` | the host: the gateway (`:4710`) |
| `reason.tectum.<lan domain>` | the host (`:4720`) |
| `fetch.tectum.<lan domain>` | the host (`:4730`) |
| `memory.tectum.<lan domain>` | the host (`:4740`) |
| `sense.tectum.<lan domain>` | the host (`:4750`, syslog `:5140/udp`) |
| `pulse.tectum.<lan domain>` | the host (`:4760`) |
| `arbiter.tectum.<lan domain>` | the host (`:4770`) |

Plain DNS records (CNAMEs to the host) still need the port. A reverse proxy that routes
each name to its port would drop it. That is a later choice; both keep working together.
