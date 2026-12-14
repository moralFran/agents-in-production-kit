#!/usr/bin/env python3
"""Change Explorer (agent-kit skill core:change-explorer): an interactive, self-contained HTML report of a pull
request, branch or commit: what changed, the flows it touches, who depends on it, risks and what to check.

    change_explorer.py facts [--base REF] [--head REF | --commit SHA] [--title T]   deterministic facts -> run folder
    change_explorer.py render [--run DIR]     validates analysis.json (written by the agent) and builds report.html

The script owns the facts: files, line counts, diff excerpts, the import graph around the change, related tests, and
which diagram nodes count as changed or impacted. The agent owns the interpretation (analysis.json): summary, flows,
risks and checks, each claim cited as file:line; citations that do not exist in the head commit are rejected.
Output under <repo>/.agent-kit/runs/explorer-<name>-<time>/ (kept out of git).
"""
import argparse
import html
import json
import re
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL.parent.parent / "lib"))
import xvendor as xv  # noqa: E402

xv.PROG = "change_explorer"
die, git = xv.die, xv.git
MAX_HUNK_LINES, MAX_FILE_LINES, MAX_FILES_WITH_DIFF, MAX_TOTAL_LINES = 60, 240, 150, 8000
KINDS = ["ui", "service", "module", "function", "store", "queue", "external", "job", "config", "doc", "test"]
CHECK_WHERE = ["local", "emulator", "ci", "staging", "production-read-only", "manual"]
LANG = {".py": "python", ".js": "js", ".jsx": "js", ".ts": "js", ".tsx": "js", ".mjs": "js", ".cjs": "js",
        ".dart": "dart", ".go": "go", ".kt": "kotlin", ".java": "java", ".rb": "ruby", ".rs": "rust",
        ".swift": "swift", ".tf": "terraform", ".rules": "rules", ".yaml": "yaml", ".yml": "yaml", ".json": "json",
        ".md": "docs", ".sql": "sql", ".css": "css", ".html": "html", ".sh": "shell"}
IMPORT_RE = {
    "python": re.compile(r"^\s*(?:from\s+([.\w]+)\s+import|import\s+([.\w]+))", re.M),
    "js": re.compile(r"""(?:import\s[^'"]*?from\s*|import\s*\(\s*|require\s*\(\s*|export\s[^'"]*?from\s*|import\s*)['"]([^'"]+)['"]"""),
    "dart": re.compile(r"""^\s*(?:import|export|part)\s+['"]([^'"]+)['"]""", re.M),
}


# ------------------------------------------------------------------------------------------------------------ facts
def range_of(root, args):
    if args.commit:
        head = git("rev-parse", args.commit, cwd=root)
        parents = git("rev-list", "--parents", "-n", "1", head, cwd=root).split()[1:]
        base = parents[0] if parents else git("hash-object", "-t", "tree", "/dev/null", cwd=root)
        kind = "commit"
        title = args.title or git("log", "-1", "--format=%s", head, cwd=root)
        return base, head, kind, title, args.commit
    head_ref = args.head or "HEAD"
    head = git("rev-parse", head_ref, cwd=root)
    base_ref = xv.trusted_base(root, args.base, head=head_ref)
    base = git("merge-base", base_ref, head, cwd=root)
    branch = git("rev-parse", "--abbrev-ref", head_ref, cwd=root)
    title = args.title or (git("log", "-1", "--format=%s", head, cwd=root) if branch == "HEAD" else branch)
    return base, head, "branch", title, f"{branch} vs {base_ref}"


