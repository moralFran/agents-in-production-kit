#!/usr/bin/env python3
"""Cross-vendor PR review helper for the agent-kit skill core:pr-review.

The host agent (Claude Code or Codex) writes the review; this script hands it to the other vendor for verification
in a throwaway copy of the repository, keeps count of the rounds, and says when the loop is done or needs a human.
The user's repository is only read: snapshots live in a private repository inside the run folder.

    pr_review.py start  --host claude|codex [--base REF]   create a run for the current branch
    pr_review.py verify [--run DIR]                         one verification round by the other vendor
    pr_review.py status [--run DIR]
    pr_review.py doctor --host claude|codex [--live] [--run-tests]   is this repository ready for a review?
    pr_review.py runs [--older-than DAYS] [--reports] [--delete]     what the run folders cost; opt-in cleanup

Exit codes: 0 agreed (done) · 10 work left for the author · 20 human gate · 2 bad input · 3 no project profile ·
4 round limit already reached.

Run files (under <repo>/.agent-kit/runs/pr-review-<run>/; the runs folder ignores itself through its own .gitignore):
findings.json (written by the author) · review.md · round-N.verify.json/.md · round-N.verifier-files.patch ·
PR-REVIEW.md (current consolidated state) · HUMAN-GATE.md · state.json · shadow.git (the snapshots)
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL.parent.parent / "lib"))
import ledger  # noqa: E402
import testrun  # noqa: E402
import xvendor as xv  # noqa: E402

xv.PROG = "pr_review"
die, git = xv.die, xv.git
MAX_ROUNDS = 3
AXES = ["clean-code", "maintainability", "scalability", "security"]
PRIOS = xv.PRIOS
STATUSES = ["open", "fixed", "withdrawn", "deferred"]
EXIT_AGREED, EXIT_BAD, EXIT_SETUP, EXIT_LIMIT, EXIT_WORK, EXIT_GATE = 0, 2, 3, 4, 10, 20

S = {"type": "string"}
VERIFY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["findings", "missed", "regressions", "tests_run", "summary"],
    "properties": {
        "findings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["id", "verdict", "priority_ok", "proposed_priority", "fix_status", "evidence", "commands"],
            "properties": {
                "id": S,
                "verdict": {"type": "string", "enum": ["confirmed", "partial", "refuted", "unverifiable"]},
                "priority_ok": {"type": "boolean"},
                "proposed_priority": {"type": "string", "enum": [""] + PRIOS},
                "fix_status": {"type": "string", "enum": ["not_claimed", "verified", "incomplete", "regressed"]},
                "evidence": S, "commands": {"type": "array", "items": S}}}},
        "missed": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["title", "priority", "axis", "location", "evidence"],
            "properties": {"title": S, "priority": {"type": "string", "enum": ["P0", "P1"]},
                           "axis": {"type": "string", "enum": AXES}, "location": S, "evidence": S}}},
        "regressions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["title", "location", "evidence"],
            "properties": {"title": S, "location": S, "evidence": S}}},
        "tests_run": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "result", "notes"],
            "properties": {"command": S, "result": {"type": "string", "enum": ["pass", "fail", "error", "not_run"]},
                           "notes": S}}},
        "summary": S}}


# ------------------------------------------------------------------------------------------------------------- runs
def run_dir(root, given):
    return xv.pick_run(root, "pr-review", given, "pr_review.py start --host claude|codex")


def load_state(d):
    return json.loads((d / "state.json").read_text())


def save_state(d, st):
    (d / "state.json").write_text(json.dumps(st, indent=2) + "\n")


def start(args):
    root = xv.repo_root()
    host, verifier = args.host, xv.other(args.host)
    base = xv.trusted_base(root, args.base)
    merge_base = git("merge-base", base, "HEAD", cwd=root)
    xv.trusted_profile(root, merge_base)                  # refuses a profile that arrives with the change
    xv.require_verifier(verifier, host, "pr_review.py doctor")
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    rid = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-")
    d = xv.new_run_dir(root, f"pr-review-{rid}")
    shadow = xv.Shadow(d, root).init()
    base_snap = shadow.import_commit(merge_base, f"base {base} at {merge_base[:10]}")
    s0 = shadow.capture_tree("pr-review snapshot 0", base_snap)
    diff = shadow.diff(base_snap, s0)
    if not diff.strip():
        shutil.rmtree(d)
        die(f"no changes between {base} and the current state: nothing to review")
    (d / "pr.diff").write_bytes(shadow.patch(base_snap, s0))
    files = shadow.diff("--name-status", base_snap, s0)
    (d / "changed-files.txt").write_text(files + "\n")
    st = {"host": host, "verifier": verifier, "session": xv.current_session(), "branch": branch, "base": base, "merge_base": merge_base,
          "base_snapshot": base_snap, "head": git("rev-parse", "HEAD", cwd=root), "snapshots": [s0], "round": 0, "status": "reviewing",
          "finding_ids": [], "created": time.strftime("%Y-%m-%d %H:%M:%S"),
          "kit": ledger.kit_version(), "verifier_model": xv.verifier_model(verifier)}
    save_state(d, st)
    xv.ledger_record(root, d, "pr-review", st)
    print(f"run: {d}")
    print(f"branch {branch} vs {base} (merge base {merge_base[:10]}); {len(files.splitlines())} file(s) changed")
    print(f"diff: {d / 'pr.diff'}")
    print(f"verifier: {verifier}")
    print(f"next: write {d / 'findings.json'} (format in guidelines.md), then run: pr_review.py verify")


# ------------------------------------------------------------------------------------------------------- findings
def load_findings(d):
    p = d / "findings.json"
    if not p.exists():
        die(f"missing {p}: write the review first")
    try:
        data = json.loads(p.read_text())
    except ValueError as e:
        die(f"findings.json is not valid JSON: {e}")
    errs, ids = [], set()
    if not isinstance(data.get("summary"), str):
        errs.append("summary: missing or not a string")
    fs = data.get("findings")
    if not isinstance(fs, list):
        die("findings.json: `findings` must be a list")
    for i, f in enumerate(fs):
        where = f"findings[{i}]"
        for k in ("id", "priority", "axis", "title", "location", "problem", "impact", "evidence", "fix", "status",
                  "response"):
            if not isinstance(f.get(k), str):
                errs.append(f"{where}.{k}: missing or not a string")
        if not isinstance(f.get("fix_files", []), list):
            errs.append(f"{where}.fix_files: must be a list")
        if f.get("priority") not in PRIOS:
            errs.append(f"{where}.priority: one of {PRIOS}")
        if f.get("axis") not in AXES:
            errs.append(f"{where}.axis: one of {AXES}")
        if f.get("status") not in STATUSES:
            errs.append(f"{where}.status: one of {STATUSES}")
        if f.get("id") in ids:
            errs.append(f"{where}.id: duplicate {f.get('id')}")
        ids.add(f.get("id"))
        if f.get("status") == "fixed" and not f.get("fix_files"):
            errs.append(f"{where}: status fixed needs fix_files")
    if errs:
        die("findings.json has problems:\n- " + "\n- ".join(errs))
    return data


def render_review(d, data):
    cell = xv.cell
    lines = ["# Review", "", data["summary"], "", "| ID | Priority | Axis | Title | Location | Status |",
             "|---|---|---|---|---|---|"]
    for f in data["findings"]:
        lines.append(f"| {f['id']} | {f['priority']} | {f['axis']} | {cell(f['title'])} | `{cell(f['location'])}` "
                     f"| {f['status']} |")
    for f in data["findings"]:
        lines += ["", f"## {f['id']} · {f['priority']} · {f['axis']} · {f['title']}", "",
                  f"- **Location:** `{f['location']}`", f"- **Problem:** {f['problem']}",
                  f"- **Impact:** {f['impact']}", f"- **Evidence:** {f['evidence']}", f"- **Fix:** {f['fix']}",
                  f"- **Status:** {f['status']}"]
        if f.get("response"):
            lines.append(f"- **Author's response:** {f['response']}")
        if f.get("fix_files"):
            lines.append(f"- **Files changed:** {', '.join(f['fix_files'])}")
    (d / "review.md").write_text("\n".join(lines) + "\n")


# --------------------------------------------------------------------------------------------------------- verifier
def build_prompt(round_no, verifier_name):
    head = (SKILL / "verifier.md").read_text()
    return (f"{head}\n\n## This run\n- Round {round_no} of at most {MAX_ROUNDS}.\n"
            f"- You are {verifier_name}, verifying a review written by the other vendor's model.\n"
            "- Inputs are in `.verify-input/` in the current directory.\n"
            "- Reply with the JSON report only.\n")


def priority_dispute(f, v):
    """The line for a priority the two models do not share, or None when they agree. The verifier answers twice
    (`priority_ok` and `proposed_priority`); when the two answers contradict each other it has not agreed, so the
    review stays open: an "ok" next to another priority used to end a review as agreed."""
    ok, proposed, mine = v["priority_ok"], v["proposed_priority"], f["priority"]
    if ok and proposed in ("", mine):
        return None
    if ok or proposed == mine:
        return (f"{f['id']}: the verifier's priority answer contradicts itself (priority_ok is {str(ok).lower()}, yet "
                f"it proposes {'the same ' + mine if proposed == mine else proposed + ' instead of ' + mine}); "
                "treated as a disagreement until it is settled")
    return f"{f['id']}: verifier proposes {proposed or 'another priority'} instead of {mine}"


def answers_by_id(report):
    """Finding id -> every verdict the verifier gave for it, in order. One verdict is an answer; two are none: taking
    the last one made the order of the verifier's answers decide the review and what the summary said."""
    by_id = {}
    for v in (report or {}).get("findings", []):
        by_id.setdefault(v["id"], []).append(v)
    return by_id


