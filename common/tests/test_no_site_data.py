"""This repository is published: nothing site-specific may be baked into it.

Three checks over every tracked (and not-yet-tracked, not ignored) file:

1. No private-range IP address, except in test fixtures (the fetcher's tests of
   private-address blocking need addresses to block).
2. Every host named in a URL is plainly a placeholder (`*.example`, `*.test`,
   a single-label compose name, loopback) or is on the short reviewed list of
   public services the defaults refer to. A new hostname has to be added to that
   list on purpose.
3. None of the owner's own site terms appear. Those terms are not written here:
   they are read from `.site-terms` (gitignored, one per line) when it exists,
   and from `TECTUM_SITE_TERMS` (comma separated). Without either, the check is
   skipped.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

PRIVATE_IP = re.compile(
    r"(?<![\d.])(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])"
)
URL_HOST = re.compile(r"https?://([A-Za-z0-9][A-Za-z0-9.-]*)")
IP_LITERAL = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
PLACEHOLDER_SUFFIXES = (".example", ".test", ".invalid", ".localhost")
PLACEHOLDER_HOSTS = {"example.com", "example.org", "example.net", "localhost",
                     "host.docker.internal"}
# Public services the shipped defaults name. Reviewed; extend deliberately.
PUBLIC_DEFAULTS = {
    "en.wikipedia.org",          # fetch: default wiki API
    "www.w3.org",                # XML namespaces in feed parsing
    # tectum.example.yaml: example news feeds
    "feeds.bbci.co.uk", "feeds.npr.org", "rss.dw.com", "www.abc.net.au", "www.ansa.it",
    "www.france24.com", "www.pbs.org", "www.rfi.fr", "www.rte.ie", "www.srf.ch",
    "www.tagesschau.de", "www3.nhk.or.jp", "en.yna.co.kr",
    # deploy/host/model-host/vault-setup.sh: the Bitwarden CLI's official downloads
    "vault.bitwarden.com", "github.com",
    # CODE_OF_CONDUCT.md: the Contributor Covenant's own links
    "www.contributor-covenant.org",
    # scripts/publish-public.sh: GET /user, for the project account's noreply e-mail id
    "api.github.com",
    # CHANGELOG.md: the format and versioning specs it follows
    "keepachangelog.com", "semver.org",
}


def tracked_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=REPO,
                             capture_output=True, text=True, timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git is not available")
    return [REPO / line for line in out.splitlines() if line]


def texts():
    for path in tracked_files():
        try:
            yield path, path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue


def is_test_fixture(path: Path) -> bool:
    rel = path.relative_to(REPO)
    return "tests" in rel.parts or rel.name == "testing.py"


def test_the_scan_covers_the_whole_repository():
    top = {p.relative_to(REPO).parts[0] for p in tracked_files()}
    assert {"common", "core", "modules", "docs", "compose.yaml", "tectum", "README.md",
            "tectum.example.yaml", "CLAUDE.md", ".gitignore"} <= top
    # .gitignore proves dotfiles are scanned. No CI folder (.forgejo, .github) is required:
    # which one a tree has depends on where it is hosted.
    modules = {p.relative_to(REPO).parts[1] for p in tracked_files()
               if p.relative_to(REPO).parts[0] == "modules" and len(p.relative_to(REPO).parts) > 2}
    assert {"fetch", "memory", "reason", "gateway"} <= modules


def test_no_private_addresses_outside_test_fixtures():
    hits = [f"{path.relative_to(REPO)}: {m}" for path, text in texts()
            if not is_test_fixture(path) for m in PRIVATE_IP.findall(text)]
    assert hits == []


def host_is_generic(host: str) -> bool:
    host = host.lower().rstrip(".")
    if "." not in host:                       # compose service name or a placeholder word
        return True
    if host in PLACEHOLDER_HOSTS or host.endswith(PLACEHOLDER_SUFFIXES):
        return True
    return host in PUBLIC_DEFAULTS


def test_every_url_host_is_a_placeholder_or_a_reviewed_public_default():
    hits = set()
    for path, text in texts():
        fixture = is_test_fixture(path)
        for host in URL_HOST.findall(text):
            if IP_LITERAL.match(host):
                # loopback/unspecified anywhere; other literals only as test vectors
                if host.startswith("127.") or host == "0.0.0.0" or fixture:
                    continue
            elif host_is_generic(host):
                continue
            hits.add(f"{path.relative_to(REPO)}: {host}")
    assert sorted(hits) == []


def site_terms() -> list[str]:
    terms = [t for t in os.environ.get("TECTUM_SITE_TERMS", "").split(",")]
    local = REPO / ".site-terms"
    if local.is_file():
        terms += [line for line in local.read_text().splitlines() if not line.startswith("#")]
    return sorted({t.strip().lower() for t in terms if len(t.strip()) >= 3})


def test_no_site_terms_anywhere():
    terms = site_terms()
    if not terms:
        pytest.skip("no .site-terms file and no TECTUM_SITE_TERMS: nothing to look for")
    pattern = re.compile("|".join(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])" for t in terms))
    hits = []
    for path, text in texts():
        found = sorted(set(pattern.findall(text.lower())))
        if found:
            # the count, not the terms: a failure message must not print them either
            hits.append(f"{path.relative_to(REPO)}: {len(found)} term(s)")
    assert hits == []


def test_site_terms_file_is_ignored_by_git():
    ignored = (REPO / ".gitignore").read_text().splitlines()
    assert ".site-terms" in ignored
