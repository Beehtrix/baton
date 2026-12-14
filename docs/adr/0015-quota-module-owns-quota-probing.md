---
status: accepted (amended by ADR-0049)
---

# The quota module owns quota probing; selection only reads status-tagged readings

Vendor selection used to probe vendors with stale observations before choosing, and it raised when a
saved observation was malformed, so each caller grew its own fallback. A pick could wait on vendor
CLIs and APIs and fail the way they do.

We decide:

- **Only the quota module talks to vendors about quota.** Its passive collection reads quota from a
  run's output, and the quota worker probes. Selection performs no synchronous probe. The ADR 0002
  same-vendor deferral still applies: a stale reading that blocks a same-vendor review is a short
  block, and the pick waits for the worker.
- **Reads never raise.** For each vendor the quota module returns a validated reading and a status:
  `fresh`, `stale`, `invalid` or `unknown`. Selection ranks on the latest reading even when it is
  stale, and ranks `invalid` and `unknown` as on pace. A real limit shows up at run time, and the
  existing cooldown handles it.
- **Only the adapter's required windows exist.** Baton records and validates only each adapter's
  `QUOTA_WINDOWS` and ignores any other window a vendor reports, such as Claude's overage window.
- **Automatic API probes are timer-driven.** Cursor and agy report no quota in their run output, so
  baton no longer calls their quota API after a run. On each quota-worker tick, it probes them once
  the last attempt is at least a configured minimum age (default 10 minutes), whether or not the
  pipeline is busy; failure backoff still applies until a probe succeeds. The manual refresh command
  stays. Claude and Codex keep passive collection, and the worker probes them only when their
  readings are stale.

ADR 0049 amends the stale-reading rule: once a probe could not refresh a stale reading, a saved week
at the cap that resets beyond the same-vendor wait is a long block.
