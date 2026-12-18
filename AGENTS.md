# Agent notes for baton

Issue, PR and check conventions are in [CONTRIBUTING.md](CONTRIBUTING.md). The rules shared by every repository baton runs are generated at the end of this file from [docs/rules/](docs/rules/): edit the source and run `task rules:sync -- AGENTS.md <rule>...`, never a block.

## Reuse before you write

- **Search first.** Before adding a function, helper or prompt text, search the repository for one that does the same job. Call it or extend it; don't copy it.
- **Shared steps stay shared.** A step that vendors share stays in the shared module that runs it, such as the denial retry in `dispatch._dispatch` (`baton/dispatch.py`). A vendor module (`*_cli.py`) supplies its CLI's formats, the evidence the shared step reads (such as `Run.denial`) and its capability flags (ADR 0007); it does not reimplement the step.
- **Prompt text** shared by role templates lives in `bin/partials/` and is pulled in with a `{{> name}}` line, never pasted.
- **Second real caller.** Extract only when a second real caller exists; no abstraction for a hypothetical one. For module design see `mattpocock-skills:codebase-design`.
- **Two copies in one change become one.** When you write the same guard, comparison or setup block a second time and both copies are the same behaviour that should change together, extract it before committing (a helper, a fixture or a builder) and call it from both places. This is a second real caller, so it does not break the rule above.
- **Tests share setup through fixtures and builders**, not copied arrange blocks; a parametrized test beats near-identical copies.
- **The clone check gates the change.** After committing, run `bash bin/dup-check.sh` (part of the CI command; CONTRIBUTING.md). It scans the committed `HEAD`, needs the base ref (`origin/main`) locally and does not fetch, and fails on any new clone of 5 lines and 50 tokens. Remove the clone; don't silence it (no ignore markers, no threshold or scope changes). Where a host configures a verify hook (#638), the runner repeats the checks before pushing.

## Prior art

- **Prior art first.** Before designing recovery after an interrupted or crashed step (resume, replay, idempotent effects) or how agent runs execute (pods, sandboxes, workspaces, credentials), read [docs/research/prior-art-recovery-and-execution.md](docs/research/prior-art-recovery-and-execution.md). The issue or ADR names the design it follows, or why it departs.
- **Credit what you borrow.** A design taken from another project is cited with a link in the ADR or PR that adopts it. Copied code keeps its copyright and license notice, and its attribution goes into `NOTICE`.

<!-- BEGIN generated from wiloon/baton docs/rules/adr.md; edit the source -->
## Architecture decision records (ADRs)

