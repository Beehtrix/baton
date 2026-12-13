"""The conflict fix of a DIRTY implementation PR (#364, ADR 0008): the review step into
Merger.merge_or_handoff, against a real git worktree and origin, the fake `gh` of conftest and a stub
for the agent runs."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from baton import agents, session, checkpoint, conflict_fix, dispatch, fix, handoff, merge, review, tick, vendors
from baton.common import Deferred, Exhausted, MAINTENANCE_PREFIX, PushResult
from conftest import fake_agent_run, sh
from test_merge import CLEAN, first_comment_line, PR as MERGE_PR, run  # noqa: F401 (fixture)
from test_review import DEFERRED, PR as LOOP_PR, REAL_MERGE, loop  # noqa: F401 (fixture)

BRANCH = "cursor/issue-297"
REAL_DISPATCH = dispatch.dispatch
# A name with the byte 0xff: valid on Linux, refused by macOS APFS (EILSEQ). Linux CI covers it.
NON_UTF8_FS = pytest.mark.skipif(sys.platform == "darwin",
                                 reason="macOS APFS refuses non-UTF-8 file names; covered on Linux")


def advance_main(repo, name="c.txt", text="c\n"):
    """A commit on origin's main after the PR branched."""
    (repo / name).write_text(text)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", f"main: {name}")
    sh(repo, "git", "push", "-q", "origin", "main")
    return sh(repo, "git", "rev-parse", "HEAD")


def remote_head(repo):
    return sh(repo, "git", "ls-remote", "origin", f"refs/heads/{BRANCH}").split()[0]


def parents(wt, commit):
    return sh(wt, "git", "rev-list", "--parents", "-n1", commit).split()[1:]


def resolver(wt, calls, *, outcome="RESULT: fixed", edits=(), hook=None, commit=True):
    """A fixer that resolves b.txt keeping both sides and (with COMMIT) commits the merge."""
    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **kwargs):
        calls.append({"vendor": vendor, "role": role, "prompt": prompt})
        if outcome == "defer":
            return DEFERRED
        if outcome.startswith("RESULT: fixed"):
            Path(cwd, "b.txt").write_text("b\nmain\n")
            for name in edits:
                Path(cwd, name).write_text("edited by the resolution\n")
            sh(cwd, "git", "add", "-A")
            if commit:
                sh(cwd, "git", "commit", "-q", "--no-edit")
        if hook:
            hook()
        return {"rc": 0, "status": "success", "outcome": outcome, "reply": outcome, "model": "m-1", "defer": ""}
    return agent


@pytest.fixture
def dirty(run, monkeypatch):
    """A passed review at its merge step, on a PR GitHub reports DIRTY."""
    s = run
    s.head = sh(s.wt, "git", "rev-parse", "HEAD")
    s.gh.set(headRefOid=s.head, baseRefName="main", mergeStateStatus="DIRTY", body=CLEAN,
             issues={"297": {"state": "OPEN", "title": "Issue title 297", "body": "Issue body 297"}})
    s.agents, s.verified, s.verify_rc, s.tasks, s.handoffs, s.compared = [], [], 0, [], [], []

    def verify(runner, wt, base, vendor, kind, number, **kwargs):
        s.verified.append((base, vendor, kind, str(number)))
        s.compared.append(runner.compare_base)
        return s.verify_rc, "typecheck failed" if s.verify_rc else "", 0
    monkeypatch.setattr(fix.Runner, "verify", verify)
    monkeypatch.setattr(merge.pick, "choose", lambda *a, **k: "claude")
    real_handoff = merge.Merger.handoff

    def handoff(self, reason, title, text, **observation):
        s.handoffs.append((reason, text, observation))
        return real_handoff(self, reason, title, text, **observation)
    monkeypatch.setattr(merge.Merger, "handoff", handoff)
    s.fixer = lambda **kwargs: monkeypatch.setattr(review.dispatch, "dispatch", resolver(s.wt, s.agents, **kwargs))
    s.fixer()
    s.pending = Path(s.env["STATE"], f"review-pending-{MERGE_PR}")
    s.marker = lambda base: Path(s.env["STATE"], f"conflict-fix-{MERGE_PR}-{s.head}-{base}")

    def finish(round=1, **saved):
        checkpoint.write(s.pending, {"pr": str(MERGE_PR), "wt": str(s.wt), "note": "n", "fixer": "agent",
                                     "reviewer": "codex", "round": round, "step": "merge", "fix_head": "",
                                     "ISSUE": "297", "merge_head": s.head, "code_verdict": "pass", **saved})
        return resume()

    def resume():
        env = {**s.env, "MAX_REVIEW_ROUNDS": "2"}
        hooks = merge.telemetry.from_env(env, issue=297, pr=MERGE_PR)
        hooks.task = lambda *args: s.tasks.append(args)
        return review.Review(env, hooks, str(MERGE_PR), str(s.wt), "297", "").finish_review(checkpoint.read(s.pending))
    s.finish = finish
    s.resume = resume
    s.events_of = lambda: [dict(zip(a[2::2], a[3::2])) for a in s.tasks if a[0] == "conflict_fix"]
    s.authors = lambda name: Path(s.env["STATE"], f"pr-{MERGE_PR}-{name}")
    return s


def reasons(s):
    return [reason for reason, *_ in s.handoffs]


def assert_handed_off_without_push(s, reason="merge_failed"):
    assert reasons(s) == [reason]
    assert remote_head(s.repo) == s.head
    assert not s.pending.exists() and not s.merged()
    assert sh(s.wt, "git", "rev-parse", "HEAD") == s.head
    assert sh(s.wt, "git", "status", "--porcelain") == ""


def test_a_clean_merge_is_pushed_and_goes_back_to_review(dirty):
    base = advance_main(dirty.repo)
    assert dirty.finish(screenshot="1", screenshot_checks="x", design_open="") == 0
    pushed = remote_head(dirty.repo)
    assert parents(dirty.wt, pushed) == [dirty.head, base]
    saved = checkpoint.read(dirty.pending)
    assert (saved["step"], saved["round"], saved["reviewer"]) == ("review", "2", "codex")
    assert (saved["conflict_head"], saved["conflict_merge"], saved["fixed_by"]) == (dirty.head, pushed, "")
    for cleared in ("merge_head", "code_verdict", "screenshot", "screenshot_checks"):
        assert not saved.get(cleared), cleared
    assert dirty.labelled("agent-review") and not dirty.labelled("ready-for-human")
    assert not dirty.handoffs and not dirty.merged() and not dirty.agents
    assert dirty.verified == [(base, "", "pr", str(MERGE_PR))]
    assert not dirty.authors("authors").exists()
    assert dirty.marker(base).exists()
    assert dirty.events_of() == [{"--head-sha": dirty.head, "--verdict": "clean"}]


