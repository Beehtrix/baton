# baton telemetry

This is the runner's observability. It has three parts:
- Grafana Alloy collectors on the runner host;
- a metadata ledger in `bin/telemetry.py`;
- a Grafana dashboard.

Only metadata leaves the host: event names, counts, durations, token usage and
bounded labels. Prompts, tool input and output, errors and account identifiers
stay on the host.

| File | What it is |
| --- | --- |
| `config.alloy` | The collector's entry point. Everything deployment-specific comes from the environment (`telemetry.env.example`). |
| `codex.alloy` | Codex's native OTLP/HTTP, received on a loopback address the caller supplies. |
| `claude.alloy` | Claude Code's native OTLP metrics, on `127.0.0.1:4320`. |
| `grok.alloy` | Grok's native OTLP token metrics, on `127.0.0.1:4321`. |
| `runner.alloy` | The runner's own summaries, task events and run spans, on `127.0.0.1:4319`. |
| `grafana/dashboard.json` | The dashboard. Its host and data sources are variables. |

## Configuration

`config.alloy` names no deployment. These variables are listed in
`telemetry.env.example`:
- the host name;
- the Loki push URL;
- the Tempo OTLP URL;
- the Prometheus remote write URL and its credential;
- a CA file for the backends' TLS.

Keep the credential in a file only its owner can read (mode 0600). It never
belongs in a template or in git.

The collector needs Alloy's experimental stability flag
(`--stability.level=experimental`) for delta-to-cumulative conversion. Run it
as a user service of the runner's account, beside the runner. It runs
whether or not the runner's timer is on.

- **Listeners:** Codex OTLP on `127.0.0.1:4318`, the runner on
  `127.0.0.1:4319`, Claude metrics on `127.0.0.1:4320`, Grok metrics on
  `127.0.0.1:4321`. Alloy's management endpoint listens on `127.0.0.1:12346`.
- **Self metrics:** Alloy's own metrics go out every 30 seconds with
  `job=baton-alloy` and `instance=<BATON_TELEMETRY_HOST>`.
- **Collector down:** alert on stale or absent series. A collector whose
  remote write has failed cannot report its own failure.

## Data policy

`codex.alloy` sends every log and trace through the metadata policy before any
exporter. Metrics get a separate policy for bounded labels and are then
converted from delta to cumulative. Never wire an exporter straight to the
receiver, and keep live debugging and debug exporters off.

Logs and traces:
- **Kept:**
  - known event names;
  - numeric usage and duration;
  - tool and status enums;
  - verified model names;
  - validated run and conversation identifiers.
- **Removed:** unknown fields and allowed fields with the wrong type. A numeric
  string is converted only when it matches a strict numeric pattern.
- **Log bodies:** replaced by their allowed event name. Arbitrary severity and
  event-name strings are removed.
- **Spans:**
  - unknown span names are normalized;
  - status messages, trace state and links are cleared;
  - trace, span and parent identity and times are kept;
  - span-event names are fixed and their attributes removed.

Resources, scope and context:
- **Scope metadata** is stripped.
- **Resource identity** is bounded: `codex_exec`, the host and the agent.
- **Run, issue and pipeline context** stays on logs and traces only.

Metrics:
- **Labels kept:** model, token type, status or success, and known tool names.
- **Dropped:** metric descriptions, units, exemplars and unselected metric
  families.

Unknown model or tool values are removed until someone reviews them, so a CLI
upgrade can require a policy update. This is a metadata policy for a
loopback-only SDK input, not a general gateway for untrusted OTLP.

Codex's `codex.turn.token_usage` is exported as a cumulative histogram:
- **Consumption:** use its Prometheus `_sum` for token consumption, never `_count`.
- **Categories:** input includes cached input. `total` and `reasoning_output`
  are never extra consumption categories.
- **Lost state:** the delta processor keeps its state in memory. A collector
  restart, or 24 hours without data, can reset the cumulative series.
- **Stream limit:** it tracks at most 1,000 streams.
- **Exact per-run totals** come from the runner's summaries.

## Runner ledger and delivery

The runner records one UUID per CLI invocation, with these fields where it
knows them:
- vendor, role and stage;
- issue or PR;
- review round.

For Codex, the native exporters and the TRACEPARENT and resource context are set
on that CLI child only. They use HTTP JSON, port 4318,
`log_user_prompt=false` and a 1 s metric interval. The finished run span uses
the same trace and parent identity.

