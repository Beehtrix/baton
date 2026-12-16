"""Vendor policy tests; the shell test only checks runner wiring."""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO

from baton import agents, common, config, vendors
from conftest import full_text, in_flight
from test_adapter_capabilities import with_stub

NOW = 1_793_000_000
POOL = ["claude", "codex"]
LONG_REST = 2 * 86400   # past same_vendor_wait_max_minutes: same-vendor review may run (ADR 0002)


def branch_repo(parent, branch):
    """(path, git) of a temporary repository with one base commit as origin/main and BRANCH checked out."""
    repo = Path(parent, "repo")
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                               "-c", "user.email=test@example.com", *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q", "-b", "main")
    (repo / "base").write_text("base\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-qb", branch)
    return repo, git


class VendorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"QUOTA_CAP_CLAUDE": "0.70", "QUOTA_CAP_CODEX": "0.95",
                                        "QUOTA_FIVE_HOUR_MAX": "0.90", "QUOTA_STALE_MINUTES": "30"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_an_ineligible_vendor_is_never_picked_and_the_static_check_agrees(self):
        live = lambda ineligible: vendors.pick(self.state, POOL, "dev", POOL, "codex", "", (), "contrib",
                                               now=NOW, ineligible=ineligible)
        self.assertEqual(live(())[1], 0)
        self.assertEqual(live(("codex",))[0]["vendor"], "claude")
        self.assertEqual(vendors.static_candidates("dev", POOL, ("codex",)), ["claude"])
        result, rc = live(("codex", "claude"))
        self.assertEqual(rc, 75)
        self.assertEqual(vendors.static_candidates("dev", POOL, ("codex", "claude")), [])

    def snap(self, vendor, week, five=0):
        Path(self.state, f"quota-{vendor}.json").write_text(json.dumps({
            "observed_at": NOW,
            "windows": {"seven_day": {"used": week, "resets_at": NOW + 302400, "observed_at": NOW},
                        "five_hour": {"used": five, "resets_at": NOW + 3600, "observed_at": NOW}}}))

    def pick(self, by="pool", current="", pr="", exclude=(), candidates=None):
        return vendors.pick(self.state, POOL, "review", candidates or
                            (POOL if by == "pool" else [*POOL, "grok"]),
                            current, pr, exclude, by, now=NOW)

    def test_pool_keep_switch_cooldown_and_quota_limits(self):
        # No readings: codex's higher cap gives it the higher rate, yet the current vendor stays.
        self.assertEqual(self.pick()[0]["vendor"], "codex")
        self.assertEqual(self.pick(current="claude")[0]["vendor"], "claude")
        Path(self.state, "codex-cooldown-until").write_text(str(NOW + 3600))
        self.assertEqual(self.pick(current="codex")[0]["vendor"], "claude")
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + 3600))
        result, rc = self.pick()
        self.assertEqual(rc, 75)
        self.assertEqual(result["reason"],
                         f"no vendor can run now; claude: cooldown until epoch {NOW + 3600}; "
                         f"codex: cooldown until epoch {NOW + 3600}")
        Path(self.state, "claude-cooldown-until").unlink()
        Path(self.state, "codex-cooldown-until").unlink()
        self.snap("claude", 0.70)
        self.assertEqual(self.pick()[0]["vendor"], "codex")
        self.snap("codex", 0.95)
        result, rc = self.pick()
        self.assertEqual(rc, 75)
        self.assertIn("quota limits: claude=blocked(week 70% >= cap 70%)", result["reason"])

    def test_rate_pick_defers_with_lends_slot_when_final_ranking_blocks_every_candidate(self):
        real_pick = vendors._quota_pick

        def block_final(state, candidates, now, current=None, prefer=()):
            if len(candidates) > 1:
                self.snap("claude", 0.70)
                self.snap("codex", 0.95)
            return real_pick(state, candidates, now, current, prefer)

        with patch.object(vendors, "_quota_pick", side_effect=block_final):
            result, rc = self.pick(by="rate", candidates=["claude", "codex"])
        self.assertEqual((rc, result["vendor"], result["lends_slot"]), (75, "", True))
        self.assertIn("quota limits: claude=blocked(week 70% >= cap 70%)", result["reason"])
        self.assertIn("codex=blocked(week 95% >= cap 95%)", result["reason"])

    def test_a_vendor_with_a_run_in_flight_is_still_picked(self):
        with in_flight(self.state, 'claude'):
            result, rc = self.pick(current='claude')
            self.assertEqual((result['vendor'], rc, result['blocked']), ('claude', 0, {}))

    def test_a_run_in_flight_overshoots_until_the_snapshot_reaches_a_cap(self):
        # #299: admission is a check at pick time; nothing is reserved for runs in flight.
        with in_flight(self.state, 'claude'):
            self.snap("claude", 0.69, five=0.89)
            self.assertEqual(self.pick(by="contrib", candidates=["claude"])[0]["vendor"], "claude")
            for week, five in ((0.70, 0.0), (0.0, 0.90)):
                self.snap("claude", week, five)
                result, rc = self.pick(by="contrib", candidates=["claude"])
                self.assertEqual((rc, result["vendor"]), (75, ""))

    def test_cli_json_exit_codes(self):
        with patch.dict(os.environ, {"STATE": str(self.state), "VENDOR_POOL": "claude codex"}):
            output = StringIO()
            with redirect_stdout(output):
                rc = vendors.main(["pick", "--role", "dev", "claude", "codex"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(output.getvalue())["vendor"], "claude")
            for vendor in POOL:
                Path(self.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 3600))
            output = StringIO()
            with redirect_stdout(output):
                rc = vendors.main(["pick", "--role", "dev", "claude", "codex"])
            self.assertEqual(rc, 75)
            self.assertEqual(json.loads(output.getvalue())["vendor"], "")
        for vendor in POOL:
            Path(self.state, f"{vendor}-cooldown-until").unlink()

    def test_a_malformed_vendor_file_keeps_current_ranks_on_pace_and_has_no_quota_error(self):
        Path(self.state, "quota-claude.json").write_text(json.dumps({"windows": {
            "five_hour": {"used": 0.0, "resets_at": NOW + 3600, "observed_at": NOW},
            "seven_day": {"used": 0.1, "resets_at": float("nan")}}}))
        result, rc = self.pick(current="codex")
        self.assertEqual((result["vendor"], rc), ("codex", 0))
        self.assertNotIn("quota_error", result)
        self.assertIn("claude=10.0%/d", result["reason"])
        result, _ = self.pick(current="claude")
        self.assertEqual(result["vendor"], "claude")
        self.assertIn("claude=10.0%/d", result["reason"])
        self.assertNotIn("nan", result["reason"].lower())

    def test_stale_and_invalid_vendors_are_ranked_not_blocked_without_a_probe(self):
        old = NOW - 3600
        self.snap("codex", 0.90)   # claude's pace leads codex's
        Path(self.state, "quota-claude.json").write_text(json.dumps({"windows": {
            "seven_day": {"used": 0.1, "resets_at": NOW + 302400, "observed_at": old},
            "five_hour": {"used": 0.0, "resets_at": NOW + 3600, "observed_at": old}}}))
        self.assertEqual(self.pick()[0]["vendor"], "claude")   # stale, under cap, leads
        for text in ("[1]", json.dumps({"observed_at": "x"})):
            Path(self.state, "quota-claude.json").write_text(text)
            result, rc = self.pick()
            self.assertEqual((result["vendor"], rc), ("claude", 0))   # invalid, ranked by its cap
        Path(self.state, "quota-claude.json").write_text(json.dumps({"windows": {
            "seven_day": {"used": 0.99, "resets_at": NOW + 302400, "observed_at": old},
            "five_hour": {"used": 0.0, "resets_at": NOW + 3600, "observed_at": old}}}))
        self.assertEqual(self.pick()[0]["vendor"], "codex")   # stale, still active, over cap: blocked
        Path(self.state, "quota-claude.json").write_text(json.dumps({"windows": {
            "seven_day": {"used": 0.99, "resets_at": NOW - 5, "observed_at": old},
            "five_hour": {"used": 0.0, "resets_at": NOW - 5, "observed_at": old}}}))
        self.assertEqual(self.pick()[0]["vendor"], "claude")   # the week reset: eligible again

    def test_contribution_ties_exclusions_and_defer(self):
        Path(self.state, "pr-7-contrib").write_text("grok 764\ncodex 111\n")
        result, _ = self.pick("contrib", pr="7")
        self.assertEqual(result["vendor"], "claude")
        self.assertEqual(result["reason"], "lines: claude=0 codex=111 grok=764")
        self.assertEqual(self.pick("contrib", pr="7", exclude=["claude"])[0]["vendor"], "codex")
        self.snap("claude", 0.80)
        self.assertEqual(self.pick("contrib", pr="7")[0]["vendor"], "codex")
        Path(self.state, "pr-7-contrib").unlink()
        self.assertEqual(self.pick("contrib", current="grok")[0]["vendor"], "grok")
        self.snap("claude", 0.40)
        self.snap("codex", 0.10)
        result, _ = self.pick("contrib")
        self.assertEqual(result["vendor"], "codex")
        # The quota tie-break names no preference: the reason stays "lines: ...".
        self.assertEqual(result["reason"], "lines: claude=0 codex=0 grok=0")
        for vendor in [*POOL, "grok"]:
            Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + 3600))
        self.assertEqual(self.pick("contrib")[1], 75)

    def test_preference_breaks_contribution_ties_only(self):
        with patch.dict(os.environ, {"PREFER_REVIEW": "grok codex"}):
            result, _ = self.pick("contrib")
            self.assertEqual(result["vendor"], "grok")
            self.assertEqual(result["reason"],
                             "preferred for review: grok codex; lines: claude=0 codex=0 grok=0")
            # Fewer lines and the current vendor still come first.
            Path(self.state, "pr-7-contrib").write_text("grok 5\n")
            self.assertEqual(self.pick("contrib", pr="7")[0]["vendor"], "codex")
            self.assertEqual(self.pick("contrib", current="claude")[0]["vendor"], "claude")
            # Exclusions, cooldowns and quota caps block a preferred vendor.
            self.assertEqual(self.pick("contrib", exclude=["grok"])[0]["vendor"], "codex")
            Path(self.state, "grok-cooldown-until").write_text(str(NOW + 3600))
            self.snap("codex", 0.95)
            result, _ = self.pick("contrib")
            self.assertEqual(result["vendor"], "claude")
            self.assertNotIn("preferred", result["reason"])
            # Outside quota.TIE headroom beats preference among pool vendors.
            Path(self.state, "grok-cooldown-until").unlink()
            self.snap("codex", 0.60)
            self.snap("claude", 0.05)
            with patch.dict(os.environ, {"PREFER_REVIEW": "codex claude"}):
                self.assertEqual(self.pick("contrib", candidates=POOL)[0]["vendor"], "claude")
                self.snap("codex", 0.10)
                self.assertEqual(self.pick("contrib", candidates=POOL)[0]["vendor"], "codex")

    # --- the screenshot reviewer: the code review's exclusions, among Claude and Codex unless extra says so ---
    def shots(self, extra=(), **kwargs):
        candidates = vendors.all_vendors(POOL, extra=list(extra))
        return vendors.pick(self.state, POOL, "screenshot_reviewer", candidates, "", "7", (), "contrib", now=NOW,
                            review=True, **kwargs)

    def wrote_with_codex(self, model, *others):
        Path(self.state, "pr-7-authors").write_text("".join(f"{v}\n" for v in ("codex", *others)))
        Path(self.state, "pr-7-author-models").write_text(f"codex {model}\n")

    def test_screenshot_preference_uses_its_keys_then_the_reviewer_keys(self):
        env = {"PREFER_REVIEWER": "claude codex", "PREFER_REVIEWER_UI": "codex claude",
               "PREFER_SCREENSHOT_REVIEWER": "codex claude", "PREFER_SCREENSHOT_REVIEWER_OTHER": "claude codex"}
        role = "screenshot_reviewer"
        self.assertEqual(vendors.preference(role, "other", env), (["claude", "codex"], f"{role}/other"))
        self.assertEqual(vendors.preference(role, "ui", env), (["codex", "claude"], role))
        self.assertEqual(vendors.area_keys(role, env), [f"{role}_other", "reviewer_ui"])
        omitted = {"PREFER_REVIEWER": "claude codex", "PREFER_REVIEWER_UI": "codex claude"}
        self.assertEqual(vendors.preference(role, "ui", omitted), (["codex", "claude"], "reviewer/ui"))
        self.assertEqual(vendors.preference(role, "api", omitted), (["claude", "codex"], "reviewer"))

    def test_screenshot_preference_breaks_ties_and_may_name_grok(self):
        os.environ["QUOTA_CAP_CLAUDE"] = "0.95"   # equal caps: claude and codex tie (setUp restores)
        with patch.dict(os.environ, {"PREFER_SCREENSHOT_REVIEWER": "grok codex claude",
                                    "PREFER_SCREENSHOT_REVIEWER_OTHER": "grok claude codex"}):
            self.assertEqual(self.shots(extra=["grok"])[0]["vendor"], "grok")
            self.assertEqual(self.shots()[0]["vendor"], "codex")
            result, rc = self.shots(area="other")
            self.assertEqual((result["vendor"], rc), ("claude", 0))
            self.assertIn("preferred for screenshot_reviewer/other", result["reason"])
        with patch.dict(os.environ, {"PREFER_REVIEWER": "codex claude"}):   # omitted: the reviewer order
            self.assertEqual(self.shots()[0]["vendor"], "codex")
        with patch.dict(os.environ, {"PREFER_REVIEWER": "codex claude", "PREFER_SCREENSHOT_REVIEWER": "claude"}):
            self.assertEqual(self.shots()[0]["vendor"], "claude")
        with patch.dict(os.environ, {"PREFER_SCREENSHOT_REVIEWER": "codex claude"}):
            Path(self.state, "pr-7-authors").write_text("codex\n")   # eligibility comes before preference
            Path(self.state, "pr-7-author-models").write_text("codex gpt-6.1-terra\n")
            self.assertEqual(self.shots()[0]["vendor"], "claude")

    def test_codex_may_review_screenshots_of_its_code_only_with_a_distinct_known_model(self):
        self.wrote_with_codex("gpt-6.2-astra")
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + LONG_REST))
        result, rc = self.shots()
        self.assertEqual((result["vendor"], rc, result["review_mode"]), ("codex", 0, "same-vendor-different-model"))
        self.assertFalse(vendors.screenshot_allowed(self.state, "7", "codex", "gpt-6.2-astra"))
        self.assertTrue(vendors.screenshot_allowed(self.state, "7", "codex", "gpt-6.1-terra"))

    def test_screenshot_review_never_reuses_a_codex_writer_model(self):
        for written in ("gpt-6.1-terra", "unknown"):
            self.wrote_with_codex(written, "claude")   # claude wrote it too: nobody is independent
            result, rc = self.shots()
            self.assertEqual((rc, result.get("exhausted")), (0, True))
            self.assertFalse(vendors.screenshot_allowed(self.state, "7", "codex", "gpt-6.1-terra"))
            self.assertFalse(vendors.screenshot_allowed(self.state, "7", "codex", ""))
            self.assertFalse(vendors.screenshot_allowed(self.state, "7", "claude", ""))

    def test_a_claude_screenshot_review_waits_when_claude_alone_may_review_and_is_resting(self):
        self.wrote_with_codex("gpt-6.1-terra")
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + LONG_REST))
        result, rc = self.shots()
        self.assertEqual(rc, 75)   # eligible but unavailable: the existing deferral, not a failure
        self.assertIn("claude", result["reason"])

    def test_a_short_claude_block_defers_the_codex_fallback_for_screenshots(self):
        self.wrote_with_codex("gpt-6.2-astra")
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + 3600))
        result, rc = self.shots()
        self.assertEqual(rc, 75)
        self.assertIn("waiting for claude", result["reason"])

    def test_the_last_fixer_alone_is_excluded_from_the_screenshot_review(self):
        self.assertEqual(self.shots(fixed_by="claude")[0]["vendor"], "codex")

    def test_area_preference_falls_back_to_the_role(self):
        env = {"PREFER_DEV": "claude codex", "PREFER_DEV_UI": "codex claude"}
        self.assertEqual(vendors.preference("dev", "ui", env), (["codex", "claude"], "dev/ui"))
        self.assertEqual(vendors.preference("dev", "api", env), (["claude", "codex"], "dev"))
        self.assertEqual(vendors.preference("dev", "", env), (["claude", "codex"], "dev"))
        self.assertEqual(vendors.preference("reviewer", "ui", env), ([], ""))
        self.assertEqual(vendors.area_keys("dev", env), ["dev_ui"])
        self.assertEqual(vendors.area_keys("spec_reviewer", env), [])
        self.assertEqual(vendors.area_of(["web/src/a.tsx", "web/b.ts", "docs/x.md"]), "ui")
        self.assertEqual(vendors.area_of(["web/a.ts", "api/b.go"]), "other")
        self.assertEqual(vendors.area_of(["Taskfile.yml"]), "other")

    def test_task_area_reads_pr_paths_then_issue_labels_and_text(self):
        def gh(*args):
            if args[0] == "pr":
                return "api/billing/a.go\napi/billing/a_test.go\n"
            return json.dumps({"labels": labels, "body": "Change `extension/src/popup`.",
                               "comments": [{"body": "Plan: extension/src/store"}]})
        with patch.object(vendors, "_gh", side_effect=gh):
            labels = []
            self.assertEqual(vendors.task_area("o/r", pr="7", issue="3"), "api")
            self.assertEqual(vendors.task_area("o/r", issue="3"), "chrome")
            labels = [{"name": "area:ui"}]
            self.assertEqual(vendors.task_area("o/r", issue="3"), "ui")
            self.assertEqual(vendors.task_area("o/r"), "")
        with patch.object(vendors, "_gh", return_value=None):
            self.assertEqual(vendors.task_area("o/r", pr="7"), "")

    def test_cli_reads_the_area_only_for_per_area_preferences(self):
        env = {"STATE": str(self.state), "VENDOR_POOL": "claude codex", "GH_REPO": "o/r"}
        with patch.dict(os.environ, env), patch.object(vendors, "task_area", return_value="ui") as area:
            with redirect_stdout(StringIO()):
                vendors.main(["pick", "--role", "dev", "--by", "contrib", "--issue", "3",
                              "claude", "codex", "grok"])
            area.assert_not_called()
            output = StringIO()
            with patch.dict(os.environ, {"PREFER_DEV_UI": "codex"}), redirect_stdout(output):
                vendors.main(["pick", "--role", "dev", "--by", "contrib", "--issue", "3",
                              "claude", "codex", "grok"])
            area.assert_called_once_with("o/r", "", "3")
            self.assertEqual(json.loads(output.getvalue())["vendor"], "codex")

    def test_review_exclusions_and_all_excluded_owner_handoff(self):
        for vendor in ("grok", "claude"):
            vendors.record_author(self.state, "7", vendor)
        self.assertEqual(vendors.review_excluded(self.state, "7"), ["grok", "claude"])
        self.assertEqual(self.pick("contrib", pr="7", exclude=vendors.review_excluded(self.state, "7"))[0]["vendor"],
                         "codex")
        vendors.record_author(self.state, "7", "codex")
        vendors.record_author(self.state, "7", "codex")
        self.assertEqual(vendors.review_excluded(self.state, "7").count("codex"), 1)
        self.assertEqual(set(vendors.review_excluded(self.state, "7")), set(vendors.all_vendors(POOL)))
        # A writer without a same-vendor review (only the stub) is handed to the owner.
        for vendor in ("grok", "stub"):   # grok: the extra vendor outside the candidates
            vendors.record_author(self.state, "70", vendor)
        path = self.state / "stub.toml"
        path.write_text(with_stub(full_text()))
        env = vendors.session.resolve()
        env.config = config.load(path, home=self.state)
        with patch.object(vendors.session, "resolve", return_value=env):
            result, rc = vendors.pick(self.state, ["stub"], "review", ["stub"],
                                      pr="70", by="contrib", now=NOW, review=True)
        self.assertEqual((result.get("exhausted"), rc), (True, 0))
        self.assertEqual(vendors.review_excluded(self.state, "7", "claude"), ["claude"])
        result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                  pr="7", by="contrib", now=NOW, review=True,
                                  fixed_by="claude")
        self.assertEqual((result["vendor"], rc), ("codex", 0))

    def test_review_uses_different_vendor_first_then_different_codex_model(self):
        vendors.record_author(self.state, "9", "codex")
        vendors.record_author_model(self.state, "9", "codex", "gpt-6.1-terra")
        with patch.dict(os.environ, {"MODEL_CODEX_REVIEW": "gpt-6.1-sol"}):
            result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                      pr="9", by="contrib", now=NOW, review=True)
            self.assertEqual((result["vendor"], rc), ("claude", 0))
            for vendor in ("claude", "grok"):
                Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + LONG_REST))
            result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                      pr="9", by="contrib", now=NOW, review=True)
            self.assertEqual((result["vendor"], rc), ("codex", 0))
            self.assertEqual(result["review_mode"], "same-vendor-different-model")

    def test_review_considers_all_same_vendor_candidates_and_waits_for_short_cross_vendor_blocks(self):
        self.codex_pr("9")
        vendors.record_author(self.state, "9", "claude")
        vendors.record_author_model(self.state, "9", "claude", "opus")
        self.snap("claude", 0.20)
        codex_cooldown = Path(self.state, "codex-cooldown-until")
        codex_cooldown.write_text(str(NOW + LONG_REST))
        grok_cooldown = Path(self.state, "grok-cooldown-until")
        grok_cooldown.write_text(str(NOW + LONG_REST))
        vendors.record_author_model(self.state, "9", "claude", "sonnet")   # every configured one
        result, rc = vendors.pick(self.state, POOL, "review", ["codex", "claude", "grok"],
                                  pr="9", by="contrib", now=NOW, review=True)
        self.assertEqual((result["vendor"], rc), ("claude", 0))
        self.assertEqual(result["review_mode"], "same-model-fresh-context")
        self.assertIn("codex", result["blocked"])
        codex_cooldown.unlink()
        self.snap("codex", 0.20)
        grok_cooldown.write_text(str(NOW + 60))
        result, rc = vendors.pick(self.state, POOL, "review", ["codex", "claude", "grok"],
                                  pr="9", by="contrib", now=NOW, review=True)
        self.assertEqual((result["vendor"], rc), ("", 75))
        self.assertIn("waiting for grok", result["reason"])

    def test_review_falls_back_to_the_same_codex_model_in_a_fresh_session(self):
        vendors.record_author(self.state, "16", "codex")
        for model in ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra"):   # every one
            vendors.record_author_model(self.state, "16", "codex", model)
        with patch.dict(os.environ, {"MODEL_CODEX_REVIEW": "gpt-6.1-sol"}):
            result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                      pr="16", by="contrib", now=NOW, review=True)
            self.assertEqual((result["vendor"], rc), ("claude", 0))   # another vendor first
            for vendor in ("claude", "grok"):
                Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + LONG_REST))
            result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                      pr="16", by="contrib", now=NOW, review=True)
            self.assertEqual((result["vendor"], rc), ("codex", 0))
            self.assertEqual(result["review_mode"], "same-model-fresh-context")
        # A PR written by two Codex models is still reviewable by either.
        vendors.record_author_model(self.state, "16", "codex", "gpt-6.1-terra")
        self.assertEqual(vendors.same_vendor_review_mode(self.state, "16", "codex", "gpt-6.1-terra"), "same-model-fresh-context")
        self.assertEqual(vendors.same_vendor_review_mode(self.state, "16", "codex", "gpt-6.2"), "same-vendor-different-model")

    def test_claude_review_is_different_model_only_when_distinct(self):
        vendors.record_author(self.state, "17", "claude")
        vendors.record_author_model(self.state, "17", "claude", "claude-sonnet-5-5")
        self.assertEqual(vendors.same_vendor_review_mode(self.state, "17", "claude", "opus"),
                         "same-vendor-different-model")
        self.assertTrue(vendors.review_allowed(self.state, "17", "claude", "claude-opus-5-5"))
        self.assertTrue(vendors.screenshot_allowed(self.state, "17", "claude", "opus"))
        for same in ("sonnet", "claude-sonnet-5-5", "unknown", ""):
            self.assertEqual(vendors.same_vendor_review_mode(self.state, "17", "claude", same),
                             "same-model-fresh-context", same)
            self.assertFalse(vendors.screenshot_allowed(self.state, "17", "claude", same), same)
        for vendor in ("codex", "grok"):
            Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + LONG_REST))
        result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                  pr="17", by="contrib", now=NOW, review=True)
        self.assertEqual((result["vendor"], rc), ("claude", 0))
        self.assertEqual(result["review_mode"], "same-vendor-different-model")

    def test_fable_is_its_own_claude_family(self):
        for first, second, distinct in (
                ("fable", "sonnet", True),
                ("claude-fable-5-2", "claude-opus-5-5", True),
                ("claude-fable-5-2", "haiku", True),
                ("fable", "claude-fable-5-2", False),
                ("claude-fable-5-2", "claude-fable-5-2-20261101", False),
                ("claude-fable-5-2", "claude-fable-5-3", True)):
            self.assertIs(vendors.models_distinct("claude", first, second), distinct, (first, second))
            self.assertIs(vendors.models_distinct("claude", second, first), distinct, (second, first))

    def test_fable_reviews_claude_code_written_on_sonnet(self):
        vendors.record_author(self.state, "19", "claude")
        vendors.record_author_model(self.state, "19", "claude", "claude-sonnet-5-5")
        for vendor in ("codex", "grok"):
            Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + LONG_REST))
        env = vendors.session.resolve()
        routes = tuple((name, vendor, replace(route, model="fable") if (name, vendor) == ("review", "claude") else route)
                       for name, vendor, route in env.config.models.routes)
        env.config = replace(env.config, models=replace(env.config.models, routes=routes))
        with patch.object(vendors.session, "resolve", return_value=env):
            result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                      pr="19", by="contrib", now=NOW, review=True)
        self.assertEqual((result["vendor"], rc), ("claude", 0))
        self.assertEqual(result["review_mode"], "same-vendor-different-model")

    def test_no_model_record_or_an_unknown_own_model_is_fresh_context(self):
        vendors.record_author(self.state, "18", "claude")
        self.assertEqual(vendors.same_vendor_review_mode(self.state, "18", "claude", "opus"),
                         "same-model-fresh-context")
        vendors.record_author_model(self.state, "18", "claude", "sonnet")
        for own in ("unknown", "auto", ""):
            self.assertEqual(vendors.same_vendor_review_mode(self.state, "18", "claude", own),
                             "same-model-fresh-context", own)

    def test_review_of_an_unknown_codex_model_is_fresh_context(self):
        for vendor in ("claude", "grok"):
            Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + LONG_REST))
        with patch.dict(os.environ, {"MODEL_CODEX_REVIEW": "gpt-6.1-sol"}):
            for pr, model in (("11", "unknown"), ("12", "")):
                vendors.record_author(self.state, pr, "codex")
                if model:
                    vendors.record_author_model(self.state, pr, "codex", model)
                result, rc = vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                          pr=pr, by="contrib", now=NOW, review=True)
                self.assertEqual((result["vendor"], rc, result["review_mode"]),
                                 ("codex", 0, "same-model-fresh-context"))

    def fresh_only(self, pr, model):
        self.assertEqual(vendors.same_vendor_review_mode(self.state, pr, "codex", model),
                         "same-model-fresh-context", model)
        self.assertFalse(vendors.screenshot_allowed(self.state, pr, "codex", model), model)

    def test_final_review_guard_checks_actual_model(self):
        vendors.record_author(self.state, "13", "codex")
        vendors.record_author_model(self.state, "13", "codex", "gpt-6.1-terra")
        self.assertTrue(vendors.review_allowed(self.state, "13", "codex", "gpt-6.1-sol"))
        self.assertTrue(vendors.review_allowed(self.state, "13", "codex", "gpt-6.1-terra"))
        self.fresh_only("13", "unknown")
        self.fresh_only("13", "")

    def test_legacy_codex_contribution_stays_unknown_after_a_new_fix(self):
        vendors.record_author(self.state, "14", "codex")
        Path(self.state, "pr-14-contrib").write_text("codex 17\n")
        vendors.record_author_model(self.state, "14", "codex", "gpt-6.1-terra")
        self.fresh_only("14", "gpt-6.1-sol")

    def test_legacy_writer_stays_unknown_with_another_adapters_model_evidence(self):
        pr = "14"
        vendors.record_author(self.state, pr, "claude")
        vendors.record_author_model(self.state, pr, "claude", "opus")
        vendors.record_author(self.state, pr, "codex")
        Path(self.state, f"pr-{pr}-contrib").write_text("claude 5\ncodex 17\n")
        vendors.record_author_model(self.state, pr, "codex", "gpt-6.1-terra")
        vendors.record_author_model(self.state, pr, "codex", "gpt-6.1-terra")

        self.fresh_only(pr, "gpt-6.1-sol")
        self.assertEqual(Path(self.state, f"pr-{pr}-author-models").read_text().splitlines(),
                         ["claude opus", "codex unknown", "codex gpt-6.1-terra"])

    def test_first_codex_fix_of_grok_pr_has_known_model(self):
        vendors.record_author(self.state, "15", "grok")
        Path(self.state, "pr-15-contrib").write_text("grok 17\n")
        vendors.record_author_model(self.state, "15", "codex", "gpt-6.1-terra")
        vendors.record_author(self.state, "15", "codex")
        self.assertTrue(vendors.review_allowed(self.state, "15", "codex", "gpt-6.1-sol",
                                               fixed_by="codex"))

    def test_spec_revision_falls_back_to_other_codex_model_after_claude_quota(self):
        with patch.dict(os.environ, {"MODEL_CODEX_SPEC": "gpt-6.1-terra"}):
            result, rc = vendors.pick(self.state, POOL, "reviser", POOL,
                                      exclude=["codex"], by="contrib", now=NOW,
                                      other_model="gpt-6.1-sol")
            self.assertEqual((result["vendor"], rc), ("claude", 0))
            Path(self.state, "claude-cooldown-until").write_text(str(NOW + LONG_REST))
            result, rc = vendors.pick(self.state, POOL, "reviser", POOL,
                                      exclude=["codex"], by="contrib", now=NOW,
                                      other_model="gpt-6.1-sol")
            self.assertEqual((result["vendor"], rc), ("codex", 0))
            self.assertEqual(result["review_mode"], "same-vendor-different-model")

    def test_a_claude_reviewed_spec_is_revised_by_claude_only_when_codex_cannot_run(self):
        revise = lambda: vendors.pick(self.state, POOL, "reviser", POOL, exclude=["claude"], by="contrib", now=NOW,
                                      other_model="claude-sonnet-4-6")
        self.snap("codex", 0.5)
        self.assertEqual(revise()[0]["vendor"], "codex")
        self.snap("codex", 0.96)
        result, rc = revise()
        self.assertEqual((result["vendor"], rc), ("claude", 0))
        self.assertEqual(result["review_mode"], "same-vendor-different-model")
        self.snap("claude", 0.99)
        self.assertEqual(revise()[1], 75)

    def test_a_claude_revised_spec_is_reviewed_by_claude_on_a_distinct_model_when_codex_cannot_run(self):
        review = lambda followup: vendors.pick(self.state, POOL, "spec_reviewer", POOL, exclude=["claude"],
                                               by="contrib", now=NOW, other_model="claude-sonnet-5-5",
                                               spec_followup=followup)
        self.snap("codex", 0.5)
        self.assertEqual(review(False)[0]["vendor"], "codex")
        self.snap("codex", 0.96)
        result, rc = review(False)   # base spec_review route: Opus, distinct from the Sonnet revision
        self.assertEqual((result["vendor"], rc), ("claude", 0))
        self.assertEqual(result["review_mode"], "same-vendor-different-model")
        self.assertEqual(review(True)[0]["review_mode"], "same-vendor-different-model")

    def test_spec_reviewer_prefers_a_distinct_configured_model(self):
        for vendor in ("claude", "grok"):
            Path(self.state, f"{vendor}-cooldown-until").write_text(str(NOW + LONG_REST))
        with patch.dict(os.environ, {"MODEL_CODEX_SPEC_REVIEW": "gpt-6.1-sol"}):
            result, rc = vendors.pick(self.state, POOL, "spec_reviewer", [*POOL, "grok"],
                                      exclude=["codex"], by="contrib", now=NOW,
                                      other_model="gpt-6.1-terra")
            self.assertEqual((result["vendor"], rc), ("codex", 0))
            result, rc = vendors.pick(self.state, POOL, "spec_reviewer", [*POOL, "grok"],
                                      exclude=["codex"], by="contrib", now=NOW,
                                      other_model="gpt-6.2-astra")
            self.assertEqual((result["vendor"], rc), ("codex", 0))
            self.assertEqual(result["review_mode"], "same-vendor-different-model")

    def test_single_model_vendor_requires_the_role_grant_for_spec_fallback(self):
        def select(role):
            return vendors.pick(self.state, POOL, role, ["grok"], exclude=["grok"], by="contrib",
                                now=NOW, other_model="grok-4.7")

        result, rc = select("spec_reviewer")
        self.assertEqual((result["vendor"], rc), ("grok", 0))
        self.assertEqual(result["review_mode"], "same-model-fresh-context")
        result, rc = select("reviser")
        self.assertEqual((result["vendor"], rc), ("", 75))

    # --- ADR 0002: same-vendor review waits out short blocks ---
    def codex_pr(self, pr):
        vendors.record_author(self.state, pr, "codex")
        vendors.record_author_model(self.state, pr, "codex", "gpt-6.1-terra")

    def review(self, pr):
        with patch.dict(os.environ, {"MODEL_CODEX_REVIEW": "gpt-6.1-sol"}):
            return vendors.pick(self.state, POOL, "review", [*POOL, "grok"],
                                pr=pr, by="contrib", now=NOW, review=True)

    def test_codex_pr_waits_for_claude_5h_instead_of_codex_reviewing_itself(self):
        self.codex_pr("20")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))   # grok out for long
        self.snap("claude", 0.30, five=0.95)
        result, rc = self.review("20")
        self.assertEqual((result["vendor"], rc), ("", 75))
        self.assertIn("waiting for claude (quota claude=blocked(5h 95% >= 90%))", result["reason"])
        self.assertIn("instead of same-vendor codex", result["reason"])
        self.snap("claude", 0.30, five=0.10)   # the 5-hour window reset: cross-vendor review
        self.assertEqual(self.review("20")[0]["vendor"], "claude")
        self.snap("claude", 0.70, five=0.95)   # week at cap too: long, codex may review itself
        result, rc = self.review("20")
        self.assertEqual((result["vendor"], rc), ("codex", 0))
        self.assertEqual(result["review_mode"], "same-vendor-different-model")

    def test_one_short_blocked_vendor_is_enough_to_wait(self):
        self.codex_pr("21")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + 2 * 3600))
        result, rc = self.review("21")
        self.assertEqual((result["vendor"], rc), ("", 75))
        self.assertIn(f"waiting for claude (cooldown until epoch {NOW + 2 * 3600})", result["reason"])
        self.assertNotIn("grok (", result["reason"])

    def test_cooldown_horizon_follows_same_vendor_wait_max_minutes(self):
        self.codex_pr("22")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + 2 * 3600))
        with patch.dict(os.environ, {"SAME_VENDOR_WAIT_MAX_MINUTES": "60"}):
            self.assertEqual(self.review("22")[0]["vendor"], "codex")
        with patch.dict(os.environ, {"SAME_VENDOR_WAIT_MAX_MINUTES": "180"}):
            self.assertEqual(self.review("22")[1], 75)

    def test_an_auth_failure_cooldown_is_long_however_short(self):
        from baton import quota
        self.codex_pr("25")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + 3600))
        self.assertEqual(self.review("25")[1], 75)
        quota.credential(self.state, "claude", "auth_expired", NOW)
        self.assertEqual(self.review("25")[0]["vendor"], "codex")
        quota.credential(self.state, "claude", "authenticated", NOW + 1)
        self.assertEqual(self.review("25")[1], 75)

    def test_a_cross_vendor_reviewer_with_a_run_in_flight_is_picked(self):
        self.codex_pr("23")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        with in_flight(self.state, "claude"):
            result, rc = self.review("23")
        self.assertEqual((rc, result["vendor"]), (0, "claude"))

    def test_stale_quota_is_waited_for_before_same_vendor_review(self):
        self.codex_pr("24")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        old = NOW - 3600   # older than quota_stale_minutes; the week read at cap then
        Path(self.state, "quota-claude.json").write_text(json.dumps({
            "observed_at": old,
            "windows": {"seven_day": {"used": 0.80, "resets_at": NOW + 302400, "observed_at": old},
                        "five_hour": {"used": 0.0, "resets_at": NOW + 3600, "observed_at": old}}}))
        result, rc = self.review("24")
        self.assertEqual(rc, 75)
        self.assertIn("waiting for claude", result["reason"])
        self.snap("claude", 0.80)   # refreshed: the week really is at cap
        self.assertEqual(self.review("24")[0]["vendor"], "codex")

    def stale_claude_week(self, resets_in, probed):
        old = NOW - 3600   # older than quota_stale_minutes
        Path(self.state, "quota-claude.json").write_text(json.dumps({
            "observed_at": old, "probed_at": probed,
            "windows": {"seven_day": {"used": 0.80, "resets_at": NOW + resets_in, "observed_at": old},
                        "five_hour": {"used": 0.0, "resets_at": NOW + 3600, "observed_at": old}}}))

    def test_a_stale_week_at_cap_that_a_probe_could_not_refresh_lets_same_vendor_review_run(self):
        self.codex_pr("26")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        self.stale_claude_week(302400, probed=NOW - 60)   # probed since, still stale: exhausted
        result, rc = self.review("26")
        self.assertEqual((result["vendor"], rc), ("codex", 0))
        self.stale_claude_week(3600, probed=NOW - 60)     # the week resets within the wait
        self.assertEqual(self.review("26")[1], 75)

    def test_a_short_cooldown_is_long_while_the_saved_week_at_cap_resets_later(self):
        self.codex_pr("27")
        Path(self.state, "grok-cooldown-until").write_text(str(NOW + LONG_REST))
        Path(self.state, "claude-cooldown-until").write_text(str(NOW + 3600))
        self.assertEqual(self.review("27")[1], 75)
        self.snap("claude", 0.80)   # the week is at cap for days
        self.assertEqual(self.review("27")[0]["vendor"], "codex")

    def test_spec_revision_waits_for_codex_5h_instead_of_claude_revising_claude(self):
        revise = lambda: vendors.pick(self.state, POOL, "reviser", POOL, exclude=["claude"], by="contrib", now=NOW,
                                      other_model="claude-sonnet-4-6")
        self.snap("codex", 0.50, five=0.95)
        result, rc = revise()
        self.assertEqual((result["vendor"], rc), ("", 75))
        self.assertIn("waiting for codex (quota codex=blocked(5h 95% >= 90%)) instead of same-vendor claude",
                      result["reason"])
        self.snap("codex", 0.96, five=0.95)   # codex's week at cap: claude revises on another model
        self.assertEqual(revise()[0]["vendor"], "claude")

    def test_spec_revision_by_claude_runs_once_a_probe_left_codex_stale_at_its_cap(self):
        revise = lambda: vendors.pick(self.state, POOL, "reviser", POOL, exclude=["claude"], by="contrib", now=NOW,
                                      other_model="claude-sonnet-4-6")
        old = NOW - 3600
        stale = lambda probed: Path(self.state, "quota-codex.json").write_text(json.dumps({
            "observed_at": old, "probed_at": probed,
            "windows": {"seven_day": {"used": 1.0, "resets_at": NOW + 302400, "observed_at": old},
                        "five_hour": {"used": 0.0, "resets_at": NOW + 3600, "observed_at": old}}}))
        stale(0)   # no probe yet: wait for the quota worker
        self.assertEqual(revise()[1], 75)
        stale(NOW - 60)   # the worker probed and could not refresh it
        self.assertEqual(revise()[0]["vendor"], "claude")

    def test_spec_revision_by_codex_waits_for_claude_5h(self):
        with patch.dict(os.environ, {"MODEL_CODEX_SPEC": "gpt-6.1-terra"}):
            revise = lambda: vendors.pick(self.state, POOL, "reviser", POOL, exclude=["codex"],
                                          by="contrib", now=NOW, other_model="gpt-6.1-sol")
            self.snap("claude", 0.30, five=0.95)
            self.assertEqual(revise()[1], 75)
            self.snap("claude", 0.70, five=0.95)
            self.assertEqual(revise()[0]["vendor"], "codex")

    def test_quota_horizon_is_long_when_the_week_is_out_even_with_a_full_5h_window(self):
        from baton import quota
        snap = lambda week, five: {"windows": {"seven_day": {"used": week, "resets_at": NOW + 9},
                                              "five_hour": {"used": five, "resets_at": NOW + 9}}}
        self.assertEqual(quota.horizon(snap(0.95, 0.95), 0.9, 0.9, NOW), "long")
        self.assertEqual(quota.horizon(snap(0.50, 0.95), 0.9, 0.9, NOW), "short")
        self.assertEqual(quota.horizon(snap(0.50, 0.50), 0.9, 0.9, NOW), "")
        self.assertEqual(quota.horizon(None, 0.9, 0.9, NOW), "")

    def test_contribution_state_and_legacy_seed(self):
        repo, git = branch_repo(self.temp.name, "cursor/7")
        (repo / "grok").write_text("1\n2\n3\n")
        git("add", ".")
        git("commit", "-qm", "impl", "-m", "Co-authored-by: Grok <cursoragent@cursor.com>")
        (repo / "codex").write_text("1\n")
        git("add", ".")
        git("commit", "-qm", "fix")
        vendors.record_author(self.state, "7", "grok")
        vendors.record_author(self.state, "7", "codex")
        self.assertEqual(vendors.seed_contrib(self.state, "7", str(repo)), [])
        self.assertEqual(vendors.contrib_of(self.state, "7", "grok"), 3)
        self.assertEqual(vendors.contrib_of(self.state, "7", "codex"), 1)
        base = git("rev-parse", "HEAD")
        (repo / "more").write_text("1\n2\n")
        git("add", ".")
        git("commit", "-qm", "more")
        vendors.record_contrib(self.state, "7", "claude", str(repo), base)
        self.assertEqual(vendors.contrib_of(self.state, "7", "claude"), 2)
        vendors.record_author(self.state, "8", "grok")
        vendors.record_author(self.state, "8", "claude")
        vendors.record_author(self.state, "8", "codex")
        self.assertTrue(vendors.seed_contrib(self.state, "8", str(repo)))
        self.assertEqual(vendors.contrib_of(self.state, "8", "codex"), 0)


    def test_grok_over_its_cap_is_not_picked(self):
        self.snap("grok", 0.96)
        self.snap("claude", 0.1)
        self.snap("codex", 0.1)
        result, rc = self.pick("contrib", candidates=["grok", *POOL])
        self.assertEqual(rc, 0)
        self.assertNotEqual(result["vendor"], "grok")
        self.assertIn("grok", result["blocked"])


