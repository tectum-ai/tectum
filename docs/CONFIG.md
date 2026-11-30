# Settings and secrets: `./tectum init`, `./tectum setup` and `./tectum config`

Tectum keeps two files:

| File | Holds | Mode | Written by |
|---|---|---|---|
| `config/tectum.yaml` | every setting, no secrets | 0644 (core reads it as another user) | `./tectum init`, `./tectum config set`, you |
| `.env` | secrets only | 0600 | `./tectum init`, `./tectum secrets rotate` |

`.env` (and `.env.gateway`, the scoped client keys) live in `secrets/` (mode 700); the
checkout's `.env` and `.env.gateway` are symlinks to them, which compose follows. That
way the gateway can be given `config/` and `secrets/` and nothing else of the checkout.
`./tectum init` and `./tectum setup` set this up, and move a plain `.env` from an older
install into `secrets/` unchanged. Every Tectum writer writes through the link; edit
`secrets/.env` itself if a tool of yours would replace the link with a file.

Every reader and writer of these files goes through one library,
`tectum_common.siteconfig`: the CLI, core (which serves the settings to every module),
the gateway's `/setup` and `/settings` pages. A file edited by hand, by the CLI or by a form is read and
written the same way. Writing is round-trip: comments, key order, quoting, indentation
and keys Tectum does not know all survive a change. Only the value that changed is
different.

## First run

Casual: take every default, answer nothing.

    ./tectum init --defaults

Tinkerer: answer each first-run question; each default is already filled in.

    ./tectum init

| Question | Default | Where it goes |
|---|---|---|
| A name for this install | `my-tectum` | `site.name` |
| Time zone | the host's, else `UTC` | `site.timezone` |
| Parts to start | gateway reason fetch memory sense pulse search (add `arbiter` on the model host) | `COMPOSE_PROFILES` in `.env` |
| Reachable from other machines? | `none` | `TECTUM_LAN`, `TECTUM_BIND` in `.env` |
| Model server kind | `ollama` | `models.endpoints[0].kind` |
| Model server URL | `http://host.docker.internal:11434` | `models.endpoints[0].url` |
| Embedding model | `nomic-embed-text` | `models.embed.model`, `memory.embed.model` |
| Models that each answer | empty: picked automatically | `models.contributors` |
| Model that writes the answer | empty: picked automatically | `models.synthesis` |
| GPU memory, all cards / largest card | 24 / 24 GB | `models.gpu_total_gb`, `models.gpu_card_gb` |
| How much Tectum may use at once | 24 GB | `models.vram_budget_gb` |
| Largest model Tectum may use | 16 GB | `models.max_model_gb` |

Pressing Enter at every question gives exactly what `--defaults` gives.

Every shipped module gets its secret either way, because compose checks every service's
variables even for parts that are not started. The parts to start are saved as
`COMPOSE_PROFILES` in `.env`, so afterwards a plain `docker compose up -d` starts exactly
those (`--profile` on the command line still overrides it). `COMPOSE_FILE` is written
too: `compose.yaml`, plus `compose.gpu.yaml` when this host has an NVIDIA GPU and the
NVIDIA container toolkit (`TECTUM_HOST_GPU=nvidia|none` overrides the detection). Run on
an existing install, init adds either line only when it is missing and never changes
one that is set; for an install made before init wrote `COMPOSE_PROFILES`, it is all the
default parts, plus arbiter on a GPU host. An answer that
is not valid is refused on the spot with the reason, and the question is asked again.

"Reachable from other machines" chooses between `none` (this host only, `127.0.0.1`: the
default), `keyed` (every address, every call needs a key) and `open` (every address, no
key on the LAN: `docs/LAN.md`). `./tectum lan` changes it later.

### Secrets

Every credential gets its own strong random value, made on this machine for this
install: 32 random bytes from `secrets.token_urlsafe`, 43 characters. There is no shared
or default password anywhere. `./tectum init` says once where the secrets are, and never
prints one. Log in to pulse, and call the gateway, with `TECTUM_GATEWAY_KEY` from `.env`.

Every service refuses to start on an empty or placeholder secret (`changeme`,
`password`, `<your secret>`, one repeated character, anything under 16 characters, ...),
naming the variable and saying to run `./tectum init`. The value is never in the message.

### Running it again

Safe at any time:

- A real secret is never replaced. An empty value or a placeholder is. If
  `TECTUM_DB_PASSWORD` was a placeholder and the database already ran with it, finish
  with `./tectum secrets finish-db` (`docs/SECRETS.md`).
