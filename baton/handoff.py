"""Shared task handoff entry (#125, ADR 0008): one place for ready-for-human.

Every task handoff in review, fix, merge, spec, dev and tick goes through `perform`. It validates
the reason against the code table, applies the rule or advisor action for that reason, and on a
terminal handoff performs the label change, telemetry and notification. Callers keep their own
label removals and stop semantics. Grok triage and after-merge tracker issues stay outside.

After `pr.gh`'s per-call backoff, a recognized transient failure of a category-1 reason schedules at
most two later attempts (due after 60s then 300s). The attempt is consumed before it runs so a restart
cannot reset the budget. Permanent failures and exhaustion hand off. Deferrals yield the tick without
sleeping (#151). Every hand-off then consults the advisor once for its stop, with the recoveries the
caller offers or `handoff` alone, and publishes its record; one second interruption of the dev redo is
the single exception (ADR 0032, ADR 0015).
"""
import hashlib
import json
import re
import stat
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from . import advisor, agents, names, notify, pr_contract, recovery, recovery_step, statefile
from . import episode as episode_block   # `episode` is a perform() parameter
from . import pr as pr_helpers
from .common import MODEL_FIELD, bot_login_of, parse_role_header, runner_authored
from .quota import atomic_json

HANDOFF = advisor.HANDOFF
DEFER = "defer"
RETRY = "retry"
READY = "ready-for-human"
RUN_RESTORE_FAILED = "run_restore_failed"
# After gh backoff: at most two later attempts, due after these delays (seconds).
DELAYS = (60, 300)
MAX_ATTEMPTS = len(DELAYS)
clock = time.time
# Category-1 reads and comment posts share the budget.
REVIEW_POST = "review_comment_post_failed"
SCREENSHOT_POST = "screenshot_comment_post_failed"
SPEC_REVIEW_POST = "spec_review_comment_post_failed"
SPEC_REPLY_POST = "spec_reply_post_failed"
SPEC_PENDING_ACCEPT_POST = "spec_pending_accept_post_failed"
SPEC_ACCEPT_POST = "spec_accept_post_failed"
SPEC_BODY_EDIT = "spec_body_edit_failed"
SPEC_ADR_OPEN = "spec_adr_open_failed"
FIX_PUSH = "fix_push_failed"
DEV_PUSH = "dev_push_failed"
SPEC_ADR_PUSH = "spec_adr_push_failed"
FIX_CHECKS = "fix_checks_refresh_failed"
FIX_TASK = "fix_task_write_failed"
FIX_DESCRIPTION = "fix_description_write_failed"
SPEC_ADR_MERGE = "spec_adr_merge_failed"
COMMENT_POSTS = (REVIEW_POST, SCREENSHOT_POST)
SPEC_POSTS = (SPEC_REVIEW_POST, SPEC_REPLY_POST)
SPEC_ACCEPT_POSTS = (SPEC_PENDING_ACCEPT_POST, SPEC_ACCEPT_POST)
# Spec body edits and ADR PR creation share tick discovery with other issue writes.
SPEC_BODY_WRITES = (SPEC_BODY_EDIT, SPEC_ADR_OPEN)
# Spec comment posts and accept/pending-accept posts share tick discovery.
SPEC_WRITE_POSTS = (*SPEC_POSTS, *SPEC_ACCEPT_POSTS, *SPEC_BODY_WRITES)
# Dev and ADR pushes are issue-scoped; fix pushes are PR-scoped.
ISSUE_PUSHES = (DEV_PUSH, SPEC_ADR_PUSH)
PUSH_REASONS = frozenset({FIX_PUSH, *ISSUE_PUSHES})
# PR description metadata writes after a fix (description, checks refresh and TASK: edits).
# Description exhaustion discards rather than handing off (#151 section 5).
FIX_META_WRITES = (FIX_DESCRIPTION, FIX_CHECKS, FIX_TASK)
RETRY_REASONS = frozenset({
    "review_comment_missing", "spec_comments_read_failed", "spec_decisions_read_failed", "spec_adr_tracking_read_failed",
    "spec_pending_adr_read_failed", *COMMENT_POSTS, *SPEC_WRITE_POSTS, *PUSH_REASONS, *FIX_META_WRITES, SPEC_ADR_MERGE,
})

# Categories: 1 rule-decided, 2 judgement, 3 needs investigation, 4 owner-only.
RANK = {"off": 0, "observe": 1, "live": 2}


@dataclass(frozen=True)
class Reason:
    category: int
    mode: str                    # rule | live | observe | direct
    actions: tuple[str, ...] = ()  # recovery actions; handoff is always offered


@dataclass(frozen=True)
class Result:
    action: str
    decision: object | None = None
    handed_off: bool = False
    continuation: dict | None = None


class UnknownReason(ValueError):
    """A handoff reason that is not in the table; never apply labels for it."""


class RetryUnreadable(Exception):
    """A retry record exists but cannot be read or parsed; callers must fail closed."""


# Every identifier is a distinct reason. Modes follow the #125 table; global advisor mode caps them.
REASONS = {
    RUN_RESTORE_FAILED: Reason(1, "rule"),
    "review_limit": Reason(2, "live", ("extra_round",)),
    "spec_limit": Reason(2, "live", ("extra_round", advisor.ADOPT)),
    "review_run_failed": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "screenshot_run_failed": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "spec_review_run_failed": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "spec_revision_run_failed": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "fix_run_failed": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "fix_no_commit": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "fix_task_invalid": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "dev_run_failed": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "dev_result_invalid": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "dev_task_invalid": Reason(2, "live", ("retry_step", "retry_step_other_vendor")),
    "ci_before_merge_not_green": Reason(2, "observe", ("retry_step",)),
    "ci_after_update_not_green": Reason(2, "observe", ("retry_step",)),
    "spec_adr_ci_before_merge_not_green": Reason(2, "observe", ("retry_step",)),
    "spec_adr_ci_after_update_not_green": Reason(2, "observe", ("retry_step",)),
    "review_comment_missing": Reason(1, "rule"),
    "review_pr_read_failed": Reason(1, "rule"),
    "review_comment_post_failed": Reason(1, "rule"),
    "screenshot_comment_post_failed": Reason(1, "rule"),
    "spec_review_comment_post_failed": Reason(1, "rule"),
    "spec_reply_post_failed": Reason(1, "rule"),
    "spec_comments_read_failed": Reason(1, "rule"),
    "spec_decisions_read_failed": Reason(1, "rule"),
    "spec_adr_tracking_read_failed": Reason(1, "rule"),
    "spec_pending_adr_read_failed": Reason(1, "rule"),
    "spec_pending_accept_post_failed": Reason(1, "rule"),
    "spec_accept_post_failed": Reason(1, "rule"),
    "fix_description_write_failed": Reason(1, "rule"),
    "fix_checks_refresh_failed": Reason(1, "rule"),
    "fix_task_write_failed": Reason(1, "rule"),
    "fix_run_unfinished": Reason(1, "rule"),
    "spec_body_edit_failed": Reason(1, "rule"),
    "spec_adr_open_failed": Reason(1, "rule"),
    "dev_push_failed": Reason(1, "rule"),
    "fix_push_failed": Reason(1, "rule"),
    "spec_adr_push_failed": Reason(1, "rule"),
    "review_author_state_failed": Reason(3, "live", ("retry_step",)),
    "review_adr_tracking_failed": Reason(3, "live", ("retry_step",)),
    "dev_verify_failed": Reason(3, "live", ("retry_step",)),
    "main_broken": Reason(3, "observe", (HANDOFF,)),
    "fix_verify_failed": Reason(3, "live", ("retry_step",)),
    "fix_worktree_diverged": Reason(3, "live", ("retry_step",)),
    "merge_failed": Reason(3, "observe", ("retry_step",)),
    "pr_stalled": Reason(3, "rule"),
    "spec_adr_merge_failed": Reason(3, "observe", ("retry_step",)),
    "spec_adr_merge_unconfirmed": Reason(3, "observe", ("retry_step",)),
    "spec_adr_state_invalid": Reason(3, "observe", ("retry_step",)),
    "reviewer_unavailable": Reason(4, "direct"),
    "screenshot_reviewer_unavailable": Reason(4, "direct"),
    "reviewer_role_denied": Reason(4, "direct"),
    "screenshot_reviewer_role_denied": Reason(4, "direct"),
    "review_independence_denied": Reason(4, "direct"),
    "screenshot_independence_denied": Reason(4, "direct"),
    "spec_reviewer_model_unverified": Reason(4, "direct"),
    "spec_reviser_model_unverified": Reason(4, "direct"),
    "auto_merge_off": Reason(4, "direct"),
    "owner_review_paths": Reason(4, "direct"),
    "manual_checks": Reason(4, "direct"),
    "spec_rejected": Reason(4, "direct"),
    "spec_too_large": Reason(4, "direct"),
    "spec_growth": Reason(4, "direct"),
    "spec_adr_closed": Reason(4, "direct"),
    "spec_adr_head_moved": Reason(4, "direct"),
    "fix_needs_info": Reason(4, "direct"),
    "dev_blocked": Reason(4, "direct"),
    "dev_too_large": Reason(4, "direct"),
    "pr_opening_unreconciled": Reason(4, "direct"),
    "spec_questions": Reason(2, "live", ("answer_spec_questions",)),
    "closing_check_handoff": Reason(4, "direct"),
}

