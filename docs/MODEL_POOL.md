# Several model servers: the model pool

Tectum can use more than one Ollama server (or OpenAI-compatible API) at once. They are
listed once, under `models.endpoints` in `tectum.yaml`, and together they form the
**pool**. Every model a module asks for goes to one of them:

> the **highest-priority healthy endpoint that has the model** (and, for reason, on
> whose GPU the model fits).

A file with one endpoint, or several endpoints and no `priority`, behaves exactly as
before: equal priorities keep the order of the list.

```yaml
models:
  gpu_total_gb: 32          # the defaults: an endpoint that says nothing has these
  gpu_card_gb: 32
  endpoints:
    - name: main            # the host with the GPU arbiter (arbiter.endpoint: main)
      kind: ollama
      url: http://host.docker.internal:11434
    - name: gpu2            # a second, smaller host
      kind: ollama
      url: http://gpu2.example:11434
      priority: 10          # tried first for every model it has
      gpu_total_gb: 8       # its own VRAM and largest card
      gpu_card_gb: 8
arbiter:
  endpoint: main
```

With this, a model both hosts have runs on `gpu2`; one only `main` has runs on `main`;
a model too large for `gpu2`'s 8 GB card runs on `main` even though `gpu2` has it.

## Endpoint keys

| Key | Default | Meaning |
|---|---|---|
| `name`, `kind`, `url`, `api_key_env` | | as before |
| `priority` | `0` | higher is tried first; ties keep the order of the list |
| `gpu_total_gb` | `models.gpu_total_gb` | that host's VRAM, for the room check against `/api/ps` |
| `gpu_card_gb` | its `gpu_total_gb`, else `models.gpu_card_gb` | that host's largest card: a model is fitted against the card of the endpoint it runs on |
| `arbiter` | set by core | `true` on the endpoint on the GPU arbiter's own host (see below) |

`./tectum config set "models.endpoints[1].priority=10"` and the `/settings` page write
these keys like any other; `./tectum config check` checks them against the schema.

## Health and what each server has

- **Health** is `GET /api/version` (an OpenAI-compatible server: `GET /v1/models`; any
  answer below HTTP 500 counts as up), asked at most every 10 to 15 seconds.
- **What a server has** is `GET /api/tags` (`/v1/models`), cached for 30 to 60 seconds.
  A server that answers but cannot list its models gets no model.
- **Fallback.** When a server goes down, every model it had goes to the next endpoint
  that has it, and a warning is logged once (`model sent to a fallback endpoint: its
  preferred endpoint is down`, with the model, the endpoint used and the one that is
  down). When it comes back, its models go back to it. A model only the down server has
  is unavailable until it returns. A run whose model server stops mid-run is put back
  on the queue, as before.

Nothing here pulls, loads, unloads or deletes a model.

## Who uses it

- **reason** lists the models of every healthy endpoint. The model chooser
  (`GET /models/picker`) shows each model once, with `endpoint` (where it runs),
  `endpoints` (every healthy server that has it), `gpu_card_gb` (the card it was fitted
  against), `fits_one_gpu`, and `fallback_from` when its preferred server is down. The
  reply also carries `endpoints`: each server's health. `GET /models/endpoints` gives the
  same per server, and where each model is routed. Default contributors are fitted
  against their own endpoint's card. `endpoint/model` in `models.contributors` still
  names one copy in particular.
- **memory** sends the embedding model (`memory.embed.model`) to the best healthy
  server that has it; `/health` names it (`embed_endpoint`). `memory.embed.endpoint` is
  used when the pool cannot be read (core away) or no healthy server has the model, and
  always when `memory.embed.pin_endpoint` is true (embeddings stay on that server).
  reason asks its embedding model on `models.embed.endpoint`, and checks that host
  before using it. To run both on a second server that has the model:
  `models.embed.endpoint: gpu2` and `memory.embed: {endpoint: gpu2, model: ...,
  pin_endpoint: true}`.
- **pulse** shows every server of the pool on the Hosts page: answering or not (with
  the reason), priority, model count, card size, version, and which one is the arbiter's.

## The arbiter manages its own host only

The GPU arbiter runs on one host and watches one model server: `arbiter.endpoint`. Core
marks that entry `arbiter: true` in the `models` section it serves (an entry may set
`arbiter` itself; an explicit `false` is kept). Then:

- reason asks the arbiter for a lease only for the models of a run that are on that
  endpoint; models routed elsewhere are checked against their own server's `/api/ps`
  (the plain room check), and a run wholly on another server never asks the arbiter;
- memory asks for a lease only when its embedding model runs on that endpoint;
- the arbiter itself never reads, frees or unloads anything on another server. When it
  cannot read its cards, it takes the host's size from its own endpoint's
  `gpu_total_gb` before `models.gpu_total_gb`.

When no entry is marked (no `arbiter.endpoint`, or a name the pool does not have), every
Ollama endpoint is treated as the arbiter's, as before the pool.
