# Tectum

A private research desk for your LAN. Tectum fetches real sources, runs the same
question through several different local models, measures where they agree and
diverge, synthesizes an answer, and remembers all of it in pgvector. Every part
is a network service with its own port, reachable through one gateway.

Status: every part in the table below is built and runs: core, gateway, fetch, memory,
reason, sense, arbiter and pulse. `docs/ROADMAP.md` lists what was built and what is next.

## Shape

One repo, one compose file, one config file, one database.

| Part | Port | Role |
|---|---|---|
| `core` | 4700 | Service registry, config API, token issuing |
| `db` | (internal) | PostgreSQL 17 + pgvector, one schema per module |
| `gateway` | 4710 | One MCP endpoint in front of every module and external MCP |
| `reason` | 4720 | Quorum, divergence scoring, synthesis |
| `fetch` | 4730 | Source fetch API + queue-driven workers |
| `memory` | 4740 | Semantic store and recall |
| `sense` | 4750 | Syslog / event intake |
| `arbiter` | 4770 | On the model host: who holds the GPUs, leases, and why a request waits |
| `pulse` | 4760 | Web UI: status, analytics, config |

Modules are compose profiles. Add or remove one without touching the others.

## Quick start

**Start with `docs/INSTALL.md`**: it walks through every step on a fresh host, with
checks. This is the short version.

You need Docker with the Compose plugin, `git`, Python 3.11 or later with `venv` for the
example client (`python3-venv` on Debian and Ubuntu), and a model server (Ollama or any
OpenAI-compatible API) with at least two chat models and an embedding model
(`nomic-embed-text` by default) installed. Tectum never downloads a model.

    git clone https://github.com/tectum-ai/tectum.git && cd tectum

Then either take every default, or answer the questions:

    ./tectum init --defaults    # no questions: strong per-install secrets, this host only
    ./tectum init               # each first-run setting asked, its default filled in
    ./tectum setup              # the same questions as a web page, then the stack starts

`./tectum setup` serves the form on `http://127.0.0.1:4710/setup` (this host only; from
another machine, `--bind 0.0.0.0` and the one-time code from its log), and locks it for
good once saved. All three write `config/tectum.yaml` (settings) and `.env` (secrets, mode 600, never
printed, plus `COMPOSE_PROFILES`, the parts to start). Then `docker compose up -d`. Pressing Enter at every question is the same as `--defaults`. Change anything
later in the file or with `./tectum config set KEY=VALUE`; `./tectum config check` says
whether it is all valid (`docs/CONFIG.md`). The gateway's `/settings` page
(`http://127.0.0.1:4710/settings`, master key) edits the same file the same way, and
rotates secrets without ever showing one.

The example points at an Ollama on the same host (`http://host.docker.internal:11434`).
Ollama listens only on `127.0.0.1` by default, which containers cannot reach: start it
with `OLLAMA_HOST=0.0.0.0`, or give the url of a model server elsewhere, and the size
of its largest GPU card (models are picked to fit it; the default is 24 GB):

    ./tectum config set 'models.endpoints[0].url=http://models.example:11434'
    ./tectum config set models.gpu_card_gb=8 models.gpu_total_gb=8 models.vram_budget_gb=8

With `models.contributors` and `models.synthesis` left empty, `reason` picks the
smallest installed models that fit on one GPU card, from different families, and logs
its choice; name them to choose yourself (`docs/INSTALL.md`, step 3).

