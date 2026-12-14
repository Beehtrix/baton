---
status: accepted
---

# Shared agent rules have one canonical copy in `docs/rules/`

The rules every agent follows in the repositories baton runs (how to write an ADR, how to draft
an issue, expand/migrate/contract, working in a worktree) were written by hand in several places:
the owner's global `~/.claude/CLAUDE.md`, each repository's `AGENTS.md` or the docs it points to,
baton's `CONTRIBUTING.md` and baton's prompt partials. On 2026-12-13 the ADR rules had five copies
and expand/migrate/contract had three on the day it was decided. The copies drift, and the global
CLAUDE.md can't serve as the canonical one: only Claude Code on the owner's Mac reads it, while
Codex, Grok and every agent baton runs on SER8 read only the repository they work in and baton's
prompts.

We decide (#1070):

1. **Canonical copy.** A shared rule lives in exactly one file under `docs/rules/` in this
   repository, in English. Baton's prompt partials include these files rather than restating
   them.
2. **Generated copies.** `task rules:sync` writes each rule into a marked block in the `AGENTS.md`
   of every repository baton runs (through a pull request) and into the owner's global CLAUDE.md
   (through chezmoi). The block's opening marker names its source and says to edit the source.
   Agents and people edit the source, never a block.
3. **Drift fails CI.** `task rules:check` in this repository's CI compares the blocks on each
   repository's `main` with their sources and fails on any difference.

A rule that only one repository needs stays in that repository's own docs, and a rule that only
the owner's Mac needs (tokens, shell habits) stays only in the global CLAUDE.md. Generated blocks
rather than links, because an agent on SER8 working in one repository can't read another
repository's files, and a link is followed less reliably than text already in context.
