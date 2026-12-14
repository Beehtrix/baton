---
status: accepted (amended by ADR-0023, ADR-0024, ADR-0028)
---

# Recovery steps journal their intent and reconcile with the worktree on replay

The runner can stop at any point, and a step that touches the outside world (a vendor run that
edits the worktree, `git reset --hard`, writing a patch, counting contributions) cannot be made
atomic with the record that says it happened. Each worker so far invents its own checkpoint file
and stage order (`pr-opening-*`, `dev-interrupted-*`, the conflict-fix merge and publish state),
and review keeps finding new crash windows in them: PR #479 (ADR 0015 for the fix worker), which
added a `fix-interrupted-*` checkpoint and is unmerged, reached its review limit on a redo
restarted without a recorded outcome, a patch path lost after the reset, and contributions counted
twice when its `retire` step was replayed.

We put these rules in one shared recovery-step module that every worker uses, instead of
per-worker checkpoints:

1. **Intent before effect.** Before a side effect the step records what it is about to do; after
   it, the outcome. A record with an intent and no outcome means "may have happened".
2. **Reconcile on replay.** A step resumed after a stop decides from the actual state (tree clean
   or dirty, HEAD, the patch file on disk), not from the record alone, so running it twice is
   safe. A "may have happened" that cannot be settled this way hands off to the owner, the way
   ADR 0015 hands off a failed clean check.
3. **Keyed accounting.** Totals derived from a step (contribution commit ranges, spent budgets)
   are stored keyed by what they count, so a replay adds nothing.

Storage stays the existing JSON state files written through `statefile` (durable whole-file
replace, one short lock), behind the module's interface. We considered SQLite: its transactions
cover several records at once, but no database can cover a git reset or a vendor's edits, which
is where the crash windows are, and `statefile` already makes each record atomic. If a step later
has to change several records together, or state needs querying across items, the module's
storage can move to SQLite without changing the workers.

ADR 0023 amends rule 2 for the discard of an interrupted run, in every worker that uses it: it is
not continued after a stop.
ADR 0024 amends its scope: PR opening and the conflict fix keep their own records.
ADR 0028 moves new scheduler state to SQLite; the records behind this module stay in files for now.
