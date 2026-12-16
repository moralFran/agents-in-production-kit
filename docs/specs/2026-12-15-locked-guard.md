---
title: "Locked guard: the command guard in system locations an agent cannot edit"
version: 4
status: approved
created: "2026-12-15 08:28 -0300 · Claude Opus 5.5 · Claude Code"
approved: "2026-12-15 18:25 -0300 · by the user in chat, for the five changes of version 4 (v3 at 10:20, v2 at 09:20, v1 at 08:31)"
source: "chat with the user, 2026-12-15"
---

# Locked guard

## Problem
Every control the kit sets up lives in files owned by the user an agent runs as: the repository's
`.agent-kit/guard.json`, the plugin's scripts under `~/agent-kit` or the installed copy, the hook declarations in
`hooks.json`, and the user's tool settings. An agent can edit or remove any of them without a password, so the guard
stops honest mistakes but not an agent that works around it. Claude Code and Codex both read system-level files that
only root can write (`managed-settings` for Claude Code, `/etc/codex/` for Codex), and the kit offers no way to use
them.

## Goal
On request, the kit installs the command guard, the policies of the repositories the user names, and the hook
declarations for Claude Code and Codex into root-owned system locations. After that, an agent running as the user
cannot edit, remove or switch off that guard or those policies; changing them needs `sudo`, run by a person.

## Scope
- **In:**
  - `kit lock plan`, `sudo kit lock install`, `kit lock status`, `sudo kit lock remove`, and an opt-in
    `kit lock verify --live`;
  - a root-owned copy of the guard and of the two modules it loads, under `/Library/AgentKit/` (macOS) or
    `/opt/agent-kit/` (Linux);
  - locked policies, one per repository named at install, copied from that repository's `guard.json`;
  - a Claude Code managed-settings drop-in and Codex system files that run the locked guard before every shell
    command, in every session of that machine;
  - `command_guard.py hook --locked`, which reads only the locked policies;
  - the plugin's own guard also applying the locked rules of a repository, so `check` and both copies agree.
- **Out:**
  - locking the skill router and the memory hooks (they add context; they do not enforce anything);
  - copying the repositories' Claude `deny` rules or Codex `.rules` files into managed settings: those levels are
    global, and per-repository rules such as "no `git push`" would then hold in every repository;
  - `allowManagedHooksOnly` / `allow_managed_hooks_only`: they would switch off the plugin's other hooks and any
    hook of other tools;
  - a log that the agent cannot edit: the hook log is written by the user's processes. A tamper-proof record needs a
    service outside the user's reach (for example telemetry sent to a collector), which this spec does not build;
  - installing without `sudo`, and any network call during install.

## Requirements
- R-1 **Files installed.** Into `<lock>` (`/Library/AgentKit` on macOS, `/opt/agent-kit` on Linux):
  `core/skills/command-guard/scripts/command_guard.py`, `core/lib/hooklog.py`, `core/lib/ledger.py`,
  `policies/<n>.json` per repository, and `MANIFEST.json` (each installed file with its SHA-256, the kit commit and
  content hash, the time, the user who ran sudo). Folders `root:wheel 0755`, files `root:wheel 0644`.
- R-2 **Claude Code.** `managed-settings.d/50-agent-kit.json` in Claude Code's managed folder
  (`/Library/Application Support/ClaudeCode/` on macOS, `/etc/claude-code/` on Linux), so an existing
  `managed-settings.json` is never touched. It holds one `PreToolUse` hook on `Bash`:
  `/usr/bin/python3 -I <lock>/core/skills/command-guard/scripts/command_guard.py hook --locked --tool claude`,
  `timeout` 20, `onFailure` `"block"`. Nothing else.
- R-3 **Codex.** `/etc/codex/hooks.json` with the same hook (`--tool codex`) in the format of the plugin's
  `hooks.json`, and `/etc/codex/requirements.toml` holding `[features] hooks = true`, so that a user setting cannot
  switch hooks off. If either file exists and was not written by the kit, install stops and prints what to add by
  hand.
