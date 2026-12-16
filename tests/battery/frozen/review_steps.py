"""Two further checks on what each step proves. Run in a kit copy with python3 -Bu /path/to/review_steps.py.
Uses isolated Git fixtures and real pytest. It sets isolate_commands to false in these fixtures only.
"""
from pathlib import Path
import os,sys,subprocess,unittest
sys.path[:0]=[str(Path.cwd()/'tests'),str(Path.cwd()/'plugins/core/lib')]
from helpers import PROFILE
import test_bugfix as bf

class Steps(unittest.TestCase):
    def setUp(self):
        b=self.b=bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        b.replace_base_profile(PROFILE.replace('language: en','language: en\nisolate_commands: false'))
        b.write('test_amount.py','from app import refund\ndef test_amount(): assert refund(10)==10\n')
        b.write('test_ok.py','def test_ok(): pass\n')

    def run_cmd(self,cmd):
        b=self.b
        bash=subprocess.run(['bash','-o','pipefail','-c',cmd],cwd=b.repo,env=b.env,capture_output=True,text=True,timeout=30)
        print('command',cmd,'bash',bash.returncode, 'summary',[x for x in (bash.stdout+bash.stderr).splitlines() if ' in 0.' in x])
        started=b.bf('start','--host','claude','--test-cmd',cmd)
        print('start',started.returncode,started.stderr[:135],started.stdout[:200])
        if started.returncode==0:
            red=next((b.repo/'.agent-kit/runs').glob('bugfix-*/red.txt')).read_text()
            print('red',red[-280:])
        return bash,started.returncode

    def prior(self,flag):
        b=self.b
        b.write('test_cli.py',"""import subprocess
def test_cli():
    assert subprocess.run(['pytest','-q','test_amount.py']).returncode==1
""")
        b.write('test_import.py','import module_which_does_not_exist_39526\n')
        bash,rc=self.run_cmd("pytest "+flag+" test_cli.py && pytest -q --continue-on-collection-errors test_ok.py test_import.py")
        self.assertIn('1 passed, 1 error',bash.stdout)
        self.assertEqual(bash.returncode,1)
        self.assertEqual(rc,6)
    def test_S9_nested(self):
        self.prior('-qs')
    def test_S9_control(self):
        self.prior('-q')

    def test_S10_exec(self):
        bash,rc=self.run_cmd('exec pytest -q test_ok.py && pytest -q test_amount.py')
        self.assertEqual(bash.returncode,0)
        self.assertNotIn('1 failed',bash.stdout)
        self.assertIn(rc,(2,5,6))
    def test_S10_control(self):
        bash,rc=self.run_cmd('pytest -q test_ok.py && pytest -q test_amount.py')
        self.assertEqual((bash.returncode,rc),(1,0))
if __name__=='__main__':
    unittest.main(verbosity=2)
