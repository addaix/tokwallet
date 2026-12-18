*A survey of public sources, read 2026-12-18. Where it says what a provider's terms allow, that is a reading of public terms for design purposes, not legal advice. What the first slice took from it, and what it deferred, is in [../seams.md](../seams.md).*

# Token wallet: what exists outside the fleet (landscape, 2026-12-18)

Scope: tools, products and standards through which an app or agent spends its owner's own AI (and other API) capacity, chosen and capped per use. Four seams frame everything below: **SOURCE** (API key, subscription CLI, credits proxy, local model), **CAP** (per use, per window, per consumer), **SPEND RECORD** (ledger of who spent what), **POLICY** (which consumer may use which source or model). This report is the outside view. Star counts, licences and release dates were read from the GitHub API on 2026-12-18 unless a reference says otherwise. Claims marked *(unverified)* rest on one secondary source; claims marked *(estimate)* are mine.

## Summary

1. **Nobody ships the thing we want.** Every mature product in this space is a *server*: an LLM gateway that holds keys for a team and enforces budgets per virtual key (LiteLLM, Portkey, Bifrost, Otari, Cloudflare, Kong, Agent Router) [1][7][23][25][12][17][20]. The *personal* side (one owner, many consumers, several kinds of source including subscriptions) is served only by small browser-extension wallets of 0 to 20 stars (Byoky, Keyquill, Arlopass, Injinary) [26][27] and by two vendor-run brokers: OpenAI's "Sign in with ChatGPT" plan sharing with per-app weekly caps [34][35][36] and Puter's "user pays" model [30].
2. **The vendors have now defined the vocabulary and the cap shape for us.** OpenAI caps each connected app at a percentage (10 to 100%) of the owner's weekly plan usage; the cap is "a cap, not a separate allowance or a reserved portion" [34][35]. Anthropic's self-hosted Claude apps gateway caps spend per user, group or organisation, per `daily`/`weekly`/`monthly` period, in USD cents, priced from token counts times a list-price table, and resolves the effective cap as user override, then group, then organisation default [44]. Claude Code itself reports the plan's `five_hour` and `seven_day` windows as `used_percentage` + `resets_at` [42], and Codex CLI parses `x-codex-primary-used-percent`, `-window-minutes`, `-reset-at` headers into a rate-limit snapshot [53]. These are the shapes to copy.
3. **Subscription CLIs are a legitimate SOURCE only in one posture: the owner's own machine runs the unmodified official CLI for the owner's own use.** Anthropic forbids third-party products from offering claude.ai login or routing requests through Free/Pro/Max/Ultra credentials on behalf of users, and forbids collecting or intermediating claude.ai credentials or session tokens [37][39]; it enforced this from January 2026 and removed the bundled Claude login from opencode in March 2026 [45][47]. Google says using Gemini CLI OAuth from third-party software violates its terms [54]. OpenAI is the opposite: it sanctions plan use by open-source and local apps through Sign in with ChatGPT [35][36]. As of the 2026-10-07 update, `claude -p` and the Agent SDK signed in with a plan still draw from the plan's limits; the separate credit pool announced for 2026-06-15 was paused [40].
4. **Do not depend on LiteLLM; copy its data model.** It is the most complete open model of keys, budgets and spend logs [3], but it is a very large package that sits next to every credential, and it shipped credential-stealing releases twice in 2026 (1.82.7/1.82.8 in March, 1.107.0 in October) [5][6]. A wallet's first property is a small dependency surface.
5. **`llm` is a good optional SOURCE adapter, not a ledger.** Its plugin registry (`register_models`, `KeyModel`, `response.set_usage`) gives hundreds of models [75], but its `logs.db` records tokens only, no cost, no consumer, no cap, and its schema moved from `responses` to `threads`/`turns` in the 0.3x series [74]. Read it, don't build on it.

## Recommendation for a light first slice (opinionated)

**Shape: a small Python library (`wallet` core) plus the existing browser component, no deployed server. Each side keeps its own ledger in the same schema.**

