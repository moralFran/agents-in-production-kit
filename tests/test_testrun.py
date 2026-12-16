"""testrun.py and the step executor (xvendor.run_plan): declared plans, the legacy converter, JUnit evidence, phases,
and the comparison with bash for every legacy shape the converter accepts.
docs/specs/2026-12-15-test-runner-architecture.md (D1)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import KIT, PROFILE, RepoCase

sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
import testrun  # noqa: E402
import xvendor as xv  # noqa: E402

PYTEST = shutil.which("pytest")
PLAIN = {"isolate_commands": False, "timeout_minutes": 1}


def plan(*steps):
    return json.dumps({"v": 1, "steps": list(steps)})


def refused(fn, *args):
    try:
        fn(*args)
    except testrun.Refused as e:
        return e.step, e.code, str(e)
    return None


class Legacy(unittest.TestCase):
    """A legacy string converts only when it means the same without a shell."""

    def steps(self, cmd):
        return [(s.run, s.cwd, dict(s.env), s.evidence, s.number) for s in testrun.convert_command(cmd).steps]

    def test_what_converts(self):
        cases = {
            "pytest": [(("pytest",), ".", {}, "pytest", 1)],
            "pytest -q tests": [(("pytest", "-q", "tests"), ".", {}, "pytest", 1)],
            "PYTHONPATH=. pytest -q": [(("pytest", "-q"), ".", {"PYTHONPATH": "."}, "pytest", 1)],
            "cd app && export X='a b' && pytest -q && npm test": [(("pytest", "-q"), "app", {"X": "a b"}, "pytest", 3),
                                                                (("npm", "test"), "app", {"X": "a b"}, "exit", 4)],
            "python3 -m pytest -k 'a or b'": [(("python3", "-m", "pytest", "-k", "a or b"), ".", {}, "pytest", 1)],
            'pytest "t.py::t[10]" -k "x;y" \'a||b\'': [(("pytest", "t.py::t[10]", "-k", "x;y", "a||b"), ".", {}, "pytest", 1)],
            "pytest -q \\\n  test_new.py  # a comment; with a semicolon": [(("pytest", "-q", "test_new.py"), ".", {}, "pytest", 1)],
            "[ -d x ] && pytest": [(("[", "-d", "x", "]"), ".", {}, "exit", 1), (("pytest",), ".", {}, "pytest", 2)],
            "pytest a &&\n\n  pytest b\n": [(("pytest", "a"), ".", {}, "pytest", 1), (("pytest", "b"), ".", {}, "pytest", 2)],
            'pytest ""': [(("pytest", ""), ".", {}, "pytest", 1)],
            "make test": [(("make", "test"), ".", {}, "exit", 1)],
        }
        for cmd, want in cases.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(self.steps(cmd), want)

    def test_what_is_refused_names_the_step_and_a_stable_code(self):
        cases = {
            "pytest; echo done": (1, "shell-operator"), "pytest || true": (1, "shell-operator"),
            "pytest & wait": (1, "shell-operator"), "pytest | tee log": (1, "shell-operator"),
            "pytest a && pytest b || true": (2, "shell-operator"), "pytest\necho x": (1, "shell-operator"),
            "(cd a && pytest)": (1, "shell-operator"), "{ pytest; }": (1, "shell-operator"),
            "! pytest": (1, "shell-operator"), "if pytest; then :; fi": (1, "shell-operator"),
            "time pytest": (1, "shell-operator"), "pytest > log": (1, "redirection"), "pytest 2>&1": (1, "redirection"),
            "pytest <in": (1, "redirection"), "pytest &> log": (1, "redirection"),
            "echo $(pytest)": (1, "substitution"), "echo `date` && pytest": (1, "substitution"),
            'echo "$(date)" && pytest': (1, "substitution"), "$(which pytest) -q": (1, "substitution"),
            'export X="$HOME" && pytest': (1, "variable"), "pytest $ARGS": (1, "variable"),
            "echo ${#x} && pytest": (1, "variable"), "cd ~/app && pytest": (1, "variable"),
            "pytest tests/test_*.py": (1, "glob"), "pytest a?.py": (1, "glob"), "pytest a[1].py": (1, "glob"),
            "source .venv/bin/activate && pytest": (1, "shell-builtin"), ". ./env.sh && pytest": (1, "shell-builtin"),
            "set -e && pytest": (1, "shell-builtin"), "exec pytest": (1, "shell-builtin"), "eval pytest": (1, "shell-builtin"),
            "export X && pytest": (1, "shell-builtin"), "X=1 && pytest": (1, "shell-builtin"),
            "cd && pytest": (1, "shell-builtin"), "cd /tmp && pytest": (1, "field"), "cd .. && pytest": (1, "field"),
            "bash -c 'pytest|tee x'": (1, "nested-shell"), "sh -ec 'pytest'": (1, "nested-shell"),
            "pytest 'x": (1, "quote"), 'pytest "x': (1, "quote"), "pytest \\": (1, "shell-operator"),
            "pytest && && pytest": (2, "empty"), "pytest &&": (2, "empty"), "": (0, "empty"),
            "pytest -p no:junitxml": (1, "no-report"), "pytest --junitxml=/tmp/x.xml": (1, "field"),
        }
        for cmd, (step, code) in cases.items():
            with self.subTest(cmd=cmd):
                got = refused(testrun.convert_command, cmd)
                self.assertIsNotNone(got, cmd)
                self.assertEqual(got[:2], (step, code), got)
                self.assertTrue(got[2].startswith(f"test plan refused{f' at step {step}' if step else ''} ({code}): "))

    def test_the_first_problem_is_the_one_reported(self):
        """Frozen migration S2: `source` in step 1 is reported before the `>` of step 2."""
        self.assertEqual(refused(testrun.convert_command, "source env.sh && printf 1 > x && pytest")[:2], (1, "shell-builtin"))


class Declared(unittest.TestCase):
    def test_a_full_plan(self):
        p = testrun.plan_from_json(plan({"run": ["python", "-m", "pytest", "-q", "--junitxml={report}"], "cwd": "app",
                                         "env": {"A": "1"}, "venv": ".venv", "python": ".venv/bin/python",
                                         "evidence": "pytest"}, {"run": ["make", "lint"], "evidence": "exit"}))
        self.assertEqual([testrun.runner_of(s) for s in p.steps], ["pytest", ""])
        self.assertEqual(testrun.plan_from_json(p.to_json()), p._replace(text=p.to_json()))

    def test_everything_outside_the_format_is_refused(self):
        ok = {"run": ["pytest"], "evidence": "pytest"}
        cases = {
            '{"v": 1, "steps": [{"run": ["pytest"], "run": ["true"], "evidence": "exit"}]}': (0, "duplicate-key"),
            "not json": (0, "json"), '{"v": 1}': (0, "field"), '{"v": 2, "steps": []}': (0, "field"),
            '{"v": 1, "steps": []}': (0, "empty"), plan({**ok, "shell": True}): (1, "field"),
            plan({"run": "pytest", "evidence": "pytest"}): (1, "field"), plan({"run": [], "evidence": "exit"}): (1, "field"),
            plan({"run": ["pytest"]}): (1, "field"), plan({**ok, "evidence": "junit"}): (1, "field"),
            plan(ok, {"run": ["make"], "evidence": "pytest"}): (2, "evidence"),
            plan({**ok, "env": {"A B": "1"}}): (1, "field"), plan({**ok, "env": {"A": 1}}): (1, "field"),
            plan({**ok, "cwd": "/abs"}): (1, "field"), plan({**ok, "cwd": "../up"}): (1, "field"),
            plan({**ok, "python": "x/python"}): (1, "field"),
            plan({"run": ["make", "{report}"], "evidence": "exit"}): (1, "field"),
            plan({"run": ["pytest", "-p", "no:junitxml"], "evidence": "pytest"}): (1, "no-report"),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = refused(testrun.plan_from_json, text)
                self.assertIsNotNone(got, text)
                self.assertEqual(got[:2], want, got)

    def test_the_profile_holds_one_form(self):
        meta, _ = xv.parse_profile_text("---\ntest_steps: '" + plan({"run": ["pytest"], "evidence": "pytest"}) + "'\n---\n")
        self.assertEqual(testrun.plan_from_profile(meta).steps[0].run, ("pytest",))
        meta, _ = xv.parse_profile_text("---\ntest_steps:\n  - run: [pytest]\n---\n")       # a YAML block is not read
        self.assertEqual(refused(testrun.plan_from_profile, meta)[:2], (0, "field"))
        meta, _ = xv.parse_profile_text("---\ntest_command: pytest\ntest_steps: '" + plan({"run": ["pytest"], "evidence": "pytest"}) + "'\n---\n")
        self.assertEqual(refused(testrun.plan_from_profile, meta)[:2], (0, "mixed"))
        meta, _ = xv.parse_profile_text("---\ntest_command: pytest\ntest_command: make\n---\n")
        self.assertIn("`test_command` appears more than once", xv.profile_problems(meta))

    def test_bug_fix_needs_a_step_that_proves_a_test(self):
        for cmd in ("python3 test_refund.py", "make test", "node --test x.cjs"):
            with self.subTest(cmd=cmd):
                self.assertEqual(testrun.reproducer_problem(testrun.convert_command(cmd)).code, "no-adapter")
        self.assertIsNone(testrun.reproducer_problem(testrun.convert_command("npm ci && pytest -q")))


@unittest.skipUnless(PYTEST, "needs the pytest CLI")
class Reports(unittest.TestCase):
    """A pytest step is judged by its JUnit report and its exit status, read together."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-report-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        self.env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    def run_pytest(self, files, *args):
        for name, body in files.items():
            (self.tmp / name).write_text(body)
        report = self.tmp / "r.xml"
        report.unlink(missing_ok=True)
        p = subprocess.run(["pytest", "-q", *args, f"--junitxml={report}"], cwd=self.tmp, env=self.env,
                           capture_output=True, text=True)
        step = testrun.Step(("pytest",), evidence="pytest")
        return testrun.judge_pytest(step, p.returncode, p.stdout, report)

    def test_each_case_and_its_outcome(self):
        r = self.run_pytest({"test_a.py": "import pytest\ndef test_p(): pass\ndef test_f(): assert 0\n"
                                          "@pytest.mark.skip\ndef test_s(): pass\n@pytest.mark.xfail\ndef test_x(): assert 0\n"
                                          "@pytest.fixture\ndef boom(): raise ValueError\ndef test_e(boom): pass\n"
                                          "@pytest.mark.parametrize('n', [1, 10])\ndef test_n(n): assert n == 1\n"})
        self.assertEqual((r.code, r.problem), (1, ""))
        self.assertEqual({c.id: c.outcome for c in r.cases}, {"test_a::test_p": "pass", "test_a::test_f": "fail", "test_a::test_s": "skip",
                                         "test_a::test_x": "skip", "test_a::test_e": "error", "test_a::test_n[1]": "pass",
                                         "test_a::test_n[10]": "fail"})

    def test_results_that_cannot_be_used(self):
        cases = (({"test_a.py": "def test_a(): pass\n"}, ("-k", "nothing"), "selected no test"),
                 ({"test_b.py": "import missing_module_4711\n"}, (), "interrupted"),
                 ({"test_c.py": "def test_c(): pass\n"}, ("--badopt",), "command line"))
        for files, args, words in cases:
            with self.subTest(args=args):
                self.assertIn(words, self.run_pytest(files, *args).problem)

    def test_a_report_that_disagrees_with_the_exit_status_or_is_damaged(self):
        step = testrun.Step(("pytest",), evidence="pytest")
        good = self.tmp / "good.xml"
        good.write_text('<testsuites><testsuite tests="1"><testcase classname="t" name="a"><failure/></testcase>'
                        '</testsuite></testsuites>')
        self.assertIn("exited 0", testrun.judge_pytest(step, 0, "", good).problem)
        good.write_text('<testsuites><testsuite tests="1"><testcase classname="t" name="a"/></testsuite></testsuites>')
        self.assertIn("exited 1", testrun.judge_pytest(step, 1, "", good).problem)
        self.assertIn("not a result", testrun.judge_pytest(step, 124, "", good).problem)
        self.assertIn("could not be run", testrun.judge_pytest(step, 127, "", good).problem)
        self.assertIn("no report", testrun.judge_pytest(step, 0, "", self.tmp / "missing.xml").problem)
        bad = self.tmp / "bad.xml"
        for text, words in (('<testsuites><testsuite tests="1"><testcase classname="t" name="a"/>', "cannot be read"),
                            ('<testsuites><testsuite tests="2"><testcase classname="t" name="a"/></testsuite></testsuites>',
                             "incomplete"),
                            ('<testsuites><testsuite tests="2"><testcase classname="t" name="a"/><testcase classname="t" '
                             'name="a"/></testsuite></testsuites>', "twice"),
                            ('<testsuites><testsuite tests="0"></testsuite></testsuites>', "no test case")):
            with self.subTest(words=words):
                bad.write_text(text)
                self.assertIn(words, testrun.judge_pytest(step, 0, "", bad).problem)


