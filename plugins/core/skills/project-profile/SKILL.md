---
name: project-profile
description: "Creates or updates .agent-kit/project.md, the per-repository rules that agent-kit skills (such as pr-review) follow: git rules (commit, push, branches), build, test and run commands, architecture conventions, off-limits areas and review focus. Use when a kit skill reports that the profile is missing, or when the user wants to record or change project rules for agents."
---

# Project profile

`.agent-kit/project.md` tells every agent-kit skill how to behave in this repository. Its front matter holds the
settings scripts read; its body holds the rules agents follow. It overrides each skill's defaults.

## Create or update it
1. Read what the repository already documents: `AGENTS.md`, `CLAUDE.md`, `README*`, `CONTRIBUTING*`, CI files (for
   example `.github/workflows/`), and build manifests (`package.json`, `pubspec.yaml`, `pyproject.toml`, `go.mod`,
   `Makefile`, ...).
2. Fill `template.md` (in this skill's folder) from what you found. Copy rules from those files; do not invent any.
   - Commands: only ones the repository shows (CI, scripts, docs). Leave a command empty when unsure.
   - Mark every field you could not establish with `ASK`.
3. Show the user the draft and ask about every `ASK` item and the git rules, even when the repository seems to answer
   them: may agents commit (and how), may they push (default: never), which branches or paths are off-limits.
4. Write the result to `.agent-kit/project.md` with no `ASK` left.
5. Ask whether to commit it so teammates and other agents share it. Do not commit or push on your own.

## Front matter keys
| Key | Meaning | Default |
|---|---|---|
| `base_branch` | branch PRs merge into | the remote's default branch |
| `test_command` | how to run the full suite: direct calls joined by `&&` (`cd`, `export VAR=x` and `VAR=x` allowed). The kit runs each step without a shell and refuses anything a shell would interpret (`;`, `\|\|`, `\|`, `>`, `$VAR`, globs...); put that in a script | empty |
| `test_steps` | instead of `test_command`, the suite as declared steps, on one line in single quotes: `'{"v": 1, "steps": [{"run": ["pytest", "-q"], "evidence": "pytest"}]}'` (fields `run`, `cwd`, `env`, `venv`, `python`, `evidence`: `pytest` or `exit`). A step with `exit` evidence passes by its exit status, shown as unproven | empty |
| `lint_command` | static checks | empty |
| `allow_commit` | may agents commit their fixes | `false` |
| `allow_push` | may agents push | `false` (the pr-review skill never pushes) |
| `fix_priorities` | which priorities pr-review fixes in code | `P0,P1,P2` |
| `verifier_network` | may the second reviewer and the isolated setup and test commands use the network (for example to download dependencies). The Codex verifier and isolated commands then get the whole network; the Claude verifier only the hosts in `verifier_domains` (none listed: a warning, and no network for it) | `false` |
| `verifier_domains` | hosts the Claude verifier may reach, comma-separated (also turns network on) | empty |
| `timeout_minutes` | time limit for each verification round | `30` |
| `language` | language agents write project texts in (reviews, memory entries), for example `en` or `pt-BR` | `en` |
| `worktree_links` | git-ignored folders the throwaway copies need, linked from your checkout, comma-separated (for example `node_modules, functions/node_modules, .dart_tool`) | empty |
| `setup_command` | runs in each throwaway copy before tests (for example `flutter pub get --offline`). `$AGENT_KIT_SOURCE_ROOT` is your checkout, to copy a local cache from (for example `cp "$AGENT_KIT_SOURCE_ROOT/.dart_tool/package_config.json" .dart_tool/`) | empty |
| `isolate_commands` | run `setup_command`, `test_command` and the bug-fix test with the verifier's limits: writes only in the throwaway copy, a temp folder of its own (`$TMPDIR`) and `sandbox_write_paths`; never in your checkout, even inside a writable folder. Turning `verifier_network` on allows connections to external IP addresses. On macOS (`sandbox-exec`), your user's temp and cache folders stay writable, and the shared `/private/tmp` stays protected. Localhost remains available for emulators. With `verifier_network` off, direct outbound IP connections are limited to localhost. The system resolver can still make DNS queries. Connections to a Unix socket are allowed only when its path is inside the copy or its temp folder, or is the system resolver's, so the Docker socket and the SSH agent are out of reach (listening is not restricted); signals reach only the command's own processes. Linux (bubblewrap): the command also gets its own processes, an empty `/run`, a `/tmp` of its own and a loopback of its own; your home is read-only, so list caches such as `~/.npm` or `~/.gradle` in `sandbox_write_paths`. Set `false` where neither tool works | `true` |
| `sandbox_user_dirs` | macOS only: whether setup and test commands may write your user's temp and cache folders (`/var/folders/.../T` and `C`). Java and some compilers write there whatever `$TMPDIR` says, so the default keeps them open; `false` closes them. `pr_review.py doctor` lists them | `true` |
| `sandbox_write_paths` | extra folders those commands may write to, comma-separated (for example an SDK cache: `~/fvm, ~/.pub-cache`); your checkout stays read-only even if one of them contains it. The shared temp folder (`/tmp`, `/var/tmp`; `/private/tmp` on macOS) or a folder that contains it is refused | empty |
| `memory_stop_check` | before an agent stops, ask it to close the memory claims and handoffs its session left open | `true` |
| `skill_routing` | remind agents at session start and on each prompt to use the skill that fits (skill-router) | `true` |
| `specs_dir` | where the spec-first skill keeps approved specs | `docs/specs` |

Values are single-line. Write lists as comma-separated text.

**Which profile the flows trust.** Commands from the profile run during a review or a bug fix. When the commits under
review add or change `.agent-kit/project.md`, pr-review uses the version from the base branch, so a branch cannot
choose the commands that check it; a profile that exists only because of those commits is refused. Uncommitted edits
and an untracked profile are the user's own and are used as they are.

**Which base branch.** The branch under review never chooses its own base. In order: `--base` (any revision you
type, `HEAD~3` included); `base_branch` from the default branch's committed profile; from your untracked profile;
otherwise the default branch. A profile committed on the branch is never consulted for the base (it could name
itself or its own parent); on a GitFlow repository, pass `--base develop` or set `base_branch` on the default
branch's profile. Without a default branch, pass `--base` (also to `doctor`).

**Partial clones.** The kit never fetches into your repository. In a clone made with `--filter=blob:none`, a run
stops with a clear message when the base's files are not local: fetch them yourself, or use a full clone.
