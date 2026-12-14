## Secrets

- **Never commit a secret**: tokens, passwords, private keys, credentials files, `.env` files with real values. Real values live in the repository's secret store (its docs name it), and configuration refers to them by name.
- **Never print one.** To check which secret you hold, show only its length or prefix, or call an endpoint that identifies its owner.
- **Scan before you commit.** Run the repository's secret scan (gitleaks) before committing; CI runs the same check.
- **The allowlist is for non-secrets only**: public values and test fixtures that were never secret. A value that still works moves to the secret store; it is never allowlisted.
- **A leaked secret is rotated**, not just deleted: removing it from the tip leaves it in history.
