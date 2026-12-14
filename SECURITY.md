# Security

Security fixes target the latest revision of `main`. Older releases have no separate maintenance
window.

## Reporting a vulnerability

Use **Security → Report a vulnerability** on this repository to send a private report when that
feature is available. Include the affected revision, the execution role and vendor, a minimal
reproduction, and the expected and observed permissions. Use dummy credentials in examples.
If private reporting is unavailable, open an issue asking for a private reporting channel without
including exploit details or credentials. Rotate any exposed credential immediately.

## Execution boundary

baton executes generated code, repository tests, package-manager scripts and configured hooks.
Treat these as code running with the runner account's access. Agent output and repository content
can contain prompt injection.

| Vendor | Controls | Limits |
| --- | --- | --- |
| Claude Code | CLI permissions and `bin/guard.sh` reject known operations | Shell command filters do not constrain everything an allowed interpreter, test or build can do. |
| Codex | CLI read-only or workspace-write sandbox; network configured by role | Reads and child processes follow the installed CLI's sandbox policy; dev/fix can use the network and configured cache directories. |
| Grok | GitHub credential overrides; changes checked after read-only runs | `--force --trust` is not host isolation. Restoring tracked files after a run cannot undo arbitrary side effects. |
| Antigravity (`agy`) | `--sandbox`, an exact `command(...)` allowlist from the repository's CI command, GitHub credential overrides; a failed write run is reset to its start commit and changes after a read-only run are reverted | The allowlist admits whole programs (an allowed interpreter or test runner can do more than its name suggests). Gemini models only; the model each run reports is checked against the one requested. |

Setting invalid GitHub tokens in a child process does not isolate credential files, SSH agents,
other ambient credentials, or the runner's home directory. The runner itself needs GitHub write
permissions to publish artifacts and merge eligible PRs. Repository secrets explicitly configured
for dev/fix are intentionally accessible to those runs.

Use a dedicated OS account on a disposable host or VM. Give it only the repositories, test
credentials and outbound access it needs. Keep production credentials, unrelated repositories,
host-management sockets and personal SSH agents outside that environment. Scope the runner's
GitHub token to the watched repositories and required operations. Keep integration credential
files owner-readable only (`chmod 600`), and keep raw run logs private. The runner's own env
files (`[linear]`, `[telegram]` and `[advisor] env_file`, and `[vendors.claude] env_file` with
Claude's `CLAUDE_CODE_OAUTH_TOKEN`) sit under `~/.config/baton/`, which `bin/guard.sh` keeps
Claude agents from reading. No agent inherits these keys; the setup-token goes only to the
`claude` processes baton starts, never to another vendor's agent, a verify hook or a CI command.
It is in those processes' environment, so a command a Claude run executes can read it.
A review handoff comment names the failed run's vendor and exit code but never quotes its run log; only the owner's Telegram notification carries the log's last lines, redacted.

Files in the secret directories (`~/.config/baton`, `~/.ssh`, `~/.config/gh`) must be regular
files, not symlinks: the guard protects only paths inside those directories, so a symlink's
target elsewhere is not protected. The guard checks `Read`, `Grep` and `Glob` calls; Bash
commands such as `rg` or `find` are not filtered.

The GitHub App key file (`[github_app] key_file`) is a secret entry of its own, wherever it sits:
the runner hands the configured path to Claude's guard as `BATON_AGENT_APP_KEY`, and the guard
denies `Read`, `Grep`, `Glob`, `Edit`, `Write`, `NotebookEdit` and `MultiEdit` on it, even in the
scratch directory. When the key is configured through a symlink, the link, its directory and its
target are all protected. Bash filtering covers only commands that name the path, its target,
either basename or the variable; a command that reaches the key without naming it is not caught.
Minted installation tokens are held in the runner's memory (`baton/github_app.py` `AppTokens`);
they are not written to disk or given to agents. Code running under the runner's account can still
reach the key file (ADR 0047, #756).

Host-side verify and gate hooks keep their definitions outside a PR, but execute the code being
tested. They do not create an execution sandbox. Review the first runs with `auto_merge = false`.

## External contributions

Anyone may report a bug or propose a change through a fork PR. Only a `ready-for-agent` label
whose latest label event was applied by the configured `owner` authorizes an external issue.
baton checks all event pages and skips issues when authorization cannot be verified; scheduled
and manual issue entry points use this rule. GitHub users with write or triage access can still
apply labels in the UI, but their `ready-for-agent` labels do not authorize baton. The owner
must remove and reapply those labels. The label authorizes using the issue body as task input:
inspect that body first and account for later edits by its author. Scanner labels alone
do not authorize external issues. Fork PRs are reviewed manually; baton does not automatically check out
and run them on its privileged host. Only trusted account comments are used as agent feedback.

CI for fork PRs runs on GitHub-hosted runners with read-only repository permissions. Keep custom
secrets out of that workflow and require maintainer approval for outside contributors. Do not
switch to `pull_request_target` to execute contributor code with write permissions or secrets.