An ADR records one decision in `docs/adr/` (or the directory the repository's own docs name).

- **When to write one.** Only when all three hold: the decision is hard to reverse, it would surprise a reader without the context, and it was a real trade-off. Everything else goes in the issue.
- **Keep it short.** A few sentences each for the context, the decision, why, and the consequences (what becomes easier or harder). Name a rejected option only where a reader would ask "why not X?". Implementation detail (module split, interfaces, steps, acceptance) goes in the issue, which stays editable.
- **One decision per ADR**, so it can later be replaced as a whole.
- **Numbering.** A new ADR takes the next number unused on every branch and worktree, not just on `main` (`git fetch && git log --all --name-only --format= -- <adr dir> | sort -u`).
- **A shared concept has one owner ADR.** A concept several features rely on (who may use AI, a credit balance, a tier, a quota, a device identifier) is defined in its concept ADR and only there. A feature ADR names the concept by its glossary term and says only what the feature does with it. The glossary entry gives a one-line definition and links the owner ADR. Before writing an ADR, look up the concepts it needs in the glossary and cite the ones that already have an owner.
- **Concept and mechanism apart.** A mechanism that feeds a concept (a daily allowance feeding AI access) gets its own ADR, so tuning the mechanism leaves the concept's ADR untouched.
- **Accepted ADRs keep their decision.** Wording, fact and link fixes are fine. The body states only the decision as it stands: what changed and why goes in the commit message and PR description, never in a revision-record section.
- **Supersede whole, don't amend in parts.** When a decision changes, write a new ADR that restates every rule still in force and names the ADR it supersedes and why; the old ADR stays in place with status `superseded by ADR-NNNN`. Don't leave the current rule spread across several ADRs. If only one of an old ADR's decisions changes, the old ADR held more than one decision; the new ADR restates the part that still stands. One exception: when a new concept ADR takes over a concept that older ADRs each restated, those older ADRs get `amended by ADR-NNNN` for that concept and keep the rest.
- **Status line.** Lowercase, the repository's own number padding (`ADR-146`, `ADR-0055`), nothing else on the line: `status: proposed`, `status: accepted`, `status: rejected` (considered and not adopted; kept so it isn't proposed again), `status: deprecated` (no longer applies and nothing replaces it), `status: superseded by ADR-NNNN`, `status: accepted (amended by ADR-NNNN)` (several: `amended by ADR-NNNN, ADR-MMMM`). No dates or explanations in the status; those belong in the newer ADR. A prose status is normalized when the ADR is next touched.
- **ADRs and issues link both ways.** An ADR states its own context: it may cite the issue or PR that prompted it by number, never as a stand-in for the context ("see #N for background"). An issue that implements an ADR links it, and once the ADR merges the prompting issue gets a comment with its path.
- **Experiment before a lasting decision.** When a design's benefit is still a guess (a new pipeline stage, a scheduling policy, a workflow change), first propose the smallest experiment that would show whether it works: behind a switch whose default keeps today's behaviour, limited to one repository or a share of the work where possible, with the measure and the review date written down. Until the data is in, the issue says it is an experiment, and the ADR is written once the data decides. Skip this for choices that are cheap to reverse or already backed by evidence.
<!-- END generated from wiloon/baton docs/rules/adr.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/issues.md; edit the source -->
## Drafting issues for a repository baton runs

The repository owner authorizes work; agents and other people draft and triage it.

- **Body structure.** `## Problem` (or `## Change` for planned work), `## Acceptance` (a checklist), `## Touches` (the modules or paths it changes), and `## Before release` only when the owner must act outside the repository before a release. A bug adds reproduction steps and the expected and observed behaviour.
- **Author marker.** An issue body drafted or rewritten outside baton's spec loop ends with one line naming the drafting vendor and model, replacing any existing marker: `<!-- baton-author: vendor=<vendor> model=<exact model id> -->`. It steers the first spec review to another vendor and grants nothing.
- **Small enough to dispatch.** Every issue that will be dispatched does one thing: at most 3 modules in `## Touches`, roughly 400 changed lines or less, one sub-project, and about 4 acceptance criteria. Above that, split it while drafting, with the owner, before it gets `ready-for-agent`: large work becomes GitHub sub-issues of a parent, linked by *blocked by*. Don't add size labels; if baton rates a sub-issue `L`, the split was too coarse.
- **Checkable acceptance.** Each criterion must be checkable by the agent in its own environment (the repository's docs say what that has). A check that needs another environment is either a manual check in the owner's pre-release list or its own issue that makes the case expressible in code.
- **Parent and sub-issues.** The owner can label a parent `ready-for-agent` to authorize its eligible descendants at every depth, provided every link down from that parent is owner-created, or label a selected sub-issue directly to authorize it independently. A direct label also authorizes eligible descendants of that sub-issue, but grants no authorization to its siblings or ancestors. Inherited authorization needs no label on the descendant; the pipeline never creates sub-issues. An issue's own hold labels or open blockers prevent it from becoming a candidate. Under inherited authorization, a hold label (`ready-for-human`, `needs-info`, `agent-wip`, `needs-verify`, `decision`, `owner-action`) or an open blocker on a parent pauses candidate selection through that parent's authorization. A descendant with its own owner label can qualify independently of those ancestor holds and blockers, except that `owner-action` on any open ancestor pauses both paths. A parent waits while any sub-issue is open; then an authorized parent (directly or by inheritance) gets a read-only closing check that closes it or hands it to the owner. A roadmap that is never dispatched gets `tracking`, never `ready-for-agent`.
- **Decision issues.** A new decision (hard to reverse, surprising without context, a real trade-off) first gets a short decision issue: label `decision`, never `ready-for-agent`. Its ADR PR says `Closes #N`. Every issue that implements the decision is marked *blocked by* the decision issue with GitHub's issue dependencies (a PR can't be a blocker), so it may get `ready-for-agent` at once; baton starts it after the ADR merge closes the decision issue.
- **Only the owner authorizes.** `ready-for-agent` counts only when the owner's login applied it.
- **Language.** Issues, PRs and commits are written in English. ADRs use the language the repository's own docs set, English by default.
<!-- END generated from wiloon/baton docs/rules/issues.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/expand-contract.md; edit the source -->
## Interface changes: expand, migrate, contract

