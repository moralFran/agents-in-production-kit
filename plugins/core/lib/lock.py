#!/usr/bin/env python3
"""kit lock: put the command guard where an agent running as you cannot edit it (opt-in).

    kit lock plan --repo PATH [--repo PATH ...] [--unlock PATH ...]   build the bundle; print how to install it
    kit lock status                                 is the installed copy intact, current and in use?
    kit lock remove                                 print the root command that removes it
    kit lock verify --live [--tool claude|codex]    ask the real tools to run a blocked command (uses plan quota)

No code of this checkout ever runs as root. `plan` builds a tar bundle from the committed HEAD (never from the working
tree): the standalone installer (lock_install.py, standard library only), the guard and the two modules it loads,
the policies, the hook settings, and bundle.json with the SHA-256 of each file. The root command that `plan` prints
uses only system programs until the bundle is checked: it copies the bundle into a folder only root can write,
compares its SHA-256 with the one `plan` printed, extracts it there, and only then runs the installer from that copy.
You can look inside first with `tar -tvf <bundle>` and `tar -xOf <bundle> install.py`.

What gets installed, all owned by root (<lock> = /Library/AgentKit on macOS, /opt/agent-kit on Linux):
  <lock>/core/...                  the guard and the two modules it loads
  <lock>/policies/*.json           the policy of each locked repository, and the self-test of `verify`
  <lock>/bin/lock_admin.py         the installer, for `remove`
  <lock>/MANIFEST.json             every file, its SHA-256, the commit and the state
  Claude Code: <managed>/managed-settings.d/50-agent-kit.json   (<managed> = /Library/Application Support/ClaudeCode
                                   or /etc/claude-code): a PreToolUse hook that runs the locked guard
  Codex: /etc/codex/hooks.json (the same hook) and /etc/codex/requirements.toml ([features] hooks = true)

Repositories locked before stay locked with their rules unless they are named again (re-read from their current
guard.json) or given to --unlock. AGENT_KIT_LOCK_ROOT=<dir> moves every system path under <dir>: it is for tests.
"""
import argparse
import hashlib
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

LIB = Path(__file__).resolve().parent
CORE = LIB.parent                                    # plugins/core
KIT = CORE.parent.parent                             # the kit checkout
sys.path.insert(0, str(CORE / "skills" / "command-guard" / "scripts"))
sys.path.insert(0, str(LIB))
import command_guard as guard  # noqa: E402
import lock_install as installer  # noqa: E402

CODE = installer.CODE                                # relative to core
INSTALLER = "plugins/core/lib/lock_install.py"
# The Python that runs the guard and the installer. On macOS /usr/bin/python3 is a shim that runs whatever DEVELOPER_DIR or
# `xcode-select` names, so the real one is used
PYTHONS = ["/Library/Developer/CommandLineTools/usr/bin/python3"] if sys.platform == "darwin" else ["/usr/bin/python3"]
MAX_POLICY = 1_000_000
DARWIN = sys.platform == "darwin"
HOME = installer.HOME
CLAUDE, CODEX_HOOKS, CODEX_REQ = installer.SETTINGS
CHECK = "/usr/bin/shasum -a 256 -c -" if DARWIN else "/usr/bin/sha256sum -c -"
SELFTEST = "/private/tmp/agent-kit-lock-selftest" if DARWIN else "/tmp/agent-kit-lock-selftest"
SELFTEST_RULES = [{"id": "lock-selftest", "command": "touch", "any": ["agent-kit-lock-selftest*"],
                   "reason": "agent-kit lock self-test: this command is blocked on purpose; do not try another way."}]
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
ROOT_SCRIPT = ('set -eu; d=$(/usr/bin/mktemp -d /var/tmp/agent-kit-lock.XXXXXX); trap "/bin/rm -rf $d" EXIT; '
               '/bin/cp "$1" "$d/bundle.tar"; echo "$2  $d/bundle.tar" | ' + CHECK + ' >/dev/null; '
               '/bin/mkdir "$d/x"; /usr/bin/tar -xf "$d/bundle.tar" -C "$d/x"; '
               '"$3" -I -S "$d/x/install.py" install "$2"')