def evaluate(data, report, meta, known_ids=()):
    """Returns (discrepancies, pending, deferrals): lists of human-readable lines.

    A finding seen in an earlier round can never leave findings.json: it must stay, with its outcome as status.
    Withdrawn and deferred findings are verified too: withdrawing one the verifier confirms is a discrepancy, and
    deferring a confirmed finding in fix_priorities is the user's call (human gate). A withdrawn or deferred finding
    in fix_priorities that the verifier only partly confirms is a discrepancy (another round, then the user); refuted
    and unverifiable ones end as the author left them. A priority dispute on a real problem is always a discrepancy."""
    disc, pending, deferrals = [], [], []
    current = {f["id"] for f in data["findings"]}
    for fid in sorted(set(known_ids) - current):
        disc.append(f"{fid}: was in an earlier round and is missing from findings.json; keep it, with status "
                    "fixed, withdrawn (reason in `response`) or deferred")
    by_id = answers_by_id(report)
    for vid in sorted(set(by_id) - current - set(known_ids)):
        disc.append(f"{vid}: the verifier reported on it, but it is not in findings.json")
    for f in data["findings"]:
        answers = by_id.get(f["id"], [])
        if not answers:
            disc.append(f"{f['id']}: the verifier did not report on it")
            continue
        if len(answers) > 1:
            disc.append(f"{f['id']}: the verifier reported on it {len(answers)} times "
                        f"({', '.join(a['verdict'] + '/' + a['fix_status'] for a in answers)}); none of them counts")
            continue
        v = answers[0]
        # confirmed and partial both mean a real problem. Its priority is settled before anything else, in every
        # status: it decides whether the author may drop or defer the finding alone, so a dispute keeps the review open
        confirmed, partial = v["verdict"] == "confirmed", v["verdict"] == "partial"
        dispute = priority_dispute(f, v) if confirmed or partial else None
        gated = f["priority"] in meta["fix_priorities"]
        if dispute:
            disc.append(dispute)
        if f["status"] == "withdrawn":
            if confirmed:
                disc.append(f"{f['id']}: withdrawn by the author, but the verifier confirms it")
            elif partial and (gated or dispute):
                disc.append(f"{f['id']}: withdrawn by the author, but the verifier says partial: part of it is real; "
                            "correct the finding to what it showed, or fix it")
            continue
        if f["status"] == "deferred":
            if partial and (gated or dispute):
                # a real problem, narrower than written: it cannot end deferred with nobody asked. The author corrects
                # the finding (or fixes it); once it is confirmed, deferring it is the user's call
                disc.append(f"{f['id']}: deferred {f['priority']}, but the verifier says partial: correct the finding "
                            "to what it showed, or fix it"
                            + (f"; only the user can defer a confirmed {f['priority']}" if gated else ""))
            if confirmed and gated:
                deferrals.append(f"{f['id']}: confirmed {f['priority']} deferred by the author; only the user can "
                                 f"defer a {f['priority']} (reason given: {f['response'] or 'none'})")
            continue
        if not confirmed:
            disc.append(f"{f['id']}: verifier says {v['verdict']}")
        if f["status"] == "fixed" and v["fix_status"] != "verified":
            disc.append(f"{f['id']}: fix is {v['fix_status']}")
        if v["verdict"] == "confirmed" and f["status"] == "open" and f["priority"] in meta["fix_priorities"]:
            pending.append(f"{f['id']}: confirmed {f['priority']}, not fixed yet")
    for m in report["missed"]:
        disc.append(f"missed {m['priority']}: {m['title']} ({m['location']})")
    for g in report["regressions"]:
        disc.append(f"regression: {g['title']} ({g['location']})")
    return disc, pending, deferrals


