# Install on a fresh host

From nothing to one answered question. Written against Ubuntu 24.04 with the
distribution's Docker packages; any Linux host with Docker works the same way.

## 1. What you need

| Thing | Notes |
|---|---|
| Docker Engine with the Compose plugin (`docker compose version` answers 2.24 or later) | your user must be able to run `docker` (group `docker`, or use `sudo`) |
| `git` | to get the code |
| about 4 GB of free memory and 6 GB of disk | for the containers and their images; the models are extra and live on the model host |
| a model server | Ollama or any OpenAI-compatible API, on this host or another one on your network, with at least two chat models and one embedding model already installed. Tectum never downloads a model. |
| Python 3.11 or later with `venv` | only for the example client in step 6 |

No GPU is needed on the host that runs Tectum. The model server may be switched off:
everything starts without it, and questions wait on a queue until it is back.

## 2. Get the code and set it up

    git clone https://github.com/tectum-ai/tectum.git tectum
    cd tectum

Then pick one of three ways. All write the same two files: `config/tectum.yaml`
(settings, from `tectum.example.yaml`) and `.env` (secrets, mode 600; the file itself is
`secrets/.env`, and `.env` is a link to it, so the gateway never needs the whole checkout).

**The quick way: take every default.**

    ./tectum init --defaults

No questions. Every credential gets a strong random secret made for this install, the
stack listens on this host only (`127.0.0.1`), and the model server is expected on this
host at `http://host.docker.internal:11434` with models picked automatically. If that
fits, go straight to step 4.

**The tuned way: answer the questions.**

    ./tectum init

It asks for each first-run setting with its default already filled in: the install's
name and time zone, which parts to start, whether other machines may reach it
(`none`, `keyed` or `open`; `docs/LAN.md`), the model server's kind and URL, the
embedding model, the contributor and synthesis models, and the GPU sizes. Press Enter
to keep a default; pressing Enter at every question gives exactly what `--defaults`
gives. Every other setting is in `config/tectum.yaml` with a comment, and can be
changed later the same three ways: in the file, with `./tectum config set`, or on the
gateway's `/settings` page. `docs/CONFIG.md` has the details, including scripted installs.

**The browser way: the same questions as a web page.**

    ./tectum setup

It starts the gateway alone, in setup mode, and waits. Open
`http://127.0.0.1:4710/setup` in a browser on this host: the form asks what
`./tectum init` asks, each default filled in, and checks each answer the same way.
Secrets are made on the server and never sent to the browser; the page only says how
many were saved to `.env`. When you save, the setup page stops, `/setup` answers 404
from then on, and `./tectum setup` starts the stack (`docker compose up -d --build`;
`--no-start` to skip that). It needs only docker.

On a host without a browser, publish the page on the LAN and use it from another
machine:

    ./tectum setup --bind 0.0.0.0

