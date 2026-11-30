# Tests need no LAN and no GPU: every network call goes through a mock transport
# and the database is replaced by an in-memory fake.
VENV    ?= .venv
PY      := $(VENV)/bin/python
STAMP   := $(VENV)/.installed
COMPOSE ?= docker compose -p tectum-dev
SMOKE   ?= docker compose -p tectum-smoke

.PHONY: test test-db test-ash test-e2e init venv build up down logs clean

test: $(STAMP)
	$(PY) -m pytest -q

# Database tests: role provisioning, grants, migrations, the job queue and every
# module's database-backed tests against a real Postgres. Starts a throwaway db (project tectum-smoke;
# CI passes SMOKE="docker compose -p tectum-ci" so the two never collide) and removes it after.
test-db: $(STAMP)
	$(SMOKE) up -d --build db
	@host=$$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $$($(SMOKE) ps -q db)); \
	TECTUM_TEST_DB_HOST=$$host $(PY) -m pytest -q -m db; rc=$$?; \
	$(SMOKE) down -v; exit $$rc

# ./tectum init under busybox ash in a throwaway container (needs the busybox image).
test-ash: $(STAMP)
	$(PY) -m pytest -q -m container

# A stranger's install, twice, in a throwaway docker-in-docker container: ./tectum init
# --defaults, then a fully custom scripted one, each up to a healthy stack. Privileged
# container; about ten minutes. The container and everything in it are removed after.
test-e2e: $(STAMP)
	$(PY) -m pytest -q -m e2e -s tests/e2e

init:
	./tectum init

venv: $(STAMP)

PACKAGES := common core modules/gateway modules/fetch modules/memory modules/reason modules/sense modules/arbiter modules/pulse

$(STAMP): $(addsuffix /pyproject.toml,$(PACKAGES))
	@if command -v uv >/dev/null 2>&1; then \
		uv venv --quiet --allow-existing $(VENV) && \
		uv pip install --quiet --python $(PY) $(foreach p,$(PACKAGES),-e "./$(p)[test]"); \
	else \
		python3 -m venv $(VENV) && \
		$(PY) -m pip install --quiet $(foreach p,$(PACKAGES),-e "./$(p)[test]"); \
	fi
	@touch $(STAMP)

build:
	$(COMPOSE) --profile core build

up:
	$(COMPOSE) --profile core up -d

down:
	$(COMPOSE) --profile core down

logs:
	$(COMPOSE) --profile core logs -f --tail=100

clean:
	rm -rf $(VENV) .pytest_cache