**One trace per task.** A run that belongs to a task episode uses the task's
pipeline ID (hex, without dashes) as its trace ID, so every run of the task is a
span in the same trace and the Tempo trace view shows them on one timeline with
the gaps between them. Each run keeps its own span ID, and Codex's native spans
nest under their run through TRACEPARENT. Run spans are siblings with no task
root span. Runs without a task, such as quota probes, keep a random trace ID.
Runs recorded before this change stay one trace each. A run is instrumented when `<paths.state>/telemetry-enabled` (or, for a checkout, `<self_dir>/telemetry-enabled`)
exists. Removing it stops instrumenting new runs, but records already written are
still collected and retried.

`telemetry.py` keeps a private ledger under `$STATE/telemetry/`.

**Heartbeat.** A detached heartbeat checks the supervising process every 60 s,
using its start identity and the boot ID. All inherited file descriptors are
closed, so it can't hold a work lock.

**Reconciliation.** The collector turns any of these into one terminal
`interrupted` record:
- a missing or reused PID;
- a reboot;
- a heartbeat older than 180 s;
- a passed vendor deadline (the timeout plus a 60 s kill grace).

A late end callback can never turn that record back into a success.

**Delivery.** Summaries (event ID `<run UUID>:summary`) and run spans go through
`runner.alloy`, which allows only listed types and values. Delivery is
**at least once**:
- **ACK file:** an ACK file stops retries after a success.
- **Replays:** a crash after the HTTP request was accepted, but before the ACK
  was written, can replay the event. Deduplicate Loki aggregations on the event
  ID. A replay reaches Tempo with the same trace and span ID.
- **What an ACK means:** Alloy accepted the data, not that the backend stored it.
- **Outages:** an outage never blocks an agent run. Each collection spends a
  bounded time on the backlog.

Usage per summary; exact run and issue consumption uses summaries only:

| Agent | Source | Categories |
| --- | --- | --- |
| Codex | one `turn.completed.usage` | `input_tokens - cached_input_tokens` is non-cached input; cached, cache-write, output and reasoning are kept separately |
| Grok | one `result.usage` | `inputTokens`, `outputTokens`, `cacheReadTokens`, `cacheWriteTokens` |
| Claude | one `result.usage` | `input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens` |

**When usage is unavailable:**
- a run with several terminal usage records;
- a token field that is malformed, a boolean, negative or missing. Usage is never
  zero-filled.

**Partial and complete:**
- A failed invocation that has a valid usage record is `partial`.
- `usage_state=complete` means the invocation finished with one usage result;
  a category that result lacks stays unavailable.

**Model and cost:** the actual model and the cost are not in summaries, and
configured model aliases are not exported as the actual model. Claude's cost
stays in the local record.

## Tasks

The ledger also keeps:
- task episodes, as UUIDs;
- per-repository issue and PR indexes;
- an outbox of immutable events.

**Episodes:** repeated ticks reuse the active episode. A merge, a planned
hand-off or an abnormal one ends it, and later work starts a new one. A ledger
started halfway through a task holds only what it observed.

**Events:** hooks emit these:
- spec and code review verdicts, with round and Git head;
- CI observations, with PR and head SHA;
- `conflict_fix`, a merge of the base branch into a conflicting PR: the pre-fix
  head SHA, the fixer (`agent`, absent when git merged on its own) and the
  outcome as `verdict`: `clean`, `resolved`, `failed`, `owner_path` or
  `push_failed`;
- hand-offs and merges.

**CI snapshots:** a snapshot separates pass, failure, `no_checks`, pending,
timeout, cancellation and read errors. A head that changes during the watch is
unknown. Telemetry reads have a 15 s limit and never change what the runner
decides.

**What a summary carries:**
- the task ID;
- SHA-256 fingerprints of the workflow (runner, helpers, prompts, settings) and
  of the config;
- the CLI version.

**Task totals:** snapshots are taken per task ID as the latest observation,
never summed. A category total is exported only when every finished run at that
timestamp has complete usage for it, and the count of incomplete runs stays
visible.

## Host state metrics

The state collector (`telemetry.py collect`, every minute) writes bounded
gauges to a textfile for node_exporter: `/var/lib/baton-metrics/baton.prom`,
world-readable. They carry no run, PID, issue or PR labels.

**Read failures:** a failed read gives NaN or a collection failure and keeps the
last success; it never reads as disabled or zero.

**Inputs:** the collector reads only these, and it collects while the timer and
the supervisor are off or paused:
- the numeric settings in `config.toml`;
- today's vendor run counters;
- cooldown files;
- the properties of `baton.timer` and `baton-serve.service` (a host without the
  latter reports 0 for `baton_serve_enabled`, `_active` and
  `_active_since_seconds`);
