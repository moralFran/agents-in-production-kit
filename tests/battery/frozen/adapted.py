"""Run from the reviewed kit root with python3 -B /path/to/regressions.py. Requires pytest and Git.
Uses temporary test repositories, genuine pytest, and the kit's two fake verifier CLIs.
Tests assert correct behavior, so failures are the reproduced defects."""
import sys, json, os, subprocess, unittest
from pathlib import Path
sys.path[:0]=[str(Path.cwd()/'tests'), str(Path.cwd()/'plugins/core/lib')]
import test_bugfix as bf
import testrun as tr
from helpers import PROFILE

class Runner(unittest.TestCase):
    def exercise(self, cmd, skipped=False, fixed=False):
        b=bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        profile = PROFILE.replace("python3 -c 'print(42)'",cmd)
        if os.getenv('PLAIN')=='1':
            profile=profile.replace('language: en','language: en\nisolate_commands: false')
        b.replace_base_profile(profile)
        b.write('test_amount.py',"""import app, pytest
@pytest.mark.skipif(not getattr(app,'ENABLED',True), reason="feature disabled")
def test_amount():
    assert app.refund(10) == 10
""")
        b.write('test_sign.py','import app\ndef test_sign(): assert app.refund(10)>0\n')
        print('\n',cmd,flush=True)
        start=b.bf('start','--host','claude','--test-cmd',cmd)
        print('start',start.returncode,start.stdout[:170],start.stderr[:250])
        b.write('app.py', ('ENABLED=False\n' if skipped else '')+'def refund(total): return '+('total' if fixed else '1')+'\n')
        shell=subprocess.run(['bash','-o','pipefail','-c',cmd],cwd=b.repo,env=b.env,capture_output=True,text=True)
        log=b.repo/'result.log'
        actual=log.read_text() if log.exists() else shell.stdout+shell.stderr
        if log.exists():
            log.unlink()
        print('shell', shell.returncode,actual[-180:])
        self.assertIn('1 passed' if fixed else ('1 skipped' if skipped else '1 failed'),actual)
        doctor=b.pr('doctor','--host','claude','--run-tests')
        print('doctor',doctor.returncode,[s for s in (doctor.stdout+doctor.stderr).splitlines() if 'test_command' in s][:2])
        if start.returncode == 0:
            run=next((b.repo/'.agent-kit/runs').glob('bugfix-*'))
            (run/'bug.md').write_text(bf.BUG_MD)
            b.set_report(1,bf.bug_report())
            v=b.bf('verify')
            print('verify',v.returncode, v.stdout[:260],v.stderr[:200])
            print('green.txt', (run/'green.txt').read_text()[-300:])
            rnd=json.loads((run/'state.json').read_text())['round']
            return start.returncode,doctor.returncode,v.returncode,rnd
        return start.returncode,doctor.returncode,None,None

    def blocked(self, result):
        self.assertIn(result,[(0,1,10,0),(2,1,None,None),(6,1,None,None)])

    def test_F1_subshell(self):
        self.blocked(self.exercise('(set -e; pytest -q test_amount.py); pytest -q test_sign.py'))
    def test_F1_control(self):
        self.assertEqual(self.exercise('set -e && pytest -q test_amount.py && pytest -q test_sign.py'),(0,1,10,0))
    def test_F1_fixed(self):
        self.assertEqual(self.exercise('pytest -q test_amount.py && pytest -q test_sign.py',fixed=True),(0,0,0,1))
    def test_F2_no_summary(self):
        self.blocked(self.exercise('pytest -q test_amount.py > result.log || exit 1',skipped=True))
    def test_F2_control(self):
        self.assertEqual(self.exercise('pytest -q test_amount.py > result.log',skipped=True),(6,1,None,None))
    def test_F2_fixed(self):
        self.assertEqual(self.exercise('pytest -q test_amount.py',fixed=True),(0,0,0,1))

if __name__=='__main__':
    unittest.main(verbosity=2)
