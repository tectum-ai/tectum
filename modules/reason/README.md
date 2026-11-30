# reason

Asks several different models the same question, keeps every answer, measures
where they agree and where they do not, and writes a synthesis that says which
models stand behind each statement. Port 4720. Two processes from one image:
`reason` (API) and `reason-worker` (runs the models).

    docker compose --profile core --profile fetch --profile memory --profile reason up -d

## What happens to a question

1. **`POST /ask`** (or the `reason_ask` tool). The API classifies the question (fetch's
   optimizer) and looks in memory. A fresh memory entry answers at once. Otherwise
   a run is stored and a job (`reason.run`, capability `gpu`) goes on `core.jobs`.
   Either way the caller gets a `run_id` to poll.
2. **A worker claims the run**, but only while it can reach a model endpoint. If
   the model host is off the run waits on the queue; nothing is lost or spent.
3. **Grounding.** By default (`grounding: auto`) fetch gathers sources for every
   question except one with a single fixed answer (intent `direct`) or one about
   this site's own logs or network (intents `logs`, `network`), and its
   sanitized context is given to every contributor. `always` and `never` override it,
   per request or in `tectum.yaml`. Fetch being unreachable is noted on the run, not
   an error.
4. **Fan-out.** Every contributor gets exactly the same prompt and context. The
   VRAM planner decides who runs in parallel and who runs after.