Anything but this host then needs the **setup code** that `./tectum setup` prints (a
line `setup code ABCD-EFGH-JKLM` in the gateway's log). Enter it on the page, or send
it as the `X-Tectum-Setup-Code` header. It works once, for 30 minutes; a new one is
printed when it expires. Wrong codes are throttled.

Either way, `./tectum init` prints where the secrets are, never what they are. Log in
to pulse, and call the gateway, with `TECTUM_GATEWAY_KEY` from `.env`. Running it again
is safe: real secrets are kept, an existing `config/tectum.yaml` is kept unless you add
`--force` (which backs it up first). `./tectum config check` says whether the settings
are valid and the secrets usable. Keeping an encrypted copy of `.env` in git, and
replacing a secret later, are in `docs/SECRETS.md`; neither is needed to get started.

`./tectum init` needs Python 3.11 or later with `ruamel.yaml`, or, without that, docker:
it then builds a small setup image once (under a minute) and runs in it.

## 3. Tell it where the models are

Skip this step if you answered the model questions in step 2, or if the defaults fit.
Otherwise open `config/tectum.yaml` (vim, or any editor), or use
`./tectum config set models.endpoints[0].url=http://models.example:11434`, and change
three things in the `models:` section:

    models:
      endpoints:
        - name: local
          kind: ollama
          url: http://models.example:11434     # your model server
      ...
      contributors: [qwen3.5:9b, gemma4:12b]   # the models that each answer the question
      synthesis: gemma4:12b                    # the model that writes the combined answer

- **`url`**. The default, `http://host.docker.internal:11434`, is a model server on
  this same host. For one on another machine, write its address. An Ollama that only
  listens on `127.0.0.1` cannot be reached from a container or from another host:
  start it with `OLLAMA_HOST=0.0.0.0`.
- **`contributors` and `synthesis`** are empty in the example. Left empty, `reason`
  picks the smallest installed chat models that fit on one GPU card (`gpu_card_gb`)
  and under `max_model_gb`, from different families first, and the largest of them writes the
  synthesis; it logs the choice (`docker compose logs reason-worker`). Name them to
  choose yourself, with the exact names your server reports (`ollama list`). Two
  contributors is the minimum for a comparison; three is better.
- **The embedding model** is named twice, as `models.embed` (used by `reason`) and
  as `memory.embed` (used by `memory`). Both default to `nomic-embed-text` on the
  endpoint `local`. If you use another embedding model, change both.

Also in that section: `gpu_total_gb` and `vram_budget_gb` (what the model server has,
and how much of it Tectum may use at once) and `max_model_gb` (a model larger than
this is refused unless its entry says `allow_large: true`). The synthesis model is the
exception: it may be larger than `max_model_gb` as long as it fits on one card
(`gpu_card_gb`); if it cannot be used, `GET /models/picker` on reason says why, and so
does every run, in a warning. The defaults suit one 24 GB card.

The file needs no restart to take effect; core re-reads it when it changes.

## 4. Start it

    docker compose up -d

It starts the parts chosen in step 2 (`COMPOSE_PROFILES` in `.env`; by default core,
gateway, reason, fetch, memory, sense, pulse and the bundled search), from the compose
files in `COMPOSE_FILE` in `.env`. The first start builds every image and takes a few
minutes. Later starts take seconds. To change what starts, edit `COMPOSE_PROFILES`, or
name profiles yourself, which overrides it:

    docker compose --profile core --profile gateway --profile fetch up -d

`COMPOSE_FILE` is `compose.yaml`, plus `compose.gpu.yaml` when `./tectum init` found an
NVIDIA GPU and the NVIDIA container toolkit on this host. `compose.gpu.yaml` only lets the
arbiter (the part for the model host) read the cards with `nvidia-smi`; nothing in
Tectum computes on a GPU. With a GPU but no toolkit, init leaves it out and says so:
install the toolkit and add `:compose.gpu.yaml` to the line, or the arbiter works from
the model server's own numbers. init writes both lines only when they are missing, and
never changes them afterwards, so edit them by hand (in `secrets/.env`) to change them.

Nothing waits for anything else, so parts can be started in any order. Leave out
`sense` if you do not want syslog intake, `search` if you have your own search service
(`fetch.search_url`), and `pulse` if you do not want the web UI.

If compose prints `Docker Compose is configured to build using Bake, but buildx isn't
installed`, ignore it: the images are built the ordinary way.

## 5. Check it

    docker compose ps

Every service should say `healthy` within a minute. `healthy` means the process is
working; it does not mean its dependencies are. For that, ask the modules:

    curl -s http://127.0.0.1:4700/health        # core
    curl -s http://127.0.0.1:4710/health        # gateway
    docker compose exec reason python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:4720/health').read().decode())"

Anything a module cannot reach is listed under `degraded`. `models` under `degraded`
on reason means the model server is unreachable or a named model is missing;
`docker compose logs reason-worker` says which.

Then open the web UI, pulse, at `http://127.0.0.1:4760` and log in with the gateway
key (`TECTUM_GATEWAY_KEY` in `.env`); on an open LAN there is no login. Its Status page lists every module, what each
reports as degraded and when it was last seen; `modules/pulse/README.md` describes the
other pages. From another machine, forward the port first
(`ssh -L 4760:127.0.0.1:4760 <this host>`) rather than publishing it: see section 7.

Every module's port is published on `TECTUM_BIND`, `127.0.0.1` by default, and needs a
key there. To let anything on the LAN use every module by port with no key
(`./tectum lan open`), and for the gateway's edge listener (4711, the only port a
Cloudflare tunnel may point at), see `docs/LAN.md`.

