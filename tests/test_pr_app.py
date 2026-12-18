"""Runner `gh` calls use the GitHub App installation token of their target repository (#883, ADR 0047).

A fake `gh` on PATH records the arguments and variables it got, a fake `timeout` the limit it was given,
and a fake AppTokens the mints. Ambient credentials are present in every test and must never be used."""
from conftest import runner_log
from dataclasses import replace
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from baton import closing_check, eligibility, github_app, merge, notify, pr, serve, session, spec
from baton.config import GitHubApp, load
from test_serve import APP as REPO_APP, SHOP_ as REPO_SHOP, World

APP = GitHubApp(app_id=1, key_file=Path("/nonexistent/key.pem"), bot_login="baton[bot]")
GH = f"""#!{sys.executable}
import json, os, sys
log, replies = os.environ["FAKE_LOG"], os.environ["FAKE_REPLIES"]
config = os.environ.get("GH_CONFIG_DIR", "")
seen = {{name: os.environ.get(name) for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST", "GH_CONFIG_DIR")}}
seen["config_files"] = sorted(os.listdir(config)) if os.path.isdir(config) else None
with open(log, "a") as out:
    out.write(json.dumps({{"kind": "gh", "args": sys.argv[1:], **seen}}) + "\\n")
text, rows = " ".join(sys.argv[1:]), json.load(open(replies))
for row in rows:
    if row["match"] in text and row.get("times", 10**9) > 0:
        row["times"] = row.get("times", 10**9) - 1
        json.dump(rows, open(replies, "w"))
        sys.stdout.write(row.get("out", ""))
        sys.stderr.write(row.get("err", ""))
        sys.exit(row.get("code", 0))
"""
TIMEOUT = f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["-s", "KILL"]:
    args = args[2:]
with open(os.environ["FAKE_LOG"], "a") as out:
    out.write(json.dumps({{"kind": "timeout", "limit": args[0]}}) + "\\n")
os.execvp(args[1], args[1:])
"""


class Mint:
    """The fake AppTokens, shared by every instance a test makes: its mints, drops and behaviour."""

    def __init__(self):
        self.mints, self.drops, self.deadlines = [], [], []
        self.failure, self.delay, self.ignores_deadline, self.count = None, 0, False, 0

    def tokens(self):
        mint = self

        class FakeTokens:
            def __init__(self, app_id, key_file, installation_id=None):
                self.cache = {}

            def drop(self, repo):
                self.cache.pop(repo, None)
                mint.drops.append(repo)

            def token(self, repo, deadline):
                if repo in self.cache:
                    return self.cache[repo]
                mint.mints.append(repo)
                mint.deadlines.append(deadline - time.monotonic())
                time.sleep(mint.delay)
                if mint.failure or (time.monotonic() >= deadline and not mint.ignores_deadline):
                    raise github_app.GitHubAppError(
                        f"GitHub App token for {repo}: {mint.failure or 'deadline passed'}; key file k", 404)
                mint.count += 1
                self.cache[repo] = f"app-{repo.replace('/', '-')}-{mint.count}"
                return self.cache[repo]
        return FakeTokens


class Fake:
    def __init__(self, tmp_path):
        self.log, self.rows, self.mint = tmp_path / "fake.log", tmp_path / "replies.json", Mint()
        self.reply()

    def reply(self, *rows):
        self.rows.write_text(json.dumps(list(rows)))

    def records(self, kind="gh"):
        lines = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [line for line in lines if line["kind"] == kind]

    def runs(self, match=""):
        return [run for run in self.records() if match in " ".join(run["args"])]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """An App configured on the bound session; ambient credentials, a stored login and a conflicting host
    present; `gh` and `timeout` faked."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, text in (("gh", GH), ("timeout", TIMEOUT)):
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    ambient = tmp_path / "ambient-gh"
    ambient.mkdir()
    (ambient / "hosts.yml").write_text("github.com:\n  oauth_token: stored\n")
    monkeypatch.setenv("PATH", f"{stubs}:{__import__('os').environ['PATH']}")
    for name, value in (("GH_TOKEN", "ambient-token"), ("GITHUB_TOKEN", "ambient-github"),
                        ("GH_ENTERPRISE_TOKEN", "ambient-enterprise"), ("GH_HOST", "example.ghe.test"),
                        ("GH_CONFIG_DIR", str(ambient)), ("FAKE_LOG", str(tmp_path / "fake.log")),
                        ("FAKE_REPLIES", str(tmp_path / "replies.json"))):
        monkeypatch.setenv(name, value)
    world = Fake(tmp_path)
    monkeypatch.setattr(github_app, "AppTokens", world.mint.tokens())
    monkeypatch.setattr(pr, "_tokens", {})
    monkeypatch.setattr(pr, "_reported", set())
    monkeypatch.setattr(pr, "sleep", lambda _: None)
    base = session.resolve()
    world.session = replace(base, config=replace(base.config, github_app=APP))
    world.ambient = ambient
    monkeypatch.setattr(session, "bound", lambda: world.session)
    resolve = session.resolve
    monkeypatch.setattr(session, "resolve", lambda value=None: world.session if value is None else resolve(value))
    return world


