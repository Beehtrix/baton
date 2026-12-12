"""ADR 0045 decision 3 (#714): no path that posts or parses agent or owner text calls `strip_markers`,
and agent verdict lines survive an inline raw marker quote."""
import ast
from pathlib import Path

import baton
from baton.common import defang_markers, has_result_line, outcome_line
from test_agents import claude_stream, env  # noqa: F401  (fixture)

RAW = "<!-- " + "baton-x -->"
PROSE = "The old marker was " + "<!-- " + "baton-example RESULT: fixed -->"
PACKAGE = Path(baton.__file__).parent

def strip_marker_calls(package):
    """(file, line, enclosing function) of every call of `strip_markers` under PACKAGE, aliases included."""
    found = []
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(), str(path))
        names, modules = set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "strip_markers":
                        names.add(alias.asname or alias.name)
                    if alias.name == "common":
                        modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                modules.update(alias.asname for alias in node.names if alias.asname and alias.name.endswith("common"))
        modules.add("common")

        def walk(node, function):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id in names | {"strip_markers"}:
                    found.append((path.relative_to(package).as_posix(), node.lineno, function))
                elif isinstance(f, ast.Attribute) and f.attr == "strip_markers" and (
                        isinstance(f.value, ast.Name) and f.value.id in modules
                        or isinstance(f.value, ast.Attribute) and f.value.attr == "common"):
                    found.append((path.relative_to(package).as_posix(), node.lineno, function))
            for child in ast.iter_child_nodes(node):
                walk(child, function)
        walk(tree, "")
    return found


def offenders(package):
    """Every call is an offender: no exception exists, so a second call in any function is reported too."""
    return [f"{file}:{line} ({function})" for file, line, function in strip_marker_calls(package)]


def test_no_agent_text_path_calls_strip_markers():
    assert offenders(PACKAGE) == []


def test_the_scan_reports_a_new_module_calling_strip_markers_through_an_alias(tmp_path):
    (tmp_path / "ok.py").write_text("def strip_markers(text):\n    return text\n")
    (tmp_path / "aliased.py").write_text("from .common import strip_markers as sm\n\n\ndef f(x):\n    return sm(x)\n")
    (tmp_path / "module.py").write_text("from . import common as c\n\n\ndef g(x):\n    return c.strip_markers(x)\n")
    (tmp_path / "qualified.py").write_text("import baton.common\n\nx = baton.common.strip_markers('')\n")
    (tmp_path / "direct.py").write_text("from .common import strip_markers\n\nstrip_markers('')\n")
    assert sorted(offenders(tmp_path)) == [
        "aliased.py:5 (f)", "direct.py:3 ()", "module.py:5 (g)", "qualified.py:3 ()"]


# --- verdict lines -------------------------------------------------------------------------------

def test_a_verdict_line_followed_by_a_raw_quote_is_recognised():
    text = "All done.\nRESULT: done see " + RAW
    assert outcome_line(text, ("RESULT",)) == defang_markers("RESULT: done see " + RAW) and has_result_line(text)


def test_a_verdict_token_inside_prose_is_no_verdict():
    assert outcome_line(PROSE, ("RESULT",)) == ""
    assert outcome_line("note: RESULT: fixed", ("RESULT",)) == ""


def test_an_indented_verdict_line_is_still_recognised():
    assert outcome_line("done\n   RESULT: fixed", ("RESULT",)) == "RESULT: fixed"


def test_the_claude_adapter_keeps_a_verdict_line_with_an_inline_raw_quote(env):
    env.plan(stream=claude_stream("work\nRESULT: done see " + RAW))
    run = env.run("claude", "dev")
    assert run.outcome == defang_markers("RESULT: done see " + RAW) and run.no_result_line is False


def test_the_claude_adapter_takes_no_verdict_from_prose(env):
    env.plan(stream=claude_stream(PROSE))
    run = env.run("claude", "dev")
    assert run.no_verdict is True and run.no_result_line is True
