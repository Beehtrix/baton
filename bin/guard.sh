#!/usr/bin/env bash
# PreToolUse hook for the unattended agents. Reads the tool call as JSON on
# stdin; prints a "deny" decision for anything that could deploy, tag, touch
# infrastructure, read secrets or leave the agent's worktree. Silence means
# "no opinion": the permission rules in settings.json then decide.

[[ "${BATON_AGENT:-}" == 1 ]] || exit 0

input=$(cat)
tool=$(jq -r '.tool_name // ""' <<<"$input")
WT="${BATON_AGENT_WORKTREE:-/nonexistent}"
REPO="${BATON_AGENT_REPO:-/nonexistent}"
ROLE="${BATON_AGENT_ROLE:-dev}"
LOG_DIR="${BATON_AGENT_LOGS:-}"   # unset: no file, never the logs root (#544); no DENY line is written

deny() {
  local line
  line=$(printf '%s DENY %s: %s' "$(date '+%F %T')" "$tool" "$1")
  # Unset: write nothing. A stderr write to a closed pipe would SIGPIPE us before the decision.
  if [[ -n "$LOG_DIR" ]]; then
    printf '%s\n' "$line" >> "$LOG_DIR/guard.log" 2>/dev/null || true
  fi
  jq -n --arg r "baton guard: $1" \
    '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: $r}}'
  exit 0
}

# GNU `realpath -m` without GNU: macOS has no such option. Prints the physical path of $1, whose
# components need not exist. Fails, printing nothing, on an empty path, a symlink loop (more
# than 40 links) or a readlink / `pwd -P` error. Bash 3.2; splitting by expansion never globs.
# The trailing `x` keeps $(…) from eating newlines that belong to a name.
# With WALK_CB set to a function name, that function is called with every physical location the
# walk reaches (the starting directory, each candidate before a symlink there is followed, each
# prefix after a step); when it returns 0 the walk stops, printing nothing, with status 2.
# With WALK_LEX set, no symlink is followed: the absolute form with . and .. collapsed.
resolve_path() {
  local rest=$1 out='' part target hops=0 cb=${WALK_CB:-}
  [[ -n "$rest" ]] || return 1
  if [[ "$rest" != /* ]]; then
    # Physical, as getcwd: a logical $PWD through a symlink would look like it is inside.
    out=$(pwd -P && echo x) || return 1
    out=${out%$'\n'x}
    out=${out%/}
    [[ -n $cb && -n $out ]] && "$cb" "$out" && return 2
  fi
  while [[ -n "$rest" ]]; do
    part=${rest%%/*}
    if [[ "$rest" == */* ]]; then rest=${rest#*/}; else rest=''; fi
    case "$part" in
      ''|.) ;;
      ..) out=${out%/*}   # symlinks before it are already followed
        [[ -n $cb && -n $out ]] && "$cb" "$out" && return 2 ;;
      *)
        [[ -n $cb ]] && "$cb" "$out/$part" && return 2
        if [[ -z ${WALK_LEX:-} && -L "$out/$part" ]]; then
          (( ++hops <= 40 )) || return 1
          target=$(readlink "$out/$part" && echo x) || return 1
          target=${target%$'\n'x}
          [[ "$target" != /* ]] || out=''
          rest=$target/$rest
        else
          out=$out/$part
          [[ -n $cb ]] && "$cb" "$out" && return 2
        fi
        ;;
    esac
  done
  printf '%s\n' "${out:-/}"
}

# resolve_into VAR PATH: VAR gets resolve_path's output, every newline of a name kept (command
# substitution would strip trailing ones). Returns resolve_path's status.
resolve_into() {
  local _o _rc
  _o=$(resolve_path "$2"; printf 'x%s' "$?")
  _rc=${_o##*x}
  _o=${_o%x*}
  printf -v "$1" '%s' "${_o%$'\n'}"
  return "$_rc"
}

# The GitHub App key (#885, ADR 0047), when BATON_AGENT_APP_KEY names it: three entries of its own,
# wherever it sits. The configured path with . and .. removed (a config-relative path keeps ..), the
# link's physical location (its resolved directory plus the configured basename) and the resolved
# target. APP_KEY_NAMES holds the configured path, the entries and both basenames for the Bash rule.
# An unresolvable path denies. Adds to SECRETS; unset or empty: nothing.
APP_KEY_NAMES=()
load_app_key() {
  local key=${BATON_AGENT_APP_KEY:-} lex dir base target
  APP_KEY_NAMES=()
  [[ -n "$key" ]] || return 0
  key=${key%/}
  base=${key##*/}
  dir=${key%/*}; [[ "$key" == */* ]] || dir=.
  WALK_LEX=1 resolve_into lex "$key" || deny "cannot resolve the App key path"
  resolve_into dir "${dir:-/}" || deny "cannot resolve the App key path"
  resolve_into target "$key" || deny "cannot resolve the App key path"
  SECRETS+=("$lex" "${dir%/}/$base" "$target")
  APP_KEY_NAMES+=("$BATON_AGENT_APP_KEY" "$lex" "${dir%/}/$base" "$target" "$base" "${target##*/}")
}

