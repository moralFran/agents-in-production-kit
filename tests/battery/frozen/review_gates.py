"""From the kit root run python3 -B /path/to/review_gates.py. Uses fake verifier CLIs."""
import sys, tempfile, subprocess, os, unittest, json
from pathlib import Path
sys.path[:0]=[str(Path.cwd()/'tests'),str(Path.cwd()/'plugins/core/lib')]
import helpers as h
import xvendor as xv
import ledger

class Checks(unittest.TestCase):
    def case(self):
        b=h.RepoCase()
        b.setUp()
        self.addCleanup(b.doCleanups)
        return b

    def decision(self,verdict):
        b=self.case()
        s=b.pr('start','--host','claude')
        self.assertEqual(s.returncode,0,s.stdout+s.stderr)
        row=h.finding('F1',priority='P1',status='deferred')
        row['response']='Pending user decision'
        b.write_findings([row])
        b.set_report(1,h.report([h.verdict('F1',verdict=verdict)]))
        r=b.pr('verify')
        st=b.state()
        log=ledger.read_lines(b.repo,'runs.jsonl')[-1]
        outcome=(r.returncode,st['round'],st['status'],log.get('failure'))
        print('verdict',repr(verdict),'result',outcome,r.stderr[:200])
        return outcome
    def test_F6_malformed(self):
        self.assertEqual(self.decision('confirmed '),(2,0,'reviewing','no-report'))
    def test_F6_control(self):
        self.assertEqual(self.decision('confirmed'),(20,1,'human_gate',None))
    def test_F6_refuted(self):
        self.assertEqual(self.decision('refuted'),(0,1,'agreed',None))

    def kit(self,skip):
        b=self.case()
        d=b.tmp/'example'
        d.mkdir()
        mark=b.tmp/'ran'
        (d/'test_suite.py').write_text("import unittest\nfrom pathlib import Path\nclass Demo(unittest.TestCase):\n    @unittest.skipIf(%s, 'feature not available')\n    def test_case(self): Path(%r).touch()\n"%(skip,str(mark)))
        proc=subprocess.run([sys.executable,'-B',str(h.KIT/'scripts/kit'),'test'], cwd=b.tmp,env={**b.env,'AGENT_KIT_TEST_DIR':str(d)},text=True,capture_output=True)
        print('kit test',proc.returncode,proc.stderr[-130:],'marker',mark.exists())
        self.assertIn('Ran 1 test',proc.stderr)
        self.assertEqual(mark.exists(),not skip)
        return proc.returncode
    def test_F7_skipped(self):
        self.assertNotEqual(self.kit(True),0)
    def test_F7_control(self):
        self.assertEqual(self.kit(False),0)

    def docker(self,include):
        b=self.case()
        b.write("Dockerfile","FROM scratch\nCOPY . /source\n")
        b.write(".agent-kit/guard.json",'{"rules":[]}')
        rules=['**/AGENTS.md','**/CLAUDE.md','**/.claude','**/.codex','**/.agent-kit']
        if include:
            rules[-1]="**/.agent-kit/project.md"
        b.write('.dockerignore','\n'.join(rules)+'\n')
        ignored=xv.docker_excluded('.agent-kit/guard.json',rules)
        self.assertEqual(ignored,not include)
        r=b.pr('doctor','--host','claude')
        print('guard.json ignored by matcher', ignored, [s for s in r.stdout.splitlines() if '.dockerignore' in s])
        self.assertIn('.dockerignore',r.stdout)
        return [s for s in r.stdout.splitlines() if '.dockerignore' in s][0]
    def test_F8_project_file_only(self):
        self.assertIn('[warn]',self.docker(True))
    def test_F8_control(self):
        self.assertIn('[ok  ]',self.docker(False))

if __name__=='__main__':
    unittest.main(verbosity=2)
