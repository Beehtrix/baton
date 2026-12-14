## Commits and pull requests

- **Conventional Commits.** A commit subject and a PR title read `<type>(<scope>): <summary>`: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `ci`; the scope is optional. Write the summary in the imperative or as a plain statement of the new behaviour, lowercase, no trailing period.
- **Squash merge only.** Each PR lands as one commit whose subject is the PR title, so the title must stand alone in `git log`.
- **One concern per PR.** It does what its issue asks and nothing unrelated; a refactor the change needs may come along, a drive-by cleanup gets its own PR.
- **PR body.** Say what changed and why, how it was checked, and every check you did not run. `Closes #N` links the issue it finishes.
- **Agent co-authorship.** A commit written with an agent keeps a `Co-Authored-By:` trailer naming it.
- **Never** force-push `main`, push to `main` directly, or merge a PR you weren't asked to merge.
