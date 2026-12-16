#!/usr/bin/env python3
"""kit scorecard: what the kit did in this repository, read from its local records. It writes nothing and calls no
model.

    scorecard.py [--days N] [--json]         runs per kit version, what happened later to the code, hook use
    scorecard.py --log [--days N] [--all]    the hook log, one line per hook run, for a person to read
    scorecard.py --all                       hook use per repository instead of this repository's

Sources: `.agent-kit/ledger/` of this repository and of its linked worktrees (see ledger.py), and the user's hook
log `~/.agent-kit/log/hooks.jsonl` (see hooklog.py).

What "later" means. A run stores prints (hashes) of the lines it added. A line counts as rewritten when a later
accepted bug-fix run, or a later commit reachable from HEAD, removes it from the same file path. A review hit by a
bug-fix run or by a commit whose subject says fix, bug, revert, hotfix or regression is listed as "escaped"; a bug
fix hit the same way as "came back"; any other rewrite as rework. These are signals to look at, not verdicts: a
rewrite is not always a defect, a renamed file loses its prints, and a problem nobody fixed leaves no trace.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hooklog  # noqa: E402
import ledger  # noqa: E402

FIX_WORDS = re.compile(r"\b(fix(e[sd])?|bug(fix)?|revert(s|ed)?|hotfix|regression)\b", re.I)
FINISHED = {"pr-review": "agreed", "bug-fix": "accepted"}
RUN_SKILLS = {"pr-review": "pr-review", "bug-fix": "bug-fix"}     # router skill name -> run kind
MAX_COMMITS = 5000      # commits read per scorecard; past that the report says the history was cut
PATH_CHUNK = 200        # paths per `git log` call
# git only reads: no index refresh, and no fetch of a missing object in a partial clone (a missing blob is unknown)
READ_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_LAZY_FETCH": "1"}


def git(root, *args, raw=False):
    """git's output, or None when the command fails. Only reads."""
    try:
        r = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=root, capture_output=True, env=READ_ENV,
                           timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout if raw else r.stdout.decode("utf-8", "replace")


def checkouts(cwd):
    """The top of the repository `cwd` is in, then its other worktrees: each keeps its own ledger."""
    top = git(cwd, "rev-parse", "--show-toplevel")
    if not top or not top.strip():
        return [Path(cwd).resolve()]
    roots = [Path(top.strip()).resolve()]
    listed = git(cwd, "worktree", "list", "--porcelain") or ""
    for line in listed.splitlines():
        if line.startswith("worktree "):
            p = Path(line[len("worktree "):]).resolve()
            if p not in roots and p.is_dir():
                roots.append(p)
    return roots


# ------------------------------------------------------------------------------------------------------------ runs
def load_runs(roots, since):
    runs = []
    for root in roots:
        for row in ledger.read_runs(root).values():
            if row.get("updated_ts", 0) >= since and row.get("kind") in FINISHED:
                row["_root"] = root
                row["_key"] = (str(root), row["run"])              # two worktrees can hold runs of the same name
                row["_prints"] = ledger.read_prints(root, row["run"])
                runs.append(row)
    return sorted(runs, key=lambda r: (r.get("first_ts") or 0, r["run"], str(r["_root"])))


def load_failures(roots, since):
    """[(kit content, failure kind)] for every verifier failure recorded in the window (a failed verify leaves a
    line of its own; the run's last line may be a later success)."""
    out = []
    for root in roots:
        for row in ledger.read_lines(root, "runs.jsonl"):
            if row.get("failure") and row.get("updated_ts", 0) >= since:
                out.append(((row.get("kit") or {}).get("content") or "unknown", row["failure"]))
    return out


def finished(run):
    return run.get("status") == FINISHED.get(run.get("kind"))


def blob(root, sha):
    """A blob's bytes; b"" for "no file on that side"; None when the object is not in the repository (a partial
    clone): unknown, never guessed as empty."""
    if set(sha) == {"0"}:
        return b""
    return git(root, "cat-file", "blob", sha, raw=True)


