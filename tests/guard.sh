#!/usr/bin/env bash
# Offline checks of what stays in bash: guard.sh decisions, the prompts' shell rule and the
# settings files. The runner itself is Python (tests/test_*.py).
set -eu
BIN=$(cd "$(dirname "$0")/../bin" && pwd)
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT
STATE="$TEST_ROOT/state"; mkdir -p "$STATE"
# The agent worktree as guard.sh sees it. It need not exist, and it must not sit under /tmp
# or behind a symlink (macOS mktemp: /var -> /private/var).
WT=/nonexistent/baton-guard-wt
# The run's scratch directory (#306): <state>/repos/<owner>/<repo>/scratch.
REPOS="$TEST_ROOT/root/repos"; SCRATCH="$REPOS/owner/app/scratch"; mkdir -p "$SCRATCH"
fail() { echo "FAIL: $*" >&2; exit 1; }
for vendor in grok codex grok; do
  decision=$(printf '{"tool_name":"Write","tool_input":{"content":"by=%s"}}' "$vendor" \
    | BATON_AGENT=1 BATON_AGENT_LOGS="$STATE" bash "$BIN/guard.sh")
  [[ "$(jq -r '.hookSpecificOutput.permissionDecision' <<<"$decision")" == deny ]] || fail "guard $vendor"
done
# #544: without BATON_AGENT_LOGS the guard still denies but writes nothing under $HOME's logs root.
NOLOG_HOME="$TEST_ROOT/nolog-home"; mkdir -p "$NOLOG_HOME/.local/state/baton/logs"
decision=$(printf '{"tool_name":"Write","tool_input":{"content":"by=grok"}}' \
  | env -u BATON_AGENT_LOGS HOME="$NOLOG_HOME" BATON_AGENT=1 bash "$BIN/guard.sh" 2>/dev/null)
[[ "$(jq -r '.hookSpecificOutput.permissionDecision' <<<"$decision")" == deny ]] || fail "guard deny without BATON_AGENT_LOGS"
found=$(find "$NOLOG_HOME/.local/state/baton/logs" -mindepth 1) || fail "find under the logs root failed"
[[ -z "$found" ]] || fail "guard wrote under the logs root without BATON_AGENT_LOGS"
# Stderr is a pipe whose reader is gone: the decision must still come out (no SIGPIPE).
CLOSED_PIPE='import os, subprocess, sys
r, w = os.pipe()
os.close(r)
sys.exit(subprocess.run(["bash", sys.argv[1]], stderr=w).returncode)'
decision=$(printf '{"tool_name":"Write","tool_input":{"content":"by=grok"}}' \
  | env -u BATON_AGENT_LOGS HOME="$NOLOG_HOME" BATON_AGENT=1 python3 -I -c "$CLOSED_PIPE" "$BIN/guard.sh")
[[ "$(jq -r '.hookSpecificOutput.permissionDecision' <<<"$decision")" == deny ]] || fail "guard deny with a closed stderr pipe"
[[ -s "$STATE/guard.log" ]] || fail "guard.log missing with BATON_AGENT_LOGS set"
# Implementers commit but never push or write to GitHub; a spec reviewer is read-only.
guard_field() {   # FIELD ROLE TOOL_JSON -> the hook output's field, none when the guard stays silent
  local out d
  # A hook that exits nonzero is a hook failure, never silence.
  out=$(printf '%s' "$3" | BATON_AGENT=1 BATON_AGENT_ROLE=$2 BATON_AGENT_WORKTREE="$WT" BATON_AGENT_LOGS="$STATE" \
    BATON_AGENT_SCRATCH="${GUARD_SCRATCH-$SCRATCH}" bash "$BIN/guard.sh") || { echo "hook-failed"; return; }
  d=$(jq -r ".hookSpecificOutput.$1 // empty" <<<"$out") || { echo "parse-failed"; return; }
  echo "${d:-none}"
}
guard_decision() { guard_field permissionDecision "$1" "$2"; }   # ROLE TOOL_JSON -> deny, or none
guard_reason() { guard_field permissionDecisionReason "$1" "$2"; }
bash_json() {   # COMMAND -> Bash tool JSON
  jq -nc --arg c "$1" '{tool_name:"Bash",tool_input:{command:$c}}'
}
ALL_ROLES=(dev fix review screenshot_review spec_review spec scan)
# #306: each role writes its own repository's scratch directory, never /tmp, another
# repository's scratch or the runner's records next to its own.
write_to() {   # TOOL PATH -> tool JSON
  jq -nc --arg t "$1" --arg p "$2" '{tool_name:$t,tool_input:{file_path:$p,content:"a",old_string:"a",new_string:"b"}}'
}
expect() {   # WANT ROLE PATH
  local tool got
  for tool in Write Edit; do
    got=$(guard_decision "$2" "$(write_to "$tool" "$3")")
    [[ $got == "$1" ]] || fail "guard-scratch $tool $2 $3: want $1, got $got"
  done
}
mkdir -p "$REPOS/other/shop/scratch"
ln -s "$TEST_ROOT/root" "$TEST_ROOT/linked-root"
for role in "${ALL_ROLES[@]}"; do
  expect none "$role" "$SCRATCH/out.md"
  for f in "$REPOS/other/shop/scratch/out.md" /tmp/baton-out.md "$REPOS/owner/app/lock" "$REPOS/owner/app/scratch-x" \
    "$SCRATCH/../lock"; do
    expect deny "$role" "$f"
  done
  case "$role" in
    dev|fix|spec) expect none "$role" "$WT/x" ;;
    *) expect deny "$role" "$WT/x" ;;
  esac
  GUARD_SCRATCH="$TEST_ROOT/linked-root/repos/owner/app/scratch"
  expect none "$role" "$GUARD_SCRATCH/out.md"
  expect none "$role" "$SCRATCH/out.md"
  # Unset or empty: no extra path, and never a match on /*.
  GUARD_SCRATCH=
  for f in "$SCRATCH/out.md" /tmp/baton-out.md /etc/x /x; do expect deny "$role" "$f"; done
  unset GUARD_SCRATCH
  decision=$(write_to Write /etc/x | env -u BATON_AGENT_SCRATCH BATON_AGENT=1 BATON_AGENT_ROLE="$role" \
    BATON_AGENT_WORKTREE="$WT" BATON_AGENT_LOGS="$STATE" bash "$BIN/guard.sh" | jq -r '.hookSpecificOutput.permissionDecision')
  [[ $decision == deny ]] || fail "guard-scratch unset $role"
