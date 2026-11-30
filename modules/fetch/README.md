# fetch

Fetches real sources for a question and hands back sanitized text with provenance.
Port 4730. Two processes from one image: `fetch` (API) and `fetch-worker` (does the
fetching, any number of replicas).

    docker compose --profile core --profile fetch up -d --scale fetch-worker=6
    docker compose --profile search up -d        # optional: bundled web search

Built on `tectum_common` (`docs/CORE.md`): health, metrics, manifest, bearer auth,
registry heartbeat, config from core, migrations and the MCP endpoint come from there.
The API registers with its URL; each worker registers as a further instance of
`fetch` with `url: null` and `health.role: "worker"`.

## How a request flows

1. `POST /fetch {"query": ...}`. The intent optimizer classifies the query
   (`news | reference | direct | logs | network`) and expands it. It uses the model in
   `fetch.intent_model` when one is set and answers in time; otherwise a rule-based
   classifier. A model outage costs one timeout, then the model is skipped for
   `cooldown_s`.
2. One parent row (`fetch.request`) and one child row per source (`fetch.source`) go
   into `core.jobs` in a single transaction: one per RSS feed, one for the wiki, one
   for the web crawl. `direct` questions need no sources and finish at once.
3. Workers claim children with `FOR UPDATE SKIP LOCKED`, renew a lease while they
   work, and write each document to `tectum_fetch.documents` as it arrives.
4. When no child is queued or running, the context is assembled into
   `tectum_fetch.contexts` and the parent is closed: `done` if any source produced a result,
   `failed` if all of them failed.

## API

No token: `GET /health`, `GET /manifest`, `GET /metrics`.
Bearer token: `POST /fetch`, `GET /fetch/{id}`, `GET /fetch/{id}/context`,
`GET /fetch/{id}/documents`, `POST /classify`, `POST /mcp` (tools `fetch_sources`,
`fetch_status`).

## Limits that always apply

| What | Setting | Default |
|---|---|---|
| Requests per host, across all workers | `per_host_rps` | 1/s |
| Hard timeout per HTTP request | `http_timeout_s` | 15 s |
| HTTP retries (transient errors only), capped backoff | `http_retries` | 2 |
| Response body cap | `max_bytes` | 2 MB |
| Job attempts, exponential backoff capped at `job_backoff_cap_s` | `job_max_attempts` | 3 |
| Hard time limit per source job | request budget, at most `job_time_cap_s` | 900 s |
| Lease: a job whose worker died is reclaimed after | `lease_s` | 120 s |

Loopback, private and link-local addresses are refused, on every redirect hop,
unless `allow_private_hosts` is set or the host is in `private_host_allowlist`.
The name is resolved once, the answer is checked, and the connection is pinned to
that address (Host header and TLS server name stay the hostname), so a DNS answer
that changes between check and connect cannot steer a request inward.

## Web search

When a request brings no `seed_urls`, the crawl is seeded from a search backend:
`search_url` if set, otherwise the bundled SearXNG (compose profile `search`, JSON
API, compose network only). Fetch finds it by its service name; if it is not
running, the web source reports that and the other sources carry on.

## Retention

Workers delete requests older than `retention_days` (default 30; documents and
contexts go with them) and rate-limit rows idle for `host_gate_idle_s`. One worker
at a time, in batches. Rows in `core.jobs` belong to core and are not touched.

## Sanitization

Before anything is stored or returned: scripts, styles, markup, comments and hidden
elements are dropped; control, zero-width and bidi-override characters are removed;
text that reads as instructions to a model is recorded in `flags` and, with
`on_injection: redact` (default), removed. The assembled context fences every source
and states that the material is untrusted data. The scan is a heuristic: treat
fetched text as untrusted regardless.

## robots.txt

