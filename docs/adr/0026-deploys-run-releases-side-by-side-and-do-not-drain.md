---
status: accepted (amended by ADR-0030)
---

# Deploys run releases side by side and do not drain

Every deploy drains today: `baton.maintenance on --wait` starts no new work in any repository until
every running item has finished, for up to two hours. Then the new tag is checked out in place and
the supervisor restarted (ADR 0003, ADR 0011). The drain exists because children run from the
checkout the deploy replaces and read files from it during a run. The v0.1.107 deploy on
2026-12-03 held every repository for about 12 minutes. Several items per repository (ADR 0027)
means more running work to wait for and more deploys. The owner's rule (2026-12-03): no deploy may
stall the pipeline.

Decision:

1. **Each release is installed in its own directory** with its own environment, and a `current`
   link is switched atomically once the release's code has validated the configuration. New
   processes start from `current`. A running child finishes on the release it started with.
2. **A deploy restarts only the supervisor.** Children do not belong to its lifetime, so the
   supervisor exits without waiting. The new one skips work whose locks are still held, as after
   any restart.
3. **Two releases share the state for a while, so each must read what the other writes.** New
   fields are optional, and unknown fields are ignored and kept. A format change takes two releases:
   the first reads both formats, the second writes the new one. A rollback is the same switch the
   other way. A database schema follows the same rule (ADR 0028).
4. **A release that cannot meet rule 3 says so** in the repository at its tag. That deploy alone
   drains, as today.

Maintenance mode stays for host work, migrations that need it, and releases that ask for a drain.
It is no longer part of an ordinary deploy. This amends ADR 0003 (a drain before every deploy) and
ADR 0011 (a supervisor stop waits for its children).

ADR 0030 amends rules 3 and 4: at most two releases run at once, releases are deployed in order, and a draining release is a one-way door with a rollback floor.
