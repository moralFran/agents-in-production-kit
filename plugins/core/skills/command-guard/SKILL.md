---
name: command-guard
description: "Turns a repository's command rules (never push, read-only git, no deploys without a person, use fvm, use the Makefile) into a policy the kit's hook enforces before any shell command runs, in Claude Code and in Codex. Use when the user wants agents blocked from commands the repository forbids, or when a rule in AGENTS.md or CLAUDE.md keeps being broken."
---

# Command guard

The `core` plugin ships a PreToolUse hook on the shell tool, for Claude Code and Codex. Before any command runs, it
reads `<repo>/.agent-kit/guard.json` and blocks what the policy forbids, with the reason shown to the agent. Without
the file it does nothing. In a linked git worktree the policy is read from the main checkout, so the revision checked
out in the worktree cannot choose its own rules. On any internal error it blocks, so a broken policy never lets a
command through. The hook
is registered with `"onFailure": "block"`, so a guard that cannot start, times out or prints invalid output also
blocks the command (checked in a real Claude Code session: without it, the command ran). The cost: if `python3`
disappears from PATH, every shell command is blocked until it is back.

**Where it stops.** It catches honest mistakes: `git push`, `firebase deploy`, a command without the project's
wrapper. Syntax it does not know is blocked instead of parsed: a separator glued to a redirection (`&&>`) or a wrapper
option it does not list. A yarn/pnpm global option it does not list is blocked only when a rule could match one of
the programs the command might run, so `pnpm --version` stays allowed. That costs a few false positives and ends the rounds of new
parser cases (four review rounds kept finding them). Rewrite a blocked command more plainly.

**It is a reminder for the agent, not a security barrier.** It reads the command text, so there will always be ways
around it (a script that runs the command inside, an alias, a language runtime). A rule that must never break also
goes in the tools' own enforcement: `deny` rules in `.claude/settings.json` and `forbidden` rules in Codex's
`.codex/rules/` (see below), plus credentials that cannot do the forbidden thing.

