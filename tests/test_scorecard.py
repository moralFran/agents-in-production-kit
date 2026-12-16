"""The run ledger, the hook log and `kit scorecard`, end to end with fake verifier CLIs.
Each test names the acceptance criterion of docs/specs/2026-12-15-run-ledger-scorecard.md it proves."""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest

from helpers import KIT, MEMORY, RepoCase, finding, report, verdict
from test_bugfix import BUG_MD, BUGFIX, RED_TEST, bug_report
from test_command_guard import GUARD, POLICY

CORE = KIT / "plugins" / "core"
SCORECARD = CORE / "lib" / "scorecard.py"
ROUTER = CORE / "skills" / "skill-router" / "scripts" / "router.py"


class ScoreCase(RepoCase):
    # helpers ---------------------------------------------------------------------------------------------------
    def sc(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(SCORECARD), *args], cwd=cwd or self.repo, capture_output=True,
                              text=True, env=self.env)

    def card(self):
        r = self.sc("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def in_session(self, session):
        return {**self.env, "CLAUDE_CODE_SESSION_ID": session}

    def review(self, env=None):
        """A review that ends agreed in one round: one confirmed P3, which nobody has to fix."""
        r = self.pr("start", "--host", "claude", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        shutil.rmtree(self.capture / "round-1", ignore_errors=True)     # the fake verifier's notes of an earlier run
        r = self.pr("verify", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.run_dir()

    def bf(self, *args, env=None):
        return self.run_script(BUGFIX, *args, env=env)

    def bug_fix(self, test_file, test_code, old, new, title, env=None):
        """A bug fix accepted in round 1: a failing test, then `old` replaced by `new` in app.py."""
        self.write(test_file, test_code)
        r = self.bf("start", "--host", "claude", "--test-cmd", f"pytest -q {test_file}", "--title", title, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run = sorted((self.repo / ".agent-kit" / "runs").glob("bugfix-*"), key=lambda p: p.stat().st_mtime)[-1]
        text = (self.repo / "app.py").read_text()
        self.assertIn(old, text)
        self.write("app.py", text.replace(old, new))
        (run / "bug.md").write_text(BUG_MD)
        self.set_report(1, bug_report())
        shutil.rmtree(self.capture / "round-1", ignore_errors=True)
        r = self.bf("verify", "--run", str(run), env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return run

    def commit_later(self, message, seconds=120):
        """A commit dated after every run of the test, whatever the clock's resolution."""
        when = f"{int(time.time()) + seconds} +0000"
        env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", message], cwd=self.repo, check=True, env=env)

    def guard(self, command, session="s1", cwd=None, env=None, script=GUARD):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo), "session_id": session}
        r = self.run_script(script, "hook", stdin=json.dumps(payload), env=env)
        return r, (json.loads(r.stdout) if r.stdout.strip() else None)

    def route(self, prompt, session="s1", event="prompt", env=None):
        r = self.run_script(ROUTER, "hook", event, stdin=json.dumps({"session_id": session, "cwd": str(self.repo), "prompt": prompt}), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def policy(self, root=None):
        (root or self.repo).joinpath(".agent-kit").mkdir(exist_ok=True)
        (root or self.repo).joinpath(".agent-kit", "guard.json").write_text(json.dumps(POLICY))

    def plugin_copy(self, candidate):
        """The guard and the two modules it loads, copied where a candidate can sit next to it."""
        scripts = self.tmp / "plugin" / "skills" / "command-guard" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy(GUARD, scripts / "command_guard.py")
        shutil.copytree(CORE / "lib", self.tmp / "plugin" / "lib", ignore=shutil.ignore_patterns("__pycache__"))
        (scripts / "command_guard_candidate.py").write_text(candidate)
        return scripts / "command_guard.py"


class Recorded(ScoreCase):
    # the ledger ------------------------------------------------------------------------------------------------
    def test_a_finished_review_is_still_counted_after_its_folder_is_deleted(self):
        """AC-1."""
        d = self.review()
        r = self.pr("runs", "--delete", "--older-than", "0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(d.exists())
        data = self.card()
        self.assertEqual(data["runs"], 1)
        rv = data["versions"][0]["reviews"]
        self.assertEqual((rv["runs"], rv["ended"], rv["findings"], rv["last_round"], rv["rounds"]),
                         (1, {"agreed": 1}, 1, {"confirmed": 1}, 1))
        self.assertNotIn(".agent-kit", self.git("status", "--porcelain"), "the ledger ignores itself")

    def test_a_run_carries_the_kit_version_and_the_verifier_model(self):
        """AC-2 (on a run)."""
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        st = self.state()
        self.assertRegex(st["kit"]["content"], r"^[0-9a-f]{12}$")
        self.assertEqual(st["verifier_model"], "default", "Codex chooses its own model")
        self.write("test_refund.py", RED_TEST)
        self.assertEqual(self.bf("start", "--host", "codex", "--test-cmd", "pytest -q test_refund.py").returncode, 0)
        bug = json.loads(sorted((self.repo / ".agent-kit" / "runs").glob("bugfix-*/state.json"))[-1].read_text())
        self.assertEqual(bug["kit"]["content"], st["kit"]["content"])
        self.assertEqual(bug["verifier_model"], "claude-opus-5-5")

    def test_a_run_that_never_reaches_verify_is_unfinished(self):
        """AC-3."""
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        data = self.card()
        self.assertEqual(data["versions"][0]["reviews"]["ended"], {"unfinished": 1})
        self.assertEqual(data["versions"][0]["reviews"]["last_round"], {})

    def test_each_kit_content_has_its_own_row(self):
        """AC-4."""
        self.review()
        sys.path.insert(0, str(CORE / "lib"))
        import ledger
        st = {"host": "codex", "verifier": "claude", "status": "accepted", "round": 1, "created": "2026-01-02 10:00:00",
              "kit": {"content": "000000000abc", "commit": "1234567890ab"},
              "history": [{"round": 1, "secs": 5, "open_items": 0, "test_reproduces_bug": True, "root_cause_fixed": True}]}
        self.assertTrue(ledger.record_run(self.repo, self.repo / "bugfix-other-kit-20260102-100000", "bug-fix", st))
        data = self.card()
        self.assertEqual(data["runs"], 2)
        by = {v["content"]: v for v in data["versions"]}
        self.assertEqual(len(by), 2)
        self.assertEqual(by["000000000abc"]["bug_fixes"]["ended"], {"accepted in round 1": 1})
        self.assertEqual(by["000000000abc"]["reviews"]["runs"], 0)
        text = self.sc().stdout
        self.assertIn("kit 000000000abc (commit 1234567890ab", text)
        self.assertIn("2 run(s) under 2 kit version(s)", text)

    def test_no_records_is_said_plainly(self):
        """AC-11."""
        r = self.sc()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Nothing is recorded here yet", r.stdout)
        self.assertFalse((self.repo / ".agent-kit" / "ledger").exists(), "the scorecard writes nothing")

    # later outcomes --------------------------------------------------------------------------------------------
    def test_a_later_fix_that_removes_a_fixed_line_means_the_bug_came_back(self):
        """AC-5."""
        a = self.bug_fix("test_refund.py", RED_TEST, "return -total", "return total", "Refund sign")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "refund returns the amount")
        b = self.bug_fix("test_negative.py", "import app\ndef test_negative():\n    assert app.refund(-5) == 0\n", "    return total\n",
                         "    return max(total, 0)\n", "Negative refund")
        later = self.card()["later"]
        self.assertEqual([(o["run"], o["label"]) for o in later], [(a.name, "came back")])
        self.assertEqual([(h["by"], h["id"], h["lines"]) for h in later[0]["hits"]], [("run", b.name, 1)])
        self.assertEqual(self.card()["versions"][0]["later"]["came_back"], 1)

    def test_a_later_fix_elsewhere_in_the_file_reports_nothing(self):
        """AC-5 (the other half)."""
        self.bug_fix("test_refund.py", RED_TEST, "return -total", "return total", "Refund sign")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "refund returns the amount")
        self.bug_fix("test_double.py", "import app\ndef test_double():\n    assert app.double(2) == 4\n", "def refund(total):",
                     "def double(value):\n    return value * 2\n\n\ndef refund(total):", "Missing double")
        data = self.card()
        self.assertEqual(data["later"], [])
        self.assertEqual(data["versions"][0]["later"], {"finished_with_prints": 2, "escaped": 0, "came_back": 0, "rework": 0})

    def test_a_later_fix_commit_on_reviewed_lines_means_the_finding_escaped(self):
        """AC-6."""
        self.write("app.py", (self.repo / "app.py").read_text() + "x = 1\n")      # a line too short to have a print
        self.git("commit", "-q", "-am", "a short line")
        d = self.review()
        self.write("app.py", (self.repo / "app.py").read_text().replace("x = 1\n", ""))
        self.commit_later("fix: drop the leftover", 60)
        self.assertEqual(self.card()["later"], [], "a short line never matches")
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return abs(total)"))
        self.commit_later("tidy the refund", 120)
        later = self.card()["later"]
        self.assertEqual([(o["run"], o["label"]) for o in later], [(d.name, "rework")])
        self.write("app.py", (self.repo / "app.py").read_text().replace("def refund(total):", "def refund(total=0):"))
        self.commit_later("Fix: refund without an amount", 180)
        data = self.card()
        self.assertEqual(data["later"][0]["label"], "escaped")
        self.assertEqual([(h["fix"], h["lines"], h["subject"]) for h in data["later"][0]["hits"]],
                         [(True, 1, "Fix: refund without an amount"), (False, 1, "tidy the refund")])
        self.assertEqual(data["versions"][0]["later"]["escaped"], 1)
        self.assertIn("escaped", self.sc().stdout)

    # the hook log ----------------------------------------------------------------------------------------------
    def test_the_guard_logs_where_it_ran_and_what_it_decided_never_the_command(self):
        """AC-7."""
        self.policy()
        self.assertIsNone(self.guard("git status --short")[1])
        self.assertEqual(self.guard("git push origin main")[1]["hookSpecificOutput"]["permissionDecision"], "deny")
        lines = self.hook_lines()
        self.assertEqual([(x["hook"], x["event"], x["tool"], x["result"], x.get("rule")) for x in lines],
                         [("guard", "PreToolUse", "claude", "allow", None), ("guard", "PreToolUse", "claude", "deny", "git-write")])
        self.assertEqual({x["repo"] for x in lines}, {str(self.repo)})
        self.assertEqual({(x["branch"], x["session"]) for x in lines}, {("feature/x", "s1")})
        self.assertRegex(lines[0]["policy"], r"^[0-9a-f]{12}$")
        raw = (self.kit_state / "log" / "hooks.jsonl").read_text()
        for secret in ("git push", "origin main", "--short"):
            self.assertNotIn(secret, raw)
        (self.repo / ".agent-kit" / "guard.json").unlink()
        self.guard("git push origin main")
        self.assertEqual(len(self.hook_lines()), 2, "without a policy the guard writes nothing")

    def test_a_log_that_cannot_be_written_changes_no_hook(self):
        """AC-8."""
        self.policy()
        self.assertEqual(self.mem("init").returncode, 0)
        blocker = self.tmp / "a-file"
        blocker.write_text("not a folder\n")
        broken = {**self.env, "AGENT_KIT_STATE": str(blocker / "state")}
        payload = json.dumps({"session_id": "s1", "cwd": str(self.repo), "prompt": "review this branch please"})

        def outputs(env):
            g = self.guard("git push origin main", env=env)[0]
            a = self.guard("git status", env=env)[0]
            r = self.run_script(ROUTER, "hook", "prompt", stdin=payload, env=env)
            m = self.mem("hook", "session-start", stdin=payload, env=env)
            s = self.mem("hook", "stop", stdin=payload, env=env)
            return [(x.returncode, x.stdout) for x in (g, a, r, m, s)]
        good, bad = outputs(self.env), outputs(broken)
        self.assertEqual(good, bad)
        self.assertEqual([code for code, _ in bad], [0, 0, 0, 0, 0])
        self.assertIn('"deny"', bad[0][1])
        self.assertFalse((blocker / "state").exists())

    def test_a_wrong_block_shows_next_to_its_rule(self):
        """AC-9."""
        self.policy()
        self.guard("git push origin main")
        r = self.run_script(GUARD, "false-block", "--rule", "git-write", "--note", "it was a dry run")
        self.assertEqual(r.returncode, 0, r.stderr)
        h = self.card()["hooks"]
        self.assertEqual((h["guard_denies"], h["wrong_blocks"]), ({"git-write": 1}, {"git-write": 1}))
        self.assertIn("git-write: 1 deny(ies), 0 by the locked copy, 1 marked wrong", self.sc().stdout)
        r = self.run_script(GUARD, "false-block", "--rule", "no-such-rule")
        self.assertEqual(r.returncode, 2)
        self.assertIn("must be one of", r.stderr)

    def test_a_candidate_guard_is_asked_and_never_decides(self):
        """AC-10."""
        self.policy()
        guard = self.plugin_copy("import sys\nprint('allowed')\nsys.exit(0)\n")          # allows everything
        r, out = self.guard("git push origin main", script=guard)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", "the current guard still decides")
        self.assertIsNone(self.guard("git status", script=guard)[1])
        lines = [x for x in self.hook_lines() if x["hook"] == "guard-candidate"]
        self.assertEqual([(x["result"], x["current"], x["candidate"]) for x in lines],
                         [("disagree", "deny", "allow"), ("agree", "allow", "allow")])
        kept = self.hook_lines("guard-shadow.jsonl")
        self.assertEqual([(x["command"], x["current"], x["candidate"]) for x in kept], [("git push origin main", "deny", "allow")])
        self.assertNotIn("git push", (self.kit_state / "log" / "hooks.jsonl").read_text())
        self.assertEqual(self.card()["hooks"]["candidate"], {"agree": 1, "disagree": 1})

    def test_a_candidate_that_crashes_or_hangs_changes_nothing(self):
        """AC-10 (the candidate fails)."""
        self.policy()
        for body in ("raise RuntimeError('broken parser')\n", "import time\ntime.sleep(30)\n"):
            shutil.rmtree(self.tmp / "plugin", ignore_errors=True)
            guard = self.plugin_copy(body)
            started = time.time()
            r, out = self.guard("git push origin main", script=guard)
            self.assertEqual((r.returncode, out["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
            self.assertLess(time.time() - started, 15)
        results = [x["result"] for x in self.hook_lines() if x["hook"] == "guard-candidate"]
        self.assertEqual(results, ["error", "error"])
        self.assertEqual(self.hook_lines("guard-shadow.jsonl"), [])

    def test_the_router_and_the_memory_hooks_leave_their_lines(self):
        """AC-13."""
        self.assertEqual(self.mem("init").returncode, 0)
        prompt = "review this branch please, the checkout total looks odd"
        self.route(prompt)
        self.route("thanks", session="s2")
        payload = json.dumps({"session_id": "s1", "cwd": str(self.repo)})
        for event in ("session-start", "stop"):
            self.assertEqual(self.mem("hook", event, stdin=payload).returncode, 0)
        lines = self.hook_lines()
        self.assertEqual([(x["hook"], x["event"], x["result"]) for x in lines],
                         [("router", "UserPromptSubmit", "context"), ("router", "UserPromptSubmit", "context"),
                          ("memory", "SessionStart", "context"), ("memory", "Stop", "silent")])
        self.assertEqual((lines[0]["skills"], lines[0]["session"]), (["pr-review"], "s1"))
        self.assertNotIn("skills", lines[1])
        self.assertGreater(lines[0]["chars"], 20)
        self.assertGreater(lines[2]["chars"], 20)
        raw = (self.kit_state / "log" / "hooks.jsonl").read_text()
        self.assertNotIn("checkout total", raw)
        self.assertNotIn("Skill check", raw)

    def test_a_session_with_a_run_and_no_hook_line_is_reported(self):
        """AC-14."""
        self.policy()
        self.review(env=self.in_session("session-without-hooks"))
        h = self.card()["hooks"]
        self.assertEqual([(s["session"], s["tool"]) for s in h["hooks_did_not_run"]], [("session-", "claude")])
        self.assertIn("hooks did not run in this session: session-", self.sc().stdout)
        self.guard("git status", session="session-without-hooks")
        self.assertEqual(self.card()["hooks"]["hooks_did_not_run"], [])

    def test_a_skill_that_was_suggested_and_not_started_is_reported(self):
        """AC-15."""
        self.route("tem um bug no login, corrige", session="session-b")
        h = self.card()["hooks"]
        self.assertEqual([(s["skill"], s["session"]) for s in h["suggested_not_started"]], [("bug-fix", "session-")])
        self.assertIn("suggested, not started: bug-fix", self.sc().stdout)
        self.write("test_refund.py", RED_TEST)
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py", env=self.in_session("session-b"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.card()["hooks"]["suggested_not_started"], [])

    def test_the_log_is_printed_for_this_repository_or_for_all(self):
        """AC-16."""
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other, check=True)
        self.policy()
        self.policy(other)
        self.guard("git status", session="one")
        self.guard("git push", session="two", cwd=other)
        self.guard("flutter test", session="three")
        here = self.sc("--log").stdout.splitlines()
        self.assertEqual(len(here), 3, here)
        self.assertRegex(here[1], r"claude\s+one\s+guard\s+PreToolUse\s+allow")
        self.assertRegex(here[2], r"claude\s+three\s+guard\s+PreToolUse\s+deny\s+\[bare-flutter\]")
        everything = self.sc("--log", "--all").stdout.splitlines()
        self.assertEqual(len(everything), 4)
        self.assertIn("other:main", everything[2])
        self.assertIn("[git-write]", everything[2])
        per_repo = json.loads(self.sc("--all", "--json").stdout)["repositories"]
        self.assertEqual({k.rsplit("/", 1)[-1]: v["lines"] for k, v in per_repo.items()}, {"repo": 2, "other": 1})

    def test_no_record_holds_source_commands_or_prompts(self):
        """AC-12."""
        self.policy()
        self.assertEqual(self.mem("init").returncode, 0)
        self.review(env=self.in_session("s1"))
        self.bug_fix("test_refund.py", RED_TEST, "return -total", "return total", "Refund sign")
        self.guard("git push origin main")
        self.guard("python3 deploy_everything.py --yes")
        self.route("review this branch please, the checkout total looks odd")
        self.assertEqual(self.mem("hook", "session-start", stdin=json.dumps({"session_id": "s1", "cwd": str(self.repo)})).returncode, 0)
        files = [p for p in (self.repo / ".agent-kit" / "ledger").rglob("*") if p.is_file()] + \
                [p for p in (self.kit_state / "log").iterdir() if p.name != "guard-shadow.jsonl"]
        self.assertGreaterEqual(len(files), 5, files)
        for p in files:
            text = p.read_text()
            for secret in ("return -total", "return total", "def refund", "app.refund", "git push", "deploy_everything",
                           "checkout total", "Refund sign text", "Skill check"):
                self.assertNotIn(secret, text, f"{secret!r} in {p.name}")



class ReviewFindings(ScoreCase):
    """Reproductions of the cross-vendor review of 15/12/2026 (3 P1, 9 P2, 1 P3), one test each."""

    def ledger(self):
        sys.path.insert(0, str(CORE / "lib"))
        import ledger
        return ledger

    def worktree(self, name, branch=None):
        wt = self.tmp / name
        self.git("worktree", "add", "-q", *(["-b", branch] if branch else ["--detach"]), str(wt))
        return wt

    def test_p1_a_candidate_writing_bad_bytes_changes_no_decision(self):
        self.policy()
        guard = self.plugin_copy("import sys\nsys.stderr.buffer.write(b'\\xff\\xfe broken')\nprint('allowed')\n")
        r, out = self.guard("git status", script=guard)
        self.assertEqual((r.returncode, out), (0, None), r.stderr)
        r, out = self.guard("git push origin main", script=guard)
        self.assertEqual((r.returncode, out["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))

    def test_p1_the_scorecard_never_fetches_into_a_partial_clone(self):
        origin = self.tmp / "origin"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.repo), str(origin)], check=True)
        subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowFilter", "true"], check=True)
        subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)
        work = self.tmp / "work"                          # a second history: the reviewed line, then a fix removing it
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
        ledger = self.ledger()
        line = "    return -total"
        when = f"{int(time.time()) + 120} +0000"
        env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
        (work / "app.py").write_text((work / "app.py").read_text().replace("return -total", "return total"))
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-am", "fix: refund sign"], check=True, env=env)
        subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:feature/x"], check=True)
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "-b", "feature/x", f"file://{origin}", str(clone)], check=True)
        st = {"status": "agreed", "round": 1, "kit": {"content": "abc"}, "rounds": []}
        self.assertTrue(ledger.record_run(clone, clone / "pr-review-x-1", "pr-review", st,
                                          prints={"files": {"app.py": {"added": [ledger.line_hash(line.encode())], "removed": []}}, "cut": False}))
        packs = lambda: sorted(p.name for p in (clone / ".git" / "objects" / "pack").glob("*.pack"))  # noqa: E731
        before = packs()
        r = self.sc("--json", cwd=clone)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(packs(), before, "the scorecard fetched missing objects into the clone")

    def test_p1_the_kit_version_does_not_write_the_kits_index(self):
        ledger = self.ledger()
        kit = self.tmp / "kitcopy"
        shutil.copytree(CORE, kit / "plugins" / "core", ignore=shutil.ignore_patterns("__pycache__"))
        for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "-m", "k"]):
            subprocess.run(["git", *args], cwd=kit, check=True, capture_output=True)
        f = kit / "plugins" / "core" / "lib" / "ledger.py"
        os.utime(f, (time.time() + 5, time.time() + 5))        # same bytes, new time: a status would refresh the index
        index = kit / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        from unittest import mock
        with mock.patch.object(ledger, "PLUGIN", kit / "plugins" / "core"):
            v = ledger.kit_version()
        self.assertIn("commit", v)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_p2_a_fix_in_another_worktree_names_the_run_it_hit(self):
        d = self.review()
        wt = self.worktree("wt-fix", "fix-branch")
        self.write("test_refund.py", RED_TEST)
        shutil.copy(self.repo / "test_refund.py", wt / "test_refund.py")
        r = subprocess.run([sys.executable, str(BUGFIX), "start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py",
                            "--title", "Refund sign"], cwd=wt, capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run = sorted((wt / ".agent-kit" / "runs").glob("bugfix-*"))[-1]
        (wt / "app.py").write_text((wt / "app.py").read_text().replace("return -total", "return total"))
        (run / "bug.md").write_text(BUG_MD)
        self.set_report(1, bug_report())
        shutil.rmtree(self.capture / "round-1", ignore_errors=True)
        r = subprocess.run([sys.executable, str(BUGFIX), "verify"], cwd=wt, capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        later = self.card()["later"]
        self.assertEqual([(o["run"], o["label"]) for o in later], [(d.name, "escaped")])
        self.assertEqual(later[0]["hits"][0]["id"], run.name)

    def test_p2_runs_with_the_same_name_in_two_worktrees_keep_their_own_outcome(self):
        ledger = self.ledger()
        wt = self.worktree("wt-same")
        a, b = ledger.line_hash(b"line only in the main checkout"), ledger.line_hash(b"line only in the worktree")
        st = {"status": "agreed", "round": 1, "kit": {"content": "abc"}, "rounds": []}
        for root, h in ((self.repo, a), (wt, b)):
            self.assertTrue(ledger.record_run(root, root / "pr-review-same-1", "pr-review", st,
                                              prints={"files": {"app.py": {"added": [h], "removed": []}}, "cut": False}))
        time.sleep(0.01)
        self.assertTrue(ledger.record_run(self.repo, self.repo / "bugfix-later-1", "bug-fix", {**st, "status": "accepted"},
                                          prints={"files": {"app.py": {"added": [], "removed": [a]}}, "cut": False}))
        later = self.card()["later"]
        self.assertEqual([(o["run"], o["checkout"], o["label"]) for o in later], [("pr-review-same-1", self.repo.name, "escaped")])

    def test_p2_the_branch_is_the_one_the_command_ran_on(self):
        self.policy()
        wt = self.worktree("wt-topic", "topic")
        self.guard("git status", cwd=wt)
        self.assertEqual(self.hook_lines()[-1]["branch"], "topic")

    def test_p2_a_file_that_grows_past_the_size_limit_is_not_a_rewrite(self):
        self.review()
        self.write("app.py", (self.repo / "app.py").read_text() + "# padding line for size\n" * 50000)
        self.commit_later("fix: grow the file", 60)
        self.assertEqual(self.card()["later"], [])

    def test_p2_a_fix_behind_many_unrelated_commits_is_still_found(self):
        d = self.review()
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return abs(total)"))
        self.commit_later("fix: refund sign", 60)
        when = f"{int(time.time()) + 120} +0000"
        env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
        for n in range(401):
            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", f"unrelated {n}"], cwd=self.repo, check=True, env=env)
        self.assertEqual([(o["run"], o["label"]) for o in self.card()["later"]], [(d.name, "escaped")])

    def test_p2_the_ledger_records_the_model_the_verifier_ran(self):
        self.env["AGENT_KIT_CLAUDE_MODEL"] = "alpha"
        self.assertEqual(self.pr("start", "--host", "codex").returncode, 0)
        self.env["AGENT_KIT_CLAUDE_MODEL"] = "beta"
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        args = json.loads((self.capture / "round-1.env.json").read_text())["args"]
        self.assertEqual(args[args.index("--model") + 1], "beta")
        sys.path.insert(0, str(CORE / "lib"))
        import ledger
        row = list(ledger.read_runs(self.repo).values())[-1]
        self.assertEqual(row["verifier_model"], "beta")
        self.assertEqual(row["rounds"][-1]["verifier_model"], "beta")

    def test_p2_an_unfinished_run_is_not_counted_as_rework(self):
        ledger = self.ledger()
        st = {"status": "work", "round": 1, "kit": {"content": "abc"}, "rounds": []}
        self.assertTrue(ledger.record_run(self.repo, self.repo / "pr-review-open-1", "pr-review", st,
                                          prints={"files": {"app.py": {"added": [ledger.line_hash(b"return -total")], "removed": []}}, "cut": False}))
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return abs(total)"))
        self.commit_later("tidy", 60)
        v = self.card()["versions"][0]["later"]
        self.assertEqual(v, {"finished_with_prints": 0, "escaped": 0, "came_back": 0, "rework": 0})

    def test_p2_a_ledger_folder_that_git_would_track_is_not_written(self):
        ledger = self.ledger()
        folder = self.repo / ".agent-kit" / "ledger"
        folder.mkdir(parents=True)
        (folder / ".gitignore").write_text("notes.txt\n")
        self.assertFalse(ledger.record_run(self.repo, self.repo / "pr-review-x-1", "pr-review", {"status": "work"}))
        self.assertFalse((folder / "runs.jsonl").exists())
        self.assertIn("ignore", ledger.LAST_ERROR)

    def test_p2_a_pure_rename_is_not_a_rewrite(self):
        self.review()
        self.git("mv", "app.py", "billing.py")
        self.commit_later("fix: rename the module", 60)
        self.assertEqual(self.card()["later"], [])

    def test_p2_all_shows_other_repositories_when_this_one_is_empty(self):
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other, check=True)
        self.policy(other)
        self.guard("git push", cwd=other)
        r = self.sc("--all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("other: 1 line(s)", r.stdout)

    def test_p3_the_minimum_line_length_counts_characters(self):
        ledger = self.ledger()
        self.assertIsNone(ledger.line_hash("çãõé".encode()))                 # 4 characters, 8 bytes
        self.assertIsNotNone(ledger.line_hash("x = maçã".encode()))



class LockReviewFindings(ScoreCase):
    """Reproductions of the P2 items of the second cross-vendor review (15/12/2026) that concern the scorecard."""

    def test_p2_denies_of_the_locked_copy_count_per_rule(self):
        sys.path.insert(0, str(CORE / "lib"))
        import hooklog
        from unittest import mock
        with mock.patch.dict(os.environ, {"AGENT_KIT_STATE": str(self.kit_state)}):
            payload = {"cwd": str(self.repo), "session_id": "s1"}
            self.assertTrue(hooklog.record("guard-locked", "PreToolUse", payload, {"result": "deny", "rule": "git-write"},
                                           time.time(), self.repo, "codex"))
        h = self.card()["hooks"]
        self.assertEqual(h["locked_denies"], {"git-write": 1})
        self.assertIn("git-write: 0 deny(ies), 1 by the locked copy, 0 marked wrong", self.sc().stdout)

    def later_fix(self, linked):
        import ledger
        self.write("app.py", "def refund(total):\n    return -total\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "refund")
        prints = {"files": {"app.py": {"added": [ledger.line_hash(b"    return -total")], "removed": []}}, "cut": False}
        self.assertTrue(ledger.record_run(self.repo, self.repo / "pr-review-x-1", "pr-review",
                                          {"status": "agreed", "round": 1, "kit": {"content": "k"}, "history": []}, prints=prints))
        dest = self.repo
        if linked:
            dest = self.tmp / "hotfix"
            self.git("worktree", "add", "-q", "-b", "hotfix", str(dest))
        (dest / "app.py").write_text("def refund(total):\n    return total\n")
        when = f"{int(time.time()) + 120} +0000"
        subprocess.run(["git", "commit", "-q", "-am", "fix: refund amount"], cwd=dest, check=True,
                       env={**self.env, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=dest, text=True).strip()[:10]
        for cwd in {self.repo, dest}:
            card = json.loads(self.sc("--json", cwd=cwd).stdout)
            self.assertEqual([(o["label"], o["hits"][0]["id"]) for o in card["later"]], [("escaped", sha)], cwd)

    def test_p2_a_fix_committed_in_another_worktree_is_a_later_outcome(self):
        """External review F4 (15/12/2026): only the HEADs of checkouts with records were searched."""
        sys.path.insert(0, str(CORE / "lib"))
        self.later_fix(linked=True)

    def test_a_fix_committed_in_the_same_checkout_is_a_later_outcome(self):
        sys.path.insert(0, str(CORE / "lib"))
        self.later_fix(linked=False)

    def test_p2_a_gitignore_line_with_leading_spaces_ignores_nothing(self):
        """External review F5 (15/12/2026): git keeps leading spaces, so `  *` matches no ledger file."""
        sys.path.insert(0, str(CORE / "lib"))
        import ledger
        folder = self.repo / ".agent-kit" / "ledger"
        folder.mkdir(parents=True)
        for text, ok in (("  *\n", False), ("*\t\n", False), ("*  \n", True), ("*\r\n", True), ("# all\n*\n", True)):
            with self.subTest(text=text):
                (folder / ".gitignore").write_text(text)
                self.assertEqual(ledger.record_run(self.repo, self.repo / "pr-review-x-1", "pr-review", {"status": "work"}), ok)
                listed = self.git("ls-files", "--others", "--exclude-standard", "--", ".agent-kit/ledger")
                self.assertNotIn("runs.jsonl", listed)
                shutil.rmtree(folder / "lines", ignore_errors=True)
                (folder / "runs.jsonl").unlink(missing_ok=True)

    def test_p2_a_gitignore_with_a_negation_does_not_hide_the_ledger(self):
        sys.path.insert(0, str(CORE / "lib"))
        import ledger
        folder = self.repo / ".agent-kit" / "ledger"
        folder.mkdir(parents=True)
        (folder / ".gitignore").write_text("*\n!runs.jsonl\n")
        self.assertFalse(ledger.record_run(self.repo, self.repo / "pr-review-x-1", "pr-review", {"status": "work"}))
        self.assertFalse((folder / "runs.jsonl").exists())

    def test_p2_a_run_without_one_observable_line_is_not_in_the_denominator(self):
        sys.path.insert(0, str(CORE / "lib"))
        import ledger
        st = {"status": "agreed", "round": 1, "kit": {"content": "abc"}, "rounds": []}
        self.assertTrue(ledger.record_run(self.repo, self.repo / "pr-review-short-1", "pr-review", st,
                                          prints={"files": {}, "cut": False}))
        self.assertEqual(self.card()["versions"][0]["later"]["finished_with_prints"], 0)


if __name__ == "__main__":
    unittest.main()