def commit_removals(roots, since, paths):
    """([(sha, time, subject, {path: set of prints removed})], cut) for the commits after `since`, reachable from the
    HEAD of any of `roots` (the worktrees of one repository), that touch `paths`. Renames are followed, so moving a
    file is not a removal of its lines; a side that cannot be read is skipped."""
    if not paths:
        return [], False
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(since))
    heads = sorted({h.strip() for h in (git(r, "rev-parse", "HEAD") for r in roots) if h and h.strip()})
    if not heads:
        return [], False
    root, wanted, seen = roots[0], sorted(paths), {}
    for k in range(0, len(wanted), PATH_CHUNK):                 # only the commits that touch these files
        log = git(root, "log", "--no-merges", f"--since={stamp}", "--format=%H%x00%ct%x00%s", *heads, "--",
                  *wanted[k:k + PATH_CHUNK])
        for line in (log or "").splitlines():
            parts = line.split("\0", 2)
            if len(parts) == 3 and parts[1].isdigit():
                seen[parts[0]] = (int(parts[1]), parts[2])
    cut = len(seen) > MAX_COMMITS
    out = []
    for sha, (when, subject) in sorted(seen.items(), key=lambda x: -x[1][0])[:MAX_COMMITS]:
        raw = git(root, "diff-tree", "-r", "--root", "-M", "--no-commit-id", "--no-abbrev", "--raw", "-z", sha, raw=True)
        if not raw:
            continue
        fields, removed, i = raw.split(b"\0"), {}, 0
        while i < len(fields) - 1:
            meta = fields[i].decode("utf-8", "replace").split()
            if len(meta) < 5:
                i += 1
                continue
            two = meta[4][:1] in ("R", "C")
            old_path = fields[i + 1].decode("utf-8", "replace")
            i += 3 if two else 2
            if old_path not in paths or meta[4][:1] == "C":         # a copy leaves the source as it was
                continue
            change = ledger.changed_prints(blob(root, meta[2]), blob(root, meta[3]))
            if change and change[1]:
                removed[old_path] = set(change[1])
        if removed:
            out.append((sha, when, subject, removed))
    return out, cut


def later_outcomes(runs, checkouts=()):
    """({run key: [hit]}, history cut) where a hit is {"by": "run"|"commit", "id", "subject", "fix": bool, "lines": n}.
    All worktrees of the repository are one history: a fix made in another worktree still names the run it hit, so
    the commits are searched from the HEAD of every checkout, not only of those that hold records."""
    printed = [r for r in runs if r["_prints"]]
    if not printed:
        return {}, False
    paths = {p for r in printed for p, v in r["_prints"]["files"].items() if v.get("added")}
    roots = sorted({r["_root"] for r in printed}, key=str)
    roots += [c for c in checkouts if c not in roots]
    commits, cut = commit_removals(roots, min(r.get("updated_ts", 0) for r in printed), paths)
    hits = {}
    for a in printed:
        added = {p: set(v.get("added", ())) for p, v in a["_prints"]["files"].items()}
        found = []
        for b in printed:                                    # (a) a later accepted bug fix removes lines `a` added
            if b is a or b["kind"] != "bug-fix" or not finished(b) or b.get("updated_ts", 0) <= a.get("updated_ts", 0):
                continue
            n = sum(len(added.get(p, set()) & set(v.get("removed", ()))) for p, v in b["_prints"]["files"].items())
            if n:
                found.append({"by": "run", "id": b["run"], "subject": "", "fix": True, "lines": n,
                              "checkout": b["_root"].name})
        for sha, when, subject, removed in commits:          # (b) a later commit does
            if when <= a.get("updated_ts", 0):
                continue
            n = sum(len(added.get(p, set()) & gone) for p, gone in removed.items())
            if n:
                found.append({"by": "commit", "id": sha[:10], "subject": subject[:80], "fix": bool(FIX_WORDS.search(subject)), "lines": n})
        if found:
            hits[a["_key"]] = found
    return hits, cut


def outcome_label(run, found):
    if not found:
        return ""
    if not finished(run):
        return "rewritten later (the run had not finished)"
    if not any(h["fix"] for h in found):
        return "rework"
    return "escaped" if run["kind"] == "pr-review" else "came back"


def add(d, key, n=1):
    d[key] = d.get(key, 0) + n


