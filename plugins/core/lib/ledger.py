"""The local record of what the kit's flows did in a repository: `.agent-kit/ledger/`.

A run folder is large and `runs --delete` removes it; the ledger is what stays. It holds
  runs.jsonl          one JSON line per run update (start, every verify); the last line of a run is its state
  lines/<run>.json    hashes of the lines a run added and removed, per file; never the text itself
The folder ignores itself through its own .gitignore, like `.agent-kit/runs/`. Nothing here is ever sent anywhere.
Writes never go through a link: a linked `ledger` or `lines` folder, or a linked file inside, is refused.

No import from xvendor: the command guard hook loads this module on every shell call and must stay cheap.
"""
import hashlib
import json
import os
import subprocess
import time
from collections import Counter
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent          # plugins/core, or the installed copy of it
LEDGER = Path(".agent-kit") / "ledger"
MIN_LINE = 8            # a shorter line ("}", "else:", "return") is in every file: matching it says nothing
MAX_PRINTS = 4000       # hashes kept per run; the file says when it was cut
MAX_FILE = 1_000_000    # bytes; a larger file is skipped
CANDIDATE = "command_guard_candidate.py"                 # a guard under trial is not part of the kit that decided
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
LAST_ERROR = ""         # why the last write was refused, for the caller's warning
# git only reads here: no index refresh (GIT_OPTIONAL_LOCKS) and no fetch of missing objects in a partial clone
READ_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_LAZY_FETCH": "1"}


# ---------------------------------------------------------------------------------------------------- kit version
def kit_version(with_git=True):
    """Which kit produced a record. `content` is a hash of the plugin's scripts and hooks.json: equal for a checkout
    and an identical installed copy, different as soon as one script changes. `commit` and `dirty` exist only when
    the plugin sits in a git checkout (with_git=False skips those two git calls: the hook path)."""
    files = sorted([*PLUGIN.glob("lib/*.py"), *PLUGIN.glob("skills/*/scripts/*.py"), PLUGIN / "hooks" / "hooks.json"])
    h = hashlib.sha256()
    for f in files:
        if f.name == CANDIDATE:
            continue
        try:
            data = f.read_bytes()
        except OSError:
            continue
        h.update(f.relative_to(PLUGIN).as_posix().encode() + b"\0" + hashlib.sha256(data).digest())
    out = {"content": h.hexdigest()[:12], "plugin_version": ""}
    try:
        out["plugin_version"] = str(json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text()).get("version", ""))
    except (OSError, ValueError):
        pass
    if with_git:
        def g(*args):
            try:
                r = subprocess.run(["git", "-C", str(PLUGIN), *args], capture_output=True, text=True, timeout=10,
                                   env=READ_ENV)
            except (OSError, subprocess.SubprocessError):
                return None
            return r.stdout.strip() if r.returncode == 0 else None
        top = g("rev-parse", "--show-toplevel")
        # only a checkout that really tracks the plugin: an installed copy that happens to sit inside some other
        # repository must not borrow that repository's commit
        if top and g("ls-files", "--error-unmatch", "hooks/hooks.json") is not None:
            commit = g("rev-parse", "HEAD")
            if commit:
                out["commit"] = commit[:12]
                out["dirty"] = bool(g("status", "--porcelain", "--", "."))
    return out


# ------------------------------------------------------------------------------------------------------ safe paths
def _pattern(line):
    """A .gitignore line as git reads it: the line end and the spaces after the pattern go; spaces before it stay
    (`  *` matches only names that start with two spaces)."""
    line = line.rstrip("\n")
    line = line[:-1] if line.endswith("\r") else line
    while line.endswith(" ") and not line.endswith("\\ "):
        line = line[:-1]
    return line


def _refuse(why):
    global LAST_ERROR
    LAST_ERROR = why
    return None


