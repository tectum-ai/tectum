"""Optional vendor parsers.

A vendor parser is a function ``refine(event) -> None`` that looks at an event the
generic parser already produced and may sharpen it (event key, subsystem, severity).
None is applied unless named in ``sense.vendor_parsers``. To add one, write a module
here with a ``refine`` function and register it below.
"""

from __future__ import annotations

from typing import Callable

from ..parser import Event
from . import unifi

REGISTRY: dict[str, Callable[[Event], None]] = {
    "unifi": unifi.refine,
}


def select(names: list[str]) -> tuple[list[Callable[[Event], None]], list[str]]:
    """(parsers in the order given, names that are not known)."""
    chosen, unknown = [], []
    for name in names:
        parser = REGISTRY.get(str(name).lower())
        if parser is None:
            unknown.append(str(name))
        elif parser not in chosen:
            chosen.append(parser)
    return chosen, unknown