def summarize_runs(runs, hits, failures=()):
    versions = {}

    def version(content):
        return versions.setdefault(content, {
            "content": content, "commit": "", "dirty": False, "first": "", "last": "",
            "reviews": {"runs": 0, "ended": {}, "findings": 0, "last_round": {}, "added_by_verifier_round_1": 0, "rounds": 0},
            "bug_fixes": {"runs": 0, "ended": {}, "round_1": 0, "round_1_test_did_not_reproduce": 0, "rounds": 0},
            "verifier_failures": {},
            "later": {"finished_with_prints": 0, "escaped": 0, "came_back": 0, "rework": 0}})
    for r in runs:
        kit = r.get("kit") or {}
        v = version(kit.get("content") or "unknown")
        if kit.get("commit"):
            v["commit"], v["dirty"] = kit["commit"], bool(kit.get("dirty")) or v["dirty"]
        day = (r.get("created") or "")[:10]
        v["first"] = min(v["first"] or day, day)
        v["last"] = max(v["last"], (r.get("updated") or "")[:10])
        rounds = r.get("rounds") or []
        if r["kind"] == "pr-review":
            s = v["reviews"]
            s["runs"] += 1
            add(s["ended"], {"agreed": "agreed", "human_gate": "human gate"}.get(r["status"], "unfinished"))
            s["findings"] += sum((r.get("findings") or {}).get("by_priority", {}).values())
            for name, n in (rounds[-1].get("verdicts") or {}).items() if rounds else ():
                add(s["last_round"], name, n)
            s["added_by_verifier_round_1"] += rounds[0].get("missed", 0) if rounds else 0
            s["rounds"] += len(rounds)
        else:
            s = v["bug_fixes"]
            s["runs"] += 1
            end = ("accepted in round 1" if len(rounds) == 1 else "accepted later") if r["status"] == "accepted" else \
                "human gate" if r["status"] == "human_gate" else "unfinished"
            add(s["ended"], end)
            if rounds:
                s["round_1"] += 1
                s["round_1_test_did_not_reproduce"] += 0 if rounds[0].get("test_reproduces_bug", True) else 1
            s["rounds"] += len(rounds)
        observable = bool(r["_prints"]) and any(v.get("added") for v in r["_prints"]["files"].values())
        if observable and finished(r):                       # finished runs with a line to follow; nothing else counts
            v["later"]["finished_with_prints"] += 1
            label = outcome_label(r, hits.get(r["_key"]))
            if label in ("escaped", "came back", "rework"):
                add(v["later"], label.replace(" ", "_"))
    for content, kind in failures:                         # infrastructure, apart from what the verifier decided
        add(version(content)["verifier_failures"], kind)
    return list(versions.values())


# ----------------------------------------------------------------------------------------------------------- hooks
def same_repo(row, roots):
    try:
        return bool(row.get("repo")) and Path(row["repo"]).resolve() in roots
    except OSError:
        return False


def summarize_hooks(rows, runs):
    """What the hook log says about one repository (or a set of rows): use, guard decisions, and the signs that the
    kit was not used or was switched off."""
    use, denies, wrong, errors, candidate, policies, sessions, hinted = {}, {}, {}, [], {}, [], set(), {}
    locked = {}
    for r in rows:
        if r.get("event") == "false_block":
            add(wrong, r.get("rule") or "?")
            continue
        add(use, f"{r.get('tool', '?')} · {r.get('hook', '?')} · {r.get('event', '?')} · {r.get('result', '?')}")
        if r.get("session"):
            sessions.add(r["session"])
        if r.get("hook") == "guard":
            if r.get("result") == "deny":
                add(denies, r.get("rule") or "(rule without an id)")
            if r.get("policy") and (not policies or policies[-1]["policy"] != r["policy"]):
                policies.append({"ts": r.get("ts", ""), "policy": r["policy"]})
        if r.get("hook") == "guard-locked" and r.get("result") == "deny":
            add(locked, r.get("rule") or "(rule without an id)")
        if r.get("hook") == "guard-candidate":
            add(candidate, r.get("result") or "?")
        if r.get("result") == "error":
            errors.append({"ts": r.get("ts", ""), "tool": r.get("tool", ""), "hook": r.get("hook", ""), "event": r.get("event", ""),
                           "error": r.get("error", "")})
        for skill in r.get("skills") or ():
            if skill in RUN_SKILLS and r.get("session"):
                hinted.setdefault((r["session"], skill), r.get("ts", ""))
    started = {(r.get("session"), r["kind"]) for r in runs if r.get("session")}
    not_started = [{"ts": ts, "session": s[:8], "skill": skill} for (s, skill), ts in sorted(hinted.items(), key=lambda x: x[1])
                   if (s, RUN_SKILLS[skill]) not in started]
    silent = sorted({(r["session"][:8], r["host"], r["run"]) for r in runs if r.get("session") and r["session"] not in sessions})
    return {"lines": len(rows), "use": dict(sorted(use.items())), "guard_denies": denies, "locked_denies": locked,
            "wrong_blocks": wrong,
            "candidate": candidate, "errors": errors[-20:], "policy_changes": policies[1:], "policy_now": policies[-1]["policy"] if policies else "",
            "sessions_with_hooks": len(sessions),
            "hooks_did_not_run": [{"session": s, "tool": h, "run": n} for s, h, n in silent],
            "suggested_not_started": not_started}