Every line of a heredoc body is checked as a command, whatever reads it, with `\`-newline continuations joined
first: guessing whether a shell will run a body does not converge. A body line the parser cannot read (prose with an apostrophe) is split plainly at `;`, `&`, `|`
and checked anyway. The cost: a body line that starts with a forbidden command is blocked even when it is only text
(a commit message line starting with "git push"); write such text to a file another way. Outside heredocs, a command
the parser cannot read is blocked as a whole; rewrite it more simply.

- **Script:** `scripts/command_guard.py` in this skill's folder (in Claude Code:
  `${CLAUDE_PLUGIN_ROOT}/skills/command-guard/scripts/command_guard.py`).
- **What it understands:** compound commands (`&&`, `||`, `;`, `|`), parentheses, `$(...)` and backticks, shell
  keywords (`if`, `while`, `for ... do`, `!`, `{ }`), `bash -c` (long options like `--norc` are not `-c`), `eval`,
  `env -S`, here-strings fed to a shell, wrappers and their arguments (`sudo -u x`, `timeout 60`, `nice -n 5`,
  `xargs`, `stdbuf`), `watch 'cmd'`, `flock FILE -c 'cmd'`, `env -S'cmd'`, `bash <<<'cmd'`, `bash -c -x -- 'cmd'`,
  process substitution (`<(cmd)`, `>(cmd)`), redirections anywhere (`2>&1`, `&>file`, `>out` before the command or
  glued to a word), variable assignments, `git -C <dir>`, `make VAR=x target`, and package runners
  (`npx`, `bunx`, `pnpm dlx`, `yarn dlx`, `npm exec`; `yarn <bin>` and `pnpm <bin>` are checked both as themselves
  and as the local program they run).
- **Codex:** the hook needs your approval in `/hooks`, and what happens before you give it depends on the case:
  - **First install (never approved):** Codex leaves a new hook out of the list it runs. The guard does not run and
    **nothing is blocked**, so the policy protects nothing yet. (Codex CLI 0.175.0, read in its source; the block
    below does not apply here.)
  - **After an update of the plugin (approved before, now modified):** Codex counts the hook as failed, and because
    it is registered with `"onFailure": "block"`, **every shell command is blocked**, even `git status`, with "This
    hook is configured to block continuation on failure". Seen on this kit's own install after each update.
  In both cases open `/hooks`, enter the event, highlight the hook from `core@agent-kit`, check its command and
  press `t`. (`t` in the list of events approves every pending hook, other plugins' included.) In the second case
  commands work again right away. `kit test --live` shows whether the guard is running.

## Write a policy
1. Read the repository's AGENTS.md, CLAUDE.md and `.agent-kit/project.md`. List every rule about commands: what must
   never run, what needs a person, which wrapper or make target to use instead.
2. Write `.agent-kit/guard.json`, one rule per idea, each with an `id` and a `reason` that tells the agent what to do
   instead:
   ```json
   {"rules": [
     {"id": "git-write", "command": "git", "args": [["add", "commit", "push", "stash", "checkout", "reset"]],
      "reason": "Git is read-only for agents here; the user runs every git change."},
     {"id": "git-branch-write", "command": "git", "args": ["branch"], "flags": ["-d", "-D", "-m", "-M"],
      "reason": "Git is read-only for agents here."},
     {"id": "deploy", "command": "make", "any": ["firebase-deploy*", "release-*", "*-rollback"],
      "reason": "Deploys and releases need the user's consent for that deploy; prepare it and stop."},
     {"id": "bare-flutter", "command": ["flutter", "dart"], "reason": "Use fvm flutter / fvm dart (pinned SDK)."}
   ]}
   ```
   - `command`: the program (or a list). `args`: positional arguments in order, each a glob or a list of globs
     (options are skipped). `flags`: at least one of these options. `any`: any argument matches one of these globs.
     `without`: none of these options is present, for a command that is fine only with a given option, e.g.
     `{"command": "git", "args": ["worktree", "add"], "without": ["--detach", "-d"], "reason": "..."}`.
   - A rule with only `command` blocks the program itself.
   - A condition of the wrong type is an error, and the hook then blocks every command until the policy is
     fixed: `"args": "push"` must be `"args": ["push"]`. Empty lists and empty patterns are errors too.
3. Check it, with commands that must be blocked and commands that must pass:
   ```
   python3 <skill folder>/scripts/command_guard.py check -- "make NAME=fn firebase-deploy-cf"
   python3 <skill folder>/scripts/command_guard.py check -- "git status"
   ```
4. Show the user the policy and the check results before saving it.

## What it records
In a repository with a policy, every decision leaves one line in the user's hook log
(`~/.agent-kit/log/hooks.jsonl`): time, repository, branch, tool, session, allow or deny, and the rule. Never the
command. `python3 <plugin>/lib/scorecard.py` shows the denies per rule, and `--log` prints the lines.

- A block that was wrong: `command_guard.py false-block --rule <id> [--note "why"]`. Several for one rule mean the
  rule needs work.
- A new parser on trial: save it next to the script as `command_guard_candidate.py`. The hook asks both and only
  the current one decides; commands on which they disagree are kept in `guard-shadow.jsonl` for regression tests.

## Lock it (opt-in)
The guard, `guard.json` and the hook are the user's own files, so an agent can edit them. When the user wants the
rules out of an agent's reach, `kit lock` installs the guard and a copy of the policy in root-owned system folders
and registers it in Claude Code's managed settings and Codex's system hooks (README, "Lock the guard"). Run
`python3 <kit>/scripts/kit lock plan --repo <repo>` and show the user the plan. The user runs the printed root command
in their own terminal; it checks the bundle's SHA-256 with system tools before any code of the bundle runs. Never ask
for the password, never run `sudo` yourself, and never change the printed command.

## Pair it with the tools' own rules
The hook is one layer. For a rule that must hold, also add it where the tools enforce it themselves:
- **Claude Code:** `deny` rules in `.claude/settings.json` (a deny wins over any allow, in any settings file);
- **Codex:** `prefix_rule(..., decision="forbidden")` in `<repo>/.codex/rules/*.rules`, checked with
  `codex execpolicy check --rules <file> -- <command>`;
- **The project itself:** make the dangerous targets refuse to run without a person (for example, require an
  interactive terminal and a typed confirmation);
- **Outside the machine:** credentials that cannot do the forbidden thing (read-only cloud access for agents, branch
  protection on the git host).

A hook reads the command text, so a determined workaround (a script that runs the command inside) can get past it.
The last two layers are the ones that cannot be talked around.
