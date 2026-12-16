"""bug-fix with a runner the kit cannot read: the kit runs the command, the verifier reads both outputs
(docs/specs/2026-12-16-bugfix-any-runner.md). Real node and unittest, fake verifier."""
import json
import shutil
import unittest

from helpers import PROFILE, RepoCase
from test_bugfix import BUG_MD, BUGFIX, bug_report

READ = "--verifier-reads-output"
LABEL = "read by the verifier, not proven by the kit"
UNIT = ("import unittest, app\nclass Refund(unittest.TestCase):\n    def test_refund(self):\n"
        "        self.assertEqual(app.refund(10), 10)\n")
NODE = ("const test=require('node:test');\nconst assert=require('node:assert/strict');\n"
        "const {refund}=require('./cart.cjs');\ntest('refund keeps the sign',()=>assert.equal(refund(10),10));\n")
GOOD = "def refund(total):\n    return total\n"
UNITTEST = "python3 -m unittest test_refund"


def answers(**change):
    return {**bug_report(), "failed_test": "test_refund", "failed_test_file": "test_refund.py", "failed_before": True,
            "passed_after": True, "output_evidence": "red.txt: FAIL test_refund, 10 != -10; green.txt: Ran 1 test, OK", **change}


class AnyRunner(RepoCase):
    def project(self, files, commit=False):
        self.replace_base_profile(PROFILE.replace("test_command: \"python3 -c 'print(42)'\"\n", ""))
        for name, text in files.items():
            self.write(name, text)
        if commit:
            self.git("add", "-A")
            self.git("commit", "-qm", "committed tests")

    def start(self, cmd=UNITTEST, *more):
        return self.run_script(BUGFIX, "start", "--host", "claude", "--test-cmd", cmd, *more)

    def red(self, cmd=UNITTEST):
        r = self.start(cmd, READ)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(LABEL, r.stdout)
        run, = (self.repo / ".agent-kit/runs").glob("bugfix-*")
        (run / "bug.md").write_text(BUG_MD)
        return run

    def verify(self, run, rep):
        self.set_report(1, rep)
        r = self.run_script(BUGFIX, "verify")
        st = json.loads((run / "state.json").read_text())
        return r, (r.returncode, st["status"], st["round"])

    def test_a_runner_the_kit_cannot_read_needs_the_option(self):
        """AC-1."""
        self.project({"test_refund.py": UNIT})
        r = self.start()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("(no-adapter)", r.stderr)
        self.assertIn(READ, r.stderr)
        self.assertFalse(list((self.repo / ".agent-kit/runs").glob("bugfix-*")))

    def test_a_fix_the_verifier_confirms_is_accepted_with_the_label(self):
        """AC-2, unittest: the verifier gets both outputs and the questions, and the result says who read it."""
        self.project({"test_refund.py": UNIT})
        run = self.red()
        self.write("app.py", GOOD)
        r, got = self.verify(run, answers())
        self.assertEqual(got, (0, "accepted", 1), r.stdout + r.stderr)
        self.assertIn(LABEL, r.stdout)
        report = (run / "BUGFIX.md").read_text()
        self.assertIn(LABEL, report)
        self.assertIn("test_refund", report)
        seen = self.capture / "round-1"
        self.assertIn("AssertionError: -10 != 10", (seen / "red.txt").read_text())
        self.assertIn("Ran 1 test", (seen / "green.txt").read_text())

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_node(self):
        """AC-2, another language."""
        self.project({"cart.cjs": "exports.refund=x=>-x;\n"}, commit=True)
        self.write("cart.test.cjs", NODE)
        run = self.red("node --test cart.test.cjs")
        self.write("cart.cjs", "exports.refund=x=>x;\n")
        r, got = self.verify(run, answers(failed_test="refund keeps the sign", failed_test_file="cart.test.cjs:4"))
        self.assertEqual(got, (0, "accepted", 1), r.stdout + r.stderr)
        self.assertIn("refund keeps the sign", (self.capture / "round-1" / "red.txt").read_text())

    def test_a_no_or_an_empty_answer_is_an_open_item(self):
        """AC-3."""
        for change, words in (({"failed_before": False}, "did not fail"), ({"passed_after": False}, "did not run and pass"),
                              ({"failed_test": " "}, "could not name"), ({"failed_test_file": ""}, "could not name"),
                              ({"failed_test_file": "tests/nowhere.py"}, "not in the repository")):
            with self.subTest(change=change):
                case = AnyRunner()
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.project({"test_refund.py": UNIT})
                run = case.red()
                case.write("app.py", GOOD)
                r, got = case.verify(run, answers(**change))
                self.assertEqual(got, (10, "work", 1), r.stdout + r.stderr)
                self.assertIn(words, r.stdout)
                self.assertNotIn("Accepted", (run / "BUGFIX.md").read_text())

    def test_a_missing_answer_is_no_report(self):
        """AC-3: a report without the answers uses no round and accepts nothing."""
        self.project({"test_refund.py": UNIT})
        run = self.red()
        self.write("app.py", GOOD)
        r, got = self.verify(run, bug_report())
        self.assertEqual(got, (2, "red", 0), r.stdout + r.stderr)

    def test_what_is_not_red(self):
        """AC-4."""
        self.project({"test_refund.py": UNIT.replace("10), 10", "10), -10")})
        for cmd, code in ((UNITTEST, 5), ("no-such-runner-4711 test_refund.py", 6)):
            with self.subTest(cmd=cmd):
                r = self.start(cmd, READ)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertFalse(list((self.repo / ".agent-kit/runs").glob("bugfix-*")))

    def test_a_command_that_still_fails_uses_no_round(self):
        self.project({"test_refund.py": UNIT})
        run = self.red()
        self.write("app.py", "def refund(total):\n    return 1\n")
        r, got = self.verify(run, answers())
        self.assertEqual(got, (10, "red", 0), r.stdout + r.stderr)

    def test_the_file_the_verifier_names_may_not_have_changed(self):
        """AC-5: a test that was already committed, bent after it failed. The new file of the red state is another one."""
        self.project({"test_refund.py": UNIT}, commit=True)
        self.write("notes.txt", "the case from the report\n")
        run = self.red()
        self.write("test_refund.py", UNIT.replace("10), 10", "10), -10"))
        r, got = self.verify(run, answers())
        self.assertEqual(got, (10, "work", 1), r.stdout + r.stderr)
        self.assertIn("test_refund.py changed after the test was shown failing", r.stdout)

    def test_a_removed_or_moved_test_is_not_hidden_by_a_namesake(self):
        """AC-5, independent review P1: the failing test is removed, and another file with its name passes."""
        for how in ("remove", "move", "fix"):
            with self.subTest(how=how):
                case = AnyRunner()
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.project({"test_refund.py": UNIT, "archive/__init__.py": "",
                              "archive/test_refund.py": UNIT.replace("10), 10", "0), 0")}, commit=True)
                case.write("notes.txt", "the case from the report\n")
                run = case.red("python3 -m unittest discover -v")
                if how == "fix":
                    case.write("app.py", GOOD)
                elif how == "remove":
                    (case.repo / "test_refund.py").unlink()
                else:
                    (case.repo / "test_refund.py").rename(case.repo / "old_refund.py")
                r, got = case.verify(run, answers())
                self.assertEqual(got, (0, "accepted", 1) if how == "fix" else (10, "work", 1), r.stdout + r.stderr)
                self.assertEqual("test_refund.py changed after" in r.stdout, how != "fix", r.stdout)

    def test_the_report_and_status_say_only_what_is_known(self):
        self.project({"test_refund.py": UNIT})
        run = self.red()
        self.write("app.py", GOOD)
        r, got = self.verify(run, answers(failed_test="", failed_test_file="", failed_before=False, passed_after=False))
        self.assertEqual(got, (10, "work", 1), r.stdout + r.stderr)
        report = (run / "BUGFIX.md").read_text()
        self.assertNotIn("passes after (green.txt)", report)
        self.assertIn("none named", report)
        self.assertIn(LABEL, self.run_script(BUGFIX, "status").stdout)

    def test_a_new_test_may_not_change(self):
        self.project({"test_refund.py": UNIT})
        run = self.red()
        self.write("app.py", GOOD)
        self.write("test_refund.py", UNIT + "# changed\n")
        r, got = self.verify(run, answers())
        self.assertEqual(got, (2, "red", 0), r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("pytest"), "needs the pytest CLI")
    def test_pytest_keeps_its_automatic_proof(self):
        """AC-6: the option is refused, and without it nothing changed."""
        self.project({"test_refund.py": "import app\ndef test_refund(): assert app.refund(10) == 10\n"})
        r = self.start("pytest -q test_refund.py", READ)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("automatic proof", r.stderr)
        plan = json.dumps({"v": 1, "steps": [{"run": ["pytest", "-q", "test_refund.py"], "evidence": "exit"}]})
        for more in ((READ,), ()):                          # declared as `exit`, it is still pytest (review P1)
            r = self.run_script(BUGFIX, "start", "--host", "claude", "--test-step-json", plan, *more)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn('"evidence": "pytest"' if more else "declare it with evidence `pytest`", r.stderr)
            self.assertFalse(list((self.repo / ".agent-kit/runs").glob("bugfix-*")))
        r = self.start("pytest -q test_refund.py")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(LABEL, r.stdout)


if __name__ == "__main__":
    unittest.main()
