---
title: "Declared test steps (D1): run a project's tests without a shell and prove red and green by test id"
version: 1
status: approved
created: "2026-12-15 21:00 -0300 · claude-opus-5-5 · Claude Code"
approved: "2026-12-15 20:54 -0300 · by the user in chat"
source: "external re-review of the S round (S1–S10); external architecture review (A1–A7, ACCEPTANCE.md, frozen battery); runner-invariants and failure-catalogue-gaps specs"
---

# Declared test steps (D1)

## Problem
Bug-fix and pr-review run the project's tests to decide red (the bug is reproduced), green (the fix works) and whether
the full suite passes. Two designs in one day did not converge, because both interpret bash inside the kit:

| Round | Design | Next review found | Regressions introduced | Already there |
|---|---|---|---|---|
| A (`5a8418`) | the line once in bash; refuse shapes that can lose an exit code | 9 external, 6 review D | not classified | not classified |
| S (`7f3178`) | split at `&&`; each step in its own bash; replay the preparing steps | 10 (6 P1, 4 P2), then 3 (2 P1, 1 P2) | 7 of the 10 | 3 of the 10; the last 3 not classified |

The architecture review found three more problems in S that no design removes by itself:
- **A1** red and green are not tied to the same test: after the fix, the failing case can be skipped, disappear or
  change parameter (`test_amount[10]` red, only `test_amount[1]` green), and the fix is accepted.
- **A2** the green run and the full suite share one copy: a file left by the reproducer makes a broken suite pass.
- **A3** doctor runs `setup_command` before it refuses an invalid test command.

And four limits of the candidates: a script's final report can hide an earlier failure (A4); D2's marker changes
`PIPESTATUS` (A5); a `PATH` entry does not reproduce a virtualenv's activation (A6); zero regressions still passes a
version that keeps its six open P1 (A7).

## Goal
For every plan the kit accepts, its verdict (red, green, no result, refused) matches what the project's tests did, red
and green are proven on the same test ids, and a release is blocked by any open P0/P1, any regression or any required
case without a valid result.

## Decision
D1 for execution, with structured evidence (JUnit or JSON reports) where the runner has it. D2 is rejected (A5: the
marker changes shell state). D3 is rejected as the main design (A4: a final report can overwrite an earlier failure;
reporter support is uneven), and its reports are reused inside D1 steps.

## Scope
- **In:** the plan data model (profile and CLI); validation before any project process; the step executor; per-phase
  clean copies; the pytest evidence adapter; red/green bound to test ids; a refuse-by-default converter for legacy
  `test_command` strings; exit-only steps for opaque suites; the battery in the repository and the release gate; S7
  and S8; the skill docs; a proposed declared plan for the one profile in use, for its owner to commit.
- **Out:** the command guard's parser; `setup_command`, which stays a shell line, runs once per copy in the sandbox and
  is never evidence; adapters for any runner other than pytest (each comes in a later delivery with its own controls);
  changes committed inside any project; the lock install.

## Requirements
- **R-1 Data model.** A plan is versioned JSON: `{"v": 1, "steps": [{"run": [argv], "cwd": "app", "env": {...},
  "python": ".venv/bin/python", "evidence": "pytest"}]}`. The profile holds it as one line under `test_steps`, never
  together with `test_command`. bug-fix takes it with `--test-step-json`, exclusive with `--test-cmd`; a shell string
  is never read as JSON. Duplicate keys, unknown fields, wrong types, mixed forms and empty plans are refused with the
  field and step index. A malformed plan never becomes an empty suite.
- **R-2 Validation first.** The whole plan, each step's runner and each argv are checked before the first project
  process, setup included. A static refusal has a stable reason and the step index. A runtime or sandbox failure is
  inconclusive, never a refusal or a test result.
- **R-3 Execution.** Each step runs once, in order, as an argument list without a shell, in its `cwd` under the copy,
  with the declared environment added; the run stops at the first failure. The process exit and the evidence verdict
  are kept apart. Steps of one phase share the copy and one private temp folder.
