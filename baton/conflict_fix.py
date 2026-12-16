"""The conflict fix (ADR 0008, #364): a DIRTY implementation PR gets its base branch merged in, never
rebased, with a fixer resolving what git can't. The merge commit is pushed on condition of the
validated head and goes back to review; everything else hands the PR to the owner."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from os import fsdecode, fsencode
from pathlib import Path

from . import agents, fix, handoff, notify, pick, pr as pr_helpers, session, statefile, vendors
from .common import Deferred, Exhausted, MAINTENANCE_PREFIX, RestoreFailed, git, push, restore_run

SIDE_CHARS = 12000   # per side of the conflict in the fixer's prompt
PUBLISH_FAILED = object()   # the publish was handed off; finish the merge checkpoint
DECLINED = object()   # handoff mode (#875): the upkeep pushed nothing, and told the owner or had nothing to do


class LocalRead(ValueError):
    """A read of the local repository failed, as opposed to a read from GitHub."""


@dataclass(frozen=True)
class ReviewAgain:
    """A pushed merge commit that must be reviewed before it can merge."""
    pre_head: str
    merge_head: str
    fixer: str   # "" when git merged on its own


def listed(wt, *args):
    """The NUL-separated names `git ARGS` prints; None when git fails."""
    done = session.run_process(["git", "-C", str(wt), *args], capture_output=True)
    return None if done.returncode else sorted({fsdecode(name) for name in done.stdout.split(b"\0") if name})


def display_path(name):
    return fsencode(name).decode("utf-8", "backslashreplace").replace("\n", "\\n").replace("\r", "\\r")


def parents(wt, commit):
    if not commit:
        return []
    return (git(wt, "rev-list", "--parents", "-n1", commit) or "").split()[1:]


def shown(wt, *args):
    """What `git ARGS` prints, for a prompt: bytes that aren't UTF-8 are replaced; "" when it fails."""
    done = session.run_process(["git", "-C", str(wt), *args], capture_output=True, text=True, errors="replace")
    return done.stdout.rstrip("\n") if done.returncode == 0 else ""


def side(wt, start, end, files):
    """What one side did to the conflicting FILES: its commits and their diff."""
    log = shown(wt, "log", "--format=- %h %s%n%b", f"{start}..{end}", "--", *files)
    diff = shown(wt, "diff", start, end, "--", *files)
    text = f"Commits:\n{log.strip()}\n\nDiff:\n{diff}"
    if len(text) <= SIDE_CHARS:
        return text
    return text[:SIDE_CHARS] + f"\n[cut; read the rest with `git diff {start} {end}`]"


def run(merger, wt):
    """One conflict fix for MERGER's DIRTY PR in worktree WT. ReviewAgain when a merge commit was
    pushed, PUBLISH_FAILED when the publish was handed off, and None for other handoffs."""
    return ConflictFix(merger, wt).run()


def publish_state(state, pr):
    return Path(state, f"conflict-publish-{pr}")


def merge_state(state, pr):
    return Path(state, f"conflict-merge-{pr}")


def note_state(state, pr):
    return Path(state, f"conflict-upkeep-note-{pr}")


def run_handed_off(merger, wt):
    """The conflict fix for a PR handed to the owner (ADR 0048), at MERGER.merge_head. ReviewAgain when a merge
    commit is at the remote (its publish record stays for the caller), DECLINED when nothing was pushed and the
    owner was told or there was nothing to do; Deferred when the run is not finished and must be repeated."""
    head, publish = merger.merge_head, publish_state(merger.state, merger.pr)
    if (done := finish_upkeep_note(merger.env, merger.pr, head)) is not None:
        return done
    if publish.exists():
        resumed = resume_publish(merger, wt, head, handed_off=True)
        if isinstance(resumed, ReviewAgain):
            return resumed
        # PUBLISH_FAILED, or a record of another head whose merge can no longer land.
        publish.unlink(missing_ok=True)
        if resumed is PUBLISH_FAILED:
            return DECLINED
    result = ConflictFix(merger, wt, handed_off=True).run()
    if result is PUBLISH_FAILED:
        publish.unlink(missing_ok=True)
    return result if isinstance(result, ReviewAgain) else DECLINED


