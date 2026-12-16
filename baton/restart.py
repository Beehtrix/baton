"""A fresh start after the owner closes an issue's PR (#303, parts 2 and 3 of #155).

Baton never closes a PR, so a closed, unmerged PR of an issue is the owner rejecting that work.
Before a dev run resumes a worktree, an issue worktree whose HEAD is built on such a PR (it shares
a commit outside origin/main with the PR's head) is saved and removed, and the attempt starts
again from origin/main. Saved work lives under the local-only refs
`refs/baton/backup/issue-N/<sha>`; nothing here deletes a branch. At push time the replacement
may replace exactly the closed head on origin, through a lease (`common.push`).
"""
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from . import names, statefile
from .common import GitProbeFailed, child_env, fetch_pull_head, git, git_operations, restore_run

SHA = re.compile(r"[0-9a-f]{40}")
# The author of backup commits: the runner host may have no git identity configured.
IDENTITY = {"GIT_AUTHOR_NAME": "baton", "GIT_AUTHOR_EMAIL": "baton@localhost",
            "GIT_COMMITTER_NAME": "baton", "GIT_COMMITTER_EMAIL": "baton@localhost"}


class Failed(Exception):
    """A lookup, fetch, save or attach failed."""


def backup_ref(issue, sha):
    return f"refs/baton/backup/issue-{issue}/{sha}"


def closed_heads(tick, issue):
    """{head SHA: PR number} of the issue's closed, unmerged PRs (same repository, base main, an
    agent branch of the issue), from every page of their history. Each head is fetched from
    refs/pull/<pr>/head, because its branch may be gone, and checked against the PR's head SHA.
    Raises Failed: a partial history is never used."""
    history = tick.pr_history(issue)
    if history is None:
        raise Failed("PR history unreadable")
    heads = {}
    for item in history:
        if (item.get("state") or "").lower() != "closed" or item.get("merged_at"):
            continue
        number, sha = item["number"], (item.get("head") or {}).get("sha")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise Failed(f"closed PR #{number} has no head SHA")
        if not fetch_pull_head(tick.repo_dir, number, sha):
            raise Failed(f"could not fetch the head of closed PR #{number}")
        heads[sha] = number
    return heads


def outside_main(cwd, rev):
    """The commits of REV that origin/main does not have."""
    listed = git(cwd, "rev-list", rev, "--not", "origin/main")
    if listed is None:
        raise Failed(f"cannot list the commits of {rev}")
    return set(listed.split())


def built_on(cwd, commit, heads):
    """The number of a closed PR whose head shares a commit outside origin/main with COMMIT, or
    None. A copy of the closed work behind or ahead of its head counts too."""
    mine = outside_main(cwd, commit)
    if not mine:
        return None
    for sha, number in heads.items():
        if mine & outside_main(cwd, sha):
            return number
    return None


def save(tick, issue, sha, what, pr=None):
    """Keep SHA under the issue's backup namespace and log it."""
    ref = backup_ref(issue, sha)
    if git(tick.repo_dir, "update-ref", ref, sha) is None:
        raise Failed(f"could not save {what}")
    tick.log(f"#{issue}: saved {what} {sha[:12]}{f' (closed PR #{pr})' if pr else ''} as {ref}")


def _git(cwd, *args, **env):
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          env=child_env(**IDENTITY, **env))
    if done.returncode != 0:
        raise Failed(f"git {args[0]} failed in {cwd}: {done.stderr.strip()}")
    return done.stdout.strip()


def provisioned_path(wt, run=_git):
    return Path(run(wt, "rev-parse", "--absolute-git-dir"), "baton-provisioned")


class TrackedProvisioned(Failed):
    """A provisioned file entered the index and must stay out of a backup."""


def provisioned_names(wt, run=_git):
    """The env files Baton copied into this worktree, as paths from its top."""
    try:
        return provisioned_path(wt, run).read_text().splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise Failed(f"cannot read provisioned paths of {wt}: {exc}") from exc


def provisioned_excludes(wt, run=_git, *, require_untracked=False, names=None):
    """Literal pathspecs for the env files Baton copied into this worktree."""
    if names is None:
        names = provisioned_names(wt, run)
    if not names:
        return ()
    if require_untracked:
        if run(wt, "ls-files", "--", *(f":(top,literal){name}" for name in names)):
            raise TrackedProvisioned(f"a provisioned file is tracked in {wt}")
    return tuple(f":(top,literal,exclude){name}" for name in names)