- **R-4 Phases.** Red, green, full suite, doctor and the verifier each get their own clean copy and temp root from
  their snapshot, and `setup_command` runs once per copy. Nothing the reproducer writes reaches the suite.
- **R-5 Evidence.** An adapter matches the runner to the real executable and to how it is observed. Reports go to a
  fresh path the kit puts in argv through the placeholder `{report}` (pytest: `--junitxml={report}`), one per step and
  attempt. A missing, stale, empty, duplicate, contradictory or truncated result is inconclusive. No fallback from a
  missing report to summary text. An opaque script, a nested shell, an arbitrary interpreter or a runner without an
  adapter in this delivery cannot be certified by an evidence label. Such a step declares `"evidence": "exit"`: as part
  of the full suite it passes or fails by its exit status and is shown as unproven; it is never red or green proof and
  never a waiver. bug-fix refuses red and green on it: "no adapter for <runner> yet", or "an opaque step proves no
  test".
- **R-6 Red and green by id.** bug-fix stores the plan, the runner, the step, the full ids that failed (with
  parameters) and the hashes of the test files. Green needs every one of those ids to run and pass, and every required
  step to succeed. A skip, a missing id, an ambiguous id or a substitute consumes no verifier round. Skips of other
  tests in the suite are allowed next to passing tests.
- **R-7 Waivers.** An infrastructure error or an inconclusive result never qualifies for the pre-existing-failure
  waiver.
- **R-8 Environment.** The interpreter is declared (`python`, relative to the copy). An optional `venv` field sets
  `VIRTUAL_ENV` and `PATH` as documented; the effects of an activation script are never inferred. `PWD` is the step's
  `cwd`.
- **R-9 Legacy strings.** A `test_command` or `--test-cmd` string is accepted only when it converts exactly: direct
  pytest calls joined by unquoted `&&`, each optionally prefixed by `VAR=x`, plus `cd DIR` (cwd of the next steps) and
  `export VAR=x` (env of the next steps); a simple command of another program (`make test`, `npm test`, `fvm flutter
  test`), with no shell operator, becomes an exit-only step. Everything else is refused with the reason and the
  declared form to use.
- **R-10 Battery and gate.** The reviewer's frozen battery lives in the repository with a manifest of ids and expected
  outcomes that the implementation cannot change. `kit gate` runs it on the baseline and the candidate snapshots and
  prints one row per id: baseline, candidate, evidence, reason. Release needs every required id satisfied, no open
  P0/P1, zero unapproved regressions and every control run; missing, skipped, inconclusive, duplicate or
  infrastructure results never count as passes. Each platform is compared to its own baseline first.
- **R-11 Metrics.** Each review round is logged with: earlier findings fixed, regressions introduced, still open.

## Acceptance criteria
- AC-1: given a plan whose last step is invalid (old `|| true`, or an unknown field after a valid step), when doctor,
  start or verify runs, then it refuses with the reason and step index and no setup, marker or test ran (A3).
- AC-2: given a valid declared plan, when it runs, then each step runs once in order, stops at the first failure, two
  steps read the same setup file from the shared temp folder, setup ran once per copy, and the suite sees no file the
  green run wrote (A2, S1, S2, S10).
- AC-3: given a red on `test_amount[10]`, when after the fix that case is skipped, missing or replaced by
  `test_amount[1]`, then verify reports no proof without using a round; when the real fix makes it pass, then the fake
  verifier accepts (A1).
- AC-4: given a step whose report is missing, stale, empty, duplicated, contradictory or truncated, or a TAP run with
  every case skipped, or a nested failure judged by an earlier step, then the result is inconclusive and waives
  nothing (A4, S6, S9).
- AC-5: given an opaque script that runs the tests twice and reports only the last run, then it is not certified as
  red or green; given the same two runs as two declared steps, then the first failure stops the plan (A4).
