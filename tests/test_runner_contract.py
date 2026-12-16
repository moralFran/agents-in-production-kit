"""Test bodies record what ran, independently of the kit. Since D1 the kit runs steps without a shell: a command with
shell logic (`||`, `;`, `|`, `>`) is refused before anything runs, whichever test fails; steps joined by `&&` run the
same tests as bash, with the same exit status, and are judged by each step's JUnit report."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import KIT, PROFILE, RepoCase
from test_bugfix import BUGFIX, BUG_MD, bug_report

sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
import testrun  # noqa: E402
import xvendor as xv  # noqa: E402


def kit_run(cmd, work, env):
    """(exit status, what the kit says, the suite state) of a legacy command run by the kit in `work`."""
    try:
        plan = testrun.convert_command(cmd)
    except testrun.Refused as e:
        return 2, str(e), "refused"
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        run = xv.run_plan(plan, work, 30, {"isolate_commands": False, "timeout_minutes": 1})
    finally:
        os.environ.clear()
        os.environ.update(old)
    return run.code, run.transcript(), xv.suite_verdict(run)[0]


TESTS = """from pathlib import Path
from app import refund

def record(name):
    with Path("calls").open("a") as stream:
        print(name, file=stream)

def test_amount():
    record("amount")
    assert refund(10) == 10

def test_sign():
    record("sign")
    assert refund(10) > 0
"""
AMOUNT = "test_refund.py::test_amount"
SIGN = "test_refund.py::test_sign"
# A retry after a hidden failure: the shell exits 0 although test_amount failed
HIDDEN = f"PYTHONPATH=. pytest -q --junitxml=own.xml {AMOUNT} >first.log || pytest -q -k test_sign"


@unittest.skipUnless(shutil.which("bash") and shutil.which("pytest"), "needs bash and pytest")
class RunnerContract(RepoCase):
    def setUp(self):
        super().setUp()
        for key in list(self.env):
            if key.startswith("PYTEST_") or key == "PYTHONPATH":
                self.env.pop(key)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def test_shell_and_kit_run_the_same_tests(self):
        # A partial fix makes the sign right while the amount is still wrong.
        # Without the observer the kit needs distinct module names to identify a skipped retry.
        for launcher, fallback in (("pytest", AMOUNT), ("PYTHONPATH=. pytest", "test_retry.py::test_amount")):
            for redirect in (">first.log", "| cat >first.log"):
                for first, retry, expected in ((AMOUNT, SIGN, ["amount", "sign"]), (SIGN, fallback, ["sign"])):
                    cmd = f"{launcher} -q {first} {redirect} || {launcher} -q {retry}"
                    with self.subTest(command=cmd):
                        self.compare(cmd, expected)
                    joined = f"{launcher} -q {first} && {launcher} -q {retry}"    # `&&`: run like bash
                    with self.subTest(command=joined):
                        self.compare(joined, ["amount"] if first == AMOUNT else ["sign", "amount"])

    def compare(self, cmd, expected):
        # Fresh directories prevent a stale marker or report from satisfying either check.
        for mode in ("bash", "kit"):
            work = Path(tempfile.mkdtemp(prefix=mode, dir=self.tmp))
            (work / "test_refund.py").write_text(TESTS)
            (work / "test_retry.py").write_text("from test_refund import test_amount\n")
            (work / "app.py").write_text("def refund(total): return 1\n")
            if mode == "bash":
                plain = subprocess.run(["bash", "-o", "pipefail", "-c", cmd], cwd=work,
                                       env=self.env, timeout=30, text=True, capture_output=True)
                calls = (work / "calls").read_text().splitlines()
                self.assertEqual(calls, expected, mode)
                continue
            code, out, state = kit_run(cmd, work, self.env)
            if "||" in cmd:                       # `||` can lose either failure: refused before anything runs
                self.assertEqual((code, (work / "calls").exists(), state), (2, False, "refused"), out)
                self.assertIn("test plan refused at step 1 (", out)
                continue
            self.assertEqual((code, (work / "calls").read_text().splitlines()), (plain.returncode, expected), out)
            self.assertEqual(state, "fails", out)           # the amount fails in both orders, and the report shows it

    def test_a_command_that_keeps_every_failure_is_judged_on_its_result(self):
        for cmd, code, state in ((f"pytest -q {SIGN} && pytest -q {SIGN}", 0, "passes"),
                                 (f"pytest -q {AMOUNT} && pytest -q {SIGN}", 1, "fails"),
                                 (f"pytest -q {SIGN} | tee log", 2, "refused"), (f"pytest -q {AMOUNT} | tee log", 2, "refused")):
            with self.subTest(cmd=cmd):
                work = Path(tempfile.mkdtemp(dir=self.tmp))
                (work / "test_refund.py").write_text(TESTS)
                (work / "app.py").write_text("def refund(total): return 1\n")
                got, out, st = kit_run(cmd, work, self.env)
                self.assertEqual((got, st), (code, state), out)

    def doctor(self, cmd, expected):
        self.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'", cmd))
        self.write("app.py", "def refund(total): return 1\n")
        self.write("test_refund.py", TESTS)
        result = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertIn(("[FAIL]" if expected else "[ok  ]") + " test_command", result.stdout)
        self.assertNotIn("could not be prepared", result.stdout)

    def test_doctor_rejects_a_missing_report_before_a_retry(self):
        self.doctor(f"env -u PYTHONPATH pytest -q --junitxml=own.xml {AMOUNT} >first.log || pytest -q {SIGN}", 1)

    def test_doctor_accepts_a_pass_after_harmless_steps(self):
        self.doctor(f"cd . && export CI=1 && PYTHONPATH=. pytest -q {SIGN}", 0)

    def test_doctor_refuses_a_retry_even_when_the_first_run_passes(self):
        self.doctor(f'pytest -q {SIGN} || pytest -v {SIGN}', 1)

    def test_partial_fix_stops_before_the_verifier(self):
        self.write("test_refund.py", TESTS)
        refused = self.run_script(BUGFIX, "start", "--host", "claude", "--test-cmd", HIDDEN)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)            # refused before anything runs
        self.assertIn("test plan refused at step 1 (", refused.stderr)
        red = self.run_script(BUGFIX, "start", "--host", "claude", "--test-cmd", "pytest -q test_refund.py")
        self.assertEqual(red.returncode, 0, red.stdout + red.stderr)
        run, = (self.repo / ".agent-kit/runs").glob("bugfix-*")
        self.assertIn("FAILED test_refund.py::test_sign", (run / "red.txt").read_text())
        self.write("app.py", "def refund(total): return 1\n")                             # the sign is right, the amount is not
        (run / "bug.md").write_text(BUG_MD)
        self.set_report(1, bug_report())
        check = self.run_script(BUGFIX, "verify")
        self.assertEqual(check.returncode, 10, check.stdout + check.stderr)
        self.assertIn("1 failed, 1 passed", (run / "green.txt").read_text())
        self.assertEqual(json.loads((run / "state.json").read_text())["round"], 0)
        self.assertFalse((self.capture / "round-1").exists())
