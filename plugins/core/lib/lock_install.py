#!/usr/bin/env python3
"""agent-kit lock installer: the only code of the kit that runs as root. Standard library only, no import of the kit.

It is never run from the kit's checkout. `kit lock plan` puts it in a bundle with the files to install; the root
command copies the bundle into a folder only root can write, checks its SHA-256 with a system tool, extracts it, and
runs this file from there:

    install.py install SHA256   install the bundle this file sits in (bundle.json, payload/); SHA256 is the bundle's
                                hash, already checked by the root command, recorded in the manifest
    lock_admin.py remove        the installed copy (<lock>/bin/lock_admin.py): remove what the manifest lists

One install or removal runs at a time: both hold a lock on <lock>.lock (an empty file only root can open, which stays
after a removal) from before they read the manifest until they end. A second one waits a little, then refuses.

Rules, in the order install applies them, before its first write:
- The bundle was planned against the manifest that is there now (its hash is in bundle.json), or it is finishing its
  own interrupted install. Otherwise "plan again": an older plan must not drop what a newer install locked.
- Each target path is resolved; a link on the way is followed only when root owns it (/etc on macOS), and every folder
  on the way must be a real folder that only root can write.
- A target that exists is the kit's only when a manifest lists it with that content; anything else stops the install.
  The same holds for a file this bundle would remove: one edited after install stops it, so it is never left behind.
Then: the manifest first (state "installing", the hashes each file may have), the code and policies, the hook
settings, the removal of every file an earlier manifest listed that the bundle does not have, the manifest last
(state "installed").

AGENT_KIT_LOCK_ROOT=<dir> puts every system path under <dir> for a user who is not root (the kit's tests); as root it
is ignored.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
LOCK_HOME = HOME = {"darwin": "/Library/AgentKit"}.get(sys.platform, "/opt/agent-kit")
LOCK_FILES = [LOCK_HOME + "/core/skills/command-guard/scripts/command_guard.py", LOCK_HOME + "/core/lib/hooklog.py",
              LOCK_HOME + "/core/lib/ledger.py", LOCK_HOME + "/bin/lock_admin.py",
              ("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")
              + "/managed-settings.d/50-agent-kit.json", "/etc/codex/hooks.json", "/etc/codex/requirements.toml"]
ADMIN = HOME + "/bin/lock_admin.py"
POLICIES = HOME + "/policies/"
MANIFEST = HOME + "/MANIFEST.json"
CODE = ["skills/command-guard/scripts/command_guard.py", "lib/hooklog.py", "lib/ledger.py"]   # relative to core
KIT_FILES = [t for t in LOCK_FILES if t.startswith(HOME + "/")]
SETTINGS = [t for t in LOCK_FILES if t not in KIT_FILES]          # Claude Code, Codex hooks, Codex requirements
LOCK_WAIT = 10                                             # seconds


class Stop(Exception):
    pass


def prefix():
    p = os.environ.get("AGENT_KIT_LOCK_ROOT")
    return p if p and os.geteuid() != 0 else ""


def testing():
    return bool(prefix())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def who():
    if testing():
        return os.getuid(), os.environ.get("USER", "")
    if os.geteuid() != 0 or not os.environ.get("SUDO_UID"):
        raise Stop("this runs only as root through sudo")
    reach = within_reach(sys.executable)
    if reach:
        raise Stop(f"this Python ({sys.executable}) can be replaced by someone other than root, so nothing was done. "
                   "`kit lock` prints a command with one that cannot:\n  " + "\n  ".join(reach))
    return int(os.environ["SUDO_UID"]), os.environ.get("SUDO_USER", "")


def resolve(logical):
    """The real path of a logical system path. Each existing component is checked: a link is followed only when root
    owns it (in tests, a link that stays under the test root), and a component that is not a folder stops."""
    parts = Path(logical).parts[1:]
    cur = Path(prefix() or "/")
    for k, part in enumerate(parts):
        nxt = cur / part
        if not os.path.lexists(nxt):
            return cur.joinpath(*parts[k:])
        st = os.lstat(nxt)
        if k == len(parts) - 1:
            return nxt                                     # the file itself is never followed: a link there is "other"
        if stat.S_ISLNK(st.st_mode):
            if not testing() and st.st_uid != 0:
                raise Stop(f"{nxt} is a link that root does not own; nothing was written")
            nxt = Path(os.path.realpath(nxt))
            if testing() and not str(nxt).startswith(os.path.realpath(prefix())):
                raise Stop(f"{nxt} leaves the test root")
        elif not stat.S_ISDIR(st.st_mode):
            raise Stop(f"{nxt} is in the way: it is not a folder; nothing was written")
        cur = nxt
    return cur


@contextlib.contextmanager
def only_one():
    """Holds the lock that install and remove share. The file is never deleted: deleting a lock file lets a third
    process lock a new one while a second still waits on the old. Yields the folders made for it."""
    path, made = resolve(HOME + ".lock"), []
    make_dirs(path.parent, made)
    if not testing() and unsafe(path.parent):
        raise Stop("someone other than root can write these folders, so nothing there would be locked; nothing was "
                   "written:\n  " + "\n  ".join(unsafe(path.parent)))
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | NOFOLLOW, 0o600)
    except OSError as e:
        raise Stop(f"{path} cannot be opened ({e.strerror}); nothing was written") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (not testing() and st.st_uid != 0):
            raise Stop(f"{path} is not a root-owned regular file; nothing was written")
        wait = float(os.environ.get("AGENT_KIT_LOCK_WAIT") or LOCK_WAIT) if testing() else LOCK_WAIT
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Stop("another install or removal is running; nothing was written. Run this again when it "
                               "ends.") from None
                time.sleep(0.1)
        yield made
    finally:
        os.close(fd)                                       # closing it releases the lock


def manifest_path():
    return resolve(MANIFEST)


def read_manifest():
    """(manifest or None, its exact bytes or None)."""
    p = manifest_path()
    if not os.path.lexists(p):
        return None, None
    st = os.lstat(p)
    if not stat.S_ISREG(st.st_mode) or (not testing() and st.st_uid != 0):
        raise Stop(f"{p} is not a root-owned regular file: fix it by hand before going on")
    data = p.read_bytes()
    try:
        m = json.loads(data)
    except ValueError as e:
        raise Stop(f"{p} is damaged ({e}): `kit lock status` prints the way back") from e
    problem = manifest_problem(m)
    if problem:
        raise Stop(f"{p} cannot be trusted ({problem}): fix it by hand, or follow the way back that `kit lock status` "
                   "prints")
    return m, data


def manifest_problem(m):
    """Why a parsed lock manifest cannot be trusted, or "": every field has its type, it lists every file an install
    has (only a removal that did not finish may list fewer), and its policy files and repositories match one to one.
    command_guard.py and lock_install.py hold this same function, because each runs alone; a test compares them."""
    def text(x):
        return isinstance(x, str)

    def sha256(x):
        return text(x) and re.fullmatch(r"[0-9a-f]{64}", x) is not None

    def absolute(x):
        return text(x) and x.startswith("/")

    def owners(x):
        return isinstance(x, dict) and all(absolute(r) and text(n) and re.fullmatch(r"[A-Za-z0-9._-]+\.json", n)
                                           for r, n in x.items())

    if not isinstance(m, dict):
        return "it is not an object"
    state, files, repos = m.get("state"), m.get("files"), m.get("repos")
    if not text(state) or state not in ("installing", "installed", "remove-incomplete"):
        return f"unknown state {state!r}"
    if not isinstance(files, dict) or not isinstance(repos, dict):
        return "it lacks `files` or `repos`"
    if state != "remove-incomplete":
        lost = [t for t in LOCK_FILES if t not in files]
        if lost:
            return f"it is incomplete ({', '.join(lost)} not listed)"
        if "00-selftest.json" not in repos.values():
            return "it is incomplete (no self-test listed)"
    if not all(absolute(t) and sha256(h) for t, h in files.items()):
        return "`files` is not a list of paths with their SHA-256"
    if not owners(repos) or not owners(m.get("previous_repos", {})):
        return "`repos` or `previous_repos` is not a list of repositories with their policy"
    before = m.get("previous", {})
    if not isinstance(before, dict) or not all(absolute(t) and isinstance(hs, list) and all(sha256(h) for h in hs)
                                               for t, hs in before.items()):
        return "`previous` is not a list of paths with their earlier SHA-256"
    made = m.get("dirs_created", [])
    if not isinstance(made, list) or not all(absolute(d) for d in made):
        return "`dirs_created` is not a list of folders"
    if not all(text(m.get(k, "")) for k in ("commit", "bundle", "base", "by", "started", "installed", "python")):
        return "a field that must be text is not"
    folder = LOCK_HOME + "/policies/"
    if sorted(t[len(folder):] for t in files if t.startswith(folder)) != sorted(repos.values()):
        return "its policy files and its repositories do not match one to one"
    return ""


def calls_guard(path):
    """Whether a system settings file runs the locked guard. The file is read as JSON, so the way its text is escaped
    does not matter; the raw text counts too, for a file that is cut short or is not JSON."""
    if not os.path.isfile(path):
        return False
    data = Path(path).read_bytes()
    raw = data.decode(errors="replace").replace("\\/", "/")
    texts, todo = [], []
    try:
        todo.append(json.loads(data))
    except (ValueError, RecursionError):
        texts.append(raw)
    while todo:
        x = todo.pop()
        if isinstance(x, str):
            texts.append(x)
        elif isinstance(x, (list, dict)):
            todo.extend(x.values() if isinstance(x, dict) else x)
    return HOME + "/core/" in raw or any(HOME + "/core/" in re.sub(r"/(?:\./|/)+", "/", t)
                                         or ("command_guard" in t and "--locked" in t) for t in texts)


def remains():
    """Files at the kit's own paths, and settings that run the guard, when no manifest lists them."""
    return [p for p in map(resolve, KIT_FILES) if os.path.lexists(p)] + [p for p in map(resolve, SETTINGS) if calls_guard(p)]