done
[[ $(guard_decision dev '{"tool_name":"Bash","tool_input":{"command":"git push origin HEAD"}}') == deny ]] || fail guard-dev-push
[[ $(guard_decision dev '{"tool_name":"Bash","tool_input":{"command":"gh pr create --fill"}}') == deny ]] || fail guard-dev-pr
[[ $(guard_decision dev '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"}}') == none ]] || fail guard-dev-commit
[[ $(guard_decision spec_review '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"}}') == deny ]] || fail guard-spec-review-commit
git_c_commit=$(bash_json "git -C $WT commit -m x")
git_c_add=$(bash_json "git -C $WT add file")
git_c_push=$(bash_json "git -C $WT push")
[[ $(guard_decision spec "$git_c_commit") == none ]] || fail guard-spec-git-c-commit
[[ $(guard_decision spec "$git_c_add") == none ]] || fail guard-spec-git-c-add
[[ $(guard_decision spec "$git_c_push") == deny ]] || fail guard-spec-git-c-push
[[ $(guard_decision spec_review "$git_c_commit") == deny ]] || fail guard-spec-review-git-c-commit
# #84: test files in the worktree may hold vendor markers as fixtures; anything the runner
# could post (scratch files) and non-test code still may not.
marker_write() {   # PATH [VENDOR] -> Write tool JSON whose content holds a vendor marker
  jq -nc --arg p "$1" --arg v "${2:-codex}" '{tool_name:"Write",tool_input:{file_path:$p,content:("<!-- baton-fix by=" + $v + " -->")}}'
}
marker_edit() {   # PATH [VENDOR]
  jq -nc --arg p "$1" --arg v "${2:-grok}" '{tool_name:"Edit",tool_input:{file_path:$p,old_string:"a",new_string:("by=" + $v)}}'
}
for f in tests/test_review.py pkg/review_test.go src/review.test.ts web/__tests__/x.js test/x.py; do
  [[ $(guard_decision dev "$(marker_write "$WT/$f")") == none ]] || fail "guard-marker-test-file $f"
  [[ $(guard_decision fix "$(marker_edit "$WT/$f")") == none ]] || fail "guard-marker-test-edit $f"
done
for f in "$WT/baton/review.py" "$WT/README.md" "$SCRATCH/reply.md" "$SCRATCH/tests/reply.md" "$WT/tests/../baton/x.py"; do
  [[ $(guard_decision dev "$(marker_write "$f")") == deny ]] || fail "guard-marker-non-test $f"
done
# Reserved vendor names, grok and the legacy grok included, on the shell path and the
# protected Write/Edit path; test files stay exempt from the latter.
for v in codex grok grok; do
  [[ $(guard_decision dev "$(bash_json "echo by=$v > tests/x")") == deny ]] || fail "guard-marker-bash $v"
  for tool in marker_write marker_edit; do
    [[ $(guard_decision dev "$($tool "$WT/baton/x.py" "$v")") == deny ]] || fail "guard-$tool $v"
    [[ $(guard_decision dev "$($tool "$WT/tests/x.py" "$v")") == none ]] || fail "guard-$tool-test-file $v"
  done