- AC-6: given native plans and the legacy subset, when compared with an independent argv reference (native) or the
  exact bash line (legacy), then exit, ordered case events, argument boundaries, environment read, files read, created
  and deleted, child exits and verdicts match; empty arguments, literal operators inside argv, spaces, globs and
  distinct temp roots included; a failed setup never counts as a failed test (A5, A6).
- AC-7: given the battery, when `kit gate` compares S with itself, then it fails (open P1); when one control breaks
  while ten other cases improve, then it fails; when everything is refused, then it fails (A7).
- AC-8: given each legacy control of the approved migration table, then its old refusal reason is asserted and its
  native equivalent passes (S1/S2, S3/F2, S4/S5, F1).
- AC-9: `kit test` accepts a run where one class is skipped in setup and another test passed, and still fails when
  every test was skipped (S7); doctor checks agent files that git ignores but the Docker context holds (S8).
- AC-10: given a full suite declared as an exit-only step (`make test`), when it exits 0, then doctor and verify show it
  as passed and unproven; when bug-fix is given it, or a runner without an adapter, as the reproducer, then start
  refuses with the reason before any process runs.

## Constraints
- Python 3.9+, standard library only; macOS (sandbox-exec) and Linux (bubblewrap).
- The kit never writes a repository's `.git`; the repository is public: no private names, paths or secrets.
- The frozen battery and its expectations come from the reviewer before code; changes to them are reviewed apart.
- First prove one vertical slice (pytest through doctor, start and verify) with its controls and refusal reasons, then
  extend. A reduced runner set is never shipped silently.
- A second failed attempt on the same invariant goes back to design.

## Plan
1. Import the frozen battery (the 42 historical tests byte for byte, `test_contract.py`, the witnesses as
   demonstrations outside the count) and its manifest into `tests/battery/`; write `kit gate` (`scripts/kit`). Prove
   AC-7 on S before any runner change.
2. Plan model and parser: `test_steps`, `--test-step-json`, strict errors (`xvendor.py`, `bugfix.py`, `pr_review.py`).
3. Validation before any process (AC-1).
4. Executor and phases: argv, cwd, env, interpreter, venv, shared phase temp, clean copy per phase (AC-2).
5. pytest adapter with `{report}`; ids bound from red to green in bug-fix (AC-3 to AC-5). Run the slice end to end.
6. Legacy converter and the migration table (AC-6, AC-8); the differential reference harness.
7. Exit-only steps for opaque suites and runners without an adapter (AC-10).
8. S7 and S8 (AC-9).
9. Docs: bug-fix, pr-review and project-profile skills, README. Write the proposed declared plan for the profile in
   use, for its owner to commit.
10. Verification: `kit test --pythons`, Linux in Docker, `kit gate` against S and against `5a8418`, privacy scan.
    The S runner (`testrun.split`, `run_tests` replay) is removed; F3–F9 stay.

## Test plan
AC-1, AC-2, AC-3: `tests/battery/test_contract.py` plus new cases in `tests/test_testrun.py`. AC-4, AC-5: adapter tests
with real pytest and fixtures. AC-6: the differential harness (`tests/test_differential.py`). AC-7: `kit gate` tests on
frozen results. AC-8: the migration table cases. AC-9: `tests/test_kit.py`, `tests/test_pr_review.py`. AC-10:
`tests/test_bugfix.py`, `tests/test_pr_review.py`. Commands:
`python3 scripts/kit test --pythons`, `python3 scripts/kit gate --baseline <snapshot>`.

## Open questions
- none. Decided by the user in chat (15/12): pytest is the only adapter in this delivery; an opaque full suite passes
  by its exit status and is shown as unproven; S7 and S8 are fixed here; the kit proposes the declared plan for the
  profile in use and its owner commits it.

## Consequence to accept with the approval
Until a flutter adapter exists, bug-fix cannot prove red or green in the repository whose profile runs
`fvm flutter test`; its full suite still runs, as an exit-only step shown as unproven. The same holds for projects on
jest, vitest, mocha, go, cargo, dart and unittest, which the kit reads today through summary text.

