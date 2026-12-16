"""Run from the kit's root with python3 -Bu /path/to/review_s.py.
Disposable Git repos, actual Bash, pytest and Node, fake verifier only. No live calls.
The checks assert correct behavior. Failing tests show the reproduced defects.
"""
import os, shutil, sys, subprocess, json, unittest
from pathlib import Path
sys.path[:0]=[str(Path.cwd()/'tests'),str(Path.cwd()/'plugins/core/lib')]
from helpers import PROFILE, KIT
import test_bugfix as bf
import xvendor as xv

AMOUNT="""import app
def test_amount():
    assert app.refund(10)==10
"""
SIGN="""import app
def test_sign():
    assert app.refund(10)>0
"""
CASE="""import app, os
from pathlib import Path
def test_amount():
    p = Path(os.getenv('CASE_DIR', '.'))/'case-amount'
    amount = int(p.read_text()) if p.exists() else 1
    print('amount_checked',amount)
    assert app.refund(amount)==amount
"""
LOAD="""import app, os
def test_amount():
    amount = int(os.environ["AMOUNT"])
    print('amount_checked',amount)
    assert app.refund(amount)==amount
"""
SKIP="""import pytest, app
@pytest.mark.skipif(getattr(app,'DISABLED',False),reason='unavailable')
def test_amount():
    assert app.refund(10)==10
"""
TAP="""const {test}=require('node:test');
const assert=require('node:assert/strict');
const app=require('./app.cjs');
test('amount',{skip:app.disabled},()=>assert.equal(app.refund(10),10));
"""

class Review(unittest.TestCase):
    def setup_repo(self,cmd):
        b=bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        q="'" if '"' in cmd else '"'
        profile=PROFILE.replace('"python3 -c \'print(42)\'"',q+cmd+q)
        if os.getenv("PLAIN")=="1":
            (b.tmp/"temp").mkdir()
            b.env["TMPDIR"]=str(b.tmp/"temp")+"/"
            profile=profile.replace("language: en","language: en\nisolate_commands: false")
        b.replace_base_profile(profile)
        print('\ncommand',cmd)
        return b

    def exercise(self,cmd,body=AMOUNT,extras=None,mode="amount",suite=False):
        b=self.setup_repo(cmd)
        if mode=='tap':
            b.write("app.cjs","exports.refund=x=>-x;\n")
            b.git("add","app.cjs")
            b.git("commit","-qm","add JS function")
            b.write('test.cjs',TAP)
        else:
            b.write('test_amount.py',body)
        if suite:
            b.write("test_sign.py",SIGN)
        for k,v in (extras or {}).items():
            b.write(k,v)
        start=b.bf("start","--host","claude","--test-cmd","pytest -q test_sign.py" if suite else cmd)
        if mode=='tap':
            b.write('app.cjs','exports.refund=x=>1;\nexports.disabled=true;\n')
        else:
            b.write('app.py','def refund(total): return 1\n'+('DISABLED=True\n' if mode=='skip' else ''))
        # Fresh copy of exactly the files of the attempted fix for the reference shell.
        work=b.tmp/'reference'
        shutil.copytree(b.repo,work,ignore=shutil.ignore_patterns('.git','.agent-kit','__pycache__'))
        temp=b.tmp/'bash-tmp'
        temp.mkdir()
        plain=subprocess.run(['bash','-o','pipefail','-c',cmd],cwd=work,env={**b.env,'TMPDIR':str(temp)+'/'},
                             capture_output=True,text=True,timeout=30)
        result=(work/'result.log').read_text() if (work/'result.log').exists() else plain.stdout+plain.stderr
        print('bash',plain.returncode, 'evidence', [s for s in result.splitlines() if any(k in s for k in ('amount_checked','1 failed','1 skipped','# pass','# skipped','not ok'))])
        expected={'tap':'# skipped 1','skip':'1 skipped'}.get(mode,'1 failed')
        self.assertIn(expected,result)
        if body in (LOAD,CASE):
            self.assertIn("amount_checked 10",result)
            self.assertEqual(plain.returncode,1)
        doctor=b.pr('doctor','--host','claude','--run-tests')
        print('start',start.returncode,start.stderr[:140],'doctor',doctor.returncode,
              [s[:240] for s in doctor.stdout.splitlines() if 'test_command' in s])
        if start.returncode:
            return start.returncode,doctor.returncode,None,None
        d=next((b.repo/'.agent-kit/runs').glob('bugfix-*'))
        (d/'bug.md').write_text(bf.BUG_MD)
        b.set_report(1,bf.bug_report())
        v=b.bf('verify')
        st=json.loads((d/'state.json').read_text())
        out=(d/('suite.txt' if suite else 'green.txt')).read_text()
        print('verify',v.returncode,st['status'],'round',st['round'],'result',out[-425:])
        return 0,doctor.returncode,v.returncode,st['round']

    def reject(self,got,suite=False):
        self.assertIn(got,[(0,1,10,int(suite)),(2,1,None,None),(6,1,None,None)])

    def test_S1_private_tmp(self):
        self.reject(self.exercise('export CASE_DIR="$TMPDIR" && printf 10 > "$CASE_DIR/case-amount" && pytest -qs test_amount.py',CASE))
    def test_S1_control(self):
        self.assertEqual(self.exercise('export CASE_DIR="$PWD" && printf 10 > "$CASE_DIR/case-amount" && pytest -qs test_amount.py',CASE),(0,1,10,0))

    def test_S2_replay(self):
        self.reject(self.exercise('source env.sh && printf 1 > next-amount && pytest -qs test_amount.py',LOAD,
                                  {'env.sh':'export AMOUNT=$(cat next-amount)\n','next-amount':'10'}))
    def test_S2_control(self):
        self.assertEqual(self.exercise('source env.sh && printf 1 > other-amount && pytest -qs test_amount.py',LOAD,
                                      {'env.sh':'export AMOUNT=$(cat next-amount)\n','next-amount':'10'}),(0,1,10,0))

    def test_S3_lookup(self):
        self.reject(self.exercise('$(which pytest) -q test_amount.py > result.log',SKIP,mode='skip'))
    def test_S3_control(self):
        self.assertEqual(self.exercise('pytest -q test_amount.py > result.log',SKIP,mode='skip'),(6,1,None,None))

    def test_S4_pipe(self):
        self.reject(self.exercise("bash -c 'pytest -q test_amount.py|tee result.log >/dev/null'",suite=True),suite=True)
    def test_S4_control(self):
        self.assertEqual(self.exercise("bash -c 'pytest -q test_amount.py | tee result.log >/dev/null'",suite=True),(0,1,10,1))

    def test_S5_verbose(self):
        self.reject(self.exercise('echo Result: $(pytest -v test_amount.py)',suite=True),suite=True)
    def test_S5_control(self):
        self.assertEqual(self.exercise('echo Result: $(pytest -q test_amount.py)',suite=True),(0,1,10,1))

    def test_S6_tap_skipped(self):
        self.reject(self.exercise("node --test --test-reporter=tap test.cjs",mode='tap'))
    def test_S6_control(self):
        b=self.setup_repo("node --test --test-reporter=tap test.cjs")
        b.write('test.cjs',TAP)
        b.write('app.cjs','exports.refund=x=>x;\nexports.disabled=false;\n')
        r=b.pr('doctor','--host','claude','--run-tests')
        print('doctor',r.returncode,[s[:240] for s in r.stdout.splitlines() if 'test_command' in s])
        self.assertEqual(r.returncode,0,r.stderr+r.stdout)

if __name__=='__main__':
    unittest.main(verbosity=2)
