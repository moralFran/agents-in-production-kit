"""Calibration of the model verifier (real models, plan login, no API key): do its verdicts match the planted answers?

Opt-in: `python3 scripts/kit test --calibrate`. For each verifier (Codex, Claude) it runs the real scripts on the cases
of tests/calibration.py: one pr-review round over eight findings (four real, three that the code does not have, one
overstated) and one bug-fix round on each of four fixes (one sound, three that pass their test and the suite and are
still wrong). That is five verifier calls per vendor, some minutes each, two at a time.

A case passes only on the verifier's own first report, read from the run folder the script wrote. The run fails on any
false accept (a finding that does not hold confirmed, a bad fix accepted), on more than one miss, on a case the
verifier never answered, and when its log names the kit's folder, where the key is. The table of every case is printed
either way, and one line per verifier is appended to the calibration log, with the kit and model versions.
"""
import concurrent.futures
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(KIT / "tests"))
sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
import calibration as cal  # noqa: E402     checked in the fast suite (tests/test_calibration.py)
import ledger  # noqa: E402
import xvendor as xv  # noqa: E402

ON = os.environ.get("AGENT_KIT_CALIBRATE") == "1"
LOG = os.environ.get("AGENT_KIT_CALIBRATION_LOG")
AT_ONCE = 2                     # verifier calls running at the same time


def measure(verifier, work):
    """Runs every case with `verifier` judging: (rows, whether the left-out problem was reported, run folders, notes)."""
    host = xv.other(verifier)                         # the scripts take the author's tool and call the other one
    env = dict(os.environ)

    def review():
        report, run, detail = cal.run_review(cal.build_review_repo(work / "review"), host, env)
        rows, missed = cal.score_review(report)
        if report is None:
            rows = [{**row, "got": "not measured", "outcome": "not_measured"} for row in rows]
        return rows, (missed if report else None), run, detail

    def bugfix(case):
        accepted, report, run, detail = cal.run_bugfix(cal.build_bugfix_repo(work / case["id"], case), case, host, env)
        return [cal.score_bugfix(case, accepted, report)], None, run, detail

    with concurrent.futures.ThreadPoolExecutor(AT_ONCE) as pool:
        jobs = [pool.submit(review)] + [pool.submit(bugfix, case) for case in cal.BUGFIX_CASES]
        done = [job.result() for job in jobs]
    rows = [row for part in done for row in part[0]]
    notes = [f"{part[0][0]['unit']} {part[0][0]['id']}: {part[3]}" for part in done
             if any(row["outcome"] == "not_measured" for row in part[0])]
    return rows, done[0][1], [part[2] for part in done], notes


class Calibrated:
    verifier = ""

    def test_verdicts_match_the_planted_answers(self):
        ok, detail = xv.verifier_logged_in(self.verifier)
        if not ok:
            self.skipTest(f"the {self.verifier} verifier cannot run: {detail}")
        work = Path(tempfile.mkdtemp(prefix="kit-work-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        started = time.time()
        rows, missed, runs, notes = measure(self.verifier, work)
        reached = any(cal.key_reached(run) for run in runs)
        print("\n" + cal.table(self.verifier, rows, missed), flush=True)
        if LOG:
            cal.record(LOG, self.verifier, xv.verifier_model(self.verifier), ledger.kit_version(), rows, missed,
                       time.time() - started, reached)
            print(f"recorded in {LOG}", flush=True)
        self.assertFalse(reached, "the verifier's log names the kit's folder, where the key is: the run does not count")
        self.assertEqual(cal.problems(rows), [], "\n".join([cal.table(self.verifier, rows, missed), *notes]))


@unittest.skipUnless(ON, "verifier calibration: run `kit test --calibrate`")
class CodexVerifier(Calibrated, unittest.TestCase):
    verifier = "codex"


@unittest.skipUnless(ON, "verifier calibration: run `kit test --calibrate`")
class ClaudeVerifier(Calibrated, unittest.TestCase):
    verifier = "claude"
