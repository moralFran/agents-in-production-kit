"""Shared helpers for agent-kit flows that hand work to the other vendor's model (Claude <-> Codex).

Used by the pr-review, bug-fix and change-explorer scripts. Import with:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "lib")); import xvendor as xv

The user's repository is only read: every git command run on it is a read (ls-files, archive, merge-base, rev-parse,
diff of commits), with GIT_OPTIONAL_LOCKS=0 so not even the index stat cache is refreshed. Snapshots of the working
tree live in a private "shadow" git repository inside the run folder, and run folders are kept out of git by their
own .gitignore, never by writing to .git/.
"""
import contextlib
import errno
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import testrun

PROG = "agent-kit"            # set by the caller; prefixes error messages
PRIOS = ["P0", "P1", "P2", "P3"]
EXIT_BAD, EXIT_SETUP = 2, 3
CODEX_DISABLE = ["apps", "browser_use", "browser_use_external", "computer_use", "image_generation", "in_app_browser",
                 "hooks"]
KNOWN_KEYS = {"base_branch", "test_command", "test_steps", "lint_command", "allow_commit", "allow_push", "fix_priorities",
              "verifier_network", "verifier_domains", "timeout_minutes", "language", "worktree_links",
              "setup_command", "memory_stop_check", "specs_dir", "isolate_commands", "sandbox_write_paths",
              "skill_routing", "sandbox_user_dirs"}
BOOL_KEYS = ("allow_commit", "allow_push", "verifier_network", "memory_stop_check", "isolate_commands",
             "skill_routing", "sandbox_user_dirs")
PROFILE = ".agent-kit/project.md"
READ_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}   # never fetch in a partial clone


def die(msg, code=EXIT_BAD):
    print(f"{PROG}: {msg}", file=sys.stderr)
    sys.exit(code)


def warn(msg):
    print(f"{PROG}: warning: {msg}", file=sys.stderr)


def other(host):
    return {"claude": "codex", "codex": "claude"}[host]


KIT_DIR = ".agent-kit"
# Diffs the kit reads must not depend on the user's git config (external diff, colour, no prefix, relative paths).
DIFF_CONF = ["-c", "color.ui=false", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
             "-c", "diff.relative=false", "-c", "diff.submodule=short", "-c", "core.quotePath=false"]
DIFF_FLAGS = ["--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"]


def git(*args, cwd=None, env=None, check=True, strip=True, input=None, raw=False):
    """git's output as text; a Latin-1 file in a diff must not stop the run, so bytes that are not UTF-8 read as �.
    raw=True returns the exact bytes instead: use it for anything written as a patch someone may apply."""
    r = subprocess.run(["git", *args], cwd=cwd, env=env or READ_ENV, capture_output=True,
                       input=input.encode() if isinstance(input, str) else input)
    if check and r.returncode != 0:
        die(f"git {' '.join(args)} failed: {r.stderr.decode('utf-8', 'replace').strip()[-400:]}")
    if raw:
        return r.stdout
    out = r.stdout.decode("utf-8", "replace")
    return out.strip() if strip else out


def repo_root():
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace", env=READ_ENV)
    if r.returncode != 0:
        die("not inside a git repository")
    return Path(r.stdout.strip())


def ref_exists(root, ref):
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=root, capture_output=True,
                          env=READ_ENV).returncode == 0


def ignored_dir(path):
    """A folder git ignores through its own .gitignore (`*`), so nothing is ever written to .git/."""
    path.mkdir(parents=True, exist_ok=True)
    ign = path / ".gitignore"
    if not ign.exists():
        ign.write_text("*\n")
    return path


def runs_dir(root):
    return ignored_dir(root / ".agent-kit" / "runs")


def new_run_dir(root, name):
    """A fresh run folder `<name>-<time>`, with a -2, -3... suffix when two runs start in the same second."""
    base = runs_dir(root) / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"
    for k in range(1, 1000):
        d = base if k == 1 else base.with_name(f"{base.name}-{k}")
        try:
            d.mkdir()
            return d
        except FileExistsError:
            continue
    die(f"cannot create a run folder next to {base}")


FINISHED = ("agreed", "accepted")       # a review or a bug fix that ended in agreement: nothing in it waits for anyone
RUN_MARKERS = ("state.json", "facts.json", "analysis.json", "report.html", "shadow.git")   # what says what a run is
# What the kit itself writes in a run of each kind. A folder is a run only with its kind's name and these pieces: a
# status word in some state.json, or the explorer's file names, can be anybody's notes.
RUN_STATE_KEYS = {"pr-review-": {"host", "verifier", "base", "snapshots", "round", "status"},
                  "bugfix-": {"host", "verifier", "test_cmd", "s_red", "round", "status"}}
FACTS_KEYS = {"repo", "base", "head", "generated", "files", "deps"}
NOFOLLOW_DIR = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | os.O_RDONLY
FD_SAFE = (hasattr(os, "fwalk") and hasattr(os, "O_NOFOLLOW") and os.scandir in os.supports_fd
           and {os.open, os.stat, os.rename, os.unlink, os.rmdir} <= os.supports_dir_fd)


def open_runs(root):
    """A descriptor of this checkout's own runs folder, or None. Each step from the repository root is opened without
    following links, so when `.agent-kit` or `runs` is a link (to another clone, a shared disk) there is no
    descriptor: the runs behind it belong to whoever owns that place. None too when there is no runs folder. What is
    done through the descriptor stays in the folder it was opened on, even if the path is later swapped for a link.
    A folder that is there and cannot be opened (no permission) raises OSError: that is neither "a link" nor "empty"."""
    if not FD_SAFE:
        return None
    fds = []
    try:
        fds.append(os.open(root.resolve(), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)))
        fds.append(os.open(KIT_DIR, NOFOLLOW_DIR, dir_fd=fds[-1]))
        return os.open("runs", NOFOLLOW_DIR, dir_fd=fds[-1])
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT, errno.EMLINK):       # a link in the way, or nothing there
            return None
        raise
    finally:
        for fd in fds:
            os.close(fd)


def runs_owned(root):
    """(the runs folder's path, whether it really is this checkout's own folder: see open_runs)."""
    fd = open_runs(root)
    if fd is not None:
        os.close(fd)
    return root / KIT_DIR / "runs", fd is not None


def _stop(error):
    """onerror for os.fwalk, which otherwise skips in silence every folder it cannot enter."""
    raise error


LINK_IN_THE_WAY = (errno.ELOOP, errno.ENOTDIR, errno.EMLINK)       # what opening a link without following it gives


def _json_at(fd, name):
    """The JSON object in the regular file `name` of the folder open as `fd`; None when it is a link (never opened) or
    does not hold a JSON object. A file that is there and cannot be read raises OSError."""
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)) as f:
            data = json.load(f)
    except OSError as e:
        if e.errno in LINK_IN_THE_WAY:
            return None
        raise
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def run_entry(runs_fd, name, now=None, known_as=None):
    """What one folder of the runs folder is: name, kind (`finished`, `open`, `human gate`, `report`, `unknown`),
    state, bytes, days since anything in it last changed (files and folders: removing a file only changes its
    folder's time), id (device and inode: which folder this is, whatever its name) and unreadable. Read through
    descriptors and never through a link. Only a folder the kit wrote has a kind: its name starts with pr-review-,
    bugfix- or explorer-, and it holds that kind's own pieces (the state with the kind's keys next to the private
    repository; the explorer's facts). Anything else is unknown, and so is a run with a linked piece, since a linked
    file says what another run is. A Change Explorer run is a finished report only while report.html is its newest
    step: an analysis.json changed after it is work that was never rendered.

    Any piece that is there and cannot be read (the folder, a folder inside it, its state or facts) makes the whole
    entry `unreadable`: unknown, with the reason in `state`. That is an error for the caller to report, never the same
    as "not a run": what could not be read was not judged. `known_as` is the run's own name when the folder is read
    under another one (moved aside by the cleanup)."""
    now = now or time.time()
    on_disk, name = name, known_as or name
    entry = {"name": name, "kind": "unknown", "state": "", "bytes": 0, "days": 0.0, "id": None, "unreadable": False}
    try:
        fd = os.open(on_disk, NOFOLLOW_DIR, dir_fd=runs_fd)
    except OSError as e:
        if e.errno in LINK_IN_THE_WAY:
            return {**entry, "state": "link or not a folder"}
        if e.errno == errno.ENOENT:
            return {**entry, "state": "gone"}
        return {**entry, "unreadable": True, "state": f"it cannot be read ({e.strerror or e})"}
    try:
        top = os.fstat(fd)
        entry["id"] = (top.st_dev, top.st_ino)
        return _read_run(fd, name, entry, top, now)
    except OSError as e:                          # all of it or nothing: a judgement from the readable part is a guess
        where = f": {e.filename}" if isinstance(getattr(e, "filename", None), str) else ""
        return {**entry, "unreadable": True, "state": f"a part of it cannot be read ({e.strerror or e}{where})"}
    finally:
        os.close(fd)