def remember_provisioned(wt, names):
    statefile.replace(provisioned_path(wt), "\n".join(names) + "\n")


def pathspecs(exclude):
    return ("--", ".", *exclude) if exclude else ()


@dataclass(frozen=True)
class WorktreeCheckpoint:
    ref: str
    head: str
    index: bytes = field(repr=False)
    files: dict = field(repr=False)
    provisioned: dict = field(repr=False)


def _checkpoint_git(wt, *args):
    result = subprocess.run(["git", "-C", str(wt), *args], capture_output=True,
                            env=child_env(GIT_OPTIONAL_LOCKS="0"))
    if result.returncode:
        raise Failed(f"git {args[0]} failed during worktree checkpoint")
    return result.stdout


def _records(wt, *args):
    return [os.fsdecode(entry) for entry in _checkpoint_git(wt, *args, "-z").split(b"\0") if entry]


def _relative(name):
    if any(part in ("", ".", "..", ".git") for part in name.split("/")):
        raise Failed("unsupported path in worktree checkpoint")
    return Path(name)


def _checkpoint_git_path(wt, name):
    path = _checkpoint_git(wt, "rev-parse", "--path-format=absolute", "--git-path", name)
    return Path(os.fsdecode(path.removesuffix(b"\n")))


def _checkpoint_index(wt):
    path = _checkpoint_git_path(wt, "index")
    if Path(f"{path}.lock").exists() or not stat.S_ISREG(path.lstat().st_mode):
        raise Failed("unsupported index file")
    return path


def _head_paths(wt, head):
    paths = {}
    for row in _records(wt, "ls-tree", "-r", head):
        info, name = row.split("\t", 1)
        paths[name] = info.split(" ", 1)[0]
    return paths


def _read_entry(path):
    info = path.lstat()
    mode = info.st_mode
    if stat.S_ISDIR(mode):
        if (path / ".git").exists():
            raise Failed("nested repository in worktree checkpoint")
        return mode, b""
    if stat.S_ISLNK(mode):
        return mode, os.readlink(os.fsencode(path))
    if not stat.S_ISREG(mode) or info.st_nlink != 1:
        raise Failed("unsupported file type or hardlink in worktree checkpoint")
    return mode, path.read_bytes()


def _untracked(wt, *options):
    return _records(wt, "ls-files", "--others", "--exclude-standard", *options)


def _worktree_entries(wt, head_paths, provisioned):
    indexed = set()
    for row in _records(wt, "ls-files", "--stage"):
        info, name = row.split("\t", 1)
        mode, _, stage = info.split()
        if stage != "0" or mode not in ("100644", "100755", "120000"):
            raise Failed("unsupported index entry (unmerged, sparse or submodule)")
        indexed.add(name)
    if "160000" in head_paths.values():
        raise Failed("submodules are unsupported in a worktree checkpoint")
    paths = indexed | head_paths.keys() | set(_untracked(wt)) | set(_untracked(wt, "--directory"))
    entries = {}
    # Visit parents first and never follow a symlink when an indexed descendant is missing.
    for name in sorted(paths | provisioned.keys()):
        rel = _relative(name.removesuffix("/"))
        for path in (*reversed(rel.parents[:-1]), rel):
            key = path.as_posix()
            if key in provisioned:
                break
            try:
                if key not in entries:
                    entries[key] = _read_entry(wt / path)
            except (FileNotFoundError, NotADirectoryError):
                break
            if not stat.S_ISDIR(entries[key][0]):
                break
    return entries


def _provisioned_entry(wt, name):
    path = _relative(name)
    for parent in reversed(path.parents[:-1]):
        if not stat.S_ISDIR((wt / parent).lstat().st_mode):
            raise Failed("unsupported provisioned path parent")
    mode, data = _read_entry(wt / path)
    if not stat.S_ISREG(mode):
        raise Failed("unsupported provisioned file")
    return mode, hashlib.sha256(data).digest()


def verify_worktree(wt, saved):
    """Compare the actual index and on-disk entries without refreshing the index."""
    wt = Path(wt)
    try:
        if (git(wt, "rev-parse", "--symbolic-full-name", "HEAD") != saved.ref
                or git(wt, "rev-parse", "HEAD") != saved.head or git_operations(wt)
                or _checkpoint_git_path(wt, "BISECT_START").exists()):
            raise Failed("checkpoint branch, HEAD or operation differs")
        if _checkpoint_index(wt).read_bytes() != saved.index:
            raise Failed("checkpoint index differs")
        if _worktree_entries(wt, _head_paths(wt, saved.head), saved.provisioned) != saved.files:
            raise Failed("checkpoint worktree paths, bytes or modes differ")
        if any(_provisioned_entry(wt, name) != entry for name, entry in saved.provisioned.items()):
            raise Failed("provisioned file differs from entry")
    except (OSError, GitProbeFailed) as exc:
        raise Failed("cannot verify worktree checkpoint") from exc


