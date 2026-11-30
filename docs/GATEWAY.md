# gateway (port 4710)

One MCP endpoint in front of everything: `POST/GET/DELETE /mcp`, Streamable HTTP, built
on the official MCP SDK. Every tool is named `<target>__<tool>`.

    docker compose --profile gateway up -d        # db + core + gateway on 127.0.0.1:4710

`4710` is the LAN listener, published on `TECTUM_BIND` (default `127.0.0.1`). With
`TECTUM_LAN=open` it answers anything on the LAN with no key (`docs/LAN.md`). `4711` is
the edge listener, on `TECTUM_EDGE_BIND` (default `127.0.0.1`): the one port a Cloudflare
tunnel may point at, Cloudflare Access only. `4710` refuses any request that came
through Cloudflare.

## Targets

**Modules** come from core's registry. The gateway reads it with a long poll
(`GET /registry?after=<rev>&wait_s=`): core answers the moment the registry changes, so a
module that comes up or goes away is reflected at once; `registry_poll_s` (10 s) is how
long one such read may be held, and the plain interval when core is away. A module is
fronted when it lists tools in its manifest and has an instance that is `up` or
`degraded` with a URL. It disappears when core marks it `down` or `unhealthy`. Nothing
is configured per module. The gateway calls a module with a core-issued token for the
identity `gateway`, addressed to that module; the module verifies it locally.

**External** targets come from `gateway.external` in `tectum.yaml`. There are none
unless you list them.

| `kind` | What it is | Needs |
|---|---|---|
| `mcp` (default) | Another MCP server over Streamable HTTP | `url` |
| `rest` | Endpoints you describe become tools | `url`, `tools:` |
| `openapi` | One tool per operation of an OpenAPI 3 document | `spec_url` |
| `ssh` | Allow-listed commands on one host | `host`, `user`, `known_hosts`, `allowed_commands` |
| `synology` | Read-only File Station tools on a Synology NAS | `url`, `username_env`, `password_env` |
| `homeassistant` | Home Assistant states, and service calls for allow-listed domains | `url`, `token_env` |

Credentials never go in `tectum.yaml`. An entry names the environment variable that
holds one: `headers_env: {X-API-Key: SOME_VAR}`, `username_env`, `password_env`,
`token_env`. Put those variables in `.env.gateway` (optional, gitignored, read only by
the gateway) with `scripts/set-secret SOME_VAR`, which prompts without showing what you
type, then recreate the gateway. A header that is not a credential, such as the `Host`
a reverse proxy routes by, goes in `static_headers: {Host: name.example}`; a name that
looks like a credential is refused there. `allow_tools` and `deny_tools` (shell-style
patterns, deny wins; both default to empty, so every tool is offered) choose which of a
target's tools are offered at all, to every caller.
An entry that sends a credential must use `https`; `http://` or `verify_tls: false` is
refused unless the entry says `allow_insecure: true`. `docs/CONNECTORS.md` has a worked
entry for each kind of service and explains certificate pinning (`tls_fingerprint`).

A scoped client key is made with `./tectum init --gateway-key <label>`: it writes
`GATEWAY_KEY_<LABEL>` into `.env.gateway` without printing it and shows the line to add
under `gateway.keys`. An entry
whose variable is unset is left off and reported under `problems` on `/status`. Examples
of each kind are in `tectum.example.yaml`.

SSH is deliberately strict: a command must match an `allowed_commands` pattern in full,
shell metacharacters are refused, and the host key is checked against `known_hosts`.
Each of the three has to be relaxed by name if you want it relaxed.

A module wins a name clash with an external entry. When the set of visible tools
changes, connected clients receive `notifications/tools/list_changed`. Tool lists are
re-read every `tools_refresh_s`.

## Clients

On the **LAN listener** (`4710`) a client presents one of:

| Credential | Reaches |
|---|---|
| nothing (`TECTUM_LAN=open`), optionally `X-Tectum-Caller: <name>` | every target, the status routes, `allow_large` |
| `Authorization: Bearer <TECTUM_GATEWAY_KEY>` (master key) | every target; the status routes |
| `Authorization: Bearer <scoped key>` (`gateway.keys`) | only its `namespaces`; not the status routes |

On the **edge listener** (`4711`) the only credential is a `Cf-Access-Jwt-Assertion`
(`gateway.access`), reaching all targets or `access.namespaces`.

A tool argument `allow_large: true` (models above the size cap, which can take the whole
model host) is passed on for an open-LAN caller, the master key or a scoped key with
`allow_large: true`; from anyone else the call is refused.

- With `TECTUM_LAN=open`, a request with no credential, or with a key the gateway does not
  recognise, is a LAN caller: never refused, limited or degraded for being unknown. Its
  label is `lan:<X-Tectum-Caller>` or `lan@<source address>`, and the rate limit counts
  per label, at the same rate as anyone else.
- With `TECTUM_LAN=keyed`, a request to `/mcp` without an acceptable credential gets
  **HTTP 401** with `WWW-Authenticate: Bearer realm="tectum-gateway"` before any MCP
  processing. It is never a tool error inside a `200`, and no session is created.