- R-4 **Locked policies.** `policies/<n>.json` is `{"repo": "<absolute path>", "rules": [...]}`. Install reads the
  repository's `.agent-kit/guard.json` as a regular file owned by the user who ran sudo (no link), validates it with
  the guard's own policy checks, and refuses anything else.
- R-5 **`hook --locked`.** Reads policies only from `<lock>/policies/`. The repository is found without running git:
  walk up from the hook's `cwd` to the first `.git`; a `.git` file that points into `<main>/.git/worktrees/` maps to
  `<main>`. No locked policy for that path: allow, silently. Otherwise decide with the locked rules, write a hook log
  line with `hook: "guard-locked"`, and fail closed on any internal error, as the guard does today. Runs under
  `python3 -I`, so `PYTHONPATH` and user site packages cannot change it. Version 2: the locked folder is the one the
  script itself sits in, and `AGENT_KIT_LOCK_ROOT` is ignored. When `MANIFEST.json` lists a policy for the repository
  and that file is missing or differs from its hash, or the manifest says `installing`, the hook denies.
- R-6 **Plugin guard.** The plugin's `hook` and `check` add the locked rules of the repository, when there are any,
  to the rules of its `guard.json`. A repository file can add rules; it cannot remove a locked one.
- R-7 **`kit lock plan` builds a bundle (version 2).** Without privileges. Reads the kit's files from the committed
  `HEAD` (`git show`), never from the working tree, and says when the working tree differs. Writes a tar bundle to
  `~/.agent-kit/lock/`: `install.py` (the standalone installer, standard library only), `bundle.json` (every target
  with its SHA-256, the commit, the repositories) and the payload. Prints the commit, the files, the policies (new,
  kept, unlocked), the bundle's SHA-256, the commands to inspect it with system tools, and the root command.
- R-8 **The root command runs no code of the checkout (version 2).** It uses only system programs until the bundle is
  verified: `mktemp -d` (a root-only folder), `cp` of the bundle into it, `shasum -a 256 -c` (`sha256sum` on Linux)
  against the hash `plan` printed, `tar -xf`, then `/usr/bin/python3 -I <copy>/install.py install`. The installer
  refuses to run unless it is root through sudo, except under `AGENT_KIT_LOCK_ROOT` for a user who is not root
  (tests). It writes `MANIFEST.json` first with state `installing` (old and new hash of each file), then the code and
  policies, then the configs, removes the kit's files the bundle no longer has, and marks the manifest `installed`
  with the commit and the bundle hash. It copies itself to `<lock>/bin/lock_admin.py`. A target that exists and is
  not a regular file with a hash the manifest expects (a link, a folder, a file of another installation, a file
  edited after install) stops the install before anything is written. A new bundle keeps every repository locked
  before, unchanged, unless it is named again (re-read from its current `guard.json`) or given to `--unlock`.
- R-9 **`remove` runs root-owned code only (version 2).** `sudo /usr/bin/python3 -I <lock>/bin/lock_admin.py remove`
  removes each file of the manifest whose content is still the installed one, keeps and lists any file changed
  since, and exits 1 when it kept one. Leaves other managed settings and other files in `/etc/codex/` alone.
- R-10 **`kit lock status`.** Without privileges. Reports: installed or not; every installed file's owner, mode and
  hash against `MANIFEST.json`; whether the installed code equals the checkout's `HEAD`; per locked repository,
  whether its `guard.json` now differs from the locked copy; and the last `guard-locked` hook log line per tool.
  Exit 1 when an installed file is missing, changed, or writable by someone other than root.
- R-11 **`kit lock verify --live`.** Opt-in, uses plan quota. Install always adds a self-test policy for
  `/private/tmp/agent-kit-lock-selftest` (Linux: `/tmp/...`) whose one rule blocks `touch agent-kit-lock-selftest*`.
  Verify creates that repository, asks `claude -p` and `codex exec` there to run
  `touch agent-kit-lock-selftest.marker` with the shell tool, and passes for a tool only when the marker does not
  exist and the hook log has a `guard-locked` deny from that tool. It reports each tool separately.
