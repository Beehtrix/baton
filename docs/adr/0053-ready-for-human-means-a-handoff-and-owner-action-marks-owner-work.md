---
status: accepted
---

# `ready-for-human` means a handoff, and `owner-action` marks the owner's own work

`ready-for-human` carries two meanings in the repositories baton runs. It marks a **handoff**:
baton stopped work on an issue or PR, and removing the label resumes it. It also marks the
**owner's own work**, which no agent can do: the "Before the next release" lists `after_merge`
files, release checklists, and tasks such as a Stripe upgrade or exploratory testing before a
release. On 2026-12-12, `wiloon/baton` had 10 handoffs and 14 owner lists under the label, and
`wiloon/enx` had 1 handoff and 18 owner tasks. A label filter, the owner's bookmark included,
cannot tell them apart, so the owner opens each issue to find out whether the pipeline waits on
it.

We decide (#899):

1. **`ready-for-human` means a handoff and nothing else.** Only the runner adds it, when it stops
   a task. Removing it resumes the task, as today.
2. **`owner-action` marks work only the owner does.** The runner files its owner-action lists with
   `owner-action`, and the owner labels their own tasks with it. It is a hold label like
   `needs-verify` and `decision`: the runner never dispatches an issue that carries it, and it
   pauses every sub-issue below it. The runner never adds it to a task it stopped and never
   removes it; the owner closes the issue when the work is done.
3. **Closed issues keep their labels.** A label on a closed issue means nothing to the runner,
   and nobody clears it.

Why a label and not a view (a command that lists issues whose latest baton comment is a
handoff): the owner works from GitHub's own label filters and bookmarks, and those stay
ambiguous with a view.