def _read_run(fd, name, entry, top, now):
    """run_entry once the folder is open. Raises OSError for anything in it that is there and cannot be read."""
    size, newest = 0, top.st_mtime
    for _, dirs, files, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=_stop):
        for n in (*dirs, *files):
            st = os.stat(n, dir_fd=dfd, follow_symlinks=False)
            newest = max(newest, st.st_mtime)
            if n in files:
                size += st.st_size
    entry = {**entry, "bytes": size, "days": max(0.0, (now - newest) / 86400)}
    marks = {}
    for n in RUN_MARKERS:
        try:
            marks[n] = os.stat(n, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
    is_file = lambda n: n in marks and stat.S_ISREG(marks[n].st_mode)
    if any(not (stat.S_ISDIR(st.st_mode) if n == "shadow.git" else stat.S_ISREG(st.st_mode))
           for n, st in marks.items()):
        return {**entry, "state": "a linked or misplaced piece"}
    prefix = next((p for p in RUN_STATE_KEYS if name.startswith(p)), None)
    if prefix:
        data = _json_at(fd, "state.json") if is_file("state.json") else None
        if not data or not RUN_STATE_KEYS[prefix] <= set(data) or "shadow.git" not in marks:
            return {**entry, "state": "not a run of the kit"}
        state = str(data.get("status") or "")
        kind = "finished" if state in FINISHED else "human gate" if state == "human_gate" else "open"
        return {**entry, "kind": kind, "state": state}
    if name.startswith("explorer-"):
        facts = _json_at(fd, "facts.json") if is_file("facts.json") else None
        if not facts or not FACTS_KEYS <= set(facts):
            return {**entry, "state": "not a run of the kit"}
        rendered = is_file("report.html") and all(
            marks["report.html"].st_mtime >= marks[n].st_mtime for n in ("facts.json", "analysis.json") if n in marks)
        return {**entry, "kind": "report" if rendered else "open", "state": "rendered" if rendered else "analysis"}
    return {**entry, "state": "not a run of the kit"}


def runs_overview(root, now=None):
    """One entry per folder in .agent-kit/runs (see run_entry), oldest first. Read-only; a missing folder gives [].
    Behind a link nothing is read: every folder there is listed as unknown. Raises OSError when the runs folder is
    there and cannot be read."""
    base = root / KIT_DIR / "runs"
    fd = open_runs(root)
    try:
        if fd is None:
            names = sorted(p.name for p in base.iterdir() if p.is_dir() or p.is_symlink()) if base.is_dir() else []
            return [{"name": n, "path": base / n, "kind": "unknown", "state": "behind a link", "bytes": 0, "days": 0.0,
                     "id": None, "unreadable": False} for n in names]
        rows = []
        for n in sorted(os.listdir(fd)):                      # an entry that cannot be looked at raises: a folder
            if stat.S_ISREG(os.stat(n, dir_fd=fd, follow_symlinks=False).st_mode):       # read in part is not empty
                continue                                      # the folder's own .gitignore
            rows.append({**run_entry(fd, n, now), "path": base / n})
        return sorted(rows, key=lambda r: -r["days"])
    finally:
        if fd is not None:
            os.close(fd)


def remove_tree_at(parent_fd, name):
    """Deletes the folder `name` inside the folder open as `parent_fd`, without ever following a link: a link found
    inside is removed as a link, and a folder swapped for a link meanwhile stops the deletion with OSError. (The
    descriptor form of shutil.rmtree, which takes dir_fd only from Python 3.11.)"""
    fd = os.open(name, NOFOLLOW_DIR, dir_fd=parent_fd)
    try:
        with os.scandir(fd) as it:
            entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in it]
        for child, is_dir in entries:
            if is_dir:
                remove_tree_at(fd, child)
            else:
                os.unlink(child, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def runs_to_remove(runs, older_than_days, reports=False):
    """The runs a cleanup may delete: finished ones (and, when asked, rendered Change Explorer reports) with no change
    for `older_than_days`. Open runs, an analysis not rendered yet, runs waiting for or holding a human decision, and
    folders the kit cannot read as a run of this checkout are never candidates."""
    kinds = ("finished", "report") if reports else ("finished",)
    return [r for r in runs if r["kind"] in kinds and r["days"] >= older_than_days]


# File flags that make the system refuse an unlink whatever the permission bits say (macOS and the BSDs: `chflags
# uchg`, `schg`, append-only, no-unlink). Linux keeps its `chattr +i` where stat does not show it: there a removal can
# still stop halfway, and runs_delete reports it as failed.
NO_UNLINK_FLAGS = 0
for _flag in ("UF_IMMUTABLE", "SF_IMMUTABLE", "UF_APPEND", "SF_APPEND", "UF_NOUNLINK", "SF_NOUNLINK"):
    NO_UNLINK_FLAGS |= getattr(stat, _flag, 0)


def removable_at(parent_fd, name):
    """Whether every folder of the tree `name` lets this process list and remove what it holds, and no file or folder
    in it carries a flag that forbids removing it. Asked before anything is deleted: a tree with one locked,
    unreadable or immutable piece would otherwise be deleted around it. A folder the walk cannot enter is an answer
    too: no."""
    try:
        fd = os.open(name, NOFOLLOW_DIR, dir_fd=parent_fd)
    except OSError:
        return False
    try:
        if getattr(os.fstat(fd), "st_flags", 0) & NO_UNLINK_FLAGS:
            return False
        for _, dirs, files, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=_stop):
            if not os.access(".", os.R_OK | os.W_OK | os.X_OK, dir_fd=dfd):
                return False
            for n in (*dirs, *files):
                if getattr(os.stat(n, dir_fd=dfd, follow_symlinks=False), "st_flags", 0) & NO_UNLINK_FLAGS:
                    return False
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def runs_delete(root, chosen, older_than_days, reports=False):
    """Deletes the chosen runs; returns (removed, kept, failed), the last two with the reason in `why`. A kept run
    with `error` true is one the cleanup should have removed and could not (no permission): the caller must not
    report success. Everything
    goes through one descriptor of the checkout's own runs folder, so a path swapped for a link meanwhile cannot send
    a deletion anywhere else. Each run is first moved aside under a name of this process, which takes it out of reach
    of anything that writes to it by path; then it is read again. It is deleted only if it is the very folder that
    was listed (same device and inode: another folder put under its name is not), still finished, still old, and
    removable as a whole. Otherwise it is moved back and kept. `failed` is for a removal that started and could not
    end: that run is left under its name with what remains, and is not reported as kept."""
    fd = open_runs(root)
    if fd is None:
        return [], [{**r, "why": "the runs folder is not this checkout's own", "error": True} for r in chosen], []
    removed, kept, failed = [], [], []
    try:
        for r in chosen:
            name, parked = r["name"], f".removing-{os.getpid()}-{r['name']}"
            try:
                os.rename(name, parked, src_dir_fd=fd, dst_dir_fd=fd)
            except FileNotFoundError:
                kept.append({**r, "why": "it is gone"})
                continue
            except OSError as e:
                kept.append({**r, "why": f"it cannot be moved out of the runs folder ({e.strerror or e}): is the "
                                         "folder writable?", "error": True})
                continue
            fresh = run_entry(fd, parked, known_as=name)
            unreadable = fresh["unreadable"]
            why = (f"it cannot be read now, so it was neither judged nor touched: {fresh['state']}" if unreadable else
                   "it is not the folder that was listed (another one was put under its name)"
                   if not r.get("id") or fresh["id"] != r["id"] else
                   "it changed after the listing (reopened, at the human gate, touched, or no longer a run)"
                   if not runs_to_remove([fresh], older_than_days, reports) else
                   "it cannot be removed whole: a folder inside it cannot be read or written"
                   if not removable_at(fd, parked) else "")
            if not why:
                try:
                    remove_tree_at(fd, parked)
                    removed.append(r)
                    continue
                except OSError as e:
                    failed.append({**r, "why": f"removed in part, then stopped: {e.strerror or e}"})
            else:
                kept.append({**r, "why": why, "error": unreadable or why.startswith("it cannot be removed whole")})
            try:                                              # back to its name, unless something took the name
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(parked, name, src_dir_fd=fd, dst_dir_fd=fd)
            except OSError:
                pass
    finally:
        os.close(fd)
    return removed, kept, failed


# ------------------------------------------------------------------------------------------------- project profile
class Meta(dict):
    """Profile keys, and the keys that appeared more than once (the last one would silently win)."""
    duplicates = ()


def parse_profile_text(text):
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    meta, body, seen = Meta(), text, []
    if m:
        body = m.group(2)
        for line in m.group(1).splitlines():
            if ":" in line and not line.startswith(("#", " ")):
                k, v = line.split(":", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]                        # one layer of matching outer quotes only
                    if line.split(":", 1)[1].strip()[0] == '"':
                        v = v.replace('\\"', '"')     # "cp \"$X\" y" -> cp "$X" y
                if k.strip() in meta:
                    seen.append(k.strip())
                meta[k.strip()] = {"true": True, "false": False}.get(v.lower(), v)
    meta.duplicates = tuple(seen)
    return meta, body


def parse_profile(p):
    return parse_profile_text(p.read_text())


def profile_problems(meta):
    """Errors that would make a flow misbehave. Unknown keys too, since a typo silently drops a rule."""
    out = [f"unknown key `{k}` (known: {', '.join(sorted(KNOWN_KEYS))})" for k in sorted(set(meta) - KNOWN_KEYS)]
    out += [f"`{k}` appears more than once" for k in getattr(meta, "duplicates", ())]
    for k in BOOL_KEYS:
        if k in meta and not isinstance(meta[k], bool):
            out.append(f"`{k}` must be true or false, got `{meta[k]}`")
    if "fix_priorities" in meta:
        bad = [x.strip() for x in str(meta["fix_priorities"]).split(",") if x.strip() not in PRIOS]
        if bad:
            out.append(f"`fix_priorities` has {bad}; use a comma-separated subset of {PRIOS}")
    if "timeout_minutes" in meta:
        try:
            if int(meta["timeout_minutes"]) <= 0:
                raise ValueError
        except ValueError:
            out.append(f"`timeout_minutes` must be a positive whole number, got `{meta['timeout_minutes']}`")
    for dom in str(meta.get("verifier_domains") or "").split(","):
        if dom.strip() and not re.match(r"^(\*\.)?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$", dom.strip()):
            out.append(f"`verifier_domains` entry `{dom.strip()}` is not a host name")
    for w in split_list(meta.get("sandbox_write_paths")):
        problem = shared_temp_problem(w)
        if problem:
            out.append(problem)
    for link in split_list(meta.get("worktree_links")):
        if link.startswith("/") or ".." in Path(link).parts:
            out.append(f"`worktree_links` entry `{link}` must be a path inside the repository")
    if "ASK" in [str(v) for v in meta.values()]:
        out.append("a key is still `ASK`: finish the profile with the user")
    return out


def profile_warnings(meta):
    """Settings that work but probably not as intended."""
    out = []
    if meta.get("verifier_network") is True and not split_list(meta.get("verifier_domains")):
        out.append("`verifier_network: true` without `verifier_domains`: the Claude verifier reaches only the hosts "
                   "listed there, so it gets no network; the Codex verifier and isolated commands get the whole "
                   "network")
    return out


def split_list(value):
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def normalize_profile(meta):
    meta["fix_priorities"] = split_list(meta.get("fix_priorities") or "P0,P1,P2")
    meta["verifier_domains"] = split_list(meta.get("verifier_domains"))
    meta["verifier_network"] = bool(meta.get("verifier_network")) or bool(meta["verifier_domains"])
    meta["timeout_minutes"] = int(meta.get("timeout_minutes") or 30)
    meta["worktree_links"] = split_list(meta.get("worktree_links"))
    meta["isolate_commands"] = meta.get("isolate_commands", True) is not False
    meta["sandbox_write_paths"] = [os.path.expanduser(x) for x in split_list(meta.get("sandbox_write_paths"))]
    return meta


def load_profile(root):
    """The working tree's profile, for the user's own checkout (doctor, start-up checks)."""
    p = root / PROFILE
    if not p.exists():
        die(f"no project profile at {p}. Create it first with the core:project-profile skill.", EXIT_SETUP)
    meta, body = parse_profile(p)
    problems = profile_problems(meta)
    if problems:
        die(f"{p} has problems:\n- " + "\n- ".join(problems))
    return normalize_profile(meta), body, p.read_text()


