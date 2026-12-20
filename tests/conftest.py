"""A fake `gh` (and `timeout`) on PATH: baton.pr / .ci run their real subprocess
calls against one PR held in a directory. No network."""
import atexit
from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]


def alive(pid):
    """Whether PID is a live process: gone or a zombie does not count."""
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


def empty_issue_pages(args):
    """An empty needs-verify queue or sub-issue list from a paginated API read."""
    if args[0] == "api" and ("labels=needs-verify" in args[1] or "/sub_issues?" in args[1]):
        return subprocess.CompletedProcess(args, 0, "[[]]", "")


def no_issue_parent(args):
    return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")


def open_issue_response():
    return {"state": "OPEN", "labels": []}


def write_decision(env, decision_id, executed="retry_step", *, ts=1000, repo="owner/app", task_kind="pr", item="7",
                   **fields):
    """One advisor decision in the runner-wide log, as advisor.advise writes it at a stop."""
    from baton import advisor
    advisor.append(env, {
        "kind": "decision", "ts": ts, "point": "dev_verify_failed", "repo": repo, "task_kind": task_kind,
        "item": item, "episode": item, "decision_id": decision_id, "actions": ["retry_step", "handoff"],
        "advised": executed, "executed": executed, "rule": "handoff", "reason": f"why {decision_id}", **fields})


# What advisor.advise writes for the observe-only intake profile: not a stop, so never a choice.
INTAKE = {"point": "intake", "rule": "standard_tier", "mode": "observe", "task_kind": "issue"}


def runner_log(logs):
    """The runner log's text as the code wrote it (#599), whatever day it named the file: every
    daily file merged by timestamp. "" when nothing was logged."""
    from baton import runner_log as reader
    lines = reader.lines(logs)
    return "\n".join(lines) + "\n" if lines else ""


def after_midnight(monkeypatch):
    """The runner log's clock reads 00:00:01 on the day after the test's own reading, as when a run
    crosses midnight. Returns that day's `YYYY-MM-DD`."""
    from types import SimpleNamespace
    from baton import notify
    today = time.localtime()
    tomorrow = time.localtime(time.mktime((today.tm_year, today.tm_mon, today.tm_mday + 1, 0, 0, 1, 0, 0, -1)))
    monkeypatch.setattr(notify, "time", SimpleNamespace(localtime=lambda: tomorrow, strftime=time.strftime))
    return time.strftime("%F", tomorrow)


def runs_counter(state, stem="runs"):
    """The text of the one per-day runs counter `<stem>-YYYY-MM-DD` in `state`."""
    [counter] = Path(str(state)).glob(f"{stem}-*")
    return counter.read_text()


def runner_log_files(root):
    """The daily `runner-*.log` files under `root`, sorted."""
    return sorted(Path(str(root)).rglob("runner-*.log"))


def deepseek_envelope(content, usage, finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}], "usage": usage}


def deepseek_requests(monkeypatch, replies=None, *, envelopes=False):
    """Fake the HTTP call below `advisor.call_deepseek`: every request body is decoded into the
    returned list, and each is answered from REPLIES in order (defaulting to a handoff)."""
    import io
    from baton import advisor
    sent = []
    queue = list(replies) if replies is not None else None
    default = {"action": "handoff", "reason": "r", "evidence": []}

    def urlopen(request, timeout=0):
        sent.append(json.loads(request.data))
        reply = queue.pop(0) if queue is not None else default
        data = reply if envelopes else {"choices": [{"message": {"content": json.dumps(reply)}}]}
        return contextmanager(lambda: (yield io.BytesIO(json.dumps(data).encode())))()
    monkeypatch.setattr(advisor.urllib.request, "urlopen", urlopen)
    return sent


