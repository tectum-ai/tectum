# Rules for agents in this repo

This repository is public. These rules apply to any agent working in it, on any machine.
Rules that belong to one site or one machine (which compose project to use, what else
runs on the host and must be left alone) do not go here: they go in `CLAUDE.local.md`
next to this file, which is gitignored and which Claude Code reads as well. If that file
exists, read it and follow it too.

Read `docs/ARCHITECTURE.md` and `docs/MODULE_CONTRACT.md` before writing code.

## Workflow
- Every change, or group of related changes, gets its own branch: `feat/<wp>-<slug>`,
  `fix/<slug>`, `docs/<slug>`. Never commit to `main` directly.
- Push the branch to `origin` and stop. Do not merge; the owner or the coordinating
  session merges.
- Conventional commits (`feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`).
- Editor is vim. Never nano.
- Take one work package from `docs/ROADMAP.md`. Mark it `in progress (<branch>)` in
  your first commit and `done` in your last. Do not start a second one.

## Robustness (the owner's top priority)
- A module must start, and stay up, when its dependencies are down. Degrade and
  report it in `/health`; never crash-loop.
- Fail at boot, with the variable named, on a missing required setting.
- Every network call has a timeout. Every retry has a cap and backoff.
- Every container has a healthcheck, `restart: unless-stopped`, and log rotation.
- No module may assume the GPU host is on. GPU work goes on the queue and waits.
- Tests run with no LAN and no GPU (mock transports). `make test` must pass before push.

## Secrets
- Never print, log, commit, or paste a secret value. Not in chat, not in a commit
  message, not in a test fixture.
- Secrets come from the environment only. `.env` is gitignored; `.env.example`
  holds names and comments, never values.
- When a credential must be created or rotated, write a script the owner runs
  locally and list any manual steps. Do not generate values into the terminal.
- On a host set up with `deploy/host/model-host/vault-setup.sh`, credentials come from the
  vault through `tectum-secret` (`list` for names, `get ITEM [FIELD]` for one value,
  `env COLLECTION --out FILE` for a service). Use a value only inside a command
  substitution, a pipe or a 0600 file: never echo it, and never let it reach chat,
  logs, test output or git. If a needed item is missing, ask the owner to add it to
  the vault; do not ask for the value in chat.

## Originality
- All code here is original. `_ref/` (gitignored) may hold earlier private code to
  read for behaviour; port the behaviour, rewrite the code, and never copy
  third-party code.
- No hard-coded hostnames, IPs, usernames, or site names, in code, tests, docs or
  this file. Everything site-specific lives in `config/tectum.yaml`, `.env` or
  `CLAUDE.local.md`, none of which is tracked. `make test` checks this.

## Dev environment
- Run a development stack under its own compose project name
  (`docker compose -p <project>`; the Makefile's `COMPOSE` variable sets the default)
  and keep to it. Throwaway projects for tests are created and removed by the
  Makefile targets that use them.
- The host you work on may run other things. Do not stop, restart, reconfigure or
  write to any container, service or volume outside your own compose project.
  Reading from them is fine.
- Model servers are shared: use the models that are there. Do not pull, delete or
  unload models unless the owner asks.
