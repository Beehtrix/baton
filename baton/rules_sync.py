"""Write the shared agent rules in docs/rules/ into marked blocks of a target file (ADR 0056, #1073).

`task rules:sync -- <target-file> <rule>...` replaces each rule's block between its BEGIN and END
markers, or appends the block at the end of the file when it has none. Text outside the markers is
left as it is, so a second run writes the same bytes as the first."""
import sys
from pathlib import Path

RULES_DIR = Path(__file__).resolve().parent.parent / "docs" / "rules"


class SyncError(Exception):
    """A rule or a target the sync can't handle; nothing has been written."""


def begin_marker(rule):
    return f"<!-- BEGIN generated from wiloon/baton docs/rules/{rule}.md; edit the source -->"


def end_marker(rule):
    return f"<!-- END generated from wiloon/baton docs/rules/{rule}.md -->"


def load_rules(names, rules_dir=None):
    """The source text of each named rule, in order; an unknown name raises before anything is read."""
    rules_dir = rules_dir or RULES_DIR
    missing = [name for name in names if not (rules_dir / f"{name}.md").is_file()]
    if missing:
        known = sorted(p.stem for p in rules_dir.glob("*.md"))
        raise SyncError(f"unknown rule(s): {', '.join(missing)} (known: {', '.join(known)})")
    return {name: (rules_dir / f"{name}.md").read_text(encoding="utf-8") for name in names}


def sync_text(text, rules):
    """`text` with each rule's block replaced in place, or appended at the end when it has none."""
    for rule, source in rules.items():
        begin, end = begin_marker(rule), end_marker(rule)
        block = f"{begin}\n{source.strip(chr(10))}\n{end}"
        if text.count(begin) > 1 or text.count(end) > 1:
            raise SyncError(f"more than one block for rule {rule!r}")
        start = text.find(begin)
        if start < 0:
            if end in text:
                raise SyncError(f"END marker without BEGIN for rule {rule!r}")
            body = text.rstrip("\n")
            text = f"{body}\n\n{block}\n" if body else f"{block}\n"
            continue
        stop = text.find(end, start)
        if stop < 0:
            raise SyncError(f"BEGIN marker without a following END for rule {rule!r}")
        text = text[:start] + block + text[stop + len(end):]
    return text


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2:
        print("usage: task rules:sync -- <target-file> <rule>...", file=sys.stderr)
        return 2
    target, names = Path(args[0]), args[1:]
    try:
        rules = load_rules(names)
        text = target.read_text(encoding="utf-8") if target.exists() else ""
        new = sync_text(text, rules)
    except SyncError as e:
        print(f"rules:sync: {e}", file=sys.stderr)
        return 1
    if new != text:
        target.write_text(new, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
