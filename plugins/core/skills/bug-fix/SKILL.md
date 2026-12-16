---
name: bug-fix
description: "Fixes a reported bug reproduce-first: write a test that fails for the reported reason, prove it fails before the fix and passes after (the script runs both in clean copies), then a model from the other vendor (Codex when you are Claude, Claude when you are Codex) checks that the test really reproduces the bug and that the fix removes the root cause. At most three checks, then the user decides. Use when asked to fix a bug, an error, a crash or a regression."
---

# Reproduce-first bug fix

The script proves what a test run can prove:
- **red:** your test fails on the code as it was;
- **green:** it passes with your fix;
- the test was not changed after it failed;
- the full suite result after the fix.

The other vendor judges the rest: does the test reproduce *this* bug, and does the fix remove its cause?

- **Files of this skill:** `scripts/bugfix.py`, `bug-template.md` and `verifier.md`, in this skill's folder (in Claude
  Code: `${CLAUDE_PLUGIN_ROOT}/skills/bug-fix`). Below, `bugfix.py` means `python3 <that folder>/scripts/bugfix.py`,
  run inside the repository.
- `--host` is your tool: `claude` in Claude Code, `codex` in Codex. In Codex, run `verify` with escalated permissions
  (it starts the `claude` CLI); in Claude Code it starts `codex exec`.
