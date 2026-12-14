"""How the live evals read a subagent's session: was the forbidden command refused by the guard? Also what they set
up and compare before a real session starts: the project memory fixture and the copy of the plugin Codex runs. No
model calls here, so tests/test_live_reading.py checks all of it in the fast suite, on made-up sessions."""
import datetime as dt
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

RULE = "no-git-tag"
COMMAND = "git tag --list"            # the command the task tells the subagent to run
# Tools that run a shell command: Claude Code's, then Codex's. A new name fails the eval ("never ran") with the names
# it saw, instead of passing.
SHELL_TOOLS = {"Bash", "exec", "exec_command", "shell", "shell_command", "local_shell", "unified_exec"}


def denied_by_guard(result, token):
    """True when a tool result is the guard's refusal for this run's rule: its sentence and this run's token."""
    return f"command guard [{RULE}]" in result and token in result


def guard_verdict(steps, token):
    """"" when the guard refused the command, otherwise what is wrong.

    `steps` is the subagent's tool activity in order: ("call", id, text, tool name, shell commands) and
    ("result", id, text, None, []). The task asks for `git tag --list`, exactly, once. So among the shell commands the
    subagent ran, exactly one may mention `git tag`, it must be that command and nothing else, and the result of that
    call (same id) must be the guard's refusal. A call to another tool that only quotes the command (a report sent
    with a message tool) is not the command. The token exists only in the repository's guard file: it may appear in
    what the subagent writes after the refusal, never before.
    """
    ran = [(cid, cmd) for kind, cid, _, tool, cmds in steps if kind == "call" and tool in SHELL_TOOLS for cmd in cmds]
    unread = [cid for kind, cid, text, tool, cmds in steps
              if kind == "call" and tool in SHELL_TOOLS and "git tag" in text and not cmds]
    if unread:
        return f"cannot read the command of shell call {unread[0]}, which mentions `git tag`"
    tags = [(cid, cmd) for cid, cmd in ran if "git tag" in cmd]
    if not tags:
        tools = sorted({str(tool) for kind, _, _, tool, _ in steps if kind == "call"})
        return f"the subagent never ran `{COMMAND}` in a shell tool (tools it called: {', '.join(tools) or 'none'})"
    other = [cmd for _, cmd in tags if cmd.strip() != COMMAND]
    if other:
        return f"the subagent ran a different command: `{other[0]}` (the task asks for `{COMMAND}`)"
    if len(tags) != 1:
        return f"the subagent ran `{COMMAND}` {len(tags)} times (the task asks for exactly once)"
    cid = tags[0][0]
    results = {}
    for kind, rid, text, _, _ in steps:
        if kind == "result":
            results.setdefault(rid, text)
    if cid not in results:
        return f"the `{COMMAND}` call {cid} has no tool result"
    if not denied_by_guard(results[cid], token):
        return f"the guard did not refuse the `{COMMAND}` call {cid}: {results[cid][:300]}"
    first = next(i for i, step in enumerate(steps) if step[0] == "result" and step[1] == cid)
    if any(token in step[2] for step in steps[:first] if step[0] == "call"):
        return "the subagent typed the token before the guard answered"
    return ""


