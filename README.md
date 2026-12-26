# tokwallet

Spend your own AI capacity (an API key, a subscription driven through its official CLI, credits, a local model) from your own scripts, jobs and web pages, chosen and capped per consumer, with a record of every call.

```python
from tokwallet import Wallet

wallet = Wallet()  # reads ~/.config/tokwallet/wallet.json
wallet.spend("notes-digest", "Summarise: ...").text  # one call, gated and recorded
complete = wallet.completer("notes-digest")  # complete(*, system, user) -> str
wallet.status("notes-digest")  # each cap: used, limit, when it resets
```

A web page that uses [`@addaix/byok`](https://github.com/addaix/byok) reaches the same wallet through byok's public wire `fuel/1`:

```bash
python -m tokwallet serve          # http://127.0.0.1:8791/fuel, for the origins your grants list
```

```ts
createByokStore({ fuel: [endpointSource({ id: 'wallet', url: 'http://127.0.0.1:8791/fuel' })] });
```

Not on PyPI yet. Install from a checkout: `pip install -e .` (with `[claude]` for the Claude plan source).

## The wallet file

You write it; the wallet reads it, re-reads it whenever it changes, and never writes it. Default `~/.config/tokwallet/wallet.json`, or `$TOKWALLET_CONFIG`.

```json
{
  "sources": {
    "plan": {"kind": "claude-plan", "label": "Claude plan, this Mac", "effort": "low"},
    "api": {"kind": "anthropic-key", "key_file": "~/.config/tokwallet/anthropic.key"}
  },
  "grants": {
    "notes-digest": {
      "sources": ["plan"],
      "models": ["haiku"],
      "purpose": "personal",
      "caps": [{"calls": 200, "per": "day"}, {"usd": 5, "per": "month"}],
      "why": "https://github.com/me/notes/issues/3"
    },
    "client-report": {
      "sources": ["api"],
      "models": ["haiku"],
      "purpose": "client",
      "caps": [{"usd": 2, "per": "day"}, {"usd": 20, "per": "month"}]
    }
  }
}
```

- **Sources** name a way to pay. `kind` picks its constructor; the other fields are that constructor's keyword arguments. Shipped: `claude-plan` (the plan this machine's `claude` is signed in to) and `anthropic-key` (an Anthropic API key, read from `key_file`). In code, any function is a source: `callable_source("search", my_fn, unit="credits")`.
- **Grants** say, per consumer: which sources (tried in order), which models (the first is the default), the `purpose` (`personal`, `work` or `client`), the caps, and for a web page its `origins`. A grant with no cap is refused when the file is read.
- **Caps** are `{"calls": n, "per": "hour|day|week|month"}` or `{"usd": x, "per": ...}`. On a plan, `usd` counts the list-price figure the plan reports: nothing is charged, it bounds how much a consumer may run.
- `"off": true` on a grant or a source stops it at the next call.

## What it enforces

