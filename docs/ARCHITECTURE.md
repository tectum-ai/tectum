# Architecture

## Principles
1. **One of each.** One repo, one compose file, one config file (`tectum.yaml`), one
   secrets file (`.env`), one database.
2. **Everything is a service.** Each module has a port, a health endpoint, metrics,
   a manifest, and an MCP surface. Anything on the network can reuse it.
3. **Always-on parts need no GPU.** Core, db, gateway, fetch, memory, sense and pulse
   run on any small always-on host. Only `reason` needs models, and it queues work
   when the model host is off.
4. **LAN-first, closed by default.** Modules bind to the compose network. Only the
   gateway and pulse publish ports. Module-to-module calls carry a core-issued token.
   The only path from outside the LAN is a tunnel in front of the gateway.
5. **Least privilege.** Each service gets only the variables it needs. Only core holds
   the root key and the database superuser password; a module holds one secret of its
   own, which lets it be itself and nothing more.

## Parts

    clients (Claude, Hermes, Open WebUI, any MCP client)
                         |
                     gateway :4710   one MCP endpoint, call log, rate limit, breaker
                         |
       +---------+-------+-------+----------+
     reason    fetch   memory   sense    external MCPs (UniFi, Synology, Home Assistant ...)
       |         |        |        |
       +---------+--------+--------+
                         |
            core :4700  +  db (Postgres 17 + pgvector)
                         |
                      pulse :4760   status, analytics, config UI

### core
Registry (who is running, where, healthy or not), config API (serves each module its
section of `tectum.yaml`, with named model endpoints resolved), token issuing, and
database provisioning. Core has no MCP surface.

**Tokens.** A module presents its own secret to core and receives a short-lived HS256
token for its own identity (`sub`), addressed to one target module (`aud`). The token
is signed with a key derived from the *target's* secret, so the target verifies it
locally, with core down, and a token for one module is useless at another. A module
that is compromised can impersonate only itself. Tokens addressed to core are signed
from `TECTUM_ROOT_KEY`, which is also core's admin key and never leaves core.

**Provisioning.** At boot, and again whenever the database comes back, core applies its
migrations and then, for every enabled module (one whose secret core has been given),
creates or updates a role and a schema named `tectum_<module>` with the module secret
as the password. It is idempotent and takes an advisory lock, so several things
booting at once is safe. The password is sent to Postgres already hashed
(SCRAM-SHA-256), so it cannot appear in a server log.

### db
One Postgres with pgvector. Each module owns the schema `tectum_<module>` through the
role of the same name and can reach nothing else, except in `core`: `SELECT, INSERT,
UPDATE` on `jobs` and `SELECT, INSERT` on `migrations`. The `tectum_` prefix keeps
module names clear of SQL reserved words (`fetch`). Shared tables live in `core`:
`services`, `jobs`, `call_log`, `migrations`. Each module applies its own migrations
at boot.

### Job queue
`core.jobs`, claimed with `FOR UPDATE SKIP LOCKED`. No broker to run. Workers are
stateless: `docker compose up -d --scale fetch-worker=6`. A job names the capability
it needs (`cpu`, `gpu`); GPU jobs stay queued until a GPU worker registers.

States: `queued`, `running`, `done`, `failed`, `dead`. `failed` means a retry cannot fix
it; `dead` means retries ran out. A retry is not a state: the job goes back to `queued`
with `run_after` in the future. A job that spawns children stays `running` until they
have all finished, and no generic reaper may reclaim it: reapers only return childless
`running` jobs whose worker went silent. Details in `docs/MODULE_CONTRACT.md` section 9.

### reason: what "bias control" means here
For each question the module stores every model's raw answer, then computes and
stores, per run:
- pairwise semantic similarity between answers (embedding cosine),
- claim-level agreement: claims extracted from each answer, clustered, each marked
  `consensus`, `majority`, `contested`, or `solo` with the models that made it,
- per-model drift: how far each model sits from the group centroid, tracked over time.
Synthesis is written from the claim table, not from raw answers, and cites which
models backed each claim. Divergence is data in the database, not a prompt.

### Model lineup
`tectum.yaml` lists model endpoints (any OpenAI-compatible or Ollama API), the models
to use on them, and limits. The model host is assumed to be shared with other work,
so every module follows the same rules (`tectum_common.modelguard`): only models
named in the configuration are used, a named model above `models.max_model_gb` is
refused unless its entry allows it, and every Ollama request carries
`models.keep_alive` so Tectum's models leave again. `reason` plans which contributors
run in parallel and which in sequence so a batch fits `models.vram_budget_gb`, and
before each batch reads what the host has resident: a load that would not fit within
`models.gpu_total_gb` beside the rest is not attempted, and the run waits on the queue.

### arbiter: being a good citizen on the model host
Image generation, agents and other programs use the same cards. The `arbiter` module
(optional, meant to run on the model host) looks at the cards, the model server and an
image-generation queue, read-only, and keeps a queue of leases: a module asks for the
host before it loads a model and is told "go ahead" or "busy: who, why, about how long,
and your place in line". Running work is never killed, another program's model is never
unloaded (except one that was loaded partly into system RAM, which slows every user of
the host), and anything waiting says why in one shape (`docs/MODULE_CONTRACT.md` section
10). Without an arbiter the modules fall back to the check above.

## Configuration
- `tectum.yaml`: everything non-secret. Read by core, served to modules. One schema
  covers the whole file, and one library (`tectum_common.siteconfig`) reads, checks and
  writes it for core, the modules and the CLI, keeping comments and unknown keys
  (`docs/CONFIG.md`).
- `.env`: secrets only (mode 600), written by `./tectum init`: the root key, the database
  superuser password, the gateway client key, and one secret per module, each a strong
  random value made for this install. It never prints a value and never replaces a real
  one; every service refuses to start on an empty or placeholder secret. Compose passes each
  service only its own variables. Optionally an encrypted copy (SOPS + age) can live in
  git, and any secret can be replaced with one command: `docs/SECRETS.md`.

## Health
`/health` answers `200` when a module is working, degraded or not, and `503` only when
it cannot do its job at all. Nothing restarts a container for being unhealthy and
nothing waits on another service being healthy, so a dependency being down can never
turn into a restart loop.

## Encryption
- At rest: database volume on an encrypted volume (documented per platform); SOPS
  for secrets in git.
- In transit: the compose network is private; anything published goes through the
  bundled reverse proxy with TLS (bring a cert or use the internal CA).
