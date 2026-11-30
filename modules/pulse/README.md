# pulse

The web UI. Port 4760, one process, built on `tectum_common`. Server-rendered pages,
one stylesheet and one small script; nothing is loaded from outside, so it works on a
network with no internet.

    docker compose --profile core --profile gateway --profile pulse up -d

Then open `http://127.0.0.1:4760`.

## Logging in

Pulse has no accounts of its own. Paste a gateway key into the login form:

| Key | Session |
|---|---|
| `TECTUM_GATEWAY_KEY` (the master key, in `.env`) | `admin`: reads everything, may delete memory entries |
| a scoped key (`./tectum init --gateway-key <label>`, see `docs/GATEWAY.md`) | `read-only`: reads everything, changes nothing |

The key is sent to the gateway to be checked and is not stored. The browser gets a
signed session cookie (`pulse.session_hours`, default 12). The gateway must be up to
log in; a session that already exists keeps working while it is down.

## Pages

| Page | Shows | Read from |
|---|---|---|
| Status | modules, instances, health, degraded reasons, version, last seen; non-HTTP ports from `manifest.endpoints`. Replaced instances (a restart left them behind) are hidden behind a "show replaced (N)" toggle (`/status?replaced=show`); core forgets them after `core.forget_replaced_after_s` | core `GET /registry` |
| Calls | volume, error rate, p50/p95 by target, tool and caller; recent calls | core `GET /call-log/summary`, `GET /call-log` |
| Reason | runs; per run the synthesis, claim table, similarity matrix and answers side by side; drift per model | reason `GET /runs`, `/runs/{id}/divergence`, `/drift` |
| Memory | browse, search, provenance, delete | memory `GET /memory`, `GET`/`DELETE /memory/{id}`; fetch `GET /fetch/{id}/documents` |
| Queue | job counts by kind and state | core `GET /jobs/summary` (not there yet: the page says so) |
| GPU | cards, VRAM, resident models, who holds the model host, who waits | arbiter `GET /state` (when an arbiter module is registered) |
| Hosts | per host: problems as red and amber cards that open a unit's diagnostics (state, last restart, last error lines, journal tail, a failed start the arbiter recorded), RAM, swap, load, VRAM per GPU per process, loaded models and whether any runs partly on the CPU, interfaces and the network watchdog, key units; above them, every model server of the pool (`models.endpoints`) with whether it answers, its priority, model count and card, and which is the arbiter's | each host agent's `GET /status` and `/unit` (`deploy/host/`), plus arbiter `GET /state` for a host marked `arbiter: true`; core's `models` section and each model server's `GET /api/version` and `/api/tags` |
| Config | `tectum.yaml` as core serves it; a form per module from its `config_schema` | core `GET /config`, `/config/{section}` |

Pulse calls core and the modules over HTTP with core-issued tokens. It has no database
access. A page whose service is down, missing or answering nonsense shows that panel
as unavailable, with the reason, and draws the rest.

While an arbiter reports work holding the model host, every page carries a yellow line
saying so. A module that answers "busy" is shown as queued, with its place in line.

The Config forms write nothing. They produce a YAML snippet to paste into
`config/tectum.yaml`; core notices the change by itself.

## Reaching it from another machine: use TLS

Pulse is published on `TECTUM_BIND`, which is `127.0.0.1` unless you change it. Before
you set `TECTUM_BIND` to a LAN address, put a TLS reverse proxy in front of port 4760:

- the login form carries a gateway key, and over plain HTTP anyone on the path can read it;
- with `pulse.cookie_secure: auto` the session cookie is marked `Secure` only when the
  request arrived over https. Behind a proxy that terminates TLS, set
  `cookie_secure: always`.

The login throttle counts attempts per client address. Behind a proxy every visitor
has the proxy's address, so they share one allowance (`login_attempts_per_minute`).

## Settings (`pulse:` in `tectum.yaml`)

| Key | Default | Meaning |
|---|---|---|
| `session_hours` | 12 | how long a login lasts |
| `cookie_secure` | `auto` | `auto`, `always` or `never` |
| `login_attempts_per_minute` | 10 | per client address |
| `gateway_url` | `http://gateway:4710` | where keys are checked when the registry does not list the gateway |
| `backend_timeout_s` | 5 | cap on every call to core or a module |
| `page_size` | 50 | rows per page in lists |
| `refresh_s` | 0 | reload the Status page every this many seconds; 0 is off |
| `hosts` | `[]` | host agents for the Hosts page: `{name, url, arbiter}`; the agent on the docker host itself is `host.docker.internal:4780` |

## Things to know

- Logging out is remembered in memory only. After pulse restarts, a cookie that was
  logged out works again until it expires.
- Changing `TECTUM_SECRET_PULSE` ends every session.
- Tests: `make test` (mocked core, gateway and modules; no network).
