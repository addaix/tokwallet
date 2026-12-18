"""tokwallet: spend your own AI (and other API) capacity, per consumer, capped and recorded.

One wallet file, written by the owner, names the **sources** (a subscription driven
through its official CLI, an API key, credits, a local model, any API) and, per
**consumer** (a script, a job, a web page), a **grant**: which sources in which order,
which models, for what purpose, under which caps. Every call is gated before it runs and
recorded after (never the prompt or the answer)::

    from tokwallet import Wallet

    wallet = Wallet()                                   # ~/.config/tokwallet/wallet.json
    text = wallet.spend("notes-digest", "Summarise: ...").text
    complete = wallet.completer("notes-digest")         # complete(*, system, user) -> str
    wallet.status("notes-digest")                       # each cap, used and limit

A web page reaches the same wallet through byok's ``fuel/1`` wire
(:mod:`tokwallet.fuel`, ``python -m tokwallet serve``).

Parts: :mod:`tokwallet.sources` (ways to pay), :mod:`tokwallet.grants` (the owner's file),
:mod:`tokwallet.wallet` (the gate and the record, over ``enlace_metering``),
:mod:`tokwallet.fuel` (the page surface).
"""

from tokwallet.grants import Cap, Grant, load_config
from tokwallet.sources import (
    ANTHROPIC_PRICES,
    PURPOSES,
    SOURCE_KINDS,
    Refused,
    Request,
    Source,
    Spent,
    anthropic_key,
    callable_source,
    claude_login,
    claude_plan,
    token_cost,
)
from tokwallet.wallet import Wallet

__all__ = [
    "Wallet",
    "Source",
    "Spent",
    "Request",
    "Refused",
    "Cap",
    "Grant",
    "PURPOSES",
    "SOURCE_KINDS",
    "callable_source",
    "claude_plan",
    "claude_login",
    "anthropic_key",
    "ANTHROPIC_PRICES",
    "token_cost",
    "load_config",
]