def show_file(root, commit, path):
    r = subprocess.run(["git", "show", f"{commit}:{path}"], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", env=READ_ENV)
    return r.stdout if r.returncode == 0 else None


def trusted_profile(root, base_commit):
    """The profile whose commands (setup_command, test_command) may run during a review or fix.

    The commits under review (base_commit..HEAD) must not choose the commands that check them: if they add or change
    the profile, the version at base_commit is used, and a profile that exists only because of those commits is
    refused. Uncommitted edits and an untracked profile are the user's own and are used as they are."""
    at_base = show_file(root, base_commit, PROFILE)
    at_head = show_file(root, "HEAD", PROFILE) if ref_exists(root, "HEAD") else None
    local = root / PROFILE
    if at_head != at_base:
        if at_base is None:
            die(f"{PROFILE} arrives with the commits under review (it is not in {base_commit[:10]}), so its commands "
                "are not trusted. Add the profile on the base branch first, or keep your own untracked copy.")
        warn(f"the commits under review change {PROFILE}; using its version at {base_commit[:10]}, so the change "
             "cannot choose the commands that check it")
        text = at_base
    elif local.exists():
        text = local.read_text()
    elif at_base is not None:
        text = at_base
    else:
        die(f"no project profile at {local}. Create it first with the core:project-profile skill.", EXIT_SETUP)
    meta, body = parse_profile_text(text)
    problems = profile_problems(meta)
    if problems:
        die("the project profile has problems:\n- " + "\n- ".join(problems))
    for w in profile_warnings(meta):
        warn(w)
    return normalize_profile(meta), body, text


def base_named_in(text):
    value = parse_profile_text(text)[0].get("base_branch") if text else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def profile_flag(root, key):
    """A value from the working-tree .agent-kit/project.md, read with the validated parser (None when absent)."""
    p = Path(root) / PROFILE
    return parse_profile_text(p.read_text())[0].get(key) if p.exists() else None


def trusted_base(root, explicit=None, head="HEAD"):
    """The branch to review `head` against, never chosen by the change under review:
    1. an explicit --base (any revision the person or agent typed, HEAD~3 included);
    2. `base_branch` from the default branch's committed profile;
    3. `base_branch` from an untracked local profile: the user's own, used as it is;
    4. the default branch. Without one, --base is required.
    A profile committed on the branch under review never sets the base: two review rounds found ways for it to name
    itself or its own parent (aliases, @~1), so it is not consulted at all."""
    if explicit:
        return resolve_ref(root, str(explicit))
    default = default_base(root, required=False)
    ref = base_named_in(show_file(root, default, PROFILE)) if default else None
    local, committed = root / PROFILE, show_file(root, head, PROFILE)
    if not ref and local.exists() and committed is None:
        ref = base_named_in(local.read_text())                    # the user's own profile
        if ref and is_head_name(ref):
            die(f"`{ref}` cannot be the base: the base must be a branch other than the one under review")
    elif not ref and base_named_in(committed):
        warn(f"ignoring base_branch `{base_named_in(committed)}` from the profile committed on this branch: a branch "
             "never chooses its own base. Pass --base, or set base_branch on the default branch's profile")
    ref = ref or default
    if not ref:
        die("could not find the base branch; pass --base")
    return resolve_ref(root, str(ref))


def is_head_name(ref):
    return ref.strip() in ("HEAD", "@", "") or ref.startswith(("HEAD~", "HEAD^", "@{"))


def default_base(root, required=True):
    r = subprocess.run(["git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=root,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", env=READ_ENV)
    if r.returncode == 0:
        return r.stdout.strip().replace("refs/remotes/", "")
    for cand in ("main", "master", "origin/main", "origin/master"):
        if ref_exists(root, cand):
            return cand
    if required:
        die("could not find the base branch; pass --base or set base_branch in .agent-kit/project.md")
    return None


def resolve_ref(root, ref):
    for cand in (ref, f"origin/{ref}"):
        if ref_exists(root, cand):
            return cand
    die(f"base '{ref}' not found locally (try: git fetch origin {ref})")


# ------------------------------------------------------------------------------------------------------ shadow repo
def current_session(explicit=None):
    """The agent session running this command: --session first, then CLAUDE_CODE_SESSION_ID (Claude Code) or
    CODEX_SESSION_ID (Codex). Not CODEX_THREAD_ID first: a Codex subagent has its own thread inside the root session,
    and hooks receive the session id; the thread id is a last resort for Codex builds that do not export the
    session id. Empty outside an agent session."""
    return (explicit or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_SESSION_ID")
            or os.environ.get("CODEX_THREAD_ID") or "")


def pick_run(root, prefix, given, start_hint):
    """The run folder `verify` and `status` work on. --run wins. Otherwise the latest run this session started.
    Outside an agent session nothing says whose a run is (runs started by hand, or before runs recorded a session),
    so one is picked only when it is the only one. Never another session's run: two sessions in the same checkout
    would otherwise verify each other's work."""
    if given:
        d = Path(given)
        return d if d.is_absolute() else root / d
    runs = sorted((root / KIT_DIR / "runs").glob(f"{prefix}-*/state.json"), key=lambda p: p.stat().st_mtime)
    if not runs:
        die(f"no run yet; start one with: {start_hint}")
    session = current_session()

    def owner(p):
        try:
            return json.loads(p.read_text()).get("session") or ""
        except (OSError, ValueError):
            return None
    mine = [p for p in runs if owner(p) == session]
    if not mine:
        listed = "\n".join(f"  --run {p.parent.relative_to(root)}" for p in runs[-5:])
        who = f"this session ({session})" if session else "outside an agent session"
        die(f"no {prefix} run was started {who}. Pass the run to use:\n{listed}")
    if not session and len(mine) > 1:
        listed = "\n".join(f"  --run {p.parent.relative_to(root)}" for p in mine[-5:])
        die(f"{len(mine)} {prefix} runs were started outside an agent session, and nothing says which one you mean. "
            f"Pass the run to use:\n{listed}")
    return mine[-1].parent


def git_path(root, name):
    """Absolute path of a file inside the user's git directory (works for linked worktrees too)."""
    p = Path(git("rev-parse", "--git-path", name, cwd=root))
    return p if p.is_absolute() else (root / p).resolve()


class Shadow:
    """A private bare git repository inside a run folder. The tree of a base commit is copied in from the user's
    repository with commands that only read it (`rev-list`, `pack-objects --stdout`), and snapshots of the user's
    working tree are taken with the shadow's own index. The shadow never points into the user's object store, so git
    never writes there, not even to refresh an object's timestamp."""

    CONF = ["-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "core.quotePath=false",
            "-c", "gc.auto=0"]

    def __init__(self, run_dir, root):
        self.dir = Path(run_dir) / "shadow.git"
        self.root = root
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update({"GIT_DIR": str(self.dir), "GIT_AUTHOR_NAME": "agent-kit", "GIT_AUTHOR_EMAIL": "agent-kit@local",
                         "GIT_COMMITTER_NAME": "agent-kit", "GIT_COMMITTER_EMAIL": "agent-kit@local"})

    def g(self, *args, work_tree=None, strip=True, input=None, env_extra=None, raw=False):
        env = {**self.env, "GIT_WORK_TREE": str(work_tree)} if work_tree else dict(self.env)
        env.update(env_extra or {})
        return git(*self.CONF, *args, cwd=work_tree or self.dir, env=env, strip=strip, input=input, raw=raw)

    def _import_objects(self, shas):
        """Copies these objects from the user's repository into the shadow (read with pack-objects only)."""
        if not shas:
            return
        pack = subprocess.run(["git", "pack-objects", "--stdout", "--window=0", "-q"], input="\n".join(shas).encode(),
                              cwd=self.root, capture_output=True, env=READ_ENV)
        if pack.returncode != 0:
            die(f"git pack-objects failed: {pack.stderr.decode(errors='replace')[-300:]}")
        r = subprocess.run(["git", "index-pack", "--stdin"], input=pack.stdout, cwd=self.dir, capture_output=True,
                           env=self.env)
        if r.returncode != 0:
            die(f"git index-pack failed in the shadow: {r.stderr.decode(errors='replace')[-300:]}")

    def init(self):
        git("init", "-q", "--bare", str(self.dir), env=self.env)
        return self

    def import_commit(self, ref, label):
        """A shadow commit with the same tree as `ref` in the user's repository (no parent, no user history)."""
        tree = git("rev-parse", f"{ref}^{{tree}}", cwd=self.root)
        listed = git("rev-list", "--objects", "--missing=print", "--no-object-names", tree, cwd=self.root)
        missing = [x[1:] for x in listed.split() if x.startswith("?")]
        if missing:
            die(f"this looks like a partial clone: {len(missing)} object(s) of {ref} are not in the local store "
                "(for example a file's version at the base). The kit never fetches into your repository: fetch them "
                "yourself (git fetch, or git backfill on git 2.49+) or run from a full clone.", EXIT_SETUP)
        self._import_objects([x for x in listed.split() if not x.startswith("?")])
        return self._commit(tree, None, label)

    def capture_tree(self, label, parent):
        """Snapshot of the user's working tree as it is now, as a child of `parent` (a shadow commit):
        - untracked files that are not ignored (the user's .gitignore and info/exclude), and every file the user's
          index tracks, even one that matches .gitignore;
        - skip-worktree (sparse) entries, which are not on disk, keep the content the user's index records;
        - `.agent-kit/` is pinned to the user's HEAD: committed kit files are part of the change, local edits and
          untracked kit files (a local profile, memory, runs) are not.
        - a sparse entry whose blob the local store lacks (a partial clone) keeps the version in `parent`."""
        user_exclude = git_path(self.root, "info/exclude")
        mine = self.dir / "info" / "exclude"
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.write_text(user_exclude.read_text() if user_exclude.exists() else "")
        self.g("add", "-A", "--", ".", work_tree=self.root)          # the index persists: unchanged files are not
        ignored = git("ls-files", "-z", "-c", "-i", "--exclude-standard", cwd=self.root, strip=False)   # re-hashed
        forced = [p for p in ignored.split("\0") if p and self._addable(p)]
        stale = set(self.g("ls-files", "-z", "-c", "-i", "--exclude-standard", work_tree=self.root,
                           strip=False).split("\0")) - set(forced) - {""}
        if stale:                                                    # ignored since the last snapshot
            self.g("update-index", "-z", "--force-remove", "--stdin", work_tree=self.root,
                   input="\0".join(sorted(stale)) + "\0")
        if forced:                                                   # tracked files that match .gitignore
            self.g("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", work_tree=self.root,
                   input="\0".join(forced), env_extra={"GIT_LITERAL_PATHSPECS": "1"})
        sparse, links = [], []
        for rec in git("ls-files", "-s", "-t", "-z", cwd=self.root, strip=False).split("\0"):
            if not rec:
                continue
            meta, path = rec.split("\t", 1)
            tag, mode, sha, stage = meta.split()
            if stage != "0":
                continue
            if mode == "160000":                                 # a submodule not checked out (never initialized,
                where = self.root / path                         # or outside a sparse checkout) is unchanged
                if tag == "S" or (where.is_dir() and not (where / ".git").exists()):
                    links.append((sha, path))
            elif tag == "S":
                sparse.append((mode, sha, path))
        if links:                                                # `add -A` saw an empty folder: keep the gitlink
            self.g("update-index", "-z", "--index-info", work_tree=self.root,
                   input="".join(f"160000 {sha}\t{path}\0" for sha, path in links))
        if sparse:
            local = self._present_in_user_repo([sha for _, sha, _ in sparse])
            absent = [path for _, sha, path in sparse if sha not in local]
            sparse = [e for e in sparse if e[1] in local]
            self._import_objects(self._missing([sha for _, sha, _ in sparse]))
            self.g("update-index", "-z", "--index-info", work_tree=self.root,
                   input="".join(f"{m} {sha}\t{path}\0" for m, sha, path in sparse))
            if absent:
                warn(f"{len(absent)} sparse file(s) are not in the local object store (partial clone?); they keep "
                     f"the base version: {', '.join(absent[:5])}")
                self.g("update-index", "-z", "--force-remove", "--stdin", work_tree=self.root,
                       input="\0".join(absent) + "\0")
                wanted = set(absent)                               # filtered here, not passed on the command line
                kept = [e for e in self.g("ls-tree", "-r", "-z", parent, strip=False).split("\0")
                        if e and e.split("\t", 1)[1] in wanted]
                if kept:
                    self.g("update-index", "-z", "--index-info", work_tree=self.root,
                           input="\0".join(kept) + "\0")
        self._pin_to_head(KIT_DIR)
        return self._commit(self.g("write-tree"), parent, label)

    def _addable(self, rel):
        """On disk, a file, and not behind a symlinked folder or inside a nested repository (git refuses those)."""
        p = self.root
        for part in Path(rel).parts[:-1]:
            p = p / part
            if p.is_symlink() or (p / ".git").exists():
                return False
        full = self.root / rel
        return os.path.lexists(full) and (full.is_symlink() or not full.is_dir())

    def _present_in_user_repo(self, shas):
        """The objects the user's repository has locally, without fetching any. The ids go on stdin (a large
        sparse checkout would overflow the command line). When git cannot tell (an older git dies on a missing
        tip), every object counts as absent, so those files keep the base version: never "all present"."""
        r = subprocess.run(["git", "rev-list", "--objects", "--no-walk", "--missing=print", "--no-object-names",
                            "--stdin"], input="\n".join(shas) + "\n", cwd=self.root, capture_output=True,
                           text=True, env=READ_ENV)
        if r.returncode != 0:
            return set()
        absent = {x[1:] for x in r.stdout.split() if x.startswith("?")}
        return set(shas) - absent

    def _missing(self, shas):
        if not shas:
            return []
        out = self.g("cat-file", "--batch-check", input="\n".join(shas) + "\n")
        return [line.split()[0] for line in out.splitlines() if line.endswith(" missing")]

    def _pin_to_head(self, prefix):
        """Index entries under `prefix` become those committed at the user's HEAD (index only; the work tree is
        untouched). Committed changes to the kit's files are part of the change and stay visible to the reviewer
        and the verifier; local edits and untracked kit files (a local profile, memory, runs) are not."""
        current = self.g("ls-files", "-z", "--", prefix, work_tree=self.root, strip=False)
        if current.strip("\0"):
            self.g("update-index", "-z", "--force-remove", "--stdin", work_tree=self.root, input=current)
        if not ref_exists(self.root, "HEAD"):
            return
        entries = git("ls-tree", "-r", "-z", "HEAD", "--", prefix, cwd=self.root, strip=False)
        if entries.strip("\0"):
            shas = [e.split()[2] for e in entries.split("\0") if e]
            self._import_objects(self._missing(shas))
            self.g("update-index", "-z", "--index-info", work_tree=self.root, input=entries)

    def _commit(self, tree, parent, label):
        commit = self.g("commit-tree", tree, *(["-p", parent] if parent else []), "-m", label)
        n = len(self.g("for-each-ref", "refs/snapshots/").splitlines())
        self.g("update-ref", f"refs/snapshots/{n}", commit)    # keeps every snapshot reachable in the shadow
        return commit

    def diff(self, *args):
        """For reading and display only (bytes that are not UTF-8 show as �); files use patch()."""
        return self.g(*DIFF_CONF, "diff", *DIFF_FLAGS, *args, strip=False).rstrip("\n")

    def patch(self, *args):
        """The diff as git wrote it, byte for byte and with binary files included (--binary), so `git apply` takes
        it whatever the files hold."""
        return self.g(*DIFF_CONF, "diff", "--binary", *DIFF_FLAGS, *args, raw=True)

    def blob(self, commit, path):
        """The bytes of one file in a snapshot; empty when the snapshot has no such file."""
        return git(*self.CONF, "show", f"{commit}:{path}", cwd=self.dir, env=self.env, check=False, raw=True)

    def names(self, *args):
        """Changed paths between two commits, exactly as stored (no quoting of non-ASCII names). A moved file gives only
        its new path; pass `--no-renames` to see the old one too."""
        return [p for p in self.g(*DIFF_CONF, "diff", "--no-ext-diff", "--name-only", "-z", *args,
                                  strip=False).split("\0") if p]

    def base_of(self, commit):
        """The imported base a snapshot was taken on top of (the snapshot itself for an imported commit)."""
        parents = self.g("rev-list", "--parents", "-n", "1", commit).split()[1:]
        return parents[0] if parents else commit

    def same_tree(self, a, b):
        return self.g("rev-parse", f"{a}^{{tree}}") == self.g("rev-parse", f"{b}^{{tree}}")

    def stat(self, a, b):
        return self.diff("--stat", a, b) if not self.same_tree(a, b) else ""


@contextlib.contextmanager
def copy_of(shadow, commit, meta, root, prefix="agent-kit-", inputs=(".verify-input/",)):
    """A throwaway checkout of a snapshot: a new repository that reads the shadow's objects, with the base as branch
    `base` (so `git diff base` shows the whole change), the profile's worktree_links symlinked in from the user's
    checkout and its setup_command run, isolated, once. The copy has its own temp folder (phase_temp), shared by the
    setup and every step run in it. Removed on exit."""
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    wt = tmp / "repo"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        git("init", "-q", str(wt), env=env)
        (wt / ".git" / "objects" / "info" / "alternates").write_text(str(shadow.dir / "objects") + "\n")
        git("-c", "advice.detachedHead=false", "checkout", "-q", "--detach", commit, cwd=wt, env=env)
        git("update-ref", "refs/heads/base", shadow.base_of(commit), cwd=wt, env=env)
        exclude = list(inputs)
        for link in meta.get("worktree_links") or []:
            src, dest = root / link, wt / link
            if src.exists() and not os.path.lexists(dest):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.symlink_to(src, target_is_directory=src.is_dir())
            exclude.append(link.rstrip("/"))
        with open(wt / ".git" / "info" / "exclude", "a") as f:      # the throwaway repository's own file
            f.write("\n".join(exclude) + "\n")
        phase_temp(wt).mkdir()
        if meta.get("setup_command"):
            code, out = run_isolated(meta["setup_command"], wt, meta, meta["timeout_minutes"] * 60,
                                     env={**os.environ, "AGENT_KIT_SOURCE_ROOT": str(root)}, protect=[root],
                                     private=phase_temp(wt))
            if code != 0:
                die(f"setup_command `{meta['setup_command']}` failed in the throwaway copy (exit {code}):\n{out}")
        git("add", "-A", cwd=wt, env=env)                  # files made by the setup are not the verifier's
        (wt / ".git" / "agent-kit-baseline").write_text(git("write-tree", cwd=wt, env=env))
        git("reset", "-q", cwd=wt, env=env)
        yield wt
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def changed_files(wt, base_commit):
    """Files the verifier added or changed in its copy, as patch bytes (inputs and links are excluded; b"" when
    nothing changed). Runs in the throwaway repository only."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    marker = wt / ".git" / "agent-kit-baseline"
    baseline = marker.read_text().strip() if marker.exists() else base_commit
    git("add", "-A", cwd=wt, env=env)
    # --binary: this patch is the only copy of what the verifier wrote, so a binary file must apply from it too
    return git(*DIFF_CONF, "diff", "--binary", *DIFF_FLAGS, "--cached", baseline, cwd=wt, env=env, raw=True)


# ------------------------------------------------------------------------------------------------- running commands
def shell_argv(cmd):
    """bash with pipefail when available, so `tests | tee log` fails when the tests fail."""
    bash = shutil.which("bash")
    return [bash, "-o", "pipefail", "-c", cmd] if bash else ["sh", "-c", cmd]


KILL_GRACE = 2     # seconds between asking a timed-out command's processes to stop and killing them


class TimedOut(int):
    """The 124 the runner gives when it stopped a command at the time limit. A command that exits 124 by itself gets
    a plain int, so a caller can tell "did not finish" from "ran and failed" (see timed_out)."""


def timed_out(code):
    return isinstance(code, TimedOut)


def stop_group(proc):
    """Stops a command started with start_new_session and everything it started: SIGTERM to its process group, then
    SIGKILL to whatever is left after KILL_GRACE. Killing only the shell left its workers running, holding ports and
    writing files after the runner had reported a timeout. A process that moved itself to another session is out of
    reach."""
    def signal_group(sig):
        try:
            os.killpg(proc.pid, sig)
            return True
        except (ProcessLookupError, PermissionError):      # nobody left in the group (macOS: EPERM for zombies only)
            return False
    if not hasattr(os, "killpg"):                           # no process groups here: the command itself is all we have
        proc.kill()
    else:
        signal_group(signal.SIGTERM)
        deadline = time.time() + KILL_GRACE
        while time.time() < deadline:
            proc.poll()                                     # reap the shell, so it does not count as still there
            if not signal_group(0):
                break
            time.sleep(0.05)
        signal_group(signal.SIGKILL)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:      # something outside the group still holds the pipes: do not wait for it
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                pipe.close()


class Output(str):
    """The last lines of a command's output; the whole of it is `.full`."""
    full = ""


def run_argv(argv, cwd, timeout, env=None):
    """(exit code, last lines of output). On timeout the code is TimedOut(124), after the command's whole process group
    was stopped. The whole output stays on the result as `.full`."""
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)
    except (FileNotFoundError, PermissionError, NotADirectoryError) as e:   # as a shell would say it: 127 / 126
        out = Output(f"{argv[0]}: {e.strerror or e}")
        out.full = str(out)
        return (126 if isinstance(e, PermissionError) else 127), out
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_group(proc)
        return TimedOut(124), f"timed out after {timeout} s"
    except BaseException:                  # Ctrl-C does not reach a command in its own session: stop it here
        stop_group(proc)
        raise
    full = testrun.text(out + ("\n" if out and not out.endswith("\n") else "") + err).strip()
    tail = Output("\n".join(full.splitlines()[-25:]))
    tail.full = full
    return proc.returncode, tail


def run_shell(cmd, cwd, timeout, env=None):
    return run_argv(shell_argv(cmd), cwd, timeout, env=env)


class PlanRun(list):
    """The StepResults of the steps that ran, in order, and `total`, the number of steps in the plan."""
    total = 0

    @property
    def code(self):
        return self[-1].code if self else 0

    @property
    def failed_step(self):
        return self[-1] if self and self[-1].code != 0 else None

    def transcript(self, keep=40):
        """What to show of a run: each step's command, exit and last lines."""
        out = []
        for r in self:
            lines = r.output.splitlines()
            out.append(f"$ {testrun.describe(r.step)}" + (f"   (in {r.step.cwd})" if r.step.cwd != "." else "")
                       + f"\n(exit {r.code})" + (f"\n... {len(lines) - keep} line(s) cut" if len(lines) > keep else "")
                       + ("\n" + "\n".join(lines[-keep:]) if lines else ""))
            if r.problem:
                out.append(f"(evidence: {r.problem})")
        if len(self) < self.total:
            out.append(f"(steps {len(self) + 1} to {self.total} did not run: the plan stops at the first failure)")
        return "\n".join(out)


def suite_verdict(run):
    """(state, words) of a full-suite run. passes: every step succeeded and a pytest report shows tests that passed.
    passes-unproven: it passed, but a step counts by its exit status only (the kit cannot read its tests). fails: a
    pytest step failed with failed tests (a pre-existing failure may be waived). fails-unproven: a step the kit cannot
    certify failed (never waived). no-result: timed out, or the evidence cannot be used (never waived)."""
    bad = next((r for r in run if r.problem), None)         # no step's evidence may be missing, whatever failed after
    if bad:
        n = run.index(bad) + 1
        return "no-result", f"gave no reliable result at step {n} (`{testrun.describe(bad.step)[:80]}`): {bad.problem}"
    failed = run.failed_step
    if failed is not None:
        n = run.index(failed) + 1
        last = (failed.output.strip().splitlines() or [""])[-1][:160]
        where = f"step {n} (`{testrun.describe(failed.step)[:80]}`)"
        if timed_out(failed.code):
            return "no-result", f"did not finish in the time limit ({where})"
        if failed.step.evidence == "exit":
            return "fails-unproven", f"fails at {where}, exit {failed.code}, which the kit cannot certify: {last}"
        errors = [c.id for c in failed.cases if c.outcome == "error"]
        if errors:                                          # a setup or collection error: those tests never ran
            return "no-result", (f"gave no reliable result at {where}: {len(errors)} error(s) ({errors[0]}...), tests "
                                 f"that did not run: {last}")
        return "fails", f"fails at {where}, exit {failed.code}: {last}"
    proving = [r for r in run if r.step.evidence == "pytest"]
    passed = sum(1 for r in proving for c in r.cases if c.outcome == "pass")
    if proving and not passed:
        return "no-result", "ran no test that passed (every case was skipped)"
    opaque = [f"{run.index(r) + 1} (`{testrun.describe(r.step)[:60]}`)" for r in run if r.step.evidence == "exit"]
    if opaque:
        return "passes-unproven", (f"passes by its exit status, unproven: step {', '.join(opaque)} proves no test"
                                   + (f"; {passed} pytest test(s) passed" if passed else ""))
    return "passes", f"passes ({passed} test(s) passed)"


def phase_temp(copy):
    """The temp folder of the phase a copy belongs to: shared by its setup and every step, removed with the copy."""
    return Path(copy).parent / "tmp"


def step_env(step, copy, base_env):
    env = dict(base_env if base_env is not None else os.environ)
    env.update(dict(step.env))
    if step.venv:
        venv = str(Path(copy) / step.venv)
        env["VIRTUAL_ENV"] = venv
        env["PATH"] = f"{venv}/bin{os.pathsep}{env.get('PATH', '')}"
        env.pop("PYTHONHOME", None)
    env["PWD"] = str(Path(copy) / step.cwd)
    return env


# pytest's own entry script, as pip and uv write it: anything else with that name is a file of the project
ENTRY_LINES = [re.compile(x) for x in (
    r"#.*", r"import (re|sys)", r"from (pytest|_pytest\.config) import _?console_main", r"if __name__ == ['\"]__main__['\"]:",
    r"sys\.argv\[0\] = re\.sub\(.*\)", r"(el)?if sys\.argv\[0\]\.endswith\(['\"][-\w.]+['\"]\):",
    r"sys\.argv\[0\] = sys\.argv\[0\]\[:-\d+\]", r"sys\.exit\(_?console_main\(\)\)")]


def _within(path, folder):
    try:
        Path(path).resolve().relative_to(Path(folder).resolve())
        return True
    except ValueError:
        return False


def find_program(name, cwd, env):
    """The absolute path of the program a step starts, found as the step itself would: a relative PATH entry counts
    from the step's folder. "" when there is none."""
    if "/" in name:
        found = os.path.join(cwd, name)
        return os.path.abspath(found) if os.path.exists(found) else ""
    path = os.pathsep.join(os.path.join(os.path.abspath(cwd), d) for d in env.get("PATH", "").split(os.pathsep))
    return shutil.which(name, path=path) or ""


LONG_ENTRY = re.compile(r"""'''exec' (.+) "\$0" "\$@\"""")      # pip, when the interpreter's path is long or has spaces


def pytest_program(argv, cwd, project, env):
    """(the path to start, why it cannot be certified as pytest or ""). `project`: the copy and the user's checkout. An
    installed program outside both is trusted. A file of the project counts only as pytest's own entry script, with an
    interpreter outside the project. `python -m pytest` must not find a `pytest` module of the project first."""
    name = argv[0]
    found = find_program(name, cwd, env)
    if not found:
        return name, ""                                 # not there: the run says so (127)

    def ours(path):
        return any(_within(path, folder) for folder in project)
    if os.path.basename(name) not in ("pytest", "py.test"):
        if ours(found):
            return found, f"`{name}` is a file of the project, not an installed interpreter; it cannot be certified"
        if (Path(cwd) / "pytest.py").exists() or (Path(cwd) / "pytest").is_dir():
            return found, "`python -m pytest` would run the project's own `pytest` module; it cannot be certified"
        return found, ""
    if not ours(found):
        return found, ""
    try:
        lines = [x.strip() for x in Path(found).read_text(errors="replace").splitlines() if x.strip()]
    except OSError:
        lines = []
    words = lines[0][2:].split() if lines and lines[0].startswith("#!") else []
    interpreter, rest = words[0] if words else "", lines[1:]
    long = LONG_ENTRY.fullmatch(rest[0]) if interpreter == "/bin/sh" and rest[1:2] == ["' '''"] else None
    if long:
        interpreter, rest = long.group(1).strip('"'), rest[2:]
    if not interpreter or ours(interpreter) or not all(any(r.fullmatch(x) for r in ENTRY_LINES) for x in rest) \
            or not any("console_main" in x for x in rest):
        return found, f"`{name}` is a file of the project, not pytest's own entry script; it cannot be certified"
    return found, ""


def case_files(cases, copy):
    """The failed cases with every file of the copy that can hold them. The report names a file from pytest's root
    folder, which it does not give and which may be below the step's folder (`unit/pytest.ini`): the reported path is
    tried from every folder of the copy, so a guess never leaves the real one out. Every link of the copy that leads to
    the file counts with it, also one the report does not show (`current -> v1`, with pytest's root in v1). () when there
    is no such file, or one leads outside the copy."""
    reported = {c.file for c in cases if c.outcome == "fail" and c.file}
    held, outside, root, links = {r: set() for r in reported}, set(), Path(copy).resolve(), []
    for folder, dirs, names in os.walk(root) if reported else ():
        links += [p for p in (Path(folder) / n for n in dirs + names) if p.is_symlink()]
        dirs[:] = [d for d in dirs if d != ".git"]
        for r in reported:
            path = Path(os.path.normpath(os.path.join(folder, r)))
            if root not in path.parents or not path.is_file():
                continue
            if not _within(path, root):                     # it could not be kept from changing
                outside.add(r)
                continue
            held[r].update((path, path.resolve()))
    for link in links:
        target = Path(os.path.realpath(link))
        for files in held.values():
            if any(target == f or target in f.parents for f in list(files)):
                files.add(link)
    held = {r: tuple(sorted(f.relative_to(root).as_posix() for f in files)) for r, files in held.items()}
    return tuple(c._replace(files=held[c.file] if c.file in held and c.file not in outside
                            and c.outcome == "fail" else ()) for c in cases)


def run_plan(plan, copy, timeout, meta, env=None, protect=()):
    """Runs a checked plan in a throwaway copy: each step once, in order, as an argument list without a shell, in its
    folder, with its environment and the phase's temp folder, isolated as the profile says; stops at the first step
    that fails. A pytest step writes its JUnit report to a fresh file in a folder of the kit (an own --junitxml is
    redirected there: the kit never removes or reads a path the project chose)."""
    results, deadline = PlanRun(), time.monotonic() + timeout
    results.total = len(plan.steps)
    temp = phase_temp(copy)
    temp.mkdir(exist_ok=True)
    reports = Path(tempfile.mkdtemp(prefix="reports-", dir=temp.parent))
    for k, step in enumerate(plan.steps, 1):
        argv, report, problem = list(step.run), None, ""
        if step.python:
            argv[0] = str(Path(copy) / step.python)
        senv = step_env(step, copy, env)
        where = Path(copy) / step.cwd
        if step.evidence == "pytest":
            report = reports / f"step-{k}.xml"                 # new for this step and this run
            argv = [a.replace(testrun.REPORT, str(report)) for a in testrun.with_report(step._replace(run=tuple(argv)), report)]
            argv[0], problem = pytest_program(argv, where, (copy, *protect), senv)     # what is checked is what starts
        missing = next((d for d in step.cd_checks if not (Path(copy) / d).is_dir()), None)
        left = deadline - time.monotonic()
        if missing is not None:                             # bash would have stopped at this `cd`
            problem, code, out = "", 1, Output(f"cd: {missing}: No such file or directory")
            out.full, step = str(out), step._replace(evidence="exit")
        elif not where.is_dir():
            problem, code, out = "", 127, Output(f"agent-kit: the step's folder `{step.cwd}` is not in the copy")
            out.full = str(out)
        elif problem:
            code, out = 126, Output(f"agent-kit: not run: {problem}")
            out.full = str(out)
        elif left <= 0:
            code, out = TimedOut(124), Output(f"timed out after {timeout} s")
            out.full = str(out)
        else:
            code, out = run_isolated(argv, where, meta, left, env=senv, protect=protect, private=temp, workdir=copy,
                                     extra_own=[reports])
        full = getattr(out, "full", "") or str(out)
        if problem:
            results.append(testrun.StepResult(step, code, full, (), problem))
        elif step.evidence == "pytest" and not timed_out(code):
            r = testrun.judge_pytest(step, code, full, report)
            results.append(r._replace(cases=case_files(r.cases, copy)))
        else:
            results.append(testrun.StepResult(step, code, full, (), "the step did not finish in the time limit"
                                              if timed_out(code) else ""))
        if code != 0:
            break
    shutil.rmtree(reports, ignore_errors=True)
    return results


SHARED_TEMP = ("/private/tmp", "/private/var/tmp") if sys.platform == "darwin" else ("/tmp", "/var/tmp")


def shared_temp_problem(path):
    """"" unless `path` is a temp folder every user shares, or contains one: making that writable would undo the
    command's private temp folder, on any system."""
    try:
        real = Path(os.path.expanduser(str(path))).resolve()
    except (OSError, RuntimeError):
        return ""
    for shared in SHARED_TEMP:
        target = Path(shared).resolve()
        if real == target or real in target.parents:
            return (f"`sandbox_write_paths` entry `{path}` is or contains the shared temp folder {shared}; isolated "
                    "commands get a temp folder of their own. List the exact folder the tool needs instead")
    return ""


# Unix sockets outside the command's own folders that it may connect to. One entry: the system resolver. Measured on
# macOS 27: without it, looking up a host name fails (`localhost` still resolves, from the hosts file); with it, the
# lookup works. The logging socket is not listed: a syslog call returns normally without it.
MAC_SYSTEM_SOCKETS = ("/private/var/run/mDNSResponder",)


def sandbox_profile(writable, network, protect=(), own=()):
    """sandbox-exec rules; the last matching rule wins.

    - Writes: `writable` folders, minus `protect`, plus `own` (the command's working copy and private temp folder,
      writable even if they sit inside a protected one).
    - Unix sockets: the command may connect only to a socket whose path is the system resolver's or lies inside
      `own`. A socket is a door to a service that acts outside the sandbox (a container daemon, the SSH agent), and a
      read-only rule does not close it. The rule goes by the path connected to: it does not ask who created the
      socket, and it does not restrict listening.
    - Signals: only to processes inside the same sandbox, so the command cannot stop the user's other programs.
    - Network: no internet without `network`; localhost stays reachable for emulators. With `network`, everything.
    macOS has no namespaces: the command still sees the list of processes and reads what the user can read."""
    def q(p):
        return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'
    def subpaths(ps):
        return " ".join(f"(subpath {q(Path(p).expanduser().resolve())})" for p in ps)
    rules = ["(version 1)", "(allow default)", "(deny file-write*)",
             f'(allow file-write* {subpaths(writable)} (literal "/dev/null") (regex #"^/dev/(tty|fd/|dtrace)"))']
    if protect:
        rules.append(f"(deny file-write* {subpaths(protect)})")
    if own:
        rules.append(f"(allow file-write* {subpaths(own)})")
    rules += ["(deny signal)", "(allow signal (target same-sandbox))", "(deny network-outbound (remote unix-socket))",
              "(allow network-outbound " + " ".join(f"(remote unix-socket (path-literal {q(x)}))"
                                                    for x in MAC_SYSTEM_SOCKETS) + ")"]
    if own:
        rules.append("(allow network-outbound " + " ".join(
            f"(remote unix-socket (subpath {q(Path(p).expanduser().resolve())}))" for p in own) + ")")
    if not network:
        rules += ["(deny network-outbound (remote ip))", '(allow network-outbound (remote ip "localhost:*"))']
    return "\n".join(rules)


def user_dirs():
    """This user's own temp and cache folders (/var/folders/.../T and C). Java and compilers write there whatever
    TMPDIR says; unlike /private/tmp, no other user shares them."""
    found = []
    for name in ("DARWIN_USER_TEMP_DIR", "DARWIN_USER_CACHE_DIR"):
        r = subprocess.run(["getconf", name], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0 and r.stdout.strip():
            found.append(r.stdout.strip())
    return found


def sandbox_writable(meta, extra):
    """What the macOS sandbox lets a command write besides its copy and private temp folder: the user's temp and cache
    folders (Java and some compilers write there whatever TMPDIR says), unless the profile says
    `sandbox_user_dirs: false`, and `sandbox_write_paths`."""
    return [*(user_dirs() if meta.get("sandbox_user_dirs", True) is not False else []), *extra]


AGENT_FILES = ("AGENTS.md", "CLAUDE.md", ".claude", ".codex", ".agent-kit")


AGENT_PROBES = {"**/AGENTS.md": ["AGENTS.md", "app/AGENTS.md", "app/lib/AGENTS.md"],
                "**/CLAUDE.md": ["CLAUDE.md", "app/CLAUDE.md"],
                "**/.claude": [".claude/settings.json", "app/.claude/settings.json"],
                "**/.codex": [".codex/config.toml", "app/.codex/config.toml"],
                "**/.agent-kit": [".agent-kit/project.md", "app/.agent-kit/project.md"]}


def _docker_rx(pattern):
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def docker_excluded(path, lines):
    """Whether Docker leaves `path` (relative to the build context) out, by the .dockerignore rules: the last matching
    line wins, `!` brings a path back, and a line that matches a folder covers what is inside it."""
    rules = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        line = line[1:].strip() if neg else line
        line = line.strip("/")
        if line:
            rules.append((neg, _docker_rx(line)))
    parts = path.split("/")
    prefixes = ["/".join(parts[:k]) for k in range(1, len(parts) + 1)]
    out = False
    for neg, rx in rules:
        if any(rx.match(c) for c in prefixes):
            out = not neg
    return out


def ignored_entries(root):
    """What git ignores, as files and collapsed folders (`dir/`): Docker sends them all the same."""
    raw = git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", cwd=root, strip=False,
              check=False)
    return [e for e in raw.split("\0") if e]


def files_inside(root, folders, limit=20000):
    """(files under the ignored `folders`, [folders too big to list])."""
    out, cut, count = [], [], 0
    for entry in folders:
        for dirpath, dirs, files in os.walk(Path(root) / entry):
            dirs[:] = [d for d in dirs if d != ".git"]
            count += len(files) + len(dirs)
            if count > limit:
                cut.append(entry)
                break
            rel = Path(dirpath).relative_to(root).as_posix()
            out += [f"{rel}/{f}" for f in files]
    return out, cut


def dockerignore_gaps(root):
    """(Dockerfiles found, [(the ignore file that applies, [what it lets into the image])]). Dockerfiles are the ones git
    tracks and the untracked ones it does not ignore. For each, Docker reads `<Dockerfile>.dockerignore` next to it
    when there is one, otherwise the context's `.dockerignore` (taken here as the Dockerfile's folder, then the
    repository root). Agent instructions must stay out at every depth."""
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=root, strip=False, check=False)
    ignored = ignored_entries(root)
    docker = sorted(f for f in listed.split("\0") if f and not f.endswith(".dockerignore") and (
        Path(f).name == "Dockerfile" or Path(f).name.startswith("Dockerfile.") or f.endswith(".Dockerfile")))
    out, seen = [], set()
    for f in docker:
        folder = Path(root) / Path(f).parent
        specific = folder / (Path(f).name + ".dockerignore")
        ign = specific if specific.exists() else folder / ".dockerignore" if (folder / ".dockerignore").exists() \
            else Path(root) / ".dockerignore"
        own = folder / ".dockerignore"
        if ign.parent != folder and own not in seen:
            # built from its own folder (`docker build services/api`, compose `build: ./services/api`), Docker reads
            # only that folder's .dockerignore, which is missing: a gap where agent files sit in that folder
            mine = Path(f).parent.as_posix() + "/"
            present = [k for k in AGENT_PROBES if any(g.startswith(mine) and k[3:] in Path(g).parts for g in listed.split("\0") if g)]
            if present:
                seen.add(own)
                out.append((own, present))
        if ign in seen:
            continue
        seen.add(ign)
        try:
            lines = ign.read_text(errors="replace").splitlines()
        except OSError:
            lines = []
        # the fixed probes, and the same files in every folder of the build context: an allow-list (`*`, then `!src`)
        # brings back only the folders it names
        base = ign.parent.relative_to(root).as_posix() if ign.parent != Path(root) else ""
        inside = [f[len(base) + 1:] if base else f for f in listed.split("\0") if f and (not base or f.startswith(base + "/"))]
        folders = sorted({str(Path(f).parent) for f in inside if "/" in f})[:2000]
        missing = [k for k, probes in AGENT_PROBES.items()
                   if not all(docker_excluded(x, lines) for x in probes + [f"{d}/{probes[0]}" for d in folders])]
        # and the agent files that are really there, git-ignored ones included (Docker sends them): a rule for one file
        # (`.agent-kit/project.md`) passes the probe while the folder's other files (guard.json) still go in
        names = {k: k[3:] for k in AGENT_PROBES}
        mine = [f[len(base) + 1:] if base else f for f in ignored if not base or f.startswith(base + "/")]
        sent = [d for d in mine if d.endswith("/") and not docker_excluded(d.rstrip("/"), lines)]
        walked, cut = files_inside(ign.parent, sent)
        present = inside + [f for f in mine if not f.endswith("/")] + [d.rstrip("/") for d in mine if d.endswith("/")] + walked
        real = [f for f in present if any(names[k] in Path(f).parts for k in AGENT_PROBES if k not in missing)]
        missing += [f for f in real if not docker_excluded(f, lines)][:20]
        if cut:
            missing.append(f"(not checked inside {', '.join(cut[:3])}: too many files)")
        if missing:
            out.append((ign, missing))
    return docker, out