def parse_diff(text):
    """The hunks of each file of a unified diff, in git's order. A hunk's lines are counted from its own header
    (`@@ -a,b +c,d @@`), so a line of the change that looks like patch syntax stays a line of the change: an added
    "++ Title" arrives as "+++ Title", a removed "-- x" as "--- x", and text can start with "@@" or "diff --git"
    after its sign. Taking those for headers dropped them, and a file showed a count of changed lines with an empty
    hunk. File headers are read only between hunks. A line ends where git ends it, at a newline: form feed, U+2028 and
    the other characters str.splitlines also breaks on are part of a line's text, and breaking there threw the count
    off and lost the lines after it."""
    files, cur, hunk, old_left, new_left = [], None, None, 0, 0
    for line in text.split("\n"):
        sign = line[:1] or " "                             # an empty context line that lost its trailing space
        if old_left > 0 or new_left > 0 or (hunk is not None and sign == "\\"):
            if sign == "+":
                new_left -= 1
            elif sign == "-":
                old_left -= 1
            elif sign == " ":
                old_left, new_left = old_left - 1, new_left - 1
            elif sign != "\\":                             # not a line of a hunk: the counts were wrong; resync below
                old_left = new_left = 0
            if sign in "+- \\":
                if len(hunk["lines"]) < MAX_HUNK_LINES and cur["kept"] < MAX_FILE_LINES:
                    hunk["lines"].append(line[:400])
                    cur["kept"] += 1
                else:
                    cur["truncated"] = True
                continue
        if line.startswith("diff --git "):
            cur = {"hunks": [], "kept": 0, "truncated": False}
            files.append(cur)
            hunk = None
        elif cur is not None and line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)", line)
            if not m:
                continue
            hunk = {"old": int(m.group(1)), "new": int(m.group(3)), "header": m.group(5).strip(), "lines": []}
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            cur["hunks"].append(hunk)
    return files


GITLINK = "160000"            # the mode of a submodule: a commit of another repository, not a file of this one


def changed_paths(root, base, head):
    """The files of the range in git's order, each a dict: path, old_path (None unless renamed or copied), status
    letter, additions, deletions, binary, and the modes and object ids of its two sides. Renames and copies are both
    detected (-M -C; a copy only from a file the same change also touches, which is what git finds without reading
    every file). Read from git's NUL-separated output, where a name is the bytes between two NULs and a rename is two
    names. The text form writes a rename as "old => new" or "dir/{old => new}/file", and " => " and braces are legal
    in a file name: a new file called "before => after.md" was reported as "after.md", modified."""
    def tokens(*flags):
        return git(*xv.DIFF_CONF, "diff", *xv.DIFF_FLAGS, *flags, "-z", "-M", "-C", base, head, cwd=root,
                   strip=False).split("\0")
    sides, tok, i = {}, tokens("--raw", "--no-abbrev"), 0
    while i < len(tok) and tok[i]:                          # ":oldmode newmode oldid newid status", then the name(s)
        old_mode, new_mode, old_id, new_id, status = tok[i].lstrip(":").split(" ")
        two = status[0] in "RC"                             # renamed or copied: the old name, then the new one
        sides[tok[i + 2 if two else i + 1]] = {"status": status[0], "old_mode": old_mode, "new_mode": new_mode,
                                               "old_id": old_id, "new_id": new_id}
        i += 3 if two else 2
    out, tok, i = [], tokens("--numstat"), 0
    while i < len(tok) and tok[i]:
        add, dele, path = tok[i].split("\t", 2)
        old = None
        if path == "":                                      # a rename or a copy: the two names follow
            old, path = tok[i + 1], tok[i + 2]
            i += 2
        i += 1
        out.append({"path": path, "old_path": old, "additions": int(add) if add != "-" else 0,
                    "deletions": int(dele) if dele != "-" else 0, "binary": add == "-",
                    **sides.get(path, {"status": "M", "old_mode": "", "new_mode": "", "old_id": "", "new_id": ""})})
    return out