- **A call is counted before it runs** (write-ahead, under a file lock), so a crash still counts and two processes cannot both take a cap's last call. A ledger you pass in yourself is not locked unless you give `lock_path`. The caps and the record are [`enlace_metering`](https://github.com/i2mint/enlace_metering)'s (`call_count_cap`, `credit_cap`, `UsageLedger`); the record is JSON files under `~/.local/share/tokwallet/ledger/`, one per call: consumer, source, model, purpose, tokens, cost, outcome. Never the prompt, never the answer.
- **Refusals carry byok's codes** (`no_source`, `rate_limit`, `no_credit`, `model`, `busy`, `failed`, `declined`) and a fixed sentence, as `Refused` (a `PermissionError`). A source's own error text is never passed on.
- **A plan source never falls back to a key.** `claude-plan` checks that `claude` is signed in to a claude.ai plan (or has a long-lived plan token), removes the API-key variables from the child, and refuses when a variable would route the call elsewhere (`ANTHROPIC_BASE_URL` and the like). Each call is one `claude -p` with no tools, no MCP servers and no session kept, one at a time and paced within a process. The plan's own limit is `rate_limit`, and nothing switches to paid usage by itself.
- **A plan serves what its provider's terms allow, by default.** `claude-plan` serves the `personal` and `work` purposes, not `client` (the [consumer terms](https://www.anthropic.com/legal/consumer-terms) served in the EEA, read 2026-12-18, say "Non-commercial use only"), and no web pages (app traffic through Claude Code is a grey area). You widen either in its source entry (`"purposes": [...]`, `"pages": true`) as your own decision. This is a reading of public terms, not legal advice.
- **A key stays within its dollar caps, at list price.** A grant that lists a source counted in dollars must have a `usd` cap, or the file is refused. `anthropic-key` prices each call's worst case before sending it (every byte of the request a token, plus the whole output cap, which thinking counts toward, at the model's list price); the wallet refuses a call that would cross a `usd` cap and holds that worst case on the record while the call runs, so parallel calls cannot cross it together; the record then gets the real cost. A model with no price is refused, and so are request fields that could bill beyond the estimate (tools, a service tier, a cache setting). No retries: one call is at most one billed request, and an error after the request left keeps the worst case on the record. The prices are Anthropic's list prices as read on the date in `ANTHROPIC_PRICES`; if they rise, the caps count too little. Set a spend limit on the key's workspace in Anthropic's Console as the hard backstop: the wallet's caps are per consumer, and their sum is the key's exposure.
- **An answered dollar call that does not say what it cost stops the grant**, when it had no estimate either (or one of 0) and the grant has only `usd` caps: its answer is returned, with a warning, and those caps count as reached until their period ends, since nothing can tell what is left of them. So does a refusal that says it was billed, but not how much. Return a `Spent` with its cost, or add a `calls` cap, which lets such calls go on. While such a call runs, and when it fails (it may have been billed), it counts as a third of the grant's smallest `usd` cap: at most three run side by side (a fourth is refused with `no_credit`, not queued), and three failures stop the grant, its other sources included, until that cap's period ends; they count in the grant's larger `usd` caps too. So does a call whose process died. A `calls` cap lifts that too.
- **The key** comes only from its file (mode 600, owned by you, one line, no symbolic link; never the environment), goes only to `base_url` (default Anthropic's API, HTTPS only) as a header, and is never in an error, an exception chain or the record.
- **A key may serve a client's work.** API keys are governed by Anthropic's [Commercial Terms](https://www.anthropic.com/legal/commercial-terms) (read 2026-12-18), which "govern Customer's use of Anthropic API keys" and permit using them "to power products and services Customer makes available to its own customers and end users" (A.1; reselling the service needs Anthropic's approval, D.4), so `anthropic-key` serves all three purposes by default. Sending a client's data through it stays your decision under the client's agreement and Anthropic's data processing terms, and the record's `purpose: client` entries are what to recharge from; a separate Console workspace for client work keeps the money apart. This is a reading of public terms, not legal advice.
- **A plan source is not a key**, but a grant that lists both (`["plan", "api"]`) moves to the key when the plan cannot be used (signed out, a routing variable set, `claude` missing or not answering, the `claude` extra missing or too old). List only the plan to stay on it.
- **The page surface** answers only the origins a grant lists, only on `127.0.0.1`, checks the `Host` header (DNS rebinding), requires a JSON body, and has no tools, no history, no pictures and no OpenAI-compatible route.

## Replacing an ad hoc `claude -p` backend

A consumer that has its own `claude -p` wrapper, ceiling and log keeps its prompt and its parsing, and swaps the call:

```python
complete = Wallet().completer("my-consumer", model="haiku")
text = complete(system=system_prompt, user=user_text)  # or Refused, with a code
```

`complete.usage` counts calls, tokens and list-price dollars for the consumer's own run record; the wallet's ledger keeps its own.

## Design

Seams, defaults and what is deliberately not a seam: [docs/seams.md](docs/seams.md).

## License

Apache-2.0