def _open_dir(root, create):
    """An fd on <root>/.agent-kit/ledger, opened one component at a time without following a link, or None when it
    is missing (and create is off), when `.agent-kit` or `ledger` is a link, or (create) when the folder's .gitignore
    does not ignore everything in it: git must never see the ledger. The .gitignore is written with the folder."""
    try:
        fd = os.open(root, os.O_RDONLY | DIRECTORY)
    except OSError as e:
        return _refuse(f"{root} cannot be opened ({e.strerror})")
    for part in LEDGER.parts:
        if create:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            except OSError as e:
                os.close(fd)
                return _refuse(f"cannot create {part} ({e.strerror})")
        try:
            nxt = os.open(part, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=fd)
        except OSError as e:
            os.close(fd)
            return _refuse(f"{part} is missing or is a link ({e.strerror})")
        os.close(fd)
        fd = nxt
    if not create:
        return fd
    try:
        try:
            g = os.open(".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o644, dir_fd=fd)
            with os.fdopen(g, "w") as f:
                f.write("*\n")
        except FileExistsError:
            pass
        g = os.open(".gitignore", os.O_RDONLY | NOFOLLOW, dir_fd=fd)
        with os.fdopen(g, "r", errors="replace", newline="") as f:
            lines = [_pattern(line) for line in f]
        ignores_all = "*" in lines and not any(line.startswith("!") for line in lines)   # "!runs.jsonl" would expose it
    except OSError as e:
        os.close(fd)
        return _refuse(f".agent-kit/ledger/.gitignore cannot be read ({e.strerror})")
    if not ignores_all:
        os.close(fd)
        return _refuse(".agent-kit/ledger/.gitignore does not ignore everything (a line `*` and no `!` line), so git "
                       "could track the ledger; nothing was written.")
    return fd


def append(root, name, row):
    """One JSON line at the end of <ledger>/<name>, in a single write. False when the ledger cannot be written
    (a link in the way, a read-only folder): the caller decides whether to say so; it never raises OSError."""
    try:
        fd = _open_dir(root, True)
        if fd is None:
            return False
        try:
            f = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | NOFOLLOW, 0o644, dir_fd=fd)
            try:
                os.write(f, (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
            finally:
                os.close(f)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def read_lines(root, name):
    """Every JSON line of <ledger>/<name>, in order; a broken line (a crash in the middle of a write) is skipped."""
    fd = _open_dir(root, False)
    if fd is None:
        return []
    out = []
    try:
        f = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=fd)
    except OSError:
        return []
    finally:
        os.close(fd)
    with os.fdopen(f, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def _lines_fd(fd, create):
    if create:
        try:
            os.mkdir("lines", dir_fd=fd)
        except FileExistsError:
            pass
    try:
        return os.open("lines", os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=fd)
    except OSError:
        return None


def _prints_name(run):
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in run) + ".json"


def write_prints(root, run, prints):
    """Replaces lines/<run>.json (a temp file in the same folder, then a rename). False when it cannot be written."""
    try:
        fd = _open_dir(root, True)
        if fd is None:
            return False
        try:
            lfd = _lines_fd(fd, True)
            if lfd is None:
                return False
            try:
                name, tmp = _prints_name(run), f".{_prints_name(run)}.{os.getpid()}.tmp"
                f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o644, dir_fd=lfd)
                with os.fdopen(f, "w") as fh:
                    json.dump(prints, fh, separators=(",", ":"))
                os.replace(tmp, name, src_dir_fd=lfd, dst_dir_fd=lfd)
            finally:
                os.close(lfd)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def read_prints(root, run):
    fd = _open_dir(root, False)
    if fd is None:
        return None
    try:
        lfd = _lines_fd(fd, False)
        if lfd is None:
            return None
        try:
            f = os.open(_prints_name(run), os.O_RDONLY | NOFOLLOW, dir_fd=lfd)
        except OSError:
            return None
        finally:
            os.close(lfd)
    finally:
        os.close(fd)
    try:
        with os.fdopen(f, "r") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("files"), dict) else None


# ----------------------------------------------------------------------------------------------------- line prints
def line_hash(line):
    """The print of one line of a file (bytes): its text without the surrounding blanks, hashed. None for a line
    shorter than MIN_LINE characters (not bytes: "çãõé" is four). Indentation is left out so that re-indenting a block
    is not a rewrite."""
    s = line.strip()
    if len(s.decode("utf-8", "replace")) < MIN_LINE:
        return None
    return hashlib.sha1(s).hexdigest()[:12]


def hashes_of(data):
    """Multiset of the prints of a file's lines: empty for a missing file (b""), None when the content is unknown to
    this comparison (not read, binary, or larger than MAX_FILE)."""
    if data is None or len(data) > MAX_FILE or b"\0" in data[:8000]:
        return None
    return Counter(h for h in map(line_hash, data.split(b"\n")) if h)


def changed_prints(old, new):
    """(added, removed) between two versions of one file, as sorted lists of prints, or None when either side is
    unknown: a file that grew past the size limit has not lost its lines. A line that only moved inside the file is
    in neither."""
    a, b = hashes_of(old), hashes_of(new)
    if a is None or b is None:
        return None
    return sorted((b - a).keys()), sorted((a - b).keys())


def prints_of(paths, read_old, read_new):
    """The line prints of a change: {"files": {path: {"added": [...], "removed": [...]}}, "cut": bool}.
    read_old(path) and read_new(path) return the file's bytes on each side (b"" when it is not there)."""
    files, n, cut = {}, 0, False
    for p in paths:
        change = changed_prints(read_old(p), read_new(p))
        if change is None:
            continue
        added, removed = change
        if not added and not removed:
            continue
        room = MAX_PRINTS - n
        if room <= 0:
            cut = True
            break
        if len(added) + len(removed) > room:
            cut = True
            added = added[:room]
            removed = removed[:max(0, room - len(added))]
        n += len(added) + len(removed)
        files[p] = {"added": added, "removed": removed}
    return {"files": files, "cut": cut}


# -------------------------------------------------------------------------------------------------------- run rows
def record_run(root, run_dir, kind, st, extra=None, prints=None):
    """Appends the current state of a run to runs.jsonl and, when given, replaces its line prints.
    Returns False when the ledger could not be written; the run itself is not affected."""
    now = time.time()
    row = {"v": 1, "run": Path(run_dir).name, "kind": kind, "host": st.get("host", ""), "verifier": st.get("verifier", ""),
           "verifier_model": st.get("verifier_model", ""), "kit": st.get("kit") or {}, "session": st.get("session", ""),
           "status": st.get("status", ""), "round": st.get("round", 0), "created": st.get("created", ""),
           "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "updated_ts": round(now, 3),
           "rounds": st.get("history", [])}
    row.update(extra or {})
    ok = append(root, "runs.jsonl", row)
    if ok and prints is not None:
        ok = write_prints(root, row["run"], {"run": row["run"], **prints})
    return ok


def read_runs(root):
    """{run name: its last row}, in the order the runs first appeared."""
    out = {}
    for row in read_lines(root, "runs.jsonl"):
        if isinstance(row.get("run"), str):
            row["first_ts"] = out[row["run"]].get("first_ts") if row["run"] in out else row.get("updated_ts", 0)
            out[row["run"]] = row
    return out
