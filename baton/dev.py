"""The dev run for one issue (migration slice 4e, #284): the issue item of run.sh.

Spec review first when the issue has no agreed plan, then a vendor implements it in a worktree,
the runner verifies, pushes and opens the PR, and the review loop runs. `run(tick, issue)` is an
item body; it returns the exit code (80: the item ended, the tick may chain on).
"""

from . import eligibility, git_retry, session
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from . import advisor, after_merge, agents, base_note, baseline, checks as check_section, discard, dispatch, fix, handoff as owner_handoff, md, names, pr as pr_helpers, pr_contract, prompts, recovery, restart, scratch, spec, tiers, vendors
from . import intake, recovery_step
from .common import Deferred, MAINTENANCE_PREFIX, PROFILE_MARKER, RestoreFailed, Resume, child_env, defang_markers, git, model_suffix, push

REPLY_CAP = 60000
INTERRUPTED_RESUME_NOTE = ("Continue the interrupted turn under the instructions already given. Finish the task, "
                           "write the requested output files, and end with the required RESULT line.")
RESUME_NOTE = ("This worktree already holds earlier work on this issue (an earlier run stopped early). "
               "Check git log and git status before you continue.")
REVIEW_NOTE = ("This PR was written by the {dev} agent. Besides the usual review, check that it implements the plan agreed on "
               "issue #{issue} (the latest `<!-- baton-verdict: accept|revise` comment; an accept means the issue as "
               "revised in its spec review); where the PR description says it deviates, judge whether the deviation is sound.")


def clean_file(path):
    """Drop every standalone marker line of the file (an agent can forge them), defang quoted ones and end it with one newline."""
    text = defang_markers(Path(path).read_text()).rstrip("\n")
    Path(path).write_text(text + "\n")


def copy_env_files(wt, env_files):
    """The agent's copies of the untracked env files a worktree needs (.worktreeinclude).
    Returns the listed files the worktree still lacks."""
    include = wt / ".worktreeinclude"
    copied, missing = [], []
    for line in include.read_text().splitlines() if include.is_file() else ():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        src = Path(env_files, name)
        if src.is_file():
            (wt / name).parent.mkdir(parents=True, exist_ok=True)
            (wt / name).write_bytes(src.read_bytes())
            copied.append(Path(name).as_posix())
        elif not (wt / name).is_file():
            missing.append(name)
    if copied:
        restart.remember_provisioned(wt, copied)
    return missing


def setup_worktree(tick, wt, branch, issue):
    """The worktree an earlier run left (resume), or a new one off origin/main with the agent's
    untracked env files (.worktreeinclude). Returns (resume_note, ok)."""
    if wt.is_dir():
        return RESUME_NOTE, True
    added = git_retry.run(["git", "-C", tick.repo_dir, "worktree", "add", "-q", "-B", branch, str(wt), "origin/main"],
                          log=tick.log)
    if added.returncode != 0:
        tick.log(f"worktree add failed for #{issue}")
        return "", False
    copy_env_files(wt, tick.env.repo.env_files)
    return "", True


def context_file(tick, issue, branch, plan, data):
    """The issue, the agreed plan and the slices already merged, for the prompt."""
    path = tick.ctx / f"issue-{issue}-dev-{time.strftime('%Y%m%d-%H%M%S')}.md"
    history = pr_helpers.issue_history(tick.gh_repo, issue) or []   # both agent branches: a settled worktree may have been cursor/issue-N's
    merged = [{key: item.get(key) for key in ("number", "title", "body")} for item in history if item.get("merged_at")]
    path.write_text(f"<issue>\n# {data.get('title', '')}\n\n{data.get('body', '')}\n</issue>\n\n<plan>\n{plan}\n</plan>\n"
                    f"<completed-slices>\n{json.dumps(merged) if merged else ''}\n</completed-slices>\n")
    return path


def check_result(tick, dev, outcome, wt, base, body):
    """Why the run is not a PR yet: an empty string when it is ready."""
    if outcome.startswith("RESULT: ready"):
        if Path(body).is_file() and Path(body).stat().st_size:
            clean_file(body)
        if not git(wt, "rev-list", f"{base}..HEAD"):
            return f"{dev} reported ready but made no commit"
        if not Path(body).is_file() or not Path(body).stat().st_size:
            return f"{dev} wrote no PR description ({body})"
        Path(body).write_text(md.strip_wrapping_fence(Path(body).read_text()))
        if not re.search(r"[^\s]", Path(body).read_text().split("\n", 1)[0]):
            return f"{dev}'s PR description has no title on its first line ({body})"
        status, unreadable = fix.uncommitted(wt)
        if unreadable:
            return unreadable
        if status:
            return f"{dev} left uncommitted or untracked files"
        return ""
    if outcome.startswith(("RESULT: blocked", "RESULT: too-large ")):
        return outcome.removeprefix("RESULT: ")
    return outcome


def pr_body(text, issue):
    """The PR description: everything after the title line, the task relation
    prepared for ISSUE (Refs for a partial slice, Closes for a complete one). ValueError when
    the relation is invalid."""
    body = "\n".join(text.split("\n")[1:]).lstrip("\n")
    return pr_contract.prepare(body.rstrip("\n") + "\n", issue).rstrip("\n")


def complete_pr_body(text, issue):
    """pr_body for new dev output, which is complete-only (ADR 0043). ValueError when partial."""
    body = pr_body(text, issue)
    if pr_contract.MARKER.search(body).group(2) == "partial":
        raise ValueError("a dev PR must be complete; answer RESULT: too-large if the issue does not fit one PR")
    return body


def stop(tick, issue, reason, title, text, **recovery_kw):
    """The handoff every gate shares: ready-for-human, a telemetry handoff, a Telegram message."""
    from . import handoff as owner_handoff
    result = owner_handoff.perform(
        tick.env, reason, kind="issue", number=issue, remove=("agent-wip",),
        title=title, text=text, hooks=tick.hooks(issue), item=str(issue), episode=str(issue), **recovery_kw)
    if result.handed_off:
        recovery.clear(tick.env, str(issue), str(issue))
        return 80
    return result


def opening_path(tick, issue):
    return tick.state / f"pr-opening-{issue}.json"


def attempts_path(tick, issue):
    return tick.state / f"dev-attempts-{issue}.json"


def load_attempts(tick, issue):
    """Author ranges of earlier runs: they survive a deferral or a stop, with the advisor off too."""
    try:
        rows = json.loads(attempts_path(tick, issue).read_text())
    except (OSError, ValueError):
        return []
    ok = isinstance(rows, list) and all(isinstance(row, list) and len(row) == 4 for row in rows)
    return rows if ok else []


def save_opening(path, intent):
    """Keep the PR creation intent across a crash, without leaving partial JSON."""
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(intent, sort_keys=True) + "\n")
    temp.replace(path)