def capture_worktree(wt, ref, head):
    """Keep raw index and file bytes in memory. Never save provisioned contents."""
    wt = Path(wt)
    try:
        if _checkpoint_git(wt, "rev-parse", "--show-prefix").removesuffix(b"\n"):
            raise Failed("the dispatch directory is not the worktree root")
        if git_operations(wt) or _checkpoint_git_path(wt, "BISECT_START").exists():
            raise Failed("a Git operation is in progress")
        if _checkpoint_git(wt, "rev-parse", "--shared-index-path").strip():
            raise Failed("split index is unsupported")
        names = provisioned_names(wt)
        for name in names:
            _relative(name)
        provisioned_excludes(wt, require_untracked=True, names=names)
        head_paths = _head_paths(wt, head)
        provisioned = {}
        for name in names:
            if any(name == path or name.startswith(path + "/") or path.startswith(name + "/")
                   for path in head_paths):
                raise Failed("a provisioned file overlaps a path in HEAD")
            provisioned[name] = _provisioned_entry(wt, name)
        index = _checkpoint_index(wt).read_bytes()
        saved = WorktreeCheckpoint(ref, head, index, _worktree_entries(wt, head_paths, provisioned), provisioned)
        verify_worktree(wt, saved)
        return saved
    except (OSError, UnicodeError, GitProbeFailed) as exc:
        raise Failed("cannot capture worktree checkpoint") from exc


def _restore_entries(wt, saved):
    # Remove the checkout's entry-absent leaves before creating directories or writing bytes.
    old_directories = set()
    for name in _head_paths(wt, saved.head):
        if name not in saved.files or stat.S_ISDIR(saved.files[name][0]):
            (wt / name).unlink(missing_ok=True)
            old_directories.update(_relative(name).parents[:-1])
    for path in sorted(old_directories, key=lambda path: -len(path.parts)):
        entry = saved.files.get(path.as_posix())
        if entry is not None and not stat.S_ISDIR(entry[0]):
            (wt / path).rmdir()
    directories = {}
    for name, (mode, data) in saved.files.items():
        path = wt / name
        if stat.S_ISDIR(mode):
            path.mkdir(exist_ok=True)
            directories[path] = mode
        else:
            path.unlink(missing_ok=True)
            if stat.S_ISLNK(mode):
                path.symlink_to(os.fsdecode(data))
            else:
                path.write_bytes(data)
                path.chmod(stat.S_IMODE(mode))
    return directories


def _clean_extra(wt, saved):
    # Entry ignore rules can expose paths hidden by HEAD's rules during the first clean.
    # Name the extras individually so a clean cannot take a provisioned sibling with them.
    keep = saved.files.keys() | saved.provisioned.keys()
    paths = set(_untracked(wt)) | set(_untracked(wt, "--directory"))
    extras = sorted(f":(top,literal){name}" for name in paths if name.removesuffix("/") not in keep)
    if extras:
        _checkpoint_git(wt, "clean", "-qfd", "--", *extras)


def restore_worktree(wt, saved):
    """Hold provisioned files by rename during Git's destructive steps, then replay raw entries."""
    wt = Path(wt)
    held = {}
    holding = None
    try:
        if _checkpoint_git_path(wt, "BISECT_START").exists():
            raise Failed("a Git bisect is in progress")
        if any(_provisioned_entry(wt, name) != entry for name, entry in saved.provisioned.items()):
            raise Failed("provisioned file changed before restore")
        index = _checkpoint_index(wt)
        if saved.provisioned:
            holding = Path(tempfile.mkdtemp(prefix="baton-provisioned-", dir=index.parent))
        try:
            for number, name in enumerate(saved.provisioned):
                destination = holding / str(number)
                (wt / name).rename(destination)
                held[name] = destination
            if check := restore_run(wt, saved.ref, saved.head, clean=False):
                raise Failed(check)
            _checkpoint_git(wt, "clean", "-qfd")
            directories = _restore_entries(wt, saved)
        finally:
            for name, source in held.items():
                target = wt / name
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
            if holding is not None:
                holding.rmdir()
        for path, mode in reversed(directories.items()):
            path.chmod(stat.S_IMODE(mode))
        # Use Git's lock name so another writer cannot publish an index during replacement.
        lock = Path(f"{index}.lock")
        file = lock.open("xb")
        try:
            with file:
                file.write(saved.index)
            lock.replace(index)
        except OSError:
            lock.unlink(missing_ok=True)
            raise
        _clean_extra(wt, saved)
    except OSError as exc:
        note = f"; provisioned files held at {holding}" if holding is not None and holding.exists() else ""
        raise Failed(f"cannot restore worktree checkpoint{note}") from exc


