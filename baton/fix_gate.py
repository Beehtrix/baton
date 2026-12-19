"""The answer gate of a review-loop fix round (#670).

For every code-review Must fix the fixer changes the PR or rejects the point with a reason. The reply's
`## Must fix` lines are `N. adopted — <where> — what you changed` or `N. rejected — why`; <where> is a
repository path (`path` or `path:line`), `PR description`, `TASK:` or `checks`. Pure: no I/O.
"""

import re

from . import design_findings

SECTION = re.compile(r"^#{2,3}\s+must fix\s*:?\s*$", re.IGNORECASE)
LINE = re.compile(r"^\s*(?:[-*+]\s+)?(?P<number>\d+)\s*[.):]\s*"
                  r"(?P<emphasis>\*\*?|__?|)(?P<quote>`?)"
                  r"(?P<kind>adopted|rejected)(?P=quote)(?P=emphasis)(?!\w)"
                  r"[\s—–:-]*(?P<rest>.*)$", re.IGNORECASE)
DESCRIPTION = re.compile(r"pr\s+description", re.IGNORECASE)
LINE_SUFFIX = re.compile(r"(?::\d+)+(?:[-–]\d+)?$")
# Quoted text can contain location separators, including the dash before the explanation.
LOCATION = re.compile(r"(?P<end>\s+[—–]\s+)|(?P<token>(?:`[^`]*`|pr\s+description|[^,;\s])+)", re.IGNORECASE)
QUOTED_LOCATION = re.compile(r"(\*\*?|__?|)`([^`]+)`\1((?::\d+)+(?:[-–]\d+)?)?$")
BARE_EMPHASIS = re.compile(r"(\*\*?)(.+)\1$")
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
        match = LINE.match(line)
        if match:
            rest = match["rest"].strip()
            found.setdefault(int(match["number"]), []).append((match["kind"].lower(), rest))
    return found


def places(rest):
    """The locations an `adopted` line names: [("path", p) | ("description",) | ("task",) | ("checks",)]."""
    found = []
    for match in LOCATION.finditer(rest):
        if match["end"]:
            break
        token = match["token"]
        quoted = QUOTED_LOCATION.fullmatch(token)
        if quoted:
            token = quoted[2] + (quoted[3] or "")
        else:
            # Underscores touching a bare path are literal, even at its boundaries.
            emphasis = BARE_EMPHASIS.fullmatch(token)
            token = (emphasis[2] if emphasis else token).strip("'\"")
        if DESCRIPTION.fullmatch(token):
            found.append(("description",))
        elif token.lower() in ("task:", "task"):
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
        elif lines[0][0] == "rejected" or unchanged:
            kind, reason = lines[0]
            if not reason.strip("*`_ \t—–:-"):
                unanswered.append((number, f"{kind} with no reason"))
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