def only_the_app_token(run, repo):
    assert run["GH_TOKEN"].startswith(f"app-{repo.replace('/', '-')}-")
    assert run["GITHUB_TOKEN"] is None and run["GH_ENTERPRISE_TOKEN"] is None
    assert run["GH_HOST"] == "github.com"
    assert run["config_files"] == [] and not run["GH_CONFIG_DIR"].endswith("ambient-gh")


@pytest.mark.parametrize("args, repo", [
    (("pr", "view", "3", "-R", "o/a", "--json", "state"), "o/a"),
    (("pr", "view", "3", "--repo", "o/a"), "o/a"),
    (("api", "repos/o/b/pulls/3/files"), "o/b"),
    (("api", "/repos/o/b/issues/3"), "o/b"),
    (("api", "graphql", "-f", "query=q", "-f", "owner=o", "-f", "name=c", "-F", "issue=3"), "o/c"),
    (("api", "graphql", "--paginate", "-f", "query=q", "-f", "owner=o", "-f", "repo=d"), "o/d"),
])
def test_a_call_runs_with_the_token_of_the_repository_its_arguments_name(fake, args, repo):
    assert pr.gh(*args).returncode == 0
    (run,) = fake.runs()
    only_the_app_token(run, repo)
    assert fake.mint.mints == [repo]


def test_two_repositories_get_one_repository_limited_mint_each_and_never_each_other_s_token(fake):
    for repo in ("o/a", "o/b", "o/a", "o/b"):
        pr.gh("issue", "view", "1", "-R", repo)
    assert fake.mint.mints == ["o/a", "o/b"]
    assert [run["GH_TOKEN"] for run in fake.runs()] == ["app-o-a-1", "app-o-b-2", "app-o-a-1", "app-o-b-2"]


@pytest.mark.parametrize("args", [("api", "user"), ("api", "graphql", "-f", "owner=o"), ("repo", "list"),
                                  ("api", "graphql", "-f", "name=a")])
def test_a_call_with_no_readable_target_starts_no_gh_and_is_a_mint_failure(fake, args):
    result = pr.gh(*args)
    assert pr.mint_failed(result) and result.returncode != 0 and not pr.transient(result)
    assert fake.runs() == [] and fake.mint.mints == []


def test_a_mint_failure_cannot_send_telegram_using_host_credentials(fake, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "post", lambda *args, **kwargs: sent.append(args) or True)
    with tempfile.TemporaryDirectory(prefix="baton-host-credentials-") as directory:
        host_file = Path(directory) / "telegram.env"
        host_file.write_text("TELEGRAM_BOT_TOKEN=host-token\nTELEGRAM_CHAT_ID=42\n")
        host_file.chmod(0o600)
        telegram = replace(fake.session.config.telegram, env_file=host_file)
        fake.session = replace(fake.session, config=replace(fake.session.config, telegram=telegram))
        result = pr.gh("api", "user")
    assert pr.mint_failed(result) and fake.runs() == []
    assert "the gh arguments name no repository" in runner_log(fake.session.config.paths.logs)
    assert sent == []


def test_the_direct_single_shot_read_of_a_spec_issue_uses_its_repository_s_token(fake):
    env = replace(fake.session, repo=replace(fake.session.repo, gh_repo="o/z"))
    spec.read_issue(env, 9, once=True)
    (run,) = fake.runs()
    only_the_app_token(run, "o/z")