def capped_mode(global_mode, point_mode):
    """ADR 0008: the global mode is a ceiling on the decision point's mode."""
    if point_mode not in RANK:
        return "off"
    if global_mode not in RANK:
        return "off"
    return point_mode if RANK[point_mode] <= RANK[global_mode] else global_mode


def operation_path(env, episode, reason, item, prefix):
    episode, item = str(episode), str(item or episode)
    key = episode if item == episode else f"{episode}-{item}"
    return Path(str(env.dirs.state)) / f"handoff-{prefix}-{key}-{reason}.json"


def retry_path(env, episode, reason, item=""):
    return operation_path(env, episode, reason, item, "retry")


def waiting_path(env, episode, reason, item=""):
    return operation_path(env, episode, reason, item, "waiting")


def _read_record(path):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise RetryUnreadable(f"retry path is not a file {path.name}")
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise RetryUnreadable(f"invalid retry record {path.name}")
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RetryUnreadable(f"unreadable retry record {path.name}") from exc


def body_digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


def _comment_post_valid(item, binding, *, marker):
    """A trusted review or screenshot comment and the inputs it was produced from (#151)."""
    body = binding.get("body")
    reviewer, round = binding.get("reviewer"), binding.get("round")
    if (reviewer not in agents.ADAPTERS or type(round) is not int or round <= 0
            or not isinstance(body, str) or "\n" not in body):
        return False
    header = parse_role_header(body)
    if (not header or f"baton-{header['kind']}" != marker or header["round"] != str(round)
            or header["vendor"] != reviewer):
        return False
    try:
        if binding.get("digest") != body_digest(body):
            return False
    except UnicodeEncodeError:
        return False
    boundary = binding.get("comment_ids")
    return (binding.get("pr") == item
            and isinstance(boundary, list) and all(type(value) is int and value > 0 for value in boundary)
            and len(set(boundary)) == len(boundary)
            and all(isinstance(binding.get(key), str) for key in
                    ("head", "base", "issue", "description", "feedback", "outcome", "author", "run_id"))
            and bool(binding["base"]) and bool(binding["author"])
            and bool(re.fullmatch(r"[0-9a-f]{40}", binding["head"]))
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["description"]))
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["feedback"]))
            and binding["outcome"].startswith(("REVIEW: pass", "REVIEW: changes"))
            and (binding["issue"] == "" or binding["issue"].isascii() and binding["issue"].isdecimal()))


def _spec_comment_post_valid(item, binding, *, reason):
    """A trusted spec review or reply comment and the inputs it was produced from (#151)."""
    body, reviewer, round = binding.get("body"), binding.get("reviewer"), binding.get("round")
    if reviewer not in agents.ADAPTERS or type(round) is not int or round <= 0 or not isinstance(body, str):
        return False
    if reason == SPEC_REVIEW_POST:
        if not re.match(rf"<!-- baton-spec-review round={round} by={re.escape(reviewer)}{MODEL_FIELD} -->\n", body):
            return False
        # revise: points for the reviser; too-large: the owner takes the issue over (ADR 0043).
        if binding.get("next") not in ("revise", "too-large"):
            return False
    else:
        if not re.match(rf"<!-- baton-spec-reply round={round}( human)? by={re.escape(reviewer)}{MODEL_FIELD} -->\n", body):
            return False
        if binding.get("next") not in ("review", "human"):
            return False
    try:
        if binding.get("digest") != body_digest(body):
            return False
    except UnicodeEncodeError:
        return False
    boundary = binding.get("comment_ids")
    return (binding.get("issue") == item
            and isinstance(boundary, list) and all(type(value) is int and value > 0 for value in boundary)
            and len(set(boundary)) == len(boundary)
            and all(isinstance(binding.get(key), str) for key in
                    ("author", "issue_body", "adr_head", "feedback", "reply", "limit_why", "pr"))
            and bool(binding["author"]) and bool(binding["limit_why"])
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["issue_body"]))
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["feedback"]))
            and (binding["adr_head"] == "" or bool(re.fullmatch(r"[0-9a-f]{40}", binding["adr_head"])))
            and (binding["pr"] == "" or binding["pr"].isdecimal())
            and type(binding.get("max_rounds")) is int and binding["max_rounds"] > 0)


def _spec_accept_post_valid(item, binding, *, reason):
    """A trusted accept or pending-accept comment and the inputs it was produced from (#151)."""
    body, reviewer, round = binding.get("body"), binding.get("reviewer"), binding.get("round")
    if reviewer not in agents.ADAPTERS or type(round) is not int or round <= 0 or not isinstance(body, str):
        return False
    verdict = binding.get("verdict")
    if not isinstance(verdict, str) or not re.match(
            rf"<!-- baton-verdict: accept by={re.escape(reviewer)}{MODEL_FIELD} -->\n", verdict):
        return False
    if f"round {round}: accept" not in verdict.split("\n", 2)[1]:
        return False
    if reason == SPEC_PENDING_ACCEPT_POST:
        pr = binding.get("pr")
        if not isinstance(pr, str) or not pr.isdecimal():
            return False
        head = binding.get("adr_head")
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
            return False
        expected = f"<!-- baton-spec-accept-pending pr={pr} head={head} -->\n{verdict}"
        if body != expected or binding.get("next") != "merge":
            return False
    else:
        if body != verdict or binding.get("next") != "transition":
            return False
        pr = binding.get("pr")
        if not isinstance(pr, str) or (pr != "" and not pr.isdecimal()):
            return False
        head = binding.get("adr_head")
        # Older records may omit the head. Reconciliation requires a matching revision for any saved PR.
        if not isinstance(head, str) or (head != "" and not re.fullmatch(r"[0-9a-f]{40}", head)):
            return False
        if head and not pr:
            return False
    try:
        if binding.get("digest") != body_digest(body):
            return False
    except UnicodeEncodeError:
        return False
    boundary = binding.get("comment_ids")
    return (binding.get("issue") == item
            and isinstance(boundary, list) and all(type(value) is int and value > 0 for value in boundary)
            and len(set(boundary)) == len(boundary)
            and all(isinstance(binding.get(key), str) for key in ("author", "issue_body", "feedback"))
            and bool(binding["author"])
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["issue_body"]))
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["feedback"])))


def _push_core_valid(binding):
    """Shared fields for a saved post-sign-off push to a destination ref (#151)."""
    commit, branch, remote = binding.get("commit"), binding.get("branch"), binding.get("remote")
    ref = binding.get("ref")
    return (isinstance(commit, str) and bool(re.fullmatch(r"[0-9a-f]{40}", commit))
            and isinstance(branch, str) and bool(branch)
            and ref in ("HEAD", branch)
            and "remote" in binding
            and (remote is None or isinstance(remote, str))
            and (not remote or bool(re.fullmatch(r"[0-9a-f]{40}", remote)))
            and type(binding.get("upstream")) is bool
            and isinstance(binding.get("wt"), str) and bool(binding["wt"])
            and isinstance(binding.get("feedback"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["feedback"])))


