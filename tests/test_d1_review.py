"""Independent review of D1 (16/12/2026): D1 to D5, with the reviewer's tests and controls. D3 runs its scenario
with a report lost at run time, since two report options are now refused before anything runs.
"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
sys.path[:0]=[str(Path.cwd()/'tests'),str(Path.cwd()/'plugins/core/lib')]
import test_bugfix as bf
from helpers import PROFILE
import testrun as tr
import xvendor as xv

GOOD = 'def refund(total): return total\n'
TEST = 'import app\ndef test_refund(): assert app.refund(10)==10\n'
OK = 'def test_health(): pass\n'
CMD = 'pytest -q test_refund.py'

class Flow(unittest.TestCase):
    def project(self, cmd=CMD):
        b=bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        p=PROFILE.replace("python3 -c 'print(42)'",cmd)
        if os.getenv('PLAIN')=='1':
            p=p.replace('language: en','language: en\nisolate_commands: false')
        b.replace_base_profile(p)
        return b

    def red(self,b,cmd=CMD,preexisting=False):
        start=b.bf('start','--host','claude','--test-cmd',cmd)
        self.assertEqual(start.returncode,0,start.stdout+start.stderr)
        d,=(b.repo/'.agent-kit/runs').glob('bugfix-*')
        st=json.loads((d/'state.json').read_text())
        print(self._testMethodName, 'red ids',st['red_ids'],'protected',st['red_files'],flush=True)
        (d/'bug.md').write_text(bf.BUG_MD)
        b.set_report(1,bf.bug_report(preexisting=preexisting))
        return d

    def verify(self,b,d):
        r=b.bf('verify')
        st=json.loads((d/'state.json').read_text())
        got=r.returncode,st['status'],st['round']
        print('verify',got,flush=True)
        return got

    def unchanged_test(self,edit):
        b=self.project()
        b.write('test_refund.py',TEST)
        b.git('add','test_refund.py')
        b.git('commit','-qm','existing reproducer')
        b.write('test_health.py',OK)
        d=self.red(b,'pytest -q test_refund.py test_health.py')
        if edit:
            b.write('test_refund.py',TEST.replace('==10','==-10'))
        else:
            b.write('app.py',GOOD)
        got=self.verify(b,d)
        if edit:
            self.assertIn(got[0],(2,10))
            self.assertEqual(got[2],0)
        else:
            self.assertEqual(got,(0,'accepted',1))

    def test_D1_existing_test_changed(self):
        self.unchanged_test(True)
    def test_D1_control(self):
        self.unchanged_test(False)

    def waiver(self,mode):
        suite='pytest -q test_suite.py'
        if mode=='lost-report':                 # a report that goes missing while the plan runs (a plugin turns it off)
            suite='pytest -q test_health.py && '+suite
        b=self.project(suite)
        b.write('test_refund.py',TEST)
        b.write('test_health.py',OK)
        b.write('test_suite.py','def test_service(service_fixture_missing): pass\n' if mode=='fixture'
                else 'def test_service(): assert False\n')
        if mode=='lost-report':
            b.write('conftest.py','import pytest, os\n@pytest.hookimpl(tryfirst=True)\ndef pytest_configure(config):\n'
                    '    if "test_health.py" in " ".join(config.args):\n        config.option.xmlpath = None\n')
        d=self.red(b,preexisting=True)
        b.write('app.py',GOOD)
        got=self.verify(b,d)
        log=(d/'suite.txt').read_text()
        print('evidence', [s[:160] for s in log.splitlines() if 'evidence:' in s or 'suite:' in s],flush=True)
        if mode=='fixture':
            self.assertIn("fixture 'service_fixture_missing' not found",log)
        if mode=='lost-report':
            self.assertIn('pytest wrote no report',log)
            self.assertIn('1 failed',log)
        self.assertEqual(got[0],0 if mode=='assertion' else 10)

    def test_D2_fixture_is_not_waivable(self):
        self.waiver('fixture')
    def test_D2_control_preexisting_assertion(self):
        self.waiver('assertion')
    def test_D3_earlier_inconclusive_step(self):
        self.waiver('lost-report')

    def test_D3_two_reports_are_refused_before_anything_runs(self):
        b=self.project('pytest -q test_health.py --junitxml=first.xml --junitxml=second.xml && pytest -q test_suite.py')
        b.write('test_refund.py',TEST)
        b.write('test_health.py',"from pathlib import Path\nPath('ran').touch()\ndef test_health(): pass\n")
        r=b.bf('start','--host','claude','--test-cmd',CMD)
        self.assertEqual(r.returncode,2,r.stdout+r.stderr)
        self.assertIn('test plan refused at step 1 (field): the step names more than one JUnit report',r.stderr)
        self.assertFalse(list((b.repo/'.agent-kit/runs').glob('bugfix-*')))
        self.assertFalse((b.repo/'ran').exists())
    def test_D3_control_no_inconclusive_step(self):
        self.waiver('assertion')

    def directory(self, missing):
        suite='cd package && cd .. && pytest -q test_health.py'
        b=self.project(suite)
        if not missing:
            b.write('package/README','exists\n')
        b.write('test_health.py',OK)
        ref=subprocess.run(['bash','-o','pipefail','-c',suite],cwd=b.repo,env=b.env,capture_output=True,text=True)
        self.assertEqual(ref.returncode,int(missing))
        dr=b.pr('doctor','--host','claude','--run-tests')
        print('bash',ref.returncode,'doctor',dr.returncode,[s[:165] for s in dr.stdout.splitlines() if 'test_command' in s],flush=True)
        self.assertEqual(dr.returncode,ref.returncode)

    def test_D4_directory_missing(self):
        self.directory(True)
    def test_D4_control(self):
        self.directory(False)

    def launcher(self, wrapped):
        b=self.project('pytest -q test_health.py')
        b.write('test_health.py',OK)
        b.write('test_refund.py',"""import os,app
