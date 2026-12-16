"""D1 migration controls, frozen by the reviewer under R-10 and AC-8.

Run from a kit snapshot. All projects, event traces and fake verifiers are temporary.
These fixtures turn off isolation to read evidence from outside the disposable copies.
"""
import json
import shutil
import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path.cwd() / "tests"), str(Path.cwd() / "plugins/core/lib")]
import test_bugfix as bf
from helpers import PROFILE

AMOUNT = "import app\ndef test_amount():\n    assert app.refund(10) == 10\n"
SIGN = "import app\ndef test_sign():\n    assert app.refund(10) > 0\n"
SKIP = ("import pytest, app\n@pytest.mark.skipif(getattr(app, 'DISABLED', False), reason='unavailable')\n"
        "def test_amount():\n    assert app.refund(10) == 10\n")
FIX = "def refund(total): return total\n"
PARTIAL = "def refund(total): return 1\n"
TRACE = """import os
from pathlib import Path
def record(event):
    with open(os.environ["D1_TEST_TRACE"], "a") as trace:
        print(event, file=trace)
"""
SETUP = TRACE + "record('setup')\n"
PREPARE = SETUP + """p = Path(os.environ['TMPDIR']) / 'case-amount'
with p.open('x') as f:
    f.write('10')
Path('next-amount').write_text('10')
"""
FIRST = TRACE + """def test_first():
    p = Path(os.environ['TMPDIR']) / 'case-amount'
    record('first ' + p.read_text())
    assert p.read_text() == Path('next-amount').read_text() == '10'
    Path('next-amount').write_text('1')
"""
OBSERVED = TRACE + """import app
def test_amount():
    amount = int(os.environ['AMOUNT'])
    case = int((Path(os.environ['TMPDIR']) / 'case-amount').read_text())
    changed = Path('next-amount').read_text()
    record(f'amount {amount} {case} {changed}')
    assert changed == '1' and amount == case == 10
    assert app.refund(amount) == amount
"""
TAP = """const {test}=require('node:test');
const assert=require('node:assert/strict');
const app=require('./app.cjs');
const log=s=>require('node:fs').appendFileSync(process.env.D1_TEST_TRACE,s+'\\n');
log('node');
test('amount',{skip:app.disabled},()=>{log('body');assert.equal(app.refund(10),10)});
"""


def plan(*steps):
    return json.dumps({"v": 1, "steps": list(steps)}, separators=(",", ":"))


def traced(body, event):
    head, last = body.split("    assert ", 1)
    return TRACE + head + f"    record('{event}')\n    assert " + last


