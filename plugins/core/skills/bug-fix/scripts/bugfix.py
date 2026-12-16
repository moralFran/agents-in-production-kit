#!/usr/bin/env python3
"""Reproduce-first bug fix with cross-vendor proof (agent-kit skill core:bug-fix).

    bugfix.py start  --host claude|codex --test-cmd "CMD" [--title T]   prove the new test FAILS before the fix
    bugfix.py verify [--run DIR]      prove it PASSES after the fix, then the other vendor checks the reasoning
    bugfix.py status [--run DIR]

What the script proves itself, in throwaway copies of the repository (the user's repository is only read; snapshots
live in a private repository inside the run folder, and commands run isolated, like the verifier):
  - red:   CMD fails on the state captured at `start` (the new test, without the fix);
  - green: CMD passes on the current state (with the fix);
  - the files that made the test red did not change after it was shown failing;
  - the profile's test_command (the full suite) result on the fixed state.
What the other vendor judges: does the test reproduce the reported bug, and does the fix address its root cause?

Exit codes: 0 accepted · 10 work left · 20 human gate (after 3 verifications) · 2 bad input · 3 no profile ·
4 round limit reached · 5 the test passes before the fix (it does not reproduce the bug) · 6 the test command gave no
result before the fix (it timed out or could not be run), which is not a failing test.
Run files under <repo>/.agent-kit/runs/bugfix-<slug>-<time>/ (the runs folder ignores itself): bug.md (by the author),
red.txt, green.txt, suite.txt, test.diff, fix.diff, round-N.verify.json/.md, BUGFIX.md, HUMAN-GATE.md, state.json.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL.parent.parent / "lib"))
import ledger  # noqa: E402
import testrun  # noqa: E402
import xvendor as xv  # noqa: E402

xv.PROG = "bugfix"
die, git = xv.die, xv.git
MAX_ROUNDS = 3
EXIT_OK, EXIT_WORK, EXIT_GATE, EXIT_LIMIT, EXIT_GREEN_BEFORE, EXIT_NO_RESULT = 0, 10, 20, 4, 5, 6
BUG_SECTIONS = ["Report", "Expected", "Actual", "Root cause", "Fix", "Test"]

S = {"type": "string"}
VERIFY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["test_reproduces_bug", "test_evidence", "root_cause_fixed", "fix_evidence",
                 "suite_failures_preexisting", "regressions", "concerns", "tests_run", "summary"],
    "properties": {
        "test_reproduces_bug": {"type": "boolean"}, "test_evidence": S,
        "root_cause_fixed": {"type": "boolean"}, "fix_evidence": S,
        "suite_failures_preexisting": {"type": "boolean"},
        "regressions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["title", "location", "evidence"],
            "properties": {"title": S, "location": S, "evidence": S}}},
        "concerns": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["priority", "title", "evidence"],
            "properties": {"priority": {"type": "string", "enum": xv.PRIOS}, "title": S, "evidence": S}}},
        "tests_run": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "result", "notes"],
            "properties": {"command": S, "result": {"type": "string", "enum": ["pass", "fail", "error", "not_run"]},
                           "notes": S}}},
        "summary": S}}
# When the kit cannot read the runner, the verifier reads both outputs and answers these too
READ_FIELDS = {"failed_test": S, "failed_test_file": S, "failed_before": {"type": "boolean"},
               "passed_after": {"type": "boolean"}, "output_evidence": S}
READ_SCHEMA = {**VERIFY_SCHEMA, "required": [*VERIFY_SCHEMA["required"], *READ_FIELDS],
               "properties": {**VERIFY_SCHEMA["properties"], **READ_FIELDS}}
READ_OPTION = "--verifier-reads-output"
READ_LABEL = "test result read by the verifier, not proven by the kit"
READ_LINES = 400                # lines of each step's output the verifier gets in that mode


def run_dir(root, given):
    return xv.pick_run(root, "bugfix", given, "bugfix.py start --host claude|codex --test-cmd ...")


def load_state(d):
    return json.loads((d / "state.json").read_text())


def save_state(d, st):
    (d / "state.json").write_text(json.dumps(st, indent=2) + "\n")


def reproducer(args):
    """(plan, the text to show) of --test-cmd or --test-step-json; dies (exit 2) before anything runs if refused."""
    text = args.test_cmd if args.test_cmd is not None else args.test_step_json
    try:
        plan = testrun.convert_command(text) if args.test_cmd is not None else testrun.plan_from_json(text)
        problem = testrun.reproducer_problem(plan)
        if problem and not getattr(args, "verifier_reads_output", False):
            raise problem
        pytest = next((s for s in plan.steps if testrun.runner_of(s) == "pytest"), None)
        if pytest and getattr(args, "verifier_reads_output", False):
            die(f"step {pytest.number} of `{text}` is pytest, which gives automatic proof: run it without {READ_OPTION}"
                + ("" if pytest.evidence == "pytest" else ", with `\"evidence\": \"pytest\"`"))
    except testrun.Refused as e:
        die(f"`{text}` cannot prove a red or a green: {e}")
    return plan, text


def red_to_read(run):
    """"" when the failing run can go to the verifier (the kit cannot read its tests), else why it is not red."""
    failed = run.failed_step
    if failed is None:
        return "passes"
    n = run.index(failed) + 1
    if xv.timed_out(failed.code):
        return f"step {n} did not finish in the time limit"
    if failed.code in (126, 127):
        return f"step {n} could not be run (exit {failed.code}: not found, or not executable)"
    return ""


def reading_problems(report, named, held, changed):
    """What the verifier's reading of the two outputs leaves open. `named`: the path it gave for the test; `held`: the
    files of the copy that can be it; `changed`: the paths changed, moved or removed after the test was shown failing."""
    name, file = report["failed_test"].strip(), report["failed_test_file"].strip()
    if not name or not file:
        return ["the verifier could not name the test that failed before the fix and its file"]
    out, parts = [], Path(named).parts
    # a removed or moved file is not in the copy, where another one with the same name may be: its own path counts, from
    # the repository root or below it, and so does a link on the way to it
    touched = sorted(f for f in changed if f in held or Path(f).parts[-len(parts):] == parts or Path(f) in Path(named).parents)
    if not held and not touched:
        out.append(f"the verifier names {file} as the file of `{name}`, which is not in the repository")
    out += [f"{f} changed after the test was shown failing, and the verifier names it as the file of `{name}`" for f in touched]
    if not report["failed_before"]:
        out.append(f"the verifier says `{name}` did not fail before the fix because of the reported bug")
    if not report["passed_after"]:
        out.append(f"the verifier says `{name}` did not run and pass after the fix")
    return out


def suite_plan(meta, when):
    """The profile's full-suite plan, or None; dies (exit 2) before anything runs if it is refused."""
    try:
        return testrun.plan_from_profile(meta)
    except testrun.Refused as e:
        die(f"the profile's full suite cannot be run ({when}): {e}")