- `serve.json` (`baton_serve_heartbeat_seconds` and
  `baton_serve_running_children`, NaN when the file is absent or unreadable);
- the repository locks (`baton_lock_held` is 1 when any is held);
- GitHub's `rate_limit` for `core` and `graphql`, once per GitHub App installation
  the config serves (`installation="none"` without an App):
  `baton_github_ratelimit_limit`, `_remaining` and `_reset_seconds`. A failed probe
  gives NaN for that installation and leaves `baton_state_collect_success` as it is.

The future no-tick alert takes its baseline from the `active_since` gauge of
whichever unit is active, the timer or the supervisor.

### Quota

`baton_quota_*` gauges are labelled by `agent`. Window data also carries
`window="five_hour|seven_day"`.
- **`used_ratio`, `remaining_ratio`:** account usage and balance, 0–1.
- **`runner_cap_ratio`, `runner_headroom_ratio`:** the configured cap and
  `max(cap - used, 0)`, in account-quota units.
- **`resets_at_seconds`, `observed_at_seconds`:** the provider's reset time and
  the last observation of that window.
- **`window_state`:**

  | Value | State |
  | --- | --- |
  | 0 | Unknown |
  | 1 | Fresh |
  | 2 | Stale |
  | 3 | Reset pending |
  | 4 | Unsupported |
  | 5 | Invalid |

  A stale balance keeps its last observation. The other states that aren't
  Fresh give NaN.
- **`gate`** (per agent):

  | Value | Gate |
  | --- | --- |
  | 0 | Unknown |
  | 1 | Within quota |
  | 2 | 5h limit |
  | 3 | Weekly limit |
  | 4 | Cooldown |

  "Within quota" needs fresh data. The gate is an observation, not a prediction
  of dispatch.

`baton.quota record` stamps each window it actually receives. Partial updates
leave the other windows alone, and a failed probe refreshes nothing.

`baton_credential_state` and `baton_credential_observed_at_seconds` are labelled
by `agent`:

| Value | State |
| --- | --- |
| 0 | Unknown |
| 1 | OK |
| 2 | Authentication expired |
| 3 | Probe failed |
| 4 | Stale |
| 5 | Invalid |

An authentication failure stays until a later probe or run succeeds. Any other
state goes Stale after 24 hours without a check.

### Activity

`baton_running_by_agent{agent}` counts live, reconciled invocations.
`baton_current_execution_started_seconds` exists only while a run is live. It is
labelled with agent, role, stage, repo, issue, PR and run ID.

`baton_activity_in_interval{agent}` is 1 when an invocation overlapped the
preceding successful observation interval, including one that started and ended
between two polls. `baton_activity_observed_at_seconds` tracks successful
observations.

**Unknown, never Idle:** a failed read, stale data, or an interval over 150 s.

**Block edges** are approximate, so use run summaries for exact times.

`baton_active_seconds_total{agent}` is a counter of seconds during which at least
one invocation of that agent was running. Overlapping invocations of one agent
count once. `rate()` over it gives the busy fraction per bucket, so a 5 s run and
a fully busy minute look different, and the value stays an average when zooming
out. The counter keeps its own boundary in `$STATE/telemetry/active-seconds.json`:
- a first observation, a failed read or a gap over 150 s adds nothing, so busy
  time inside an outage is missed rather than guessed;
- a failed read emits no sample and does not advance the boundary;
- a corrupt file restarts the counter at zero, which `rate()` treats as a reset.

`baton_tokens_total{agent,type}` counts tokens per agent and type (`input`,
`cache_read`, `output`, `reasoning`, and so on). A running run's usage is read live
from its vendor log (Antigravity first) and a finished run is reconciled once
against its final usage. `baton_tokens_reconcile_mismatch_total{agent}` counts runs
whose final usage came out lower than what was already counted. State is in
`$STATE/telemetry/tokens.json`:
- a first observation, a missing or corrupt file sets a new baseline and counts
  nothing; only runs started at or after the baseline count, so `rate()` sees a reset;
- a failed ledger read or an unreadable runner config changes and writes nothing,
  and the stored totals are emitted again;
- a lower final value subtracts nothing; the run adds one mismatch instead;
- a resumed Antigravity run counts only its own log, not the cumulative result.