@contextmanager
def flocked(path, operation):
    """Hold a flock on PATH from an independent descriptor, as another process would."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as file:
        fcntl.flock(file, operation | fcntl.LOCK_NB)
        yield


def in_flight(state, vendor):
    """What a dispatch of VENDOR holds while it runs."""
    return flocked(Path(state) / 'vendor-leases' / vendor, fcntl.LOCK_SH)


def probing(state, vendor):
    """What a quota probe of VENDOR holds while it runs."""
    return flocked(Path(state) / 'quota-probes' / f'{vendor}.lock', fcntl.LOCK_EX)


def issue_snapshot_pages(*issues):
    """GraphQL wire format for issue snapshots. Each input supplies one page of comments."""
    pages = []
    for index, issue in enumerate(issues):
        labels = issue.get("labels", [])
        row = {
            "title": issue.get("title", "Issue"), "body": issue.get("body", "Body"),
            "state": issue.get("state", "OPEN"),
            "lastEditedAt": issue.get("lastEditedAt"),
            "labels": {"totalCount": len(labels), "nodes": labels},
            "comments": {
                "nodes": [{"fullDatabaseId": str(row.get("id", i)), "body": row["body"],
                           "createdAt": row.get("createdAt"),
                           "author": row.get("author")}
                          for i, row in enumerate(issue["comments"], 1)],
                "pageInfo": {"hasNextPage": index + 1 < len(issues), "endCursor": str(index)},
            },
        }
        pages.append({"data": {"repository": {"issue": row}}})
    return pages

# When baton works on itself, this suite runs inside a baton run (the verify hook, an agent's own
# check) and inherits what that run hands its children: the real runner log, the hooks and CI
# command, the telemetry context and the Claude cache switch (FORCE_PROMPT_CACHING_5M, which the dispatch
# tests assert absent from a child environment). Tests must never see those (#73, #74).
INHERITED = ('RUNNER_LOG', 'RUNNER_LOGS', 'RUNNER_LOG_LABEL', 'LOGS', 'VERIFY_TAG', 'VERIFY_ARTIFACTS', 'VERIFY_HOOK', 'GATE_HOOK',
             'CI_COMMAND', 'E2E_GATE', 'TRACEPARENT', 'TRACESTATE', 'FORCE_PROMPT_CACHING_5M')
INHERITED_PREFIXES = ('OTEL_', 'BATON_', 'CLAUDE_CODE_')
for _key in [k for k in os.environ if k in INHERITED or k.startswith(INHERITED_PREFIXES)]:
    del os.environ[_key]


def with_codex_probe_line(text, line):
    """TEXT with LINE (newline-terminated) inserted at the top of its [vendors.codex] table."""
    return text.replace("[vendors.codex]\n", f"[vendors.codex]\n{line}", 1)


# The fields of a second project's `[[repos]]` entry, shared by the tests that add one.
SHOP_REPO = '''[[repos]]
gh_repo = "acme/shop"
owner = "alice"
ci_fixable_checks = []
env_files = "~/shop-env"
secret_env_file = "~/shop-env/.secrets"
secret_env_keys = ["SHOP_API_KEY"]
tmp_prefixes = []
ci_command = "make check"
prompt_dir = ""
verify_hook = ""
e2e_hook = ""
gate_hook = ""
nightly_hook = ""
gate_target = ""
gate_option = ""
'''


def full_text(baseline=None, equal_caps=True):
    """The baseline config.example.toml with tests/fixtures/repo.toml as its one repository, so a test sees
    every [[repos]] feature; the baseline's own entry is only an example.

    EQUAL_CAPS gives Claude codex's cap (the example's is lower): without quota readings the higher
    cap wins, and most tests mean such vendors to tie, so that preference and pool order decide."""
    baseline = baseline if baseline is not None else (ROOT / 'config.example.toml').read_text()
    if equal_caps:
        baseline = baseline.replace('cap = 0.90\n', 'cap = 0.95\n', 1)
    head, rest = baseline.split('[[repos]]\n', 1)
    tail = rest[rest.index('\n[models]\n') + 1:]
    entry = (ROOT / 'tests/fixtures/repo.toml').read_text().split('[[repos]]\n', 1)[1]
    return head + '[[repos]]\n' + entry + '\n' + tail


def with_github_app(text, key_file, bot="baton-runner[bot]", extra=""):
    """TEXT with a `[github_app]` table naming KEY_FILE; EXTRA is more lines of that table."""
    return text + f'\n[github_app]\napp_id = 424242\nkey_file = "{key_file}"\nbot_login = "{bot}"\n{extra}'


def without_tier_tables(text):
    """TEXT without the baseline's `[models.routes.<role>_light|heavy]` tables, for a test that adds its own."""
    return re.sub(r'\[models\.routes\.\w+_(?:light|heavy)\]\n(?:(?!\[|\n#).*\n)*\n?', '', text)


# Hooks in it are relative to its own directory, like a deployed config's.
FULL = Path(tempfile.mkdtemp(prefix='baton-tests-')) / 'config.toml'
atexit.register(shutil.rmtree, FULL.parent, ignore_errors=True)
FULL.write_text(full_text())

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FAKE_GH"])
args = sys.argv[1:]
with open(root / "calls", "a") as f:
    f.write(json.dumps(args) + "\n")
def fails(name):
    return (root / f"{name}-fails").exists()
pr = json.loads((root / "pr.json").read_text())
if args[:2] == ["pr", "view"]:
    if fails("view") or (fails("relation-after-body-edit") and "--jq" not in args
                         and args[args.index("--json") + 1] == "headRefName,body"
                         and (root / "body-written").exists()):
        sys.exit(1)
    if "--jq" in args and args[args.index("--jq") + 1] == '.headRefName + " " + .author.login':
        print(pr["headRefName"] + " " + pr["author"]["login"])
    elif "--jq" in args:
        print(pr.get(args[args.index("--jq") + 1].lstrip("."), ""))
    else:
        print(json.dumps({k: pr[k] for k in args[args.index("--json") + 1].split(",") if k in pr}))
elif args[:2] == ["pr", "edit"] and "--body-file" not in args:
    sys.exit(1 if fails("label") else 0)
elif args[:2] == ["pr", "edit"]:
    if fails("edit-before-write"):
        sys.exit(1)
    source = args[args.index("--body-file") + 1]
    pr["body"] = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text()
    (root / "pr.json").write_text(json.dumps(pr))
    (root / "body-written").touch()
    if fails("edit"):
        sys.exit(1)   # also a write whose response was lost
elif args[:2] == ["pr", "checks"]:
    if "--watch" in args:
        watches = json.loads((root / "watches.json").read_text())
        rc, out = watches.pop(0) if watches else (1, "")
        (root / "watches.json").write_text(json.dumps(watches))
        print(out, end="")
        sys.exit(rc)
    print(json.dumps(pr.get("checks", [])))
    sys.exit(1)   # gh exits 1 on failed checks while still printing them
