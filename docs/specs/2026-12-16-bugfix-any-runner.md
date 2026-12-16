---
title: "bug-fix in any language: the kit runs the test, the verifier reads the output"
version: 1
status: done
created: "2026-12-16 · claude-fable-5-2 · Claude Code"
approved: "2026-12-16 09:36 -0300 · by the user in chat"
source: "user request in chat (16/12): the two agents can read the test output; do not refuse every runner but pytest"
---

# bug-fix in any language

## Problem
bug-fix refuses every reproducer that is not pytest (`no-adapter`): jest, go, unittest, flutter, `make test`. The
version published before accepted them with a weaker check, so this is a loss for every project outside pytest.

## Goal
bug-fix works with any test command. The kit runs it and keeps the real output; the model that did not write the fix
reads it and says which test failed and passed. pytest keeps its automatic proof.

## Scope
- **In:** one option of `bugfix.py start`, three questions for the verifier, the label in the report, the skill text.
- **Out:** adapters per runner; the command converter; the pytest path; the frozen battery; the full suite and doctor.

## Requirements
- **R-1** `start --verifier-reads-output` accepts a plan with no pytest step. Without it, such a plan is refused as
  today, and the message gives the option. With a pytest step the option is refused: that plan has automatic proof.
- **R-2 Red:** the plan ends with a failing status. A time-out, a program that cannot run (126, 127) or a pass is not
  red, as today. The plan is stored, and green runs the same one.
- **R-3 Green:** every step succeeds, in a clean copy. The files changed before red may not change, as today.
- **R-4 Questions.** The verifier gets both outputs (up to 400 lines per step) and must answer:
  `failed_test` (the name and file of the test that failed before, or empty), `failed_before` (it ran and failed by an
  assertion about the reported bug, not by a build, import or setup error), `passed_after` (the same test ran and passed;
  not skipped, filtered out or renamed). It may run the tests in its copy to check.
- **R-5 Decision.** Accepted only when red and green hold, all three answers are positive and the existing checks pass. A
  "no", an empty test or a missing answer is an open item. When the named file changed between red and green, it is an
  open item too.
- **R-6 Label.** `BUGFIX.md`, the state and the final message say "test result read by the verifier, not proven by the
  kit". An accepted fix in this mode never reads as proven.

## Acceptance criteria
- AC-1: given `node --test` or `python3 -m unittest`, when start runs without the option, then it is refused before
  anything runs and the message names the option; with the option, a failing test is red.
- AC-2: given a real fix and a verifier that confirms the three answers, then it is accepted and carries the label.
- AC-3: given green output and one negative, empty or missing answer, then it is not accepted.
- AC-4: given a command that passes before, times out or is not found, then it is not red.
- AC-5: given that the test named by the verifier is in a file that changed after red, then it is not accepted.
- AC-6: given a pytest reproducer, then nothing changes; the 59-case gate reports 0 regressions and the option is refused.

## Known limit
A model can misread an output, and a test already committed is protected only after the verifier names its file. This
mode is for normal use, not a proof.

## Plan
1. Tests for AC-1 to AC-6 with the fake verifier and real node and unittest.
2. `testrun.py` (message), `bugfix.py` (option, red, green, questions, decision, label), `verifier.md`.
3. `SKILL.md`: pytest has automatic proof; any other runner uses the option.
4. Affected tests and `kit gate` while working; every Python and Linux once at the end; one review with closed scope: only
   a P0 or P1 reproducible in normal use blocks.

## Open questions
- none

## Implementation log
- 16/12: tests first (`tests/test_bugfix_any_runner.py`), then the option, the verifier's questions, the file check and
  the label. The file check reuses the one of the pytest path, so links to the named file count too. A report without the
  new answers is no report: no round is used.
- Two runs with the real Codex verifier on a small node project: a real reproduction was accepted, with the right test
  named and its lines quoted; a test that had failed on a missing import, described in `bug.md` as an assertion, was
  rejected for that reason.
- Independent review, two P1, each reproduced by a test first: a removed test was hidden by another file with its name
  (AC-5; a moved test too, since git listed only the new path), and a pytest step declared with evidence `exit` got past
  its automatic proof (AC-6). Two P2 closed with them: `status` shows the label, and the report no longer says that the
  test passes when the verifier did not.

## Result
| AC | Evidence (`tests/test_bugfix_any_runner.py`) |
|---|---|
| AC-1 | `test_a_runner_the_kit_cannot_read_needs_the_option` |
| AC-2 | `test_a_fix_the_verifier_confirms_is_accepted_with_the_label`, `test_node` |
| AC-3 | `test_a_no_or_an_empty_answer_is_an_open_item`, `test_a_missing_answer_is_no_report` |
| AC-4 | `test_what_is_not_red`; time-outs use the code of the pytest path |
| AC-5 | `test_the_file_the_verifier_names_may_not_have_changed`, `test_a_new_test_may_not_change` |
| AC-6 | `test_pytest_keeps_its_automatic_proof`; gate against the published version: 59 ids, 0 regressions |

The tests use a fake verifier. How well a real model reads an output was seen in two runs only (see the log).