class Verdicts(unittest.TestCase):
    def run_of(self, *results):
        r = xv.PlanRun(results)
        r.total = len(results)
        return r

    def step(self, evidence="pytest", code=0, cases=(("t::a", "pass"),), problem=""):
        s = testrun.Step(("pytest",) if evidence == "pytest" else ("make",), evidence=evidence)
        return testrun.StepResult(s, code, "last line", tuple(testrun.Case(*c) for c in cases), problem)

    def test_the_suite_states(self):
        cases = (((self.step(),), "passes"),
                 ((self.step("exit", cases=()), self.step()), "passes-unproven"),
                 ((self.step("exit", cases=()),), "passes-unproven"),
                 ((self.step(code=1, cases=(("t::a", "fail"),)),), "fails"),
                 ((self.step("exit", code=2, cases=()),), "fails-unproven"),
                 ((self.step(code=1, problem="pytest exited 1, yet"),), "no-result"),
                 ((self.step(cases=(("t::a", "skip"),)),), "no-result"),
                 ((self.step(code=xv.TimedOut(124), cases=()),), "no-result"))
        for results, state in cases:
            with self.subTest(state=state):
                self.assertEqual(xv.suite_verdict(self.run_of(*results))[0], state)


@unittest.skipUnless(PYTEST, "needs the pytest CLI")
class Execution(RepoCase):
    """Steps run once, in order, without a shell; a phase shares one temp folder with its setup (AC-2)."""

    TRACE = ("import json, os, sys\nfrom pathlib import Path\n"
             "def record(tag):\n    with open(os.environ['TRACE'], 'a') as f:\n"
             "        f.write(json.dumps([tag, sys.argv[1:], os.getcwd(), os.environ.get('X'), os.environ.get('VIRTUAL_ENV'), "
             "os.environ['TMPDIR']]) + '\\n')\n")

    def setUp(self):
        super().setUp()
        self.trace = self.tmp / "trace"
        self.env["TRACE"] = str(self.trace)
        self.write("probe.py", self.TRACE + "record('probe')\nsys.exit(int(os.environ.get('EXIT', '0')))\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "probe")

    def events(self):
        return [json.loads(x) for x in self.trace.read_text().splitlines()] if self.trace.exists() else []

    def copy(self, meta, setup=None):
        shadow = xv.Shadow(self.tmp / "shadow", self.repo).init()
        snap = shadow.capture_tree("t", shadow.import_commit("HEAD", "t"))
        m = {**PLAIN, **meta, **({"setup_command": setup} if setup else {})}
        return xv.copy_of(shadow, snap, m, self.repo), m

    def run_steps(self, steps, meta=None, setup=None):
        cm, m = self.copy(meta or {}, setup)
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            with cm as wt:
                run = xv.run_plan(testrun.plan_from_json(plan(*steps)), wt, 60, m, protect=[self.repo])
                temp_alive = xv.phase_temp(wt).exists()
            return run, wt, temp_alive
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_each_step_once_in_order_and_the_first_failure_stops_the_plan(self):
        probe = ["python3", "probe.py"]
        run, _, _ = self.run_steps([{"run": probe + ["1"], "evidence": "exit"},
                                    {"run": probe + ["2"], "env": {"EXIT": "3"}, "evidence": "exit"},
                                    {"run": probe + ["3"], "evidence": "exit"}])
        self.assertEqual([e[1] for e in self.events()], [["1"], ["2"]])
        self.assertEqual((len(run), run.total, run.code), (2, 3, 3))
        self.assertIn("steps 3 to 3 did not run", run.transcript())

    def test_setup_and_steps_share_the_phase_temp_folder_and_setup_runs_once(self):
        for isolate in (False, True):
            if isolate and xv.isolation_problem():
                continue
            with self.subTest(isolate=isolate):
                self.trace.unlink(missing_ok=True)
                setup = ("python3 -c \"import os, pathlib; p = pathlib.Path(os.environ['TMPDIR'], 'case');"
                         " p.open('x').write('10'); open(os.environ['TRACE'], 'a').write('[\\\"setup\\\"]\\n')\"")
                read = ["python3", "-c", "import os, pathlib, sys; sys.exit(pathlib.Path(os.environ['TMPDIR'], 'case').read_text() != '10')"]
                run, wt, alive = self.run_steps([{"run": read, "evidence": "exit"}, {"run": read, "evidence": "exit"}],
                                                {"isolate_commands": isolate, "sandbox_write_paths": [str(self.tmp)]}, setup)
                self.assertEqual([r.code for r in run], [0, 0], run.transcript())
                self.assertEqual(self.events(), [["setup"]])
                self.assertTrue(alive)
                self.assertFalse(wt.parent.exists())                # the copy and its temp folder are gone

    def test_folder_environment_venv_and_interpreter(self):
        self.write("sub/keep", "")
        venv = self.repo / ".venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(sys.executable)
        self.git("add", "-A")
        self.git("commit", "-qm", "venv link")
        run, wt, _ = self.run_steps([{"run": ["python3", "../probe.py", "a b", "", "x;y"], "cwd": "sub",
                                      "env": {"X": "1"}, "venv": ".venv", "evidence": "exit"},
                                     {"run": ["python", "probe.py"], "python": ".venv/bin/python", "evidence": "exit"}])
        self.assertEqual([r.code for r in run], [0, 0], run.transcript())
        first, second = self.events()
        self.assertEqual(first[1], ["a b", "", "x;y"])           # argument boundaries kept, nothing interpreted
        self.assertTrue(first[2].endswith("/sub"))
        self.assertEqual(first[3], "1")
        self.assertTrue(first[4].endswith("/.venv"))
        self.assertEqual(first[5], second[5])                   # the same phase temp folder

    def test_a_pytest_step_is_read_from_a_fresh_report(self):
        self.write("test_a.py", "def test_a(): assert 1 == 2\n")
        self.write("old.xml", '<testsuites><testsuite tests="1"><testcase classname="x" name="y"/></testsuite></testsuites>')
        self.git("add", "-A")
        self.git("commit", "-qm", "a stale report in the repository")
        for run_args in (["pytest", "-q", "test_a.py"], ["pytest", "-q", "test_a.py", "--junitxml={report}"],
                         ["pytest", "-q", "test_a.py", "--junitxml=old.xml"]):
            with self.subTest(run=run_args):
                run, _, _ = self.run_steps([{"run": run_args, "evidence": "pytest"}])
                self.assertEqual((run[0].problem, {c.id: c.outcome for c in run[0].cases}), ("", {"test_a::test_a": "fail"}), run.transcript())
                self.assertEqual([c.files for c in run[0].cases], [("test_a.py",)])     # the files that can hold it

    def test_a_program_or_folder_that_is_not_there_is_not_a_test_result(self):
        run, _, _ = self.run_steps([{"run": ["no-such-program-4711"], "evidence": "exit"}])
        self.assertEqual(run.code, 127)
        run, _, _ = self.run_steps([{"run": ["python3", "probe.py"], "cwd": "missing", "evidence": "exit"}])
        self.assertEqual(run.code, 127)
        self.assertIn("is not in the copy", run.transcript())
        self.assertEqual(self.events(), [])


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class SameAsBash(unittest.TestCase):
    """AC-6: every legacy shape the converter accepts does what bash does with the same line: the programs that run,
    their arguments, folder, environment and temp folder, the order, and the exit status."""

    PROBE = ("import json, os, sys\n"
             "with open(os.environ['TRACE'], 'a') as f:\n"
             "    f.write(json.dumps([sys.argv[1:], os.path.basename(os.getcwd()), os.environ.get('X'), os.environ.get('Y'),"
             " sorted(os.listdir(os.environ['TMPDIR']))]) + '\\n')\n"
             "open(os.path.join(os.environ['TMPDIR'], 'seen-%d' % len(sys.argv)), 'w').close()\n"
             "sys.exit(int(sys.argv[1]) if sys.argv[1:] and sys.argv[1].isdigit() else 0)\n")
    COMMANDS = [
        "python3 probe.py 0", "python3 probe.py 3", "python3 probe.py 0 && python3 probe.py 2 && python3 probe.py 0",
        "X=1 python3 probe.py 0 && python3 probe.py 0", "export X='a b' Y=2 && python3 probe.py 0 'c  d' \"\" e",
        "cd sub && python3 ../probe.py 0 && cd .. && python3 probe.py 0", "Y='x;y' python3 probe.py '|' '&&' '>'",
        "python3 probe.py 0 \\\n  1", "[ -d sub ] && python3 probe.py 0", "[ -d nope ] && python3 probe.py 0",
        "python3 probe.py \"a\\\"b\" 'it''s' 0  # done", "true && false && python3 probe.py 0",
    ]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-same-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def work(self, name):
        d = self.tmp / name
        (d / "repo" / "sub").mkdir(parents=True)
        (d / "tmp").mkdir()
        (d / "repo" / "probe.py").write_text(self.PROBE)
        env = {**os.environ, "TRACE": str(d / "trace"), "TMPDIR": str(d / "tmp")}
        env.pop("X", None)
        env.pop("Y", None)
        return d, env

    @staticmethod
    def generated():
        """Prefixes, calls and chains combined: every shape the converter accepts, with folders that are and are not
        there (a `cd` into a missing folder stops bash, and must stop the kit), quotes, empty and spaced arguments."""
        prefixes = ["", "X=1 ", "export X='a b' && ", "cd sub && ", "cd missing && ", "cd sub && cd .. && ",
                    "cd missing && cd .. && ", "export Y=2 && cd sub && "]
        calls = ["python3 {p} 0", "python3 {p} 2", "python3 {p} 'a  b' \"\" c", "Y='x;y' python3 {p} '|' 0"]
        out = []
        for pre in prefixes:
            probe = "../probe.py" if pre.endswith("cd sub && ") else "probe.py"
            for first in calls:
                out.append(pre + first.format(p=probe))
                for second in calls[:2]:
                    out.append(pre + first.format(p=probe) + " && " + second.format(p=probe))
        return out

    def test_the_kit_and_bash_do_the_same(self):
        for cmd in dict.fromkeys(self.COMMANDS + self.generated()):          # each command once
            with self.subTest(cmd=cmd):
                b, benv = self.work("bash-" + str(abs(hash(cmd))))
                code = subprocess.run(["bash", "-o", "pipefail", "-c", cmd], cwd=b / "repo", env=benv).returncode
                k, kenv = self.work("kit-" + str(abs(hash(cmd))))
                old = dict(os.environ)
                os.environ.clear()
                os.environ.update(kenv)
                try:
                    run = xv.run_plan(testrun.convert_command(cmd), k / "repo", 60, PLAIN)
                finally:
                    os.environ.clear()
                    os.environ.update(old)
                trace = lambda d: (d / "trace").read_text() if (d / "trace").exists() else ""
                self.assertEqual((run.code, trace(k)), (code, trace(b)), run.transcript())
                self.assertEqual(sorted(os.listdir(k / "tmp")), sorted(os.listdir(b / "tmp")))


class SameAsArgv(unittest.TestCase):
    """AC-6, declared plans: the same as a small, independent reference that runs each argument list directly, in its
    folder, with its environment and one temp folder, stopping at the first failure."""

    def reference(self, plan_text, repo, temp, env):
        code = 0
        for st in json.loads(plan_text)["steps"]:
            folder = repo / st.get("cwd", ".")
            if not folder.is_dir():
                return 127
            e = {**env, **st.get("env", {}), "TMPDIR": f"{temp}/", "TMP": str(temp), "TEMP": str(temp)}
            code = subprocess.run(st["run"], cwd=folder, env=e).returncode
            if code != 0:
                return code
        return code

    def test_declared_plans_do_what_their_arguments_say(self):
        probe = ["python3", "probe.py"]
        plans = [
            [{"run": probe + ["0"], "evidence": "exit"}],
            [{"run": probe + ["a  b", "", "*", "$HOME", "x;y", "&&", "0"], "evidence": "exit"}],
            [{"run": probe + ["0"], "env": {"X": "1", "Y": "two words"}, "evidence": "exit"},
             {"run": ["python3", "../probe.py", "4"], "cwd": "sub", "evidence": "exit"},
             {"run": probe + ["0"], "evidence": "exit"}],
            [{"run": ["python3", "../probe.py", "0"], "cwd": "sub", "env": {"X": "~"}, "evidence": "exit"},
             {"run": probe + ["0"], "cwd": "missing", "evidence": "exit"}],
        ]
        for steps in plans:
            text = plan(*steps)
            with self.subTest(plan=text):
                b, benv = SameAsBash.work(self, "ref-" + str(abs(hash(text))))
                code = self.reference(text, b / "repo", b / "tmp", benv)
                k, kenv = SameAsBash.work(self, "kit-" + str(abs(hash(text))))
                old = dict(os.environ)
                os.environ.clear()
                os.environ.update(kenv)
                try:
                    run = xv.run_plan(testrun.plan_from_json(text), k / "repo", 60, PLAIN)
                finally:
                    os.environ.clear()
                    os.environ.update(old)
                trace = lambda d: (d / "trace").read_text() if (d / "trace").exists() else ""
                self.assertEqual((run.code, trace(k)), (code, trace(b)), run.transcript())

    setUp = SameAsBash.setUp
    PROBE = SameAsBash.PROBE


if __name__ == "__main__":
    unittest.main()