5. **Divergence analysis**, stored as data:
   - every raw answer (`answers`);
   - pairwise similarity of the answers (`similarities`), by embedding cosine;
   - claims extracted from each answer, clustered across models (`claims`, with
     every model's own wording in `claim_mentions`), each labelled:
     `consensus` (every model that answered made it), `majority` (more than half),
     `solo` (one model), `contested` (another claim contradicts it, or the models
     are split with no majority);
   - per-model drift from the group centroid (`model_drift`), one row per model
     per run with topic and intent, so it can be charted over time.
6. **Synthesis** is written from the claim table, not from the raw answers. It
   cites the models behind each statement and presents contested claims as
   contested, with both sides.
7. **Memory.** The synthesis is kept only when it is worth repeating to the next
   person who asks:
   - the run was grounded by fetch, **or** at least `store_min_contributors` (3)
     models answered with agreement of at least `store_min_agreement` (0.8);
   - and never when the synthesis is the template fallback or a non-answer
     ("I do not have information...").

   A stored entry carries its provenance (fetch request and document ids, the run
   id, the models) and `grounded`, `agreement` and `contributors` in its `meta`.
   When a synthesis is not kept, the run's `notes` say why. Agreement between
   models is not truth, which is why an ungrounded answer needs three of them and
   two are never enough.

Finished runs are deleted after `runs_retention_days` (90; `0` keeps them), with
their answers, similarities and claims. Queued and running runs are never deleted.
The per-model drift history (`GET /drift`) outlives the runs it was measured on (a
row's `run_id` may name a run that is gone) and has its own retention,
`model_drift_retention_days` (730; `0` keeps it). Memory entries made from a run are separate and follow memory's own TTL.

## Models and VRAM

Endpoints, limits, contributors, the synthesis model and the embedding model come
from the `models:` section of `tectum.yaml` (Ollama or any OpenAI-compatible API).
With several endpoints, each model runs on the highest-priority healthy endpoint that
has it and on whose card it fits, and falls back to the next when that one is down
(`docs/MODEL_POOL.md`). Leases are asked of the arbiter only for models on its own host.

**The model host is treated as shared.** Other programs keep models in its memory,
and loading one more can push theirs out. So:

- **Found is not selected.** Reading the endpoints' model lists (`/api/tags`, the only
  place reason does) lists every model; none is selected for being there. A model pulled
  later shows up in `GET /models/picker` unselected.
- **Default contributors.** `models.contributors`, when listed: those, the ones that fit
  on one GPU card first, at most `reason.contributor_count` (1, 3 or 5; default 3).
  Listed names no endpoint has are reported as missing (picker, run notes, log), never
  an error. When `models.contributors` is empty, the defaults are the
  `contributor_count` **smallest** local models that fit on one card
  (`models.gpu_card_gb`, default `gpu_total_gb`) within the size cap, a new model
  family before a second of one already picked. Larger models stay available, unselected.
  The choice and the reason for each pick or skip are logged whenever it changes
  (`default contributors: ...`), at worker start and later.
- **Synthesis is its own setting.** `models.synthesis`; when empty, the largest default
  contributor stands in (it is the last one loaded anyway). If no contributor can be
  chosen at all, runs fail at once with the reason and `/health` lists `lineup` under
  `degraded`. `GET /models/suggest` proposes a lineup to copy into the file.
- **Any models, per request.** `ask` takes `models` (and `synthesis_model`) for one run;
  without them the defaults are used. One run uses at most `models.max_contributors`
  (5) models. `GET /models/picker` serves a chooser: every model once (embedding models
  left out), only the defaults selected, size, whether it fits one card, over the cap,
  configured or missing; pulse's Reason page draws it.
- **Thinking is off by default.** Every chat call of a run (the answers, claim
  extraction, the contradiction check, the synthesis) to an Ollama endpoint carries
  `think: false` (`models.think`, the site default). A small reasoning model left to
  think on an 8 GB card can spend minutes and its whole budget on reasoning and return
  no text, which leaves the synthesis to the template. A model entry turns it back on for
  that model wherever it is used: `contributors: [llama3.1:8b, {model: qwen3.5:9b, think:
  true}]`, `synthesis: {model: qwen3.5:9b, think: true}` (the synthesis entry wins when
  both name the model). `think` takes `true`, `false` or a level (`low`, `medium`,
  `high`, for the models that take one); any other value is ignored. A server or model
  that rejects the field (HTTP 4xx naming it) is asked again without it and is not sent
  it again until reason restarts; an older server that ignores it is unaffected.
  OpenAI-compatible endpoints are never sent it. What a model does reason with (in
  `<think>` tags or Ollama's separate `thinking` field) is kept apart from its answer.
- **Embeddings run where `models.embed.endpoint` says.** reason asks its embedding
  model on that endpoint, whatever the pool would prefer, and the host check or lease
  before the analysis looks at that endpoint's host. To move embeddings to a second
  server that has the model, name it: `models.embed: {endpoint: gpu2, model:
  nomic-embed-text}` (memory has its own setting, `memory.embed`; see its README).
- **Size cap.** A model whose file is larger than the cap (`models.max_model_gb`, 16,
  or `models.clients.reason.max_model_gb` when reason has a profile) is refused when
  the run is planned, unless it is allowed on purpose: its entry says so
  (`contributors: [qwen3.5:9b, {model: big:70b, allow_large: true}]`, likewise
  `synthesis` and `embed`), or the request carries `allow_large: true`. The request
  flag is accepted only through the gateway, from the master key or a scoped key
  marked `allow_large`.
- **The synthesis model is not held to the cap.** One model writes the synthesis, after
  the contributors, so a larger one is allowed when it fits whole on one GPU card
  (`models.gpu_card_gb`, with `reason.vram_overhead`: the same check the default
  contributors pass). A 19.87 GB synthesis model with `max_model_gb: 16` is used on a
  32 GB card. When the synthesis model cannot be used (it does not fit one card, it is
  on no endpoint, or it does not answer) the run still finishes, its synthesis written
  from the claim table by template, and says why in a warning: a `WARNING: ...` line in
  the log, in `warnings` (and `notes`) on `GET /runs/{id}`, and in `warnings` and
  `synthesis_warning` (with `synthesis_ok: false`) on `GET /models/picker` and
  `GET /models`.
- **Lazy, and one at a time.** Nothing is preloaded or warmed: a model loads when a run
  asks it. Contributors run one at a time (`reason.contributors_one_at_a_time`, default
  true) so the arbiter only ever loads one model; with it off, contributors that fit
  `vram_budget_gb` together run as one parallel batch. Otherwise they run one at a time: load, answer, unload
  (`keep_alive: 0`), then the next, so a run never holds more than one. The last one
  stays loaded when the synthesis is about to use it. The run's
  `plan` shows this (`mode`, `sequence`). A model that was already resident before the
  run asked for it is not unloaded.
- **Large models take the whole host.** A model larger than Tectum's share (an allowed
  large one) runs alone and only when nothing is resident that the run did not ask
  for. Other programs' models are waited for, never unloaded.
- **Room.** `models.gpu_total_gb` is what the host has; `models.vram_budget_gb` is
  Tectum's share of it. The planner packs the contributors into as few batches as fit
  the budget, runs a batch in parallel and batches one after another. Before each
  batch the worker reads the endpoint's `/api/ps`. Everything resident counts,
  whoever loaded it. A model of the batch that is already resident is free to use;
  one that is not must fit beside everything that is. If it does not, nothing is sent:
  the run goes back on the queue for `reason.busy_retry_s` (60) without spending an
  attempt, and is tried again, for at most `reason.busy_max_wait_h` (24; `0` = for
  ever). After that the run fails with a note saying it waited that long. If `/api/ps` cannot be read, the run waits too. A later
  batch of the same run first waits for the earlier batch's models to leave.
  `gpu_total_gb` left out means "no more than `vram_budget_gb`".
- **Leases.** When an `arbiter` module is registered, the worker asks it for the model
  host before a run (one lease per run, exclusive for a large model) and gives it back
  when the run ends. If the host is busy the run keeps its place in the arbiter's queue
  for `reason.lease_wait_s` (60), then goes back on Tectum's own queue; meanwhile
  `GET /runs/{id}`, `ask` with `wait_seconds` and `reason_status` carry the busy reply:
  who has the host, why, about how long, and the place in line. Without an arbiter the
  `/api/ps` check above is used. The lease names only the models this run puts on the
  arbiter's host, and asks for the most it holds there at once (its largest batch, or
  the embedding, claims and synthesis models together). When the arbiter refuses some of
  them over the size cap, the run goes on without them: a refused synthesis or claims
  model leaves the synthesis to the template (with a warning), a refused embedding model
  leaves similarity to shared wording, a refused contributor is left out while others
  remain. Only a refusal that leaves no contributor fails the run.
