---
name: project-memory
description: "Keeps this repository's shared agent memory in .agent-kit/memory/: sync.md (who is doing what now, do-not-touch warnings), learnings.md (mistakes and gaps found here, each with the rule that prevents them) and handoff.md (work passed to the next agent or model, across vendors). Entries carry an id, date, model and tool. Use on request to analyze local model usage, prompt cache, context growth or compactions. Use at the start of work (read), when claiming or finishing multi-file work, when something went wrong or was missed, when stopping before a task is done, or when passing work to another agent."
---

# Project memory

Three live files in this repository hold current work for both vendors.

| File | Holds | Ids |
|---|---|---|
| `sync.md` | who is doing what right now; warnings about what must not be touched | `S-0001`, `W-0001` |
| `learnings.md` | mistakes and gaps found in this project, each with a one-line rule; the rules are listed at the top | `L-0001` |
| `handoff.md` | work passed from one agent or model to the next | `H-0001` |

Every entry starts with `### <id> · <date time zone> · <model> · <tool> · <title>`. The live files keep seven days of history.
Unresolved work and warnings stay visible until closed.

- **Script:** `scripts/memory.py` in this skill's folder (in Claude Code: `${CLAUDE_PLUGIN_ROOT}/skills/project-memory`).
  Below, `memory.py` means `python3 <that folder>/scripts/memory.py`, run inside the repository. Always write through
  the script: it numbers the ids, stamps the time, keeps the sections in order and refuses entries that are too long.
- **Identity:** `--model` is your exact model id (for example `claude-opus-5-5` or `gpt-6.2-astra`); `--tool` is
  `claude-code`, `codex` or the tool's name.
- **Writing:** draft each field, then apply the `unslop` skill (`../unslop/SKILL.md`) before saving. Use the project's
  language (`language` in `.agent-kit/project.md`); keep ids, paths, commands and quotes exact.

## At the start of work
Use the startup summary. If it is missing, run `memory.py list`. When entries are omitted, use `list --all` to
check the remaining warnings, work and rules. Use `memory.py show ID` for the full text of a current entry.
- Check warning details and any overlapping claims before editing. Ask the user if another agent owns the same files.
- Follow current rules. Turn lasting constraints into tests or project instructions before the lesson ages out.
- Read a relevant handoff addressed to you or `any`. Take it before working on it (`memory.py take H-0003 ...`).
- Read history only to answer a specific question about past work. Never load the archive into routine context.

## Analyze local model usage on request
Run `memory.py analyze` in the target project only when the user asks for usage diagnostics. It needs no memory setup.
For a single active session use `--current`. For a comparison use `--days 14`, `--provider codex` or
`--provider claude`, and optionally `--model ID`. Add `--json` for aggregate data. The default is both tools
over the last seven days in this project. The current session is identified from host IDs. When the report
says “Latest observed”, describe it that way.

Summarize the strongest signals in the user's language. Give the model, period, sample size, any gaps and a
change to test. Compare cache reads, input p95, large tool results and compactions over similar tasks. Treat
the thresholds as prompts for investigation. File sizes are disk bytes. The report cannot measure which files
entered the context, billing, answer quality or the cause of a cache miss.

Keep analysis opt-in. Never paste raw logs into chat, append results to memory or run this command at startup.

## Claim and finish work (`sync.md`)
Before multi-file or long-running work:
```
memory.py new sync --model <id> --tool <tool> <<'JSON'
{"title": "Bound the discount percent", "branch": "feature/discount",
 "what": "Validate apply_discount input and add tests.",
 "files": "shop/cart.py, tests/test_discount.py", "state": "editing; tests not run yet"}
JSON
```
When finished: `memory.py done S-0012 --note "merged in 4f2a1c; 12 tests pass"`.

Warnings that must stay visible until resolved: `memory.py new warning` with `title`, `text` and an optional `until`.
Close them with `memory.py done W-0002`.

## Record a learning (`learnings.md`)
Add one when something went wrong, was missed, or cost time, and the cause can recur: a bug you introduced, a wrong
assumption, a test that should have caught it, a project rule you broke, a reviewer's confirmed P0 or P1 finding, a
correction from the user.
```
memory.py new learning --model <id> --tool <tool> <<'JSON'
{"title": "Client-supplied discount was trusted", "category": "security",
 "what": "apply_discount accepted percent=150 and produced a negative total.",
 "cause": "Input from the app was used without a range check; no test covered invalid values.",
 "rule": "Validate every client-supplied amount or percentage on the server and test the out-of-range cases.",
 "evidence": "PR review run feature-discount-20261210, finding F1; fix in shop/cart.py; tests/test_discount.py"}
JSON
```
- `category`: bug, gap, process, tooling, test, architecture, security, performance, domain or other.
- The `rule` is what the next agent must do differently, in one imperative line. It goes into the rules list.
- Before adding, check the rules list: if an existing learning covers it, add evidence to your work instead, or
  supersede the old one with a sharper rule (`memory.py supersede L-0003 --by L-0009`).