`main` stays releasable after every merge: a release tagged between any two merges must work, and so must rolling back to the previous release. A change to an interface between parts that deploy separately (an API and its clients, a database schema and the code, a config key and the code that reads it, a website and the store extension or app that lags it) goes in steps:

1. **Expand:** the provider accepts both the old and the new form (a new optional field, a new endpoint, a nullable column, a defaulted config key). The previous release still works against it.
2. **Migrate:** callers move to the new form, each in its own PR.
3. **Contract:** remove the old form only once every deployed consumer has moved. A store extension or app counts as deployed until its release is live and older versions have aged out.

- Never plan two PRs that must ship together or merge in a set order to keep production working.
- If a change can't be split this way, put the new behaviour behind a switch whose default keeps today's behaviour, and flip it once both sides are live. Open the issue that removes the switch when you add it, so switches don't pile up.
- When drafting, write the steps as separate issues linked by *blocked by*, and say in each which form it keeps accepting.
<!-- END generated from wiloon/baton docs/rules/expand-contract.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/worktree.md; edit the source -->
## Work in a git worktree

Other agents and people may be using a repository's main checkout at the same time.

- **Read-only work** (questions, reading code, reviews) stays in the main checkout.
- **Already in a worktree?** If you were started inside one (baton starts every agent in one), work there and don't create another.
- **New work:** before the first file change, fetch and create a worktree on a new branch from `origin/main`: `git fetch origin && git worktree add -b <type>/<topic> ../<repo>-wt-<topic> origin/main`, with `<type>` one of `feat`, `fix`, `docs`, `chore`, `refactor`, `test`.
- **Continuing a branch:** work where it is already checked out, or `git worktree add ../<repo>-wt-<topic> <branch>`.
- **Others' changes:** never edit, stash, reset or commit uncommitted changes in the main checkout that you didn't make.
- **Setup:** a new worktree has no untracked files. Copy the local files the work needs (env files) from the main checkout and run the repository's setup inside the worktree; the repository's own docs list both.
- **After the PR merges:** pull requests are squash-merged, so the branch's commits never become ancestors of `main` and `git branch --merged` won't list it. Confirm with `gh pr view <n> --json state` that it is `MERGED`, then `git worktree remove <path>`, `git branch -D <branch>`, and in the main checkout `git switch main && git pull --ff-only`. Do this yourself rather than telling the user that local `main` is behind.
<!-- END generated from wiloon/baton docs/rules/worktree.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/commits-prs.md; edit the source -->
## Commits and pull requests

- **Conventional Commits.** A commit subject and a PR title read `<type>(<scope>): <summary>`: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `ci`; the scope is optional. Write the summary in the imperative or as a plain statement of the new behaviour, lowercase, no trailing period.
- **Squash merge only.** Each PR lands as one commit whose subject is the PR title, so the title must stand alone in `git log`.
- **One concern per PR.** It does what its issue asks and nothing unrelated; a refactor the change needs may come along, a drive-by cleanup gets its own PR.
- **PR body.** Say what changed and why, how it was checked, and every check you did not run. `Closes #N` links the issue it finishes.
- **Agent co-authorship.** A commit written with an agent keeps a `Co-Authored-By:` trailer naming it.
- **Never** force-push `main`, push to `main` directly, or merge a PR you weren't asked to merge.
<!-- END generated from wiloon/baton docs/rules/commits-prs.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/secrets.md; edit the source -->
## Secrets

