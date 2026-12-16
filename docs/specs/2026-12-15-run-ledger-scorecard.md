---
title: "Run ledger, scorecard and guard log"
version: 2
status: done
created: "2026-12-15 07:47 -0300 · Claude Fable 5.2 · Claude Code"
approved: "2026-12-15 08:25 -0300 · by the user in chat (version 1 at 08:05)"
source: "chat with the user, 2026-12-15"
---

# Run ledger, scorecard and hook log

## Problem
The kit only has offline checks: unit tests and the opt-in live evals. Nothing measures how its flows do in real use.

- A run folder records what the author proposed and what the verifier concluded, but it weighs about 16 MB and
  `runs --delete` removes it after 30 days. The history goes with it.
- `state.json` does not say which version of the kit produced the run, so a change to the kit cannot be compared
  with what came before.
- Nothing says what happened after a run: whether reviewed code needed a fix later, or a fixed bug came back.
- No hook of the kit records that it ran. A session log shows a guard block (the tool call fails) and never an
  allow; Codex logs no hook at all. Nobody can say where the kit was used, by which tool, what it did there, or
  where it was switched off or left unused.
- A parser change to the guard is tried on synthetic cases only. Four review rounds found regressions that real
  commands would have shown.

## Goal
Each repository that uses the kit keeps a small local record of every run, and the user keeps one local log of
every hook the kit ran. One read-only command turns both into counts per kit version, what later happened to the
code each run touched, and a readable account of where the kit was used and where it was not.

## Scope
- **In:**
  - a ledger in `.agent-kit/ledger/` that outlives the run folders;
  - the kit version and the verifier model on every run;
  - `kit scorecard`, a read-only report (also runnable from the plugin as `lib/scorecard.py`);
  - later outcomes found without asking anyone: a later accepted bug fix, or a later commit, that rewrites lines a
    run introduced;
  - a log of every kit hook (guard, skill router, memory) in `~/.agent-kit/log/`, without command or prompt text,
    and a way to mark a block as wrong;
  - signs that the kit was not used or was switched off, as far as the records can show them;
  - a shadow mode that runs a candidate guard next to the current one and records where they disagree.
- **Out:**
  - A/B tests, an extra model as judge, any model call from the scorecard, anything in CI that calls a model;
  - the author's model (the scripts cannot see it; `kit analyze` reads it from session logs);
  - outcomes for Change Explorer reports;
  - sending any of this data anywhere, or committing it: the ledger ignores itself like `.agent-kit/runs/`;
  - marking outcomes by hand for runs (it can come later; this version relies on what the repository shows).

## Requirements
- R-1 **Ledger.** `pr_review.py` and `bugfix.py` append one JSON line to `.agent-kit/ledger/runs.jsonl` when a run
  starts and after every `verify`. A reader takes the last line of each run. A line holds: run name, kind, host,
  verifier, verifier model, kit version, round, status, created, updated, seconds per round, and counts. For a
  review: findings by priority and by final status, verifier verdicts of the last round, findings the verifier
  added in round 1. For a bug fix: whether the test reproduced the bug and whether the root cause was fixed, per
  round.
- R-2 **Line prints.** With each line the run stores `.agent-kit/ledger/lines/<run>.json`: per file, hashes of the
  lines the run added and of the lines it removed, taken from the diff between the base snapshot and the last
  snapshot (review) or from the final fix (bug fix). Lines shorter than 8 characters after trimming are skipped.
  At most 4,000 hashes per run; the file says when it was cut. No source text is stored.
- R-3 **Kit version.** `state.json` and the ledger line carry `kit`: `content` (a hash of the plugin's scripts and
  `hooks.json`, the same for a checkout and an identical installed copy), `commit` and `dirty` when the plugin sits
  in a git checkout, and `plugin_version`. `verifier_model` is the model the script asked for, or `default` when
  the verifier's own configuration chooses it.
- R-4 **Scorecard.** `kit scorecard [--days N] [--json]` reads the ledger of the current repository, groups by
  `kit.content`, and prints counts as "k of n", never a bare percentage. It writes nothing and calls no model.
  Default window: 90 days.