If ports 4700-4771 are already taken on this host, set `TECTUM_<PART>_PORT` in `.env`
before starting (`TECTUM_SENSE_SYSLOG_PORT` for syslog's 5140/udp), e.g.
`TECTUM_GATEWAY_PORT=5710` (the list is at the top of `compose.yaml`), and give the
client the same port with `TECTUM_GATEWAY_URL=http://127.0.0.1:5710/mcp`.

    docker compose up -d                     # every part listed in COMPOSE_PROFILES in .env

Or start parts one at a time:

    docker compose --profile core up -d      # core + db
    docker compose --profile gateway up -d   # core + db + the MCP gateway on 127.0.0.1:4710
    docker compose --profile fetch up -d     # add a module
    docker compose --profile memory --profile reason up -d
    docker compose --profile sense up -d     # syslog and event intake (UDP 5140 on TECTUM_BIND)
    docker compose --profile search up -d    # optional: bundled web search for fetch
    docker compose --profile pulse up -d     # the web UI on 127.0.0.1:4760
    docker compose --profile arbiter up -d   # optional: GPU leases on the model host

Or all at once: repeat `--profile <name>` for each in one `up -d`. The first start
builds the images and takes a few minutes. To pull prebuilt images
(`ghcr.io/tectum-ai/<service>`, one per release) instead of building, set
`COMPOSE_FILE=compose.yaml:compose.images.yaml` in `.env` and run `docker compose pull`
before `docker compose up -d --no-build` (`compose.images.yaml` says how to pin a
version). Log in to pulse with the gateway key (`TECTUM_GATEWAY_KEY` in `.env`). Then
check and ask:

    docker compose ps                        # every service should become healthy
    python3 -m venv ~/tectum-client && ~/tectum-client/bin/pip install "mcp>=1.12,<2"
    ~/tectum-client/bin/python examples/ask.py "Why is the sky blue?"

A question waits on a queue while the model server is away, and `ask.py` waits with it
(up to 15 minutes); `docker compose logs reason-worker` says what it is waiting for.

Edit `config/tectum.yaml`; changes are picked up without a restart. Core reads it as the
container user (uid 10001), so `config/` must be mode 0755 and `tectum.yaml` 0644.
`./tectum init` creates them that way and repairs them if they are not; keep secrets out of
that directory (they belong in `.env`). If core cannot read the file it still starts, logs
an error every few minutes with the fix, reports `config` under `degraded` in `/health`, and
every module that is then running on its defaults reports `config` too.

Two fetch settings worth knowing before a first deploy (details in
`modules/fetch/README.md`):

- `fetch.bias_labels`: `default` (the label table shipped with Tectum, empty today),
  `none` (no labels anywhere), or a path to a local JSON file layered over the default.
- `fetch.contact` / `fetch.contact_overrides`: an optional contact (name and email or url)
  added to the fetcher's User-Agent, globally or per source; none is sent by default.
  SEC EDGAR requires a declared name and email in the User-Agent and throttles or blocks
  requests without one, so give the EDGAR source (`sec.gov`) a dedicated alias address.

## Develop

    make test        # unit tests; needs no LAN, no GPU, no database
    make test-db     # grants, migrations and job queue against a throwaway Postgres
    make up          # docker compose -p tectum-dev --profile core up -d

## Docs

- `docs/INSTALL.md` - from a fresh host to one answered question (start here)
- `docs/CONFIG.md` - `./tectum init`, `./tectum setup` and `./tectum config`: the install paths, scripted installs, the `/setup` and `/settings` pages, changing settings
- `docs/DEPLOY.md` - everyday use: a production stack, reaching it, public access, backups
- `docs/LAN.md` - open LAN mode, calling modules from other machines, the edge listener
- `docs/SECRETS.md` - where secrets live, the sealed copy, rotation
- `docs/ARCHITECTURE.md` - how the parts fit
- `docs/MODULE_CONTRACT.md` - what every module must implement
- `docs/CORE.md` - core's HTTP API and the `tectum_common` library modules build on
- `docs/GATEWAY.md` - the MCP gateway: clients, keys, targets, limits
- `docs/CONNECTORS.md` - reaching services you already run: MCP servers, a NAS, Home Assistant, other model APIs
- `docs/ROADMAP.md` - work packages and their state
- `deploy/host/model-host/README.md` - optional pieces for the model host
- `CLAUDE.md` - rules for agents working in this repo

## Contributing, security, license

- `CONTRIBUTING.md` - setting up, making a change, the rules every module follows
- `SECURITY.md` - report a vulnerability privately, never in a public issue
- `CODE_OF_CONDUCT.md` - Contributor Covenant 2.1
- `LICENSE` - MIT
