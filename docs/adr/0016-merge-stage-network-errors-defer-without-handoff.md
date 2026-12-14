---
status: superseded by ADR-0033
---

# Merge-stage network errors defer without a handoff

A GitHub call in the merge stage sometimes fails in transit: a timeout, a TLS or DNS failure, a
reset connection, an HTTP 5xx or a secondary rate limit. Until now such a failure handed the task
to the owner once the bounded replay of ADR 0008 ran out, or at once on most merge paths. In #435 a
TLS handshake timeout on one read sent an ADR PR to the owner, who only updated and merged it.
A failed call is a structured fact that needs no judgement (owner, 2026-12-01, #453).

This ADR amends ADR 0008. When a merge-stage GitHub or `git fetch` call fails with a network error,
on an implementation PR or an accepted spec's ADR PR, the runner retries it a few times within the
tick, then abandons the attempt and defers the item. The merge stage includes the reads a saved
merge checkpoint makes before reaching the merge code (the PR or issue state). A network error
never hands off and has no attempt limit. After a long outage the runner sends one notification
that GitHub is unreachable from the host; the outage ends only when a merge step ends in something
other than a network deferral, so a read that succeeds before a failing merge call doesn't end it. Every other merge failure (a conflict, CI not green, a changed head, exhausted
branch updates, a permission error, any non-network error) keeps its handoff.

A later tick restarts the merge step from the top; it never resumes mid-step, so no new resume
state is saved (owner, 2026-12-01). It reads the PR state and head first. A PR already merged at
the approved or accepted head, or at a head the existing update verification accepts, counts as merged, and the
runner continues with what follows the merge; a PR merged at any other head goes to the owner. An
open PR goes through today's merge flow with every
gate, including the saved branch update record and its deadline. Anything else hands off as
today, so an update that landed before the error on an implementation PR, or whose saved deadline
passed during the outage, still reaches the owner.

Related: #453, #435, #151.
