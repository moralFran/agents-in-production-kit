---
name: promote-learnings
description: "Turns recurring learnings from .agent-kit/memory/learnings.md into guardrails that enforce themselves (a test, a lint rule, a hook, a check script, or one line in the repository's agent instructions), then marks them promoted so the active rules list stays short. Use when the learned rules pile up (the session-start memory note suggests it past 15), when the same mistake shows up twice, or when the user asks to clean up or enforce learnings."
---

# Promote learnings

A rule in `learnings.md` only works if the next agent reads it and obeys. A test, a lint rule or a hook works every
time. This skill moves rules from the first kind to the second, with the user's approval.

- **Script:** the `project-memory` skill's `memory.py` (`../project-memory/scripts/memory.py`; in Claude Code
  `${CLAUDE_PLUGIN_ROOT}/skills/project-memory/scripts/memory.py`).
- **Rules:** follow `.agent-kit/project.md`. Never push; commit only if the profile allows it.
- **Writing:** proposals and what you tell the user go through the `unslop` skill (`../unslop/SKILL.md`).

## 1. Read and group
Run `memory.py list --all` and inspect active lessons with `memory.py show ID`. Group entries that share a cause; a group with
two or more entries is a strong candidate.

## 2. Pick the strongest guardrail for each group
Prefer the first option that can actually catch the mistake:

| Guardrail | When it fits | Example |
|---|---|---|
| **Test** | the mistake produces wrong behaviour a test can observe | a test that sends percent=150 and expects a 400 |
| **Lint or static check** | a code pattern is always wrong here | a lint rule banning `print` in production code |
| **Check script in CI or a hook** | a process step gets skipped | a pre-commit check that the version stamp changed when `firestore.rules` changed |
| **One line in AGENTS.md / CLAUDE.md** | it is a judgment rule no tool can check | "Firestore Rules deploys need the project maintainer's approval for that exact deployment" |
| **Keep as a learning** | too new or too narrow to enforce yet | |

Merge duplicates first: `memory.py supersede L-0003 --by L-0009`, keeping the sharper rule.

## 3. Propose, then wait
Show the user a table: learning ids, the rule, the guardrail you propose, the files it touches, and what it would have
caught. Apply only what the user approves.

## 4. Apply and prove it works
- Write the guardrail. A new test or check must **fail on the mistake** (reintroduce it in a scratch change, or point
  to the commit where it happened) and pass on the current code.
- For code guardrails (tests, lint, scripts, hooks), run the `pr-review` skill on the change when the user wants a
  second review.
- Run the project's tests and lint.

## 5. Mark the learnings
For each learning now enforced:
```
memory.py promote L-0004 --to "test/checkout/discount_test.dart: rejects out-of-range percent"
```
`--to` names where the rule now lives (160 characters at most). Promoted learnings leave the active rules list but stay
in the file for seven days. Use `memory.py history ID` later.

## 6. Report
Tell the user which learnings were promoted and where, which stayed active and why, and the test results. Changes stay
uncommitted unless the profile allows commits.