# The secret directories, literal and resolved. An unresolvable one denies.
SECRETS=()
load_secrets() {
  local secret dir
  SECRETS=()
  for secret in "$HOME/.config/baton" "$HOME/.ssh" "$HOME/.config/gh"; do
    resolve_into dir "$secret" || deny "cannot resolve $secret"
    SECRETS+=("$secret" "$dir")
  done
  load_app_key
}
# 0 when $1 is a secret directory or inside one.
in_secret() {
  local s
  for s in "${SECRETS[@]}"; do
    s=${s%/}   # the root becomes '', so "$s"/* matches every absolute path
    [[ "$1" == "$s" || "$1" == "$s"/* ]] && return 0
  done
  return 1
}
# 0 when a secret directory is $1 or inside it.
holds_secret() {
  local s
  for s in "${SECRETS[@]}"; do
    [[ "$1" == / || "$s" == "$1" || "$s" == "$1"/* ]] && return 0
  done
  return 1
}
# Denies a path that is protected: lexically, or at any point of its resolution, inside a
# secret directory. With a second argument (a search root), a secret directory inside the
# path denies as well.
guard_secret_path() {
  local p=$1 root=${2:-} lex res rc
  WALK_LEX=1 resolve_into lex "$p" || deny "cannot resolve the file path"
  ! in_secret "$lex" || deny "secrets are off limits"
  WALK_CB=in_secret resolve_into res "$p"; rc=$?
  (( rc != 2 )) || deny "secrets are off limits"
  (( rc == 0 )) || deny "cannot resolve the file path"
  [[ -n "$root" ]] || return 0
  ! holds_secret "$lex" || deny "secrets are off limits"
  ! holds_secret "$res" || deny "secrets are off limits"
}

case "$tool" in
  Edit|Write|NotebookEdit|MultiEdit)
    p=$(jq -j '.tool_input.file_path // .tool_input.notebook_path // ""' <<<"$input"; echo x); p=${p%x}
    # The App key is a secret wherever it sits, even in the scratch directory the allowlist below
    # permits: checked first, the path as given and as resolved.
    if [[ -n "${BATON_AGENT_APP_KEY:-}" && -n "$p" ]]; then
      SECRETS=()
      load_app_key
      guard_secret_path "$p"
    fi
    # `deny` runs here, not inside $(…). An empty path stays empty: no rule below allows it.
    if [[ -n "$p" ]]; then resolve_into p "$p" || deny "cannot resolve the file path"; fi
    # Vendor markers belong to the runner; an agent writing one could
    # impersonate another vendor and approve its own work. The runner reads markers
    # only from what it posts to GitHub, never from committed files, so test files in
    # the worktree may hold them as fixtures (baton's own tests do, #84).
    is_test_file() {
      local wt; wt=$(resolve_path "$WT") || return 1   # resolved like $p
      [[ "$p" == "$wt"/* ]] || return 1
      local rel=${p#"$wt"/} base=${p##*/}
      [[ "/$rel" == */tests/* || "/$rel" == */test/* || "/$rel" == */__tests__/* \
        || "$base" == test_* || "$base" == *_test.* || "$base" == *.test.* || "$base" == *.spec.* ]]
    }
    if ! is_test_file; then
      jq -e '[.tool_input.content, .tool_input.new_string, .tool_input.new_source, (.tool_input.edits // [] | .[].new_string)]
        | map(strings) | any(test("by=(cursor|codex|agy|grok)"))' <<<"$input" >/dev/null && deny "vendor markers are reserved for the runner"
    fi
    # The owner's principles change only when the owner asks for it, in an interactive session.
    [[ "$p" == */docs/agents/principles.md ]] && deny "docs/agents/principles.md changes only when the owner asks for it; don't draft entries"
    # Besides the worktree, a run writes only its repository's scratch directory. /tmp is not
    # allowed to any role: every repository's runs share it, so one could overwrite another's
    # reply. This checks only the Edit/Write tools; builds and tests that use /tmp through
    # Bash are unaffected.
    in_scratch() {
      [[ -n "${BATON_AGENT_SCRATCH:-}" ]] || return 1   # unset must not become /*
      local dir; dir=$(resolve_path "$BATON_AGENT_SCRATCH") || return 1   # never /* on failure
      [[ "$p" == "$dir"/* ]]
    }
    if [[ "$ROLE" == review || "$ROLE" == screenshot_review || "$ROLE" == spec_review || "$ROLE" == scan ]]; then
      in_scratch || deny "the $ROLE role is read-only; write only in the scratch directory (got $p)"
    else
      [[ "$p" == "$WT"/* ]] || in_scratch || deny "writes are limited to the worktree $WT and the scratch directory (got $p)"
    fi
    ;;
  Read)
    p=$(jq -j '.tool_input.file_path // ""' <<<"$input"; echo x); p=${p%x}
    # An empty path fails closed: guard_secret_path cannot resolve it and denies.
    load_secrets
    guard_secret_path "$p"
    ;;
  Grep|Glob)
    sp=$(jq -j '.tool_input.path // ""' <<<"$input"; echo x); sp=${sp%x}
    root=$sp
    if [[ "$tool" == Glob ]]; then
      pat=$(jq -j '.tool_input.pattern // ""' <<<"$input"; echo x); pat=${pat%x}
      # The pattern's literal prefix: its leading components before the first glob character.
      prefix='' rest=$pat
      [[ "$rest" != /* ]] || { prefix=/; rest=${rest#/}; }
      while [[ -n "$rest" ]]; do
        part=${rest%%/*}
        [[ "$part" != *[\*?\[\{]* ]] || break
        if [[ "$rest" == */* ]]; then rest=${rest#*/}; else rest=''; fi
        prefix=$prefix$part/
      done
      if [[ "$pat" == /* ]]; then
        root=$prefix
      elif [[ -n "$prefix" ]]; then
        root=${sp:+$sp/}$prefix
      fi
    fi
    [[ -n "$root" ]] || root=.
    load_secrets
    guard_secret_path "$root" root
    ;;
  Bash)
    c=$(jq -j '.tool_input.command // ""' <<<"$input"; echo x); c=${c%x}
    # Start of a command: line start, after ; & | ( or $( and an optional sudo/env.
    S='(^|[;&|(`]|\$\()[[:space:]]*(sudo[[:space:]]+|env[[:space:]]+)?'
    has() { printf '%s\n' "$c" | grep -qE -- "$1"; }

    # The verify launcher (#638) runs as exactly its pinned path, bare: no other path ending in it, no
    # arguments, assignments or redirections, no unexpanded variable form, and none at all when the run has
    # no launcher.
    if has 'agent-verify\.sh|BATON_AGENT_VERIFY'; then
      [[ -n "${BATON_AGENT_VERIFY:-}" && "$c" == "$BATON_AGENT_VERIFY" ]] \
        || deny "agent-verify.sh runs only as the exact path in BATON_AGENT_VERIFY, with no arguments"
    fi
    has '\.config/baton|telegram\.env|\.config/gh|\.ssh/|TELEGRAM_' && deny "secrets are off limits"
    # The App key (#885): fixed-string name filtering only, never a pattern built from the path.
    if [[ -n "${BATON_AGENT_APP_KEY:-}" ]]; then
      SECRETS=()
      load_app_key
      for name in "${APP_KEY_NAMES[@]}" BATON_AGENT_APP_KEY; do
        [[ -z "$name" || "$c" != *"$name"* ]] || deny "secrets are off limits"
      done
    fi
    has 'by=(cursor|codex|agy|grok)' && deny "vendor markers are reserved for the runner"
    has "${S}(env|printenv)([[:space:];&|)\`]|$)" && ! has "${S}env[[:space:]]+[A-Z_]+=" && deny "no dumping the environment"
    # export prints the environment with no name operand or with -p; `export NAME[=v]` does not.
    # Every command-start match counts, heredoc bodies included. The env NAME= shortcut above
    # does not apply: `export FOO=1; export -p` still dumps.
    while IFS= read -r seg; do
      rest=${seg#*export}
      # The match stops before ( or a backtick, leaving the $ of $( / $` behind: not an operand.
      rest=${rest%\$}
      [[ -z $rest || $rest == [[:space:]]* ]] || continue
      operand=0
      skip_target=0
      redir_bare='^([0-9]+)?(&>|>>|>|<)$'
      redir_any='^([0-9]+)?(&>|>>|>|<)'
      redir_dup='^[0-9]+>&[0-9]+$'
      read -ra words <<<"$rest"
      for w in ${words[@]+"${words[@]}"}; do
        if (( skip_target )); then
          skip_target=0
          continue
        fi
        [[ $w == -- ]] && continue
        # A redirection is not a name operand; the word after a bare operator is its target.
        if [[ $w =~ $redir_bare ]]; then
          skip_target=1
          continue
        fi
        if [[ $w =~ $redir_any || $w =~ $redir_dup ]]; then
          continue
        fi
        if [[ $w == -* ]]; then
          [[ $w == *p* ]] && deny "no dumping the environment"
        else
          operand=1
        fi
      done
      (( operand )) || deny "no dumping the environment"
    done < <(printf '%s\n' "$c" | grep -oE -- "${S}export[^;&|()\`]*" || true)

    has "${S}git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+tag\b" && deny "no git tags (v* deploys production)"
    if has "${S}git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+push\b"; then
      has '--tags|--mirror|--all|--delete|refs/tags|[[:space:]]-d([[:space:]]|$)' && deny "no pushing or deleting tags/refs"
      has '--force([[:space:]]|$)|--force-if-includes|[[:space:]]-f([[:space:]]|$)|[[:space:]]\+[^[:space:]]' && deny "no force push (use --force-with-lease on your own branch)"
      has '[[:space:]:](main|master)([[:space:]]|$)|:main\b|HEAD:main' && deny "no pushing to main"
      has '[[:space:]](v[0-9]|chrome-v)' && deny "no pushing release tags"
    fi
    has "${S}git[[:space:]]+-C[[:space:]]" && ! has "git[[:space:]]+-C[[:space:]]+\"?$WT" && deny "git -C outside the worktree"
    has "(--git-dir|--work-tree)" && deny "no --git-dir/--work-tree"
    has "${S}cd[[:space:]]+\"?$REPO/?\"?([[:space:];&|]|$)" && deny "stay out of the base clone"

    # An optional -R/--repo flag (space or = form) may sit between gh and the noun. Its value stops at
    # whitespace and at the separators S treats as a command start, so flag, noun and verb stay one invocation.
    gh_repo='([[:space:]]+(-R|--repo)([[:space:]]+|=)[^[:space:];&|()`]+)?'
    has "${S}gh${gh_repo}[[:space:]]+(release|workflow|api|secret|variable|repo|auth|ruleset|cache|codespace|gpg-key|ssh-key)\b" && deny "gh subcommand not allowed for the agent"
    has "${S}gh${gh_repo}[[:space:]]+(label[[:space:]]+delete|issue[[:space:]]+(delete|transfer)|pr[[:space:]]+(close|reopen))\b" && deny "destructive gh action"
    has "${S}gh${gh_repo}[[:space:]]+pr[[:space:]]+merge\b" && deny "agents never merge; the runner does"
    if [[ "$ROLE" == review || "$ROLE" == screenshot_review || "$ROLE" == spec_review || "$ROLE" == scan ]]; then
      has "${S}git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+(commit|push|add|rm|mv|reset|restore|checkout|switch|rebase|merge|cherry-pick|stash|branch[[:space:]]+-[mMdD]|apply|am)\b" \
        && deny "the $ROLE role is read-only"
    fi
    if [[ "$ROLE" == review || "$ROLE" == screenshot_review || "$ROLE" == fix || "$ROLE" == dev ]]; then
      has "${S}gh${gh_repo}[[:space:]]+pr[[:space:]]+comment\b" && deny "the runner posts review/fix artifacts"
      has "${S}git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+push\b" && deny "the runner pushes"
    fi
    if [[ "$ROLE" == fix ]]; then
      has "${S}gh${gh_repo}[[:space:]]+(pr[[:space:]]+(create|new|edit|ready|review)|issue[[:space:]]+(create|new|edit|comment|close|reopen|lock|unlock|pin|unpin|develop))\b" \
        && deny "the fixer has no GitHub issue or PR write access; it edits the PR description in the scratch directory and the runner applies it"
    fi
    if [[ "$ROLE" == dev ]]; then
      has "${S}gh${gh_repo}[[:space:]]+(pr|issue)[[:space:]]+(create|new|edit|comment|close|reopen|ready|review|merge)\b" \
        && deny "the implementer has no GitHub write access; the runner opens the PR"
    fi
    if [[ "$ROLE" == review || "$ROLE" == screenshot_review || "$ROLE" == spec_review ]]; then
      has "${S}gh${gh_repo}[[:space:]]+(pr[[:space:]]+(create|new|edit|close|reopen|ready|review|merge)|issue[[:space:]]+(create|new|edit|comment|close|reopen))\b" \
        && deny "the reviewer has no GitHub write access"
    fi
    # One verb list for the spec author and the scanner; their denial messages differ.
    gh_write_verbs='(pr|issue)[[:space:]]+(create|new|edit|comment|close|reopen|ready|review|merge|lock|unlock|pin|unpin|develop)'
    if [[ "$ROLE" == spec ]]; then
      has "${S}gh${gh_repo}[[:space:]]+${gh_write_verbs}\b" \
        && deny "the spec author has no GitHub write access; write the body and reply in the scratch directory"
      has "${S}git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+(push|rebase|reset|cherry-pick|merge)\b" && deny "the spec author only commits; the runner pushes"
      has 'principles\.md' && has '(>|sed[[:space:]]+-i|tee|mv|cp|rm)' && deny "docs/agents/principles.md changes need the owner's approval"
    fi
    if [[ "$ROLE" == scan ]]; then
      has "${S}gh${gh_repo}[[:space:]]+${gh_write_verbs}\b" \
        && deny "the scanner has no GitHub write access; write the issue in the scratch directory"
    fi

    has "${S}(kubectl|helm|argocd|ssh|scp|rsync|nerdctl|docker|podman|tofu|terraform|aws|stripe|systemctl|crontab|wg|wg-quick|ip)([[:space:]]|$)" && deny "infrastructure / host tool not allowed"
    has "${S}ko[[:space:]]+(build|publish|apply|resolve)\b" && deny "no image builds/pushes"
    has "${S}task[[:space:]][^;&|]*(deploy|release|publish|prod)" && deny "no deploy/release tasks"
    has "${S}rm[[:space:]]+(-[a-zA-Z]*[[:space:]]+)*(/|~|\\\$HOME|\.\.)([[:space:]/]|$)" && deny "rm outside the worktree"
    ;;
esac
exit 0
