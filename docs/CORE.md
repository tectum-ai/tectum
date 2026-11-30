# core and tectum_common

Implements `docs/MODULE_CONTRACT.md` v0.1.

## First run

    ./tectum init --defaults              # every secret into .env (prints none), and
                                          # config/tectum.yaml from the example if missing
    docker compose --profile core up -d

`./tectum init` (`docs/CONFIG.md`) fills in `TECTUM_ROOT_KEY`, `TECTUM_DB_PASSWORD`,
`TECTUM_GATEWAY_KEY` and one `TECTUM_SECRET_<MODULE>` per module, keeps every real value,
replaces placeholders, and is safe to run again. `./tectum init weather` adds a secret
for a new module; pass that variable to core and to the module in `compose.yaml`, then
restart core. It runs on the host rather than through `docker compose run` because
compose refuses to do anything until the required variables exist. The wrapper is
POSIX sh; `init` and `config` run the Python CLI (`tectum_common.cli`) from the dev venv,
a host Python with ruamel.yaml, or a small docker image.

`TECTUM_DB_PASSWORD` only takes effect when the database volume is first created.

`tectum.yaml` lives in `config/`, and compose mounts that directory (not the file) into
core, so an edit made with vim or `sed -i`, which replace the file, is seen. Core re-reads
it on change; modules follow through `config_rev`. `TECTUM_CONFIG_DIR` moves the directory.

## core (port 4700)

Core serves `/health`, `/metrics`, `/manifest` like any module, has no `/mcp`, and adds
the routes below. Failures of auth return `401` with `WWW-Authenticate: Bearer`.

| Route | Credential | Does |
|---|---|---|
| `POST /token` | a module secret | Body `{"aud": "<module>" or "core", "ttl_s"?}`. Core works out who is calling from the secret; `sub` is that module. Naming another `sub` is `403`. An `aud` that is not `core` or an enabled module is `422`. Returns `{"token", "token_type", "expires_at", "ttl_s"}`. |
| `POST /token` | `TECTUM_ROOT_KEY` | Admin: as above, but `sub` is required and may be any module name. |
| `POST /token/verify` | token | Body `{"token", "aud"}`. Returns `{"valid", "claims"}` or `{"valid", "error"}`. Debug aid. |
| `POST /registry/heartbeat` | token | Body `{"manifest", "health", "instance", "url"}`; `url` may be null. Token `sub` must equal `manifest.name`. Returns `{"ok", "status", "heartbeat_interval_s", "config_rev"}`. |
| `GET /registry`, `GET /registry/<name>` | token | `{"services": [...], "persisted": bool}`. `status` is `up`, `degraded`, `unhealthy` or `down` (three missed heartbeats). `rev` identifies the registry as a reader sees it; `?after=<rev>&wait_s=N` (N up to 30) holds the reply until it changes. `endpoints` repeats the manifest's optional list of non-HTTP ports. |
| `GET /config/<name>` | token | `{"name", "config", "present", "unresolved", "rev", "stale"}`. Named model endpoints are resolved (below). An absent section is `{}` with `present: false`. `503` only if the file has never been readable. |
| `GET /config` | token | Section names. |
| `POST /call-log` | token with `sub` = `gateway` | Body `{"entries": [...]}`, 1 to 1000 per batch. `201 {"received", "inserted"}`. `403` for any other module. |
| `GET /call-log` | token | Calls, newest first. Filters `since`, `until`, `window_s`, `target`, `tool`, `caller`, `ok`; `limit` (max 500); `before=<next>` pages. |
| `GET /jobs/summary` | token | `{"counts": [{"kind", "capability", "state", "count"}]}`: the job queue at a glance, for pulse. `503` while the database is away. |
| `GET /call-log/summary` | token | Counts, error rate and latency percentiles grouped by `group_by` (any of `target,tool,caller`; default `target,tool`) over a window (default the last hour). |

"token" means a token whose `aud` is `core`; the root key itself is also accepted (admin).

### Call log
Module roles cannot touch `core.call_log`; it goes through core.

An entry: `{"id"?, "at"?, "caller", "target", "tool", "ok", "latency_ms", "error_kind"?,
"bytes_in"?, "bytes_out"?}`. `id` is a UUID the gateway makes up; a batch that is sent
again stores nothing twice, so the gateway can retry freely. `at` is epoch seconds
(default: on receipt), which lets a buffered batch keep its real times. `503` with
`Retry-After` means the database was unavailable and nothing was stored.

`since` and `until` take epoch seconds or ISO 8601. Reading:

    GET /call-log?target=fetch&ok=false&window_s=900&limit=50
    -> {"entries": [{"id", "event_id", "at", "caller", "target", "tool", "ok",
                     "latency_ms", "error_kind", "bytes_in", "bytes_out"}], "next": "<cursor>" | null}

    GET /call-log/summary?group_by=target,tool&window_s=3600
    -> {"since", "until", "group_by": [...], "truncated": false,
        "total":  {"calls", "errors", "error_rate", "latency_ms": {"avg","max","p50","p95","p99"}},
        "groups": [{"target", "tool", "calls", "errors", "error_rate", "latency_ms": {...}}]}

Groups are ordered by call count, at most 500. These are the only requests in core that
need the database; everything else keeps working without it.

### Retention
`core.jobs_retention_days` (default 14) and `core.call_log_retention_days` (default 0,
keep forever) in `tectum.yaml`. Core deletes in bounded batches, at most hourly once
caught up.

### Tokens
HS256 JWTs with `iss`, `sub`, `aud`, `iat`, `exp`, `jti`. The key that signs a token is
derived from the **audience's** secret: `HMAC-SHA256(secret, "tectum/token-signing/v1")`,
where the secret is the target module's `TECTUM_SECRET_<MODULE>`, or `TECTUM_ROOT_KEY`
when the audience is core. So a module verifies tokens addressed to it using only its own
secret, with core down, and cannot verify or forge a token for anyone else.