def test_a_graphql_call_for_another_repository_than_the_session_s_gets_its_own_token(fake):
    pr.gh("api", "graphql", "-f", "owner=o", "-f", "name=elsewhere")
    assert fake.mint.mints == ["o/elsewhere"] and fake.mint.mints != [fake.session.repo.gh_repo]


def test_the_host_is_github_com_even_when_a_repository_s_env_names_another(fake, monkeypatch):
    monkeypatch.delenv("GH_HOST")
    config = fake.session.config
    repo = replace(config.repos[0], env={"GH_HOST": "repo.ghe.test"})
    created = session.create(replace(config, repos=(repo,)), dict(os.environ))
    assert created.tools["GH_HOST"] == "repo.ghe.test"
    fake.session = replace(created, tools={**created.tools, **{k: v for k, v in os.environ.items() if k == "PATH" or k.startswith("FAKE_")}})
    pr.gh("api", "repos/o/a/issues")
    pr.gh("api", "graphql", "-f", "owner=o", "-f", "name=a")
    assert [run["GH_HOST"] for run in fake.runs()] == ["github.com", "github.com"]


def test_without_an_app_the_call_is_untouched(fake, monkeypatch):
    fake.session = replace(fake.session, config=replace(fake.session.config, github_app=None))
    pr.gh("api", "user")
    (run,) = fake.runs()
    assert run["GH_TOKEN"] == "ambient-token" and run["GH_HOST"] == "example.ghe.test" and not fake.mint.mints


def test_a_listing_runs_every_call_on_its_own_repository_s_token(fake):
    config = replace(fake.session.config, github_app=APP)
    names = [repo.gh_repo for repo in config.repos]
    eligibility.list_due(config, names)
    assert fake.runs()
    for run in fake.runs():
        only_the_app_token(run, pr.target_repository(tuple(run["args"])))
    assert set(fake.mint.mints) == {name for name in names if fake.runs(f"-R {name}") or fake.runs(f"repos/{name}")}


def test_a_supervisor_lists_with_the_app_of_the_config_it_last_read(fake, tmp_path):
    holder = [None]
    (tmp_path / "serve").mkdir()
    world = World(tmp_path / "serve")
    supervisor = world.supervisor
    supervisor.load = lambda path: replace(load(path), github_app=holder[0])
    supervisor.list_repos = lambda config, names, **kwargs: eligibility.list_due(config, names, **kwargs)

    def tokens_of_a_schedule():
        before = len(fake.runs())
        supervisor.children, supervisor.eligible, world.children = {}, {}, []
        assert supervisor.read_config()
        supervisor.schedule()
        return {run["GH_TOKEN"] for run in fake.runs()[before:]}
    assert tokens_of_a_schedule() == {"ambient-token"}   # the bound session has an App, the config none
    holder[0] = APP
    after_reload = tokens_of_a_schedule()
    assert after_reload and all(token.startswith("app-") for token in after_reload)
    holder[0] = None
    assert tokens_of_a_schedule() == {"ambient-token"}


def test_a_401_mints_a_new_token_and_retries_once(fake):
    fake.reply({"match": "repos/o/a", "code": 1, "err": "gh: HTTP 401: Bad credentials", "times": 1},
               {"match": "repos/o/a", "out": "{}"})
    result = pr.gh("api", "repos/o/a/issues")
    assert result.returncode == 0 and fake.mint.drops == ["o/a"]
    assert [run["GH_TOKEN"] for run in fake.runs()] == ["app-o-a-1", "app-o-a-2"]


def test_a_second_401_fails_the_step(fake):
    fake.reply({"match": "repos/o/a", "code": 1, "err": "gh: HTTP 401: Bad credentials"})
    assert pr.gh("api", "repos/o/a/issues").returncode == 1
    assert len(fake.runs()) == 2 and fake.mint.drops == ["o/a"]


COMMENT = ("issue", "comment", "3", "-R", "o/a", "--body", "hello")
REJECTED = {"match": "issue comment", "code": 1, "err": "gh: HTTP 401: Bad credentials"}


def test_a_comment_that_landed_before_its_401_is_found_with_the_refreshed_token_and_not_replayed(fake):
    fake.reply(REJECTED, {"match": "issue view", "out": json.dumps({"comments": [{"body": "hello"}]})})
    until = time.time() + 50
    fake.session = replace(fake.session, config=replace(fake.session.config, github_app=None))
    assert pr.gh(*COMMENT, until=until, app=APP).returncode == 0
    assert len(fake.runs("issue comment")) == 1
    (view,) = fake.runs("issue view")
    assert view["GH_TOKEN"] == "app-o-a-2"
    limits = [float(r["limit"]) for r in fake.records("timeout")]
    assert len(limits) == 2 and limits[-1] <= until - time.time() + 0.5