## Implementation log
- 15/12: S round paused after the external re-review (S1–S10, reproduced on the S copy). Architecture review: D1
  with conditions (A1–A7). The S working tree keeps F3–F9, which are outside the runner.
- Step 1: the frozen battery is in `tests/battery/` byte for byte (checked against the reviewer's sums); `kit gate`
  (`scripts/gate.py`) and `tests/test_gate.py` (12 tests). On real data, S against itself: 0 regressions, 20 open,
  release blocked (AC-7). The expectations (`tests/battery/expectations.json`, 59 ids, 6 approved changes) and the
  migration tests (`tests/battery/test_migrations.py`) wait for the reviewer's freeze before any runner code.
- Step 8, done early (outside the runner): S7, `kit test` counts the tests that passed (a class skipped in setup no
  longer hides a pass); S8, doctor also checks the agent files git ignores and walks only the ignored folders the
  ignore file sends. Tests in `tests/test_kit.py` and `tests/test_pr_review.py`; the frozen S7, S8, F7, F8 pass.
- Freeze (15/12, by the reviewer): `expectations.json`, `test_migrations.py` and `SHA256SUMS` (sha256 `4712e603...`)
  taken byte for byte; S6 approved by the user as a change. The reviewer's gate findings G1 (invalid results could
  release) and G2 (repeated or abnormal results could pass) fixed with their tests (`tests/test_gate_review.py`):
  only pass and fail are comparable on both sides, repeated ids and JSON keys are refused, an abnormal exit is
  infrastructure; a real run also needs `--battery-sha`. Gate S against step 1: 2 fixed, 0 regressions, 17 open.
- Steps 2 to 7: `testrun.py` rewritten (declared plans, the legacy converter that refuses on the first problem,
  JUnit evidence); `xvendor.run_plan`, `suite_verdict` and `phase_temp` (one temp folder per copy, shared by the setup
  and every step; argument lists in the sandbox); bug-fix checks both plans before anything runs, keeps the failed ids
  at red and needs them to pass at green, and runs the suite in a copy of its own; doctor checks the plan before the
  setup. The S runner (`split`, `run_tests`, the summary readers) is gone. The kit's own tests were ported: the S-era
  shape and summary tests were replaced by `tests/test_testrun.py` (converter, declared plans, reports, execution,
  and the comparison with bash), `test_runner_contract.py`, `test_bugfix.py`, `test_pr_review.py` now use pytest.
- Verification (15/12): `kit gate --baseline <S> --battery-sha 4712e603...` on macOS: 59 ids, 19 fixed, 0 regressions
  introduced, 0 open, 8 approved changes, release allowed. `kit test --pythons`: 494 tests OK on Python 3.9, 3.11,
  3.12, 3.13, 3.14 and 3.15. Linux (Docker, Python 3.12, bubblewrap): 494 OK (6 skipped for missing tools), the
  contract 8/8 and the migrations 8/9 (S6 needs node, not in the image; the Linux gate needs it too). `kit check: ok`.
- Independent review of D1 (16/12): gate confirmed against S (19 fixed, 0 regressions) and A (22 fixed, 0
  regressions); 8 new findings outside the frozen cases (1 P0, 4 P1, 3 P2), origin not measured. Fixed, each with the
  reviewer's test failing before and passing after (`tests/test_d1_review.py`): D6 (P0) the report always goes to a
  fresh file of the kit, an own `--junitxml` is redirected, nothing the project chose is removed; D1 the files of the
  failed ids and their `conftest.py` are protected until green, committed or not (the report names each case's file,
  `junit_family=xunit1`); D2 a suite error is no result, never waived; D3 an inconclusive step decides before any later
  failure, and two report options are refused (the reviewer's scenario now stops at validation; a report lost at run
  time keeps the case); D5 a `pytest` that is a project file counts only as pytest's own entry script; D4 every `cd` is
  checked in order at run time, a trailing `cd` is refused; D7 NUL characters are refused at validation; D8 a report's
  counts must match its cases. AC-6 widened: 108 legacy commands against bash, declared plans against an independent
  argv reference (`SameAsArgv`). Round numbers as first logged: 8 found, 8 fixed, 0 regressions introduced (gate against the D1
  version before the round: 0 regressions, release allowed; against S: 19 fixed, 0 regressions). `kit test --pythons`:
  512 OK on Python 3.9, 3.11 to 3.15; Linux: 512 OK (6 skipped), contract 8/8, migrations 8/9 (S6 needs node), the
  review cases 17/17.
