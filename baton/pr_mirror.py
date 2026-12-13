"""The display-only issue label pr-ready-for-human: a copy of "this issue's PR waits for the owner".

On an issue `ready-for-human` is a hold label, so it cannot be copied there. The runner derives this
label from the PR labels each pass; nothing reads it for scheduling and the owner never sets it (#971)."""
from . import eligibility, names, pr as pr_helpers

LABEL = "pr-ready-for-human"
READY = "ready-for-human"
PAGE = 100


def label_names(labels):
    return {label.get("name") for label in labels if isinstance(label, dict)}


def ready_issues(gh_json, repo):
    """Issue numbers whose same-repository agent-branch PR is open and ready-for-human, or None
    when the open PRs cannot be read completely."""
    prs = gh_json("pr", "list", "-R", repo, "--state", "open", "--limit", str(PAGE),
                  "--json", "number,headRefName,labels,headRepository,headRepositoryOwner")
    if not isinstance(prs, list):
        return None
    if len(prs) == PAGE:   # a read that reached its limit is partial
        pulls = eligibility.every_page(gh_json, repo, "pulls?state=open")
        if pulls is None:
            return None
        prs = [{"headRefName": ((p.get("head") or {}).get("ref")), "labels": p.get("labels"),
                "head_repo": ((p.get("head") or {}).get("repo") or {}).get("full_name")} for p in pulls]
    else:
        prs = [{**p, "head_repo": "/".join(
            (str((p.get("headRepositoryOwner") or {}).get("login")), str((p.get("headRepository") or {}).get("name"))))}
            for p in prs]
    found = set()
    for pull in prs:
        number = names.issue_of(pull.get("headRefName"))
        if (number and isinstance(pull.get("labels"), list) and READY in label_names(pull["labels"])
                and str(pull.get("head_repo")).lower() == repo.lower()):
            found.add(int(number))
    return found


def add_label(repo, issue):
    """Add LABEL to ISSUE, creating the label once when it is missing; whether it succeeded."""
    args = ("issue", "edit", str(issue), "-R", repo, "--add-label", LABEL)
    result = pr_helpers.gh(*args)
    if result.returncode != 0 and pr_helpers.missing_requested_labels(result, [LABEL]):
        pr_helpers.gh("label", "create", LABEL, "-R", repo)
        result = pr_helpers.gh(*args)
    return result.returncode == 0


def reconcile(gh_json, repo, log):
    """Bring each open issue's LABEL in step with its PR. A read that is not complete, or a write
    that fails, is logged and changes nothing more: the next pass recomputes from GitHub."""
    try:
        wanted = ready_issues(gh_json, repo)
        issues = eligibility.list_open_issue_labels(gh_json, repo)
    except Exception as error:
        log(f"{LABEL} mirror skipped: read raised {type(error).__name__}")
        return
    if wanted is None or issues is None:
        log(f"{LABEL} mirror skipped: open PRs or issues not fully read ({repo})")
        return
    issues = {int(number): labels for number, labels in issues.items()}
    changes = [(number, "add") for number, labels in sorted(issues.items()) if number in wanted and LABEL not in labels]
    changes += [(number, "remove") for number, labels in sorted(issues.items()) if number not in wanted and LABEL in labels]
    for number, action in changes:
        try:
            ok = add_label(repo, number) if action == "add" else pr_helpers.remove_labels(repo, number, LABEL)
        except Exception as error:
            ok, why = False, f": {type(error).__name__}"
        else:
            why = ""
        if not ok:
            log(f"{LABEL} mirror: {action} on #{number} failed{why}; retrying next pass")