def test_a_conflict_fix_verifies_without_the_base_comparison(dirty):
    advance_main(dirty.repo)
    assert dirty.finish() == 0
    assert dirty.compared == [False]


def test_a_clean_merge_that_fails_verification_leaves_the_remote_head_untouched(dirty):
    base = advance_main(dirty.repo)
    dirty.verify_rc = 1
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty)
    assert "local CI verification failed" in dirty.handoffs[0][1]
    assert dirty.verified == [(base, "", "pr", str(MERGE_PR))]
    assert dirty.marker(base).exists()
    assert not dirty.agents and not dirty.authors("authors").exists()


def test_a_non_claude_fixer_gets_neutral_shell_guidance(dirty, monkeypatch):
    monkeypatch.setattr(merge.pick, "choose", lambda *a, **k: "codex")
    advance_main(dirty.repo, "b.txt", "main\n")
    assert dirty.finish() == 0
    prompt = dirty.agents[0]["prompt"]
    assert dirty.agents[0]["vendor"] == "codex"
    assert "one command per call" in prompt
    assert "A command refused for its form" not in prompt and "baton guard:" not in prompt
    assert "{{>" not in prompt and "{{SHELL" not in prompt


def test_a_real_conflict_is_resolved_by_the_fixer_and_pushed_as_a_merge_commit(dirty):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    assert dirty.finish() == 0
    assert [(a["vendor"], a["role"]) for a in dirty.agents] == [("claude", "fix")]
    prompt = dirty.agents[0]["prompt"]
    for expected in ("b.txt", "Issue title 297", "Issue body 297", "Closes #297", "pr work", "main: b.txt",
                     "+b", "+main", "must not change behaviour", "Never rebase"):
        assert expected in prompt, expected
    assert prompt.count("A command refused for its form") == 1 and "Don't infer the runner from habit" in prompt
    assert "{{>" not in prompt and "{{SHELL" not in prompt
    ci = session.resolve(dirty.env).repo.ci_command.replace("{base}", base)
    assert f"the Taskfile or `{ci}`" in prompt
    assert dirty.verified == [(base, "claude", "pr", str(MERGE_PR))]
    pushed = remote_head(dirty.repo)
    assert parents(dirty.wt, pushed) == [dirty.head, base]
    assert checkpoint.read(dirty.pending)["fixed_by"] == "claude"
    assert dirty.authors("authors").read_text().splitlines() == ["claude"]
    assert "claude m-1" in dirty.authors("author-models").read_text().splitlines()
    # Only the remerge diff counts: the three marker lines, one side marker and the kept lines' change.
    numstat = sh(dirty.wt, "git", "show", "--remerge-diff", "--numstat", "--format=", pushed).split()
    resolution = int(numstat[0]) + int(numstat[1])
    rows = [row for row in dirty.authors("contrib").read_text().splitlines() if row.startswith("claude ")]
    assert len(rows) == 1 and vendors.contrib_of(dirty.env["STATE"], MERGE_PR, "claude") == resolution
    assert dirty.events_of() == [{"--agent": "claude", "--head-sha": dirty.head, "--verdict": "resolved"}]
    assert not dirty.handoffs


def test_conflict_fix_restore_failure_keeps_merge_state_and_hands_off_once(dirty, failed_restore, monkeypatch):
    advance_main(dirty.repo, "b.txt", "main\n")
    pr = str(MERGE_PR)
    checkpoint.write(dirty.pending, {"pr": pr, "wt": str(dirty.wt), "note": "n", "fixer": "agent",
                                     "reviewer": "codex", "round": 1, "step": "merge", "fix_head": "",
                                     "ISSUE": "297", "merge_head": dirty.head, "code_verdict": "pass"})

    def run(req, real):
        resolver(dirty.wt, dirty.agents)(req.vendor, req.role, req.prompt, "", req.cwd)
        failed_restore.armed = True
        return agents.RunResult(status="success", rc=0, outcome="RESULT: fixed", reply="",
                                usage="", log=str(req.log), model="m", cooldown_until=None, summary="", killed=False)

    monkeypatch.setattr(dispatch, "dispatch", REAL_DISPATCH)
    fake_agent_run(monkeypatch, run)
    tick.Tick(dirty.env, ("review", pr)).run()
    assert failed_restore.detected and not failed_restore.git
    assert Path(dirty.env["STATE"], f"conflict-merge-{pr}").is_file() and not dirty.pending.exists()
    comment, = [call for call in dirty.gh.calls() if call[:2] == ["pr", "comment"]]
    assert "run_restore_failed" in comment[-1] and failed_restore.check in comment[-1]
    assert len([call for call in dirty.gh.calls() if call[:2] == ["pr", "edit"] and "ready-for-human" in call]) == 1
    assert dirty.events.count(f"notify PR #{pr}: worktree restore failed") == 1
    assert len(dirty.agents) == 1 and not dirty.authors("authors").exists()
    failed_restore.detected = False
    assert remote_head(dirty.repo) == dirty.head and not dirty.merged()
    events = dirty.events.copy()
    writes = [call for call in dirty.gh.calls() if call[1:2] in (["edit"], ["comment"])]
    tick.Tick(dirty.env, ()).run()
    assert dirty.events == events and len(dirty.agents) == 1
    assert [call for call in dirty.gh.calls() if call[1:2] in (["edit"], ["comment"])] == writes


def test_what_the_base_branch_brought_in_is_not_the_fixers_contribution(dirty):
    (dirty.repo / "big.txt").write_text("x\n" * 500)
    advance_main(dirty.repo, "b.txt", "main\n")
    dirty.finish()
    rows = [row for row in dirty.authors("contrib").read_text().splitlines() if row.startswith("claude ")]
    assert int(rows[0].split()[1]) < 20


def test_a_resolution_committing_a_script_executable_but_644_on_disk_is_pushed(dirty):
    advance_main(dirty.repo, "b.txt", "main\n")
    script = Path(dirty.wt, "tool.sh")

    def executable_in_the_merge_commit():
        script.write_text("#!/bin/sh\n")
        sh(dirty.wt, "git", "add", "--chmod=+x", "tool.sh")
        sh(dirty.wt, "git", "commit", "-q", "--amend", "--no-edit")
        script.chmod(0o644)
    dirty.fixer(hook=executable_in_the_merge_commit)
    assert dirty.finish() == 0
    assert not dirty.handoffs
    pushed = remote_head(dirty.repo)
    assert sh(dirty.wt, "git", "ls-tree", pushed, "--", "tool.sh").startswith("100755 ")
    assert script.stat().st_mode & 0o111 == 0o111


