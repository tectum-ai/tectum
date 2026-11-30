# arbiter

Who holds the model host's GPUs, and whose turn it is. Port 4770. One process, no
database. It is meant to run **on the model host**.

The model host is rarely Tectum's alone: image generation, agents and other programs
use the same cards, and loading one more model can push theirs out. The arbiter lets
Tectum be a good citizen there. It looks at the host, keeps a queue, and tells whoever
has to wait why.

## What it looks at (read-only, each optional)

| Probe | From | When it is missing |
|---|---|---|
| Cards: total and used VRAM, processes | `nvidia-smi` (`arbiter.nvidia_smi`) | `nvidia_smi` under `degraded`; the host's size comes from `arbiter.gpu_total_gb` or `models.gpu_total_gb`, and "used" is what the model server reports |
| Resident models, installed sizes | the model server's `/api/ps` and `/api/tags` (`arbiter.endpoint`) | `ollama` under `degraded` |
| Image-generation queue | `GET /queue` and `/system_stats` of a ComfyUI-style service (`arbiter.comfyui.url`) | not watched unless the URL is set; not answering means "stopped", which is a state, not a fault |

With every probe gone it still keeps the queue in order and says `capacity_unknown`.
`/health` is never `503`.

## Leases

    POST   /lease              {holder?, purpose, models, vram_gb, priority?, max_s?, exclusive?, run_id?}
    POST   /lease/{id}/renew
    DELETE /lease/{id}
    GET    /state

`POST /lease` answers `200` with `granted: true` and a lease, or `202` with the busy
reply (`docs/MODULE_CONTRACT.md` section 10) and a `lease_id`: a place in the queue.
Renew either every `renew_every_s`; the reply to a renewal says whether it is your turn
now. The same four are MCP tools (`arbiter_state`, `arbiter_lease`, `arbiter_renew`,
`arbiter_release`), so an agent that reaches the gateway can wait its turn too.

The rules:

- **It fits, or it waits.** A lease is granted when what it needs fits beside
  everything on the cards. A model that is already resident costs nothing more. Room
  granted to a lease that has not loaded yet is not handed out twice.
- **Order.** `interactive` goes ahead of `normal`, and `normal` ahead of `background`;
  within a priority, first come first served. Nobody is granted ahead of someone
  waiting before them.
- **Running work is never killed.** A running image job is waited for, whatever the
  priority of the lease.
- **Other programs' models are never unloaded.** A model on the model server that no
  lease accounts for is waited for; its own expiry is the estimate.
- **Expiry.** A lease, or a place in line, not renewed for `lease_ttl_s` (45) is gone. A
  lease ends at its `max_s` at the latest.
- **Giving back.** When a lease ends, the models it loaded (those that were not resident
  when it was granted) are unloaded (`keep_alive: 0`), unless another lease wants them. A
  model that was there before the lease is not the lease's and is left alone.
- **The whole host.** `exclusive: true` (for a large model) is granted only when nothing
  else holds VRAM the arbiter may not free: no other lease, no other program's model,
  no image job, and no more than `exclusive_tolerance_gb` (4) used by things it cannot
  name. While it is held nothing else is granted.

## The image service

A running job is never interrupted, and neither is a queue with work waiting in it.

**Idle means two things.** The service counts as idle, and may be freed or stopped (for
a lease, by the split and spread guards, or by the idle release), only when its queue is
empty **and** the GPU it is on has read **0% utilization** at every look for
`comfyui.idle_gpu_s` (default 60 s). A queue can be empty while a generation is still on
the card. The card is the one with a process matching `comfyui.process_match`; when no
such process can be seen, every card must be quiet. One look above 0% starts the window
again. A card that reports no utilization (`[N/A]`), or no card readings at all (no
nvidia-smi), never counts as quiet: the service is then never freed or stopped, and a
lease that needs its room waits, told `queue empty, GPU not idle yet (<why>)`. `/state`
shows each card's `util_pct` and `quiet_s`, and `comfyui.gpu_quiet`, `gpu_not_quiet` and
`idle_gpu_s`. The arbiter looks every `poll_s` (5 s): a burst shorter than that between
two looks is not seen.

What happens to the *idle* service that is sitting on VRAM a lease needs:

