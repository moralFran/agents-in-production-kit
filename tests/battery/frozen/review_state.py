"""Run with python3 -B /path/to/review_state.py in the kit root. Only temporary repos and disposable test roots."""
import sys, subprocess, os, json, unittest, time, tarfile
from pathlib import Path
sys.path[:0]=[str(Path.cwd()/'tests'),str(Path.cwd()/'plugins/core/lib')]
import test_lock as tl
import test_scorecard as ts
import ledger

class Lock(unittest.TestCase):
    def setUp(self):
        if os.geteuid()==0:
            self.skipTest("Run as a regular user")
        b=self.b=tl.EleventhReview()
        b.setUp()
        self.addCleanup(b.doCleanups)
        self.target=b.repo_at(b.tmp/'workspace'/'demo')
        (self.target/'.agent-kit/guard.json').write_text(json.dumps({"rules":[{"id":"read-test","command":"git","args":["status"],"reason":"test fixture only"}]}))
        path,digest,_,_=b.plan(self.target)
        fixture=b.tmp/'bundle'
        fixture.mkdir()
        with tarfile.open(path) as archive:
            for member in archive:
                self.assertTrue(member.isfile() and (fixture/member.name).resolve().is_relative_to(fixture))
                dst=fixture/member.name
                dst.parent.mkdir(parents=True,exist_ok=True)
                dst.write_bytes(archive.extractfile(member).read())
        s=subprocess.run([sys.executable,'-I','-S',str(fixture/'install.py'),'install',digest],env=b.env,capture_output=True,text=True)
        self.assertEqual(s.returncode,0,s.stdout+s.stderr)
        self.assertEqual(b.lock('status').returncode,0)
    def decision(self, args):
        b=self.b
        top=subprocess.check_output(['git',*args,'rev-parse','--show-toplevel'],cwd=b.tmp,text=True).strip()
        self.assertEqual(Path(top).resolve(),self.target)
        line='git '+' '.join(args)+' status'
        got=b.both(line,cwd=b.tmp)
        print('Target',top,'locked + plugin',got)
        self.assertEqual(got,['deny','deny'])
    def test_F3_relative_chain(self):
        self.decision(['-C','workspace','-C','demo'])
    def test_F3_control(self):
        self.decision(['-C','workspace/demo'])
        self.assertEqual(self.b.both('git status',cwd=self.b.tmp),['allow','allow'])

    def drift(self,rel):
        b=self.b
        path=b.kit/'plugins/core/lib'/rel
        path.write_text(path.read_text()+'\nCHECK_VERSION = 2\n')
        b.kit_git('commit','-qam','update administrative code')
        s=b.lock('status')
        print('modified', rel, [line for line in s.stdout.splitlines() if line.startswith('code:')])
        self.assertNotIn("code: same as the kit's HEAD",s.stdout)
        self.assertIn("differs",s.stdout)
    def test_F9_admin_drift(self):
        self.drift('lock_install.py')
    def test_F9_control(self):
        self.drift('hooklog.py')

class Records(unittest.TestCase):
    def setUp(self):
        self.b=ts.ScoreCase()
        self.b.setUp()
        self.addCleanup(self.b.doCleanups)
    def record(self):
        root=self.b.repo
        return ledger.record_run(root,root/'pr-review-sample','pr-review',dict(status='agreed',round=1,kit={'content':'sample'},history=[]),prints={'files':{'app.py':{'added':[ledger.line_hash(b'    return -total')],'removed':[]}},'cut':False})
    def later(self, linked):
        b=self.b
        self.assertTrue(self.record())
        dest=b.repo
        if linked:
            dest=b.tmp/'wt'
            b.git('worktree','add','-q','-b','hotfix',str(dest))
        target=dest/'app.py'
        target.write_text(target.read_text().replace('return -total','return total'))
        date=f"{int(time.time())+120} +0000"
        subprocess.run(['git','commit','-q','-am','fix: refund amount'],cwd=dest,env={**b.env,'GIT_COMMITTER_DATE':date,'GIT_AUTHOR_DATE':date},check=True)
        sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=dest,text=True).strip()[:10]
        result=b.sc('--json',cwd=dest)
        self.assertEqual(result.returncode,0,result.stderr)
        card=json.loads(result.stdout)
        self.assertEqual(card['runs'],1)
        print('HEAD',sha,'run count',card['runs'],'later',card['later'])
        self.assertEqual([(o['label'],o['hits'][0]['id']) for o in card['later']],[('escaped',sha)])
    def test_F4_other_head(self):
        self.later(True)
    def test_F4_control(self):
        self.later(False)
    def ignored(self, pattern):
        b=self.b
        b.write('.agent-kit/ledger/.gitignore',pattern)
        ok=self.record()
        visible=b.git('ls-files','--others','--exclude-standard','--','.agent-kit/ledger')
        print('written',ok,'visible to git',visible.splitlines())
        self.assertNotIn('runs.jsonl',visible)
        self.assertNotIn('lines/',visible)
        return ok
    def test_F5_indent(self):
        self.ignored('  *\n')
    def test_F5_control(self):
        self.assertTrue(self.ignored('*\n'))
    def test_F5_negative_control(self):
        self.assertFalse(self.ignored('*\n!runs.jsonl\n'))

if __name__=='__main__':
    unittest.main(verbosity=2)
