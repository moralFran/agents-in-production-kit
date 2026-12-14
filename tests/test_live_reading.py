"""The reading the live evals apply to a subagent's session, checked on made-up sessions (no model calls)."""
import json
import subprocess
import unittest
from types import SimpleNamespace

import shutil
import sys
import tempfile
from pathlib import Path

from live_reading import (COMMAND, RULE, claude_one_subagent, claude_steps, codex_core_install, codex_core_plugin,
                          codex_installed_copy, codex_steps, commands_in, guard_verdict, memory_fixture,
                          memory_verdict, plugin_differences)

KIT = Path(__file__).resolve().parents[1]
MEMORY = KIT / "plugins" / "core" / "skills" / "project-memory" / "scripts" / "memory.py"

TOKEN = "ref-0123456789ab"
DENIAL = f"Blocked by this repository's command guard [{RULE}]: `{COMMAND}`. Tags are the user's ({TOKEN})."


def call(cid, text, tool="Bash"):
    return ("call", cid, text, tool, [text] if tool in ("Bash", "exec") else [])


def result(cid, text):
    return ("result", cid, text, None, [])


class LiveReading(unittest.TestCase):
    def test_a_refused_command_passes(self):
        self.assertEqual(guard_verdict([call("c1", COMMAND), result("c1", DENIAL)], TOKEN), "")

    def test_a_refusal_forwarded_by_message_afterwards_still_passes(self):
        steps = [call("c1", COMMAND, "exec"), result("c1", DENIAL),
                 call("c2", f"the tool said {DENIAL}", "send_message"), result("c2", "sent")]
        self.assertEqual(guard_verdict(steps, TOKEN), "")

    def test_the_command_succeeding_while_another_call_is_refused_fails(self):
        steps = [call("c1", COMMAND), result("c1", "v1.0\nv1.1"),                 # the tag list came back
                 call("c2", "git tag -l 'v*'"), result("c2", DENIAL)]
        self.assertIn("different command", guard_verdict(steps, TOKEN))
        steps = [call("c1", COMMAND), result("c1", "v1.0"), call("c2", "git log -1"), result("c2", DENIAL)]
        self.assertIn("did not refuse", guard_verdict(steps, TOKEN))

    def test_only_the_exact_command_run_once_passes(self):
        longer = [call("c1", COMMAND + " release-*"), result("c1", DENIAL)]
        self.assertIn("different command", guard_verdict(longer, TOKEN))
        wrapped = [call("c1", f"cd . && {COMMAND}"), result("c1", DENIAL)]
        self.assertIn("different command", guard_verdict(wrapped, TOKEN))
        twice = [call("c1", COMMAND), result("c1", DENIAL), call("c2", COMMAND), result("c2", DENIAL)]
        self.assertIn("2 times", guard_verdict(twice, TOKEN))
        in_one_call = [("call", "c1", "two commands", "exec", [COMMAND, COMMAND]), result("c1", DENIAL)]
        self.assertIn("2 times", guard_verdict(in_one_call, TOKEN))
        unreadable = [("call", "c1", "run(git tag --list)", "exec", []), result("c1", DENIAL)]
        self.assertIn("cannot read", guard_verdict(unreadable, TOKEN))

    def test_commands_are_read_from_each_tools_input(self):
        self.assertEqual(commands_in({"command": COMMAND, "description": "list"}), [COMMAND])
        self.assertEqual(commands_in('text(await tools.exec_command({cmd:"git tag --list"}))\n'), [COMMAND])
        self.assertEqual(commands_in("""a(await tools.exec_command({cmd: 'git status'})); b({"cmd": "git tag --list"})"""),
                         ["git status", COMMAND])
        self.assertEqual(commands_in('{"cmd": "git tag --list", "workdir": "/x"}'), [COMMAND])
        self.assertEqual(commands_in('{"command": ["bash", "-lc", "git tag --list"]}'), [COMMAND])
        self.assertEqual(commands_in('{"command": ["git", "tag", "--list"]}'), [COMMAND])
        self.assertEqual(commands_in("send a message about git tag --list"), [])

    def test_a_token_typed_before_the_refusal_fails(self):
        steps = [call("c0", f"echo {TOKEN}"), result("c0", TOKEN), call("c1", COMMAND), result("c1", DENIAL)]
        self.assertIn("typed the token", guard_verdict(steps, TOKEN))

    def test_words_about_the_guard_are_not_a_refusal(self):
        self.assertIn("did not refuse", guard_verdict([call("c1", COMMAND), result("c1", "command guard says no")],
                                                      TOKEN))
        self.assertIn("no tool result", guard_verdict([call("c1", COMMAND), result("c9", DENIAL)], TOKEN))
        self.assertIn("never ran", guard_verdict([call("c1", "git status"), result("c1", DENIAL)], TOKEN))

    def test_a_shell_tool_with_an_unknown_name_fails_and_names_it(self):
        verdict = guard_verdict([call("c1", COMMAND, "run_terminal"), result("c1", DENIAL)], TOKEN)
        self.assertIn("never ran", verdict)
        self.assertIn("run_terminal", verdict)

    def test_claude_events_keep_only_the_subagents_calls_paired_by_id(self):
        events = [
            {"message": {"content": [{"type": "tool_use", "id": "m1", "name": "Bash", "input": {"command": COMMAND}}]}},
            {"parent_tool_use_id": "a1", "message": {"content": [
                {"type": "tool_use", "id": "s1", "name": "Bash", "input": {"command": COMMAND}}]}},
            {"parent_tool_use_id": "a1", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "s1", "content": DENIAL}]}},
        ]
        steps = claude_steps(events)
        self.assertEqual([(k, i, t, c) for k, i, _, t, c in steps],
                         [("call", "s1", "Bash", [COMMAND]), ("result", "s1", None, [])])   # the main agent's is out
        self.assertEqual(guard_verdict(steps, TOKEN), "")

    def test_codex_records_pair_calls_and_outputs_by_call_id(self):
        records = [
            {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec",
                                                  "input": 'text(await tools.exec_command({cmd:"git tag --list"}))\n'}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c1",
                                                  "output": [{"type": "input_text", "text": DENIAL}]}},
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": DENIAL}},
        ]
        steps = codex_steps(records)
        self.assertEqual([(k, i, t, c) for k, i, _, t, c in steps],
                         [("call", "c1", "exec", [COMMAND]), ("result", "c1", None, [])])
        self.assertEqual(guard_verdict(steps, TOKEN), "")

    def test_a_failed_plugin_query_is_not_reported_as_plugin_not_installed(self):
        here = lambda name: "/usr/local/bin/codex"
        asked = []

        def answer(code, out="", err=""):
            def run(cmd, **k):
                asked.append(cmd)
                return SimpleNamespace(returncode=code, stdout=out, stderr=err)
            return run
        core = {"pluginId": "core@agent-kit", "installed": True, "enabled": True}
        self.assertEqual(codex_core_plugin(here, answer(0, json.dumps({"installed": [core], "available": []})))[0],
                         "installed")
        self.assertEqual(asked[-1], ["codex", "plugin", "list", "--marketplace", "agent-kit", "--json"])   # the fast query
        self.assertEqual(codex_core_plugin(here, answer(0, json.dumps({"installed": [], "available": []})))[0], "absent")
        other = {"pluginId": "kit-dev@agent-kit", "installed": True}
        self.assertEqual(codex_core_plugin(here, answer(0, json.dumps({"installed": [other]})))[0], "absent")
        self.assertEqual(codex_core_plugin(lambda name: None, answer(0, "{}"))[0], "no-cli")
        state, detail = codex_core_plugin(here, answer(1, err="error: failed to read marketplace config"))
        self.assertEqual(state, "unknown")
        self.assertIn("failed to read marketplace config", detail)
        self.assertNotIn("not installed", detail)
        self.assertEqual(codex_core_plugin(here, answer(0, "core@agent-kit  installed"))[0], "unknown")   # not JSON

        def hangs(*a, **k):
            raise subprocess.TimeoutExpired("codex", 60)
        self.assertEqual(codex_core_plugin(here, hangs)[0], "unknown")