class Migrations(unittest.TestCase):
    def project(self, suite="pytest -q test_amount.py", steps=None, setup=None):
        b = bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        b.trace = b.tmp / "events"
        b.env["D1_TEST_TRACE"] = str(b.trace)
        scratch = b.tmp / "private"
        scratch.mkdir()
        b.env["TMPDIR"] = str(scratch)
        line = "test_command: " + json.dumps(suite) if steps is None else "test_steps: '" + steps + "'"
        if setup:
            line += '\nsetup_command: "python3 setup_probe.py"'
        text = "\n".join(line if x.startswith("test_command:") else x for x in PROFILE.splitlines()) + "\n"
        self.assertIn(line, text)
        text = text.replace("language: en", "language: en\nisolate_commands: false")
        b.replace_base_profile(text)
        if setup:
            b.write("setup_probe.py", setup)
        return b

    def events(self, b, *expected):
        self.assertEqual(b.trace.read_text().splitlines() if b.trace.exists() else [], list(expected))

    def start(self, b, cmd="pytest -q test_amount.py", steps=None, preexisting=False):
        args = ("--test-cmd", cmd) if steps is None else ("--test-step-json", steps)
        r = b.bf("start", "--host", "claude", *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dirs = list((b.repo / ".agent-kit/runs").glob("bugfix-*"))
        self.assertEqual(len(dirs), 1)
        d = dirs[0]
        (d / "bug.md").write_text(bf.BUG_MD)
        b.set_report(1, bf.bug_report(preexisting=preexisting))
        return d

    def verify(self, b, d):
        v = b.bf("verify")
        st = json.loads((d / "state.json").read_text())
        return v, (v.returncode, st["status"], st["round"])

    def refused(self, b, cmd, code, doctor=False):
        if doctor:
            r = b.pr("doctor", "--host", "claude", "--run-tests")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        else:
            r = b.bf("start", "--host", "claude", "--test-cmd", cmd)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"test plan refused at step 1 ({code})", r.stdout + r.stderr)
        self.assertFalse(list((b.repo / ".agent-kit/runs").glob("bugfix-*")))
        self.events(b)

    def invalid(self, cmd, code, suite=False):
        with self.subTest(cmd=cmd):
            b = self.project(suite=cmd, setup=SETUP)
            b.write("test_amount.py", traced(AMOUNT, "amount"))
            b.write("test_sign.py", traced(SIGN, "sign"))
            self.refused(b, cmd, code, doctor=True)
            self.refused(b, "pytest -q test_sign.py" if suite else cmd, code)

    def test_S1_S2_refused(self):
        for var in ("TMPDIR", "PWD"):
            self.invalid('export CASE_DIR="$' + var + '" && printf 10 > "$CASE_DIR/case-amount" && pytest -qs test_amount.py',
                         "variable")
        for name in ("next-amount", "other-amount"):
            self.invalid(f"source env.sh && printf 1 > {name} && pytest -qs test_amount.py", "shell-builtin")

    def test_S1_S2_native(self):
        steps = plan({"run": ["pytest", "-q", "test_first.py", "--junitxml={report}"], "evidence": "pytest"},
                     {"run": ["pytest", "-q", "test_amount.py", "--junitxml={report}"], "env": {"AMOUNT": "10"}, "evidence": "pytest"})
        b = self.project(steps=steps, setup=PREPARE)
        b.write("test_amount.py", OBSERVED)
        b.write("test_first.py", FIRST)
        phase = ["setup", "first 10", "amount 10 10 1"]
        d = self.start(b, steps=steps)
        self.events(b, *phase)
        b.write("app.py", PARTIAL)
        doctor = b.pr("doctor", "--host", "claude", "--run-tests")
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        self.events(b, *(phase * 2))
        v, got = self.verify(b, d)
        self.assertEqual((got[0], got[2]), (10, 0), v.stdout + v.stderr)
        self.events(b, *(phase * 3))

    def test_S3_F2_refused(self):
        self.invalid("pytest -q test_amount.py > result.log", "redirection")
        self.invalid("$(which pytest) -q test_amount.py", "substitution")
        self.invalid("$(which pytest) -q test_amount.py > result.log", "substitution")

    def test_S3_F2_native(self):
        b = self.project()
        b.write("test_amount.py", traced(SKIP, "target"))
        d = self.start(b)
        self.events(b, "target")
        b.write("app.py", PARTIAL + "DISABLED = True\n")
        v, got = self.verify(b, d)
        self.assertEqual((got[0], got[2]), (10, 0), v.stdout + v.stderr)
        self.assertNotEqual(got[1], "accepted")
        self.events(b, "target")
        self.assertIn("test_amount", v.stdout + v.stderr)
        self.assertIn("skipped", (v.stdout + v.stderr).lower())

    def test_S4_S5_refused(self):
        for pipe in ("|", " | "):
            self.invalid(f"bash -c 'pytest -q test_amount.py{pipe}tee result.log >/dev/null'", "nested-shell", suite=True)
        for flag in ("-v", "-q"):
            self.invalid(f"echo Result: $(pytest {flag} test_amount.py)", "substitution", suite=True)

    def test_S4_S5_native(self):
        b = self.project()
        b.write("test_amount.py", traced(AMOUNT, "amount"))
        b.write("test_sign.py", traced(SIGN, "sign"))
        d = self.start(b, "pytest -q test_sign.py")
        self.events(b, "sign")
        b.write("app.py", PARTIAL)
        doctor = b.pr("doctor", "--host", "claude", "--run-tests")
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        self.events(b, "sign", "amount")
        v, got = self.verify(b, d)
        self.assertEqual(got[0], 10, v.stdout + v.stderr)
        self.assertNotEqual(got[1], "accepted")
        self.events(b, "sign", "amount", "sign", "amount")
        self.assertIn("1 failed", (d / "suite.txt").read_text())

    def test_F1_refused(self):
        self.invalid("set -e && pytest -q test_amount.py && pytest -q test_sign.py", "shell-builtin")

    def test_F1_native(self):
        cmd = "pytest -q test_amount.py && pytest -q test_sign.py"
        b = self.project(suite=cmd)
        b.write("test_amount.py", traced(AMOUNT, "amount"))
        b.write("test_sign.py", traced(SIGN, "sign"))
        d = self.start(b, cmd)
        self.events(b, "amount")
        b.write("app.py", FIX)
        v, got = self.verify(b, d)
        self.assertEqual(got, (0, "accepted", 1), v.stdout + v.stderr)
        self.events(b, "amount", "amount", "sign", "amount", "sign")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_S6_unproven(self):
        cmd = "node --test --test-reporter=tap test.cjs"
        b = self.project(suite=cmd, setup=SETUP)
        b.write("test.cjs", TAP)
        b.write("app.cjs", "exports.refund=x=>1;\nexports.disabled=true;\n")
        with self.subTest(reproducer=True):
            self.refused(b, cmd, "no-adapter")
        for disabled in (True, False):
            with self.subTest(disabled=disabled):
                b = self.project(suite=cmd)
                b.write("test.cjs", TAP)
                b.write("app.cjs", "exports.refund=x=>1;\nexports.disabled=" + json.dumps(disabled) + ";\n")
                b.write("test_amount.py", traced(AMOUNT, "pytest"))
                doctor = b.pr("doctor", "--host", "claude", "--run-tests")
                self.assertEqual(doctor.returncode, 0 if disabled else 1, doctor.stdout + doctor.stderr)
                node = ["node"] if disabled else ["node", "body"]
                self.events(b, *node)
                if disabled:
                    with self.subTest(proof="doctor"):
                        self.assertTrue(any("unproven" in line.lower() and "[warn]" in line.lower()
                                            for line in doctor.stdout.splitlines()), doctor.stdout)
                d = self.start(b, preexisting=True)
                self.events(b, *node, "pytest")
                b.write("app.py", FIX)
                v, got = self.verify(b, d)
                self.events(b, *node, "pytest", "pytest", *node)
                review = v.stdout + v.stderr
                for f in ("suite.txt", "BUGFIX.md"):
                    if (d/f).exists():
                        review += (d/f).read_text()
                if disabled:
                    self.assertEqual(got, (0, "accepted", 1), review)
                    self.assertIn("unproven", review.lower())
                else:
                    self.assertEqual(got[0], 10, review)
                    self.assertNotEqual(got[1], "accepted", review)


if __name__ == "__main__":
    unittest.main(verbosity=2)