def test_extra_commits_of_the_fixer_are_folded_into_one_merge_commit(dirty, monkeypatch):
    base = advance_main(dirty.repo, "b.txt", "main\n")

    def second_commit():
        Path(dirty.wt, "d.txt").write_text("d\n")
        sh(dirty.wt, "git", "add", "-A")
        sh(dirty.wt, "git", "commit", "-q", "-m", "more")
    dirty.fixer(hook=second_commit)
    dirty.finish()
    pushed = remote_head(dirty.repo)
    assert parents(dirty.wt, pushed) == [dirty.head, base]
    assert sh(dirty.wt, "git", "show", f"{pushed}:d.txt") == "d"


@pytest.mark.parametrize("glob,edits", [("b.txt", ()), ("a.txt", ("a.txt",))])
def test_a_resolution_touching_an_owner_path_is_never_pushed(dirty, glob, edits):
    advance_main(dirty.repo, "b.txt", "main\n")
    dirty.env["OWNER_REVIEW_PATHS"] = glob
    dirty.fixer(edits=edits)
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty, "owner_review_paths")
    assert dirty.handoffs[0][2] == {} and glob in dirty.handoffs[0][1]
    assert dirty.events_of()[0]["--verdict"] == "owner_path"
    assert first_comment_line(dirty) == "<!-- baton-handoff reason=owner_review_paths -->"


@pytest.mark.parametrize("name", ["protected\n", pytest.param("protected\udcff", marks=NON_UTF8_FS)])
def test_a_resolution_filename_matches_owner_globs_without_normalization(dirty, name):
    advance_main(dirty.repo, "b.txt", "main\n")
    dirty.env["OWNER_REVIEW_PATHS"] = "protected?"
    dirty.fixer(edits=(name,))
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty, "owner_review_paths")
    assert "protected" in dirty.handoffs[0][1]


def test_a_pr_already_touching_an_owner_path_is_handed_off_before_any_conflict_step(dirty):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    dirty.env["OWNER_REVIEW_PATHS"] = "b.txt"
    dirty.gh.set(files_api=[{"filename": "b.txt"}])
    dirty.finish()
    assert_handed_off_without_push(dirty, "owner_review_paths")
    assert not dirty.agents and not dirty.marker(base).exists() and not dirty.events_of()


@pytest.mark.parametrize("name,glob", [
    ("protected.txt", "protected.txt"),
    pytest.param("protected\udcff", "protected?", marks=NON_UTF8_FS),
])
def test_a_base_rename_into_an_owner_path_hands_off_before_selecting_a_fixer(dirty, monkeypatch, name, glob):
    sh(dirty.wt, "git", "rm", "a.txt")
    sh(dirty.wt, "git", "commit", "-qm", "remove a")
    sh(dirty.wt, "git", "push", "-q", "origin", BRANCH)
    dirty.head = remote_head(dirty.repo)
    dirty.gh.set(headRefOid=dirty.head, files_api=[{"filename": "a.txt"}, {"filename": "b.txt"}])
    sh(dirty.repo, "git", "mv", "a.txt", name)
    advance_main(dirty.repo)
    dirty.env["OWNER_REVIEW_PATHS"] = glob

    def unexpected_fixer(*args, **kwargs):
        pytest.fail("selected a fixer for an owner path")

    monkeypatch.setattr(merge.pick, "choose", unexpected_fixer)
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty, "owner_review_paths")
    assert "protected" in dirty.handoffs[0][1]


@pytest.mark.parametrize("failure", ["fixer", "unfinished", "verification"])
def test_a_failed_conflict_fix_hands_off_and_marks_the_pair(dirty, failure):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    if failure == "fixer":
        dirty.fixer(outcome="RESULT: failed cannot keep both")
    elif failure == "unfinished":   # claims success, leaves the merge in progress
        dirty.fixer(commit=False)
    else:
        dirty.verify_rc = 1
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty)
    assert dirty.marker(base).exists()
    assert dirty.events_of()[0]["--verdict"] == "failed"
    assert not dirty.authors("authors").exists()


def test_a_moved_remote_branch_rejects_the_push_and_the_pair_is_not_fixed_twice(dirty, tmp_path):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    other = tmp_path / "other"
    prior = {"authors": "codex\n", "author-models": "codex gpt-test\n", "contrib": "codex 7\n"}
    for name, value in prior.items():
        dirty.authors(name).write_text(value)

    def someone_pushes():
        sh(tmp_path, "git", "clone", "-q", "-b", BRANCH, str(tmp_path / "origin.git"), str(other))
        Path(other, "theirs.txt").write_text("t\n")
        sh(other, "git", "add", "-A")
        sh(other, "git", "-c", "user.name=o", "-c", "user.email=o@example.invalid", "commit", "-q", "-m", "theirs")
        sh(other, "git", "push", "-q", "origin", BRANCH)
    dirty.fixer(hook=someone_pushes)
    dirty.finish()
    assert reasons(dirty) == ["merge_failed"] and "push" in dirty.handoffs[0][1]
    assert remote_head(dirty.repo) == sh(other, "git", "rev-parse", "HEAD")
    assert dirty.events_of()[0]["--verdict"] == "push_failed" and dirty.marker(base).exists()
    assert sh(dirty.wt, "git", "rev-parse", "HEAD") == dirty.head
    assert {name: dirty.authors(name).read_text() for name in prior} == prior

    dirty.handoffs.clear()
    dirty.finish()
    assert reasons(dirty) == ["merge_failed"] and "already" in dirty.handoffs[0][1]
    assert len(dirty.agents) == 1