## 6. Ask a question

The gateway speaks MCP. Any MCP client can connect to `http://127.0.0.1:4710/mcp` with
the header `Authorization: Bearer <TECTUM_GATEWAY_KEY>`; the key is in `.env`. To try
it from the command line, with the example client in this repository:

    python3 -m venv ~/tectum-client
    ~/tectum-client/bin/pip install "mcp>=1.12,<2"
    ~/tectum-client/bin/python examples/ask.py "How do lighthouses use Fresnel lenses?"

(`pip install` outside a virtual environment is refused on current Ubuntu and Debian;
the `venv` above is the way round it. On Ubuntu `python3 -m venv` may first need
`sudo apt install python3-venv`.)

The script gets a run id at once, prints the run's state every 15 seconds and then
the synthesis, with the models behind each statement. A first question takes a few minutes: sources are
fetched, each model answers, the answers are compared, and the result is stored. The
same question asked again is answered from memory at once.

Two things to know when you write your own client:

- **Ask once, then poll.** `reason_ask` answers at once with a `run_id` and a `state`:
  `done` when memory had the answer (the synthesis is in the reply), otherwise `queued`,
  with a `next` field saying what to do. A run takes minutes. Call `reason_status` with
  the `run_id` every 10 to 15 seconds until `state` is `done` or `failed`. Asking again
  starts a second run. `wait_seconds` (0 to 25, default 0) only helps with quick
  finishes; it can never make the call time out.
- **Gateway time limits.** The gateway stops waiting for any call after
  `gateway.call_timeout_s` (60). `gateway.timeouts` sets a different limit for one
  target or one tool; see `docs/GATEWAY.md`.
- **A failed call is a sentence, not JSON.** When a call is refused, limited or times
  out, the tool result has `isError: true` and its text is a plain sentence.

## 7. Reaching it from another machine

Ports are published on `TECTUM_BIND`, which defaults to `127.0.0.1`. To use the
gateway or pulse from elsewhere, put a TLS reverse proxy or a tunnel in front of port
4710 or 4760 rather than binding it wider: the key travels in a header and in pulse's
login form (`docs/DEPLOY.md` covers this, and public access through Cloudflare Access). To receive syslog from
other hosts, set `TECTUM_BIND` to this host's LAN address in `.env`, start again with
the same `up -d` command, and see `modules/sense/README.md`.

## Stopping, updating, removing

    docker compose --profile "*" stop            # stop everything, keep the data
    git pull && ./tectum init && docker compose up -d --build     # update
    docker compose --profile "*" down            # remove the containers, keep the data
    docker compose --profile "*" down -v         # ... and delete the database

**Update with `./tectum init` in between, every time.** It is safe to run again: it keeps
`config/tectum.yaml` and every value in `.env`, and only adds what a newer version needs
and the file lacks. On an install from an older version it:

- moves `.env` (and `.env.gateway`) into `secrets/` and leaves links in their place;
- adds `COMPOSE_PROFILES` (core, gateway, reason, fetch, memory, sense, pulse, search,
  and arbiter on a host with an NVIDIA GPU) and `COMPOSE_FILE` (`compose.yaml`, plus
  `compose.gpu.yaml` with an NVIDIA GPU and its container toolkit), each only when
  missing. It prints every line it added. Without `COMPOSE_PROFILES`, a plain
  `docker compose up -d` starts the database and nothing else;
- records `TECTUM_UID` / `TECTUM_GID`, the owner of the checkout.

Read what it printed, trim `COMPOSE_PROFILES` if you had left parts out, then
`docker compose up -d --build` starts what `.env` names. `--profile "*"` means every
profile: with it, `up` starts every module, including ones you had left out, so use it
for `stop` and `down` only.

If `./tectum` says the venv `cannot run the CLI`, the checkout's `.venv` is older than
the code (made before a dependency such as `ruamel.yaml` was added, or for another
checkout). It is skipped, and the host `python3` or the docker image is used instead;
`rm -f .venv/.installed && make venv` brings it up to date.