def patch_of(root, base, head, f):
    """(hunks, truncated) of one file of changed_paths, asked from git for that file alone. The whole range's patch
    cannot be split by position: git writes a file turned into a link (or back) as two patches for one changed file,
    and every file after it got the diff of the one before.
      - a renamed or copied file: the diff of its two contents, named by commit and path;
      - a renamed submodule: its two commits, written as git writes them (they are not objects of this repository, so
        there is nothing to diff);
      - any other file: the diff of its own path and of nothing below it. The path is taken literally, and when it is
        also a folder on the other side (a file or a submodule replaced by a folder, or back), the folder's files are
        left out: each of them is a file of the change with a diff of its own. Two patches (a type change) are
        joined."""
    path, old_path = f["path"], f["old_path"]
    gitlink = GITLINK in (f["old_mode"], f["new_mode"])
    if old_path and gitlink:
        lines = [] if f["old_id"] == f["new_id"] else [f"-Subproject commit {f['old_id']}",
                                                        f"+Subproject commit {f['new_id']}"]
        return ([{"old": 1, "new": 1, "header": "", "lines": lines}] if lines else []), False
    if old_path:
        text = git(*xv.DIFF_CONF, "diff", *xv.DIFF_FLAGS, "--unified=3", f"{base}:{old_path}", f"{head}:{path}",
                   cwd=root, strip=False)
    else:
        # A submodule matches "path/" like a folder does, so that exclusion would drop the submodule itself. A
        # submodule that takes the place of a folder (or gives it up) is told from the folder's files by what happened
        # to it: it was added and they were removed, or the other way round.
        only = [f":(top,literal){path}"] + ([] if gitlink else [f":(top,exclude,literal){path}/"])
        same_fate = [f"--diff-filter={f['status']}"] if gitlink and f["status"] in "AD" else []
        text = git(*xv.DIFF_CONF, "diff", *xv.DIFF_FLAGS, "--no-renames", *same_fate, "--unified=3", base, head,
                   "--", *only, cwd=root, strip=False)
    parts = parse_diff(text)
    return [h for part in parts for h in part["hunks"]], any(part["truncated"] for part in parts)


def import_graph(root, head, files_at_head):
    """Static import scan (best effort) over the head commit: edges importer -> imported, repository files only."""
    existing = set(files_at_head)
    dart_pkg = None
    if "pubspec.yaml" in existing:
        m = re.search(r"^name:\s*(\S+)", git("show", f"{head}:pubspec.yaml", cwd=root), re.M)
        dart_pkg = m.group(1) if m else None
    py_modules = {}
    for f in existing:
        if f.endswith(".py"):
            mod = f[:-3].replace("/", ".")
            py_modules[mod.removesuffix(".__init__")] = f
            if f.startswith("src/"):
                py_modules[mod[4:].removesuffix(".__init__")] = f

    def resolve(src, target, lang):
        base_dir = PurePosixPath(src).parent
        if lang == "python":
            if target.startswith("."):
                dots = len(target) - len(target.lstrip("."))
                pkg = base_dir
                for _ in range(dots - 1):
                    pkg = pkg.parent
                rest = target.lstrip(".")
                cand = (str(pkg / rest.replace(".", "/")) if rest else str(pkg)).replace("/", ".")
                cand = cand.lstrip(".")
            else:
                cand = target
            parts = cand.split(".")
            for i in range(len(parts), 0, -1):
                hit = py_modules.get(".".join(parts[:i]))
                if hit:
                    return hit
            return None
        if lang == "dart":
            if target.startswith("package:"):
                pkg, _, rest = target[len("package:"):].partition("/")
                return f"lib/{rest}" if pkg == dart_pkg and f"lib/{rest}" in existing else None
            if target.startswith("dart:"):
                return None
            cand = str(PurePosixPath(base_dir / target))
            return normalize(cand) if normalize(cand) in existing else None
        if lang == "js" and target.startswith("."):
            cand = normalize(str(base_dir / target))
            for suffix in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js"):
                if cand + suffix in existing:
                    return cand + suffix
        return None

    edges = set()
    patterns = {"python": ["*.py"], "js": ["*.js", "*.jsx", "*.ts", "*.tsx", "*.mjs", "*.cjs"], "dart": ["*.dart"]}
    for lang, globs in patterns.items():
        r = subprocess.run(["git", "-c", "core.quotePath=false", "grep", "-I", "-n", "-F", "-e", "import", "-e", "require", "-e", "from",
                            "-e", "export", "-e", "part ", head, "--", *globs], cwd=root, capture_output=True)
        for line in r.stdout.decode("utf-8", "replace").split("\n"):      # a line ends at a newline, nowhere else
            parts = line.split(":", 3)                  # <sha>:<path>:<line>:<text>
            if len(parts) < 4:
                continue
            src, text = parts[1], parts[3]
            for m in IMPORT_RE[lang].finditer(text):
                target = next((g for g in m.groups() if g), None)
                hit = resolve(src, target, lang) if target else None
                if hit and hit != src:
                    edges.add((src, hit))
    return edges


