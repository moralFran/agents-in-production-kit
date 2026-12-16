---
name: pr-review
description: "Reviews the current branch or pull request on four axes (clean code and architecture, maintainability and simplicity, scalability, security), ranks findings P0 to P3, has a model from the other vendor verify every finding with evidence (Codex when you are Claude, Claude when you are Codex), fixes the confirmed ones in the code, and loops at most three verification rounds before handing remaining disagreements to the user. Use when asked to review a PR, a branch or local changes."
---

# Cross-vendor PR review

You are the **author**: you write the review and fix the code. A model from the other vendor is the **verifier**: it
tries to prove or disprove each finding in a throwaway copy of the repository. The helper script runs the verifier,
counts the rounds and tells you when to stop.

The script only reads the repository's git data: snapshots of your working tree live in a private repository inside
the run folder, so it works where git is read-only for agents. The setup and test commands from the profile run with
the verifier's limits (see `isolate_commands` in the profile skill).

- **Files of this skill:** `guidelines.md`, `verifier.md` and `scripts/pr_review.py`, in the folder of this
  `SKILL.md`. In Claude Code that folder is `${CLAUDE_PLUGIN_ROOT}/skills/pr-review`.
- Below, `pr_review.py` means `python3 <that folder>/scripts/pr_review.py`, run from inside the repository.
- `--host` is the tool you are running in: `claude` in Claude Code, `codex` in Codex.
- **Writing:** every text you write in this flow (findings, responses, the final report) goes through the `unslop`
  skill (`../unslop/SKILL.md`, with `patterns.md`) before you save or send it: clear, direct, short, every fact kept.
  Write in the project's language (`language` in the profile).

## 0. Project rules
Read `.agent-kit/project.md` at the repository root. It says how this project builds and tests, what you may change,
and whether you may commit. It overrides your defaults and `guidelines.md`.

If it does not exist, stop and run the `project-profile` skill with the user first, then come back.

**First review in this repository, or after a `verify` that failed to run:** check the set-up.
```
pr_review.py doctor --host <claude|codex> --live --run-tests
```
It checks git, the profile, the base branch, that the other vendor's CLI is installed and logged in (`--live` makes
one tiny real call, which also catches a revoked login), the sandbox, the test command and the project memory.
`--run-tests` runs the test command the way a review does: on a throwaway copy of the current files, never in your
checkout. Fix every `FAIL` with the user before starting; `start` refuses to run when the verifier is logged out.

**Never push.** Commit only if the profile says `allow_commit: true`, following its rules. Otherwise leave every fix
uncommitted.

## 1. Start a run
```
pr_review.py start --host <claude|codex> [--base <branch>]
```
It prints the run folder (`.agent-kit/runs/pr-review-<run>/`; the runs folder ignores itself) and the diff file. The
diff includes uncommitted and untracked changes. If the branch changes `.agent-kit/project.md`, the script warns and
uses the base branch's version.

## 2. Write the review
1. Read `guidelines.md`, then the diff and the code around every change: callers, tests, the data touched.
2. State the invariant at risk. Derive an adversarial case and a passing control from the contract.
   Vary one condition the existing tests miss. Run both before changing code and record which cases
   actually ran. Run the project's test and lint commands from the profile when they exist.
3. Write `<run>/findings.json` in the format of `guidelines.md`, with every finding `"status": "open"`. Each finding
   needs evidence another engineer can check. For each reproducible P0 or P1, include a runnable regression
   test, its control, the command and observed results in `evidence`. In a read-only review, deliver the
   test separately. Unslop every text field before you run `verify`.

