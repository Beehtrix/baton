"""task rules:sync (ADR 0056, #1073): rule blocks are replaced in place or appended, text outside
the markers is untouched, a second run changes nothing, and the shipped rule files stand alone."""
import pytest

from baton import rules_sync
from baton.rules_sync import RULES_DIR, SyncError, begin_marker, end_marker, main, sync_text


@pytest.fixture
def rules_dir(tmp_path, monkeypatch):
    d = tmp_path / "rules"
    d.mkdir()
    (d / "alpha.md").write_text("## Alpha\n\nRule A.\n")
    (d / "beta.md").write_text("## Beta\n\nRule B.\n")
    monkeypatch.setattr(rules_sync, "RULES_DIR", d)
    return d


def block(rule, body):
    return f"{begin_marker(rule)}\n{body}\n{end_marker(rule)}"


def test_missing_block_is_appended_after_existing_text():
    out = sync_text("# Agents\n\nLocal rule.\n", {"alpha": "## Alpha\n"})
    assert out == f"# Agents\n\nLocal rule.\n\n{block('alpha', '## Alpha')}\n"


def test_existing_block_is_replaced_and_text_outside_untouched():
    before, after = "# Agents\n\nBefore.  \n\n", "\n\nAfter, with no trailing newline"
    text = before + block("alpha", "old\ncontent") + after
    assert sync_text(text, {"alpha": "## Alpha\nnew\n"}) == before + block("alpha", "## Alpha\nnew") + after


@pytest.mark.parametrize("text", ["", "# Agents\n", "# Agents\n\n" + block("alpha", "stale") + "\n\nTail.\n"])
def test_second_run_gives_the_same_bytes(tmp_path, rules_dir, text):
    target = tmp_path / "AGENTS.md"
    target.write_text(text)
    assert main([str(target), "alpha", "beta"]) == 0
    once = target.read_bytes()
    assert main([str(target), "alpha", "beta"]) == 0
    assert target.read_bytes() == once
    assert once.count(begin_marker("alpha").encode()) == once.count(begin_marker("beta").encode()) == 1


def test_unknown_rule_writes_nothing(tmp_path, rules_dir):
    target = tmp_path / "AGENTS.md"
    target.write_text("# Agents\n")
    assert main([str(target), "alpha", "nope"]) == 1
    assert target.read_text() == "# Agents\n"


@pytest.mark.parametrize("text", [
    block("alpha", "x") + "\n" + block("alpha", "y"),
    begin_marker("alpha") + "\nno end\n",
    "orphan\n" + end_marker("alpha") + "\n",
])
def test_malformed_markers_are_refused(text):
    with pytest.raises(SyncError):
        sync_text(text, {"alpha": "A"})


def test_shipped_rules_are_self_contained():
    files = sorted(RULES_DIR.glob("*.md"))
    assert files
    for f in files:
        text = f.read_text()
        assert text.startswith("## "), f.name
        assert "CLAUDE.md" not in text, f.name
