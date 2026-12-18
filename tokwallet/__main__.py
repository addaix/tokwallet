"""The wallet's command line: ``python -m tokwallet status | ask | serve``."""

from __future__ import annotations

import json
from typing import Optional


def status(consumer: Optional[str] = None, *, config: Optional[str] = None) -> str:
    """Each grant (or one consumer's): its sources, purpose, and each cap's use this period."""
    from tokwallet import Wallet

    return json.dumps(Wallet(config).status(consumer), indent=2)


def ask(
    consumer: str,
    prompt: str,
    *,
    model: Optional[str] = None,
    source: Optional[str] = None,
    system: Optional[str] = None,
    config: Optional[str] = None,
) -> str:
    """One call as ``consumer``: the answer, or the refusal's code and sentence."""
    from tokwallet import Refused, Wallet

    try:
        return Wallet(config).spend(consumer, prompt, model=model, source=source, system=system).text
    except Refused as e:
        return f"refused ({e.code}): {e}"


def serve(*, port: int = 8791, config: Optional[str] = None) -> None:
    """Serve byok's fuel/1 on 127.0.0.1:<port>/fuel for the pages the grants list."""
    from tokwallet import Wallet
    from tokwallet.fuel import serve as _serve

    _serve(Wallet(config), port=port)


_dispatch_funcs = [status, ask, serve]


def main() -> int:
    import cw

    return cw.dispatch(_dispatch_funcs)


if __name__ == "__main__":
    raise SystemExit(main())
