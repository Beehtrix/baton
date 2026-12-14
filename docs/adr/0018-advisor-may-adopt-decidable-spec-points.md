---
status: accepted (amended by ADR-0032)
---

# The advisor may adopt decidable spec points at the spec round limit

ADR 0014 lets the advisor choose only `extra_round` or `handoff` when a spec loop reaches its round
limit. On #440 the last review raised four points, each marked `decidable` by the reviewer and none
changing a recorded owner decision. The advisor handed off because the points were no narrower than
the round before, and the owner's whole answer was to adopt them as the review stated. The handoff
cost an owner round trip and decided nothing.

We decide (#446):

- At `spec_limit` the runner also offers `adopt_review_points` when every open point of the latest
  spec review is marked `decidable` and the snapshot shows all it needs to check them. The advisor
  may choose it only when adopting the points changes no decision the owner recorded: the issue
  body's owner sections, the owner's comments, or an accepted ADR's decision. Points that are not
  narrower than the round before do not block it; an `owner` point always does.
- The runner posts the adoption as an advisor-authored comment, with the advisor's backend and
  reason. It is never read as an owner comment, and a genuine owner comment takes precedence.
- An adoption is an ordinary `extra_round` grant: it spends one grant of `max_extra_rounds` and
  earns one revision and one independent spec review. The comment only informs; the round does not
  depend on it, so a crash before it is posted leaves a plain extra round under the same cap. At the
  cap the runner hands off without asking.

This keeps ADR 0008's condition for live mode: the worst wrong adoption costs one more bounded
revision and review, followed by the existing handoff, and the reviewer of that round still checks
the result. It is the spec-limit counterpart of ADR 0008's grounded answers: the advisor restates
what the reviewer found settled and makes no new owner decision.

`review_limit` gets no such action: the fixer already accepts or declines each review finding
(#428), so that loop needs no stand-in for the owner.
