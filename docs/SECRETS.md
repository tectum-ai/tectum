# Secrets

Tectum reads its secrets from one plain file, `.env` (mode 600; it lives in `secrets/`,
mode 700, and the checkout's `.env` is a link to it: `docs/CONFIG.md`), written by
`./tectum init`: a strong random value per credential, made for this install
(`secrets.token_urlsafe`), never a shared or default one. Every service refuses to start
on an empty or placeholder secret and says to run `./tectum init`. That is all it needs. Everything else on this page is optional: an encrypted copy that can
live in git (SOPS + age), and replacing a secret (rotation).

No command here prints a secret value, and none puts one on a command line.

## Where each secret lives and what reads it

| Secret | File | Read by | What it is |
|---|---|---|---|
| `TECTUM_ROOT_KEY` | `.env` | core only | Signs tokens addressed to core; also core's admin key |
| `TECTUM_DB_PASSWORD` | `.env` | db, core | Postgres superuser password. Core uses it to create each module's role and schema |
| `TECTUM_GATEWAY_KEY` | `.env` | gateway only | The master key a client presents to the gateway |
| `TECTUM_SECRET_<MODULE>` | `.env` | that module, and core | The module's one secret: what it shows core to get tokens, its database password, and the source of the key that verifies tokens addressed to it |
| `GATEWAY_KEY_<LABEL>` | `.env.gateway` | gateway only | A scoped client key (`./tectum init --gateway-key <label>`) |
| other variables you add | `.env.gateway` | gateway only | Credentials for external targets that `tectum.yaml` names by variable |
| the age key | outside the repository | you, `sops` | Opens the sealed copies. Only needed if you use them |

`config/tectum.yaml` holds no secrets. It must stay readable by core's container user
(`config/` 0755, the file 0644); `./tectum init` sets that, whatever your umask.

Compose gives each service only its own variables, by name. `.env`, `.env.gateway` and
anything else matching `.env.*` are ignored by git, except `.env.example` (names only)
and the sealed `.env.sops` / `.env.gateway.sops`. `make test` checks this, and checks
that no tracked file holds anything shaped like a secret: with its own patterns always,
and with `gitleaks` as well when that is installed.

## From a vault (model host)

A host can read credentials from a Bitwarden-compatible vault instead of having them
typed in: `deploy/host/model-host/vault-setup.sh` sets it up once, and
`sudo tectum-secret env <collection> --out FILE` renders an environment file from a
collection. See `deploy/host/model-host/README.md`, "Secrets from the vault".

## An encrypted copy in git (optional)

Needs the `sops` and `age` programs (both are in most package managers) on the machine
where you run these. Without them, skip this section.

    ./tectum secrets init     # once: an age key at ~/.config/tectum/age.key
    ./tectum secrets seal     # .env -> .env.sops, .env.gateway -> .env.gateway.sops
    git add .env.sops .env.gateway.sops && git commit
    ./tectum secrets open     # on another machine, or after a loss: back to .env

- The key is created **outside** the repository: `$XDG_CONFIG_HOME/tectum/age.key`
  (normally `~/.config/tectum/age.key`), or `$TECTUM_AGE_KEY_FILE`, or `--key-file`. A
  path inside the repository is refused. An existing key is never overwritten.
- The sealed files hold no plain values (comments are encrypted too). The plain `.env`
  stays where it is and stays ignored; Tectum only ever reads the plain one.
- SOPS does not keep blank lines, so an opened file has the same names, values and
  comments as the one that was sealed, without the empty lines between them.
- `open` will not replace a plain file whose settings differ from the sealed copy unless
  you say `--force`, and then keeps what it replaced as `.env.prev`.
- After changing `.env` (a rotation, a new module, a new key), seal again. `rotate`
  reminds you.

### Back up the age key

The key file is the only thing that opens the sealed copies. If it is lost, they are
lost; nobody can recover them, and that is the point of encrypting them.

- Copy `~/.config/tectum/age.key` to at least one place that is not this machine and
  not this repository: a password manager, an encrypted USB stick, a printed copy in a
  safe. It is two lines of text.
- Do not put it in the same git remote, backup set or cloud folder as the sealed files.
- Losing the key does not stop a running Tectum: the plain `.env` is still there. Make a
  new key (move the old file away first) and `seal` again.
- If the key may have been copied by someone else, treat every secret as known: make a
  new key, rotate every secret (below), seal again, and remove the old sealed files from
  the remote's history if you can.

## Replacing a secret

    ./tectum secrets rotate fetch              # a module's secret
    ./tectum secrets rotate module gateway     # the gateway module's own secret
    ./tectum secrets rotate root               # TECTUM_ROOT_KEY
    ./tectum secrets rotate db                 # TECTUM_DB_PASSWORD, then finish-db
    ./tectum secrets rotate gateway            # TECTUM_GATEWAY_KEY, the master client key
    ./tectum secrets rotate gateway-key reader # one scoped client key

It writes a new random value, prints which services to restart and in which order, and
keeps the previous file beside it as `secrets/.env.prev` (or `secrets/.env.gateway.prev`).
The gateway's `/settings` page (master key; `docs/CONFIG.md`) does the same from a
browser: a Rotate button per secret, the same `.prev` file, the same restart steps, and
no value shown.

| Rotated | Restart, in order | What stops working meanwhile | Recovers by |
|---|---|---|---|
| A module's secret | 1. core, 2. the module (and its workers) | After step 1 the old secret is refused: no new database connection, no new token. The module that is still running does not notice at once: it carries on with its open connections and its current token (up to 5 minutes), then reports `db` and `core` under `degraded`. Tokens other modules hold for it become invalid | Core sets the module's database password to the new secret when it starts. Step 2 brings the module up on the new secret; do it straight after step 1. Callers fail once, then fetch a new token |
| `root` | core | Tokens addressed to core | Every module asks for a new token at its next heartbeat (30 s). Anything of yours that used the root key as core's admin key needs the new value |
| `gateway` | gateway | Every client using the master key gets `401` | Give those clients the new key (read it from `.env` yourself) |
| `gateway-key <label>` | gateway | The one client using that key gets `401` | Give that client the new key (from `.env.gateway`) |
| `db` | 1. core (`--no-deps`), 2. `./tectum secrets finish-db`, 3. core again | Nothing: the database keeps the old password until core changes it at step 1 | See below |

Add the `--profile` options you normally start the stack with, for example
`docker compose --profile core --profile fetch up -d core`. Compose recreates a service
when one of its variables changed, so `up -d <service>` is enough.

**To undo a rotation**: `mv secrets/.env.prev secrets/.env` (or the `.env.gateway` pair) and run the same
restarts. Once everything is back up after a rotation, delete the `.prev` file: it holds
the old values in plain text.

**If a module stays `degraded` after its secret was rotated**: core was not restarted
first, or was restarted before `.env` changed. Run step 1 again, then step 2.

**The database superuser password** (`rotate db`) works differently, because Postgres
takes `POSTGRES_PASSWORD` only when its volume is first created: a new value in `.env`
alone would lock core out. So the old value is kept in `.env` as
`TECTUM_DB_PASSWORD_PREVIOUS`, which compose gives to core only. When core starts and
the database refuses the new password, core logs in once with the previous one and sets
the new one (sent as a SCRAM verifier: the password itself never reaches the server or
its logs), and logs `database superuser password changed`. Then:

1. `docker compose up -d --no-deps core`. Check core's `/health`: no `db` under `degraded`.
2. `./tectum secrets finish-db` removes the previous value from `.env`.
3. `docker compose up -d --no-deps core` again, so it no longer holds the old one.

Only core uses this password; no module needs a restart, and the db container does not
either (`--no-deps`; if it is recreated later that is harmless). A second `rotate db`
before `finish-db` is refused, since it would throw away the only password that still
works. If `finish-db` was run before core had made the change, the old password is in
`.env.prev`.

## If `.env` is lost

- With a sealed copy and the age key: `./tectum secrets open`.
- Without: `./tectum init` makes new secrets, but the database still has the old
  superuser password, so core cannot log in. Either restore `.env` from a backup, or set
  the new password from inside the db container (`docker compose exec db psql -U tectum
  -d tectum`, then `\password tectum`, which asks for it and sends it hashed), or, if
  the data may go, remove the database volume and start again.