- **Cost:** every `verify` round runs the other vendor's model through its CLI, on that vendor's plan quota or API credits (for Claude the script removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN`, so it uses the plan login,
unless your user settings send Claude elsewhere: an `apiKeyHelper`, Bedrock or Vertex then bill that account). A fix takes up to three rounds; `doctor --live` makes one tiny call. Tell the user before the first round in a session when quota is a concern.
- **Rules:** follow `.agent-kit/project.md` (run the `project-profile` skill if it is missing). First time in this
  repository: `python3 <skills folder>/pr-review/scripts/pr_review.py doctor --host <h> --live --run-tests`.
  **Never push; commit only if the profile allows it.**
- **Writing:** `bug.md` and what you tell the user go through the `unslop` skill (`../unslop/SKILL.md`).

## 1. Understand and claim
- State the invariant in observable terms. Identify the assumption that could break it and a nearby valid
  case the fix must preserve. Derive the expected outcome from the contract or an independent observation.
- Read the report and find the code path. If the repository has `.agent-kit/memory/`, claim the work with the
  `project-memory` skill (`memory.py new sync`) and check the learned rules for this area.
- Start from a tree with no other uncommitted changes, so the red state holds only the new test.

## 2. Red: write the failing test
- Before editing the implementation, save the failing example and a passing control as runnable tests.
  Record the baseline for both. Vary one relevant input, such as order or a boundary value. Check which
  cases actually ran. Keep the reproducer narrow enough that a passing control cannot mask its failure.
- Write the smallest test that fails **because of the bug**: it should assert the expected behaviour from the report,
  through the same path a user hits. It must not fail for another reason (missing fixture, import error, typo).
- Put the test in a file of its own or in a test file, not in the file you will fix: that file may not change.
- Find the command that runs only this test. With pytest (`pytest -q tests/test_cart.py::test_refund`) the kit proves
  red and green by itself. With any other runner (`npx jest src/cart.test.ts -t refund`, `go test ./cart -run
  TestRefund -v`, `flutter test test/cart_test.dart --plain-name refund`) add `--verifier-reads-output`, and use the
  option that prints each test's name. See "How the kit runs and judges the reproducer" below.
- Run:
  ```
  bugfix.py start --host <claude|codex> --test-cmd "<command>" --title "<short bug title>" [--verifier-reads-output]
  ```
  Exit 5 means the test passes without the fix: it does not reproduce the bug. Rewrite it and try again.
  Exit 6 means the command gave no result: it hit the time limit, could not run, or failed without a failed test.
  That is not a failing test. For a bug that hangs, give the test its own short time limit and a failing assertion.
  Exit 2 means the command was refused before anything ran; the message names the step and the reason.

## 3. Green: fix the cause
- Do not touch the files of the red state (the script lists them). A test must never be bent to pass. If the test
  itself was wrong, set the fix aside, run `start` again to prove the corrected test red, then reapply the fix.
- Fix the root cause, not the symptom. Check other callers with the same cause.
- Replay the same cases and compare outcomes individually. A new failure blocks the fix. If the test
  might pass without exercising the cause, reintroduce that fault in a disposable copy and check that
  the intended assertion fails. A setup error or a skipped test proves nothing. Run the suite and lint.
- Fill `<run>/bug.md` (all six sections: report, expected, actual, root cause, fix, test).
  Include the invariant, commands, before/after results and correction attempts under the existing headings.

## 4. Verify
```
bugfix.py verify
```
| Exit | Meaning | Next |
|---|---|---|
| 0 | accepted | step 5 |
| 10 | the test still fails (no round used), or the verifier found open items | apply the retry rule below |
| 20 | human gate after the third check | show `HUMAN-GATE.md` to the user; they decide |
| 2 | bad input: `bug.md` incomplete, nothing changed, or the test files changed | fix the input |

Open items: the test does not reproduce the bug, the fix misses the root cause, a regression, a P0 or P1 concern, or
a failing suite that is not pre-existing. Answer each one with a change or with evidence in `bug.md`. A test the
verifier wrote may be in `round-N.verifier-files.patch`. For each reproducible P0 or P1, keep a runnable
regression test and its control. Inspect the patch before using it and keep the original red files intact.

**Retry rule.** Count distinct corrections per invariant, including local failures before a verifier call.
After two failed corrections to the same invariant, stop patching. Show both counterexamples, the shared
assumption and a design alternative with its trade-offs. Get a design decision before trying again.
Otherwise update `bug.md`, fix and verify. Infrastructure retries do not count as corrections.
Keep the three-round limit and honor exit 20 immediately.

How the kit runs and judges the reproducer (`--test-cmd` or `--test-step-json`) and the profile's full suite
(`test_command` or `test_steps`): as steps, each an argument list run without a shell, once, in order, stopping at the
first that fails. The steps of one run share a temp folder with the setup, and red, green, the full suite and the
verifier each get their own clean copy. The whole plan is checked before anything runs; a refusal reads
`test plan refused at step N (code): ...`.
- **The kit reads pytest only.** For automatic proof the reproducer needs a pytest step: `pytest ...`, `py.test ...` or
  `python -m pytest ...`. The kit writes the JUnit report to a fresh file of its own (your `--junitxml` or
  `{report}` is redirected there; two report options are refused) and judges the step by that report and its exit
  status. A `pytest` that is a file of the project counts only when it is pytest's own entry script. Any other runner
  (unittest, jest, go, flutter, a script, `make test`) is refused as a reproducer (`no-adapter`) unless you ask for the
  next mode.
- **Any other runner: `--verifier-reads-output`.** The command must fail before the fix and pass after it, and the files
  of the red state may not change. The verifier reads both outputs and names the test that failed, says whether the bug
  made it fail, and whether that same test passed. A "no", or a test file that changed, is an open item. The result says
  "test result read by the verifier, not proven by the kit": repeat that to the user. Never use it to get around a
  refusal of a pytest command.
- **Red** is a pytest step that failed with failed tests: their ids, parameters included (`test_x::test_a[10]`), are
  kept, with the files that can hold them (every file whose path ends like the one pytest reports) and the
  `conftest.py` files above those: they may not change before green, even when they were already committed. An error (a file that does not load, a missing fixture), a skip, a report that is
  missing or disagrees with the exit status or with its own counts, or a time-out is not red (exit 6). **Green** needs
  those same ids to run and pass, and every step to succeed: skipped, missing or replaced ids are not green, and cost no
  verifier round.
- `--test-cmd` takes direct calls joined by `&&`, with `VAR=x` before a call, `cd DIR` and `export VAR=x` between
  them: `cd app && PYTHONPATH=src pytest -q tests/test_cart.py`. Quote what a shell would expand
  (`"test_x.py::test_a[10]"`). Anything a shell would interpret is refused: `;`, `||`, `|`, `&`, `>`, `$(...)`,
  `$VAR`, `~`, globs, `( )`, `{ }`, `if`, loops, `source`, `set`, `exec`, `bash -c`. For more, give declared steps:
  ```
  --test-step-json '{"v": 1, "steps": [{"run": ["pytest", "-q", "tests/test_cart.py"], "cwd": "app",
                                        "env": {"PYTHONPATH": "src"}, "venv": ".venv", "evidence": "pytest"}]}'
  ```
  `evidence` is `pytest` or `exit`; an `exit` step (setup such as `npm ci`) proves no test. `venv` sets `VIRTUAL_ENV`
  and puts its `bin` first on `PATH`; `python` names the interpreter for a `python` step.
- **The full suite** may also have `exit` steps (`make test`, `npm test`): it then passes by its exit status and is
  shown as unproven; when such a step fails, the failure cannot be waived as one from before. A pytest suite that
  selected no test, whose cases were all skipped, that had an error (tests that did not run) or a step without usable
  evidence gave no result, and no result is never waived either.
- A `cd` in `--test-cmd` is checked when the kit reaches it, as bash would: a missing folder stops the plan.
- **Known limits.** The kit protects against honest mistakes, not against a project built to deceive it:
  - a wrapper named `pytest` outside the project (your own `~/bin`, or an altered installation) is trusted as pytest;
  - a test that `setup_command` generates is not compared between red and green; the diff shows what generates it;
  - an assertion kept in a helper module is not protected between red and green; the verifier sees the whole diff;
  - `cd missing/..` does not notice that `missing` is not there;
  - a JUnit report altered so that the totals of two suites make up for each other is not detected.

Each `start` and `verify` also leaves one line in `.agent-kit/ledger/` (see the pr-review skill): the scorecard
uses it to tell, later, whether a fixed bug came back.

## 5. Done
- Tell the user: the bug, the root cause, the fix (files), the proof (red, then green), the suite result, and the
  path of `BUGFIX.md`. Changes stay uncommitted unless the profile allows commits.
- With `.agent-kit/memory/`: close your claim (`memory.py done S-... --note ...`) and record a learning when the cause
  can recur (a wrong assumption, a missing check or test): category `bug`, rule = what prevents it next time,
  evidence = the run folder and the test.