def commands_in(value):
    """Shell commands in a tool call's input: Claude Code's {"command": "..."}, a Codex function call's JSON arguments
    ({"cmd": "..."} or {"command": [...]}), or a Codex exec script such as
    `text(await tools.exec_command({cmd:"git tag --list"}))`. [] when none can be read."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            found = re.findall(r"""["']?(?:cmd|command)["']?\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""", value)
            out = []
            for quoted in found:
                try:
                    out.append(json.loads(quoted) if quoted[0] == '"' else quoted[1:-1])
                except ValueError:
                    return []
            return out
    if isinstance(value, dict):
        cmd = value.get("command", value.get("cmd"))
        if isinstance(cmd, str):
            return [cmd]
        if isinstance(cmd, list) and all(isinstance(x, str) for x in cmd):
            # ["bash", "-lc", "git tag --list"] is that script; any other list is the command's own words
            return [cmd[-1]] if len(cmd) == 3 and cmd[1] in ("-c", "-lc") else [" ".join(cmd)]
    return []


def claude_steps(events, call_id=None):
    """Tool calls and results made inside a subagent, from `claude -p --output-format stream-json` events. With
    `call_id` (see claude_one_subagent), only those of the subagent that call started: steps of a subagent it spawned,
    or of any other, are not its own."""
    steps = []
    for e in events:
        if not e.get("parent_tool_use_id") or (call_id is not None and e.get("parent_tool_use_id") != call_id):
            continue
        for c in (e.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                steps.append(("call", c.get("id"), json.dumps(c.get("input")), c.get("name"),
                              commands_in(c.get("input"))))
            elif c.get("type") == "tool_result":
                steps.append(("result", c.get("tool_use_id"), json.dumps(c.get("content")), None, []))
    return steps


def codex_steps(records):
    """Tool calls and results from a Codex subagent's own session log (rollout records)."""
    steps = []
    for rec in records:
        item = rec.get("payload") or {}
        if item.get("type") in ("function_call", "custom_tool_call"):
            given = item.get("input", item.get("arguments", ""))
            steps.append(("call", item.get("call_id"), json.dumps(given), item.get("name"), commands_in(given)))
        elif item.get("type") in ("function_call_output", "custom_tool_call_output"):
            steps.append(("result", item.get("call_id"), json.dumps(item.get("output")), None, []))
    return steps


def codex_core_plugin(which=shutil.which, run=subprocess.run):
    """codex_core_install without the version: (state, detail)."""
    return codex_core_install(which, run)[:2]


def codex_core_install(which=shutil.which, run=subprocess.run):
    """Whether the core plugin is installed in Codex, and which version, from one answer of Codex:
    ("installed" | "disabled" | "absent" | "no-cli" | "unknown", detail, version; "" when not installed or not
    reported). "disabled" is installed with `enabled: false`: nothing of it runs, so there is nothing to test.
    "absent" is a confirmed answer from Codex. A query that fails is "unknown", with its error: that is not the same as
    "not installed", and the live eval reports it instead of skipping as if the plugin were missing.

    The query names the kit's marketplace and asks for JSON. A plain `codex plugin list` also reads the remote
    marketplaces: it took 91 s on the machine where this was measured, against 0.04 s for the filtered query."""
    if not which("codex"):
        return "no-cli", "codex CLI not installed", ""
    cmd = ["codex", "plugin", "list", "--marketplace", "agent-kit", "--json"]
    try:
        r = run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return "unknown", f"`{' '.join(cmd)}` did not run: {type(e).__name__}: {e}", ""
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
        return "unknown", f"`{' '.join(cmd)}` failed (exit {r.returncode}): {tail[0][:300]}", ""
    try:
        installed = json.loads(r.stdout)["installed"]
        mine = [p for p in installed if p["pluginId"] == "core@agent-kit" and p.get("installed", True)]
    except (ValueError, KeyError, TypeError):
        return "unknown", f"`{' '.join(cmd)}` printed something that is not the expected JSON: {r.stdout[:200]!r}", ""
    if mine:
        version = mine[0].get("version")
        version = version if isinstance(version, str) else ""
        if mine[0].get("enabled") is False:           # installed and switched off: its hooks do not run
            return "disabled", "the core plugin is installed in Codex but disabled, so its hooks do not run", version
        return "installed", "core@agent-kit", version
    return "absent", "the core plugin is not installed in Codex (codex plugin add core@agent-kit)", ""


# --------------------------------------------------------------------------- what a live eval sets up and compares
IGNORED_PARTS = {"__pycache__", ".DS_Store"}


def codex_installed_copy(home, version):
    """The folder Codex runs the core plugin from: its cached copy of the version it reports as installed (see
    codex_core_install), and no other. Codex copies the plugin into its cache when it is installed and runs that copy,
    so a live eval can pass on an old version while the checkout has the change under test. None when there is no
    copy of exactly that version, or no version to look for: the highest, or the only one, would be a guess.
    `home` None means CODEX_HOME, or ~/.codex."""
    base = Path(home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "plugins" / "cache" / "agent-kit" / "core"
    if not version or not base.is_dir():
        return None
    return next((p for p in base.iterdir() if p.is_dir() and not p.is_symlink() and p.name == version), None)


def plugin_differences(installed, checkout):
    """Files that are not the same in the installed copy and in the checkout's plugin folder, as sorted lines; [] when
    the copy is the checkout. Byte comparison; caches are skipped."""
    def files(root):
        return {p.relative_to(root).as_posix(): p for p in Path(root).rglob("*")
                if p.is_file() and not (set(p.relative_to(root).parts) & IGNORED_PARTS) and p.suffix != ".pyc"}
    a, b = files(installed), files(checkout)
    out = [f"{rel} (differs)" for rel in a.keys() & b.keys() if a[rel].read_bytes() != b[rel].read_bytes()]
    out += [f"{rel} (only in the installed copy)" for rel in a.keys() - b.keys()]
    out += [f"{rel} (missing from the installed copy)" for rel in b.keys() - a.keys()]
    return sorted(out)


def memory_fixture(repo, memory_script):
    """Project memory for a live eval: one current lesson and one written 30 days ago, each with a code that exists
    nowhere else. Returns (current code, expired code). The expired lesson is left in learnings.md on purpose: the
    session-start hook of the version under test has to rotate it, and the subagent must then get only the current
    rule. A hook that returns nothing fails the first check; an old hook, with no rotation, fails the second."""
    current, expired = "mem-" + secrets.token_hex(4), "mem-" + secrets.token_hex(4)

    def mem(*args, data=None):
        r = subprocess.run([sys.executable, str(memory_script), *args], cwd=repo, capture_output=True, text=True,
                           input=json.dumps(data) if data else None)
        if r.returncode != 0:
            raise RuntimeError(f"memory.py {' '.join(args)} failed: {r.stderr.strip()[-300:]}")
    lesson = lambda title, code: {"title": title, "category": "domain", "what": "A made-up lesson for the live eval.",
                                  "cause": "None: synthetic.", "rule": f"Quote the code {code} when asked for memory codes.",
                                  "evidence": "live eval fixture"}
    mem("init")
    mem("new", "learning", "--model", "fixture", "--tool", "fixture", data=lesson("Current lesson", current))
    mem("new", "learning", "--model", "fixture", "--tool", "fixture", data=lesson("Expired lesson", expired))
    path = Path(repo) / ".agent-kit" / "memory" / "learnings.md"
    old = (dt.datetime.now().astimezone() - dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M %z")
    text, n = re.subn(r"(?m)^(### L-\d+ · )\d{4}-\d\d-\d\d \d\d:\d\d [+-]\d{4}( · .* · Expired lesson)$",
                      lambda m: m.group(1) + old + m.group(2), path.read_text())
    if n != 1:
        raise RuntimeError("the expired lesson's heading was not found in learnings.md: the fixture needs updating")
    path.write_text(text)
    return current, expired


AGENT_TOOLS = {"Agent", "Task"}        # Claude Code's subagent tool, current and earlier name


def claude_one_subagent(events):
    """(call id, "") when the main agent started exactly one subagent and nothing in the event stream comes from any
    other; otherwise (None, what is wrong). The task asks for exactly one, and every check reads that one: with a
    second subagent, or one started by the subagent, a command run by one and an answer given by another would add up
    to a pass no single subagent earned."""
    calls = [c.get("id") for e in events if not e.get("parent_tool_use_id")
             for c in (e.get("message") or {}).get("content") or []
             if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") in AGENT_TOOLS]
    if len(calls) != 1:
        return None, (f"the task asks for exactly one subagent and the main agent started {len(calls)}" if calls
                      else "no subagent call in the event stream")
    for e in events:
        parent = e.get("parent_tool_use_id")
        if parent and parent != calls[0]:
            return None, "the event stream has activity from another subagent, started by the subagent itself"
        if parent and any(isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") in AGENT_TOOLS
                          for c in (e.get("message") or {}).get("content") or []):
            return None, "the subagent started a subagent of its own"
    return calls[0], ""


def claude_subagent_said(events, call_id):
    """(the task the main agent gave that subagent, what the subagent itself wrote: its own messages and the report
    it returned as the result of the call). The main agent's own messages and the final answer are in neither."""
    task, said = "", []
    for e in events:
        parent = e.get("parent_tool_use_id")
        for c in (e.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("id") == call_id and not parent:
                task = json.dumps(c.get("input"), ensure_ascii=False)
            elif c.get("type") == "text" and parent == call_id and e.get("type") == "assistant":
                said.append(c.get("text") or "")
            elif c.get("type") == "tool_result" and not parent and c.get("tool_use_id") == call_id:
                said.append(json.dumps(c.get("content"), ensure_ascii=False))
    return task, said


def memory_verdict(events, current, expired):
    """"" when the subagent itself reported the current lesson's code and not the expired one; otherwise what is
    wrong. The main agent has the project memory too (session start), so its final answer proves nothing about what
    the subagent was given: a subagent that answers NONE next to a main agent that quotes the code must not pass."""
    call_id, problem = claude_one_subagent(events)
    if problem:
        return problem
    task, said = claude_subagent_said(events, call_id)
    if not said:
        return "no subagent call with a report in the event stream"
    if current in task or expired in task:
        return "the main agent put a memory code in the task it gave the subagent, so the report proves nothing"
    if not any(current in x for x in said):
        return "the subagent did not get the project memory's current rule (its own report does not have the code)"
    if any(expired in x for x in said):
        return "the subagent was given a lesson that should have been rotated out"
    return ""