def normalize(path):
    out = []
    for part in PurePosixPath(path).parts:
        if part == "..":
            if out:
                out.pop()
        elif part != ".":
            out.append(part)
    return "/".join(out)


def facts(args):
    root = xv.repo_root()
    xv.runs_dir(root)                                    # the runs folder ignores itself; .git is never written
    base, head, kind, title, label = range_of(root, args)
    files, budget = [], MAX_TOTAL_LINES
    for i, f in enumerate(changed_paths(root, base, head)):
        path = f["path"]
        entry = {"path": path, "status": f["status"], "additions": f["additions"], "deletions": f["deletions"],
                 "binary": f["binary"], "language": LANG.get(PurePosixPath(path).suffix, "other"),
                 "area": path.split("/")[0] if "/" in path else "(root)"}
        if f["old_path"]:
            entry["old_path"] = f["old_path"]               # renamed or copied from
        if i < MAX_FILES_WITH_DIFF and budget > 0:
            entry["hunks"], entry["truncated"] = patch_of(root, base, head, f)
            budget -= sum(len(h["lines"]) for h in entry["hunks"])
        files.append(entry)
    if not files:
        die("no changes in this range: nothing to explore")
    changed = {f["path"] for f in files if f["status"] != "D"}
    at_head = [f for f in git("ls-tree", "-r", "-z", "--name-only", head, cwd=root, strip=False).split("\0") if f]
    edges = import_graph(root, head, at_head)
    importers = defaultdict(set)
    imports = defaultdict(set)
    for a, b in edges:
        importers[b].add(a)
        imports[a].add(b)
    near = set(changed)
    for f in changed:
        near |= importers.get(f, set()) | imports.get(f, set())
    dep_edges = sorted([a, b] for a, b in edges if a in near and b in near and (a in changed or b in changed))
    tests = sorted({f for f in near | changed
                    if re.search(r"(^|/)(tests?|__tests__|spec)/|_test\.|\.test\.|\.spec\.|(^|/)test_", f)})
    commits = [dict(zip(("sha", "author", "date", "subject"), c.split("\x1f")))
               for c in git("log", "-z", "--format=%h\x1f%an\x1f%ad\x1f%s", "--date=short", f"{base}..{head}",
                            cwd=root, strip=False).split("\0") if c]
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "change"
    d = xv.new_run_dir(root, f"explorer-{slug}")
    data = {"repo": root.name, "title": title, "label": label, "kind": kind, "base": base, "head": head,
            "generated": time.strftime("%Y-%m-%d %H:%M %z"), "commits": commits, "files": files,
            "deps": {"nodes": [{"path": p, "changed": p in changed,
                                "importers": len(importers.get(p, ())), "imports": len(imports.get(p, ()))}
                               for p in sorted(near)],
                     "edges": dep_edges, "method": "static import scan of Python, JavaScript/TypeScript and Dart "
                                                   "files at the head commit (best effort)"},
            "tests": tests}
    (d / "facts.json").write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    adds = sum(f["additions"] for f in files)
    dels = sum(f["deletions"] for f in files)
    print(f"run: {d}")
    print(f"{label}: {len(files)} file(s), +{adds} -{dels}, {len(commits)} commit(s); "
          f"{len(near) - len(changed)} file(s) import or are imported by the change; {len(tests)} related test(s)")
    print(f"next: read facts.json and the code, write {d / 'analysis.json'} (format in SKILL.md), "
          f"then run: change_explorer.py render")