def finish_opening(tick, intent, path):
    """Finish the side effects after PR creation. Every step can be repeated after a crash."""
    issue, pr, vendor = intent["issue"], intent["pr"], intent["vendor"]
    shots = tick.ctx / f"issue-{issue}-shots"
    target = tick.ctx / f"pr-{pr}-shots"
    if not target.exists():
        if shots.is_dir():
            shots.replace(target)  # both live below CTX, even when /tmp is a separate mount
        else:
            target.mkdir()  # an older run may have no screenshots
    state = str(tick.state)
    attempts = intent.get("attempts")
    if attempts is None:
        vendors.record_author(state, pr, vendor)
        if agents.ADAPTERS[vendor].RECORDS_AUTHOR_MODEL:
            vendors.record_author_model(state, pr, vendor, intent["model"])
        if not vendors.state_path(state, pr, "contrib").exists():
            vendors.record_contrib(state, pr, vendor, intent["wt"], intent["base"])
    else:
        for attempt in attempts:
            author, model, start, end = attempt
            if agents.ADAPTERS[author].RECORDS_AUTHOR_MODEL:
                vendors.record_author_model(state, pr, author, model)
            vendors.record_author(state, pr, author)
            vendors.record_contrib(state, pr, author, intent["wt"], start, end, once=True)
    scratch.path(tick.env.dirs, "dev", issue).unlink(missing_ok=True)
    tick.active["issue"] = ""
    if (tick.state / f"review-pending-{pr}").exists():
        path.unlink(missing_ok=True)
        return 0  # the normal pending-review step will resume it
    tick.notify(f"#{issue}: {vendor} opened PR #{pr}, reviewing", f"https://github.com/{tick.gh_repo}/pull/{pr}")
    try:
        after_merge.file_pr_bugs(pr, issue)
    except Exception as error:
        tick.log(f"PR #{pr}: filing side bugs failed: {error}")
    try:
        rc = tick.review_loop(pr, intent["wt"], REVIEW_NOTE.format(dev=vendor, issue=issue), "agent", "pool", issue=issue)
    finally:
        # Once the review checkpoint exists it owns continuation, even if this call defers.
        if (tick.state / f"review-pending-{pr}").exists():
            path.unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    return 75 if rc == 75 else 80


def _matches_merged_view(tick, remote, branch, issue):
    """True when a gh pr view payload matches the intent's branch, base, repo, owner and issue."""
    if remote.get("headRefName") != branch:
        return False
    return tick.matches_merged_issue(remote, issue)


def _matches_closed_intent(tick, item, intent, issue):
    """True when a REST history entry is closed/merged and matches the saved intent."""
    if (item.get("state") or "").lower() != "closed" and not item.get("merged_at"):
        return False
    if (item.get("head") or {}).get("sha") != intent["head"]:
        return False
    return tick.matches_merged_issue(item, issue)


def stuck_stamp():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def set_aside(path):
    """Rename the record to pr-opening-<issue>.json.stuck-<UTC>; an earlier .stuck file is never overwritten."""
    stamp = stuck_stamp()
    for n in range(1000):
        target = path.with_name(f"{path.name}.stuck-{stamp}" + (f"-{n}" if n else ""))
        if not target.exists():
            path.rename(target)
            return target
    raise OSError(f"no free .stuck name for {path.name}")


def opening_records(tick, issue):
    """The live record and the set-aside ones of ISSUE."""
    live = opening_path(tick, issue)
    return [live] * live.exists() + sorted(tick.state.glob(f"{live.name}.stuck-*"))


def check_attempts(attempts):
    """ValueError unless ATTEMPTS is absent, null or a list of [vendor, model, start, end] rows."""
    if attempts is None:
        return
    if not isinstance(attempts, list) or not all(
            isinstance(row, list) and len(row) == 4 and row[0] in agents.ADAPTERS
            and all(isinstance(part, str) for part in row[1:]) for row in attempts):
        raise ValueError("saved attempts are malformed")


