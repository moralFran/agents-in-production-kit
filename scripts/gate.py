"""kit gate: the release gate for changes to how the kit runs and judges tests.

Runs the frozen battery (tests/battery) on a baseline snapshot of the kit and on the candidate, test by test, and
allows a release only when
- the battery files match tests/battery/SHA256SUMS and the expectations are frozen;
- the baseline gave a valid result for every id (no import failure, crash, timeout or missing id);
- every required id passes on the candidate (an open P0/P1 has a required id, so it blocks);
- no id that passed on the baseline fails on the candidate, unless the expectations list it as an approved change,
  and then every test that change requires passes;
- no id appears that the expectations do not list.
Missing, skipped, expected-failure, error and infrastructure results never count as passes.

  kit gate --baseline <folder of the previous version> --battery-sha <sha256 of tests/battery/SHA256SUMS>
           [--candidate <folder>] [--jobs N] [--json out.json]
  kit gate --results <baseline.json> <candidate.json> [--battery-sha ...]   (decide from saved results, no run)

--battery-sha is the hash the reviewer gave when freezing the battery, kept outside this checkout, so that changing
the tests and SHA256SUMS together cannot replace the approved expectations.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BATTERY = "tests/battery"
TIMEOUT = 1800
PASS = "pass"
VALID = {"pass", "fail"}        # the only comparable results: a test that ran to the end and passed or failed an assertion

# Runs one battery file in the snapshot's root (the battery finds the kit through the current folder) and writes
# {test id: outcome}, or {"__infra__": why} when the file could not be loaded.
RUNNER = r'''
import importlib.util, json, sys, unittest
path, out = sys.argv[1], sys.argv[2]
res = {}
def save(data):
    with open(out, "w") as f:
        json.dump(data, f)
spec = importlib.util.spec_from_file_location("battery_case", path)
mod = importlib.util.module_from_spec(spec)
sys.modules["battery_case"] = mod
try:
    spec.loader.exec_module(mod)
except BaseException as e:
    save({"__infra__": ("the file could not be loaded: %s: %s" % (type(e).__name__, e))[:300]})
    sys.exit(0)
def key(t):
    i = t.id()
    return i[len("battery_case."):] if i.startswith("battery_case.") else i
RANK = {"pass": 0, "skip": 1, "xfail": 1, "xpass": 1, "fail": 2, "error": 3, "duplicate": 4}
started = {}
class Result(unittest.TextTestResult):
    def startTest(self, t):
        super().startTest(t)
        k = key(t)
        started[k] = started.get(k, 0) + 1
        if started[k] > 1:
            res[k] = "duplicate"                    # one id run twice: neither run may stand for the other
    def note(self, t, outcome):
        k = key(t)
        if RANK[outcome] >= RANK.get(res.get(k), -1):
            res[k] = outcome                        # the worst outcome of the method stands (subtests included)
    def addSuccess(self, t):
        super().addSuccess(t); self.note(t, "pass")
    def addFailure(self, t, e):
        super().addFailure(t, e); self.note(t, "fail")
    def addError(self, t, e):
        super().addError(t, e); self.note(t, "error")
    def addSkip(self, t, r):
        super().addSkip(t, r); self.note(t, "skip")
    def addExpectedFailure(self, t, e):
        super().addExpectedFailure(t, e); self.note(t, "xfail")
    def addUnexpectedSuccess(self, t):
        super().addUnexpectedSuccess(t); self.note(t, "xpass")
    def addSubTest(self, t, sub, err):
        super().addSubTest(t, sub, err)
        if err is not None:
            self.note(t, "fail" if issubclass(err[0], t.failureException) else "error")
suite = unittest.defaultTestLoader.loadTestsFromModule(mod)
unittest.TextTestRunner(stream=sys.stderr, verbosity=2, resultclass=Result).run(suite)
save(res)
'''


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sums_problems(root):
    """Battery files that differ from SHA256SUMS, are missing, or are not listed."""
    base = Path(root) / BATTERY
    try:
        lines = (base / "SHA256SUMS").read_text().splitlines()
    except OSError:
        return ["tests/battery/SHA256SUMS is missing"]
    listed, out = {}, []
    for line in lines:
        h, _, rel = line.partition("  ")
        listed[rel] = h
    for rel, h in listed.items():
        p = base / rel
        if not p.is_file():
            out.append(f"{rel} is listed but missing")
        elif sha(p) != h:
            out.append(f"{rel} changed since it was frozen")
    for p in sorted(base.rglob("*")):
        rel = p.relative_to(base).as_posix()
        if p.is_file() and rel != "SHA256SUMS" and "__pycache__" not in rel and rel not in listed:
            out.append(f"{rel} is not listed in SHA256SUMS")
    return out


def load_expectations(root):
    return json.loads((Path(root) / BATTERY / "expectations.json").read_text())


def stem(rel):
    return Path(rel).stem


def run_file(snapshot, battery, rel, python, logs):
    """{id: outcome} of one battery file run in `snapshot`, with ids prefixed by the file's stem."""
    name = stem(rel)
    with tempfile.TemporaryDirectory(prefix="kit-gate-") as t:
        out = Path(t) / "result.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AGENT_KIT_"))}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            p = subprocess.run([python, "-B", "-c", RUNNER, str(Path(battery) / rel), str(out)], cwd=snapshot, env=env,
                               capture_output=True, text=True, errors="replace", timeout=TIMEOUT, stdin=subprocess.DEVNULL)
            log = p.stdout + p.stderr
            crashed = None if p.returncode == 0 else f"the run ended abnormally (exit {p.returncode})"
        except subprocess.TimeoutExpired as e:
            log, crashed = f"{e.stdout or ''}{e.stderr or ''}", f"timed out after {TIMEOUT} s"
        if logs:
            (Path(logs) / f"{name}.log").write_text(log if isinstance(log, str) else log.decode("utf-8", "replace"))
        try:
            data = json.loads(out.read_text()) if not crashed else {"__infra__": crashed}
        except (OSError, ValueError):
            data = {"__infra__": "the run ended without a result (crash or killed)"}
    if "__infra__" in data:
        return {f"{name}::*": "infra:" + data["__infra__"]}
    return {f"{name}::{k}": v for k, v in data.items()}