`baton_tokens_reconciled_total{agent}` is the part of `baton_tokens_total` that was
added at reconciliation rather than live, summed over all token types (no `type`
label). It is kept for every agent, so a vendor whose tokens mostly arrive this way
has a broken or missing live parser: alert on its ratio to
`sum by (agent) (baton_tokens_total)`. An older `tokens.json` without the key keeps
its totals and starts this counter at 0. Two caveats for the alert:
- an agent without a live hook is always 100% reconciled, so scope the alert to
  live-capable agents;
- a run first seen already finished (shorter than the collect interval, or `serve`
  restarted mid-run) is wholly reconciled, so compare over a window of hours to
  average out short runs.

**What it covers:** "Running" includes waiting for tools or the network. CLI runs
started outside the runner aren't counted.

**Backfill:** missed samples are not backfilled.

## Claude Code metrics

`baton.dispatch` sets Claude Code's exporter variables on the CLI child only,
and only for an instrumented run (`Telemetry.child_env` in `baton/hooks.py`):
- metrics go to `otlp`;
- logs and traces are `none`;
- the session ID, account UUID and version are off.

- **Series kept:** `claude_code.{token.usage, cost.usage, session.count,
  lines_of_code.count, commit.count, pull_request.count, active_time.total}`.
  Prometheus names end in `_total`.
- **Labels:**
  - **Datapoint labels kept:** `type`, `model` (`claude-<family>-<version>`
    only) and `query_source` (`main|subagent|auxiliary`). Everything else,
    including `session.id`, `user.*` and `organization.id`, is dropped on the
    host.
  - **Resource labels:** `service.name=claude-code`,
    `host.name=<BATON_TELEMETRY_HOST>`, `agent=claude`.
- **Delta to cumulative:** delta temporality is converted to cumulative before
  remote write.
- **Cost:** `cost.usage` is Claude Code's estimate at API list prices. Under a
  subscription it is a ratio, not a bill.
- **Logs and traces** stay off until their content gets the review Codex's got.

## Grok metrics

`baton.dispatch` sets Grok's exporter variables on the CLI child only, and
only for an instrumented run (`Telemetry.child_env` in `baton/hooks.py`).
`grok_cli.run` passes `Request.env` through and then forces the GitHub
restrictions, so a secret override cannot restore `GH_TOKEN`. A launch with
telemetry off, and a Grok process started outside Baton, does not set these:

- `GROK_EXTERNAL_OTEL=1` (required; the exporter stays off without it);
- `OTEL_METRICS_EXPORTER=otlp`, logs and traces `none`;
- `OTEL_EXPORTER_OTLP_METRICS_PROTOCOL=http/protobuf`;
- `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=http://127.0.0.1:4321/v1/metrics`;
- `OTEL_METRIC_EXPORT_INTERVAL=1000` (1 s);
- `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta`;
- `OTEL_METRICS_INCLUDE_SESSION_ID=0`, because each delta is an independent increment.

The [Grok external OpenTelemetry guide](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/24-monitoring-usage.md) documents delta as the default temporality and an explicit preference setting. On SER8, Grok 1.0.116 (`d45bc0d81417`) exported monotonic delta token sums in two overlapping authenticated one-turn runs, using a temporary loopback receiver with no remote forwarding. Both producers were distinct.

- **Series kept:** `grok_code.token.usage` only. Prometheus names it
  `grok_code_token_usage_total`. Other `grok_code.*` series are dropped.
- **Labels kept:** datapoint `type` and `model`, plus resource
  `service.name=grok-cli`, `host.name=<BATON_TELEMETRY_HOST>`, `agent=grok`.
  The Prometheus exporter also sets `job` from `service.name`.
  `type` is `input`, `output`, `cache_read`, `reasoning` or `cache_creation`.
  `model` is the allowlist `grok-4.7` or `grok-4.6-build`. A name that only
  matches a family pattern, such as `grok-CustomerAccount123`, is dropped.
  Session, user, organization, team, deployment and account attributes,
  scope metadata, descriptions, units and exemplars are removed.
- **Category semantics,** from the exporter source and the SER8 fixture:
  both runs exported 19,097 `input` and 10,112 `cache_read`; their final
  result reported 8,985 uncached input and 10,112 cache-read tokens. Native
  `output` matched final result output (24 and 30), and native `reasoning`
  was 23 and 29 respectively. The zero cache-write category was omitted.
  These counts establish the following mapping:
  - `input` is `prompt_tokens`, the full prompt: uncached input, cache reads
    and cache writes
    (`TokenUsage` in `xai-grok-sampling-types` `conversation.rs`).
  - `cache_read` is the cache-hit subset of that prompt. Consumption
    subtracts it. A missing `cache_read` sample means zero when `input` or
    `output` is present, because the exporter omits zero counts.
  - `cache_creation` is the cache-write subset, already inside `input`. It
    stays its own series and is not added again.
  - `output` is `completion_tokens`, which includes reasoning
    (`upload/trace.rs`: output tokens include reasoning). `reasoning` is that
    subset and is not added on top of `output`.
  - Consumption is `(input - cache_read) + output`. Summing the category
    series double-counts.
