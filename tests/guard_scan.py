"""Shared by the source-scanning guards (`test_state_path_guard.py`, `test_strip_markers_guard.py`):
working-tree source discovery and a function-aware AST walk. Each guard keeps its own matching rules."""
import ast


def python_sources(package):
    """(path relative to package as posix, parsed tree) of every working-tree `.py` file under package."""
    return [(path.relative_to(package).as_posix(), ast.parse(path.read_text(), str(path)))
            for path in sorted(package.rglob("*.py"))]


def walk_in_context(tree):
    """(node, enclosing function name, enclosing statement) for every node; the name is "" outside a function."""
    found = []

    def walk(node, function, statement):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.stmt):
            statement = node
        found.append((node, function, statement))
        for child in ast.iter_child_nodes(node):
            walk(child, function, statement)
    walk(tree, "", None)
    return found