def resume_opening(tick, path):
    """Reconcile a saved creation intent with GitHub before resuming its review. A recovery that
    cannot finish sets the record aside and hands the issue off, once (#502); the tick goes on."""
    issue = path.name.removeprefix("pr-opening-").removesuffix(".json")
    if not (issue.isascii() and issue.isdecimal()):
        tick.log(f"PR opening record {path.name} has no issue number, skipped")
        return 0
    if hold := eligibility.owner_action_hold(tick.gh_json, tick.gh_repo, issue):
        tick.log(f"#{issue}: PR opening waits; {hold}")
        return 0
    known = {}
    try:
        done, intent = reconcile_opening(tick, path, known)
    except Deferred:
        raise
    except Exception as exc:
        hand_off_opening(tick, path, issue, f"{type(exc).__name__}: {exc}", known)
        return 0
    if intent is None:
        return done
    try:
        return finish_opening(tick, intent, path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        tick.log(f"PR opening recovery stopped for {path.name}: {exc}")
        return 1


def hand_off_opening(tick, path, issue, failure, known):
    """Move the record aside first, then hand off once: nothing replays a GitHub write across ticks."""
    tick.log(f"PR opening recovery stopped for {path.name}: {failure}")
    try:
        stuck = set_aside(path)
    except OSError as exc:
        tick.log(f"#{issue}: could not set {path.name} aside, no handoff sent; retrying next tick: {exc}")
        return
    pr, branch = known.get("pr", ""), known.get("branch", "")
    text = (f"Recovery of an interrupted PR creation for #{issue} failed: {failure}. "
            f"Branch {branch or 'unknown'}, PR {'#' + pr if pr else 'unknown'}. "
            f"The record was moved to {stuck}. To have baton retry, rename it back to {path.name} "
            f"and remove ready-for-human; to drop the recovery, delete it.")
    try:
        stop(tick, issue, "pr_opening_unreconciled", f"#{issue}: PR opening could not be reconciled", text)
    except Exception as exc:
        tick.log(f"#{issue}: handoff of {stuck.name} failed: {type(exc).__name__}: {exc}")


def reconcile_opening(tick, path, known):
    """(rc, None) when the record is settled, (None, intent) when finish_opening is to run; raises on any failure.
    KNOWN receives the branch and PR number found so far, for the handoff."""
    intent = json.loads(path.read_text())
    if isinstance(intent, dict):
        if isinstance(intent.get("branch"), str):
            known["branch"] = intent["branch"]
        if isinstance(intent.get("pr"), (str, int)) and not isinstance(intent["pr"], bool):
            known["pr"] = str(intent["pr"] or "")
    issue = str(intent["issue"])
    branch = intent["branch"]
    wt = names.worktree_for(tick.wt_root, branch)
    if (not issue.isdecimal() or path != opening_path(tick, issue)
            or names.issue_of(branch) != issue or intent["wt"] != str(wt)
            or intent["vendor"] not in agents.ADAPTERS
            or not re.fullmatch(r"[a-f0-9]{40,64}", intent["head"])
            or not re.fullmatch(r"[a-f0-9]{40,64}", intent["base"])
            or not isinstance(intent["model"], str)):
        raise ValueError("saved branch identity is invalid")
    check_attempts(intent.get("attempts"))
    pr = str(intent.get("pr") or "")
    if pr and (tick.state / f"review-pending-{pr}").exists():
        if not pr.isdecimal():
            raise ValueError("invalid PR number")
        remote = tick.gh_json("pr", "view", pr, "-R", tick.gh_repo, "--json",
                              "state,headRefName,baseRefName,isCrossRepository,author,body")
        if isinstance(remote, dict) and remote.get("state") == "MERGED" and _matches_merged_view(tick, remote, branch, issue):
            if not tick.record_merged_settlement(pr, issue):
                raise OSError("could not write settlement record")
            tick.settle_recorded_merge(pr, issue)
        path.unlink(missing_ok=True)
        return 0, None
    if not pr:
        listed = tick.gh_json("pr", "list", "-R", tick.gh_repo, "--state", "open", "--head", branch,
                              "--json", "number")
        if listed is None:
            raise ValueError("expected exactly one open PR for saved branch")
        if len(listed) == 0:
            history = pr_helpers.branch_history(tick.gh_repo, branch)
            if history is None:
                raise ValueError("expected exactly one open PR for saved branch")
            matches = [item for item in history if _matches_closed_intent(tick, item, intent, issue)]
            if len(matches) != 1:
                raise ValueError("expected exactly one open PR for saved branch")
            matched = matches[0]
            matched_pr = str(matched.get("number") or "")
            if matched_pr:
                known["pr"] = matched_pr
            if matched.get("merged_at"):
                matched_pr = str(matched["number"])
                if not tick.record_merged_settlement(matched_pr, issue):
                    raise OSError("could not write settlement record")
                tick.settle_recorded_merge(matched_pr, issue)
            path.unlink(missing_ok=True)
            return 0, None
        if len(listed) != 1:
            raise ValueError("expected exactly one open PR for saved branch")
        pr = str(listed[0]["number"])
        known["pr"] = pr
    if not pr.isdecimal():
        raise ValueError("invalid PR number")
    remote = tick.gh_json("pr", "view", pr, "-R", tick.gh_repo, "--json",
                          "state,headRefName,headRefOid,baseRefName,isCrossRepository,isDraft,author,body,labels")
    if not isinstance(remote, dict):
        raise ValueError("could not read PR from GitHub")
    if remote.get("state") == "MERGED":
        if _matches_merged_view(tick, remote, branch, issue):
            if not tick.record_merged_settlement(pr, issue):
                raise OSError("could not write settlement record")
            tick.settle_recorded_merge(pr, issue)
        path.unlink(missing_ok=True)
        return 0, None
    if remote.get("state") == "CLOSED":
        path.unlink(missing_ok=True)
        return 0, None
    related_issue, _ = pr_contract.relation(remote)
    if (remote.get("state") != "OPEN" or remote.get("headRefName") != branch
            or remote.get("headRefOid") != intent["head"] or remote.get("baseRefName") != "main"
            or remote.get("isCrossRepository") is not False or remote.get("isDraft") is not False
            or (remote.get("author") or {}).get("login") != tick.owner or related_issue != issue):
        raise ValueError("PR identity, HEAD or task relation does not match saved intent")
    if any(label.get("name") == "ready-for-human" for label in remote.get("labels") or []):
        path.unlink(missing_ok=True)
        return 0, None
    if (not wt.is_dir() or git(wt, "branch", "--show-current") != branch
            or git(wt, "rev-parse", "HEAD") != intent["head"]):
        raise ValueError("saved worktree does not match")
    intent["pr"] = pr
    save_opening(path, intent)
    tick.log(f"#{issue}: recovering PR #{pr} after interrupted creation")
    return None, intent


Handoff, Interruptions = recovery_step.Handoff, recovery_step.Interruptions


def discard_run(tick, issue, wt, record, kind, vendor, model, log, final=False):
    """Step 2: back up the uncommitted part, reset the tree, remember the run. Handoff when it fails."""
    step = recovery_step.Step(record, issue, wt)
    log = log or str(tick.ctx / f"issue-{issue}-{vendor}.jsonl")
    try:
        step.begin(kind, vendor, model, log, final)
    except restart.Failed as exc:
        raise Handoff(f"Discarding {vendor}'s interrupted run could not start: {exc}. "
                      f"No other vendor was started.\n{record.describe()}")
    done = discard.discard(wt, log, step)
    edits = "uncommitted superproject edits" if done.superproject_only else "uncommitted edits"
    tick.log(f"#{issue}: {vendor} run {kind}: "
             + (f"{edits} saved to {done.patch}" if done.patch
                else f"{edits} saved in the backup only" if done.backup
                else "uncommitted edits found, no backup confirmed" if done.edits else "no uncommitted edits")
             + (f" (backup {done.backup})" if done.backup else "")
             + (f"; {done.note}" if done.note else "")
             + ("; worktree reset" if done.ok else f"; discard failed ({done.error})"))
    try:
        step.finish(kind, vendor, model, log, done.patch, final or not done.ok, done.backup, done.edits,
                    superproject_only=done.superproject_only, note=done.note or done.error)
    except restart.Failed as exc:
        raise Handoff(f"Recording {vendor}'s interrupted run failed: {exc}. No other vendor was started.")
    if not done.ok:
        raise Handoff(f"Discarding {vendor}'s interrupted run failed: {done.error}. "
                      f"No other vendor was started.\n{record.describe()}")
    return done


def discard_evidence(run):
    """What the runner can confirm, read-only, of an unfinished discard."""
    wt = run.get("worktree") or ""
    ref = run.get("ref")
    if ref:
        found = session.run_process(["git", "-C", wt, "rev-parse", "--verify", "-q", "--end-of-options", ref],
                                    capture_output=True, env=child_env())
        if found.returncode == 0:
            return f"saved in {ref}"
        if found.returncode != 1:
            error = found.stderr.decode(errors="replace").strip() or f"exit {found.returncode}"
            raise restart.Failed(f"git rev-parse failed in {wt}: {error}")
    if run.get("clean"):
        return "no uncommitted edits were found"
    status = None
    if Path(wt).is_dir():
        paths = restart.pathspecs(restart.provisioned_excludes(wt))
        status = restart._git(wt, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                              "--ignore-submodules=none", *paths)
    now = ("the worktree could not be read" if status is None
           else "the worktree has uncommitted edits" if status else "the worktree is clean")
    return f"no backup confirmed; {now}"


def clean_check(wt):
    """Handoff unless WT is clean: no first run or redo launches on an unverified tree."""
    try:
        entries = discard.dirty(wt)
    except restart.Failed as exc:
        raise Handoff(f"The clean check of {wt} failed: {exc}. No vendor was started.")
    if entries:
        raise Handoff(f"The worktree {wt} is not clean ({len(entries)} uncommitted entries, e.g. {entries[0]}): "
                      f"the clean check failed. No vendor was started.")


def end_interrupted(tick, issue, record, title, text):
    """Hand an ended interruption recovery to the owner. The record is cleared only once the handoff
    succeeded: a failed or cut-short handoff leaves it, so the next tick hands off again instead of
    starting another vendor."""
    return stop_retiring(tick, issue, title, text, record.clear)


def stop_retiring(tick, issue, title, text, retire):
    """Hand off, then RETIRE the record, but only once the label is set: a handoff whose label write
    failed leaves agent-wip and no PR, so the record stays and the next tick hands off again (#490)."""
    labelled = []
    result = stop(tick, issue, "dev_run_failed", title, text,
                  after_labels=lambda done: labelled.append(done.returncode == 0))
    if result == 80 and labelled == [True]:
        retire()
    return result


def open_launch(tick, issue, wt, record, role, vendor, tag):
    """Journal a launch before its dispatch (#490): it stays open until the write that takes the step over."""
    if record is None:
        return
    head, branch = git(wt, "rev-parse", "HEAD") or "", git(wt, "branch", "--show-current") or ""
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        recovery_step.Step(record, issue, wt).launch(role, vendor, tag, started, branch, head)
    except restart.Failed as exc:
        raise Handoff(f"Recording the {role} launch of {vendor} failed: {exc}. No vendor was started.")


def close_launch(issue, wt, record):
    """A first run that deferred spent no interruption: its launch entry goes."""
    try:
        recovery_step.Step(record, issue, wt).close_launch()
    except restart.Failed as exc:
        raise Handoff(f"Closing the launch record failed: {exc}. No other vendor was started.")


def run_dev_worker(tick, issue, dev_vendor, wt, branch, body, base, plan, payload, resume_note, hooks, env, evidence,
                   *, redo=False, record=None):
    """Implementer dispatch and outcome check; returns fail text or '' when ready. REDO: the first
    vendor was interrupted, so this one starts over on the clean tree (it gets no resume)."""
    ctx = context_file(tick, issue, branch, plan, payload)
    shots = str(tick.ctx / f"issue-{issue}-shots")
    prompt = prompts.render(tick.self_dir / "dev-prompt.md", [
        ("BASE_FACTS", base_note.writer_facts(evidence)), ("VENDOR", dev_vendor), ("ISSUE", issue), ("GH_REPO", tick.gh_repo), ("WORKTREE", str(wt)), ("BRANCH", branch),
        ("PR_BODY_FILE", body), ("RESUME_NOTE", resume_note), ("CONTEXT_FILE", str(ctx)), ("SHOTS_DIR", shots),
        ("BASE", base)], env=env,
                            adapter=agents.ADAPTERS.get(dev_vendor))
    run_env = env.with_runtime(shots_dir=shots, pr_body_file=body, verify_base=base)
    settings = str(tick.self_dir / "settings.json")
    tag = f"issue-{issue}-dev"
    first_tag = f"{tag}-redo" if redo else tag
    open_launch(tick, issue, wt, record, "redo" if redo else "first", dev_vendor, first_tag)
    out = dispatch.dispatch(dev_vendor, "dev", prompt, first_tag, str(wt), settings, body,
                            run_env, hooks, recover_interrupt=True, **({"recovery": "redo"} if redo else {}))
    if out["rc"] == 75:
        if redo:   # quota, busy or auth after editing is no interruption: clean up before deferring
            discard_run(tick, issue, wt, record, "deferred", dev_vendor, out.get("model") or "unknown", out.get("log", ""))
        else:
            close_launch(issue, wt, record)
        return "", "", out
    if data := (None if redo else out.get("resume")):
        resume = Resume(**data)
        try:
            time.sleep(owner_handoff.DELAYS[0])   # the first launch's entry stays open through the delay
            open_launch(tick, issue, wt, record, "resume", dev_vendor, f"{tag}-resume")
            resumed = dispatch.dispatch(
                dev_vendor, "dev", INTERRUPTED_RESUME_NOTE, f"{tag}-resume", str(wt), settings, body,
                run_env, hooks, continues_step=True, recover_interrupt=True, recovery="resume", resume=resume)
            # Until redo is wired, an unavailable resume takes the existing failure path.
            # In particular, do not defer a new first attempt with interrupted edits in place.
            if resumed["rc"] != 75:
                out = resumed
        finally:
            if resume.artifacts:
                shutil.rmtree(resume.artifacts, ignore_errors=True)
    outcome = out["outcome"]
    if out.get("interrupted"):   # no result line: the caller recovers, and no failure note goes up
        return "interrupted", outcome, out
    fail = check_result(tick, dev_vendor, outcome, str(wt), base, body)
    if fail:
        reply = "\n".join(line for line in defang_markers(out.get("reply") or "").split("\n") if not line.startswith("RESULT: "))
        pr_helpers.gh("issue", "comment", issue, "-R", tick.gh_repo, "--body",
                      f"<!-- baton-note by={dev_vendor}{model_suffix(out.get('model'))} -->\n{dev_vendor} stopped: {fail}\n\n{reply[:REPLY_CAP]}")
    return fail, outcome, out


def worker_failure(fail, outcome):
    if not fail:
        return ""
    if fail.startswith("blocked"):
        return "dev_blocked"
    if fail.startswith("too-large"):
        return "dev_too_large"
    return "dev_result_invalid" if outcome.startswith("RESULT: ready") else "dev_run_failed"


def issue_binding(wt, issue, branch, payload):
    # The worker does not rebase on resume, so main's tip is not an input of its retry.
    current = recovery.issue_fingerprint(wt, issue, base="origin/main")
    if current["branch"] != branch or not current["clean"] or not current["local_head"]:
        return None
    comments = [comment for comment in payload["comments"]
                if not comment["body"].startswith(("<!-- baton-note by=", PROFILE_MARKER))]
    current["issue_evidence"] = recovery.feedback_digest(json.dumps(
        [payload["title"], payload["body"], comments], sort_keys=True))
    return current


def live_issue_binding(tick, env, wt, issue, branch):
    fresh, _ = spec.read_issue(env, issue, recovery=True)
    if fresh is None:
        return None
    labels = {label.get("name") for label in fresh["labels"]}
    if "ready-for-agent" in labels:
        if not tick.owner_ready(issue) and not tick.child_authorized(issue):
            return None
    elif tick.force_issue != str(issue) and not tick.child_authorized(issue):
        return None
    return issue_binding(wt, issue, branch, fresh)


def push_flag(tick, issue):
    return tick.state / f"dev-push-waiting-{issue}"


def owner_feedback_digest(owner, comments):
    rows = [
        (row["id"], row["body"])
        for row in comments
        if (row["author"] or {}).get("login") == owner and not row["body"].startswith("<!-- baton")
    ]
    return owner_handoff.body_digest(json.dumps(sorted(rows)))


def check_dev_push(tick, env, binding):
    # Use the backed-off `gh` path (not once/call): tick tests patch `gh`, and a disposition
    # check after resume must not treat a missing `call` stub as a permanent failure.
    data, transient = spec.read_issue(env, binding["issue"])
    if data is None:
        return "retry" if transient else "failed"
    if data["state"] == "CLOSED":
        return "superseded"
    labels = {label["name"] for label in data["labels"]}
    if "ready-for-human" in labels:
        return "paused"
    # An open PR for this branch means another path already finished the push.
    listed = tick.gh_json("pr", "list", "-R", tick.gh_repo, "--state", "open", "--head", binding["branch"],
                          "--json", "number,isCrossRepository")
    if listed is None:
        return "retry"
    # A fork's same-named branch is absence, not supersession.
    if any(not row.get("isCrossRepository") for row in listed):
        return "superseded"
    if owner_feedback_digest(env.owner, data["comments"]) != binding["feedback"]:
        return "changed"
    return "ok"


def finish_dev_push(tick, binding):
    """Continuation after a landed dev push: open the PR from the saved description (#151)."""
    issue, wt, branch = binding["issue"], binding["wt"], binding["branch"]
    git_retry.run(
        ["git", "-C", wt, "fetch", "-q", "origin",
         f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
        capture_output=True, text=True)
    error = base_note.write_landed_record(
        tick.env.dirs.state, branch, binding["commit"], binding.get("base_note"), "dev",
        remote=binding["remote"])
    if error:
        tick.log(f"#{issue}: recording the writer's base failed: {error}")
    intent = {"issue": str(issue), "branch": branch, "wt": str(wt), "base": binding["base"],
              "head": binding["commit"], "vendor": binding["vendor"],
              "model": binding["model"], "attempts": binding["attempts"], "pr": ""}
    scratch.path(tick.env.dirs, "dev", issue).write_text(binding["title"] + "\n\n" + binding["body_text"] + "\n")
    save_opening(opening_path(tick, issue), intent)
    recovery.clear(tick.env, issue, issue)
    attempts_path(tick, issue).unlink(missing_ok=True)
    owner_handoff.clear_retry(tick.env, issue, owner_handoff.DEV_PUSH)
    push_flag(tick, issue).unlink(missing_ok=True)
    created = pr_helpers.gh("pr", "create", "-R", tick.gh_repo, "--head", branch, "--base", "main",
                            "--title", binding["title"], "--body", binding["body_text"])
    if created.returncode != 0:
        tick.log(f"#{issue}: PR create returned an error; saved intent will be reconciled on the next tick"
                 f"{pr_helpers.why(created)}")
        tick.notify(f"#{issue}: PR creation needs reconciliation",
                    f"branch {branch} is pushed. https://github.com/{tick.gh_repo}/issues/{issue}")
        return 1
    pr = created.stdout.strip().rsplit("/", 1)[-1]
    if not pr.isdecimal():
        tick.log(f"#{issue}: PR create returned an unexpected URL; saved intent will be reconciled")
        return 1
    intent["pr"] = pr
    save_opening(opening_path(tick, issue), intent)
    return finish_opening(tick, intent, opening_path(tick, issue))


def push_with_retry(tick, env, issue, wt, branch, *, vendor, title, body_text, base, attempts, model,
                    gate_result, feedback, evidence=None, pending=None):
    """Save before pushing the implementation branch, or consume a due attempt (#151)."""
    reason = owner_handoff.DEV_PUSH
    url = f"https://github.com/{tick.gh_repo}/issues/{issue}"
    title_msg = f"#{issue}: pushing {vendor}'s branch failed"
    text = f"#{issue}: pushing {vendor}'s branch failed"
    initial = pending is None

    def handoff(message):
        push_flag(tick, issue).unlink(missing_ok=True)
        return stop(tick, issue, reason, title_msg, f"{message} {url}")

    try:
        found = owner_handoff.load_retry(env, issue, reason)
    except owner_handoff.RetryUnreadable as exc:
        return handoff(f"Could not read the saved push operation: {exc}")
    if initial:
        if found is not None:
            raise Deferred("handoff-retry", reason, lends_slot=False)
        # The replacement after a closed PR (#303): on the active branch, and not the closed work.
        try:
            closed = restart.closed_heads(tick, issue)
            restart.attach(tick, issue, wt, branch, closed)
            rejected = restart.built_on(wt, "HEAD", closed)
        except restart.Failed as exc:
            return handoff(f"{branch} is committed in {wt}; {exc}.")
        if rejected:
            return handoff(f"{branch} is committed in {wt}; its HEAD is built on closed PR #{rejected}, not pushing.")
        if env.repo.signoff:
            from .common import sign_off
            if not sign_off(wt):
                return handoff(f"{branch} is committed in {wt}; sign-off failed.")
        dest = owner_handoff.push_destination(wt, branch) or branch
        commit = git(wt, "rev-parse", "HEAD")
        if not dest or not commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
            return handoff(f"{branch} is committed in {wt}; local commit or branch missing.")
        remote, unreadable_transient = owner_handoff.observe_remote(wt, dest)
        if remote is None and not unreadable_transient:
            return handoff(f"{branch} is committed in {wt}; could not observe the remote ref.")
        if gate_result:
            # Named after sign-off so the SHA is the one that reaches origin.
            short = git(wt, "rev-parse", "--short", commit) or commit[:7]
            body_text += f"\n\n## E2E gate\n{gate_result}, on {short}. The runner ran this."
        binding = {
            "issue": str(issue), "commit": commit, "branch": dest, "ref": dest,
            "remote": remote, "lease": restart.lease(wt, remote, commit, closed),
            "upstream": True, "wt": str(wt), "feedback": feedback,
            "vendor": vendor, "title": title, "body_text": body_text, "base": base,
            "model": model, "gate_result": gate_result or "", "attempts": attempts, "base_note": evidence,
        }
        push_flag(tick, issue).write_text(str(issue))
        pending = owner_handoff.prepare_retry(env, issue, reason, issue, binding)
        if pending is None:
            return handoff(f"{branch} is committed in {wt}; the push inputs could not be saved.")
    else:
        if found is None:
            if push_flag(tick, issue).exists():
                return handoff("The saved push operation is missing; not running the implementer again.")
            return handoff("The saved push operation is missing.")
        pending = found
        binding = pending["continuation"]
        if not pending.get("phase") and int(owner_handoff.clock()) < pending["due"]:
            raise Deferred("handoff-retry", reason, lends_slot=False)
        disposition = check_dev_push(tick, env, binding)
        if disposition == "superseded":
            advisor.finish_episode(env, "issue", issue, "superseded")
            owner_handoff.clear_retry(env, issue, reason)
            push_flag(tick, issue).unlink(missing_ok=True)
            return 80
        if disposition == "paused":
            raise Deferred("handoff-retry", reason, lends_slot=False)
        if disposition == "changed":
            return handoff(f"{binding['branch']} is committed in {binding['wt']}; owner feedback changed.")
        if pending.get("phase"):
            if disposition == "ok" and owner_handoff.check_push_landed(binding) == "landed":
                return finish_dev_push(tick, binding)
            return handoff(f"{binding['branch']} is committed in {binding['wt']}; could not confirm the landed push.")
        if pending["attempts"] < owner_handoff.MAX_ATTEMPTS:
            result = stop(tick, issue, reason, title_msg, f"{text}. {url}", resume=True)
            if isinstance(result, owner_handoff.Result):
                if result.action == owner_handoff.DEFER:
                    raise Deferred("handoff-retry", reason, lends_slot=False)
                if result.action != owner_handoff.RETRY:
                    push_flag(tick, issue).unlink(missing_ok=True)
                    return 80
                binding = result.continuation
            else:
                return result
        if disposition != "ok":
            if pending["attempts"] + 1 < owner_handoff.MAX_ATTEMPTS:
                raise Deferred("handoff-retry", reason, lends_slot=False)
            return handoff(f"{binding['branch']} is committed in {binding['wt']}; could not verify the owner inputs.")
        if binding["remote"] is None:
            if not owner_handoff.check_push_local(binding):
                return handoff(f"{binding['branch']} is committed in {binding['wt']}; local inputs changed.")
            remote, unreadable_transient = owner_handoff.observe_remote(binding["wt"], binding["branch"])
            if remote is not None:
                try:
                    lease = restart.lease(binding["wt"], remote, binding["commit"],
                                          restart.closed_heads(tick, issue) if remote else {})
                except restart.Failed as exc:
                    return handoff(f"{binding['branch']} is committed in {binding['wt']}; {exc}.")
                consumed = owner_handoff.load_retry(env, issue, reason)
                binding = owner_handoff.save_push_baseline(
                    env, issue, issue, consumed, remote, reason=reason, lease=lease)
                pending = {**pending, "continuation": binding}
            elif not unreadable_transient:
                return handoff(f"{binding['branch']} is committed in {binding['wt']}; could not observe the remote ref.")

    binding = pending["continuation"] if initial else binding
    if not initial:
        pr_helpers.gh("issue", "edit", issue, "-R", tick.gh_repo, "--add-label", "agent-wip")
    pushed = None
    if binding["remote"] is None:
        status = "retry"
    else:
        status = owner_handoff.check_push_landed(binding)
    if status == "absent" and (initial or pending["attempts"] < owner_handoff.MAX_ATTEMPTS):
        lease = {"lease": binding["lease"]} if binding.get("lease") else {}
        pushed = push(binding["wt"], f"{binding['commit']}:refs/heads/{binding['branch']}",
                      upstream=binding["upstream"], signoff=False, **lease)
        if pushed:
            status = "landed"
        else:
            status = owner_handoff.check_push_landed(binding)
            if status != "landed" and not pushed.transient:
                detail = pushed.detail or "permanent push failure"
                return handoff(f"{binding['branch']} is committed in {binding['wt']}; {detail}.")
            if status == "absent":
                status = "retry"
    if status == "landed":
        landed = {**owner_handoff.load_retry(env, issue, reason), "phase": "landed"}
        owner_handoff.restore_retry(env, issue, reason, issue, landed)
        return finish_dev_push(tick, binding)
    if status in ("changed", "failed"):
        return handoff(f"{binding['branch']} is committed in {binding['wt']}; inputs changed or the remote is unreadable.")
    if status == "retry":
        attempts_n = pending["attempts"] + (0 if initial else 1)
        if attempts_n < owner_handoff.MAX_ATTEMPTS:
            now = int(owner_handoff.clock())
            owner_handoff.restore_retry(
                env, issue, reason, issue,
                {**pending, "attempts": attempts_n, "scheduled": now,
                 "due": now + owner_handoff.DELAYS[attempts_n]})
            raise Deferred("handoff-retry", reason, lends_slot=False)
    detail = getattr(pushed, "detail", "") or status
    return handoff(f"{binding['branch']} is committed in {binding['wt']}; {detail}.")


def waiting_dev_push(tick, env, issue):
    try:
        found = owner_handoff.load_retry(env, issue, owner_handoff.DEV_PUSH)
    except owner_handoff.RetryUnreadable as exc:
        return stop(tick, issue, owner_handoff.DEV_PUSH,
                    f"#{issue}: pushing branch failed",
                    f"Could not read the saved push operation: {exc}")
    if found is None and push_flag(tick, issue).exists():
        return stop(tick, issue, owner_handoff.DEV_PUSH,
                    f"#{issue}: pushing branch failed",
                    "The saved push operation is missing; not running the implementer again.")
    return found


def accepted(plan):
    """Whether PLAN is an accept verdict's, not a revise one's or none."""
    verdict = spec.verdict_match(plan or "")
    return bool(verdict) and verdict[1] == "accept"


def run(tick, issue):
    if held := opening_records(tick, issue):
        tick.log(f"#{issue}: not started, the PR-opening record {held[0].name} exists (#502)")
        return 0
    env, repo = tick.env.with_runtime(issue=str(issue)), tick.gh_repo   # dev carries its tier after the intake
    branch, wt = names.for_issue(tick.wt_root, issue)
    body = str(scratch.path(env.dirs, "dev", issue))
    shots = str(tick.ctx / f"issue-{issue}-shots")
    url = f"https://github.com/{repo}/issues/{issue}"
    tick.active["issue"] = issue
    hooks = tick.hooks(issue)
    waiting = waiting_dev_push(tick, env, issue)
    if isinstance(waiting, dict):
        return push_with_retry(tick, env, issue, wt, branch, vendor=waiting["continuation"]["vendor"],
                               title=waiting["continuation"]["title"],
                               body_text=waiting["continuation"]["body_text"],
                               base=waiting["continuation"]["base"],
                               attempts=waiting["continuation"]["attempts"],
                               model=waiting["continuation"]["model"],
                               gate_result=waiting["continuation"]["gate_result"],
                               feedback=waiting["continuation"]["feedback"], pending=waiting)
    if waiting is not None:
        return 80
    # The record is read before anything can change the worktree (#487): an unfinished discard, an
    # unreadable record or a closed-PR worktree hands off here, and fresh_start never runs.
    record = tick.state / f"dev-interrupted-{issue}.json"
    try:
        interruptions = Interruptions(record)
        # An open launch is never probed: the vendor may have changed git config or hooks (#490).
        unfinished = (interruptions.describe(discard_evidence)
                      if interruptions.unfinished() and not interruptions.launches() else "")
    except Handoff as exc:
        return stop_retiring(tick, issue, f"#{issue}: interruption record unreadable", f"{exc} {url}",
                             lambda: record.replace(record.with_name(record.name + ".unreadable")))
    scanned = None
    if interruptions.runs:   # a saved recovery: end it before anything else when it cannot go on
        stale = ""
        if interruptions.launches():
            stale = ("A dev launch did not close: the runner stopped during or right after it, so the vendor may "
                     "have run. The runner never continues it: no vendor was started and nothing was run in the "
                     "worktree. The worktree's state was not read because the run may have changed its git "
                     f"control files. Run logs are in {tick.logs}.")
        elif unfinished:
            stale = ("A discard of an interrupted run did not finish. The runner never resumes it: nothing was "
                     "changed in the worktree and no vendor was started.")
        elif interruptions.terminal():
            stale = "The interruption recovery already ended without a result."
        else:
            try:
                scanned = restart.scan(tick, issue)
                closed = scanned[3]
            except restart.Failed as exc:
                tick.log(f"#{issue}: closed-PR check stopped, nothing changed: {exc}; retrying next tick")
                return 1
            if closed:
                stale = ("The interrupted runs belong to a worktree built on a closed PR "
                         f"(#{next(iter(closed.values()))[1]}). Recovery does not continue on a replacement tree.")
            elif interruptions.vendors() and not tick.has_alternate("dev", tick.all_vendors(),
                                                                    interruptions.vendors(), env=env):
                stale = "No other vendor is eligible for the redo of the interrupted run."
        if stale:
            last = interruptions.runs[-1]["vendor"]
            text = f"{stale}\n{interruptions.describe_launches() if interruptions.launches() else unfinished or interruptions.describe()}"
            return end_interrupted(tick, issue, interruptions, f"#{issue}: {last} stopped", f"{text} {url}")

    def recovery_stop(text):
        return stop(tick, issue, recovery_reason, f"#{issue} needs you", text)

    recovery_reason = "dev_run_failed"

    try:
        saved = recovery.load(env, issue, issue)
    except recovery.RecoveryUnreadable as error:
        return recovery_stop(str(error))
    saved = saved if saved and saved["role"] == "dev" and saved["reason"].startswith("dev_") else None
    verification = bool(saved and saved["reason"] == "dev_verify_failed")
    if verification:
        recovery_reason = "dev_verify_failed"
    continuing = bool(saved or interruptions.runs)
    if continuing:
        try:
            if not wt.is_dir() or restart.holder(tick.repo_dir, branch) != wt.resolve():
                return recovery_stop("Saved dev worktree is missing or no longer holds its branch.")
            if reset := (scanned or restart.scan(tick, issue))[3]:
                _, pr = next(iter(reset.values()))
                return recovery_stop(f"Saved dev worktree was built on a closed PR (#{pr}).")
        except restart.Failed as exc:
            tick.log(f"#{issue}: saved worktree check stopped, nothing changed: {exc}; retrying next tick")
            return 1
    else:
        # Work built on a PR the owner closed is saved and set aside before a fresh start (#303).
        started = restart.fresh_start(tick, issue)
        if started is None:
            return 1
        branch, wt = started
    runner = spec.Spec(env, hooks, issue)
    payload = tick.recovered_issues.pop(str(issue), None)
    if payload is None:
        payload = runner.issue_payload()
    if payload is None:
        return 80
    plan = spec.verdict_plan(env, issue, listed=payload["comments"])
    fetch = "tick"   # the writer's origin/main is the tick's own fetch, unless one runs below
    # The intake profile (#238, observation only): before the spec loop, and again once accepted.
    if not accepted(plan) and not spec.accept_pending(env, issue, listed=payload["comments"]):
        intake.run(env, issue, payload, "pickup")
    spec_env = intake.reconcile(env, issue)   # the spec loop reads spec and spec_review from this record; dev reads its own below
    if not plan:
        tick.recovered_issues[str(issue)] = payload
        if not tick.spec_loop(issue, session=spec_env):
            return 80
        if tick.parent_waits(issue):   # a child may have opened while the spec ran
            return 80
        # The spec step may have re-applied the label with the App token after the owner removed it:
        # development needs the owner's own label (or the parent's authorization) as of now.
        if not tick.owner_ready(issue) and not tick.child_authorized(issue):
            tick.log(f"#{issue}: ready-for-agent is not the owner's after the spec loop; waiting")
            return 80
        fetched = git_retry.run(["git", "-C", tick.repo_dir, "fetch", "-q", "--prune", "origin"], log=tick.log)
        fetch = "failed" if fetched.returncode else "fetched"
        payload = runner.issue_payload()
        if payload is None:
            return 80
        plan = spec.verdict_plan(env, issue, listed=payload["comments"])
        if not plan:
            tick.notify(f"#{issue}: spec accepted but no plan comment found", url)
            return 1
    if accepted(plan):
        advisor.finish_episode(env, "issue", issue, "accept")
    if reason := tick.draining():
        raise Deferred("maintenance", f"{MAINTENANCE_PREFIX}{reason}")
    if accepted(plan):
        intake.run(env, issue, payload, "accept")
    env = tiers.carry(intake.reconcile(env, issue), "dev", issue)   # the accept profile wins over pickup
    picker = dict(mode="contrib", candidates=tick.all_vendors(), issue=issue)
    binding = lambda: live_issue_binding(tick, env, wt, issue, branch)
    tried = interruptions.vendors()
    budget = saved["remaining_budget"] if saved else {}
    worker_done = budget.get("worker_done") is True
    pending = None
    resume_note = RESUME_NOTE
    if saved:
        try:
            pending = recovery.resolve(env, saved, binding, local=verification,
                                       dev_redo=bool(tried), **picker)
        except (recovery.RecoveryUnreadable, recovery.Exhausted) as error:
            return recovery_stop(str(error))
    elif not continuing:
        resume_note, ok = setup_worktree(tick, wt, branch, issue)
        if not ok:
            return 1
    base = git(wt, "rev-parse", "origin/main")
    evidence = base_note.evidence(wt, fetch)
    attempts = load_attempts(tick, issue)
    if worker_done:
        evidence = budget.get("base_note")
        base = budget.get("base_sha") or (evidence.get("sha") if isinstance(evidence, dict) else None)
        try:
            if (not isinstance(evidence, dict) or evidence.get("sha") != base
                    or evidence.get("fetch") not in ("tick", "fetched", "failed")
                    or not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40,64}", base)
                    or git(wt, "rev-parse", "--verify", f"{base}^{{commit}}") != base
                    or not isinstance(budget.get("body"), str)):
                raise ValueError("Saved worker completion is invalid.")
            complete_pr_body(check_section.canonicalize(budget["body"]), issue)
        except ValueError as error:
            return recovery_stop(str(error))
    elif verification and budget.get("base_sha"):
        base = budget["base_sha"]
    if pending and (worker_done or not tried):
        dev_vendor = pending[1]
    else:
        dev_vendor = tick.pick_vendor("dev", "contrib", tick.all_vendors(), issue=issue, env=env,
                                      **({"ineligible": tried} if tried else {}))

    def ask(reason, title, detail, *, budget=None, local=False, before_labels=None):
        return recovery.request(
            env, issue, issue, reason, "dev", dev_vendor, detail,
            issue_binding(wt, issue, branch, payload), binding,
            lambda text=detail, **kw: stop(tick, issue, reason, title, text, before_labels=before_labels, **kw),
            budget=budget or {}, local=local, **picker)

    def note_attempt(vendor, model, start):
        """Record the range of an attempt that committed, also when it was cut short."""
        end = git(wt, "rev-parse", "HEAD")
        if end == start:   # an attempt that wrote nothing is not an author
            return end
        # The first range also covers commits retained from before any was recorded.
        first = (git(wt, "merge-base", "HEAD", "origin/main") or start) if not attempts else start
        attempts.append([vendor, model, first, end])
        save_opening(attempts_path(tick, issue), attempts)
        return end

    def after_interruption(out, redo):
        """Step 2 and 3: discard the uncommitted part, then redo with another vendor, once."""
        nonlocal dev_vendor
        interrupted = dev_vendor
        discard_run(tick, issue, wt, interruptions, "interrupted", interrupted,
                    out.get("model") or "unknown", out.get("log", ""), final=redo)
        if redo:
            raise Handoff(f"Two vendors were interrupted without a result line.\n{interruptions.describe()}")
        tried = interruptions.vendors()
        if not tick.has_alternate("dev", tick.all_vendors(), tried, env=env):
            raise Handoff(f"{interrupted} was interrupted and no other vendor is eligible for a redo.\n"
                          f"{interruptions.describe()}")
        recovery.checkpoint_dev_worker(env, issue, binding, redo=True)
        dev_vendor = tick.pick_vendor("dev", "contrib", tick.all_vendors(), issue=issue, env=env, ineligible=tried)
        tick.log(f"#{issue}: redoing the interrupted {interrupted} run with {dev_vendor}")
        return implement()

    def implement():
        clean_check(wt)   # a first run or redo starts only on a tree verified clean in this tick
        start = git(wt, "rev-parse", "HEAD")
        Path(body).unlink(missing_ok=True)
        session.run_process(["rm", "-rf", shots])
        os.makedirs(shots)
        redo = bool(interruptions.vendors())
        note = RESUME_NOTE if redo else resume_note
        if pending and pending[0]["reason"] == "dev_task_invalid":
            note += "\nCorrect the task relation in the PR description. Retain the existing commits."
            note += f" Validation error: {pending[0]['remaining_budget'].get('validation_error', '')}"
        try:
            with recovery.dispatching(env, issue, issue, binding, role="dev"):
                fail, outcome, out = run_dev_worker(tick, issue, dev_vendor, wt, branch, body, base, plan, payload,
                                                    note, hooks, env, evidence, redo=redo, record=interruptions)
        except RestoreFailed:
            interruptions.clear()
            raise
        except Deferred:
            note_attempt(dev_vendor, "unknown", start)
            raise
        note_attempt(dev_vendor, out.get("model") or "unknown", start)
        if out["rc"] == 75:
            recovery.checkpoint_dev_worker(env, issue, binding, redo=redo, no_cli_started=out.get("no_cli_started"))
            raise Deferred(dev_vendor, out["defer"])
        if out.get("interrupted"):
            return after_interruption(out, redo)
        interruptions.clear()   # the step ended with a result line: the recovery is over
        reason = worker_failure(fail, outcome)
        if reason:
            return reason, fail
        try:
            complete_pr_body(check_section.canonicalize(Path(body).read_text()), issue)
        except ValueError as error:
            return "dev_task_invalid", str(error)
        # The worker step is complete: a later deferral continues with verification, not the worker.
        recovery.checkpoint_dev_worker(
            env, issue, binding, completion={"body": Path(body).read_text(), "base_sha": base,
                                             "base_note": evidence}, vendor=dev_vendor)
        return "", ""

    pr_helpers.gh("issue", "edit", issue, "-R", repo, "--add-label", "agent-wip")
    tick.notify(f"#{issue} started ({dev_vendor})", url)
    if not verification and not worker_done:
        while True:
            try:
                reason, fail = implement()
            except Handoff as handoff:
                return end_interrupted(tick, issue, interruptions, f"#{issue}: {dev_vendor} stopped",
                                       f"{handoff} {url}")
            if not reason:
                break
            title = f"#{issue}: {dev_vendor} stopped"
            if reason in ("dev_blocked", "dev_too_large") or pending:
                return stop(tick, issue, reason, title, f"{fail} {url}")
            budget = {"validation_error": fail} if reason == "dev_task_invalid" else {}
            pending = ask(reason, title, f"{fail} {url}", budget=budget)
            if not pending:
                return 80
            _, dev_vendor = pending
    else:
        Path(body).write_text(budget["body"])
        evidence = budget.get("base_note")   # the finished worker's, never this tick's fetch

    verifier = fix.Runner(env, hooks)
    verifier.compare_base = True   # pre-review verify against main (ADR 0041)
    start = git(wt, "rev-parse", "HEAD")
    try:
        if verification:
            rc, failure, rounds = verifier.verify_retry(
                str(wt), base, dev_vendor, "issue", issue, binding=binding,
                repairs=budget["verify_repairs"], repairs_before=budget["repairs_used"])
        else:
            with recovery.dispatching(env, issue, issue, binding, role="dev"):
                rc, failure, rounds = verifier.verify(str(wt), base, dev_vendor, "issue", issue)
    except Deferred:
        note_attempt(dev_vendor, "unknown", start)
        raise
    end = note_attempt(dev_vendor, "unknown", start)
    if rc != 0:
        retry = None
        reason = "dev_verify_failed"
        title = f"#{issue}: local CI verification failed"
        max_repairs = int(env.config.scheduling.max_verify_fixes or 2)
        def explain(used, note=""):
            # The base-issue sentence stays whole: the failure text yields the room it needs.
            suffix = f"\n\n{note}" if note else ""
            shown = f"{failure[:max(0, REPLY_CAP - len(suffix))]}{suffix}"
            posted = pr_helpers.gh(
                "issue", "comment", issue, "-R", repo, "--body",
                f"<!-- baton-note by={dev_vendor} -->\nLocal CI verification failed before push after {used} of "
                f"{max_repairs} fix rounds. Nothing was pushed.\n\n{shown}")
            if posted.returncode != 0:
                tick.log(f"#{issue}: could not post the verification failure note{pr_helpers.why(posted)}")

        def stop_for_broken_main():
            note = after_merge.base_issue_note()   # no PR yet, so nothing is filed
            noted = f"{failure}\n\n{note}"
            return stop(tick, issue, "main_broken", f"#{issue}: main fails the same checks", noted,
                        snapshot=f"Decision point: main_broken. Repository {repo}, issue #{issue}.\n{noted}",
                        observed_actions=(advisor.HANDOFF,), before_labels=lambda: explain(rounds, note))

        if verifier.verify_outcome["disposition"] == "main_broken":   # no retry or repair grant can fix main
            return stop_for_broken_main()
        if not verification:
            remaining = max(0, max_repairs - rounds)
            retry = ask(reason, title, recovery.verify_status(repairs_used=rounds, max_repairs=max_repairs,
                                                              failure=failure),
                        budget={"verify_repairs": remaining, "repairs_used": rounds, "base_sha": base,
                                "body": Path(body).read_text(), "base_note": evidence}, local=True,
                        before_labels=lambda: explain(rounds))   # the comment goes up before the label
            if not retry:
                return 80
            trusted = True
            try:
                rc, failure, rounds = verifier.verify_retry(
                    str(wt), base, dev_vendor, "issue", issue, binding=binding,
                    repairs=remaining, repairs_before=rounds)
            except RestoreFailed:
                trusted = False
                raise
            finally:
                if trusted:
                    note_attempt(dev_vendor, "unknown", end)
        if rc:
            if verifier.verify_outcome["disposition"] == "main_broken":
                return stop_for_broken_main()
            return stop(tick, issue, reason, title, url, before_labels=lambda: explain(rounds))
    if verifier.confirmed.outcomes:   # ADR 0041: failures confirmed on main, whether or not a repair followed
        values = advisor.redaction_values(env)
        Path(body).write_text(md.add_items("Follow-ups", Path(body).read_text(), baseline.follow_ups(
            verifier.confirmed, url, redact=lambda text: advisor.redact(text, values))))   # replay-safe
    lines = Path(body).read_text().split("\n")
    try:
        text = complete_pr_body(check_section.canonicalize(Path(body).read_text()), issue)
    except ValueError:
        return stop(tick, issue, "dev_task_invalid", f"#{issue}: invalid PR task relation",
                    f"Review the completion field in {body}. {url}")
    if rounds:
        for attempt in attempts:
            if attempt[0] == dev_vendor:
                attempt[1] = "unknown"
    feedback = owner_feedback_digest(env.owner, payload["comments"])
    model = attempts[-1][1] if attempts else "unknown"
    return push_with_retry(
        tick, env, issue, wt, branch, vendor=dev_vendor, title=lines[0], body_text=text,
        base=base, attempts=attempts, model=model, gate_result=verifier.gate_result or "",
        feedback=feedback, evidence=evidence)