def stored_plan(st):
    """The reproducer of a run: the stored plan, or the command of a run started before plans existed."""
    try:
        kept = st.get("test_plan")
        if isinstance(kept, dict):
            return testrun.plan_from_stored(kept)
        return testrun.plan_from_json(kept) if kept else testrun.convert_command(st["test_cmd"])
    except testrun.Refused as e:
        die(f"this run's test command can no longer be run ({e}); start a new run")


def red_result(run):
    """(ids that failed, "") when the run is a red the kit can bind to its tests, else (None, why)."""
    failed = run.failed_step
    if failed is None:
        bad = next((r for r in run if r.problem), None)
        if bad:
            return None, f"step {run.index(bad) + 1} gave no reliable result: {bad.problem}"
        if not any(c.outcome in ("pass", "fail") for r in run if r.step.evidence == "pytest" for c in r.cases):
            return None, "it ran no test (every case was skipped)"
        return None, "passes"
    n = run.index(failed) + 1
    if xv.timed_out(failed.code):
        return None, f"step {n} did not finish in the time limit"
    for r in run[:-1]:
        if r.problem:
            return None, f"step {run.index(r) + 1} gave no reliable result: {r.problem}"
    if failed.step.evidence != "pytest":
        return None, (f"step {n} (`{testrun.describe(failed.step)}`) failed with exit {failed.code} before a test "
                      "could show the bug: it proves no test")
    if failed.problem:
        return None, f"step {n} gave no reliable result: {failed.problem}"
    ids = [c.id for c in failed.cases if c.outcome == "fail"]
    unknown = [c.id for c in failed.cases if c.outcome == "fail" and not c.files]
    if unknown:
        return None, (f"step {n}: the kit cannot tell which file holds {unknown[0]}, so it could not keep that test from "
                      "changing before green")
    if not ids:
        errors = [c.id for c in failed.cases if c.outcome == "error"]
        return None, (f"step {n} exits {failed.code}, but no test failed: "
                      + (f"{len(errors)} error(s) ({errors[0]}...), such as a file that does not load or a fixture "
                         "that does not exist" if errors else "nothing in its report failed")
                      + ". Run only the test that shows the bug, and make it fail")
    return ids, ""