- **Never commit a secret**: tokens, passwords, private keys, credentials files, `.env` files with real values. Real values live in the repository's secret store (its docs name it), and configuration refers to them by name.
- **Never print one.** To check which secret you hold, show only its length or prefix, or call an endpoint that identifies its owner.
- **Scan before you commit.** Run the repository's secret scan (gitleaks) before committing; CI runs the same check.
- **The allowlist is for non-secrets only**: public values and test fixtures that were never secret. A value that still works moves to the secret store; it is never allowlisted.
- **A leaked secret is rotated**, not just deleted: removing it from the tip leaves it in history.
<!-- END generated from wiloon/baton docs/rules/secrets.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/config-comments.md; edit the source -->
## Comments in configuration and code

A comment says why the thing is the way it is now: the reason for a value, a constraint, what to know before changing it.

- **No change history** ("changed from A to B on <date>", "used to be…"). History belongs in commit messages and PR descriptions, decisions in ADRs, work in issues; a comment may cite their numbers.
- **When you change a value, rewrite the comment beside it** so it gives the new value's reason; don't append a history line below.
- **A history comment you touch** is folded into one "why" sentence; there is no separate cleanup PR.
<!-- END generated from wiloon/baton docs/rules/config-comments.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/owner-session.md; edit the source -->
## Acting on GitHub with the owner's login

An interactive session may act on GitHub with the owner's login, so GitHub can't tell what the owner typed from what a session did on the owner's instruction. Make every session action visible as such.

- **Footer on text a session writes** (comments, issue and PR bodies, review replies):
  ```
  <sub>Posted by <tool> (<exact model id>) on behalf of @<owner>, in an owner-approved interactive session.</sub>
  <!-- owner-session: vendor=<vendor> model=<exact model id> -->
  ```
  An issue body keeps its `baton-author` marker after it.
- **Actions without text** (labels, priority, close, reopen, merge, sub-issue and dependency links): post one comment per changed item listing what was done, with the footer. A close or merge gets its own comment.
- **Exception, until wiloon/baton#1052 confirms baton still reads them as the owner's:** "Owner answer" replies to spec questions, fix instructions posted before `agent-fix`, and `/baton` commands carry no footer; list those actions in a separate footer comment instead.
- The footer is attribution only. Authority is still the owner's login and the owner's approval in the session.
<!-- END generated from wiloon/baton docs/rules/owner-session.md -->

<!-- BEGIN generated from wiloon/baton docs/rules/domain.md; edit the source -->
## Domain-driven design

Every repository names things in one shared language. The rules after the first apply to application code; configuration and infrastructure repositories follow only the first.

- **Ubiquitous language.** Name types, functions, tests, UI states, issues and config keys with the terms in the repository's `GLOSSARY.md` and its ADRs. Don't drift to a synonym the glossary avoids. A missing or fuzzy term is settled in the glossary (the `domain-modeling` skill) before it spreads into code.
- **Bounded contexts.** A repository is one context with one root `GLOSSARY.md` until two parts use the same word for different things; then each context gets its own glossary, and a context map says how they relate.
- **A domain core free of frameworks and I/O.** Business rules live in plain modules that import no HTTP, SQL, UI framework, browser or platform API, file system, clock or network client.
- **I/O enters through the constructor or the parameter list.** Repositories, API clients, storage, clocks and platform wrappers are passed in as interfaces, so the core runs in unit tests on fakes with no database or network.
- **Edges stay thin.** HTTP handlers, CLI entry points, UI components, workers and scripts translate input into domain calls and results into output. A rule found in an edge is moved into the core.
- **Legacy code shrinks as you touch it.** When a change lands in a file that mixes rules with wiring, pin the behaviour you touch with tests, then move that rule into the core; leave the rest for its own change.
- **Plain stays plain.** A CRUD endpoint, a static view or a thin script gets no service layer for its own sake. Tactical patterns (aggregates, entities, value objects, domain events) are used where the domain is complex enough to need them, not by default.
<!-- END generated from wiloon/baton docs/rules/domain.md -->