class Snapshot:
    """The two commits of an uncommitted work: STAGED and FULL are their trees, FIRST (the staged
    changes, on HEAD) and SECOND (the unstaged and untracked files, on FIRST) the commits."""

    def __init__(self, staged, full, first, second):
        self.staged, self.full, self.first, self.second = staged, full, first, second


def snapshot(wt, head, run=_git, exclude=()):
    """Create, publishing nothing, the commits that keep WT's uncommitted work: the staged changes
    on HEAD, and on top of them the unstaged and untracked (not ignored) files. None when there is
    nothing to save. RUN(wt, *args, **env) runs one git command and returns its stdout (Failed on
    error); EXCLUDE are pathspecs left out of the status and of the second commit."""
    paths = pathspecs(exclude)
    if not run(wt, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none", *paths):
        return None
    staged = run(wt, "write-tree")
    full = scratch_tree(wt, run, exclude)
    first = run(wt, "commit-tree", staged, "-p", head, "-m", "baton backup: staged changes")
    second = run(wt, "commit-tree", full, "-p", first, "-m", "baton backup: unstaged and untracked changes")
    return Snapshot(staged, full, first, second)


def scratch_tree(wt, run, exclude=()):
    """The tree of everything in WT that is not ignored, from a scratch copy of the real index."""
    index = Path(wt, run(wt, "rev-parse", "--git-path", "index"))
    scratch = index.with_name(f"{index.name}.baton-backup")
    try:
        scratch.write_bytes(index.read_bytes())
        run(wt, "add", "-A", *pathspecs(exclude), GIT_INDEX_FILE=str(scratch))
        return run(wt, "write-tree", GIT_INDEX_FILE=str(scratch))
    except OSError as exc:
        raise Failed(f"cannot copy the index of {wt}: {exc}") from exc
    finally:
        scratch.unlink(missing_ok=True)


def save_uncommitted(tick, issue, wt, head):
    """Save WT's uncommitted work as two commits on HEAD: the staged changes, and on top of them
    the unstaged and untracked (not ignored) files."""
    if git(wt, "status", "--porcelain") is None:
        raise Failed(f"cannot read the status of {Path(wt).name}")
    names = provisioned_names(wt)
    literal = tuple(f":(top,literal){name}" for name in names)
    tracked = git(wt, "ls-tree", "-r", "--name-only", head, "--", *literal) if names else ""
    if tracked is None:
        raise Failed(f"cannot list the tracked files of {Path(wt).name}")
    changed = set()
    if names:   # the tree write-tree makes is what a backup keeps: it leaves out `git add -N` entries
        changed.update(_git(wt, "diff-tree", "-r", "--name-only", "--no-renames", head, _git(wt, "write-tree"),
                            "--", *literal).splitlines())
    saved = None if changed else snapshot(wt, head, exclude=provisioned_excludes(wt))
    if saved and names:
        for tree in (saved.staged, saved.full):
            changed.update(_git(wt, "diff-tree", "-r", "--name-only", "--no-renames", head, tree,
                                "--", *literal).splitlines())
    if changed:
        raise TrackedProvisioned(f"the backup of {Path(wt).name} would change the provisioned file(s) "
                                 f"{', '.join(sorted(changed))}")
    if tracked:
        tick.log(f"#{issue}: {Path(wt).name} tracks the provisioned file(s) {', '.join(tracked.splitlines())}; "
                 "the backup keeps them as HEAD has them")
    if saved:
        save(tick, issue, saved.second, f"uncommitted changes of {Path(wt).name} (staged in its parent)")


def save_tip(tick, issue, branch, heads=None):
    """Before BRANCH moves, keep its tip when it holds commits outside origin/main."""
    tip = git(tick.repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if not tip:
        return   # no such branch
    if outside_main(tick.repo_dir, tip):
        save(tick, issue, tip, f"the tip of {branch}", built_on(tick.repo_dir, tip, heads) if heads else None)


def holder(repo_dir, branch):
    """The worktree that has BRANCH checked out, or None."""
    listed = git(repo_dir, "worktree", "list", "--porcelain")
    if listed is None:
        raise Failed("cannot list worktrees")
    path = None
    for line in listed.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}":
            return Path(path).resolve()
    return None


def scan(tick, issue):
    """Read-only: (scope, heads, closed, reset) of the issue's worktrees. HEADS is {worktree: HEAD},
    RESET {worktree: (HEAD, PR number)} the ones built on a closed PR. Raises Failed."""
    root = Path(tick.wt_root)
    scope = (root / f"{names.WORKTREE}{issue}", root / f"{names.LEGACY_WORKTREE}{issue}")
    heads, reset = {}, {}
    for wt in scope:
        if wt.is_dir():
            head = git(wt, "rev-parse", "HEAD")
            if not head or not SHA.fullmatch(head):
                raise Failed(f"cannot read the HEAD of {wt.name}")
            heads[wt] = head
    closed = None
    if any(outside_main(tick.repo_dir, head) for head in heads.values()):
        closed = closed_heads(tick, issue)
    for wt, head in heads.items():
        pr = built_on(tick.repo_dir, head, closed) if closed else None
        if pr:
            reset[wt] = (head, pr)
    return scope, heads, closed, reset


def fresh_start(tick, issue, scanned=None):
    """Reset the issue's worktrees built on a closed PR. Returns the (branch, worktree) to use, or
    None after logging why nothing (or nothing more) was changed.

    Only `agent-N` and `cursor-N` are looked at, each by its own HEAD, detached or not: one built
    on a closed PR is saved (HEAD and uncommitted work) and removed, every other one is resumed.
    Without an active worktree afterwards, the branch `setup_worktree` moves is saved first when it
    holds work. Everything is saved before the first removal. SCANNED is the `scan` result the
    caller already judged (a saved recovery hands off on a closed PR): it is used as is, so one
    reading of the PR history decides both the handoff and a removal."""
    try:
        scope, heads, closed, reset = scanned or scan(tick, issue)
        legacy = scope[1]
        if legacy in heads and legacy not in reset:
            branch, wt = f"{names.LEGACY_BRANCH}{issue}", legacy
        else:
            branch, wt = f"{names.BRANCH}{issue}", scope[0]
        creates = wt not in heads or wt in reset
        if creates:
            held = holder(tick.repo_dir, branch)
            if held and held not in {path.resolve() for path in reset}:
                raise Failed(f"{branch} is checked out in {held}")
        for path, (head, pr) in reset.items():
            save(tick, issue, head, f"the HEAD of {path.name}", pr)
            save_uncommitted(tick, issue, path, head)
        if creates:
            save_tip(tick, issue, branch, closed)
    except Failed as exc:
        tick.log(f"#{issue}: fresh start stopped, nothing changed: {exc}; retrying next tick")
        return None
    for path, (_, pr) in reset.items():
        if git(tick.repo_dir, "worktree", "remove", "--force", str(path)) is None:
            tick.log(f"#{issue}: could not remove {path.name} (built on closed PR #{pr}); retrying next tick")
            return None
        tick.log(f"#{issue}: removed {path.name}, built on closed PR #{pr}; starting again from origin/main")
    return names.for_issue(tick.wt_root, issue)


def attach(tick, issue, wt, branch, heads=None):
    """Put WT on BRANCH at its HEAD, saving the branch's old tip first (HEADS names the closed PR
    it matches in the log). Raises Failed."""
    if git(wt, "branch", "--show-current") == branch:
        return
    save_tip(tick, issue, branch, heads)
    if git(wt, "switch", "-q", "-C", branch) is None:
        raise Failed(f"could not attach {branch} at the HEAD of {Path(wt).name}")
    tick.log(f"#{issue}: attached {branch} at the HEAD of {Path(wt).name}")


def lease(wt, remote, commit, heads):
    """The SHA the push may replace on origin: REMOTE when it is exactly a closed PR's head and not
    an ancestor of COMMIT; '' for a normal push (absent, a fast-forward, or divergent and so
    rejected)."""
    if not remote or git(wt, "merge-base", "--is-ancestor", remote, commit) is not None:
        return ""
    return remote if remote in heads else ""
