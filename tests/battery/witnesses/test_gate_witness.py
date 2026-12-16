"""Counterexamples for the review process, using frozen evidence. No runner or release gate is implemented."""
import ast
import json
import re
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent
LOGS = {'review_s':'real_s', 'review_steps':'review_steps', 'review_aux':'review_aux',
        'adapted':'real_adapted','review_state':'review_state','review_gates':'review_gates'}

def observed(module, log):
    source = (ROOT/'frozen'/(module+'.py')).read_text()
    cases = {f.name for c in ast.parse(source).body if isinstance(c,ast.ClassDef)
             for f in c.body if isinstance(f,ast.FunctionDef) and f.name.startswith('test_')}
    raw = (ROOT/'evidence'/(log+'.log')).read_text()
    names = re.findall(r'^(test_\w+) \(__main__\.', raw, re.M)
    bad = re.findall(r'^FAIL: (test_\w+) ',raw,re.M)
    ran = re.search(r'^Ran (\d+) tests in ',raw,re.M)
    if not ran or len(cases)!=int(ran.group(1)) or len(names)!=len(cases) or set(names)!=cases:
        raise ValueError('Check discovery in '+module)
    # Only the outer run counts. S7 intentionally includes the output of a skipped inner suite.
    summary = raw[ran.end():].splitlines()[2]
    expected = 'FAILED (failures=%d)' % len(bad) if bad else 'OK'
    if summary != expected or not set(bad)<=cases:
        raise ValueError('Check results for '+module)
    return {name:('fail' if name in bad else 'pass') for name in sorted(cases)}

class GateWitness(unittest.TestCase):
    def test_A7_zero_regressions_not_sufficient(self):
        s = {}
        for module, log in LOGS.items():
            entries = observed(module,log)
            self.assertFalse(s.keys() & entries.keys())
            s.update(entries)
        self.assertEqual(len(s),42)
        prior = json.loads((ROOT/'frozen'/'findings.json').read_text())
        levels = {r['id']:r['priority'] for r in prior['findings']}
        failed = {k.split('_')[1] for k,v in s.items() if v=='fail'}
        self.assertEqual(failed, set(levels))
        self.assertEqual(sum(levels[k]=='P1' for k in failed),6)
        def losses(candidate):
            return [k for k,v in s.items() if v=='pass' and candidate.get(k)!='pass']
        self.assertEqual(losses(dict(s)),[])
        self.assertEqual(losses(dict.fromkeys(s,'pass')),[])
        self.assertEqual(losses(dict(s,test_S1_control='fail')),['test_S1_control'])
        print('Unchanged S and a hypothetical clean run both have zero losses. S still has 6 P1 and 4 P2.')

    def test_A7_infrastructure_can_look_like_a_refusal(self):
        sandboxed = observed('review_s','review_s')
        real = observed('review_s','real_s')
        rejected = (ROOT/'evidence'/'review_s.log').read_text()
        self.assertIn('sandbox did not start the command',rejected)
        self.assertNotIn('sandbox did not start the command',(ROOT/'evidence'/'real_s.log').read_text())
        self.assertEqual(sum(v=='pass' for v in sandboxed.values()),6)
        self.assertEqual(sum(v=='pass' for v in real.values()),6)
        self.assertTrue(all(sandboxed[k]!=v for k,v in real.items()))
        self.assertTrue(all((v=='pass')==k.endswith('_control') for k,v in real.items()))
        print('Same 6/12 total. All 12 outcomes flipped. The infrastructure run is invalid.')

if __name__=='__main__':
    unittest.main(verbosity=2)
