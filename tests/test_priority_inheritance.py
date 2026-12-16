"""A sub-issue without its own P label ranks with its nearest labelled ancestor (ADR 0055, #1047)."""
import pytest
from test_eligibility import FakeGH, labelled_by_owner

from baton import eligibility

REPO = "acme/app"
BASE = f"api repos/{REPO}/issues"


def tree_world(tree, *, listed=(), unreadable=()):
    """A FakeGH for TREE = {number: (labels, parent)}. The owner labelled ready-for-agent on LISTED;
    the `/parent` read of the UNREADABLE numbers fails."""
    gh = FakeGH()
    children = {}
    for number, (_, parent) in tree.items():
        if parent:
            children.setdefault(parent, []).append(number)

    def listing(args):
        if "ready-for-agent" in args:
            return [{"number": n, "author": {"login": "alice"}, "updatedAt": "t",
                     "labels": [{"name": x} for x in tree[n][0]],
                     "blockedBy": {"nodes": [], "totalCount": 0}} for n in listed]
        return [{"number": n, "labels": [{"name": x} for x in labels]} for n, (labels, _) in tree.items()]

    gh.answers["issue list"] = listing
    gh.answers["issue view"] = lambda args: {
        "number": int(args[2]), "author": {"login": "alice"}, "body": "scope", "state": "OPEN",
        "labels": [{"name": x} for x in tree[int(args[2])][0]], "blockedBy": {"nodes": [], "totalCount": 0}}
    for number, (_, parent) in tree.items():
        gh.answers[f"{BASE}/{number}/sub_issues?per_page=100"] = [[
            {"number": c, "state": "open"} for c in children.get(number, [])]]
        if number in unreadable:
            gh.answers[f"{BASE}/{number}/parent"] = None
        elif parent is not None:
            gh.answers[f"{BASE}/{number}/parent"] = {"number": parent}
        gh.answers[f"{BASE}/{number}/timeline?per_page=100"] = [[
            {"event": "parent_issue_added", "actor": {"login": "alice"}}]]
        gh.answers[f"{BASE}/{number}/events?per_page=100"] = (
            labelled_by_owner(number) if number in listed else [[]])
    return gh


def ranks(gh):
    return {c.number: c.priority for c in eligibility.ready_candidates(gh, REPO, owner="alice")}


def test_sub_issues_rank_with_the_nearest_labelled_ancestor_and_their_own_label_wins():
    gh = tree_world({
        1: (["ready-for-agent", "P1"], None),
        2: ([], 1), 3: ([], 1), 4: (["P3"], 1),
        5: ([], 1), 6: ([], 5),                 # under an unlabelled middle parent
        7: (["P2"], 1), 8: ([], 7),             # under a labelled middle parent
    }, listed=[1])
    assert ranks(gh) == {2: 1, 3: 1, 4: 3, 6: 1, 8: 2}
    ordered = [c.number for c in eligibility.ready_candidates(gh, REPO, owner="alice")]
    assert ordered == [2, 3, 6, 8, 4]


@pytest.mark.parametrize("own, expected", [([], 1), (["P3"], 3)])
def test_a_listed_sub_issue_ranks_by_its_own_label_else_by_the_ancestor(own, expected):
    gh = tree_world({1: (["ready-for-agent", "P1"], None), 2: (["ready-for-agent", *own], 1)}, listed=[1, 2])
    found = {c.number: c for c in eligibility.ready_candidates(gh, REPO, owner="alice")}
    assert found[2].priority == expected
    assert found[2].parent is None   # its own authorization stays


@pytest.mark.parametrize("listed", [(1, 2), (2, 1)])
def test_a_listed_middle_parent_passes_on_its_inherited_priority(listed):
    gh = tree_world({
        1: (["ready-for-agent", "P1"], None),
        2: (["ready-for-agent"], 1),
        3: ([], 2),
    }, listed=listed)
    assert ranks(gh) == {3: 1}
    assert eligibility.effective_priority(gh, REPO, 3, "alice", []) == 1


def test_an_issue_without_a_labelled_ancestor_or_label_ranks_after_p3():
    gh = tree_world({1: (["ready-for-agent"], None), 2: ([], 1), 3: (["P3"], 1)}, listed=[1])
    assert ranks(gh) == {2: 4, 3: 3}


