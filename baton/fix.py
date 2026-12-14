"""Fix runs for the bash runner (migration slice 4b, #275): `fix_pr`, `reply_fix` and
`verify_with_fixes` of run.sh.

A fixer addresses feedback on a PR in its worktree; the runner posts the reply, applies the
description and task requests, verifies the commits (with repair runs), records who wrote
what, pushes, and refreshes the checks. Every gate that stops hands the PR to the
owner the same way: label ready-for-human, a telemetry handoff, a Telegram message.

Prints JSON for the bash caller, which keeps `defer_vendor` (it exits the item's subshell):
    rc            0 done, 1 handed to the owner or failed, 75 deferred
    defer_vendor  with `defer`: the vendor to rest and why; empty unless rc is 75
    failure, rounds   (verify) the last check's output and the repair runs made
"""

from . import git_retry, session, statefile
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from . import after_merge, agents, base_note, baseline, design_findings, dispatch, e2e_gate, fix_gate, hooks as telemetry, md, notify, pick, pr as pr_helpers, pr_contract, prompts, recovery, restart, scratch, tiers, vendors, verify_report
from .common import Deferred, Exhausted, RestoreFailed, changed, child_env, git, git_result, model_suffix, outcome_line, push, valid_model

REPLY_CAP = 60000
PARTIAL_NOTE_CAP = 1000   # of a cut-off reply, in the handoff note
PUSH_SUPERSEDED = 80
PARTIAL_REFUSED = "A fix cannot publish a body that would make this a partial task PR (ADR 0043)"
UNCONFIRMED_DESCRIPTION = "The runner could not confirm whether the description edit landed"
# The verify output a repair run gets in its prompt: the status lines and failure report whole,
# then the end of the tail, where the errors are (failure_excerpt). The whole
# output stays in the failure file (#38: a Claude agent could not read the ctx dir with the shell).
FAILURE_PROMPT_CAP = 20000


def append_verify_record(logs, record):
    """One JSON line in LOGS/verify-records.jsonl, by the protocol bin/verify.sh follows (#724): an exclusive flock
    on the shared lock file across the torn-tail check and the append, a leading newline after a fragment, one
    O_APPEND write. Best effort: a failure is reported, never raised."""
    try:
        data = (json.dumps(record) + "\n").encode()
        lock = os.open(Path(str(logs), ".verify-records.lock"), os.O_WRONLY | os.O_CREAT, 0o666)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            statefile.append_line(Path(str(logs), "verify-records.jsonl"), data)
        finally:
            os.close(lock)   # releases the lock
    except OSError as error:
        try:
            notify.log(f"the verify record was not written: {error}")
        except OSError:
            pass


def failure_excerpt(failure):
    """FAILURE for a prompt: the status lines and the failure report (capped already) whole, then the end of the tail."""
    if len(failure) <= FAILURE_PROMPT_CAP:
        return failure
    index = failure.find(verify_report.TAIL_MARKER)
    if index >= 0:
        head, tail = failure[:index], failure[index + len(verify_report.TAIL_MARKER):]
        room = FAILURE_PROMPT_CAP - len(head) - len(verify_report.TAIL_MARKER)
        if room > 0:
            cut = len(tail) - room
            return (f"{head}{verify_report.TAIL_MARKER}\n[... first {cut} characters of the tail cut; see the failure file ...]\n"
                    + tail[-room:])
    return f"[... first {len(failure) - FAILURE_PROMPT_CAP} characters cut; see the failure file ...]\n" + failure[-FAILURE_PROMPT_CAP:]


def uncommitted(wt):
    """(porcelain status, why it could not be read) of WT after the execute bits are synced and provisioned
    files are left out. The dev stage's ready check and a no-commit fix both ask this; each judges the result."""
    sync_executable_bits(wt)
    try:
        paths = restart.pathspecs(restart.provisioned_excludes(wt, require_untracked=True))
    except restart.Failed as exc:
        return "", str(exc)
    result = git_result(wt, "status", "--porcelain", *paths)
    if result.returncode != 0:
        return "", f"git status could not be read in {wt}: {(result.stderr or '').strip()}"
    return result.stdout.rstrip("\n"), ""