def test_refund():
    total=int(os.getenv('TOTAL','1'))
    print('total tested',total)
    assert app.refund(total)==total
""")
        b.write('tools/pytest',"""#!/bin/sh
TOTAL=10 pytest "$@"
TOTAL=1 pytest "$@"
""")
        (b.repo/'tools/pytest').chmod(0o755)
        cmd=('./tools/pytest' if wrapped else 'pytest')+' -qs test_refund.py'
        start=b.bf('start','--host','claude','--test-cmd',cmd)
        if wrapped and start.returncode in (2,6):
            self.assertFalse(list((b.repo/'.agent-kit/runs').glob('bugfix-*')))
            return
        self.assertEqual(start.returncode,0,start.stdout+start.stderr)
        d,=(b.repo/'.agent-kit/runs').glob('bugfix-*')
        (d/'bug.md').write_text(bf.BUG_MD)
        b.set_report(1,bf.bug_report())
        b.write('app.py','def refund(total): return 1\n' if wrapped else GOOD)
        got=self.verify(b,d)
        green=(d/'green.txt').read_text()
        print('pytest', [s for s in green.splitlines() if '1 failed in' in s or '1 passed in' in s],flush=True)
        if wrapped:
            self.assertIn('1 failed',green)
            self.assertIn('1 passed',green)
            self.assertEqual((got[0],got[2]),(10,0))
        else:
            self.assertEqual(got,(0,'accepted',1))

    def test_D5_opaque_launcher(self):
        self.launcher(True)
    def test_D5_control(self):
        self.launcher(False)


class SecondReview(unittest.TestCase):
    """Re-review of 16/12/2026, the reviewer's cases for R1 (a pytest root below the step's folder) and R4 (`--`)."""
    project, red, verify = Flow.project, Flow.red, Flow.verify
    AMOUNT='from subject import refund\ndef test_refund(): assert refund(10) == 10\n'

    def nested(self, edit, cmd='pytest -q unit/test_refund.py', homonym=True):
        b=self.project('pytest -q test_health.py')
        b.write('unit/pytest.ini','[pytest]\n')
        b.write('unit/test_refund.py',self.AMOUNT)
        b.write('unit/subject.py','def refund(total): return -total\n')
        if homonym:
            b.write('test_refund.py',OK)
        b.git('add','-A')
        b.git('commit','-qm','two pytest roots')
        b.write('test_health.py',OK)
        d=self.red(b,cmd)
        self.assertIn('unit/test_refund.py',json.loads((d/'state.json').read_text())['red_sources'])
        if edit:
            b.write('unit/test_refund.py',self.AMOUNT.replace('== 10','== -10'))
            got=self.verify(b,d)
            self.assertEqual((got[0],got[2]),(2,0))
        else:
            b.write('unit/subject.py',GOOD)
            self.assertEqual(self.verify(b,d),(0,'accepted',1))

    def test_R1_the_real_test_file_is_protected(self):
        self.nested(True)
    def test_R1_a_real_fix_is_accepted(self):
        self.nested(False)
    def test_R1_root_below_the_invocation_folder(self):
        self.nested(False,homonym=False)
    def test_R1_control_explicit_cd(self):
        self.nested(False,'cd unit && pytest -q test_refund.py',homonym=False)

    def linked(self, retarget):
        b=self.project('pytest -q test_health.py')
        b.write('cases/strict.py',TEST)
        b.write('cases/loose.py','import app\ndef test_refund(): assert app.refund(10)==-10\n')
        (b.repo/'test_refund.py').symlink_to('cases/strict.py')
        b.git('add','-A')
        b.git('commit','-qm','a linked test')
        b.write('test_health.py',OK)
        d=self.red(b,'pytest -q test_refund.py')
        if retarget:
            (b.repo/'test_refund.py').unlink()
            (b.repo/'test_refund.py').symlink_to('cases/loose.py')
        else:
            b.write('app.py',GOOD)
        self.assertEqual(self.verify(b,d),(2,'red',0) if retarget else (0,'accepted',1))

    def test_R1_a_linked_test_cannot_point_elsewhere(self):
        self.linked(True)
    def test_R1_control_linked_test(self):
        self.linked(False)

    def folder_link(self, change, homonym):
        """Final review, L1 and L2: `tests -> qa` is a link to a folder, and another package has the same file name."""
        b=self.project('pytest -q test_health.py')
        b.write('qa/test_refund.py',TEST)
        b.write('loose/test_refund.py','import app\ndef test_refund(): assert app.refund(10)==-10\n')
        (b.repo/'tests').symlink_to('qa',target_is_directory=True)
        if homonym:
            b.write('service/tests/test_refund.py',OK)
        b.git('add','-A')
        b.git('commit','-qm','a linked folder of tests')
        b.write('test_health.py',OK)
        d=self.red(b,'PYTHONPATH=. pytest -q tests/test_refund.py')
        if change=='assertion':
            b.write('qa/test_refund.py',TEST.replace('==10','==-10'))
        elif change=='link':
            (b.repo/'tests').unlink()
            (b.repo/'tests').symlink_to('loose',target_is_directory=True)
        else:
            b.write('app.py',GOOD)
        self.assertEqual(self.verify(b,d),(0,'accepted',1) if change=='fix' else (2,'red',0))

    def test_L1_a_test_behind_a_folder_link_is_protected(self):
        for change in ('assertion','link','fix'):
            for homonym in (True,False):
                with self.subTest(change=change,homonym=homonym):
                    self.folder_link(change,homonym)

    def test_L1_a_test_outside_the_copy_is_no_proof(self):
        with tempfile.TemporaryDirectory() as t:
            copy=Path(t).resolve()/'copy'
            (copy/'sub').mkdir(parents=True)
            (copy.parent/'test_out.py').write_text('')
            (copy/'test_out.py').symlink_to(copy.parent/'test_out.py')
            (copy/'test_in.py').write_text('')
            got=xv.case_files((tr.Case('a','fail','test_out.py'),tr.Case('b','fail','test_in.py'),
                               tr.Case('c','pass','test_in.py'),tr.Case('d','fail','../test_out.py')),copy)
            self.assertEqual([c.files for c in got],[(),('test_in.py',),(),()])

    def linked_suite(self, change):
        """Backlog item of the last review: `current -> v1`, each suite with its own pytest.ini and the same test id. The
        report names the file from v1, so the link is not in it."""
        b=self.project('pytest -q test_health.py')
        for name,body in (('v1',TEST),('v2','import app\ndef test_refund(): assert app.refund(10)==-10\n')):
            b.write(name+'/pytest.ini','[pytest]\npythonpath = ..\n')
            b.write(name+'/test_refund.py',body)
        (b.repo/'current').symlink_to('v1',target_is_directory=True)
        (b.repo/'other').symlink_to('docs',target_is_directory=True)
        b.git('add','-A')
        b.git('commit','-qm','two suites and a link to the current one')
        b.write('test_health.py',OK)
        d=self.red(b,'pytest -q current/test_refund.py')
        if change=='link':
            (b.repo/'current').unlink()
            (b.repo/'current').symlink_to('v2',target_is_directory=True)
        else:
            b.write('app.py',GOOD)
            (b.repo/'other').unlink()                   # a link that does not lead to the test may change
        self.assertEqual(self.verify(b,d),(2,'red',0) if change=='link' else (0,'accepted',1))

    def test_L3_the_link_to_the_suite_cannot_change(self):
        self.linked_suite('link')
    def test_L3_control_a_real_fix(self):
        self.linked_suite('fix')

    def launcher(self, entry, wrapper):
        """`entry`: how the project's tools folder is in PATH; `wrapper`: whether it holds a script named pytest."""
        b=self.project('pytest -q test_health.py')
        b.write('test_health.py',OK)
        b.write('test_amount.py',"import os, app\ndef test_amount():\n    n = int(os.environ.get('AMOUNT', '10'))\n"
                "    assert app.refund(n)==n\n")
        if wrapper:
            real=shutil.which('pytest')
            b.write('tools/pytest',f'#!/bin/sh\nAMOUNT=10 "{real}" "$@"\nAMOUNT=1 "{real}" "$@"\n')
            (b.repo/'tools/pytest').chmod(0o755)
        b.env['PATH']=(str(b.repo/'tools') if entry=='absolute' else 'tools')+os.pathsep+b.env['PATH']
        if wrapper:
            r=b.bf('start','--host','claude','--test-cmd','pytest -q test_amount.py')
            self.assertEqual(r.returncode,6,r.stdout+r.stderr)
            self.assertIn("not pytest's own entry script",r.stderr)
            return
        d=self.red(b,'pytest -q test_amount.py')
        b.write('app.py',GOOD)
        self.assertEqual(self.verify(b,d),(0,'accepted',1))

    def test_R2_a_project_script_found_through_path_is_not_pytest(self):
        for entry in ('relative','absolute'):
            with self.subTest(entry=entry):
                self.launcher(entry,True)
    def test_R2_control_installed_pytest(self):
        for entry in ('relative','absolute'):
            with self.subTest(entry=entry):
                self.launcher(entry,False)

    def test_R2_control_a_virtualenv_inside_the_project(self):
        """The usual case: pytest from the project's own .venv, active in PATH or called by its path."""
        real=Path(shutil.which('pytest')).resolve()
        python=real.read_text().splitlines()[0][2:].strip()
        if not os.path.isabs(python) or not os.path.exists(python):
            self.skipTest('needs a pytest entry script with a Python interpreter line')
        site=subprocess.run([python,'-c','import pytest,os;print(os.path.dirname(os.path.dirname(pytest.__file__)))'],
                            capture_output=True,text=True,check=True).stdout.strip()
        for cmd in ('pytest -q test_refund.py','.venv/bin/pytest -q test_refund.py','.venv/bin/python -m pytest -q test_refund.py'):
            with self.subTest(cmd=cmd):
                b=bf.BugFix()
                b.setUp()
                self.addCleanup(b.doCleanups)
                b.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'",'pytest -q test_health.py')
                                       .replace('language: en','language: en\nworktree_links: .venv'))
                venv=b.repo/'.venv'
                subprocess.run([python,'-m','venv','--without-pip',str(venv)],check=True)
                lib,=venv.glob('lib/python*/site-packages')
                (lib/'base.pth').write_text(site+'\n')
                script=venv/'bin'/'pytest'
                script.write_text(f'#!{venv}/bin/python\n'+'\n'.join(real.read_text().splitlines()[1:])+'\n')
                script.chmod(0o755)
                b.write('.gitignore','.venv\n')
                b.git('add','.gitignore')
                b.git('commit','-qm','ignore the venv')
                b.env['PATH']=str(venv/'bin')+os.pathsep+b.env['PATH']
                b.write('test_health.py',OK)
                b.write('test_refund.py',TEST)
                d=self.red(b,cmd)
                b.write('app.py',GOOD)
                self.assertEqual(self.verify(b,d),(0,'accepted',1))

    def test_R2_the_entry_scripts_installers_write(self):
        body=("# -*- coding: utf-8 -*-\nimport re\nimport sys\nfrom pytest import console_main\n"
              "if __name__ == '__main__':\n    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
              "    sys.exit(console_main())\n")
        long="#!/bin/sh\n'''exec' \"/usr/a folder/python3\" \"$0\" \"$@\"\n' '''\n"
        with tempfile.TemporaryDirectory() as t:
            copy=Path(t).resolve()/'copy'
            script=copy/'bin'/'pytest'
            script.parent.mkdir(parents=True)
            for head,ok in (('#!/usr/bin/python3\n',True),(long,True),('#!/usr/bin/python3\nimport os\n',False),
                            (f'#!{copy}/bin/python\n',False),('#!/bin/sh\n',False)):
                with self.subTest(head=head):
                    script.write_text(head+(body if head!='#!/bin/sh\n' else 'pytest "$@"\n'))
                    script.chmod(0o755)
                    found,problem=xv.pytest_program(['pytest'],copy,(copy,),{'PATH':'bin'})
                    self.assertEqual((found,problem==''),(str(script),ok),problem)

    def test_R4_the_kit_options_go_before_the_terminator(self):
        for suite in ('pytest -q --junitxml=out.xml -- test_health.py','pytest -q -- test_health.py',
                      'pytest -q --junitxml=out.xml test_health.py'):
            with self.subTest(suite=suite):
                b=self.project(suite)
                b.write('test_health.py',OK)
                r=b.pr('doctor','--host','claude','--run-tests')
                self.assertEqual(r.returncode,0,r.stdout+r.stderr)
                self.assertIn('passes (1 test(s) passed)',r.stdout)
        step=tr.convert_command('pytest -q -- --junitxml=a --junitxml=b').steps[0]      # after `--` these are files
        self.assertEqual(tr.with_report(step,'K')[-3:],['--','--junitxml=a','--junitxml=b'])

