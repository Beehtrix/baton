---
status: accepted (amended by ADR-0018, ADR-0032)
---

# The advisor may grant extra rounds one at a time, up to a configured limit

ADR 0008 lets the routine advisor grant one extra round when a review or spec loop reaches its
round limit (`max_review_rounds`, `max_spec_rounds`). The runner persists at most one advisor action
per reason and task episode. When the limit recurs after that action, the runner hands off without
calling the advisor again.

On #412 the spec loop reached `max_spec_rounds = 3`. The advisor granted round 4 because each round
had settled the previous points and the new ones were narrow and decidable. Round 4 still raised two
narrow, decidable points. The runner handed off without asking, although the case looked the same as
before. The owner then wrote those two points into the issue body by hand, and round 5 accepted the
spec. One extra round is too tight for a loop that is converging. Granting several rounds in advance
is the wrong fix: the advisor would have to predict convergence instead of observing it, and a loop
that keeps widening its scope would run all the granted rounds.

We decide:

- **One round per grant, a new decision after each round.** At the `review_limit` and `spec_limit`
  decision points, `extra_round` still grants exactly one round. When that round ends with points
  still open, the runner calls the advisor again, with a fresh snapshot that includes the new round.
  The advisor sees whether the open points shrank, repeat an earlier disagreement, or widen the
  scope, and chooses `extra_round` or `handoff` again.
- **A configured limit on grants.** `[advisor] max_extra_rounds` (an integer ≥ 0) limits the extra
  rounds granted at a round-limit decision point in one task episode. When it is reached, the runner
  hands off without calling the advisor. The default is `1`, which keeps today's behaviour; a host
  sets a higher value in its configuration. `0` means the advisor is never asked at a round limit. A
  repository entry may override the value, as it does for the other advisor keys.
- **The advisor knows its budget.** The snapshot states how many extra rounds this episode has used
  and how many remain, and gives the open points of every round. The prompt tells the advisor to
  hand off when the points repeat an earlier disagreement, need an owner decision, or are no
  narrower than the round before.
- **Other decision points are unchanged.** Step retries (`retry_step`, `retry_step_other_vendor`)
  and the other recovery actions keep ADR 0008's rule of one action per reason and task episode.
- **The handoff names the real cause.** When the limit is reached, the handoff says the advisor was
  not consulted, how many extra rounds were granted, and the last grant's reason, labelled as an
  earlier decision (#413).

This stays within ADR 0008's condition for live mode: every grant costs at most one more bounded
round followed by the existing handoff, and the runner revalidates each choice. The worst case of a
whole episode is `max_extra_rounds` more rounds, each reviewed and CI-gated as before.

## Considered options

- **One call grants 1–3 rounds.** One advisor call and the same worst case, but the advisor commits
  before it sees whether the loop converges, and a widening loop runs all granted rounds. Rejected.
- **No limit; the advisor decides each time.** Each call is cheap, but a model that keeps choosing
  `extra_round` turns the review loop into an unbounded one, which ADR 0008 rules out. Rejected.
- **Raise `max_review_rounds` / `max_spec_rounds`.** Every task would get more rounds whether or not
  they help, and no judgement would be applied. Rejected.
- **A runner rule that hands off when a reviewer repeats an earlier rejected point.** Reliably
  recognising a repeated point in free text needs judgement, which is the advisor's job; the snapshot
  gives it every round's points. Not added as a rule.

## Consequences

- Decision records and `granted()` count grants per decision point and task episode instead of
  testing for one. Records written before this change count as one grant. A completed round earns
  at most one grant, also after an interruption or when attempts compete: a reserved grant and its
  record count once, a reservation without a record stays spent, and closing the episode releases
  them. The limit applies as `used >= max_extra_rounds`, so a lowered override never reopens it.
- Grants spent in an episode bound further advisor calls; only grants applied to the current loop
  extend its round limit. A fresh review loop after a requeue starts with the normal allowance; a
  conflict re-review keeps its applied grants. A spec restart with no grant keeps today's
  one-more-round allowance. A spec restart after a grant restores the ceiling that grant set
  (the episode base plus the grant count) and does not raise it. A spec re-review of a moved head
  is a new loop with its own allowance: spent grants stay spent but do not extend it.
- The snapshot lists each round's open points newest first and bounds each round, so truncation
  drops the oldest rounds. When it cannot show enough to compare rounds, the advisor hands off.
- A higher `max_extra_rounds` adds at most one advisor call and one round per grant. A spec or review
  round costs far more than the advisor call.

ADR 0018 amends the rule that the advisor chooses only `extra_round` or `handoff` at `spec_limit`:
it also offers `adopt_review_points`, which spends one grant like `extra_round`.

## Revision record

- Issue #414: allow repeated one-round grants up to `[advisor] max_extra_rounds`.
- Issue #416 (spec round 1): add counting rules (one grant per completed round across interruptions,
  spent versus applied grants, `>=` cap, restarts keep the base limit) and a newest-first bounded
  snapshot, so no restart, crash or truncation adds a round without a decision.
- Issue #416 (spec round 2): a spec restart without a grant keeps its one-more-round allowance, and a
  moved-head spec re-review gets its own allowance without applying spent grants.
