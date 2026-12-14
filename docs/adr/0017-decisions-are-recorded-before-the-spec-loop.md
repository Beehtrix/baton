---
status: accepted (amended by ADR-0038)
---

# Decisions are recorded before the spec loop, which revises the issue

ADRs hold only the decision; the implementation spec lives in the issue body, which stays
editable. The spec loop still let its reviser rewrite `proposed` ADRs and draft new ones on the ADR
branch, so decisions grew inside unattended rounds. On 2026-11-30 three sibling issues of one
design added to the same `proposed` ADR in parallel, and their ADR PRs conflicted at the same lines
and waited for the owner. #433 proposed teaching the runner to merge such conflicts itself; we
remove the cause instead.

A decision is recorded when the owner writes the issue: its ADR merges before the issue gets
`ready-for-agent`, and one design keeps one ADR rather than one per issue. In the spec loop the
reviser revises the issue body. It may fix an ADR's wording, facts and links, at any status, but
does not add an ADR or change a decision. A review point that needs a decision belonging in an ADR
(hard to reverse, surprising without context, a real trade-off) that no ADR records, or a change to
an ADR's decision, goes straight to the owner with the proposed decision in a few sentences, and
the owner merges the ADR. Implementation choices that existing guidance or code settles stay with
the reviser.

Spec-loop ADR PRs now carry only small fixes, so a conflicting one keeps ADR 0008's handoff to the
owner instead of an automatic merge recovery.

ADR 0038 amends the ordering rule: an issue blocked by an open decision issue may get
`ready-for-agent` before the ADR merges, and the runner starts it once the ADR PR closes the decision
issue.
