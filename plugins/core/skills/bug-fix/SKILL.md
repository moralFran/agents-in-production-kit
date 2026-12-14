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
- Read the report and find the code path. If the repository has `.agent-kit/memory/`, claim the work with the
  `project-memory` skill (`memory.py new sync`) and check the learned rules for this area.
- Start from a tree with no other uncommitted changes, so the red state holds only the new test.

## 2. Red: write the failing test
- Write the smallest test that fails **because of the bug**: it should assert the expected behaviour from the report,
  through the same path a user hits. It must not fail for another reason (missing fixture, import error, typo).
- Find the command that runs only this test (for example `flutter test test/cart_test.dart --plain-name "refund"` or
  `npx jest src/cart.test.ts -t refund`).
- Run:
  ```
  bugfix.py start --host <claude|codex> --test-cmd "<command>" --title "<short bug title>"
  ```
  Exit 5 means the test passes without the fix: it does not reproduce the bug. Rewrite it and try again.
  Exit 6 means the command gave no result: it hit the time limit or the shell could not run it. That is not a
  failing test. For a bug that hangs, give the test its own short time limit and a failing assertion.

## 3. Green: fix the cause
- Do not touch the files of the red state (the script lists them). A test must never be bent to pass. If the test
  itself was wrong, set the fix aside, run `start` again to prove the corrected test red, then reapply the fix.
- Fix the root cause, not the symptom. Check other callers with the same cause.
- Run the test and the project's suite and lint.
- Fill `<run>/bug.md` (all six sections: report, expected, actual, root cause, fix, test).

## 4. Verify
```
bugfix.py verify
```
| Exit | Meaning | Next |
|---|---|---|
| 0 | accepted | step 5 |
| 10 | the test still fails (no round used), or the verifier found open items | fix, update `bug.md`, verify again |
| 20 | human gate after the third check | show `HUMAN-GATE.md` to the user; they decide |
| 2 | bad input: `bug.md` incomplete, nothing changed, or the test files changed | fix the input |

Open items: the test does not reproduce the bug, the fix misses the root cause, a regression, a P0 or P1 concern, or
a failing suite that is not pre-existing. Answer each one with a change or with evidence in `bug.md`. A test the
verifier wrote may be in `round-N.verifier-files.patch`; adopt it if it adds coverage.

## 5. Done
- Tell the user: the bug, the root cause, the fix (files), the proof (red, then green), the suite result, and the
  path of `BUGFIX.md`. Changes stay uncommitted unless the profile allows commits.
- With `.agent-kit/memory/`: close your claim (`memory.py done S-... --note ...`) and record a learning when the cause
  can recur (a wrong assumption, a missing check or test): category `bug`, rule = what prevents it next time,
  evidence = the run folder and the test.