- **Free first** (`comfyui.free_before_stop`, on by default): the arbiter asks it to let
  go (`POST /free` with `unload_models` and `free_memory`), reads the cards again, and
  grants the lease if that made the room. It keeps running and loads again on its next
  job. At most once per `comfyui.free_cooldown_s` (60 s). `actions` records
  `comfyui_freed` with the VRAM held before and after.
- What it holds is taken from the cards as well as from the service: a GPU process whose
  name contains `comfyui.process_match` (default `comfyui`) counts as the service, and
  the larger of the two figures is used. Model caches kept by custom nodes live outside
  torch's pool, so the service's own `/system_stats` can say 0.1 GB while the card shows
  26. In a container nvidia-smi sees no host processes at all; set
  `host_agent_url` (the host agent from `deploy/host/`) and the arbiter takes the process
  list from it, matching the service by name or by its systemd unit.
- No way to stop it configured (the default): after the free, nothing more is done. The
  lease waits, and is told "image generation: idle, holding N GB".
- A way to stop it configured (`comfyui.control_socket`, or both `stop_command` and
  `start_command`): for an `interactive` or `normal` lease, when freeing was not enough,
  the arbiter stops it and grants the lease once the cards show the room. When the last
  lease that needed that room is released it starts it again, and counts it as started
  only once `GET /system_stats` answers. A start that does not answer within
  `comfyui.start_timeout_s` (120 s) is marked **failed** in `/state`
  (`comfyui.state: failed`, with `comfyui.failure.reason` and the unit's last
  `comfyui.journal_lines` journal lines when a control socket is configured) and started
  again with backoff. It stays `failed` until it answers; the last failure is kept in
  `comfyui.last_failure` afterwards.
  `/state`, the lease reply and the busy message all say `ComfyUI paused for <purpose>;
  restarts when done`, and `actions` records who it was stopped for, when, and how many
  GB that freed.
- The start command failing is retried with backoff (5 s doubling to 5 min), shown as
  `comfyui_restart` under `degraded` and in `/state`. The service is never left stopped
  silently: the arbiter also remembers the pause in `TECTUM_ARBITER_STATE_FILE`
  (`/state/arbiter.json`, a volume) and starts the service after its own restart.

**From a container: the host control socket.** A container cannot run the host's
service manager. `deploy/host/model-host/` installs `tectum-hostctl`, a root service on a
unix socket (group-restricted) whose whole vocabulary is: status, stop and start of one
configured unit, and journal lines of a short list of units. It refuses a stop while the
service has work queued. Mount its directory into the arbiter
(`compose.hostctl.yaml`) and set `comfyui.control_socket:
/run/tectum-hostctl/hostctl.sock`; the stop and start commands are then not used.

**Or with commands.** The commands run without a shell, where the arbiter runs. To use
them run the arbiter as a host service instead of the compose service:

    python -m venv /opt/tectum-arbiter && /opt/tectum-arbiter/bin/pip install ./common ./modules/arbiter
    CORE_URL=http://<core>:4700 TECTUM_MODULE_SECRET=<TECTUM_SECRET_ARBITER from .env> \
    TECTUM_ADVERTISE_URL=http://<this host>:4770 TECTUM_ARBITER_STATE_FILE=/var/lib/tectum-arbiter.json \
      /opt/tectum-arbiter/bin/python -m tectum_arbiter

(under the same user whose service manager the commands address). Reading the cards
from the container needs the GPU runtime: `compose.gpu.yaml`.

## Clients and schedules

Who asks is the identity in its token. `models.clients.<name>` in `tectum.yaml` may give
a client its own rules; a client with no profile gets `models.max_model_gb` (16), any
priority, and no lease on the whole host.

    models:
      clients:
        research:
          max_model_gb: 36          # held to its own cap, not the default
          priority: normal          # the highest it may ask for
          exclusive_allowed: true
          schedule:
            - {cron: "35 9 * * 1-5", tz: "America/New_York", label: "Morning research"}

A request for a model above the client's cap, or for the whole host without
`exclusive_allowed`, is refused with `403` and the reason; a size refusal also lists the
models it refused (`"refused": [...]`), so the client can ask again without them. The cap
judges only the models a lease names, which are the models that client puts on this
host. For `reason`, the owner's lineup counts as reason counts it: an entry of
`models.contributors` or `models.synthesis` with `allow_large: true` may exceed the cap,
and so may the `models.synthesis` model when it fits whole on one card here (file size
x 1.2). Another client asking for the same model is held to its own cap. A `schedule` (cron fields:
minute hour day month weekday, with a time zone) says when the client expects the host.
It reserves nothing: `/state` lists the next window of each (`schedules[].message`,
"Morning research due at 09:35 EST") so a status page can show it. Another program
becomes a client with `./tectum init <name>`, which gives it a secret to get tokens with.

