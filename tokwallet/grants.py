"""Grants: who may spend which source, for what, and how much.

The owner writes one file (JSON, default :data:`DFLT_CONFIG`, or ``$TOKWALLET_CONFIG``);
the wallet reads it and never writes it. It names the sources and, per consumer, a grant::

    {
      "sources": {
        "plan": {"kind": "claude-plan", "label": "Claude plan, this Mac", "effort": "low"}
      },
      "grants": {
        "notes-digest": {
          "sources": ["plan"], "models": ["haiku"], "purpose": "personal",
          "caps": [{"calls": 200, "per": "day"}, {"usd": 5, "per": "month"}],
          "why": "https://github.com/me/notes/issues/3"
        },
        "recipe-page": {
          "sources": ["plan"], "origins": ["https://recipes.example.org"],
          "caps": [{"calls": 30, "per": "day"}]
        }
      }
    }

A grant without a cap is refused when the file is read: every consumer is capped. A
``usd`` cap on a plan counts the list-price figure the plan reports (no money is charged;
it bounds the size of what a consumer may run). A source entry's other fields are the
keyword arguments of its constructor (:data:`tokwallet.sources.SOURCE_KINDS`), so
``"purposes"`` and ``"pages"`` there are where the owner widens what a plan may serve.
``"off": true`` on a grant or a source stops it at once (the kill switch).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union

from tokwallet.sources import PURPOSES, SOURCE_KINDS, Source

DFLT_CONFIG = "~/.config/tokwallet/wallet.json"
CONFIG_ENV = "TOKWALLET_CONFIG"
PERIODS = ("hour", "day", "week", "month")


@dataclass(frozen=True)
class Cap:
    """At most ``calls`` calls, or ``usd`` dollars (list price for a plan), per ``per``."""

    per: str
    calls: Optional[int] = None
    usd: Optional[float] = None

    def __post_init__(self):
        if self.per not in PERIODS:
            raise ValueError(f"a cap's 'per' must be one of {PERIODS}, not {self.per!r}")
        if (self.calls is None) == (self.usd is None):
            raise ValueError("a cap names exactly one of 'calls' or 'usd'")
        limit = self.calls if self.calls is not None else self.usd
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 0:
            raise ValueError(f"a cap's limit must be a number >= 0, not {limit!r}")


@dataclass(frozen=True)
class Grant:
    """What one consumer may spend: which sources (in order of preference), which models
    (empty: each source's own list), for what purpose, under which caps, and, for a web
    page, from which origins."""

    consumer: str
    sources: tuple[str, ...]
    caps: tuple[Cap, ...]
    models: tuple[str, ...] = ()
    purpose: str = "personal"
    origins: tuple[str, ...] = ()
    why: str = ""
    off: bool = False


_GRANT_FIELDS = {"sources", "caps", "models", "purpose", "origins", "why", "off"}


def _grant(consumer: str, entry: Mapping[str, Any], source_ids) -> Grant:
    if not isinstance(entry, Mapping):
        raise ValueError(f"grant {consumer!r} must be an object")
    unknown = set(entry) - _GRANT_FIELDS
    if unknown:
        raise ValueError(f"grant {consumer!r} has unknown fields {sorted(unknown)}")
    sources = tuple(entry.get("sources") or ())
    if not sources:
        raise ValueError(f"grant {consumer!r} names no source")
    missing = [s for s in sources if s not in source_ids]
    if missing:
        raise ValueError(f"grant {consumer!r} names sources the file does not define: {missing}")
    caps = tuple(Cap(**c) for c in entry.get("caps") or ())
    if not caps:
        raise ValueError(
            f"grant {consumer!r} has no cap: every consumer is capped "
            '(e.g. "caps": [{"calls": 100, "per": "day"}])'
        )
    purpose = entry.get("purpose", "personal")
    if purpose not in PURPOSES:
        raise ValueError(f"grant {consumer!r}: purpose must be one of {PURPOSES}")
    origins = tuple(entry.get("origins") or ())
    bad = [
        o
        for o in origins
        if not isinstance(o, str)
        or not o.startswith(("https://", "http://"))
        or o.rstrip("/") != o
        or o.count("/") > 2
    ]
    if bad:
        raise ValueError(f"grant {consumer!r}: an origin is scheme://host[:port], no path: {bad}")
    return Grant(
        consumer=consumer,
        sources=sources,
        caps=caps,
        models=tuple(entry.get("models") or ()),
        purpose=purpose,
        origins=origins,
        why=str(entry.get("why") or ""),
        off=bool(entry.get("off", False)),
    )


def load_config(config: Union[None, str, os.PathLike, Mapping] = None) -> dict:
    """The wallet file as a dict: ``config`` itself when it is a mapping, else the file at
    ``config``, ``$TOKWALLET_CONFIG`` or :data:`DFLT_CONFIG`."""
    if isinstance(config, Mapping):
        return dict(config)
    path = Path(os.path.expanduser(str(config or os.environ.get(CONFIG_ENV) or DFLT_CONFIG)))
    if not path.is_file():
        raise FileNotFoundError(
            f"no wallet file at {path}: the owner writes it (sources and grants; see "
            "tokwallet.grants for its shape)"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"{path} must hold a JSON object")
    return dict(data)


def sources_from(
    config: Mapping, *, kinds: Mapping[str, Callable[..., Source]] = SOURCE_KINDS
) -> dict[str, Source]:
    """The sources the file defines, built by their ``kind``'s constructor, minus those
    marked ``"off"``. Constructing a source calls nothing."""
    out = {}
    for sid, entry in (config.get("sources") or {}).items():
        entry = dict(entry)
        if entry.pop("off", False):
            continue
        kind = entry.pop("kind", None)
        if kind not in kinds:
            raise ValueError(f"source {sid!r}: kind {kind!r} is not one of {sorted(kinds)}")
        out[sid] = kinds[kind](sid, **entry)
    return out


def grants_from(config: Mapping, *, source_ids) -> dict[str, Grant]:
    """The grants the file defines, checked: each names defined sources and a cap, and no
    origin is granted to two consumers."""
    grants = {
        c: _grant(c, e, set(source_ids) | _declared(config)) for c, e in (config.get("grants") or {}).items()
    }
    seen: dict[str, str] = {}
    for g in grants.values():
        for o in g.origins:
            if o in seen:
                raise ValueError(f"origin {o} is granted to both {seen[o]!r} and {g.consumer!r}")
            seen[o] = g.consumer
    return grants


def _declared(config: Mapping) -> set:
    """Source ids the file declares, those switched off included (a grant may name one)."""
    return set((config.get("sources") or {}))


__all__ = [
    "Cap",
    "Grant",
    "PERIODS",
    "DFLT_CONFIG",
    "CONFIG_ENV",
    "load_config",
    "sources_from",
    "grants_from",
]
