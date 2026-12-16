---
status: accepted
---

# Single-vendor spec rounds use configured models

ADR 0057 let the spec loop continue when the previous phase's vendor was the only available choice. In #1120 this selected GPT-6.1 Sol for a Codex revision configured to run on GPT-6.2 Sol, solely because Codex had used GPT-6.2 Sol for the review. Model identity alone does not establish that a replacement is better for the phase.

For both spec review and revision, prefer a different role-eligible vendor and apply ADR 0002's short-block wait. When the previous phase's vendor is the only eligible runnable choice and the other eligible vendors are unavailable for the long term, start a fresh session using the model, effort, tier and phase route normally resolved for that role. The rule is the same for every vendor. A previous run's reported model is evidence for attribution and never changes the requested route. A provider's existing capacity fallback can still apply when capacity actually fails.

Keep vendor role grants, quota and credential gates, spec verification and owner gates. Record the actual reported vendor and model and indicate when a round used a fresh session on the same vendor. ADR 0002 still governs block horizons and ordinary code review, ADR 0004 governs route resolution and model evidence, and ADR 0005 governs screenshot review.

This supersedes ADR 0057. A fresh session gives less independence than another vendor. The configured route preserves the owner's expected quality and resource trade-off during a long outage while the cross-vendor preference still applies when available.

Decision issue: #1127.
