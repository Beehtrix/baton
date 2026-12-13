---
status: accepted
---

# Grok runs register the guard in grok's admin tier

Claude runs bind `bin/guard.sh` through settings passed at launch. Grok has no such switch. As of
grok 1.0.112 (checked on SER8 on 2026-12-13, #696): no CLI flag registers a hook; the
`GROK_CONFIG` and `GROK_CONFIG_PATH` overlays drop `hooks`; a project hook in
`<project>/.grok/hooks/` loads only with `--trust`; deleting a hook file stops its hooks at once;
and subagents go through the same hooks. In a dev or fix run the project is the agent's own
worktree, and its shell is not sandboxed, so any hook file the agent can reach can be removed
in the middle of the run.

We decide (#1044):

1. Grok runs register the guard in grok's admin tier, `/etc/grok/managed_config.toml`, as a
   `PreToolUse` handler with `failClosed`. The file is root-owned and always loaded, and a
   session cannot disable its hooks, so no agent can remove the guard.
2. The host's configuration repository installs that file. `bin/guard.sh` allows every call
   outside a baton run, so the owner's own grok sessions on the host are unaffected.
3. The runner refuses to start a Grok dev or fix run when the hook is not installed.

Why not `~/.grok/hooks/`: an agent's shell can delete it. Why not the worktree's
`.grok/hooks/`, as screenshot review does in a runner-owned project: in dev and fix the project
is the agent's writable worktree.