def log_line(r, with_repo):
    what = r.get("result", "")
    detail = " ".join(x for x in (
        f"[{r['rule']}]" if r.get("rule") else "", "→ " + ", ".join(r["skills"]) if r.get("skills") else "",
        f"{r['chars']} chars added" if r.get("chars") else "", f"current {r['current']}, candidate {r['candidate']}" if r.get("candidate") else "",
        r.get("error", ""), f"subagent {r['agent_type']}" if r.get("agent_type") else "", r.get("note", "")) if x)
    where = f"  {Path(r.get('repo') or '?').name}:{r.get('branch', '')}" if with_repo else f"  {r.get('branch', '')}"
    return (f"{r.get('ts', ''):19}  {r.get('tool', ''):6}  {(r.get('session') or '-')[:8]:8}  {r.get('hook', ''):15} "
            f"{r.get('event', ''):16} {what:9} {detail}{where}").rstrip()


# ---------------------------------------------------------------------------------------------------------- output
def of(k, n):
    return f"{k} of {n}"


def render(data):
    L = [f"kit scorecard · {data['repository']} · last {data['days']} day(s) · {data['runs']} run(s) under "
         f"{len(data['versions'])} kit version(s)", ""]
    if not data["runs"] and not data["hooks"]["lines"]:
        if not data.get("repositories"):
            return L[0] + "\nNothing is recorded here yet: no run in .agent-kit/ledger and no hook line for this repository."
    for v in data["versions"]:
        label = f"commit {v['commit']}{' + local changes' if v['dirty'] else ''}, " if v["commit"] else ""
        L.append(f"kit {v['content']} ({label}{v['first']} to {v['last']})")
        rv, bf, lt = v["reviews"], v["bug_fixes"], v["later"]
        if rv["runs"]:
            L.append(f"  reviews: {rv['runs']}  ·  ended: " + ", ".join(f"{n} {k}" for k, n in sorted(rv["ended"].items())))
            L.append(f"    findings: {rv['findings']} raised  ·  last round: " +
                     (", ".join(f"{n} {k}" for k, n in sorted(rv["last_round"].items())) or "no verification yet") +
                     f"  ·  {rv['added_by_verifier_round_1']} added by the verifier in round 1  ·  {rv['rounds']} round(s) in all")
        if bf["runs"]:
            L.append(f"  bug fixes: {bf['runs']}  ·  ended: " + ", ".join(f"{n} {k}" for k, n in sorted(bf["ended"].items())))
            L.append(f"    round 1: the test did not reproduce the bug in {of(bf['round_1_test_did_not_reproduce'], bf['round_1'])}"
                     f"  ·  {bf['rounds']} round(s) in all")
        if v["verifier_failures"]:
            L.append("  verifier failures (no report; no round used): " +
                     ", ".join(f"{n} {k}" for k, n in sorted(v["verifier_failures"].items())))
        L.append(f"  later, among {lt['finished_with_prints']} finished run(s) with line prints: {lt['escaped']} escaped, "
                 f"{lt['came_back']} came back, {lt['rework']} rework only")
        L.append("")
    if data.get("history_cut"):
        L.append(f"The history was cut at {MAX_COMMITS} commits: older rewrites are not counted.")
    if data["later"]:
        L.append("Rewritten later (signals, not verdicts):")
        many = len({o["checkout"] for o in data["later"]}) > 1
        for o in data["later"]:
            L.append(f"  {o['run']}{' (' + o['checkout'] + ')' if many else ''}: {o['label']}")
            for h in o["hits"]:
                who = f"run {h['id']}" if h["by"] == "run" else f"commit {h['id']} “{h['subject']}”"
                L.append(f"    {h['lines']} line(s) removed by {who}")
        L.append("")
    if "repositories" in data:
        L.append("Hook use per repository:")
        for name, h in data["repositories"].items():
            L.append(f"  {name}: {h['lines']} line(s), {h['sessions_with_hooks']} session(s), "
                     f"{sum(h['guard_denies'].values())} guard deny(ies), {len(h['errors'])} error(s)")
        return "\n".join(L).rstrip()
    h = data["hooks"]
    L.append(f"Hooks in this repository: {h['lines']} line(s) from {h['sessions_with_hooks']} session(s)")
    if not h["lines"]:
        L.append("  none recorded. Either no kit hook ran here in this period, or the hooks cannot write the log folder.")
    for k, n in h["use"].items():
        L.append(f"  {n:5d}  {k}")
    if h["guard_denies"] or h["locked_denies"] or h["wrong_blocks"]:
        L.append("  guard denies per rule (wrong blocks marked with `command_guard.py false-block`):")
        for rule in sorted(set(h["guard_denies"]) | set(h["locked_denies"]) | set(h["wrong_blocks"])):
            L.append(f"    {rule}: {h['guard_denies'].get(rule, 0)} deny(ies), {h['locked_denies'].get(rule, 0)} by the "
                     f"locked copy, {h['wrong_blocks'].get(rule, 0)} marked wrong")
    if h["candidate"]:
        L.append("  candidate guard on trial: " + ", ".join(f"{n} {k}" for k, n in sorted(h["candidate"].items())) +
                 "  (the commands they disagreed on are in guard-shadow.jsonl)")
    L.append("")
    L.append("Not used, or switched off:")
    quiet = True
    for s in h["hooks_did_not_run"]:
        quiet = False
        L.append(f"  hooks did not run in this session: {s['session']} ({s['tool']}), which started {s['run']}")
    for s in h["suggested_not_started"]:
        quiet = False
        L.append(f"  suggested, not started: {s['skill']} in session {s['session']} ({s['ts']})")
    for e in h["errors"]:
        quiet = False
        L.append(f"  hook error: {e['ts']} {e['tool']} {e['hook']} {e['event']} {e['error']}")
    for p in h["policy_changes"]:
        quiet = False
        L.append(f"  the guard policy changed: {p['ts']} (now {p['policy']})")
    if quiet:
        L.append("  nothing in the records.")
    L.append("")
    L.append("Limits: counts from few runs show a trend, not a verdict. A command run from inside a script, an alias or "
             "another language leaves no hook line.")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="kit scorecard", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=90, help="how far back to look (default 90)")
    ap.add_argument("--json", action="store_true", help="the same data as JSON")
    ap.add_argument("--log", action="store_true", help="print the hook log lines instead of the counts")
    ap.add_argument("--all", action="store_true", help="hooks of every repository in the log, not only this one")
    args = ap.parse_args(argv)
    if args.days < 1:
        ap.error("--days needs 1 or more")
    since = time.time() - args.days * 86400
    roots = checkouts(os.getcwd())
    lines = hooklog.read(since=since)
    here = [r for r in lines if same_repo(r, roots)]
    if args.log:
        rows = lines if args.all else here
        if args.json:
            print(json.dumps(rows, indent=1, ensure_ascii=False))
        elif not rows:
            print("no hook line" + ("" if args.all else " for this repository") + f" in the last {args.days} day(s)")
        else:
            print(f"{'when':19}  {'tool':6}  {'session':8}  {'hook':15} {'event':16} {'result':9} detail")
            for r in rows:
                print(log_line(r, args.all))
        return 0
    runs = load_runs(roots, since)
    hits, cut = later_outcomes(runs, roots)
    failures = load_failures(roots, since)
    data = {"repository": roots[0].name, "days": args.days, "runs": len(runs),
            "versions": summarize_runs(runs, hits, failures),
            "later": [{"run": r["run"], "checkout": r["_root"].name, "label": outcome_label(r, hits[r["_key"]]),
                       "hits": hits[r["_key"]]} for r in runs if r["_key"] in hits],
            "history_cut": cut,
            "hooks": summarize_hooks(here, runs)}
    if args.all:
        by_repo = {}
        for r in lines:
            by_repo.setdefault(r.get("repo") or "(no repository)", []).append(r)
        data["repositories"] = {name: summarize_hooks(rows, []) for name, rows in sorted(by_repo.items())}
    print(json.dumps(data, indent=1, ensure_ascii=False) if args.json else render(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
