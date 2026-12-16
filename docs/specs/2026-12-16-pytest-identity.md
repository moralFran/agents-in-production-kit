---
title: "Which pytest ran, and which file holds the failed test: the kit starts pytest itself"
version: 1
status: rejected
created: "2026-12-16 · claude-fable-5-2 · Claude Code"
approved: ""
source: "re-review of the D1 fixes (R1 to R5); amends R-5, R-6 and R-8 of 2026-12-15-test-runner-architecture.md"
---

# The kit starts pytest itself

**Status: rejected by the user on 16/12. O2 would turn a productivity kit into test infrastructure; its review found
six more problems before any kit code existed. R1, R2 and R4 were fixed locally (O1) with a closed scope; see the log
of `2026-12-15-test-runner-architecture.md`. Kept as the record of the analysis.**

## Problem
Two invariants failed twice, so the stop rule applies.
- **Runner identity:** what the kit certifies is what ran, and it is one pytest run. Failed as D5, then R2.
- **Test identity:** the test that failed cannot change before green. Failed as D1, then R1.

Both fixes guessed an identity from the outside: the program from its name and its text, the file from a path in the
XML that is relative to a root the XML does not give.

Found while preparing this note: the boundary "outside the copy is trusted" is itself wrong. With an *absolute* `PATH`
entry into the user's checkout, a project script named `pytest` is still certified and a partial fix is accepted. So
resolving and starting the same absolute path (the local fix for R2) is not enough.

## Options
| | O1: local fixes | O2: the kit starts pytest (recommended) | O3: only `python -m pytest` |
|---|---|---|---|
| Runner | start the resolved path; also distrust the checkout | a kit launcher calls pytest once, in a real interpreter | refuse a bare `pytest` |
| Test file | protect every file whose path ends like the reported one | pytest's own root and node id | as O1 |
| Evidence | JUnit | the launcher's record | JUnit |
| R1, R2, R4, R5 | one patch each | no XML, no added option, no script to judge | R1, R4, R5 patched |
| Cost | smallest; third patch on the same mechanism | new launcher; some installs are refused | breaks the frozen battery |

## O2
For a step with evidence `pytest`:
1. **Interpreter.** Resolve the program once, in the step's folder and environment. `python -m pytest`, `python` and
   `venv` name the interpreter; a `pytest` command names it in its first line. It must be a native executable: one that
   is itself a script is refused, with the advice to declare `python -m pytest`.
2. **Provenance, not text.** The launcher imports pytest and compares the real paths of the module and of the resolved
   `pytest` command with the files its installation recorded. Any other file with that name is not certified, wherever
   it is. A project module that would shadow `pytest` is refused.
3. **One run.** `pytest.main(args, plugins=[recorder])` with the step's arguments untouched. The record is created
   exclusively, so a second start cannot replace the first. No variable and no option is added, so a pytest started by
   a test sees nothing of the kit.
4. **Record.** Root folder, node ids, outcome per phase, collection errors, exit status, and a final mark. Without the
   mark, or with an id that ran more than once, the result is inconclusive.
5. **Test file.** Root plus the node id's file, inside the copy. No search and no candidates; none means inconclusive.

`cd` keeps its argument as written and checks each component in order (R3). The project's own `--junitxml` is passed
through and never read.

## Spike (throwaway, outside the kit)
One pytest install (uv) on macOS: nested root gave the right root and id (R1); `--junitxml=mine.xml -- file` ran
unchanged (R4); a project script named `pytest` with a valid interpreter line was refused (D5, R2); a second start
failed. Not tried: xdist, coverage, pip, conda, pyenv and distribution packages, Linux.

## What O2 does not do
- A `conftest.py` or plugin of the project runs in the same process and can falsify its results.
- An assertion kept in a helper module is not protected; only the test's file and the `conftest.py` files above it are.
  The verifier sees the whole diff.

## Questions for the reviewer
1. Does starting pytest in-process change a result compared with the real command? Candidates: `sys.path[0]`,
   `sys.argv`, `-W error`, `-n`, `--cov-fail-under`, reruns, `os._exit`, nested pytest, old interpreters.
2. Which common installs lack the file record or use a script as interpreter (pyenv)? Is a refusal right there?
3. D8, R5 and the lost-report case of D3 test the XML reader, which O2 removes. Retire them, or restate them for the
   launcher's record (truncated, contradictory, missing mark)?
4. Should the 17 cases of the last round and these 12, with the absolute `PATH` case, join a new frozen battery? The
   current one did not contain them, so the gate reported 0 regressions when there were 2.

## Acceptance criteria
- AC-1: given the frozen battery, the 17 cases, the 12 cases and the absolute `PATH` case, each passes, or has an
  outcome the reviewer froze beforehand.
- AC-2: given the compatibility cases of question 1, when run by the launcher and by the real command, then ids,
  outcomes, exit status and files written are the same.
- AC-3: given an interpreter, command or module whose origin cannot be established, then nothing runs and the step and
  reason are named.
- AC-4: given a record that is missing, unfinished, or has an id run twice, then the result is inconclusive.