class Boundaries(unittest.TestCase):
    def report_cleanup(self,linked):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t).resolve()
            repo=root/'work'
            repo.mkdir()
            local=repo/'reports'
            if linked:
                reports=root/'other'
                reports.mkdir()
                local.symlink_to(reports, target_is_directory=True)
            else:
                local.mkdir()
            prior=(local/'results.xml').resolve()
            prior.write_text('fixture')
            attempted=[]
            def record_only(path,*args,**kw):
                attempted.append(path.resolve())
                return None
            result = xv.Output('fixture')
            result.full='fixture'
            plan=tr.convert_command('pytest -q --junitxml=reports/results.xml')
            with patch.object(Path,'unlink',record_only), patch.object(xv,'run_isolated',return_value=(0,result)) as child:
                try:
                    xv.run_plan(plan,repo,30,{'isolate_commands':True})
                except tr.Refused:
                    self.assertTrue(linked)
            print('linked folder',linked,'attempted unlink', [str(p.relative_to(root)) for p in attempted],
                  'mock child calls',child.call_count)
            self.assertEqual(prior.read_text(),'fixture')
            self.assertFalse([p for p in attempted if repo not in p.parents],
                             'The parent attempted to delete a file outside the disposable copy.')
            if not linked:
                self.assertEqual(child.call_count,1)

    def test_D6_report_parent_is_linked(self):
        self.report_cleanup(True)
    def test_D6_control_local_parent(self):
        self.report_cleanup(False)

    def field(self,invalid):
        b=bf.BugFix()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.pytest_env()
        trace=b.tmp/'trace'
        b.env['TRACE']=str(trace)
        raw=json.dumps({'v':1,'steps':[
            {'run':['python3','mark.py','one'],'evidence':'exit'},
            {'run':['python3','mark.py','t\0wo' if invalid else 'two'],'evidence':'exit'}]})
        p=PROFILE.replace('test_command: "python3 -c \'print(42)\'"', "test_steps: '"+raw+"'")
        p=p.replace('language: en','language: en\nisolate_commands: false\nsetup_command: "python3 mark.py setup"')
        b.replace_base_profile(p)
        b.write('mark.py',"import os,sys\nwith open(os.environ['TRACE'],'a') as f: print(sys.argv[1],file=f)\n")
        dr=b.pr('doctor','--host','claude','--run-tests')
        events=trace.read_text().splitlines() if trace.exists() else []
        print('doctor',dr.returncode,'events',events,'error',dr.stderr.splitlines()[-1:] or '-')
        if invalid:
            self.assertEqual(events,[])
            self.assertIn('refused at step 2',dr.stdout+dr.stderr)
        else:
            self.assertEqual(events,['setup','one','two'])
            self.assertEqual(dr.returncode,0)

    def test_D7_invalid_last_argument(self):
        self.field(True)
    def test_D7_control(self):
        self.field(False)

    def junit(self,bad):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'results.xml'
            path.write_text('<testsuite tests="1" failures="%s" errors="0" skipped="0">'
                            '<testcase classname="refund" name="test_amount"/></testsuite>' % int(bad))
            step=tr.Step(('pytest',),evidence='pytest')
            r=tr.judge_pytest(step,0,'',path)
            run=xv.PlanRun([r])
            run.total=1
            state=xv.suite_verdict(run)[0]
            print('declared failures',int(bad),'suite',state)
            self.assertEqual(state,'no-result' if bad else 'passes')

    def test_D8_contradictory_counts(self):
        self.junit(True)
    def test_D8_control(self):
        self.junit(False)


if __name__=='__main__':
    unittest.main(verbosity=2)
