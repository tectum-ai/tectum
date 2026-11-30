# Contributing to Tectum

Thanks for helping. Bug reports, docs fixes and pull requests are all welcome. Before
a larger change, open an issue to talk it through: it saves rework on both sides.

By contributing, you agree that your contribution is licensed under the MIT license
(`LICENSE`), the same as the rest of the project. Everyone taking part follows the
`CODE_OF_CONDUCT.md`. Security problems go through `SECURITY.md`, never a public issue.

## Getting set up

You need Python 3.11 or later, `make`, `git`, and Docker with the Compose plugin for
the database tests and for running the stack.

    make test        # unit tests: no LAN, no GPU, no database; builds .venv on first run
    make test-db     # migrations, grants and the job queue against a throwaway Postgres
    make up          # a development stack under its own compose project (tectum-dev)

`make -B venv` rebuilds the virtualenv after a dependency change. `docs/INSTALL.md`
runs the whole stack from scratch.

Read `docs/ARCHITECTURE.md` and `docs/MODULE_CONTRACT.md` before changing a module or
adding one.

## Making a change

- **One branch per change**: `feat/<slug>`, `fix/<slug>`, `docs/<slug>`, `chore/<slug>`.
- **Conventional commits**: `feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`.
- **`make test` passes** before you push, and new behaviour comes with tests. Tests use
  mock transports: no test may need a LAN, a GPU or a model server.
- **Docs move with the code.** A new setting is in `tectum.example.yaml` with a comment,
  and in the module's README.

## What every module must do

These are the project's priorities (`CLAUDE.md` has the full list):

- Start, and stay up, when its dependencies are down. Degrade and report it on
  `/health`; never crash-loop.
- Fail at boot, naming the variable, when a required setting is missing.
- Give every network call a timeout, and every retry a cap and backoff.
- Never assume the GPU host is on: GPU work waits on the queue.

## No secrets, no site data

- **Secrets** come from the environment only. Never put a value in a commit, a test
  fixture, an issue or a log line. `.env.example` holds names, never values.
- **Site data**: no real hostnames, IP addresses, user names or site names in code,
  tests or docs. Use placeholders: `*.example` host names, and the documentation
  address ranges `192.0.2.0/24`, `198.51.100.0/24` and `203.0.113.0/24`. `make test`
  checks this. To have it also look for your own site's names, list them one per line
  in `.site-terms` (gitignored) or in `TECTUM_SITE_TERMS` (comma separated).

## Pull requests

- Describe what changed and why, and how you tested it.
- Keep a pull request to one change. Small ones are reviewed faster.
- A maintainer may push small fixes to your branch before merging, and will say so.

## Agents

If you use a coding agent, point it at `CLAUDE.md`: it holds the same rules, written
for agents.