# ----------------------------------------------------------------------------------------------------------- render
def run_dir(root, given):
    if given:
        d = Path(given)
        return d if d.is_absolute() else root / d
    runs = sorted((root / ".agent-kit" / "runs").glob("explorer-*/facts.json"), key=lambda p: p.stat().st_mtime)
    if not runs:
        die("no run yet; start with: change_explorer.py facts")
    return runs[-1].parent


def validate(root, data, a):
    errs = []
    head = data["head"]
    lengths = {}

    def file_lines(path):
        if path not in lengths:
            r = subprocess.run(["git", "show", f"{head}:{path}"], cwd=root, capture_output=True)
            body = r.stdout                                 # lines as git and editors count them: ended by a newline
            lengths[path] = (body.count(b"\n") + (1 if body and not body.endswith(b"\n") else 0)
                             if r.returncode == 0 else None)
        return lengths[path]

    def check_cite(c, where):
        if not isinstance(c, dict) or not isinstance(c.get("file"), str):
            errs.append(f"{where}: citation needs `file`")
            return
        n = file_lines(c["file"])
        if n is None:
            errs.append(f"{where}: {c['file']} does not exist at {head[:10]}")
        elif not isinstance(c.get("line"), int) or not 1 <= c["line"] <= max(n, 1):
            errs.append(f"{where}: line {c.get('line')} is outside {c['file']} (1..{n})")

    if not isinstance(a, dict):
        die("analysis.json must be a JSON object")
    for k in ("summary", "model", "tool"):
        if not isinstance(a.get(k), str) or not a.get(k).strip():
            errs.append(f"`{k}`: required text")
    if isinstance(a.get("summary"), str) and len(a["summary"]) > 900:
        errs.append("`summary`: over 900 characters; move detail into `interpretation`")
    flows = a.get("flows")
    if not isinstance(flows, list) or not flows:
        errs.append("`flows`: at least one flow")
        flows = []
    for key in ("risks", "checks"):
        if not isinstance(a.get(key, []), list) or not all(isinstance(x, dict) for x in a.get(key, [])):
            errs.append(f"`{key}`: a list of objects")
            a[key] = []
    for fi, fl in enumerate(flows):
        if not isinstance(fl, dict):
            errs.append(f"flows[{fi}]: must be an object")
            continue
        if not isinstance(fl.get("nodes"), list) or not fl["nodes"]:
            errs.append(f"flows[{fi}].nodes: at least one node")      # render reads fl['nodes']
            continue
        if not isinstance(fl.get("edges", []), list):
            errs.append(f"flows[{fi}].edges: must be a list")
            fl["edges"] = []
        ids = set()
        for ni, n in enumerate(fl["nodes"]):
            w = f"flows[{fi}].nodes[{ni}]"
            if not isinstance(n, dict):
                errs.append(f"{w}: must be an object")
                continue
            if not isinstance(n.get("id"), str):
                errs.append(f"{w}.id: must be text")                   # ids are compared and hashed below
                continue
            for lk in ("files", "evidence"):
                items = n.get(lk, [])
                want = str if lk == "files" else dict
                if isinstance(items, list) and not all(isinstance(x, want) for x in items):
                    errs.append(f"{w}.{lk}: every entry must be {'text' if want is str else 'an object'}")
                    n[lk] = [x for x in items if isinstance(x, want)]
            for lk in ("files", "evidence"):
                if not isinstance(n.get(lk, []), list):
                    errs.append(f"{w}.{lk}: must be a list")
                    n[lk] = []
            for k in ("id", "label", "role"):
                if not isinstance(n.get(k), str) or not n[k].strip():
                    errs.append(f"{w}.{k}: required")
            if n.get("kind") not in KINDS:
                errs.append(f"{w}.kind: {n.get('kind')!r} is not one of {KINDS}")
            if n.get("id") in ids:
                errs.append(f"{w}.id: duplicate {n.get('id')}")
            ids.add(n.get("id"))
            for p in n.get("files", []):
                if file_lines(p) is None and p not in {f["path"] for f in data["files"]}:
                    errs.append(f"{w}.files: {p} does not exist at the head commit")
            for ci, c in enumerate(n.get("evidence", [])):
                check_cite(c, f"{w}.evidence[{ci}]")
        for ei, e in enumerate(fl.get("edges", [])):
            if not isinstance(e, dict):
                errs.append(f"flows[{fi}].edges[{ei}]: must be an object")
                continue
            if not isinstance(e.get("from"), str) or not isinstance(e.get("to"), str) or \
                    e["from"] not in ids or e["to"] not in ids:
                errs.append(f"flows[{fi}].edges[{ei}]: from/to must be node ids of this flow")
        if not isinstance(fl.get("title"), str) or not fl.get("title"):
            errs.append(f"flows[{fi}].title: required")
    for ri, r in enumerate(a.get("risks", [])):
        if r.get("priority") not in xv.PRIOS:
            errs.append(f"risks[{ri}].priority: {r.get('priority')!r} is not one of {xv.PRIOS}")
        evidence = r.get("evidence", [])
        if not isinstance(evidence, list):
            errs.append(f"risks[{ri}].evidence: must be a list")
            continue
        for ci, c in enumerate(evidence):
            check_cite(c, f"risks[{ri}].evidence[{ci}]")
    for ci, c in enumerate(a.get("checks", [])):
        if c.get("where") not in CHECK_WHERE:
            errs.append(f"checks[{ci}].where: {c.get('where')!r} is not one of {CHECK_WHERE}")
    if errs:
        die("analysis.json has problems:\n- " + "\n- ".join(errs))


