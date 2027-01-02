### Changed

- **The context providers of a Branch are asked at the same time.** They were asked one after another, so four that take 100 ms each held up every operation by 408 ms, and now by 104 ms. What they gave is shown in the order of registration, as before.
- A `ContextVar` that a context provider sets is no longer set for the next provider, nor for the tools and hooks of the call, since each provider runs in a task of its own. Keep the value on an object that both hold.
- **No text of a context provider is left out unless you set a limit.** More than 2000 tokens together were, with nothing but a name in `branch.last_context_report.skipped` to tell of it. `branch.providers.budget = 2000` brings that back. A `budget` or `max_tokens` below 1 is a `ValueError`: `max_tokens=0` was no limit, and a `budget` of 0 left every text out.
- A context provider that is cancelled by itself counts as one that failed. It ended the call as cancelled.

### Removed

- `writeback` of a context provider, and `gather_writeback`. `Branch.after` is given each result of a tool, where `writeback` was given those of `operate` and `ReAct` alone.
- `stats` of `ContextProviderRegistry`, `degradation_reason` of a context provider and `ProviderReport.degraded`. A provider counts and logs for itself.