def finish_upkeep_note(env, pr, current_head):
    """Continue the saved upkeep note of PR, which needs no worktree: None when none is saved, DECLINED once
    it is dropped (the PR head moved) or confirmed posted; Deferred while it cannot be confirmed."""
    state = str(env.dirs.state)
    path, publish = note_state(state, pr), publish_state(state, pr)
    try:
        saved = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if saved["head"] == current_head and not handoff.post_body(env, pr, saved["body"], anywhere=True):
        raise Deferred("conflict-upkeep", "the upkeep note could not be posted or confirmed")
    publish.unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    return DECLINED


def resume_publish(merger, wt, approved, handed_off=False):
    """Resolve a saved publish before the merge step checks for the old approved head."""
    attempt = ConflictFix(merger, wt, handed_off)
    try:
        saved = json.loads(publish_state(merger.state, attempt.pr).read_text())
    except FileNotFoundError:
        return None
    if saved["head"] != approved or saved["wt"] != attempt.wt:
        return None
    attempt.head, attempt.base_head = approved, saved["base_head"]
    attempt.attempted = True   # the one-attempt marker was written before the push
    merger.merge_head = approved
    attempt.branch, attempt.fixer = saved["branch"], saved["fixer"]
    merge_head = saved["merge"]
    remote = attempt.remote_head()
    local = git(wt, "rev-parse", "HEAD")
    if remote != merge_head:
        # A restart can find owner work. Only roll back the clean merge that we recorded.
        if (local == merge_head
                and git(wt, "symbolic-ref", "--short", "-q", "HEAD") == attempt.branch
                and git(wt, "status", "--porcelain") == ""):
            if check := attempt.restore():
                attempt.restore_failed(check)
                return PUBLISH_FAILED
        return attempt.push_failed("the saved merge is not at the remote head")
    # An inconclusive push can have rolled back the local merge before we confirmed it landed.
    if local == approved and git(wt, "symbolic-ref", "--short", "-q", "HEAD") == attempt.branch:
        if git(wt, "reset", "-q", "--keep", merge_head) is None:
            raise Deferred("conflict-push", "the worktree could not be moved to the published merge")
    return attempt.landed(merge_head, saved["model"])


