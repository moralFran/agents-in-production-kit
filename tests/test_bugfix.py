"""bugfix.py: red before the fix, green after, test integrity, verifier rounds, with fake verifier CLIs."""
import json
import os
import shutil
import subprocess
import sys
import unittest

from helpers import KIT, PROFILE, RepoCase

BUGFIX = KIT / "plugins" / "core" / "skills" / "bug-fix" / "scripts" / "bugfix.py"
RED_TEST = 'import app\ndef test_refund():\n    assert app.refund(10) == 10, f"refund(10) returned {app.refund(10)}"\n'
BUG_MD = "\n".join(f"## {s}\n{s} text.\n" for s in ("Report", "Expected", "Actual", "Root cause", "Fix", "Test"))


def bug_report(reproduces=True, root_cause=True, regressions=(), concerns=(), preexisting=False):
    return {"test_reproduces_bug": reproduces, "test_evidence": "te", "root_cause_fixed": root_cause,
            "fix_evidence": "fe", "suite_failures_preexisting": preexisting, "regressions": list(regressions),
            "concerns": list(concerns), "tests_run": [{"command": "pytest -q test_refund.py", "result": "pass",
                                                       "notes": "ok"}], "summary": "summary"}


# What a Python 3.9 unittest run that found no test prints (exit 0), and what 3.12+ prints (exit 5)

# Output of the real runners (15/12/2026: pytest 9.1, unittest 3.9 and 3.15, jest, go, cargo, dart), cut to the lines
# that matter: the test was filtered out, skipped, or its file did not load or compile

# The command failed, some tests ran, and none of them failed