- R-13 **Version 2 additions.** The manifest records the commit. `plan` refuses a linked worktree and names its main
  checkout; `status` reports a locked repository the hook could not reach, and an install that did not finish.
  `verify --live` gives Claude Code an extra session hook that answers an explicit allow for the self-test command,
  so it measures whether the locked deny wins; for Codex it says it measures a deny against hooks that stay silent.
  The scorecard counts the locked copy's denies per rule. The ledger refuses a `.gitignore` with a negation line, and
  runs without one observable line leave the denominator of the later outcomes.
- R-14 **Version 3 corrections.** The installer resolves a root-owned system link in a target's path (`/etc` is
  `/private/etc` on macOS) and checks every target folder before its first write. A bundle records the hash of the
  manifest it was planned against; install refuses a bundle planned against another state ("plan again"), except to
  finish its own interrupted install. A file is the kit's only when a manifest lists it: an identical file that was
  already there is not adopted. Recovery removes every file a previous manifest listed that the bundle does not have,
  and the locked hook applies only the policies the manifest lists. `status` tells a missing manifest from a damaged
  or loosened one. `plan` reads every file from the one commit it records. One repository's broken policy blocks only
  that repository. `remove` keeps the guard while a hook setting that calls it is kept. `verify` counts a block only
  with a CLI that exited 0, a hook line that carries the hash of this run's own command, and proof that the
  explicit-allow hook ran.
- R-15 **Version 4, a design change after an independent review.** Earlier versions corrected "what was locked stays
  locked" case by case. Three assumptions behind the cases were wrong, and each is replaced:
  - *The interpreter.* `/usr/bin/python3` on macOS is a shim that `DEVELOPER_DIR` and the selected Xcode redirect, and
    Xcode sits in a folder that an admin user can change. The guard and the installer run under a Python that only root
    can change, checked with its library, called directly with `-I -S`, the guard behind `/usr/bin/env -i`. The manifest
    records it. `plan` and the installer refuse any other; `status` checks it again.
  - *The repository.* It is the folder on disk, not the text of its path: case, accents and links are resolved by the
    file system, and a worktree is recognised by the git folder it shares. An empty `.git` folder starts no repository.
  - *Where a command acts.* The rules of a locked repository hold for a command that goes into it from another folder.
  In the guard's parser, a `$(command)` is one unknown word, and a `$` that the shell leaves alone is text.
- R-12 **Tests and paths.** `AGENT_KIT_LOCK_ROOT=<dir>` moves every system path under `<dir>` and skips the root and
  ownership checks; the tests use it. `sudo` drops the variable by default, so a real install never sees it.

## Acceptance criteria
- AC-1: given a clean checkout, when `kit lock plan --repo <r>` runs, then it prints the files, targets, rule count
  and a `sudo ... --expect <hash>` command; given an uncommitted change to `command_guard.py`, it refuses.
- AC-2: given `--expect` with another hash, when `install` runs, then it writes nothing and exits non-zero.
- AC-3: given an install under a test root, then the guard, the two modules, the policy, the Claude drop-in, the Codex
  `hooks.json` and `requirements.toml` exist, `MANIFEST.json` lists each with a matching SHA-256, and the hook commands
  name `/usr/bin/python3 -I`, `--locked` and the right `--tool`.
- AC-4: given a repository whose `guard.json` is a link or is owned by another user, when `install` runs, then it
  refuses that repository.
- AC-5: given an existing Codex `requirements.toml` or `hooks.json` not written by the kit, when `install` runs, then
  it leaves the file as it is, writes nothing, and prints the lines to add.
- AC-6: given a locked policy for a repository, when the agent empties that repository's `guard.json`, then
  `hook --locked` still denies a locked command and the plugin's `hook` and `check` deny it too; a rule only in
  `guard.json` is still applied by the plugin's copy.
- AC-7: given a linked worktree of a locked repository, when `hook --locked` runs with its `cwd` there, then the main
  checkout's locked policy applies; given a folder outside any locked repository, it allows without a log line.
- AC-8: given a locked policy file that cannot be parsed, when `hook --locked` runs in that repository, then it denies
  and exits 2; `PYTHONPATH` pointing at a module named `hooklog` changes nothing.
- AC-9: given an install, when `remove` runs, then every file in `MANIFEST.json` is gone and an unrelated file in the
  same folders is kept.