def sync_executable_bits(wt):
    """Set the execute bits on disk for files the index records as 100755 and whose content is the index copy.

    An agent without chmod makes a file executable with `git add --chmod=+x`; this brings the disk in line before
    a clean-tree check. Only a plain, singly linked file inside WT is touched; any failure leaves the path as it is.
    """
    try:
        listing = subprocess.run(["git", "-C", str(wt), "ls-files", "-s", "-z"], capture_output=True, env=child_env())
        root = Path(wt).resolve()
    except OSError:
        return
    if listing.returncode:
        return
    for entry in listing.stdout.split(b"\0"):   # bytes: a file name need not be UTF-8
        meta, _, name = os.fsdecode(entry).partition("\t")
        fields = meta.split()
        if len(fields) != 3 or fields[0] != "100755" or fields[2] != "0":
            continue
        try:
            path = root / name
            info = os.lstat(path)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & stat.S_IXUSR
                    or not path.resolve().is_relative_to(root)):
                continue
            if git(root, "--literal-pathspecs", "-c", "core.fileMode=false", "diff", "--quiet", "--", name) is None:
                continue
            os.chmod(path, info.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            continue


class Runner:
    # Design findings (#96): the review loop sets these on the runner it hands to fix_pr.
    loop_id = ""        # the review loop's id, carried by every fix comment it posts
    design_ids = ()     # the open design findings the fixer must answer
    design_only = False  # no Must fix in the feedback: only design findings
    design_reply = ()   # the reply's `## Design findings` lines, read by fix_pr
    review_round_fix = False   # set by the review loop: retry alternates rank by burn rate (#428)
    round_reviewer = ""   # set with it: the vendor whose findings these are, the last-resort fixer
    reviewed_model = ""   # the model that review ran on
    must_fix = None       # the code review's `## Must fix` section the review loop hands this round (#670); None: not handed
    screenshot_must_fix = False   # the screenshot review has Must fix items this round too

    @session.scoped
    def __init__(self, env=None, hooks=None, pr=0, round=""):
        env = session.resolve(env)
        env = tiers.carry(env, "fix", env.runtime.issue, pr or env.runtime.pr)
        self.env, self.round = env, round
        self.state, self.ctx = str(env.dirs.state), str(env.dirs.ctx)
        self.repo, self.self_dir = env.repo.gh_repo, Path(str(env.config.paths.self_dir))
        self.max_verify = int(env.config.scheduling.max_verify_fixes or 2)
        self.pr, self.reply, self.gate_result = pr, "", ""
        self.compare_base = False  # dev.run and the review loop's fix step set it: a red verify is compared with the pinned base (ADR 0041)
        self.verify_outcome = {"disposition": "failed", "comparison": None}
        self.confirmed = baseline.Comparison(sha="")   # failures confirmed on the pinned base, across red checks
        self.base_seen = {}        # their base runs, reused for the same SHA
        self.restored_follow_ups = []   # the `[bug]` entries a saved continuation carried here (#748)
        self.handed_off = False    # set once handoff() labels the PR; callers tell it apart from rc 1
        self.push_feedback = None
        self.changed_input = ""
        self.ci_failed_head = ""
        self.push_caller = "ci" if round == "ci" else "review" if round else "standalone"
        self.last_fixer = ""
        self.discard_by = self.discard_model = ""   # the run whose description was discarded (travels with the discard)
        self.attempt_authors = []
        self.prior_author = ""   # the earlier reply producer whose commits this attempt carries
        self.retry_context = {}
        self.retry_start = None
        self.posted = []         # the comments this run posted on the PR
        self.partial_note = ""   # the text of a run that ended without a RESULT line, for the owner
        self.required_retry_label = ""
        self.owner_triggered = False   # fix_pr sets it; dispatch_fixer keeps the owner scope on retries
        self.verification_progress = None
        self.base_evidence = None   # what the writer's prompt said of origin/main (base_note); None: unknown
        self.gate_reply = None      # the reply this attempt's agent gave the answer gate; None: no agent ran (#670)
        self.gate_snapshot = None   # what the gate counted this attempt, kept in a checks continuation
        self.gate_cleared = False   # the gate passed and no screenshot Must fix needs the no-commit hand-off
        self.gate_checks_done = False   # a checks write landed in this round
        self.gate_unanswered = []   # [(number, why)] of the last failed attempt, for the retry prompt
        self.gate_replies = []      # the replies of this round's attempts that reached the gate
        self.checks_written = False
        self.hooks = hooks or telemetry.from_env(env, issue=env.runtime.issue, pr=pr, round=round)

    # --- the owner handoff every gate shares ---
    def handoff(self, pr, reason, title, text, *, resume=False, transient=False, continuation=None, **recovery_kw):
        """Label the PR for the owner, record why, say so on Telegram; rc 1 on handoff."""
        from . import handoff as owner_handoff
        episode = self.env.runtime.issue or str(pr)
        result = owner_handoff.perform(
            self.env, reason, kind="pr", number=pr,
            title=title, text=text + self.partial_note, hooks=self.hooks, item=str(pr), episode=str(episode),
            resume=resume, transient=transient, continuation=continuation, **recovery_kw)
        if result.action == owner_handoff.DEFER:
            raise Deferred("handoff-retry", reason, lends_slot=False)
        if result.action == owner_handoff.RETRY:
            return result
        if result.handed_off:
            if reason == owner_handoff.FIX_PUSH:
                self.push_flag(pr).unlink(missing_ok=True)
            self.handed_off = True
            recovery.clear(self.env, str(episode), str(pr))
            return 1
        return result

    def retry_binding(self, wt, pr):
        return recovery.worker_fingerprint(wt, pr, round_s=self.round, extra=self.retry_context,
                                           required_label=self.required_retry_label)

    def compare_retry(self, wt, pr, pushed):
        """One fresh read against the retry start: (state, changed, what could not be read or compared)."""
        state = recovery.worker_state(wt, pr, round_s=self.round, extra=self.retry_context,
                                      required_label=self.required_retry_label)
        start, current, changed = self.retry_start, state.current, state.changed
        if start:
            heads = {start["remote_head"]}
            if pushed:
                heads.add(current.get("local_head"))
            # Without the local head, our own push cannot be told from another one.
            if "remote_head" in current and (not pushed or "local_head" in current):
                changed = changed or current["remote_head"] not in heads
            changed = changed or any(key in current and current[key] != start[key]
                                     for key in ("base", "head_ref", "feedback"))
        return state, changed, state.unreadable or (() if start else ("no retry start to compare with",))

    def evidence_without_late_comments(self, seen, data):
        """The pr_evidence of DATA without the comments this run posted that SEEN, the comments of
        an earlier read, did not show yet (#417). Each posted body leaves out at most one."""
        def text(body):
            return body.replace("\r\n", "\n").rstrip()

        comments = list(data["comments"])
        shown = [text(comment["body"]) for comment in seen]
        for body in map(text, self.posted):
            if body in shown:
                shown.remove(body)
                continue
            for index, comment in enumerate(comments):
                if text(comment["body"]) == body:
                    del comments[index]
                    break
        return recovery.pr_evidence({**data, "comments": comments})

    def retry_picker(self, pr):
        return dict(mode="rate" if self.review_round_fix else "contrib",
                    candidates=pick.all_vendors(self.env), pr=str(pr),
                    issue=self.env.runtime.issue, round_reviewer=self.round_reviewer)

    def recover(self, pr, reason, title, detail, vendor, *, wt, repairs_used=0, head="",
                validation_error="", pushed=False, before_labels=None):
        from . import advisor
        episode = self.env.runtime.issue or str(pr)
        budget = {"verify_repairs": max(0, self.max_verify - repairs_used),
                  "repairs_used": repairs_used, "authors": self.attempt_authors, "head": head,
                  "base_sha": getattr(self, "verified_base", ""),
                  "follow_ups": self.follow_up_entries(f"https://github.com/{self.repo}/pull/{pr}"),
                  "base_note": self.base_evidence,
                  "validation_error": validation_error}
        def binding():
            state, changed, unavailable = self.compare_retry(wt, pr, pushed)
            return None if changed or unavailable else state.current

        first, changed, unavailable = self.compare_retry(wt, pr, pushed)
        saved = None if changed or unavailable else first.current
        seen = first.data.get("comments", [])

        def revalidate():
            """True, False for a found change, or why nothing could be compared (#417)."""
            state, changed, unavailable = self.compare_retry(wt, pr, pushed)
            if changed:
                return False
            if saved is not None:
                current = dict(state.current)   # without the fields that could not be read
                if state.data:
                    current["pr_evidence"] = self.evidence_without_late_comments(seen, state.data)
                if any(saved.get(key) != value for key, value in current.items()):
                    return False
                if not unavailable:
                    saved.update(state.current)   # the grant binds what is visible now
                    return True
            return advisor.Unrevalidated("revalidation unavailable: "
                                         + ", ".join(unavailable or ("no saved fingerprint to compare with",)))

        result = recovery.request(
            self.env, episode, pr, reason, "fixer", vendor, detail, saved, binding,
            lambda text=detail, **kw: self.handoff(
                pr, reason, title, text, **({"before_labels": before_labels} if before_labels else {}), **kw),
            revalidate=revalidate, budget=budget, local=reason == "fix_verify_failed",
            exclusions=getattr(self, "retry_exclusions", ()), **self.retry_picker(pr))
        return (result[0]["action"], result[1], budget["verify_repairs"]) if result else ("handoff", vendor, 0)

    def resume(self, pr, wt, *, verify_only=False):
        episode = self.env.runtime.issue or pr
        try:
            saved = recovery.load(self.env, episode, pr)
        except recovery.RecoveryUnreadable:
            saved = None
        saved_reason = saved["reason"] if saved and saved["reason"].startswith("fix_") else "fix_run_failed"
        selected = recovery.resume(
            self.env, episode, pr,
            lambda reason: reason == "fix_verify_failed" if verify_only else reason.startswith("fix_"),
            lambda: self.retry_binding(wt, pr),
            lambda text: self.handoff(pr, saved_reason, f"PR #{pr} needs you", text),
            role="fixer", local=lambda record: record["reason"] == "fix_verify_failed", **self.retry_picker(pr))
        if selected:
            self.attempt_authors = list(selected[0]["remaining_budget"].get("authors", ()))
        return selected

    def dispatching(self, pr, wt):
        """Consume a saved grant before the step it allows runs (see recovery.dispatching)."""
        return recovery.dispatching(self.env, self.env.runtime.issue or pr, pr,
                                    lambda: self.retry_binding(wt, pr), role="fixer")

    def verify_retry(self, wt, base, vendor, kind, number, *, repairs, repairs_before, binding=None):
        episode = self.env.runtime.issue or number
        self.verification_progress = recovery.verification_progress(self.env, episode, number, vendor)
        binding = binding or (lambda: self.retry_binding(wt, number))
        try:
            with recovery.dispatching(self.env, episode, number, binding):
                return self.verify(wt, base, vendor, kind, number, repairs=repairs, repairs_before=repairs_before)
        finally:
            self.verification_progress = None

    def pr_head_branch(self, pr):
        """The PR's headRefName from GitHub, or '' when unreadable."""
        try:
            data = pr_helpers.view(pr, "headRefName")
        except ValueError:
            return ""
        branch = data.get("headRefName") if isinstance(data, dict) else ""
        return branch.strip() if isinstance(branch, str) else ""

    def finish_verified(self, pr, wt, fixer, *, prefix="", description_rc=0, description_reason=""):
        url = f"https://github.com/{self.repo}/pull/{pr}"
        reply = agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY
        return self.push_with_retry(pr, wt, "HEAD", next_step="done", url=url, who=prefix, fixer=fixer,
                                    description_rc=description_rc, description_reason=description_reason,
                                    clear_cursor=reply)

    def add_author(self, vendor):
        if vendor not in self.attempt_authors:
            self.attempt_authors.append(vendor)

    def push_episode(self, pr):
        return self.env.runtime.issue or str(pr)

    def capture_push_feedback(self, pr):
        from .review import owner_feedback_digest, read_feedback_history
        history, _ = read_feedback_history(self.repo, pr, pr_helpers.gh)
        return owner_feedback_digest(self.env.owner, history) if history is not None else None

    def push_disposition(self, pr, binding):
        """Revalidate the saved operation before touching the remote or running its continuation."""
        def disposition(data):
            if not isinstance(data, dict):
                return "retry"
            if data.get("state") in ("CLOSED", "MERGED"):
                return "superseded"
            labels = data.get("labels")
            if data.get("state") != "OPEN" or not isinstance(labels, list) or any(
                    not isinstance(label, dict) or not isinstance(label.get("name"), str) for label in labels):
                return "retry"
            return "paused" if any(label["name"] == "ready-for-human" for label in labels) else "ok"

        try:
            status = disposition(pr_helpers.view(pr, "state,labels"))
        except ValueError:
            return "retry"
        if status != "ok":
            return status
        if issue := binding["issue"]:
            result = pr_helpers.gh("issue", "view", issue, "-R", self.repo, "--json", "state,labels")
            try:
                data = json.loads(result.stdout) if result.returncode == 0 else None
            except ValueError:
                data = None
            status = disposition(data)
            if status != "ok":
                return status
        feedback = self.capture_push_feedback(pr)
        if feedback is None:
            return "retry"
        return "ok" if feedback == binding["feedback"] else "changed"

    def push_flag(self, pr):
        """Says a fix push is waiting, so a lost record fails closed instead of rerunning the worker."""
        return Path(self.state, f"fix-push-waiting-{pr}")

    def read_push(self, pr):
        """The validated saved fix push for this PR, or None; raises RetryUnreadable when damaged."""
        from . import handoff as owner_handoff
        found = owner_handoff.load_retry(self.env, self.push_episode(pr), owner_handoff.FIX_PUSH, str(pr))
        if found and (found["continuation"]["issue"] or str(pr)) != self.push_episode(pr):
            raise owner_handoff.RetryUnreadable("the saved issue does not match the push operation")
        return found

    def waiting_push(self, pr):
        """A saved fix push for this PR, or None; hands off when the record is damaged or missing."""
        from . import handoff as owner_handoff
        try:
            found = self.read_push(pr)
        except owner_handoff.RetryUnreadable as exc:
            self.handoff(pr, owner_handoff.FIX_PUSH, f"PR #{pr}: pushing fix failed",
                         f"Could not read the saved push operation: {exc}")
            return "unreadable"
        if found is None and self.push_flag(pr).exists():
            self.handoff(pr, owner_handoff.FIX_PUSH, f"PR #{pr}: pushing fix failed",
                         "The saved push operation is missing; not running the fixer again.")
            return "unreadable"
        return found

    def finish_push(self, pr, binding, url):
        """Continuation after a landed or freshly successful fix push (#151)."""
        from . import handoff as owner_handoff
        self.adopt_discard(binding)
        if binding["next"] == "handoff":
            reason = binding["handoff_reason"]
            title = (f"PR #{pr} has questions" if reason == "fix_needs_info"
                     else f"PR #{pr} fix failed ({binding['fixer']})")
            return self.handoff(pr, reason, title, f"{binding['outcome']} {url}")
        who = binding.get("who") or ""
        waiting = self.waiting_meta(pr, owner_handoff.FIX_CHECKS)
        if waiting == "unreadable":
            return 1
        return self.refresh_checks(
            pr, who, url, consume=False, pending=waiting, fixer=binding.get("fixer") or "",
            description_rc=binding.get("description_rc") or 0,
            description_reason=binding.get("description_reason") or "",
            clear_cursor=bool(binding.get("clear_cursor")), follow_ups=binding.get("follow_ups") or ())

    def acknowledge_push(self, pr):
        """Retire a push after the caller has durably advanced."""
        from . import handoff as owner_handoff
        flag = self.push_flag(pr)
        if flag.exists():
            pr_helpers.checks_file(self.ctx, pr).unlink(missing_ok=True)
            flag.unlink(missing_ok=True)
        owner_handoff.clear_retry(self.env, self.push_episode(pr), owner_handoff.FIX_PUSH, str(pr))

    def continue_push(self, pr, pending, url):
        from . import handoff as owner_handoff
        if pending.get("phase") == "finished":
            return 0
        binding = pending["continuation"]
        branch = binding["branch"]
        git_retry.run(
            ["git", "-C", binding["wt"], "fetch", "-q", "origin",
             f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            capture_output=True, text=True)
        self.base_evidence = binding.get("base_note")
        error = base_note.write_landed_record(
            self.env.dirs.state, branch, binding["commit"], self.base_evidence, "fix",
            remote=binding["remote"])
        if error:
            notify.log(f"PR #{pr}: recording the writer's base failed: {error}")
        if binding["next"] == "recover":
            return self.recover_pushed_fix(pr, binding, url)
        rc = self.finish_push(pr, binding, url)
        if rc == 0:
            owner_handoff.restore_retry(self.env, self.push_episode(pr), owner_handoff.FIX_PUSH, str(pr),
                                        {**pending, "phase": "finished"})
        else:
            self.acknowledge_push(pr)
        return rc

    def push_partial_fix(self, pr, wt, ref, url, outcome, fixer, source, feedback, head):
        if outcome.startswith("RESULT: needs-info"):
            return self.push_with_retry(pr, wt, ref, next_step="handoff", url=url, outcome=outcome,
                                        handoff_reason="fix_needs_info", fixer=fixer)
        start = self.retry_start
        context = {
            "source": source, "feedback": feedback, "head": head, "owner_triggered": self.owner_triggered,
            "authors": self.attempt_authors, "partial_note": self.partial_note,
            "start": {key: start[key] for key in ("base", "head_ref", "feedback", "remote_head")} if start else None,
        }
        return self.push_with_retry(pr, wt, ref, next_step="recover", url=url, outcome=outcome,
                                    handoff_reason="fix_run_failed", fixer=fixer, recovery_context=context)

    def recover_pushed_fix(self, pr, binding, url):
        wt, fixer = binding["wt"], binding["fixer"]
        context = binding["recovery"]
        source, feedback, head = context["source"], context["feedback"], context["head"]
        self.last_fixer = fixer
        self.attempt_authors = list(context["authors"])
        self.retry_start = context["start"]
        self.owner_triggered = context["owner_triggered"]
        self.partial_note = context.get("partial_note", "")
        self.retry_context = {"fix_feedback": recovery.feedback_digest(feedback), "fix_source": source}
        episode = self.push_episode(pr)
        try:
            saved = recovery.load(self.env, episode, pr)
        except recovery.RecoveryUnreadable as error:
            rc = self.handoff(pr, "fix_run_failed", f"PR #{pr} fix failed ({fixer})", str(error))
        else:
            # Selection may have deferred after recovery saved its grant for this push.
            if (saved and saved["role"] == "fixer" and saved["reason"] == "fix_run_failed"
                    and saved["failed_vendor"] == fixer
                    and saved["fingerprint"].get("local_head") == binding["commit"]):
                selected = self.resume(pr, wt)
                rc = 1 if not selected else 0
                if selected:
                    _, fixer = selected
            else:
                action, fixer, _ = self.recover(
                    pr, "fix_run_failed", f"PR #{pr} fix failed ({fixer})", f"{binding['outcome']} {url}",
                    fixer, wt=wt, head=head, pushed=True)
                rc = 1 if action == "handoff" else 0
        self.acknowledge_push(pr)
        if rc:
            return rc
        return self.dispatch_fixer(pr, wt, fixer, source, feedback, head)

    def push_with_retry(self, pr, wt, ref, *, next_step, url, upstream=False, outcome="",
                        handoff_reason="", description_rc=0, description_reason="", who="",
                        fixer="", clear_cursor=False, recovery_context=None, pending=None):
        """Save before pushing, or consume a due attempt before reconciling (#151)."""
        from . import handoff as owner_handoff
        episode = self.push_episode(pr)
        reason = owner_handoff.FIX_PUSH
        title = f"PR #{pr}: pushing fix failed"
        text = f"PR #{pr}: pushing fix failed"
        initial = pending is None
        if not initial:
            binding = pending["continuation"]
            next_step, outcome = binding["next"], binding["outcome"]
            self.partial_note = (binding.get("recovery") or {}).get("partial_note", "")
        note = f" (worker: {outcome})" if outcome else ""
        unreadable = f"{text}: could not observe the remote ref{note}. {url}"
        if not initial:
            if not pending.get("phase") and int(owner_handoff.clock()) < pending["due"]:
                raise Deferred("handoff-retry", reason, lends_slot=False)
            if binding["caller"] != self.push_caller or binding["wt"] != str(wt):
                return self.handoff(pr, reason, title, f"{text}: the saved caller or worktree changed{note}. {url}")
            disposition = self.push_disposition(pr, binding)
            if disposition == "superseded":
                from . import advisor
                advisor.finish_episode(self.env, "pr", pr, "superseded")
                Path(self.state, f"review-pending-{pr}").unlink(missing_ok=True)
                self.acknowledge_push(pr)
                return PUSH_SUPERSEDED
            if disposition == "paused":
                raise Deferred("handoff-retry", reason, lends_slot=False)
            if disposition == "changed":
                return self.handoff(pr, reason, title, f"{text}: owner feedback changed{note}. {url}")
            if pending.get("phase"):
                if disposition == "ok" and owner_handoff.check_push_landed(binding, allow_detached=True) == "landed":
                    return self.continue_push(pr, pending, url)
                return self.handoff(pr, reason, title, f"{text}: could not confirm the landed push{note}. {url}")
        if initial:
            if self.push_feedback is None:   # a recovery step re-entered past fix_pr's own capture
                self.push_feedback = self.capture_push_feedback(pr)
            branch = self.pr_head_branch(pr)
            if not branch:
                return self.handoff(pr, reason, title, f"{text}: could not read PR head branch{note}. {url}")
            current = git(wt, "branch", "--show-current")
            if current is None:
                return self.handoff(pr, reason, title, f"{text}: local commit or branch missing{note}. {url}")
            if current and current != branch:
                return self.handoff(pr, reason, title, f"{text}: local inputs changed{note}. {url}")
            if self.env.repo.signoff:
                from .common import sign_off
                if not sign_off(wt):
                    return self.handoff(pr, reason, title, f"{text}: sign-off failed{note}. {url}")
            commit = git(wt, "rev-parse", "HEAD")
            if not commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
                return self.handoff(pr, reason, title, f"{text}: local commit or branch missing{note}. {url}")
            remote, unreadable_transient = owner_handoff.observe_remote(wt, branch)
            if remote is None and not unreadable_transient:
                return self.handoff(pr, reason, title, unreadable)
            binding = {
                "pr": str(pr), "issue": str(self.env.runtime.issue or ""), "commit": commit,
                "branch": branch, "ref": ref if ref in ("HEAD", branch) else "HEAD", "remote": remote, "upstream": upstream,
                "wt": str(wt), "next": next_step, "outcome": outcome,
                "handoff_reason": handoff_reason, "description_rc": description_rc,
                "description_reason": description_reason or "", **self.discard_fields(), "who": who, "fixer": fixer,
                "clear_cursor": clear_cursor, "feedback": self.push_feedback,
                "caller": self.push_caller, "ci_head": self.ci_failed_head,
                "base_note": self.base_evidence, "follow_ups": self.follow_up_entries(url),
            }
            if recovery_context is not None:
                binding["recovery"] = recovery_context
            self.push_flag(pr).write_text(str(self.env.runtime.issue or ""))
            pending = owner_handoff.prepare_retry(self.env, episode, reason, str(pr), binding)
            if pending is None:
                return self.handoff(pr, reason, title, f"{text}: the push inputs could not be saved{note}. {url}")
            self.clear_task_write(pr)
            Path(self.state, f"slot-deferred-{pr}").unlink(missing_ok=True)
        elif pending["attempts"] < owner_handoff.MAX_ATTEMPTS:
            # Keep the pre-resume attempts: resume already consumed one on disk (#151).
            result = self.handoff(pr, reason, title, f"{text}{note}. {url}", resume=True)
            if result == 1:
                return 1
            binding = result.continuation
            if disposition != "ok":
                if pending["attempts"] + 1 < owner_handoff.MAX_ATTEMPTS:
                    raise Deferred("handoff-retry", reason, lends_slot=False)
                return self.handoff(pr, reason, title, f"{text}: could not verify the owner inputs{note}. {url}")
            if binding["remote"] is None:
                if not owner_handoff.check_push_local(binding, allow_detached=True):
                    return self.handoff(pr, reason, title, f"{text}: local inputs changed{note}. {url}")
                # Nothing was pushed yet, so what origin holds now is the pre-push state.
                remote, unreadable_transient = owner_handoff.observe_remote(wt, binding["branch"])
                if remote is not None:
                    consumed = owner_handoff.load_retry(self.env, episode, reason, str(pr))
                    binding = owner_handoff.save_push_baseline(self.env, episode, str(pr), consumed, remote)
                    pending = {**pending, "continuation": binding}
                elif not unreadable_transient:
                    return self.handoff(pr, reason, title, unreadable)

        binding = pending["continuation"] if initial else binding
        pushed = None
        if binding["remote"] is None:
            status = "retry"   # origin could not be read yet; retry before any push
        else:
            status = owner_handoff.check_push_landed(binding, allow_detached=True)
        if status == "absent" and (initial or pending["attempts"] < owner_handoff.MAX_ATTEMPTS):
            # Push the saved commit to that destination; never force (#151).
            pushed = push(binding["wt"], f"{binding['commit']}:refs/heads/{binding['branch']}",
                          upstream=binding["upstream"], signoff=False)
            if pushed:
                status = "landed"
            else:
                # A lost response may still have updated the remote: look before retrying.
                status = owner_handoff.check_push_landed(binding, allow_detached=True)
                if status != "landed" and not pushed.transient:
                    detail = pushed.detail or "permanent push failure"
                    return self.handoff(pr, reason, title, f"{text}: {detail}{note}. {url}")
                if status == "absent":
                    status = "retry"
        if status == "landed":
            if not initial and disposition != "ok":
                return self.handoff(pr, reason, title, f"{text}: could not verify the owner inputs{note}. {url}")
            landed = {**owner_handoff.load_retry(self.env, episode, reason, str(pr)), "phase": "landed"}
            owner_handoff.restore_retry(self.env, episode, reason, str(pr), landed)
            return self.continue_push(pr, landed, url)
        if status in ("changed", "failed"):
            detail = "inputs changed or the remote is unreadable"
            return self.handoff(pr, reason, title, f"{text}: {detail}{note}. {url}")
        if status == "retry":
            attempts = pending["attempts"] + (0 if initial else 1)
            if attempts < owner_handoff.MAX_ATTEMPTS:
                now = int(owner_handoff.clock())
                owner_handoff.restore_retry(
                    self.env, episode, reason, str(pr),
                    {**pending, "attempts": attempts, "scheduled": now,
                     "due": now + owner_handoff.DELAYS[attempts]})
                raise Deferred("handoff-retry", reason, lends_slot=False)
        detail = getattr(pushed, "detail", "") or status
        return self.handoff(pr, reason, title, f"{text}: {detail}{note}. {url}")

    def comment(self, pr, body, failed=""):
        posted = pr_helpers.gh("pr", "comment", str(pr), "-R", self.repo, "--body", body)
        if posted.returncode == 0:
            self.posted.append(body)
        elif failed:
            notify.log(f"{failed}{pr_helpers.why(posted)}")

    def render(self, template, adapter=None, **pairs):
        return prompts.render(self.self_dir / template, list(pairs.items()), env=self.env, adapter=adapter)

    def agent(self, vendor, role, prompt, tag, wt, output="", env=None, *, continues_step=False, recover=None, verify_base=""):
        """One agent run; Deferred when the vendor cannot run now. VERIFY_BASE: the base the caller will pass `verify` for this run (a Claude run's verify request carries it, #638).
        RECOVER: the PR number; an interrupted run is resumed
        once, otherwise discarded and handed off (fix_interrupt.run raises Handoff, dispatch_fixer ends it)."""
        extra = {"continues_step": True} if continues_step else {}
        env = env or self.env
        if verify_base:
            env = env.with_runtime(verify_base=verify_base)
        if role == "fix" and vendor == self.round_reviewer:
            tier = tiers.step(env, "fix", env.runtime.issue, env.runtime.pr)
            model = vendors.reviewer_fix_model(vendor, self.reviewed_model, tier, env.runtime.fix_followup, env.config)
            # With no distinct model the route and its fallbacks stay, so the fix still runs.
            env = env.with_runtime(fix_model=model, fix_avoid_model=self.reviewed_model if model else "")
        settings = str(self.self_dir / "settings.json")
        if recover:
            from . import fix_interrupt
            return fix_interrupt.run(self, recover, wt, vendor, prompt, tag, output, env, settings, self.hooks)
        out = dispatch.dispatch(vendor, role, prompt, tag, str(wt), settings, output,
                                env, self.hooks, **extra)
        if out["rc"] == 75:
            raise Deferred(vendor, out["defer"])
        return out

    def follow_up_entries(self, url):
        """The `[bug]` entries for the failures confirmed on the pinned base, URL being the task: those a
        saved continuation restored and this runner's own, redacted (ADR 0041, #748)."""
        if not self.confirmed.outcomes:
            return list(self.restored_follow_ups)
        from . import advisor
        values = advisor.redaction_values(self.env)
        own = baseline.follow_ups(self.confirmed, url, redact=lambda text: advisor.redact(text, values))
        return [*self.restored_follow_ups, *(entry for entry in own if entry not in self.restored_follow_ups)]

    def stop_if_main_broken(self, pr, failure, rounds, who=""):
        """The one handoff of a verify that stopped because main fails the same checks (no retry grant,
        repair or push can fix it); None for any other outcome."""
        if self.verify_outcome["disposition"] != "main_broken":
            return None
        from . import advisor
        filed = after_merge.file_confirmed_bugs(
            pr, self.env.runtime.issue, self.follow_up_entries(f"https://github.com/{self.repo}/pull/{pr}"))
        failure = f"{failure}\n\n{after_merge.base_issue_note(filed)}" # the stop returns before the PR body carries the `[bug]` lines
        return self.handoff(pr, "main_broken", f"{who}PR #{pr}: main fails the same checks", failure,
                            snapshot=f"Decision point: main_broken. Repository {self.repo}, PR #{pr}.\n{failure}",
                            observed_actions=(advisor.HANDOFF,),
                            before_labels=lambda: self.verify_failed(pr, failure, rounds))

    # --- verify, with repair runs ---
    def e2e_gate(self, kind, number):
        """The gate hook's arguments the task's issue asks for, "" for none; ValueError when
        they can't be read or are malformed. A PR's issue is in its task marker."""
        def view(what, target):
            done = pr_helpers.gh(what, "view", str(target), "-R", self.repo, "--json", "body", "--jq", ".body")
            if done.returncode != 0:
                raise ValueError(f"reading {what} {target} failed")
            return done.stdout
        issue = number
        if kind != "issue":
            marker = pr_contract.MARKER.search(view("pr", number))
            if not marker or marker.group(2) == "partial":
                return ""
            issue = marker.group(1)
        return e2e_gate.parse(view("issue", issue), self.env.repo)

    def record_gate(self, wt, kind, number, line):
        """Remember the E2E gate's passing LINE and, for a PR, post it."""
        self.gate_result = line
        if line and kind != "issue":
            self.comment(number, f"<!-- baton-e2e-gate -->\n{line}, on {git(wt, 'rev-parse', '--short', 'HEAD')}. "
                         "The runner ran this.", f"PR #{number}: posting the E2E gate result failed")

    def verify_numbers(self, kind, number):
        """{issue, pr} a verify run belongs to, "" where the caller has none (#724)."""
        runtime = self.env.runtime
        issue = number if kind == "issue" else runtime.issue
        pr = number if kind == "pr" else (runtime.pr or self.pr)
        return {"issue": str(issue or ""), "pr": str(pr or "")}

    def record_disposition(self, run_id, disposition):
        record = {"type": "disposition", "id": run_id, "disposition": disposition, "at": time.strftime("%FT%TZ", time.gmtime())}
        append_verify_record(self.env.dirs.logs, record)

    def run_script(self, wt, base, tag, gate, results=None, *, gate_only=False, run_id="", issue="", pr=""):
        """One production verify.sh run (the hooks, VERIFY_ARTIFACTS and the report lines);
        GATE_ONLY skips the ordinary checks and runs the E2E gate alone. The verify hook writes its
        structured evidence to the RESULTS file the runner made."""
        repo = self.env.repo
        return session.run_process(
            [str(self.self_dir / "verify.sh"), str(wt), base], text=True, capture_output=True,
            env=child_env(VERIFY_TAG=tag, LOGS=str(self.env.dirs.logs), RUNNER_LOGS=str(self.env.config.paths.logs),
                          RUNNER_LOG_LABEL=notify.label(self.env), E2E_GATE=gate, CI_COMMAND=repo.ci_command.replace("{base}", base),
                          VERIFY_HOOK=str(repo.verify_hook or ""), GATE_HOOK=str(repo.gate_hook or ""),
                          VERIFY_RESULTS=str(results) if repo.verify_hook and results is not None else "",
                          VERIFY_SKIP_CHECKS="1" if gate_only else "", VERIFY_BY="runner", VERIFY_RUN_ID=run_id,
                          VERIFY_ISSUE=issue, VERIFY_PR=pr))

    def compare_with_base(self, wt, base, results_text, gate, kind, number, *, checked, tag):
        """Compare the failing tests of this verify (RESULTS_TEXT, the hook's results channel) with
        the pinned base (ADR 0041). CHECKED is the commit the red checks ran on.
        {disposition: continued | main_broken | failed, evidence: text for the repair prompt,
        failure: the failure to use instead, or ""}. Sets verify_outcome."""
        verdict = {"disposition": "failed", "evidence": "", "failure": ""}
        if self.confirmed.sha != self.verified_base:
            self.confirmed, self.base_seen = baseline.Comparison(sha=self.verified_base), {}
        from . import advisor
        values = advisor.redaction_values(self.env)
        redact = lambda text: advisor.redact(text, values)
        try:
            from .dev import copy_env_files
            record = baseline.load_nightly(self.env.dirs.state)
            comparison = baseline.compare(
                wt, self.verified_base, results_text, repo=self.env.repo, seen=self.base_seen,
                nightly=lambda identity: baseline.nightly_observations(record, self.verified_base, time.time(), identity),
                setup=lambda path: not copy_env_files(path, self.env.repo.env_files))
        except Exception as error:   # a comparison is a help; the ordinary failure path stays
            notify.log(f"{kind} #{number}: the base comparison failed: {error}")
            return verdict
        if comparison is None:
            return verdict
        for identity in comparison.of(baseline.PREEXISTING):
            self.confirmed.outcomes[identity] = comparison.outcomes[identity]   # kept for the follow-ups
        verdict["evidence"] = baseline.evidence(comparison, redact)
        self.verify_outcome = {"disposition": "failed", "comparison": comparison}
        notify.log(f"{kind} #{number}: " + verdict["evidence"].replace("\n", " "))
        if comparison.to_repair:
            if comparison.of(baseline.PREEXISTING, baseline.FLAKY):
                verdict["evidence"] += ("\nRepair only the failures that are not listed above as failing or flaky on the base; "
                                        "those are reported separately.")
            return verdict
        if comparison.of(baseline.FLAKY) or not comparison.complete:
            if not comparison.complete:
                verdict["evidence"] += ("\nThe verify hook did not prove that every ordinary check ran, "
                                        "so the matching failures do not qualify for continuation.")
            self.verify_outcome["disposition"] = verdict["disposition"] = "main_broken"
            return verdict
        if changed(wt, checked):
            verdict["failure"] = "The checks left uncommitted or untracked files, or moved HEAD."
            return verdict
        if gate:   # verify.sh skips the gate after a red check: run it alone, through the same script
            gate_id = uuid.uuid4().hex
            done = self.run_script(wt, self.verified_base, f"{tag}-gate", gate, gate_only=True, run_id=gate_id, **self.verify_numbers(kind, number))
            if done.returncode:
                self.record_disposition(gate_id, "gate_failed")
                verdict["failure"] = (done.stdout + done.stderr).rstrip("\n")
                return verdict
            if changed(wt, checked):
                self.record_disposition(gate_id, "dirty")
                verdict["failure"] = "The E2E gate left uncommitted or untracked files, or moved HEAD."
                return verdict
            self.record_disposition(gate_id, "gate_passed")
            line = next((text for text in done.stdout.splitlines() if text.startswith("E2E gate passed:")), "")
            self.record_gate(wt, kind, number, line)
        self.verify_outcome["disposition"] = verdict["disposition"] = "continued"
        return verdict

    def verify(self, wt, base, vendor, kind, number, *, repairs=None, repairs_before=0):
        """(rc, failure, rounds): rc 0 passed, 1 failed or refused, 75 deferred (Deferred).

        REPAIRS caps how many verification-fix runs may follow a red check. REPAIRS_BEFORE
        counts repairs already consumed earlier in the episode (#125 point 12). With `self.compare_base`,
        before the first repair, compare the failing tests with the pinned base (ADR 0041); the
        outcome is `self.verify_outcome`.
        """
        self.verify_outcome = {"disposition": "failed", "comparison": None}
        self.verified_base = git(wt, "rev-parse", base) or base   # a retry verifies the same commit
        try:
            gate = self.e2e_gate(kind, number)
        except ValueError as error:
            failure = f"E2E gate: {error}"
            notify.log(f"{kind} #{number}: {failure}")
            return 1, failure, 0
        failure_file = Path(self.ctx, f"{kind}-{number}-verify-failure.txt")
        # In scratch, the one place outside the worktree guard.sh lets a fixer write (#38).
        reply_file = scratch.path(self.env.dirs, f"verify-fix-{kind}", number)
        local_repairs, failure = 0, ""
        budget = self.max_verify if repairs is None else int(repairs)
        total_rounds = int(repairs_before)

        def dirty():
            return git(wt, "status", "--porcelain") != ""

        def event(result, started):
            self.hooks.task("verify", f"{kind}:{number}:{git(wt, 'rev-parse', 'HEAD')}:{result}",
                            "--ci-result", result, "--duration-ms", int(time.monotonic() - started) * 1000)
        sync_executable_bits(wt)
        while True:
            if dirty():
                failure = "Verification refused: uncommitted or untracked files remain."
                notify.log(f"{kind} #{number}: {failure}")
                return 1, failure, total_rounds + local_repairs
            started = time.monotonic()
            tag_round = total_rounds + local_repairs
            tag = f"{kind}-{number}-verify-{tag_round}"
            checked = git(wt, "rev-parse", "HEAD")
            results = Path(tempfile.mkdtemp(prefix="baton-results-")) / "results"   # the hook's evidence, not the log
            run_id, judged = uuid.uuid4().hex, "failed"
            try:
                done = self.run_script(wt, self.verified_base, tag, gate, results, run_id=run_id, **self.verify_numbers(kind, number))
                results_text = results.read_text(errors="replace") if self.env.repo.verify_hook and results.is_file() else ""
            finally:
                shutil.rmtree(results.parent, ignore_errors=True)
            failure = (done.stdout + done.stderr).rstrip("\n") if done.returncode else done.stdout.rstrip("\n")
            if done.returncode == 0:
                if not dirty():
                    failure_file.unlink(missing_ok=True)
                    verify_report.clear(self.ctx, kind, number)
                    event("pass", started)
                    self.verify_outcome = {"disposition": "passed", "comparison": None}
                    self.record_disposition(run_id, "passed")
                    self.record_gate(wt, kind, number, next((line for line in done.stdout.splitlines() if line.startswith("E2E gate passed:")), ""))
                    return 0, failure, total_rounds + local_repairs
                failure, judged = "CI checks passed but left uncommitted or untracked files.", "dirty"
            elif "full log: " in failure:
                base_evidence = ""
                if self.compare_base and self.env.repo.verify_hook:
                    verdict = self.compare_with_base(wt, base, results_text, gate, kind, number,
                                                     checked=checked, tag=tag)
                    base_evidence = verdict["evidence"]
                    if verdict["failure"]:
                        failure = verdict["failure"]
                    if verdict["disposition"] != "failed":   # continued or main_broken
                        self.record_disposition(run_id, verdict["disposition"])
                    if verdict["disposition"] == "continued":
                        failure_file.unlink(missing_ok=True)
                        verify_report.clear(self.ctx, kind, number)
                        event("failure", started)
                        return 0, failure, total_rounds + local_repairs
                try:
                    failure = verify_report.augment(failure, self.ctx, kind, number)
                except Exception as error:   # the report is a help; the failure still goes on
                    notify.log(f"{kind} #{number}: the failure report failed: {error}")
                if base_evidence:
                    failure = f"{base_evidence}\n\n{failure}"
                if self.verify_outcome["disposition"] == "main_broken":
                    failure_file.write_text(failure + "\n")
                    notify.log(f"{kind} #{number}: verify stopped, main is broken (no repair spent)")
                    event("failure", started)
                    return 1, failure, total_rounds + local_repairs
            self.record_disposition(run_id, judged)
            failure_file.write_text(failure + "\n")
            notify.log(f"{kind} #{number}: verify failed (repair {local_repairs} of {budget} in this call)")
            event("failure", started)
            if local_repairs >= budget:
                return 1, failure, total_rounds + local_repairs
            if not self.env.config.allows(vendor, "fixer"):
                return 1, failure, total_rounds + local_repairs
            local_repairs += 1
            head = git(wt, "rev-parse", "HEAD")
            reply_file.unlink(missing_ok=True)
            prompt = self.render("verify-fix-prompt.md", agents.ADAPTERS.get(vendor), VENDOR=vendor, WORKTREE=str(wt), BASE=base,
                                 FAILURE_FILE=str(failure_file), REPLY_FILE=str(reply_file), FAILURE=failure_excerpt(failure))
            if self.verification_progress:
                self.verification_progress(total_rounds + local_repairs, budget - local_repairs, head)
            try:
                out = self.agent(vendor, "fix", prompt, f"{kind}-{number}-verify-fix-{total_rounds + local_repairs}",
                                 wt, str(reply_file), self.env.with_runtime(fix_followup=False), continues_step=True, verify_base=base)
            except Deferred:
                if self.verification_progress and not dirty() and git(wt, "rev-parse", "HEAD") == head:
                    self.verification_progress(total_rounds + local_repairs - 1, budget - local_repairs + 1, head)
                raise
            current_head = git(wt, "rev-parse", "HEAD")
            if current_head != head:   # a run that made no commit leaves the modes as the last CI run left them
                sync_executable_bits(wt)
            if self.verification_progress and current_head and not dirty():
                if kind == "pr" and current_head != head:
                    if not self.record(number, vendor, wt, head, "unknown", ""):
                        return 1, "Recording verification repair authorship failed.", total_rounds + local_repairs
                self.verification_progress(total_rounds + local_repairs, budget - local_repairs, current_head)
            if not out["outcome"].startswith("RESULT: fixed") or dirty():
                notify.log(f"{kind} #{number}: {vendor} verification fix failed or left the tree dirty")
                return 1, failure, total_rounds + local_repairs
            if current_head == head:   # fixed outside the repo: verify.sh still judges it
                notify.log(f"{kind} #{number}: {vendor} verification fix made no commit; checking again")
                continue
            self.hooks.task("ci_fix", f"{kind}:{number}:{total_rounds + local_repairs}:{git(wt, 'rev-parse', 'HEAD')}",
                            "--agent", vendor, "--round", total_rounds + local_repairs)

    def verify_failed(self, pr, failure, rounds):
        self.comment(pr, f"<!-- baton-verify-failed -->\nLocal CI verification failed before push after {rounds} of "
                         f"{self.max_verify} fix rounds.\n\n{failure[:REPLY_CAP]}", f"PR #{pr}: posting verification failure failed")

    # --- shared tail: after the commits are verified ---
    def record(self, pr, fixer, wt, agent_head, model, cursor_base):
        """Who wrote what (author, author model, lines); False when the records failed."""
        try:
            prior = self.prior_author
            if prior and cursor_base and cursor_base != agent_head and prior not in self.attempt_authors:
                self.add_author(prior)
                if agents.ADAPTERS[prior].RECORDS_AUTHOR_MODEL:
                    vendors.record_author_model(self.state, pr, prior, "unknown")
                vendors.record_author(self.state, pr, prior)
                vendors.record_contrib(self.state, pr, prior, str(wt), cursor_base, agent_head)
            if self.head(wt) != agent_head:
                if agents.ADAPTERS[fixer].RECORDS_AUTHOR_MODEL:
                    vendors.record_author_model(self.state, pr, fixer, model)
                self.add_author(fixer)
                vendors.record_author(self.state, pr, fixer)
                vendors.record_contrib(self.state, pr, fixer, str(wt), agent_head)
        except OSError:
            return False
        return True

    def waiting_meta(self, pr, reason):
        """A saved checks or task write for this PR, or None; hands off when damaged or missing."""
        from . import handoff as owner_handoff
        try:
            found = owner_handoff.load_retry(self.env, self.push_episode(pr), reason, str(pr))
        except owner_handoff.RetryUnreadable as exc:
            self.handoff(pr, reason, f"PR #{pr}: metadata write failed",
                         f"Could not read the saved operation: {exc}")
            return "unreadable"
        return found

    def check_meta_write(self, pr, binding, *, pending_description=None):
        """Revalidate a saved checks or task write before rewriting or continuing (#151)."""
        def disposition(data):
            if not isinstance(data, dict):
                return "retry"
            if data.get("state") in ("CLOSED", "MERGED"):
                return "superseded"
            labels = data.get("labels")
            if data.get("state") != "OPEN" or not isinstance(labels, list) or any(
                    not isinstance(label, dict) or not isinstance(label.get("name"), str) for label in labels):
                return "retry"
            return "paused" if any(label["name"] == "ready-for-human" for label in labels) else "ok"

        try:
            data = pr_helpers.view(pr, "state,labels,headRefOid,body,headRefName")
        except ValueError:
            return "retry"
        if data is None:
            return "retry"
        status = disposition(data)
        if status != "ok":
            return status
        if issue := binding["issue"]:
            result = pr_helpers.gh("issue", "view", issue, "-R", self.repo, "--json", "state,labels")
            try:
                issue_data = json.loads(result.stdout) if result.returncode == 0 else None
            except ValueError:
                issue_data = None
            status = disposition(issue_data)
            if status != "ok":
                return status
        if binding["feedback"]:
            feedback = self.capture_push_feedback(pr)
            if feedback is None:
                return "retry"
            if feedback != binding["feedback"]:
                self.changed_input = "the owner feedback"
                return "changed"
        head = data.get("headRefOid")
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
            return "retry"
        if head != binding["head"]:
            self.changed_input = "the PR head"
            return "changed"
        body = (data.get("body") or "").rstrip("\n")
        if body == binding["intended"]:
            return "landed"
        branch = data.get("headRefName") or ""

        def absent():
            # Same read as the reconciliation: a resend never publishes a body that makes a partial task PR.
            return "refused" if pr_contract.creates_partial_task(body, binding["intended"], branch) else "absent"

        if body == binding["starting"]:
            return absent()
        if pending_description and body == pending_description:
            # Section 5: a failed description edit that landed after all is the new starting body.
            return absent() if binding["intended"] != pending_description else "landed"
        self.changed_input = "the PR description"
        return "changed"

    def capture_head(self, pr):
        """The PR head SHA to bind a metadata write to; None when it can't be read."""
        viewed = pr_helpers.view_head(pr)
        return viewed["headRefOid"] if viewed else None

    def run_meta_write(self, pr, reason, title, text, binding, pending, initial):
        """Reconcile, edit and settle a saved description write; one loop for checks and TASK: edits (#151).

        Returns "landed", or the result code to return (a handoff, or PUSH_SUPERSEDED);
        raises Deferred when a later attempt is saved or the PR is paused.
        """
        from . import handoff as owner_handoff
        episode = self.push_episode(pr)

        def reconcile():
            return self.check_meta_write(pr, binding)

        status = reconcile()
        edited = None
        if status == "refused":
            notify.log(f"PR #{pr}: task completion change to partial not applied; {PARTIAL_REFUSED}")
            owner_handoff.clear_retry(self.env, episode, reason, str(pr))
            return "refused"
        if status == "absent":
            edited = pr_helpers.gh(
                "pr", "edit", str(pr), "-R", self.repo, "--body-file", "-",
                input=binding["intended"] + "\n", reconcile=reconcile)
            if edited.returncode == 0:
                status = "landed"
            else:
                status = reconcile()   # landed, superseded, paused and changed settle it as they are
                if status in ("absent", "retry"):
                    if not pr_helpers.transient(edited):
                        return self.handoff(pr, reason, title, f"{text}{pr_helpers.why(edited)}")
                    status = "retry"
        if status == "landed":
            return "landed"
        if status == "superseded":
            owner_handoff.clear_retry(self.env, episode, reason, str(pr))
            from . import advisor
            advisor.finish_episode(self.env, "pr", pr, "superseded")
            return PUSH_SUPERSEDED
        if status == "paused":
            owner_handoff.restore_retry(self.env, episode, reason, str(pr), pending)
            raise Deferred("handoff-retry", reason, lends_slot=False)
        if status in ("changed", "failed"):
            return self.handoff(pr, reason, title, f"{text} Inputs changed or the PR is unreadable.")
        attempts = pending["attempts"] + (0 if initial else 1)
        if status == "retry" and attempts < owner_handoff.MAX_ATTEMPTS:
            now = int(owner_handoff.clock())
            owner_handoff.restore_retry(
                self.env, episode, reason, str(pr),
                {**pending, "attempts": attempts, "scheduled": now,
                 "due": now + owner_handoff.DELAYS[attempts]})
            raise Deferred("handoff-retry", reason, lends_slot=False)
        return self.handoff(pr, reason, title, text + (pr_helpers.why(edited) if edited is not None else ""))

    def checks_intent(self, pr):
        """(the PR body, the body with the fixer's checks set); (None, "") when the body cannot be read."""
        try:
            checks = json.loads(pr_helpers.checks_file(self.ctx, pr).read_text())["checks"]
        except (OSError, ValueError, KeyError, TypeError):
            checks = None
        current = pr_helpers.body(pr)
        return current, "" if current is None else pr_contract.set_checks(current, checks).rstrip("\n")

    def refresh_checks(self, pr, who, url, *, consume=False, pending=None, description_rc=0,
                       description_reason="", clear_cursor=False, fixer="", follow_ups=(), gate=None):
        """Save before refreshing checks, or consume a due attempt (#151). FOLLOW_UPS are the `[bug]`
        entries of the base failures confirmed on the way here: they go into the saved intended body (#748)."""
        from . import handoff as owner_handoff
        reason = owner_handoff.FIX_CHECKS
        title = f"{who}PR #{pr}: Checks not refreshed"
        text = (f"The fix is pushed but the description may still list stale checks. {url}"
                if not consume else f"The description may still list stale checks. {url}")
        episode = self.push_episode(pr)
        initial = pending is None
        if initial:
            file = pr_helpers.checks_file(self.ctx, pr)
            current, intended = self.checks_intent(pr)
            if current is None:
                return self.handoff(pr, reason, title, text)
            if follow_ups:
                intended = md.add_items("Follow-ups", intended, list(follow_ups)).rstrip("\n")   # replay-safe
            if intended == current:
                if consume:
                    file.unlink(missing_ok=True)
                if description_rc:
                    self.description_discarded(pr, fixer or self.last_fixer or "fixer",
                                               description_reason or "")
                if clear_cursor and (fixer or self.last_fixer):
                    self.clear_reply_request(pr, fixer or self.last_fixer)
                recovery.clear(self.env, episode, pr)
                return 0
            if self.push_feedback is None:
                self.push_feedback = self.capture_push_feedback(pr)
            head = self.capture_head(pr)
            if head is None:
                return self.handoff(pr, reason, title, f"{text} The PR head could not be read.")
            binding = {
                "pr": str(pr), "issue": str(self.env.runtime.issue or ""),
                "starting": current, "intended": intended, "head": head,
                "feedback": self.push_feedback or "", "fixer": fixer or self.last_fixer or "fixer",
                "who": who, "consume": consume,
                "description_rc": description_rc, "description_reason": description_reason or "",
                **self.discard_fields(), "clear_cursor": bool(clear_cursor), **({"gate": gate} if gate else {}),
            }
            pending = owner_handoff.prepare_retry(self.env, episode, reason, str(pr), binding)
            if pending is None:
                return self.handoff(pr, reason, title, f"{text} The checks inputs could not be saved.")
            self.clear_task_write(pr)
        else:
            binding = pending["continuation"]
            if pending.get("phase") == "landed":
                self.checks_written = self.gate_checks_done = True
                return self.finish_checks(pr, binding, resumed=True, file_bugs=True)
            result = self.handoff(pr, reason, title, text, resume=True)
            if result == 1:
                return 1
            binding = result.continuation
            # Keep the pre-resume attempts: resume already consumed one on disk (#151).

        outcome = self.run_meta_write(pr, reason, title, text, binding, pending, initial)
        if outcome == "refused":   # the refreshed checks would make a partial task PR: publish none
            if binding["consume"]:
                pr_helpers.checks_file(self.ctx, pr).unlink(missing_ok=True)
            return self.finish_checks(pr, binding, resumed=not initial)
        if outcome != "landed":
            return outcome
        if binding["consume"]:
            pr_helpers.checks_file(self.ctx, pr).unlink(missing_ok=True)
        notify.log(f"PR #{pr}: checks refreshed after the fix")
        self.checks_written = self.gate_checks_done = True
        landed = {**owner_handoff.load_retry(self.env, episode, reason, str(pr)), "phase": "landed"}
        owner_handoff.restore_retry(self.env, episode, reason, str(pr), landed)
        return self.finish_checks(pr, binding, resumed=not initial, file_bugs=True)

    def finish_checks(self, pr, binding, *, resumed, file_bugs=False):
        """Continuation after a landed checks refresh (#151). FILE_BUGS: the refreshed body is on the PR,
        so its `[bug]` entries are filed now (#982); best effort, retried on a later call."""
        from . import handoff as owner_handoff
        if file_bugs:
            try:
                after_merge.file_pr_bugs(pr, self.env.runtime.issue)
            except Exception as error:
                notify.log(f"PR #{pr}: filing side bugs failed: {error}")
        self.adopt_discard(binding)
        if binding["description_rc"]:
            self.description_discarded(pr, binding["fixer"], binding["description_reason"])
        fixer = binding["fixer"]
        if binding["clear_cursor"] or (resumed and binding["consume"]
                                       and fixer in agents.ADAPTERS
                                       and agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY):
            self.clear_reply_request(pr, fixer)
        owner_handoff.clear_retry(self.env, self.push_episode(pr), owner_handoff.FIX_CHECKS, str(pr))
        recovery.clear(self.env, self.push_episode(pr), pr)
        return 0

    def recheck_without_commit(self, pr, who, url, description_changed=False, *, fixer,
                               description_rc=0, description_reason=""):
        """(rc, changed) for a fix with no commit: a re-check the fixer gave still reaches the
        description, and the next review checks it. No re-check leaves the description alone,
        unless the fixer rewrote it: its own checks section must not reach the merge gate."""
        if not description_changed and not pr_helpers.fixer_gave_checks(self.ctx, pr):
            if description_rc:
                self.description_discarded(pr, fixer, description_reason)
            return 0, False
        self.checks_written = False
        rc = self.refresh_checks(pr, who, url, consume=True, fixer=fixer, description_rc=description_rc,
                                 description_reason=description_reason, gate=self.gate_snapshot)
        if rc != 0:
            return rc, False
        return 0, self.checks_written

    def fix_left_dirty(self, wt, head):
        """The dirty paths of a no-commit fix (first 20, comma-separated), or why the tree could not be read; "" when clean.

        Dirty is what the dev stage's ready check means; an unreadable tree or HEAD counts as dirty."""
        if self.head(wt) is None:
            return f"git HEAD could not be read in {wt}"
        status, unreadable = uncommitted(wt)
        if unreadable:
            return unreadable
        return ", ".join([line[3:] for line in status.split("\n") if line][:20])

    def fail_fix_run(self, pr, wt, fixer, source, feedback, head, title, text, *, record=None):
        """A fix run that failed without a commit: record its attribution (RECORD is the (agent_head, model, base)
        to save, None to skip), ask recovery, and either hand off (rc 1) or dispatch the next fixer."""
        if record is not None and not self.record(pr, fixer, wt, *record):
            return 1
        action, alt, _ = self.recover(pr, "fix_run_failed", title, text, fixer, wt=wt, head=head)
        if action == "handoff":
            return 1
        return self.dispatch_fixer(pr, wt, alt, source, feedback, head)

    def retire_pending_fix(self, pr, fixer):
        """Drop the saved metadata writes of a failed no-commit attempt; a saved push stays."""
        from . import handoff as owner_handoff
        for reason in (owner_handoff.FIX_DESCRIPTION, owner_handoff.FIX_TASK, owner_handoff.FIX_CHECKS):
            owner_handoff.clear_retry(self.env, self.push_episode(pr), reason, str(pr))
        pr_helpers.checks_file(self.ctx, pr).unlink(missing_ok=True)
        self.clear_reply_request(pr, fixer, keep_base=True)

    def fail_worktree_check(self, pr, wt, fixer, source, feedback, head, failure, *, record=None):
        """Retire pending writes and recover after a failed worktree check."""
        notify.log(f"PR #{pr}: {failure}")
        self.retire_pending_fix(pr, fixer)
        adapter = agents.ADAPTERS[fixer]
        if adapter.FIX_RESUMABLE_VIA_REPLY:
            title = f"{adapter.DISPLAY_NAME} PR #{pr} fix failed"
            if record is not None:
                record = (record[0], "", "")
        else:
            title = f"PR #{pr} fix failed ({fixer})"
        url = f"https://github.com/{self.repo}/pull/{pr}"
        return self.fail_fix_run(pr, wt, fixer, source, feedback, head, title, f"RESULT: failed {failure} {url}",
                                 record=record)

    def reject_dirty_fix(self, pr, wt, fixer, source, feedback, head, *, agent_head, model="", cursor_base=""):
        """None when a no-commit fix left a clean tree; otherwise fail the attempt and return its rc (#692).

        An unreadable HEAD is not a commit: the guard runs and fails closed."""
        if self.head(wt) not in (head, None):
            return None
        dirty = self.fix_left_dirty(wt, head)
        if not dirty:
            return None
        return self.fail_worktree_check(pr, wt, fixer, source, feedback, head, f"fix left uncommitted changes: {dirty}",
                                        record=(agent_head, model, cursor_base))

    def head(self, wt):
        return git(wt, "rev-parse", "HEAD")

    def fetch_main(self, wt):
        """Fetch origin/main right before a writer; returns the base evidence its prompt states."""
        # The fixer has no network, so its `ci:changed BASE=origin/main` would diff against a stale main.
        failed = git_retry.run(["git", "-C", str(wt), "fetch", "-q", "origin", "main"]).returncode
        if failed:
            notify.log(f"fetching origin/main for {wt} failed; the fixer uses the local copy")
        return base_note.evidence(wt, "failed" if failed else "fetched")

    def note_dispatch(self, pr, wt):
        """A new writer dispatch: fetch, and keep the evidence on a recovery record's budget."""
        self.base_evidence = self.fetch_main(wt)
        recovery.update_budget(self.env, self.env.runtime.issue or str(pr), str(pr), base_note=self.base_evidence)
        return base_note.writer_facts(self.base_evidence)

    def note_discard(self, fixer, model):
        """The run whose description was just discarded; only a dispatch that discards sets it."""
        self.discard_by, self.discard_model = fixer, model or ""

    def discard_fields(self):
        """The saved attribution of a discard, as its own pair of record fields next to `fixer`."""
        return {"description_by": self.discard_by, "description_model": self.discard_model}

    def adopt_discard(self, record):
        """Take the attribution a saved record carries; one saved before it existed carries none."""
        self.discard_by, self.discard_model = record.get("description_by") or "", record.get("description_model") or ""

    def description_discarded(self, pr, fixer, reason):
        """Log and best-effort comment a discarded description request; never fails the fix. The notice names
        the run that wrote the description (FIXER only when none was saved), not a later fixer."""
        by = self.discard_by or fixer
        detail = reason or "It was invalid or GitHub refused it"
        notify.log(f"PR #{pr}: description request not applied ({by}) | {detail}")
        self.comment(
            pr,
            f"<!-- baton-description-discarded by={by}{model_suffix(self.discard_model)} -->\n"
            f"Discarded the PR description request from {by}.\n\n{detail}",
        )

    def clear_description_write(self, pr):
        from . import handoff as owner_handoff
        owner_handoff.clear_retry(self.env, self.push_episode(pr), owner_handoff.FIX_DESCRIPTION, str(pr))

    def clear_task_write(self, pr):
        from . import handoff as owner_handoff
        owner_handoff.clear_retry(self.env, self.push_episode(pr), owner_handoff.FIX_TASK, str(pr))

    def write_description(self, pr, request, *, want="", fixer, resume=None, pending=None, baseline=None,
                          wt=""):
        """Apply a description (+ optional TASK:) under section 5 (#151).

        Grok waits under the shared category-1 budget; Claude and Codex discard on a confirmed
        miss. Exhaustion and permanent failures discard rather than hand off. Returns
        (rc, changed, reason, task_changed, discarded). Raises Deferred while Grok waits.
        """
        from . import handoff as owner_handoff
        reason = owner_handoff.FIX_DESCRIPTION
        episode = self.push_episode(pr)
        budgeted = agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY
        if pending is None:
            pending = self.waiting_meta(pr, reason)
            if pending == "unreadable":
                return 1, False, "", False, False
        initial = pending is None
        if not initial:
            binding = pending["continuation"]
            if pending.get("phase") == "landed":
                task_changed = bool(binding["want"] and binding["want"] != binding.get("original_completion"))
                return 0, True, "", task_changed, False
            now = int(owner_handoff.clock())
            if pending["attempts"] >= owner_handoff.MAX_ATTEMPTS:
                # A restart after attempt two: no third try (#151).
                detail = binding.get("last_reason") or UNCONFIRMED_DESCRIPTION
                if request:
                    pr_helpers.remove_body_request(Path(request))
                self.clear_description_write(pr)
                return 0, False, detail, False, True
            if now < pending["due"]:
                raise Deferred("handoff-retry", reason, lends_slot=False)
            notify.log(f"handoff-retry {reason} attempt={pending['attempts'] + 1}/{owner_handoff.MAX_ATTEMPTS} "
                       f"episode={episode}")
            resume = binding.get("resume") or resume
            outcome = self._run_description_write(pr, binding, pending, initial=False)
            return self._settle_description(pr, request, binding, outcome, resume=resume)
        path = Path(request) if request else None
        if path is None or (not path.exists() and not path.is_symlink()):
            return 0, False, "", False, False
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            detail = "description request must be a non-empty regular file and cannot be a symlink"
            pr_helpers.remove_body_request(path)
            return 0, False, detail, False, True
        current = pr_helpers.view(pr, "headRefName,body")
        if current is None:
            detail = "GitHub could not confirm whether the description edit landed"
            if budgeted:
                # Unreadable before the first save: nothing to replay; discard.
                pr_helpers.remove_body_request(path)
                return 0, False, detail, False, True
            pr_helpers.remove_body_request(path)
            return 0, False, detail, False, True
        before = (current.get("body") or "").rstrip("\n")
        original = pr_helpers._original_body(baseline, before) if baseline is not None else before
        try:
            relation_source = {**current, "body": original} if want else current
            issue, original_completion = pr_contract.relation(relation_source)
            if not re.fullmatch(r"\d+", issue) or original_completion not in ("partial", "complete"):
                detail = "cannot determine the PR's issue and task completion"
                pr_helpers.remove_body_request(path)
                return 0, False, detail, False, True
            if want and pr_contract.relation(current)[0] != issue:
                detail = "the PR's associated issue changed since the fix began"
                pr_helpers.remove_body_request(path)
                return 0, False, detail, False, True
            prepared = pr_helpers._prepare_request(path.read_text(), issue, original_completion, want or None)
            branch = current.get("headRefName", "")
            if not want and original_completion == "partial" and not pr_contract.task_pr(before, branch):
                # An owner `Refs #N` branch stays a non-task PR: no baton-task marker is published.
                prepared = pr_contract.MARKER.sub("", prepared, count=1).lstrip("\n")
        except ValueError as error:
            pr_helpers.remove_body_request(path)
            return 0, False, str(error), False, True
        intended = prepared.rstrip("\n")
        if pr_contract.creates_partial_task(before, intended, branch):
            pr_helpers.remove_body_request(path)
            return 0, False, PARTIAL_REFUSED, False, True
        task_changed = bool(want and want != original_completion)
        # Match apply_body: a relation-only edit is not a description text change.
        measured_from = original
        if task_changed:
            try:
                measured_from = pr_contract.retarget(original, issue, want).rstrip("\n")
            except ValueError:
                pass
        text_changed = intended != measured_from
        if intended == before:
            pr_helpers.remove_body_request(path)
            Path(self.state, f"pr-body-base-{pr}").unlink(missing_ok=True)
            return 0, text_changed, "", task_changed, False
        if self.push_feedback is None:
            self.push_feedback = self.capture_push_feedback(pr)
        head = self.capture_head(pr)
        if head is None:
            detail = "The PR head could not be read."
            if budgeted:
                pr_helpers.remove_body_request(path)
                return 0, False, detail, False, True
            pr_helpers.remove_body_request(path)
            return 0, False, detail, False, True
        binding = {
            "pr": str(pr), "issue": str(self.env.runtime.issue or issue or ""),
            "starting": original, "intended": intended, "head": head,
            "feedback": self.push_feedback or "", "fixer": fixer, "who": "",
            "want": want or "", "original_completion": original_completion,
            "text_changed": text_changed,
            "description_rc": 0, "description_reason": "", "clear_cursor": False,
            "wt": str(wt or (resume or {}).get("wt") or ""),
            "resume": resume or {"head": head, "agent_head": head, "model": "",
                                 "cursor_base": "", "description_changed": False},
            "last_reason": "",
        }
        if budgeted:
            pending = owner_handoff.prepare_retry(self.env, episode, reason, str(pr), binding)
            if pending is None:
                pr_helpers.remove_body_request(path)
                return 0, False, "The description inputs could not be saved.", False, True
        outcome = self._run_description_write(pr, binding, pending, initial=True, prepared=prepared)
        return self._settle_description(pr, request, binding, outcome, resume=binding["resume"],
                                        task_changed=task_changed, text_changed=text_changed)

    def _run_description_write(self, pr, binding, pending, *, initial, prepared=None):
        """Reconcile and optionally rewrite a saved description; Grok may defer (#151)."""
        from . import handoff as owner_handoff
        reason = owner_handoff.FIX_DESCRIPTION
        episode = self.push_episode(pr)
        budgeted = agents.ADAPTERS[binding["fixer"]].FIX_RESUMABLE_VIA_REPLY

        def reconcile():
            return self.check_meta_write(pr, binding)

        original = pending
        if pending is not None and not initial and budgeted:
            # Consume first: a crash after this point must not repeat the attempt (#151).
            now = int(owner_handoff.clock())
            used = pending["attempts"] + 1
            pending = {**pending, "attempts": used, "scheduled": now,
                       "due": now + owner_handoff.DELAYS[min(used, owner_handoff.MAX_ATTEMPTS - 1)]}
            owner_handoff.restore_retry(self.env, episode, reason, str(pr), pending)
        self.changed_input = ""

        # Initial attempt just read the body while building the binding; resume revalidates first.
        status = "absent" if initial else reconcile()
        if status == "refused":
            return {"status": "discard", "detail": PARTIAL_REFUSED}
        edited = None
        unconfirmed = status == "retry"
        if status == "absent":
            body_text = prepared if prepared is not None else binding["intended"] + "\n"
            if not body_text.endswith("\n"):
                body_text += "\n"
            # A real file path (not stdin) keeps the tick and apply_body test doubles working.
            with tempfile.NamedTemporaryFile(
                    "w", dir=self.ctx, prefix=f"pr-{pr}-description.", delete=False) as file:
                file.write(body_text)
            try:
                edited = pr_helpers.gh(
                    "pr", "edit", str(pr), "-R", self.repo, "--body-file", file.name,
                    reconcile=reconcile if pending is not None
                    else (lambda: self._description_after_failure(pr, binding)))
            finally:
                Path(file.name).unlink(missing_ok=True)
            if edited.returncode == 0:
                status = "landed"
            else:
                status = reconcile() if pending is not None else self._description_after_failure(pr, binding)
                unconfirmed = status == "retry"
                if status in ("absent", "retry"):
                    if not pr_helpers.transient(edited):
                        if unconfirmed:
                            return {"status": "discard", "detail": UNCONFIRMED_DESCRIPTION, "unconfirmed": True}
                        return {"status": "discard",
                                "detail": f"GitHub could not update the PR description{pr_helpers.why(edited)}"}
                    status = "retry"
        if status == "landed":
            return {"status": "landed"}
        if status == "superseded":
            owner_handoff.clear_retry(self.env, episode, reason, str(pr))
            from . import advisor
            advisor.finish_episode(self.env, "pr", pr, "superseded")
            return {"status": "superseded"}
        if status == "paused":
            if pending is not None:
                owner_handoff.restore_retry(self.env, episode, reason, str(pr), original)
            raise Deferred("handoff-retry", reason, lends_slot=False)
        if status == "changed":
            return {"status": "discard",
                    "detail": f"{self.changed_input or 'the PR description'} changed during the edit"}
        if status == "retry" and not budgeted:
            if unconfirmed or edited is None:
                return {"status": "discard", "detail": UNCONFIRMED_DESCRIPTION, "unconfirmed": True}
            return {"status": "discard",
                    "detail": f"GitHub could not update the PR description{pr_helpers.why(edited)}"}
        attempts = (pending or {}).get("attempts", 0)
        if status == "retry" and pending is not None and attempts < owner_handoff.MAX_ATTEMPTS:
            notify.log(f"PR #{pr}: description update deferred after GitHub failure")
            if initial:
                now = int(owner_handoff.clock())
                owner_handoff.restore_retry(
                    self.env, episode, reason, str(pr),
                    {**pending, "scheduled": now, "due": now + owner_handoff.DELAYS[0]})
            raise Deferred("handoff-retry", reason, lends_slot=False)
        if unconfirmed or edited is None:
            return {"status": "discard", "detail": UNCONFIRMED_DESCRIPTION, "unconfirmed": True}
        return {"status": "discard",
                "detail": f"GitHub could not update the PR description{pr_helpers.why(edited)}"}

    def _description_after_failure(self, pr, binding):
        """Classify the body after a failed description edit with no saved retry yet."""
        try:
            viewed = pr_helpers.view(pr, "body")
        except ValueError:
            return "retry"
        if viewed is None:
            return "retry"
        body = (viewed.get("body") or "").rstrip("\n")
        if body == binding["intended"]:
            return "landed"
        if body == binding["starting"]:
            return "absent"
        return "changed"

    def _settle_description(self, pr, request, binding, outcome, *, resume=None, task_changed=None,
                            text_changed=None):
        """Finish a description attempt: clear state, discard, or report progress."""
        status = outcome["status"]
        if status == "discard" and outcome.get("unconfirmed") and self._description_after_failure(
                pr, binding) == "landed":
            # The edit landed after all: count it and skip the discard (section 5).
            outcome = {"status": "landed"}
            status = "landed"
        if status == "superseded":
            if request:
                pr_helpers.remove_body_request(Path(request))
            Path(self.state, f"pr-body-base-{pr}").unlink(missing_ok=True)
            return PUSH_SUPERSEDED, False, "", False, False
        if status == "landed":
            self.clear_description_write(pr)
            if agents.ADAPTERS[binding["fixer"]].FIX_RESUMABLE_VIA_REPLY:
                # A reply fixer keeps its request and baseline until the fix completes, so a crash
                # replays the landed edit as progress (clear_grok_request removes them).
                pass
            else:
                if request:
                    pr_helpers.remove_body_request(Path(request))
                Path(self.state, f"pr-body-base-{pr}").unlink(missing_ok=True)
            if task_changed is None:
                task_changed = bool(binding.get("want") and binding["want"] != binding.get("original_completion"))
            if text_changed is None:
                text_changed = binding.get("text_changed")
            if text_changed is None:
                text_changed = True
            return 0, bool(text_changed), "", task_changed, False
        detail = outcome.get("detail") or "GitHub could not update the PR description"
        self.clear_description_write(pr)
        if request:
            pr_helpers.remove_body_request(Path(request))
        # Keep pr-body-base so a following TASK: write can detect an issue change (#151).
        return 0, False, detail, False, True

    def write_task(self, pr, url, *, want="", pending=None, fixer="", who="", baseline=None,
                   description_rc=0, description_reason="", resume=None):
        """Save before applying a TASK: change, or consume a due attempt (#151).

        RESUME is what the caller still has to do once the edit lands (saved with the write).
        Returns (rc, changed, log) like pr.apply_task: rc 1 is a handoff or deferral (Deferred),
        2/3 are validation failures the caller may recover from.
        """
        from . import handoff as owner_handoff
        reason = owner_handoff.FIX_TASK
        title = f"PR #{pr}: task completion change failed ({fixer or self.last_fixer or 'fixer'})"
        text = url
        episode = self.push_episode(pr)
        if pending is None:
            pending = self.waiting_meta(pr, reason)   # a saved write continues instead of starting over
            if pending == "unreadable":
                return 1, False, ""
        initial = pending is None
        if initial:
            if not want:
                return 0, False, ""
            current = pr_helpers.view(pr, "headRefName,body")
            if current is None:
                return self.handoff(pr, reason, title, text), False, ""
            before = (current.get("body") or "").rstrip("\n")
            original = pr_helpers._original_body(baseline, before) if baseline is not None else before
            try:
                issue, completion = pr_contract.relation(current)
                original_issue, original_completion = pr_contract.relation({**current, "body": original})
                if original_issue != issue:
                    return 3, False, f"PR #{pr}: the associated issue changed since the fix began"
                if not re.fullmatch(r"\d+", issue):
                    return 2, False, ""
                if completion == want:
                    return 0, original_completion != want, ""
                try:
                    intended = pr_contract.retarget(before + "\n", issue, want).rstrip("\n")
                except ValueError:
                    return 3, False, ""
            except ValueError:
                return 2, False, ""
            if intended == before:
                return 0, False, ""
            if pr_contract.creates_partial_task(before, intended, current.get("headRefName", "")):
                notify.log(f"PR #{pr}: task completion change to partial not applied; {PARTIAL_REFUSED}")
                return 0, False, ""
            if self.push_feedback is None:
                self.push_feedback = self.capture_push_feedback(pr)
            head = self.capture_head(pr)
            if head is None:
                return self.handoff(pr, reason, title, f"{text} The PR head could not be read."), False, ""
            binding = {
                "pr": str(pr), "issue": str(self.env.runtime.issue or issue or ""),
                "starting": before, "intended": intended, "head": head, "want": want,
                "feedback": self.push_feedback or "", "fixer": fixer or self.last_fixer or "fixer",
                "who": who, "description_rc": description_rc, "description_reason": description_reason or "",
                **self.discard_fields(), "clear_cursor": False, "resume": resume,
            }
            if self.retry_context:
                binding["retry_context"] = self.retry_context
            pending = owner_handoff.prepare_retry(self.env, episode, reason, str(pr), binding)
            if pending is None:
                return self.handoff(pr, reason, title, f"{text} The task inputs could not be saved."), False, ""
        else:
            binding = pending["continuation"]
            if pending.get("phase") == "landed":
                return 0, True, ""
            result = self.handoff(pr, reason, title, text, resume=True)
            if result == 1:
                return 1, False, ""
            binding = result.continuation

        outcome = self.run_meta_write(pr, reason, title, text, binding, pending, initial)
        if outcome == "refused":
            return 0, False, ""
        if outcome != "landed":
            return outcome, False, ""
        landed = {**owner_handoff.load_retry(self.env, episode, reason, str(pr)), "phase": "landed"}
        owner_handoff.restore_retry(self.env, episode, reason, str(pr), landed)
        log = f"PR #{pr}: task completion change at the fixer's request; the next review checks it"
        notify.log(log)
        return 0, True, log

    # --- an artifact-protocol fixer ---
    def fix_pr(self, pr, wt, fixer, source, feedback, head="", *, owner_triggered=False):
        self.last_fixer = fixer
        self.gate_reply = None
        self.note_discard("", "")   # a new dispatch attributes only its own discard
        url = f"https://github.com/{self.repo}/pull/{pr}"
        self.push_feedback = self.capture_push_feedback(pr)
        fix_file = scratch.path(self.env.dirs, "fix", pr)
        agent_head = self.head(wt)
        head = self.claim_fix(pr, fixer, head, agent_head)
        cursor_base = head if self.prior_author else ""   # the earlier reply producer's commits
        # A new adapter reads the live description and owns its own request.
        self.clear_grok_request(pr, keep_base=True)
        base_facts = self.note_dispatch(pr, wt)
        description_request = Path(f"{fix_file}.body")
        fix_file.unlink(missing_ok=True)
        pr_helpers.remove_body_request(description_request)
        Path(self.ctx, f"pr-{pr}-fix-checks.json").unlink(missing_ok=True)
        adapter = agents.ADAPTERS[fixer]
        template = adapter.FIX_TEMPLATE
        description = Path(self.ctx, f"pr-{pr}-description.md")
        # Artifact fixers edit the description through a scratch file; the runner applies it (#75).
        # The adapter's FIX_TEMPLATE tells it how to reach that file.
        description.write_text(pr_helpers.body(pr) or "")
        shots_note, shots_dir, env = "", "", None
        if self.env.repo.screenshot_review:   # the next review looks at fresh screenshots (#50)
            shots = Path(self.ctx, f"pr-{pr}-shots")
            session.run_process(["rm", "-rf", str(shots)])
            shots.mkdir(parents=True)
            shots_dir = str(shots)
            shots_note = (f" Then, when that section is not `none`, re-shoot every item into `{shots}` (the runner "
                          "cleared it) as the screenshot section below says: the next review looks at them.")
            env = self.env.with_runtime(shots_dir=str(shots))
        out = self.agent(fixer, "fix", self.render(template, BASE_FACTS=base_facts, PR=str(pr), ISSUE=self.env.runtime.issue or "unknown",
                                                   GH_REPO=self.repo, WORKTREE=str(wt), SOURCE=source,
                                                   REPLY_FILE=str(fix_file),
                                                   FIX_SCOPE=fix_scope(fixer, owner_triggered), FEEDBACK=feedback,
                                                   PR_DESCRIPTION_FILE=str(description), SHOTS_NOTE=shots_note,
                                                   SHOTS_DIR=shots_dir, adapter=adapter),
                         f"pr-{pr}-fix{f'-{self.round}' if self.round else ''}", wt, str(fix_file), env, recover=pr,
                         verify_base="origin/main")
        outcome, model = out["outcome"], out["model"] or "unknown"
        self.gate_reply = ""   # an agent ran: the gate reads its reply
        # Suppress failed replies from adapters with denied GitHub access. Partial commits still reach the owner.
        if not (adapter.GITHUB_ACCESS == "denied" and outcome.startswith("RESULT: failed")):
            if fix_file.is_file() and fix_file.stat().st_size:
                reply_text = notify.defang_logged(fix_file.read_text(), f"PR #{pr}: {fixer} fix reply")
                try:
                    rest = pr_helpers.split_checks(pr, reply_text, self.ctx)
                except Exception:
                    rest = reply_text
                self.design_reply = self.gate_reply = rest
                loop =f" loop={self.loop_id} round={self.round}" if self.loop_id and str(self.round).isdecimal() else ""
                marker = fix_marker(fixer, loop, outcome, out["model"])
                if any(line.strip() and not line.startswith("RESULT: ") for line in rest.split("\n")):   # a checks-only reply has nothing to post; a bare marker would move the cutoff
                    self.comment(pr, f"{marker}\n{rest.rstrip(chr(10))}")
            self.hooks.fix(fixer, self.round or 0, out["reply"], str(fix_file))
        task_changed, description_rc, description_changed, description_reason = False, 0, False, ""
        if outcome.startswith("RESULT: fixed"):
            if (rc := self.reject_dirty_fix(pr, wt, fixer, source, feedback, head, agent_head=agent_head,
                                            model=model, cursor_base=cursor_base)) is not None:
                return rc
        if outcome.startswith("RESULT: fixed"):
            want = pr_helpers.task_wanted(out["reply"])
            has_request = description_request.exists() or description_request.is_symlink()
            resume = {"agent_head": agent_head, "head": head, "model": model, "cursor_base": cursor_base,
                      "description_changed": False, "base_note": self.base_evidence}
            if has_request:
                rc, description_changed, description_reason, task_changed, discarded = self.write_description(
                    pr, str(description_request), want=want or "", fixer=fixer, resume=resume,
                    baseline=Path(self.state, f"pr-body-base-{pr}"), wt=str(wt))
                if rc == PUSH_SUPERSEDED:
                    return rc
                if rc == 1:
                    return 1
                description_rc = 2 if discarded else 0
                if discarded:
                    self.note_discard(fixer, model)
                resume = {**resume, "description_changed": bool(description_changed)}
            Path(self.state, f"pr-body-base-{pr}").unlink(missing_ok=True)
            # A rejected body keeps the prior text; still apply a valid TASK: request.
            if not has_request or description_rc:
                rc, task_changed, log = self.write_task(
                    pr, url, want=want, fixer=fixer, description_rc=description_rc,
                    description_reason=description_reason, resume=resume)
                if rc == PUSH_SUPERSEDED:
                    return rc
                if rc != 0 and (rc != 2 or description_rc != 2):
                    reason = "fix_task_write_failed" if rc == 1 else "fix_task_invalid"
                    if rc == 1:
                        return 1
                    if not self.record(pr, fixer, wt, agent_head, model, cursor_base):
                        return 1
                    action, fixer, _ = self.recover(pr, reason, f"PR #{pr}: task completion change failed ({fixer})",
                                                    f"Invalid task relation from {fixer}. {url}", fixer, wt=wt, head=head,
                                                    validation_error=log)
                    if action == "handoff":
                        return 1
                    return self.dispatch_fixer(pr, wt, fixer, source, correction(feedback, log), head)
        if not outcome.startswith("RESULT: fixed") and self.head(wt) != head:
            # Publish partial work before handing off or asking recovery to run another fixer.
            if not self.record(pr, fixer, wt, agent_head, model, cursor_base):
                return 1
            return self.push_partial_fix(pr, wt, "HEAD", url, outcome, fixer, source, feedback, head)
        if not outcome.startswith("RESULT: fixed"):
            if outcome.startswith("RESULT: needs-info"):
                return self.handoff(pr, "fix_needs_info", f"PR #{pr} has questions", url)
            return self.fail_fix_run(pr, wt, fixer, source, feedback, head, f"PR #{pr} fix failed ({fixer})",
                                     f"{outcome} {url}")
        return self.finish_fix(pr, wt, fixer, source, feedback, head, agent_head=agent_head, model=model,
                               cursor_base=cursor_base, task_changed=task_changed,
                               description_rc=description_rc, description_changed=description_changed,
                               description_reason=description_reason)

    def rejection_only(self):
        """A no-commit fix is no hand-off when the feedback had only design findings (no Must fix)
        and the reply answers every one of them `rejected`: the next screenshot review judges it."""
        return self.gate_cleared or bool(
            self.design_only and design_findings.rejects_all(self.design_ids, self.design_reply or ""))

    # --- the answer gate of a review-loop fix round (#670) ---
    def gate_on(self):
        """Every code-review Must fix of this round needs an answer: set by the review loop, never for an owner's request."""
        return bool(self.must_fix) and self.push_caller == "review" and not self.owner_triggered

    def gate_begin(self, pr, wt, head, *, description, task, commit):
        """Count what this attempt changed, for the answers of its reply; gate_snapshot stays None when the gate is off
        or no agent ran. COMMIT: the attempt has commits, so a checks edit counts when the write will change the body."""
        from . import review
        self.gate_snapshot, self.gate_cleared = None, False
        if not (self.gate_on() and self.gate_reply is not None):
            return
        names = git(wt, "-c", "core.quotepath=off", "diff", "--name-only", head, "HEAD") if commit else ""
        checks = self.gate_checks_done
        if commit and not checks and pr_helpers.fixer_gave_checks(self.ctx, pr):
            current, intended = self.checks_intent(pr)
            checks = current is not None and intended != current
        self.gate_snapshot = {
            "must_fix": self.must_fix, "numbers": [number for number, _, _ in review.must_fix_items(self.must_fix)],
            "reply": self.gate_reply, "paths": (names or "").split("\n"), "description": bool(description),
            "task": bool(task), "checks": checks, "unchanged": not commit and not description and not task,
            "shots": bool(self.screenshot_must_fix),
            "design_ids": list(self.design_ids), "head": head}

    def gate_conclude(self, pr, wt, fixer, source, feedback, head, url, *, snapshot=None, checks=None):
        """None when every Must fix is answered; else the return code of the recovery the unanswered ones go through
        (a no-commit fix's: a retry dispatches the next fixer, a hand-off stops). Nothing is pushed by then."""
        snap = snapshot or self.gate_snapshot
        if snap is None:
            return None
        self.gate_replies.append(snap["reply"])
        unanswered, adopted = fix_gate.evaluate(
            snap["numbers"], snap["reply"], paths=set(snap["paths"]), description=snap["description"],
            task=snap["task"], checks=snap["checks"] if checks is None else checks,
            unchanged=snap.get("unchanged", False) and not (snap["checks"] if checks is None else checks))
        self.gate_snapshot = None
        if not unanswered:
            self.gate_unanswered = []
            design_ok = not snap["design_ids"] or design_findings.rejects_all(snap["design_ids"], "\n".join(self.gate_replies))
            self.gate_cleared = not snap["shots"] and (adopted or design_ok)
            return None
        self.gate_unanswered = unanswered
        name = agents.ADAPTERS[fixer].DISPLAY_NAME
        who = f"{name} " if agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY else ""
        action, alt, _ = self.recover(pr, "fix_no_commit", f"{who}PR #{pr} needs you",
                                      f"The fix left Must fix items unanswered; nothing was pushed. {url}\n"
                                      f"{fix_gate.detail(unanswered)}", fixer, wt=wt, head=head)
        reply_protocol = agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY
        if action == "handoff":
            if reply_protocol:
                self.clear_reply_request(pr, fixer)
            return 1
        if reply_protocol:
            self.clear_reply_request(pr, fixer, keep_base=True)
        return self.dispatch_fixer(pr, wt, alt, source, feedback, head)

    def recheck_gated(self, pr, wt, who, url, description_changed, task_changed, fixer, source, feedback, head,
                      description_rc, description_reason):
        """(stop, checks_changed) of a fix with no commit: the checks write, then the answer gate. STOP is None
        to go on, else the return code the fix ends with."""
        self.gate_begin(pr, wt, head, description=description_changed, task=task_changed, commit=False)
        rc, checks_changed = self.recheck_without_commit(
            pr, who, url, description_changed, fixer=fixer,
            description_rc=description_rc, description_reason=description_reason)
        if rc != 0:
            return rc, False
        return self.gate_conclude(pr, wt, fixer, source, feedback, head, url, checks=self.gate_checks_done), checks_changed

    def gate_feedback(self, feedback):
        """FEEDBACK with the round's whole Must fix section (a resume hands none), without the design findings an earlier
        attempt answered, and with the Must fix items still unanswered."""
        if not self.gate_on():
            return feedback
        if not re.search(r"(?m)^## Must fix\b", feedback):
            feedback = f"{self.must_fix}\n\n{feedback}".rstrip("\n")
        if not self.gate_unanswered:
            return feedback
        if answered := set(design_findings.current_answers(self.gate_replies)):
            feedback = fix_gate.without_design(feedback, answered)
        return f"{feedback}\n\n{fix_gate.retry_notice(self.gate_unanswered)}"

    def gate_resume(self, pr, wt, binding, source, feedback, url):
        """After a deferred checks write landed: the answers its fix round gave, now that the checks are on the PR."""
        snap = binding["gate"]
        self.must_fix, self.design_ids, self.screenshot_must_fix = snap["must_fix"], snap["design_ids"], snap["shots"]
        if not self.gate_on():
            return 0
        return self.gate_conclude(pr, wt, binding["fixer"], source, feedback, snap["head"], url, snapshot=snap,
                                  checks=self.gate_checks_done) or 0

    def partial_reply_note(self, reply):
        """REPLY redacted, on one line and capped, for a handoff; "" when there is none."""
        from . import advisor
        text = " ".join(advisor.redact(reply, advisor.redaction_values(self.env)).split())
        if len(text) > PARTIAL_NOTE_CAP:
            text = f"{text[:PARTIAL_NOTE_CAP]} [cut]"
        return f" Partial reply of a run that ended without a RESULT line: {text} (end of partial reply)." if text else ""

    def capped_reply(self, reply):
        """REPLY under REPLY_CAP with its `## Design findings` section whole and only the rest cut;
        None when that section alone exceeds the cap."""
        if len(reply) <= REPLY_CAP:
            return reply
        rest, section = design_findings.split_section(reply)
        if not section:
            return reply[:REPLY_CAP]
        if len(section) > REPLY_CAP:
            return None
        head = rest.rstrip("\n")[:max(0, REPLY_CAP - len(section) - 2)].rstrip("\n")
        return f"{head}\n\n{section}" if head else section

    def reply_rejection_only(self, pr, fixer):
        """rejection_only for a reply-protocol fix; a resume that ran no agent reads the answers saved
        before the description was applied."""
        if self.gate_cleared or self.design_reply:
            return self.rejection_only()
        try:
            saved = json.loads(Path(self.state, f"{fixer}-fix-design-{pr}").read_text())
            return bool(self.design_only and set(saved["ids"]) == set(self.design_ids)
                        and design_findings.rejects_all(saved["ids"], saved["reply"]))
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def finish_fix(self, pr, wt, fixer, source, feedback, head, *, agent_head, model, cursor_base,
                   task_changed, description_rc, description_changed, description_reason):
        """The steps after a fixed run's description and TASK: writes: checks, verify, push (#151)."""
        url = f"https://github.com/{self.repo}/pull/{pr}"
        base_file = Path(self.state, f"{fixer}-fix-base-{pr}")
        if self.head(wt) in (head, None):
            if (rc := self.reject_dirty_fix(pr, wt, fixer, source, feedback, head, agent_head=agent_head,
                                            model=model, cursor_base=cursor_base)) is not None:
                return rc
            stopped, checks_changed = self.recheck_gated(
                pr, wt, "", url, description_changed, task_changed, fixer, source, feedback, head,
                description_rc, description_reason)
            if stopped is not None:
                return stopped
            if (not task_changed and not checks_changed and not description_changed
                    and not self.rejection_only()):
                action, fixer, _ = self.recover(pr, "fix_no_commit", f"PR #{pr} needs you",
                                                f"The fix run made no commit; stopping the loop. {url}", fixer, wt=wt, head=head)
                if action == "handoff":
                    return 1
                return self.dispatch_fixer(pr, wt, fixer, source, feedback, head)
        if self.head(wt) != head:
            rc, failure, rounds = self.verify(wt, "origin/main", fixer, "pr", pr)
            if not self.record(pr, fixer, wt, agent_head, model if rounds == 0 else "unknown", cursor_base):
                return 1
            if rc != 0:
                if (stopped := self.stop_if_main_broken(pr, failure, rounds)) is not None:
                    return stopped
                action, fixer, remaining = self.recover(pr, "fix_verify_failed",
                                                        f"PR #{pr}: local CI verification failed",
                                                        recovery.verify_status(repairs_used=rounds, max_repairs=self.max_verify,
                                                                               failure=failure), fixer, wt=wt,
                                                        repairs_used=rounds, head=head,
                                                        before_labels=lambda: self.verify_failed(pr, failure, rounds))
                if action == "handoff":
                    return 1
                rc, failure, more = self.verify_retry(wt, self.verified_base, fixer, "pr", pr, repairs=remaining,
                                                repairs_before=rounds)
                rounds = more
                if rc != 0:
                    if (stopped := self.stop_if_main_broken(pr, failure, rounds)) is not None:
                        return stopped
                    return self.handoff(pr, "fix_verify_failed", f"PR #{pr}: local CI verification failed", url,
                                        before_labels=lambda: self.verify_failed(pr, failure, rounds))
            self.gate_begin(pr, wt, head, description=description_changed, task=task_changed, commit=True)
            if (stopped := self.gate_conclude(pr, wt, fixer, source, feedback, head, url)) is not None:
                return stopped   # verification repairs may have undone what the reply cites: count the verified head
            rc = self.push_with_retry(
                pr, wt, "HEAD", next_step="done", url=url, description_rc=description_rc,
                description_reason=description_reason, fixer=fixer)
            if rc != 0:
                return rc
        base_file.unlink(missing_ok=True)
        episode = self.env.runtime.issue or str(pr)
        recovery.clear(self.env, str(episode), str(pr))
        self.clear_task_write(pr)
        return 0

    # --- a reply-protocol fixer ---
    def clear_reply_request(self, pr, fixer, *, keep_base=False):
        """Drop the shared body request and the producer's saved task and fix base."""
        Path(self.state, f"pr-body-base-{pr}").unlink(missing_ok=True)
        Path(self.state, f"{fixer}-fix-task-{pr}").unlink(missing_ok=True)
        Path(self.state, f"{fixer}-fix-design-{pr}").unlink(missing_ok=True)
        if not keep_base:
            Path(self.state, f"{fixer}-fix-base-{pr}").unlink(missing_ok=True)
        pr_helpers.remove_body_request(Path(self.ctx, f"pr-{pr}-body.md"))

    # --- the runner-owned record of which attempt owns the shared request files ---
    def read_owner(self, pr):
        try:
            data = json.loads(Path(self.state, f"pr-{pr}-fix-owner").read_text())
        except (OSError, ValueError):
            return None
        if (isinstance(data, dict) and data.get("fixer") in agents.ADAPTERS
                and isinstance(data.get("base"), str) and data["base"]):
            return data
        return None

    def write_owner(self, pr, fixer, base):
        path = Path(self.state, f"pr-{pr}-fix-owner")
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"fixer": fixer, "base": base}))
        temp.replace(path)

    def clear_owner(self, pr):
        Path(self.state, f"pr-{pr}-fix-owner").unlink(missing_ok=True)

    def read_base(self, pr, fixer):
        try:
            return Path(self.state, f"{fixer}-fix-base-{pr}").read_text().split("\n")[0].strip()
        except OSError:
            return ""

    def claim_fix(self, pr, fixer, head, agent_head):
        """Publish this attempt as the owner of the shared fix files and return its fix base.

        A different earlier producer's request, description baseline, saved checks and base files
        are discarded first, but its original base carries over to the new fixer.
        """
        owner = self.read_owner(pr)
        producer, base = "", ""
        if owner:
            producer, base = owner["fixer"], owner["base"]
        if not base:
            base = self.read_base(pr, fixer) or head or agent_head
        self.prior_author = ""
        if producer and producer != fixer:
            for name, adapter in agents.ADAPTERS.items():
                if adapter.FIX_RESUMABLE_VIA_REPLY:
                    self.clear_reply_request(pr, name)
            Path(self.ctx, f"pr-{pr}-fix-checks.json").unlink(missing_ok=True)
            if agents.ADAPTERS[producer].FIX_RESUMABLE_VIA_REPLY:
                self.prior_author = producer
        self.write_owner(pr, fixer, base)
        return base

    def clear_grok_request(self, pr, *, keep_base=False):
        """Grok's pending reply request (shared body files included)."""
        self.clear_reply_request(pr, "grok", keep_base=keep_base)

    def reply_fix(self, pr, wt, fixer, source, feedback, head="", *, owner_triggered=False):
        adapter = agents.ADAPTERS[fixer]
        name = adapter.DISPLAY_NAME
        agent_head = self.head(wt)
        url = f"https://github.com/{self.repo}/pull/{pr}"
        base_file = Path(self.state, f"{fixer}-fix-base-{pr}")
        baseline_file = Path(self.state, f"pr-body-base-{pr}")
        task_file = Path(self.state, f"{fixer}-fix-task-{pr}")
        design_file = Path(self.state, f"{fixer}-fix-design-{pr}")
        model = ""   # stays empty when a resume runs no agent
        saved_by, saved_model = "", ""   # the run a saved task request came from, when no agent runs now
        self.gate_reply = None
        self.note_discard("", "")
        if agent_head is None:
            return self.fail_worktree_check(pr, wt, fixer, source, feedback, head, f"git HEAD could not be read in {wt}")
        head = self.claim_fix(pr, fixer, head, agent_head)
        base_file.write_text(head + "\n")
        request = Path(self.ctx, f"pr-{pr}-body.md")
        if task_file.is_file():
            want, feedback_digest, saved_base, saved_by, saved_model = (task_file.read_text().split("\n") + [""] * 4)[:5]
            try:
                self.base_evidence = json.loads(saved_base or "null")
            except ValueError:
                self.base_evidence = None
            self.push_feedback = feedback_digest.strip() or self.capture_push_feedback(pr)
        else:
            branch = self.pr_head_branch(pr)
            if not branch:
                from . import handoff as owner_handoff
                return self.handoff(pr, owner_handoff.FIX_PUSH, f"PR #{pr}: pushing fix failed",
                                    f"PR #{pr}: pushing fix failed: could not read PR head branch. {url}")
            self.push_feedback = self.capture_push_feedback(pr)
            feedback_file = Path(self.ctx, f"pr-{pr}-{fixer}-fix-{time.strftime('%Y%m%d-%H%M%S')}.md")
            feedback_file.write_text(f"{feedback}\n\n<pr-description>\n{pr_helpers.body(pr) or ''}\n</pr-description>\n")
            base_facts = self.note_dispatch(pr, wt)
            shots = Path(self.ctx, f"pr-{pr}-shots")
            session.run_process(["rm", "-rf", str(shots)])
            shots.mkdir(parents=True)
            self.clear_reply_request(pr, fixer, keep_base=True)
            Path(self.ctx, f"pr-{pr}-fix-checks.json").unlink(missing_ok=True)
            out = self.agent(fixer, "fix", self.render(
                adapter.FIX_TEMPLATE, BASE_FACTS=base_facts, PR=str(pr), ISSUE=self.env.runtime.issue or "unknown", GH_REPO=self.repo,
                WORKTREE=str(wt), BRANCH=branch, SOURCE=source, FEEDBACK_FILE=str(feedback_file),
                FIX_SCOPE=fix_scope(fixer, owner_triggered),
                SHOTS_DIR=str(shots), PR_BODY_FILE=str(request), adapter=adapter), f"pr-{pr}-{fixer}-fix", wt,
                env=self.env.with_runtime(shots_dir=str(shots), pr_body_file=str(request)), recover=pr,
                verify_base="origin/main")
            outcome, reply_raw = out["outcome"], out["reply"] or ""
            model = valid_model(out["model"])   # the saved task request is line-delimited: keep it one clean token
            self.reply = reply_raw
            want = pr_helpers.task_wanted(reply_raw)
            reply = "\n".join(line for line in notify.defang_logged(reply_raw, f"PR #{pr}: {fixer} fix reply").split("\n") if not line.startswith("RESULT: ")).rstrip("\n")
            if reply_raw:
                reply = pr_helpers.split_checks(pr, reply, self.ctx).rstrip("\n")
            self.design_reply = self.gate_reply = reply
            # No RESULT line: the adapter made up the outcome, and the text is cut off (#417).
            cut_off = not outcome_line(reply_raw, ("RESULT",))
            if cut_off:
                self.partial_note = self.partial_reply_note(reply)
            if reply.strip() and not cut_off:
                loop = f" loop={self.loop_id} round={self.round}" if self.loop_id and str(self.round).isdecimal() else ""
                marker = fix_marker(fixer, loop, outcome, out["model"])
                posted = self.capped_reply(reply)
                if posted is None:   # the design answers alone do not fit: post nothing that parses as a partial answer
                    if not self.record(pr, fixer, wt, agent_head, "", ""):
                        return 1
                    action, alt, _ = self.recover(pr, "fix_run_failed", f"{name} PR #{pr} fix failed",
                                                  f"design answers exceed the reply cap. {url}", fixer, wt=wt, head=head)
                    if action == "handoff":
                        return 1
                    return self.dispatch_fixer(pr, wt, alt, source, feedback, head)
                self.comment(pr, f"{marker}\n{posted}", f"PR #{pr}: posting {name}'s reply failed")
            if not outcome.startswith("RESULT: fixed"):
                if self.head(wt) != head:
                    if not self.record(pr, fixer, wt, head, out["model"] or "unknown", ""):
                        return 1
                    return self.push_partial_fix(pr, wt, "HEAD", url, outcome, fixer, source, feedback, head)
                if outcome.startswith("RESULT: needs-info"):
                    return self.handoff(pr, "fix_needs_info", f"{name} PR #{pr} has questions", url)
                return self.fail_fix_run(pr, wt, fixer, source, feedback, head, f"{name} PR #{pr} fix failed",
                                         f"{outcome} {url}", record=(agent_head, "", ""))
            if request.exists() or request.is_symlink() or want:
                # Keep the validated design answers for a resume that runs no agent.
                if self.design_only and self.design_ids:
                    design_file.write_text(json.dumps({"ids": list(self.design_ids), "reply": reply}))
                # Publish the fixed attempt after saving its checks, before any GitHub edit.
                temp = task_file.with_suffix(".tmp")
                temp.write_text(f"{want}\n{self.push_feedback or ''}\n{json.dumps(self.base_evidence)}\n{fixer}\n{model}\n")
                temp.replace(task_file)
        if (rc := self.reject_dirty_fix(
                pr, wt, fixer, source, feedback, head, agent_head=agent_head)) is not None:
            return rc
        has_request = request.exists() or request.is_symlink()
        run_by, run_model = (fixer, model) if model else (saved_by or fixer, saved_model)
        resume = {"head": head, "agent_head": agent_head, "description_changed": False,
                  "model": model, "cursor_base": "", "base_note": self.base_evidence,
                  "run_by": run_by, "run_model": run_model}
        body_changed, description_reason, task_changed, discarded = False, "", False, False
        if has_request:
            rc, body_changed, description_reason, task_changed, discarded = self.write_description(
                pr, str(request), want=want or "", fixer=fixer, resume=resume,
                baseline=baseline_file, wt=str(wt))
            if rc == PUSH_SUPERSEDED:
                return rc
            if rc == 1:
                return 1
            resume = {**resume, "description_changed": bool(body_changed)}
            if discarded:
                self.note_discard(run_by, run_model)
                has_request = False
        if not has_request or discarded:
            rc, task_changed, log = self.write_task(
                pr, url, want=want, fixer=fixer, baseline=baseline_file,
                description_rc=2 if discarded else 0, description_reason=description_reason, resume=resume)
            if rc == PUSH_SUPERSEDED:
                return rc
            if rc == 1:
                return 1
            if rc != 0 and (rc != 2 or not discarded):
                reason = "fix_task_invalid"
                start = agent_head if (self.attempt_authors or self.prior_author) else head
                if not self.record(pr, fixer, wt, start, "", head if self.prior_author else ""):
                    return 1
                action, alt, _ = self.recover(pr, reason, f"PR #{pr}: task completion change failed ({fixer})",
                                              f"Invalid task relation from {fixer}. {url}", fixer, wt=wt, head=head,
                                              validation_error=log)
                if action == "handoff":
                    return 1
                self.clear_reply_request(pr, fixer, keep_base=True)
                return self.dispatch_fixer(pr, wt, alt, source, correction(feedback, log), head)
        return self.finish_reply_fix(
            pr, wt, fixer, "HEAD", url, source, feedback, head, agent_head=agent_head, model=model,
            body_changed=body_changed, task_changed=task_changed, discarded=discarded,
            description_reason=description_reason)

    def resume_description_write(self, pr, wt, url, source, feedback, pending):
        """Resume a Grok description edit, then the rest of the fix (#151 section 5)."""
        binding = pending["continuation"]
        fixer = binding["fixer"]
        saved = binding["resume"]
        self.last_fixer = fixer
        self.base_evidence = saved.get("base_note")
        self.push_feedback = binding["feedback"] or None
        if (rc := self.reject_dirty_fix(
                pr, wt, fixer, source, feedback, saved["head"], agent_head=saved["agent_head"])) is not None:
            return rc
        request = Path(self.ctx, f"pr-{pr}-body.md")
        rc, body_changed, description_reason, task_changed, discarded = self.write_description(
            pr, str(request) if request.exists() or request.is_symlink() else "",
            want=binding.get("want") or "", fixer=fixer, resume=saved, pending=pending)
        if rc == PUSH_SUPERSEDED:
            return rc
        if rc == 1:
            return 1
        if discarded:
            self.note_discard(saved.get("run_by") or fixer, saved.get("run_model") or saved.get("model"))
            # After a discard, a valid TASK: change is its own write (#151 section 5).
            # The discard comment waits for the checks/push continuation, as today.
            resume = {**saved, "description_changed": False}
            baseline = Path(self.state, f"pr-body-base-{pr}")
            if not baseline.is_file():
                # Retarget against the body captured with the description, so an owner
                # issue correction during the wait is still detected.
                temp = baseline.with_suffix(".tmp")
                temp.write_text(binding["starting"] + "\n")
                temp.replace(baseline)
            task_rc, task_changed, log = self.write_task(
                pr, url, want=binding.get("want") or "", fixer=fixer, baseline=baseline,
                description_rc=2, description_reason=description_reason, resume=resume)
            if task_rc == PUSH_SUPERSEDED:
                return task_rc
            if task_rc == 1:
                return 1
            if task_rc != 0:
                start = saved["agent_head"] if self.attempt_authors else saved["head"]
                if not self.record(pr, fixer, wt, start, saved.get("model") or "", saved.get("cursor_base") or ""):
                    return 1
                action, alt, _ = self.recover(
                    pr, "fix_task_invalid", f"PR #{pr}: task completion change failed ({fixer})",
                    f"Invalid task relation from {fixer}. {url}", fixer, wt=wt, head=saved["head"],
                    validation_error=log)
                if action == "handoff":
                    return 1
                self.clear_reply_request(pr, fixer, keep_base=True)
                return self.dispatch_fixer(pr, wt, alt, source, correction(feedback, log), saved["head"])
        else:
            saved = {**saved, "description_changed": bool(body_changed)}
        return self.finish_reply_fix(
            pr, wt, fixer, "HEAD", url, source, feedback, saved["head"], agent_head=saved["agent_head"],
            model=saved.get("model") or "", body_changed=saved["description_changed"], task_changed=task_changed,
            discarded=discarded, description_reason=description_reason)

    def resume_task_write(self, pr, wt, url, source, feedback, pending):
        binding = pending["continuation"]
        fixer = binding["fixer"]
        saved = binding.get("resume")
        self.base_evidence = saved.get("base_note")
        if (rc := self.reject_dirty_fix(
                pr, wt, fixer, source, feedback, saved["head"], agent_head=saved["agent_head"],
                model=saved.get("model") or "", cursor_base=saved.get("cursor_base") or "")) is not None:
            return rc
        rc, task_changed, _ = self.write_task(pr, url, pending=pending, fixer=fixer)
        if rc != 0:
            return rc
        if not agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY:
            return self.finish_fix(
                pr, wt, fixer, source, feedback, saved["head"], agent_head=saved["agent_head"],
                model=saved["model"], cursor_base=saved["cursor_base"], task_changed=task_changed,
                description_rc=binding["description_rc"], description_changed=saved["description_changed"],
                description_reason=binding["description_reason"])
        return self.finish_reply_fix(
            pr, wt, fixer, "HEAD", url, source, feedback, saved["head"], agent_head=saved["agent_head"],
            body_changed=saved["description_changed"], task_changed=task_changed, discarded=binding["description_rc"] == 2,
            description_reason=binding["description_reason"], model=saved.get("model") or "")

    def finish_reply_fix(self, pr, wt, fixer, branch, url, source, feedback, head, *, agent_head,
                         body_changed, task_changed, discarded, description_reason, model=""):
        name = agents.ADAPTERS[fixer].DISPLAY_NAME
        who = f"{name} "
        if (rc := self.reject_dirty_fix(pr, wt, fixer, source, feedback, head, agent_head=agent_head)) is not None:
            return rc
        moved = self.head(wt) != head
        recorded_before_retry = False
        if not moved:
            stopped, checks_changed = self.recheck_gated(
                pr, wt, who, url, body_changed, task_changed, fixer, source, feedback, head,
                2 if discarded else 0, description_reason)
            if stopped is not None:
                return stopped
            if not (body_changed or task_changed or checks_changed or self.reply_rejection_only(pr, fixer)):
                action, alt, _ = self.recover(pr, "fix_no_commit", f"{name} PR #{pr} needs you",
                                                f"{name}'s fix run made no commit. {url}", fixer, wt=wt, head=head)
                if action == "handoff":
                    self.clear_reply_request(pr, fixer)
                    return 1
                self.clear_reply_request(pr, fixer, keep_base=True)
                return self.dispatch_fixer(pr, wt, alt, source, feedback, head)
        else:
            rc, failure, rounds = self.verify(wt, "origin/main", fixer, "pr", pr)
            if rc != 0:
                start = agent_head if (self.attempt_authors or self.prior_author) else head
                if not self.record(pr, fixer, wt, start, "", head if self.prior_author else ""):
                    return 1
                recorded_before_retry = True
                if (stopped := self.stop_if_main_broken(pr, failure, rounds, who)) is not None:
                    return stopped
                action, alt, remaining = self.recover(pr, "fix_verify_failed",
                                                      f"{name} PR #{pr}: local CI verification failed",
                                                      recovery.verify_status(repairs_used=rounds, max_repairs=self.max_verify,
                                                                             failure=failure), fixer, wt=wt,
                                                      repairs_used=rounds, head=head,
                                                      before_labels=lambda: self.verify_failed(pr, failure, rounds))
                if action == "handoff":
                    return 1
                rc, failure, more = self.verify_retry(wt, self.verified_base, alt, "pr", pr, repairs=remaining,
                                                repairs_before=rounds)
                rounds = more
                if rc != 0:
                    if (stopped := self.stop_if_main_broken(pr, failure, rounds, who)) is not None:
                        return stopped
                    return self.handoff(pr, "fix_verify_failed", f"{name} PR #{pr}: local CI verification failed", url,
                                        before_labels=lambda: self.verify_failed(pr, failure, rounds))
        try:
            prior = self.prior_author
            if (not recorded_before_retry and prior and head != agent_head
                    and prior not in self.attempt_authors):
                # The earlier producer's commits (original base..agent_head) are its own.
                self.add_author(prior)
                if agents.ADAPTERS[prior].RECORDS_AUTHOR_MODEL:
                    vendors.record_author_model(self.state, pr, prior, "unknown")
                vendors.record_author(self.state, pr, prior)
                vendors.record_contrib(self.state, pr, prior, str(wt), head, agent_head)
            if moved and not recorded_before_retry and agents.ADAPTERS[fixer].RECORDS_AUTHOR_MODEL:
                # Verification repairs may have run on another model.
                vendors.record_author_model(self.state, pr, fixer, model if rounds == 0 else "unknown")
            vendors.record_author(self.state, pr, fixer)
        except OSError:
            return 1
        if not recorded_before_retry:
            start = agent_head if self.attempt_authors else head
            self.add_author(fixer)
            vendors.record_contrib(self.state, pr, fixer, str(wt), start)
        if moved:
            self.gate_begin(pr, wt, head, description=body_changed, task=task_changed, commit=True)
            if (stopped := self.gate_conclude(pr, wt, fixer, source, feedback, head, url)) is not None:
                return stopped
            return self.push_with_retry(
                pr, wt, branch, next_step="done", url=url, description_rc=2 if discarded else 0,
                description_reason=description_reason, who=who, fixer=fixer,
                clear_cursor=True)
        self.clear_reply_request(pr, fixer)
        episode = self.env.runtime.issue or str(pr)
        recovery.clear(self.env, str(episode), str(pr))
        self.clear_task_write(pr)
        return 0


    def dispatch_fixer(self, pr, wt, fixer, source, feedback, head):
        self.last_fixer = fixer
        feedback = self.gate_feedback(feedback)
        self.partial_note = ""   # an earlier attempt's partial text stays in its run log
        scope = {"owner_triggered": self.owner_triggered}
        from . import fix_interrupt
        with self.dispatching(pr, wt):
            try:
                if not agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY:
                    return self.fix_pr(pr, wt, fixer, source, feedback, head, **scope)
                rc = self.reply_fix(pr, wt, fixer, source, feedback, head, **scope)
            except fix_interrupt.Handoff as stop:   # an interrupted run was discarded, or its record is unreadable
                return fix_interrupt.hand_off(self, pr, fix_interrupt.report(self, pr, str(stop)),
                                              fix_interrupt.record_path(self.state, pr))
            if rc == 75:   # a short block reported by return value, e.g. a description update
                recovery.settle(self.env, self.env.runtime.issue or pr, pr, lambda: self.retry_binding(wt, pr))
        self.hooks.fix(fixer, self.round or 0, self.reply)
        return rc

    def finish_progressed(self, pr, wt, fixer, head, budget):
        """Continue a completed worker step (its commits and reply exist) with its verification."""
        self.last_fixer = fixer
        self.restored_follow_ups = list(budget.get("follow_ups", ()))
        rc, failure, rounds = self.verify_retry(
            wt, budget.get("base_sha") or "origin/main", fixer, "pr", pr,
            repairs=budget.get("verify_repairs", self.max_verify), repairs_before=budget.get("repairs_used", 0))
        if rc:
            if (stopped := self.stop_if_main_broken(pr, failure, rounds)) is not None:
                return stopped
            return self.handoff(pr, "fix_verify_failed", f"PR #{pr}: local CI verification failed", failure,
                                before_labels=lambda: self.verify_failed(pr, failure, rounds))
        if not self.record(pr, fixer, wt, head, "unknown", ""):
            return 1
        rc = self.finish_verified(pr, wt, fixer)
        if rc == 0:
            recovery.clear(self.env, self.env.runtime.issue or pr, pr)
        return rc


