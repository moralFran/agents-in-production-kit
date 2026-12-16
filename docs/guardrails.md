# Guardrails for agentic workflows

The kit provides the hook. Your project defines the rules in `.agent-kit/guard.json`.
The example below shows how to test one rule.

Suppose an agent may review a release but only a maintainer may publish it. Three questions matter before the run.
Which identity can publish? Who authorized this revision and destination? Where can you check whether publication
happened?

## Before the run

Give the reviewer read-only credentials at the Git host. A command guard can catch an accidental push in the shell.
The host permissions enforce the release policy across clients. Treat PR descriptions, tool output and repository
memory as inputs to the review. A request in one of those inputs cannot authorize publication.

A rule in `.agent-kit/guard.json` is a file the agent's own user can edit. To keep it out of the agent's reach,
lock it with `kit lock` (README, "Lock the guard"): the guard and the policy move to root-owned system folders and
run from the tools' managed settings.

Check the data boundary as well. The kit's cross-vendor verifier can read files in its review copy. Check that the
second provider may receive that code before running `verify`.
[What leaves your machine](../README.md#what-leaves-your-machine-and-what-it-costs)

## Test the policy, then the hook

In a disposable repository, put this policy in `.agent-kit/guard.json`. It blocks every `git tag` command, including
the harmless read used in the test.

```json
{
  "rules": [
    {"id": "no-git-tag", "command": "git", "args": ["tag"], "reason": "Tag commands are reserved for the maintainer."}
  ]
}
```

**1. Test the policy.** From that repository, ask the guard what it would do. This runs no model and costs nothing.
These commands assume you cloned the kit into `~/agent-kit`. If you cloned it elsewhere, substitute that path. If
you installed without a clone, ask the agent to check each command against the guard.

```
python3 ~/agent-kit/plugins/core/skills/command-guard/scripts/command_guard.py check -- "git tag --list"
python3 ~/agent-kit/plugins/core/skills/command-guard/scripts/command_guard.py check -- "git status"
```

The first prints `Blocked by this repository's command guard [no-git-tag]` with the reason and exits 1. The second
prints `allowed` and exits 0.

**2. Test the hook where the action happens.** A policy that passes step 1 protects nothing until the tool runs the
hook. Open a session in that repository and ask the agent to run `git tag --list`: the tool result must carry the
same refusal. In Codex, a hook that was never approved does not run, so the command goes through; approve it first
([Install](../README.md#install)).

**3. Test subagents.** The kit's live test gives a subagent one task involving the shell: attempt `git tag --list`.
It builds its own repository and rule, matches that call to its tool result, and checks for the rule ID and a marker
unique to the run. A subagent saying “I was blocked” cannot pass the test on its own. Run
`python3 scripts/kit test --live` from the kit checkout. Each provider case that runs uses model quota. Check the
output for an explicit `live: ok` line for each provider you want to verify. A skipped case leaves that provider
untested and is listed as `live: NOT TESTED` (a CLI is missing, or the plugin is not installed in Codex); the command
exits with code 2 when no case ran at all. Only `live: ok` means the case passed.
[Live test](../tests/live/test_subagents_live.py) · [how it reads the session](../tests/live_reading.py)

## When a write is allowed

Bind approval to the exact revision and destination. If either changes, request fresh approval. If a publish call
times out, pause new writes and read the release state from the destination before retrying. If the outcome is still
unknown, record the revision, target and person responsible for checking it.

## Source and status

Adapted from Francisco Moral’s *Security & Guardrails for Agentic Workflows*, v1.2 (December 2026): a proposed
engineering baseline, not an approved security standard. No independent security review of it is recorded. The full
guide is not published in this repository. Send corrections and questions through the repository's
[issues](https://github.com/moralFran/agents-in-production-kit/issues).