ALIAS_TYPES = {"nullfs", "bindfs", "macfuse", "osxfuse", "fuse", "fuse-t", "fusefs", "fuse.bindfs"}


def _inside(path, folder):
    folder = folder.rstrip("/") or "/"
    return path == folder or folder == "/" or path.startswith(folder + "/")


def aliased_mounts(checkout, mountinfo=None, mount_output=None):
    """Mount points that expose the checkout (or a folder holding it) under another path, where a sandbox that keeps
    the checkout read-only by its path may still let a command write it. Linux: bind mounts of the same filesystem
    (/proc/self/mountinfo). macOS: nullfs, bindfs and FUSE mounts (`mount`); a FUSE mount whose source is not a path
    is listed too, since it cannot be ruled out. None when the mount table cannot be read."""
    checkout = os.path.realpath(checkout) if mountinfo is None and mount_output is None else checkout
    if mountinfo is None and mount_output is None:
        if sys.platform.startswith("linux"):
            try:
                mountinfo = Path("/proc/self/mountinfo").read_text()
            except OSError:
                return None                         # unknown, not clean
        else:
            try:
                r = subprocess.run(["mount"], capture_output=True, text=True)
            except OSError:
                return None
            if r.returncode != 0:
                return None
            mount_output = r.stdout
    found = []
    if mountinfo is not None:
        unesc = lambda s: re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1), 8)), s)     # noqa: E731
        entries = []
        for line in mountinfo.splitlines():
            left, _, right = line.partition(" - ")
            f, r = left.split(), right.split()
            if len(f) >= 5 and r:
                entries.append({"dev": f[2], "root": unesc(f[3]), "point": unesc(f[4])})
        hosts = [e for e in entries if _inside(checkout, e["point"])]
        if not hosts:
            return []
        host = max(hosts, key=lambda e: len(e["point"]))
        rel = checkout[len(host["point"].rstrip("/")):].lstrip("/")
        in_fs = os.path.join(host["root"], rel) if rel else host["root"]
        for e in entries:
            if e is host or e["dev"] != host["dev"] or _inside(e["point"], checkout):
                continue
            if _inside(in_fs, e["root"]) or _inside(e["root"], in_fs):
                found.append(e["point"])
    else:
        for line in (mount_output or "").splitlines():
            m = re.match(r"^(.*) on (.*) \(([^,)]+)", line)
            if not m or m.group(3).strip() not in ALIAS_TYPES:
                continue
            source, point = m.group(1), m.group(2)
            if _inside(point, checkout):
                continue
            if not source.startswith("/") or _inside(checkout, source) or _inside(source, checkout):
                found.append(point)
    return sorted(set(found))


