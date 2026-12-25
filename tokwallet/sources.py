"""Sources: the ways a wallet can pay for a call.

A :class:`Source` is a named way to pay (a subscription driven through its CLI, an API key,
credits, a local model, any API at all) with three plain parts: ``call`` (a
:class:`Request` in, a :class:`Spent` out), an optional ``check`` (raises :class:`Refused`
when the source cannot be used right now, before anything is sent), and what it says about
itself (``kind``, ``unit``, ``label``, the ``models`` it may be asked for).

Three constructors ship:

- :func:`claude_plan`: the Claude plan this machine's ``claude`` is signed in to, one
  ``claude -p`` per call through :func:`aix.claude_cli.claude_cli_complete` (the ``claude``
  extra). It refuses a login that would bill an API key, and refuses when a variable would
  route the call elsewhere, so a plan source can never fall back to spending money.
- :func:`anthropic_key`: an Anthropic API key, read from a file only the owner can
  read, over plain HTTPS with the standard library. It counts in dollars, and gives the
  wallet each call's worst case before it is sent, so a dollar cap is never crossed.
- :func:`callable_source`: any function, for an API the wallet has no constructor for, a
  local model, or a stand-in in tests.

Errors a consumer sees are :class:`Refused` with one of byok's codes (``no_source``,
``rate_limit``, ``no_credit``, ``model``, ``busy``, ``failed``, ``declined``) and a fixed sentence: a
source's own error text is never passed on.
"""

from __future__ import annotations

import json
import math
import os
import re
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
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
    "no_credit": "The spending cap for this consumer, or the account's credit, is reached.",
    "model": "That model is not allowed for this consumer or source.",
    "busy": "The source did not answer in time.",
    "failed": "The source could not answer.",
    "declined": "The model declined to answer this request.",
}


class Refused(PermissionError):
    """A call the wallet did not make, or that its source did not complete.

    ``code`` is one of byok's codes (:data:`SENTENCES`); ``detail`` is for the owner's logs
    and never holds a source's own words. A source that was billed for a call it then
    refuses (a model's refusal) passes what it spent as ``spent``; one that cannot know
    whether it was billed (a timeout after the request left) says ``maybe_billed``, and the
    wallet keeps the call's worst case on the record.
    """

    def __init__(
        self, code: str, detail: str = "", *, spent: "Optional[Spent]" = None, maybe_billed: bool = False
    ):
        super().__init__(SENTENCES.get(code, SENTENCES["failed"]))
        self.code = code if code in SENTENCES else "failed"
        self.detail = detail
        self.spent = spent
        self.maybe_billed = maybe_billed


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
    down so the wallet enforces them. ``estimate`` gives a call's worst-case cost in
    ``unit`` before it is sent (raising :class:`Refused` when it cannot be priced): the
    wallet holds that much against the consumer's dollar caps while the call runs.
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
    estimate: Optional[Callable[[Request], float]] = None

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
_LIMIT_WORDS = re.compile(r"usage limit|rate limit|limit reached|resets at|overloaded", re.IGNORECASE)
_LOGIN_WORDS = re.compile(r"log ?in|/login|authenticat|not signed", re.IGNORECASE)
_LOGIN_GONE = "the plan's login is gone"
#: One call at a time per ``claude`` command, whatever the number of sources made from it.
_PLAN_LOCKS: "defaultdict[str, threading.Lock]" = defaultdict(threading.Lock)
CLAUDE_MODELS = ("haiku", "sonnet", "opus")