def accepted(manifest, target):
    """The hashes a target may have and still be the kit's: the one the manifest installs and, while an install is
    unfinished, every hash it had before."""
    if not manifest:
        return set()
    out = set(manifest.get("previous", {}).get(target, []))
    if manifest.get("files", {}).get(target):
        out.add(manifest["files"][target])
    return out


def current(path):
    """("missing" | "file" | "other", sha or None) of a target, without following a link."""
    if not os.path.lexists(path):
        return "missing", None
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        return "other", None
    return "file", sha(Path(path).read_bytes())


def within_reach(path):
    """What someone other than root could change to replace the program at `path`: the file, a link on the way, or a
    folder that holds one of them."""
    bad, todo = {}, [Path(path)]
    for _ in range(40):
        if not todo:
            break
        p = todo.pop()
        for a in (p, *p.parents):
            st = os.lstat(a)
            if st.st_uid != 0 or (not stat.S_ISLNK(st.st_mode) and st.st_mode & 0o022):
                bad[str(a)] = f"{a} (owner uid {st.st_uid}, mode {stat.S_IMODE(st.st_mode):04o})"
            if stat.S_ISLNK(st.st_mode):
                todo.append(Path(os.path.normpath(a.parent / os.readlink(a))) / p.relative_to(a))
    return [bad[k] for k in sorted(bad)]


