# Changelog

All notable changes to Tectum are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, a minor version
may change configuration or APIs; the entry will say how to move across.

## [Unreleased]

### Added

- Prebuilt images: `.github/workflows/images.yml` builds every service on a `v*` tag (or
  by hand) and pushes `ghcr.io/tectum-ai/<service>:<version>` and `:latest`, with OCI
  labels (source, MIT license), using the run's own `GITHUB_TOKEN`. `compose.images.yaml`
  runs them instead of building (`TECTUM_IMAGE_REGISTRY`, `TECTUM_IMAGE_TAG`).
- `scripts/publish-public.sh` fails when the export leaves out a file under
  `.github/workflows/`.
- `TECTUM_<PART>_PORT` in `.env` (`CORE`, `GATEWAY`, `GATEWAY_EDGE`, `REASON`, `FETCH`,
  `MEMORY`, `SENSE`, `PULSE`, `ARBITER`) moves a published host port when the default is
  taken. The README quick start shows how, and how to point Tectum at a model server on
  another host and give its GPU card size.
- `models.think` (default `false`): reason sends Ollama's `think` with every chat call of
  a run (answers, claim extraction, contradiction check, synthesis). A model entry may
  set its own (`{model: qwen3.5:9b, think: true}`; `true`, `false`, `low`, `medium`,
  `high`). A server or model that rejects the field is asked again without it, once.
  Ollama's separate `thinking` field is kept apart from the answer.
- `memory.embed.pin_endpoint`: embeddings stay on `memory.embed.endpoint` (for example a
  second server) instead of the pool's choice.
- `GET /runs/{id}` answers carry `endpoint` and `seconds`; `/runs/{id}/divergence`
  answers carry `seconds`.

- A model pool: several model servers in `models.endpoints`, each with an optional
  `priority` (default 0; ties keep the list's order) and its own `gpu_card_gb` /
  `gpu_total_gb`. reason, memory's embeddings and the model picker send each model to
  the highest-priority healthy endpoint that has it (health `GET /api/version`, model
  lists `GET /api/tags` cached), fitted against that endpoint's card; when the preferred
  endpoint is down the next one that has the model is used and a warning is logged.
  `GET /models/picker` shows the endpoint per model (and every endpoint that has it,
  the card used, `fallback_from`) and each endpoint's health; new
  `GET /models/endpoints` on reason. Pulse's Hosts page lists every model server with
  its health. Core marks the endpoint `arbiter.endpoint` names `arbiter: true`; leases
  are asked for models on that endpoint only. One endpoint works as before.
  `docs/MODEL_POOL.md`.

- Host agent: a unit held at its `MemoryHigh` is a problem, `throttled:<unit>`: red when
  its swap allowance or the host's swap is used up, or its `memory.pressure` shows it
  stalled a tenth of the time (the state where a model server hangs without failing),
  amber otherwise. Processes killed at `MemoryMax` while the unit stays up show as
  `oom:<unit>` (amber). Units now report swap use, cgroup and memory stall time. The
  arbiter lists a red `throttled:<unit>` from the agent as `<unit>_throttled` under
  `degraded`.
- Arbiter: a model wholly in VRAM but spread across cards while it would fit on one is
  detected from the model server's GPU processes (per card, tied to a model by the
  weights each process loaded, via `/api/show`), recorded as `model_gpu_spread` and,
  with `spread_guard: unload` (default), unloaded so it can load whole, after an idle
  image service on that card is freed when the room needs it. Never while a lease is
  granted; a model spread again within `spread_retry_s` is only reported. `/state`
  `spreads`, `degraded` `model_gpu_spread`. The host agent names each model server
  process's weights (`model`).
- First-run setup in a browser: `./tectum setup` runs the gateway alone in setup mode
  (`compose.setup.yaml`) and serves `/setup`, the questions of `./tectum init` with the
  same defaults and checks, then starts the stack. Localhost-only by default; from
  elsewhere, a one-time setup code from the gateway's log (single use, 30 minutes).
  Secrets are generated on the server and never shown. `/setup` is 404 once configured.
- The gateway's `/settings` page (master key): edits `config/tectum.yaml` round-trip,
  keeping comments and hand edits, and rotates secrets without showing them.
- `tectum_common.firstrun`: the first-run questions, checks and writes, shared by the
  CLI and the gateway. `siteconfig.rotate_secret`.

### Changed