def test_a_sub_issue_under_a_p0_parent_passes_a_full_cap(tmp_path):
    gh = tree_world({1: (["ready-for-agent", "P0"], None), 2: ([], 1)}, listed=[1])
    others = gh.answers["issue list"]
    gh.answers["issue list"] = lambda args: others(args) if "ready-for-agent" in args else [{"number": 5}]
    gh.answers["pr list"] = [{"number": 50, "headRefName": "agent/issue-5", "labels": []}]
    candidates, _ = eligibility.eligible_candidates(gh, REPO, tmp_path, owner="alice", cap=1)
    assert [(c.number, c.priority) for c in candidates] == [(2, 0)]


REVIEW = [{"number": 50, "headRefName": "agent/issue-2", "labels": [{"name": "agent-review"}]}]


def test_in_flight_work_of_an_unlabelled_sub_issue_ranks_with_its_ancestor(tmp_path):
    gh = tree_world({1: (["ready-for-agent", "P1"], None), 2: ([], 1)}, listed=[1])
    items = eligibility.in_flight_items(gh, REPO, tmp_path, REVIEW, owner="alice")
    assert [(i.number, i.rank) for i in items] == [("50", 1)]


def test_in_flight_work_ranks_4_when_the_parent_link_cannot_be_read_and_the_listing_holds(tmp_path):
    gh = tree_world({1: (["ready-for-agent", "P1"], None), 2: ([], 1)}, listed=[1], unreadable=[2])
    items = eligibility.in_flight_items(gh, REPO, tmp_path, REVIEW, owner="alice")
    assert [i.rank for i in items] == [4]
    gh.answers["pr list"] = REVIEW
    listing = eligibility.list_repository(gh, REPO, tmp_path, owner="alice", cap=3)
    assert not listing.failed and listing.rank == 4


def test_in_flight_work_with_its_own_label_or_no_issue_needs_no_walk(tmp_path):
    gh = tree_world({1: (["ready-for-agent", "P1"], None), 2: (["P2"], 1)}, listed=[1])
    items = eligibility.in_flight_items(gh, REPO, tmp_path, REVIEW, owner="alice")
    assert [i.rank for i in items] == [2]
    assert not [call for call in gh.calls if call[1:2] == [f"repos/{REPO}/issues/2/parent"]]
    (tmp_path / "pr-opening-9.json").write_text("{}")
    assert eligibility.NEVER in [i.rank for i in eligibility.in_flight_items(gh, REPO, tmp_path, [], owner="alice")]


def test_effective_priority_uses_the_issues_own_label_first():
    gh = tree_world({1: (["ready-for-agent", "P1"], None), 2: ([], 1), 3: ([], 2)}, listed=[1])
    assert eligibility.effective_priority(gh, REPO, 3, "alice", []) == 1
    assert eligibility.effective_priority(gh, REPO, 3, "alice", ["P2"]) == 2
    assert eligibility.effective_priority(gh, REPO, 1, "alice", ["ready-for-agent"]) == 4


def test_effective_priority_verifies_authorization_before_using_a_nearer_priority():
    tree = {1: (["ready-for-agent"], None), 2: (["P2"], 1), 3: ([], 2)}
    gh = tree_world(tree, listed=[1])
    assert eligibility.effective_priority(gh, REPO, 3, "alice", []) == 2
    unverified = tree_world(tree, listed=[1], unreadable=[2])
    assert eligibility.effective_priority(unverified, REPO, 3, "alice", []) == 4


def test_effective_priority_respects_the_depth_limit_across_a_listed_middle_parent():
    limit = eligibility.inherit.MAX_DEPTH
    tree = {number: ([], number - 1) for number in range(2, limit + 3)}
    tree[1] = (["ready-for-agent", "P1"], None)
    tree[2] = (["ready-for-agent"], 1)
    gh = tree_world(tree, listed=[1, 2])
    assert eligibility.effective_priority(gh, REPO, limit + 1, "alice", []) == 1
    assert eligibility.effective_priority(gh, REPO, limit + 2, "alice", []) == 4


def test_effective_priority_keeps_the_nearest_owner_labelled_ancestors_priority():
    gh = tree_world({
        1: (["ready-for-agent", "P1"], None),
        2: (["ready-for-agent", "P2"], 1),
        3: ([], 2),
    }, listed=[1, 2])
    assert ranks(gh) == {3: 2}
    assert eligibility.effective_priority(gh, REPO, 3, "alice", []) == 2