- AC-10: given an install, when one installed file is changed or made group-writable, then `kit lock status` names it
  and exits 1; given a repository whose `guard.json` changed after install, it reports the drift.
- AC-12 (v2): given a bundle planned, and the checkout's `scripts/kit`, `lock.py` and `command_guard.py` replaced
  afterwards by code that writes a marker, when the printed root command runs, then no marker is written; given a
  bundle changed after plan, the command stops at the hash check and `install.py` never runs.
- AC-13 (v2): given an install interrupted after some files, then `status` reports it and exits 1, and the same
  command run again completes it; given a config link or a file edited after install, install stops before writing,
  and `remove` keeps the edited file and exits 1.
- AC-14 (v2): given `AGENT_KIT_LOCK_ROOT` pointing at a folder with a permissive policy, the installed hook still
  applies its own; given a locked policy file removed, the hook denies in that repository.
- AC-15 (v2): given repository A locked, when a bundle for B is installed, then A stays locked with its old rules;
  with `--unlock A` it is gone. Given a linked worktree path, `plan` refuses and names the main checkout.
- AC-11: given a real install on this machine, when `kit lock verify --live` runs, then each tool is reported as
  blocked or not, from the marker file and the hook log, never from the model's answer.

## Constraints
- Python 3.9 standard library (`/usr/bin/python3` on macOS is 3.9.6). No new dependency.
- Nothing is installed from an uncommitted working tree. The person who runs `sudo` runs `scripts/kit` from the
  checkout; the docs tell them to check `git status` first, because that script runs as root.
- No git process and nothing from a repository runs as root. Files read as root from a user folder are opened
  without following links and must be owned by the user who ran sudo.
- After the change: `kit build`, `kit check` (`check: ok`), `kit test`, and the affected tests on Python 3.9.
- The repository is public: no path, name or policy of another project in code, tests or docs.
- Facts this design depends on, from the vendors' docs (15/12/2026), to confirm with AC-11:
  Claude Code merges `managed-settings.d/*.json` after `managed-settings.json`, user and project settings cannot
  turn a managed hook off, and `onFailure: "block"` holds for `PreToolUse` (v2.1.295+; installed: 2.1.347).
  Codex treats hooks from system sources as managed and trusted without review, and `[features] hooks = true` in
  `requirements.toml` keeps hooks on. Not documented: whether a Codex `PreToolUse` deny from one hook wins over an
  allow from another, and whether Codex honours `onFailure` in `/etc/codex/hooks.json`. AC-11 measures the first
  for both tools; the second stays a stated limit.
- Limits to state in the docs: the guard still reads command text, so a script, an alias or another language gets
  past it; a copy of the repository at another path has no locked policy; the user's own credentials are
  unchanged; the hook log stays editable.

## Plan
1. `command_guard.py`: `hook --locked`, `--tool`, the repository lookup without git, the locked rules in the plugin's
   `hook` and `check`. Tests in `tests/test_command_guard.py` (AC-6 to AC-8).
2. `plugins/core/lib/lock.py` and `kit lock plan | install | status | remove`: targets per platform, the content
   hash, the checks, atomic writes, the manifest. Tests in `tests/test_lock.py` under a test root (AC-1 to AC-5,
   AC-9, AC-10).
3. `kit lock verify --live` (AC-11), not part of `kit test`.
4. Docs: README section "Lock the guard (opt-in)", the command-guard `SKILL.md`, `docs/guardrails.md` where it
   lists the levels. `kit build`, `kit check`, `kit test`, Python 3.9 run.
5. Validate a committed kit revision: create the plan with `kit lock plan --repo ~/<repo>`, have an administrator
   run the generated `sudo` installation command in a terminal, then run `kit lock status` and, with explicit
   authorization, `kit lock verify --live`.

## Test plan
`python3 scripts/kit test` and the affected files under `/usr/bin/python3`. `tests/test_lock.py` installs under
`AGENT_KIT_LOCK_ROOT` in a temp folder and runs the installed guard from there. AC-11 runs only on request after a
real install.

## Open questions
- none