def test_a_landed_resolution_resumes_attribution_once_after_an_interruption(dirty, monkeypatch):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    record = vendors.record_resolution

    def interrupted(*args, **kwargs):
        record(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(vendors, "record_resolution", interrupted)
    with pytest.raises(KeyboardInterrupt):
        dirty.finish()
    pushed = remote_head(dirty.repo)
    assert parents(dirty.wt, pushed) == [dirty.head, base]
    assert checkpoint.read(dirty.pending)["step"] == "merge"
    prior = {name: dirty.authors(name).read_text() for name in ("authors", "author-models", "contrib")}

    monkeypatch.setattr(vendors, "record_resolution", record)
    dirty.gh.set(headRefOid=pushed)
    assert dirty.resume() == 0
    saved = checkpoint.read(dirty.pending)
    assert (saved["round"], saved["conflict_merge"], saved["fixed_by"]) == ("2", pushed, "claude")
    assert {name: dirty.authors(name).read_text() for name in prior} == prior
    assert len(dirty.agents) == 1


def test_an_interrupted_publish_that_never_landed_restores_the_approved_head(dirty, monkeypatch):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    publish_record = Path(dirty.env["STATE"], f"conflict-publish-{MERGE_PR}")

    def interrupted(*args, **kwargs):
        assert publish_record.exists()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(conflict_fix, "push", interrupted)
        with pytest.raises(KeyboardInterrupt):
            dirty.finish()
    local = sh(dirty.wt, "git", "rev-parse", "HEAD")
    assert parents(dirty.wt, local) == [dirty.head, base]
    assert remote_head(dirty.repo) == dirty.head

    assert dirty.resume() == 0
    assert_handed_off_without_push(dirty)
    assert dirty.events_of() == [{"--agent": "claude", "--head-sha": dirty.head, "--verdict": "push_failed"}]
    assert len(dirty.agents) == 1 and len(dirty.verified) == 1
    assert not publish_record.exists()


@pytest.mark.parametrize("landed", [False, True])
def test_a_push_with_an_unavailable_remote_head_restores_then_reconciles(dirty, monkeypatch, landed):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    real_push, real_git = conflict_fix.push, conflict_fix.git

    def failed_push(*args, **kwargs):
        if landed:
            assert real_push(*args, **kwargs)
        return PushResult(False, detail="connection lost")

    def unavailable(wt, *args):
        return None if args[0] == "ls-remote" else real_git(wt, *args)

    with monkeypatch.context() as patch:
        patch.setattr(conflict_fix, "push", failed_push)
        patch.setattr(conflict_fix, "git", unavailable)
        assert dirty.finish() == 75
    assert sh(dirty.wt, "git", "rev-parse", "HEAD") == dirty.head
    assert sh(dirty.wt, "git", "status", "--porcelain") == ""
    assert checkpoint.read(dirty.pending)["step"] == "merge"
    assert not dirty.events_of() and not dirty.handoffs

    pushed = remote_head(dirty.repo)
    assert dirty.resume() == 0
    assert len(dirty.agents) == 1 and len(dirty.verified) == 1
    if landed:
        assert parents(dirty.wt, pushed) == [dirty.head, base]
        assert sh(dirty.wt, "git", "rev-parse", "HEAD") == pushed
        saved = checkpoint.read(dirty.pending)
        assert (saved["step"], saved["conflict_merge"]) == ("review", pushed)
        assert not dirty.handoffs
    else:
        assert_handed_off_without_push(dirty)
    verdict = "resolved" if landed else "push_failed"
    assert dirty.events_of() == [{"--agent": "claude", "--head-sha": dirty.head, "--verdict": verdict}]


def test_a_run_finding_the_marker_does_not_merge_again(dirty):
    base = advance_main(dirty.repo)
    dirty.marker(base).touch()
    dirty.finish()
    assert_handed_off_without_push(dirty)
    assert "already" in dirty.handoffs[0][1] and not dirty.events_of()


def test_a_pass_beyond_the_round_limit_hands_off_and_a_granted_round_counts(dirty):
    advance_main(dirty.repo)
    dirty.finish(round=3)
    assert_handed_off_without_push(dirty)
    assert "round limit" in dirty.handoffs[0][1]
    dirty.handoffs.clear()
    dirty.finish(round=3, extra="1")
    assert not dirty.handoffs
    saved = checkpoint.read(dirty.pending)
    assert (saved["round"], saved["extra"]) == ("4", "1")


def test_the_conflict_fix_never_rebases_and_pushes_on_the_validated_head(dirty, monkeypatch):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    commands, real = [], subprocess.run   # every git call of the runner ends here

    def traced(args, *rest, **kwargs):
        if args[:2] == ["git", "-C"] and str(args[2]) == str(dirty.wt):
            commands.append([str(a) for a in args[3:]])
        return real(args, *rest, **kwargs)
    monkeypatch.setattr(subprocess, "run", traced)
    dirty.finish()
    assert not any("rebase" in word or "pull" == word for c in commands for word in c)
    assert any(c[0] == "merge" and base in c for c in commands)
    pushes = [c for c in commands if c[0] == "push"]
    assert len(pushes) == 1 and f"--force-with-lease=refs/heads/{BRANCH}:{dirty.head}" in pushes[0]
    assert "--force" not in pushes[0] and "-f" not in pushes[0]


def test_a_fetch_after_base_capture_does_not_change_the_merge_or_verification(dirty, monkeypatch):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    dirty.env["CI_COMMAND"] = "git diff --check {base}"
    git = conflict_fix.git

    def concurrent_fetch(wt, *args):
        result = git(wt, *args)
        if args == ("rev-parse", "refs/remotes/origin/main"):
            assert result == base
            advance_main(dirty.repo, "later.txt")
        return result

    monkeypatch.setattr(conflict_fix, "git", concurrent_fetch)
    assert dirty.finish() == 0
    pushed = remote_head(dirty.repo)
    assert parents(dirty.wt, pushed) == [dirty.head, base]
    assert sh(dirty.wt, "git", "ls-tree", pushed, "--", "later.txt") == ""
    assert dirty.verified == [(base, "claude", "pr", str(MERGE_PR))]
    assert f"git diff --check {base}" in dirty.agents[0]["prompt"]


def test_a_fixer_commit_with_the_wrong_base_parent_is_not_folded_or_pushed(dirty):
    advance_main(dirty.repo, "b.txt", "main\n")

    def replace_merge():
        later = advance_main(dirty.repo, "later.txt")
        replacement = sh(dirty.wt, "git", "commit-tree", "HEAD^{tree}", "-p", dirty.head, "-p", later,
                         "-m", "wrong base")
        sh(dirty.wt, "git", "reset", "-q", "--hard", replacement)

    dirty.fixer(hook=replace_merge)
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty)
    assert not dirty.verified


def test_a_worktree_not_at_the_approved_head_is_not_merged(dirty):
    advance_main(dirty.repo)
    merger = dirty.merger()
    merger.review_round, merger.round_limit = 1, 2
    other = sh(dirty.wt, "git", "rev-parse", "HEAD~1")
    dirty.gh.set(headRefOid=other)
    merger.merge_or_handoff(str(dirty.wt))
    assert reasons(dirty) == ["merge_failed"] and remote_head(dirty.repo) == dirty.head


