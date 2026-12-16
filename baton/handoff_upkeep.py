"""The handoff upkeep step (ADR 0048, #877): a PR handed to the owner as owner_review_paths that conflicts
with its base gets the conflict fix, one review of the merge commit, a CI read and one owner-facing comment.
It never merges the PR and never touches its labels.

The state file owner-upkeep-<pr> records the stage reached (review, ci, comment) before each effect, so a
restart repeats neither the fix, the review nor the CI read (ADR 0022)."""
import json
from pathlib import Path

from . import conflict_fix, handoff, merge, notify, pr as pr_helpers, review, statefile

CI_MINUTES = 45
TIMED_OUT_RC = 124   # ci.green's return code for a timeout


def state_path(state, pr):
    return Path(state, f"owner-upkeep-{pr}")


def saved_prs(state):
    """The PR numbers that have an upkeep state file."""
    names = (path.name.removeprefix("owner-upkeep-") for path in Path(state).glob("owner-upkeep-*"))
    return sorted((name for name in names if name.isdecimal()), key=int)


def drop(env, pr):
    state_path(str(env.dirs.state), pr).unlink(missing_ok=True)


def publish_record(state, pr, key):
    """KEY of PR's saved conflict publish record; "" when there is none."""
    try:
        return json.loads(conflict_fix.publish_state(state, pr).read_text())[key]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def run(env, hooks, pr, head, prepare):
    """One upkeep run for PR, handed off at HEAD ("" when only a saved state is resumed). PREPARE(expected) gives
    the PR worktree on its branch (at EXPECTED when given), or None. A recorded conflict merge can reach the
    fixer for recovery with its worktree intact. Deferred when the run is not finished and must be repeated."""
    state = str(env.dirs.state)
    path = state_path(state, pr)
    saved = read(path)
    if saved is None:
        saved = fix(env, hooks, pr, head, prepare, path)
        if saved is None:
            return
    advance(env, hooks, pr, path, saved, prepare)


def read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def fix(env, hooks, pr, head, prepare, path):
    """The conflict fix; the new state when a merge commit is at the remote, else None."""
    state = str(env.dirs.state)
    if (wt := prepare(head)) is None:
        return None
    merger = merge.Merger(env, hooks, pr)
    merger.approved_head = merger.merge_head = head
    again = conflict_fix.run_handed_off(merger, wt)
    if not isinstance(again, conflict_fix.ReviewAgain):
        return None
    saved = dict(pre_head=again.pre_head, merge_head=again.merge_head, base_head=publish_record(state, pr, "base_head"),
                 fixer=again.fixer, stage="review")
    statefile.replace(path, json.dumps(saved))
    conflict_fix.publish_state(state, pr).unlink(missing_ok=True)
    return saved


def advance(env, hooks, pr, path, saved, prepare):
    """Continue from the saved stage to the confirmed comment."""
    merge_head = saved["merge_head"]
    if saved["stage"] != "ci" and not still_at(pr, merge_head, path):
        return
    if saved["stage"] == "review":
        if (wt := prepare("")) is None:
            return
        try:
            result = review.upkeep_review(env, hooks, pr, wt, saved["pre_head"], merge_head)._asdict()
        except review.UpkeepReviewFailed as failure:
            if failure.transient:
                notify.log(f"PR #{pr}: upkeep review will be retried: {failure.reason}")
                return
            result = dict(reason=failure.reason)
        saved.update(review=result, stage="ci")
        statefile.replace(path, json.dumps(saved))
    if saved["stage"] == "ci":
        merger = merge.Merger(env, hooks, pr)
        merger.merge_head = merge_head
        green = merger.ci_green(CI_MINUTES)
        ci = "green" if green else "timed out" if merger.last_ci[1] == TIMED_OUT_RC else "red"
        saved.update(ci=ci, stage="comment", body=render(env, saved, ci))
        statefile.replace(path, json.dumps(saved))
    if not still_at(pr, merge_head, path):
        return
    if handoff.post_body(env, pr, saved["body"], anywhere=True):
        path.unlink(missing_ok=True)


def still_at(pr, merge_head, path):
    """Whether PR's head is MERGE_HEAD; when it moved (owner activity wins) the state is dropped. False too
    when the head cannot be read, and the state stays."""
    data = pr_helpers.view_head(pr)
    if data is None:
        return False
    if data["headRefOid"] == merge_head:
        return True
    path.unlink(missing_ok=True)
    return False


def render(env, saved, ci):
    """The owner-facing comment, rendered once so every retry posts the same text."""
    merge_head = saved["merge_head"]
    resolved = f"resolved by {saved['fixer']}" if saved["fixer"] else "git merged cleanly"
    reviewed = saved["review"]
    if "verdict" not in reviewed:
        verdict = f"not reviewed: {reviewed['reason']}"
    else:
        verdict = f"{reviewed['verdict']} ({reviewed['vendor']} {reviewed['model']})"
        if reviewed["findings"]:
            verdict += f"\n\n{reviewed['findings']}"
    parts = [handoff.marker_line("owner_review_paths", merge_head),
             f"Conflict upkeep: the branch was brought up to date with its base in merge commit `{merge_head}` "
             f"(handed-off head `{saved['pre_head']}`, base head `{saved['base_head'] or 'not read'}`); the conflict was {resolved}.",
             f"Review of the merge commit: {verdict}",
             f"CI: {ci}",
             "The PR still waits for you; the runner does not merge it."]
    return handoff._sanitize(env, "\n\n".join(parts))