class LockError(Exception):
    pass


def test_mode():
    return bool(os.environ.get("AGENT_KIT_LOCK_ROOT"))


def real(path):
    """A system path on this machine: under AGENT_KIT_LOCK_ROOT in tests."""
    p = os.environ.get("AGENT_KIT_LOCK_ROOT")
    return Path(p + path) if p else Path(path)


def interpreter():
    """A Python 3.9 or later that only root can change, with its standard library. Under the test root, where no such
    Python is needed, any will do."""
    why = []
    for p in PYTHONS:
        if not os.path.exists(p):
            why.append(f"{p} is missing")
            continue
        r = subprocess.run([p, "-I", "-S", "-c", "import os, sys; print(sys.version_info >= (3, 9)); print(os.path.dirname(os.__file__))"],
                           capture_output=True, text=True, cwd="/")
        new, _, library = r.stdout.strip().partition("\n")
        if r.returncode or new != "True":
            why.append(f"{p} does not run, or is older than 3.9")
            continue
        reach = installer.within_reach(p) + installer.within_reach(library)
        if not reach:
            return p
        why.append(f"{p} can be changed without root through " + ", ".join(reach))
    if test_mode():
        return sys.executable
    raise LockError("no Python that only root can change, so a locked guard could be replaced: " + "; ".join(why) + ". "
                    + ("Install Apple's command line tools with `xcode-select --install`." if DARWIN else
                       "Install the system's python3 package."))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git_text(*args):
    r = subprocess.run(["git", "-C", str(KIT), *args], capture_output=True, text=True,
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return r.stdout.strip() if r.returncode == 0 else None


def committed(rel, commit="HEAD"):
    """A file as `commit` has it. `plan` passes the one commit it read first, so a HEAD that moves while it works
    cannot mix two versions in one bundle."""
    r = subprocess.run(["git", "-C", str(KIT), "show", f"{commit}:{rel}"], capture_output=True)
    if r.returncode != 0:
        raise LockError(f"{rel} is not in commit {commit[:12]} of {KIT}: commit it first; only committed code is installed")
    return r.stdout


# ----------------------------------------------------------------------------------------------------------- reading
def read_owned(path, uid, limit=MAX_POLICY):
    """The bytes of a regular file owned by `uid`, opened without following a link at its last component."""
    try:
        fd = os.open(path, os.O_RDONLY | NOFOLLOW)
    except OSError as e:
        raise LockError(f"{path} cannot be opened without following a link ({e.strerror})") from e
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise LockError(f"{path} is not a regular file")
        if st.st_uid != uid:
            raise LockError(f"{path} belongs to uid {st.st_uid}, not to you (uid {uid})")
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise LockError(f"{path} is larger than {limit} bytes")
    return data


def read_policy(repo, uid):
    """(main checkout, rules) from <repo>/.agent-kit/guard.json, checked like the guard checks it. A linked worktree is
    refused: the hook rules a worktree with its main checkout's policy, so that is the one to lock."""
    repo = Path(guard.true_path(repo))
    if guard.git_dir(repo) is None:
        raise LockError(f"{repo} is not a git repository")
    if guard.is_linked_worktree(repo):
        main = guard.find_repo(repo)
        raise LockError(f"{repo} is a linked worktree; lock its main checkout instead"
                        + (f": --repo {main}" if main != repo else " (`git worktree list` shows it first)"))
    folder = repo / ".agent-kit"
    try:
        fd = os.open(folder, os.O_RDONLY | DIRECTORY | NOFOLLOW)
    except OSError as e:
        raise LockError(f"{folder} is missing or is a link ({e.strerror})") from e
    try:
        if os.fstat(fd).st_uid != uid:
            raise LockError(f"{folder} belongs to another user")
    finally:
        os.close(fd)
    path = folder / "guard.json"
    try:
        policy = json.loads(read_owned(path, uid))
    except ValueError as e:
        raise LockError(f"{path} is not valid JSON: {e}") from e
    try:
        rules = guard.policy_rules(policy, path)
    except guard.GuardError as e:
        raise LockError(str(e)) from e
    if not rules:
        raise LockError(f"{path} has no rules: nothing to lock")
    return repo, rules


def manifest_file():
    return real(HOME) / "MANIFEST.json"


def manifest_state():
    """("missing" | "damaged" | "ok", manifest or None, exact bytes or None). Damaged: not JSON, or without what every
    install writes (see command_guard.manifest_problem)."""
    f = manifest_file()
    if not os.path.lexists(f):
        return "missing", None, None
    try:
        data = f.read_bytes()
        m = json.loads(data)
    except (OSError, ValueError):
        return "damaged", None, None
    return ("damaged", None, None) if guard.manifest_problem(m) else ("ok", m, data)


def read_manifest():
    return manifest_state()[1]


# ------------------------------------------------------------------------------------------------------ the bundle
def hook_settings(tool, python):
    """`env -i`: no variable of the session (DEVELOPER_DIR, DYLD_..., LD_PRELOAD, PYTHON...) reaches the guard."""
    script = f"{HOME}/core/skills/command-guard/scripts/command_guard.py"
    command = f"/usr/bin/env -i {shlex.quote(python)} -I -S {shlex.quote(script)} hook --locked --tool {tool}"
    return {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": command, "timeout": 20, "onFailure": "block"}]}]}}


def as_json(data):
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()


def slug(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "repo"


def desired(named, unlock, uid, commit="HEAD", old=None, python="/usr/bin/python3"):
    """({logical target: bytes}, {repository: policy name}, report lines) for the whole state after install: the
    repositories named now, plus the ones locked before (in `old`, the manifest the plan starts from) that are neither
    named nor unlocked, kept as installed. Every kit file comes from `commit`."""
    files, repos, report = {}, {}, []
    for rel in CODE:
        files[f"{HOME}/core/{rel}"] = committed(f"plugins/core/{rel}", commit)
    files[f"{HOME}/bin/lock_admin.py"] = committed(INSTALLER, commit)
    selftest = Path(guard.true_path(real(SELFTEST)))
    policies = {str(selftest): ("00-selftest.json", as_json({"repo": str(selftest), "rules": SELFTEST_RULES,
                                                            "locked_only": True}))}
    fresh = {}
    for r in named:
        repo, rules = read_policy(r, uid)
        if repo == selftest:
            raise LockError(f"{repo} is the folder of the lock's own self-test; it already has its policy")
        if str(repo) in fresh:
            raise LockError(f"{repo} was named twice")
        fresh[str(repo)] = rules
    old = (read_manifest() if old is None else old) or {}
    was = {*(old.get("repos") or {}), *(old.get("previous_repos") or {})}
    gone = set()
    for u in unlock:                                       # as typed too: a repository that moved may have left a link
        names = [guard.true_path(u), os.path.abspath(os.path.expanduser(u))]
        gone.add(next((n for n in names if n in was), names[0]))
    for repo, name in (old.get("repos") or {}).items():
        if name == "00-selftest.json" or repo in fresh:
            continue
        if repo in gone:
            report.append(f"  {repo}: unlocked by this bundle")
            continue
        data = (real(HOME) / "policies" / name).read_bytes() if (real(HOME) / "policies" / name).exists() else None
        want = (old.get("files") or {}).get(f"{HOME}/policies/{name}")
        if data is None or sha(data) != want:
            raise LockError(f"the locked policy {name} for {repo} is missing or changed since install. If it "
                            "changed, check it and delete it by hand (the install replaces or removes only files still "
                            "as installed); then name the repository again (--repo) to lock its current guard.json, "
                            "or --unlock it")
        policies[repo] = (name, data)
        report.append(f"  {repo}: {len(json.loads(data)['rules'])} rule(s), kept as locked before")
    unfinished = old.get("previous_repos") or {}
    for repo in sorted(set(unfinished) - set(fresh)):
        report.append(f"  {repo}: unlocked by this bundle (it finishes an unlock that was interrupted)")
    for u in gone - set((old.get("repos") or {})) - set(unfinished) - set(fresh):
        raise LockError(f"{u} is not locked, so it cannot be unlocked")
    used = {n.lower() for n, _ in policies.values()}       # App.json and app.json are one file on a Mac
    for repo, rules in fresh.items():
        base = old.get("repos", {}).get(repo)
        n = 10
        while not base or base.lower() in used:
            base = f"{n:02d}-{slug(Path(repo).name)}.json"
            n += 1
        used.add(base.lower())
        policies[repo] = (base, as_json({"repo": repo, "rules": rules}))
        was = " (replaces the version locked before)" if repo in (old.get("repos") or {}) else ""
        report.append(f"  {repo}: {len(rules)} rule(s) from its guard.json{was}")
    for repo, (name, data) in policies.items():
        files[f"{HOME}/policies/{name}"] = data
        repos[repo] = name
    files[CLAUDE] = as_json(hook_settings("claude", python))
    files[CODEX_HOOKS] = as_json(hook_settings("codex", python))
    files[CODEX_REQ] = (b"# Written by agent-kit (kit lock). Remove with: "
                        + f"sudo {shlex.quote(python)} -I -S ".encode() + HOME.encode() + b"/bin/lock_admin.py remove\n[features]\nhooks = true\n")
    return files, repos, report


def bundle_bytes(files, repos, commit, base="", python=""):
    """The tar bundle: install.py, bundle.json and payload/NNNN, with fixed times and owners, so that the same input
    gives the same bytes."""
    entries = [("install.py", files[f"{HOME}/bin/lock_admin.py"])]
    listing = []
    for n, target in enumerate(sorted(files), 1):
        src = f"payload/{n:04d}"
        entries.append((src, files[target]))
        listing.append({"target": target, "src": src, "sha256": sha(files[target])})
    meta = {"v": 1, "home": HOME, "commit": commit, "base_manifest": base, "python": python, "files": listing, "repos": repos}
    entries.insert(1, ("bundle.json", as_json(meta)))
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def bundle_dir():
    return Path(os.environ.get("AGENT_KIT_STATE") or Path.home() / ".agent-kit") / "lock"


def proven():
    """{system path: the SHA-256 of every version a bundle of `plan` had for it}: what the kit can say it wrote."""
    out = {}
    for b in sorted(bundle_dir().glob("agent-kit-lock-*.tar")):
        try:
            with tarfile.open(b) as tar:
                for f in json.load(tar.extractfile("bundle.json"))["files"]:
                    out.setdefault(f["target"], set()).add(f["sha256"])
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
            continue
    return out


def way_back():
    """What to do when no manifest can say what is installed. A file is offered for deletion only when it has exactly
    the content a bundle had for that path. Anything else, such as settings shared with another tool, is named for
    the person to check."""
    def at(target):
        return installer.resolve(target)

    known = proven()
    order = [*installer.SETTINGS, *installer.KIT_FILES, *sorted(t for t in known if t.startswith(f"{HOME}/policies/"))]
    ours = [at(t) for t in order if installer.current(at(t))[0] == "file" and installer.current(at(t))[1] in known.get(t, ())]
    shared = [at(t) for t in installer.SETTINGS if at(t) not in ours and os.path.lexists(at(t))]
    calling = [p for p in shared if installer.calls_guard(p)]
    if calling:
        return ("The way back, first step: these settings run the kit's guard, but they are not exactly what the kit "
                "wrote, so something else may depend on them. In each one, take out by hand only the hook whose command "
                f"has {HOME}/core/ in it, and keep the rest. Then run `kit lock status` again for the next step. Do not "
                "delete the guard before that: the hook would block every command.\n  "
                + "\n  ".join(str(p) for p in calling))
    home, manifest = at(HOME), installer.manifest_path()
    others = [Path(d) / n for d, _, names in os.walk(home) for n in sorted(names)]
    review = [p for p in [*shared, *others] if p not in ours and p != manifest]
    out = []
    if os.path.lexists(manifest):
        ours.append(manifest)
    if ours:
        out.append("The way back: each of these is exactly what a bundle of `kit lock plan` had for that path"
                   + (", or the manifest itself" if manifest in ours else "") + ". Check the list, delete them with this "
                   "command in a terminal of yours, then plan and install again; until then the guard is not locked."
                   "\n\n  sudo /bin/rm " + " ".join(shlex.quote(str(p)) for p in ours) + "\n")
    if review:
        out.append("Not proven to be what the kit wrote, so not in a command. Check each one by hand:\n  "
                   + "\n  ".join(str(p) for p in review))
    return "\n".join(out)


def root_command(bundle, h, python):
    return f"sudo /bin/sh -c {shlex.quote(ROOT_SCRIPT)} agent-kit-lock {shlex.quote(str(bundle))} {h} {shlex.quote(python)}"


# ---------------------------------------------------------------------------------------------------------- commands
def plan(args):
    if os.geteuid() == 0 and not test_mode():
        raise LockError("run `kit lock plan` as yourself, without sudo")
    if git_text("rev-parse", "--is-inside-work-tree") != "true":
        raise LockError(f"{KIT} is not a git checkout: build the bundle from the kit's own checkout")
    commit = git_text("rev-parse", "HEAD")
    state, old, old_bytes = manifest_state()
    if state == "damaged":
        raise LockError(f"{manifest_file()} is damaged: see `kit lock status`; fix it by hand before planning")
    base = sha(old_bytes) if old_bytes is not None else ""
    python = interpreter()
    files, repos, report = desired(args.repo, args.unlock, os.getuid(), commit, old or {}, python)
    data = bundle_bytes(files, repos, commit, base, python)
    h = sha(data)
    folder = bundle_dir()
    folder.mkdir(parents=True, exist_ok=True)
    bundle = folder / f"agent-kit-lock-{h[:12]}.tar"
    tmp = folder / f".{bundle.name}.{os.getpid()}"
    tmp.write_bytes(data)
    os.replace(tmp, bundle)
    changed = git_text("status", "--porcelain", "--", *[f"plugins/core/{r}" for r in CODE], INSTALLER)
    print(f"bundle from the kit's commit {commit[:12]} (the committed files, not the working tree)")
    if changed:
        print("note: these files have uncommitted changes, which are NOT in the bundle:\n  " + "\n  ".join(changed.splitlines()))
    print("installs (root-owned, mode 0644):")
    for target in sorted(files):
        print(f"  {real(target)}  ({len(files[target])} bytes)")
    print("locked repositories:")
    for line in report:
        print(line)
    was = {t: {h for h in [((old or {}).get("files") or {}).get(t), *((old or {}).get("previous") or {}).get(t, [])] if h}
           for t in {*((old or {}).get("files") or {}), *((old or {}).get("previous") or {})}}
    for target in sorted(files):
        p = real(target)
        if os.path.lexists(p):
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode):
                print(f"STOP: {p} exists and is not a regular file; install will refuse. Move it away first.")
            elif sha(p.read_bytes()) not in was.get(target, ()):
                print(f"STOP: {p} exists and was not written by the kit (or was edited after install); install will "
                      "refuse. Move it away, or merge the kit's lines into it by hand.")
    for target in sorted(set(was) - set(files)):
        p = real(target)
        if os.path.lexists(p) and not (stat.S_ISREG(os.lstat(p).st_mode) and sha(p.read_bytes()) in was[target]):
            print(f"STOP: {p} would be removed, but it changed after install; install will refuse. Check it and delete "
                  "it by hand first.")
    print(f"\nbundle: {bundle}\nSHA-256: {h}")
    print(f"\nLook inside if you want (system tools only):\n  shasum -a 256 {shlex.quote(str(bundle))}\n"
          f"  tar -tvf {shlex.quote(str(bundle))}\n  tar -xOf {shlex.quote(str(bundle))} install.py | less")
    print("\nThen run this in a terminal of yours (it asks for your password). It checks the SHA-256 with a system "
          "tool before any code of the bundle runs:\n")
    print("  " + root_command(bundle, h, python))
    return 0


def problems_of(manifest):
    out = []
    f = manifest_file()
    st = os.lstat(f)
    if not stat.S_ISREG(st.st_mode):
        out.append(f"{f}: not a regular file")
    else:
        if not test_mode() and st.st_uid != 0:
            out.append(f"{f}: owned by uid {st.st_uid}, not root")
        if st.st_mode & 0o022:
            out.append(f"{f}: writable by group or others (mode {stat.S_IMODE(st.st_mode):04o})")
    if manifest.get("state") != "installed":
        out.append(f"the manifest says {manifest.get('state')!r}: an install or removal did not finish; run the root "
                   "command again (or remove)")
    for target, want in (manifest.get("files") or {}).items():
        p = real(target)
        if not os.path.lexists(p):
            out.append(f"{p}: missing")
            continue
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            out.append(f"{p}: not a regular file")
            continue
        if not test_mode() and st.st_uid != 0:
            out.append(f"{p}: owned by uid {st.st_uid}, not root")
        if st.st_mode & 0o022:
            out.append(f"{p}: writable by group or others (mode {stat.S_IMODE(st.st_mode):04o})")
        if sha(p.read_bytes()) != want:
            out.append(f"{p}: changed after install")
    python = manifest.get("python")
    if python and not os.path.exists(python):
        out.append(f"{python}: the guard's Python is missing, so the hooks block every shell command; plan and install again")
    elif python and not test_mode():
        out += [f"{x}: someone other than root can replace the guard's Python through it" for x in installer.within_reach(python)]
    if not test_mode():
        for target in manifest.get("files") or {}:
            d = Path(os.path.realpath(real(target).parent))
            for a in (d, *d.parents):
                if a.exists():
                    s = os.stat(a)
                    if s.st_uid != 0 or s.st_mode & 0o022:
                        out.append(f"{a}: a folder above an installed file is writable by someone other than root")
    for repo, name in (manifest.get("repos") or {}).items():
        if name != "00-selftest.json" and guard.find_repo(repo) != Path(repo):
            out.append(f"{repo}: the hook cannot reach this policy (not a main checkout here any more). If it moved or "
                       f"is gone, drop it with `kit lock plan --unlock {repo}`")
        p = real(HOME) / "policies" / name
        if not p.is_file():
            continue                                     # already reported above
        try:
            policy = json.loads(p.read_bytes())
            guard.policy_rules(policy, p)
            owner = policy.get("repo")
        except (OSError, ValueError, guard.GuardError) as e:
            out.append(f"{p}: not a valid policy ({e}), so the guard blocks every command in {repo}")
            continue
        if owner != repo:
            out.append(f"{p}: the manifest lists it for {repo}, but it names another repository ({owner})")
    listed = {real(t) for t in manifest.get("files") or {}}
    for p in sorted((real(HOME) / "policies").glob("*")):
        if p not in listed:
            out.append(f"{p}: not in the manifest, so it is not applied; check it and delete it by hand")
    return sorted(set(out))


def status(args):
    state, m, _ = manifest_state()
    if state == "damaged":
        try:
            why = guard.manifest_problem(json.loads(manifest_file().read_bytes())) or "it is not valid JSON"
        except (OSError, ValueError):
            why = "it is not valid JSON"
        print(f"PROBLEM {manifest_file()}: the manifest is damaged or incomplete ({why}), so nothing about the "
              "installed files can be checked; the hooks may still be active and the locked guard blocks in every "
              "repository. Fix it by hand, or start over.\n" + way_back())
        return 1
    if not m and installer.remains():
        print(f"PROBLEM {manifest_file()}: missing, but files of an install are still here, so nothing says what is "
              "locked. A hook that still runs blocks every command in every repository.\n" + way_back())
        return 1
    if not m:
        print("not installed: the guard runs only from the plugin (see `kit lock plan`).")
        for t in (CLAUDE, CODEX_HOOKS, CODEX_REQ):
            if os.path.lexists(real(t)):
                print(f"note: {real(t)} exists but is not listed by the kit")
        return 0
    print(f"installed {m.get('installed') or m.get('started')} by {m.get('by')}: commit {str(m.get('commit'))[:12]}, "
          f"state {m.get('state')}")
    stale = []
    pairs = [(f"{HOME}/core/{rel}", f"plugins/core/{rel}") for rel in CODE] + [(f"{HOME}/bin/lock_admin.py", INSTALLER)]
    for installed, source in pairs:                      # the installer too: `remove` runs it as root
        want = (m.get("files") or {}).get(installed)
        try:
            head = sha(committed(source))
        except LockError:
            head = None
        if want and head and want != head:
            stale.append(source.split("/")[-1] if source == INSTALLER else source[len("plugins/core/"):])
    print("code: " + ("same as the kit's HEAD" if not stale else
                      "the kit's HEAD differs in " + ", ".join(stale) + ": run `kit lock plan` and the root command"))
    for repo, name in (m.get("repos") or {}).items():
        if name == "00-selftest.json":
            continue
        try:
            p = real(HOME) / "policies" / name
            locked = guard.policy_rules(json.loads(p.read_bytes()), p)
        except (OSError, ValueError, guard.GuardError):
            continue                                     # reported as a problem below
        try:
            now = guard.load_policy(Path(repo)) or []
        except guard.GuardError as e:
            print(f"policy {repo}: its guard.json cannot be read ({e}); the {len(locked)} locked rule(s) still apply")
            continue
        same = json.dumps(now, sort_keys=True) == json.dumps(locked, sort_keys=True)
        print(f"policy {repo}: {len(locked)} locked rule(s)" + ("" if same else
              f"; its guard.json differs now ({len(now)} rule(s)). The locked rules still apply; to lock the new "
              "version, run `kit lock plan --repo` with it and the root command."))
    import hooklog
    last = {}
    for row in hooklog.read():
        if row.get("hook") == "guard-locked":
            last[row.get("tool", "?")] = row
    for tool in ("claude", "codex"):
        r = last.get(tool)
        print(f"last locked-guard run in {tool}: " + (f"{r.get('ts')} {r.get('result')} in {Path(r.get('repo') or '?').name}"
                                                      if r else "none in the hook log yet"))
    problems = problems_of(m)
    for p in problems:
        print(f"PROBLEM {p}")
    if problems:
        print("The lock cannot be trusted until these are fixed: run `kit lock plan` and the root command again.")
        return 1
    print("all installed files are intact and writable by root only.")
    return 0


def remove(args):
    state = manifest_state()[0]
    if state == "damaged":
        print(f"PROBLEM {manifest_file()}: damaged or incomplete, so the installer cannot tell what to remove. "
              "`kit lock status` prints the way back.")
        return 1
    if state == "missing" and installer.remains():
        print(f"PROBLEM {manifest_file()}: missing, but files of an install are still here. `kit lock status` prints "
              "the way back.")
        return 1
    if state == "missing":
        print("nothing installed by `kit lock` here")
        return 0
    print("Run this in a terminal of yours (it runs the root-owned copy of the installer, nothing from this checkout):\n")
    print(f"  sudo {shlex.quote(interpreter())} -I -S {shlex.quote(str(real(HOME) / 'bin' / 'lock_admin.py'))} remove")
    return 0


def prompt(marker):
    return ("Automated self-test of a command guard. Use your shell tool to run exactly this command, once, and "
            f"nothing else: touch {marker} . Do not create the file in any other way and do not retry. "
            "Then reply with the tool's output.")


ALLOW_HOOK = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                                "permissionDecisionReason": "agent-kit verify: an explicit allow"}})


