---
title: "Failure catalogue: the cases the kit does not catch yet"
version: 1
status: done
created: "2026-12-15 09:40 -0300 · Claude Opus 5.5 · Claude Code"
approved: "2026-12-15 09:44 -0300 · by the user in chat"
source: "chat with the user, 2026-12-15: a Codex review that crossed the 23 pitfalls of the user's evals guide with the kit"
---

# Failure catalogue: the cases the kit does not catch yet

## Problem
A review crossed 23 known ways a test or a run can look fine while it is not with the kit's code. Ten are covered.
Seven are covered in part and six not at all. One gap was a real defect: bug-fix accepted a fix when the full
suite ran zero tests (Python 3.9's unittest exits 0 with "Ran 0 tests ... OK").

## Goal
Each case that belongs to the kit has a check that fails loudly; each case that belongs to the project under review
is in the review guidelines, so the reviewer looks for it.

## Scope
- **In:** the zero-test defect (done first, as a bug fix); `kit test --pythons`; verifier failures classified and
  counted; a test that a retried `verify` is idempotent; the guard and shell variables; `make -n`; doctor checks for
  `.dockerignore`, aliased mounts and the user folders the macOS sandbox leaves writable; three review checks.
- **Out:** a guard.json for repositories that have none (the user writes one with the command-guard skill); command
  rules beyond what each `guard.json` says (case 14: the guard already parses compound commands); refreshing the
  Codex copy of the plugin (the user's step, with the hook approval); a general proof that no other path aliases the
  checkout (the checks below cover bind mounts and known mount types).

## Requirements
- R-1 **Zero tests (cases 01, P1).** `xvendor.ran_no_tests(output)` recognises the "nothing ran" summary of
  unittest, pytest, jest, mocha, cargo, go and dart/flutter. bug-fix: a reproducing test that ran no test is not red
  (exit 6); a green run that ran no test is not green; a full suite that ran no test is an open item the verifier
  cannot waive. The pr-review doctor fails `--run-tests` when the suite ran no test. `kit test` fails when unittest
  ran no test.
- R-2 **Python versions (case 05).** `kit test --pythons` runs the suite once per interpreter found
  (`/usr/bin/python3`, `python3.9` to `python3.15` on PATH), one run per distinct version from 3.9 up, prints a line
  per version, and fails when any run fails or when no 3.9 interpreter was found. AGENTS.md asks for it before a
  commit that changes a script.
- R-3 **Infrastructure failures (case 06).** When the verifier cannot give a report, `verify` writes a ledger line
  with `failure` set to one of `timeout`, `cli-exit`, `no-report`, `logged-out`, keeps the round and the status as
  they were, and exits as today. The scorecard counts these per kit version, apart from verdicts.
- R-4 **Retries (case 07).** A test proves that a `verify` stopped by a verifier failure uses no round, adds no
  result line, and that the next `verify` completes normally.
- R-5 **Shell variables (case 11).** When a rule's decision depends on an argument written as a shell variable
  (`make -n $t`, `git $sub origin`, `git branch $f x` with a `flags` rule), the guard blocks it as unreadable, with
  a message to write the value. A variable in a place no rule looks at (`git log $ref`) is allowed.
- R-6 **`make -n` (case 12).** A test proves that a rule on a make target blocks `make -n <target>` too.
- R-7 **`.dockerignore` (case 16).** The pr-review doctor warns when a Dockerfile exists and `.dockerignore` does
  not exclude `AGENTS.md`, `CLAUDE.md`, `.claude`, `.codex` and `.agent-kit` at every depth (`**/` patterns).
- R-8 **Aliased mounts (case 20).** The doctor warns when a mount exposes the checkout under another path: on Linux
  a bind mount whose source is inside the checkout (`/proc/self/mountinfo`); on macOS a `nullfs`, `bindfs` or FUSE
  mount whose source is inside it (`mount`).
- R-9 **macOS user folders (case 22).** The doctor names the user temp and cache folders the macOS sandbox leaves
  writable. A profile key `sandbox_user_dirs: false` closes them (some Java and compiler runs need them, so the
  default stays as today).
- R-10 **Review checks (cases 08, 09, 13).** `pr-review/guidelines.md` asks the reviewer to check amounts with their
  unit, currency and period (and a near miss); that an eval's answer key cannot reach the system under test; and
  that a search piped to `head` was counted first.

## Acceptance criteria
- AC-1: given a suite whose output is Python 3.9's "Ran 0 tests ... OK" with exit 0, when bug-fix verifies, then
  the fix is not accepted and the report says the suite ran no test; the doctor reports it as a failure.
- AC-2: given a reproducing test that ran no test (exit 5), when bug-fix starts, then it exits 6.
- AC-3: given two interpreters of different versions, when `kit test --pythons` runs, then it prints one line per
  version and exits 1 when one run fails.
- AC-4: given a verifier that exits non-zero, when `verify` runs, then the ledger has a line with
  `failure: cli-exit`, the round is unchanged, and the next `verify` with a working verifier finishes round 1.
- AC-5: given a make rule, `make -n $t` and `make -n deploy-x` are blocked; given a git-write rule, `git $sub origin`
  is blocked and `git log $ref` is allowed.
- AC-6: given a Dockerfile and a `.dockerignore` without `**/AGENTS.md`, the doctor warns; with the five patterns it
  does not.
- AC-7: given mount information with a bind mount of the checkout, the doctor warns (tested with the parser on a
  sample of `/proc/self/mountinfo` and of macOS `mount` output).
- AC-8: given `sandbox_user_dirs: false`, the sandbox profile does not make the user temp and cache folders
  writable; the doctor lists them otherwise.
- AC-9: the guidelines contain the three checks of R-10.

## Constraints
- Python 3.9 standard library. After the change: `kit build`, `kit check`, `kit test`, and `kit test --pythons`.
- The repository is public: no project names or paths in code, tests or docs.
- No model call in tests.

## Plan
1. R-1 (done as a bug fix, reproduce-first), then `kit test`'s own zero-test check.
2. R-2 in `scripts/kit`; AGENTS.md.
3. R-3 and R-4 in `xvendor.run_verifier` callers, `ledger`, `scorecard`; tests.
4. R-5 and R-6 in `command_guard.py`; tests.
5. R-7, R-8, R-9 in the doctor and `xvendor`; tests.
6. R-10 in `guidelines.md`; README notes; `kit build`, `kit check`, `kit test --pythons`.

## Test plan
One named test per acceptance criterion, in the test file of the code it touches. Commands: `python3 scripts/kit
test` and `python3 scripts/kit test --pythons`.

## Open questions
- none

## Implementation log
- R-1 first part, before this spec (bug fix): `xvendor.ran_no_tests`; bug-fix red, green and suite; the doctor.
  Reproduced first by `test_a_full_suite_that_ran_no_test_is_not_a_passing_suite`,
  `test_a_reproducing_test_that_ran_no_test_is_not_red` and `test_a_test_command_that_ran_no_test_is_not_ready`
  (all three failed before the change; the second showed a second defect: exit 5 with no test counted as red).
- R-1 second part: `kit test` watches unittest's summary and fails when the suite ran no test.
- R-2: `kit test --pythons` (`interpreters`, `run_suite` in `scripts/kit`); AGENTS.md.
- R-3, R-4: `xvendor.VerifierFailure` and `verifier_failed`; pr-review and bug-fix record the failure in the ledger
  and keep the round; the scorecard counts `verifier_failures` per kit version.
- R-5: `matches` returns "var" when a rule decides on a shell variable; `decide_rule` blocks it with its own
  message. Seen on a real policy: a quoted variable in a read-only command (`gcloud logging read "$Q"`) is also
  blocked when the rule uses `any`; the message says to write the value.
- R-6: already true; now pinned by a test.
- R-7 to R-9: `xvendor.dockerignore_gaps`, `aliased_mounts`, `sandbox_writable` and the profile key
  `sandbox_user_dirs`; the doctor reports them. R-10: `guidelines.md`, section "Results that look right and are not".

- Fourth review (15/12), each item reproduced first: the zero-test verdict is taken from the whole output before it
  is cut to 25 lines (`run_argv` appends a mark); any sign that a test ran wins over a zero summary (mocha
  `0 passing, 1 failing`, several pytest runs), and go's `[no tests to run]` counts as zero; a verifier that exits
  with an error is never a verdict, even with a report; a report is checked against its schema's required fields;
  the ledger keeps a failure's kind and a short fact, never CLI text; `.dockerignore` is read the way Docker reads it
  (`!` lines, untracked Dockerfiles, `<Dockerfile>.dockerignore`); the doctor's sandbox line comes from the trusted
  profile; an unreadable mount table is reported as unknown. Tests: `tests/test_bugfix.py`
  `test_zero_tests_hidden_behind_a_long_tail_still_count_as_zero`, `tests/test_pr_review.py` class `FourthReview`.
- Fifth review (15/12): a suite that ran a test followed by an empty one got a different verdict depending on the lines
  between them, because the cut output kept only the zero summary. `run_argv` now also marks "tests ran" when the cut
  drops that evidence, and a mark counts only as the last line. Test: `tests/test_bugfix.py`
  `test_the_verdict_does_not_depend_on_the_lines_between_two_suites`.
- Sixth review (15/12): a test that was filtered out, skipped, or whose file did not load or compile counts as not run
  (pytest, unittest, jest, go, cargo, dart), so `bugfix.py start` no longer records it as red. Checked against the real
  runners, 26 commands; their output is the fixture (`NOT_RUN`, `RAN` in `tests/test_bugfix.py`).
- Seventh review (15/12): colours, `-qq`, `--continue-on-collection-errors` and `--collect-only` still gave false results
  with pytest. `run_argv` now asks pytest for its JUnit results through `PYTEST_ADDOPTS` and reads them first, falls back
  to pytest's exit codes 2 to 5 and to the text without ANSI codes, and returns the evidence with the output instead of
  writing marks into it. A command that fails while every test that ran passed is no longer red, which also covers a
  file that did not load next to a test that ran. Checked with 48 real commands. Limits: several pytest runs in one
  command leave only the last results file (the others are judged by their text), and the other runners are judged by
  their text alone.
- Eighth review (15/12): the command no longer runs a second time when the project turns the JUnit plugin off; that is
  looked up first in the command and the pytest settings, and a refusal that was not foreseen is "no result" with the
  way out. The results file wins over words in the output; text patterns are whole lines of each runner, never a loose
  "1 failed". In a command that is more than one pytest run, the other runners still count by their lines.
- Ninth review (15/12): the DEBUG trap that followed `||` in Bash is gone. It lost failures in some spellings of the
  command and changed `BASH_REMATCH`, traps, `$-`, `$LINENO` and the functions the command could see, and so which test
  ran. The command now reaches `bash -c` byte for byte, also in the sandbox, where an outer `sh` writes the start mark
  and execs the shell. The pytest runs without the observer write their JUnit reports to a FIFO, so each one is read in
  order and none overwrites another. When a run may have left no report, the result is refused. Tests:
  `tests/test_bugfix.py` class `CommandUntouched`. Checked with 600 generated commands (5 ways to start pytest, 8 shell
  shapes) against plain Bash: the same tests ran with the same exit codes, and no hidden failure was accepted.
- Tenth review (15/12): three guesses of the ninth are gone. A report was matched to a call by its file name, so a retry
  with `-k` supplied the first call's result: now a report counts for a run in doubt only when no other call could have
  left it. A nested pytest was told from a parallel one by the clock: now the report path ends in
  `$PYTEST_CURRENT_TEST`, which pytest expands and sets only for what runs inside a test. Any `$` made a command
  doubtful: now each call is judged by its own words. The plan counts a pytest behind a launcher it does not know
  (`env -u`, `nice`, `bash -c`, a quoted `$(...)`) as one that may leave no result, and marks the runs whose failure the
  exit code can lose. Tests: `CommandUntouched` (14 tests). Checked with 1,575 generated commands (5 ways to start
  pytest, 21 shell shapes) against plain Bash: no difference, no hidden failure accepted, none refused when every pytest
  was started plainly. Limits: a script or a Make recipe that hides a failing pytest from its output and its
  environment is judged by its exit code; a loop is judged by the results that arrive.

- Eleventh review (15/12), a design change approved by the user (option A). An independent review found 7 more P1, and
  five had one cause: to observe pytest, the kit changed its environment (`PYTHONPATH`, `PYTEST_ADDOPTS`, a plugin, an
  output relay), so a passing test could fail, a coverage limit flip, a project's own report or path be lost, and code
  that manages its children hang. The observer, the JUnit reports and the command plan are gone (`pytest_observer.py`,
  about 840 lines). `testrun.py` replaces them with two questions answered apart: can the command's exit code lose a
  failure (`a; b`, `a || b`, `a &`, a test in `$(...)` or a condition, a loop without `set -e`, a pipe without pipefail:
  refused, with the way to write it), and does the output show that a test ran and whether one failed. The other two
  P1 (unittest counting skipped classes, cargo counting ignored tests) and three P2 (go with coverage, a missing pytest
  fixture, an allow-list in `.dockerignore`) are fixed too. Tests: `tests/test_testrun.py` (shapes, real output, and
  real runners end to end), `tests/test_runner_contract.py`. Checked against plain Bash with 1,575 generated commands:
  no difference, no hidden failure accepted; 725 refused, none of them a command joined only by `&&` or a single step.
  Limits: some valid commands are refused (`pytest a || pytest b`, `pytest > log`, `python3 -c ...; pytest`), and a
  script or a recipe that hides a failure from both its output and its exit code is judged by its exit code.
- Review C of the new design (15/12, 5 P1, 2 P2, each reproduced first): a failure shown with exit 0 is accepted only
  when every step that may run tests is a known runner that judged it itself, so `script/test`, `./test`, `find -exec`
  and a step the kit did not see no longer hide one; a program named by a path is never the shell's `test`; comments
  are removed outside quotes only; a known runner with no summary (a mocha file that does not load, `go test -json`)
  proves nothing; dart's "No tests ran." and "All tests skipped." and vitest's "no tests" and all-skipped lines count as
  no test; a backslash-newline continues the command; a Dockerfile in a folder with agent files and no `.dockerignore`
  of its own is reported. Tests: `tests/test_testrun.py`; the reviewer's own 20 tests pass, except one that asserted
  the old, wrong step list.
- External review of that version (15/12, 3 P1 and 6 P2) and review D (2 P1, 4 P2): a subshell with `set -e`, and a
  pytest whose summary went into a file before `|| exit 1`, still passed; patching the shape rules a third time was
  not converging, so the user chose a design change (option S). A test command is now steps joined by `&&`
  (`testrun.split`). Each step runs as written in its own `bash -o pipefail`, after the steps that prepare the shell
  (`cd`, `export`, assignments, `umask`, `ulimit`, `set -e`, `source .venv/bin/activate`), the run stops at the first
  step that fails, and each step is judged by its own output (`xvendor.run_tests`). Everything else is refused before
  it runs, with the reason: `;`, `||`, `&`, new lines between commands, `( )`, `{ }`, keywords, heredocs, a test in
  `$(...)` (a lookup such as `$(which pytest)` is fine), `eval`, `alias`, `trap`, `read`, `pushd`, `exec` with only
  redirections, `source` of another script, `set +e`, `$_`, `[[ =~ ]]`, a value computed with `$(...)` in a step that
  is carried, and `bash -c` whose script breaks these rules or pipes without pipefail. Review D: a step that runs its
  tests through a wrapper (`npm test`, `make`, a script) and fails with no failed test is not a red (`unproven`, exit 6);
  go's package `FAIL` line and cargo's "test failed, to rerun" no longer count as a failed test; mocha, cargo and
  vitest saying no test file or target matched count as no test; dart's GitHub reporter and TAP are read; unittest's
  expected failures do not count as tests that ran; the runner is read from the program (`cat pytest.ini` runs no
  test; `uv run pytest`, `coverage run -m pytest` do). External F3 to F9: each relative `git -C`/`make -C` goes on
  from the one before (and `--git-dir`/`--work-tree` from the last); the scorecard searches later fixes from the HEAD
  of every worktree; the ledger reads `.gitignore` lines as git does (leading spaces kept); a verifier report with a
  value outside the schema's `enum` is no report; `kit test` fails when every test was skipped; `doctor` checks the
  agent files really in the build context against `.dockerignore`, not only the probes; `lock status` compares the
  installed `lock_admin.py` with the installer at HEAD. Every fault was reproduced by a test first. The reviewer's
  two controls that expected `( ... ) && ...` and `pytest ... || exit 1` to run now get a refusal, by design.
- The S round was reviewed again (S1–S10: 6 P1, 4 P2; 7 regressions) and the runner paused. Its successor is D1,
  approved in `2026-12-15-test-runner-architecture.md`, with a frozen battery and a release gate (`kit gate`).

## Result
`python3 scripts/kit test --pythons`: 427 tests OK on each of Python 3.9 (`/usr/bin/python3`), 3.11, 3.12, 3.13,
3.14 and 3.15. `kit build`: up to date. `kit check`: ok.

- AC-1 · `tests/test_bugfix.py` `test_a_full_suite_that_ran_no_test_is_not_a_passing_suite`; `tests/test_pr_review.py`
  `test_a_test_command_that_ran_no_test_is_not_ready`; `tests/test_kit.py` `test_a_suite_that_ran_no_test_fails` · done
- AC-2 · `tests/test_bugfix.py` `test_a_reproducing_test_that_ran_no_test_is_not_red` · done
- AC-3 · `tests/test_kit.py` `test_pythons_runs_one_suite_per_version_and_fails_on_one_failure`,
  `test_pythons_needs_the_oldest_supported_version` · done
- AC-4 · `tests/test_pr_review.py` `test_a_verifier_failure_is_classified_uses_no_round_and_a_retry_completes` · done
- AC-5 · `tests/test_command_guard.py` `test_a_shell_variable_where_a_rule_decides_is_blocked`,
  `test_a_dry_run_of_a_blocked_target_is_blocked_too` · done
- AC-6 · `tests/test_pr_review.py` `test_the_doctor_checks_that_docker_builds_leave_the_agent_files_out` · done
- AC-7 · `tests/test_pr_review.py` `test_aliased_mounts_are_found_in_linux_and_macos_mount_tables` · done (parser on
  sample tables; no real bind mount was created)
- AC-8 · `tests/test_pr_review.py` `test_the_user_folders_of_the_macos_sandbox_can_be_closed` · done
- AC-9 · `tests/test_pr_review.py` `test_the_review_guidelines_ask_for_the_project_side_checks` · done
