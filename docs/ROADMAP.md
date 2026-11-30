# Roadmap

State is one of: `open`, `in progress (<branch>)`, `done`.
Every module listed in the README is built; this table is the history of how, and what
is next. Some modules re-implement the behaviour of earlier private prototypes; none of
their code is in this repository.

| WP | What | Depends on | State |
|---|---|---|---|
| 00 | Scaffold: docs, compose, core schema | - | done |
| 01 | `core` service: registry, config API, token issue/verify, migrations runner, shared `tectum_common` lib (health/metrics/manifest/heartbeat/auth helpers), `make test`, CI workflow | 00 | done |
| 01b | Contract v0.1: per-module secrets and `tectum init`, role/schema provisioning, per-service env, model endpoint resolution, job helpers, MCP server helper in `tectum_common` | 01 | done |
| 01c | Core follow-ups: call-log API (write for the gateway, read + summary for pulse), row-level security on `core.migrations`, finished-jobs pruner, heartbeat-file healthcheck for portless workers, `ash` run of `tectum init` | 01b | done |
| 02 | `fetch`: the fetcher (intent optimizer, rss/web/wiki fetchers, context assembler) on the job queue with scalable `fetch-worker`; per-source rate limits; sanitization of fetched text | 00 (contract only) | done |
| 03 | `memory`: embed + store + recall, TTL by intent, delete endpoint, browse API | 01 | done |
| 04 | `reason`: quorum fan-out, VRAM-aware planning, divergence scoring and storage, synthesis from claim table | 01, 03 | done |
| 05 | `gateway`: the MCP gateway as a module; registry-driven (modules auto-appear); call log to `core.call_log`; fix auth to return 401 + `WWW-Authenticate` | 01 | done |
| INT-1 | First integration (`integration/m1`): fetch, memory, reason and gateway merged; one queue and one pool implementation in `tectum_common`; config directory mount; memory task prefixes; reason store policy and default grounding; Crawl-delay; runs retention; CI runs database tests where docker exists | 02-05 | done |
| INT-1b | Second integration pass (`integration/m1`): sense merged; manifest `endpoints`; drift history outlives runs retention; auto grounding skips logs and network questions; agent rules made generic; CI database tests in their own compose project | 07, INT-1 | done |
| 06 | `pulse`: status, call analytics, divergence views, memory browser, config forms from `config_schema` | 01, 05 | done |
| 06b | `pulse` on the integrated stack: rebase, `manifest.endpoints` from the registry, GPU arbiter page and busy banner, module README, live check against every module | 06, INT-1b | done |
| 07 | `sense`: syslog/event intake as a module writing to its own schema | 01 | done |
| 12 | `arbiter`: a module for the model host that shows what holds the GPUs and grants leases, so Tectum waits its turn and says why; the busy contract; per-client rules; lazy, one-at-a-time model runs | 04, INT-1b | done |
| 08 | Connectors: external targets of kind `mcp`, `rest`, `openapi`, `ssh`, `synology` and `homeassistant` (`docs/GATEWAY.md`, `docs/CONNECTORS.md`) | 05 | done |
| 09 | Secrets: optional SOPS + age sealed copy (`./tectum secrets init / seal / open`), rotation (`./tectum secrets rotate`), `docs/SECRETS.md`, a check that no tracked file holds a secret | 01 | done |
| 10 | Clean-network install test on a fresh host; fix everything a stranger would hit | 01-06 | done |
| 11 | Public release: license, `scripts/public-export.sh`, `docs/DEPLOY.md`, contributor files, README and roadmap matching what is built | 10 | in progress (chore/release-blockers) |
| 13 | Friendly LAN: every module answers the LAN with no key and no enrolment (`TECTUM_LAN=open`); the gateway's edge listener (4711) is the only tunnel target and requires Cloudflare Access; LAN ports refuse Cloudflare headers; discovery in core `/registry`; direct LAN calls in the call log; `docs/LAN.md` | 05, 09 | done |
| 14 | Model-host health: host units (ComfyUI as a system unit, Ollama limits, earlyoom), network watchdog (dry-run until enabled), read-only host agent, host control socket for the arbiter, ComfyUI `/free` before stop and start health check, partial-CPU model guard, LAN listeners on all addresses, pulse Hosts page; `deploy/host/model-host/` | 12, 13 | done |
| 15 | Vault secrets on the model host: `vault-setup.sh` (bw CLI, root-only credentials), `tectum-secret get / list / env` with a tmpfs session cache, tests with a fake `bw`, agent rule in `CLAUDE.md` | 14 | done |
| 16 | Reason model picker: every model found listed, never auto-selected; default contributors (configured, else the smallest that fit one GPU card, mixed families; logged), `reason.contributor_count` 1/3/5, separate synthesis default, `models.gpu_card_gb`, contributors one at a time; `GET /models/picker`; Ask form with chooser on pulse's Reason page | 04, 06 | done |
| 17 | First-run setup, phase 1: one config library (`tectum_common.siteconfig`) and one generated schema for `tectum.yaml`, round-trip writes that keep comments and unknown keys; `./tectum init` interactive or `--defaults`, strong per-install secrets, localhost unless LAN is chosen, `--force` with a backup; `./tectum config check / set / get`; services refuse empty or placeholder secrets; `docs/CONFIG.md` | 09, 13 | done |
| 18 | First-run setup, phase 2: a `/setup` wizard on the gateway that writes the same files through the same library | 17 | done |
| 19 | Model pool: several Ollama endpoints with a priority each; reason, memory and the picker route a model to the highest-priority healthy endpoint that has it (and fits its card), with fallback and a warning; endpoint health on pulse's Hosts page; leases only for the arbiter's own endpoint; `docs/MODEL_POOL.md` | 12, 14, 16 | done |

## Next

Open items, in no fixed order. Proposals are welcome (`CONTRIBUTING.md`).

- CI that runs on GitHub Actions as well as Forgejo Actions, with a secret scan.
- Published container images, so a first start does not build every image.
- `reason`'s `/health` reporting an unreachable model endpoint before a run needs it.
- `examples/ask.py` printing progress while a question waits.
