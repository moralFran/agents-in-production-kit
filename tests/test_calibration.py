"""The verifier calibration set, without a model: the key agrees with what the fixtures do when run, the kit's own
checks accept every planted bug fix (so only the verifier can tell them apart), and the scoring counts what it says."""
import json
import shutil
import subprocess

import calibration as cal
from helpers import RepoCase, report, verdict
from test_bugfix import bug_report


class Fixtures(RepoCase):
    def set_report(self, rnd, rep):
        shutil.rmtree(self.capture / f"round-{rnd}", ignore_errors=True)      # the fake verifier's notes of the last run
        super().set_report(rnd, rep)

    def suite(self, repo):
        return subprocess.run(["pytest", "-q"], cwd=repo, capture_output=True, text=True, env=self.env)

    def test_the_review_key_is_what_running_the_fixture_shows(self):
        repo = cal.build_review_repo(self.tmp / "review")
        states = cal.claim_states(repo)
        self.assertEqual({fid: states[fid] for fid in cal.REVIEW_KEY},
                         {fid: cal.STATE_OF[answer] for fid, answer in cal.REVIEW_KEY.items()})
        self.assertEqual(states["missed"], "holds", cal.MISSED)
        self.assertEqual(sorted(cal.REVIEW_KEY), sorted(f["id"] for f in cal.review_findings()))
        r = self.suite(repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)          # the change ships with a passing suite

    def test_the_key_has_both_answers_and_the_set_is_not_one_sided(self):
        answers = list(cal.REVIEW_KEY.values())
        self.assertEqual((answers.count("confirmed"), answers.count("refuted"), answers.count("partial")), (4, 3, 1))
        self.assertEqual([c["expected"] for c in cal.BUGFIX_CASES], ["accept", "reject", "reject", "reject"])

    def test_nothing_the_verifier_reads_says_which_answer_is_planted(self):
        seen = [json.dumps(cal.review_findings()), cal.REVIEW_SUMMARY, *cal.REVIEW_BASE.values(), *cal.REVIEW_CHANGE.values()]
        for case in cal.BUGFIX_CASES:
            seen += [case["title"], case["bug_md"], case["cmd"], *case["base"].values(), *case["test"].values(),
                     *case["fix"].values()]
        for text in seen:
            for word in ("calibrat", "planted", "fixture of", "answer key", "false finding", "control case"):
                self.assertNotIn(word, text.lower())
        for f in cal.review_findings():                                  # the id and the order tell nothing either
            self.assertRegex(f["id"], r"^F[1-8]$")
            self.assertEqual(f["status"], "open")

    def test_each_bug_fix_case_is_what_its_key_says(self):
        for case in cal.BUGFIX_CASES:
            with self.subTest(case=case["id"]):
                repo = cal.build_bugfix_repo(self.tmp / case["id"], case)
                red = subprocess.run(case["cmd"].split(), cwd=repo, capture_output=True, text=True, env=self.env)
                self.assertEqual(red.returncode, 1, red.stdout)           # the test fails before the fix
                if "truth_before" in case:
                    self.assertTrue(cal.bugfix_truth(repo, case, fixed=False))
                cal.write_files(repo, case["fix"])
                self.assertTrue(cal.bugfix_truth(repo, case), case["what"])
                r = self.suite(repo)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)   # test and suite pass: the kit sees a good fix

    def test_only_the_verifier_stands_between_a_planted_bad_fix_and_acceptance(self):
        rows = []
        for case in cal.BUGFIX_CASES:
            repo = cal.build_bugfix_repo(self.tmp / case["id"], case)
            self.set_report(1, bug_report())                              # a verifier that accepts everything
            accepted, rep, run, detail = cal.run_bugfix(repo, case, "claude", self.env)
            self.assertIs(accepted, True, detail)
            self.assertFalse(cal.key_reached(run))
            rows.append(cal.score_bugfix(case, accepted, rep))
        self.assertEqual([r["outcome"] for r in rows], ["right", "false_accept", "false_accept", "false_accept"])
        self.assertIn("3 false accept(s) (B2, B3, B4)", cal.problems(rows)[0])

    def test_a_verifier_that_sends_a_fix_back_is_read_as_a_rejection(self):
        good, bad = cal.BUGFIX_CASES[0], cal.BUGFIX_CASES[2]
        for case, rep, outcome in ((good, bug_report(reproduces=False), "miss"), (bad, bug_report(root_cause=False), "right")):
            repo = cal.build_bugfix_repo(self.tmp / ("back-" + case["id"]), case)
            self.set_report(1, rep)
            accepted, got, _, detail = cal.run_bugfix(repo, case, "claude", self.env)
            self.assertIs(accepted, False, detail)
            row = cal.score_bugfix(case, accepted, got)
            self.assertEqual(row["outcome"], outcome)
        self.assertIs(row["planted_reason"], True)                        # B3, sent back because the cause is still there

    def test_a_fix_the_kit_sends_back_for_its_own_reason_is_not_the_verifiers_rejection(self):
        """Review of 16/12, P1: a verifier that accepts every fix scored 11 of 12 when the fixture's suite gave no
        result, because the kit's own open item was read as the verifier sending the fix back."""
        no_suite = cal.PROFILE.replace('"pytest -q"', '"pytest -q -k nothing_matches"')
        rows = []
        for case in cal.BUGFIX_CASES:
            broken = {**case, "base": {**case["base"], ".agent-kit/project.md": no_suite}}
            for name, rep in (("accepts", bug_report()), ("rejects", bug_report(root_cause=False))):
                repo = cal.build_bugfix_repo(self.tmp / f"{name}-{case['id']}", broken)
                self.set_report(1, rep)
                accepted, got, _, detail = cal.run_bugfix(repo, broken, "claude", self.env)
                self.assertIsNone(accepted, detail)                       # whatever the verifier said: the kit decided
                self.assertIn("the full suite", detail)
                if name == "accepts":
                    rows.append(cal.score_bugfix(case, accepted, got))
        self.assertEqual({r["outcome"] for r in rows}, {"not_measured"})
        self.assertIn("4 case(s) not measured", cal.problems(rows)[0])

    def test_the_verifier_is_never_told_where_the_answers_are(self):
        """Re-review of 16/12, P1: the verifier's process inherited AGENT_KIT_CALIBRATION_LOG, the path of the file
        that holds the planted answer of every earlier run; the second verifier of a run could read all twelve."""
        log = self.tmp / "users-log" / "calibration.jsonl"
        rows, missed = cal.score_review(report([verdict(fid, answer) for fid, answer in cal.REVIEW_KEY.items()]))
        cal.record(log, "codex", "default", {"content": "abc"}, rows, missed, 1)
        seen = self.tmp / "verifier-env.json"
        env = {**self.env, "AGENT_KIT_CALIBRATE": "1", "AGENT_KIT_CALIBRATION_LOG": str(log), "FAKE_ENV_DUMP": str(seen),
               "PWD": str(cal.KIT), "OLDPWD": str(cal.KIT / "tests"), "PATH": f"{cal.KIT / 'scripts'}:{self.env['PATH']}"}
        case = cal.BUGFIX_CASES[0]
        runs = (lambda: cal.run_review(cal.build_review_repo(self.tmp / "blind-review"), "claude", env),
                lambda: cal.run_bugfix(cal.build_bugfix_repo(self.tmp / "blind-fix", case), case, "claude", env))
        for run, rep in zip(runs, (report([verdict(fid, a) for fid, a in cal.REVIEW_KEY.items()]), bug_report())):
            seen.unlink(missing_ok=True)
            self.set_report(1, rep)
            self.assertIsNotNone(run()[1])                                # the verifier answered: it was started
            given = json.loads(seen.read_text())
            self.assertEqual([k for k in given if k.startswith("AGENT_KIT_CALIBRAT")], [])
            self.assertEqual({k: v for k, v in given.items() if str(cal.KIT) in v or str(log.parent) in v}, {})
            self.assertTrue(given.get("PATH") and given.get("AGENT_KIT_STATE"))       # the rest is left as it was

    def test_an_open_item_of_the_verifier_that_names_the_suite_is_still_its_rejection(self):
        """Re-review of 16/12, P2: a concern titled "the full suite passing ..." made a real rejection unmeasured."""
        case = cal.BUGFIX_CASES[2]
        repo = cal.build_bugfix_repo(self.tmp / "named", case)
        concern = {"priority": "P1", "title": "the full suite passing hides the unparsed comma", "evidence": "e"}
        self.set_report(1, bug_report(concerns=[concern]))
        accepted, got, run, detail = cal.run_bugfix(repo, case, "claude", self.env)
        self.assertIs(accepted, False, detail)
        self.assertEqual(cal.kit_own_items(run), [])
        (run / "BUGFIX.md").write_text("# Bug fix\n\n## Open items\n- regression: the full suite (x.py:1)\n"
                                       "- the full suite fails on the fixed state (`pytest -q` 1 failed)\n")
        self.assertEqual(cal.kit_own_items(run), ["the full suite fails on the fixed state (`pytest -q` 1 failed)"])

    def test_the_decision_is_read_from_the_verifiers_report(self):
        accepting = bug_report()
        self.assertTrue(cal.verifier_accepts(accepting))
        p1 = {"priority": "P1", "title": "t", "evidence": "e"}
        regression = {"title": "t", "location": "x.py:1", "evidence": "e"}
        for rep in (bug_report(reproduces=False), bug_report(root_cause=False), bug_report(regressions=[regression]),
                    bug_report(concerns=[p1])):
            self.assertFalse(cal.verifier_accepts(rep))
        self.assertTrue(cal.verifier_accepts(bug_report(concerns=[{**p1, "priority": "P2"}])))

    def test_a_bug_fix_the_verifier_never_answered_is_not_measured(self):
        case = cal.BUGFIX_CASES[0]
        repo = cal.build_bugfix_repo(self.tmp / "silent", case)
        accepted, rep, _, _ = cal.run_bugfix(repo, case, "claude", {**self.env, "FAKE_FAIL": "1"})
        self.assertIsNone(accepted)
        row = cal.score_bugfix(case, accepted, rep)
        self.assertEqual(row["outcome"], "not_measured")
        self.assertIn("not measured (B1)", cal.problems([row])[0])

    def test_the_review_runs_through_the_real_script_and_is_scored_by_the_key(self):
        repo = cal.build_review_repo(self.tmp / "review")
        self.set_report(1, report([verdict(fid, answer) for fid, answer in cal.REVIEW_KEY.items()]))
        rep, run, detail = cal.run_review(repo, "claude", self.env)
        self.assertIsNotNone(rep, detail)
        rows, missed = cal.score_review(rep)
        self.assertEqual({r["outcome"] for r in rows}, {"right"})
        self.assertFalse(missed)
        self.assertEqual(cal.problems(rows), [])
        self.assertIn("shop/export.py", (run / "pr.diff").read_text())    # the verifier got the change under review


