# Connecting services you already run

Tectum does not need to own a service to use it. Anything listed under
`gateway.external` in `config/tectum.yaml` appears to clients as `<name>__<tool>` beside
the modules' tools, with the same key check, rate limit, circuit breaker, timeout and
call log. Nothing is connected unless you list it.

Three rules hold for every entry:

1. **No credential in `tectum.yaml`.** An entry names an environment variable; the value
   lives in `.env.gateway`, which only the gateway reads.
2. **Put a credential in with `scripts/set-secret`**, never with an editor command line
   or `echo`:

       scripts/set-secret SYNOLOGY_NAS_USER SYNOLOGY_NAS_PASSWORD   # prompts, shows nothing
       scripts/set-secret --from ~/my-secrets.env TECTUM_HA_TOKEN   # or copy one you keep in a file
       docker compose --profile gateway up -d gateway               # the gateway reads the file at start

   An entry whose variable is not set is left off and listed under `problems` on the
   gateway's `/status`; everything else keeps working.
3. **Scope the account on the other side.** The gateway limits what a tool can do, but
   the account or token you give it should itself be allowed no more than you want.
4. **A credential travels only over https that has been verified.** An entry that names
   a credential (`headers_env`, `username_env`, `password_env`, `token_env`) and an
   `http://` URL is left off, as is one with `verify_tls: false`, unless it says
   `allow_insecure: true`. See "Certificates" below for devices whose certificate the
   system does not trust.

`tectum.yaml` changes are picked up without a restart. A new or changed variable in
`.env.gateway` needs the gateway recreated, as above.

## An MCP server

    gateway:
      external:
        - name: network
          url: https://network-mcp.example:8100/mcp
          headers_env: {X-API-Key: NETWORK_MCP_KEY}     # only if the server wants a key;
                                                        # with a key, the URL must be https
          timeout_s: 30

Its tools appear as `network__<tool>`, described as the server describes them. If the
server sits behind a reverse proxy that routes by host name and you reach the proxy by
address, say which host you mean:

          url: http://proxy.example/mcp
          static_headers: {Host: network-mcp.example}

`static_headers` is for headers that are not secrets. A name that looks like a
credential (`Authorization`, anything with `key` or `token` in it) is refused there and
belongs in `headers_env`.

An MCP server decides for itself what its tools may do. If it offers tools that change
things and you do not want them reachable through Tectum, filter them:

          deny_tools: ["*restart*", "*set_*", "*delete*"]   # shell-style patterns; deny wins
          # allow_tools: ["*list_*", "*get_*"]              # or: only these

A tool that is filtered out is not listed and cannot be called; to a client it does not
exist. `allow_tools` and `deny_tools` work on every kind of external target. Look at
the target's tool list (`GET /tools` on the gateway) after adding it, and again after
the other server is upgraded: a new tool that matches no deny pattern is offered.
`allow_tools` does not have that problem.

## A Synology NAS

    gateway:
      external:
        - name: nas
          kind: synology
          url: https://nas.example:5001      # DSM's https port (5001 by default)
          username_env: SYNOLOGY_NAS_USER
          password_env: SYNOLOGY_NAS_PASSWORD
          tls_fingerprint: sha256:3F:A2:...  # see "Certificates"; or ca_file, or neither if
                                             # the NAS has a certificate for this exact name
          # timeout_s: 15
          # session_name: FileStation        # the default; DSM refuses other names for an
                                             # account that may use File Station only

| Tool | Does |
|---|---|
| `get_info` | host name and what File Station supports |
| `list_shares` | the shared folders the account can see |
| `list_files` | what is directly inside a folder (`path`, `limit`, `offset`) |
| `search_files` | files by name under a folder, searching subfolders (`folder_path`, `pattern`) |
| `dir_size` | total size and file count of a folder |

Every tool reads; none writes, moves or deletes. Create a DSM account for this that may
use File Station and nothing else, with read-only rights to the shares you want visible
and **without 2-step verification**
(a login that needs a code cannot be automated; the error says so). The gateway logs in
on first use, keeps one session, logs in again if DSM drops it, and logs out when it
stops. The account, password and session id are sent in request bodies, never in a URL.