def mark_nodes(data, a):
    """Node status comes from the facts, never from the analysis: changed if one of its files is in the diff,
    impacted if one of its files imports or is imported by a changed file, context otherwise."""
    changed = {f["path"] for f in data["files"]}
    near = {n["path"] for n in data["deps"]["nodes"]}
    for fl in a["flows"]:
        for n in fl["nodes"]:
            files = set(n.get("files", []))
            n["status"] = ("changed" if files & changed else "impacted" if files & near
                           else "review" if n.get("review") else "context")
            n["changed_files"] = sorted(files & changed)


def render(args):
    root = xv.repo_root()
    d = run_dir(root, args.run)
    data = json.loads((d / "facts.json").read_text())
    ap = d / "analysis.json"
    if not ap.exists():
        die(f"missing {ap}: write the analysis first")
    try:
        a = json.loads(ap.read_text())
    except ValueError as e:
        die(f"analysis.json is not valid JSON: {e}")
    validate(root, data, a)
    mark_nodes(data, a)
    payload = json.dumps({"facts": data, "analysis": a}, ensure_ascii=False).replace("<", "\\u003c")
    page = (SKILL / "template.html").read_text()
    page = page.replace("__TITLE__", html.escape(f"{data['title']} · Change Explorer")).replace("__DATA__", payload)
    out = d / "report.html"
    out.write_text(page)
    print(f"report: {out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("facts")
    f.add_argument("--base")
    f.add_argument("--head")
    f.add_argument("--commit")
    f.add_argument("--title")
    r = sub.add_parser("render")
    r.add_argument("--run")
    args = ap.parse_args()
    {"facts": facts, "render": render}[args.cmd](args)


if __name__ == "__main__":
    main()