def test_an_owner_merge_with_a_staged_resolution_is_left_intact(dirty):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    merge_result = subprocess.run(["git", "-C", str(dirty.wt), "merge", "--no-edit", base],
                                  capture_output=True)
    assert merge_result.returncode == 1
    filename = Path(dirty.wt, "b.txt")
    filename.write_text("owner resolution\n")
    sh(dirty.wt, "git", "add", "b.txt")
    index = sh(dirty.wt, "git", "write-tree")

    assert dirty.finish() == 0
    assert reasons(dirty) == ["merge_failed"] and not dirty.agents
    assert remote_head(dirty.repo) == dirty.head
    assert sh(dirty.wt, "git", "rev-parse", "MERGE_HEAD") == base
    assert sh(dirty.wt, "git", "write-tree") == index
    assert filename.read_text() == "owner resolution\n"


def test_an_interrupted_runner_merge_is_recovered_on_the_next_attempt(dirty, monkeypatch):
    base = advance_main(dirty.repo, "b.txt", "main\n")

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(fix.Runner, "agent", interrupted)
        with pytest.raises(KeyboardInterrupt):
            dirty.finish()
    assert sh(dirty.wt, "git", "rev-parse", "MERGE_HEAD") == base
    assert dirty.finish() == 0
    assert parents(dirty.wt, remote_head(dirty.repo)) == [dirty.head, base]

def test_a_vendor_deferral_hands_off_without_a_marker(dirty):
    base = advance_main(dirty.repo, "b.txt", "main\n")
    dirty.fixer(outcome="defer")
    assert dirty.finish() == 0
    assert_handed_off_without_push(dirty)
    assert not dirty.marker(base).exists()


@pytest.mark.parametrize("vendor,reason", [("claude", f"{MAINTENANCE_PREFIX}reboot"), ("handoff-retry", "later")])
def test_a_maintenance_or_retry_deferral_keeps_the_merge_step(dirty, monkeypatch, vendor, reason):
    base = advance_main(dirty.repo, "b.txt", "main\n")

    def deferred(*args, **kwargs):
        raise Deferred(vendor, reason)
    monkeypatch.setattr(fix.Runner, "agent", deferred)
    assert dirty.finish() == 75
    assert checkpoint.read(dirty.pending)["step"] == "merge"
    assert not dirty.handoffs and not dirty.marker(base).exists()
    assert sh(dirty.wt, "git", "rev-parse", "HEAD") == dirty.head
    assert sh(dirty.wt, "git", "status", "--porcelain") == ""


@pytest.mark.parametrize("status,results,fail_status,stderr,expected,attempted", [
    ("DIRTY", None, None, "", "dirty", False),
    ("UNKNOWN", [1], "DIRTY", "", "dirty", True),
    ("CLEAN", [1], "CLEAN", "GraphQL: the merge commit cannot be cleanly created.", "dirty", True),
    ("UNKNOWN", [1], "UNKNOWN", "boom", "merge_failed", True),
])
def test_merge_with_updates_names_a_conflict(run, monkeypatch, status, results, fail_status, stderr, expected, attempted):
    run.gh.set(mergeStateStatus=status, headRefOid="a" * 40, merge_results=results, merge_fail_status=fail_status)
    real = merge.pr_helpers.gh

    def gh(*args, **kwargs):
        done = real(*args, **kwargs)
        if args[:2] == ("pr", "merge"):
            done.stderr = stderr
        return done
    monkeypatch.setattr(merge.pr_helpers, "gh", gh)
    assert run.merger().merge_with_updates(1)["reason"] == expected
    assert run.merged() == attempted


# --- back to review: the whole loop -----------------------------------------------------------

def test_the_resolution_is_reviewed_by_another_vendor_and_then_ci_gated_and_merged(loop, monkeypatch):
    monkeypatch.setattr(merge.Merger, "merge_or_handoff", REAL_MERGE)
    greens = []
    monkeypatch.setattr(merge.Merger, "ci_green", lambda self, minutes: greens.append(minutes) or True)
    monkeypatch.setattr(merge.Merger, "after_merge", lambda self: None)
    monkeypatch.setattr(fix.Runner, "verify", lambda *a, **k: (0, "", 0))
    reviewer_agent, resolutions = review.dispatch.dispatch, []
    resolve = resolver(loop.wt, resolutions)

    def agent(vendor, role, *args, **kwargs):
        return (resolve if role == "fix" else reviewer_agent)(vendor, role, *args, **kwargs)
    monkeypatch.setattr(review.dispatch, "dispatch", agent)
    base = advance_main(loop.repo, "b.txt", "main\n")
    loop.gh.set(body=CLEAN, mergeStateStatus="DIRTY",
                issues={"297": {"state": "OPEN", "title": "T", "body": "B"}})
    loop.reviews[:] = ["pass", "pass"]
    first_tick = tick.Tick(loop.env, (), run_sh="python -m baton")
    assert first_tick.item(lambda: first_tick.review_loop(
        LOOP_PR, str(loop.wt), "note", issue="297")) == 0
    pushed = remote_head(loop.repo)
    assert parents(loop.wt, pushed)[1] == base and len(resolutions) == 1
    assert loop.checkpoint()["round"] == "2" and loop.labelled("agent-review")
    fixer = resolutions[0]["vendor"]

    loop.gh.set(headRefOid=pushed, mergeStateStatus="CLEAN")
    greens.clear()
    next_tick = tick.Tick(loop.env, (), run_sh="python -m baton")
    assert next_tick.pending_reviews() == 0
    second = loop.agents[-1]
    assert second["vendor"] != fixer and second["role"] == "review"
    assert "Round 2: this is a conflict merge" in second["prompt"]
    assert f"git show --remerge-diff {pushed}" in second["prompt"]
    assert "remerge CONFLICT" in second["prompt"] and "-<<<<<<<" in second["prompt"]
    assert "the last one: only check" not in second["prompt"]
    assert any(c[:4] == ["pr", "edit", str(LOOP_PR), "-R"] and "--remove-label" in c and "agent-review" in c
               for c in loop.gh.calls())
    assert greens and any(c[:2] == ["pr", "merge"] for c in loop.gh.calls())
    assert loop.checkpoint() is None


def test_the_second_granted_round_still_gets_its_conflict_fix(dirty):
    advance_main(dirty.repo)
    dirty.finish(round=4, extra="2")
    assert not dirty.handoffs
    saved = checkpoint.read(dirty.pending)
    assert (saved["round"], saved["extra"]) == ("5", "2")