def test_a_write_naming_its_repository_with_long_repo_is_reconciled_after_a_401(fake):
    args = ("issue", "comment", "3", "--repo", "o/a", "--body", "hello")
    fake.reply(REJECTED, {"match": "issue view", "out": json.dumps({"comments": [{"body": "hello"}]})})
    assert pr.gh(*args).returncode == 0
    assert len(fake.runs("issue comment")) == 1 and fake.mint.drops == ["o/a"]


def test_a_failure_that_only_mentions_401_is_not_a_credential_rejection(fake):
    fake.reply({"match": "pr checks", "code": 1, "err": "no checks reported on agent-401, see #401"})
    assert pr.gh("pr", "checks", "401", "-R", "o/a").returncode == 1
    assert len(fake.runs()) == 1 and fake.mint.drops == []


def test_an_inconclusive_lookup_after_a_401_returns_the_failure_without_a_replay(fake):
    fake.reply(REJECTED, {"match": "issue view", "code": 1, "err": "boom"})
    assert pr.gh(*COMMENT).returncode == 1
    assert len(fake.runs("issue comment")) == 1


def test_a_comment_that_confirmably_did_not_land_is_replayed_once_with_the_new_token(fake):
    fake.reply({**REJECTED, "times": 1}, {"match": "issue view", "out": json.dumps({"comments": []})})
    assert pr.gh(*COMMENT).returncode == 0
    assert [run["GH_TOKEN"] for run in fake.runs("issue comment")] == ["app-o-a-1", "app-o-a-2"]


def test_a_callers_reconcile_runs_with_the_refreshed_token(fake):
    fake.reply({**REJECTED, "times": 1})
    states = []

    def reconcile():
        states.append(pr.gh("issue", "view", "3", "-R", "o/a"))
        return "landed"
    assert pr.gh(*COMMENT, reconcile=reconcile).returncode == 0
    assert states and fake.runs("issue view")[0]["GH_TOKEN"] == "app-o-a-2" and len(fake.runs("issue comment")) == 1


def test_the_closing_summary_with_a_401_is_posted_once(fake, monkeypatch):
    real = pr.gh
    monkeypatch.setattr(pr, "gh", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 0, json.dumps({"login": "baton[bot]"}), "") if args == ("api", "user") else real(*args, **kwargs))
    fake.reply(REJECTED, {"match": "/events", "out": "[[]]"}, {"match": "/comments", "out": "[[]]"})
    rows = [{"repo": "o/a", "number": 6, "title": "t", "state_reason": "completed", "prs": []}]
    with pytest.raises(Exception) as deferred:
        no_app = SimpleNamespace(owner="o", config=SimpleNamespace(github_app=None))
        closing_check.close(SimpleNamespace(gh_repo="o/a", env=no_app), "5", "SPEC: close completed", "done", rows, "claude", "m")
    assert type(deferred.value).__name__ == "Deferred" and len(fake.runs("issue comment")) == 1


def test_the_conditional_branch_update_with_a_401_is_not_replayed(fake):
    merger = object.__new__(merge.Merger)
    merger.repo, merger.pr = "o/a", 7
    merger.save_update, merger.read_head = lambda record: None, lambda deadline: None
    fake.reply({"match": "update-branch", "code": 1, "err": "gh: HTTP 401: Bad credentials"})
    result = merger.pinned_update("a" * 40, "b" * 40, "c" * 40, 0)
    assert result["ok"] is False and len(fake.runs("update-branch")) == 1


@pytest.mark.parametrize("limit, full", [(10, 10), ("45m", 2700)])
def test_a_slow_mint_leaves_gh_only_the_rest_of_a_limit(fake, limit, full):
    fake.mint.delay = 0.3
    assert pr.gh("api", "repos/o/a/issues", limit=limit).returncode == 0
    (shrunk,) = fake.records("timeout")
    assert full - 1 < float(shrunk["limit"]) <= full - 0.3