## `GET /state`

    busy, message
    cards[]     {index, name, vram_used_gb, vram_total_gb, models[]}
    holders[]   {holder, purpose, card, vram_gb, run_id, since, priority, exclusive, models, ends_in_s}
    external[]  {holder, purpose, card, vram_gb, since}      # image service, other programs' models, GPU processes
    queue[]     {position, holder, purpose, eta_s, run_id, priority, waiting_for[]}
    resident[]  {model, vram_gb, leaves_in_s, used_by}
    comfyui, actions[], schedules[], total_gb, used_gb, degraded[], updated_at

Any module token addressed to `arbiter` may read it (pulse does). The model server does
not say which card a model is on: `cards[].models` lists the resident models on the
card that runs the server's processes, or on every card in use when process names are
not visible. `card` is null for leases for the same reason. `eta_s` is an estimate:
a lease's remaining `max_s`, a model's own expiry, `comfyui.typical_job_s` per queued
image job, plus the leases ahead in line; `null` when what is in the way does not say.

## Models that do not fit

A model server asked to load a model that does not fit on the cards loads part of it into
system RAM. It then runs at a fraction of its speed and can push the host into swap (a
31B model at about one token a second, swap full). The arbiter watches for this in
`/api/ps` (`size_vram` below `size` by more than `split_tolerance`):

- `split_guard: unload` (default): after `split_grace_s` (10 s) it unloads the model,
  whoever loaded it, and records `model_split_unloaded` with how much was on the CPU. This
  is the one exception to "another program's model is never unloaded": a split model
  harms every other user of the host. For 15 minutes afterwards a lease that asks for that
  model and does not fit is told why: `not enough free VRAM for <model>: needs about N GB,
  M GB free`.
- When the idle image service (nothing running, nothing waiting) holds VRAM on the same
  card, that is usually why the model did not fit, and unloading the model alone only
  starts a loop: the next request loads it split again, it is unloaded again, and its
  user gets a token a second. So, with `comfyui.free_for_split` (on by default), the
  arbiter first asks the service to let go (`POST /free`), waits up to
  `comfyui.free_wait_s` (15 s) for its VRAM to drop, then unloads the model, which loads
  whole on its next request. `actions` records `comfyui_freed_for_split` (held before
  and after, whether it dropped, how long it waited), then `model_split_unloaded` with
  `comfyui_freed: true`. A busy service is never freed; the model is only unloaded, as
  before. "The same card" comes from the GPU process list (nvidia-smi, or the host agent
  in a container); when it cannot be told, the service is taken to share the card.
- `report`: only records `model_split` and shows it; `off`: ignores it.

### Models spread across cards

`/api/ps` says only how much of a model is in VRAM, not on which card. A model can be
wholly in VRAM (`size_vram == size`) and still sit across two cards: slower than on one,
and it takes room on the second card that others could use. The arbiter places each
resident model from the model server's GPU processes (nvidia-smi
`--query-compute-apps`, or the host agent's process list in a container), tied to a
model by the weights each process loaded: its `--model` argument (read from
`/proc/<pid>/cmdline` on the host, or given by the host agent), matched against the
`FROM` lines of `/api/show`. With one resident model and one model server process the
two are taken to be the same; otherwise a process that cannot be tied is left out.

A model is spread when at least `spread_min_gb` (1 GB) of it is on each of two or more
cards (a model server keeps a small context and compute buffer on every card it sees;
that alone does not count). It is acted on only when it would fit whole on one card: that
card's free VRAM, plus its own share already there, plus what an idle image service holds
there, leaves `spread_margin_gb` (1 GB) over. The card chosen is the one where it fits
without freeing anything, else the largest.

