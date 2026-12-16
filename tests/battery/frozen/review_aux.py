"""Run from kit root. Only temp repositories and fake verifier CLIs."""
from pathlib import Path
import unittest, sys, subprocess
sys.path[:0]=[str(Path.cwd()/'tests'),str(Path.cwd()/'plugins/core/lib')]
from helpers import RepoCase, KIT
import xvendor as xv

class Aux(unittest.TestCase):
    def setUp(self):
        self.b=RepoCase()
        self.b.setUp()
        self.addCleanup(self.b.doCleanups)

    def kit(self,mixed):
        b=self.b
        mark=b.tmp/'ran'
        d=b.tmp/'example'
        d.mkdir()
        text="""import unittest
from pathlib import Path
class Cash(unittest.TestCase):
    def test_real(self):
        Path(%r).touch()
""" % str(mark)
        if mixed:
            text+="""
class Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest('no server')
    def test_external(self):
        self.fail('not reached')
"""
        (d/'test_suite.py').write_text(text)
        r=subprocess.run([sys.executable,'-B',str(KIT/'scripts/kit'),'test'],cwd=b.tmp,
            env={**b.env,'AGENT_KIT_TEST_DIR':str(d)},text=True,capture_output=True)
        print('kit test',r.returncode,r.stderr[-300:],'body ran',mark.exists())
        self.assertIn('Ran 1 test',r.stderr)
        self.assertTrue(mark.exists())
        self.assertEqual(r.returncode,0)

    def test_S7_mixed(self):
        self.kit(True)
    def test_S7_control(self):
        self.kit(False)

    def docker(self,ignored):
        b=self.b
        b.write("Dockerfile","FROM scratch\nCOPY . /source\n")
        b.write(".agent-kit/guard.json",'{"rules":[]}')
        if ignored:
            b.write(".gitignore",".agent-kit/guard.json\n")
        rules=['**/AGENTS.md','**/CLAUDE.md','**/.claude','**/.codex','**/.agent-kit/project.md']
        b.write('.dockerignore','\n'.join(rules)+'\n')
        self.assertFalse(xv.docker_excluded('.agent-kit/guard.json',rules))
        self.assertTrue((b.repo/'.agent-kit/guard.json').is_file())
        r=b.pr('doctor','--host','claude')
        line=next(x for x in r.stdout.splitlines() if '.dockerignore' in x)
        print('Git ignored',ignored,'doctor',line)
        self.assertIn('[warn]',line)
    def test_S8_gitignored(self):
        self.docker(True)
    def test_S8_control(self):
        self.docker(False)

if __name__=='__main__':
    unittest.main(verbosity=2)