def _fix_push_binding_valid(item, binding):
    next_step = binding.get("next")
    if next_step not in ("done", "handoff", "recover"):
        return False
    if (binding.get("pr") != item or not isinstance(binding.get("issue"), str)
            or (binding["issue"] and not binding["issue"].isdecimal())):
        return False
    caller, ci_head = binding.get("caller"), binding.get("ci_head")
    if caller == "ci":
        if not isinstance(ci_head, str) or not re.fullmatch(r"[0-9a-f]{40}", ci_head):
            return False
    elif caller not in ("standalone", "review") or ci_head != "":
        return False
    description_rc = binding.get("description_rc")
    if (type(description_rc) is not int or description_rc not in (0, 1, 2)
            or not isinstance(binding.get("description_reason"), str)
            or not isinstance(binding.get("fixer"), str) or not binding["fixer"]
            or binding["fixer"] not in agents.ADAPTERS
            or (agents.ADAPTERS[binding["fixer"]].FIX_RESUMABLE_VIA_REPLY and description_rc == 1)):
        return False
    if next_step in ("handoff", "recover"):
        if binding.get("handoff_reason") not in ("fix_run_failed", "fix_needs_info"):
            return False
        if not isinstance(binding.get("outcome"), str) or not binding["outcome"]:
            return False
        if (binding["outcome"].startswith("RESULT: fixed")
                or binding["outcome"].startswith("RESULT: needs-info") != (binding["handoff_reason"] == "fix_needs_info")):
            return False
        if description_rc != 0 or binding["description_reason"]:
            return False
    elif (binding.get("handoff_reason") != "" or binding.get("outcome") != ""
          or bool(description_rc) != bool(binding["description_reason"])):
        return False
    if next_step == "recover":
        if binding["handoff_reason"] != "fix_run_failed" or not _push_recovery_valid(binding.get("recovery")):
            return False
    elif "recovery" in binding:
        return False
    return (isinstance(binding.get("who"), str)
            and type(binding.get("clear_cursor")) is bool)


def _dev_push_binding_valid(item, binding):
    attempts = binding.get("attempts")
    lease = binding.get("lease", "")   # the closed PR head a replacement may overwrite (#303)
    return (binding.get("issue") == item
            and isinstance(lease, str) and (lease == "" or lease == binding.get("remote"))
            and binding.get("vendor") in agents.ADAPTERS
            and isinstance(binding.get("title"), str) and bool(binding["title"])
            and isinstance(binding.get("body_text"), str)
            and isinstance(binding.get("base"), str) and bool(re.fullmatch(r"[0-9a-f]{40}", binding["base"]))
            and isinstance(binding.get("model"), str)
            and isinstance(binding.get("gate_result"), str)
            and isinstance(attempts, list)
            and all(isinstance(row, list) and len(row) == 4
                    and all(isinstance(cell, str) for cell in row) for row in attempts))


def _spec_adr_push_binding_valid(item, binding):
    boundary = binding.get("comment_ids")
    return (binding.get("issue") == item
            and binding.get("reviser") in agents.ADAPTERS
            and type(binding.get("round")) is int and binding["round"] > 0
            and isinstance(binding.get("issue_body"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["issue_body"]))
            and isinstance(binding.get("reply"), str)
            and isinstance(binding.get("mode_note"), str)
            and isinstance(binding.get("model"), str)
            and binding.get("human") in ("", " human")
            and binding.get("next") in ("review", "human")
            and type(binding.get("max_rounds")) is int and binding["max_rounds"] > 0
            and isinstance(binding.get("limit_why"), str) and bool(binding["limit_why"])
            and isinstance(binding.get("pr"), str)
            and (binding["pr"] == "" or binding["pr"].isdecimal())
            and isinstance(boundary, list)
            and all(type(value) is int and value > 0 for value in boundary)
            and len(set(boundary)) == len(boundary)
            and isinstance(binding.get("author"), str) and bool(binding["author"]))


def _spec_revision_continuation_valid(item, binding):
    """Shared fields for a body edit or ADR open that finishes the reviser's round (#151)."""
    boundary = binding.get("comment_ids")
    return (binding.get("issue") == item
            and binding.get("reviser") in agents.ADAPTERS
            and type(binding.get("round")) is int and binding["round"] > 0
            and isinstance(binding.get("reply"), str)
            and isinstance(binding.get("mode_note"), str)
            and isinstance(binding.get("model"), str)
            and binding.get("human") in ("", " human")
            and binding.get("next") in ("review", "human")
            and type(binding.get("max_rounds")) is int and binding["max_rounds"] > 0
            and isinstance(binding.get("limit_why"), str) and bool(binding["limit_why"])
            and isinstance(binding.get("feedback"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["feedback"]))
            and isinstance(boundary, list)
            and all(type(value) is int and value > 0 for value in boundary)
            and len(set(boundary)) == len(boundary)
            and isinstance(binding.get("author"), str) and bool(binding["author"]))


def _spec_body_edit_binding_valid(item, binding):
    """A revised issue body and the inputs it was produced from (#151)."""
    intended, original = binding.get("intended"), binding.get("original")
    return (_spec_revision_continuation_valid(item, binding)
            and isinstance(intended, str) and bool(intended)
            and isinstance(original, str) and bool(re.fullmatch(r"[0-9a-f]{64}", original))
            and type(binding.get("has_commits")) is bool
            and isinstance(binding.get("wt"), str) and bool(binding["wt"]))


def _description_resume_valid(resume):
    return (isinstance(resume, dict)
            and all(isinstance(resume.get(key), str) and re.fullmatch(r"[0-9a-f]{40}", resume[key])
                    for key in ("head", "agent_head"))
            and isinstance(resume.get("model"), str)
            and isinstance(resume.get("cursor_base"), str)
            and type(resume.get("description_changed")) is bool)


