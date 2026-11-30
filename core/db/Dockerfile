# Postgres 17 + pgvector with the core schema baked in.
# The SQL is copied (not bind-mounted) with explicit modes so first boot does not
# depend on the permissions or umask of the host checkout: the entrypoint reads
# /docker-entrypoint-initdb.d as the unprivileged postgres user.
FROM pgvector/pgvector:pg17
COPY --chmod=0644 *.sql /docker-entrypoint-initdb.d/