def start(args):
    root = xv.repo_root()
    if not xv.ref_exists(root, "HEAD"):
        die("the repository has no commit yet: commit the code first")
    head = git("rev-parse", "HEAD", cwd=root)
    meta, _, _ = xv.trusted_profile(root, head)
    host, verifier = args.host, xv.other(args.host)
    plan, shown = reproducer(args)                      # every plan is checked before any project process runs
    suite_plan(meta, "verify would refuse it after the fix")
    xv.require_verifier(verifier, host, "pr_review.py doctor")
    slug = re.sub(r"[^a-z0-9]+", "-", (args.title or "bug").lower()).strip("-")[:40] or "bug"
    d = xv.new_run_dir(root, f"bugfix-{slug}")
    shadow = xv.Shadow(d, root).init()
    head_snap = shadow.import_commit(head, f"HEAD at {head[:10]}")
    s_red = shadow.capture_tree("bugfix red snapshot", head_snap)
    red_files = [f for f in shadow.names(head_snap, s_red)
                 if not f.startswith(".agent-kit/")]             # profile and memory are not part of the test
    if not red_files:
        shutil.rmtree(d)
        die("no change since HEAD: write the failing test first, then run start")
    timeout = meta["timeout_minutes"] * 60
    with xv.copy_of(shadow, s_red, meta, root, prefix="bugfix-red-") as wt:
        run = xv.run_plan(plan, wt, timeout, meta, protect=[root])
        # the files that hold the failed tests, and the conftest.py files above them, may not change before green,
        # even when they were already committed
        sources = sorted({f for c in (run[-1].cases if run else ()) for held in c.files
                          for f in [held] + [(up / "conftest.py").as_posix() for up in Path(held).parents]
                          if (wt / f).is_file() or (wt / f).is_symlink()})
    # red means a test ran to the end and failed: its ids are kept, and green needs those same ids to pass. A step
    # stopped at the time limit, a program that is not there, a file that does not load or a report that is missing
    # proves nothing about the bug
    reads = getattr(args, "verifier_reads_output", False)
    ids, why = ([], red_to_read(run)) if reads else red_result(run)
    ids = None if why else ids
    out = run.transcript(READ_LINES) if reads else run.transcript()
    if ids is None and why == "passes":
        shutil.rmtree(d)
        die(f"`{shown}` passes without the fix, so it does not reproduce the bug. Make the test fail for the reported "
            f"reason first.\n{out}", EXIT_GREEN_BEFORE)
    if ids is None:
        shutil.rmtree(d)
        die(f"`{shown}` is not a reproduced bug: {why}.\n{out}", EXIT_NO_RESULT)
    step = len(run)
    failed = "the kit cannot read which test failed" if reads else f"failed before the fix (step {step}): {', '.join(ids)}"
    (d / "red.txt").write_text(f"$ {shown}\n(exit {run.code})\n{failed}\n{out}\n")
    (d / "test.diff").write_bytes(shadow.patch(head_snap, s_red))
    shutil.copyfile(SKILL / "bug-template.md", d / "bug.md")
    st = {"host": host, "verifier": verifier, "session": xv.current_session(), "title": args.title or "", "test_cmd": shown,
          "test_plan": plan.stored(), "red_step": step, "red_ids": ids, "red_sources": sources,
          "reads_output": reads,
          "head": head, "head_snapshot": head_snap, "s_red": s_red, "red_files": red_files,
          "snapshots": [], "round": 0, "status": "red", "created": time.strftime("%Y-%m-%d %H:%M:%S"),
          "kit": ledger.kit_version(), "verifier_model": xv.verifier_model(verifier)}
    save_state(d, st)
    xv.ledger_record(root, d, "bug-fix", st)
    print(f"run: {d}")
    print(f"red: `{shown}` fails before the fix (exit {run.code}): {READ_LABEL if reads else ', '.join(ids)}; files in the red state: "
          f"{', '.join(red_files)}")
    print(f"next: fill {d / 'bug.md'}, fix the code without changing those files, then run: bugfix.py verify")