def correction(feedback, error):
    return f"{feedback}\n\nCorrect the task relation in the previous attempt's reply or description. " \
           f"Retain the existing commits. Validation error: {error or 'invalid task relation'}"


def fix_scope(fixer, owner_triggered):
    if owner_triggered:
        return ("The owner's words set the scope for the edits and the reply. Any `<findings>` block is context only. "
                "Handle only the requests the owner makes, including the whole review if the owner asks for it. "
                "Include only those requests in your reply.")
    if agents.ADAPTERS[fixer].FIX_SCOPE_POLICY == "must_fix_nits_optional":
        action = "Handle every Must fix point. Fixing nits is optional."
    else:
        action = "Handle every point."
    return f"{action} All review nits are in scope for the reply."


def fix_pr(runner, pr, wt, fixer, source, feedback, head="", *, owner_triggered=False):
    """Resume a saved fix step or dispatch the requested adapter; keep the owner record only on a deferral."""
    rc = _fix_pr(runner, pr, wt, fixer, source, feedback, head, owner_triggered=owner_triggered)
    if rc != 75:   # the attempt is finalized; a deferral keeps the owner for its re-entry
        from . import handoff as owner_handoff
        pending = owner_handoff.operation_episodes(
            runner.env, (owner_handoff.FIX_PUSH, *owner_handoff.FIX_META_WRITES))
        if str(pr) not in pending and not Path(runner.state, f"fix-push-waiting-{pr}").exists():
            # Shared and producer files go before the record that names the producer.
            owner = runner.read_owner(pr)
            for name in {fixer, owner["fixer"] if owner else fixer}:
                runner.clear_reply_request(pr, name)
        runner.clear_owner(pr)
    return rc


