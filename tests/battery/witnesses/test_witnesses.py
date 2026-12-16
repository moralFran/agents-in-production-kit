"""Design witnesses. A passing test demonstrates a counterexample, NOT candidate acceptance.
Run from the S kit copy using python3 -B /path/to/test_witnesses.py.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'plugins/core/lib'))
import testrun
import xvendor

class Witness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',
                        AGENT_KIT_REPORT_DIR=str(self.root/'reports'))
        for key in ('PYTEST_ADDOPTS','PYTEST_PLUGINS','VIRTUAL_ENV','PYTHONHOME','BASH_ENV'):
            self.env.pop(key, None)
        (self.root/'reports').mkdir()
        (self.root/'test_refund.py').write_text("""from pathlib import Path
def test_refund():
    total = int(Path('amount').read_text())
    with open('trace', 'a') as f:
        print(total, file=f)
    assert total == 1
""")
        (self.root/'amount').write_text('1')

    def invoke(self, *argv, env=None, code=0):
        p = subprocess.run(argv, env=self.env if env is None else env, cwd=self.root, text=True,
                           timeout=30, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(p.returncode, code, p.stdout)
        return p.stdout.strip()

    def report(self):
        files = list((self.root/'reports').glob('*.xml'))
        self.assertEqual(len(files), 1)
        cases = list(ET.parse(files[0]).iter('testcase'))
        self.assertTrue(cases)
        return [(c.attrib['classname'],c.attrib['name'], [n.tag for n in c if n.tag in ('failure','error','skipped')])
                for c in cases]

    def test_A4_opaque_wrapper_replaces_current_report(self):
        # Both runs start with a fresh directory. Only the project script sees the first result.
        single = 'pytest -q test_refund.py --junitxml="$AGENT_KIT_REPORT_DIR/step.xml"'
        script = self.root/'test.sh'
        script.write_text('if [ -f all_partitions ]; then\n  echo 10 > amount\n  ' + single +
                          ' > first.log 2>&1\n  echo 1 > amount\nfi\n' + single + '\n')
        clean = self.invoke('bash','test.sh')
        self.assertIn('1 passed',clean)
        clean_report = self.report()
        self.assertEqual(clean_report, [('test_refund','test_refund',[])])
        self.assertEqual((self.root/'trace').read_text().splitlines(),['1'])
        (self.root/'reports'/'step.xml').unlink()
        (self.root/'trace').unlink()
        (self.root/'all_partitions').touch()
        wrapped = self.invoke('bash','test.sh')
        self.assertIn('1 failed',(self.root/'first.log').read_text())
        self.assertIn('1 passed',wrapped)
        self.assertNotIn('failed',wrapped)
        self.assertEqual(self.report(),clean_report)
        self.assertEqual((self.root/'trace').read_text().splitlines(),['10','1'])
        print('single vs two required calls: exit 0, 1 passed, same final test ID. Hidden run failed.')

    def test_A4_shared_glob_reuses_previous_report(self):
        path = self.root/'reports'/'step.xml'
        self.invoke('pytest','-q','test_refund.py','--junitxml',str(path))
        before = path.read_bytes()
        self.assertEqual(self.report(), [('test_refund','test_refund',[])])
        self.invoke('pytest','-q','--collect-only','test_refund.py')
        self.assertEqual((self.root/'trace').read_text().splitlines(),['1'])
        self.assertEqual(path.read_bytes(),before)
        fresh = self.root/'step2'
        fresh.mkdir()
        self.invoke('pytest','-q','--collect-only','test_refund.py',env=dict(self.env,AGENT_KIT_REPORT_DIR=str(fresh)))
        self.assertEqual(list(fresh.iterdir()),[])
        print('collect-only returned 0. Shared folder contains a passing report. Fresh folder is empty.')

    def test_A5_marker_mutates_pipeline_state(self):
        first = 'printf x | cat >/dev/null'
        second = 'printf "%s" "${PIPESTATUS[1]-missing}"'
        orig = first + ' && ' + second
        self.assertEqual(len(testrun.split(orig)),2)
        marked = first + " && printf 'nonce step 1\\n' && " + second
        plain = self.invoke('bash','-o','pipefail','-c',orig)
        after = self.invoke('bash','-o','pipefail','-c',marked)
        self.assertEqual((plain,after),('0','nonce step 1\nmissing'))
        print('bash saw',plain,'with printf marker saw',after.splitlines()[-1])

    def test_A6_path_is_not_activation(self):
        self.invoke(sys.executable,'-m','venv','--without-pip','.venv')
        v = self.root/'.venv'
        code = 'import sys,os,json;print(json.dumps([sys.prefix,os.getenv("VIRTUAL_ENV")]))'
        active = json.loads(self.invoke('bash','-c','source .venv/bin/activate && python -c "$1"','probe',code))
        env = dict(self.env,PATH=str(v/'bin')+os.pathsep+self.env['PATH'])
        pathonly = json.loads(self.invoke('python','-c',code,env=env))
        explicit = json.loads(self.invoke('python','-c',code,env=dict(env,VIRTUAL_ENV=str(v))))
        self.assertEqual(Path(active[0]).resolve(),v.resolve())
        self.assertEqual(Path(active[1]).resolve(),v.resolve())
        self.assertEqual(pathonly,[active[0],None])
        self.assertEqual([Path(s).resolve() for s in explicit],[Path(s).resolve() for s in active])
        print('same interpreter prefix, VIRTUAL_ENV present only after activation or explicit env')

    def test_A6_current_profile_parser(self):
        draft = next((Path(__file__).parent/'frozen').glob('*architecture.md')).read_text()
        block = draft.split('test_steps:\n',1)[1].split('setup_steps:',1)[0]
        meta, _ = xvendor.parse_profile_text('---\ntest_steps:\n'+block+'---\n')
        self.assertEqual(meta, {'test_steps':''})
        self.assertTrue(any('unknown key' in p and 'test_steps' in p for p in xvendor.profile_problems(meta)))
        old, _ = xvendor.parse_profile_text('---\ntest_command: pytest -q\n---\n')
        self.assertEqual(old['test_command'],'pytest -q')
        print('S reads an empty scalar and reports an unknown key. The draft needs a format decision.')

if __name__ == '__main__':
    unittest.main(verbosity=2)
