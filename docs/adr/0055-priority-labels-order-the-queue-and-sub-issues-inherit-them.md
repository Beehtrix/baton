---
status: proposed
---

# Priority labels order the queue, sub-issues inherit them, and P0 preempts

Labels `P0`–`P3` on the target repository's issues order each repository's candidates by
(priority, issue number). A parent's `ready-for-agent` reaches its sub-issues at every depth
(ADR 0051), but its priority did not: an unlabelled sub-issue ranked after `P3`, so the owner had
to label each sub-issue of a `P1` parent by hand (wiloon/enx#1881 and #1888, 2026-12-13). This
ADR supersedes ADR 0010 and restates its rules.

We decide (#1046):

1. **An issue's priority** is its own `P0`–`P3` label, the highest of several. A sub-issue without
   one takes the priority of its nearest ancestor on the path its authorization was inherited
   through (ADR 0051) that has one. An issue with neither ranks after `P3`. The owner can still
   rank one sub-issue apart from its parent by labelling it.
2. **Priority never makes an issue a candidate.** Only the owner's `ready-for-agent` does, directly
   or inherited, also for a scan finding, which waits for that label after its verdict.
3. **`P0` is for urgent bugs** that must be handled at once. A `P0` candidate, inherited or its own,
   starts before the resumed work of lower-priority issues and is not limited by
   `max_pending_prs`. Open `P0` PRs count toward the cap like any other. Nothing running is
   interrupted, and blockers, owner authorization and vendor quota apply to `P0` as to any issue.
4. **Every place that ranks or reports priority uses this effective priority**: new candidates,
   in-flight work, and the `P0` checks.

Across repositories under `baton serve`, the supervisor orders ready work globally (ADR 0012). A
run by hand on one issue or PR has no `P0` step.

Why not copy the parent's label onto each sub-issue at pickup: that writes labels the owner did
not apply, and they go stale when the parent's priority changes.