def check_bug_md(d):
    text = (d / "bug.md").read_text() if (d / "bug.md").exists() else ""
    problems = []
    for name in BUG_SECTIONS:
        m = re.search(rf"^## {re.escape(name)}\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
        body = re.sub(r"<!--.*?-->", "", m.group(1), flags=re.S).strip() if m else ""
        if not body:
            problems.append(f"section `## {name}` is missing or empty")
    if problems:
        die(f"{d / 'bug.md'}: " + "; ".join(problems))


def render(d, st, report, disc, green_out, suite):
    cell = xv.cell
    status = {"accepted": "Accepted", "work": f"In progress (after round {st['round']})",
              "human_gate": "Needs a human decision"}[st["status"]]
    if st.get("reads_output"):
        status += f" ({READ_LABEL})"
    lines = [f"# Bug fix · {st['title'] or d.name}", "", f"- **Status:** {status}",
             f"- **Author:** {st['host']} · **verifier:** {st['verifier']} · **rounds:** {st['round']} of {MAX_ROUNDS}",
             f"- **Reproducing test:** `{st['test_cmd']}`: " +
             ("the command fails before the fix (red.txt) and exits 0 after (green.txt)" if st.get("reads_output") else
              "fails before the fix (red.txt), passes after (green.txt)"),
             f"- **Full suite:** {suite}", "",
             "## Verifier", "", report["summary"], "",
             f"- **Test reproduces the bug:** {'yes' if report['test_reproduces_bug'] else 'no'}: "
             f"{report['test_evidence']}",
             f"- **Fix addresses the root cause:** {'yes' if report['root_cause_fixed'] else 'no'}: "
             f"{report['fix_evidence']}"]
    if st.get("reads_output"):
        test = f"`{report['failed_test']}` (`{report['failed_test_file']}`)" if report["failed_test"].strip() else "none named"
        lines += [f"- **Test the verifier read in the outputs:** {test}, "
                  f"failed before: {'yes' if report['failed_before'] else 'no'}, passed after: "
                  f"{'yes' if report['passed_after'] else 'no'}: {report['output_evidence']}"]
    if report["regressions"]:
        lines += ["", "## Regressions"] + [f"- **{g['title']}** (`{g['location']}`): {g['evidence']}"
                                           for g in report["regressions"]]
    if report["concerns"]:
        lines += ["", "## Concerns"] + [f"- **{c['priority']} · {c['title']}:** {c['evidence']}"
                                        for c in report["concerns"]]
    if report["tests_run"]:
        lines += ["", "## Commands the verifier ran", "", "| Command | Result | Notes |", "|---|---|---|"]
        lines += [f"| `{cell(t['command'])}` | {t['result']} | {cell(t['notes'])[:300]} |" for t in report["tests_run"]]
    lines += ["", "## Open items"] + ([f"- {x}" for x in disc] or ["- none"])
    (d / f"round-{st['round']}.verify.md").write_text("\n".join(lines) + "\n")
    (d / "BUGFIX.md").write_text("\n".join(lines) + "\n")
    if st["status"] == "human_gate":
        (d / "HUMAN-GATE.md").write_text("\n".join(
            ["# Human gate", "", f"After {MAX_ROUNDS} verifications the author and the verifier still disagree on:",
             ""] + [f"- {x}" for x in disc] +
            ["", "Decide each item. The author's reasoning is in bug.md; the verifier's evidence is in BUGFIX.md."]) + "\n")


def green_problem(st, run):
    """Why the green run is not proof that the fix works (the same ids that failed now pass, every step succeeded), or
    ""."""
    failed = run.failed_step
    if failed is not None:
        n = run.index(failed) + 1
        return ("did not finish in the time limit" if xv.timed_out(failed.code) else
                f"still fails at step {n} (exit {failed.code})")
    bad = next((r for r in run if r.problem), None)
    if bad:
        return f"gave no reliable result at step {run.index(bad) + 1}: {bad.problem}"
    if st.get("reads_output"):                              # the verifier says which test ran: the kit cannot
        return ""
    ids, k = st.get("red_ids"), st.get("red_step")
    if not ids:                                             # a run from before ids were kept: it cannot be proven
        return "cannot be checked: this run kept no test ids; start a new run"
    if not k or k > len(run):
        return f"did not run step {k}, where the test failed"
    cases = run[k - 1].cases
    wrong = [(i, testrun.outcome_of(cases, i)) for i in ids if testrun.outcome_of(cases, i) != "pass"]
    if wrong:
        return ("did not pass the test that failed before the fix: "
                + ", ".join(f"{i} is {o}" + (" (skipped)" if o == "skip" else "") for i, o in wrong))
    return ""


def verify(args):
    root = xv.repo_root()
    d = run_dir(root, args.run)
    st = load_state(d)
    meta, _, profile_text = xv.trusted_profile(root, st["head"])
    shadow = xv.Shadow(d, root)
    if st["round"] >= MAX_ROUNDS:
        die(f"round limit ({MAX_ROUNDS}) already reached: see {d / 'HUMAN-GATE.md'}", EXIT_LIMIT)
    check_bug_md(d)
    s_fix = shadow.capture_tree("bugfix fixed snapshot", st["head_snapshot"])
    if shadow.same_tree(s_fix, st["s_red"]):
        die("nothing changed since start: fix the code first")
    changed_since_red = set(shadow.names("--no-renames", st["s_red"], s_fix))     # a moved test left its path
    touched = [f for f in sorted(set(st["red_files"]) | set(st.get("red_sources") or [])) if f in changed_since_red]
    if touched:
        die(f"these files changed after the test was shown failing: {', '.join(touched)}. A test must not be "
            "adjusted to pass. If the change is intended, put the fix aside, run `bugfix.py start` again to prove "
            "the new test red, then reapply the fix.")
    timeout = meta["timeout_minutes"] * 60
    n = st["round"] + 1
    t0 = time.time()
    plan = stored_plan(st)
    splan = suite_plan(meta, "fix the profile")                   # both plans checked before any process runs
    with xv.copy_of(shadow, s_fix, meta, root, prefix="bugfix-green-") as wt:
        run = xv.run_plan(plan, wt, timeout, meta, protect=[root])
    reads = st.get("reads_output", False)
    green_out = run.transcript(READ_LINES) if reads else run.transcript()
    (d / "green.txt").write_text(f"$ {st['test_cmd']}\n(exit {run.code})\n{green_out}\n")
    missing = green_problem(st, run)
    if missing:
        print(f"green: `{st['test_cmd']}` {missing} after the fix; no verifier call, no round used.\n{green_out}")
        sys.exit(EXIT_WORK)
    suite_cmd, suite = (splan.text if splan else ""), "no test_command in the profile"
    suite_state = "none"
    if splan:
        # a copy of its own: the green run's leftovers must not decide the suite
        with xv.copy_of(shadow, s_fix, meta, root, prefix="bugfix-suite-") as wt:
            srun = xv.run_plan(splan, wt, timeout, meta, protect=[root])
        suite_state, why = xv.suite_verdict(srun)
        suite = f"`{suite_cmd}` {why}"
        (d / "suite.txt").write_text(f"$ {suite_cmd}\n(exit {srun.code})\n{srun.transcript()}\nsuite: {why}\n")
    (d / "fix.diff").write_bytes(shadow.patch(st["s_red"], s_fix))
    # the verifier gets its own copy of the same snapshot: in the copy the tests ran in, what they wrote would land
    # in its patch as if it had written it, and its own checks would start from the tests' leftovers
    with xv.copy_of(shadow, s_fix, meta, root, prefix="bugfix-verify-") as wt:
        inp = wt / ".verify-input"
        inp.mkdir()
        for name in ("bug.md", "red.txt", "green.txt", "test.diff", "fix.diff"):
            shutil.copyfile(d / name, inp / name)
        if (d / "suite.txt").exists():
            shutil.copyfile(d / "suite.txt", inp / "suite.txt")
        if n > 1:
            shutil.copyfile(d / f"round-{n - 1}.verify.json", inp / "previous-verification.json")
        (inp / "project.md").write_text(profile_text)
        xv.copy_writing_rules(SKILL.parent, inp)
        prompt = ((SKILL / "verifier.md").read_text() +
                  f"\n\n## This run\n- Round {n} of at most {MAX_ROUNDS}.\n- You are {st['verifier']}; the fix was "
                  f"written by the other vendor's model.\n- The reproducing test command: `{st['test_cmd']}`.\n"
                  + ("- The kit cannot read this runner: answer \"When the kit cannot read the runner\" too.\n" if reads else
                     f"- The tests that failed before the fix and pass now: {', '.join(st.get('red_ids') or [])}.\n") +
                  "- Inputs are in `.verify-input/` in the current directory.\n- Reply with the JSON report only.\n")
        print(f"round {n}: {'the command passes now' if reads else 'green confirmed'}; {st['verifier']} is checking the test and the fix "
              f"(timeout {meta['timeout_minutes']} min)...", flush=True)
        try:
            report = xv.run_verifier(st["verifier"], wt, prompt, READ_SCHEMA if reads else VERIFY_SCHEMA, meta, d, timeout)
        except subprocess.TimeoutExpired:
            xv.verifier_failed(root, d, "bug-fix", st, "timeout",
                               f"the verifier did not finish in {meta['timeout_minutes']} minutes; no round was used",
                               f"{meta['timeout_minutes']} min")
        except xv.VerifierFailure as e:
            xv.verifier_failed(root, d, "bug-fix", st, e.kind, f"{e}; no round was used, run verify again", e.detail)
        (d / f"round-{n}.verify.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        held, named = (), ""
        if reads:
            named = re.sub(r"(:\d+)+$", "", report["failed_test_file"].strip())
            if os.path.isabs(named):                        # the verifier may name it from its own copy
                named = os.path.relpath(os.path.realpath(named), os.path.realpath(wt))
            held, = xv.case_files([testrun.Case(report["failed_test"], "fail", named)], wt)
            held = held.files
        patch = xv.changed_files(wt, s_fix)
        if patch.strip():
            (d / f"round-{n}.verifier-files.patch").write_bytes(patch)
    disc = reading_problems(report, named, held, changed_since_red) if reads else []
    if not report["test_reproduces_bug"]:
        disc.append("the verifier says the test does not reproduce the reported bug")
    if not report["root_cause_fixed"]:
        disc.append("the verifier says the fix does not address the root cause")
    disc += [f"regression: {g['title']} ({g['location']})" for g in report["regressions"]]
    disc += [f"{c['priority']} concern: {c['title']}" for c in report["concerns"] if c["priority"] in ("P0", "P1")]
    if suite_state == "no-result":
        disc.append(f"the full suite gave no reliable result ({suite})")
    elif suite_state == "fails-unproven":                   # no test shows what failed, so it cannot be waived
        disc.append(f"the full suite fails on the fixed state, in a step the kit cannot certify ({suite})")
    elif suite_state == "fails" and not report["suite_failures_preexisting"]:
        disc.append(f"the full suite fails on the fixed state ({suite})")
    st["round"] = n
    st["snapshots"].append(s_fix)
    st["status"] = "accepted" if not disc else ("human_gate" if n >= MAX_ROUNDS else "work")
    st.setdefault("history", []).append({"round": n, "secs": round(time.time() - t0), "open_items": len(disc),
                                         "test_reproduces_bug": bool(report["test_reproduces_bug"]),
                                         "root_cause_fixed": bool(report["root_cause_fixed"]),
                                         "regressions": len(report["regressions"]), "concerns": len(report["concerns"]),
                                         "verifier_model": xv.verifier_model(st["verifier"])})
    st["verifier_model"] = xv.verifier_model(st["verifier"])   # the model this round ran, if the setting changed
    save_state(d, st)
    xv.ledger_record(root, d, "bug-fix", st, None, xv.run_prints(shadow, st["s_red"], s_fix))
    render(d, st, report, disc, green_out, suite)
    print(f"round {n} done in {round(time.time() - t0)} s: {len(disc)} open item(s)")
    for x in disc:
        print(f"  - {x}")
    print(f"report: {d / 'BUGFIX.md'}")
    if st["status"] == "accepted":
        print("status: accepted" + (f" ({READ_LABEL})" if reads else ""))
        sys.exit(EXIT_OK)
    if st["status"] == "human_gate":
        print(f"status: human gate: present {d / 'HUMAN-GATE.md'} to the user")
        sys.exit(EXIT_GATE)
    print(f"status: work left: address the items, then verify again ({MAX_ROUNDS - n} round(s) left)")
    sys.exit(EXIT_WORK)


def status(args):
    root = xv.repo_root()
    d = run_dir(root, args.run)
    st = load_state(d)
    print(json.dumps({k: st[k] for k in ("title", "test_cmd", "host", "verifier", "round", "status")}, indent=2))
    if st.get("reads_output"):
        print(f"note: {READ_LABEL}")
    print(f"run: {d}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--host", required=True, choices=["claude", "codex"])
    how = s.add_mutually_exclusive_group(required=True)
    how.add_argument("--test-cmd", help="runs only the new reproducing test: direct calls joined by `&&`")
    how.add_argument("--test-step-json", help='the same as declared steps: {"v": 1, "steps": [...]}')
    s.add_argument(READ_OPTION, action="store_true", help="for a runner the kit cannot read (any but pytest): the verifier "
                   "reads the output before and after the fix, and the result says so")
    s.add_argument("--title")
    v = sub.add_parser("verify")
    v.add_argument("--run")
    t = sub.add_parser("status")
    t.add_argument("--run")
    args = ap.parse_args()
    {"start": start, "verify": verify, "status": status}[args.cmd](args)


if __name__ == "__main__":
    main()