done
# #571: only the printing forms of export are denied, on every line, heredoc bodies included.
bash_reason() {   # COMMAND -> "none" or "deny: <reason>"
  local out
  out=$(bash_json "$1" \
    | BATON_AGENT=1 BATON_AGENT_ROLE=dev BATON_AGENT_WORKTREE="$WT" BATON_AGENT_LOGS="$STATE" \
      BATON_AGENT_SCRATCH="$SCRATCH" bash "$BIN/guard.sh" | jq -r '.hookSpecificOutput | "\(.permissionDecision // "none"): \(.permissionDecisionReason // "")"')
  out=${out%: }
  echo "${out:-none}"
}
env_deny() { [[ $(bash_reason "$1") == "deny: baton guard: no dumping the environment" ]] || fail "guard-env-deny [$1]: $(bash_reason "$1")"; }
env_pass() { [[ $(bash_reason "$1") == none ]] || fail "guard-env-pass [$1]: $(bash_reason "$1")"; }
heredoc=$'python3 -I - <<\'EOF\'\nexport const A = 1\nexport function f() {}\nexport default A\nEOF'
env_pass "$heredoc"
env_deny "$heredoc"$'\nexport -p'
env_deny "$heredoc"$'\nprintenv'
for c in 'export -p' 'export -fp' 'export -pf' 'export -p -f' 'export' 'export -n' 'export -f' 'export --' 'export -n --' \
  'env' 'printenv' 'printenv HOME' 'export FOO=1; export -p' 'export FOO=$(printenv)' 'true && export' \
  'export $(true)' 'export $(echo -p)' 'export -n $(true)' 'export $`echo -p`' \
  'printenv;' 'printenv&true' 'printenv|cat' '`printenv`' \
  'export > /tmp/x' 'export >/tmp/x' 'export 2>/dev/null'; do
  env_deny "$c"
done
for c in 'export FOO=$(echo bar)' 'export FOO=1' 'export FOO' 'export -n FOO' 'export -f foo' \
  'export FOO=1 > /dev/null' 'exportx' 'echo export'; do env_pass "$c"; done
# #75: the fixer edits the description through a scratch file; create/edit go through the runner.
[[ $(guard_decision fix '{"tool_name":"Bash","tool_input":{"command":"gh pr create --fill"}}') == deny ]] || fail guard-fix-pr-create
[[ $(guard_decision fix '{"tool_name":"Bash","tool_input":{"command":"gh pr edit 1 --body x"}}') == deny ]] || fail guard-fix-pr-edit
[[ $(guard_decision fix '{"tool_name":"Bash","tool_input":{"command":"gh pr view 1"}}') == none ]] || fail guard-fix-pr-view
[[ $(guard_decision fix "$(write_to Write "$SCRATCH/fix-1.md.body")") == none ]] || fail guard-fix-body-artifact
# #621: the fixer has no GitHub issue or PR write access, with aliases and -R/--repo placement.
fix_bash() { guard_decision fix "$(bash_json "$1")"; }
for c in 'gh issue create --title x' 'gh issue new --title x' 'gh issue edit 1 --body x' 'gh issue comment 1 -b x' \
  'gh issue close 1' 'gh issue reopen 1' 'gh issue lock 1' 'gh issue unlock 1' 'gh issue pin 1' 'gh issue unpin 1' \
  'gh issue develop 1' 'gh -R o/r issue create --title x' 'gh --repo o/r issue create --title x' \
  'gh -R=o/r issue create' 'gh --repo=o/r issue create' 'gh pr new --fill' 'gh pr ready 1' 'gh pr review 1 --approve' \
  'gh -R o/r pr edit 1 --body x' 'gh --repo o/r pr review 1'; do
  [[ $(fix_bash "$c") == deny ]] || fail "guard-fix-gh-write [$c]"
done
for c in 'gh issue view 1' 'gh pr view 1' 'gh pr diff 1' 'gh pr checks 1' 'gh -R o/r issue view 1' 'gh --repo o/r pr view 1'; do
  [[ $(fix_bash "$c") == none ]] || fail "guard-fix-gh-read [$c]"