def run_battery(snapshot, battery, files, python, jobs, logs=None):
    results = {}
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        for part in ex.map(lambda rel: run_file(snapshot, battery, rel, python, logs), files):
            for k, v in part.items():
                results[k] = "duplicate" if k in results else v
    return results


def outcome(results, tid):
    """The outcome of one id; a file that could not run gives `infra` to all of its ids."""
    if tid in results:
        return results[tid]
    whole = results.get(tid.split("::")[0] + "::*")
    return whole if whole else "missing"


def decide(expect, base, cand):
    """(rows, summary, problems). A release needs `problems` empty."""
    problems = []
    if expect.get("frozen") is not True:
        problems.append("the expectations are not frozen (tests/battery/expectations.json: \"frozen\": true)")
    ids = expect.get("ids") or {}
    counted = {k: v for k, v in ids.items() if v.get("kind") != "demonstration"}
    rows, fixed, regressions, still_open, changes = [], [], [], [], []
    for tid, e in sorted(counted.items()):
        b, c = outcome(base, tid), outcome(cand, tid)
        kind = e.get("kind", "required")
        if b not in VALID:
            problems.append(f"{tid}: the baseline gave no valid result ({b})")
        if c not in VALID:
            problems.append(f"{tid}: the candidate gave no valid result ({c})")
        if kind == "change":
            needs = e.get("requires") or []
            missing = [r for r in needs if outcome(cand, r) != PASS]
            ok = bool(needs) and not missing
            if not needs:
                problems.append(f"{tid}: an approved change must name the tests it requires")
            elif missing:
                problems.append(f"{tid}: the approved change needs {', '.join(missing)} to pass")
            changes.append(tid)
            verdict = "change ok" if ok else "change incomplete"
        elif kind == "required":
            ok = c == PASS
            if b == PASS and not ok:
                regressions.append(tid)
                problems.append(f"{tid}: regression ({b} -> {c})")
            elif not ok:
                still_open.append(tid)
                label = " ".join(x for x in (e.get("finding"), e.get("priority")) if x)
                problems.append(f"{tid}: still {c}" + (f" ({label})" if label else ""))
            elif b != PASS:
                fixed.append(tid)
            verdict = "ok" if ok else ("regression" if b == PASS else "open")
        else:
            problems.append(f"{tid}: unknown kind `{kind}`")
            verdict = "bad expectation"
        rows.append({"id": tid, "baseline": b, "candidate": c, "kind": kind, "verdict": verdict,
                     "finding": e.get("finding", ""), "reason": e.get("reason", "")})
    for tid, c in sorted(cand.items()):
        if tid.endswith("::*"):
            continue
        if tid not in ids:
            problems.append(f"{tid}: not in the expectations (a test was added or renamed)")
        if c == "duplicate":
            problems.append(f"{tid}: reported twice")
    for tid in sorted(set(base) - set(ids)):
        if not tid.endswith("::*") and tid not in cand:
            problems.append(f"{tid}: in the baseline results but not in the expectations")
    summary = {"ids": len(rows), "fixed": len(fixed), "regressions": len(regressions), "still_open": len(still_open),
               "approved_changes": len(changes), "release": not problems}
    return rows, summary, problems


