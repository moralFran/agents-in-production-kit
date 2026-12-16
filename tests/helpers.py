"""Shared fixtures: throwaway git repositories and a bin dir with fake `codex` and `claude` CLIs."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
if not os.environ.get("AGENT_KIT_STATE"):                 # a test run outside `kit test`: same rule, never the user's log
    import atexit
    os.environ["AGENT_KIT_STATE"] = tempfile.mkdtemp(prefix="kit-test-state-")
    atexit.register(shutil.rmtree, os.environ["AGENT_KIT_STATE"], ignore_errors=True)
PR_REVIEW = KIT / "plugins" / "core" / "skills" / "pr-review" / "scripts" / "pr_review.py"
MEMORY = KIT / "plugins" / "core" / "skills" / "project-memory" / "scripts" / "memory.py"

PROFILE = """---
base_branch: main
test_command: "python3 -c 'print(42)'"
allow_commit: false
allow_push: false
fix_priorities: P0,P1,P2
timeout_minutes: 5
language: en
---
# Project rules for agents
- Agents never commit or push.
"""


def finding(fid, priority="P1", status="open", fix_files=None, axis="security"):
    return {"id": fid, "priority": priority, "axis": axis, "title": f"title {fid}", "location": "app.py:1",
            "problem": "p", "impact": "i", "evidence": "e", "fix": "f", "status": status, "response": "",
            "fix_files": fix_files or []}


def verdict(fid, verdict="confirmed", priority_ok=True, fix_status="not_claimed", proposed=""):
    return {"id": fid, "verdict": verdict, "priority_ok": priority_ok, "proposed_priority": proposed,
            "fix_status": fix_status, "evidence": "ev", "commands": ["python3 -m unittest -q"]}


def report(findings, missed=(), regressions=()):
    return {"findings": list(findings), "missed": list(missed), "regressions": list(regressions),
            "tests_run": [{"command": "python3 -m unittest -q", "result": "pass", "notes": "ok"}],
            "summary": "summary"}


class RepoCase(unittest.TestCase):
    """Each test gets: self.repo (feature branch with one committed change), self.env (fake CLIs first on PATH),
    self.reports (dir for round-N.json), self.capture (what the fake verifier saw)."""

    base_dir = None          # None: the system temp folder; a class may set a folder outside it (isolation tests)

    def setUp(self):
        if self.base_dir:
            Path(self.base_dir).mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-test-", dir=self.base_dir)).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in ("codex", "claude"):
            dest = self.bin / tool
            dest.write_text(f"#!{sys.executable}\n" + (KIT / "tests" / "fakecli.py").read_text())
            dest.chmod(0o755)
        self.reports = self.tmp / "reports"
        self.reports.mkdir()
        self.capture = self.tmp / "capture"
        self.capture.mkdir()
        self.kit_state = self.tmp / "state"                 # this test's own hook log
        self.env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_REPORTS": str(self.reports), "FAKE_CAPTURE": str(self.capture), "AGENT_KIT_STATE": str(self.kit_state)}
        self.env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1")   # pytest as the projects run it
        for k in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "FAKE_LOGGED_OUT", "FAKE_FAIL", "FAKE_WRITE_FILE", "FAKE_APPEND_LATIN1", "FAKE_WRITE_BINARY", "FAKE_NO_OUTPUT", "CLAUDE_CODE_SESSION_ID",
                  "CODEX_THREAD_ID", "GIT_CONFIG_GLOBAL",
                  "CODEX_SESSION_ID", "PLUGIN_ROOT", "CODEX_SANDBOX"):
            self.env.pop(k, None)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        self.write("app.py", "def pay(total, percent):\n    return total - total * percent / 100\n")
        self.write(".gitignore", "__pycache__/\n")
        self.write(".agent-kit/project.md", PROFILE)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "feature/x")
        self.write("app.py", "def pay(total, percent):\n    return total - total * percent / 100\n\n\n"
                             "def refund(total):\n    return -total\n")
        self.git("commit", "-q", "-am", "feature")

    # helpers ---------------------------------------------------------------------------------------------------
    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, check=True).stdout

    def write(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def run_script(self, script, *args, stdin=None, env=None):
        return subprocess.run([sys.executable, str(script), *args], cwd=self.repo, capture_output=True, text=True,
                              input=stdin, env=env or self.env)

    def pr(self, *args, **kw):
        return self.run_script(PR_REVIEW, *args, **kw)

    def mem(self, *args, **kw):
        return self.run_script(MEMORY, *args, **kw)

    def hook_lines(self, name="hooks.jsonl"):
        f = self.kit_state / "log" / name
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def set_report(self, rnd, rep):
        (self.reports / f"round-{rnd}.json").write_text(json.dumps(rep))

    def run_dir(self):
        runs = sorted((self.repo / ".agent-kit" / "runs").glob("pr-review-*/state.json"))
        return runs[-1].parent

    def write_findings(self, findings, summary="s"):
        (self.run_dir() / "findings.json").write_text(json.dumps({"summary": summary, "findings": findings}))

    def state(self):
        return json.loads((self.run_dir() / "state.json").read_text())

    def worktrees(self):
        return [line for line in self.git("worktree", "list").splitlines() if line.strip()]

    def git_dir_state(self):
        """Every file under .git with its size and modification time: equal before and after means git was only read."""
        g = self.repo / ".git"
        return sorted((str(p.relative_to(g)), p.stat().st_size, p.stat().st_mtime_ns) for p in g.rglob("*") if p.is_file())

    def replace_base_profile(self, text):
        """Change the profile on main (None removes it) and rebase the feature branch on top."""
        self.git("checkout", "-q", "main")
        prof = self.repo / ".agent-kit" / "project.md"
        if text is None:
            self.git("rm", "-q", ".agent-kit/project.md")
        else:
            prof.parent.mkdir(parents=True, exist_ok=True)
            prof.write_text(text)
            self.git("add", "-A")
        self.git("commit", "-q", "-m", "profile on main")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "main")