- R-5 **Later outcomes.** For each run with line prints, the scorecard reports lines the run added that were
  removed later, in the same file path, by (a) a later accepted bug-fix run in the ledger, or (b) a later commit
  reachable from `HEAD`, read with `git log`. A commit whose subject matches fix, bug, revert, hotfix or regression
  counts as a fix; any other counts as rework. A review hit by (a) or by a fix commit is "escaped"; a bug fix hit
  the same way is "came back". The report names the later run or commit and the number of lines, and calls these
  signals, with the limits below.
- R-6 **Hook log.** Every hook of the kit appends one JSON line to `~/.agent-kit/log/hooks.jsonl` (the folder can
  be moved with `AGENT_KIT_STATE`): time, hook (guard, router, memory), event, tool (claude or codex), repository
  root, branch, session id, agent id and type for a subagent, kit content, duration, and a result. The result of
  the guard is allow, deny with the rule id, no-policy or error, plus a hash of the policy file; of the router,
  the skills it pointed at and the size of the text it added; of the memory hook, the size of the text it added
  and whether it kept the agent from stopping. Never the command, the prompt or the injected text. A logging
  failure never changes what the hook prints or its exit code. The file rotates once at 5 MB. The guard writes its
  line for every shell call in a repository with a policy; without a policy it writes nothing.
- R-7 **Wrong block.** `command_guard.py false-block --rule ID [--note TEXT]` appends a line of type `false_block`
  to the hook log. The scorecard shows denies and wrong blocks per rule.
