---
title: "Regression checks before another review"
version: 1
status: done
created: "2026-12-15 17:57 -0300 · GPT-6 · Codex"
approved: "2026-12-15 17:57 -0300 · by the user in chat"
source: "User approval in chat on 2026-12-15 for the two existing skills and the runner pilot"
---

# Regression checks before another review

## Problem
Repeated reviews of the pytest runner found cases where a retry hid a failure or a valid command was
rejected. A green suite alone did not show which test bodies ran.

## Goal
Catch these errors before asking for another review. Keep a runnable example with every reproducible
P0 or P1 and reconsider the design when two fixes fail to restore the same invariant.

## Scope
- **In** — instructions for both sides of bug-fix and pr-review, and offline tests for the runner.
- **Out** — new skills, hooks, dependencies, scorecard changes, runner changes and extra verifier calls.

## Requirements
- R-1. Define the invariant, test the suspected cause, and compare the same cases before and after a fix.
- R-2. Hand off executable evidence and an independent counterexample or control. Count correction
  attempts separately from verifier calls. Review the design before a third attempt on the same invariant.
- R-3. Compare actual test execution with Bash and verify what the two public commands decide.
- R-4. Check the tests against known defects using disposable copies.

## Acceptance criteria
- AC-1. Given a reproducible P0 or P1, when the author and verifier follow the skills, then they provide
  a runnable test, a control, a command and the observed result. The author compares baseline and candidate.
- AC-2. Given two failed corrections of the same invariant, when it recurs, then both skills call for a
  design review before another patch, preserving the existing verifier limit and human gate.
- AC-3. Given a failing test and a passing retry, when the shell exits zero, then the runner preserves
  which bodies ran and the failure blocks approval. A legitimate pass still succeeds.
- AC-4. Given a partial refund fix, when bug-fix verifies, then it stops before the verifier. Given a
  failing or passing test command, when doctor checks it, then it reports the corresponding outcome.
- AC-5. Given a dropped failure, an accepted empty suite, a timeout counted as red, a lost parallel
  report or a spurious refusal after a harmless variable, when each defect is introduced separately,
  then a named test fails for the intended reason and passes on the unmodified implementation.

## Constraints
Use local fixtures and fake verifier CLIs. Keep the user checkout free of mutations. Keep Python 3.9
compatibility. Do not add another shell parser to the tests.

## Plan
1. Add independent cases in tests/test_runner_contract.py and replay them against an earlier runner.
2. Update bug-fix and pr-review instructions and verifier prompts. Keep the current JSON schemas.
3. Inject five defects in disposable copies, check the controls and run the offline suite.

## Test plan
Check AC-1 and AC-2 against both sets of instructions and the prompts sent to the fake verifiers.
Run AC-3 and AC-4 with `python3 -m unittest discover -s tests -p test_runner_contract.py`.
For AC-5 check a failing assertion for each mutation, excluding skips and harness errors.
Run `python3 scripts/kit build`, `python3 scripts/kit check` and `python3 scripts/kit test`.

## Open questions
- None.

## Implementation log
1. Added eight shell comparisons and three CLI cases. An earlier runner failed all three CLI checks.
   The current runner passed them. The two positive cases with no observer and a single shared module
   exposed the attribution limit below. The positive controls without an observer use distinct files.
2. Updated both sets of instructions and both verifier prompts. The CLI schemas and round counters stay unchanged.
3. Applied one fault at a time to disposable copies of xvendor.py. Each selected test passed before
   the mutation and failed at the expected assertion afterwards. No injected fault enters the kit.

## Known limit
Replaced on 15/12/2026 by a design decision of the user after an independent review (option A, see
`2026-12-15-failure-catalogue-gaps.md`): the kit no longer observes pytest, and a command whose exit code can lose a
failure is refused whichever test fails. AC-3 now reads: given a failing test and a passing retry joined by `||`, the
kit refuses the command; given the steps joined by `&&`, a legitimate pass succeeds. `tests/test_runner_contract.py`
checks both.

Replaced again the same day (option S, after the external review that followed option A): a test command is steps
joined by `&&`; the kit runs each step in its own `bash -o pipefail`, re-running the steps that prepare the shell, and
judges each step by its own output. AC-3 now reads: given `||`, the kit refuses the command and runs nothing; given the
same steps joined by `&&`, the kit runs the same tests as bash and reaches the same exit code, and a pytest whose
summary goes into a file is refused. `tests/test_runner_contract.py` checks all three.

Replaced a third time (D1, `2026-12-15-test-runner-architecture.md`): steps run without a shell. `||`, `|` and `>` are
refused before anything runs; `&&` steps run the same tests as bash with the same exit status, judged by each step's
JUnit report. `tests/test_runner_contract.py` checks it.

## Result

| Criterion | Evidence |
|---|---|
| AC-1 | Both author guides specify the invariant, control, command, comparison and handoff. Four fake CLI runs captured the new verifier instructions and returned a test patch, one per skill and host. |
| AC-2 | Both skills require a design decision after two failed corrections. Both scripts retain MAX_ROUNDS = 3. The design check is an instruction for the agent. |
| AC-3 | RunnerContract.test_shell_and_kit_run_the_same_tests compared eight commands with Bash. Each body recorded its name independently. |
| AC-4 | Both doctor cases and test_partial_fix_stops_before_the_verifier caught the earlier behaviour. The updated runner passed all three. The four test methods passed under Python 3.9 and 3.11 through 3.15 with the same pytest CLI. |
| AC-5 | All five controls passed and all five mutations triggered the intended assertion. See below. |

### Mutation checks

Run each selected test first, then repeat on a throwaway copy with only the listed change. Count
only a failure at the expected assertion. A skip, a harness error or a different failure needs investigation.

| Fault injected in xvendor.py | Test that caught it | Observed effect |
|---|---|---|
| Ignore evidence.failed when the shell exits 0 | test_runner_contract.RunnerContract.test_shell_and_kit_run_the_same_tests | The kit allowed four failed first attempts. |
| Skip the empty-suite check in test_problem | test_bugfix.BugFix.test_a_full_suite_that_ran_no_test_is_not_a_passing_suite | Verification returned 0 instead of 10. |
| Have timed_out always return false | test_bugfix.BugFix.test_a_test_that_times_out_is_not_a_reproduced_bug | The timeout was recorded as red. |
| Keep only the last root in own_reports | test_bugfix.CommandUntouched.test_parallel_suites_are_never_taken_for_nested_ones | The parallel failure disappeared. |
| Mark a command inconclusive whenever it contains a dollar sign | test_runner_contract.RunnerContract.test_doctor_accepts_a_pass_with_an_unused_retry | The doctor returned 1 for a valid pass. |