- There is no key passed as a tool argument and **no OAuth endpoints**: nothing in the
  gateway issues, exchanges or reveals a key.
- A scoped caller sees only the tools of its namespaces, and is told "unknown tool"
  for anything else, so other namespaces cannot be probed.
- Any request on `4710` that carries `Cf-Access-Jwt-Assertion`, `Cf-Connecting-Ip` or
  `CF-Ray` is refused with `421`, in either mode.
- The edge refuses (`401`) any request without a valid assertion, whatever else it
  carries; the master key does not open it. RS256 only, signature against the team's
  JWKS, exact `iss`, `aud`, `exp`/`iat` required, identity on `allowed_identities` (an
  empty list admits nobody). Without `gateway.access` it refuses everything.
- `gateway.allowed_hosts` / `allowed_origins`, if set, restrict the `Host` and `Origin`
  headers accepted on `/mcp`.

Connecting with the MCP Python SDK (`pip install "mcp>=1.12,<2"`, in a virtual
environment; a complete script is `examples/ask.py`):

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    # On an open LAN, leave out headers=; with TECTUM_LAN=keyed, send a key.
    async with streamablehttp_client("http://127.0.0.1:4710/mcp",
                                     headers={"Authorization": f"Bearer {key}"}) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            tools = await session.list_tools()
            result = await session.call_tool("fetch__fetch_status", {"job_id": 7})

This is the 1.x SDK, which is what the gateway is built and tested with. A plain
`pip install mcp` now installs 2.x, where this snippet fails at the import:
`streamablehttp_client` became `streamable_http_client` and takes an HTTP client that
carries the headers in place of `headers=`, and a result's `isError` became `is_error`.
A 2.x client works against the gateway once those names are changed.

A label for `--gateway-key` is lower-case letters, digits and `_`, starting with a
letter (`reader`, `pulse_ro`); a hyphen is refused.

## Limits

- **Rate limit**: `rate_limit_rpm` (120) per caller, per target.
- **Circuit breaker**, per target: after `breaker.threshold` (3) consecutive failures the
  target fails fast for `breaker.reset_s` (30 s), then one trial call decides. Only
  trouble reaching the backend counts (timeout, unreachable, 5xx). A tool's own error, a
  bad argument or a denied call does not.
- **Timeout**: `call_timeout_s` (60) per call, unless something more specific applies.
  Most specific first: `timeouts.<target>__<tool>`, `timeouts.<target>`, an external
  target's own `timeout_s`, `call_timeout_s`.

      gateway:
        call_timeout_s: 60
        timeouts:
          fetch: 120                  # every tool of fetch
          fetch__fetch_sources: 180   # this one tool

  When a call is cut off the caller is told so in a sentence. The gateway has only
  stopped waiting: what the tool started may still be running. Keep the default above
  the longest wait any tool offers its callers; of the bundled tools the longest is
  `reason_ask` with `wait_seconds`, which the module caps at 25 s. `/status` shows the
  limits in force.

A call that is limited, blocked or failed returns an MCP tool result with `isError: true`
and a plain sentence; it is not an HTTP error (the caller is authenticated).

## Call log

Every tool call, whatever its outcome, is posted to core (`POST /call-log`) in batches of
up to 200 every 2 s. `error_kind` is one of: `tool_error`, `unknown_tool`,
`not_permitted`, `rate_limited`, `circuit_open`, `timeout`, `unreachable`,
`upstream_error`, `upstream_auth`, `rejected`, `blocked`, `no_token`, `internal`. The
caller is a label (`master`, a scoped key's label, `access:<identity>`, `lan:<name>`,
`lan@<address>`), never a key.

While core is down, records wait in memory, at most 10 000. Beyond that the oldest are
dropped and counted (`call_log.dropped` on `/status`). Records carry a UUID, so a batch
sent twice is stored once. Read the log from core: `GET /call-log`, `/call-log/summary`.

## Status routes

| Route | Auth | Returns |
|---|---|---|
| `GET /health` | none | `{"ok", "degraded", "version"}`; `registry` or `call_log` appear under `degraded` while core is unreachable |
| `GET /manifest` | none | the module manifest |
| `GET /status` | required | targets, tool count, open breakers, call-log buffer, config problems |
| `GET /tools` | required | every tool with its target |
| `GET /metrics` | required | Prometheus text, including `tectum_tool_calls_total{tool,status}` |

"required" = an open-LAN caller, the master key, or a core-issued module token addressed
to `gateway` (what pulse uses). A scoped key gets `403`. The edge serves none of these.

## When things are down

- **core down**: the gateway keeps the modules it knew, keeps calling them while its
  cached tokens last (5 minutes), keeps serving external targets, and buffers the call log.
- **a module down**: its calls fail fast once the breaker opens; it leaves the tool list
  when core marks it down (three missed heartbeats).
- **`tectum.yaml` changes**: picked up through core without a restart (keys, Access,
  limits, external targets). A removed scoped key stops working on the next pass.

The gateway holds `TECTUM_GATEWAY_KEY`, its own module secret and whatever
`.env.gateway` names. It has no database access and does not hold the root key.