- R-9 **Used, not used, switched off.** For the current repository the scorecard reports, from the two records:
  hook runs per tool, hook and result; sessions that started a kit run (the run's `session`) and have no hook line,
  as "hooks did not run in this session"; a skill the router pointed at (pr-review, bug-fix) with no run of that
  skill started in the same session, as "suggested, not started"; hook errors; and each change of the guard
  policy's hash. `kit scorecard --log [--days N]` prints the hook lines in order, one per line, for a person to
  read. `--all` covers every repository in the hook log.
- R-8 **Shadow.** If `command_guard_candidate.py` exists next to `command_guard.py` in the plugin, the hook, after
  printing its decision, runs the candidate on the same command in a separate process with a 2-second limit and
  records both decisions. On a disagreement, and only then, it also stores the command in
  `~/.agent-kit/log/guard-shadow.jsonl`, so it can become a regression test. The candidate never changes the
  decision. The candidate file is ignored by git in this repository.

## Acceptance criteria
- AC-1: given a review that reaches `agreed`, when its run folder is deleted with `runs --delete --older-than 0`,
  then `kit scorecard --json` still counts the run with its rounds, findings and verdicts.
- AC-2: given a run started by `pr_review.py start` or `bugfix.py start`, when `state.json` is read, then it has
  `kit.content`, and that value changes when a plugin script changes and is equal for two identical copies.
- AC-3: given a run that never reaches `verify`, when the scorecard runs, then the run is counted as unfinished.
- AC-4: given runs recorded under two kit contents, when the scorecard runs, then each content has its own row
  of counts and the JSON output has one entry per content.
- AC-5: given an accepted bug fix A and a later accepted bug fix B whose fix removes a line A added in the same
  file, when the scorecard runs, then A is reported as "came back" with B's name and the line count; a B that
  touches other lines of that file reports nothing.
- AC-6: given an agreed review R and a later commit with subject "fix: …" that removes a line R added, when the
  scorecard runs, then R is reported as "escaped" with that commit; the same change under a subject without a fix
  word is reported as rework; lines shorter than 8 characters never match.
- AC-7: given a repository with a policy, when the hook allows one command and denies another, then `hooks.jsonl`
  gains two lines with the repository, the tool, the decisions and the rule id, and neither line contains the
  command text.
- AC-8: given a log folder that cannot be written, when the guard, the router or the memory hook runs, then its
  output and exit code are the ones it gives today.
- AC-9: given `false-block --rule git-write`, when the scorecard runs, then that rule shows one wrong block.
- AC-10: given a candidate guard that allows a command the current guard denies, when the hook runs, then the
  tool call is still denied, `guard-shadow.jsonl` holds the command with both decisions, and a candidate that
  crashes or hangs leaves the decision unchanged and is recorded as a candidate error.
- AC-11: given a repository with no ledger, when the scorecard runs, then it says there is nothing recorded and
  exits 0.
- AC-12: given the ledger, the line prints and the hook log written by the tests, when they are searched for
  source lines, commands and prompts of the fixture, then none is found outside `guard-shadow.jsonl`.
- AC-13: given a prompt that fits a skill, when the router hook runs, then the hook log has a line with the event,
  the skill it pointed at and the size of the added text, and not the prompt; the session-start and stop hooks
  of the memory skill each leave a line with their event and result.
- AC-14: given a review started in a session that has no hook line, when the scorecard runs, then that session is
  listed as "hooks did not run in this session"; a session with a guard line is not.
- AC-15: given a router line that pointed at bug-fix in a session where no bug-fix run started, when the
  scorecard runs, then it is listed as "suggested, not started"; once a run of that skill exists for the session,
  it is not.
- AC-16: given hook lines from two repositories, when `kit scorecard --log` runs in one of them, then it prints
  only that repository's lines in time order, and `--all` prints both.

## Constraints
- Python 3.9, standard library only. `git` is only read; nothing is written under a repository's `.git/`.
- The guard still fails closed, and its hook stays under the latency it has today when no candidate is present
  (one append per call).
- The ledger is local to each repository and ignores itself; the hook log is local to the user. This repository
  is public: no data from any other project enters it, in code, tests, docs or this spec.
- Ledger writes follow the symlink rules of the runs code: no write through a linked `.agent-kit/ledger`.
- After the change: `python3 scripts/kit build`, `python3 scripts/kit check` ending `check: ok`, and
  `python3 scripts/kit test` passing, on Python 3.9 as well. One test per acceptance criterion.
- Limits to state in the docs: the outcome signals see only what is removed in the same file path (a renamed file
  loses them), a rewrite is not always a defect, a problem nobody fixed is invisible, and with few runs the counts
  show a trend, not a verdict. A forbidden command run from inside a script, an alias or another language leaves
  no hook line: the log shows where a hook ran, never everything that ran. Whether a Codex hook may write to the
  user's log folder is not verified yet; if it may not, Codex lines are missing and the scorecard says so.

## Plan
1. `plugins/core/lib/ledger.py`: kit version, ledger append, line prints, safe paths. Tests in
   `tests/test_ledger.py` (AC-2, AC-12).
2. `pr_review.py` and `bugfix.py`: stamp `kit` and `verifier_model` at `start`, write the ledger at `start` and
   after `verify`. Tests in `tests/test_pr_review.py` and `tests/test_bugfix.py` (AC-1, AC-3).
3. `plugins/core/lib/scorecard.py` and `kit scorecard`: grouping, counts, later outcomes from the ledger and from
   `git log`. Tests in `tests/test_scorecard.py` (AC-4, AC-5, AC-6, AC-11).
4. `plugins/core/lib/hooklog.py` and the three hook scripts (`command_guard.py`, `router.py`, `memory.py`): hook
   log, `false-block`, shadow candidate; the used / not used section and `--log` in the scorecard. Tests in
   `tests/test_command_guard.py`, `tests/test_router.py`, `tests/test_memory.py`, `tests/test_scorecard.py`
   (AC-7 to AC-10, AC-13 to AC-16).
5. Docs: README, the pr-review, bug-fix and command-guard `SKILL.md` files, `.gitignore` for the candidate.
   `kit build`, `kit check`, `kit test` on both Python versions.

## Test plan
`python3 scripts/kit test` and the same under `/usr/bin/python3` (3.9). Each AC maps to one named test in the
files listed in the plan; the tests use throwaway repositories and the fake CLIs in `tests/fakecli.py`. The live
evals are not needed: no model behaviour changes.

## Open questions
- none

## Implementation log
- 2026-12-15 08:25: version 2, approved in chat before any code of step 4: the guard log became a log of every kit hook in the user's folder, with the used / not used signals and `--log` (R-6, R-9, AC-13 to AC-16).
- Step 1: `plugins/core/lib/ledger.py` (kit version, ledger, line prints, no write through a link); `tests/test_ledger.py`, 7 tests.
- Step 2: `pr_review.py` and `bugfix.py` stamp `kit` and `verifier_model` at `start` and write the ledger at `start` and after `verify`; `xvendor.py` gained `verifier_model`, `run_prints`, `ledger_record` and `Shadow.blob`. The 137 existing review and bug-fix tests still pass.
- Step 3: `plugins/core/lib/scorecard.py` and `kit scorecard`. `updated_ts` keeps milliseconds, so two runs in the same second stay in order.
- Step 4: `plugins/core/lib/hooklog.py`; the guard, the router and the memory hook write their line after their answer is out. The candidate guard's answer counts only by its own words (`allowed`, `Blocked by`): a crash also exits 1. A payload that is not a JSON object keeps the behaviour each hook had.
- Step 5: README, three `SKILL.md` files, `AGENTS.md`, `.gitignore`. `kit test` and `tests/helpers.py` point `AGENT_KIT_STATE` at a temp folder.
- Deviation from the plan: the acceptance tests of steps 2 to 4 are together in `tests/test_scorecard.py` (they need a review, a bug fix and the hooks in one fixture), not spread over the four files the plan named.
- Measured: the guard hook took 39.8 ms (median of 40 runs) before and 40.7 ms with the log, on the same policy.
- Seen in real use: a Claude Code session that started in another repository after step 4 left its two session-start lines (router, memory) in `~/.agent-kit/log/hooks.jsonl`.

- Cross-vendor review (Codex, 15/12): 3 P1, 9 P2, 1 P3, each reproduced by a failing test in `tests/test_scorecard.py` (class `ReviewFindings`) or `tests/test_ledger.py` before the fix. P1: the candidate guard is isolated from the decision (bytes that are not UTF-8, any exception); the scorecard and the kit version read git with `GIT_OPTIONAL_LOCKS=0` and `GIT_NO_LAZY_FETCH=1`, and a blob missing from a partial clone is unknown, not empty; the ledger opens `.agent-kit` and `ledger` one component at a time without following links. P2: all worktrees are one history and runs are keyed by checkout and name; the branch logged is the one of the hook's `cwd`; a side that is binary, unreadable or over 1 MB is unknown; `git log` is limited to the printed paths (no 400-commit window; a cut over 5,000 commits is reported); each round records the verifier model it ran; only finished runs count in the later outcomes; a ledger `.gitignore` without `*` stops the write; renames are followed; `--all` prints other repositories when this one is empty. P3: the minimum line length counts characters. Suite after the fixes: 354 tests OK; Python 3.9 on the eight affected files: 245 OK.

## Result
All in `tests/test_scorecard.py` unless another file is named. `python3 scripts/kit test`: 328 tests, OK.
`/usr/bin/python3` (3.9.6) on the seven affected test files: 219 tests, OK. `kit build`: up to date. `kit check`: ok.

- AC-1 · `test_a_finished_review_is_still_counted_after_its_folder_is_deleted` · done
- AC-2 · `test_a_run_carries_the_kit_version_and_the_verifier_model`; `test_ledger.py` `test_the_content_is_equal_for_identical_copies_and_changes_with_a_script` · done
- AC-3 · `test_a_run_that_never_reaches_verify_is_unfinished` · done
- AC-4 · `test_each_kit_content_has_its_own_row` · done
- AC-5 · `test_a_later_fix_that_removes_a_fixed_line_means_the_bug_came_back`, `test_a_later_fix_elsewhere_in_the_file_reports_nothing` · done
- AC-6 · `test_a_later_fix_commit_on_reviewed_lines_means_the_finding_escaped` · done
- AC-7 · `test_the_guard_logs_where_it_ran_and_what_it_decided_never_the_command` · done
- AC-8 · `test_a_log_that_cannot_be_written_changes_no_hook` · done
- AC-9 · `test_a_wrong_block_shows_next_to_its_rule` · done
- AC-10 · `test_a_candidate_guard_is_asked_and_never_decides`, `test_a_candidate_that_crashes_or_hangs_changes_nothing` · done
- AC-11 · `test_no_records_is_said_plainly` · done
- AC-12 · `test_no_record_holds_source_commands_or_prompts` · done
- AC-13 · `test_the_router_and_the_memory_hooks_leave_their_lines` · done
- AC-14 · `test_a_session_with_a_run_and_no_hook_line_is_reported` · done
- AC-15 · `test_a_skill_that_was_suggested_and_not_started_is_reported` · done
- AC-16 · `test_the_log_is_printed_for_this_repository_or_for_all` · done

Not verified: a hook run by Codex writing to the log folder (no Codex session ran after the change), a linked
worktree's ledger read from the main checkout (written, no test), and the live evals (`kit test --live`, not run:
no model behaviour changed).