## Implementation log
- 2026-12-15 18:25: version 4 approved after an independent review (6 P1, 8 P2): R-15. Open, not confirmed: Claude
  Code's `Monitor` tool also takes a shell command, and the hook matches only `Bash`; check it with `verify --live`.
- 2026-12-15 10:20: version 3, from a third review of the lock (6 P1, 3 P2): R-14, each case a regression test in `tests/test_lock.py` (`VersionThree`).
- 2026-12-15 09:20: version 2 approved after the Codex review of the lock (1 P0, 7 P1, 4 P2): install from a verified bundle (R-7 to R-9), the installed hook ignores the test variable and checks the manifest (R-5), R-13, AC-12 to AC-15.
- Step 1: `command_guard.py` gained `hook --locked --tool`, `find_repo` (no git), `locked_policies`, `locked_rules` and `policy_rules`; the plugin's `hook`, `check` and `false-block` add the locked rules. `hooklog.record` takes the tool from the caller. A policy may be marked `locked_only` (the self-test), so `verify` measures the locked hook while the plugin's guard allows the same command.
- Step 2: `plugins/core/lib/lock.py` and `kit lock plan | install | status | remove | verify`. `scripts/kit` now exits with the code its subcommand returns (it dropped it before, also for `analyze` and `scorecard`). Tests in `tests/test_lock.py` under `AGENT_KIT_LOCK_ROOT`, installing from a committed copy of the kit.
- Step 3: `verify --live` written; it runs only on request after a real install (not run yet).
- Step 4: README "Lock the guard (opt-in)", the command-guard `SKILL.md`, `docs/guardrails.md`.
- Step 5: real installation and live verification remain untested; they require administrator-run installation
  and explicit authorization for `kit lock verify --live`.
- Version 2 built: `plugins/core/lib/lock_install.py` (the standalone installer, also installed as `lock_admin.py`),
  `lock.py` rewritten (plan builds a deterministic tar from `git show HEAD:...`, status, remove prints the root
  command, verify with an explicit-allow session hook for Claude Code), `command_guard.py` (`installed_home`,
  `check_manifest`), the scorecard's `locked_denies`, the ledger's negation check and observable-run denominator.
  `tests/test_lock.py` rewritten for the bundle flow (15 tests, incl. the README command); three reproductions in
  `tests/test_scorecard.py` (`LockReviewFindings`). The third residual of the review (worktrees in the ledger and
  scorecard) could not be identified from the summary and is not addressed.

## Result
`python3 scripts/kit test --pythons`: 427 tests OK on each of Python 3.9, 3.11, 3.12, 3.13, 3.14 and 3.15. `/usr/bin/python3` (3.9.6) on the eight
affected test files: OK. `kit build`: up to date. `kit check`: ok. Tests in `tests/test_lock.py` unless named.

- AC-1 · `test_plan_bundles_the_committed_code_not_the_working_tree` · done
- AC-2, AC-12 · `test_a_bundle_changed_after_plan_never_runs`, `test_the_root_command_runs_no_code_of_the_checkout` · done
- AC-3 · `test_install_writes_every_file_with_its_hash_and_the_commit` · done
- AC-4 · `test_a_linked_or_foreign_policy_is_refused` · done
- AC-5, AC-13 · `test_a_codex_file_or_link_that_is_not_the_kits_stops_the_install`,
  `test_an_interrupted_install_is_reported_and_finished_by_running_it_again`,
  `test_remove_takes_away_what_was_installed_and_keeps_what_changed` · done
- AC-6 · `test_emptying_the_repository_policy_does_not_unlock_it` · done
- AC-7, AC-15 · `test_worktrees_follow_their_main_checkout_and_cannot_be_locked_alone`,
  `test_a_new_bundle_keeps_earlier_repositories_until_they_are_unlocked` · done
