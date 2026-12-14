---
status: accepted (amended by ADR-0032)
---

# The pipeline gates the merge, the owner gates the release

The owner wants the queue to run unattended: issues are built, tested and merged overnight, and
the owner looks at the result on HomeLab the next day, opening issues for what is wrong. Today the
pipeline stops for the owner far more often than a decision needs. On one day (2026-12-03, ENX):

- enx#1481 ran out of review rounds with one Must fix left: a test counted a debug log line
  instead of spying on `unmount()`. A test-quality point, not an owner decision.
- enx#1473 had a passing code review but no screenshots, because the fix run could not start
  Playwright. A runner problem, not an owner decision.
- enx#1203 stays open as `partial` with `ready-for-agent`, because its last acceptance item is a
  real OAuth and extension sign-in that no agent can perform. The queue can pick it up again
  and find nothing to build.

ADR 0006 (after #95) keeps every manual check the screenshot review cannot verify in front of the
owner *before* the merge. That makes the owner the merge gate for most UI work.

We follow Ship / Show / Ask (Rouan Wilsenach, martinfowler.com, 2021): review is not a merge
requirement; "Show" merges once the automated checks pass and collects feedback afterwards. The
automated checks here are CI, e2e, the code review and the screenshot review. The owner's gate
moves to the release, which is already owner-only (ENX deploys production on a `v*` tag, while a
merge only deploys HomeLab, ADR-064 there).

Decision:

1. **Non-blocking review points do not hand off.** Each Must fix carries a class. `test` (test
   quality or coverage), `evidence` (missing or insufficient screenshots or proof) and `ui`
   (appearance, layout or copy) are non-blocking; every other class, and an item without a class,
   is blocking. When a review loop reaches `review_limit` and every open Must fix is
   non-blocking, the runner merges the PR, provided CI is green, instead of handing it off or
   asking the advisor for an extra round. Each open item becomes a follow-up issue linked to the
   PR. Blocking items keep today's path (advisor, then `review_limit` hand-off). Security,
   payments, data loss or migration, and a changed decision are always blocking.
2. **Unverified checks wait after the merge, not before.** This amends ADR 0006's rule that a
   check the screenshot review leaves `owner` sends the PR to `ready-for-human`. Such checks,
   and design findings still open when the rounds run out, no longer block the merge. After the
   merge the runner files them as one `needs-verify` issue per PR, listing each check with the
   PR and its screenshots. The runner never dispatches a `needs-verify` issue; open ones form
   the owner's verification queue.
3. **An item only a human can verify does not keep an issue partial.** When every acceptance
   item an agent can meet is met, the PR is `complete` and closes the issue; acceptance that
   needs real credentials, a third-party account or a person's judgement goes into the PR's
   `## Checks to verify` and so into the queue.
4. **A daily digest.** Once a day the runner sends the owner, on Telegram, what merged since
   the last digest: each PR with its screenshots, the `needs-verify` issues it opened and the
   follow-ups it filed.
5. **The release stays the owner's.** A repository keeps `main` releasable: a change the owner
   has not seen is either behind a switch or not yet tagged. The runner never creates a release
   tag.

The rest of ADR 0006 stays in force: a check the screenshot review verifies needs no second look,
and a `broken` check is still a Must fix.

Cost, accepted: a problem the queue lets through is found a day later and takes another issue to
fix, and the larger the night's batch, the harder it is to tell which PR caused it. Issues stay
small, and blocking classes still stop for the owner.