- `spread_guard: unload` (default): after `split_grace_s`, and **never while a lease is
  granted** (it waits, records `model_gpu_spread` with `outcome: deferred` once, and acts
  when the last lease ends), the arbiter frees the idle image service on that card if the
  room is there only after that (`comfyui_freed_for_split`, `cause: gpu_spread`), then
  unloads the model, so its next request loads it again: `model_gpu_spread`,
  `outcome: unloaded`, with the per-card GB, the card it fits on and `comfyui_freed`.
  The model server accepts an unload at once but keeps a model that is serving a request
  until that request ends, so the arbiter looks again: still there is
  `outcome: unload_pending`, and it is not asked again while it stays spread.
- If the model comes back spread within `spread_retry_s` (an hour) of that unload, it is
  only recorded (`outcome: spread_again`) and left alone: the model server spread it by
  itself, and unloading it again would only loop.
- `report`: records `outcome: reported`; `off`: ignores it.

While an actionable spread model is resident `model_gpu_spread` is listed under
`degraded`; `/state` lists every spread model under `spreads` (`fits_on_card` is `null`
when it only fits across cards).

**Where the model server puts a model is its own choice.** llama-server (which Ollama
starts per model) places layers with `--fit`, which fills the cards from the last one
back, each up to a margin, and puts the rest on the first. It can spread a model across
a large and a small card even when the large one has room for all of it; an unload then
only reloads it the same way, which is what `spread_again` reports. Keeping a model on
one card is a setting on the host, not something the arbiter can do. Ollama computes the
margins itself for each load (`LLAMA_ARG_FIT_TARGET`), so setting that one may not take;
`CUDA_VISIBLE_DEVICES` on the model server (one card for every model) or
`LLAMA_ARG_SPLIT_MODE=none` with `LLAMA_ARG_MAIN_GPU` are the settings to try, each
checked in the model server's load log (`load_tensors: CUDA<n> model buffer size`)
before it is relied on. With either, a model that needs both cards goes partly to system
RAM, which the split guard handles.

### Idle release (optional)

With `comfyui.idle_release_gb` set, an image service that has held more than that many
GB with an empty queue for `comfyui.idle_release_min` minutes (default 10) is asked to
let go (`POST /free`); it keeps running and loads again on its next job. A job seen in
between starts the clock again; a free that did not help is not repeated for another
`idle_release_min`. `actions` records `comfyui_idle_released`, and `/state` shows
`comfyui.idle_since`. Off by default. The arbiter looks every `poll_s`, so a job that
starts and ends between two looks is not seen.

While a split model is resident `model_split` is listed under `degraded`, and `/state`
lists it under `splits` (each resident model also carries `size_gb`, `cpu_gb`, `split`).

With `host_agent_url` set, a unit the host agent reports held at its memory limit with
no way out (problem `throttled:<unit>`, red) is listed under `degraded` as
`<unit>_throttled`, e.g. `ollama_throttled`: the model server is alive but every
allocation is slowed, so its requests hang rather than fail. It clears at the next
reading once the unit is below its limit.

## Configuration

`arbiter:` in `tectum.yaml` (`endpoint`, `nvidia_smi`, `comfyui`, `gpu_total_gb`,
`lease_ttl_s`, `default_max_s`, `max_max_s`, `poll_s`, `exclusive_tolerance_gb`,
`comfyui.idle_gpu_s`, `split_guard`, `split_grace_s`, `split_tolerance`, `spread_guard`, `spread_min_gb`,
`spread_margin_gb`, `spread_retry_s`, `host_agent_url`), each
overridable with `TECTUM_ARBITER__<KEY>`. Process settings: `TECTUM_ARBITER_PORT`,
`TECTUM_ARBITER_STATE_FILE`. On a model host that is not core's machine set `CORE_URL`
and `TECTUM_ADVERTISE_URL` (compose: `TECTUM_ARBITER_CORE_URL`,
`TECTUM_ARBITER_ADVERTISE_URL`) and make port 4770 reachable from the other modules.
The only secret is `TECTUM_MODULE_SECRET`.

With several model servers in `models.endpoints` (the pool, `docs/MODEL_POOL.md`), the
arbiter still manages only `arbiter.endpoint`, the server on its own host. Core marks
that entry `arbiter: true`, and reason and memory ask for leases only for models routed
to it; models on the other servers never wait on this host's image service. Without
card readings, the host's size is that endpoint's own `gpu_total_gb` if it has one.

## Tests

`make test`: the parsers against mocked `nvidia-smi` output, `/api/ps`, `/api/tags`,
`/queue` and `/system_stats`; every lease rule against a fake host; the HTTP and MCP
surface. No GPU, no network.