## Hand work over (`handoff.md`)
Write a handoff when you stop before the task is done, or when another agent or model should do the next part. The
reader was not in your conversation: everything needed to continue goes in it.
```
memory.py new handoff --model <id> --tool <tool> <<'JSON'
{"title": "Finish discount validation on the API", "to": "codex",
 "goal": "Reject out-of-range discounts on every path that sets an order total.",
 "state": "shop/cart.py validates and has tests (12 pass). api/orders.py still calls the old helper.",
 "next": ["Switch api/orders.py:88 to apply_discount", "Add an API test for percent=150", "Run the full suite"],
 "files": ["shop/cart.py", "api/orders.py", "tests/test_discount.py"],
 "commands": ["python3 -m unittest -q"],
 "decisions": ["Out-of-range raises ValueError; the API maps it to HTTP 400 (agreed with the user)"],
 "risks": ["api/orders.py has no tests today"],
 "verify": "python3 -m unittest -q passes and POST /orders with percent=150 returns 400."}
JSON
```
- `to`: `any`, `claude`, `codex` or a model id.
- `decisions`: constraints the next agent must keep exactly, word for word if they came from the user.
- Whoever continues runs `memory.py take H-0007 ...` and, when finished, `memory.py done H-0007 --note "..."`.
- Only an open handoff can be taken. If the session that took one ended without finishing it, put it back with
  `memory.py release H-0007 --note "why"`; then it can be taken again.

## Set up in a repository
1. `memory.py init`. By default the memory stays local: `.agent-kit/memory/.gitignore` (with `*`) keeps the folder out
   of git, and nothing is written to `.git/`. Ask the user whether the team should share it; if yes, run
   `memory.py init --shared` instead and let the user commit it.
2. Ask the user before adding this pointer to the repository's `AGENTS.md` (and `CLAUDE.md` if it does not import
   `AGENTS.md`):
   > **Agent memory.** Use the project-memory startup summary or `memory.py list`. Inspect relevant records with
   > `memory.py show ID`. Check any omitted warnings or claims. Write through the script. Read history on demand.
3. **An existing sync file** (for example a `sync.md` at the root): run `memory.py import-sync sync.md`. It keeps a
   copy in `archive/` as history and leaves the original untouched. Then, with the user, add as new entries only what
   is still live: open warnings (`new warning`) and work in progress (`new sync`). Ask the user before pointing the
   repository's instructions at the new path and before deleting the old file.

## Automatic reminders (hooks)
With the kit's `core` plugin enabled, three memory events run in every repository that has `.agent-kit/memory/`, in Claude Code
and in Codex (in Codex, approve them in `/hooks`, and again after every update of the plugin):
- **Session start:** the agent receives the warnings, the work in progress, the open handoffs addressed to its vendor
  or to `any`, and the recent rules. Each group shows up to 12 items within a 3,200-character budget.
- **Subagent start:** the same bounded summary, without writing or opening any backups.
- **Stop:** if this session claimed work (`new sync`) or took a handoff and left it open, the agent is asked once to
  close it or write a handoff. Turn it off with `memory_stop_check: false` in `.agent-kit/project.md`.
  Claims are matched by session id, which the script reads from the agent's environment (`CLAUDE_CODE_SESSION_ID`
  in Claude Code, `CODEX_SESSION_ID` in Codex; `--session` overrides it), so two sessions in the same repository never
  get each other's reminders, and a claim made by a subagent belongs to the session that started it. A claim made
  without a session id reminds no one.
- **Concurrency:** entry updates and rotation hold a lock for this checkout. Each file is replaced atomically.
  Separate clones must coordinate edits when sharing memory in git.
- **When a hook fails:** it never blocks the session or the stop, and it says so: the user gets a message and the
  agent a note that it is working without the project memory. `memory.py check` shows what is broken.

When the rules pile up, the `promote-learnings` skill turns them into tests, lint rules or hooks
(`memory.py promote L-0004 --to "<where>"`).

## Seven days of history
On session start, `list`, or `new`, the script moves entries at least seven days old to
`.agent-kit/memory/archive/YYYY-Www.md` by ISO week. Inactive repositories rotate on next use.
- For sync, warnings and handoffs, the clock starts at completion. Open, taken or in-progress work and unresolved
  warnings never expire. Close stale claims explicitly.
- For learnings, the clock starts at creation, promotion or supersession. Older supersessions without a timestamp
  use the original date. Even an active rule leaves the prompt after a week. Keep permanent rules in project
  instructions or enforce them with the promote-learnings skill.
- `memory.py archive --dry-run` counts eligible records. `archive` rotates now. `--days N` affects that run only.
- `memory.py history "discount"` lists up to ten matching headings. `memory.py history L-0004` reads one older
  record, including records in yearly backups. Legacy free-form imports remain available in their original format.
- Rotation checks the Git index, live files and all destination weeks before writing. Resolve any merge conflicts
  in shared memory and stage the resolved files before retrying. Keep backups with the shared live files.
- Rotation captures HEAD before reading memory and checks it and the destination content again before each
  replacement. If a check fails, rotation stops and reports the conflict. Avoid switching branches or editing
  memory during rotation. Git and editors do not share the memory lock, so a change can still occur between
  the final check and the filesystem operation.
- The local journal `.state/rotation.json` records the starting Git commit, IDs, weeks and hashes. The script
  writes backups before removing live entries. An interruption blocks status changes to those IDs until
  recovery finishes. Keep the journal and run `memory.py archive` to resume, then `memory.py check`.
- A branch switch can reopen an entry or hide it altogether. If a pending ID is missing at a different commit,
  return to the commit in the warning or restore the matching entry before retrying. Older journals have no
  commit, so recovery needs every pending entry present in its original form. Reconcile changed entries first.
- If a backup fails validation, the startup hook warns and `list --all` still shows readable live warnings and
  claims. The listing reports the rotation problem on stderr and filters expired lessons from the summary.
- A local cache in `.state/archive-ids.json` stores each backup's file signature, maximum IDs and a checksum.
  `memory.py check` warns about missing or invalid checksums. When allocating an ID, `new` rereads only backups
  whose cache entries are missing, outdated or damaged. The cache contains no entry text.