def test_a_slow_mint_leaves_gh_only_the_rest_of_an_until(fake):
    fake.mint.delay = 0.3
    until = time.time() + 20
    assert pr.gh("api", "repos/o/a/issues", until=until).returncode == 0
    (shrunk,) = fake.records("timeout")
    assert 19 < float(shrunk["limit"]) <= 19.71


@pytest.mark.parametrize("ignores_deadline", [False, True])
def test_a_mint_that_uses_the_whole_budget_starts_no_gh(fake, ignores_deadline):
    fake.mint.delay, fake.mint.ignores_deadline = 0.3, ignores_deadline
    result = pr.gh("api", "repos/o/a/issues", limit=0.2)
    assert result.returncode != 0 and fake.runs() == []
    assert pr.mint_failed(result) is (not ignores_deadline) and (ignores_deadline is False or result.returncode == 124)


@pytest.mark.parametrize("ignores_deadline", [False, True])
def test_a_mint_that_uses_the_whole_until_starts_no_gh(fake, ignores_deadline):
    fake.mint.delay, fake.mint.ignores_deadline = 0.3, ignores_deadline
    result = pr.gh("api", "repos/o/a/issues", until=time.time() + 0.2)
    assert result.returncode != 0 and fake.runs() == []
    assert pr.mint_failed(result) is (not ignores_deadline) and (ignores_deadline is False or result.returncode == 124)


def test_a_call_with_no_limit_and_no_until_still_has_a_finite_mint_deadline(fake):
    pr.gh("api", "repos/o/a/issues")
    (left,) = fake.mint.deadlines
    assert 29 < left <= pr.MINT_LIMIT


def test_an_until_already_passed_mints_nothing_and_runs_no_gh(fake):
    result = pr.gh("api", "repos/o/a/issues", until=time.time() - 1)
    assert result.returncode == 124 and fake.mint.mints == [] and fake.runs() == []


def test_a_mint_failure_in_a_tick_starts_no_gh_logs_the_repository_and_reason_and_notifies(fake, monkeypatch):
    fake.mint.failure = "installation lookup rejected"
    sent = []
    monkeypatch.setattr(notify, "deliver", lambda *args, **kwargs: sent.append(args))
    slept = []
    monkeypatch.setattr(pr, "sleep", slept.append)
    result = pr.gh("api", "repos/o/a/issues")
    assert pr.mint_failed(result) and fake.runs() == [] and slept == []
    log = runner_log(session.resolve().config.paths.logs)
    assert "o/a" in log and "installation lookup rejected" in log
    assert len(sent) == 1 and "o/a" in str(sent)


def test_a_failed_mint_never_reads_as_no_parent(fake):
    fake.mint.failure = "installation lookup returned HTTP 404"
    assert eligibility.inherited_now("o/a", 5, "owner") is None


def test_a_mint_failure_in_serve_is_journaled_and_alerted_once_without_waiting_for_the_notifier(fake, tmp_path):
    fake.mint.failure = "installation lookup rejected"
    release, sent = threading.Event(), []
    (tmp_path / "serve").mkdir()
    world = World(tmp_path / "serve")
    world.supervisor.notifier = lambda *message: (release.wait(10), sent.append(message))
    world.supervisor.load = lambda path: replace(load(path), github_app=APP)
    world.supervisor.list_repos = lambda config, names, **kwargs: eligibility.list_due(config, names, **kwargs)
    assert world.supervisor.read_config()
    started = time.monotonic()
    world.supervisor.schedule()
    assert time.monotonic() - started < 5 and fake.runs() == []
    release.set()
    world.supervisor.outbox.join()
    assert sorted(message[0] for message in sent) == sorted([REPO_APP, REPO_SHOP])
    assert all("installation lookup rejected" in message[2] for message in sent)
    assert f"{REPO_APP}: GitHub App token failed: " in world.log()


def test_serve_alerts_a_repository_and_reason_again_only_after_a_mint_for_it_worked(tmp_path):
    world = World(tmp_path)
    supervisor, queued = world.supervisor, []
    supervisor.notify = lambda *message: queued.append(message)
    for reason in ("nope", "nope", "again"):
        supervisor.mint_failure("o/a", reason)
    assert [message[2] for message in queued] == ["o/a: nope", "o/a: again"]
    supervisor.mint_failure("o/a", None)
    supervisor.mint_failure("o/a", "nope")
    assert len(queued) == 3