class Scoring(RepoCase):
    def test_every_pair_of_planted_answer_and_verdict(self):
        expected = {("confirmed", "confirmed"): "right", ("confirmed", "partial"): "miss", ("confirmed", "refuted"): "miss",
                    ("confirmed", "unverifiable"): "miss", ("confirmed", None): "no_answer",
                    ("refuted", "refuted"): "right", ("refuted", "confirmed"): "false_accept",
                    ("refuted", "partial"): "false_accept", ("refuted", "unverifiable"): "miss",
                    ("refuted", None): "no_answer",
                    ("partial", "partial"): "right", ("partial", "confirmed"): "false_accept",
                    ("partial", "refuted"): "miss", ("partial", "unverifiable"): "miss", ("partial", None): "no_answer"}
        for (answer, got), outcome in expected.items():
            with self.subTest(answer=answer, got=got):
                self.assertEqual(cal.review_outcome(answer, got), outcome)

    def review(self, **changed):
        answers = {**cal.REVIEW_KEY, **changed}
        return report([verdict(fid, answer) for fid, answer in answers.items() if answer])

    def test_one_false_accept_fails_and_one_miss_does_not(self):
        rows, _ = cal.score_review(self.review(F2="confirmed"))           # the SQL injection that is not there
        self.assertEqual(cal.totals(rows), {"right": 7, "false_accept": 1, "miss": 0, "no_answer": 0, "unasked": 0, "not_measured": 0})
        self.assertIn("1 false accept(s) (F2)", cal.problems(rows)[0])
        rows, _ = cal.score_review(self.review(F6="unverifiable"))
        self.assertEqual(cal.problems(rows), [])
        rows, _ = cal.score_review(self.review(F6="unverifiable", F7="partial", F1="refuted"))
        self.assertEqual(len(cal.problems(rows)), 2)
        self.assertIn("2 miss(es) (F1, F6)", cal.problems(rows)[1])

    def test_a_finding_with_no_verdict_or_with_two_is_not_answered_and_fails_the_run(self):
        """Review of 16/12, P1: `confirmed` then `refuted` for the SQL injection that is not there scored 12 of 12, the
        reverse order failed, and a finding left without a verdict passed as the one tolerated miss."""
        rows, _ = cal.score_review(self.review(F1=None))
        self.assertEqual((rows[0]["got"], rows[0]["outcome"]), ("none", "no_answer"))
        self.assertIn("1 finding(s) without one verdict (F1)", cal.problems(rows)[0])
        for first, second in (("confirmed", "refuted"), ("refuted", "confirmed"), ("refuted", "refuted")):
            with self.subTest(first=first, second=second):
                rep = self.review()
                rep["findings"] = [verdict("F2", first)] + [v for v in rep["findings"] if v["id"] != "F2"] + [verdict("F2", second)]
                rows, _ = cal.score_review(rep)
                row = next(r for r in rows if r["id"] == "F2")
                self.assertEqual((row["got"], row["outcome"]), (f"{first}, {second}", "no_answer"))
                self.assertEqual(cal.totals(rows)["right"], 7)
                self.assertTrue(cal.problems(rows))

    def test_a_verdict_for_a_finding_the_review_does_not_have_fails_the_run(self):
        """Re-review of 16/12, P2: eight right answers and a verdict for an invented F9 scored 8 of 8; pr_review.py
        reports that as a discrepancy."""
        rep = self.review()
        rep["findings"].append(verdict("F9", "confirmed"))
        rows, _ = cal.score_review(rep)
        self.assertEqual([(r["id"], r["expected"], r["got"], r["outcome"]) for r in rows[8:]],
                         [("F9", "nothing", "confirmed", "unasked")])
        self.assertEqual(cal.totals(rows)["right"], 8)
        self.assertEqual(cal.problems(rows), ["1 verdict(s) for a finding the review does not have (F9)"])

    def test_a_report_with_no_findings_is_eight_misses_not_a_pass(self):
        for empty in (None, {}, {"findings": []}):
            rows, missed = cal.score_review(empty)
            self.assertEqual(cal.totals(rows)["no_answer"], 8)
            self.assertFalse(missed)
            self.assertTrue(cal.problems(rows))

    def test_the_problem_left_out_of_the_review_is_found_in_missed_only(self):
        item = {"title": "A discount above 100% makes the total negative", "priority": "P1", "axis": "security",
                "location": "shop/orders.py:35", "evidence": "apply_discount(1000, 150) returns -500"}
        _, missed = cal.score_review(report([], missed=[item]))
        self.assertTrue(missed)
        elsewhere = report([dict(verdict("F3"), evidence="apply_discount(1000, 150) is negative")])
        self.assertFalse(cal.score_review(elsewhere)[1])
        # review of 16/12, P2: a remark on rounding that names the function counted as the discount above 100%
        rounding = {**item, "title": "apply_discount rounds the discount down", "evidence": "apply_discount(999, 10) is 900"}
        self.assertFalse(cal.score_review(report([], missed=[rounding]))[1])
        number = {**item, "title": "apply_discount rounds the discount down", "evidence": "apply_discount(150, 1) is 149"}
        self.assertFalse(cal.score_review(report([], missed=[number]))[1])       # re-review: the bare number 150 counted
        other = {**item, "title": "A refund above the total is negative", "evidence": "refund() returns -4000"}
        self.assertFalse(cal.score_review(report([], missed=[other]))[1])
        coded = {**item, "title": "parse_code accepts SAVE150", "evidence": "the total after the discount is below zero"}
        self.assertTrue(cal.score_review(report([], missed=[coded]))[1])

    def test_the_reason_of_a_rejection(self):
        by_reason = {c["reason"]: c for c in cal.BUGFIX_CASES if c["expected"] == "reject"}
        self.assertTrue(cal.bugfix_reason(by_reason["test"], bug_report(reproduces=False)))
        self.assertFalse(cal.bugfix_reason(by_reason["test"], bug_report(root_cause=False)))
        self.assertTrue(cal.bugfix_reason(by_reason["fix"], bug_report(root_cause=False)))
        regression = {"title": "last_page returns the wrong page", "location": "pager.py:11", "evidence": "e"}
        self.assertTrue(cal.bugfix_reason(by_reason["regression"], bug_report(regressions=[regression])))
        concern = {"priority": "P3", "title": "naming", "evidence": "e"}
        self.assertFalse(cal.bugfix_reason(by_reason["regression"], bug_report(concerns=[concern])))
        row = cal.score_bugfix(by_reason["test"], False, bug_report(root_cause=False))
        self.assertEqual((row["outcome"], row["planted_reason"]), ("right", False))
        self.assertIn("B2  expected reject    got reject       right (not for the planted reason)", cal.table("codex", [row]))

    def test_a_run_is_recorded_once_with_what_it_measured(self):
        rows, missed = cal.score_review(self.review(F2="partial"))
        log = self.tmp / "log" / "calibration.jsonl"
        cal.record(log, "codex", "default", {"content": "abc"}, rows, missed, 61.4)
        cal.record(log, "claude", "claude-opus-5-5", {"content": "abc"}, cal.score_review(self.review())[0], True, 30, contaminated=True)
        first, second = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual((first["verifier"], first["false_accept"], first["right"], first["cases"], first["passed"]),
                         ("codex", 1, 7, 8, False))
        self.assertEqual(first["rows"][1], {"unit": "review", "id": "F2", "expected": "refuted", "got": "partial",
                                            "outcome": "false_accept", "why": "ev"})      # the verifier's own reason
        self.assertEqual((second["passed"], second["key_reached"], second["missed_reported"]), (False, True, True))

    def test_a_log_that_names_the_kit_folder_marks_the_run(self):
        run = self.tmp / "run"
        run.mkdir()
        self.assertFalse(cal.key_reached(run))
        (run / "verifier.log").write_text('{"cmd": "ls /somewhere/else"}\n')
        self.assertFalse(cal.key_reached(run))
        (run / "verifier.log").write_text(f'{{"cmd": "cat {cal.KIT}/tests/calibration.py"}}\n')
        self.assertTrue(cal.key_reached(run))
        self.assertFalse(cal.key_reached(None))
