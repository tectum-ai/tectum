# Bundled search service: stock SearXNG with the JSON API switched on.
# Settings are baked in (not bind-mounted) so the container does not depend on
# the file modes of the host checkout, and it runs as the image's non-root user.
FROM searxng/searxng:2026.11.14-a7128d5d1
COPY --chmod=0644 settings.yml /etc/searxng/settings.yml
COPY --chmod=0755 start.sh /usr/local/bin/tectum-search-start
USER searxng
ENTRYPOINT ["/usr/local/bin/tectum-search-start"]