Crawled pages (seed URLs and links found from them) are checked against the site's
`robots.txt` before they are read, using the product token of `user_agent`
(`TectumFetch`). The file is fetched once per origin and remembered for
`robots_cache_s` (an hour). A missing file (4xx) allows everything; a server error
or no answer allows nothing until the next try, as RFC 9309 asks. Endpoints the
operator configured by hand (wiki API, search service, feeds) are not crawled pages
and are not checked. Switch: `obey_robots: false`.

`Crawl-delay` in the group that applies to the fetcher is honoured, up to
`crawl_delay_max_s` (10 s): requests to that host are then spaced at least that far
apart across all workers. It never makes fetching faster than `per_host_rps`; a site
asking for more than the cap gets the cap, and `0` ignores the directive. When the
delay makes a host's queue longer than `rate_wait_max_s`, the job goes back on the
queue (no attempt spent) rather than holding a worker. Whole seconds only.

## Bias labels

Each stored document carries a short label for its domain (`lean`, `unknown` when there
is none), and assembled contexts tag it `lean:<label>`. `fetch.bias_labels` picks where
labels come from:

| Value | Labels |
|---|---|
| `default` | the table shipped in `tectum_fetch/data/bias_labels.json` (empty: Tectum ships no opinion about any outlet) |
| `none` | none anywhere; `lean_map` is ignored too |
| a path to a `.json` file | that file layered over the default table |

A local file only needs the entries that differ: `{"labels": {"example.org": "center",
"example.net": null}}` adds or replaces `example.org` and removes `example.net`. Keys are
domains (subdomains match, the most specific domain wins); labels are at most 40
characters. A relative path is read from the config directory, which compose mounts
read-only at `/etc/tectum` in `fetch` and `fetch-worker`. The file is re-read when it
changes. A missing or invalid file is rejected as a whole and the default table is used;
the reason is logged and `/health` (API and worker heartbeat) lists `bias_labels` under
`degraded` with the reason in `problems.bias_labels`. `fetch.lean_map` applies last,
over whichever table is in effect. Labels already stored with older documents are not
rewritten.

## User-Agent and contact

Every request sends `user_agent` (`TectumFetch/<version>`), with no contact by default.
`contact: {name, email, url}` adds one to every request, as
`TectumFetch/0.2 (Name; email; url)`; a contact needs a name and an email or url.
`contact_overrides` replaces it per source: keys are a source type (`rss`, `web`,
`wiki`) or a domain (subdomains match; a domain beats a source type, and each redirect
hop uses its own host's contact). An empty entry `{}` sends no contact to that source.
The robots.txt product token stays `TectumFetch` either way.

SEC EDGAR (`sec.gov`) requires a declared name and email in the User-Agent of automated
requests and throttles or blocks requests without one. Give it a dedicated alias address
in `config/tectum.yaml` (untracked), never a real address in this repository:

    contact_overrides:
      sec.gov: {name: Your Name or Org, email: edgar-alias@your-domain.example}

## Database

Schema and role `tectum_fetch`, created by core. The module logs in with its module
secret and applies `migrations/` itself at boot (API and workers alike, whichever
starts first), recorded in `core.migrations`.

## Configuration

The `fetch:` section of `tectum.yaml`, served by core and re-read when the file
changes. Override any key with `TECTUM_FETCH__<KEY>`. The intent model names an
endpoint from `models.endpoints`: `intent_model: {endpoint: local, model: ...}`. The
model must be named; one larger than `models.max_model_gb` is refused and the rules
classify instead, unless `intent_model.allow_large` is set. Requests carry
`models.keep_alive`.
The only secret is `TECTUM_MODULE_SECRET` (`TECTUM_SECRET_FETCH` in `.env`, written
by `./tectum init`).

## Tests

`make test` (unit, no database) and `make test-db` (the queue, rate limit, workers
and the HTTP surface against a throwaway Postgres, with the role provisioned by
core's own code). `tectum_fetch/testing.py` holds the mock transport helpers; other
modules' tests may import them.