class SeedAuthorsTests(unittest.TestCase):
    """The PR's GitHub identity only guesses at authors nobody recorded (#471 audit)."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def seed(self, branch, author="owner"):
        done = subprocess.CompletedProcess([], 0, f"{branch} {author}\n", "")
        with patch.object(vendors.session, "run_process", return_value=done):
            return vendors.seed_authors(self.state, 7, "o/r")

    def authors(self):
        return Path(self.state, "pr-7-authors").read_text().split()

    def test_a_recorded_writer_stays_the_only_author_of_an_agent_branch(self):
        vendors.record_author(self.state, 7, "grok")
        self.assertEqual(self.seed("agent/issue-471"), 0)
        self.assertEqual(self.authors(), ["grok"])

    def test_claude_may_review_an_agent_pr_it_did_not_write(self):
        vendors.record_author(self.state, 7, "codex")
        self.seed("agent/issue-471")
        self.assertNotIn("claude", vendors.review_excluded(self.state, 7))

    def test_an_owner_branch_with_no_record_is_the_owner_with_claude(self):
        self.assertEqual(self.seed("fix/something"), 0)
        self.assertEqual(self.authors(), ["owner", "claude"])

    def test_a_grok_branch_or_login_with_no_record_is_the_owner_with_claude(self):
        self.assertEqual(self.seed("cursor/issue-9"), 0)
        self.assertEqual(self.authors(), ["owner", "claude"])

    def test_a_grok_bot_author_with_no_record_is_the_owner_with_claude(self):
        self.assertEqual(self.seed("cursor/x", "grok[bot]"), 0)
        self.assertEqual(self.authors(), ["owner", "claude"])


class VendorAliasTests(unittest.TestCase):
    """Names read back from authorship records resolve through one alias table (#792)."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def stub_registry(self, **grok):
        """Only the seed_contrib test stubs agents.ADAPTERS: the production `grok` adapter has
        UNMARKED_AUTHOR_INFERENCE off, and that flag is what the test turns on."""
        def stub(name, **attrs):
            base = dict(ID=name, RECORDS_AUTHOR_MODEL=False, UNMARKED_AUTHOR_INFERENCE=False,
                        COMMIT_MARKERS=(), SAME_VENDOR_REVIEW=True)
            return SimpleNamespace(**{**base, **attrs})
        vendors.session.resolve()   # load the config against the real registry first
        patcher = patch.object(agents, "ADAPTERS", {
            "grok": stub("grok", **grok),
            "claude": stub("claude", COMMIT_MARKERS=("co-authored-by: claude",))})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, kind, *rows):
        vendors.state_path(self.state, "7", kind).write_text("".join(f"{row}\n" for row in rows))

    def read(self, kind):
        return vendors.state_path(self.state, "7", kind).read_text()

    def test_resolve_vendor(self):
        self.assertEqual([agents.resolve_vendor(n) for n in ("cursor", "grok", "unknown")],
                         ["grok", "grok", "unknown"])

    def test_review_excluded_and_pick_resolve_an_old_name(self):
        self.write("authors", "cursor")
        self.assertEqual(vendors.review_excluded(self.state, "7"), ["grok"])
        self.assertEqual(vendors.review_excluded(self.state, "7", fixed_by="cursor"), ["grok"])
        pool = ["grok", "claude"]
        with patch.object(vendors, "_role_eligible", return_value={"grok", "claude"}), \
                patch.object(vendors, "review_model", return_value=("m", "same-vendor-different-model")), \
                patch.object(vendors, "_quota_pick", side_effect=lambda st, ready, *a: (ready[0], "")), \
                patch.object(vendors.vendor_policy, "availability",
                             return_value=SimpleNamespace(detail="", horizon=None, reason="")):
            result, _ = vendors.pick(self.state, pool, "review", ["grok", "claude"], "", "7", (), "pool",
                                     now=NOW, review=True)
            self.assertEqual(result["vendor"], "claude")
            self.assertEqual(result["review_mode"], "cross-vendor")
            result, _ = vendors.pick(self.state, pool, "review", ["grok"], "", "7", (), "pool",
                                     now=NOW, review=True)
            self.assertNotEqual((result.get("vendor"), result.get("review_mode")), ("grok", "cross-vendor"))

    def test_production_registry_resolves_cursor_to_grok(self):
        self.write("authors", "cursor")
        self.assertEqual(vendors.review_excluded(self.state, "7"), ["grok"])
        self.assertEqual(common.parse_author_marker(author_marker("cursor"), ["grok"]), ("grok", "m"))

    def test_contrib_models_and_authors_read_an_old_name(self):
        self.write("contrib", "cursor 120")
        self.assertEqual(vendors.contrib_of(self.state, "7", "grok"), 120)
        self.write("author-models", "cursor old-model")
        self.assertEqual(vendors.same_vendor_review_mode(self.state, "7", "grok", "new-model"),
                         "same-vendor-different-model")
        self.write("authors", "cursor")
        vendors.record_author(self.state, "7", "grok")
        self.assertEqual(self.read("authors"), "cursor\n")   # already recorded under the old name: no second row
        vendors.record_author_model(self.state, "7", "grok", "m1")
        self.assertEqual(self.read("author-models"), "cursor old-model\ngrok m1\n")

    def test_record_author_model_keeps_the_pre_migration_guard(self):
        self.write("authors", "cursor")
        self.write("contrib", "cursor 5")
        vendors.record_author_model(self.state, "7", "grok", "m1")
        self.assertEqual(self.read("author-models"), "grok unknown\ngrok m1\n")

    def test_seed_contrib_attributes_to_the_resolved_id(self):
        self.stub_registry(UNMARKED_AUTHOR_INFERENCE=True)
        repo, git = branch_repo(self.temp.name, "work")
        (repo / "f").write_text("1\n2\n3\n")
        git("add", ".")
        git("commit", "-qm", "unmarked")
        self.write("authors", "cursor", "claude", "cursor")
        self.assertEqual(vendors.seed_contrib(self.state, "7", str(repo)), [])
        self.assertEqual(self.read("contrib"), "grok 3\n")
        self.assertEqual(vendors.contrib_of(self.state, "7", "grok"), 3)

    def test_parse_author_marker_resolves_the_vendor(self):
        text = author_marker("cursor")
        self.assertEqual(common.parse_author_marker(text, ["grok"]), ("grok", "m"))
        self.assertEqual(text, author_marker("cursor"))


def author_marker(vendor):
    return "<!-- " + "baton" + f"-author: vendor={vendor} model=m -->"


if __name__ == "__main__":
    unittest.main()
