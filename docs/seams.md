# Seams and surfaces

The boundaries v0.0.1 commits to. Later work adds at one of these.

## The four parts

| Part | What it is | Where it lives |
|---|---|---|
| Source | a named way to pay: `call(Request) -> Spent`, an optional `check()`, and what it says about itself (`kind`, `unit`, `label`, `models`, `purposes`, `pages`) | `tokwallet.sources` |
| Grant | per consumer: sources in order, models, purpose, caps, origins | the owner's wallet file, read by `tokwallet.grants` |
| Cap | calls or dollars per calendar hour, day, week or month | `enlace_metering.call_count_cap` / `credit_cap` |
| Spend record | one entry per call, written before the call and settled after | `enlace_metering.UsageLedger` over any `MutableMapping` |

## Seam table

| # | Seam | v1 default | Replacement it was declared for |
|---|---|---|---|
| 1 | `kinds`: the source constructors a wallet file may name | `{"claude-plan": claude_plan, "anthropic-key": anthropic_key}` (the key source is standard library only: `post` is its HTTP seam, `secret` its key seam) | other providers' keys and a local-model source through `aix` (`aix.chat` routes `openai/...`, `ollama/...`); a Codex CLI or Copilot CLI plan source; a `fuel/1` client, so one machine's consumer can spend another machine's wallet |
| 2 | `sources`: sources built in code | none | any function, `callable_source(...)`: a non-AI API sold by credits, a local service, a stand-in in tests |
| 3 | `config`: the grants | the owner's JSON file, re-read when it changes | a section of a host's settings (the mapping is accepted as is) |
| 4 | `ledger`: the spend record's store | `dol` JSON files under `~/.local/share/tokwallet/ledger/` | any `dol` store (SQLite, S3) behind the same `MutableMapping` |
| 5 | `now`: the clock | UTC now | tests |

`lock_path` (the file locked while a call is gated and counted) and the page surface's `port` and `prefix` are parameters, not product boundaries.

## Not seams, on purpose

- **The wire to pages.** It is byok's `fuel/1` (`addaix/byok`, `docs/endpoint.md`), served by `tokwallet.fuel` with the standard library. Not an OpenAI-compatible route: the providers' terms single that shape out.
- **The refusal codes and sentences.** byok's codes, fixed sentences (`tokwallet.sources.SENTENCES`).
- **A plugin loader or registry.** Kinds are a plain dict passed in.
- **Prices.** A source reports its cost, and may estimate it before the call (`Source.estimate`); the wallet keeps no price table. `anthropic-key` carries Anthropic's list prices with their URL and date (`ANTHROPIC_PRICES`, the same figures as `@addaix/byok`'s catalogue), extended by the source's `prices` in the wallet file.

## Declared, not built

- A cap as a share of a plan's own window ("this consumer may use 20% of the weekly allowance"), from the plan's `rate_limit` events that `coact` already reads.
- A cap across consumers per source, and a global kill switch other than editing the file.
- Stopping a running `claude -p` when a page cancels.
- The ASGI form of the page surface for a server (i2mint/enlace_metering#21 asks for a metered `fuel/1` route: it is this module behind a server's login).

## Surfaces

| Surface | v1 | Would it change the core? |
|---|---|---|
| Python facade (`Wallet.spend`, `completer`, `status`) | built | n/a |
| CLI (`python -m tokwallet status / ask / serve`, `cw`) | built | no |
| HTTP `fuel/1` for pages (`tokwallet.fuel`, loopback) | built | no: plain functions under a thin `http.server` handler |
| MCP | not built | no: `status` and `spend` are JSON in, JSON out; a wallet as an MCP tool would need an MCP consumer first |
| Agent skill | not built | no: every operation has a name (spend, status, serve) |

## v1 is done when

`pytest` passes, including `test_claude_plan.py::test_the_plan_defaults_keep_it_off_client_work_and_pages` and `test_fuel.py::test_the_server_answers_a_listed_page_with_cors_and_refuses_the_rest` (a real loopback server).
