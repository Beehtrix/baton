---
status: superseded by ADR-0043
---

# Spec review splits a large issue into native sub-issues that inherit its authorization

An issue too large for one reviewable PR is cut today by the dev agent at roughly 600 changed
lines and finished over several `partial` PRs: the implementer picks the cut while coding, nothing
reviews it, and the pieces are invisible on GitHub until their PRs appear (#272). A larger route
tier (ADR 0009, #312) alone would only buy a more expensive model for the same unreviewable PR.

We split at planning time instead. Spec review, which already reads the issue, its ADRs and main,
may answer `SPEC: split`; another vendor reviews the proposed split before anything is created
(the usual distinct-model fallback applies, so the step never stalls). The runner then creates
GitHub-native sub-issues with "blocked by" dependencies and posts the plan. The parent becomes a
tracking issue: it is never dispatched to dev, and it closes when its last sub-issue closes.
Sub-issues get no full spec review and are never split again; before dev each gets one light check
for facts that went stale on main. Work that can't be cut into independently shippable pieces is
not split; if it is hard or high-risk it gets the `heavy` tier (ADR 0009).

A sub-issue the runner created under a parent whose `ready-for-agent` the owner applied is
authorized without its own owner label event. The runner must prove both facts (its own creation
record and the owner's label event on the parent); a sub-issue anyone else attaches to the parent
inherits nothing, and removing the parent's label stops sub-issues that have not started. Labelling
every piece by hand would put the owner back in the loop for work already approved as a whole.
Because this widens what counts as authorization, the code that decides it is an owner-review
path, like `bin/guard.sh` and `credentials.py`.

ADR 0021 amends the parent and inheritance rules: a parent of any origin waits until its sub-issues
are closed and then gets a closing check instead of being closed by the runner, and sub-issues the
owner created inherit the parent's authorization too.
