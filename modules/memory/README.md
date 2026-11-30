# memory

Remembers answers under the question they answer and finds them again when a
similar question comes back. Port 4740, one process, built on `tectum_common`.

    docker compose --profile core --profile memory up -d

## How it works

- **Store** (`POST /memory`). The *question* is embedded and the answer is stored
  beside it, so a later question phrased differently lands near it. One entry per
  normalised question: storing the same question again replaces the answer.
- **TTL by intent.** `memory.ttl_days` decides how long an entry stays fresh:
  `direct` 365 days, `reference` 30, `news` 1, `logs`/`network` 0 (never stored).
  Expired entries are never recalled and are deleted by a background sweep.
- **Recall** (`POST /memory/recall`). Cosine similarity over pgvector; a hit needs
  `memory.hit_threshold` (0.90) or the `threshold` in the request. Every returned
  entry gets `hit_count + 1` and a new `last_used_at`.
- **Provenance.** `fetch_request_id` and `fetch_document_ids` point at the fetch
  module's records. They are plain ids: resolve them through fetch's API
  (`GET /fetch/{id}/documents`), never through SQL.

## When no embedding model is reachable

The model is optional and may live on a host that is off.

- **Store** still succeeds. The entry is saved without a vector and a job
  (`memory.embed`, capability `gpu`) is queued on `core.jobs`.
- **Recall** falls back to full-text matching on the stored questions (English
  stemming; an entry must contain `fulltext_min_coverage`, 60 %, of the query's
  terms). The reply says `mode: "fulltext"` and `degraded: true`.
- **Recovery.** When a model answers again, the module works through the queued
  jobs. A job that cannot run because the model is away is put back without
  spending an attempt. Entries embedded with a different model are re-queued,
  since vectors from two models cannot be compared.
- `/health` lists `embed` under `degraded` while a configured model is down.

The endpoint is `memory.embed: {endpoint: <name>, model: <model>}`; the name refers to
`models.endpoints` in `tectum.yaml` and core resolves it. The model must be named: none
is picked from what the endpoint has. One larger than `models.max_model_gb` is refused
(`/health` shows `embed: refused` and why) unless `memory.embed.allow_large` is set, and
every request carries `models.keep_alive`. With several model servers in
`models.endpoints`, the model goes to the highest-priority healthy one that has it
(`/health` shows which as `embed_endpoint`); `memory.embed.endpoint` is used when that
list cannot be read or no healthy server has the model (`docs/MODEL_POOL.md`).

To keep embeddings on one server, whatever the pool prefers, name it and pin it:

    memory:
      embed: {endpoint: gpu2, model: nomic-embed-text, pin_endpoint: true}

With `pin_endpoint: true` only that server is asked. While it is down there are no
vectors (entries are stored and an embed job waits; recall uses full text) and no other
server loads the model in its place. A lease is asked of the arbiter only when that
server is the arbiter's own.

## Task prefixes

Some embedding models are trained to be told what a text is for. `memory.embed.prefixes`
maps a model name (the part before any `:tag`) to its `query` and `document` prefixes.
The default covers `nomic-embed-text` (`search_query: ` / `search_document: `); a model
that is not listed gets nothing.

Memory indexes an entry by its *question*, and a lookup is a question too. So both sides
get the **query** prefix (`memory.embed.stored_as: query`, the default): the same
question then scores close to 1 against its stored copy. With the document prefix on the
stored side (`stored_as: document`) a word-for-word repeat scored only 0.84 to 0.92 in
measurement, which left no usable threshold.

The tag stored beside each vector is the model plus the prefix the stored text got
(`nomic-embed-text|search_query:`), so changing the model or that prefix makes the
module re-embed its entries; vectors made differently are never compared. Similarity
scores shift when prefixes change, so check `hit_threshold` afterwards.

Measured on 12 question sets with `nomic-embed-text` and the default prefixes: a
word-for-word repeat scores 1.00, paraphrases 0.75 to 0.98 (median 0.91), a different
question on the same subject 0.60 to 0.89, unrelated questions under 0.53. The default
threshold of 0.90 is the highest value that let no different question through; it
catches 7 of the 12 paraphrases. Lower it for more hits at the price of wrong ones
(0.85: 8 of 12, with 2 wrong).

## API

No token: `GET /health`, `GET /manifest`, `GET /metrics`. Bearer token for the rest:

| Route | Does |
|---|---|
| `POST /memory` | store `{query, content, intent, ttl_days?, topic?, confidence?, fetch_request_id?, fetch_document_ids?, meta?}` |
| `POST /memory/recall` | `{query, threshold?, limit?, intent?}` -> `{hit, mode, degraded, results}` |
| `GET /memory` | browse newest first, or search with `q=` (question, topic and content); filters `intent`, `fetch_request_id`, `include_expired`; no hit counting |
| `GET /memory/{id}` | one entry |
| `DELETE /memory/{id}` | delete one |
| `DELETE /memory?intent=&older_than_days=&expired=` | bulk delete; at least one filter is required |
| `POST /mcp` | tools `memory_store`, `memory_recall`, `memory_forget` |

## Database

Schema and role `tectum_memory`, created by core; the pgvector types live in
`public`. The module logs in with its module secret and applies its migrations at
boot.

Vectors are stored without a fixed dimension (it depends on the model) and recall
is an exact scan. That is fine for tens of thousands of entries; an ANN index
needs a fixed dimension and is a later step.

## Configuration

The `memory:` section of `tectum.yaml`; override with `TECTUM_MEMORY__<KEY>`. The
only secret is `TECTUM_MODULE_SECRET` (`TECTUM_SECRET_MEMORY` in `.env`, written by
`./tectum init`).

## Tests

`make test` (unit) and `make test-db` (store, recall, the embed queue and the HTTP
surface against a throwaway Postgres). `tectum_memory/testing.py` has a fake
embedding endpoint that other modules' tests may use.
