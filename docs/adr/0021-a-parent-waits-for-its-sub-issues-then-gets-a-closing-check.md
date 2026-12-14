---
status: accepted (amended by ADR-0043, ADR-0051)
---

# A parent issue waits for its sub-issues, then gets a closing check

This ADR amends two rules of ADR 0020: what happens to a parent issue, and which sub-issues inherit
the parent's authorization. ADR 0020 made only runner-split parents tracking issues that the runner
closes itself, and let only runner-created sub-issues inherit. But the owner also splits issues by
hand (#272 was split that way), a parent whose sub-issues all close as not planned never met ADR
0020's close rule, and nothing checked that the pieces together delivered what the parent asked
for. One rule for every parent covers all three (owner, 2026-12-03).

An issue with at least one open native sub-issue is not dispatched, whoever split it. Once every
sub-issue is closed, for any reason, the parent is dispatched like any other issue (the open count
is checked again at dispatch), and its run is a closing check, not development. The agent compares
the parent with what its sub-issues delivered and does one of three things: closes the parent with
a summary comment; opens a new sub-issue for work that remains, which goes through the whole
pipeline while the parent waits again; or hands the parent to the owner with `ready-for-human`. The
closing check never writes code, so a split cannot fold back into one large PR. If no sub-issue
completed, it implements nothing either way: it closes the parent as not planned when the record
shows the work was dropped, and otherwise hands it off.

The owner's `ready-for-agent` on a parent authorizes each of its sub-issues created by the owner or
by the runner (proved by the runner's own creation record). A sub-issue created by anyone else
inherits nothing and needs the owner's own label. Removing the parent's label stops sub-issues that
have not started; a sub-issue's own owner label still authorizes it as before. Only the owner ever
applies `ready-for-agent`; the runner never does. The deciding code is an owner-review path
(`baton/inherit.py`).

ADR 0051 replaces the inheritance paragraph above: it states which sub-issues inherit, at every depth, and what proves the owner created one.
