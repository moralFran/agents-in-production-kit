"""R-10 regression probes. Run from the kit root. No project writes or external CLIs."""
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path.cwd() / 'scripts'))
import gate


class GateReview(unittest.TestCase):
    def setUp(self):
        self.e = gate.load_expectations(Path.cwd())
        self.e['frozen'] = True   # In memory only. Exercise the decision independently of the freeze bit.
        self.ok = {k: 'pass' for k in self.e['ids']}
        self.new = 'review_s::Review.test_S6_tap_skipped'
        self.plain = 'review_s::Review.test_S1_private_tmp'
        self.assertIn(self.new, self.ok)
        self.assertIn(self.plain, self.ok)

    def allowed(self, baseline, candidate):
        return gate.decide(self.e, baseline, candidate)[1]['release']

    def test_G1_control(self):
        self.assertTrue(self.allowed(self.ok, self.ok))
        self.assertFalse(self.allowed(self.ok, {**self.ok, self.plain:'fail'}))

    def test_G1_bad_baselines(self):
        for state in ('error','skip','xfail','xpass'):
            with self.subTest(state=state):
                self.assertFalse(self.allowed({**self.ok,self.plain:state}, self.ok),state)

    def test_G1_bad_migrations(self):
        for state in ('missing','error','skip','xfail','xpass','infra:timed out','not-a-result'):
            with self.subTest(state=state):
                cand = dict(self.ok)
                if state=='missing':
                    del cand[self.new]
                else:
                    cand[self.new]=state
                self.assertFalse(self.allowed(self.ok, cand),state)

    def test_G1_valid_migration_and_missing_replacement(self):
        cand = dict(self.ok)
        cand[self.new] = 'fail'
        self.assertTrue(self.allowed(self.ok,cand))
        cand[self.e['ids'][self.new]['requires'][0]] = 'fail'
        self.assertFalse(self.allowed(self.ok,cand))

    def test_G2_saved_duplicate_id(self):
        # Run against a reviewer-frozen copy. Check the positive control first.
        with tempfile.TemporaryDirectory() as t:
            b = Path(t)/'baseline.json'
            c = Path(t)/'candidate.json'
            b.write_text(json.dumps(self.ok))
            c.write_text(json.dumps(self.ok))
            cmd=[sys.executable,'-B','scripts/kit','gate','--results',str(b),str(c)]
            valid = subprocess.run(cmd,capture_output=True,text=True)
            self.assertEqual(valid.returncode,0,valid.stdout+valid.stderr)
            c.write_text('{'+json.dumps(self.plain)+':"fail",'+json.dumps(self.ok)[1:])
            dupe = subprocess.run(cmd,capture_output=True,text=True)
            self.assertNotEqual(dupe.returncode,0,'A repeated case in a saved result erased the first failure.')

    def sample(self, code):
        with tempfile.TemporaryDirectory() as t:
            (Path(t)/'demo.py').write_text('import unittest\n'+code)
            record = gate.run_file(t,t,'demo.py',sys.executable,None)
        name='demo::T.test_one'
        print(self._testMethodName, record)
        return gate.outcome(record,name)

    simple='class T(unittest.TestCase):\n    def test_one(self): pass\n'

    def test_G2_control(self):
        self.assertEqual(self.sample(self.simple),'pass')

    def test_G2_same_id_twice(self):
        got = self.sample(self.simple +
            'def load_tests(loader, tests, pattern):\n'
            '    return unittest.TestSuite([T("test_one"),T("test_one")])\n')
        self.assertEqual(got,'duplicate')

    def test_G2_error_inside_subtest(self):
        got = self.sample('class T(unittest.TestCase):\n'
                          '    def test_one(self):\n'
                          '        with self.subTest(case=1): raise RuntimeError("fixture missing")\n')
        self.assertEqual(got,'error')

    def test_G2_abnormal_exit_after_results(self):
        got = self.sample(self.simple + 'import atexit, os\natexit.register(os._exit, 17)\n')
        self.assertTrue(got.startswith('infra:'), got)

if __name__=='__main__':
    unittest.main(verbosity=2)
