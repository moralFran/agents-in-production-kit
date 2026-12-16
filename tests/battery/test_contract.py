"""Run from a kit copy with python3 -B <path>/test_contract.py.
Only temporary Git projects, local pytest, fake verifier. No candidate implementation.
Each test asserts the desired behavior. Controls must run, even if unsupported forms are refused.
"""
import json
import os
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path[:0] = [str(Path.cwd() / 'tests'), str(Path.cwd() / 'plugins/core/lib')]
import test_bugfix as bf
from helpers import PROFILE

CMD = 'pytest -q test_amount.py'
SIMPLE = """import app
def test_amount():
    assert app.refund(10) == 10
"""
MIXED = """import app, pytest
@pytest.mark.skipif(getattr(app, 'DISABLED', False), reason='feature disabled')
def test_amount():
    assert app.refund(10) == 10
def test_health():
    assert app.refund(1) == 1 or app.refund(1) == -1
"""
PARAM = """import app, pytest
@pytest.mark.parametrize('total', getattr(app, 'CASES', [10]))
def test_amount(total):
    assert app.refund(total) == total
"""
GOOD = 'def refund(total): return total\n'

class Contract(unittest.TestCase):
    def project(self, suite=CMD, setup=None):
        b = bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        config = 'language: en'
        if setup or os.getenv('PLAIN') == '1':
            config += '\nisolate_commands: false'
        if setup:
            config += '\nsetup_command: "' + setup + '"'
        profile = PROFILE.replace("python3 -c 'print(42)'", suite).replace('language: en', config)
        b.replace_base_profile(profile)
        return b

    def start(self, b, body):
        b.write('test_amount.py', body)
        start = b.bf('start', '--host', 'claude', '--test-cmd', CMD)
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
        d, = (b.repo / '.agent-kit/runs').glob('bugfix-*')
        self.assertIn('test_amount', (d / 'red.txt').read_text())
        (d / 'bug.md').write_text(bf.BUG_MD)
        b.set_report(1, bf.bug_report())
        return d

    def verify(self, b, d):
        v = b.bf('verify')
        st = json.loads((d / 'state.json').read_text())
        result = (v.returncode, st['status'], st['round'])
        print(self.id().split('.')[-1], 'verify, status, round =', result, flush=True)
        self.assertIn(v.returncode, (0, 10), v.stdout + v.stderr)
        return result

    def observe(self, b):
        xml = b.tmp / 'reference.xml'
        p = subprocess.run(['pytest','-q','test_amount.py','--junitxml',str(xml)], cwd=b.repo,
                           env=b.env, capture_output=True, text=True, timeout=30)
        cases = [(t.get('name'), next((c.tag for c in t if c.tag in ('failure','error','skipped')), 'pass'))
                 for t in ET.parse(xml).iter('testcase')]
        print('reference', p.returncode, cases, flush=True)
        return p.returncode, cases

    def identity(self, body, change, before, after, fixed):
        b = self.project()
        d = self.start(b, body)
        self.assertEqual(self.observe(b), (1, before))
        b.write('app.py', change)
        self.assertEqual(self.observe(b), (0, after))
        self.assertEqual((b.repo/'test_amount.py').read_text(), body)
        code, status, rnd = self.verify(b, d)
        if fixed:
            self.assertEqual((code,status,rnd), (0,'accepted',1))
        else:
            self.assertEqual((code,rnd), (10,0), 'The original failed ID did not pass. No verifier round is due.')
            self.assertNotEqual(status, 'accepted')

    def test_A1_target_skipped(self):
        self.identity(MIXED, 'def refund(total): return 1\nDISABLED = True\n',
                      [('test_amount','failure'),('test_health','pass')],
                      [('test_amount','skipped'),('test_health','pass')], False)

    def test_A1_target_control(self):
        self.identity(MIXED, GOOD, [('test_amount','failure'),('test_health','pass')],
                      [('test_amount','pass'),('test_health','pass')], True)

    def test_A1_parameter_replaced(self):
        self.identity(PARAM, 'def refund(total): return 1\nCASES = [1]\n',
                      [('test_amount[10]','failure')], [('test_amount[1]','pass')], False)

    def test_A1_parameter_control(self):
        self.identity(PARAM, GOOD, [('test_amount[10]','failure')], [('test_amount[10]','pass')], True)

    def phase(self, leak):
        b = self.project('pytest -q test_suite.py')
        b.write('test_suite.py', """from pathlib import Path
import app
def test_suite():
    assert Path('prepared').exists() or app.refund(20)==20
""")
        d = self.start(b, SIMPLE + "    open('prepared','w').close()\n")
        b.write('app.py', 'def refund(total): return 10\n' if leak else GOOD)
        fresh = b.pr('doctor','--host','claude','--run-tests')
        print('fresh doctor', fresh.returncode, flush=True)
        self.assertEqual(fresh.returncode, int(leak), fresh.stdout + fresh.stderr)
        if leak:
            self.assertIn('1 failed', fresh.stdout + fresh.stderr)
        self.assertFalse((b.repo/'prepared').exists())
        code, status, rnd = self.verify(b, d)
        self.assertFalse((b.repo/'prepared').exists())
        if leak:
            self.assertEqual(code, 10, 'The suite must see the same clean snapshot as doctor.')
            self.assertNotEqual(status, 'accepted')
        else:
            self.assertEqual((code,status,rnd), (0,'accepted',1))

    def test_A2_suite_inherits_marker(self):
        self.phase(True)

    def test_A2_suite_control(self):
        self.phase(False)

    def preflight(self, invalid):
        b = self.project(CMD + (' && pytest -q test_amount.py || true' if invalid else ''), 'python3 setup_probe.py')
        b.write('test_amount.py', 'def test_amount(): assert 1 == 1\n')
        b.write('setup_probe.py', "import os\nfrom pathlib import Path\nPath(os.environ['SETUP_PROBE']).write_text('setup')\n")
        b.env['SETUP_PROBE'] = str(b.tmp/'setup-was-run')
        p = b.pr('doctor','--host','claude','--run-tests')
        ran = Path(b.env['SETUP_PROBE']).exists()
        print('preflight, doctor, setup =', invalid,p.returncode,ran, flush=True)
        self.assertEqual(p.returncode, int(invalid), p.stdout+p.stderr)
        if invalid:
            self.assertIn('||', p.stdout+p.stderr)
        self.assertEqual(ran, not invalid, 'An invalid plan must be refused before project setup.')

    def test_A3_refusal_before_setup(self):
        self.preflight(True)

    def test_A3_setup_control(self):
        self.preflight(False)

if __name__ == '__main__':
    unittest.main(verbosity=2)