- Model host (`deploy/host/model-host`): Ollama's drop-in caps llama-server's context
  checkpoints (`OLLAMA_CTX_CHECKPOINTS`, default 4; llama-server's own is 32) and prompt
  cache (`OLLAMA_CACHE_RAM_MIB`, default 1024; its own is 8192) through `LLAMA_ARG_*`,
  drops `MemoryHigh` by default (it throttled a long-context model into an hour-long
  hang), lowers `MemoryMax` to 10G and `MemorySwapMax` to 1G, and sets
  `OOMPolicy=continue`. ComfyUI's defaults rise to `MemoryHigh=20G`, `MemoryMax=22G`
  for large image models. To move across: an existing `/etc/tectum/model-host.env`
  keeps its own `OLLAMA_MEMORY_*` values; set `OLLAMA_MEMORY_HIGH=` (empty) and the new
  values there, then run `install.sh` again.
- Secrets move to `secrets/` (mode 700): `.env` and `.env.gateway` in the checkout become
  symlinks to `secrets/.env` and `secrets/.env.gateway`, which compose follows. Run
  `./tectum init` once after updating: it moves the files in unchanged.
- The gateway mounts `config/` and `secrets/` read-write (for `/settings`) and the two
  example files read-only, and nothing else of the checkout. It runs as
  `TECTUM_UID:TECTUM_GID`, which `./tectum init` now records in `.env` (default: its
  image's user, as before).

### Fixed

- Bundled search: SearXNG ships a `contact_url` (the project page), so its Wikipedia,
  Wikidata and OpenStreetMap engines load instead of logging errors at every start.
- A small reasoning model as synthesis (qwen3.5:9b on an 8 GB card) spent its budget
  thinking and returned no text, so the template wrote the synthesis; runs took minutes
  longer than the answers needed. Thinking is now off unless a model is allowed it.
- A contributor that failed or timed out recorded no duration; it now records how long
  it was waited for.
- reason checked the pool's copy of its embedding model (possibly another host) but
  embedded on `models.embed.endpoint`; it now checks the endpoint it uses.

- reason no longer fails a run because the arbiter refused one of its supporting models.
  A run whose contributors were all on a pool endpoint without an arbiter still leased
  the arbiter's host for its synthesis model, with `vram_gb` 0, and the arbiter held that
  20 GB model to the plain 16 GB cap (reason exempts a synthesis model that fits one
  card), so the whole run failed. Now: the arbiter judges reason's lineup as reason does
  (`models.synthesis` that fits one card here, or an entry with `allow_large: true`), its
  403 lists the refused models (`refused`), the worker goes on without a refused
  synthesis, claims or embedding model (template synthesis, with a warning) and asks
  again, the lease counts the analysis models' VRAM, and both sides log the refusal.

- `./tectum init` and `config` no longer crash with `ModuleNotFoundError` from a stale
  `.venv`. The launcher imports ruamel.yaml and this checkout's `tectum_common` with a
  venv or host python3 before using it, skips one that fails with the reason and the
  fix, and falls back to the host python3 or the docker image.
- `./tectum init` on an existing install adds `COMPOSE_PROFILES` (every default part,
  plus arbiter on a GPU host) and `COMPOSE_FILE` (`compose.yaml`, plus `compose.gpu.yaml`
  with an NVIDIA GPU and container toolkit) when missing, never changing set values.
  Before, a migrated install's plain `docker compose up -d` started only the database.
  First runs and `/setup` write `COMPOSE_FILE` too. INSTALL and DEPLOY now update with
  `git pull && ./tectum init && docker compose up -d --build`.

- Arbiter: ComfyUI is freed (`POST /free`) or stopped only when its queue is empty AND
  the GPU it is on has read 0% utilization at every look for `comfyui.idle_gpu_s`
  (default 60 s), for a lease, the split and spread guards and the idle release alike.
  An empty queue alone could free it mid-generation. nvidia-smi is asked for
  `utilization.gpu`; a card that cannot say never counts as idle. `/state` shows each
  card's `util_pct` and `quiet_s` and `comfyui.gpu_quiet`.
- reason: `models.max_model_gb` was also applied to the synthesis model, so a configured
  synthesis model over the cap was refused and the synthesis quietly fell back to the
  template. The cap is for contributors; the synthesis model is now allowed when it fits
  on one GPU card (`models.gpu_card_gb`, the check the default contributors pass). When
  it still cannot be used, the fallback is a warning: in the log, in `warnings` on the
  run (`GET /runs/{id}`), and in `warnings` / `synthesis_warning` on `GET /models/picker`
  and `GET /models`.

## [0.1.0] - unreleased
<!-- Set the date when the release is published. -->

The first public release. Tectum is a private research desk for your LAN: it fetches
real sources, puts the same question to several local models, measures where they
agree and where they diverge, writes a synthesis, and remembers all of it. Every part
is its own network service, and one MCP gateway sits in front of them all.

### Added

**Platform**

- `core` (port 4700): a service registry, a config API, and issuing and checking
  module tokens. It runs the database migrations: PostgreSQL 17 with pgvector, one
  schema per module, row-level security. Also a job queue with a pruner, job counts by
  kind and state (`GET /jobs/summary`), and a call-log API.
- `tectum_common`: the shared library every module builds on (health, metrics,
  manifest, heartbeat, auth, MCP helpers). The module contract is in
  `docs/MODULE_CONTRACT.md`.
- One compose file with modules as profiles. Add or remove a module without touching the
  others. Every container has a healthcheck, `restart: unless-stopped` and log rotation.
- A module starts and stays up when its dependencies are down. It reports what is
  missing in `/health` instead of crash-looping.
- The `./tectum` CLI: `init` writes a fresh configuration with new keys, `lan` sets the
  network mode, and `secrets` manages the sealed copy (below).

**Modules**

- `gateway` (4710): one MCP endpoint in front of every module and every external MCP
  server.
  - Registry-driven: a new module's tools appear without a gateway change.
  - Every call goes to the call log.
  - Scoped keys (`./tectum init --gateway-key <label>`) reach only their namespaces.
  - Models above the size cap, which can take the whole model host, need `allow_large`.
    Only the master key, an open-LAN caller, or a scoped key marked `allow_large` may
    ask for that.
  - An unauthenticated request gets `401` with `WWW-Authenticate`.
- External targets reached through the gateway, configured in YAML: `mcp`, `rest`,
  `openapi`, `ssh` (whole-command allow-list), `synology` (DSM File Station) and
  `homeassistant` (domain allow-list). See `docs/CONNECTORS.md`.
- `reason` (4720): quorum answers.
  - Fans one question out to several models, scores how far they diverge, and
    synthesizes an answer from a claim table.
  - Plans runs around the VRAM available.
  - Model picker: lists every model the server has, never selects one automatically,
    defaults to 1, 3 or 5 contributors, and runs them one at a time.
  - A run that has to wait for the model host says why, and gives up after a
    configurable time.
- `fetch` (4730): fetching sources for a question.
  - An intent optimizer; RSS, web and Wikipedia fetchers; a context assembler.
  - Queue-driven workers that scale out.
  - Per-source rate limits.
  - Blocks private addresses, follows redirects safely, respects robots, and sanitizes
    fetched text.
  - Optional source-bias labels and an optional contact in the User-Agent.
- `memory` (4740): embed, store and recall answers.
  - Expiry by intent, a delete endpoint, and a browse API.
  - Stored and looked-up questions are embedded the same way, so near-duplicates are
    found.
- `sense` (4750): syslog and event intake into its own schema, with a bounded queue and
  worker count.
- `arbiter` (4770, runs on the model host): shows what holds the GPUs, other programs
  included, and grants leases, so Tectum waits its turn and says what it is waiting for.
  - Per-client rules, and models loaded lazily, one at a time.
  - Frees an idle image-generation service before using its GPU memory.
  - A model that has spilled from GPU into CPU memory is unloaded after a short grace
    period (`split_guard`).
- `pulse` (4760): the web UI.
  - Status, call analytics, divergence views, and a memory browser.
  - Configuration forms generated from each module's schema.
  - A Hosts page with diagnostics for failing units.
  - An Ask form with the model chooser.

**Networking**

- Two LAN modes:
  - `keyed`, the default: every port needs a bearer token.
  - `open` (`./tectum lan open`): modules answer the LAN without a key, for a trusted
    home network.
- In both modes, the gateway's edge listener (4711) is the only port meant for a tunnel.
  It requires a Cloudflare Access assertion, and every other port refuses tunnelled
  requests. Discovery lists each module's routes. See `docs/LAN.md`.

**Secrets**

- Secrets come from the environment only; `.env.example` lists names, never values.
- Optional sealed copy with SOPS and age: `./tectum secrets init / seal / open / rotate`.
- `make test` checks that no tracked file holds a secret.
- Optional vault integration on the model host: `tectum-secret get / list / env` from
  a Bitwarden-compatible vault, root-only credentials, and a session cache in tmpfs.
  See `docs/SECRETS.md`.

**Model host (optional)**

These pieces live in `deploy/host/model-host/`:

- unit files for the image service and model server, with memory limits and earlyoom;
- a read-only host agent;
- a host control socket the arbiter uses;
- a network watchdog that only reports until you enable it.

**Project**

- `docs/INSTALL.md` (fresh host to first answer), `docs/DEPLOY.md`,
  `docs/ARCHITECTURE.md`, `docs/GATEWAY.md` and the rest of `docs/`.
- `make test`: unit tests that run with no LAN, no GPU and no database, including
  checks for secrets and site-specific data. `make test-db` runs against a throwaway
  Postgres.
- `scripts/ci.sh`: one script that both the GitHub Actions and Forgejo Actions
  workflows run (tests, gitleaks, public-export check).
- MIT licence, contributing guide, code of conduct, security policy with private
  advisories.

### Known limitations

- `reason`'s `/health` does not yet report an unreachable model server before a run
  needs it.
- `examples/ask.py` does not print progress while a question waits for the model host.
- Tectum never downloads models: the model server needs at least two chat models and
  one embedding model installed (`docs/INSTALL.md`).

### Known issues

- With `TECTUM_LAN=open` and a host port moved with `TECTUM_<PART>_PORT`, core's
  `/registry` still gives LAN callers the module's default port in `port`, `lan_url`
  and `lan_mcp_url`, so those links are wrong. Keep the default ports in open LAN mode.
  To be fixed in 0.1.1.

[Unreleased]: https://github.com/tectum-ai/tectum/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/tectum-ai/tectum/releases/tag/v0.1.0