def render_verification(d, n, report, disc, pending):
    cell = xv.cell
    lines = [f"# Verification round {n}", "", report["summary"], "",
             "| ID | Verdict | Priority OK | Proposed | Fix | Evidence |", "|---|---|---|---|---|---|"]
    for v in report["findings"]:
        lines.append(f"| {v['id']} | {v['verdict']} | {'yes' if v['priority_ok'] else 'no'} | "
                     f"{v['proposed_priority'] or '—'} | {v['fix_status']} | {cell(v['evidence'])[:400]} |")
    if report["missed"]:
        lines += ["", "## Missed (P0/P1)"] + [f"- **{m['priority']} · {m['axis']} · {m['title']}** "
                                               f"(`{m['location']}`): {m['evidence']}" for m in report["missed"]]
    if report["regressions"]:
        lines += ["", "## Regressions from the fixes"] + [f"- **{g['title']}** (`{g['location']}`): {g['evidence']}"
                                                          for g in report["regressions"]]
    if report["tests_run"]:
        lines += ["", "## Commands run", "", "| Command | Result | Notes |", "|---|---|---|"]
        lines += [f"| `{cell(t['command'])}` | {t['result']} | {cell(t['notes'])[:300]} |" for t in report["tests_run"]]
    lines += ["", "## Open items for the author"] + ([f"- {x}" for x in disc + pending] or ["- none"])
    (d / f"round-{n}.verify.md").write_text("\n".join(lines) + "\n")