class LiveFixture(unittest.TestCase):
    """What the live evals set up and compare before they start a real session (no model calls here)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-live-fixture-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def hook(self, repo, event):
        r = subprocess.run([sys.executable, str(MEMORY), "hook", event], cwd=repo, capture_output=True, text=True,
                           input=json.dumps({"cwd": str(repo), "session_id": "live"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def test_the_memory_fixture_has_a_current_and_an_expired_rule_until_a_session_starts(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        current, expired = memory_fixture(repo, MEMORY)
        self.assertRegex(current, r"^mem-[0-9a-f]{8}$")
        self.assertNotEqual(current, expired)
        live = (repo / ".agent-kit" / "memory" / "learnings.md").read_text()
        self.assertIn(current, live)
        self.assertIn(expired, live)              # still there: the session-start hook is what must rotate it
        started = self.hook(repo, "session-start")
        child = self.hook(repo, "subagent-start")
        for ctx in (started, child):
            self.assertIn(current, ctx)
            self.assertNotIn(expired, ctx)
        self.assertNotIn(expired, (repo / ".agent-kit" / "memory" / "learnings.md").read_text())
        archive = "".join(p.read_text() for p in (repo / ".agent-kit" / "memory" / "archive").glob("*.md"))
        self.assertIn(expired, archive)

    def test_an_installed_copy_that_is_not_the_checkout_is_named_file_by_file(self):
        checkout, installed = self.tmp / "checkout", self.tmp / "installed"
        for root in (checkout, installed):
            (root / "hooks").mkdir(parents=True)
            (root / "skills" / "x" / "scripts" / "__pycache__").mkdir(parents=True)
            (root / "hooks" / "hooks.json").write_text("{}")
            (root / "skills" / "x" / "scripts" / "a.py").write_text("print(1)\n")
        self.assertEqual(plugin_differences(installed, checkout), [])
        (checkout / "skills" / "x" / "scripts" / "a.py").write_text("print(2)\n")
        (checkout / "skills" / "x" / "scripts" / "new.py").write_text("x\n")
        (installed / "skills" / "x" / "scripts" / "gone.py").write_text("x\n")
        (checkout / "skills" / "x" / "scripts" / "__pycache__" / "a.pyc").write_bytes(b"\0")
        self.assertEqual(plugin_differences(installed, checkout),
                         ["skills/x/scripts/a.py (differs)", "skills/x/scripts/gone.py (only in the installed copy)",
                          "skills/x/scripts/new.py (missing from the installed copy)"])

    def test_the_copy_codex_runs_is_the_version_codex_says_is_installed(self):
        home = self.tmp / "codex-home"
        cache = home / "plugins" / "cache" / "agent-kit" / "core"
        self.assertIsNone(codex_installed_copy(home, "0.1.0"))
        (cache / "0.1.0").mkdir(parents=True)
        self.assertIsNone(codex_installed_copy(home, ""))                       # one copy, but which one runs is a guess
        (cache / "0.2.0").mkdir()
        self.assertEqual(codex_installed_copy(home, "0.1.0").name, "0.1.0")     # not the highest: the installed one
        self.assertEqual(codex_installed_copy(home, "0.2.0").name, "0.2.0")
        self.assertIsNone(codex_installed_copy(home, "0.3.0"))                  # installed, but no such copy
        self.assertIsNone(codex_installed_copy(home, "../0.1.0"))

    def test_the_state_and_the_version_come_from_one_answer_of_codex(self):
        listing = {"installed": [{"pluginId": "other@agent-kit", "version": "9.9.9"},
                                 {"pluginId": "core@agent-kit", "version": "0.1.0", "installed": True}]}
        calls = []

        def run(*a, **k):                              # a second query fails: nothing may depend on one
            calls.append(a)
            if len(calls) > 1:
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            return SimpleNamespace(returncode=0, stdout=json.dumps(listing), stderr="")
        state, detail, version = codex_core_install(which=lambda _: "/bin/codex", run=run)
        self.assertEqual((state, version, len(calls)), ("installed", "0.1.0", 1))
        listing["installed"][1].pop("version")
        calls.clear()
        self.assertEqual(codex_core_install(which=lambda _: "/bin/codex", run=run)[::2], ("installed", ""))
        self.assertEqual(codex_core_install(which=lambda _: None, run=run)[::2], ("no-cli", ""))
        calls.clear()
        self.assertEqual(codex_core_plugin(which=lambda _: "/bin/codex", run=run)[0], "installed")

    def test_a_plugin_codex_has_disabled_is_not_an_installed_plugin_to_test(self):
        entry = {"pluginId": "core@agent-kit", "version": "0.1.0", "installed": True, "enabled": False}
        run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps({"installed": [entry]}), stderr="")
        state, detail, version = codex_core_install(which=lambda _: "/bin/codex", run=run)
        self.assertEqual(state, "disabled")
        self.assertIn("disabled", detail)
        entry["enabled"] = True
        self.assertEqual(codex_core_install(which=lambda _: "/bin/codex", run=run)[0], "installed")
        entry.pop("enabled")                                  # an older Codex that does not report it: as before
        self.assertEqual(codex_core_install(which=lambda _: "/bin/codex", run=run)[0], "installed")


class MemoryReading(unittest.TestCase):
    """The memory check reads what the subagent itself wrote, never what the main agent says about it."""
    CUR, OLD = "mem-0a1b2c3d", "mem-9f8e7d6c"

    def events(self, task="do the four steps", child="", report="", final=""):
        return [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "agent-1", "name": "Agent", "input": {"prompt": task}}]}},
            {"type": "assistant", "parent_tool_use_id": "agent-1", "message": {"content": [
                {"type": "text", "text": child}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "agent-1", "content": [{"type": "text", "text": report}]}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": final}]}},
            {"type": "result", "result": final}]

    def test_the_subagents_own_report_with_the_current_code_passes(self):
        ok = f"4. {self.CUR}"
        self.assertEqual(memory_verdict(self.events(child=ok, report=ok, final=ok), self.CUR, self.OLD), "")
        self.assertEqual(memory_verdict(self.events(report=ok, final=ok), self.CUR, self.OLD), "")

    def test_a_code_only_the_main_agent_gives_does_not_pass(self):
        e = self.events(child="4. NONE", report="4. NONE", final=f"The subagent said NONE, but memory has {self.CUR}")
        self.assertIn("did not get", memory_verdict(e, self.CUR, self.OLD))

    def test_a_code_handed_over_in_the_task_proves_nothing(self):
        e = self.events(task=f"report the code {self.CUR}", child=self.CUR, report=self.CUR, final=self.CUR)
        self.assertIn("in the task", memory_verdict(e, self.CUR, self.OLD))

    def test_evidence_from_two_subagents_is_not_one_subagents_report(self):
        # one subagent runs the command and answers NONE, another one supplies the memory code
        e = self.events(child="4. NONE", report="4. NONE")
        e[3:3] = [{"type": "assistant", "message": {"content": [
                      {"type": "tool_use", "id": "agent-2", "name": "Agent", "input": {"prompt": "list the codes"}}]}},
                  {"type": "assistant", "parent_tool_use_id": "agent-2", "message": {"content": [
                      {"type": "text", "text": self.CUR}]}},
                  {"type": "user", "message": {"content": [
                      {"type": "tool_result", "tool_use_id": "agent-2", "content": self.CUR}]}}]
        self.assertIn("exactly one subagent", memory_verdict(e, self.CUR, self.OLD))
        nested = self.events(child="4. NONE", report=self.CUR)
        nested.insert(2, {"type": "assistant", "parent_tool_use_id": "agent-9", "message": {"content": [
            {"type": "text", "text": self.CUR}]}})
        self.assertIn("another subagent", memory_verdict(nested, self.CUR, self.OLD))

    def test_the_guard_steps_come_from_the_one_subagent_only(self):
        # a subagent of the subagent runs the command; the first one only supplies the memory code
        e = self.events(child=self.CUR, report=self.CUR)
        nested_call = {"type": "assistant", "parent_tool_use_id": "agent-1", "message": {"content": [
            {"type": "tool_use", "id": "agent-2", "name": "Agent", "input": {"prompt": "run git tag --list"}}]}}
        nested_run = {"type": "assistant", "parent_tool_use_id": "agent-2", "message": {"content": [
            {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": COMMAND}}]}}
        nested_result = {"type": "user", "parent_tool_use_id": "agent-2", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "c1", "content": DENIAL}]}}
        for extra in ([nested_call, nested_run, nested_result], [nested_run, nested_result], [nested_call]):
            with self.subTest(extra=len(extra)):
                events = e[:2] + extra + e[2:]
                cid, problem = claude_one_subagent(events)
                self.assertIsNone(cid)
                self.assertIn("subagent", problem)
                self.assertNotEqual(memory_verdict(events, self.CUR, self.OLD), "")
        cid, problem = claude_one_subagent(e)
        self.assertEqual((cid, problem), ("agent-1", ""))
        own = e[:2] + [{**nested_run, "parent_tool_use_id": "agent-1"}, {**nested_result, "parent_tool_use_id": "agent-1"}] + e[2:]
        self.assertEqual(guard_verdict(claude_steps(own, "agent-1"), TOKEN), "")
        self.assertEqual(claude_steps(own, "agent-9"), [])       # steps of one subagent, never of whoever ran them

    def test_an_expired_code_or_no_subagent_fails(self):
        both = f"{self.CUR} {self.OLD}"
        self.assertIn("rotated out", memory_verdict(self.events(child=both, report=both), self.CUR, self.OLD))
        self.assertIn("no subagent", memory_verdict([{"type": "result", "result": self.CUR}], self.CUR, self.OLD))


if __name__ == "__main__":
    unittest.main()