- **`keep_alive`.** Every request to an Ollama endpoint carries `models.keep_alive`
  (`2m`), so what Tectum loaded leaves soon after. A negative value ("forever") is not
  accepted.

A model larger than the budget is left out (or run alone with `allow_over_budget`).
Models on an OpenAI-compatible endpoint run elsewhere and count against neither limit.
`GET /models` shows the lineup, what is refused and why, the plan, and what each
endpoint has resident, without running anything. `/api/ps` only knows the model
server's own models: memory used by other programs on the same GPUs is not visible
to it, so set `gpu_total_gb` to what is really left for the model server.

The module only lists models and asks them questions. It never pulls, deletes,
loads or unloads a model.

## When things are missing

| Missing | What happens |
|---|---|
| Lineup not listed | runs fail at once with the reason; `lineup` under `degraded` |
| Model host busy with other work | the run is deferred, no attempt spent, and tried again; nothing is loaded |
| Model host off | runs stay `queued`; workers report `models` under `degraded` and `model_access: false` |
| Model host goes away mid-run | the run goes back to the queue without spending an attempt |
| One contributor fails or times out | recorded with its error; the others carry on; labels count the models that answered |
| Fewer than `min_answers` answers | the attempt is retried with backoff; after `job_max_attempts` the run is `failed` |
| No embedding model | similarity and drift fall back to shared wording (`similarity_method: lexical`), and say so |
| Claim extraction fails | one claim per sentence |
| Contradiction check fails | claims are labelled by support only |
| Synthesis model fails | the claim table is written out by template, still cited (`synthesis_method: template`) |
| fetch or memory unreachable | no grounding / nothing recalled or stored; noted on the run |

Every such event is listed in the run's `notes`.

## API

No token: `GET /health`, `GET /manifest`, `GET /metrics`. Bearer token for the rest:

| Route | Does |
|---|---|
| `POST /ask` | `{question, use_memory?, grounding?, fetch_mode?, models?, synthesis_model?, topic?, store?}`; `?wait_seconds=` waits up to 25 s (more is treated as 25); a run that is not finished comes back with `run_id`, `state` and `next`: poll `GET /runs/{id}` |
| `GET /runs`, `GET /runs/{id}` | list; state, synthesis, agreement, claim counts, notes |
| `GET /runs/{id}/divergence` | raw answers, similarity matrix, claim table with wordings, drift |
| `GET /drift?model=&topic=&intent=` | per-model drift history and summary |
| `GET /models` | the configured lineup, refusals, limits, VRAM plan and what is resident now |
| `GET /models/picker` | every model found, once, with only the default contributors selected and the default synthesis model; missing configured names marked; per model the endpoint it runs on, every endpoint that has it, the card it was fitted against and `fallback_from`; each endpoint's health |
| `GET /models/endpoints` | the model pool: each endpoint, best first, whether it answers, its version, how many models, whether the arbiter manages it; where each model is routed |
| `GET /models/suggest` | a lineup proposed from what is installed; advice only |
| `POST /mcp` | `reason_ask`, `reason_status`, `reason_runs`, `reason_divergence`, `reason_model_drift` |

## Tests

`make test` covers the planner, the analysis and the whole quorum run against a
scripted model endpoint (agreement, split, one outlier, one model down, endpoint
off, each analysis step failing). `make test-db` covers the queue, the worker,
stored divergence data and the HTTP and MCP surface. `tectum_reason/testing.py`
has the scripted endpoint.