def fix_marker(fixer, loop, outcome, model):
    """The `baton-fix` line of a reply: the run's vendor and model after the existing fields."""
    needs_info = " outcome=needs-info" if outcome.startswith("RESULT: needs-info") else ""
    return f"<!-- baton-fix by={fixer}{loop}{needs_info}{model_suffix(model)} -->"


def _fix_pr(runner, pr, wt, fixer, source, feedback, head="", *, owner_triggered=False):
    from . import advisor

    from . import fix_interrupt
    if (stopped := fix_interrupt.check(runner, pr)) is not None:   # before any saved push or worktree git
        return stopped
    runner.owner_triggered = owner_triggered
    runner.retry_context = {"fix_feedback": recovery.feedback_digest(feedback), "fix_source": source}
    # Reconcile a saved push or metadata write before a worker grant can dispatch.
    from . import handoff as owner_handoff
    waiting = runner.waiting_push(pr)
    if waiting == "unreadable":
        return 1
    if waiting is not None:
        runner.clear_task_write(pr)
        binding = waiting["continuation"]
        runner.last_fixer = binding["fixer"]
        return runner.push_with_retry(pr, wt, binding["ref"], next_step=binding["next"],
                                      url=f"https://github.com/{runner.repo}/pull/{pr}", pending=waiting)
    url = f"https://github.com/{runner.repo}/pull/{pr}"
    waiting_description = runner.waiting_meta(pr, owner_handoff.FIX_DESCRIPTION)
    if waiting_description == "unreadable":
        return 1
    if (isinstance(waiting_description, dict)
            and waiting_description["continuation"]["fixer"] != fixer):
        # Another fixer never applies a pending description it did not write: drop it.
        runner.clear_description_write(pr)
        for name, adapter in agents.ADAPTERS.items():
            if adapter.FIX_RESUMABLE_VIA_REPLY and name != fixer:
                runner.clear_reply_request(pr, name, keep_base=True)
        waiting_description = None
    if waiting_description is not None:
        return runner.resume_description_write(pr, wt, url, source, feedback, waiting_description)
    waiting_checks = runner.waiting_meta(pr, owner_handoff.FIX_CHECKS)
    if waiting_checks == "unreadable":
        return 1
    if (isinstance(waiting_checks, dict) and waiting_checks.get("phase") != "landed"
            and waiting_checks["continuation"].get("fixer") not in (fixer, None, "")):
        # A switched fixer never applies the former producer's pending checks.
        owner_handoff.clear_retry(runner.env, runner.push_episode(pr), owner_handoff.FIX_CHECKS, str(pr))
        pr_helpers.checks_file(runner.ctx, pr).unlink(missing_ok=True)
        waiting_checks = None
    if waiting_checks is not None:
        runner.clear_task_write(pr)
        binding = waiting_checks["continuation"]
        runner.last_fixer = binding.get("fixer") or runner.last_fixer
        if binding.get("consume", True) and binding.get("fixer") in agents.ADAPTERS and (
                rc := runner.reject_dirty_fix(pr, wt, binding["fixer"], source, feedback, runner.head(wt),
                                              agent_head=runner.head(wt))) is not None:
            return rc
        rc = runner.refresh_checks(
            pr, binding.get("who") or "", url, consume=binding.get("consume", True),
            pending=waiting_checks, fixer=binding.get("fixer") or "")
        if rc == 0 and isinstance(binding.get("gate"), dict):   # the round's answers count the checks only if the write landed
            return runner.gate_resume(pr, wt, binding, source, feedback, url)
        return rc
    waiting_task = runner.waiting_meta(pr, owner_handoff.FIX_TASK)
    if waiting_task == "unreadable":
        return 1
    if (isinstance(waiting_task, dict) and waiting_task.get("phase") != "landed"
            and waiting_task["continuation"]["fixer"] != fixer):
        # A switched fixer never replays the former producer's pending task write.
        runner.clear_task_write(pr)
        waiting_task = None
    task = {}
    if waiting_task is not None:
        task = waiting_task["continuation"]
        runner.last_fixer = task["fixer"]
        runner.adopt_discard(task)
        runner.push_feedback = task["feedback"] or None
        # The review loop can resume metadata writes without reloading the worker prompt.
        runner.retry_context = task.get("retry_context", runner.retry_context)
        pending = runner.resume(pr, wt, verify_only=True) if waiting_task.get("phase") == "landed" else None
        if pending is False:
            return 1
        if not pending:
            if advisor.enabled(runner.env):
                runner.retry_start = runner.retry_binding(wt, pr)
            return runner.resume_task_write(pr, wt, url, source, feedback, waiting_task)
    else:
        pending = runner.resume(pr, wt)
    if pending is False:
        return 1
    if advisor.enabled(runner.env):
        runner.retry_start = runner.retry_binding(wt, pr)
    if not pending:
        return runner.dispatch_fixer(pr, wt, fixer, source, feedback, head)
    record, fixer = pending
    budget = record["remaining_budget"]
    head = budget.get("head") or head
    runner.base_evidence = budget.get("base_note")   # a new dispatch below replaces it
    if record["reason"] == "fix_verify_failed":
        runner.last_fixer = task.get("fixer", fixer)
        runner.restored_follow_ups = list(budget.get("follow_ups", ()))
        rc, failure, rounds = runner.verify_retry(wt, budget.get("base_sha") or "origin/main", fixer, "pr", pr,
                                                  repairs=budget["verify_repairs"],
                                            repairs_before=budget["repairs_used"])
        if rc:
            if (stopped := runner.stop_if_main_broken(pr, failure, rounds)) is not None:
                return stopped
            return runner.handoff(pr, "fix_verify_failed", f"PR #{pr}: local CI verification failed", failure,
                                  before_labels=lambda: runner.verify_failed(pr, failure, rounds))
        last = runner.last_fixer
        prefix = f"{agents.ADAPTERS[last].DISPLAY_NAME} " if agents.ADAPTERS[last].FIX_RESUMABLE_VIA_REPLY else ""
        rc = runner.finish_verified(
            pr, wt, last, prefix=prefix,
            description_rc=task.get("description_rc", 0), description_reason=task.get("description_reason", ""))
        runner.clear_reply_request(pr, last)
        # An artifact fixer can finish with a base saved by an earlier Grok attempt.
        runner.clear_grok_request(pr)
        recovery.clear(runner.env, runner.env.runtime.issue or pr, pr)
        return rc
    if (record["state"] == "progressed" and not agents.ADAPTERS[fixer].FIX_RESUMABLE_VIA_REPLY
            and runner.head(wt) != head):
        return runner.finish_progressed(pr, wt, fixer, head, budget)
    if record["reason"] == "fix_task_invalid":
        feedback = correction(feedback, budget.get("validation_error", ""))
    if record["state"] != "progressed":   # a completed reply step reconciles from its saved request
        runner.clear_grok_request(pr, keep_base=True)
    return runner.dispatch_fixer(pr, wt, fixer, source, feedback, head)