elif args[:2] == ["run", "view"]:
    key = args[2] + (f"/{args[args.index('--job') + 1]}" if "--job" in args else "")
    logs = pr.get("logs", {})
    if key not in logs:
        sys.exit(1)
    print(logs[key])
elif args[:2] == ["pr", "diff"]:
    print(pr.get("diff", ""), end="")
elif args[:2] == ["pr", "comment"]:
    if not fails("comment"):
        pr.setdefault("comments", []).append({"author": {"login": os.environ["OWNER"]}, "body": args[args.index("--body") + 1],
                                              "createdAt": "2026-10-27T10:%02d:00Z" % len(pr.get("comments", []))})
        (root / "pr.json").write_text(json.dumps(pr))
    sys.exit(1 if fails("comment") else 0)
elif args[:2] == ["pr", "list"]:
    print(len(pr.get("open_prs", [])) if "--jq" in args else json.dumps(pr.get("open_prs", [])))
elif args[:2] == ["pr", "update-branch"]:
    if fails("update-branch"):
        err = (root / "update-branch-stderr").read_text() if (root / "update-branch-stderr").exists() else "failed to update"
        print(err, file=sys.stderr)
        sys.exit(1)
    heads = pr.get("update_heads") or []
    if heads:
        pr["headRefOid"] = heads.pop(0)
        if "after_update_status" in pr:
            pr["mergeStateStatus"] = pr["after_update_status"]
        (root / "pr.json").write_text(json.dumps(pr))
    sys.exit(0)
elif args[:2] == ["pr", "merge"]:
    results = pr.get("merge_results")
    if isinstance(results, list) and results:
        rc = results.pop(0)
        if rc != 0:
            statuses = pr.get("merge_fail_status")
            if isinstance(statuses, list) and statuses:
                pr["mergeStateStatus"] = statuses.pop(0)
            elif isinstance(statuses, str):
                pr["mergeStateStatus"] = statuses
        else:
            pr["state"] = "MERGED"
            pr["mergeStateStatus"] = "UNKNOWN"
        (root / "pr.json").write_text(json.dumps(pr))
        sys.exit(rc)
    if fails("merge"):
        sys.exit(1)
    pr["state"] = "MERGED"
    (root / "pr.json").write_text(json.dumps(pr))
    sys.exit(0)
elif args[:1] == ["api"] and any(a.endswith("/files") for a in args):
    if fails("files"):
        sys.exit(1)
    for f in pr.get("files_api", []):
        print(f["filename"])
        if f.get("previous_filename"):
            print(f["previous_filename"])
elif args[:1] == ["api"] and "--slurp" in args and args[1].endswith(("/comments", "/reviews")):
    field = "reviews" if args[1].endswith("/reviews") else "comments" if "/issues/" in args[1] else "inline"
    if field == "comments" and fails("comments"):
        sys.exit(1)
    rows = pr.get(field, [])
    comments = [{**row, "id": row.get("id", i + 1), "user": row.get("user", row.get("author"))}
                for i, row in enumerate(rows)]
    pages = [comments[i:i+100] for i in range(0, len(comments), 100)] or [[]]
    # Without --paginate only the first page is visible, as on a real gh api --slurp.
    print(json.dumps(pages if "--paginate" in args else pages[:1]))
elif args[:1] == ["api"] and "--slurp" in args and "/pulls?" in args[1]:
    if fails("pulls"):
        sys.exit(1)
    branch = args[1].split("head=", 1)[1].split("&", 1)[0].split(":", 1)[-1]
    pulls = pr.get("pulls_api")
    if pulls is None:
        pulls = [{"number": p["number"], "state": p.get("state", "open"), "merged_at": p.get("merged_at"),
                  "base": {"ref": "main"}, "head": {"ref": p.get("headRefName", pr.get("headRefName", branch)),
                                                    "repo": {"full_name": os.environ["GH_REPO"]}}}
                 for p in pr.get("open_prs", [])]
    matched = [p for p in pulls if (p.get("head") or {}).get("ref") == branch]
    print(json.dumps([matched[i:i + 100] for i in range(0, len(matched), 100)] or [[]]))
elif args[:1] == ["api"] and args[1].endswith("/parent"):
    # pr["parents"] {issue: parent answer}: an issue it omits has no parent (HTTP 404); "parent_unreadable" fails it
    answer = pr.get("parents", {}).get(args[1].split("/")[-2])
    if pr.get("parent_unreadable"):
        print("gh: HTTP 503 unavailable", file=sys.stderr)
        sys.exit(1)
    if answer is None:
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(answer))
elif args[:1] == ["api"]:
    print(json.dumps(pr.get("inline", [])))