def unsafe(folder):
    """Folders from `folder` up that someone other than root could write."""
    bad = []
    for a in (folder, *folder.parents):
        if os.path.lexists(a):
            st = os.stat(a)
            if st.st_uid != 0 or st.st_mode & 0o022:
                bad.append(f"{a} (owner uid {st.st_uid}, mode {stat.S_IMODE(st.st_mode):04o})")
    return bad


def make_dirs(path, created):
    missing, d = [], Path(path)
    while not os.path.lexists(d):
        missing.append(d)
        d = d.parent
    for d in reversed(missing):
        os.mkdir(d, 0o755)
        os.chmod(d, 0o755)
        if not testing():
            os.chown(d, 0, 0)
        created.append(str(d))


def write_file(path, data):
    """Writes a temporary file next to `path`, reads it back, and only then puts it in place."""
    p = Path(path)
    tmp = p.with_name(f".{p.name}.agent-kit-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o644)
    try:
        try:
            rest = memoryview(data)
            while rest:                                    # one write may take only part of it
                n = os.write(fd, rest)
                if n <= 0:
                    raise Stop(f"{p} could not be written in full; the file there was not changed")
                rest = rest[n:]
            os.fsync(fd)
            os.fchmod(fd, 0o644)
            if not testing():
                os.fchown(fd, 0, 0)
        finally:
            os.close(fd)
        if sha(tmp.read_bytes()) != sha(data):
            raise Stop(f"{p}: what was written is not what was read back; the file there was not changed")
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_manifest(body):
    path = manifest_path()
    make_dirs(path.parent, body.setdefault("dirs_created", []))
    write_file(path, (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode())


def install(bundle_hash=""):
    uid, user = who()
    with only_one() as made:
        return install_locked(bundle_hash, uid, user, made)


def install_locked(bundle_hash, uid, user, made):
    bundle = json.loads((HERE / "bundle.json").read_text())
    if bundle.get("home") != HOME:
        raise Stop(f"this bundle was made for {bundle.get('home')}, this machine uses {HOME}")
    files = {}
    for f in bundle["files"]:
        data = (HERE / f["src"]).read_bytes()
        if sha(data) != f["sha256"]:
            raise Stop(f"{f['src']} does not match bundle.json: the bundle is damaged; nothing was written")
        files[f["target"]] = data
    old, old_bytes = read_manifest()
    base = bundle.get("base_manifest", "")
    now_hash = sha(old_bytes) if old_bytes is not None else ""
    resuming = bool(old) and old.get("state") == "installing" and old.get("bundle") == bundle_hash \
        and old.get("base") == base
    if now_hash != base and not resuming:
        raise Stop("the lock changed since this bundle was planned (another install or removal ran), so nothing was "
                   "written: plan again with `kit lock plan`, so that what is locked now is kept.")
    # -- before any write: every target resolved and checked
    real = {t: resolve(t) for t in files}
    clash, bad = [], set()
    for t, path in real.items():
        kind, h = current(path)
        if kind == "other" or (kind == "file" and h not in accepted(old, t)):
            clash.append(str(path))
        existing = Path(path).parent
        while not os.path.lexists(existing):
            existing = existing.parent
        if not existing.is_dir():
            raise Stop(f"{existing} is in the way: it is not a folder; nothing was written")
        if not testing():
            bad.update(unsafe(existing))
    listed = set((old or {}).get("files", {})) | set((old or {}).get("previous", {}))
    stale = sorted(t for t in listed if t not in files)
    left = []                                              # files to remove that are no longer what was installed
    for t in stale:
        path = resolve(t)
        kind, h = current(path)
        if kind != "missing" and not (kind == "file" and h in accepted(old, t)):
            left.append(str(path))
    if left:
        raise Stop("this bundle removes these files, but they changed after install; nothing was written. Check them, "
                   "delete or restore them by hand, then run this again:\n  " + "\n  ".join(left))
    if clash:
        raise Stop("these exist and are not files the kit installed (or were edited after install); nothing was "
                   "written. Move them away, or merge the kit's lines into them by hand (after a lost manifest, "
                   "`kit lock status` prints the way back):\n  " + "\n  ".join(clash))
    if bad:
        raise Stop("someone other than root can write these folders, so a file there would not be locked; nothing "
                   "was written:\n  " + "\n  ".join(sorted(bad)))
    # -- the manifest first: an interruption is visible, and the same command finishes it
    previous = {t: sorted(accepted(old, t)) for t in listed if accepted(old, t)}
    repos = bundle.get("repos", {})
    # what was locked before stays blocked until this install ends: the guards read this while the state is not final
    before = {**(old or {}).get("previous_repos", {}), **(old or {}).get("repos", {})}
    before = {r: n for r, n in before.items() if r not in repos}
    created = list((old or {}).get("dirs_created", [])) + made
    body = {"v": 3, "state": "installing", "commit": bundle.get("commit", ""), "bundle": bundle_hash, "base": base,
            "started": time.strftime("%Y-%m-%d %H:%M:%S %z"), "by": user, "uid": uid, "platform": sys.platform,
            "files": {t: sha(d) for t, d in files.items()}, "previous": previous, "repos": repos,
            "previous_repos": before, "dirs_created": created, "python": bundle.get("python", "")}
    problem = manifest_problem(body)
    if problem:
        raise Stop(f"this bundle would leave a lock that cannot be trusted ({problem}); nothing was written")
    write_manifest(body)
    fail_after = int(os.environ.get("AGENT_KIT_LOCK_FAIL_AFTER", "0") or 0) if testing() else 0
    order = sorted(files, key=lambda t: (not t.startswith(HOME + "/"), t))     # code and policies before the hooks
    for n, t in enumerate(order, 1):
        make_dirs(Path(real[t]).parent, created)
        write_file(real[t], files[t])
        if fail_after and n >= fail_after:
            raise Stop(f"test: stopped after {n} file(s)")
    for t in stale:                                        # every file an earlier manifest listed that is gone now
        path = resolve(t)
        kind, h = current(path)
        if kind == "missing":
            continue
        if kind != "file" or h not in accepted(old, t):    # changed since the check above: the state stays "installing"
            raise Stop(f"{path} changed while this ran and was kept, so the install did not finish. Check it, delete "
                       "it by hand, then run this again")
        os.unlink(path)
    body.update(state="installed", installed=time.strftime("%Y-%m-%d %H:%M:%S %z"), previous={}, previous_repos={},
                dirs_created=sorted(set(created)))
    write_manifest(body)
    print(f"installed commit {body['commit'][:12]} (bundle {bundle_hash[:16]}): {len(files)} file(s), "
          f"{len(body['repos']) - 1} repository policy(ies) and the self-test.")
    print("New Claude Code and Codex sessions run the locked guard before every shell command. Check it with "
          "`kit lock status`.")
    return 0


def remove():
    who()
    with only_one():
        return remove_locked()


def remove_locked():
    m, _ = read_manifest()
    if not m:
        if remains():
            print(f"{manifest_path()} is missing, but files of the kit are still here; nothing was removed. "
                  "`kit lock status` prints the way back.")
            return 1
        print("nothing installed by `kit lock` here")
        return 0
    targets = set(m.get("files", {})) | set(m.get("previous", {}))
    settings = sorted(t for t in targets if not t.startswith(HOME + "/"))
    kept = []
    for t in settings:                                     # the hook settings first: they call the guard
        path = resolve(t)
        kind, h = current(path)
        if kind == "missing":
            continue
        if kind == "file" and h in accepted(m, t):
            os.unlink(path)
        else:
            kept.append(t)
    kept += [t for t in SETTINGS if t not in targets and calls_guard(resolve(t))]
    if kept:                                               # a kept setting may still call the guard: keep it all
        m["files"] = {t: h for t, h in m.get("files", {}).items() if t.startswith(HOME + "/") or t in kept}
        m["state"] = "remove-incomplete"
        write_manifest(m)
        print("kept these hook settings, which changed after install, and so also the guard they call. Check them, "
              "delete or restore them by hand, then run this remove again:\n  " + "\n  ".join(str(resolve(t)) for t in kept))
        return 1
    for t in sorted(t for t in targets if t.startswith(HOME + "/") and t != ADMIN):
        path = resolve(t)
        kind, h = current(path)
        if kind == "missing":
            continue
        if kind == "file" and h in accepted(m, t):
            os.unlink(path)
        else:
            kept.append(t)
    path = resolve(ADMIN)
    kind, h = current(path)
    admin_changed = kind != "missing" and not (kind == "file" and h in accepted(m, ADMIN))
    if kept or admin_changed:                              # e.g. a policy edited after install: the manifest stays
        m["files"] = {t: h for t, h in m.get("files", {}).items() if t in kept or t == ADMIN}
        m["repos"] = {r: n for r, n in m["repos"].items() if POLICIES + n in m["files"]}
        m["previous"] = {t: hs for t, hs in m.get("previous", {}).items() if t in kept}
        m["previous_repos"] = {r: n for r, n in m.get("previous_repos", {}).items() if POLICIES + n in kept}
        m["state"] = "remove-incomplete"
        write_manifest(m)
    if admin_changed:
        print("the hook settings are gone and nothing runs the guard any more, but this remover itself changed after "
              "install, so it and the manifest were kept:\n  " + "\n  ".join(str(resolve(t)) for t in [*kept, ADMIN])
              + "\nCheck each one and delete it by hand if it is not needed. Then delete the manifest, which is the kit's:"
              f"\n\n  sudo /bin/rm {shlex.quote(str(manifest_path()))}")
        return 1
    if kept:
        print("removed the hook settings and the files still as installed, but kept these, which changed after "
              "install. Check them, delete or restore them by hand, then run this remove again:\n  "
              + "\n  ".join(str(resolve(t)) for t in kept))
        return 1
    if kind == "file":
        os.unlink(path)
    os.unlink(manifest_path())
    for d in sorted(m.get("dirs_created", []), key=lambda p: -len(Path(p).parts)):
        try:
            os.rmdir(d)
        except OSError:
            pass                                           # not empty: something else lives there
    if os.path.lexists(resolve(HOME)):
        print(f"note: {resolve(HOME)} stays, because it holds files the kit did not install")
    print("removed: the guard is no longer locked. Restart the Claude Code and Codex sessions that are open: they may "
          "still call the removed guard and block every shell command.")
    return 0


def main(argv):
    try:
        if argv[:1] == ["install"]:
            return install(argv[1] if len(argv) > 1 else "")
        if argv[:1] == ["remove"]:
            return remove()
        print(__doc__)
        return 2
    except Stop as e:
        print(f"agent-kit lock: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
