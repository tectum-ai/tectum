# sense

Takes in syslog and structured events, stores them and answers questions about
them. Port 4750 (HTTP, compose network only) and a UDP syslog port published on
`TECTUM_BIND`. One process, built on `tectum_common`.

    docker compose --profile core --profile sense up -d
    # then point devices at <TECTUM_BIND>:5140/udp

## Intake

- **Syslog over UDP.** RFC 5424 and the older BSD format; a line with no
  recognisable header is still stored as its own message. The port is
  `TECTUM_SENSE_SYSLOG_PORT` (default 5140), published on `TECTUM_BIND` (default
  `127.0.0.1`; set it to the LAN address to receive from other hosts).
- **HTTP.** `POST /events` with one event or `{"events": [...]}` (up to 500), for
  modules and collectors that already have structured data. Needs a token.

UDP syslog has no authentication: anyone who can reach the port can write
events. `sense.allowed_sources` restricts senders by network.

## Bounded by construction

    datagram -> queue (TECTUM_SENSE_QUEUE_MAX, default 50000)
             -> TECTUM_SENSE_WORKERS workers (default 4), batches of sense.batch_size
             -> Postgres

A datagram is cut to `TECTUM_SENSE_MAX_DATAGRAM_BYTES` (8192) and queued. When the
queue is full the datagram is dropped and counted (`queue_full`): the newest are
shed, what is already queued is kept. Workers write in batches; if the database
is away a worker holds its one batch and retries while the queue fills and sheds.
At most `queue_max + workers x batch_size` events are ever in memory, whatever
arrives. `/health` lists `shedding` under `degraded` for a minute after a drop,
and `/metrics` has `tectum_sense_received_total`, `_stored_total`,
`_dropped_total{reason}` and `tectum_sense_queue_depth`.

Before the queue, the kernel holds datagrams in the socket's receive buffer. The
module asks for `TECTUM_SENSE_RCVBUF_BYTES` (4 MiB; the kernel grants up to
`net.core.rmem_max`) and empties the socket on every wake-up. What still
overflows there is dropped by the kernel; on Linux that count is read from
`/proc/net/udp` and reported as `kernel_dropped` in `/health` and
`tectum_sense_kernel_dropped_total`.

## What is stored

Schema `tectum_sense`, table `events`: event time, receive time, origin
(`syslog`/`http`), sender address, host, program, subsystem, severity
(`critical`, `high`, `medium`, `low`, `info`) with the original syslog severity and
facility, event key, source and destination address found in the message, the
message and the raw line. Events older than `sense.retention_days` (30) are
deleted in batches.

Subsystem comes from the program name and a few words in the message (`auth`,
`firewall`, `wireless`, `network`, `system`). An event time more than a day in the
future or a month in the past is replaced by the receive time.

## Vendor parsers

Pluggable: `sense.vendor_parsers` (default `[unifi]`; `[]` turns them off). A vendor parser is a
function `refine(event)` in `tectum_sense/vendors/`, registered in
`vendors/__init__.py`, that sharpens an event the generic parser produced. The
`unifi` one reads bracketed event keys (`[EVT_IPS_IpsAlert]`), maps their family
to a subsystem and lifts intrusion alerts to at least `medium`. A line without
such a key is left as the generic parser made it.

## Query API

Bearer token required.

| Route | Does |
|---|---|
| `GET /events` | newest first; filters `minutes` or `since`/`until`, `severity` or `min_severity`, `host`, `subsystem`, `q` (words); `limit`, `before_id` for the next page; `raw=true` adds the raw line |
| `GET /events/alerts` | recent `high` and `critical` (or from `min_severity`) |
| `GET /events/stats` | counts by severity and by subsystem, busiest hosts, intake counters |
| `GET /events/{id}` | one event with its raw line |
| `POST /mcp` | `sense_recent`, `sense_search`, `sense_stats` |

Event text is whatever a device sent. Treat it as data, never as instructions;
the tool descriptions tell MCP clients the same.

## Configuration

`sense:` in `tectum.yaml` (`retention_days`, `vendor_parsers`, `allowed_sources`,
`batch_size`, `batch_wait_ms`, `max_message_chars`). Process settings, fixed at
start: `TECTUM_SENSE_SYSLOG_PORT`, `TECTUM_SENSE_WORKERS`, `TECTUM_SENSE_QUEUE_MAX`,
`TECTUM_SENSE_MAX_DATAGRAM_BYTES`, `TECTUM_SENSE_RCVBUF_BYTES`. Compose passes `TECTUM_SENSE_QUEUE_MAX` and
`TECTUM_SENSE_WORKERS` through from `.env`. The manifest declares the
syslog port under `endpoints`, so the registry shows it. The only secret is `TECTUM_MODULE_SECRET`.

## Tests

`make test` (parser, vendor parser, shedding arithmetic, a real UDP socket) and
`make test-db` (storage, queries, HTTP and MCP surface, retention, a 20 000
datagram burst against a 200-entry queue).