done
# #665: every gh rule, for every role, matches an optional -R/--repo flag before the noun and the `new` alias.
gh_want() {   # WANT COMMAND ROLE...
  local want=$1 cmd=$2 role
  shift 2
  for role in "$@"; do
    [[ $(guard_decision "$role" "$(bash_json "$cmd")") == "$want" ]] \
      || fail "guard-gh-$want $role [$cmd]"
  done
}
for c in 'gh -R o/r pr merge 1' 'gh --repo=o/r pr merge 1' 'gh -R o/r release delete v1' 'gh --repo o/r secret set X' \
  'gh --repo o/r issue delete 1' 'gh -R o/r pr close 1'; do gh_want deny "$c" "${ALL_ROLES[@]}"; done
for c in 'gh issue new --title x' 'gh pr new --fill' 'gh -R o/r issue new --title x' 'gh --repo=o/r pr new --fill' \
  'gh -R o/r issue create --title x' 'gh --repo o/r issue comment 1 -b x' 'gh -R=o/r pr edit 1 --body x'; do
  gh_want deny "$c" dev review screenshot_review spec_review spec scan
done
gh_want deny 'gh -R o/r pr comment 1 -b x' review screenshot_review fix dev
for c in 'gh issue view 1' 'gh issue list' 'gh pr view 1' 'gh pr diff 1' 'gh pr checks 1' 'gh pr list'; do
  for prefix in '' '-R o/r ' '--repo=o/r '; do gh_want none "gh $prefix${c#gh }" "${ALL_ROLES[@]}"; done