- **One collector counter per model and type.** The receiver accepts only
  monotonic delta sums. Cumulative and unspecified temporality, gauges,
  histograms and unknown labels are discarded before aggregation. All valid
  deltas contribute once per delivery, including repeated deltas. Identity is
  removed before any stateful component; distinct producers need no counter
  tracking. A common timestamp is used before a single 100 ms bounded batch;
  the normalized resource/scope/metric groups are compacted, summed, and
  then stamped with the collector clock. Delayed or overlapping
  producer timestamps do not affect the counter.
- **State limits.** Two reviewed models and five categories admit at most ten
  streams per collector, and `max_streams = 10` enforces that bound. Idle
  streams expire after 24 h. A collector restart resets the host counter;
  Prometheus `rate()` handles counter resets. No per-producer state is kept.
- **Deployment check.** On the runner host, confirm the authenticated Grok
  binary's kind, temporality, labels and category semantics against
  this section, with captures kept local. See the issue's before-release note.

## Dashboard

`grafana/dashboard.json` takes its host and its Prometheus, Loki and Tempo data
sources from variables. Series recorded before the Cursor-to-Grok rename carry
`agent="cursor"` and appear as a separate line.

**Top panels:** Agent activity, Agent busy fraction, Retrospective activity and Quota
balances by provider precede Current executions. Agent activity shows whether any run
overlapped each bucket; Agent busy fraction shows how much of the bucket was busy. Activity and current executions ignore the Agent and Role
filters so a filter cannot hide an active agent. Introductory operational notes live in
the dashboard JSON description rather than a visible text panel.

**Tokens:** `Tokens · last hour`, `Tokens · 24h` and `Tokens · 7d` stay on the
ledger (`baton_tokens_total`) for every vendor, including Grok, so a window that
crosses the native rollout still has history. `Token rate by vendor` uses native
Grok consumption and ledger counters for other vendors. `Token rate by type` does
the same and keeps the Agent filter. Neither adds Grok's ledger series next to
native Grok. Native consumption is `(input - cache_read) + output`; the category
series overlap, so they are not a sum. Native input or output has to be
present. Reasoning-only or cache-read-only samples are a gap: the vendor chart
shows `native unavailable`, and a type chart whose Agent filter includes Grok
becomes unavailable instead of a partial total. `Grok token rate by
model` is that consumption per model. `Grok token rate by type` shows the
categories, with cache reads on the right axis.

`baton_retrospective_running` samples the independent worker's default
`STATE/retrospectives/worker.lock`: 1 while checking completed tasks or analyzing one,
0 when idle. The collector only opens an existing lock and uses nonblocking flock;
a leftover file is idle and read failures are unknown. It does not contend with the
workload lock or register retrospective calls as workload invocations.
`baton_retrospective_observed_at_seconds` supplies freshness. The color-only timeline
uses roughly minute samples. `baton_retrospective_activity_in_interval` also reads
completed attempt timestamps to retain analyses between polls; brief checks may be
missed. First observations and gaps over 150 seconds have unknown interval coverage.
Range aggregation preserves sampled work when zooming out. Custom `--work-state`
locations are outside this host-service view.

**Task tables:**
- they span every vendor;
- they show the latest 500 matching records in Loki;
- a task ID links to Loki Explore, a task's Trace to its Tempo trace, and a run's
  trace ID to Tempo.

**Quota overview:** it is per provider and shows:
- account balance;
- weekly headroom in percentage points;
- resets and window states;
- Data age: the oldest required authentication/5h/weekly observation; unsupported
  Grok 5h is excluded, and missing or invalid required timestamps are Unknown.
  The underlying timestamps remain separate.

## Tests

`tests/telemetry/` (see its README) runs offline. The real-Alloy tests are
found via `ALLOY_BIN`, then `alloy`, then `grafana-alloy` on PATH; without
one they skip locally but fail when `CI` is set (CI installs pinned Alloy 1.20.1). They plant a marker in every
place content could hide, and assert three things:
- the marker reaches neither an exporter nor Alloy's diagnostics;
- trace parents and run IDs survive;
- metrics lose their high-cardinality IDs.
