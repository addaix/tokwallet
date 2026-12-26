"""The wallet: one call through a granted source, capped before and recorded after.

:class:`Wallet` joins the four parts: the owner's grants (:mod:`tokwallet.grants`), the
sources (:mod:`tokwallet.sources`), the gate and the spend record, both from
``enlace_metering`` (``call_count_cap`` and ``credit_cap`` over a ``UsageLedger``)::

    >>> from tokwallet import Wallet, callable_source
    >>> config = {"sources": {"echo": {"kind": "echo"}},
    ...           "grants": {"demo": {"sources": ["echo"], "caps": [{"calls": 2, "per": "day"}]}}}
    >>> kinds = {"echo": lambda sid: callable_source(sid, lambda r: r.prompt[::-1], unit="none")}
    >>> wallet = Wallet(config, kinds=kinds, ledger={})
    >>> wallet.spend("demo", "olleh").text
    'hello'
    >>> wallet.spend("demo", "olleh").text
    'hello'
    >>> wallet.spend("demo", "olleh")
    Traceback (most recent call last):
    ...
    tokwallet.sources.Refused: A cap or the plan's own limit is reached; it resets later.

Each call is counted before it runs (write-ahead, under a lock), so a call that crashes
still counts, and two processes cannot both take the last call of a cap. The record holds
who, which source and model, the tokens, the cost and the outcome: never the prompt or
the answer.
"""

from __future__ import annotations

import contextlib
import math
import os
import secrets
import threading
import warnings
from collections import Counter
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, MutableMapping, Optional, Union

from enlace_metering import GateRequest, UsageLedger, call_count_cap, credit_cap

from tokwallet.grants import Cap, Grant, grants_from, load_config, sources_from
from tokwallet.sources import SOURCE_KINDS, Refused, Request, Source, Spent

DFLT_LEDGER_DIR = "~/.local/share/tokwallet/ledger"

#: Where only dollars limit a grant: how many calls that nobody can price (no estimate, and
#: running, failed or cut short) use up its smallest ``usd`` cap.
UNPRICED_CALLS = 3


def _period_bounds(now: datetime, per: str) -> tuple[datetime, datetime]:
    """The calendar ``per`` (UTC) holding ``now``: its start and the next one's."""
    start = now.replace(minute=0, second=0, microsecond=0)
    if per == "hour":
        return start, start + timedelta(hours=1)
    day = start.replace(hour=0)
    if per == "day":
        return day, day + timedelta(days=1)
    if per == "week":
        monday = day - timedelta(days=day.weekday())
        return monday, monday + timedelta(days=7)
    first = day.replace(day=1)
    return first, (first + timedelta(days=32)).replace(day=1)


def _default_ledger() -> MutableMapping:
    from dol import JsonFiles, mk_dirs_if_missing

    root = Path(os.path.expanduser(DFLT_LEDGER_DIR))
    root.mkdir(parents=True, exist_ok=True)
    return mk_dirs_if_missing(JsonFiles(str(root)))


@contextlib.contextmanager
def _file_lock(path: Optional[Path]) -> Iterator[None]:
    """An exclusive lock between processes on ``path`` (none when ``path`` is None)."""
    if path is None:
        yield
        return
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _amount(cost: Any) -> Optional[float]:
    """``cost`` as an amount a cap can count, or None: not a number, endless or negative."""
    try:
        amount = float(cost)
    except Exception:  # whatever a source put there, its answer is not lost for it
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def _answer(out: Any) -> Spent:
    """What a source returned, as a plain :class:`Spent` whose cost is an amount or None,
    and whose token counts are whole numbers.

    The call is over and may be paid for, so an answer of another shape is kept as its text.
    """
    if not hasattr(out, "text"):
        return Spent(text=str(out))
    values = {f.name: getattr(out, f.name, f.default) for f in fields(Spent) if f.name != "text"}
    tokens = {k: int(_amount(values[k]) or 0) for k in ("input_tokens", "output_tokens")}
    model = None if values["model"] is None else str(values["model"])
    return Spent(text=out.text, **{**values, **tokens, "model": model, "cost": _amount(values["cost"])})


def _only_dollars_limit(grant: Grant) -> bool:
    return all(c.calls is None for c in grant.caps)