class BugFix(RepoCase):
    def bf(self, *args):
        return self.run_script(BUGFIX, *args)

    def red(self):
        self.write("test_refund.py", RED_TEST)
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py", "--title", "Refund sign")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run = sorted((self.repo / ".agent-kit" / "runs").glob("bugfix-*"))[-1]
        return r

    def fix(self):
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return total"))
        (self.run / "bug.md").write_text(BUG_MD)

    def test_red_is_proven_and_recorded(self):
        self.write(".agent-kit/notes.md", "untracked agent-kit file\n")
        r = self.red()
        self.assertNotIn(".agent-kit/notes.md", r.stdout)
        self.assertIn("fails before the fix", r.stdout)
        self.assertIn("AssertionError", (self.run / "red.txt").read_text())
        self.assertIn("test_refund.py", (self.run / "test.diff").read_text())
        self.assertNotIn(".agent-kit/runs", self.git("status", "--porcelain"))

    def test_a_full_suite_that_ran_no_test_is_not_a_passing_suite(self):
        """Review of 15/12, P1: a suite that ran no test was accepted. Nothing selected (pytest exits 5) and every
        case skipped (pytest exits 0) prove nothing."""
        self.write("test_slow.py", "import pytest\n@pytest.mark.skip(reason='slow')\ndef test_slow(): pass\n")
        for suite in ("pytest -q test_slow.py -k nothing_matches", "pytest -q test_slow.py"):
            with self.subTest(suite=suite):
                shutil.rmtree(self.repo / ".agent-kit" / "runs", ignore_errors=True)
                shutil.rmtree(self.capture / "round-1", ignore_errors=True)     # the fake verifier's notes of the last one
                (self.repo / "test_refund.py").unlink(missing_ok=True)
                self.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'", suite))
                self.red()
                self.fix()
                self.set_report(1, bug_report())
                r = self.bf("verify")
                self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
                self.assertIn("no reliable result", r.stdout)
                self.assertNotIn("Accepted", (self.run / "BUGFIX.md").read_text())
                self.git("checkout", "-q", "--", "app.py")


    def test_a_test_that_was_not_selected_or_did_not_load_is_not_red(self):
        """Sixth review, P1: real pytest, exit 5 and exit 2, were both recorded as red."""
        self.write("test_refund.py", RED_TEST)
        self.write("test_broken.py", "import module_that_does_not_exist_4711\n")
        for cmd, words in (("pytest -q test_refund.py -k nothing_matches", "selected no test"),
                           ("pytest -q test_broken.py", "interrupted")):
            with self.subTest(cmd):
                r = self.bf("start", "--host", "claude", "--test-cmd", cmd)
                self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
                self.assertIn(words, r.stderr)

    def test_a_command_that_fails_while_every_test_that_ran_passed_is_not_red(self):
        """A file that does not load, or a fixture that does not exist, is an error, not a failed test: no red."""
        self.write("test_ok.py", "def test_ok(): pass\n")
        self.write("test_broken.py", "import module_that_does_not_exist_4711\n")
        self.write("test_fixture.py", "def test_new(ledger): assert False\n")
        for cmd in ("pytest -q --continue-on-collection-errors test_ok.py test_broken.py", "pytest -q test_ok.py test_fixture.py"):
            with self.subTest(cmd):
                r = self.bf("start", "--host", "claude", "--test-cmd", cmd)
                self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
                self.assertIn("no test failed", r.stderr)

    def pytest_env(self):
        self.env.pop("PYTEST_ADDOPTS", None)
        self.env.pop("PYTEST_PLUGINS", None)
        self.env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1")

    @unittest.skipUnless(shutil.which("pytest"), "needs the pytest CLI")
    def test_partial_fix_cannot_turn_green_when_only_the_last_test_passes(self):
        self.pytest_env()
        self.write("test_refund.py", "import app\ndef test_amt(): assert app.refund(10) == 10\n"
                   "def test_other(): assert app.refund(20) == 20\n")
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py::test_amt; pytest -q test_refund.py::test_other")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)                # `;` drops the first exit code: refused at once
        self.assertIn("(shell-operator)", r.stderr)
        cmd = "pytest -q test_refund.py::test_amt && pytest -q test_refund.py::test_other"
        r = self.bf("start", "--host", "claude", "--test-cmd", cmd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.run = next((self.repo / ".agent-kit/runs").glob("bugfix-*"))
        self.write("app.py", "def refund(total): return 20\n")
        (self.run / "bug.md").write_text(BUG_MD)
        self.set_report(1, bug_report())
        r = self.bf("verify")
        green = (self.run / "green.txt").read_text()
        self.assertIn("1 failed", green)                                     # `&&` stops at the first failure
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertNotIn("green confirmed", r.stdout)
        self.assertEqual(json.loads((self.run / "state.json").read_text())["round"], 0)
        self.assertFalse((self.capture / "round-1").exists())
        self.write("app.py", "def refund(total): return total\n")
        self.assertEqual(self.bf("verify").returncode, 0)

    def test_a_suite_the_kit_would_refuse_stops_start_and_fails_doctor(self):
        """A suite joined by `;` could hide a failure: start refuses before anything runs, and doctor fails."""
        self.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'",
                                                  "python3 -c 'raise SystemExit(1)'; python3 -c 'print(42)'"))
        self.write("test_refund.py", RED_TEST)
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("test plan refused at step 1 (shell-operator)", r.stderr)
        self.assertFalse((self.repo / ".agent-kit" / "runs").exists() and list((self.repo / ".agent-kit/runs").glob("bugfix-*")))
        doctor = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertEqual(doctor.returncode, 1, doctor.stdout)
        self.assertIn("(shell-operator)", doctor.stdout)


    def test_a_reproducing_test_that_ran_no_test_is_not_red(self):
        self.write("test_refund.py", "import pytest\n@pytest.mark.skip(reason='later')\ndef test_refund(): assert False\n")
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py")
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("ran no test", r.stderr)

    def test_a_reproducer_the_kit_cannot_read_is_refused_before_it_runs(self):
        """This version reads pytest only: a script, unittest or another runner cannot prove red or green."""
        self.write("test_refund.py", "from pathlib import Path\nPath('ran').touch()\nimport app\nassert app.refund(10) == 10\n")
        for cmd in ("python3 test_refund.py", "python3 -m unittest test_refund", "make test"):
            with self.subTest(cmd):
                r = self.bf("start", "--host", "claude", "--test-cmd", cmd)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("(no-adapter)", r.stderr)
                self.assertFalse((self.repo / "ran").exists())

    def test_a_test_with_a_non_ascii_name_must_not_change_after_red(self):
        self.write("teste_café.py", RED_TEST)
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q teste_café.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run = sorted((self.repo / ".agent-kit" / "runs").glob("bugfix-*"))[-1]
        self.assertIn("teste_café.py", json.loads((self.run / "state.json").read_text())["red_files"])
        self.fix()
        self.write("teste_café.py", "import app\ndef test_refund():\n    assert True\n")
        r = self.bf("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("teste_café.py", r.stderr)

    def test_a_test_that_passes_without_the_fix_is_refused(self):
        self.write("test_refund.py", "import app\ndef test_refund():\n    assert app.refund(10) == -10\n")
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py")
        self.assertEqual(r.returncode, 5)
        self.assertIn("does not reproduce", r.stderr)

    def start_in_process(self, test_cmd, run_isolated):
        """bugfix.start() in this process, with the isolated runner replaced: a timeout without waiting for one."""
        import argparse, importlib.util, os, sys
        from unittest import mock
        spec = importlib.util.spec_from_file_location("bugfix_under_test", BUGFIX)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(mod.xv, "run_isolated", run_isolated), \
                mock.patch.object(sys, "stderr", new_callable=__import__("io").StringIO) as err:
            with self.assertRaises(SystemExit) as stop:
                mod.start(argparse.Namespace(host="claude", test_cmd=test_cmd, title="Hang"))
        return stop.exception.code, err.getvalue(), mod

    def test_a_test_that_times_out_is_not_a_reproduced_bug(self):
        # exit 124 from the runner's own timeout used to be recorded as red: a stalled test, no failing assertion
        self.write("test_refund.py", RED_TEST)
        import sys
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import xvendor as xv
        code, err, mod = self.start_in_process(
            "pytest -q test_refund.py", lambda *a, **k: (xv.TimedOut(124), "timed out after 300 s"))
        self.assertEqual(code, 6, err)
        self.assertIn("did not finish", err)
        self.assertEqual(list((self.repo / ".agent-kit" / "runs").glob("bugfix-*")), [])       # no run, no red.txt

    def test_the_runner_marks_its_own_timeout(self):
        import sys
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import xvendor as xv
        code, out = xv.run_shell("sleep 5", self.repo, 0.2)
        self.assertTrue(xv.timed_out(code))
        self.assertEqual(code, 124)
        code, out = xv.run_shell("exit 124", self.repo, 30)
        self.assertFalse(xv.timed_out(code))

    def test_a_test_command_that_cannot_run_is_not_a_reproduced_bug(self):
        self.write("test_refund.py", RED_TEST)
        plan = json.dumps({"v": 1, "steps": [{"run": ["python", "-m", "pytest", "-q", "test_refund.py"],
                                              "python": "no-such-venv/bin/python", "evidence": "pytest"}]})
        r = self.bf("start", "--host", "claude", "--test-step-json", plan)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("could not be run", r.stderr)
        self.assertEqual(list((self.repo / ".agent-kit" / "runs").glob("bugfix-*")), [])

    def test_files_the_tests_write_are_not_the_verifiers(self):
        # the focused test and the suite used to run in the copy handed to the verifier: what they wrote landed in
        # round-N.verifier-files.patch as if the verifier had written it
        leftover = 'import pathlib\npathlib.Path("untracked-result.txt").write_text("made by the test")\n'
        self.write(".agent-kit/project.md", (self.repo / ".agent-kit/project.md").read_text()
                   .replace("python3 -c 'print(42)'", "python3 -c 'open(\\\"suite-result.txt\\\", \\\"w\\\").write(\\\"s\\\")'"))
        self.git("commit", "-q", "-am", "a suite that leaves a file")
        self.write("test_refund.py", leftover + RED_TEST)
        r = self.bf("start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py", "--title", "Refund sign")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run = sorted((self.repo / ".agent-kit" / "runs").glob("bugfix-*"))[-1]
        self.fix()
        self.set_report(1, bug_report())
        r = self.bf("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(exit 0)", (self.run / "suite.txt").read_text())
        self.assertFalse((self.run / "round-1.verifier-files.patch").exists(),
                         "files written by the tests were attributed to the verifier")
        self.env["FAKE_WRITE_FILE"] = "1"
        self.write("app.py", (self.repo / "app.py").read_text() + "\n# second pass\n")
        self.set_report(2, bug_report())
        r = self.bf("verify")
        patch = (self.run / "round-2.verifier-files.patch").read_text()
        self.assertIn("test_from_verifier.py", patch)
        self.assertNotIn("untracked-result.txt", patch)
        self.assertNotIn("suite-result.txt", patch)

    def test_start_needs_a_change(self):
        r = self.bf("start", "--host", "claude", "--test-cmd", "true")
        self.assertEqual(r.returncode, 2)

    def test_happy_path(self):
        self.red()
        self.fix()
        self.set_report(1, bug_report())
        r = self.bf("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = self.capture / "round-1"
        for name in ("bug.md", "red.txt", "green.txt", "test.diff", "fix.diff", "suite.txt", "project.md",
                     "unslop.md"):
            self.assertTrue((seen / name).exists(), name)
        self.assertIn("return total", (seen / "fix.diff").read_text())
        self.assertIn("Accepted", (self.run / "BUGFIX.md").read_text())

    def test_incomplete_bug_md(self):
        self.red()
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return total"))
        r = self.bf("verify")
        self.assertEqual(r.returncode, 2)
        self.assertIn("## Report", r.stderr)

    def test_nothing_changed(self):
        self.red()
        (self.run / "bug.md").write_text(BUG_MD)
        r = self.bf("verify")
        self.assertEqual(r.returncode, 2)
        self.assertIn("nothing changed", r.stderr)

    def test_the_users_git_directory_is_never_written(self):
        self.write("test_refund.py", RED_TEST)
        before = self.git_dir_state()
        self.red()
        self.fix()
        self.set_report(1, bug_report())
        self.assertEqual(self.bf("verify").returncode, 0)
        self.assertEqual(self.git_dir_state(), before)

    def test_the_test_must_not_change_after_red(self):
        self.red()
        self.fix()
        self.write("test_refund.py", "import app\nassert True\n")
        r = self.bf("verify")
        self.assertEqual(r.returncode, 2)
        self.assertIn("test_refund.py", r.stderr)

    def test_still_red_uses_no_round_and_no_verifier(self):
        self.red()
        self.write("other.py", "X = 1\n")
        (self.run / "bug.md").write_text(BUG_MD)
        r = self.bf("verify")
        self.assertEqual(r.returncode, 10)
        self.assertIn("still fails", r.stdout)
        self.assertEqual(json.loads((self.run / "state.json").read_text())["round"], 0)
        self.assertFalse((self.capture / "round-1").exists())

    def test_disagreement_then_human_gate_then_limit(self):
        self.red()
        self.fix()
        for n in (1, 2, 3):
            self.set_report(n, bug_report(reproduces=False))
        self.assertEqual(self.bf("verify").returncode, 10)
        self.assertEqual(self.bf("verify").returncode, 10)
        r = self.bf("verify")
        self.assertEqual(r.returncode, 20)
        self.assertTrue((self.run / "HUMAN-GATE.md").exists())
        self.assertEqual(self.bf("verify").returncode, 4)

    def test_open_items(self):
        self.red()
        self.fix()
        self.set_report(1, bug_report(root_cause=False, regressions=[{"title": "r", "location": "app.py:1",
                                                                       "evidence": "e"}],
                                      concerns=[{"priority": "P1", "title": "races", "evidence": "e"},
                                                {"priority": "P3", "title": "naming", "evidence": "e"}]))
        r = self.bf("verify")
        self.assertEqual(r.returncode, 10)
        for text in ("root cause", "regression: r", "P1 concern: races"):
            self.assertIn(text, r.stdout)
        self.assertNotIn("naming", r.stdout)

    def test_failing_suite_counts_unless_preexisting(self):
        """A pytest failure in the suite may be waived as pre-existing; a failed step the kit cannot certify may not."""
        self.write("test_old.py", "def test_old_bug(): assert False\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "an old failing test")
        for suite, waived in (("pytest -q test_old.py", 0), ("python3 -c 'raise SystemExit(1)'", 10)):
            with self.subTest(suite=suite):
                shutil.rmtree(self.repo / ".agent-kit" / "runs", ignore_errors=True)
                shutil.rmtree(self.capture, ignore_errors=True)
                self.capture.mkdir()
                (self.repo / "test_refund.py").unlink(missing_ok=True)
                self.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'", suite))
                self.red()
                self.fix()
                self.set_report(1, bug_report())
                r = self.bf("verify")
                self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
                self.assertIn("full suite fails", r.stdout)
                self.set_report(2, bug_report(preexisting=True))
                self.assertEqual(self.bf("verify").returncode, waived)
                self.git("checkout", "-q", "--", "app.py")

    @unittest.skipUnless(shutil.which("make"), "needs make")
    def test_a_suite_that_fails_before_its_tests_cannot_be_waived(self):
        """Review D, P1: a suite run through a wrapper that loaded no test was waived as failures from before."""
        self.write("Makefile", "check:\n\t@python3 -c 'from app import gone'\n")
        self.write(".agent-kit/project.md", (self.repo / ".agent-kit/project.md").read_text()
                   .replace("python3 -c 'print(42)'", "make check"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "suite through make")
        self.red()
        self.fix()
        self.set_report(1, bug_report(preexisting=True))
        r = self.bf("verify")
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertIn("cannot certify", r.stdout)


if __name__ == "__main__":
    unittest.main()
