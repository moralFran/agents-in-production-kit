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
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL.parent.parent / "lib"))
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


def run_dir(root, given):
    return xv.pick_run(root, "bugfix", given, "bugfix.py start --host claude|codex --test-cmd ...")


def load_state(d):
    return json.loads((d / "state.json").read_text())


def save_state(d, st):
    (d / "state.json").write_text(json.dumps(st, indent=2) + "\n")


def start(args):
    root = xv.repo_root()
    if not xv.ref_exists(root, "HEAD"):
        die("the repository has no commit yet: commit the code first")
    head = git("rev-parse", "HEAD", cwd=root)
    meta, _, _ = xv.trusted_profile(root, head)
    host, verifier = args.host, xv.other(args.host)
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
        code, out = xv.run_isolated(args.test_cmd, wt, meta, timeout, protect=[root])
    # red means the test ran to the end and failed. A command stopped at the time limit, or one the shell could not
    # start, proves nothing about the bug: recording it as red would accept any test that hangs or has a typo
    no_result = (f"did not finish in {meta['timeout_minutes']} minutes" if xv.timed_out(code) else
                 "could not be run (the shell did not find it or could not execute it)" if code in (126, 127) else "")
    if no_result:
        shutil.rmtree(d)
        die(f"`{args.test_cmd}` {no_result}, so it did not fail: this is not a reproduced bug. A test for a hang needs "
            f"its own short time limit and a failing assertion; otherwise fix the command, or raise "
            f"`timeout_minutes` in the profile.\n{out}", EXIT_NO_RESULT)
    if code == 0:
        shutil.rmtree(d)
        die(f"`{args.test_cmd}` passes without the fix, so it does not reproduce the bug. Make the test fail for "
            f"the reported reason first.\n{out}", EXIT_GREEN_BEFORE)
    (d / "red.txt").write_text(f"$ {args.test_cmd}\n(exit {code})\n{out}\n")
    (d / "test.diff").write_bytes(shadow.patch(head_snap, s_red))
    shutil.copyfile(SKILL / "bug-template.md", d / "bug.md")
    st = {"host": host, "verifier": verifier, "session": xv.current_session(), "title": args.title or "", "test_cmd": args.test_cmd,
          "head": head, "head_snapshot": head_snap, "s_red": s_red, "red_files": red_files,
          "snapshots": [], "round": 0, "status": "red", "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    save_state(d, st)
    print(f"run: {d}")
    print(f"red: `{args.test_cmd}` fails before the fix (exit {code}); files in the red state: {', '.join(red_files)}")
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
    lines = [f"# Bug fix · {st['title'] or d.name}", "", f"- **Status:** {status}",
             f"- **Author:** {st['host']} · **verifier:** {st['verifier']} · **rounds:** {st['round']} of {MAX_ROUNDS}",
             f"- **Reproducing test:** `{st['test_cmd']}`: fails before the fix (red.txt), passes after (green.txt)",
             f"- **Full suite:** {suite}", "",
             "## Verifier", "", report["summary"], "",
             f"- **Test reproduces the bug:** {'yes' if report['test_reproduces_bug'] else 'no'}: "
             f"{report['test_evidence']}",
             f"- **Fix addresses the root cause:** {'yes' if report['root_cause_fixed'] else 'no'}: "
             f"{report['fix_evidence']}"]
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
    changed_since_red = set(shadow.names(st["s_red"], s_fix))
    touched = [f for f in st["red_files"] if f in changed_since_red]
    if touched:
        die(f"these files changed after the test was shown failing: {', '.join(touched)}. A test must not be "
            "adjusted to pass. If the change is intended, put the fix aside, run `bugfix.py start` again to prove "
            "the new test red, then reapply the fix.")
    timeout = meta["timeout_minutes"] * 60
    n = st["round"] + 1
    t0 = time.time()
    with xv.copy_of(shadow, s_fix, meta, root, prefix="bugfix-green-") as wt:
        code, green_out = xv.run_isolated(st["test_cmd"], wt, meta, timeout, protect=[root])
        (d / "green.txt").write_text(f"$ {st['test_cmd']}\n(exit {code})\n{green_out}\n")
        if code != 0:
            how = "did not finish in the time limit" if xv.timed_out(code) else f"still fails (exit {code})"
            print(f"green: `{st['test_cmd']}` {how} after the fix; no verifier call, no round used.\n{green_out}")
            sys.exit(EXIT_WORK)
        suite_cmd = meta.get("test_command") or ""
        suite = "no test_command in the profile"
        suite_failed = False
        if suite_cmd:
            scode, sout = xv.run_isolated(suite_cmd, wt, meta, timeout, protect=[root])
            (d / "suite.txt").write_text(f"$ {suite_cmd}\n(exit {scode})\n{sout}\n")
            suite_failed = scode != 0
            suite = f"`{suite_cmd}` " + ("passes" if not suite_failed else "did not finish in the time limit"
                                         if xv.timed_out(scode) else f"fails (exit {scode})")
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
                  "- Inputs are in `.verify-input/` in the current directory.\n- Reply with the JSON report only.\n")
        print(f"round {n}: green confirmed; {st['verifier']} is checking the test and the fix "
              f"(timeout {meta['timeout_minutes']} min)...", flush=True)
        try:
            report = xv.run_verifier(st["verifier"], wt, prompt, VERIFY_SCHEMA, meta, d, timeout)
        except subprocess.TimeoutExpired:
            die(f"the verifier did not finish in {meta['timeout_minutes']} minutes")
        (d / f"round-{n}.verify.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        patch = xv.changed_files(wt, s_fix)
        if patch.strip():
            (d / f"round-{n}.verifier-files.patch").write_bytes(patch)
    disc = []
    if not report["test_reproduces_bug"]:
        disc.append("the verifier says the test does not reproduce the reported bug")
    if not report["root_cause_fixed"]:
        disc.append("the verifier says the fix does not address the root cause")
    disc += [f"regression: {g['title']} ({g['location']})" for g in report["regressions"]]
    disc += [f"{c['priority']} concern: {c['title']}" for c in report["concerns"] if c["priority"] in ("P0", "P1")]
    if suite_failed and not report["suite_failures_preexisting"]:
        disc.append(f"the full suite fails on the fixed state ({suite})")
    st["round"] = n
    st["snapshots"].append(s_fix)
    st["status"] = "accepted" if not disc else ("human_gate" if n >= MAX_ROUNDS else "work")
    st.setdefault("history", []).append({"round": n, "secs": round(time.time() - t0), "open_items": len(disc)})
    save_state(d, st)
    render(d, st, report, disc, green_out, suite)
    print(f"round {n} done in {round(time.time() - t0)} s: {len(disc)} open item(s)")
    for x in disc:
        print(f"  - {x}")
    print(f"report: {d / 'BUGFIX.md'}")
    if st["status"] == "accepted":
        print("status: accepted")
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
    print(f"run: {d}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--host", required=True, choices=["claude", "codex"])
    s.add_argument("--test-cmd", required=True, help="runs only the new reproducing test")
    s.add_argument("--title")
    v = sub.add_parser("verify")
    v.add_argument("--run")
    t = sub.add_parser("status")
    t.add_argument("--run")
    args = ap.parse_args()
    {"start": start, "verify": verify, "status": status}[args.cmd](args)


if __name__ == "__main__":
    main()
