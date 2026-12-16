"""kit gate: the release gate decides from per-id results and blocks on any open required id, regression, invalid
result or unfrozen battery (docs/specs/2026-12-15-test-runner-architecture.md, R-10, AC-7)."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import KIT

sys.path.insert(0, str(KIT / "scripts"))
import gate  # noqa: E402

IDS = [f"f::T.test_{n}" for n in range(12)]


def expect(ids=IDS, frozen=True, **extra):
    data = {"frozen": frozen, "files": ["f.py"], "ids": {i: {} for i in ids}}
    data["ids"].update(extra)
    return data


class Decide(unittest.TestCase):
    def test_an_unchanged_version_with_open_failures_is_blocked(self):
        """AC-7: S compared with itself has zero regressions and keeps its open P1."""
        base = {i: "pass" for i in IDS}
        base[IDS[0]] = "fail"
        e = expect()
        e["ids"][IDS[0]] = {"finding": "S1", "priority": "P1"}
        rows, summary, problems = gate.decide(e, base, dict(base))
        self.assertEqual((summary["regressions"], summary["still_open"], summary["release"]), (0, 1, False))
        self.assertIn("still fail (S1 P1)", " ".join(problems))

    def test_one_broken_control_blocks_even_when_ten_cases_improved(self):
        base = {i: "fail" for i in IDS[:10]} | {IDS[10]: "pass", IDS[11]: "pass"}
        cand = {i: "pass" for i in IDS[:10]} | {IDS[10]: "fail", IDS[11]: "pass"}
        rows, summary, problems = gate.decide(expect(), base, cand)
        self.assertEqual((summary["fixed"], summary["regressions"], summary["release"]), (10, 1, False))
        self.assertIn(f"{IDS[10]}: regression (pass -> fail)", problems)

    def test_refusing_everything_is_blocked(self):
        base = {i: "pass" for i in IDS}
        cand = {i: "fail" for i in IDS}
        self.assertEqual(gate.decide(expect(), base, cand)[1]["regressions"], 12)

    def test_skips_errors_and_infrastructure_never_count_as_passes(self):
        for bad in ("skip", "error", "xfail", "xpass", "duplicate", "infra:the file could not be loaded"):
            with self.subTest(bad=bad):
                base = {i: "pass" for i in IDS}
                cand = dict(base, **{IDS[3]: bad})
                self.assertFalse(gate.decide(expect(), base, cand)[1]["release"])
        cand = {i: "pass" for i in IDS if i != IDS[5]}                     # an id that did not run at all
        self.assertIn(f"{IDS[5]}: regression (pass -> missing)", gate.decide(expect(), {i: "pass" for i in IDS}, cand)[2])
        whole = {"f::*": "infra:timed out"}                                  # a file that crashed gives infra to all
        self.assertEqual(gate.outcome(whole, IDS[0]), "infra:timed out")

    def test_the_baseline_must_have_a_valid_result_for_every_id(self):
        base = {i: "pass" for i in IDS if i != IDS[2]}
        problems = gate.decide(expect(), base, {i: "pass" for i in IDS})[2]
        self.assertIn(f"{IDS[2]}: the baseline gave no valid result (missing)", problems)

    def test_an_approved_change_needs_every_test_it_requires(self):
        base = {i: "pass" for i in IDS}
        e = expect(**{IDS[0]: {"kind": "change", "reason": "r", "requires": [IDS[1], IDS[2]]}})
        cand = dict(base, **{IDS[0]: "fail"})
        self.assertTrue(gate.decide(e, base, cand)[1]["release"])
        cand[IDS[2]] = "fail"
        problems = gate.decide(e, base, cand)[2]
        self.assertIn(f"{IDS[0]}: the approved change needs {IDS[2]} to pass", problems)
        e["ids"][IDS[0]]["requires"] = []
        self.assertIn(f"{IDS[0]}: an approved change must name the tests it requires", gate.decide(e, base, base)[2])

    def test_unfrozen_expectations_and_unknown_ids_block(self):
        base = {i: "pass" for i in IDS}
        self.assertIn("the expectations are not frozen", " ".join(gate.decide(expect(frozen=False), base, base)[2]))
        cand = dict(base, **{"f::T.test_new": "pass"})
        self.assertIn("f::T.test_new: not in the expectations (a test was added or renamed)", gate.decide(expect(), base, cand)[2])

    def test_demonstrations_are_not_counted(self):
        base = {i: "pass" for i in IDS}
        e = expect(**{"f::T.test_demo": {"kind": "demonstration"}})
        self.assertTrue(gate.decide(e, base, dict(base, **{"f::T.test_demo": "fail"}))[1]["release"])


class Runs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-gate-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_each_outcome_of_a_real_file_is_recorded(self):
        (self.tmp / "battery").mkdir()
        (self.tmp / "battery" / "f.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_pass(self): pass\n"
            "    def test_fail(self): self.fail('x')\n"
            "    def test_error(self): raise ValueError\n"
            "    @unittest.skip('no')\n    def test_skip(self): pass\n"
            "    @unittest.expectedFailure\n    def test_xfail(self): self.fail('x')\n"
            "    def test_sub(self):\n        for n in (1, 2):\n            with self.subTest(n=n):\n                self.assertEqual(n, 1)\n"
            "class Broken(unittest.TestCase):\n"
            "    @classmethod\n    def setUpClass(cls): raise RuntimeError('no database')\n"
            "    def test_never(self): pass\n")
        got = gate.run_file(self.tmp, self.tmp / "battery", "f.py", sys.executable, None)
        self.assertEqual({k: v for k, v in got.items() if "Broken" not in k},
                         {"f::T.test_pass": "pass", "f::T.test_fail": "fail", "f::T.test_error": "error",
                          "f::T.test_skip": "skip", "f::T.test_xfail": "xfail", "f::T.test_sub": "fail"})
        self.assertEqual(gate.outcome(got, "f::Broken.test_never"), "missing")

    def test_a_file_that_cannot_be_loaded_is_infrastructure(self):
        (self.tmp / "battery").mkdir()
        (self.tmp / "battery" / "f.py").write_text("import module_that_is_not_there_4711\n")
        got = gate.run_file(self.tmp, self.tmp / "battery", "f.py", sys.executable, None)
        self.assertTrue(gate.outcome(got, "f::T.test_a").startswith("infra:the file could not be loaded"))

    def test_a_changed_or_unlisted_battery_file_is_reported(self):
        b = self.tmp / "tests" / "battery"
        b.mkdir(parents=True)
        (b / "a.py").write_text("x = 1\n")
        (b / "SHA256SUMS").write_text(f"{gate.sha(b / 'a.py')}  a.py\n")
        self.assertEqual(gate.sums_problems(self.tmp), [])
        (b / "a.py").write_text("x = 2\n")
        (b / "b.py").write_text("")
        self.assertEqual(gate.sums_problems(self.tmp), ["a.py changed since it was frozen", "b.py is not listed in SHA256SUMS"])

    def test_a_run_needs_the_pinned_hash_of_the_battery(self):
        actual = gate.sha(KIT / "tests/battery/SHA256SUMS")
        self.assertEqual(gate.pin_problems(KIT, actual, required=True), [])
        self.assertIn("give --battery-sha", gate.pin_problems(KIT, None, required=True)[0])
        self.assertEqual(gate.pin_problems(KIT, None, required=False), [])
        self.assertIn("not the frozen", gate.pin_problems(KIT, "0" * 64, required=False)[0])

    def test_the_command_decides_from_saved_results(self):
        base = self.tmp / "b.json"
        cand = self.tmp / "c.json"
        expected = json.loads((KIT / "tests/battery/expectations.json").read_text())
        ids = [i for i, e in expected["ids"].items() if e.get("kind") != "demonstration"]
        base.write_text(json.dumps({i: "pass" for i in ids}))
        cand.write_text(json.dumps({i: "pass" for i in ids}))
        r = subprocess.run([sys.executable, str(KIT / "scripts/kit"), "gate", "--results", str(base), str(cand)],
                           capture_output=True, text=True)
        self.assertIn("fixed 0 · regressions introduced 0", r.stdout)
        self.assertEqual(r.returncode, 0 if expected.get("frozen") else 1, r.stdout)


if __name__ == "__main__":
    unittest.main()