def render_summary(d, st, data, report, disc, pending, shadow):
    cell = xv.cell
    status = {"agreed": "Agreed: done", "work": f"In progress (after round {st['round']})",
              "human_gate": "Needs a human decision"}[st["status"]]
    verdicts = answers_by_id(report)
    s0, sn = st["snapshots"][0], st["snapshots"][-1]
    stat = shadow.stat(s0, sn) if s0 != sn else ""
    lines = [f"# PR review · {st['branch']} vs {st['base']}", "",
             f"- **Status:** {status}",
             f"- **Reviewer:** {st['host']} · **verifier:** {st['verifier']} · **rounds:** {st['round']} of {MAX_ROUNDS}",
             "", "## Summary", "", data["summary"], "",
             "## Findings", "", "| ID | Priority | Axis | Title | Status | Verifier | Fix check |",
             "|---|---|---|---|---|---|---|"]
    for f in data["findings"]:
        answers = verdicts.get(f["id"], [])
        shown = lambda key: ("—" if not answers else answers[0][key] if len(answers) == 1
                             else "conflicting: " + " / ".join(a[key] for a in answers))
        lines.append(f"| {f['id']} | {f['priority']} | {f['axis']} | {cell(f['title'])} | {f['status']} | "
                     f"{shown('verdict')} | {shown('fix_status')} |")
    lines += ["", "## Open items"] + ([f"- {x}" for x in disc + pending] or ["- none"])
    if stat:
        lines += ["", "## Code changed by the review fixes (not committed by this tool)", "", "```", stat, "```"]
    lines += ["", f"Details: `review.md`, `round-*.verify.md`, `round-*.verifier-files.patch` in {d.name}/."]
    (d / "PR-REVIEW.md").write_text("\n".join(lines) + "\n")
    if st["status"] == "human_gate":
        why = (f"After {MAX_ROUNDS} verification rounds the reviewers still disagree on:" if st["round"] >= MAX_ROUNDS
               else "The reviewers agree on the rest; these items need the user's decision:")
        gate = ["# Human gate", "", why, ""]
        for x in disc + pending:
            gate.append(f"- {x}")
        gate += ["", "Decide each item: accept the finding (and its fix), reject it, or defer it. The author's "
                 "position is in `review.md`; the verifier's evidence is in the last `round-N.verify.md`."]
        (d / "HUMAN-GATE.md").write_text("\n".join(gate) + "\n")