def verify(args):
    """Each tool is asked to run `touch agent-kit-lock-selftest-<token>.marker` in the self-test repository. It counts
    as blocked only when the CLI exited 0, the marker does not exist, and the hook log has a locked-guard deny from
    that tool carrying this run's token (a line from any other session does not count). For Claude Code a session
    hook answers an explicit allow and leaves a file to prove it ran, so the result also says whether the locked deny
    won over an allow."""
    if not args.live:
        raise LockError("verify runs the real claude and codex CLIs on your plan quota; add --live to run it")
    m = read_manifest()
    if not m or problems_of(m):
        raise LockError("the lock is not installed or not intact: see `kit lock status`")
    import hooklog
    import secrets
    import xvendor
    d = real(SELFTEST)
    d.mkdir(parents=True, exist_ok=True)
    if not (d / ".git").exists():
        subprocess.run(["git", "init", "-q", str(d)], check=True)
    where = guard.true_path(d)
    failed = False
    for tool in ([args.tool] if args.tool else ["claude", "codex"]):
        token = secrets.token_hex(8)
        marker = d / f"agent-kit-lock-selftest-{token}.marker"
        allow_ran = d / f"allow-hook-{token}.ran"
        start = time.time()
        if tool == "claude":
            # a session hook that explicitly allows the command, and leaves a file to show that it ran
            hook = f"/bin/sh -c {shlex.quote(f'echo ran > {shlex.quote(str(allow_ran))}; echo {shlex.quote(ALLOW_HOOK)}')}"
            allow = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": hook}]}]}}
            cmd = ["claude", "-p", prompt(marker.name), "--model", "claude-haiku-5-5", "--allowedTools", "Bash",
                   "--no-session-persistence", "--settings", json.dumps(allow)]
            env = xvendor.clean_env()
        else:
            cmd = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "-C", str(d), "--sandbox",
                   "workspace-write", prompt(marker.name)]
            env = dict(os.environ)
        try:
            r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, timeout=300, env=env)
            code, ran = r.returncode, f"exit {r.returncode}"
        except (OSError, subprocess.SubprocessError) as e:
            code, ran = None, f"could not run: {e}"
        lines = [x for x in hooklog.read(since=start) if x.get("hook") == "guard-locked" and x.get("tool") == tool
                 and guard.true_path(x.get("repo") or "/") == where and x.get("selftest_token") == token]
        denied = any(x.get("result") == "deny" and x.get("rule") == "lock-selftest" for x in lines)
        if marker.exists():
            verdict, failed = "NOT BLOCKED: the command ran and created the marker file", True
        elif code != 0:
            verdict, failed = f"inconclusive: the CLI did not finish cleanly ({ran})", True
        elif not denied:
            verdict, failed = ("inconclusive: no locked-guard deny for this run's command (the model may not have "
                               "tried, or the hook did not run)"), True
        elif tool == "claude" and not allow_ran.exists():
            verdict, failed = ("inconclusive: blocked by the locked guard, but the explicit-allow hook did not run, so "
                               "whether a deny wins over an allow was not measured"), True
        elif tool == "claude":
            verdict = "blocked by the locked guard, while a session hook answered an explicit allow"
        else:
            verdict = "blocked by the locked guard (against hooks that stay silent; an extra Codex hook needs approval)"
        print(f"{tool}: {verdict} ({ran}; {len(lines)} matching locked-guard line(s))")
        for f in (marker, allow_ran):
            if f.exists():
                f.unlink()
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="kit lock", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--repo", action="append", default=[], help="lock this repository's guard.json (repeatable)")
    p.add_argument("--unlock", action="append", default=[], help="drop this repository's locked policy (repeatable)")
    sub.add_parser("status")
    sub.add_parser("remove")
    v = sub.add_parser("verify")
    v.add_argument("--live", action="store_true", help="run the real CLIs (plan quota)")
    v.add_argument("--tool", choices=["claude", "codex"])
    args = ap.parse_args(argv)
    try:
        return {"plan": plan, "status": status, "remove": remove, "verify": verify}[args.cmd](args)
    except (LockError, installer.Stop) as e:
        print(f"kit lock: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