def result(rc, **extra):
    return {"rc": rc, "defer_vendor": "", "defer": "", **extra}


@session.scoped
def run(command, args, env=None, feedback=""):
    env = session.resolve(env)
    kind, number = (args.kind, args.number) if command == "verify" else ("pr", args.pr)
    issue = number if kind == "issue" else env.runtime.issue
    pr = number if kind == "pr" else 0
    round = env.runtime.round if env.runtime.round != "0" else ""
    hooks = telemetry.from_env(env, issue=issue, pr=pr, round=round)
    runner = Runner(env, hooks=hooks, pr=pr, round=round)
    try:
        if command == "verify":
            rc, failure, rounds = runner.verify(args.wt, args.base, args.vendor, args.kind, args.number)
            return result(rc, failure=failure, rounds=rounds)
        rc = fix_pr(runner, args.pr, args.wt, args.fixer, args.source, feedback, args.head,
                    owner_triggered=getattr(args, "owner_triggered", False))
        if rc == 0:
            runner.acknowledge_push(args.pr)
        return result(rc, fixer=runner.last_fixer, authors=runner.attempt_authors)
    except Deferred as deferred:
        return result(75, defer_vendor=deferred.vendor, defer=deferred.reason)
    except RestoreFailed as failure:
        from . import handoff as owner_handoff
        owner_handoff.run_restore_failed(env, failure, kind=kind, number=number, hooks=hooks, episode=issue)
        return result(1, failure=str(failure))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    fix = sub.add_parser("pr", help="feedback on stdin")
    for name in ("pr", "wt", "fixer", "source"):
        fix.add_argument(f"--{name}", required=True)
    fix.add_argument("--head", default="")
    fix.add_argument("--owner-triggered", action="store_true", help="limit the fix to the owner's requests")
    check = sub.add_parser("verify")
    for name in ("wt", "base", "vendor", "kind", "number"):
        check.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    out = run(args.command, args, feedback=sys.stdin.read() if args.command == "pr" else "")
    print(json.dumps(out, ensure_ascii=False))
    return out["rc"]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"fix: {exc}", file=sys.stderr)
        sys.exit(1)