- Re-review (16/12), correcting the line above: D6, D2, D3 and D7 closed; D1, D4, D5 and D8 only in the cases given.
  5 new findings (R1 and R2 P1, R3 to R5 P2) and **2 regressions introduced** by that round (a nested pytest root
  refused, `--` broken), which the gate could not see: the battery had no such case. D1 and D5 failed twice, so the
  work is back in design: `2026-12-16-pytest-identity.md`. Not to be released as it is.
- Closed scope (16/12, decided by the user). The runner protects against honest mistakes in an ordinary project, not
  against a project built to deceive it; only a P0 or P1 reproducible in supported use blocks. Fixed, each test failing
  before: R1, every file that can be the reported test is protected, links and their targets included; R2, the program
  is found as the step would find it, a file of the copy or of the user's checkout counts only as pytest's own entry
  script, and the path that was checked is the one started; R4, the kit's options go before `--`. Backlog (P2): R3
  (`cd missing/..`) and R5 (totals of two suites that make up for each other). Documented limits: the bug-fix skill,
  "Known limits". The v1 battery (59 ids) stays; the new cases are in `tests/test_d1_review.py`.
- Final review (16/12): R1, R2, R4 and the file link confirmed; one regression introduced by R1 (L1, P1: a test behind
  a link to a folder, `tests -> qa`, left out when another package had the same file name). Fixed: the reported path is
  tried from every folder of the copy, and the links on the way are protected with their target. L2 (P2, the same case
  refused without the other package) closed by the same change.
- L3 (P2, present before this work, fixed at the user's request): a link to one of two suites with their own
  `pytest.ini` and the same ids (`current -> v1`) could be pointed at the other one. Every link of the copy that leads
  to the failed test is protected now, also one the report does not show.

## Result
| AC | Evidence |
|---|---|
| AC-1 | `test_contract::Contract.test_A3_*`, `test_migrations` refusals (no setup event, no run folder), `tests/test_testrun.py::Legacy`, `Declared` |
| AC-2 | `test_contract::Contract.test_A2_*`, `test_migrations::test_S1_S2_native`, `tests/test_testrun.py::Execution` |
| AC-3 | `test_contract::Contract.test_A1_*` (skip and parameter replaced: verify 10, round 0; controls accepted) |
| AC-4 | `tests/test_testrun.py::Reports`, `Verdicts`; `test_migrations::test_S6_unproven`; frozen S9 |
| AC-5 | `tests/test_bugfix.py::test_a_reproducer_the_kit_cannot_read_is_refused_before_it_runs`, `test_migrations::test_F1_native` |
| AC-6 | `tests/test_testrun.py::SameAsBash` (12 legacy shapes: argv, folder, environment, temp folder, order, exit) |
| AC-7 | `tests/test_gate.py`, `tests/test_gate_review.py`; gate S against S: release blocked |
| AC-8 | `tests/battery/test_migrations.py`, frozen by the reviewer |
| AC-9 | frozen `review_aux` S7, S8; `tests/test_kit.py`, `tests/test_pr_review.py` |
| AC-10 | `test_migrations::test_S6_unproven`; `tests/test_bugfix.py::test_failing_suite_counts_unless_preexisting` |