def break_restore(monkeypatch, *failing):
    """Make the restore helper's git calls that start with FAILING fail; the conflict fix's own git is untouched."""
    from baton import common
    real = common.git

    def broken(cwd, *args):
        return None if args[:len(failing)] == failing else real(cwd, *args)
    monkeypatch.setattr(common, "git", broken)


def assert_restore_failed(s, check):
    assert reasons(s) == ["run_restore_failed"]
    assert check in s.handoffs[0][1]
    assert remote_head(s.repo) == s.head and not s.merged()


def test_a_failed_merge_abort_hands_off_as_a_restore_failure_with_the_merge_left(dirty, monkeypatch):
    advance_main(dirty.repo, "b.txt", "main\n")
    dirty.fixer(outcome="RESULT: failed")
    break_restore(monkeypatch, "merge", "--abort")
    assert dirty.finish() == 0
    assert_restore_failed(dirty, "git merge --abort failed")
    assert sh(dirty.wt, "git", "rev-parse", "-q", "--verify", "MERGE_HEAD")
    assert Path(dirty.env["STATE"], f"conflict-merge-{MERGE_PR}").is_file()
    assert len(dirty.agents) == 1


@pytest.mark.parametrize("site", ["no_merge_commit", "no_conflict", "no_prompt_inputs"])
def test_a_failed_restore_at_a_direct_cleanup_exit_is_a_restore_handoff(dirty, monkeypatch, site):
    if site == "no_merge_commit":
        advance_main(dirty.repo)
        monkeypatch.setattr(conflict_fix, "parents", lambda wt, commit: [])
    else:
        advance_main(dirty.repo, "b.txt", "main\n")
        if site == "no_conflict":
            monkeypatch.setattr(conflict_fix, "listed", lambda wt, *args: [])
        else:
            def refuse(self, files):
                raise ValueError("the PR description could not be read")
            monkeypatch.setattr(conflict_fix.ConflictFix, "prompt_inputs", refuse)
    break_restore(monkeypatch, "reset", "-q", "--hard")
    assert dirty.finish() == 0
    assert_restore_failed(dirty, "git reset --hard failed")
    assert "merge_failed" not in reasons(dirty) and not dirty.agents


def test_a_failed_restore_after_a_push_that_did_not_land_retires_the_publish_record(dirty, monkeypatch):
    advance_main(dirty.repo, "b.txt", "main\n")
    calls = []

    def failed_push(*args, **kwargs):
        calls.append(args)
        return PushResult(False, detail="rejected")

    monkeypatch.setattr(conflict_fix, "push", failed_push)
    break_restore(monkeypatch, "reset", "-q", "--hard")
    assert dirty.finish() == 0
    assert_restore_failed(dirty, "git reset --hard failed")
    assert len(calls) == 1
    assert not Path(dirty.env["STATE"], f"conflict-publish-{MERGE_PR}").exists()
    assert not dirty.pending.exists()


# --- handoff mode (#875, ADR 0048): the upkeep of a PR handed to the owner ---

OWNER = "owner"


def as_history(bodies):
    return [{"user": {"login": OWNER}, "body": body} for body in bodies]


@pytest.fixture
def handed(dirty, monkeypatch):
    """The conflict fix on a PR handed to the owner at its head, through `conflict_fix.run_handed_off`."""
    s = dirty
    s.performed = []
    real_perform = handoff.perform
    monkeypatch.setattr(handoff, "perform", lambda *args, **kwargs: (s.performed.append(args[1]), real_perform(*args, **kwargs))[1])
    s.note = Path(s.env["STATE"], f"conflict-upkeep-note-{MERGE_PR}")
    s.publish = Path(s.env["STATE"], f"conflict-publish-{MERGE_PR}")

    def merger(head=None, **attrs):
        merger = s.merger()
        merger.approved_head = merger.merge_head = head or s.head
        for name, value in attrs.items():
            setattr(merger, name, value)
        return merger

    def go(**attrs):
        return conflict_fix.run_handed_off(merger(**attrs), s.wt)
    s.build, s.go = merger, go
    s.asked = lambda: [c[c.index("--body") + 1] for c in s.gh.calls() if c[:2] == ["pr", "comment"]]
    s.posted = lambda: [c["body"] for c in s.gh.pr.get("comments", [])]
    s.marker_of = lambda bodies: handoff.handed_off_marker(as_history(bodies), OWNER)
    return s


def assert_only_an_upkeep_note(s, head):
    bodies = s.asked()
    assert len(bodies) == 1 and "baton-verify-failed" not in bodies[0]
    assert s.marker_of(bodies) == handoff.HandedOff("owner_review_paths", head)
    assert not s.handoffs and not s.performed
    assert not any(c[:2] in (["pr", "edit"], ["pr", "merge"]) for c in s.gh.calls())


def lands_but_fails(s, monkeypatch):
    """The first `gh pr comment` lands on GitHub and reports a transient failure, and the comments
    cannot be read to confirm it. Call `s.reopen_comments()` to make them readable again."""
    real = conflict_fix.pr_helpers.call
    seen = []
    monkeypatch.setattr(conflict_fix.pr_helpers, "sleep", lambda *_: None)

    def call(*args, **kwargs):
        done = real(*args, **kwargs)
        if args[:2] == ("pr", "comment") and not seen:
            seen.append(args)
            s.gh.fail("comments")
            return subprocess.CompletedProcess(args, 1, "", "connection reset by peer")
        return done
    monkeypatch.setattr(conflict_fix.pr_helpers, "call", call)

    def reopen_comments():
        """Comments are readable again, and a newer comment from someone else follows the note."""
        s.gh.fail("comments", False)
        s.gh.set(comments=[*s.gh.pr.get("comments", []),
                           {"author": {"login": "someone"}, "body": "A newer comment", "createdAt": "2026-10-27T11:00:00Z"}])
    s.reopen_comments = reopen_comments


def failing_push(monkeypatch):
    monkeypatch.setattr(conflict_fix, "push", lambda *args, **kwargs: PushResult(False, detail="rejected"))