elif args[:2] == ["issue", "list"] and fails("issue-list"):
    print("gh: HTTP 503 unavailable" if fails("issue-list-transient") else "gh: bad request (HTTP 400)", file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["issue", "list"]:
    # A just-created issue is listed at once but not yet in the search index (#52).
    issues = [t if isinstance(t, dict) else {"title": t} for t in pr.get("open_issues", [])]
    if "--label" in args:
        want = args[args.index("--label") + 1]
        issues = [t for t in issues if want in (t.get("labels") or [])]
    named = lambda labels: [{"name": x} if isinstance(x, str) else x for x in labels]   # gh lists labels as objects
    print(json.dumps([{k: named(v) if k == "labels" else v for k, v in t.items() if k != "unindexed"} for t in issues
                      if not ("--search" in args and t.get("unindexed"))]))
elif args[:2] == ["issue", "view"] and "--jq" in args:
    print(pr.get("issues", {}).get(args[2], {}).get(args[args.index("--jq") + 1].lstrip("."), ""))
elif args[:2] == ["issue", "view"] and "title" in args[args.index("--json") + 1]:
    print(json.dumps(pr.get("issues", {}).get(args[2], {})))
elif args[:2] == ["issue", "view"] and fails("issue-view"):
    print("gh: HTTP 500", file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["issue", "view"] and fails("issue-body") and args[args.index("--json") + 1] == "body":
    print("gh: HTTP 500", file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["issue", "view"]:
    data ={"labels": [{"name": n} for n in pr.get("issue_labels", {}).get(args[2], [])]}
    if "state" in args[args.index("--json") + 1].split(","):
        data["state"] = pr.get("issues", {}).get(args[2], {}).get("state", "OPEN")
    if "body" in args[args.index("--json") + 1].split(","):
        data["body"] = pr.get("issues", {}).get(args[2], {}).get("body", "")
    if "comments" in args[args.index("--json") + 1].split(","):
        data["comments"] = pr.get("issues", {}).get(args[2], {}).get("comments", [])
    print(json.dumps(data))
elif args[:2] == ["issue", "comment"]:
    if fails("issue-comment"):
        if (root / "issue-comment-stderr").exists():
            print((root / "issue-comment-stderr").read_text(), file=sys.stderr, end="")
        sys.exit(1)
    sys.exit(0)
elif args[:2] == ["label", "create"]:
    name = args[2]
    labels = json.loads((root / "labels.json").read_text())
    if fails("label-create") or fails(f"label-create-{name}"):
        err = (root / "label-create-stderr").read_text() if (root / "label-create-stderr").exists() else f"failed to create label '{name}'"
        print(err, file=sys.stderr)
        sys.exit(1)
    if name in labels and "--force" not in args:
        print(f"label '{name}' already exists; use --force to recreate", file=sys.stderr)
        sys.exit(1)
    meta = pr.get("label_meta", {}).get(name, {})
    labels[name] = {"color": meta.get("color", "ededed"), "description": meta.get("description", "")}
    (root / "labels.json").write_text(json.dumps(labels))
    sys.exit(0)
elif args[:2] == ["issue", "create"]:
    if fails("issue-create"):
        err = (root / "issue-create-stderr").read_text() if (root / "issue-create-stderr").exists() else ""
        if err:
            print(err, file=sys.stderr, end="")
        sys.exit(1)
    requested = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
    labels = json.loads((root / "labels.json").read_text())
    for name in requested:
        if name not in labels:
            print(f"could not add label: '{name}' not found", file=sys.stderr)
            sys.exit(1)
    title = args[args.index("--title") + 1]
    body = args[args.index("--body") + 1] if "--body" in args else pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    created_path = root / "created-issues.jsonl"
    number = 900 + (len(created_path.read_text().splitlines()) if created_path.exists() else 0)
    record = {"title": title, "body": body, "labels": requested, "label": requested[0] if requested else ""}
    with open(created_path, "a") as f:
        f.write(json.dumps(record) + "\n")
    pr.setdefault("open_issues", []).append(
        {"number": number, "title": title, "labels": list(requested), "unindexed": True})
    (root / "pr.json").write_text(json.dumps(pr))
    print(f"https://github.com/owner/app/issues/{number}")
'''


DEFAULT_LABELS = (
    "ready-for-agent", "agent-wip", "ready-for-human", "needs-info", "agent-review", "agent-fix",
    "claude-found", "needs-triage", "follow-up",
)


class FakeGitHub:
    def __init__(self, root):
        self.root = root

    @property
    def pr(self):
        return json.loads((self.root / "pr.json").read_text())

    def set(self, **fields):
        (self.root / "pr.json").write_text(json.dumps({**self.pr, **fields}))

    def watches(self, *results):
        """The exit code and output of each `gh pr checks --watch`, in order."""
        (self.root / "watches.json").write_text(json.dumps(results))

    def fail(self, name, on=True):
        path = self.root / f"{name}-fails"
        path.touch() if on else path.unlink(missing_ok=True)

    def labels(self):
        return json.loads((self.root / "labels.json").read_text())

    def set_labels(self, *names, **meta):
        """Replace the label inventory; META maps a name to {color, description}."""
        inventory = {name: {"color": "ededed", "description": ""} for name in names}
        for name, info in meta.items():
            inventory[name] = {"color": info.get("color", "ededed"), "description": info.get("description", "")}
        (self.root / "labels.json").write_text(json.dumps(inventory))
        self.set(label_meta={**self.pr.get("label_meta", {}), **meta})

    def stderr(self, name, text):
        (self.root / f"{name}-stderr").write_text(text)

    def calls(self):
        path = self.root / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def created(self):
        """Successful `gh issue create` records: title, body, label, labels (possibly empty)."""
        path = self.root / "created-issues.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def gh(tmp_path, monkeypatch):
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, text in (("gh", FAKE_GH), ("timeout", '#!/bin/sh\nshift\nexec "$@"\n')):
        (stubs / name).write_text(text)
        (stubs / name).chmod((stubs / name).stat().st_mode | stat.S_IXUSR)
    root = tmp_path / "gh"
    root.mkdir()
    (root / "pr.json").write_text("{}")
    (root / "watches.json").write_text("[]")
    (root / "labels.json").write_text(json.dumps(
        {name: {"color": "ededed", "description": ""} for name in DEFAULT_LABELS}))
    for name in ("state", "ctx", "logs"):
        (tmp_path / name).mkdir()
    for name in ("STATE", "CTX", "LOGS"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("OWNER", "owner")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))   # no telegram.env: no network
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH", str(root))
    monkeypatch.setenv("GH_REPO", "owner/app")
    return FakeGitHub(root)


def sh(cwd, *cmd):
    import subprocess
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def git_with_identity(wt, *args):
    """`git -C WT ARGS` with a throwaway identity; returns its stripped stdout."""
    return sh(wt, "git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args)


def init_empty_repo(wt):
    """WT as a Git repository with one empty commit; returns that commit."""
    git_with_identity(wt, "init", "-q")
    git_with_identity(wt, "commit", "-q", "--allow-empty", "-m", "base")
    return git_with_identity(wt, "rev-parse", "HEAD")


def read_verify_records(path):
    """The lines of a verify-records.jsonl, each parsed strictly (a fragment fails the test)."""
    path = Path(path)
    return [json.loads(line) for line in path.read_text().split("\n") if line] if path.exists() else []


def push_other_commit(origin_url, clone, ref, parent=None):
    """Clone ORIGIN_URL to CLONE, commit a file named after the clone (on PARENT when given) and
    force-push it to REF, as another clone would; returns the commit SHA."""
    sh(clone.parent, "git", "clone", "-q", origin_url, str(clone))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        sh(clone, "git", "config", key, value)
    if parent:
        sh(clone, "git", "checkout", "-q", "--detach", parent)
    (clone / f"{clone.name}.txt").write_text(clone.name)
    sh(clone, "git", "add", "-A")
    sh(clone, "git", "commit", "-q", "-m", clone.name)
    sha = sh(clone, "git", "rev-parse", "HEAD")
    sh(clone, "git", "push", "-q", "-f", "origin", f"{sha}:{ref}")
    return sha


@pytest.fixture
def failed_restore(monkeypatch):
    """Fail dispatch's control verification after the agent runs and record subsequent Git calls."""
    import subprocess
    from types import SimpleNamespace
    from baton import agents, gitcontrol

    failure = SimpleNamespace(armed=False, detected=False, git=[], check="git controls not restored: config")
    real_matches, real_run = gitcontrol.matches, subprocess.run
    monkeypatch.setattr(agents, "preflight", lambda *a, **k: None)

    def matches(snapshot):
        if failure.armed:
            failure.detected = True
            return ["config"]
        return real_matches(snapshot)

    def run(args, *a, **k):
        if failure.detected and isinstance(args, (list, tuple)) and args[0] == "git":
            failure.git.append(args)
        return real_run(args, *a, **k)

    monkeypatch.setattr(gitcontrol, "matches", matches)
    monkeypatch.setattr(subprocess, "run", run)
    return failure


@pytest.fixture
def worktree(tmp_path):
    return make_worktree(tmp_path)


def make_worktree(tmp_path):
    """A bare origin with main, the runner's clone of it, and a PR branch worktree one commit
    ahead of origin/main (what a review reads)."""
    from types import SimpleNamespace
    origin, repo, wt = tmp_path / "origin.git", tmp_path / "repo", tmp_path / "worktrees" / "cursor-297"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(tmp_path, "git", "clone", "-q", str(origin), str(repo))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        sh(repo, "git", "config", key, value)
    sh(repo, "git", "checkout", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "base")
    sh(repo, "git", "push", "-q", "-u", "origin", "main")
    sh(repo, "git", "worktree", "add", "-q", "-b", "cursor/issue-297", str(wt), "origin/main")
    (wt / "b.txt").write_text("b\n")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "commit", "-q", "-m", "pr work")
    sh(wt, "git", "push", "-q", "-u", "origin", "cursor/issue-297")
    return SimpleNamespace(origin=origin, repo=repo, wt=wt, branch="cursor/issue-297")


@pytest.fixture(autouse=True, scope="session")
def git_template_without_sample_hooks(tmp_path_factory):
    """`git init` and `git clone` copy ~14 sample hooks into every repository; a test repo needs none.
    The template holds an empty hooks/ directory, which tests that write a hook rely on."""
    template = tmp_path_factory.mktemp("git-template")
    (template / "hooks").mkdir()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GIT_TEMPLATE_DIR", str(template))
        yield template


@pytest.fixture(autouse=True)
def process_time_zone_follows_TZ():
    """Call tzset() before the yield: the previous test's monkeypatch has restored TZ by now,
    whatever the fixture order. A call after the yield would run before that undo."""
    time.tzset()
    yield


@pytest.fixture(autouse=True)
def no_runner_credentials(monkeypatch, tmp_path_factory):
    """Tests can supply runner credentials explicitly, including files created under pytest's temp root.
    An ambient HOME or config may still name the runner's real credential files.
    """
    from baton import credentials
    for key in credentials.RUNNER_KEYS:
        monkeypatch.delenv(key, raising=False)

    root = tmp_path_factory.getbasetemp().resolve()
    load = credentials.load

    def isolated_load(path, keys, environ=None):
        if path is not None and not Path(path).resolve().is_relative_to(root):
            path = None
        return load(path, keys, environ)

    monkeypatch.setattr(credentials, "load", isolated_load)


@pytest.fixture(autouse=True)
def advisor_stops_are_no_one_way_door(monkeypatch):
    """A test of another behaviour reads no GitHub for the one-way-door rule (ADR 0032): the stop does not match.
    tests/test_one_way_door.py restores handoff.one_way_door."""
    from baton import handoff
    monkeypatch.setattr(handoff, "one_way_door", lambda *args, **kwargs: "")


@pytest.fixture(autouse=True)
def advisor_stops_read_no_episode(monkeypatch):
    """A test of another behaviour sends the caller's decision-point text alone: the episode block reads
    GitHub (ADR 0032). tests/test_episode.py restores episode.build."""
    from baton import episode
    monkeypatch.setattr(episode, "build", lambda env, *, focus, **kwargs: focus)


SYSTEM_TEMP = Path(tempfile.gettempdir())   # also holds FULL
LOG_ROOTS = None   # where a runner log may be written; None: pytest's base temp and SYSTEM_TEMP


class OutsideTempLog(BaseException):
    """A test tried to write a runner log outside the temp roots (#380). Not an Exception, so no
    handler in production code can swallow it."""


@pytest.fixture(autouse=True)
def runner_logs_stay_temporary(monkeypatch, tmp_path_factory):
    """Every in-process writer calls notify.append through the module, so none gets past this."""
    from baton import notify
    real, base = notify.append, tmp_path_factory.getbasetemp()

    def append(logs, line):
        roots = LOG_ROOTS if LOG_ROOTS is not None else (base, SYSTEM_TEMP)
        target = Path(str(logs)).resolve()
        if not any(target.is_relative_to(Path(root).resolve()) for root in roots):
            raise OutsideTempLog(f"runner log directory outside the test temp root: {logs}")
        real(logs, line)
    monkeypatch.setattr(notify, 'append', append)


_FULL_CONFIGS = {}


def _full_config(load, home):
    """The parsed FULL file, once per home and installed-layout switch: Config is frozen, so sharing it is safe."""
    # A removed tmp_path number is reused (retention policy "failed"), so `home` alone can repeat across tests.
    key = (str(home), os.environ.get('BATON_RELEASE', ''), str(FULL))
    if key not in _FULL_CONFIGS:
        _FULL_CONFIGS[key] = load(FULL, home=home)
    return _FULL_CONFIGS[key]


@pytest.fixture(autouse=True)
def typed_legacy_test_inputs(request, monkeypatch, tmp_path):
    """Port legacy test vectors at the test boundary, never in production loading.

    Existing regressions express overrides as Shell-era dictionaries. Convert those
    fixtures into typed dependencies while the assertions continue testing behavior.
    Without LOGS, the logs directory is the test's own, never the one under HOME (#380).
    """
    if request.path.name in (
        'test_config.py', 'test_initialization.py', 'test_bootstrap.py', 'test_repos.py', 'test_digest.py',
        'test_integrations.py', 'test_maintenance.py',
    ) or ('telemetry' in str(request.path) and request.path.name != 'test_task_hooks.py'):
        return
    from dataclasses import replace, fields
    from baton import session
    from baton.config import load, SECTIONS, Linear, RepoDirs, Telegram, repo_dirs
    from baton.initialization import Runtime
    original = session.resolve
    def resolve(value=None):
        if isinstance(value, session.Session):
            return value
        env = dict(os.environ)
        if value is not None:
            env.update(value)
        home = Path(env.get('HOME', str(Path.home())))
        config = _full_config(load, home)
        if 'LOGS' not in env:
            logs = tmp_path / 'default-logs'   # not 'logs': tests and `gh` make that one themselves
            logs.mkdir(exist_ok=True)
            config = replace(config, paths=replace(config.paths, logs=logs))
        sections = {}
        for name in (*SECTIONS, 'repo'):
            section = getattr(config, name) if name != 'repo' else config.repos[0]
            changes = {}
            for field in fields(section):
                key = field.name.upper()
                if key not in env:
                    continue
                raw = env[key]
                typ = field.type
                if typ is Path:
                    changes[field.name] = Path(raw)
                elif typ in (tuple[str, ...], tuple[Path, ...]):
                    parts = raw.splitlines() if key == 'CI_FIXABLE_CHECKS' else raw.split()
                    changes[field.name] = tuple(map(Path, parts)) if typ == tuple[Path,...] else tuple(parts)
                elif typ is bool:
                    changes[field.name] = raw == '1'
                elif typ in (int,float):
                    changes[field.name] = typ(raw or 0)
                else:
                    changes[field.name] = raw
            sections[name] = replace(section, **changes)
        pref = tuple((k[7:].lower(), tuple(v.split())) for k,v in env.items() if k.startswith('PREFER_'))
        repo = sections.pop('repo')
        # AUTO_MERGE names both switches; REPO_AUTO_MERGE sets only the repository's.
        if 'REPO_AUTO_MERGE' in env:
            repo = replace(repo, auto_merge=env['REPO_AUTO_MERGE'] == '1')
        if 'QUOTA_CAP_CLAUDE' in env:
            caps = dict(config.quota.caps)
            caps['claude'] = float(env['QUOTA_CAP_CLAUDE'])
            sections['quota'] = replace(sections['quota'], caps=tuple(caps.items()))
        if env.get('VENDOR_EXTRA') == '':
            vendors = tuple(v for v in config.vendors if v.quota != 'extra')
            sections['quota'] = replace(sections['quota'],
                                        vendor_pool=tuple(v.id for v in vendors if v.quota == 'pool'),
                                        vendor_extra=(), caps=tuple((v.id, v.cap) for v in vendors))
            config = replace(config, vendors=vendors)
        elif 'VENDOR_POOL' in env:
            pool = tuple(env['VENDOR_POOL'].split())
            keep = set(pool) | {v.id for v in config.vendors if v.quota == 'extra'}
            vendors = tuple(v for v in config.vendors if v.id in keep)
            vendor_pool = tuple(v.id for v in vendors if v.id in pool)
            vendor_extra = tuple(v.id for v in vendors if v.quota == 'extra')
            caps = tuple((v.id, v.cap) for v in vendors)
            sections['quota'] = replace(sections['quota'], vendor_pool=vendor_pool,
                                        vendor_extra=vendor_extra, caps=caps)
            config = replace(config, vendors=vendors)
        # Legacy vectors have Linear and Telegram configured, their files under HOME unless named.
        secrets = home / '.config/baton'
        linear = Linear(env_file=Path(env.get('LINEAR_ENV') or secrets / 'linear.env'), team_id='team',
                        project_id='project', label_id='label', assignee_id='assignee')
        telegram = Telegram(env_file=Path(env.get('TELEGRAM_ENV') or secrets / 'telegram.env'))
        config = replace(config, **sections, repos=(repo,), preferences=pref, linear=linear, telegram=telegram)
        # Legacy vectors name one directory per kind: the repository's and the runner's coincide.
        paths = config.paths
        dirs = RepoDirs(clone=Path(env['REPO_DIR']) if 'REPO_DIR' in env else repo_dirs(paths, repo).clone,
                        worktrees=paths.wt_root, state=paths.state, logs=paths.logs, ctx=paths.ctx,
                        scratch=paths.state / 'scratch')
        rt = Runtime(issue=env.get('ISSUE',''), pr=env.get('PR',''), round=env.get('ROUND',''),
                     fixed_by=env.get('FIXED_BY',''), shots_dir=env.get('CODEX_SHOTS_DIR',''),
                     telemetry_item=env.get('BATON_TELEMETRY_ITEM',''), chain=int(env.get('BATON_CHAIN') or 0))
        return session.Session(config, rt, env, home, env.get('MATT_SKILLS_DIR',''),
                               tuple(Path(v) for v in env.get('CODEX_CACHE_DIRS','').split()), repo, dirs)
    monkeypatch.setattr(session, 'resolve', resolve)


@pytest.fixture
def macos_unlink(monkeypatch):
    """`Path.unlink` on a real directory raises EPERM, as on macOS; Linux raises EISDIR (#281)."""
    real = Path.unlink

    def unlink(path, *args, **kwargs):
        try:
            directory = stat.S_ISDIR(path.lstat().st_mode)
        except OSError:
            directory = False
        if directory:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)


@pytest.fixture
def denied_unlink(monkeypatch):
    """Every `Path.unlink` is refused with EPERM, whatever is at the path."""
    def unlink(path, *args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
    monkeypatch.setattr(Path, "unlink", unlink)


@pytest.fixture
def child_token(monkeypatch):
    """A token only the bound session's child environment holds; the process env lacks it."""
    from baton import session
    opaque = "child-env-gh-token-secret"
    monkeypatch.delenv("GH_TOKEN", raising=False)
    current = session.resolve()
    current.tools["GH_TOKEN"] = opaque
    monkeypatch.setattr(session, "resolve", lambda value=None: current)
    return opaque


def watch_retirement(monkeypatch, state, pr):
    """For each removal of an existing review-pending-PR: was ready-label-pending-PR already there? (#265)"""
    seen, real = [], Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name == f"review-pending-{pr}" and path.exists():
            seen.append(path.with_name(f"ready-label-pending-{pr}").exists())
        return real(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)
    return seen


def quoted_request(header_issue, completion):
    """A description request that copies the live task header and quotes another task marker inline."""
    from baton.common import MARKER_PREFIX
    quote = f"the page shows `{MARKER_PREFIX}task issue=7 completion=complete -->` verbatim"
    header = f"{MARKER_PREFIX}task issue={header_issue} completion={completion} -->"
    return f"{header}\n\n## What changed\nCorrected text; {quote}.\n", quote


def assert_one_header_and_defanged_quote(body, quote, issue=419):
    """The canonical partial header for ISSUE is the only marker; the quote stays as defanged text."""
    from baton.common import MARKER_PREFIX, defang_markers
    assert body.count(MARKER_PREFIX) == 1
    assert body.startswith(f"{MARKER_PREFIX}task issue={issue} completion=partial -->\n\nRefs #{issue}\n")
    assert defang_markers(quote) in body and "issue=7" in body


def lines(*events):
    """A JSON-lines stream: dicts are dumped, strings are written as they are."""
    return "".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events)


def grok_stream(*texts, result=None, model="grok-4.7", session_id="grok-1"):
    """A `grok --output-format streaming-messages-json` stream with one assistant event per text; the
    result event repeats them unless `result` is given."""
    return lines({"type": "system", "subtype": "init", "model": model, "session_id": session_id},
                 {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "PROMPT"}]}},
                 *({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": t}]}}
                   for t in texts),
                 {"type": "result", "subtype": "success", "duration_ms": 262369, "is_error": False,
                  "result": "".join(texts) if result is None else result, "session_id": session_id,
                  "usage": {"input_tokens": 86, "output_tokens": 42941, "cache_read_input_tokens": 5119599,
                            "cache_creation_input_tokens": 187325}})


FAKE_GROK_STDIO = """#!{python}
import json, os, sys, time
if sys.argv[1:] != ["agent", "stdio"]:
    sys.exit(2)
mode = os.environ.get("FAKE_BILLING", "ok")
EXPECTED = [
    {{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {{"protocolVersion": 1, "clientCapabilities": {{
        "fs": {{"readTextFile": True, "writeTextFile": True}}, "terminal": True}}}}}},
    {{"jsonrpc": "2.0", "id": 2, "method": "_x.ai/billing", "params": {{}}}},
]
CONFIG = {{"creditUsagePercent": 94.0, "currentPeriod": {{
    "type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-12-04T07:18:09.902+00:00",
    "end": "2026-12-11T07:18:09.902+00:00"}}, "isUnifiedBillingUser": True}}
def answer(number, **body):
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": number, **body}}) + "\\n")
    sys.stdout.flush()
for index, line in enumerate(sys.stdin):
    request = json.loads(line)
    if index >= len(EXPECTED) or request != EXPECTED[index]:
        answer(request.get("id"), error={{"code": -32601, "message": "Method not found"}})
    elif index == 0:
        answer(1, result={{"protocolVersion": 1, "agentCapabilities": {{}}}})
    elif mode == "logged_out":
        answer(2, error={{"code": -32000, "message": "Authentication required"}})
    elif mode == "not_found":
        answer(2, error={{"code": -32601, "message": "Method not found"}})
    elif mode == "missing":
        answer(2, result={{"config": {{}}, "subscription_tier": "SuperGrok"}})
    elif mode == "hang":
        time.sleep(60)
    else:
        answer(2, result={{"config": CONFIG, "subscription_tier": "SuperGrok"}})
        break
"""


@pytest.fixture
def fake_billing(tmp_path, monkeypatch):
    """A `grok` first on PATH that speaks only the documented `grok agent stdio` billing exchange.
    Call it with a mode: ok, logged_out, not_found, missing or hang."""
    import sys
    directory = tmp_path / "fake-grok-bin"
    directory.mkdir()
    (directory / "grok").write_text(FAKE_GROK_STDIO.format(python=sys.executable))
    (directory / "grok").chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")

    def mode(name):
        monkeypatch.setenv("FAKE_BILLING", name)
    return mode


def fake_agent_run(monkeypatch, answer):
    """Replace `baton.agents.run` (#897); returns the function it replaced.

    ANSWER(request, real) gives the run's result, or raises. REAL() runs the replaced function with the
    arguments this call got. The replacement accepts whatever arguments the real function takes, so a new
    parameter on `agents.run` breaks no test that only meant to stand in for an agent run."""
    from baton import agents

    replaced = agents.run

    def run(request, *args, **kwargs):
        return answer(request, lambda: replaced(request, *args, **kwargs))

    monkeypatch.setattr(agents, "run", run)
    return replaced


def flaky_gh(monkeypatch, pr_helpers, clock, hits, match, until=1_060):
    """Fail each `gh` call `match(args)` accepts with a 503 until `clock["now"]` reaches UNTIL.

    Patches `pr_helpers.call` and notes the clock of each matching call in HITS."""
    import subprocess
    call = pr_helpers.call

    def flaky(*args, input=None, limit=None):
        if match(args):
            hits.append(clock["now"])
            if clock["now"] < until:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(pr_helpers, "call", flaky)


def gh_outage(monkeypatch, pr_helpers, match, until=1_060):
    """A GitHub whose matching calls answer 503 until the clock reaches UNTIL; returns (clock, hits).

    Also freezes `handoff.clock` on that clock and skips the retry sleeps."""
    from baton import handoff

    clock, hits = {"now": 1_000}, []
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(pr_helpers, "sleep", lambda *_: None)
    flaky_gh(monkeypatch, pr_helpers, clock, hits, match, until)
    return clock, hits


def push_outage(monkeypatch, module, until=1_060):
    """A clock and a push in MODULE transiently refused until the clock reaches UNTIL.

    Freezes `handoff.clock`; returns (clock, pushes), pushes noting the clock of each push."""
    from baton import common, handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    pushes, real = [], common.push

    def flaky(wt, ref, *, upstream=False, signoff=False):
        pushes.append(clock["now"])
        if clock["now"] < until:
            return common.PushResult(False, transient=True, detail="connection refused")
        return real(wt, ref, upstream=upstream, signoff=signoff)

    monkeypatch.setattr(module, "push", flaky)
    return clock, pushes


@pytest.fixture(autouse=True)
def no_rate_limit_probe(request, monkeypatch):
    """Telemetry tests stay offline: the rate-limit probe never reaches the network. A test that
    wants an answer patches `subprocess.run` itself, over this."""
    if "telemetry" not in Path(str(request.node.path)).parts:
        return
    import subprocess
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if list(cmd)[-2:] == ["api", "rate_limit"]:
            raise OSError("rate-limit probe is stubbed out in tests")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