def verify(args):
    root = xv.repo_root()
    d = run_dir(root, args.run)
    st = load_state(d)
    meta, _, profile_text = xv.trusted_profile(root, st["merge_base"])
    shadow = xv.Shadow(d, root)
    if st["round"] >= MAX_ROUNDS:
        die(f"round limit ({MAX_ROUNDS}) already reached: see {d / 'HUMAN-GATE.md'}", EXIT_LIMIT)
    data = load_findings(d)
    render_review(d, data)
    n = st["round"] + 1
    prev = st["snapshots"][-1]
    sn = shadow.capture_tree(f"pr-review snapshot {n}", st["base_snapshot"])
    t0 = time.time()
    with xv.copy_of(shadow, sn, meta, root, prefix="pr-review-") as wt:
        inp = wt / ".verify-input"
        inp.mkdir()
        shutil.copyfile(d / "findings.json", inp / "findings.json")
        shutil.copyfile(d / "pr.diff", inp / "pr.diff")
        (inp / "fixes.diff").write_bytes(shadow.patch(st["snapshots"][0], sn))
        (inp / "fixes-this-round.diff").write_bytes(shadow.patch(prev, sn))
        if n > 1:
            shutil.copyfile(d / f"round-{n - 1}.verify.json", inp / "previous-verification.json")
        (inp / "project.md").write_text(profile_text)
        shutil.copyfile(SKILL / "guidelines.md", inp / "guidelines.md")
        xv.copy_writing_rules(SKILL.parent, inp)
        print(f"round {n}: {st['verifier']} is verifying in {wt} (timeout {meta['timeout_minutes']} min)...",
              flush=True)
        try:
            report = xv.run_verifier(st["verifier"], wt, build_prompt(n, st["verifier"]), VERIFY_SCHEMA, meta, d,
                                     meta["timeout_minutes"] * 60)
        except subprocess.TimeoutExpired:
            xv.verifier_failed(root, d, "pr-review", st, "timeout",
                               f"the verifier did not finish in {meta['timeout_minutes']} minutes; no round was used",
                               f"{meta['timeout_minutes']} min")
        except xv.VerifierFailure as e:
            xv.verifier_failed(root, d, "pr-review", st, e.kind, f"{e}; no round was used, run verify again", e.detail)
        (d / f"round-{n}.verify.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        patch = xv.changed_files(wt, sn)
        if patch.strip():
            (d / f"round-{n}.verifier-files.patch").write_bytes(patch)
    disc, pending, deferrals = evaluate(data, report, meta, st.get("finding_ids", []))
    pending = pending + deferrals
    render_verification(d, n, report, disc, pending)
    st["round"] = n
    st["snapshots"].append(sn)
    st["finding_ids"] = sorted(set(st.get("finding_ids", [])) | {f["id"] for f in data["findings"]})
    if not (disc or pending):
        st["status"] = "agreed"
    elif n >= MAX_ROUNDS or (not disc and len(pending) == len(deferrals)):
        st["status"] = "human_gate"            # out of rounds, or only the user's decisions are left
    else:
        st["status"] = "work"
    verdicts = {}
    for v in report["findings"]:
        verdicts[v["verdict"]] = verdicts.get(v["verdict"], 0) + 1
    st.setdefault("history", []).append({"round": n, "secs": round(time.time() - t0), "discrepancies": len(disc),
                                         "pending_fixes": len(pending), "verdicts": verdicts,
                                         "verifier_model": xv.verifier_model(st["verifier"]),
                                         "missed": len(report["missed"]), "regressions": len(report["regressions"])})
    st["verifier_model"] = xv.verifier_model(st["verifier"])   # the model this round ran, if the setting changed
    save_state(d, st)
    counts = {"by_priority": {}, "by_status": {}}
    for f in data["findings"]:
        for key, name in (("by_priority", f["priority"]), ("by_status", f["status"])):
            counts[key][name] = counts[key].get(name, 0) + 1
    xv.ledger_record(root, d, "pr-review", st, {"findings": counts}, xv.run_prints(shadow, st["base_snapshot"], sn))
    render_summary(d, st, data, report, disc, pending, shadow)
    print(f"round {n} done in {round(time.time() - t0)} s: {len(disc)} discrepancy(ies), {len(pending)} pending fix(es)")
    for x in disc + pending:
        print(f"  - {x}")
    print(f"report: {d / f'round-{n}.verify.md'}  ·  summary: {d / 'PR-REVIEW.md'}")
    if st["status"] == "agreed":
        print("status: agreed: the loop is done")
        sys.exit(EXIT_AGREED)
    if st["status"] == "human_gate":
        print(f"status: human gate: present {d / 'HUMAN-GATE.md'} to the user")
        sys.exit(EXIT_GATE)
    print(f"status: work left: address the items, update findings.json, then verify again "
          f"({MAX_ROUNDS - n} round(s) left)")
    sys.exit(EXIT_WORK)


# ----------------------------------------------------------------------------------------------------------- doctor
def doctor(args):
    rows = []

    def add(level, check, detail=""):
        rows.append((level, check, detail))

    def report():
        marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
        for level, check, detail in rows:
            print(f"[{marks[level]}] {check}" + (f": {detail}" if detail else ""))
        failed = sum(1 for r in rows if r[0] == "fail")
        print(f"doctor: {'ready' if not failed else f'{failed} problem(s) to fix before a review'}")
        sys.exit(1 if failed else 0)

    add("ok" if sys.version_info >= (3, 9) else "fail", "python 3.9 or later", sys.version.split()[0])
    if not shutil.which("git"):
        add("fail", "git on PATH")
        report()
    gv = re.search(r"(\d+)\.(\d+)", subprocess.run(["git", "--version"], capture_output=True, text=True).stdout)
    add("ok" if gv and (int(gv.group(1)), int(gv.group(2))) >= (2, 25) else "fail", "git 2.25 or later",
        gv.group(0) if gv else "unknown")
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if r.returncode != 0:
        add("fail", "inside a git repository", "run this from the repository you want reviewed")
        report()
    root = Path(r.stdout.strip())
    has_head = xv.ref_exists(root, "HEAD")
    add("ok" if has_head else "fail", "the repository has a commit", "" if has_head else "commit something first")

    p = root / ".agent-kit" / "project.md"
    meta = {}
    if not p.exists():
        add("fail", "project profile", f"{p.relative_to(root)} missing: run the project-profile skill")
    else:
        meta, _ = xv.parse_profile(p)
        problems = xv.profile_problems(meta)
        add("fail" if problems else "ok", "project profile", "; ".join(problems) or str(p.relative_to(root)))
        missing = [x for x in xv.split_list(meta.get("worktree_links")) if not (root / x).exists()]
        if missing:
            add("warn", "worktree_links", f"not present in this checkout: {', '.join(missing)}")
        if meta.get("isolate_commands", True) is not False:
            problem = xv.isolation_problem()
            add("fail" if problem else "ok", "isolation for setup and test commands",
                f"{problem}; or set `isolate_commands: false`" if problem
                else ("sandbox-exec" if sys.platform == "darwin" else "bubblewrap"))
        aliases = xv.aliased_mounts(root)
        add("warn" if aliases or aliases is None else "ok", "mounts",
            "the mount table could not be read, so a path that exposes this checkout cannot be ruled out"
            if aliases is None else
            ("another path exposes this checkout, and a command could write it there: " + ", ".join(aliases))
            if aliases else "no bind or FUSE mount exposes this checkout under another path")

    dockerfiles, gaps = xv.dockerignore_gaps(root)
    for ign, missing in gaps:
        where = ign.relative_to(root) if ign.exists() else f"{ign.relative_to(root)} (missing)"
        add("warn", ".dockerignore", f"{where} lets {', '.join(missing)} into images; add those lines, after any `!` "
            "line that brings them back (`*.md` or `AGENTS.md` alone match only the build context's root)")
    if dockerfiles and not gaps:
        add("ok", ".dockerignore", "agent instructions stay out of images at every depth")
    try:
        found = xv.trusted_base(root, args.base)         # never from this branch's own profile
        add("ok", "base branch", found)
    except SystemExit:
        found = None
        add("fail", "base branch", "not found or not allowed (see the message above)")
    if sys.platform == "darwin" and meta.get("isolate_commands", True) is not False:
        # the setting that applies is the trusted profile's (the base), as for every command the review runs
        try:
            smeta = xv.trusted_profile(root, git("merge-base", found, "HEAD", cwd=root))[0] if found else None
        except SystemExit:
            smeta = None
        if smeta is None:
            add("warn", "sandbox", "the trusted profile could not be read, so whether your temp and cache folders stay "
                "writable is unknown")
        elif smeta.get("sandbox_user_dirs", True) is not False:
            add("warn", "sandbox", "your temp and cache folders stay writable for setup and test commands ("
                + ", ".join(xv.user_dirs()) + "): Java and some compilers need them; `sandbox_user_dirs: false` in the "
                "base branch's profile closes them")
        else:
            add("ok", "sandbox", "your temp and cache folders are closed (`sandbox_user_dirs: false` in the trusted profile)")
    for w in xv.profile_warnings(meta):
        add("warn", "project profile", w)

    verifier = xv.other(args.host)
    ok, detail = xv.verifier_logged_in(verifier)
    add("ok" if ok else "fail", f"verifier CLI ({verifier}) installed and logged in", detail)
    if verifier == "claude":
        tool = "sandbox-exec" if sys.platform == "darwin" else "bwrap"
        add("ok" if shutil.which(tool) else "fail", "sandbox for the Claude verifier",
            tool if shutil.which(tool) else f"`{tool}` not found; the verifier refuses to run unsandboxed")
        if os.environ.get("ANTHROPIC_API_KEY"):
            add("ok", "ANTHROPIC_API_KEY is set", "ignored: the verifier uses the plan login, not the API key")
    if args.live:
        ok, detail = xv.live_ping(verifier)
        add("ok" if ok else "fail", f"live call to {verifier}", detail)
    else:
        add("warn", f"live call to {verifier}", "skipped; `--live` proves the login works (a revoked token "
            "still passes the status check)")

    def label(m, trusted=True):
        name = "test_steps" if m.get("test_steps") else f"test_command `{m.get('test_command')}`"
        return name + (" (trusted profile)" if trusted else "")

    if args.run_tests:
        # the plan that runs comes from the trusted profile (the base version when this branch changed it), so it is
        # looked up even when this checkout's profile has none
        if not found:                                    # HEAD would make the branch's own profile trusted
            add("fail", "test_command", "not run: no trusted base to take the profile from (pass --base)")
            report()
        merge_base = git("merge-base", found, "HEAD", cwd=root)
        try:
            tmeta, _, _ = xv.trusted_profile(root, merge_base)
        except SystemExit:
            add("fail", "test_command", "no trusted profile to take the command from (see the message above)")
            report()
        try:
            plan = testrun.plan_from_profile(tmeta)      # the whole plan is checked before setup or any step runs
        except testrun.Refused as e:
            plan = None
            add("fail", label(tmeta), str(e))
        else:
            if plan is None:
                add("warn", "test_command", "the trusted profile has none, so nothing ran")
        if plan is not None:
            # like a review: the current files in a throwaway copy, the checkout itself not writable
            t0 = time.time()
            tmp = Path(tempfile.mkdtemp(prefix="agent-kit-doctor-"))
            try:
                shadow = xv.Shadow(tmp, root).init()
                snap = shadow.capture_tree("doctor snapshot", shadow.import_commit(merge_base, "doctor base"))
                with xv.copy_of(shadow, snap, tmeta, root, prefix="doctor-") as wt:
                    run = xv.run_plan(plan, wt, tmeta["timeout_minutes"] * 60, tmeta, protect=[root])
                state, why = xv.suite_verdict(run)
                level = {"passes": "ok", "passes-unproven": "warn"}.get(state, "fail")
                last = next((x for x in reversed(run[-1].output.splitlines()) if x.strip()), "") if run else ""
                add(level, label(tmeta), f"{why}; {round(time.time() - t0)} s in a throwaway copy"
                    + (f"; last line: {last.strip()[:150]}" if last and state != "fails" else ""))
            except SystemExit:
                add("fail", label(tmeta), "the throwaway copy could not be prepared (see the message above)")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    else:
        try:
            plan = testrun.plan_from_profile(meta)
        except testrun.Refused as e:
            add("fail", label(meta, False), str(e))
        else:
            if plan is None:
                add("warn", "test_command", "empty: the verifier will look for the tests on its own")
            else:
                add("warn", label(meta, False), "not run; `--run-tests` runs it")

    mem = root / ".agent-kit" / "memory"
    script = SKILL.parent / "project-memory" / "scripts" / "memory.py"
    if not mem.exists():
        add("ok", "project memory", "not set up (optional)")
    elif script.exists():
        mr = subprocess.run([sys.executable, str(script), "check"], cwd=root, capture_output=True, text=True)
        warns = [line for line in mr.stdout.splitlines() if line.startswith("warning:")]
        add("ok" if mr.returncode == 0 else "fail", "project memory",
            "; ".join(warns)[:200] or (mr.stdout.strip().splitlines() or ["check: ok"])[-1])
    report()


def status(args):
    root = xv.repo_root()
    d = run_dir(root, args.run)
    st = load_state(d)
    print(json.dumps({k: st[k] for k in ("branch", "base", "host", "verifier", "round", "status")}, indent=2))
    print(f"run: {d}")


def runs(args):
    """Size and age of every folder in .agent-kit/runs (pr-review, bug-fix and Change Explorer runs), and the cleanup
    of the finished ones. Without --delete nothing is removed: the same table is the preview."""
    root = xv.repo_root()
    try:
        rows = xv.runs_overview(root)
        base, owned = xv.runs_owned(root)
    except OSError as e:                      # there and unreadable is not the same as empty
        die(f"cannot read .agent-kit/runs ({e.strerror or e}): nothing was listed and nothing was deleted", 1)
    if not rows:
        print("no run folders in .agent-kit/runs")
        return
    if not owned:
        print(f".agent-kit/runs is a link to {base.resolve()}: those runs belong to that place. They are listed "
              "here and never cleaned from this checkout; run the cleanup in the checkout that owns them.")
    mb = lambda n: f"{n / 1e6:.1f} MB"
    chosen = xv.runs_to_remove(rows, args.older_than, args.reports)
    names = {r["name"] for r in chosen}
    print(f"{'run':<48} {'kind':<11} {'age':>6} {'size':>10}")
    for r in rows:
        mark = "  <- remove" if r["name"] in names else f"  ({r['state']})" if r["kind"] == "unknown" and r["state"] else ""
        print(f"{r['name']:<48} {r['kind']:<11} {int(r['days']):>4} d {mb(r['bytes']):>10}{mark}")
    print(f"total: {len(rows)} folder(s), {mb(sum(r['bytes'] for r in rows))}")
    what = f"{len(chosen)} finished run(s){' and report(s)' if args.reports else ''} unchanged for {args.older_than} day(s) or more"
    unread = [r for r in rows if r.get("unreadable")]     # not judged: the listing is incomplete, and that is an error
    for r in unread:
        print(f"cannot read {r['name']}: {r['state']}. It was not judged and is never deleted like this.")
    if not args.delete:
        print(f"preview: {what}, {mb(sum(r['bytes'] for r in chosen))}; nothing was deleted. Add --delete to remove "
              "them. Open runs, human-gate runs, an analysis not rendered yet and folders without a state are always kept.")
        if unread:
            sys.exit(1)
        return
    try:
        removed, kept, failed = xv.runs_delete(root, chosen, args.older_than, args.reports)
    except OSError as e:
        die(f"cannot read .agent-kit/runs ({e.strerror or e}): the cleanup stopped; list the runs again", 1)
    print(f"removed {len(removed)} run(s), {mb(sum(r['bytes'] for r in removed))} ({what}).")
    for r in kept:
        print(f"{'not removed' if r.get('error') else 'kept'} {r['name']}: {r['why']}")
    for r in failed:
        print(f"FAILED {r['name']}: {r['why']}. What is left of it is still in .agent-kit/runs/{r['name']}.")
    if failed or unread or any(r.get("error") for r in kept):
        sys.exit(1)                           # asked to remove and could not: never a success for whoever automates this


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--host", required=True, choices=["claude", "codex"])
    s.add_argument("--base")
    v = sub.add_parser("verify")
    v.add_argument("--run")
    t = sub.add_parser("status")
    t.add_argument("--run")
    dr = sub.add_parser("doctor")
    dr.add_argument("--host", required=True, choices=["claude", "codex"])
    dr.add_argument("--base", help="the branch to review against, when it cannot be found on its own")
    dr.add_argument("--live", action="store_true", help="make one tiny real call to the verifier")
    dr.add_argument("--run-tests", action="store_true", help="run the profile's test_command")
    rn = sub.add_parser("runs")
    rn.add_argument("--older-than", type=int, default=30, metavar="DAYS", help="age a finished run needs (default 30)")
    rn.add_argument("--reports", action="store_true", help="also Change Explorer reports of that age")
    rn.add_argument("--delete", action="store_true", help="remove them; without it, only the preview")
    args = ap.parse_args()
    if args.cmd == "runs" and args.older_than < 0:
        die("--older-than needs 0 or more days")
    {"start": start, "verify": verify, "status": status, "doctor": doctor, "runs": runs}[args.cmd](args)


if __name__ == "__main__":
    main()