## 3. Verify
```
pr_review.py verify
```
**Cost:** every `verify` round runs the other vendor's model through its CLI, on that vendor's plan quota or API credits (for Claude the script removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN`, so it uses the plan login,
unless your user settings send Claude elsewhere: an `apiKeyHelper`, Bedrock or Vertex then bill that account). A loop is up to three rounds; `doctor --live` makes one tiny call. Tell the user before the first round in a session when quota is a concern.
The verifier gets the review, the diffs, the project rules and the guidelines, and runs tests in its own copy. A
round usually takes a few minutes; let the command run to the end. The script then prints the round's result and
writes `<run>/round-N.verify.md` and `<run>/PR-REVIEW.md`.

In Codex, `verify` starts the `claude` CLI, which needs network access and its own config folder: run it with
escalated permissions (outside the sandbox) and ask the user to approve. In Claude Code, it starts `codex exec`, which
needs the same.

The exit code says what comes next:

| Exit | Meaning | Next |
|---|---|---|
| 0 | agreed: every finding settled and every fix verified | step 5 |
| 10 | work left | step 4, then verify again |
| 20 | human gate: after round 3, or earlier when only the user's decisions are left (a deferred P0 to P2) | step 6 |
| 3 | no project profile | step 0 |

## 4. Work on the verification (at most twice)
Read `round-N.verify.md` and handle every open item:
- **refuted / partial / unverifiable:** either withdraw the finding (`"status": "withdrawn"`, with the reason in
  `response`), correct it to match what the verifier showed, or keep it and add stronger evidence in `evidence` and
  `response`.
- **Never delete a finding** from `findings.json` once it has been verified: the script flags any id that disappears.
  Its outcome goes in `status`. Withdrawing a finding the verifier confirmed is a discrepancy, and only the user can
  defer a confirmed finding whose priority is in `fix_priorities`.
  A withdrawn or deferred finding in `fix_priorities` that the verifier only partly confirms comes back as a
  discrepancy: correct it to what the verifier showed, or fix it. A verifier answer that says the priority is right and also
  proposes another one counts as a disagreement.
- **priority change proposed:** accept it, or keep yours and explain in `response`.
- **missed P0/P1:** add it as a new finding (next free id) if it holds; if not, add it as `withdrawn` with your reason,
  so the verifier sees your answer.
- **confirmed finding with a priority listed in the profile's `fix_priorities`** (default P0 to P2): fix the code.
  Inspect `round-N.verifier-files.patch` for independent tests. Keep the reproducer and control. Make
  the smallest change that resolves the cause and rerun the same cases. Compare each result with its
  baseline. A new failure blocks the fix. For a recurring failure, replay the test on a known bad
  snapshot or inject the fault in a disposable copy. Check that the intended assertion fails.
  Run relevant tests and lint, then set `"status": "fixed"`,
  list the files in `fix_files` and record the change, attempts and before/after evidence in `response`.
- **fix incomplete or regressed, or a new regression:** fix it the same way.
- Leave P3 suggestions unfixed unless the profile says otherwise.

Count distinct corrections per invariant, even across finding IDs and local retries. After two failed
corrections to the same invariant, stop patching. Present the counterexamples, the shared assumption
and a design alternative with its trade-offs. Get a design decision before another patch. Infrastructure
retries do not count. Keep the three-round limit and honor exit 20 immediately.

Respect the profile: no edits to off-limits areas, and no commits unless allowed. Unslop the fields you changed.
Then run `pr_review.py verify` again.

## 5. Done
Tell the user:
- the summary from `PR-REVIEW.md`: findings by priority and what happened to each;
- what you changed (files) and that the changes are uncommitted, unless the profile let you commit;
- the test and lint results;
- the path of `PR-REVIEW.md`.

Unslop what you tell the user. Do not post anything to the pull request unless the user asks.

**Learnings:** if the repository has `.agent-kit/memory/`, record each confirmed P0 or P1 finding, and each item the
user decided at the human gate, as a learning with the `project-memory` skill (`../project-memory/SKILL.md`), unless
an active rule in `learnings.md` already covers it. Cite the run folder and finding id in `evidence`.

**Old runs:** every run keeps its snapshots, diffs and logs in `.agent-kit/runs/`, and nothing deletes them.
`pr_review.py runs` lists each folder with its age and size (pr-review, bug-fix and Change Explorer runs).
`pr_review.py runs --delete` removes finished runs unchanged for 30 days (`--older-than DAYS`; `--reports` adds
rendered Change Explorer reports). It never removes an open run, a human-gate run, an analysis without a
`report.html` newer than it, a folder without a state, or anything that is or sits behind a link (a runs folder
linked from another checkout is listed only; a run whose `state.json` is a link is unknown). A folder counts as
a run only with the kit's own name and pieces (`pr-review-*` or `bugfix-*` with their state and private repository,
`explorer-*` with its facts); notes that happen to hold a `state.json` are unknown and kept. Before deleting a run
the command checks that all of it can go (every folder readable and writable, no immutable file on macOS/BSD); a
run that fails the check is left whole. A removal that still stops halfway (a Linux `chattr +i` file, a disk error)
is reported as `FAILED`, with what is left kept under the run's name. In both cases, and when the runs folder
cannot be read or written, the command exits 1. It never touches `.agent-kit/memory/`. Show the user the preview and delete only when they ask.

**The record that stays:** `start` and every `verify` also write one line to `.agent-kit/ledger/runs.jsonl` (tools,
verifier model, kit version, rounds, verdicts, status) and the hashes of the lines the change added and removed. The
ledger ignores itself in git and outlives the run folder. `python3 <plugin>/lib/scorecard.py`, run in the
repository, reads it. When the ledger cannot be written the review goes on and says so.

## 6. Human gate
After the third verification, if disagreements remain, stop changing code. Show the user every item in
`HUMAN-GATE.md`, each with your position and the verifier's evidence, and ask them to decide: accept the finding and
its fix, reject it, or defer it. In Claude Code, use the question tool, with one question per item when there are
four or fewer. Apply only what they decide.
