"""The answer gate of a review-loop fix round (#670).

For every code-review Must fix the fixer changes the PR or rejects the point with a reason. The reply's
`## Must fix` lines are `N. adopted — <where> — what you changed` or `N. rejected — why`; <where> is a
repository path (`path` or `path:line`), `PR description`, `TASK:` or `checks`. Pure: no I/O.
"""

import re

from . import design_findings

SECTION = re.compile(r"^#{2,3}\s+must fix\s*:?\s*$", re.IGNORECASE)
LINE = re.compile(r"^\s*(?:[-*+]\s+)?(\d+)\s*[.):]\s*(adopted|rejected)\b[\s—–:-]*(.*)$", re.IGNORECASE)
DESCRIPTION = re.compile(r"pr\s+description", re.IGNORECASE)
LINE_SUFFIX = re.compile(r"(?::\d+)+(?:[-–]\d+)?$")
DESIGN_SECTION = "## Open design findings"
DESIGN_ITEM = re.compile(r"(D\d+\.\d+)\.")
RULE = ("For every Must fix, either change the PR or reject the point with a reason. Answer it with "
        "`N. adopted — <where> — what you changed` (<where> is a repository path, `PR description`, `TASK:` or "
        "`checks`) or `N. rejected — why`. `adopted` means this round changes the PR at the place named; if the "
        "code is already right, that is `rejected` with the reason.")


def answers(reply):
    """{number: [(kind, rest)]} of the `## Must fix` lines of REPLY; a number may repeat."""
    found = {}
    for line in design_findings.section(reply, SECTION) or ():
        match = LINE.match(re.sub(r"[*`_]", "", line))
        if match:
            found.setdefault(int(match[1]), []).append((match[2].lower(), match[3].strip()))
    return found


def places(rest):
    """The locations an `adopted` line names: [("path", p) | ("description",) | ("task",) | ("checks",)]."""
    named = re.split(r"\s+[—–]\s+", rest, maxsplit=1)[0]
    found = [("description",)] * bool(DESCRIPTION.search(named))
    for token in re.split(r"[,;\s]+", DESCRIPTION.sub(" ", named)):
        token = token.strip("`'\"")
        if token.lower() in ("task:", "task"):
            found.append(("task",))
        elif token.lower() == "checks":
            found.append(("checks",))
        elif token:
            found.append(("path", LINE_SUFFIX.sub("", token).removeprefix("./")))
    return found


def evaluate(numbers, reply, *, paths, description, task, checks, unchanged=False):
    """(unanswered, adopted) of the required NUMBERS for REPLY: unanswered is [(number, why)]; adopted whether
    any line is `adopted`. PATHS are the paths this round changed; DESCRIPTION, TASK and CHECKS whether that
    PR edit happened. UNCHANGED: the run changed nothing at all, so an `adopted` line whose places did not change
    is the "already right" answer the prompt asks `rejected` for: it counts like `rejected` with its text as the
    reason and does not set the adopted flag (nothing is pushed, the next review judges it)."""
    given, unanswered, adopted = answers(reply), [], False
    for number in numbers:
        lines = given.get(number, [])
        if not lines:
            unanswered.append((number, "no answer line"))
        elif len(lines) > 1:
            unanswered.append((number, "answered more than once"))
        elif lines[0][0] == "rejected":
            if not lines[0][1]:
                unanswered.append((number, "rejected with no reason"))
        elif unchanged:
            if not lines[0][1]:
                unanswered.append((number, "adopted with no reason"))
        else:
            adopted = True
            named = places(lines[0][1])
            if any(place == ("description",) and description or place == ("task",) and task
                   or place[0] == "path" and place[1] in paths for place in named):
                continue
            if ("checks",) not in named or not checks:
                what = ", ".join(place[-1] for place in named)
                unanswered.append((number, f"adopted, but nothing changed at {what or 'any named place'}"))
    return unanswered, adopted


def detail(unanswered):
    """The unanswered numbers with their reasons, one line each."""
    return "\n".join(f"Must fix {number}: {why}" for number, why in unanswered)


def retry_notice(unanswered):
    """The paragraph a gate retry's prompt ends with."""
    return ("## Unanswered Must fix\nThe previous attempt left these Must fix items unanswered:\n"
            f"{detail(unanswered)}\n{RULE}")


def without_design(feedback, answered):
    """FEEDBACK without the lines of the open design findings ANSWERED (ids), and without the whole section
    once no id is left; with a note not to answer them again."""
    lines, out, kept = feedback.split("\n"), [], 0
    start = None
    for line in lines:
        if line.startswith("## "):
            if start is not None and not kept:
                del out[start:]
            start, kept = (len(out) if line.startswith(DESIGN_SECTION) else None), 0
        elif start is not None:
            match = DESIGN_ITEM.match(line)
            if match and match[1] in answered:
                continue
            kept += bool(match)
        out.append(line)
    if start is not None and not kept:
        del out[start:]
    note = ("Your earlier attempt already answered these design findings; do not answer them again: "
            + ", ".join(sorted(answered)))
    return "\n".join(out).rstrip("\n") + f"\n\n{note}"
