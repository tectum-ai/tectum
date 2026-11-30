# Security policy

## Reporting a vulnerability

Please report it privately, through a GitHub security advisory:
<https://github.com/tectum-ai/tectum/security/advisories/new>
(the repository's **Security** tab, then **Report a vulnerability**).

Do not open a public issue, pull request or discussion for it. Include what you found,
the version or commit, how to reproduce it, and what an attacker could do with it. Never
include a real secret, token or key, yours or anyone else's: describe it instead.

We aim to acknowledge a report within a week, and to agree a fix and a disclosure date
with you before anything is published. Credit is given in the advisory unless you would
rather not be named.

## Supported versions

Tectum is young. Fixes go into `main` and the latest release only.

## What is in scope

Anything in this repository, in particular:

- authentication and authorization: module tokens, gateway keys and their scopes, the
  pulse login, core's token issuing;
- the gateway's edge listener (`4711`) and its Cloudflare Access checks, and the refusal
  of tunnelled requests on every other port (`docs/LAN.md`);
- the fetcher's protections: private-address blocking, redirects, robots, sanitizing
  fetched text;
- external targets: the `ssh` allow-list, `homeassistant` domain allow-list, credentials
  read from the environment;
- secrets handling: `./tectum init`, `./tectum secrets`, `scripts/set-secret`, and the
  host scripts under `deploy/host/model-host/` (the host control socket, `tectum-secret`);
- anything that can make a module print, log or store a secret.

## What is not a vulnerability

- **Open LAN mode is keyless on purpose.** With `TECTUM_LAN=open`, anything on the LAN
  may call every module without a key (`docs/LAN.md`). A report that a LAN client can do
  so is expected behaviour; a way to reach that mode from outside the LAN, or through a
  tunnel, is in scope.
- Findings that need an attacker who already controls the host, its docker daemon, or
  `.env`.
- Denial of service by a client that holds a valid master key.