@pytest.mark.parametrize("path, text, fixer", [("b.txt", "main\n", "claude"), ("c.txt", "c\n", "")])
def test_a_handed_off_clean_fix_pushes_one_merge_and_asks_for_a_review(handed, monkeypatch, path, text, fixer):
    base = advance_main(handed.repo, path, text)
    real_push = conflict_fix.push

    def push(*args, **kwargs):
        assert handed.marker(base).exists()
        return real_push(*args, **kwargs)
    monkeypatch.setattr(conflict_fix, "push", push)
    again = handed.go()
    pushed = remote_head(handed.repo)
    assert again == conflict_fix.ReviewAgain(handed.head, pushed, fixer)
    assert len(handed.agents) == (1 if fixer else 0)
    assert parents(handed.wt, pushed) == [handed.head, base]
    assert handed.publish.exists() and not handed.asked() and not handed.performed
    assert not any(c[:2] in (["pr", "edit"], ["pr", "merge"]) for c in handed.gh.calls())


def test_a_handed_off_fix_is_tried_once_per_base_head_and_ignores_the_round_limit(handed):
    base = advance_main(handed.repo, "b.txt", "main\n")
    conflict_fix.run(handed.build(review_round=5, round_limit=1), handed.wt)
    assert reasons(handed) == ["merge_failed"] and "round limit" in handed.handoffs[0][1] and not handed.agents
    handed.handoffs.clear()
    comments = len(handed.asked())
    handed.marker(base).touch()
    assert handed.go(review_round=5, round_limit=1) is conflict_fix.DECLINED
    assert not handed.agents and len(handed.asked()) == comments and not handed.handoffs
    handed.marker(base).unlink()
    assert isinstance(handed.go(review_round=5, round_limit=1), conflict_fix.ReviewAgain)


@pytest.mark.parametrize("failure", ["fixer", "unfinished", "verification", "push"])
def test_a_failed_handed_off_fix_posts_one_note_at_the_handed_off_head(handed, monkeypatch, failure):
    base = advance_main(handed.repo, "b.txt", "main\n")
    if failure == "fixer":
        handed.fixer(outcome="RESULT: failed cannot keep both")
    elif failure == "unfinished":
        handed.fixer(commit=False)
    elif failure == "verification":
        handed.verify_rc = 1
    else:
        failing_push(monkeypatch)
    assert handed.go() is conflict_fix.DECLINED
    assert_only_an_upkeep_note(handed, handed.head)
    note = handed.asked()[0]
    assert handed.head in note and base in note
    if failure == "verification":
        assert "typecheck failed" in note
    assert handed.marker(base).exists() and not handed.note.exists() and not handed.publish.exists()
    assert remote_head(handed.repo) == handed.head
    assert sh(handed.wt, "git", "rev-parse", "HEAD") == handed.head


def test_a_base_head_after_a_declined_attempt_gets_a_new_one(handed):
    advance_main(handed.repo, "b.txt", "main\n")
    handed.fixer(outcome="RESULT: failed cannot keep both")
    assert handed.go() is conflict_fix.DECLINED
    advance_main(handed.repo, "d.txt", "d\n")
    handed.fixer()
    assert isinstance(handed.go(), conflict_fix.ReviewAgain)
    assert len(handed.agents) == 2 and len(handed.asked()) == 1


def test_a_handed_off_conflict_touching_an_owner_path_posts_a_note_without_a_head(handed):
    base = advance_main(handed.repo, "b.txt", "main\n")
    handed.env["OWNER_REVIEW_PATHS"] = "b.txt"
    assert handed.go() is conflict_fix.DECLINED
    assert_only_an_upkeep_note(handed, "")
    assert handed.marker(base).exists() and not handed.agents


def test_a_handed_off_worktree_fault_posts_a_note_without_a_head(handed):
    advance_main(handed.repo, "b.txt", "main\n")
    Path(handed.wt, "a.txt").write_text("dirty\n")
    assert handed.go() is conflict_fix.DECLINED
    assert_only_an_upkeep_note(handed, "")
    assert not handed.agents


def test_a_failed_restore_in_handoff_mode_still_hands_off_as_a_restore_failure(handed, monkeypatch):
    advance_main(handed.repo, "b.txt", "main\n")
    handed.fixer(outcome="RESULT: failed")
    break_restore(monkeypatch, "merge", "--abort")
    assert handed.go() is conflict_fix.DECLINED
    assert reasons(handed) == ["run_restore_failed"] and len(handed.asked()) == 1
    assert handed.marker_of(handed.asked()) == handoff.HandedOff("run_restore_failed", "")


@pytest.mark.parametrize("wait", ["busy", "exhausted"])
def test_a_pool_wait_in_handoff_mode_defers_and_a_later_run_fixes(handed, monkeypatch, wait):
    base = advance_main(handed.repo, "b.txt", "main\n")

    def choose(*args, **kwargs):
        raise Deferred("pool", "busy") if wait == "busy" else Exhausted("fixer", "none free")
    with monkeypatch.context() as patch:
        patch.setattr(merge.pick, "choose", choose)
        with pytest.raises(Deferred):
            handed.go()
    assert not handed.asked() and not handed.marker(base).exists() and not handed.note.exists()
    assert_worktree_untouched(handed)


def assert_worktree_untouched(handed):
    assert sh(handed.wt, "git", "rev-parse", "HEAD") == handed.head
    assert sh(handed.wt, "git", "status", "--porcelain") == ""
    assert isinstance(handed.go(), conflict_fix.ReviewAgain)


@pytest.mark.parametrize("read", ["description", "issue"])
def test_an_unreadable_prompt_input_in_handoff_mode_defers_and_a_later_run_fixes(handed, monkeypatch, read):
    base = advance_main(handed.repo, "b.txt", "main\n")
    real = conflict_fix.pr_helpers.gh

    def refused(*args, **kwargs):
        if args[:2] == ("issue", "view"):
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return real(*args, **kwargs)
    with monkeypatch.context() as patch:
        if read == "description":
            patch.setattr(conflict_fix.pr_helpers, "body", lambda *args, **kwargs: None)
        else:
            patch.setattr(conflict_fix.pr_helpers, "gh", refused)
        with pytest.raises(Deferred):
            handed.go()
    assert not handed.asked() and not handed.marker(base).exists() and not handed.agents
    assert_worktree_untouched(handed)


@pytest.mark.parametrize("read", ["branches", "fetch", "base-head"])
def test_a_temporary_read_failure_in_handoff_mode_defers_and_a_later_run_fixes(handed, monkeypatch, read):
    base = advance_main(handed.repo, "b.txt", "main\n")
    real_git = conflict_fix.git

    def git(wt, *args):
        if read == "fetch" and args[:1] == ("fetch",):
            return None
        if read == "base-head" and args[:1] == ("rev-parse",) and args[1].startswith("refs/remotes/origin/"):
            return None
        return real_git(wt, *args)
    with monkeypatch.context() as patch:
        patch.setattr(conflict_fix, "git", git)
        if read == "branches":
            patch.setattr(conflict_fix.pr_helpers, "view", lambda *args, **kwargs: None)
        with pytest.raises(Deferred):
            handed.go()
    assert not handed.asked() and not handed.note.exists() and not handed.marker(base).exists()
    assert not handed.agents and not handed.handoffs
    assert isinstance(handed.go(), conflict_fix.ReviewAgain)


