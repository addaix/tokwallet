"""Sources: the ways a wallet can pay for a call.

A :class:`Source` is a named way to pay (a subscription driven through its CLI, an API key,
credits, a local model, any API at all) with three plain parts: ``call`` (a
:class:`Request` in, a :class:`Spent` out), an optional ``check`` (raises :class:`Refused`
when the source cannot be used right now, before anything is sent), and what it says about
itself (``kind``, ``unit``, ``label``, the ``models`` it may be asked for).

Two constructors ship:

- :func:`claude_plan`: the Claude plan this machine's ``claude`` is signed in to, one
  ``claude -p`` per call through :func:`aix.claude_cli.claude_cli_complete` (the ``claude``
  extra). It refuses a login that would bill an API key, and refuses when a variable would
  route the call elsewhere, so a plan source can never fall back to spending money.
- :func:`callable_source`: any function, for an API the wallet has no constructor for, a
  local model, or a stand-in in tests.

Errors a consumer sees are :class:`Refused` with one of byok's codes (``no_source``,
``rate_limit``, ``no_credit``, ``model``, ``busy``, ``failed``) and a fixed sentence: a
source's own error text is never passed on.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence, Union

#: What a run is counted in, as byok's ``FuelUnit``: dollars charged, credits, or ``"none"``
#: (paid for by something other than a per-call charge, such as a flat subscription).
UNITS = ("usd", "credits", "none")

#: What kind of capacity a source spends.
KINDS = ("plan", "key", "credits", "local", "other")

#: What a consumer's calls are for, as its grant says: the owner's own matters, the owner's
#: own work, or work billed to someone else. A source serves only the purposes it lists.
PURPOSES = ("personal", "work", "client")

#: byok's error codes that a wallet can produce, each with its one fixed sentence.
SENTENCES = {
    "no_source": "This consumer may not use that source, or the source cannot be used here.",
    "rate_limit": "A cap or the plan's own limit is reached; it resets later.",
    "no_credit": "The spending cap for this consumer is reached.",
    "model": "That model is not allowed for this consumer or source.",
    "busy": "The source did not answer in time.",
    "failed": "The source could not answer.",
}


class Refused(PermissionError):
    """A call the wallet did not make, or that its source did not complete.

    ``code`` is one of byok's codes (:data:`SENTENCES`); ``detail`` is for the owner's logs
    and never holds a source's own words.
    """

    def __init__(self, code: str, detail: str = ""):
        super().__init__(SENTENCES.get(code, SENTENCES["failed"]))
        self.code = code if code in SENTENCES else "failed"
        self.detail = detail


@dataclass(frozen=True)
class Request:
    """One call: the prompt, and optionally a system prompt, a model and an output cap."""

    prompt: str
    system: Optional[str] = None
    model: Optional[str] = None
    max_tokens: Optional[int] = None


@dataclass(frozen=True)
class Spent:
    """What a call returned and what it spent.

    ``cost`` is in ``unit``; for a plan (``unit="none"``) it is the list-price figure the
    source reports, for information. ``allowance`` is the plan's usage windows when the
    source knows them (byok's ``FuelAllowance`` shape).
    """

    text: str
    source: str = ""
    model: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Optional[float] = None
    unit: str = "usd"
    allowance: Optional[Mapping[str, Any]] = None


SourceCall = Callable[[Request], Spent]


@dataclass(frozen=True)
class Source:
    """A named way to pay for calls.

    ``models`` lists the model names this source may be asked for (the first is its
    default); empty means it takes any name, or none. ``purposes`` are the grant purposes
    it may serve (:data:`PURPOSES`), and ``pages`` whether it may answer a web page (a grant
    with ``origins``) at all: both are the owner's reading of the provider's terms, written
    down so the wallet enforces them.
    """

    id: str
    call: SourceCall
    kind: str = "other"
    unit: str = "usd"
    label: str = ""
    models: tuple[str, ...] = ()
    check: Optional[Callable[[], None]] = None
    purposes: tuple[str, ...] = ("personal", "work", "client")
    pages: bool = True

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"source {self.id!r}: kind must be one of {KINDS}, not {self.kind!r}")
        if self.unit not in UNITS:
            raise ValueError(f"source {self.id!r}: unit must be one of {UNITS}, not {self.unit!r}")
        bad = [p for p in self.purposes if p not in PURPOSES]
        if bad:
            raise ValueError(f"source {self.id!r}: purposes must be among {PURPOSES}, not {bad}")

    @property
    def default_model(self) -> Optional[str]:
        return self.models[0] if self.models else None


def callable_source(
    id: str,
    fn: Callable[[Request], Union[str, Spent]],
    *,
    kind: str = "other",
    unit: str = "usd",
    label: str = "",
    models: Sequence[str] = (),
    check: Optional[Callable[[], None]] = None,
    purposes: Sequence[str] = PURPOSES,
    pages: bool = True,
) -> Source:
    """A source over any function ``fn(request) -> str | Spent``.

    >>> echo = callable_source("echo", lambda r: r.prompt.upper(), unit="none")
    >>> echo.call(Request("hi")).text
    'HI'
    """

    def call(request: Request) -> Spent:
        out = fn(request)
        if isinstance(out, Spent):
            return out
        return Spent(text=str(out), source=id, model=request.model, unit=unit)

    return Source(
        id=id,
        call=call,
        kind=kind,
        unit=unit,
        label=label or id,
        models=tuple(models),
        check=check,
        purposes=tuple(purposes),
        pages=pages,
    )


# --------------------------------------------------------------------------- the Claude plan

#: Variables that would make ``claude`` bill an API key or send the call elsewhere. The key
#: variables are removed from the child (by aix); a routing variable refuses the source.
ROUTE_VARS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_VERTEX_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)
_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_LIMIT_WORDS = re.compile(r"usage limit|rate limit|limit reached|resets at|overloaded", re.IGNORECASE)
_LOGIN_WORDS = re.compile(r"log ?in|/login|authenticat|not signed", re.IGNORECASE)
CLAUDE_MODELS = ("haiku", "sonnet", "opus")


def claude_login(
    *,
    claude: str = "claude",
    run: Optional[Callable[..., Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict:
    """The login ``claude`` would use with no API key: ``{"method", "plan"}``.

    Raises :class:`Refused` (``no_source``) unless it is a claude.ai login, or when a
    variable would route calls elsewhere. Never returns or keeps the login itself.
    """
    base = dict(os.environ if env is None else env)
    routed = [v for v in ROUTE_VARS if base.get(v)]
    if routed:
        raise Refused("no_source", f"refusing the plan: {', '.join(routed)} is set")
    child = {k: v for k, v in base.items() if k not in _KEY_VARS}
    proc = (run or subprocess.run)(
        [claude, "auth", "status", "--json"], capture_output=True, text=True, env=child, timeout=60
    )
    try:
        status = json.loads(proc.stdout or "{}")
    except ValueError:
        status = {}
    if not status.get("loggedIn") or status.get("authMethod") != "claude.ai":
        raise Refused(
            "no_source", f"claude is not signed in to a claude.ai plan (method: {status.get('authMethod')!r})"
        )
    return {"method": "claude.ai", "plan": status.get("subscriptionType")}


def claude_plan(
    id: str = "claude-plan",
    *,
    label: str = "Claude plan on this machine",
    models: Sequence[str] = CLAUDE_MODELS,
    purposes: Sequence[str] = ("personal", "work"),
    pages: bool = False,
    effort: Optional[str] = None,
    pace_s: float = 1.0,
    timeout_s: float = 600.0,
    check_ttl_s: float = 300.0,
    claude: str = "claude",
    run: Optional[Callable[..., Any]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Source:
    """The Claude plan this machine's ``claude`` is signed in to, as a source.

    Each call is one ``claude -p`` with no tools, no MCP servers and no session kept,
    in a fresh private folder (:func:`aix.claude_cli.claude_cli_complete`), one at a time
    and at least ``pace_s`` apart within this process. Before the first call, and again
    every ``check_ttl_s``, the login is checked (:func:`claude_login`). A reply that says
    the plan's limit is reached is ``rate_limit``; a timeout is ``busy``; a lost login is
    ``no_source``; anything else ``failed``. ``run`` is the ``subprocess.run`` seam.

    Defaults follow the provider's terms as read on 2026-12-18 (not legal advice): a plan
    drives one person's own scripts and jobs (``purposes`` personal and work), not work
    billed to a client (the consumer terms served in the EEA,
    https://www.anthropic.com/legal/consumer-terms, say "Non-commercial use
    only"), and not a web page (``pages``: app traffic through Claude Code is grey). The
    owner widens either in the wallet file, as an explicit acceptance.
    """
    checked = [float("-inf")]
    last = [float("-inf")]

    def check() -> None:
        if clock() - checked[0] < check_ttl_s:
            return
        claude_login(claude=claude, run=run)
        checked[0] = clock()

    def call(request: Request) -> Spent:
        from aix.claude_cli import claude_cli_complete, claude_cli_cost

        check()
        wait = pace_s - (clock() - last[0])
        if wait > 0:
            sleep(wait)
        model = (request.model or models[0] if models else request.model) or "haiku"
        model = model.split("/", 1)[1] if model.startswith("claude-cli/") else model
        messages = [{"role": "system", "content": request.system}] if request.system else []
        messages.append({"role": "user", "content": request.prompt})
        extra = ("--effort", effort) if effort else ()
        try:
            done = claude_cli_complete(
                messages, model=f"claude-cli/{model}", timeout=timeout_s, extra_args=extra, runner=run
            )
        except subprocess.TimeoutExpired:
            raise Refused("busy", f"claude -p took longer than {timeout_s:g} s") from None
        except RuntimeError as e:
            said = str(e)
            if _LIMIT_WORDS.search(said):
                raise Refused("rate_limit", "the plan's limit is reached") from None
            if _LOGIN_WORDS.search(said):
                checked[0] = float("-inf")
                raise Refused("no_source", "the plan's login is gone") from None
            raise Refused("failed", "claude -p did not complete") from None
        finally:
            last[0] = clock()
        usage = done.usage
        return Spent(
            text=done.text if hasattr(done, "text") else done.texts[0],
            source=id,
            model=model,
            input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            cost=claude_cli_cost(done),
            unit="none",
        )

    return Source(
        id=id,
        call=call,
        kind="plan",
        unit="none",
        label=label,
        models=tuple(models),
        check=check,
        purposes=tuple(purposes),
        pages=pages,
    )


#: The source constructors a wallet file may name, by ``kind`` field. A host adds its own
#: by passing ``kinds=`` to :func:`tokwallet.grants.sources_from`.
SOURCE_KINDS: dict[str, Callable[..., Source]] = {"claude-plan": claude_plan}


__all__ = [
    "UNITS",
    "KINDS",
    "PURPOSES",
    "SENTENCES",
    "Refused",
    "Request",
    "Spent",
    "Source",
    "SourceCall",
    "callable_source",
    "claude_login",
    "claude_plan",
    "ROUTE_VARS",
    "CLAUDE_MODELS",
    "SOURCE_KINDS",
]