### Model endpoints
`tectum.yaml` lists endpoints once:

    models:
      endpoints:
        - {name: local, kind: ollama, url: http://host.docker.internal:11434}
    memory:
      embed: {endpoint: local, model: nomic-embed-text}

`GET /config/memory` returns `embed.endpoint` as the full object `{name, kind, url}`.
The rule applies at any depth to a key `endpoint` (a name) or `endpoints` (a list of
names). Unknown names are left as strings and listed in `unresolved`.

### Database provisioning
After its own migrations, and again after every reconnect, core creates or updates for
each enabled module a role and schema `tectum_<module>`: password = the module secret
(sent as a SCRAM-SHA-256 verifier, never in clear), `search_path = tectum_<module>,
public`, and in `core` only `SELECT, INSERT, UPDATE` on `jobs` and `SELECT, INSERT` on
`migrations` (row-level security: its own module's rows only). One transaction under advisory lock `4700002`. Roles and schemas of
modules that are no longer enabled are left alone; core never drops data.

### Behaviour when things are down
- **Database down:** core starts and serves from memory; `/health` is `200` with `db`
  under `degraded`. Migrations, provisioning and the registry write-through happen
  when it returns (backoff capped at 60 s).
- **`tectum.yaml` missing, unreadable or invalid:** core starts; `/health` lists
  `config`. The last good copy keeps being served and the file is re-read on change.
- **A required variable missing, or a module secret that is too short, duplicated, or
  equal to the root key:** compose refuses to start core, or core exits (code 78),
  naming the variable and never its value.

## tectum_common

    from tectum_common import Manifest, McpServer, ToolError, create_module_app
    from tectum_common.app import serve

    manifest = Manifest(name="fetch", version="0.1.0", port=4730, schema="tectum_fetch",
                        tools=("fetch_status",), config_schema={...})
    app = create_module_app(manifest, health=my_health, config_defaults={"workers": 2},
                            migrations_dir="/app/migrations")
    rt = app.state.tectum

    mcp = McpServer(manifest.name, manifest.version)

    @mcp.tool(description="Status of a fetch job.",
              input_schema={"type": "object", "required": ["job_id"],
                            "properties": {"job_id": {"type": "integer"}}})
    async def fetch_status(args, ctx):          # ctx.principal.sub is the caller
        if args["job_id"] < 1:
            raise ToolError("no such job")      # -> isError: true
        return {"state": "queued"}              # dict -> text + structuredContent

    mcp.mount(app)                              # POST /mcp, bearer auth, metrics

    api = rt.router()                           # other routes; all require a token
    app.include_router(api)
    serve(app, manifest.port)

What a module gets:
- `GET /health` (`200` ok or degraded, `503` only when `ok` is false; `core` and `db`
  are added to `degraded` automatically), `GET /metrics`, `GET /manifest`, no auth;
- bearer auth, verified locally, on `/mcp` and everything from `rt.router()`;
- a heartbeat every 30 s, retried forever with jittered backoff capped at 60 s;
- config as defaults -> core -> `TECTUM_<MODULE>__<KEY>` env, re-read when
  `config_rev` changes: `rt.config.value`; other sections via `await rt.core_config("models")`;
- its migrations applied at boot as its own role, retried until the database and the
  role exist; `await rt.db.connect()` for a connection, `rt.db.connect_kwargs()` for a pool;
- `await rt.token_for("memory")` to call another module;
- `tectum_common.jobs`: `enqueue`, `claim`, `renew`, `complete`, `fail`, `retry`, `defer`
  (back to the queue later with no attempt spent), `reap_stale`, and for parents
  `open_parent`, `children_settled`, `child_states`, `lock_settled_parents`, with the
  semantics of contract section 9. Modules keep no queue SQL of their own;
- `tectum_common.db.make_pool(rt.db.connect_kwargs(), name=...)` for a connection pool
  that opens without waiting, and `ping(pool)` for `/health`;
- JSON logs on stdout.

A queue worker with no port:

    async with run_worker(manifest, health=health, migrations_dir=...) as rt:
        conn = await rt.db.connect()
        while True:
            job = await jobs.claim(conn, rt.instance, ["fetch.source"])
            ...

The worker's container healthcheck (the file is kept fresh by `run_worker`):

    healthcheck:
      test: ["CMD", "python", "-m", "tectum_common.healthcheck"]
      interval: 15s

For a module with a port: `python -m tectum_common.healthcheck --url http://127.0.0.1:4730/health`.

**MCP helper limits.** One JSON response per request, no SSE and no sessions, so it is
stateless and works behind any number of replicas. Argument checking is shallow
(required keys, top-level types, unknown keys when `additionalProperties` is false).

Environment a module reads: `TECTUM_MODULE_SECRET` (required), `CORE_URL`,
`DATABASE_HOST`, `DATABASE_PORT`, `DATABASE_NAME`, `TECTUM_ADVERTISE_URL`,
`TECTUM_INSTANCE`, `TECTUM_LOG_LEVEL`. Its compose service looks like:

    fetch:
      <<: *common
      environment:
        <<: *module-env
        TECTUM_MODULE_SECRET: ${TECTUM_SECRET_FETCH:?run ./tectum init}
      depends_on: [core]            # start order only

## Tests

    make test       # unit tests: mock transports and fakes; no LAN, GPU or database
    make test-db    # role grants, RLS, migrations, job queue, call log, pruning on a throwaway Postgres
    make test-ash   # ./tectum under busybox ash in a container (no Python, no docker)