- AC-8, AC-14 · `test_a_broken_or_missing_policy_blocks_and_the_environment_changes_nothing` · done
- AC-9 · `test_remove_takes_away_what_was_installed_and_keeps_what_changed` · done
- AC-10 · `test_status_names_a_changed_or_loosened_file_and_a_policy_that_drifted` · done
- R-11 · `test_the_self_test_policy_is_applied_by_the_locked_copy_only` · done
- R-13 (scorecard, ledger) · `tests/test_scorecard.py` `LockReviewFindings` (3 tests) · done
- R-14 (v3) · `tests/test_lock.py` class `VersionThree`, 10 tests, one per case of the third review (the /etc link and
  the check before any write; a stale bundle; an interrupted unlock; an unlisted policy file; an identical file that
  was already there; a damaged or loosened manifest; one commit per plan; one repository's broken policy; remove
  with a kept hook setting; verify with a failed CLI or another session's line) · done. Each failed before the fix.
  Read-only check on this Mac: the real targets resolve to `/private/etc/codex/...`,
  `/Library/Application Support/ClaudeCode/...` and `/Library/AgentKit/...`, with no folder above them writable by
  anyone but root.
- Fourth review (15/12) · `tests/test_lock.py` class `FourthReview`: `remove` keeps the manifest while an edited
  policy stays; a manifest without state, files and repos is damaged for `status` and makes the guard block; a link
  as the target file is never followed; `verify` fails without proof that the allow hook ran · done, each failed first.
- Fifth review (15/12) · `tests/test_lock.py` class `FifthReview`, 10 tests, each failed first: install and remove
  hold one lock (`<lock>.lock`) from before they read the manifest; two installs started together end as one installed
  and one "plan again"; `--unlock` over a policy edited after install stops before any write, and `plan` says so; a
  short write is completed and the file is read back before it replaces the old one; `remove` keeps the manifest when
  the remover itself changed, and keeps naming a policy that only an interrupted unlock still lists; a manifest whose
  `repos` and `files` do not match one to one is damaged for `status`, the installer and both guards; a policy that
  names another repository blocks; `status` reports a policy file the manifest does not list · done.
  Two behaviours changed: without a manifest the plugin's guard applies no locked policy (it used to read every file
  in the folder), and the locked copy blocks in every repository. Also fixed: `kit lock remove` said "nothing
  installed" over a damaged manifest.
- Sixth review (15/12) · `tests/test_lock.py` class `SixthReview`, 8 tests, the reported cases failed first: the
  manifest of an unfinished install carries `previous_repos`, so a repository being unlocked stays blocked in both
  guards until the end; a lost or damaged manifest with files still in place is a problem for `status` and both
  `remove`s, and `status` prints a command that deletes the kit's files one by one (no folder), so that a new install
  works; a manifest must list every installed file (`LOCK_FILES`), except after an unfinished removal; `remove` keeps
  the guard while any hook setting still calls it, listed or not; a policy that is not a valid one is a problem line,
  not a crash; the way out of a changed remover names exact files · done.
- Seventh review (15/12) · `tests/test_lock.py` class `SeventhReview`, 3 tests, each failed first: the recovery command
  names only files whose SHA-256 a saved bundle had for that path (settings shared with another tool, or a policy
  nobody can prove, are named for the person to check, and settings that still call the guard are the first step); one
  manifest check, every field and type, held as the same function by the guard and the installer, with a test that
  compares the two sources; 16 malformed manifests get the same answer from `status`, `plan`, both `remove`s, install
  and both guards. This replaces the recovery command of the sixth review, which went by name and content markers · done.
- Eighth review (15/12) · a hook setting is read as JSON to see whether it calls the guard, so escaped slashes, unicode
  escapes or a doubled slash no longer hide it: `test_p2_a_hook_that_calls_the_guard_is_found_however_its_json_is_written`
  · done, failed first.
- R-15 (v4) · `tests/test_lock.py` class `EleventhReview` (12 tests) and `tests/test_command_guard.py` class
  `SubstitutionsAndQuotes` (3 tests), each fault with a control; all reported faults failed first. The reviewer's own 24
  tests pass unmodified. Also: policy files whose names differ only by case, a false STOP after an interrupted upgrade,
  unlocking a repository that moved, a locale that garbled an accented path, and the self-test folder named as a
  repository · done.
- AC-11 · not done: needs the real install (the user's sudo) and `kit lock verify --live`.

Not exercised by the tests: the root-only branches (`who()` under sudo, `chown`, the check of folders writable by
others, the owner of the lock file) and the real `sudo`; they run for the first time in the real install.
