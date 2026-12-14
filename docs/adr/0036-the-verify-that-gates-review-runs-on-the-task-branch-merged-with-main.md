---
status: accepted (amended by ADR-0041)
---

# The verify that gates review runs on the task branch merged with main

Local verify runs on the task branch alone, but GitHub CI checks the branch merged with `main`. A
branch that no longer fits a newer `main` without a textual conflict, such as a new caller of a
function whose signature the branch changed, therefore passes local verify and review and fails
only at the merge step, which hands it off (baton #470, enx #1534).

Before the verify that gates review, in the dev round and in the review loop's fix round of a PR
whose target is `main`, the runner merges the pinned `origin/main` into the task branch and runs
that verify, and takes the round's screenshots, on the merged tree. If the verify passes, the
runner resets the branch to its pre-merge head: the merge served only as an integration tree, and
the published branch holds the task's own commits. If it fails, the runner keeps the merge commit
and repairs on top of it within the round's existing verification-repair budget; the merge commit
is published with the repair, and the repair goes through review like any other change. A textual
conflict is not resolved here: the merge is undone and the conflict stays for the merge step's
conflict fix (ADR 0008). Fix rounds started by the merge step itself (the CI repair of ADR 0019,
the conflict fix) never merge `main`; there only the merge step brings in a newer base.

This follows the common practice of testing the merge result without changing the branch, as
GitHub's pull request merge ref and merge queues do, and of bringing the base into a branch only
when a change needs it: a failure found on the merged tree can be repaired only on a branch that
contains `main`. A kept merge commit never reaches `main`, because pull requests are squash-merged
(ADR 0037).

Related: #634, #622, #471.

ADR 0041 amends the repair rule: a verify whose only failures are tests already failing the same way
on the pinned base proceeds without repair, with those failures filed as bugs, and stops with
`main_broken` when only flaky base results remain or the checks cannot be shown complete.