def test_an_unreadable_local_merge_base_is_a_note_without_a_head(handed, monkeypatch):
    advance_main(handed.repo, "b.txt", "main\n")
    real = conflict_fix.git
    monkeypatch.setattr(conflict_fix, "git", lambda wt, *args: None if args[:1] == ("merge-base",) else real(wt, *args))
    assert handed.go() is conflict_fix.DECLINED
    assert_only_an_upkeep_note(handed, "")


def test_a_note_that_could_not_be_posted_is_posted_once_by_the_next_run(handed):
    base = advance_main(handed.repo, "b.txt", "main\n")
    handed.fixer(outcome="RESULT: failed cannot keep both")
    handed.gh.fail("comment")
    with pytest.raises(Deferred):
        handed.go()
    assert handed.note.exists() and handed.marker(base).exists()
    handed.gh.fail("comment", False)
    assert handed.go() is conflict_fix.DECLINED
    assert len(handed.posted()) == 1 and not handed.note.exists() and len(handed.agents) == 1
    assert handed.marker_of(handed.posted()) == handoff.HandedOff("owner_review_paths", handed.head)


def test_a_push_failure_whose_note_landed_unconfirmed_is_retired_without_a_second_comment(handed, monkeypatch):
    advance_main(handed.repo, "b.txt", "main\n")
    failing_push(monkeypatch)
    lands_but_fails(handed, monkeypatch)
    with pytest.raises(Deferred):
        handed.go()
    assert handed.note.exists() and handed.publish.exists() and len(handed.posted()) == 1
    handed.reopen_comments()
    monkeypatch.setattr(conflict_fix, "resume_publish", lambda *args, **kwargs: pytest.fail("replayed the publish"))
    assert handed.go() is conflict_fix.DECLINED
    assert len(handed.asked()) == 1 and len(handed.posted()) == 2
    assert not handed.note.exists() and not handed.publish.exists() and len(handed.agents) == 1


def test_a_headless_note_landed_unconfirmed_is_finished_without_a_fixer(handed, monkeypatch):
    advance_main(handed.repo, "b.txt", "main\n")
    handed.env["OWNER_REVIEW_PATHS"] = "b.txt"
    lands_but_fails(handed, monkeypatch)
    merger = handed.build()
    with pytest.raises(Deferred):
        conflict_fix.run_handed_off(merger, handed.wt)
    assert handed.note.exists()
    assert handed.marker_of(handed.posted()) == handoff.HandedOff("owner_review_paths", "")
    handed.reopen_comments()
    assert conflict_fix.finish_upkeep_note(merger.env, MERGE_PR, handed.head) is conflict_fix.DECLINED
    assert len(handed.posted()) == 2 and len(handed.asked()) == 1 and not handed.note.exists() and not handed.agents
    assert conflict_fix.finish_upkeep_note(merger.env, MERGE_PR, handed.head) is None


def test_a_note_saved_for_an_old_head_is_dropped_without_reading_the_comments(handed):
    advance_main(handed.repo, "b.txt", "main\n")
    handed.fixer(outcome="RESULT: failed")
    handed.gh.fail("comment")
    with pytest.raises(Deferred):
        handed.go()
    handed.publish.write_text("{}")
    handed.gh.fail("comments")
    reads = len(handed.gh.calls())
    env = handed.build().env
    assert conflict_fix.finish_upkeep_note(env, MERGE_PR, "b" * 40) is conflict_fix.DECLINED
    assert len(handed.gh.calls()) == reads and not handed.posted()
    assert not handed.note.exists() and not handed.publish.exists()


def interrupted_publish(s, monkeypatch, *, push_first):
    base = advance_main(s.repo, "b.txt", "main\n")
    real_push = conflict_fix.push

    def interrupted(*args, **kwargs):
        if push_first:
            real_push(*args, **kwargs)
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(conflict_fix, "push", interrupted)
        with pytest.raises(KeyboardInterrupt):
            s.go()
    assert s.publish.exists()
    return base


def test_a_saved_publish_that_landed_returns_the_merge_without_a_fixer(handed, monkeypatch):
    base = interrupted_publish(handed, monkeypatch, push_first=True)
    pushed = remote_head(handed.repo)
    real_git = conflict_fix.git
    with monkeypatch.context() as patch:
        patch.setattr(conflict_fix, "git", lambda wt, *args: None if args[0] == "ls-remote" else real_git(wt, *args))
        with pytest.raises(Deferred):
            handed.go()
    assert handed.publish.exists()
    assert handed.go() == conflict_fix.ReviewAgain(handed.head, pushed, "claude")
    assert parents(handed.wt, pushed) == [handed.head, base]
    assert handed.publish.exists() and len(handed.agents) == 1 and not handed.asked()


def test_a_saved_publish_that_never_landed_posts_the_upkeep_note(handed, monkeypatch):
    interrupted_publish(handed, monkeypatch, push_first=False)
    assert handed.go() is conflict_fix.DECLINED
    assert_only_an_upkeep_note(handed, handed.head)
    assert not handed.publish.exists() and not handed.note.exists() and len(handed.agents) == 1
    assert sh(handed.wt, "git", "rev-parse", "HEAD") == handed.head


def test_a_saved_publish_whose_restore_fails_is_a_restore_handoff_and_retires_the_record(handed, monkeypatch):
    interrupted_publish(handed, monkeypatch, push_first=False)
    break_restore(monkeypatch, "reset", "-q", "--hard")
    assert handed.go() is conflict_fix.DECLINED
    assert reasons(handed) == ["run_restore_failed"] and not handed.publish.exists()
    assert handed.marker_of(handed.asked()) == handoff.HandedOff("run_restore_failed", "")


def test_a_saved_publish_of_another_head_is_dropped_and_the_run_goes_on(handed):
    advance_main(handed.repo)
    handed.publish.write_text(json.dumps(dict(wt=str(handed.wt), head="a" * 40, base_head="b" * 40,
                                              branch=BRANCH, merge="c" * 40, fixer="", model="")))
    assert isinstance(handed.go(), conflict_fix.ReviewAgain)