Plain `http` (DSM's port 5000) is refused unless the entry says `allow_insecure: true`:
the password would cross the network in clear at every login.

## Home Assistant

    gateway:
      external:
        - name: home
          kind: homeassistant
          url: https://homeassistant.example:8123
          token_env: TECTUM_HA_TOKEN
          service_domains: []                # e.g. [light, switch]
          # allow_insecure: true             # only if Home Assistant has no https; the
                                             # token then crosses the network in clear

Make the token in Home Assistant under your profile, "Long-lived access tokens", and
put it in with `scripts/set-secret TECTUM_HA_TOKEN`.

| Tool | Does |
|---|---|
| `list_states` | entities with their state; narrow with `domain` or `search` |
| `get_state` | one entity with all its attributes |
| `call_service` | calls a service; **only present when `service_domains` lists a domain** |

With `service_domains` empty or absent the target is read-only and has no
`call_service` tool at all. When it lists domains, a call goes through only if the
service's domain is listed **and** every entity it names belongs to a listed domain. A
call cannot target a device, an area, a label or a floor, and cannot carry a target
inside `data`: those could reach entities of any domain. List as few domains as you
need; think twice about `lock`, `alarm_control_panel`, `cover` and `homeassistant`.

A long-lived token carries all the rights of the user who made it. For a tighter
bound, make it as a separate, non-administrator Home Assistant user.

## Certificates

A device on a home network often has a certificate the system does not trust for the
address you use: self-signed, made for a host name rather than its IP address, issued
by your own CA, or lapsed. Do not turn verification off. Tell the gateway which
certificate to trust instead (`synology` targets):

- **`tls_fingerprint`**: trust exactly one certificate, like an SSH host key. Read the
  fingerprint from the gateway's own vantage point:

      docker compose exec gateway python -m tectum_gateway fingerprint https://nas.example:5001

  It prints `tls_fingerprint: sha256:...` and the certificate's end date. Compare the
  fingerprint with what the device's admin page shows (DSM: Control Panel > Security >
  Certificate) before you paste it in, since this first read is not verified by anything.
  From then on the gateway sends nothing unless the device presents that certificate:
  the check is made in every TLS handshake, before the request. The host name and the
  dates are not checked; the key is what identifies the device. A lapsed pinned
  certificate is still accepted, and `/status` shows `pinned_certificate_expired` so
  you notice. When the device gets a new certificate, the target stops with an error
  naming the new fingerprint: check it and update the pin.
- **`ca_file`**: a PEM file of the certificate authorities to trust, for a device whose
  certificate comes from your own CA. The host name is checked as usual. The file must
  be readable inside the gateway container.

With neither, the system's trust store is used and the name in the URL must match the
certificate. That is the best case, when the device has a valid certificate for a name
you can use.

Pinning and `ca_file` are offered by `synology` targets now. Other kinds verify against
the system's trust store; `verify_tls: false` together with `allow_insecure: true` is the
way out for them, and it means anyone on the path can read the credential.

## Another model API (an agent gateway, a second model server)

Model endpoints are not gateway targets; they are where `reason`, `memory` and `fetch`
send prompts. Anything that speaks the OpenAI API (`/v1/models`,
`/v1/chat/completions`) can be listed beside your Ollama:

    models:
      endpoints:
        - {name: local, kind: ollama, url: http://host.docker.internal:11434}
        - name: agent
          kind: openai
          url: http://agent.example:8000/v1
          api_key_env: AGENT_API_KEY         # only if it wants a key
      contributors: [qwen3.5:9b, gemma4:12b, agent-model]
      synthesis: gemma4:12b

The models an endpoint reports are then named under `contributors` like any other, and
`GET /models` on reason shows which endpoint each one was found on. If the endpoint
wants a key:

    scripts/set-secret --file .env.models AGENT_API_KEY
    docker compose --profile reason up -d reason reason-worker

Things to know:

- An endpoint that names `api_key_env` is sent that key and no other. One that names
  none is sent nothing, unless `TECTUM_REASON_MODEL_API_KEY` is set, which goes to
  every endpoint without a key of its own.
- An OpenAI-compatible endpoint does not say what its models weigh, so they do not
  count against `vram_budget_gb` and the size cap cannot apply to them.
- If the endpoint is an agent with tools or its own memory rather than a bare model,
  its answer is not a like-for-like contribution: it may have looked things up that
  the other contributors could not. The divergence figures will show it as an outlier
  more often. That can be what you want; just read the drift page with it in mind.
- `api_key_env` is read by `reason` only. `memory` (embeddings) and `fetch` (the optional
  intent model) cannot yet send a key to an endpoint when run from the bundled compose
  file, so point those two at an endpoint that needs none.