- An existing `config/tectum.yaml` is kept, and no question is asked. `--force` starts
  it over from the example, after copying the old one to `tectum.yaml.bak-<time>`
  beside it. `--force` never replaces a secret.
- `./tectum init weather` adds a secret for a new module.
- `./tectum init --gateway-key reader` adds a scoped client key to `.env.gateway`.

### Scripted installs

Two ways, which can be combined:

    # flags: --set applies after the defaults (or the answers), through the same checks
    ./tectum init --defaults --lan keyed \
        --set site.name=lab \
        --set "models.endpoints[0].url=http://gpu.example:11434" \
        --set "models.contributors=[qwen3:8b, gemma3:12b, phi4]"

    # answers on stdin, one per line, in the order of the table above; an empty line,
    # or the end of input, takes the default
    printf 'lab\nEurope/Berlin\n\nkeyed\n' | ./tectum init

Nothing is written unless every answer and every `--set` is valid.

`--env-file PATH` writes the secrets elsewhere and leaves `config/tectum.yaml` alone, as
for a second stack or a CI run; add `--config-file PATH` to write settings there too.

## First run in a browser: `./tectum setup` and `/setup`

    ./tectum setup                     # http://127.0.0.1:4710/setup, this host only
    ./tectum setup --bind 0.0.0.0      # reachable from the LAN, with the setup code
    ./tectum setup --no-start          # do not start the stack afterwards

`./tectum setup` runs the gateway image alone in setup mode (`compose.setup.yaml`; it
needs no secret, since there are none yet), waits until the form is saved, then starts
the stack with `docker compose up -d --build`. The form is `./tectum init` as a page:

- **The same questions and defaults**, every one pre-filled (the table above), checked by
  the same code (`tectum_common.firstrun`, which the CLI runs too). A wrong answer is
  shown beside its field and nothing is written. Saving the form untouched writes exactly
  what `./tectum init --defaults` writes (a test compares the two files).
- **The same files**, written through `siteconfig`: `config/tectum.yaml` from the
  example, and `.env` with every secret. If `config/tectum.yaml` already exists it is
  kept, as the CLI keeps it, and the form asks only the parts to start and the network.
- **Secrets stay on the server.** They are generated there; the page says once how many
  were saved to `.env` (mode 600) and shows none, then or ever.
- **The owner.** `.env` records `TECTUM_UID` and `TECTUM_GID`, the owner of the checkout
  (`./tectum init` records them too), so the files stay yours and the gateway can save
  `/settings` as you.

**Who may use it.** `/setup` exists only while Tectum is not configured: no
`config/tectum.yaml`, or a secret compose needs is missing or a placeholder. Once saved,
every `/setup` path answers 404, the same as a path that does not exist, and the
setup container stops. While it is open:

- From **this host** it needs no code: the request must come from loopback (in the setup
  container, from the docker host itself, which counts only while the port is published
  on loopback, the default), name a loopback host in `Host` (so a web page elsewhere
  cannot reach it by DNS rebinding), and carry no proxy header (`X-Forwarded-For`,
  `Forwarded`, ...: a reverse proxy could be forwarding someone else).
- From **anywhere else** it needs the setup code printed in the gateway's log
  (`setup code ABCD-EFGH-JKLM`), as the form field `setup_code` or the header
  `X-Tectum-Setup-Code`. A code is single use, expires 30 minutes after it is printed
  (a new one is printed when the next request finds it expired), is compared in constant
  time, and wrong codes are throttled (10 a minute, for everyone together). Presenting
  it opens a session (an HttpOnly, SameSite=Strict cookie on `/setup`, 30 minutes).
- Every form post carries a CSRF token, and a cross-origin `Origin` is refused. The
  pages are plain HTML with no script and nothing loaded from elsewhere
  (`Content-Security-Policy: default-src 'none'`), so they work offline.

Scripted, without a browser (`@` written `%40`):

    curl -H "X-Tectum-Setup-Code: ABCD-EFGH-JKLM" \
         --data 'site.name=lab&%40lan=keyed&models.gpu_card_gb=12' http://HOST:4710/setup

## Settings in a browser: `/settings`

`http://127.0.0.1:4710/settings` on the gateway (its LAN listener; never the edge
listener). It needs the master key, `TECTUM_GATEWAY_KEY`, in either LAN mode: a scoped
key is refused, and so is an open-LAN caller without the key, since this page can change
everything. A browser logs in once (an 8-hour session cookie); a script sends
`Authorization: Bearer <key>` and needs no CSRF token.

