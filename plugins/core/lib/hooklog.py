"""The user's local log of the kit's hooks: `~/.agent-kit/log/hooks.jsonl`.

A session log of Claude Code shows a hook only when it prints something, and Codex logs none, so nothing else says
where the kit's hooks ran. Each hook (command guard, skill router, project memory) appends one line here: when,
which hook and event, which tool, which repository and branch, which session, and what it did. Never the command,
the prompt or the text a hook added to the context.

`guard-shadow.jsonl`, next to it, is the one file that holds commands: those on which a candidate guard under trial
disagreed with the current one (see command_guard.py), so that they can become regression tests.

The folder can be moved with AGENT_KIT_STATE. Writing is best effort by design: a log must never change what a hook
prints or how it exits, so every failure here is swallowed and reported only as False.
"""
import json
import os
import time
from pathlib import Path

MAX_BYTES = 5_000_000          # one rotation: hooks.jsonl -> hooks.jsonl.1
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
HOOKS, SHADOW = "hooks.jsonl", "guard-shadow.jsonl"


def log_dir():
    return Path(os.environ.get("AGENT_KIT_STATE") or Path.home() / ".agent-kit") / "log"


def tool():
    """Which agent runs this hook. Codex exports PLUGIN_ROOT to plugin hooks; Claude Code does not."""
    return "codex" if os.environ.get("PLUGIN_ROOT") else "claude"


def branch_of(root):
    """The branch checked out in `root`, read from its HEAD file (no git process: this runs on every shell call)."""
    try:
        g = Path(root) / ".git"
        if g.is_file():                                   # a linked worktree: "gitdir: <path>"
            text = g.read_text().strip()
            if not text.startswith("gitdir:"):
                return ""
            g = (Path(root) / text[len("gitdir:"):].strip())
        head = (g / "HEAD").read_text().strip()
        return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else head[:12]
    except OSError:
        return ""


def checkout_of(path):
    """The working tree a path is in: the nearest folder above it with a `.git` (a linked worktree has a `.git` file).
    None outside a repository. No git process: this runs on every shell call."""
    try:
        p = Path(os.path.realpath(path))
    except (OSError, TypeError, ValueError):
        return None
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def write(name, row):
    """One JSON line at the end of <log>/<name>. False when it could not be written; never raises."""
    try:
        d = log_dir()
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(d, os.O_RDONLY | DIRECTORY | NOFOLLOW)
        try:
            try:
                if os.stat(name, dir_fd=fd, follow_symlinks=False).st_size > MAX_BYTES:
                    os.replace(name, name + ".1", src_dir_fd=fd, dst_dir_fd=fd)
            except FileNotFoundError:
                pass
            f = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | NOFOLLOW, 0o600, dir_fd=fd)
            try:
                os.write(f, (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
            finally:
                os.close(f)
        finally:
            os.close(fd)
        return True
    except Exception:                                     # noqa: BLE001  (see the module note: best effort by design)
        return False


def record(hook, event, payload, result, started, root, tool_name=None):
    """Appends the line of one hook run. `result` holds what the hook did (see each hook); `started` is time.time()
    at its start; `tool_name` overrides the guess from the environment (a system-level hook says which tool runs it).
    False when nothing was written; never raises."""
    try:
        import ledger
        payload = payload if isinstance(payload, dict) else {}
        now = time.time()
        here = checkout_of(payload["cwd"]) if isinstance(payload.get("cwd"), str) else None
        here = here or root                               # the branch the hook ran on, not the policy's checkout
        row = {"v": 1, "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "t": round(now, 3),
               "hook": hook, "event": event, "tool": tool_name or tool(), "repo": str(root) if root else "",
               "branch": branch_of(here) if here else "", "session": str(payload.get("session_id") or ""),
               "kit": ledger.kit_version(False)["content"], "ms": int((now - started) * 1000)}
        for k in ("agent_id", "agent_type"):
            if payload.get(k):
                row[k] = str(payload[k])[:80]
        row.update(result)
        return write(HOOKS, row)
    except Exception:                                     # noqa: BLE001
        return False


def read(name=HOOKS, since=0):
    """The lines of <log>/<name>.1 and <log>/<name>, oldest first, from `since` (epoch seconds) on. Broken lines
    are skipped."""
    out = []
    for n in (name + ".1", name):
        try:
            fd = os.open(log_dir() / n, os.O_RDONLY | NOFOLLOW)
        except OSError:
            continue
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("t", 0) >= since:
                    out.append(row)
    return out
