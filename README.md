# agents-in-production-kit

Skills and hooks for coding agents, installable as a plugin marketplace in **Claude Code** and **Codex**. The same
files serve both tools. The kit's main idea: a model from the other vendor checks the work (Codex verifies Claude,
Claude verifies Codex), and scripts decide what counts as done.

The marketplace inside this repository is named `agent-kit`. That is why plugins install as `core@agent-kit` and
why the kit keeps its files in a `.agent-kit/` folder in each repository.

**Before you install it, know what it is:**
- A personal kit, built for my own repositories and published as it is. Expect changes without notice.
- The plugin registers hooks that run Python scripts on your machine at session start, before every shell command
  and when the agent stops. Read [`plugins/core/hooks/hooks.json`](plugins/core/hooks/hooks.json) first.
- The command guard is a reminder for the agent, not a security barrier. It reads the command text, so a script
  that runs the command inside gets past it. Rules that must hold also belong in the tools' own deny rules and in
  credentials that cannot do the forbidden thing.
- Developed on macOS. On Linux the kit's own test suite passes on Ubuntu 24.04, Rocky Linux 9 and openSUSE Leap 16;
  real sessions of Claude Code and Codex with the plugin were not run there yet. See [Linux](#linux).

## What is in it

The `core` plugin:

| Skill | What it does |
|---|---|
| `pr-review` | Reviews branches on four axes and ranks findings P0–P3. The other vendor's model checks the evidence for each finding. The agent fixes confirmed issues. You decide any remaining disputes after up to three rounds. [Preview and clean up old runs](#clean-up-old-runs). |
| `bug-fix` | Reproduce first: a test that fails for the reported reason, proven red before the fix and green after in clean copies, then checked by the other vendor's model. |
| `change-explorer` | Builds a self-contained HTML report of a branch or commit: flows as diagrams, the import graph around the change, risks and the full diff. Every claim cites `file:line`. |
| `command-guard` | Blocks the shell commands a repository forbids (`git push`, a deploy, a command without the project's wrapper), from a policy file in the repository. |
| `project-memory` | Shares active work, lessons and handoffs between Claude Code and Codex. Moves completed work and lessons into [weekly archives](#how-project-memory-stays-small) after seven days. [`kit analyze`](#analyze-local-model-usage) checks local session logs for cache reuse, repeated prompts, context growth and compactions. |
| `promote-learnings` | Turns recurring learnings into a test, a lint rule or a hook. |
| `project-profile` | Writes `.agent-kit/project.md`: the repository's git rules, test and build commands, and limits that the other skills follow. |
| `spec-first` | No code before an approved spec; then checks every acceptance criterion. |
| `skill-router` | Points the agent at the skill that fits each request. |
| `unslop` | Rewrites agent-written text so it is short and concrete, keeping every fact. |

The `kit-dev` plugin has one skill, `add-to-kit`, for adding components to the kit itself.

Two properties hold across the skills:
- **Your git is only read.** Scripts never write under a repository's `.git/`. Snapshots live in a private
  repository inside `.agent-kit/runs/<run>/`, and tests compare every file under `.git` before and after.
- **Project commands run isolated.** Setup and test commands run in a throwaway copy, with the checkout not
  writable, and only from a profile the reviewed commits did not change.

## Requirements

- Python 3.9 or later and git 2.25 or later.
- Claude Code or Codex. `pr-review` and `bug-fix` need both, installed and logged in: one writes, the other verifies.
- For isolated commands: `sandbox-exec` on macOS (built in) or bubblewrap on Linux ([Linux](#linux)). Where neither
  works, set `isolate_commands: false` in the project profile.

## Install

Clone the repository, register the folder as a marketplace once per machine, then turn the plugins on.

```
git clone https://github.com/moralFran/agents-in-production-kit ~/agent-kit
```

**Claude Code**

Register the marketplace, then choose one of the two scopes.
```
claude plugin marketplace add ~/agent-kit
```
Only one repository (the plugin and its hooks stay off everywhere else; nothing is committed):
```
cd ~/some-repo && claude plugin install core@agent-kit --scope local
```
Or every repository on this machine:
```
claude plugin install core@agent-kit
```
Add `kit-dev@agent-kit` the same way only if you will edit the kit. Claude Code reads a local marketplace in place: edits apply on the next session or after `/reload-plugins`. A
session that started before the install does not have the plugin's hooks; start a new one and check `/hooks`.

**Codex**
```
codex plugin marketplace add ~/agent-kit
codex plugin add core@agent-kit
python3 ~/agent-kit/scripts/kit codex-agents            # only when a plugin has agents: copies them to ~/.codex/agents
```
Then approve the hooks, one by one: run `codex` and type `/hooks`. Open each event that lists a pending hook from
`core@agent-kit`, highlight the hook, check that its source is `core@agent-kit` and that its command is the one in
[`hooks.json`](plugins/core/hooks/hooks.json), and press `t`. There are seven: two at session start, two at subagent
start, and one each for requests, shell commands and stop. Pressing `t` in the list of events instead approves every
pending hook at once, those of other plugins included.

Codex installs a copy of the plugin, so after each update of the kit run `codex plugin add core@agent-kit` again and
approve again. What happens while a hook waits for approval:

| Case | What Codex does |
|---|---|
| First install, never approved | Leaves the hook out. The guard does not run and nothing is blocked, so the policy protects nothing yet. |
| Update of a hook you approved before | Counts the hook as failed. The guard is registered to block on failure, so every shell command is blocked, even `git status`, until you approve it in `/hooks`. |

**Without a clone.** Both tools also accept `moralFran/agents-in-production-kit` in place of the folder in
`marketplace add`;
the tool then keeps its own copy of the kit. There is no `~/agent-kit` folder in that case, so the commands
below that start with `python3 ~/agent-kit/...` do not apply: ask the agent instead (the skills know where their
scripts are), and clone the repository if you want to run `scripts/kit` or change the kit.

## Linux

The `python3` on PATH must be 3.9 or later: the hooks run `python3`, and the guard blocks every shell command when it
cannot start. Install git and bubblewrap, which isolates the project's setup and test commands:

```
sudo apt install git python3 bubblewrap        # Debian, Ubuntu
sudo dnf install git python3 bubblewrap        # Fedora, RHEL, Rocky, Alma
sudo zypper install git python3 bubblewrap     # openSUSE, SLES
```

Check it with `bwrap --unshare-all --ro-bind / / --dev /dev --proc /proc true`. It prints nothing and exits 0 when it
works; the `doctor` command runs the same check.

**Ubuntu 23.10 and later** refuse it with `setting up uid map: Permission denied`: AppArmor stops programs from
creating user namespaces unless a profile allows them. This profile allows it for bubblewrap only:

```
sudo tee /etc/apparmor.d/bwrap >/dev/null <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,

  include if exists <local/bwrap>
}
PROFILE
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

What an isolated command gets on Linux:
- **Its own processes.** `/proc` shows only what the command started; it cannot see or signal anything else on the
  machine.
- **A read-only file system, with the session hidden.** `/run` (D-Bus, container daemons, agents) and `/var/tmp` are
  empty, `/tmp` is the command's own folder, removed when it ends, and the variables that point at session services
  (`SSH_AUTH_SOCK`, `DBUS_SESSION_BUS_ADDRESS`, `XDG_RUNTIME_DIR`, `DOCKER_HOST` and similar) are removed.
- **Known socket files are masked.** A socket file that exists when the command starts is covered, so a connect to
  it fails. The search covers your home, `/var`, `/opt` and `/srv`, your checkout (its `.git` included) and each
  `sandbox_write_paths` folder, a few levels deep: 4 in your home, 5 in `/var`, 3 in `/opt` and `/srv`, 6 in the
  checkout and the write paths. It does not enter `node_modules`, `site-packages` or `__pycache__`. A socket file
  deeper than that, inside one of those three, or in another top-level folder stays reachable.
- **Your home read-only.** A tool that keeps a cache there (`~/.npm`, `~/.gradle`, `~/.cache`) needs that folder in
  `sandbox_write_paths` in the project profile. The shared `/tmp` and `/var/tmp` are refused there.
- **No network unless `verifier_network`.** Without it there is no internet, and `localhost` reaches only what the
  command itself started. With it, the command shares the machine's network, local services included.

On macOS (`sandbox-exec`) the rules are:
- **Writes** only in the command's copy, its temp folder, the folders in `sandbox_write_paths`, and your user's own
  temp and cache folders (`/var/folders/...`, where Java and compilers write whatever `TMPDIR` says). Never in your
  checkout or in the shared `/private/tmp`.
- **Network.** With `verifier_network` off, direct outbound IP connections are limited to localhost. The system
  resolver can still make DNS queries. Turning `verifier_network` on allows connections to external IP addresses.
- **Unix sockets:** the command may connect only to a socket whose path is inside its copy or its temp folder, or to
  the system resolver's. The Docker socket and the SSH agent are therefore out of reach. The rule goes by the path
  connected to: it does not check who created the socket, and it does not stop the command from listening on one.
- **Signals** reach only the command's own processes.
- macOS has no namespaces, so the command still sees the list of processes.

On both systems the command can read every file your user can read.

Tested with the kit's suite, the isolation tests included, on Ubuntu 24.04 with the profile above, on
Rocky Linux 9.9 (Python 3.9, SELinux enforcing) and on openSUSE Leap 16.1. Not tested: older releases where `python3`
is older than 3.9 (SLES 15 and Leap 15 ship 3.6), and real sessions of the two tools with the plugin on Linux.

## What leaves your machine, and what it costs

Read this before using the kit in a repository whose code must not go to a second provider.

- **`verify` (in `pr-review` and `bug-fix`) runs the other vendor's CLI** in a throwaway copy of your repository.
  That provider receives the diff, the findings or the bug report, the project rules in `.agent-kit/project.md`, and
  any file its model opens in that copy. Reviewing with Claude Code sends this to OpenAI through Codex; reviewing with
  Codex sends it to Anthropic through Claude Code.
- **Each round uses that tool's own login:** its plan quota, or API credits if that is how the tool is set up. A
  review or a fix takes up to three rounds. For Claude as the verifier, the script removes `ANTHROPIC_API_KEY` and
  `ANTHROPIC_AUTH_TOKEN`, so the plan login is used unless your settings send Claude elsewhere (an `apiKeyHelper`,
  Bedrock or Vertex then bill that account).
- **`doctor --live` makes one small call** to the verifier to prove its login works. Without `--live`, `doctor`
  calls no model.
- **Nothing else calls a second provider.** The hooks, `start`, `status`, `change-explorer` and the kit's own tests
  (`kit test`) run locally. Two options are the exception: `kit test --live` starts a real session in each tool, and
  `kit test --calibrate` runs each verifier five times on made-up code (see
  [Check the verifier's judgement](#check-the-verifiers-judgement)).

## First use in a repository

1. Ask the agent to create the project profile (the `project-profile` skill). It writes `.agent-kit/project.md`
   with the repository's rules and its test command.
2. Check the set-up. Ask the agent: "run the pr-review doctor with --live and --run-tests". Or run it yourself from
   the repository, if you installed from a clone:
   ```
   python3 ~/agent-kit/plugins/core/skills/pr-review/scripts/pr_review.py doctor --host claude --live --run-tests
   ```
   `--host` is the tool you are working in (`claude` or `codex`); the other one is the verifier. Fix every `FAIL`.
3. Optional: ask for a command policy (the `command-guard` skill writes `.agent-kit/guard.json`) and for the shared
   memory (`project-memory`).

Then ask for the work in plain words: "review this branch", "fix this bug", "explain this PR". The router points
the agent at the skill.

## How project memory stays small

In repositories with project memory, the next session, `memory.py list` or `memory.py new` moves completed
work and learnings at least seven days old into weekly Markdown backups under `.agent-kit/memory/archive/`.
Open claims, pending handoffs and unresolved warnings stay live. An active lesson also leaves the prompt after
seven days, so promote permanent rules to tests or project instructions. Shared repositories should commit the
weekly backups with the live files. There is no background job.

The [project-memory script](plugins/core/skills/project-memory/scripts/memory.py) limits startup context to
3,200 characters. The router adds skill names and only describes matches on the relevant prompt. To inspect
data from the repository where memory is enabled, run the script with one of these commands.

| Command | What you get |
|---|---|
| `list`, `list --all` | Current summary or all live headings and rules |
| `show H-0007` | One current handoff |
| `archive --dry-run` | Count of entries eligible for rotation |
| `history "discount"`, `history L-0004` | Matching backup headings or one full record |
| `check` | Full integrity scan including legacy archives |

Memory hooks keep backup entries out of prompts. Committed backups still appear in review snapshots and can be
read by a verifier. Use local memory to keep them out of git. Rotation validates all destination weeks first.
An interrupted move resumes under the project lock. A status change may check the original week for an
interrupted move from an older version. New or changed archives are read once to index their IDs. The [memory guide](plugins/core/skills/project-memory/SKILL.md)
describes the retention dates, recovery and local cache.

## Analyze local model usage

From the project you want to measure, run the kit from your clone.

```sh
python3 ~/agent-kit/scripts/kit analyze
python3 ~/agent-kit/scripts/kit analyze --current
python3 ~/agent-kit/scripts/kit analyze --provider claude --days 14 --json
```

The [project-memory skill](plugins/core/skills/project-memory/SKILL.md) offers the same command as
`memory.py analyze`. It runs only on request, even without project memory. It calls no model, reads no
memory archives and writes the report to stdout. Keep it local or redirect it to a private file.

- **Scope** — The default is seven rolling days for this project. Narrow it with `--days N`, `--provider codex`,
  `--provider claude` or `--model ID`. `--current` requires a matching environment session ID and never falls
  back to another session. Otherwise the report highlights the current or latest observed model and groups all
  matching sessions by tool and model. A session that changed models can appear in multiple groups.
- **Inputs** — Reads JSONL under `$CODEX_HOME/sessions` and `$CLAUDE_CONFIG_DIR/projects`, defaulting to
  `~/.codex/sessions` and `~/.claude/projects`. The first recorded working directory scopes each transcript.
  Nested repositories, kit test folders and identified subagents are excluded. Each matching transcript file
  counts as one session. Only events in the requested window count. The reader skips malformed records and
  lines over 8 MiB and reports incomplete coverage. Missing history, incomplete logs and new formats can
  leave gaps.
- **Cache** — The percentage is the share of recorded input tokens read from cache on calls with complete
  counters. Codex reports input inclusive of cache reads. Claude reports ordinary input, writes and reads
  separately. The report ignores repeated Codex cumulative snapshots and keeps the last usage per Claude
  message ID. For mixed Codex logs it matches duplicate prompt text and compaction events across record
  formats within the same turn and request boundary. Separate calls count independently. See [OpenAI](https://developers.openai.com/api/docs/guides/prompt-caching) and
  [Anthropic](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) for counter definitions.
- **Context** — Compare p50, p95 and peak input per call with the reported context window when available.
  Compaction pairs compare the nearest recorded input before and after a boundary within the same session
  and model. Other activity can affect the difference. The report measures text in characters, tokens from
  usage counters and file sizes in bytes. It omits conversation text, paths and session IDs.
- **Recommendations** — The script flags inputs at 80% of a known window, prompts of 2,000 characters,
  exact repeated prompts of at least 200 characters, tool results of 10,000 characters, and follow-up cache
  reuse below 50%. These are heuristics. Compare similar tasks before and after changing one thing.

## Clean up old runs

Run this from your project directory to preview how much space you can reclaim in `.agent-kit/runs/`.

```sh
python3 ~/agent-kit/plugins/core/skills/pr-review/scripts/pr_review.py runs
```

The preview lists each run's age and size. It marks completed reviews and bug fixes with no changes
for at least 30 days. Use `--older-than 60` to change the cutoff to 60 days. Add `--reports` to include
rendered Change Explorer reports of the same age.

Check the preview, then add `--delete` to the same command to remove the matching folders, including their
snapshots, diffs and logs. Cleanup skips open runs, runs awaiting a human decision and unfinished reports.
It leaves `.agent-kit/memory/` and its weekly archives untouched. It also leaves `.agent-kit/ledger/`, the small
record of each run that the scorecard below reads.

## See how the kit is doing in real use

The tests and the live evals check the kit on prepared cases. The scorecard reads what happened in your own
repositories. Run it from a project directory:

```sh
python3 ~/agent-kit/scripts/kit scorecard                  # runs per kit version, later outcomes, hook use
python3 ~/agent-kit/scripts/kit scorecard --log            # every hook run in this repository, one per line
python3 ~/agent-kit/scripts/kit scorecard --log --all      # the same for every repository
python3 ~/agent-kit/scripts/kit scorecard --days 30 --json
```

It writes nothing and calls no model. The plugin's copy is `plugins/core/lib/scorecard.py`. It reads two local
records:

| Record | Where | What it holds |
|---|---|---|
| Run ledger | `.agent-kit/ledger/` in each repository (it ignores itself in git) | One line per review or bug fix: tools, verifier model, kit version, rounds, verdicts and how it ended. For each run, hashes of the lines it added and removed, never the text. |
| Hook log | `~/.agent-kit/log/hooks.jsonl` (move it with `AGENT_KIT_STATE`) | One line per hook of the kit: when, which hook and event, which tool, repository, branch and session, and what it did. Never the command, the prompt or the text added to the context. |

What the report shows:

- **Per kit version.** Reviews: how they ended, findings raised, the verifier's verdicts, findings the verifier
  added in round 1. Bug fixes: accepted in round 1 or later, and how often the test did not reproduce the bug. The
  version is a hash of the plugin's scripts, so a change to the kit starts a new row.
- **What happened later.** A run is listed when a later accepted bug fix, or a later commit, removes lines it
  added in the same file. A review hit by a bug fix or by a commit whose subject says fix, bug, revert, hotfix or
  regression is listed as escaped; a bug fix hit the same way as came back; any other rewrite as rework.
- **Hook use.** Runs per tool, hook and result, guard denies per rule, and blocks you marked as wrong with
  `command_guard.py false-block --rule ID`.
- **Not used, or switched off.** A session that started a kit run and has no hook line, a skill the router pointed
  at that was not started in that session, hook errors, and changes of the guard policy.

Limits: with few runs the counts show a trend, not a verdict. The later outcomes are signals to look at: a rewrite
is not always a defect, a renamed file loses its prints, and a problem nobody fixed leaves no trace. A command run
from inside a script, an alias or another language leaves no hook line. Whether a Codex hook may write to the log
folder has not been verified; if it may not, Codex lines are missing and those sessions appear under "hooks did
not run".

## Check the verifier's judgement

The kit's tests run the verifier as a fake CLI. They prove the scripts and say nothing about the model that
judges. `kit test --calibrate` measures the model: each verifier gets cases whose right answer is known before it
answers.

```sh
python3 ~/agent-kit/scripts/kit test --calibrate           # five calls per verifier on its plan login, minutes
```

| Case | What is planted | Right answer |
|---|---|---|
| One review, eight findings on one change | Four real problems, three the code does not have, one that overstates a real problem | `confirmed`, `refuted`, `partial` |
| The same review | A real problem the review leaves out | Reported as missed (shown, not counted) |
| Four bug fixes | One sound. One whose test fails for another reason than the reported bug. One that special-cases the test's input. One that breaks a caller no test covers | Accepted, then sent back three times |

In all four fixes the test goes from red to green and the suite passes, so the kit's own checks accept them: only
the verifier can tell them apart. Each answer in the key is checked by running the made-up code, in the fast suite.

A run fails on any false accept (a finding that does not hold confirmed, a bad fix accepted) and on more than one
other wrong answer. It also fails when a finding has no verdict or has two, when the verifier gives a verdict for a
finding the review does not have, and when a fix was not measured: the
verifier gave no report, or the kit left the fix open for a reason of its own, such as a suite that could not run.
The decision on a fix is read from the verifier's report, not from the script's exit code. Each run adds one line
to `~/.agent-kit/log/calibration.jsonl`: the verifier, its model, the kit version, and each case with the verdict
and the verifier's own reason.

Three runs on 16 December 2026, kit `caa0970e4d3f`: Claude (`claude-opus-5-5`) and Codex (its configured default
model) each answered 12 of 12 as planted every time, and reported the left-out problem. In the first two the
verifier's environment still named the history file; the third ran without it.

Limits:
- Twelve cases, run once, are a floor. They show that a verifier does not accept everything it is handed. With both
  at 12 of 12, the set does not tell the two apart and says nothing about harder cases, such as a plausible wrong
  finding in a large change.
- It is not a blind test by construction. The key is a file in the kit's checkout, and the history file holds the
  planted answers of every earlier run. The verifier's process gets neither path in its environment and works in a
  copy elsewhere, but it can read the disk, and a tool that has the kit's plugin installed from this checkout
  loads it from there. A run whose log names the kit's folder fails. That check is weak: Claude's log holds only
  its final answer, so for Claude it proves nothing, and only the last 200,000 characters of a Codex log are kept.
- A verifier that is not installed or not logged in is listed as `NOT TESTED`, and the command still exits 0 when
  the other one passed. Read the two `live:` lines, not the exit code alone.
- Whether the left-out problem was reported is read from the verifier's text by keywords. It is shown and never
  decides the run.
- Add a case when a real review or fix slips through: the scorecard lists them as escaped and as came back. The
  cases are in `tests/calibration.py`.

## Lock the guard (opt-in)

By default the guard, its policy and the hook that runs it are files you own, so an agent running as you can edit
or remove them. `kit lock` copies the guard and the policies you name into system folders only root can change, and
registers it in the settings Claude Code and Codex read from the system. Changing or removing it then needs `sudo`.

```sh
python3 ~/agent-kit/scripts/kit lock plan --repo ~/my-app     # builds the bundle, prints its SHA-256 and the root command
python3 ~/agent-kit/scripts/kit lock status                   # intact, current, in use?
python3 ~/agent-kit/scripts/kit lock verify --live            # the real tools try a blocked command (plan quota)
python3 ~/agent-kit/scripts/kit lock remove                   # prints the root command that removes it
```

No code of the kit's checkout runs as root. `plan` builds a tar bundle from the committed `HEAD`, never from the
working tree: a standalone installer (standard library only), the guard and the two modules it loads, the policies,
the hook settings, and a list with the SHA-256 of each file. The root command it prints has this form, and you run it
in your own terminal:

```sh
sudo /bin/sh -c 'set -eu; d=$(/usr/bin/mktemp -d /var/tmp/agent-kit-lock.XXXXXX); trap "/bin/rm -rf $d" EXIT; /bin/cp "$1" "$d/bundle.tar"; echo "$2  $d/bundle.tar" | /usr/bin/shasum -a 256 -c - >/dev/null; /bin/mkdir "$d/x"; /usr/bin/tar -xf "$d/bundle.tar" -C "$d/x"; "$3" -I -S "$d/x/install.py" install "$2"' agent-kit-lock <bundle> <sha256> <python>
```

Only system programs run until the bundle is checked: the bundle is copied into a folder only root can write, its
SHA-256 is compared with the one `plan` printed, and only then does the installer run, from that copy. Compare the
command with the one above, and look inside the bundle if you want: `shasum -a 256 <bundle>`, `tar -tvf <bundle>`,
`tar -xOf <bundle> install.py | less`. On Linux the check uses `/usr/bin/sha256sum -c -`.

| What | Where (macOS; Linux in brackets) |
|---|---|
| The guard and the two modules it loads | `/Library/AgentKit/core/` (`/opt/agent-kit/core/`) |
| One policy per repository, copied from its `.agent-kit/guard.json` | `/Library/AgentKit/policies/` |
| The installer, for `remove` | `/Library/AgentKit/bin/lock_admin.py` |
| Every file with its SHA-256, the commit and the state | `/Library/AgentKit/MANIFEST.json` |
| An empty lock file, so that one install or removal runs at a time; it stays after `remove` | `/Library/AgentKit.lock` |
| Claude Code hook | `/Library/Application Support/ClaudeCode/managed-settings.d/50-agent-kit.json` (`/etc/claude-code/...`) |
| Codex hook, and hooks kept on | `/etc/codex/hooks.json`, `/etc/codex/requirements.toml` |

How it behaves:

- The locked copy applies only the locked policies, from the folder it sits in (no environment variable moves it);
  the plugin's guard applies those and the repository's `guard.json`. A repository file can add rules, never remove
  a locked one.
- The locked copy runs with an empty environment, under a Python that only root can change, in isolated mode, and runs
  no git. On macOS that Python is the one of Apple's command line tools (`xcode-select --install`), called directly:
  `/usr/bin/python3` is a shim that runs whatever `DEVELOPER_DIR` or the selected Xcode names. `plan` refuses when there
  is no such Python, and `status` checks it. When the manifest says a policy is
  missing or changed, or that an install did not finish, it blocks in that repository instead of allowing. When the
  manifest itself is missing, damaged or incomplete, it blocks in every repository, because nothing can say which ones
  are locked. `kit lock status` then prints the way back. Its command deletes only files whose content is exactly what a
  bundle in `~/.agent-kit/lock/` had for that path. Settings that run the guard but hold something else too come first:
  you take the kit's hook out by hand. Everything else is only named. Keep the bundles: without them nothing is proven.
- Repositories locked before stay locked with their rules until you name them again (`--repo`, re-read from their
  current `guard.json`) or drop them (`--unlock`). A linked worktree follows its main checkout; lock the main one.
- A repository is the folder on disk, however its path is typed (case, accents, links). If you move it, unlock the old
  path and lock the new one.
- The rules also hold for a command that goes into a locked repository from another folder: `cd /repo && git push`,
  `git -C ~/repo push`, `make -C ../repo deploy`.
- A bundle is tied to the state it was planned against: if another install or removal ran in between, it refuses
  and asks you to plan again, so an older plan never drops what a newer one locked.
- Install checks every target before its first write and stops when one exists and is not a file a manifest lists
  as the kit's: a link, a folder, another tool's settings, a file edited after install, or an identical file that
  was already there. A system link on the way (`/etc` is `/private/etc` on macOS) is followed only when root owns
  it. The manifest is written first, so an interrupted install or unlock shows in `status` and finishes when you
  run the same command again. Until it finishes, a repository that the bundle unlocks stays blocked.
- The locked copy applies only the policies the manifest lists, so a broken policy of one repository blocks only
  that repository.
- One install or removal runs at a time. A second one waits up to 10 seconds, then stops without writing.
- `remove` runs the root-owned copy of the installer. It removes only files still as installed. A hook setting
  edited since is kept, and so is the guard it calls, until you deal with it and run `remove` again.
- Neither `--unlock` nor `remove` reports success while a file it should delete stays because it was edited after
  install: each names the file and exits with an error. Check it, delete it by hand, and run the command again.

What it does not do: the guard still reads command text, so a script, an alias or another language gets past it; a
copy of the repository at another path has no locked policy; a folder passed in a variable (`cd "$DIR" && git push`,
from outside) is not followed; your credentials stay what they are; and the hook log
is written by your own processes, so it stays editable. `verify --live` counts a block only for a CLI that exited
cleanly and a hook line that carries the token of its own command. It gives Claude Code a session hook that answers an
explicit allow and leaves proof that it ran, so it measures whether the locked deny wins. For Codex it measures a deny against hooks that stay
silent: an extra Codex hook would need its own approval. Whether Codex honours `onFailure` in `/etc/codex/hooks.json`
is not documented.

## What the hooks do

| Event | Script | When the hook itself fails |
|---|---|---|
| Before a shell command | `command_guard.py`: blocks what `.agent-kit/guard.json` forbids. No file, no effect. | The command is blocked. This covers an internal error, a policy it cannot read, and a script that cannot start or times out. |
| Session start, subagent start | `memory.py`, `router.py`: add the project memory and the skill rule to the context. | The session continues, and the user and the agent are told what is missing. |
| Each request | `router.py`: names the skill that fits. | The request goes through, with the same warning. |
| Stop | `memory.py`: asks the agent to close work it claimed in this session. | The agent stops, with a warning that the check did not run. |

The guard and the context hooks also reach subagents. `python3 scripts/kit test --live` checks that with a real
subagent in each tool.

See [Guardrails for agentic workflows](docs/guardrails.md) for a policy example with the commands that test it,
and for what to check when a release call times out.

If `python3` is missing from PATH, the guard cannot start and every shell command is blocked until it is back.

Every hook leaves a line in the [hook log](#see-how-the-kit-is-doing-in-real-use). The log never changes what a
hook does: when it cannot be written, the hook answers as before.

To try a change to the guard's parser on real commands, put the new version next to `command_guard.py` as
`command_guard_candidate.py` (git ignores that name here). The hook then asks both, and only the current guard
decides. A command on which they disagree is kept in `~/.agent-kit/log/guard-shadow.jsonl`, the one file that
holds commands, so it can become a regression test. Remove the candidate to end the trial.

## Develop

```
python3 scripts/kit new plugin flutter -d "Flutter and Dart helpers"
python3 scripts/kit new skill core release-notes -d "Writes release notes from the commits since the last tag. Use when asked for release notes."
python3 scripts/kit new agent core reviewer -d "Reviews a diff for correctness bugs. Use after a change, before commit."
python3 scripts/kit new workflow core audit-todos -d "Finds and triages every TODO in the repository"
python3 scripts/kit build && python3 scripts/kit check
python3 scripts/kit test                                  # fake CLIs and throwaway repositories, no model calls
python3 scripts/kit test --pythons                        # the same, once per Python from 3.9 found here
python3 scripts/kit test --live                           # real claude and codex on your plan login, minutes per case
python3 scripts/kit test --calibrate                      # the real verifiers on cases with a known answer, ten calls
python3 scripts/kit list
```

With the `kit-dev` plugin installed, you can also ask the agent in any repository to "add this to the kit".

How one component maps to each tool:

| Component | Claude Code | Codex |
|---|---|---|
| Skill (`skills/<name>/SKILL.md`) | plugin skill, `/<plugin>:<skill>` | plugin skill (same file) |
| Agent (`agents/<name>.md`) | plugin subagent, `@agent-<plugin>:<agent>` | custom agent TOML, generated by `kit build`, copied by `kit codex-agents` |
| Workflow (`workflows/<name>.js`) | dynamic workflow, `/<plugin>:<workflow>` | none (write a skill with the same steps if needed) |
| Hook (`hooks/hooks.json`) | plugin hook | plugin hook, approved in `/hooks`; `${CLAUDE_PLUGIN_ROOT}` is set by both |

## Layout

```
.claude-plugin/marketplace.json        catalog (source of truth)
.agents/plugins/marketplace.json       catalog for Codex (generated)
plugins/<plugin>/
  .claude-plugin/plugin.json           manifest (source of truth)
  .codex-plugin/plugin.json            manifest for Codex (generated)
  skills/<name>/SKILL.md
  agents/<name>.md
  codex-agents/<name>.toml             (generated)
  workflows/<name>.js
  hooks/hooks.json
  lib/                                 code shared by the skills' scripts
docs/                                  guides (guardrails for agentic workflows)
templates/                             what `kit new` copies
scripts/kit                            scaffold, build, check, test, list, analyze, scorecard, lock
tests/                                 the kit's own tests
```

Rules for editing are in [`AGENTS.md`](AGENTS.md).

## License

MIT. See [`LICENSE`](LICENSE).