# Variables that point a program at a service of the user's session (an agent, a bus, a daemon). Removed, since the
# command may not reach those services.
SESSION_ENV = ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "DOCKER_HOST",
               "GPG_AGENT_INFO", "GNOME_KEYRING_CONTROL", "WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY", "TMUX", "STY",
               "KITTY_LISTEN_ON", "I3SOCK", "SWAYSOCK")
SOCKET_SCAN = (("~", 4), ("/var", 5), ("/opt", 3), ("/srv", 3))     # (folder, levels below it)
MOUNTED_SCAN = 6                # levels searched in the checkout and in each folder the profile makes writable
# Folders the search does not enter, wherever they are: dependency trees with very many files. A socket file inside
# one stays reachable, and the README says so. `.git` is searched: git keeps one there (fsmonitor--daemon.ipc).
SCAN_SKIP = {"node_modules", "site-packages", "__pycache__"}


def reachable_sockets(roots=SOCKET_SCAN):
    """Unix socket files this user can reach under the scanned folders. A read-only mount does not stop a program
    from connecting to a socket, and the service behind it (a container daemon, an agent) acts outside the sandbox.
    A folder the user cannot enter is skipped: a socket in it cannot be connected to either."""
    found = []

    def walk(folder, levels):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISSOCK(st.st_mode):
                found.append(e.path)
            elif stat.S_ISDIR(st.st_mode) and levels > 1 and e.name not in SCAN_SKIP:
                walk(e.path, levels - 1)
    for root, levels in roots:
        walk(os.path.expanduser(root), levels)
    return sorted(set(found))