- **SOURCE.** One protocol, `Source.complete(request) -> Result(text, usage, cost, window_state)`, with four v1 kinds: (a) `key`: a provider API key over plain HTTP (OpenAI-compatible, Anthropic Messages, Gemini), keys read through a secrets seam whose default is the OS keychain via `keyring` [83]; (b) `cli`: the official binary as a subprocess, `claude -p --output-format json --max-budget-usd N` (which returns `total_cost_usd`, `is_error`, and in retries a `usage_limit.resets_at`) [43], `codex exec`, `gemini -p`, never reading or forwarding their tokens; (c) `endpoint`: any OpenAI-compatible URL, which covers OpenRouter keys (each with its own `limit`, `limit_reset`, `usage_daily/weekly/monthly`, and `usage.cost` on every response) [14][16] and the local servers (Ollama, LM Studio, llama.cpp, `mlx_lm.server`) [66][69][68][70]; (d) `llm`: an optional adapter that wraps any `llm` plugin model [75]. Do not build a source that uses Claude or Gemini subscription OAuth tokens outside their own CLI [37][54].
- **CAP.** Copy two shapes and nothing else: the *percentage-of-allowance per consumer per window* (OpenAI [34]) for subscription sources, whose unit is "percent of the plan window", and the *money cap per scope per period* (`{scope, amount_cents, period}`, Anthropic gateway [44]; `max_budget` + `budget_duration` + `soft_budget`, LiteLLM [2][3]) for metered sources. Express both as OpenMeter-style **entitlements** with **grants** (amount, priority, effective/expiry, rollover) so prepaid credits and plan allowances share one burn-down rule [56][57]. Enforce request-rate limits with `pyrate-limiter` (MIT, GCRA/token bucket, SQLite backend for several processes) [64]; enforce money caps by summing the ledger. Check before the call with a worst-case estimate, settle after with the reported usage (Kong documents the trap of applying a request's cost only to the next one [17]).
- **SPEND RECORD.** An append-only SQLite table, one row per call, modelled on `LiteLLM_SpendLogs` [3] cut to what a single owner needs: `id, ts_start, ts_end, consumer, purpose, source, model, resolved_model, input_tokens, output_tokens, token_details (json), cost, cost_unit (usd | plan_pct | credits | none), cost_basis (provider_reported | list_price_estimate | plan_window_delta), status, error_kind, request_id`. Keep `cost_basis` explicit: Anthropic, Cloudflare and Claude Code all warn that gateway costs are estimates from token counts [44][12][43]. Prices come from a data file, not a library: pull and cache one of the open price tables (Portkey `models`, MIT [8]; `llm-prices` [76]; LiteLLM's price JSON inside its MIT-licensed part [1]).
- **POLICY.** A declarative file (TOML or JSON) of **permissions**: `consumer -> allowed sources, models, purposes, caps`, evaluated in-process by a ~50-line function, first-match-deny-by-default, with consumer identity asserted by the caller in Python and taken from the page origin in the browser (the pattern every browser wallet uses: per-origin approval, per-app cap, request log, revoke [26][27]). Defer capability tokens (Biscuit, macaroons) to the day a consumer runs on another machine and must carry an attenuated right; skip OPA and Cedar entirely for a single-owner library [78][77][79][80].
- **Browser client.** Keep extending the existing browser key component rather than adopting an extension wallet: add OpenRouter OAuth PKCE as a source (the user sets the key's credit limit and expiry on OpenRouter's own consent form [15]), Chrome's built-in Prompt API as a free local source where available (Chrome 148 on desktop web, 138 in extensions [32]), and Sign in with ChatGPT once a client ID is obtained [35]. Write the same ledger rows into IndexedDB.
- **Bridge (v1.1, not v1).** When the browser must spend a Python-side source (a subscription CLI), the Python library serves the existing `fuel/1` wire on localhost. That is a local process, not a deployed server, and it keeps the CLI on the owner's machine, which is the only posture the terms allow.

## Body

### A. LLM gateways and proxies with virtual keys, budgets and rate limits

| Name | Licence | Maturity (2026-12-18) | SOURCE | CAP | SPEND RECORD | POLICY | Verdict |
|---|---|---|---|---|---|---|---|
| [LiteLLM](https://github.com/BerriAI/litellm) proxy + SDK [1] | MIT except `enterprise/` [1] | 65.3k stars, v1.114.1 on 2026-12-18; repo now describes a "Rust core with Python SDK" [1] | 100+ providers; router with `fallbacks`, `context_window_fallbacks`, `content_policy_fallbacks`, `cost-based-routing`, cooldowns [4] | per key/user/team/end user/tag: `max_budget`, `soft_budget`, `budget_duration`, `tpm/rpm/tpd_limit`, `max_parallel_requests`, `model_max_budget` [2][3] | `LiteLLM_SpendLogs` per request, daily roll-ups per user/team/tag/agent, `BudgetWindowSpend` [3] | `models`, `aliases`, `allowed_routes`, `allowed_ips`, `key_type`, `custom_key_policy` hooks [2] | **study** (copy the data model); **avoid** as a dependency: Postgres required for keys and budgets [2], and two malicious PyPI releases in 2026 [5][6] |
| [Portkey gateway](https://github.com/Portkey-AI/gateway) [7] | MIT | 13.5k stars, v1.15.2 on 2026-01-12; README announces the enterprise gateway merging into open source in 2.0 (pre-release) [7] | fallbacks, retries, weighted load balancing across keys and providers; runs on Node, Workers, Docker [7] | not clear from the README which budget features are in the open-source build [7] | hosted product | guardrails, virtual keys [7] | **study**; its MIT price table [Portkey models](https://github.com/Portkey-AI/models) is a **depend** candidate as data [8] |
| [Helicone](https://github.com/Helicone/helicone) [9] | Apache-2.0 (platform); [ai-gateway](https://github.com/Helicone/ai-gateway) is GPL-3.0 [11] | 6.3k stars; acquired by Mintlify and in maintenance mode since 2026-03-03 [10] | Rust router, 100+ models [11] | rate limits per user [11] | observability-first logs | none of note | **avoid** (maintenance mode, GPL gateway) |
| [Cloudflare AI Gateway](https://developers.cloudflare.com/ai-gateway/features/spend-limits/) [12] | proprietary SaaS | spend limits launched 2026-06 [12] | BYOK keys in Secret Store, or Unified Billing credits with a 5% fee [13] | dollar spend limits, up to 20 rules per gateway, on BYOK and Unified Billing; separate request rate limits [12][13] | dashboard logs; costs estimated from tokens x price [12] | per gateway | **study** (rule shape); not usable without Cloudflare |
| [OpenRouter](https://openrouter.ai/docs/guides/overview/auth/provisioning-api-keys) [14] | proprietary SaaS | n/a | one key, many providers; BYOK with `include_byok_in_limit` [14] | per key `limit` (USD) with `limit_reset` (daily, weekly, monthly) and `limit_remaining`; created through management keys at `/api/v1/keys` [14] | `usage`, `usage_daily/weekly/monthly` per key [14]; `usage.cost` on every response, on by default [16] | OAuth PKCE (`S256`) mints a user-owned key; the app may prefill `limit`, the user can change it [15] | **depend** (as one `endpoint` source and as the browser's PKCE source) |
| [Kong AI Gateway](https://developer.konghq.com/plugins/ai-rate-limiting-advanced/) [17] | Kong OSS Apache-2.0; the AI rate-limiting plugin is enterprise-only [17] | Kong 44.5k stars, 3.9.5 on 2026-11-19 | ai-proxy plugins | `ai-rate-limiting-advanced`: token or `cost` strategy (prompt x input_cost + completion x output_cost), partitioned by provider, model, consumer, path, IP; a request's cost applies to the next request [17] | Kong logs | Kong "consumers" | **study** (the "cost lands on the next request" caveat) |
| [Agent Router](https://github.com/theagentrouter/agent-router), formerly Envoy AI Gateway [20] | Apache-2.0 | 2.5k stars, v1.3.0 on 2026-11-18; renamed and moved to the Agentic AI Foundation in September 2026 [19] | Envoy data plane, Kubernetes CRDs [19] | `llmRequestCosts` writes token counts into Envoy metadata; a `BackendTrafficPolicy` charges them against global rate limits in Redis; 429 on exhaustion [18] | metrics | client selectors per user and model [18] | **avoid** (Kubernetes-scale) |
| [TensorZero](https://github.com/tensorzero/tensorzero) [21] | Apache-2.0 | archived (read-only) on 2026-06-12; last release 2026.6.0 [21][22] | gateway + experimentation | n/a | ClickHouse | n/a | **avoid** (archived) |
| [Otari](https://github.com/mozilla-ai/otari) (any-llm gateway) [23] | Apache-2.0 | 1.1k stars, created 2026-04, v0.78.0 on 2026-12-18 [23] | 40+ providers through `any-llm` [23] | `/v1/budgets`, per-user caps with reset windows [23][24] | usage tracking incl. streaming [24] | virtual keys `/v1/keys`, scoped, expiring [24] | **study**: the lightest Python (FastAPI) gateway with budgets; still a server |
| [Bifrost](https://github.com/maximhq/bifrost) [25] | Apache-2.0 | 10.5k stars, release 2026-12-16 [25] | Go gateway, failover, load balancing [25] | virtual keys with hierarchical budgets [25] | logs | virtual keys | **avoid** (Go server; no gain over the data-model study) |

**LiteLLM's data model, summarised (from `litellm/proxy/schema.prisma` [3]).** It is the most complete public model of this domain and worth copying in miniature.

- **Budget** (`LiteLLM_BudgetTable`): `budget_id`, `max_budget`, `soft_budget` (alert threshold), `budget_duration` (e.g. `"30d"`), `budget_reset_at`, `tpm_limit`, `rpm_limit`, `tpd_limit`, `max_parallel_requests`, `model_max_budget` / `model_tpm_limit` / `model_rpm_limit` (per-model JSON), `allowed_models`, `temp_budget_increase` + `temp_budget_expiry`, `rollover_max_budget`. A budget row is shared by reference: organisations, projects, keys, end users, tags and team memberships point at a `budget_id`.
- **Key** (`LiteLLM_VerificationToken`): `token` (hashed), `key_alias`, `spend`, `max_budget`, `budget_duration`, `budget_reset_at`, `models`, `aliases`, `allowed_routes`, `allowed_ips`, `permissions`, `policies`, `blocked`, `expires`, owner links (`user_id`, `team_id`, `agent_id`, `project_id`, `organization_id`), `model_spend` (per-model running totals), `budget_fallbacks`, rotation fields.
- **User / Team / Organisation / End user / Tag**: each carries `spend` and an optional `budget_id`; the end user (`LiteLLM_EndUserTable`) is the "customer of the customer" with `allowed_model_region` and `default_model`.
- **Spend log** (`LiteLLM_SpendLogs`, one row per request): `request_id`, `call_type`, `api_key` (hash), `spend`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `startTime`, `endTime`, `model`, `model_group`, `custom_llm_provider`, `api_base`, `user`, `team_id`, `end_user`, `agent_id`, `session_id`, `request_tags`, `cache_hit`, `status`, `metadata`, and optionally full `messages`/`response`.
- **Windows and roll-ups**: `LiteLLM_BudgetWindowSpend(entity_type, entity_id, window_duration, window_start, spend)` holds the running total per sliding budget window; `LiteLLM_Daily{User,Team,Tag,Agent,EndUser,...}Spend` hold daily aggregates.
- Lesson for us: the budget is a separate object referenced by many principals; spend is denormalised onto each principal for a fast check and kept per request in the log for audit; windows are stored, not recomputed.

### B. Key vaults and BYOK brokers for end users

| Name | Licence | Maturity | SOURCE | CAP | SPEND RECORD | POLICY | Verdict |
|---|---|---|---|---|---|---|---|
| [Byoky](https://github.com/MichaelLod/byoky) [26] | MIT | 18 stars, created 2026-03, v1.1.3 on 2026-12-08 [26] | browser extension + iOS/Android wallet holding API keys and "Claude setup tokens"; local models via Ollama and LM Studio; `@byoky/sdk` swaps in a proxying `fetch`; localhost bridge for CLIs; backend relay over the app's own WebSocket [26] | per-app spending caps [27] | every request logged locally with origin, provider, status [27] | per-app approval, revoke, "groups" pinning apps to a credential, cross-provider translation [26] | **study** the UX; **avoid** the code path for subscription tokens: its bridge renames tools and moves the system prompt so that Anthropic's first-party detection accepts third-party agents [27], a pattern this report does not reuse; Anthropic's terms on intermediating plan credentials are at [37] |
| Keyquill, Arlopass, Injinary, BYOM Wallet (browser wallets) | MIT / MIT / GPL-3.0 / n/a | 0 to 5 stars each (GitHub search) | API keys only | some advertise spending limits *(unverified)* | local | per-origin approval | **avoid** (too small to depend on); they confirm the pattern |
| [window.ai](https://github.com/alexanderatallah/window.ai) [28] | MIT | 990 stars; last code push 2024 | injected `window.ai` for user-chosen models | none | none | per-site | **avoid** (dormant); historical precedent |
| [WebextLLM](https://github.com/idosal/WebextLLM) [29] | none stated | 68 stars | in-browser local LLM behind the window.ai API | none | none | none | **avoid** |
| [Puter.js "user pays"](https://docs.puter.com/user-pays-model/) [30] | Puter is AGPL-3.0 [31] | 44.4k stars (Puter) | `puter.ai.chat()` with no key; usage charged to the signed-in user's Puter balance [30] | Puter account allowance; overage paid to Puter [30] | Puter-side | Puter account | **study** (the business model: the user's own account pays); not a source we control |
| [Chrome built-in Prompt API](https://developer.chrome.com/docs/ai/prompt-api) [32] | browser API | shipped in Chrome 148 desktop for the web, 138 for extensions; Gemini Nano downloaded per origin on first use [32][33] | free on-device model | device capability only | none | per origin | **depend** (as a free local source in the browser, feature-detected) |
| [Sign in with ChatGPT, plan usage](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites) [34] | proprietary | launched at DevDay 2026-09-29 [36] | the user's Go/Plus/Pro/Business plan via OAuth scope `chatgpt.tokens.use.direct`, Responses API only, `store:false`, `stream:true`, no system role or sampling fields [36] | per-app weekly cap as 10 to 100% of the plan's weekly usage; Plus also shares a 5-hour window across apps; credits only at 100% and opt-in [34][35][36] | OpenAI-side; app sees `429 subscription_sharing_usage_limit_exceeded` (cannot tell app cap from plan exhaustion) [36] | consent screen; disconnect in ChatGPT settings, not notified to the app [36] | **depend** (sanctioned plan broker); developer docs say plan usage targets open-source and local apps, commercial apps go through a form [36] *(secondary source)* |
| Anthropic linked billing | proprietary | API credits for Max ($100), Ultra ($200), Team (pooled, up to $500) per month, claimed by linking a Console organisation [41] | a Console org's API key; `ant auth login` keyless OAuth profiles for the owner's own tools [38] | workspace spend limits in the Console [41] | Console cost page [41] | Console roles | **depend** (as an ordinary `key` source); there is no "Sign in with Claude" for third-party apps: Anthropic does not permit offering claude.ai login in other products [37][39] |

### C. Subscription CLIs used as backends

| Name | Licence | Maturity | What it does | Plan-window detection | Status after 2026 enforcement | Verdict |
|---|---|---|---|---|---|---|
| [claude-code-router](https://github.com/musistudio/claude-code-router) [49] | MIT | 38.6k stars, v3.1.6 on 2026-11-21 | the reverse direction: routes Claude Code, Codex and other agents to providers of your choice, with fallbacks, credential pools and cost estimates [49] | "account status" in its dashboard [49] | unaffected (it changes where agents send requests, not whose subscription is used) | **study** (routing table, credential pools) |
| [ccproxy](https://github.com/starbaser/ccproxy) [50] | no SPDX detected | 359 stars, v1.2.0 (2025-12); README describes 2.0 | mitmproxy + WireGuard interceptor that re-routes LLM traffic; includes "compliance shaping" that replays sanitised SDK envelopes [50] | n/a | the shaping feature sits close to the line Anthropic draws [37] | **avoid** |
| [claude-code-openai-wrapper](https://github.com/RichardAtCT/claude-code-openai-wrapper) [51] | none | 637 stars, v2.3.0 on 2026-05-04 | OpenAI-compatible `/v1/chat/completions` over the Claude Code Python SDK, with cost and token tracking [51] | SDK cost metadata only | exposing a plan login as an HTTP API to others is the prohibited case; for the owner alone it is a gray area *(our reading)* | **study** |
| [opencode](https://github.com/anomalyco/opencode) [46] | MIT | 234k stars, v2.6.3 on 2026-12-17 | coding agent; bundled Claude Pro/Max login removed in v1.3.0 (2026-03), per search results for its changelog [47] (not opened); ChatGPT plan supported; since 2.2.3 (2026-10-30) a "Claude Agent" provider runs the user's own installed Claude Code through the Agent SDK, never reading credentials [48] | via the CLIs | the "run the user's own official binary" pattern survived | **study** (this is the sanctioned shape for a CLI source) |
| [`llm-openai-via-codex`](https://github.com/simonw/llm-openai-via-codex) [52] | Apache-2.0 | 118 stars, first release 2026-04-23 | `llm` plugin that reuses Codex CLI credentials to call OpenAI models [52] | none | OpenAI's position on this specific route is not stated *(unverified)*; Sign in with ChatGPT is the sanctioned route [36] | **study** |
| Claude Code (`claude -p`, Agent SDK) [43] | proprietary CLI | n/a | `--output-format json` gives `total_cost_usd`, per-model cost, `is_error`; `--max-budget-usd` caps one run; `system/api_retry` events carry `error` kinds (`rate_limit`, `billing_error`...) and, with `CLAUDE_CODE_RETRY_WATCHDOG`, `usage_limit.resets_at` and `rate_limit_type` [43] | statusline JSON carries `rate_limits.five_hour` / `seven_day` `used_percentage` and `resets_at` (epoch seconds) for Pro/Max/Ultra, after the first response [42] | plan-signed `claude -p` draws from plan limits as of 2026-10-07; the June credit-pool change was paused [40] | **depend** (as a `cli` source, unmodified binary, owner's machine only) |
| Codex CLI [85] | Apache-2.0 | 139k stars | `codex exec` | parses `x-codex-primary/secondary-used-percent`, `-window-minutes`, `-reset-at` into a `RateLimitSnapshot` plus a credits snapshot [53] | ChatGPT plan use sanctioned [35] | **depend** (as a `cli` source) |
| Gemini CLI [84] | Apache-2.0 (code); service under Google terms | 110k stars | `gemini -p` | not researched | third-party use of Gemini CLI OAuth is a terms violation [54]; consumer Code Assist access reportedly deprecated 2026-06-18 *(unverified)* | **depend** only as the unmodified CLI, or use a Gemini API key |
| [Aider](https://github.com/Aider-AI/aider) [55] | Apache-2.0 | 50.5k stars; last push 2026-05-22 | coding client over LiteLLM | none | n/a | not relevant |

### D. Credit and quota brokers, metering, rate-limit libraries

| Name | Licence | Maturity | What we take | Verdict |
|---|---|---|---|---|
| [OpenMeter](https://github.com/openmeterio/openmeter) [58] | Apache-2.0 | 2.5k stars, v1.0.0-beta.241 on 2026-11-29 | the entitlement model: **subject** (who used it), **feature**, **entitlement** (metered, static, boolean), **grant** (amount, `effectiveAt`, expiry, `priority` 0 to 255, recurrence, `maxRolloverAmount`); burn-down order = priority, then nearest expiry, then oldest [56][57] | **study** (copy the semantics; the server needs Kafka and ClickHouse *(unverified for current versions)*) |
| [Lago](https://github.com/getlago/lago) [60] | AGPL-3.0 | 11k stars, v1.58.0 on 2026-12-08 | **wallet** of prepaid **credits** with a **rate** (1 credit = X currency), top-ups, expiration voiding remaining credits, "ongoing balance" including unbilled usage [59] | **study** (terms); **avoid** (AGPL, server) |
| [Stripe meters and billing credits](https://docs.stripe.com/billing/subscriptions/usage-based/billing-credits) [61][62] | proprietary | n/a | **meter** + **meter event** (`event_name`, payload `value`, aggregation `sum`/`count`/`last`) [61]; **credit grant** (`effective_at`, `expires_at`, `priority`, category `promotional`/paid; states pending, granted, depleted, expired, voided); **ledger balance** vs **available balance**; immutable append-only credit ledger [62] | **study** (terms; the available-vs-ledger distinction) |
| [limits](https://github.com/alisaifee/limits) [63] | MIT | 660 stars, 5.8.0 on 2026-02-05 | fixed window, moving window, sliding-window counter; `hit` / `test` / `get_window_stats`; Redis, Memcached, MongoDB, memory; sync and async [63] | fallback choice |
| [PyrateLimiter](https://github.com/vutran1710/PyrateLimiter) [64] | MIT | 535 stars, v4.6.0 on 2026-11-26 | sliding-window log, fixed window, GCRA / token bucket; weights per item; backends in-memory, SQLite (multi-process with `filelock`), Redis, Postgres [64] | **depend** (SQLite backend fits a no-server library; weights let one call consume N tokens) |
| [IETF RateLimit header fields](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/) [65] | IETF draft | draft -12 (2026-11), not an RFC | `RateLimit-Policy` / `RateLimit` fields; **quota**, **quota unit** (`qu`, default "requests"), **partition key** (`pk`, the consumer dimension) [65] | **study** (terminology; emit these headers from the localhost bridge) |

### E. Local fallbacks and routers

| Name | Licence | Maturity | Role | Verdict |
|---|---|---|---|---|
| [Ollama](https://docs.ollama.com/api/openai-compatibility) [66] | MIT | 190.6k stars, v0.40.24 on 2026-12-17 | `/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/models`; native API returns `prompt_eval_count` / `eval_count` token counts [66][67] | **depend** (as an `endpoint` source, cost 0) |
| [llama.cpp server](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) [68] | MIT | 139.7k stars | OpenAI-compatible server with `--api-key` [68] | **depend** (same) |
| [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) [69] | app proprietary; `lms` CLI MIT | `lms` 5.5k stars | OpenAI-compatible at `http://localhost:1234/v1`, plus `/v1/responses` [69] | **depend** (same) |
| [mlx-lm server](https://github.com/ml-explore/mlx-lm/blob/main/mlx_lm/SERVER.md) [70] | MIT | 8k stars, v0.32.2 on 2026-10-16 | OpenAI-like HTTP API; "not recommended for production" [70] | **depend** (same, Apple silicon) |
| [RouteLLM](https://github.com/lm-sys/RouteLLM) [71] | Apache-2.0 | 5.8k stars; last push 2024-08 | learned router between a strong and a weak model | **study** only (dormant) |
| Not Diamond [72] | n/a | Python SDK repo archived [72] | commercial model router | **avoid** |
| LiteLLM Router [4] | MIT | see A | ordered fallbacks, cooldowns on 429, `cost-based-routing` [4] | **study** (copy "ordered list + cooldown on 429/401" as the v1 router) |
| [`llm`](https://github.com/simonw/llm) [73] | Apache-2.0 | 13k stars, 0.38 on 2026-11-17 | plugin registry (`register_models`, `llm.Model`, `llm.KeyModel` with `needs_key`/`key_env_var`, `AsyncModel`) [75]; `logs.db` in SQLite: `turns` with `model`, `resolved_model`, `input_tokens`, `output_tokens`, `token_details`, `duration_ms`, `datetime_utc` [74] | **wrap** as an optional source adapter; **avoid** as the ledger (no cost, no consumer, no cap; schema changed in 0.3x; keys in a plain JSON file) |

### F. Policy: per-consumer permissions, lightest options

| Option | Licence / maturity | Fit for a single-owner Python library | Verdict |
|---|---|---|---|
| Plain declarative permissions file evaluated in-process | n/a | exact fit: consumers are the owner's own apps, agents and page origins; the browser wallets and OpenAI's per-app caps are all "per consumer allow-list + cap + revoke" [26][34] | **build** (v1) |
| OAuth 2.0 scopes (RFC 6749 §3.3) and PKCE (RFC 7636) [86][87] | IETF standards | the language the vendors use (`chatgpt.tokens.use.direct` [36]; OpenRouter PKCE [15]); useful for naming permissions, overkill to run an authorisation server | **study** (name permissions like scopes) |
| Macaroons ([pymacaroons](https://github.com/ecordell/pymacaroons)) [77] | MIT; 83 stars, last PyPI release 2018 | attenuable bearer tokens with caveats ("model = x", "expires < t", "budget <= $2") | **avoid** (unmaintained) |
| [Biscuit](https://github.com/eclipse-biscuit/biscuit-python) [78] | Apache-2.0; Python binding 18 stars, 0.4.0 (2025-09) | public-key attenuable tokens with Datalog checks; right tool when a consumer on another machine must carry a narrowed right offline | **study** (v2, for delegation) |
| [UCAN](https://github.com/ucan-wg/spec) [82] | spec | delegated capabilities, DID-based | **avoid** (weight) |
| [OPA](https://github.com/open-policy-agent/opa) [79] | Apache-2.0; 12.6k stars | separate Go daemon, Rego language | **avoid** |
| [Cedar](https://github.com/cedar-policy/cedar) + [cedarpy](https://github.com/k9securityio/cedar-py) [80] | Apache-2.0; 2k / 71 stars, cedarpy 4.12.2 (2026-10) | embeddable, analysable policies; principal/action/resource maps well (consumer/spend/source) | **study** (if the permissions file outgrows a function) |
| [PyCasbin](https://github.com/apache/casbin-pycasbin) [81] | Apache-2.0; 1.8k stars | ACL/RBAC/ABAC models in-process | **avoid** for v1 (more model than we need) |

## Standard terminology

| Our word | Meaning in the wallet | Standard names it maps to | Source |
|---|---|---|---|
| **Source** | a place capacity comes from: key, plan through a CLI, credits endpoint, local model | provider credential; BYOK key; "upstream"; inference provider | [13][38][44] |
| **Consumer** | who spends: an app, agent, page origin, script | consumer (Kong), subject (OpenMeter), principal (Anthropic gateway), end user (LiteLLM), partition key (IETF) | [17][56][44][3][65] |
| **Purpose** | why: a tag on each call | request tags (LiteLLM), billing group / `attributionProject` (Anthropic gateway) | [3][44] |
| **Allowance** | usage included in a plan for a window, not bought per call | plan usage limits, included usage; OpenAI's "weekly ChatGPT usage" | [34][40] |
| **Grant** | an amount credited to a balance, with priority and expiry | grant (OpenMeter), credit grant (Stripe), top-up (Lago) | [57][62][59] |
| **Entitlement** | the right of a consumer to use a feature up to a limit | entitlement (OpenMeter: metered, static, boolean) | [56] |
| **Cap** | the umbrella term for a limit the wallet enforces | spend limit (Anthropic, Cloudflare), budget (LiteLLM), limit (OpenRouter), app limit (OpenAI) | [44][12][2][14][35] |
| **Budget** | a money cap per period | `max_budget` + `budget_duration` (LiteLLM); spend limit `{scope, amount, period}` (Anthropic gateway) | [2][44] |
| **Rate limit** | a count or token cap over a short window | rate limit, `rpm`/`tpm`, quota policy | [2][65] |
| **Quota** | a quantity allowed per window, in a unit | quota + quota unit (IETF) | [65] |
| **Window / period** | the interval a cap or allowance resets on | `five_hour`, `seven_day` (Claude Code), primary/secondary window (Codex), `daily`/`weekly`/`monthly` (Anthropic gateway, OpenRouter), usage period + reset (OpenMeter) | [42][53][44][14][57] |
| **Soft cap** | a threshold that warns, not blocks | `soft_budget` (LiteLLM); 75% and 95% warnings (Anthropic gateway) | [3][44] |
| **Balance** | what is left | ledger balance vs available balance (Stripe), `limit_remaining` (OpenRouter), ongoing balance (Lago) | [62][14][59] |
| **Metering** | measuring usage (tokens, requests, seconds) | meter, meter event (Stripe), meter (OpenMeter) | [61][58] |
| **Rating** | turning usage into money with a price table | rating (billing-industry term, used by OpenMeter/Lago documentation *(unverified wording)*); "how requests are priced" (Anthropic) | [44] |
| **Ledger entry** | one row of the spend record | spend log (LiteLLM), credit balance transaction (Stripe), `spend.metered` event (Anthropic gateway) | [3][62][44] |
| **Permission** | one policy line: consumer may use source/model for purpose within cap | scope (OAuth), access group / allowed models (LiteLLM), capability (Biscuit) | [86][2][78] |

Use **grant** only for credited amounts and **permission** for policy lines, so the two never collide.

## Open questions

1. **Is the owner's own script calling `claude -p` "ordinary, individual usage"?** Anthropic's text bars third-party products and intermediation, and says advertised limits assume ordinary individual use of Claude Code and the Agent SDK [37]; it does not address one person's local library. Our reading is that the unmodified binary on the owner's machine for the owner's own work is inside the line, and a localhost bridge that lets *other people's* pages spend it is outside. Needs a decision, not more research.
2. **Can a percentage-of-plan cap be enforced locally?** OpenAI enforces per-app caps server-side [34]. For Claude and Codex the wallet only sees window percentages after each response [42][53]; a local per-consumer cap would have to be "window delta attributed to the consumer", which is approximate when several consumers run at once *(estimate)*.
3. **Which price table is the default?** Portkey's MIT table [8], `llm-prices` [76] (licence not detected by the API), or LiteLLM's JSON [1]. Each disagrees on some models *(unverified)*; the ledger should store the price version it used.
4. **Sign in with ChatGPT eligibility for a personal open-source library.** The developer docs reportedly target open-source and local apps [36], but the client-ID request page was not readable [35].
5. **Where does the browser ledger meet the Python ledger?** Two SQLite/IndexedDB files with one schema are enough for v1; a merge rule (by `request_id`) is needed once the localhost bridge exists.
6. **Non-AI APIs.** Nothing found is specific to non-AI subscription or credit APIs (search, maps, speech); the same seams cover them if `cost_unit` and `token_details` stay generic. Not researched in depth.
7. **Gemini CLI plan windows.** Whether `gemini -p` exposes remaining quota was not researched.

## REFERENCES

[1] [BerriAI/litellm on GitHub](https://github.com/BerriAI/litellm)

[2] [LiteLLM docs: Virtual keys](https://docs.litellm.ai/docs/proxy/virtual_keys)

[3] [LiteLLM proxy schema.prisma](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/schema.prisma)

[4] [LiteLLM docs: Router, load balancing and fallbacks](https://docs.litellm.ai/docs/routing)

[5] [Sonatype: Compromised litellm PyPI package delivers multi-stage credential stealer (March 2026)](https://www.sonatype.com/blog/compromised-litellm-pypi-package-delivers-multi-stage-credential-stealer)

[6] [StepSecurity: litellm 1.107.0 compromised on PyPI (October 2026)](https://www.stepsecurity.io/blog/litellm-1-107-0-compromised-pypi-backdoored-wheels-credential-stealer)

[7] [Portkey-AI/gateway on GitHub](https://github.com/Portkey-AI/gateway)

[8] [Portkey-AI/models: open pricing and configuration data](https://github.com/Portkey-AI/models)

[9] [Helicone/helicone on GitHub](https://github.com/Helicone/helicone)

[10] [Mintlify acquires Helicone](https://mintlify.com/blog/mintlify-acquires-helicone)

[11] [Helicone/ai-gateway on GitHub](https://github.com/Helicone/ai-gateway)

[12] [Cloudflare AI Gateway: Spend limits](https://developers.cloudflare.com/ai-gateway/features/spend-limits/)

[13] [Cloudflare AI Gateway: Unified Billing](https://developers.cloudflare.com/ai-gateway/features/unified-billing/)

[14] [OpenRouter: Management (provisioning) API keys](https://openrouter.ai/docs/guides/overview/auth/provisioning-api-keys)

[15] [OpenRouter: OAuth PKCE](https://openrouter.ai/docs/guides/overview/auth/oauth)

[16] [OpenRouter: Usage accounting](https://openrouter.ai/docs/guides/guides/usage-accounting)

[17] [Kong: AI Rate Limiting Advanced plugin](https://developer.konghq.com/plugins/ai-rate-limiting-advanced/)

[18] [Envoy AI Gateway: Usage-based rate limiting](https://aigateway.envoyproxy.io/docs/capabilities/traffic/usage-based-ratelimiting)

[19] [Agentic AI Foundation: Agent Router joins AAIF](https://aaif.io/blog/agent-router-joins-aaif)

[20] [theagentrouter/agent-router on GitHub](https://github.com/theagentrouter/agent-router)

[21] [tensorzero/tensorzero on GitHub (archived)](https://github.com/tensorzero/tensorzero)

[22] [AI TL;DR: TensorZero archives its repo](https://ai-tldr.dev/releases/tensorzero-archived-jun12/)

[23] [mozilla-ai/otari on GitHub](https://github.com/mozilla-ai/otari)

[24] [Mozilla.ai: Control LLM spend and access with any-llm-gateway](https://blog.mozilla.ai/control-llm-spend-and-access-with-any-llm-gateway/)

[25] [maximhq/bifrost on GitHub](https://github.com/maximhq/bifrost)

[26] [MichaelLod/byoky on GitHub](https://github.com/MichaelLod/byoky)

[27] [Help Net Security: Byoky, open-source wallet for AI API keys (2026-11-02)](https://www.helpnetsecurity.com/2026/11/02/byoky-open-source-ai-api-key-wallet/)

[28] [alexanderatallah/window.ai on GitHub](https://github.com/alexanderatallah/window.ai)

[29] [idosal/WebextLLM on GitHub](https://github.com/idosal/WebextLLM)

[30] [Puter docs: User-Pays model](https://docs.puter.com/user-pays-model/)

[31] [HeyPuter/puter on GitHub](https://github.com/HeyPuter/puter)

[32] [Chrome for Developers: The Prompt API](https://developer.chrome.com/docs/ai/prompt-api)

[33] [blink-dev: Intent to Ship: Prompt API](https://groups.google.com/a/chromium.org/g/blink-dev/c/iR6R7-nQeHI)

[34] [OpenAI Help: Using your ChatGPT plan in other apps and sites](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)

[35] [OpenAI: Sign in with ChatGPT (overview)](https://learn.chatgpt.com/docs/sign-in-with-chatgpt)

[36] [WorkOS: Sign in with ChatGPT plan usage scope (2026-10-01)](https://workos.com/blog/sign-in-with-chatgpt-plan-usage-scope)

[37] [Claude Code docs: Legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)

[38] [Claude Code docs: Authentication](https://code.claude.com/docs/en/authentication)

[39] [Claude Code docs: Agent SDK overview](https://code.claude.com/docs/en/agent-sdk/overview)

[40] [Claude Help Center: Use the Claude Agent SDK with your Claude plan](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)

[41] [Claude Platform docs: API credits for Max, Ultra, and Team plans](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)

[42] [Claude Code docs: Customize your status line](https://code.claude.com/docs/en/statusline)

[43] [Claude Code docs: Run Claude Code programmatically](https://code.claude.com/docs/en/headless)

[44] [Claude Code docs: Claude apps gateway spend limits](https://code.claude.com/docs/en/claude-apps-gateway-spend-limits)

[45] [The Register: Anthropic clarifies ban on third-party tool access to Claude (2026-02-20)](https://assets.theregister.com/2026/02/20/anthropic_clarifies_ban_third_party_claude_access/)

[46] [anomalyco/opencode on GitHub](https://github.com/anomalyco/opencode)

[47] [opencode changelog v1.3.0](https://opencode.ai/changelog/v1.3.0.md) (seen in search results, not opened)

[48] [Dealroom: OpenCode brings Claude subscriptions back](https://dealroom.co/news/168710-opencode-brings-claude-subscriptions-back-ten-months-after-anthropic-shu)

[49] [musistudio/claude-code-router on GitHub](https://github.com/musistudio/claude-code-router)

[50] [starbaser/ccproxy on GitHub](https://github.com/starbaser/ccproxy)

[51] [RichardAtCT/claude-code-openai-wrapper on GitHub](https://github.com/RichardAtCT/claude-code-openai-wrapper)

[52] [llm-openai-via-codex 0.1a0 release note](https://simonwillison.net/2026/Apr/23/llm-openai-via-codex/) and [repository](https://github.com/simonw/llm-openai-via-codex)

[53] [openai/codex: codex-api/src/rate_limits.rs](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/rate_limits.rs)

[54] [Gemini CLI: Terms of Service and Privacy Notice](https://geminicli.com/docs/tos-privacy) (seen in search results, quoted there, not opened)

[55] [Aider-AI/aider on GitHub](https://github.com/Aider-AI/aider)

[56] [OpenMeter docs: Entitlements overview](https://openmeter.io/docs/billing/entitlements/overview)

[57] [OpenMeter docs: Grants](https://openmeter.io/docs/billing/entitlements/grant)

[58] [openmeterio/openmeter on GitHub](https://github.com/openmeterio/openmeter)

[59] [Lago docs: Wallets and prepaid credits](https://getlago.com/docs/guide/wallet-and-prepaid-credits/overview)

[60] [getlago/lago on GitHub](https://github.com/getlago/lago)

[61] [Stripe docs: Create and configure a meter](https://docs.stripe.com/billing/subscriptions/usage-based/meters/configure)

[62] [Stripe docs: Billing credits](https://docs.stripe.com/billing/subscriptions/usage-based/billing-credits)

[63] [alisaifee/limits on GitHub](https://github.com/alisaifee/limits)

[64] [vutran1710/PyrateLimiter on GitHub](https://github.com/vutran1710/PyrateLimiter)

[65] [IETF: RateLimit header fields for HTTP (draft-ietf-httpapi-ratelimit-headers)](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/)

[66] [Ollama docs: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility)

[67] [Ollama API reference (docs/api.md)](https://github.com/ollama/ollama/blob/main/docs/api.md)

[68] [llama.cpp server README](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)

[69] [LM Studio docs: OpenAI compatibility](https://lmstudio.ai/docs/developer/openai-compat)

[70] [mlx-lm: HTTP model server (SERVER.md)](https://github.com/ml-explore/mlx-lm/blob/main/mlx_lm/SERVER.md)

[71] [lm-sys/RouteLLM on GitHub](https://github.com/lm-sys/RouteLLM)

[72] [Not-Diamond/notdiamond-python on GitHub (archived)](https://github.com/Not-Diamond/notdiamond-python)

[73] [simonw/llm on GitHub](https://github.com/simonw/llm)

[74] [llm docs: Logging to SQLite](https://llm.datasette.io/en/stable/logging.html)

[75] [llm docs: Advanced model plugins](https://llm.datasette.io/en/stable/plugins/advanced-model-plugins.html)

[76] [simonw/llm-prices on GitHub](https://github.com/simonw/llm-prices)

[77] [ecordell/pymacaroons on GitHub](https://github.com/ecordell/pymacaroons)

[78] [eclipse-biscuit/biscuit-python on GitHub](https://github.com/eclipse-biscuit/biscuit-python)

[79] [open-policy-agent/opa on GitHub](https://github.com/open-policy-agent/opa)

[80] [cedar-policy/cedar on GitHub](https://github.com/cedar-policy/cedar) and [k9securityio/cedar-py](https://github.com/k9securityio/cedar-py)

[81] [apache/casbin-pycasbin on GitHub](https://github.com/apache/casbin-pycasbin)

[82] [ucan-wg/spec on GitHub](https://github.com/ucan-wg/spec)

[83] [jaraco/keyring on GitHub](https://github.com/jaraco/keyring)

[84] [google-gemini/gemini-cli on GitHub](https://github.com/google-gemini/gemini-cli)

[85] [openai/codex on GitHub](https://github.com/openai/codex)

[86] [RFC 6749: The OAuth 2.0 Authorization Framework, §3.3 Access Token Scope](https://www.rfc-editor.org/rfc/rfc6749#section-3.3)

[87] [RFC 7636: Proof Key for Code Exchange (PKCE)](https://www.rfc-editor.org/rfc/rfc7636)
