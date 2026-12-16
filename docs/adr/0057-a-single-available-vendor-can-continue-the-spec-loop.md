---
status: superseded by ADR-0058
---

# A single available vendor can continue the spec loop

Baton alternates specification review and revision across vendors. The code-review fallback already allows a fresh session when no different model is available. The specification loop can still wait indefinitely when its only available vendor used the same model in the previous phase. In #1120, Codex completed the review, Claude had a confirmed provider access denial, and both Codex specification phases resolved to the same model.

For spec review and revision, prefer a different role-eligible vendor. Apply the short-block wait in ADR 0002 before using the previous phase's vendor. When the previous vendor is the only eligible runnable choice and the other eligible vendors are unavailable for the long term, use a configured model known to differ from the model reported by the previous phase when one is available. Otherwise start a fresh session on the role's configured model. This also applies when the previous phase did not report a model. Each run uses its phase's normal inputs and records its reported vendor, reported model, and whether the fallback used a verified distinct model or fresh context.

The fallback preserves vendor role grants, quota and credential gates, and the task's normal specification, verification, and owner gates. Each vendor can cover only its supported and granted roles. ADR 0005 continues to govern screenshot review. ADR 0002 continues to govern code review and block horizons. This ADR takes over the single-vendor specification fallback from ADRs 0002 and 0004. ADR 0004 still governs configured model routes and actual model evidence.

Fresh context provides less independence than a distinct model or vendor. Treating it as a last resort lets specification work advance during a long vendor outage without removing the preference for independent review.

Decision issue: #1121.
