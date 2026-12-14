---
status: accepted (amended by ADR-0023, ADR-0025, ADR-0052)
---

# An interrupted run resumes once, then redoes with another vendor

A dev, fix or spec-revision run sometimes stops halfway: the vendor CLI exits, after its own
retries, without writing its result line, and leaves uncommitted edits. Until now the dirty
worktree blocked every retry, so one network blip (PR #429) handed the task to the owner.

This ADR amends ADR 0008, where the conflict fix was the one rule recovery that runs an agent.
Recovering an interrupted run is a second such rule, for this one reason only:

1. Resume the same vendor, model and CLI session once, after a short wait. Only that session
   knows what it already changed. The session is the one the interrupted run's own log names,
   never the CLI's "latest" session, which a concurrent run may own (ADR 0013).
2. If the resume is impossible or is interrupted too, keep every commit, save the uncommitted
   part as a patch for the record, and reset the worktree to the last commit. The runner never
   commits an agent's half-done edit, because it is unverified.
3. Redo the step once with another vendor, chosen by that step's normal rules with the
   interrupted vendor excluded.
4. If that run is interrupted too, hand off to the owner without an advisor call. Two vendors
   failing the same way points to the system (network, host), and further rotation only burns
   quota.

An interruption is a run whose CLI actually ran and ended without a result line, not a
deferral, a login or quota stop, or the runner's own time or budget limit. The resume runs on
the model the interrupted CLI ran, as exactly one CLI run with no model fallback. The permission
denial retry and this resume share one same-vendor second attempt per step: a resume, or any
run classified as interrupted, gets no denial retry. The interrupted vendor is ineligible for
the redo on every path, including a same-vendor, different-model fallback. An
interrupted run that left no uncommitted edits has nothing to save; it goes on to the redo.
If saving the patch, the reset or the clean check fails, the runner hands off instead of
redoing, so no agent ever starts on a tree the runner could not verify. If no other vendor is
eligible for the step at all, the runner hands off; if one is eligible but not free right now,
the item waits for it and keeps its place in this sequence across ticks; waiting never starts
it over. A redo that stops on quota, busy or login is not an interruption and does not spend
the redo, but its uncommitted edits are saved and reset as in step 2 before the item waits, so
no tick starts on a tree it did not leave clean.

The bound is this ADR's own, approved by the owner on 2026-11-30: one same-session resume and
one run by another vendor per interruption, then the existing handoff. It is a rule, not an
advisor decision point, so ADR 0008's terms for enabling a decision point live do not apply.
A run that does write its own result line, success or failure, keeps today's path, including
its decision point and the existing advisor policy: one advisor action per reason and episode
(ADR 0014).

ADR 0023 amends step 2: the uncommitted part is saved as a Git backup, and the patch is an
export of it.

ADR 0025 amends steps 3 and 4 for fix runs: an interrupted fix run is resumed once, then
discarded and handed off, never redone by another vendor.

ADR 0052 amends step 1: when the interruption is a transient failure, the same-session resume is
attempted up to three times, after 60 seconds, 5 minutes and 15 minutes.