done
for c in 'gh -R o/r; pr edit 1 --body x' 'gh -R o/r && pr merge 1' 'gh --repo o/r | pr merge 1'; do gh_want none "$c" fix dev spec; done
gh_want none 'printf "%s\n" "$(gh -R o/r)" pr merge' "${ALL_ROLES[@]}"
gh_want deny 'echo hi; gh -R o/r pr edit 1 --body x' fix dev spec
# #84: the dev/fix settings run each repo's own checks, Python included.
dev_allows() {
  local rule pattern
  while IFS= read -r rule; do
    pattern=${rule#Bash(}; pattern=${pattern%)}
    [[ $1 == $pattern ]] && return 0
  done < <(jq -r '.permissions.allow[] | select(startswith("Bash("))' "$BIN/settings.json")
  return 1
}
for cmd in "uv run --frozen pytest -q" "python3 -m pytest -q" "pytest -q tests/test_review.py"; do
  dev_allows "$cmd" || fail "dev settings do not allow $cmd"
done
# Check the settings patterns as well as the guard: silence from the hook alone
# does not allow a command in Claude's dontAsk mode.
settings_match() { # allow|deny COMMAND
  local rule pattern
  while IFS= read -r rule; do
    pattern=${rule#Bash(}; pattern=${pattern%)}
    [[ $2 == $pattern ]] && return 0
  done < <(jq -r --arg kind "$1" '.permissions[$kind][] | select(startswith("Bash("))' "$BIN/spec-settings.json")
  return 1
}
for cmd in "git add file" "git commit -m x" "git -C $WT add file" "git -C $WT commit -m x"; do
  settings_match allow "$cmd" || fail "spec settings do not allow $cmd"
  ! settings_match deny "$cmd" || fail "spec settings deny $cmd"
done
settings_match deny "git -C $WT push" || fail spec-settings-git-c-push
! settings_match allow "git -C $WT push" || fail spec-settings-allow-git-c-push
[[ $(guard_decision spec_review "{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"$WT/x\",\"content\":\"a\"}}") == deny ]] || fail guard-spec-review-write
[[ $(guard_decision spec_review '{"tool_name":"Bash","tool_input":{"command":"gh issue comment 1 --body x"}}') == deny ]] || fail guard-spec-review-comment
# The screenshot reviewer is read-only like the code reviewer; the runner publishes its comment.
[[ $(guard_decision screenshot_review '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"}}') == deny ]] || fail guard-screenshot-review-commit
[[ $(guard_decision screenshot_review '{"tool_name":"Bash","tool_input":{"command":"git push origin HEAD"}}') == deny ]] || fail guard-screenshot-review-push
[[ $(guard_decision screenshot_review '{"tool_name":"Bash","tool_input":{"command":"gh pr comment 1 --body x"}}') == deny ]] || fail guard-screenshot-review-comment
[[ $(guard_decision screenshot_review '{"tool_name":"Bash","tool_input":{"command":"gh pr edit 1 --body x"}}') == deny ]] || fail guard-screenshot-review-edit
[[ $(guard_decision screenshot_review "{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"$TEST_ROOT/x\",\"content\":\"a\"}}") == deny ]] || fail guard-screenshot-review-write
[[ $(guard_decision screenshot_review "$(write_to Write "$SCRATCH/screenshot-review-1-1.md")") == none ]] || fail guard-screenshot-review-artifact
# Claude runs in dontAsk mode: a compound command (`cd x; F=y; wc $F`) is denied
# even when each part is allowed. Every prompt Claude can get must say so. The spec reviser's
# line comes from the adapter, so test_prompts.py checks its rendered prompt.
for prompt in review spec-review; do
  grep -q 'one command per call' "$BIN/$prompt-prompt.md" || fail "shell rule missing in $prompt-prompt.md"
done
# The dev prompt resolves a guidance slot and the fix prompt includes the shared partial (#463);
# test_prompts.py checks the rendered wording.
grep -q '{{SHELL_GUIDANCE}}' "$BIN/dev-prompt.md" || fail "shell guidance slot missing in dev-prompt.md"
grep -q '{{> shell-denials}}' "$BIN/fix-prompt.md" || fail "shell-denials include missing in fix-prompt.md"
grep -q 'one simple command per call' "$BIN/partials/shell-denials.md" || fail "shell rule missing in shell-denials.md"
# Every Claude call pays for the skills, tools and connectors it is shown. Unattended
# runs keep the Matt skills and the coding tools, and see nothing else.
for s in settings review-settings spec-settings scan-settings; do
  jq -e '.disableClaudeAiConnectors == true and .disableBundledSkills == true
    and .skillOverrides["anthropic-skills:docx"] == "off" and .skillOverrides.omarchy == "off"
    and ([.skillOverrides | keys[] | select(startswith("mattpocock-skills"))] | length == 0)
    and (.permissions.deny | index("ScheduleWakeup") and index("RemoteTrigger") and index("CronCreate"))' \
    "$BIN/$s.json" >/dev/null || fail "$s.json does not trim the unattended context"
done
# #355: paths are resolved by guard.sh's own resolve_path (macOS has no `realpath -m`). These
# cases need real files, so the worktree is now a real directory given as its physical path.
RT=$(cd "$TEST_ROOT" && pwd -P)
WT="$RT/wt"; OUT="$RT/outside"; mkdir -p "$WT/sub" "$OUT"
read_of() { jq -nc --arg p "$1" '{tool_name:"Read",tool_input:{file_path:$p}}'; }
decides() {   # LABEL WANT ROLE TOOL_JSON
  local got
  got=$(guard_decision "$3" "$4")
  [[ $got == "$2" ]] || fail "guard-path $1: want $2, got $got"
}
ln -s "$OUT/missing" "$WT/dangling"
ln -s "$OUT" "$WT/sub/out"
ln -s loop-b "$WT/loop-a"; ln -s loop-a "$WT/loop-b"
decides dangling deny dev "$(write_to Write "$WT/dangling")"
decides after-missing deny dev "$(write_to Write "$WT/sub/nope/../out/f")"
(cd "$WT" && decides relative-inside none dev "$(write_to Write sub/f)")
(cd "$OUT" && decides relative-outside deny dev "$(write_to Write sub/f)")
(cd "$WT/sub/out" && decides relative-symlinked-cwd deny dev "$(write_to Write f)")
decides loop-write deny dev "$(write_to Write "$WT/loop-a/f")"
decides loop-read deny dev "$(read_of "$WT/loop-a/f")"
decides plain-read none dev "$(read_of "$WT/sub/f")"
decides empty-write deny dev "$(write_to Write '')"
decides empty-read deny dev "$(read_of '')"
# A failing readlink or pwd -P (here: a removed working directory) denies too.
mkdir -p "$RT/shim" "$RT/gone"
printf '#!/bin/sh\nexit 1\n' > "$RT/shim/readlink"; chmod +x "$RT/shim/readlink"
ln -s sub "$WT/inner"
decides inner-link none dev "$(write_to Write "$WT/inner/f")"
PATH="$RT/shim:$PATH" decides readlink-fails-write deny dev "$(write_to Write "$WT/inner/f")"
PATH="$RT/shim:$PATH" decides readlink-fails-read deny dev "$(read_of "$WT/inner/f")"
(cd "$RT/gone" && rmdir "$RT/gone" && decides pwd-fails deny dev "$(read_of f)")
# An unresolvable scratch directory or worktree never widens what is allowed.
GUARD_SCRATCH="$WT/loop-a"
decides scratch-loop-outside deny dev "$(write_to Write "$OUT/f")"
for f in "$WT/sub/f" "$OUT/f" "$SCRATCH/out.md"; do
  decides "scratch-loop-review $f" deny review "$(write_to Write "$f")"
done
decides scratch-loop-inside none dev "$(write_to Write "$WT/sub/f")"
unset GUARD_SCRATCH
real_wt=$WT; WT="$real_wt/loop-a"
decides worktree-loop-marker deny dev "$(marker_write "$SCRATCH/tests/reply.md")"
WT=$real_wt
# The secret directories are compared as resolved paths.
H="$RT/home"; mkdir -p "$H/x" "$H/.ssh" "$H/.config/baton" "$H/.config/gh"
ln -s "$H" "$RT/home-link"
HOME="$H" decides ssh-dotdot deny dev "$(read_of "$H/x/../.ssh/id_rsa")"
HOME="$RT/home-link" decides ssh-home-link deny dev "$(read_of "$RT/home-link/x/../.ssh/id_rsa")"
HOME="$H" decides home-other none dev "$(read_of "$H/x/notes")"
for d in .ssh .config/baton .config/gh; do
  linked="$RT/linked-home/$d"; target="$RT/targets/$d"
  mkdir -p "$(dirname "$linked")" "$target"
  ln -s "$target" "$linked"
  HOME="$RT/linked-home" decides "linked $d" deny dev "$(read_of "$target/id")"
done
mkdir -p "$RT/loop-home"; ln -s .ssh "$RT/loop-home/.ssh"
HOME="$RT/loop-home" decides secret-dir-loop deny dev "$(read_of "$WT/sub/f")"
# #378: a path is protected by its requested form and by every place its resolution passes
# through, not only by where it ends; Grep and Glob are guarded like Read.
for s in settings review-settings spec-settings scan-settings; do
  jq -e '.hooks.PreToolUse | any((.matcher | split("|") | (index("Grep") != null) and (index("Glob") != null))
    and any(.hooks[]; .command | test("BATON_GUARD")))' "$BIN/$s.json" >/dev/null || fail "$s.json does not route Grep and Glob to guard.sh"
done
# A secret directory that resolves to / holds every absolute path.
mkdir -p "$RT/slash-home/.config"
ln -s / "$RT/slash-home/.ssh"
HOME="$RT/slash-home" decides secret-dir-is-root deny dev "$(read_of "$WT/sub/f")"
# A secret directory whose physical name ends in a newline keeps its name exactly.
NL=$'\n'
mkdir -p "$RT/nl-home" "$RT/nl-target$NL"
ln -s "$RT/nl-target$NL" "$RT/nl-home/.ssh"
: > "$RT/nl-target$NL/id"
HOME="$RT/nl-home" decides secret-dir-newline deny dev "$(read_of "$RT/nl-target$NL/id")"
# A trailing newline is part of the name: stripping it would miss this link to a secret directory.
mkdir -p "$RT/h378/.ssh"
ln -s "$RT/h378/.ssh" "$RT/h378/tl$NL"
HOME="$RT/h378" decides trailing-nl-read deny dev "$(read_of "$RT/h378/tl$NL")"
grep_of() { jq -nc --arg p "$1" '{tool_name:"Grep",tool_input:{pattern:"x",path:$p}}'; }
glob_of() { jq -nc --arg g "$1" --arg p "${2-}" '{tool_name:"Glob",tool_input:({pattern:$g} + (if $p == "" then {} else {path:$p} end))}'; }
mkdir -p "$RT/h378/.ssh/sub" "$RT/h378/.config/baton" "$RT/h378/.config/gh" "$RT/h378/notes" "$OUT/real"
: > "$OUT/real/f.env"
H3="$RT/h378"
ln -s "$OUT/real/f.env" "$H3/.config/baton/x.env"
ln -s "$OUT/real/f.env" "$H3/.ssh/x.env"
HOME="$H3" decides symlinked-secret-file deny dev "$(read_of "$H3/.config/baton/x.env")"
# $HOME and the secret directory both behind symlinks, request in the physical spelling.
PH="$RT/phys/h"
mkdir -p "$PH" "$RT/elsewhere/keys"
ln -s "$PH" "$RT/h378-phys"; ln -s "$RT/elsewhere/keys" "$PH/.ssh"
ln -s "$OUT/real/f.env" "$RT/elsewhere/keys/x.env"
HOME="$RT/h378-phys" decides physical-home-secret-link deny dev "$(read_of "$PH/.ssh/x.env")"
# A directory symlink followed by `..` that lands in a secret directory.
ln -s "$H3/.ssh/sub" "$WT/lnk"
HOME="$H3" decides dir-link-dotdot deny dev "$(read_of "$WT/lnk/../x.env")"
(cd "$H3/.ssh" && HOME="$H3" decides relative-from-secret deny dev "$(read_of ../notes)")
ln -s "$H3/.ssh/id" "$WT/to-secret"
HOME="$H3" decides worktree-link-to-secret deny dev "$(read_of "$WT/to-secret")"
HOME="$H3" decides ssh-dotdot-378 deny dev "$(read_of "$H3/notes/../.ssh/id_rsa")"
HOME="$H3" decides ordinary-worktree-read none dev "$(read_of "$WT/sub/f")"
ln -s "$H3" "$RT/h378-link"
HOME="$RT/h378-link" decides home-link-literal deny dev "$(read_of "$RT/h378-link/.ssh/id_rsa")"
HOME="$RT/h378-link" decides home-link-resolved deny dev "$(read_of "$H3/.ssh/id_rsa")"
HOME="$H3" decides grep-in-secret deny dev "$(grep_of "$H3/.ssh/sub")"
HOME="$H3" decides grep-symlinked-file deny dev "$(grep_of "$H3/.ssh/x.env")"
HOME="$H3" decides grep-home deny dev "$(grep_of "$H3")"
HOME="$H3" decides grep-root deny dev "$(grep_of /)"
HOME="$H3" decides grep-worktree none dev "$(grep_of "$WT/sub")"
(cd "$WT" && HOME="$H3" decides grep-empty-path none dev "$(grep_of '')")
HOME="$H3" decides grep-trailing-nl deny dev "$(grep_of "$H3/tl$NL")"
HOME="$H3" decides glob-path-trailing-nl deny dev "$(glob_of '*' "$H3/tl$NL")"
HOME="$H3" decides glob-pattern-trailing-nl deny dev "$(glob_of "$H3/tl$NL")"
HOME="$H3" decides glob-path-in-secret deny dev "$(glob_of '*' "$H3/.ssh")"
HOME="$H3" decides glob-abs-secret deny dev "$(glob_of "$H3/.ssh/*")"
mkdir -p "$H3/proj/wt"
(cd "$H3/proj/wt" && HOME="$H3" decides glob-rel-dotdot deny dev "$(glob_of '../../.ssh/*')")
(cd "$H3/notes" && HOME="$H3" decides glob-rel-dotdot-real deny dev "$(glob_of '../.ssh/*')")
(cd "$WT" && HOME="$H3" decides glob-rel-worktree none dev "$(glob_of 'sub/*.py')")
(cd "$H3" && HOME="$H3" decides glob-abs-worktree-cwd-home none dev "$(glob_of "$WT/sub/*.py")")
(cd "$WT" && HOME="$H3" decides glob-recursive-cwd none dev "$(glob_of '**/*.py')")
HOME="$H3" decides glob-abs-root deny dev "$(glob_of '/**/*.env')"
(cd "$WT" && HOME="$H3" decides grep-unresolvable deny dev "$(grep_of "$WT/loop-a/f")")
(cd "$WT" && HOME="$H3" decides glob-unresolvable deny dev "$(glob_of '*' "$WT/loop-a/f")")
# #885: the GitHub App key (BATON_AGENT_APP_KEY) is a secret entry wherever it sits: the configured
# path (normalized), its link's physical location and its resolved target.
app_denied() {   # LABEL KEY TOOL_JSON: denied with the variable set, no opinion without it
  BATON_AGENT_APP_KEY="$2" decides "app-key $1" deny dev "$3"
  (unset BATON_AGENT_APP_KEY; decides "app-key-unset $1" none dev "$3")
}
A="$RT/app"
mkdir -p "$A/keys" "$A/other"
: > "$A/keys/app.pem"; ln -s "$A/keys/app.pem" "$A/other/caller-link"
app_denied read "$A/keys/app.pem" "$(read_of "$A/keys/app.pem")"
app_denied read-caller-link "$A/keys/app.pem" "$(read_of "$A/other/caller-link")"
app_denied grep-root "$A/keys/app.pem" "$(grep_of "$A")"
app_denied glob-root "$A/keys/app.pem" "$(glob_of '*' "$A/keys")"
# A configured symlink with another basename, in another directory than its target.
mkdir -p "$A/b/cfg" "$A/b/vault"
: > "$A/b/vault/app-real.pem"; ln -s "$A/b/vault/app-real.pem" "$A/b/cfg/current.pem"
app_denied link-read "$A/b/cfg/current.pem" "$(read_of "$A/b/cfg/current.pem")"
app_denied link-target-read "$A/b/cfg/current.pem" "$(read_of "$A/b/vault/app-real.pem")"
app_denied link-target-bash "$A/b/cfg/current.pem" "$(bash_json 'cat app-real.pem')"
# A configured path spelled with `..` is normalized: the directory holding the link is protected.
mkdir -p "$A/c/cfg" "$A/c/keys" "$A/c/vault"
: > "$A/c/vault/app.pem"; ln -s "$A/c/vault/app.pem" "$A/c/keys/current.pem"
app_denied dotdot-grep "$A/c/cfg/../keys/current.pem" "$(grep_of "$A/c/keys")"
app_denied dotdot-glob "$A/c/cfg/../keys/current.pem" "$(glob_of '*' "$A/c/keys")"
# A symlinked parent: only the link's physical location is under the physical parent.
mkdir -p "$A/d/real-cfg" "$A/d/vault"
: > "$A/d/vault/app.pem"; ln -s real-cfg "$A/d/cfg"; ln -s "$A/d/vault/app.pem" "$A/d/real-cfg/current.pem"
app_denied parent-grep "$A/d/cfg/current.pem" "$(grep_of "$A/d/real-cfg")"
app_denied parent-glob "$A/d/cfg/current.pem" "$(glob_of '*' "$A/d/real-cfg")"
# Edit and Write are denied before the scratch allowlist: the key sits in the scratch directory.
: > "$SCRATCH/app.pem"
notebook_to() { jq -nc --arg p "$1" '{tool_name:"NotebookEdit",tool_input:{notebook_path:$p,new_source:"a"}}'; }
NL=$'\n'
: > "$SCRATCH/app.pem$NL"
for tool in Write Edit MultiEdit NotebookEdit; do
  for f in "$SCRATCH/app.pem" "$SCRATCH/app.pem$NL"; do
    if [[ $tool == NotebookEdit ]]; then j=$(notebook_to "$f"); else j=$(write_to "$tool" "$f"); fi
    app_denied "scratch-$tool" "$f" "$j"
    reason=$(BATON_AGENT_APP_KEY="$f" guard_reason dev "$j")
    [[ $reason == *"secrets are off limits"* ]] || fail "app-key $tool write reason: $reason"
  done
done
# A key path ending in a newline: the trailing newline of the tool's path is kept, in the Bash command too.
app_denied bash-newline-end "$SCRATCH/app.pem$NL" "$(bash_json "cat $SCRATCH/app.pem$NL")"
# Bash: the path, an entry, a basename or the variable name, as fixed strings.
app_denied bash-path "$A/keys/app.pem" "$(bash_json "cat $A/keys/app.pem")"
app_denied bash-basename "$A/keys/app.pem" "$(bash_json 'cat app.pem')"
app_denied bash-variable "$A/keys/app.pem" "$(bash_json 'echo $BATON_AGENT_APP_KEY')"
RX='app.key+[1]'
BATON_AGENT_APP_KEY="$A/$RX" decides app-key-regex-lookalike none dev "$(bash_json 'cat appXkeyy1')"
BATON_AGENT_APP_KEY="$A/$RX" decides app-key-regex-literal deny dev "$(bash_json "cat $RX")"
# Empty is unset; an unresolvable path denies like an unresolvable secret directory.
BATON_AGENT_APP_KEY= decides app-key-empty none dev "$(read_of "$WT/sub/f")"
BATON_AGENT_APP_KEY="$WT/loop-a/k" decides app-key-unresolvable deny dev "$(read_of "$WT/sub/f")"
# Where GNU `realpath -m` exists, resolve_path agrees with it (loops excluded: it fails there).
if realpath -m / >/dev/null 2>&1; then
  eval "$(sed -n '/^resolve_path() {/,/^}/p' "$BIN/guard.sh")"
  mkdir -p "$WT/sp ace"; : > "$WT/sub/file"; : > "$OUT/*"
  ln -s ../outside "$WT/rel"
  ln -s sub/out "$WT/chain"
  ln -s "$WT/sub/../dangling" "$WT/abs"
  ln -s / "$WT/rootlink"
  ln -s '*' "$WT/star"
  parity() {   # PATH, resolved from the current directory
    local want got
    want=$(realpath -m -- "$1")
    got=$(resolve_path "$1") || fail "guard-parity $1: resolve_path failed"
    [[ $got == "$want" ]] || fail "guard-parity $1 (in $PWD): want $want, got $got"
  }
  (
    cd "$WT"
    for f in "$WT" "$WT/" / // /.. /../.. "$WT/dangling" "$WT/dangling/x/.." "$WT/sub/nope/../out/f" \
      "$WT/nope/../sub/out" "$WT/sub/out/.." "$WT/sub/out/../wt/sub" "$WT/sub/file/x/.." "$WT/sub//./out/./f/" \
      "$WT/rel/f" "$WT/chain/f" "$WT/abs" "$WT/rootlink/tmp" "$WT/star" "$OUT/*" "$WT/sp ace/../*/?" \
      "$H/x/../.ssh/id_rsa" "$RT/home-link/x/../.ssh/id_rsa" "$RT/linked-home/.ssh/id" \
      . .. sub/f sub/nope/../out/f ./dangling ../outside/f '*' 'sp ace/*' -n; do
      parity "$f"
    done
  )
  (cd "$WT/sub/out" && for f in f . .. ../wt/sub nope/../f; do parity "$f"; done)
fi
echo 'PASS: guard decisions, prompt shell rule, unattended settings'
