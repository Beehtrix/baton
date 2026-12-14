## Interface changes: expand, migrate, contract

`main` stays releasable after every merge: a release tagged between any two merges must work, and so must rolling back to the previous release. A change to an interface between parts that deploy separately (an API and its clients, a database schema and the code, a config key and the code that reads it, a website and the store extension or app that lags it) goes in steps:

1. **Expand:** the provider accepts both the old and the new form (a new optional field, a new endpoint, a nullable column, a defaulted config key). The previous release still works against it.
2. **Migrate:** callers move to the new form, each in its own PR.
3. **Contract:** remove the old form only once every deployed consumer has moved. A store extension or app counts as deployed until its release is live and older versions have aged out.

- Never plan two PRs that must ship together or merge in a set order to keep production working.
- If a change can't be split this way, put the new behaviour behind a switch whose default keeps today's behaviour, and flip it once both sides are live. Open the issue that removes the switch when you add it, so switches don't pile up.
- When drafting, write the steps as separate issues linked by *blocked by*, and say in each which form it keeps accepting.