class ConflictFix:
    def __init__(self, merger, wt, handed_off=False):
        self.handed_off, self.attempted = handed_off, False   # attempted: the one-attempt marker is written
        self.merger, self.wt, self.env = merger, str(wt), merger.env
        self.pr, self.url = str(merger.pr), merger.url
        self.head = merger.merge_head   # the validated head: the approved one GitHub just reported
        self.base = self.base_head = self.branch = self.fixer = ""
        self.untrusted = False   # a restore_failed handoff: no further git command, keep the merge marker

    # --- the ways out ---
    def fail(self, why):
        notify.log(f"PR #{self.pr}: conflict fix: {why}")
        if self.handed_off:   # after an attempt the note keeps the head, so the next base head gets a new one
            return self.upkeep(why, self.head if self.attempted else "")
        self.merger.handoff("merge_failed", f"PR #{self.pr} merge failed", f"{self.url} Conflict fix: {why}",
                            **self.merger.observation("merge_failed", failure=f"conflict fix: {why}"))

    def upkeep(self, why, marker_head):
        """Handoff mode: no second handoff; save, post and confirm the one note saying why nothing was pushed."""
        body = (f"{handoff.marker_line('owner_review_paths', marker_head)}\n"
                f"Conflict upkeep: nothing was pushed to this PR. {handoff._sanitize(self.env, why)}\n\n"
                f"Handed-off head `{self.head}`, base head `{self.base_head or 'not read'}`. The PR still waits for you.")
        statefile.replace(note_state(self.merger.state, self.pr), json.dumps(dict(head=self.head, body=body)))
        finish_upkeep_note(self.env, self.pr, self.head)

    def wait(self, why):
        """A temporary read failed: handoff mode repeats the step on a later run, the merge step hands off."""
        if self.handed_off:
            raise Deferred("conflict-read", why)
        return self.fail(why)

    def owner(self, what):
        if self.handed_off:
            return self.upkeep(what, "")
        # Reserved for the owner: never an advisor decision point (#131, #125).
        self.merger.handoff("owner_review_paths", f"PR #{self.pr} conflicts with its base",
                            f"Conflict fix not pushed: {what}. Ready for you. {self.url}")

    def record_outcome(self, outcome):
        agent = ("--agent", self.fixer) if self.fixer else ()
        self.merger.hooks.task("conflict_fix", f"pr:{self.pr}:{self.head}:{self.base_head}", *agent,
                               "--head-sha", self.head, "--verdict", outcome)

    def mark(self):
        """Written once the fix has run and before any push: one fix per (PR head, base head)."""
        self.attempted = True
        self.marker.touch()

    @property
    def marker(self):
        return Path(self.merger.state, f"conflict-fix-{self.pr}-{self.head}-{self.base_head}")

    @property
    def merge_state(self):
        return merge_state(self.merger.state, self.pr)

    @property
    def merge_subject(self):
        return f"Merge origin/{self.base} into {self.branch} (Baton conflict fix)"

    def owns_merge(self, merging):
        message = git(self.wt, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_MSG")
        if not message:
            return False
        try:
            saved = json.loads(self.merge_state.read_text())
            subject = Path(message).read_bytes().partition(b"\n")[0]
        except (OSError, ValueError):
            return False
        return (saved == dict(wt=self.wt, head=self.head, base_head=merging)
                and subject == fsencode(self.merge_subject))

    def restore(self):
        """Put the PR branch back at the approved head. "" on success, else the failed check."""
        return restore_run(self.wt, f"refs/heads/{self.branch}", self.head)

    def restore_failed(self, check, detail=""):
        """Hand off a worktree that could not be restored; never a merge_failed advisor offer."""
        self.untrusted = True
        notify.log(f"PR #{self.pr}: conflict fix: worktree restore failed: {check}")
        self.merger.handoff("run_restore_failed", f"PR #{self.pr} worktree restore failed",
                            f"{self.url} Conflict fix: worktree restore failed: {check}{detail}. Worktree left as it is.")

    def abandon(self, why, outcome="failed"):
        """The fix ran and nothing may be pushed."""
        self.mark()
        self.record_outcome(outcome)
        if check := self.restore():
            return self.restore_failed(check)
        self.fail(why)

    # --- the run ---
    def run(self):
        merger, wt = self.merger, self.wt
        if not self.handed_off and not 0 < merger.review_round <= merger.round_limit:
            return self.fail("the passing review round is past the round limit")
        data = pr_helpers.view(self.pr, "baseRefName,headRefName") or {}
        self.base, self.branch = data.get("baseRefName") or "", data.get("headRefName") or ""
        if not (self.base and self.branch):
            return self.wait("the PR's branches could not be read")
        if (not self.head or git(wt, "rev-parse", "HEAD") != self.head
                or git(wt, "symbolic-ref", "--short", "-q", "HEAD") != self.branch):
            return self.fail("the worktree is not on the PR branch at the approved head")
        if merging := git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
            if not self.owns_merge(merging):
                return self.fail("a merge is already in progress in the worktree")
            if git(wt, "merge", "--abort") is None:
                return self.fail("the interrupted runner merge could not be aborted")
        if git(wt, "status", "--porcelain") != "":
            return self.fail("the worktree has uncommitted changes")
        if git(wt, "fetch", "-q", "origin", f"+refs/heads/{self.base}:refs/remotes/origin/{self.base}") is None:
            return self.wait(f"fetching {self.base} failed")
        self.base_head = git(wt, "rev-parse", f"refs/remotes/origin/{self.base}") or ""
        if not self.base_head:
            return self.wait(f"the head of {self.base} could not be read")
        if self.marker.exists():
            if self.handed_off:
                return None
            return self.fail("this PR head and base head were already conflict-fixed once")
        statefile.replace(self.merge_state, json.dumps(dict(wt=wt, head=self.head, base_head=self.base_head)))
        trusted = True
        try:
            return self.merge_base()
        except RestoreFailed:
            trusted = False
            raise
        finally:
            if trusted and not self.untrusted and not git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
                self.merge_state.unlink(missing_ok=True)

    def merge_base(self):
        merger, wt = self.merger, self.wt
        merged = session.run_process(["git", "-C", wt, "merge", "--no-ff", "--no-edit",
                                      "-m", self.merge_subject, self.base_head], capture_output=True)
        if merged.returncode:
            return self.resolve()
        merge_head = git(wt, "rev-parse", "HEAD")
        if parents(wt, merge_head) != [self.head, self.base_head]:
            if check := self.restore():
                return self.restore_failed(check)
            return self.fail("git made no merge commit")
        runner = fix.Runner(self.env, merger.hooks, self.pr, str(merger.review_round))
        if self.verify(runner, repairs=0) is None:
            return
        if git(wt, "rev-parse", "HEAD") != merge_head:
            return self.abandon("verification changed the clean merge commit")
        return self.publish()

    def resolve(self):
        """The fixer's turn: git stopped on conflicts."""
        merger, wt = self.merger, self.wt
        files = listed(wt, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=U")
        if not files:
            if check := self.restore():
                return self.restore_failed(check)
            return self.fail("git merge failed without a conflict")
        if what := self.owner_paths(files):
            return self.owner_hit(what)
        try:
            prompt_inputs = self.prompt_inputs(files)
        except ValueError as error:
            if check := self.restore():
                return self.restore_failed(check)
            if self.handed_off and not isinstance(error, LocalRead):
                raise Deferred("conflict-read", str(error)) from error
            return self.fail(str(error))
        runner = fix.Runner(self.env, merger.hooks, self.pr, str(merger.review_round))
        try:
            fixer = pick.choose(runner.env, "fixer", "agent", "contrib", pick.all_vendors(self.env),
                                pr=self.pr, exclude=merger.fix_exclude, issue=merger.issue)
            notify.log(f"PR #{self.pr}: conflict with {self.base} in {', '.join(map(display_path, files))}; fix by {fixer}")
            prompt = runner.render("conflict-fix-prompt.md", agents.ADAPTERS.get(fixer), VENDOR=fixer, **prompt_inputs)
            out = runner.agent(fixer, "fix", prompt, f"pr-{self.pr}-conflict-fix", wt, verify_base=self.base_head)
        except (Deferred, Exhausted) as deferred:
            if check := self.restore():
                return self.restore_failed(check)
            if isinstance(deferred, Deferred) and (deferred.vendor == "handoff-retry"
                                                   or deferred.reason.startswith(MAINTENANCE_PREFIX)):
                raise
            if self.handed_off:
                raise (deferred if isinstance(deferred, Deferred) else Deferred("pool", deferred.reason)) from None
            return self.fail(f"no fixer can run now: {deferred.reason}")
        self.fixer = fixer
        if not out["outcome"].startswith("RESULT: fixed"):
            return self.abandon(f"{fixer} did not resolve it: {out['outcome'] or 'no result'}")
        fix.sync_executable_bits(self.wt)
        if not self.finished():
            return self.abandon(f"{fixer} did not leave a committed merge of {self.base} on a clean tree")
        if what := self.resolution_owner_paths():
            return self.owner_hit(what)
        rounds = self.verify(runner)
        if rounds is None:
            return
        if not self.finished():
            return self.abandon("verification did not leave a committed merge on a clean tree")
        model = (out["model"] or "unknown") if rounds == 0 else "unknown"
        return self.publish(model)

    def verify(self, runner, *, repairs=None):
        try:
            rc, failure, rounds = runner.verify(self.wt, self.base_head, self.fixer, "pr", self.pr, repairs=repairs)
        except Deferred as deferred:
            if deferred.vendor == "handoff-retry" or deferred.reason.startswith(MAINTENANCE_PREFIX):
                if check := self.restore():
                    return self.restore_failed(check)
                raise
            return self.abandon(f"verification could not be repaired now: {deferred.reason}")
        if rc != 0:
            if self.handed_off:   # the one note carries the failure text: no baton-verify-failed comment
                return self.abandon(f"local CI verification failed:\n\n{failure}")
            runner.verify_failed(self.pr, failure, rounds)
            return self.abandon("local CI verification failed")
        return rounds

    def finished(self):
        """True once HEAD is one merge commit of the old PR head and the base head on a clean tree.
        Commits on top of the merge (the fixer's or a verification repair's) are folded into it, so the
        pushed commit's first parent is the old head and its remerge diff holds the whole resolution."""
        wt = self.wt
        if (git(wt, "symbolic-ref", "--short", "-q", "HEAD") != self.branch
                or git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD") or git(wt, "status", "--porcelain") != ""):
            return False
        commits = (git(wt, "rev-list", "--reverse", "--first-parent", f"{self.head}..HEAD") or "").splitlines()
        if not commits or parents(wt, commits[0]) != [self.head, self.base_head]:
            return False
        if len(commits) == 1:
            return True
        folded = git(wt, "commit-tree", "HEAD^{tree}", "-p", self.head, "-p", self.base_head,
                     "-m", self.merge_subject)
        return bool(folded) and git(wt, "reset", "-q", "--hard", folded) is not None

    def owner_paths(self, files):
        """Describe any paths reserved for the owner."""
        globs = self.env.repo.owner_review_paths
        hits = [display_path(p) for p in files if any(fnmatchcase(p, g) for g in globs)]
        return "the conflict touches owner-review paths: " + ", ".join(hits) if hits else ""

    def resolution_owner_paths(self):
        if not self.env.repo.owner_review_paths:
            return ""
        changed = listed(self.wt, "show", "--remerge-diff", "--no-renames", "--name-only", "-z", "--format=", "HEAD")
        if changed is None:
            return "the resolution's files could not be read"
        return self.owner_paths(changed)

    def owner_hit(self, what):
        self.mark()
        self.record_outcome("owner_path")
        if check := self.restore():
            return self.restore_failed(check)
        self.owner(what)

    def publish(self, model=""):
        """Check, record and push the merge commit at HEAD."""
        merger, wt = self.merger, self.wt
        if what := self.resolution_owner_paths():
            return self.owner_hit(what)
        merge_head = git(wt, "rev-parse", "HEAD")
        if parents(wt, merge_head) != [self.head, self.base_head]:
            return self.abandon("the merge commit's first parent is not the validated head")
        self.mark()
        pending = publish_state(merger.state, self.pr)
        statefile.replace(pending, json.dumps(dict(wt=wt, head=self.head, base_head=self.base_head,
                                                   branch=self.branch, merge=merge_head, fixer=self.fixer, model=model)))
        pushed = push(wt, f"{merge_head}:refs/heads/{self.branch}", lease=self.head)
        if not pushed:
            try:
                remote = self.remote_head()
            except Deferred:
                if check := self.restore():
                    self.restore_failed(check, f"; the push outcome is unknown, the saved merge commit is {merge_head}")
                    return None   # the saved publish stays: whether it landed is unknown
                raise
            if remote != merge_head:
                if check := self.restore():
                    self.restore_failed(check)
                    return PUBLISH_FAILED
                return self.push_failed(pushed.detail)
        return self.landed(merge_head, model)

    def push_failed(self, detail):
        self.record_outcome("push_failed")
        self.fail(f"push failed: {detail}")
        return PUBLISH_FAILED

    def remote_head(self):
        ref = git(self.wt, "ls-remote", "--refs", "origin", f"refs/heads/{self.branch}")
        if ref is None:
            raise Deferred("conflict-push", "the remote head could not be confirmed")
        return ref.partition("\t")[0]

    def landed(self, merge_head, model):
        if self.fixer:
            try:
                vendors.record_resolution(self.merger.state, self.pr, self.fixer, self.wt, merge_head, model)
            except OSError as error:
                raise Deferred("conflict-push", f"recording the resolution's authorship failed: {error}") from error
        self.record_outcome("resolved" if self.fixer else "clean")
        return ReviewAgain(self.head, merge_head, self.fixer)

    def prompt_inputs(self, files):
        merger = self.merger
        body = pr_helpers.body(self.pr)
        if body is None:
            raise ValueError("the PR description could not be read")
        issue = "(this PR has no issue)"
        if merger.issue:
            done = pr_helpers.gh("issue", "view", str(merger.issue), "-R", merger.repo, "--json", "title,body")
            try:
                data = json.loads(done.stdout) if done.returncode == 0 else None
            except ValueError:
                data = None
            if not isinstance(data, dict):
                raise ValueError("the issue could not be read")
            issue = f"{data.get('title') or ''}\n\n{data.get('body') or ''}"
        fork = git(self.wt, "merge-base", self.head, self.base_head)
        if not fork:
            raise LocalRead("the merge base could not be read")
        conflicting = "\n".join(f"- {display_path(name)}" for name in files)
        # Untrusted text last, so a placeholder inside it is never filled.
        return dict(PR=self.pr, GH_REPO=merger.repo, ISSUE=str(merger.issue or "none"), WORKTREE=self.wt,
                    BASE=self.base_head, PRE_HEAD=self.head, BASE_HEAD=self.base_head,
                    CONFLICT_FILES=conflicting,
                    ISSUE_TEXT=issue, PR_DESCRIPTION=body,
                    PR_SIDE=side(self.wt, fork, self.head, files),
                    BASE_SIDE=side(self.wt, fork, self.base_head, files))