def pin_problems(root, pinned, required):
    try:
        actual = sha(Path(root) / BATTERY / "SHA256SUMS")
    except OSError:
        return []                                       # reported by sums_problems
    if not pinned:
        return ["give --battery-sha: the hash of tests/battery/SHA256SUMS that the reviewer froze"] if required else []
    return [] if pinned.strip().lower() == actual else [f"tests/battery/SHA256SUMS is {actual}, not the frozen {pinned}"]


def read_results(path):
    """Saved results; a repeated id is refused, since the last value would silently replace a failure."""
    def pairs(items):
        seen = {}
        for k, v in items:
            if k in seen:
                raise ValueError(f"{path}: `{k}` appears twice")
            seen[k] = v
        return seen
    return json.loads(Path(path).read_text(), object_pairs_hook=pairs)


def files_of(expect):
    return list(expect.get("files") or [])


def report(rows, summary, problems):
    width = max([len(r["id"]) for r in rows] + [10])
    print(f"{'id':{width}}  {'baseline':9} {'candidate':10} verdict")
    for r in rows:
        print(f"{r['id']:{width}}  {r['baseline'][:9]:9} {r['candidate'][:10]:10} {r['verdict']}"
              + (f"  [{r['finding']}]" if r["finding"] else ""))
    print(f"\nfixed {summary['fixed']} · regressions introduced {summary['regressions']} · still open "
          f"{summary['still_open']} · approved changes {summary['approved_changes']} · ids {summary['ids']}")
    if problems:
        print("\nrelease blocked:")
        for p in problems:
            print(f"- {p}")
    else:
        print("\nrelease allowed")


def main(argv):
    ap = argparse.ArgumentParser(prog="kit gate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--baseline", help="folder of the previous version of the kit")
    ap.add_argument("--candidate", default=str(ROOT), help="folder of the version to release (default: this checkout)")
    ap.add_argument("--results", nargs=2, metavar=("BASELINE_JSON", "CANDIDATE_JSON"), help="decide from saved results")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--json", help="write the results and the decision here")
    ap.add_argument("--logs", help="folder for each file's output")
    ap.add_argument("--battery-sha", help="sha256 of tests/battery/SHA256SUMS as the reviewer froze it")
    args = ap.parse_args(argv)
    problems = sums_problems(ROOT) + pin_problems(ROOT, args.battery_sha, required=not args.results)
    expect = load_expectations(ROOT)
    if args.results:
        try:
            base, cand = (read_results(p) for p in args.results)
        except ValueError as e:
            print(f"kit gate: {e}", file=sys.stderr)
            return 2
    elif args.baseline:
        battery = ROOT / BATTERY                            # the candidate's frozen battery judges both versions
        logs = Path(args.logs) if args.logs else None
        for label, snap in (("baseline", args.baseline), ("candidate", args.candidate)):
            if logs:
                (logs / label).mkdir(parents=True, exist_ok=True)
        base = run_battery(args.baseline, battery, files_of(expect), args.python, args.jobs,
                           logs / "baseline" if logs else None)
        cand = run_battery(args.candidate, battery, files_of(expect), args.python, args.jobs,
                           logs / "candidate" if logs else None)
    else:
        ap.error("give --baseline or --results")
    rows, summary, more = decide(expect, base, cand)
    problems += more
    summary["release"] = not problems
    report(rows, summary, problems)
    if args.json:
        Path(args.json).write_text(json.dumps({"baseline": base, "candidate": cand, "rows": rows, "summary": summary,
                                               "problems": problems}, indent=1) + "\n")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
