## Work in a git worktree

Other agents and people may be using a repository's main checkout at the same time.

- **Read-only work** (questions, reading code, reviews) stays in the main checkout.
- **Already in a worktree?** If you were started inside one (baton starts every agent in one), work there and don't create another.
- **New work:** before the first file change, fetch and create a worktree on a new branch from `origin/main`: `git fetch origin && git worktree add -b <type>/<topic> ../<repo>-wt-<topic> origin/main`, with `<type>` one of `feat`, `fix`, `docs`, `chore`, `refactor`, `test`.
- **Continuing a branch:** work where it is already checked out, or `git worktree add ../<repo>-wt-<topic> <branch>`.
- **Others' changes:** never edit, stash, reset or commit uncommitted changes in the main checkout that you didn't make.
- **Setup:** a new worktree has no untracked files. Copy the local files the work needs (env files) from the main checkout and run the repository's setup inside the worktree; the repository's own docs list both.
- **After the PR merges:** pull requests are squash-merged, so the branch's commits never become ancestors of `main` and `git branch --merged` won't list it. Confirm with `gh pr view <n> --json state` that it is `MERGED`, then `git worktree remove <path>`, `git branch -D <branch>`, and in the main checkout `git switch main && git pull --ff-only`. Do this yourself rather than telling the user that local `main` is behind.