def claude_login(
    *,
    claude: str = "claude",
    run: Optional[Callable[..., Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict:
    """The login ``claude`` would use with no API key: ``{"method", "plan"}``.

    The check is :func:`aix.claude_cli.claude_cli_login` (the ``claude`` extra). Raises
    :class:`Refused` (``no_source``) unless it finds a login that bills the plan, so also
    when ``claude`` is not installed or does not answer, when the extra is missing, and
    when a variable would route calls elsewhere. Never returns or keeps the login itself.
    """
    base = dict(os.environ if env is None else env)
    routed = [v for v in ROUTE_VARS if base.get(v)]
    if routed:
        raise Refused("no_source", f"refusing the plan: {', '.join(routed)} is set")
    try:
        from aix.claude_cli import claude_cli_login
    except ImportError:
        raise Refused(
            "no_source", "the plan needs a recent aix: pip install -U 'tokwallet[claude]'"
        ) from None
    try:
        return claude_cli_login(claude=claude, runner=run, env=base)
    except (RuntimeError, OSError) as e:  # not signed in to a plan, or claude cannot be run
        raise Refused("no_source", str(e)) from None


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
    within this process and at least ``pace_s`` after this source's last one; a call that
    waits its turn longer than ``timeout_s`` is ``busy``. Before the first call, and again
    every ``check_ttl_s``, the login is checked (:func:`claude_login`). A reply that says
    the plan's limit is reached is ``rate_limit``; a timeout is ``busy``; a lost login is
    ``no_source``, for this call and the next ``check_ttl_s``; a ``claude`` that cannot be
    run is ``no_source``; anything else ``failed``. ``claude`` is the command or path of
    the CLI, for the login check and the calls alike; ``run`` is the ``subprocess.run`` seam.

    Defaults follow the provider's terms as read on 2026-12-18 (not legal advice): a plan
    drives one person's own scripts and jobs (``purposes`` personal and work), not work
    billed to a client (the consumer terms served in the EEA,
    https://www.anthropic.com/legal/consumer-terms, say "Non-commercial use
    only"), and not a web page (``pages``: app traffic through Claude Code is grey). The
    owner widens either in the wallet file, as an explicit acceptance.
    """
    checked = [float("-inf")]
    lost = [float("-inf")]  # when a call said that the login is gone
    last = [float("-inf")]
    one_at_a_time = _PLAN_LOCKS[claude]

    def check() -> None:
        if clock() - lost[0] < check_ttl_s:  # the login check may still see a dead login
            raise Refused("no_source", _LOGIN_GONE)
        if clock() - checked[0] < check_ttl_s:
            return
        claude_login(claude=claude, run=run)
        checked[0] = clock()

    def call(request: Request) -> Spent:
        # a page server calls from several threads
        if not one_at_a_time.acquire(timeout=timeout_s):
            raise Refused("busy", f"other calls kept the plan busy for {timeout_s:g} s")
        try:
            return paced_call(request)
        finally:
            one_at_a_time.release()

    ran = [False]  # whether the call under way got as far as a ``claude`` that ran

    def start(argv: Sequence[str], **kwargs: Any) -> Any:
        """``run``, telling a ``claude`` that did not start from one that did."""
        try:
            done = (run or subprocess.run)(argv, **kwargs)
            ran[0] = True
            return done
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            checked[0] = float("-inf")  # it could at the last check: look again
            raise Refused("no_source", "claude cannot be run") from None
        except OSError as e:  # the prompt is too long for a command line, no memory...
            raise Refused("failed", f"claude did not start: {type(e).__name__}") from None
        except UnicodeDecodeError:  # it answered, with something that is not text
            raise Refused("failed", "claude -p wrote no text", maybe_billed=True) from None

    def paced_call(request: Request) -> Spent:
        from aix.claude_cli import claude_cli_complete

        check()
        wait = pace_s - (clock() - last[0])
        if wait > 0:
            sleep(wait)
        model = (request.model or models[0] if models else request.model) or "haiku"
        model = model.split("/", 1)[1] if model.startswith("claude-cli/") else model
        messages = [{"role": "system", "content": request.system}] if request.system else []
        messages.append({"role": "user", "content": request.prompt})
        extra = ("--effort", effort) if effort else ()
        ran[0] = False
        try:
            done = claude_cli_complete(
                messages,
                model=f"claude-cli/{model}",
                timeout=timeout_s,
                extra_args=extra,
                claude=claude,
                runner=start,
            )
            usage, cost = done.usage, done.raw.get("total_cost_usd")
            if not isinstance(done.raw.get("result"), str):
                raise ValueError("the reply holds no answer")
            if cost is not None and not (math.isfinite(cost := float(cost)) and cost >= 0):
                raise ValueError("the cost is not an amount")
            spent = Spent(
                text=done.text if hasattr(done, "text") else done.texts[0],
                source=id,
                model=model,
                input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
                cost=cost,
                unit="none",
            )
        except Refused:
            raise
        except subprocess.TimeoutExpired:
            detail = f"claude -p took longer than {timeout_s:g} s"
            raise Refused("busy", detail, maybe_billed=True) from None
        except (OSError, ValueError, TypeError, AttributeError, ArithmeticError) as e:
            # in the call's folder, a prompt it cannot take, or a reply of another shape
            detail = f"around claude -p: {type(e).__name__}"
            raise Refused("failed", detail, maybe_billed=ran[0]) from None
        except RuntimeError as e:
            said = str(e)
            if _LIMIT_WORDS.search(said):
                raise Refused("rate_limit", "the plan's limit is reached") from None
            if _LOGIN_WORDS.search(said):
                checked[0], lost[0] = float("-inf"), clock()
                raise Refused("no_source", _LOGIN_GONE) from None
            detail = "claude -p did not complete"
            raise Refused("failed", detail, maybe_billed=ran[0]) from None
        finally:
            last[0] = clock()
        return spent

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


# --------------------------------------------------------------------------- an Anthropic key

#: Anthropic's list prices, USD per million tokens, as published at
#: https://platform.claude.com/docs/en/about-claude/pricing (read 2026-12-18). ``over``: the
#: higher price a request pays when its prompt is longer than ``input_tokens``. The owner
#: overrides or extends the table with the source's ``prices`` in the wallet file.
ANTHROPIC_PRICES: dict[str, dict] = {
    "claude-opus-5-5": {"input": 4.0, "output": 20.0},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0},
    "claude-haiku-5-5": {
        "input": 0.10,
        "output": 0.50,
        "over": {"input_tokens": 100_000, "input": 0.50, "output": 2.50},
    },
}
#: Short names, the same a :func:`claude_plan` source takes, so a consumer's code does not
#: change when its grant moves from the plan to a key.
ANTHROPIC_ALIASES = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
ANTHROPIC_API = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
#: The request fields ``params`` may add. None of them bills beyond the prompt and
#: ``max_tokens`` (thinking counts toward ``max_tokens``); tools, server tools, a service
#: tier or a cache setting could, so they are refused rather than left out of the estimate.
ANTHROPIC_PARAMS = frozenset(
    {"output_config", "thinking", "temperature", "top_p", "top_k", "stop_sequences", "metadata"}
)
#: Cache tokens are counted at twice the input price (the dearest cache write): the source
#: never asks for caching, so any it sees are priced from above, never from below.
_CACHE_FACTOR = 2.0


def token_cost(price: Mapping, *, input_tokens: int, output_tokens: int, cache_tokens: int = 0) -> float:
    """The dollars a request costs at ``price`` (an entry of :data:`ANTHROPIC_PRICES`).

    >>> round(token_cost(ANTHROPIC_PRICES["claude-haiku-5-5"], input_tokens=1000, output_tokens=200), 6)
    0.0002
    """
    prompt = input_tokens + cache_tokens
    over = price.get("over")
    tier = over if over and prompt > over["input_tokens"] else price
    per_in, per_out = float(tier["input"]), float(tier["output"])
    return (input_tokens * per_in + cache_tokens * per_in * _CACHE_FACTOR + output_tokens * per_out) / 1e6


def _plain_key(text: str) -> bool:
    return bool(text) and text.isascii() and text.isprintable() and not any(c.isspace() for c in text)


def key_file_reader(path: Union[str, os.PathLike]) -> Callable[[], str]:
    """A function that reads an API key from ``path``, refusing (``no_source``) a file that
    is missing, a symbolic link, not owned by this user, readable by anyone else (``chmod
    600``), or not one key on one line of printable ASCII. The key is read at each call, so
    replacing the file rotates it; it never appears in an error."""
    key_path = Path(os.path.expanduser(str(path)))

    def read() -> str:
        try:
            fd = os.open(key_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            raise Refused(
                "no_source", f"no readable key file at {key_path} (a symbolic link is refused)"
            ) from None
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise Refused("no_source", f"the key file {key_path} is not a plain file")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise Refused("no_source", f"the key file {key_path} belongs to another user")
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise Refused("no_source", f"the key file {key_path} is readable by others: chmod 600 it")
            key = f.read().decode("utf-8", errors="replace").strip()
        if not _plain_key(key):
            key = ""  # nothing of it stays in this frame
            raise Refused("no_source", f"the key file {key_path} does not hold one key on one line")
        return key

    return read


class NotSent(ConnectionError):
    """The request never left this machine (no connection was made): nothing was billed."""


def https_post(url: str, *, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """POST ``body`` to ``url``: ``(status, response body)``, for any status.

    Raises :class:`NotSent` when no connection could be made; any other error (a timeout,
    a connection dropped while waiting, a broken answer) means the request may have been
    received, and billed."""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise TimeoutError("timed out") from None
        raise NotSent(type(e.reason).__name__) from None


#: An Anthropic error, by HTTP status, as one of byok's codes. 400 is ``no_credit`` when
#: the error says the account's credit is out, else ``failed``.
_ANTHROPIC_STATUS = {
    401: "no_source",
    403: "no_source",
    404: "model",
    413: "failed",
    429: "rate_limit",
    500: "failed",
    503: "busy",
    529: "busy",
}
_CREDIT_WORDS = re.compile(r"credit balance|billing|purchase credits|spend limit", re.IGNORECASE)
#: The error types Anthropic documents; any other is written down as ``unknown``.
_ANTHROPIC_ERRORS = frozenset(
    {
        "invalid_request_error",
        "authentication_error",
        "permission_error",
        "not_found_error",
        "request_too_large",
        "rate_limit_error",
        "api_error",
        "overloaded_error",
        "billing_error",
        "timeout_error",
    }
)


def _anthropic_refusal(status: int, raw: bytes) -> tuple[str, str]:
    """``(code, detail)`` for an error answer; the detail holds no words of the answer."""
    try:
        err = json.loads(raw or b"{}").get("error")
    except (ValueError, AttributeError):
        err = None
    err = err if isinstance(err, dict) else {}
    kind, said = str(err.get("type", "")), str(err.get("message", ""))
    if kind == "billing_error" or (status == 400 and _CREDIT_WORDS.search(said)):
        code = "no_credit"
    else:
        code = _ANTHROPIC_STATUS.get(status, "busy" if status >= 500 else "failed")
    return code, f"Anthropic answered {int(status)} {kind if kind in _ANTHROPIC_ERRORS else 'unknown'}"


def anthropic_key(
    id: str = "anthropic-key",
    *,
    key_file: Optional[Union[str, os.PathLike]] = None,
    label: str = "Anthropic API key",
    models: Sequence[str] = (*ANTHROPIC_ALIASES, *ANTHROPIC_PRICES),
    prices: Optional[Mapping[str, Mapping]] = None,
    aliases: Optional[Mapping[str, str]] = None,
    purposes: Sequence[str] = PURPOSES,
    pages: bool = True,
    max_tokens: int = 4096,
    params: Optional[Mapping[str, Any]] = None,
    timeout_s: float = 600.0,
    base_url: str = ANTHROPIC_API,
    secret: Optional[Callable[[], str]] = None,
    post: Callable[..., tuple[int, bytes]] = https_post,
) -> Source:
    """An Anthropic API key, as a source counted in dollars.

    The key comes from ``key_file`` (:func:`key_file_reader`), never from the environment,
    and is sent only as the ``x-api-key`` header to ``base_url`` (default Anthropic's API;
    HTTPS only): it is never in an error, the record or the source's repr. One call is one
    Messages request (``post`` is the HTTP seam, default :func:`https_post`), never
    retried, so one counted call is at most one billed request.

    ``models``: the names a grant may ask for (the first is the default, Haiku); a short
    name is looked up in ``aliases`` (default :data:`ANTHROPIC_ALIASES`), and the model must
    have a price in ``prices`` (default :data:`ANTHROPIC_PRICES`, which the given table
    extends) or the call is refused with ``model``: a call the wallet cannot price is a call
    it cannot cap. ``max_tokens`` is the output cap when a request gives none (thinking
    counts toward it). ``params`` are added to each request body (``{"output_config":
    {"effort": "low"}}``, say), only among :data:`ANTHROPIC_PARAMS`.

    Before a call, :attr:`Source.estimate` gives its worst case: every byte of the request
    body a token, plus ``max_tokens`` of output, at the model's price. A call whose answer
    may have been billed but cannot be read keeps that worst case on the record.

    Defaults follow a reading of the provider's terms on 2026-12-18, not legal advice: API
    keys are governed by Anthropic's Commercial Terms
    (https://www.anthropic.com/legal/commercial-terms, A.1: "to power products and services
    Customer makes available to its own customers"), so a key may serve work billed to a
    client (``purposes`` all three) and a page the owner grants (``pages``). Sending a
    client's data through a key remains the owner's decision under the client's agreement
    and Anthropic's data processing terms.
    """
    if not base_url.startswith("https://"):
        raise ValueError(f"source {id!r}: base_url must be https, not {base_url!r}")
    unpriced = sorted(set(params or {}) - ANTHROPIC_PARAMS)
    if unpriced:
        raise ValueError(
            f"source {id!r}: params {unpriced} could bill beyond the estimate; allowed: {sorted(ANTHROPIC_PARAMS)}"
        )
    if secret is None:
        if key_file is None:
            raise ValueError(f"source {id!r}: name the key's file (key_file), readable only by its owner")
        secret = key_file_reader(key_file)
    table = {**ANTHROPIC_PRICES, **(prices or {})}
    names = dict(ANTHROPIC_ALIASES if aliases is None else aliases)
    extra = dict(params or {})
    url = base_url.rstrip("/") + "/v1/messages"

    def resolve(request: Request) -> tuple[str, Mapping, dict]:
        model = request.model or (models[0] if models else "haiku")
        model = names.get(model, model)
        if model not in table:
            raise Refused("model", f"no price for {model!r}: add it to the source's prices")
        body = {**extra, "model": model, "max_tokens": request.max_tokens or max_tokens}
        if request.system:
            body["system"] = request.system
        body["messages"] = [{"role": "user", "content": request.prompt}]
        return model, table[model], body

    def estimate(request: Request) -> float:
        _, price, body = resolve(request)
        size = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        return token_cost(price, input_tokens=size, output_tokens=body["max_tokens"])

    def check() -> None:
        secret()

    def exchange(body: dict) -> tuple:
        """Send one request: ``("ok", answer)`` or ``("refused", code, detail, maybe_billed)``.

        The key and the raw answer live only in this frame, which has returned before any
        error is raised, so no traceback or exception chain carries them."""
        try:
            headers = {
                "x-api-key": secret(),
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            }
        except Refused as e:
            return ("refused", e.code, e.detail, False)
        try:
            status, raw = post(url, headers=headers, body=json.dumps(body).encode(), timeout=timeout_s)
        except NotSent as e:
            return ("refused", "busy", f"could not reach the API ({e})", False)
        except TimeoutError:
            return ("refused", "busy", f"no answer within {timeout_s:g} s", True)
        except Exception as e:  # sent, perhaps billed; an error's text may quote a header
            return ("refused", "busy" if isinstance(e, OSError) else "failed", type(e).__name__, True)
        finally:
            headers = None
        if status != 200:
            return ("refused", *_anthropic_refusal(status, raw), False)
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        usage = answer.get("usage") if isinstance(answer, dict) else None

        def count(v) -> bool:
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0

        if not isinstance(usage, dict) or not all(
            count(usage.get(k)) for k in ("input_tokens", "output_tokens")
        ):
            return ("refused", "failed", "the answer did not say what it used", True)
        return ("ok", answer)

    def call(request: Request) -> Spent:
        model, price, body = resolve(request)
        result = exchange(body)
        if result[0] == "refused":
            _, code, detail, maybe = result
            raise Refused(code, detail, maybe_billed=maybe)
        out = result[1]
        usage = out["usage"]
        tokens_in, tokens_out = int(usage["input_tokens"] or 0), int(usage["output_tokens"] or 0)
        cache = int(usage.get("cache_creation_input_tokens") or 0) + int(
            usage.get("cache_read_input_tokens") or 0
        )
        spent = Spent(
            text="".join(b.get("text", "") for b in out.get("content") or () if b.get("type") == "text"),
            source=id,
            model=out.get("model") or model,
            input_tokens=tokens_in + cache,
            output_tokens=tokens_out,
            cost=token_cost(price, input_tokens=tokens_in, output_tokens=tokens_out, cache_tokens=cache),
            unit="usd",
        )
        if out.get("stop_reason") == "refusal":
            raise Refused("declined", "the model refused", spent=spent)
        return spent

    return Source(
        id=id,
        call=call,
        kind="key",
        unit="usd",
        label=label,
        models=tuple(models),
        check=check,
        purposes=tuple(purposes),
        pages=pages,
        estimate=estimate,
    )


#: The source constructors a wallet file may name, by ``kind`` field. A host adds its own
#: by passing ``kinds=`` to :func:`tokwallet.grants.sources_from`.
SOURCE_KINDS: dict[str, Callable[..., Source]] = {"claude-plan": claude_plan, "anthropic-key": anthropic_key}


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
    "anthropic_key",
    "ANTHROPIC_PRICES",
    "ANTHROPIC_PARAMS",
    "NotSent",
    "ANTHROPIC_ALIASES",
    "token_cost",
    "key_file_reader",
    "https_post",
]