def _fix_meta_write_binding_valid(item, binding, *, reason):
    """A description, checks refresh or TASK: body edit with its starting and intended bodies (#151)."""
    starting, intended = binding.get("starting"), binding.get("intended")
    head, feedback = binding.get("head"), binding.get("feedback")
    description_rc = binding.get("description_rc")
    if (binding.get("pr") != item or not isinstance(binding.get("issue"), str)
            or (binding["issue"] and not binding["issue"].isdecimal())
            or not isinstance(starting, str) or not isinstance(intended, str)
            or starting == intended
            or not isinstance(binding.get("fixer"), str) or not binding["fixer"]
            or not isinstance(binding.get("who"), str)
            or not isinstance(head, str)
            or not re.fullmatch(r"[0-9a-f]{40}", head)
            or not isinstance(feedback, str)
            or (feedback != "" and not re.fullmatch(r"[0-9a-f]{64}", feedback))
            or type(description_rc) is not int or description_rc not in (0, 1, 2)
            or not isinstance(binding.get("description_reason"), str)
            or type(binding.get("clear_cursor")) is not bool):
        return False
    if reason == FIX_DESCRIPTION:
        want = binding.get("want")
        if want not in ("", "partial", "complete"):
            return False
        if binding.get("fixer") not in agents.ADAPTERS:
            return False
        if not agents.ADAPTERS[binding["fixer"]].FIX_RESUMABLE_VIA_REPLY:
            return False
        if binding.get("original_completion") not in ("partial", "complete"):
            return False
        if type(binding.get("text_changed")) is not bool:
            return False
        if not isinstance(binding.get("last_reason"), str):
            return False
        if not isinstance(binding.get("wt"), str):
            return False
        return _description_resume_valid(binding.get("resume"))
    if reason == FIX_CHECKS:
        return type(binding.get("consume")) is bool
    if reason == FIX_TASK:
        if binding.get("want") not in ("partial", "complete"):
            return False
        if "retry_context" in binding:
            context = binding["retry_context"]
            if (not isinstance(context, dict)
                    or context.keys() != {"fix_feedback", "fix_source"}
                    or not isinstance(context["fix_feedback"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", context["fix_feedback"])
                    or not isinstance(context["fix_source"], str)):
                return False
        return _description_resume_valid(binding.get("resume"))
    return False


def _spec_adr_open_binding_valid(item, binding):
    """An ADR docs PR create for a known head branch and commit (#151)."""
    commit, branch = binding.get("commit"), binding.get("branch")
    return (_spec_revision_continuation_valid(item, binding)
            and isinstance(commit, str) and bool(re.fullmatch(r"[0-9a-f]{40}", commit))
            and isinstance(branch, str) and bool(branch)
            and binding.get("base") == "main"
            and isinstance(binding.get("issue_body"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["issue_body"]))
            and isinstance(binding.get("wt"), str) and bool(binding["wt"])
            and isinstance(binding.get("applied"), str))


def _push_binding_valid(item, binding, *, reason):
    """A push of a known post-sign-off commit to a destination ref (#151)."""
    if not _push_core_valid(binding):
        return False
    if reason == FIX_PUSH:
        return _fix_push_binding_valid(item, binding)
    if reason == DEV_PUSH:
        return _dev_push_binding_valid(item, binding)
    if reason == SPEC_ADR_PUSH:
        return _spec_adr_push_binding_valid(item, binding)
    return False


def _push_recovery_valid(context):
    if (not isinstance(context, dict)
            or not all(isinstance(context.get(key), str) for key in ("source", "feedback", "head"))
            or type(context.get("owner_triggered")) is not bool
            or not isinstance(context.get("authors"), list)
            or not all(isinstance(author, str) for author in context["authors"])
            or "start" not in context):
        return False
    start = context["start"]
    return start is None or (isinstance(start, dict) and all(
        isinstance(start.get(key), str) for key in ("base", "head_ref", "feedback", "remote_head")))


def _binding_valid(reason, item, binding):
    if not isinstance(binding, dict):
        return False
    if reason in ("spec_comments_read_failed", "spec_decisions_read_failed", "spec_adr_tracking_read_failed"):
        return binding == {}
    if reason == "spec_pending_adr_read_failed":
        if binding == {"step": "discovery"}:
            return True
        return (binding.get("step") == "acceptance"
                and isinstance(binding.get("pr"), str) and binding["pr"].isdecimal()
                and isinstance(binding.get("verdict"), str) and bool(binding["verdict"])
                and isinstance(binding.get("issue_body"), str)
                and isinstance(binding.get("adr_head"), str)
                and (binding["adr_head"] == "" or bool(re.fullmatch(r"[0-9a-f]{40}", binding["adr_head"]))))
    if reason == SPEC_ADR_MERGE:
        return (binding.get("step") == "merge"
                and isinstance(binding.get("pr"), str) and binding["pr"].isdecimal()
                and isinstance(binding.get("verdict"), str) and bool(binding["verdict"])
                and isinstance(binding.get("issue_body"), str)
                and bool(re.fullmatch(r"[0-9a-f]{64}", binding["issue_body"]))
                and isinstance(binding.get("feedback"), str)
                and bool(re.fullmatch(r"[0-9a-f]{64}", binding["feedback"]))
                and isinstance(binding.get("adr_head"), str)
                and bool(re.fullmatch(r"[0-9a-f]{40}", binding["adr_head"])))
    if reason == REVIEW_POST:
        return _comment_post_valid(item, binding, marker="baton-review")
    if reason == SCREENSHOT_POST:
        return _comment_post_valid(item, binding, marker="baton-screenshot-review")
    if reason in SPEC_POSTS:
        return _spec_comment_post_valid(item, binding, reason=reason)
    if reason in SPEC_ACCEPT_POSTS:
        return _spec_accept_post_valid(item, binding, reason=reason)
    if reason == SPEC_BODY_EDIT:
        return _spec_body_edit_binding_valid(item, binding)
    if reason == SPEC_ADR_OPEN:
        return _spec_adr_open_binding_valid(item, binding)
    if reason in PUSH_REASONS:
        return _push_binding_valid(item, binding, reason=reason)
    if reason in FIX_META_WRITES:
        return _fix_meta_write_binding_valid(item, binding, reason=reason)
    return (binding.get("pr") == item and type(binding.get("round")) is int and binding["round"] > 0
            and all(isinstance(binding.get(key), str) for key in
                    ("head", "base", "digest", "issue", "screenshot_digest"))
            and bool(binding["base"]) and bool(re.fullmatch(r"[0-9a-f]{40}", binding["head"]))
            and bool(re.fullmatch(r"[0-9a-f]{64}", binding["digest"]))
            and (binding["issue"] == "" or binding["issue"].isdecimal())
            and (binding["screenshot_digest"] == "" or bool(re.fullmatch(r"[0-9a-f]{64}", binding["screenshot_digest"]))))


def load_retry(env, episode, reason, item=""):
    """Return a waiting operation's budget, or raise if either saved record is damaged or missing."""
    episode, item = str(episode), str(item or episode)
    path = retry_path(env, episode, reason, item)
    data = _read_record(path)
    waiting = _read_record(waiting_path(env, episode, reason, item))
    if data is None and waiting is None:
        return None
    if not isinstance(data, dict) or not isinstance(waiting, dict):
        raise RetryUnreadable(f"incomplete retry operation {path.name}")
    binding = data.get("continuation")
    expected = {"episode": episode, "item": item, "reason": reason, "continuation": binding}
    if any(data.get(key) != value for key, value in expected.items()):
        raise RetryUnreadable(f"mismatched retry operation {path.name}")
    if waiting != expected:
        # A due fix push can learn its baseline (and a dev push its lease) before the retry copy is replaced.
        observed = waiting.get("continuation")
        learned = {key: observed[key] for key in ("remote", "lease") if isinstance(observed, dict) and key in observed}
        if (reason not in PUSH_REASONS or not isinstance(binding, dict) or not isinstance(observed, dict)
                or "remote" not in binding or binding["remote"] is not None or observed.get("remote") is None
                or type(data.get("attempts")) is not int or data["attempts"] < 1
                or waiting != {**expected, "continuation": {**binding, **learned}}):
            raise RetryUnreadable(f"mismatched retry operation {path.name}")
        binding = observed
        data = {**data, "continuation": binding}
    if not _binding_valid(reason, item, binding):
        raise RetryUnreadable(f"invalid continuation in {path.name}")
    if "confirmed" in data and (reason not in (*SPEC_POSTS, SPEC_ACCEPT_POST) or data["confirmed"] is not True):
        raise RetryUnreadable(f"invalid confirmed-post phase in {path.name}")
    if "phase" in data:
        finished_ok = reason == FIX_PUSH and binding.get("next") == "done"
        body_or_open = reason in SPEC_BODY_WRITES and data["phase"] == "landed"
        meta_phase = reason in FIX_META_WRITES and data["phase"] == "landed"
        push_phase = (reason in PUSH_REASONS and data["phase"] in ("landed", "finished")
                      and binding["remote"] is not None
                      and (data["phase"] != "finished" or finished_ok))
        if not body_or_open and not meta_phase and not push_phase:
            raise RetryUnreadable(f"invalid write phase in {path.name}")
    attempts, due, scheduled = data.get("attempts"), data.get("due"), data.get("scheduled")
    if type(attempts) is not int or not (0 <= attempts <= MAX_ATTEMPTS):
        raise RetryUnreadable(f"out-of-range attempts in {path.name}")
    reads = data.get("reads")
    if "reads" in data and (reason not in SPEC_POSTS or data.get("confirmed") is not True
                            or type(reads) is not int or not 0 <= reads <= MAX_ATTEMPTS):
        raise RetryUnreadable(f"out-of-range reads in {path.name}")
    index = min(attempts if reads is None else reads, MAX_ATTEMPTS - 1)
    if (type(due) is not int or type(scheduled) is not int or not 0 <= scheduled <= int(clock())
            or due != scheduled + DELAYS[index]):
        raise RetryUnreadable(f"out-of-range due in {path.name}")
    return data


def restore_retry(env, episode, reason, item, pending):
    """Update the budget while keeping the saved operation unchanged."""
    atomic_json(retry_path(env, episode, reason, item), pending)


def save_push_baseline(env, episode, item, pending, remote, reason=FIX_PUSH, lease=None):
    """Record the first observed remote (and a dev push's lease on it) in both copies before
    issuing any push."""
    binding = {**pending["continuation"], "remote": remote, **({} if lease is None else {"lease": lease})}
    waiting = {"episode": episode, "item": item, "reason": reason, "continuation": binding}
    atomic_json(waiting_path(env, episode, reason, item), waiting)
    restore_retry(env, episode, reason, item, {**pending, "continuation": binding})
    return binding


def prepare_retry(env, episode, reason, item, binding):
    """Save a new operation with its first deadline, before a write or after a failed read."""
    episode, item = str(episode), str(item)
    if not _binding_valid(reason, item, binding):
        return None
    waiting = {"reason": reason, "episode": episode, "item": item, "continuation": binding}
    now = int(clock())
    pending = {**waiting, "attempts": 0, "scheduled": now, "due": now + DELAYS[0]}
    atomic_json(waiting_path(env, episode, reason, item), waiting)
    restore_retry(env, episode, reason, item, pending)
    # Logged before every guarded write, not after a failure: REASON names the failure this record
    # would recover from. Real retries log "handoff-retry REASON attempt=N/MAX" (retry_due).
    notify.log(f"write-intent {reason.removesuffix('_failed')} recorded episode={episode} "
               f"(replayed after {DELAYS[0]}s only if the write fails)")
    return pending


def comment_post_episodes(env, reason=None):
    """Find review or screenshot comment-post operations by PR number."""
    return operation_episodes(env, (reason,) if reason else COMMENT_POSTS)


def operation_episodes(env, reasons):
    return episodes_in(env.dirs.state, reasons)


def episodes_in(state, reasons):
    """operation_episodes() from the state directory alone."""
    found = {}
    for name in reasons:
        for path in Path(state).glob(f"handoff-*-{name}.json"):
            match = re.fullmatch(rf"handoff-(?:waiting|retry)-([0-9]+)(?:-([0-9]+))?-{re.escape(name)}\.json",
                                 path.name)
            if match:
                episode, item = match.groups()
                found.setdefault(item or episode, set()).add(episode)
    return found


def observe_remote(wt, branch):
    """(sha, transient): the SHA at origin/BRANCH, '' when absent, None when unreadable;
    transient says whether an unreadable ref looks like a transport failure."""
    from . import session
    from .common import push_transient
    done = session.run_process(
        ["git", "-C", str(wt), "ls-remote", "origin", f"refs/heads/{branch}"],
        capture_output=True, text=True)
    if done.returncode != 0:
        return None, push_transient((done.stderr or "") + (done.stdout or ""))
    line = (done.stdout or "").strip().splitlines()
    return (line[0].split()[0] if line else ""), False


def push_destination(wt, ref):
    """The branch name a push of REF updates on origin."""
    from .common import git
    if ref == "HEAD":
        return git(wt, "branch", "--show-current") or ""
    return ref


def check_push_local(binding, *, allow_detached=False):
    from .common import git
    wt = binding["wt"]
    if git(wt, "rev-parse", "HEAD") != binding["commit"]:
        return False
    current = git(wt, "branch", "--show-current")
    if current is None:
        return False
    return current == binding["branch"] or (allow_detached and current == "")


def check_push_landed(binding, *, allow_detached=False):
    """Whether origin already holds the saved post-sign-off commit (#151)."""
    if not check_push_local(binding, allow_detached=allow_detached):
        return "changed"
    current, transient = observe_remote(binding["wt"], binding["branch"])
    if current is None:
        return "retry" if transient else "failed"
    if current == binding["commit"]:
        return "landed"
    if current == binding["remote"]:
        return "absent"
    return "changed"


def _clear_path(path):
    if statefile.unlink_unless_directory(path):
        path.rename(path.with_name(f"damaged-{uuid4().hex}-{path.name}"))


def clear_retry(env, episode, reason, item=""):
    for path in (retry_path(env, episode, reason, item), waiting_path(env, episode, reason, item)):
        try:
            _clear_path(path)
        except OSError as exc:
            notify.log(f"could not clear {path.name}: {exc}")
    if reason == DEV_PUSH:
        Path(env.dirs.state, f"dev-push-waiting-{episode}").unlink(missing_ok=True)
    elif reason == SPEC_ADR_PUSH:
        Path(env.dirs.state, f"spec-adr-push-waiting-{episode}").unlink(missing_ok=True)


def clear_episode(env, episode, item=""):
    """Drop this item's pending operations when handoff ends its episode."""
    for reason in RETRY_REASONS:
        clear_retry(env, episode, reason, item)


def label_ready(env, kind, number, remove=()):
    """Add ready-for-human on a PR or issue; REMOVE labels first. Returns the gh CompletedProcess."""
    opts = []
    for name in remove:
        opts.extend(["--remove-label", name])
    opts.extend(["--add-label", READY])
    cmd = "pr" if kind == "pr" else "issue"
    return pr_helpers.gh(cmd, "edit", str(number), "-R", env.repo.gh_repo, *opts)


READY_PENDING = "ready-label-pending-"
READY_TICKS = 5   # ticks that re-apply a label gh could not write before the owner is told


def ready_pending_path(env, number):
    return Path(env.dirs.state, f"{READY_PENDING}{number}")


def _write_ready_pending(env, number, attempts=0, comments=()):
    """COMMENTS are hand-off comments that did not land: the retry posts them before the label (ADR 0032)."""
    try:
        atomic_json(ready_pending_path(env, number), {"attempts": attempts, "comments": list(comments)})
    except OSError as exc:
        notify.log(f"could not save {READY_PENDING}{number}: {exc}")


def retry_ready_labels(env):
    """Each tick: re-apply ready-for-human on PRs whose label write failed (#265). Success removes the
    record; after READY_TICKS failed ticks the owner is told and the record is dropped."""
    for path in sorted(Path(env.dirs.state).glob(f"{READY_PENDING}*")):
        number = path.name.removeprefix(READY_PENDING)
        if not number.isdecimal():
            continue
        comments = []
        try:
            saved = json.loads(path.read_text())
            attempts = int(saved["attempts"])
            comments = [body for body in saved.get("comments") or () if isinstance(body, str)]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            attempts = 0
        unposted = [body for body in comments if not post_body(env, number, body, anywhere=True)]
        result = None if unposted else label_ready(env, "pr", number)
        if result is not None and result.returncode == 0:
            path.unlink(missing_ok=True)
            advisor.clear_item_published(env, number)   # the stop is over: its kept record is not for a later one
            notify.log(f"PR #{number}: ready-for-human applied after an earlier failure")
            continue
        attempts += 1
        if attempts >= READY_TICKS:
            notify.log(f"PR #{number}: ready-for-human could not be applied after {attempts} ticks"
                       f"{pr_helpers.why(result) if result is not None else ' (the hand-off comment did not post)'}")
            notify.notify(f"PR #{number} needs you",
                          f"baton handed this PR off but could not add {READY} after {attempts} ticks. "
                          "Label it by hand.")
            path.unlink(missing_ok=True)
            advisor.clear_item_published(env, number)
        else:
            _write_ready_pending(env, number, attempts, unposted)


COMMENT_CAP = 1500   # for the why text and for the advisor note, each
QUESTION_CAP, DOOR_CAP = 700, 500   # a one-way door's question and match details, which leave room for its options
PATH_PLACEHOLDER = "[runner path]"   # not in angle brackets: markdown would hide it
OWNER_ACTION = {
    "issue": "Check the reason above; remove `ready-for-human` when baton should pick this up again.",
    "pr": "Check the reason above; to have baton take this PR again, add `agent-review` (review) "
          "or `agent-fix` (fix).",
}
REASON_ACTION = {SPEC_ADR_MERGE: "resolve and merge the ADR PR, then remove `ready-for-human`."}
COMMAND_ACTION = ("Check the reason above; to have baton take this PR again, comment `/baton review` (review) "
                  "or `/baton fix <text>` (fix), or add `agent-review` / `agent-fix`.")


def _owner_action(env, reason, kind, number):
    """The `Next:` text of a handoff. A PR the owner's comment commands act on (#697) names them; any
    other PR, or one that cannot be read, keeps the label text."""
    if reason in REASON_ACTION or kind != "pr":
        return REASON_ACTION.get(reason, OWNER_ACTION[kind])
    result = pr_helpers.gh("pr", "view", str(number), "-R", env.repo.gh_repo, "--json",
                           "state,isDraft,isCrossRepository,headRefName,author")
    try:
        data = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        data = None
    if isinstance(data, dict) and pr_contract.route(data, env.owner) == "agent":
        return COMMAND_ACTION
    return OWNER_ACTION[kind]


@dataclass(frozen=True)
class Evidence:
    """What a handoff of a failed review run carries (#920). LEAD is runner-written text, kept whole.
    DETAIL is text that may be long (a `gh` stderr): it gets what the comment's cap leaves and is cut
    from its front. TAIL is the run log's last lines, for the owner's Telegram message only."""
    lead: str
    detail: str = ""
    tail: str = ""


class Scrubbed(str):
    """Text already cleaned and fitted: _sanitize passes it on unchanged."""


def _scrub(env, text):
    """TEXT without credentials and runner-host paths, not bounded."""
    text = advisor.redact(text, advisor.redaction_values(env)).strip()
    roots = {str(root) for group in (env.dirs, env.config.paths) for root in vars(group).values() if root}
    roots.add(str(env.home))
    roots |= {str(Path(root).resolve()) for root in roots}
    # Longest first, so the most specific directory is replaced whole.
    found = "|".join(re.escape(root) for root in sorted(roots, key=len, reverse=True) if len(root) > 1)
    return re.sub(rf"(?:{found})(?![\w-])", PATH_PLACEHOLDER, text)


def _sanitize(env, text, cap=COMMENT_CAP):
    """TEXT fit for a public comment: no credentials, no runner-host paths, bounded to CAP characters."""
    if isinstance(text, Scrubbed) and len(text) <= cap:
        return text
    text = _scrub(env, text)
    if len(text) > cap:
        text = text[:cap] + " … [truncated]"
    return text


def fit_why(env, evidence):
    """The comment's why text for EVIDENCE: both parts are cleaned first, then the detail is cut from its
    front to the COMMENT_CAP the lead leaves, so a redaction placeholder never pushes it over."""
    lead, detail = _scrub(env, evidence.lead), _scrub(env, evidence.detail)
    room = COMMENT_CAP - len(lead) - 1
    if len(detail) > room:
        detail = "…" + detail[len(detail) - (room - 1):] if room >= 2 else ""
    return Scrubbed(f"{lead} {detail}" if detail else lead)


TELEGRAM_LIMIT, TAIL_CAP = 4096, 2000   # a Telegram text in UTF-16 code units; the log tail's own bound
TAIL_OMITTED = "log tail omitted (message too long)"


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def _fit_tail(used, tail):
    """What follows a Telegram text of USED units: the tail whole when it fits, else its last characters
    behind `…`, else the omission notice, else nothing. Every appended unit counts, the separator first."""
    if not tail:
        return ""
    space = TELEGRAM_LIMIT - used - 1
    cap = min(TAIL_CAP, space)
    if _units(tail) <= cap:
        return "\n" + tail
    suffix = ""
    for char in reversed(tail[-(cap - 1):] if cap > 1 else ""):
        if _units(suffix) + _units(char) > cap - 1:
            break
        suffix = char + suffix
    if suffix:
        return "\n…" + suffix
    return "\n" + TAIL_OMITTED if space >= _units(TAIL_OMITTED) else ""


def _comment_history(env, number):
    """Read the paginated issue or PR comment history and validate its newest comment."""
    result = pr_helpers.gh("api", f"repos/{env.repo.gh_repo}/issues/{number}/comments", "--paginate", "--slurp")
    if result.returncode != 0:
        return None, result
    try:
        pages = json.loads(result.stdout)
    except ValueError:
        return None, result
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        return None, result
    comments = [comment for page in pages for comment in page]
    if any(not isinstance(comment, dict) for comment in comments):
        return None, result
    if comments and _comment_author_body(comments[-1]) is None:
        return None, result
    return comments, result


def _comment_author_body(comment):
    """(login, body) when COMMENT carries both as strings; otherwise None."""
    user = comment.get("user")
    if not isinstance(user, dict):
        return None
    login, body = user.get("login"), comment.get("body")
    if isinstance(login, str) and login and isinstance(body, str):
        return login, body
    return None


MARKER_PREFIX = "<!-- baton-handoff reason="
_MARKER_LINE = re.compile(re.escape(MARKER_PREFIX) + r"(?P<reason>[a-z_]+)(?: head=(?P<head>[0-9a-f]{40}))?"
                          r"(?: decision=(?P<decision>[0-9a-f]+))? -->")


def marker_line(reason, head="", decision=""):
    """The first line of a hand-off comment; HEAD is the 40-hex head the PR was handed off at, if any,
    and DECISION is the advisor decision id that gives a replayed hand-off comment a stable identity."""
    return f"{MARKER_PREFIX}{reason}{f' head={head}' if head else ''}{f' decision={decision}' if decision else ''} -->"


@dataclass(frozen=True)
class HandedOff:
    reason: str
    head: str   # "" when the marker carries no head


def handed_off_marker(comments, owner):
    """The reason and head of the latest hand-off marker in COMMENTS written by OWNER (the runner's
    login), or None. Only an exact first line counts; a defanged marker never matches (ADR 0045)."""
    found = None
    for comment in comments:
        fields = _comment_author_body({"user": comment.get("user") or comment.get("author"),
                                       "body": comment.get("body")})
        if fields is None or fields[0] != owner:
            continue
        match = _MARKER_LINE.fullmatch(fields[1].split("\n", 1)[0])
        if match:
            found = HandedOff(match["reason"], match["head"] or "")
    return found


def latest_marker(env, number):
    """handed_off_marker of NUMBER's comments; None when there is none or they cannot be read."""
    history, _ = _comment_history(env, number)
    return None if history is None else handed_off_marker(history, env.repo.owner)


def _post_reason(env, reason, entry, *, kind, number, why, decision, head="", unposted=None):
    """Comment why NUMBER is handed to the owner (#391). Never blocks the handoff. True when the comment
    is up (or was already the last one), False when it could not be read or posted."""
    parts = [f"Handed to the owner: `{reason}` (category {entry.category}).", _sanitize(env, why)]
    if decision:
        parts.append(_sanitize(env, advisor.handoff_note(decision)))
    parts.append(f"Next: {_owner_action(env, reason, kind, number)}")
    decision_id = decision.decision_id if decision and decision.one_way_door else ""
    marker = marker_line(reason, head, decision_id)
    body = "\n\n".join([f"{marker}\n{parts[0]}", *filter(None, parts[1:])])
    posted = post_body(env, number, body, kind=kind, identity=marker if decision_id else "")
    if not posted and unposted is not None:
        unposted.append(body)
    return posted


def post_spec_growth(env, number, revision, detail):
    """The scope handoff binds its explanation to the revision that exceeded the limit."""
    body = (f"{marker_line('spec_growth')}\n<!-- baton-spec-growth round={revision} -->\n\n"
            f"{_sanitize(env, detail)}")
    return post_body(env, number, body, kind="issue", anywhere=True)


def post_body(env, number, body, *, kind="pr", anywhere=False, identity=""):
    """Post BODY as the runner's comment on NUMBER and confirm it landed. True when it is up (already
    the last comment, or with ANYWHERE any comment of the runner's, counts), False when the history
    could not be read or the post could not be confirmed. IDENTITY is the stable marker line of a
    replayed hand-off: a comment of the runner's that starts with it is the same comment, even when
    the explanation around it changed on replay."""
    history, result = _comment_history(env, number)
    if history is None:
        notify.log(f"#{number}: could not read the comments, so no hand-off comment was posted{pr_helpers.why(result)}")
        return False
    bot = bot_login_of(env)

    def matches(fields):
        if fields is None or not runner_authored(fields[0], env.repo.owner, bot):
            return False
        return fields[1].split("\n", 1)[0] == identity if identity else fields[1] == body

    if anywhere or identity:
        if any(matches(_comment_author_body(comment)) for comment in history):
            return True
    elif history and matches(_comment_author_body(history[-1])):
        return True

    def reconcile():
        comments, read = _comment_history(env, number)
        if comments is None:
            notify.log(f"#{number}: could not read the comments after a hand-off post failed{pr_helpers.why(read)}")
            return "failed"
        previous_ids = [comment.get("id") for comment in history]
        if any(type(comment_id) is not int for comment_id in previous_ids):
            return "failed"
        previous_ids = set(previous_ids)
        # A copy that was already present cannot confirm this attempt.
        for comment in comments:
            comment_id = comment.get("id")
            if type(comment_id) is not int:
                return "failed"
            if comment_id in previous_ids:
                continue
            fields = _comment_author_body(comment)
            if fields is None:
                return "failed"
            if matches(fields):
                return "landed"
        return "absent"

    result = pr_helpers.gh(kind, "comment", str(number), "-R", env.repo.gh_repo, "--body", body,
                           reconcile=reconcile)
    if result.returncode != 0:
        notify.log(f"#{number}: could not post the hand-off comment{pr_helpers.why(result)}")
    return result.returncode == 0


def _finish(env, reason, entry, *, kind, number, title, text, hooks, remove, item, episode,
            after_labels, decision=None, before_labels=None, required=False, head="", door=None, evidence=None):
    """The one terminal handoff: outcomes, labels, telemetry, notify, log. REQUIRED posts the
    one-way-door comment, after a caller's before_labels callback has explained the stop. DOOR is the
    door's (why, options), kept with the decision when the label write fails. A failed post is logged and
    the hand-off still completes: a one-way door reaches the owner either way. With EVIDENCE the
    advisor's note keeps its status and drops its reason, which can repeat worker output, and the
    notification ends with the log tail (#920)."""
    if decision and evidence:
        decision = replace(decision, reason="")
    unposted = []   # hand-off comments that did not land: the PR's label retry posts them first
    if required and not before_labels:
        _post_reason(env, reason, entry, kind=kind, number=number,
                     why=text() if callable(text) else text, decision=decision, head=head, unposted=unposted)
    def clear_handoff_episode():
        clear_episode(env, episode, item or number)
        recovery.clear_episode(env, episode)

    finishing_push = (kind == "pr" and reason in ("fix_run_failed", "fix_needs_info", "fix_checks_refresh_failed")
                      and Path(env.dirs.state, f"fix-push-waiting-{number}").exists())
    # The confirmed spec review is the continuation until the label swap hands the issue to the owner.
    finishing_spec_review = reason in ("spec_too_large", "spec_growth")
    if kind == "pr":
        # Written before the continuation goes: the PR is never both unlabelled and checkpoint-free (#265).
        _write_ready_pending(env, number)
    if not finishing_push:
        if kind == "pr":
            # Retire the continuation before publishing the handoff or releasing its grant.
            Path(env.dirs.state, f"review-pending-{number}").unlink(missing_ok=True)
            Path(env.dirs.state, f"fix-push-waiting-{number}").unlink(missing_ok=True)
        if not finishing_spec_review:
            clear_handoff_episode()
    # The comment that explains the handoff goes up before the label; a caller's own replaces ours.
    if before_labels:
        before_labels()
        if required:   # the caller's comment came first: the question and its options follow as the record
            _post_reason(env, reason, entry, kind=kind, number=number,
                         why=text() if callable(text) else text, decision=decision, head=head, unposted=unposted)
        note = _sanitize(env, advisor.handoff_note(decision)) if decision and not required else ""
        if note:   # the caller's comment stays whole; the advisor's record is its own comment
            record = f"{marker_line(reason, head)}\nAdvisor record for `{reason}`: {note}"
            if not post_body(env, number, record, kind=kind):
                unposted.append(record)
    elif not required:
        _post_reason(env, reason, entry, kind=kind, number=number, why=text() if callable(text) else text,
                     decision=decision, head=head, unposted=unposted)
    if kind == "pr" and unposted:
        _write_ready_pending(env, number, comments=unposted)
    result = label_ready(env, kind, number, remove=remove)
    if getattr(result, "returncode", 0) != 0:   # a later tick repeats the write, and publishes this record again
        if decision:
            advisor.save_published(env, reason, item or number, decision, door)
    else:
        advisor.clear_published(env, reason, item or number)
    if finishing_spec_review and result.returncode == 0:
        clear_handoff_episode()
    if kind == "pr" and result.returncode == 0 and not unposted:
        ready_pending_path(env, number).unlink(missing_ok=True)
    if after_labels:
        after_labels(result)
    advisor.finish_episode(env, kind, number, "handoff")
    hooks.task("handoff", reason, "--reason", reason)
    body = (text() if callable(text) else text) + f" Reason {reason} (category {entry.category})."
    if decision:
        body += advisor.handoff_note(decision)
    if evidence:
        body += _fit_tail(_units(f"baton {notify.label(env)}: {title}\n{body}"), _scrub(env, evidence.tail))
    notify.notify(title, body)
    notify.log(f"handoff {reason} category={entry.category}")
    if finishing_push:
        Path(env.dirs.state, f"review-pending-{number}").unlink(missing_ok=True)
        Path(env.dirs.state, f"fix-push-waiting-{number}").unlink(missing_ok=True)
        clear_episode(env, episode, item or number)
    return Result(HANDOFF, decision, True)


def _category1(env, reason, *, item, episode, transient, continuation, resume):
    """Schedule or consume a due attempt, or return None for the reason's usual handling (#151)."""
    now = int(clock())
    path = retry_path(env, episode, reason, item)

    try:
        pending = load_retry(env, episode, reason, item)
    except RetryUnreadable as exc:
        notify.log(f"handoff-retry {reason} unreadable episode={episode}: {exc}")
        return None

    if resume:
        if pending is None or pending["attempts"] >= MAX_ATTEMPTS:
            return None
        if now < pending["due"]:
            return Result(DEFER, handed_off=False, continuation=pending.get("continuation"))
        attempts = pending["attempts"] + 1
        updated = {**pending, "attempts": attempts}
        if attempts < MAX_ATTEMPTS:
            updated.update(scheduled=now, due=now + DELAYS[attempts])
        atomic_json(path, updated)
        notify.log(f"handoff-retry {reason} attempt={attempts}/{MAX_ATTEMPTS} episode={episode}")
        return Result(RETRY, handed_off=False, continuation=updated.get("continuation"))

    # A saved entry that was never resumed (its caller forgot) must not loop forever: hand off.
    if not transient or (pending is not None and pending["attempts"] == 0) or (
            pending is not None and pending["attempts"] >= MAX_ATTEMPTS):
        return None

    if pending is not None:
        return Result(DEFER, handed_off=False, continuation=pending["continuation"])

    binding = continuation if continuation is not None else {}
    if prepare_retry(env, episode, reason, item, binding) is None:
        return None
    return Result(DEFER, handed_off=False, continuation=binding)


def _mode(env, entry):
    """The effective advisor mode at a stop: the global mode after the reason's cap, off when disabled.
    A reason whose point mode is `direct` or `rule` has no cap: it takes the repository's mode (ADR 0032)."""
    configured = advisor.settings(env).mode if advisor.enabled(env) else "off"
    return capped_mode(configured, entry.mode) if entry.mode in RANK else configured


def _second_interruption(env, issue):
    """True at the hand-off after the redo with the alternate vendor was interrupted too (ADR 0015 step 4):
    two vendors interrupted and the last interrupted run final. A failed discard of the first run is
    final too, with one vendor, so it is an ordinary stop. An unreadable record is an ordinary stop."""
    try:
        record = recovery_step.Interruptions(Path(str(env.dirs.state), f"dev-interrupted-{issue}.json"))
    except recovery_step.Handoff:
        return False
    interrupted = [run for run in record.runs if run.get("kind") == "interrupted"]
    return len(record.vendors()) >= 2 and bool(interrupted) and bool(interrupted[-1].get("final"))


def _minimal_snapshot(env, reason, kind, number, title, text):
    """The bounded snapshot of a stop whose caller passes none: what the runner already posts."""
    return "\n".join((f"Task: {kind} #{number}", f"Stop reason: {reason}", f"Title: {_sanitize(env, title)}",
                      f"Hand-off text: {_sanitize(env, text() if callable(text) else text)}"))


DOOR_CLASSES =("security", "payments", "data", "decision")


def _json_list(args):
    """The parsed JSON of a gh call, or None when it fails or is not JSON."""
    from . import eligibility   # eligibility imports this module
    return eligibility.default_gh_json(*args)


def _door_scope(env, kind, number):
    """PR numbers an advisor stop is about: the PR itself, or every open PR on the issue's branches.
    None when the listing is unreadable."""
    if kind == "pr":
        return [str(number)]
    found = []
    for branch in (*names.branches(number), names.spec_branch(number)):
        listed = _json_list(("pr", "list", "-R", env.repo.gh_repo, "--state", "open", "--head", branch,
                             "--limit", "100", "--json", "number"))
        # A full page may hide more PRs: completeness cannot be established, so the rule fails closed.
        if not isinstance(listed, list) or len(listed) >= 100 or any(
                not isinstance(row, dict) or type(row.get("number")) is not int for row in listed):
            return None
        found += [str(row["number"]) for row in listed]
    return found


def _door_labels(env, route, number, wanted):
    """The WANTED labels on an issue or PR; None when its labels cannot be read."""
    data = _json_list((route, "view", str(number), "-R", env.repo.gh_repo, "--json", "labels"))
    rows = data.get("labels") if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                                         for row in rows):
        return None
    return sorted({row["name"] for row in rows} & set(wanted))


def _door_issue(env, pr):
    """The issue a PR implements, "" when none; None when the PR cannot be read."""
    data = _json_list(("pr", "view", str(pr), "-R", env.repo.gh_repo, "--json", "headRefName,body,closingIssuesReferences"))
    refs = data.get("closingIssuesReferences") if isinstance(data, dict) else None
    if (not isinstance(refs, list) or not isinstance(data.get("headRefName"), str)
            or not isinstance(data.get("body"), str)):
        return None
    for ref in refs:   # linked_task reads these fields
        repository = ref.get("repository") if isinstance(ref, dict) else None
        owner = repository.get("owner") if isinstance(repository, dict) else None
        if (not isinstance(owner, dict) or not isinstance(owner.get("login"), str)
                or not isinstance(repository.get("name"), str) or type(ref.get("number")) is not int):
            return None
    try:
        return pr_helpers.linked_task(data, env.repo.gh_repo)[0] or ""
    except (ValueError, AttributeError, TypeError):   # conflicting task markers, or an unexpected shape
        return None


def _door_points(env, pr):
    """Open Must fix classes of the PR's latest code review and its same-round screenshot review that
    make a one-way door; None when the comments cannot be read."""
    from . import review   # review imports this module
    comments, _ = _comment_history(env, pr)
    if comments is None or any(_comment_author_body(c) is None for c in comments):
        return None   # one malformed row could hide a review point
    rows = [{"author": c["user"], "body": c["body"]} for c in comments]
    findings = review.must_fix_items(review.review_findings(rows, env.owner))
    return sorted({kind for _, kind, _ in findings if kind in DOOR_CLASSES})


def one_way_door(env, kind, number):
    """Why the advisor stop on issue or PR NUMBER is a one-way door (ADR 0032), "" when it is not.
    An input that cannot be read counts as a match."""
    scope = _door_scope(env, kind, number)
    if scope is None:
        return "the open PRs of the issue could not be listed"
    globs = (*getattr(env.repo, "owner_review_paths", ()), *getattr(env.repo, "one_way_door_paths", ()))
    for pr in scope if globs else ():
        touched = pr_helpers.owner_paths(env.repo.gh_repo, pr, globs)
        if touched is None:
            return f"the changed files of PR #{pr} could not be read"
        if touched:
            return f"PR #{pr} changes {', '.join(touched)}"
    wanted = getattr(env.repo, "one_way_door_labels", ())
    if wanted:
        targets = [(kind, number)]
        if kind == "pr":
            issue = _door_issue(env, number)
            if issue is None:
                return f"PR #{number} could not be read to find its issue"
            targets += [("issue", issue)] if issue else []
        for route, target in targets:
            labels = _door_labels(env, route, target, wanted)
            if labels is None:
                return f"the labels of {route} #{target} could not be read"
            if labels:
                return f"{route} #{target} is labelled {', '.join(labels)}"
    for pr in scope:
        classes = _door_points(env, pr)
        if classes is None:
            return f"the review comments of PR #{pr} could not be read"
        if classes:
            return f"PR #{pr} has an open {', '.join(classes)} review point"
    return ""


def run_restore_failed(env, failure, *, kind, number, hooks, episode=""):
    """End a run whose worktree cannot be trusted using only the item already in hand."""
    remove = ("agent-review", "agent-fix") if kind == "pr" else ("agent-wip",)
    url = f"https://github.com/{env.repo.gh_repo}/{'pull' if kind == 'pr' else 'issues'}/{number}"
    perform(env, RUN_RESTORE_FAILED, kind=kind, number=number, item=str(number), episode=episode,
            title=f"{kind.upper() if kind == 'pr' else 'Issue'} #{number}: worktree restore failed",
            text=f"{failure.result['restore_check']}. Worktree left as it is. Log {failure.result['log']}. {url}",
            hooks=hooks, remove=remove)


def perform(env, reason, *, kind, number, title, text, hooks, remove=(), item="", episode="",
            snapshot="", revalidate=None, after_labels=None, observed_actions=None,
            transient=False, continuation=None, resume=False, fallback=False, before_labels=None, grant_round="",
            fields=None, loop_facts=False, facts="", head="", evidence=None):
    """Validate REASON, apply its rule or advisor action, and on handoff run labels/telemetry/notify.

    KIND is "pr" or "issue". REMOVE is labels to drop before adding ready-for-human. AFTER_LABELS
    receives the gh result when the caller must react to a failed swap. Recovery actions other
    than handoff are returned for the caller to execute; handoff side effects have already run.
    For eligible category-1 reads, TRANSIENT schedules a deferred attempt and RESUME consumes
    a due attempt (RETRY) or waits (DEFER). Review lookup also accepts a missing expected comment.
    FALLBACK lets the caller apply its normal rule when no grant is made. A terminal handoff comments
    its reason before it labels the item. A caller that explains it itself posts from BEFORE_LABELS,
    which runs there instead.
    GRANT_ROUND names the completed round at a round limit: it never gets a second grant (ADR 0014).
    FIELDS are extra keys for the advisor's decision record. FACTS is a runner-facts line the advisor
    keeps in its decision and the handoff note repeats after its reason (#725). HEAD is the head the PR
    was approved at; the hand-off comment's marker records it (#874). EVIDENCE (an Evidence) replaces TEXT
    with the failed run's fitted evidence and adds the log tail to the notification (#920).
    Raises UnknownReason before any side effect when REASON is not in the table.
    """
    entry = REASONS.get(reason)
    if entry is None:
        raise UnknownReason(f"unlisted handoff reason: {reason!r}")
    episode = str(episode or item or number)
    if evidence:
        text = fit_why(env, evidence)

    def finish(decision=None, door=None):
        """DOOR is (why, options) of a one-way door: the comment then asks the question with its options."""
        if fallback:
            return Result(HANDOFF, decision, False)
        asked = text
        if door:
            options = [*(action for action in door[1] if action != HANDOFF), HANDOFF]
            # The question and the match details each get their own bound, so the options always fit
            # inside the comment's cap.
            asked = lambda: (f"{_sanitize(env, text() if callable(text) else text, QUESTION_CAP)}\n\n"
                             f"One-way door: {_sanitize(env, door[0], DOOR_CAP)}.\n"
                             f"Options: {', '.join(options)}.")
        return _finish(env, reason, entry, kind=kind, number=number, title=title, text=asked, hooks=hooks,
                       remove=remove, item=item, episode=episode, after_labels=after_labels,
                       decision=decision, before_labels=before_labels, required=bool(door), head=head, door=door,
                       evidence=evidence)

    if reason in RETRY_REASONS:
        # The ADR merge replays a transport failure, then hands off with its usual observation (#151).
        scheduled = _category1(env, reason, item=str(item or number), episode=episode,
                               transient=transient, continuation=continuation, resume=resume)
        if scheduled is not None:
            return scheduled

    # Every hand-off consults the advisor once for its stop (ADR 0032), with the recoveries the caller's
    # evidence supports or HANDOFF alone. Rules ran first above. The one exception is the redo with the
    # alternate vendor interrupted too (ADR 0015 step 4).
    key = str(item or number)
    if reason == "dev_run_failed" and _second_interruption(env, key):
        return finish()
    mode = _mode(env, entry)
    if fallback and reason in RETRY_REASONS:   # exhausted: the caller's own hand-off consults for the stop
        return finish()
    kept = None if fallback or mode == "off" else advisor.published(env, reason, key)
    if kept:   # the label write of this hand-off failed: publish the same record, consult no more
        return finish(*kept)
    standalone = entry.category in (1, 4) or not entry.actions
    if standalone:
        offered = ()
    elif observed_actions is not None:
        offered = tuple(a for a in entry.actions if a in observed_actions)
    elif entry.mode == "live" and "extra_round" in entry.actions:
        offered = ("extra_round",)
    else:
        offered = ()
    if mode == "off":
        earlier = offered or (observed_actions is None and not standalone)
        return finish(advisor.saved_attempt(env, reason, number, kind) if earlier else None)
    # A one-way door already decided and recorded (by a fallback call, or before an interruption) is
    # repeated before any recovery is evaluated again: its refusal is never asked or resumed twice.
    replay = advisor.pending_door(env, reason, number, kind) if mode == "live" else None
    if replay:
        return finish(replay[0], (replay[2], replay[1]))
    # The same stop again (a publishing call after a fallback call that already settled it) never consults twice.
    same = advisor.same_stop(env, reason, number, kind) if mode == "live" else None
    if same:
        return finish(same)
    door = one_way_door(env, kind, number)
    typed = entry.mode == "observe" or any(action not in advisor.GRANTING for action in offered)
    focus = snapshot or _minimal_snapshot(env, reason, kind, number, title, text)
    decision = advisor.advise(env, reason, number, episode_block.build(env, kind=kind, number=number, reason=reason, focus=focus),
                             offered, task_kind=kind,
                             revalidate=revalidate, rule=HANDOFF, mode=mode, terminal=not offered, spent_handoff=True,
                             category=entry.category if typed else None, grant_round=grant_round, fields=fields,
                             loop_facts=loop_facts, facts=facts, one_way=door,
                             question=_sanitize(env, text() if callable(text) else text) if (door or mode == "live") else "")
    effective_door = door or decision.one_way_door
    if effective_door and mode == "live":
        return finish(decision, (effective_door, tuple(dict.fromkeys((*(() if decision.spent else offered), HANDOFF)))))
    if decision.action == HANDOFF:
        return finish(decision)
    return Result(decision.action, decision, False)