- It shows the first-run settings with their current values, and a field for any other
  setting (dotted, as for `config set`). Only what you change is written, through the
  checks of `./tectum config set` (a typo or a value that adds an error is refused,
  nothing written) and `siteconfig`'s round-trip writer: comments, order, quoting and
  keys Tectum does not know all survive. If the file changed since the page was loaded
  (by hand, say), nothing is written and the page shows the file as it now is.
- **Secrets can be rotated, not viewed.** Each secret in `.env` (and each scoped key in
  `.env.gateway`) has a Rotate button: a new value is written, the previous file kept as
  `secrets/.env.prev` (mode 600), and the page lists what to restart, in order, as
  `./tectum secrets rotate` does. The database password keeps the old value as
  `TECTUM_DB_PASSWORD_PREVIOUS` until `./tectum secrets finish-db`.

For this the gateway is given, read-write, exactly the two directories these pages
write: `config/` (tectum.yaml) and `secrets/` (`.env`, `.env.gateway`), both under
`/site`, plus the two example files read-only. Directories, not single files, so
tectum.yaml and .env are still replaced atomically by rename, and changes made on the
host are seen at once. The rest of the checkout (the code, the compose files) is not
mounted, so a compromised gateway cannot change what runs; `tests/test_compose_mounts.py`
holds compose.yaml to that. The gateway runs as `TECTUM_UID:TECTUM_GID`, the owner of the
checkout. An install from before this needs `./tectum init` once (it moves `.env` into
`secrets/`, adds those two values and changes nothing else), then
`docker compose up -d gateway`: until then compose cannot start the gateway, because
`secrets/` does not exist.

## Changing settings

    ./tectum config check                    # valid settings? usable secrets?
    ./tectum config get models.gpu_card_gb
    ./tectum config set models.gpu_card_gb=12 reason.grounding=always
    ./tectum config set "models.contributors=[qwen3:8b, gemma3:12b]"
    ./tectum config set "models.endpoints[1]={name: big, kind: openai, url: http://big.example:8000/v1}"

Keys are dotted; a list item is `[n]` or `.n` (quote a key with `[n]` in it, so the shell leaves it alone). A value is read as YAML would read it
(`12`, `0.8`, `true`, `[a, b]`, `{k: v}`), except that a setting the schema says is
text stays text as written (`site.name=007`). A change that would make the file invalid,
or names a setting that does not exist (a typo), is refused and nothing is written;
`--force` writes it anyway. Core picks every change up without a restart.

`config check` lists each problem with its line, the setting and what is wanted, for
example:

    config/tectum.yaml: error: line 21: models.gpu_card_gb: must be a number, not the text "big"
    config/tectum.yaml: warning: line 215: gateway.rate_limit_rpn: is not a known setting; it is kept, and ignored (did you mean `rate_limit_rpm`?)
    .env: error: TECTUM_SECRET_FETCH is a placeholder, not a secret: run ./tectum init

Unknown keys are warnings, never errors: they are kept, so notes or settings for a
module Tectum does not ship survive. Core serves a file with errors anyway (each module
keeps its defaults for what it cannot use) and reports `config` under `degraded` on
`/health`, with the same advice.

## The schema

`common/tectum_common/config.schema.json` is the one schema for `tectum.yaml`. It is
generated from where each section is read: core's and the gateway's manifests and
every module's own settings model. Only `site` and `models` are written out by hand, in
the generator. After changing a setting:

    .venv/bin/python scripts/config-schema.py

`make test` fails while the file is out of date, and checks that `tectum.example.yaml`
is valid with no warnings.

## Where `./tectum init` runs

`./tectum` is a POSIX shell script. `init` and `config` run the Python CLI
(`tectum_common.cli`), from the first of:

1. this checkout's dev venv (`make venv`);
2. a host `python3` (3.11 or later) that has `ruamel.yaml`;
3. docker: a small image built once from `common/cli.Dockerfile` (under a minute), with
   the checkout mounted. Files it writes belong to you.

The venv and the host `python3` are used only if they really can run it: `./tectum`
first imports `ruamel.yaml` and `tectum_common` with them, and checks that the
`tectum_common` is this checkout's. A venv that fails (built before a dependency was
added, or for another checkout) is skipped with the reason and the fix
(`rm -f .venv/.installed && make venv`), and the next one is tried.
`TECTUM_CLI=venv|host|docker` picks one; then a failing choice is an error that says why. The other commands (`secrets`, `lan`) need only
the shell.
