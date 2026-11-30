"""tectum.yaml, re-read when it changes on disk.

A missing, unreadable or malformed file never stops core: the last good copy
(or nothing) keeps being served. It is not quiet about it either: the problem is
under `degraded` in /health with what to do about it, it is logged as an error, and
the error is repeated every few minutes while it lasts. Modules that ask for their
section meanwhile get a 503 and report `config` under their own `degraded`.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tectum_common import siteconfig

log = logging.getLogger("tectum.core.config")

MAX_CONFIG_BYTES = 1_000_000
REMIND_S = 300.0   # how often a lasting problem is logged again

# What to do about each problem: shown in /health and in the log.
FIXES = {
    "missing": "there is no tectum.yaml: run ./tectum init, which creates config/tectum.yaml",
    "permission_denied": "core runs as uid 10001 and may not read it: config/ must be mode 0755 "
                         "and tectum.yaml 0644 (./tectum init repairs both)",
    "unreadable": "it could not be read; check that it is a regular file core may read",
    "is_a_directory": "the path is a directory, which docker creates when the file it was asked "
                      "to mount did not exist: remove it and run ./tectum init",
    "too_large": f"it is larger than {MAX_CONFIG_BYTES} bytes",
    "invalid_yaml": "it is not valid YAML; the last good copy is served until it is fixed",
    "not_a_mapping": "its top level must be a mapping of sections",
}


class ConfigStore:
    def __init__(self, path: str | Path, clock: Callable[[], float] = time.monotonic):
        self.path = Path(path)
        self._data: dict[str, Any] = {}
        self._stamp: tuple[int, int] | None = None
        self._clock = clock
        self._next_reminder = 0.0
        self.loaded = False
        self.error: str | None = None
        self.problems: list[str] = []   # schema errors in the loaded file (still served)

    @property
    def stamp(self) -> tuple[int, int] | None:
        return self._stamp

    @property
    def fix(self) -> str | None:
        """What to do about the current problem, for /health. None when there is none."""
        return None if self.error is None else FIXES.get(self.error, self.error)

    def _fail(self, reason: str) -> None:
        now = self._clock()
        if self.error != reason or now >= self._next_reminder:
            log.error(
                "config file not usable",
                extra={"reason": reason, "path": str(self.path), "fix": FIXES.get(reason, reason),
                       "serving": "the last good copy" if self.loaded
                       else "nothing: modules run on their defaults"},
            )
            self._next_reminder = now + REMIND_S
        self.error = reason

    def reload_if_changed(self) -> None:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            self._stamp = None
            return self._fail("missing")
        except PermissionError:
            # The usual cause: a config directory that core's user may not enter.
            self._stamp = None
            return self._fail("permission_denied")
        except OSError:
            self._stamp = None
            return self._fail("unreadable")
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            if self.error is not None:
                self._fail(self.error)   # still there: logged again when a reminder is due
            return
        self._stamp = stamp
        if self.path.is_dir():
            # What docker leaves behind when the bind-mount source did not exist.
            return self._fail("is_a_directory")
        if st.st_size > MAX_CONFIG_BYTES:
            return self._fail("too_large")
        try:
            doc = siteconfig.parse(self.path.read_text(encoding="utf-8"), self.path)
        except PermissionError:
            return self._fail("permission_denied")
        except (OSError, UnicodeDecodeError):
            return self._fail("unreadable")
        except siteconfig.ConfigError as exc:
            return self._fail(exc.reason if exc.reason in FIXES else "invalid_yaml")
        # Served even with schema errors: each module checks its own section and keeps
        # its defaults for what it cannot use. The errors are reported, not hidden.
        problems = siteconfig.validate(doc)
        self.problems = [str(p) for p in siteconfig.errors(problems)]
        self._data = doc.plain()
        self.loaded = True
        log.info("config loaded", extra={"sections": sorted(map(str, self._data))})
        for p in problems:
            (log.warning if p.warning else log.error)(
                "config setting not valid" if not p.warning else "config setting unknown",
                extra={"problem": str(p), "fix": "./tectum config check"})
        self.error = None

    def sections(self) -> list[str]:
        self.reload_if_changed()
        return sorted(str(k) for k in self._data)

    def section(self, name: str) -> tuple[dict[str, Any], bool]:
        """Return (section, present). A section that is not a mapping counts as absent."""
        self.reload_if_changed()
        value = self._data.get(name)
        if isinstance(value, dict):
            return value, True
        return {}, False
