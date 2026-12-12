"""#870 (part of #807): `baton/vendor_state.py` is the only module that builds a runner-wide per-vendor state path.

The scan reads the working-tree `.py` files (not the git index) and reports every string literal that carries a
state-name prefix, f-string pieces and concatenation parts included. Docstrings and comments do not count."""
import ast
import re
from pathlib import Path

import pytest

import baton
from guard_scan import python_sources, walk_in_context

PACKAGE = Path(baton.__file__).parent
STATE_NAME = re.compile(r"quota-|credential-|cooldown-until|vendor-leases")
OWNER = "vendor_state.py"

# (file, enclosing function or assigned name, text the literal must contain, the construct): each tied to its
# existing use. The construct is the whole statement (a fullmatch on its unparsed source), so another state path
# built in the same function or module is still reported.
def _regex_constant(name):
    return rf"{name} = re\.compile\('[^']*'\)"


ALLOWED = [
    ("migrate.py", "GLOBAL_STATE", "vendor-leases", _regex_constant("GLOBAL_STATE")),
    ("migrate.py", "GLOBAL_STATE", "cooldown-until", _regex_constant("GLOBAL_STATE")),
    ("migrate.py", "SHARED_LOG", "quota-probe-", _regex_constant("SHARED_LOG")),
    ("log_retention.py", "PROBE_TAG", "quota-probe-", _regex_constant("PROBE_TAG")),
    ("settle.py", "_probe", "-quota-probe-",
     re.escape("""kept = Path(logs, f"{time.strftime('%F-%H%M%S')}-quota-probe-{vendor}.jsonl")""")),
    ("settle.py", "main", "--cooldown-until", re.escape("s.add_argument('--cooldown-until', default='')")),
    ("statefile.py", "locked", "quota-locks", re.escape("path = Path(state) / 'quota-locks' / 'shared-state'")),
    ("tick.py", "housekeeping", "cooldown-until",
     re.escape("old, new = (runner_state / 'cooldown-until', vendors.state_path_cooldown(runner_state, 'claude'))")),
]


def literals(tree):
    """(line, enclosing function or assigned name, text, statement source) of every non-docstring string literal."""
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    found = []
    for node, function, statement in walk_in_context(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            context = function
            if not context and isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name):
                context = statement.targets[0].id
            found.append((node.lineno, context, node.value, ast.unparse(statement)))
    return found


def allowed(name, context, text, statement):
    return any((name, context) == (file, where) and needle in text and re.fullmatch(exact, statement)
               for file, where, needle, exact in ALLOWED)


def hits_in(name, tree):
    return [f"{name}:{line} ({context}) {text!r}" for line, context, text, statement in literals(tree)
            if STATE_NAME.search(text) and name != OWNER and not allowed(name, context, text, statement)]


def hits(name, source):
    return hits_in(name, ast.parse(source))


def offenders(package):
    return [hit for name, tree in python_sources(package) for hit in hits_in(name, tree)]


def test_only_vendor_state_builds_a_runner_wide_state_path():
    assert offenders(PACKAGE) == []


@pytest.mark.parametrize("source", [
    'from pathlib import Path\n\n\ndef f(state):\n    return Path(state, "quota-claude.json")\n',
    'from pathlib import Path\n\n\ndef f(state, vendor):\n    return Path(state, "credential-%s.json" % vendor)\n',
    'def f(state, vendor):\n    return state / ("quota-" + vendor)\n',
    'def f(state, vendor):\n    return state / f"{vendor}-cooldown-until"\n',
])
def test_the_scan_reports_a_hand_built_state_path(source):
    assert len(hits("other.py", source)) == 1


def test_the_scan_ignores_docstrings_and_the_owner_module():
    source = '"""quota-x.json"""\n\n\ndef f(state):\n    """credential-x"""\n    return state\n'
    assert hits("other.py", source) == []
    assert hits(OWNER, "def f(state):\n    return state / 'quota-x.json'\n") == []


def test_an_exception_matches_the_construct_not_the_whole_file():
    assert hits("settle.py", 'def other(state):\n    return state / "quota-x.json"\n') != []
    assert hits("settle.py", 'def main(s):\n    s.add_argument("--cooldown-until", default="")\n') == []
    assert hits("settle.py", 'def main(state):\n    return Path(state) / "--cooldown-until"\n') != []
    assert hits("migrate.py", 'def f(state):\n    return state / "vendor-leases"\n') != []


def test_an_exempt_function_may_not_build_another_state_path():
    assert hits("statefile.py", "def locked(state, vendor):\n    return Path(state) / 'quota-locks' / vendor\n") != []
    assert hits("tick.py", "def housekeeping(runner_state, vendor):\n    return runner_state / f'{vendor}-cooldown-until'\n") != []
    assert hits("statefile.py", "def locked(state):\n    path = Path(state) / 'quota-locks' / 'shared-state'\n") == []
