---
name: skill-router
description: "Makes agents use the available skills by default, in Claude Code and Codex: at session start the core plugin's hook gives the rule and this kit's skill catalog, and on every prompt it points at the skills that fit the request; the agent skips a skill only when the user says so. Use when the user asks why a skill was or was not used, wants to tune which prompts point to which skill, or wants routing off in a repository."
---

# Skill router

The `core` plugin ships two hooks that run this skill's script, `scripts/router.py`:

- **Session start:** the agent gets the rule (when a request is the kind of work a skill covers, use that skill even if
  the user did not name it; skip it only when the user says so) and a compact list of this kit’s skill names. The rule also
  covers skills from other plugins.
- **Every prompt:** the script matches the prompt against `routes.json` and adds one line: the skills that fit, or a
  short reminder when none matches. It adds nothing when the user opted out.

## Opting out
- **One request:** "sem skill", "no skills", "não precisa de skill", "just do it", or one skill by name: "sem
  pr-review", "no bug-fix".
- **One repository:** `skill_routing: false` in `.agent-kit/project.md`.
- **Everywhere:** disable the `core` plugin's hooks (Claude Code: `/hooks`; Codex: `/hooks`).

## Tune the routes
`routes.json` in this skill's folder: for each skill, `match` (case-insensitive regular expressions, Portuguese and
English), `names` (words for opting out of that skill) and `use` (the short reason shown to the agent). `opt_out`
holds the phrases that switch routing off for one request. Check a prompt without running an agent:
```
python3 <skill folder>/scripts/router.py check "corrige esse bug no checkout"
python3 <skill folder>/scripts/router.py catalog
```
A match is a hint: the agent still decides whether the request is that kind of work. Keep patterns specific: match a
combination (review + PR/branch/diff, fix + bug/error, new + screen/feature/endpoint), never a broad word alone
("review", "error", "feature", "spec"). A pattern that fires on most prompts teaches the agent to ignore the line.

Measure before and after a change, on real prompts (a JSON list of strings; keep it out of git):
```
python3 <skill folder>/scripts/router.py measure prompts.json
```
On 744 real prompts (10/12/2026) the combinations name a skill for 12 of them (2%), down from 58 with single words,
whose hits were mostly unrelated. Synthetic examples of these cases include "vou revisar o resumo amanhã" and
"a legenda apresentou uma regressão". Add a synthetic case for each false positive to `NOT_A_SKILL` in
`tests/test_router.py`, preserving the words and intent that triggered the route, then run `kit test`.

## Limits
The hooks steer the agent; they cannot force a skill call. If the agent skips a fitting skill, the session-start rule
asks it to say why. A hook that fails never blocks the prompt; it tells the user and the agent that the skill rule
was not added. In Codex, approve the plugin's hooks in `/hooks`, and again after every update of the plugin: until
then Codex does not run the router's hooks. After an update it also blocks every shell command, because the command
guard's hook is waiting too; on a first install nothing is blocked and nothing protects yet (see the command-guard
skill).
