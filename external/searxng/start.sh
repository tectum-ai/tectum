#!/bin/sh
# SearXNG refuses to start with its default secret key. Nothing here keeps
# sessions or preferences, so a fresh random key at every start is enough and
# there is no secret to store or rotate.
set -eu
SEARXNG_SECRET="$(head -c 32 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9')"
export SEARXNG_SECRET
exec /usr/local/searxng/entrypoint.sh