def _dollar_limits(grant: Grant) -> list[float]:
    return [float(c.usd) for c in grant.caps if c.usd is not None and math.isfinite(c.usd)]


def _at_most(dollars: float) -> dict:
    """The marks of a row whose cost is unknown: a grant that only dollars limit counts it
    as ``dollars``, any other at its ``cost_usd``."""
    return {"cost_is_lower_bound": True, "proposed_cost_usd": dollars}


class Wallet:
    """Spend the owner's capacity, per consumer, as the owner's grants allow.

    ``config``: the wallet file's content, or its path (default: the owner's file, read
    again whenever it changes, so editing it is the kill switch). ``kinds``: the source
    constructors a file may name. ``sources``: sources built in code, added to (and
    overriding) the file's. ``ledger``: the spend record, any ``MutableMapping`` (default:
    JSON files under :data:`DFLT_LEDGER_DIR`) or a ``UsageLedger``. ``lock_path``: a file
    locked while a call is gated and counted, so processes sharing a ledger cannot overrun
    a cap (default: beside the default ledger; none for a ledger passed in, so a ledger on
    disk that several processes share needs one). ``now``: the clock. A grant that lists a
    source counted in dollars must have a ``usd`` cap: the file is refused otherwise. One
    whose only caps are in dollars may not list a source counted in credits, which they
    never count: a ``config`` mapping is refused, a file loads with a warning. Where only
    dollars limit a grant, a dollar call that is answered without its cost (or refused, as
    billed without saying how much), and had no estimate (or one of 0), uses up the
    ``usd`` caps of its period, since nothing can tell what is left of them. One that is
    running, or that failed, counts as a third (:data:`UNPRICED_CALLS`) of the smallest.
    """

    def __init__(
        self,
        config: Union[None, str, os.PathLike, Mapping] = None,
        *,
        kinds: Mapping[str, Callable[..., Source]] = SOURCE_KINDS,
        sources: Optional[Mapping[str, Source]] = None,
        ledger: Union[None, MutableMapping, UsageLedger] = None,
        lock_path: Union[None, str, os.PathLike] = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._config_arg, self._kinds, self._extra = config, kinds, dict(sources or {})
        if ledger is None:  # the default record on disk is shared by processes: lock it
            ledger = _default_ledger()
            lock_path = lock_path or Path(os.path.expanduser(DFLT_LEDGER_DIR)).parent / "ledger.lock"
        self.ledger = ledger if isinstance(ledger, UsageLedger) else UsageLedger(ledger)
        self._lock_path = Path(os.path.expanduser(str(lock_path))) if lock_path else None
        self._thread_lock = threading.Lock()
        self.now = now
        self._stamp: Any = object()
        self._load()

    # ------------------------------------------------------------------ the owner's file
    def _stamp_now(self) -> Any:
        if isinstance(self._config_arg, Mapping):
            return None
        from tokwallet.grants import CONFIG_ENV, DFLT_CONFIG

        path = Path(os.path.expanduser(str(self._config_arg or os.environ.get(CONFIG_ENV) or DFLT_CONFIG)))
        try:
            st = path.stat()
            return (str(path), st.st_mtime_ns, st.st_size)
        except OSError:
            return (str(path), None, None)

    def _load(self) -> None:
        stamp = self._stamp_now()
        if stamp == self._stamp:
            return
        config = load_config(self._config_arg)
        sources = sources_from(config, kinds=self._kinds)
        sources.update(self._extra)
        self.sources: dict[str, Source] = sources
        grants = grants_from(config, source_ids=sources)
        for g in grants.values():
            paid = [sid for sid in g.sources if sid in sources and sources[sid].unit == "usd"]
            if paid and not any(c.usd is not None for c in g.caps):
                raise ValueError(
                    f"grant {g.consumer!r}: source {paid[0]!r} spends dollars, so the grant needs a usd cap"
                )
            self._check_reachable(g, sources)
        self.grants: dict[str, Grant] = grants
        self._stamp = stamp

    def _check_reachable(self, grant: Grant, sources: Mapping[str, Source]) -> None:
        """Refuse a grant with a source that none of its caps can ever stop.

        Credits are not dollars: such calls add nothing to a ``usd`` cap. A grant already
        in the owner's file still loads, with a warning, so that a consumer in use does
        not stop, nor the others with it.
        """
        if grant.off or not _only_dollars_limit(grant):
            return
        used = [sources[s] for s in grant.sources if s in sources]
        uncapped = [s.id for s in used if s.unit == "credits" and grant.purpose in s.purposes]
        if not uncapped:
            return
        problem = (
            f"grant {grant.consumer!r}: source {uncapped[0]!r} is counted in credits, which a usd "
            'cap never counts, so nothing limits it; add a calls cap ({"calls": 100, "per": "day"})'
        )
        if isinstance(self._config_arg, Mapping):
            raise ValueError(problem)
        warnings.warn(problem, stacklevel=2)

    def grant(self, consumer: str) -> Grant:
        """The consumer's grant; :class:`Refused` (``no_source``) when it has none or it is off."""
        self._load()
        g = self.grants.get(consumer)
        if g is None or g.off:
            raise Refused("no_source", f"no grant for consumer {consumer!r}")
        return g

    def consumer_for_origin(self, origin: Optional[str]) -> str:
        """The consumer whose grant lists the page ``origin``; :class:`Refused` otherwise."""
        self._load()
        for g in self.grants.values():
            if origin and origin in g.origins and not g.off:
                return g.consumer
        raise Refused("no_source", f"no grant lists the origin {origin!r}")

    # ------------------------------------------------------------------ choosing
    def _usable(self, grant: Grant, *, page: bool) -> Iterator[Source]:
        for sid in grant.sources:
            src = self.sources.get(sid)
            if src is None:  # switched off in the file
                continue
            if grant.purpose not in src.purposes or (page and not src.pages):
                continue
            yield src

    def _pick(self, grant: Grant, source: Optional[str], *, page: bool) -> Source:
        usable = list(self._usable(grant, page=page))
        if source is not None:
            usable = [s for s in usable if s.id == source]
            if not usable:
                raise Refused(
                    "no_source",
                    f"{grant.consumer!r} may not use source {source!r} "
                    f"for {grant.purpose!r}{' from a page' if page else ''}",
                )
        last: Optional[Refused] = None
        for src in usable:
            try:
                if src.check:
                    src.check()
                return src
            except Refused as e:
                last = e
        if last is not None:
            raise last
        raise Refused(
            "no_source",
            f"none of {grant.consumer!r}'s sources serves {grant.purpose!r}{' pages' if page else ''}",
        )

    @staticmethod
    def _model(grant: Grant, src: Source, model: Optional[str]) -> Optional[str]:
        allowed = grant.models or src.models
        if model is None:
            return allowed[0] if allowed else None
        if allowed and model not in allowed:
            raise Refused("model", f"model {model!r} is not among {list(allowed)}")
        return model

    # ------------------------------------------------------------------ caps
    def _cap_state(self, consumer: str, grant: Grant, cap: Cap, now: datetime) -> dict:
        start, resets = _period_bounds(now, cap.per)
        if cap.calls is not None:
            used: float = self.ledger.count_since(consumer, start)
            limit: float = cap.calls
        else:
            limit = float(cap.usd)
            used = self.ledger.spend_since(
                consumer, start, lower_bound_at_proposed=_only_dollars_limit(grant)
            )
        return {
            "per": cap.per,
            "unit": "calls" if cap.calls is not None else "usd",
            "used": used,
            "limit": limit,
            "resets_at": resets.isoformat(),
        }

    def _gate(self, consumer: str, grant: Grant, now: datetime, *, proposed: Optional[float] = None) -> None:
        for cap in grant.caps:
            if cap.calls is not None:
                policy, code = call_count_cap(cap.calls, period=cap.per), "rate_limit"
            else:
                policy = credit_cap(
                    float(cap.usd), period=cap.per, lower_bound_at_proposed=_only_dollars_limit(grant)
                )
                code = "no_credit"
            decision = policy(
                GateRequest(principal=consumer, ledger=self.ledger, now=now, proposed_cost_usd=proposed)
            )
            if not decision.allow:
                raise Refused(code, decision.reason + self._unknown_part(consumer, grant, cap, now))

    def _unknown_part(self, consumer: str, grant: Grant, cap: Cap, now: datetime) -> str:
        """For the owner's logs: how much of what a dollar cap counts stands for unknown costs."""
        if cap.usd is None or not _only_dollars_limit(grant):
            return ""
        recorded = self.ledger.spend_since(consumer, _period_bounds(now, cap.per)[0])
        unknown = self._cap_state(consumer, grant, cap, now)["used"] - recorded
        return f" ({unknown:.2f} USD of it stands for calls whose cost is not known)" if unknown > 0 else ""

    # ------------------------------------------------------------------ spending
    def spend(
        self,
        consumer: str,
        prompt: str,
        *,
        system: Optional[str] = None,
        model: Optional[str] = None,
        source: Optional[str] = None,
        max_tokens: Optional[int] = None,
        origin: Optional[str] = None,
    ) -> Spent:
        """One call for ``consumer``: :class:`Spent`, or :class:`Refused` with byok's code.

        ``source``: one of the grant's sources (default: the first usable, in the grant's
        order). ``model``: one the grant (or else the source) allows (default: its first).
        ``origin``: the web page asking, when it is one; a page's grant must list it, and a
        source must allow pages.

        A source that can price a call before sending it (:attr:`Source.estimate`, in
        dollars) has its worst case checked against the dollar caps and held on the record
        while the call runs, so concurrent calls cannot together cross a cap; the record
        then gets the call's real cost. When a dollar source gives neither an estimate nor
        a cost, and only dollar caps limit the grant, the answer is returned and the caps of
        the period count as reached: a calls cap in the grant lets such calls go on. While
        such a call runs, and when it fails, it counts as a third of the smallest dollar cap,
        so at most three run side by side (a fourth is refused, not queued), and three
        failures stop the grant for the period.
        """
        grant = self.grant(consumer)
        page = origin is not None
        if page and origin not in grant.origins:
            raise Refused("no_source", f"{consumer!r} is not granted to the origin {origin!r}")
        src = self._pick(grant, source, page=page)
        chosen = self._model(grant, src, model)
        request = Request(prompt=prompt, system=system, model=chosen, max_tokens=max_tokens)
        held = float(src.estimate(request)) if src.estimate and src.unit == "usd" else None
        if held is not None and not held >= 0:  # not an amount: no estimate
            held = None
        now = self.now()
        entry = {
            "principal": consumer,
            "month": now.strftime("%Y-%m"),
            "id": f"{now.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}",
            "ts": now.isoformat(),
            "source": src.id,
            "kind": src.kind,
            "unit": src.unit,
            "model": chosen,
            "purpose": grant.purpose,
            "origin": origin,
            "status": "started",
            "cost_usd": held or 0.0,  # the worst case, held until the call ends
        }
        unpriced: dict = {}  # no worst case to hold: a share of the smallest cap instead
        if src.unit == "usd" and not held:
            unpriced = _at_most(min(_dollar_limits(grant), default=0.0) / UNPRICED_CALLS * (1 + 1e-9))
        with self._thread_lock, _file_lock(self._lock_path):
            self._gate(consumer, grant, now, proposed=held)
            self.ledger.record({**entry, **unpriced})
        try:
            spent = _answer(src.call(request))
        except Refused as e:
            billed, refused = {"cost_usd": 0.0}, None
            code = getattr(e, "code", None)
            code = code if isinstance(code, str) else "failed"
            try:
                maybe_billed = getattr(e, "maybe_billed", False)
                refused = None if e.spent is None else _answer(e.spent)
            except Exception:  # it says that it was billed, but cannot be read
                maybe_billed = True
            if refused is not None:  # refused, but billed (a model's refusal)
                billed = self._spent_fields(src, refused, chosen, held=held, grant=grant)
            elif maybe_billed:  # may have been billed: keep the worst case
                billed = {"cost_usd": held or 0.0, "cost_unknown": True, **unpriced}
            self.ledger.record({**entry, **billed, "status": "refused", "code": code})
            if refused is not None:
                self._warn_uncounted(src, grant, refused, held=held)
            raise
        except Exception as e:  # a source's own words are never passed on, nor chained
            failure = type(e).__name__
        else:
            failure = None
        if failure is not None:
            # it may have been billed
            marks = {"cost_unknown": True, **unpriced} if src.unit == "usd" else {}
            self.ledger.record({**entry, **marks, "status": "error", "code": "failed"})
            raise Refused("failed", failure)
        counted = self._spent_fields(src, spent, chosen, held=held, grant=grant)
        self.ledger.record({**entry, **counted, "status": "done"})
        self._warn_uncounted(src, grant, spent, held=held)
        return spent

    @staticmethod
    def _warn_uncounted(src: Source, grant: Grant, spent: Spent, *, held: Optional[float]) -> None:
        """Say that a call without a cost was not counted, when only dollars limit the grant.

        Never an error, even where warnings are: the call is done, and its answer paid for.
        """
        only_dollars = _only_dollars_limit(grant)
        if spent.cost is not None or held or src.unit == "credits":
            return
        if src.unit == "none" and not only_dollars:
            return
        stops = src.unit == "usd" and only_dollars
        then = " (they count as reached until their period ends)" if stops else ""
        with contextlib.suppress(Exception):
            warnings.warn(
                f"source {src.id!r} did not say what this call cost, so the usd caps of "
                f"{grant.consumer!r} do not count it{then}: return a Spent with its cost, or, for "
                "a source that costs nothing, set unit='none' and give the grant a calls cap",
                stacklevel=3,
            )

    @staticmethod
    def _spent_fields(
        src: Source, spent: Spent, chosen: Optional[str], *, held: Optional[float], grant: Grant
    ) -> dict:
        cost = spent.cost or 0.0
        marks: dict = {"cost_unknown": True} if spent.cost is None and src.unit != "credits" else {}
        if spent.cost is None and src.unit == "usd":
            cost = held or 0.0  # keep the worst case, if there is one
            if not held:  # else it can have cost all that the caps allow
                marks.update(_at_most(max(_dollar_limits(grant), default=0.0)))
        return {
            **marks,
            "model": spent.model or chosen,
            "input_tokens": spent.input_tokens,
            "output_tokens": spent.output_tokens,
            "cost": spent.cost,
            # what usd caps count: dollars, or a plan's list-price figure
            "cost_usd": cost if src.unit in ("usd", "none") else 0.0,
        }

    def completer(
        self, consumer: str, *, model: Optional[str] = None, source: Optional[str] = None
    ) -> Callable[..., str]:
        """A ``complete(*, system, user, max_tokens=None) -> str`` that spends through this
        wallet as ``consumer``, raising :class:`Refused`. It carries ``model``,
        ``settings`` (a line for a run's record) and ``usage`` (a ``Counter`` of tokens,
        list-price dollars and calls)."""
        usage: Counter = Counter()

        def complete(*, system: Optional[str] = None, user: str, max_tokens: Optional[int] = None) -> str:
            spent = self.spend(
                consumer, user, system=system, model=model, source=source, max_tokens=max_tokens
            )
            usage["calls"] += 1
            usage["input_tokens"] += spent.input_tokens
            usage["output_tokens"] += spent.output_tokens
            usage["cost"] += spent.cost or 0.0
            complete.sources[spent.source] += 1
            return spent.text

        complete.model = model
        complete.settings = (
            f"tokwallet consumer={consumer} source={source or 'grant order'} model={model or 'default'}"
        )
        complete.usage = usage
        complete.sources = Counter()
        return complete

    # ------------------------------------------------------------------ reading
    def status(self, consumer: Optional[str] = None) -> dict:
        """JSON-ready: per grant (or the one named), its sources, purpose, origins, and
        each cap's use in its current period."""
        self._load()
        now = self.now()
        names = [consumer] if consumer else sorted(self.grants)
        out = {}
        for name in names:
            g = self.grant(name) if consumer else self.grants[name]
            out[name] = {
                "sources": list(g.sources),
                "purpose": g.purpose,
                "models": list(g.models),
                "origins": list(g.origins),
                "off": g.off,
                "why": g.why,
                "caps": [self._cap_state(name, g, c, now) for c in g.caps],
            }
        return out


__all__ = ["Wallet", "DFLT_LEDGER_DIR"]