def bwrap_args(writable, network, protect=(), own=(), private=None, chdir=None, sockets=()):
    """bubblewrap arguments with the meaning of sandbox_profile, plus what Linux needs; a later mount covers an
    earlier one.

    - Own namespaces for processes, IPC and host name (`--unshare-all`): `/proc` shows only the command's processes,
      so it can neither see nor signal the host's. The network is shared only with `network`; without it the command
      has no internet and a loopback of its own (abstract sockets included).
    - The file system is read-only. `/run` (session and service sockets: D-Bus, container daemons, agents) and
      `/var/tmp` are empty, and `/tmp` is the command's private temp folder: programs that ignore TMPDIR, such as
      Java, write to `/tmp`, and other users share the real one.
    - Then `writable`, then `protect` read-only again, then `own` writable.
    - `sockets`: socket files that existed before the run are covered with /dev/null, so a connect fails. They come
      after every folder mount, because mounting a folder again shows the sockets inside it again."""
    def real(ps):
        return [str(Path(p).expanduser().resolve()) for p in ps if Path(p).expanduser().exists()]
    args = ["bwrap", "--unshare-all", *(["--share-net"] if network else []), "--ro-bind", "/", "/",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run", "--tmpfs", "/var/tmp"]
    if private:
        args += ["--bind", str(private), "/tmp"]
    for p in real(writable):
        args += ["--bind", p, p]
    for p in real(protect):
        args += ["--ro-bind", p, p]
    for p in real(own):
        args += ["--bind", p, p]
    for sock in sockets:             # last: a folder mounted above would show its own sockets again
        args += ["--ro-bind", "/dev/null", str(sock)]
    if network:                      # the resolver file often lives in /run, which is hidden above
        resolv = Path("/etc/resolv.conf").resolve()
        if resolv.is_file() and str(resolv).startswith("/run/"):
            args += ["--ro-bind", str(resolv), str(resolv)]
    if chdir:
        args += ["--chdir", str(Path(chdir).resolve())]
    return [*args, "--new-session", "--die-with-parent", "--"]


BWRAP_BLOCKED = ("setting up uid map", "No permissions to create new namespace", "Creating new namespace failed",
                 "Failed RTM_NEWADDR")


def isolation_problem():
    """"" when commands can be isolated here, otherwise what is missing, in words the user can act on."""
    if sys.platform == "darwin":
        return "" if shutil.which("sandbox-exec") else "`sandbox-exec` not found"
    if sys.platform != "linux":
        return f"no isolation for this system ({sys.platform})"
    if not shutil.which("bwrap"):
        return "bubblewrap is not installed (Debian/Ubuntu: `sudo apt install bubblewrap`)"
    r = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode == 0:
        return ""
    if any(x in r.stderr for x in BWRAP_BLOCKED):
        return ("bubblewrap is installed but this system does not let it create a user namespace (Ubuntu 23.10 and "
                "later restrict that through AppArmor). Allow it for bwrap with an AppArmor profile; the kit's README "
                "has the steps (Linux)")
    return f"bubblewrap does not work here: {r.stderr.strip().splitlines()[-1:] or ['no message']}"


# The first line the command's own shell runs, inside the sandbox: it leaves a mark that the shell which interprets
# the command started. A helper that wrote the mark and then started that shell would mark runs where it never did.
# An outer sh checks that the command's shell is there, writes the mark and becomes that shell, which gets the command
# exactly as written
STARTED = ('[ -x "$(command -v "$1")" ] || exit 125; printf started > "$AGENT_KIT_STARTED" || exit 125; '
           'unset AGENT_KIT_STARTED; exec "$@"')
# For a step (an argument list, no shell): the sandbox started once this sh runs; a program that is not there is the
# step's own failure (127), which no test result can come from
STARTED_ARGV = 'printf started > "$AGENT_KIT_STARTED" || exit 125; unset AGENT_KIT_STARTED; exec "$@"'


def run_isolated(cmd, cwd, meta, timeout, env=None, protect=(), private=None, workdir=None, extra_own=()):
    """Runs a command from the profile or from the author (setup, tests) with the same limits as the verifier:
    writes only inside `cwd`, a temp folder of its own (TMPDIR), and `sandbox_write_paths`; never inside `protect`
    (the user's checkout, with the run's state), even when a writable folder contains it; no internet unless
    verifier_network. macOS: sandbox-exec, this user's temp and cache folders stay writable, localhost stays
    reachable. Linux: bubblewrap (see bwrap_args). `isolate_commands: false` turns it off. The setup command also gets
    AGENT_KIT_SOURCE_ROOT, the user's checkout, to copy local caches from (read-only).

    Returns (exit code, output) of the command itself. When the sandbox could not start the command, this stops the
    script instead: that is never reported as the command failing (a red test, a failed setup). The two are told
    apart by a mark the command's own shell writes when it starts, never by words in the output.

    `cmd` is a shell line (setup) or an argument list (a test step, run without a shell). `private` is the phase's
    temp folder, shared by the calls of one phase and kept; without it each call gets its own. `workdir` is the
    writable copy when `cwd` is a folder inside it."""
    argv_mode = isinstance(cmd, (list, tuple))
    if not meta.get("isolate_commands", True):
        if private:
            env = {**(env if env is not None else os.environ), "TMPDIR": f"{private}/", "TMP": str(private),
                   "TEMP": str(private)}
        return run_argv(list(cmd), cwd, timeout, env=env) if argv_mode else run_shell(cmd, cwd, timeout, env=env)
    problem = isolation_problem()
    if problem:
        die(f"cannot isolate commands: {problem}. To run setup and tests without isolation, set "
            "`isolate_commands: false` in .agent-kit/project.md.")
    extra = meta.get("sandbox_write_paths", [])
    for w in extra:
        problem = shared_temp_problem(w)
        if problem:
            die(problem + ".")
    keep = private is not None
    private = Path(private) if keep else Path(tempfile.mkdtemp(prefix="agent-kit-tmp-"))
    control = Path(tempfile.mkdtemp(prefix="agent-kit-run-"))
    mark = control / "started"
    try:
        env = {**(env or os.environ), "TMPDIR": f"{private}/", "TMP": str(private), "TEMP": str(private)}
        own = [workdir or cwd, private, control, *extra_own]
        env = {k: v for k, v in env.items() if k not in SESSION_ENV}
        if sys.platform == "darwin":
            profile = sandbox_profile(sandbox_writable(meta, extra), meta.get("verifier_network"), protect=protect, own=own)
            wrapper = ["sandbox-exec", "-p", profile]
        else:
            mounted = [(str(Path(x).expanduser().resolve()), MOUNTED_SCAN) for x in (*extra, *protect, workdir or cwd)]
            wrapper = bwrap_args(extra, meta.get("verifier_network"), protect=protect, own=own, private=private,
                                 chdir=cwd, sockets=reachable_sockets((*SOCKET_SCAN, *mounted)))
        env["AGENT_KIT_STARTED"] = str(mark)
        start = [STARTED_ARGV, "agent-kit", *cmd] if argv_mode else [STARTED, "agent-kit", *shell_argv(cmd)]
        code, out = run_argv([*wrapper, "/bin/sh", "-c", *start], cwd, timeout, env=env)
        started = mark.exists()
    finally:
        if not keep:
            shutil.rmtree(private, ignore_errors=True)
        shutil.rmtree(control, ignore_errors=True)
    if not started:
        die(f"the sandbox did not start the command (exit {code}), so nothing ran and this is not a result of the "
            f"command:\n{out}\nIf this script is running inside another sandbox (the Codex or Claude Code sandboxed "
            "shell), run it outside (escalated), as the skill says; the verifier call needs that anyway.")
    return code, out


# ------------------------------------------------------------------------------------------------- other vendor
def verifier_logged_in(verifier):
    """(ok, detail) from the CLI's own status command. It reads stored credentials; only live_ping proves they work."""
    if not shutil.which(verifier):
        return False, f"`{verifier}` is not on PATH"
    cmd = ["codex", "login", "status"] if verifier == "codex" else ["claude", "auth", "status"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, f"`{' '.join(cmd)}` did not answer in 60 s"
    if verifier == "claude":
        try:
            ok = bool(json.loads(r.stdout).get("loggedIn"))
        except ValueError:
            ok = False
        return ok, "logged in" if ok else "not logged in: run `claude auth login`"
    ok = r.returncode == 0 and "logged in" in (r.stdout + r.stderr).lower()
    return ok, (r.stdout.strip() or r.stderr.strip())[:120] if ok else "not logged in: run `codex login`"


def require_verifier(verifier, host, doctor_hint):
    ok, detail = verifier_logged_in(verifier)
    if not ok:
        die(f"the verifier ({verifier}) cannot run: {detail}. Run `{doctor_hint} --host {host}` for details.")


def live_ping(verifier):
    """The smallest real call to the verifier: proves the login works (a revoked token passes the status check)."""
    prompt = "Reply with the single word OK."
    with tempfile.TemporaryDirectory(prefix="agent-kit-ping-") as tmp:
        if verifier == "codex":
            cmd = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only",
                   "-c", 'model_reasoning_effort="low"', "--disable", "apps", prompt]
            env = None
        else:
            cmd = ["claude", "-p", "--model", "claude-haiku-5-5", "--tools", "", "--strict-mcp-config",
                   "--no-session-persistence", "--setting-sources", "user", prompt]
            env = clean_env()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, cwd=tmp, env=env,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return False, "no answer in 180 s"
    if r.returncode == 0 and "OK" in r.stdout:
        return True, "answered"
    return False, (r.stderr.strip() or r.stdout.strip())[-200:] or f"exit {r.returncode}"


CLAUDE_VERIFIER_MODEL = "claude-opus-5-5"


def verifier_model(verifier):
    """The model a verifier run asks for: the one this script passes to `claude`, or "default" for Codex, whose own
    configuration chooses it."""
    return os.environ.get("AGENT_KIT_CLAUDE_MODEL", CLAUDE_VERIFIER_MODEL) if verifier == "claude" else "default"


def run_prints(shadow, a, b):
    """Line prints of what changed between two snapshots (see ledger.py); the kit's own folder is left out."""
    import ledger
    paths = [p for p in shadow.names(a, b) if not p.startswith(".agent-kit/")]
    return ledger.prints_of(paths, lambda p: shadow.blob(a, p), lambda p: shadow.blob(b, p))


def ledger_record(root, run_dir, kind, st, extra=None, prints=None):
    """Writes the run's current state to .agent-kit/ledger. The ledger is a record, not part of the result: when it
    cannot be written the flow goes on and says so."""
    import ledger
    try:
        ok = ledger.record_run(root, run_dir, kind, st, extra, prints)
    except (OSError, ValueError) as e:
        ok = False
        warn(f"ledger: {e}")
    if not ok:
        warn(f"could not write .agent-kit/ledger ({ledger.LAST_ERROR or 'unknown reason'}): this run will be missing "
             "from `kit scorecard` (the run itself is unaffected)")
    return ok


def clean_env():
    """The environment for a `claude` child process: no API key, so it uses the plan login and bills nothing."""
    return {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}


class VerifierFailure(Exception):
    """The verifier gave no usable report. `kind`: timeout, logged-out, cli-exit or no-report (an infrastructure
    failure, counted apart from verdicts); `detail`: a short fact for the ledger (an exit code, a missing field), never
    text from the CLI, which can quote commands or code."""
    def __init__(self, kind, message, detail=""):
        super().__init__(message)
        self.kind, self.detail = kind, detail


def schema_problems(value, schema, path="report"):
    """Where `value` breaks the required fields, types and allowed values of a verify schema (the subset the kit's
    schemas use; a field the schema does not name is ignored, never read)."""
    kind = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int}
    if kind in types and (not isinstance(value, types[kind]) or kind == "integer" and isinstance(value, bool)):
        return [f"{path} is not {kind}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path} is {json.dumps(value)[:40]}, not one of {', '.join(map(str, schema['enum']))}"]
    if kind == "object":
        out = [f"{path}.{k} is missing" for k in schema.get("required", []) if k not in value]
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                out += schema_problems(value[k], sub, f"{path}.{k}")
        return out
    if kind == "array" and isinstance(schema.get("items"), dict):
        return [p for n, x in enumerate(value) for p in schema_problems(x, schema["items"], f"{path}[{n}]")]
    return []


def checked_report(report, schema, who):
    problems = schema_problems(report, schema)
    if problems:
        raise VerifierFailure("no-report", f"{who} gave a report without its required fields: {'; '.join(problems[:5])}",
                              f"report: {problems[0]}"[:120])
    return report


LOGIN_WORDS = re.compile(r"log ?in|logged out|not authenticated|unauthori[sz]ed|auth(entication)? (failed|required)", re.I)


def verifier_failed(root, run_dir, kind, st, failure, message, detail=""):
    """Records an infrastructure failure of the verifier in the ledger (the round and the status stay as they were,
    so the next `verify` simply tries again), then stops with the message. The ledger gets the kind and a short fact
    (`detail`), never the message, which quotes the CLI's own output."""
    ledger_record(root, run_dir, kind, st, {"failure": failure, **({"failure_detail": detail} if detail else {})})
    die(message)


def run_verifier(verifier, wt, prompt, schema, meta, out_dir, timeout):
    """Runs the other vendor in `wt` with tools on, sandboxed to that copy, and returns its JSON report.
    Codex: workspace-write sandbox, connectors and browser off. Claude: Bash sandbox (fails if unavailable),
    dontAsk mode, no web tools, no MCP, no commit or push, plan login."""
    log = out_dir / "verifier.log"
    if verifier == "codex":
        schema_file, last = out_dir / "verify-schema.json", out_dir / "verify-last.json"
        schema_file.write_text(json.dumps(schema))
        last.unlink(missing_ok=True)                 # never read the previous round's report as this one
        cmd = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-C", str(wt), "--sandbox",
               "workspace-write", "-c", 'model_reasoning_effort="high"', "--output-schema", str(schema_file),
               "-o", str(last), "--json"]
        if meta["verifier_network"]:
            cmd += ["-c", "sandbox_workspace_write.network_access=true"]
        for feat in CODEX_DISABLE:
            cmd += ["--disable", feat]
        cmd.append("-")
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        log.write_text(r.stdout[-200000:] + "\n--- stderr ---\n" + r.stderr[-20000:])
        if r.returncode != 0:
            raise VerifierFailure("logged-out" if LOGIN_WORDS.search(r.stderr) else "cli-exit",
                                  f"codex exited {r.returncode}: {r.stderr.strip()[-400:]}", f"exit {r.returncode}")
        try:
            report = json.loads(last.read_text())
        except (OSError, ValueError) as e:
            raise VerifierFailure("no-report", f"codex gave no valid JSON report: {e}", "no JSON") from e
        return checked_report(report, schema, "codex")
    settings = {"sandbox": {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                            "network": {"allowedDomains": meta["verifier_domains"]}}}
    cmd = ["claude", "-p", "--model", verifier_model("claude"),
           "--effort", "high", "--permission-mode", "dontAsk", "--allowedTools", "Read,Grep,Glob,Bash,Write,Edit",
           "--disallowedTools", "WebFetch,WebSearch,Bash(git push *),Bash(git commit *)",
           "--strict-mcp-config", "--setting-sources", "user", "--no-session-persistence",
           "--settings", json.dumps(settings), "--output-format", "json", "--json-schema", json.dumps(schema)]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=wt, env=clean_env())
    log.write_text(r.stdout[-200000:] + "\n--- stderr ---\n" + r.stderr[-20000:])
    if r.returncode != 0:                          # an error exit is never a verdict, even with a report printed
        kind = "logged-out" if LOGIN_WORDS.search(r.stderr + r.stdout[-2000:]) else "cli-exit"
        raise VerifierFailure(kind, f"claude exited {r.returncode}: {r.stderr.strip()[-400:]}", f"exit {r.returncode}")
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise VerifierFailure("no-report", f"claude printed no JSON: {r.stderr.strip()[-400:]}", "no JSON")
    if not isinstance(out, dict) or out.get("is_error") or not out.get("structured_output"):
        result = str(out.get("result") if isinstance(out, dict) else out)
        kind = "logged-out" if LOGIN_WORDS.search(result) else "no-report"
        raise VerifierFailure(kind, f"claude gave no valid JSON report: {result[:400]}", "no structured output")
    return checked_report(out["structured_output"], schema, "claude")


def copy_writing_rules(skills_dir, dest):
    """Gives the verifier the kit's writing rules (unslop), when the skill is installed."""
    unslop = skills_dir / "unslop"
    if unslop.is_dir():
        shutil.copyfile(unslop / "SKILL.md", dest / "unslop.md")
        shutil.copyfile(unslop / "patterns.md", dest / "unslop-patterns.md")


def cell(s):
    return str(s).replace("|", "\\|").replace("\n", " ")
