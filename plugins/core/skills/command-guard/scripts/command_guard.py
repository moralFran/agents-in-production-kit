#!/usr/bin/env python3
"""Command guard (agent-kit skill core:command-guard): blocks shell commands a repository forbids, before they run.

Runs as a PreToolUse hook on the shell tool in Claude Code and Codex. The repository's policy is
<repo>/.agent-kit/guard.json; without it the guard does nothing. On any internal error it blocks (fails closed).

    command_guard.py hook                    read the hook JSON on stdin (called by the plugin's hooks.json)
    command_guard.py check -- "<command>"    show the decision for one command line (exit 1 when blocked)

Policy format:
    {"rules": [
      {"id": "git-write", "command": "git", "args": [["add", "commit", "push"]], "reason": "..."},
      {"id": "git-branch-delete", "command": "git", "args": ["branch"], "flags": ["-d", "-D"], "reason": "..."},
      {"id": "deploy", "command": "make", "any": ["firebase-deploy*", "release-*"], "reason": "..."},
      {"id": "bare-flutter", "command": ["flutter", "dart"], "reason": "use fvm flutter / fvm dart"}
    ]}
- command: program name(s), after unwrapping env assignments, sudo/env/command/nohup/time, npx/pnpm dlx/yarn dlx,
  and `bash -c` / `sh -c` / `zsh -c` / `eval` scripts. Every part of a compound command (&&, ||, ;, |, &, newlines,
  parentheses, $(...) and backticks) is checked.
- args: positional arguments in order (options skipped; git's -C/-c values skipped); each item a glob or a list of
  globs. flags: at least one of these options must be present. any: at least one argument matches one glob.
  A rule with only `command` blocks the program itself.
"""
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

# Wrappers run another program. For each: options without a value, options with a value, and how many positional
# arguments come before the wrapped program. An option not listed here makes the command unreadable, so it is
# blocked: the guard is a reminder for honest mistakes, and syntax it does not know fails closed.
def _w(flags="", values="", positional=0):
    return {"flags": set(flags.split()), "values": set(values.split()), "positional": positional}


WRAPPERS = {
    "sudo": _w("-A -b -E -H -i -k -K -l -n -P -S -s -v -V --askpass --background --preserve-env --set-home --login "
               "--non-interactive --shell --stdin --list --validate --version --reset-timestamp --remove-timestamp",
               "-u -g -C -D -h -p -r -t -U -T --user --group --chdir --close-from --host --prompt --role --type "
               "--other-user --command-timeout"),
    "doas": _w("-n -s -L", "-u -C"),
    "env": _w("-i -0 -v --ignore-environment --null --debug", "-u --unset -C --chdir -P"),
    "command": _w("-p -v -V"), "builtin": _w(), "nohup": _w(), "chronic": _w("-e -v"), "unbuffer": _w("-p"),
    "exec": _w("-c -l", "-a"),
    "time": _w("-p -l -h -a -v --portability --verbose --append --quiet", "-f -o --format --output"),
    "nice": _w("", "-n --adjustment"),
    "ionice": _w("-t --ignore", "-c -n -p -P -u --class --classdata --pid --pgid --uid"),
    "timeout": _w("--foreground --preserve-status -v --verbose", "-s -k --signal --kill-after", 1),
    "gtimeout": _w("--foreground --preserve-status -v --verbose", "-s -k --signal --kill-after", 1),
    "stdbuf": _w("", "-i -o -e --input --output --error"),
    "caffeinate": _w("-d -i -m -s -u", "-t -w"),
    "watch": _w("-b -c -d -e -g -p -t -x -C --beep --color --no-color --differences --errexit --chgexit --precise "
                "--no-title --exec --no-linewrap", "-n --interval -q --equexit"),
    "flock": _w("-s -x -u -n -o -F --shared --exclusive --unlock --nonblock --close --no-fork --verbose",
                "-w -E --timeout --conflict-exit-code", 1),
    "xargs": _w("-0 -r -t -p -x -o --null --no-run-if-empty --verbose --interactive --exit --open-tty",
                "-I -L -n -P -s -d -E -a --max-args --max-procs --delimiter --arg-file --replace --max-lines "
                "--max-chars --eof --process-slot-var"),
}
# yarn / pnpm options allowed before the subcommand (anything else there is unreadable)
YARN_PNPM_FLAGS = {"--silent", "-s", "--verbose", "--offline", "--frozen-lockfile", "--recursive", "-r",
                   "--workspace-root", "-w", "--no-progress", "--json", "--prefer-offline", "--ignore-scripts",
                   "--production", "--dev", "-D", "-g", "--global", "--color", "--no-color"}
YARN_PNPM_VALUES = {"--cwd", "-C", "--dir", "--filter", "-F", "--prefix", "--workspace", "--reporter", "--loglevel"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}"}
NAMED_KEYWORDS = {"function", "coproc"}                   # followed by a name: function f { ...; }, coproc g { ...; }
REDIRECTION_OPS = {">", ">>", "<", "<<", "<<<", "&>", "&>>", ">&", "<&", ">|", "<>"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SHELL_LONG_WITH_VALUE = {"--rcfile", "--init-file"}
VALUE_OPTIONS = {"git": {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"},
                 "make": {"-C", "-f", "--file", "--directory", "-I", "-j", "-l", "-o", "-W"},
                 "npx": {"-p", "--package"}, "gcloud": {"--project", "--region", "--format", "--account"}}
SEPARATORS = {"&&", "||", ";", "|", "&", "(", ")", ";;", "|&", "\n"}
PACKAGE_BIN = {"firebase-tools": "firebase", "@google-cloud/cli": "gcloud"}


def package_bin(spec):
    """npx package spec -> program name: drops the version (pkg@13, @scope/pkg@1) and maps known packages."""
    name = spec
    if name.startswith("@"):
        scope, _, rest = name[1:].partition("/")
        name = "@" + scope + "/" + rest.split("@", 1)[0]
    else:
        name = name.split("@", 1)[0]
    return PACKAGE_BIN.get(name, os.path.basename(name))


class GuardError(Exception):
    pass


AMBIGUOUS = "\0ambiguous"                                      # yarn/pnpm with an option the guard does not know
SUBSTITUTION = re.compile(r"\$\(([^()]*(?:\([^()]*\)[^()]*)*)\)")
YARN_PNPM_COMMANDS = {
    "add", "audit", "bin", "build", "cache", "config", "create", "dedupe", "dlx", "env", "exec", "explain", "fetch",
    "global", "i", "import", "info", "init", "install", "licenses", "link", "list", "login", "logout", "ls", "node",
    "outdated", "owner", "pack", "patch", "plugin", "prune", "publish", "rebuild", "remove", "rm", "root", "run",
    "set", "setup", "start", "store", "t", "tag", "test", "unlink", "up", "update", "upgrade", "version", "why",
    "whoami", "workspace", "workspaces"}
WORD_END = set(" \t;&|()<>")


def heredoc_delimiter(line, i):
    """Reads the delimiter word after `<<` / `<<-` at i, with the shell's quote removal: E"O"F -> EOF, 'EOF' -> EOF,
    a backslash before EOF -> EOF; quoted when any quote or backslash was used. Returns (delimiter, quoted, end)."""
    while i < len(line) and line[i] in " \t":
        i += 1
    word, quoted = [], False
    while i < len(line) and line[i] not in WORD_END:
        c = line[i]
        if c in "'\"":
            quoted = True
            close = line.find(c, i + 1)
            if close < 0:
                return None
            word.append(line[i + 1:close])
            i = close + 1
        elif c == "\\" and i + 1 < len(line):
            quoted = True
            word.append(line[i + 1])
            i += 2
        else:
            word.append(c)
            i += 1
    delimiter = "".join(word)
    return (delimiter, quoted, i) if delimiter else None


def heredoc_ops(line):
    """Heredoc operators on this line, outside quotes ('..', "..", $'..'), comments and $((...)).
    Each is (strip_tabs, delimiter). Precision only decides which lines count as a body; bodies are checked too."""
    ops, i, n, quote, arith = [], 0, len(line), None, 0
    while i < n:
        c = line[i]
        if quote == "'":
            quote = None if c == "'" else quote
            i += 1
            continue
        if quote == "$'":                                          # ANSI-C string: \' is an escaped quote
            if c == "\\":
                i += 2
                continue
            quote = None if c == "'" else quote
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if quote == '"':
            quote = None if c == '"' else quote
            i += 1
            continue
        if line.startswith("$'", i):
            quote, i = "$'", i + 2
            continue
        if c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t;&|()"):
            break
        elif line.startswith("$((", i) or line.startswith("((", i):
            arith, i = arith + 1, i + (3 if line[i] == "$" else 2)
            continue
        elif line.startswith("${", i):                            # ${x/<<A/}: skip the whole expansion
            close = line.find("}", i + 2)
            i = close + 1 if close > 0 else n
            continue
        elif line.startswith("<<<", i):
            i += 3                                                 # a here-string, not a heredoc
            continue
        elif arith and line.startswith("))", i):
            arith, i = arith - 1, i + 2
            continue
        elif not arith and line.startswith("<<", i) and not line.startswith("<<<", i):
            strip = line.startswith("<<-", i)
            found = heredoc_delimiter(line, i + (3 if strip else 2))
            if found:
                ops.append((strip, found[0]))
                i = found[2]
                continue
        i += 1
    return ops


def split_heredoc_bodies(text):
    """(text without heredoc bodies, body lines). Body lines are still checked, one by one, with backslash-newline
    continuations joined first (`git \\` + `push` is one command)."""
    lines, out, bodies, i = text.split("\n"), [], [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        out.append(line)
        for strip, delimiter in heredoc_ops(line):
            while i < len(lines):
                candidate = lines[i].lstrip("\t") if strip else lines[i]
                i += 1
                if candidate == delimiter:
                    break
                bodies.append(lines[i - 1])
    joined = []
    for body_line in bodies:
        if joined and joined[-1].endswith("\\"):
            joined[-1] = joined[-1][:-1] + " " + body_line
        else:
            joined.append(body_line)
    return "\n".join(out), joined


def naive_commands(text, depth):
    """For a line the parser cannot read (prose with an apostrophe): drop quotes, split on separators, and check
    each part, plus whatever follows a shell's -c. Errs toward blocking a part that starts with a forbidden command."""
    flat = text.replace("'", " ").replace('"', " ").replace("\\", " ")
    parts = [p.split() for p in re.split(r"[;&|()<>`]+|\$\(", flat)]
    while parts:
        tokens = parts.pop()
        if not tokens:
            continue
        for k, t in enumerate(tokens[:-1]):
            if os.path.basename(t) in SHELLS and any(re.match(r"^-[a-zA-Z]*c", x) for x in tokens[k + 1:]):
                c_at = next(j for j in range(k + 1, len(tokens)) if re.match(r"^-[a-zA-Z]*c", tokens[j]))
                parts.append(tokens[c_at + 1:])
        yield from unwrap(tokens, depth)


def check_body_line(line, depth):
    try:
        commands = list(split_commands(line, depth))
    except GuardError:
        commands = list(naive_commands(line, depth))
    yield from commands


FD_NUMBER = re.compile(r"(?:(?<=^)|(?<=[\s;&|()]))\d+(?=[<>])")


def lex(text):
    """Tokens; < and > split words. An fd number glued to its operator (2>file, 2>&1) is dropped here, where
    whitespace is still visible, so `timeout 60 >/dev/null git push` keeps the 60."""
    text = FD_NUMBER.sub("", text.replace("\\\n", " "))
    lexer = shlex.shlex(text.replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError as e:
        raise GuardError(f"cannot parse the command: {e}") from e
    for tok in tokens:
        if tok and set(tok) <= set(";&|()<>") and set(tok) & set("<>") and not set(tok) & set("()") \
                and tok not in REDIRECTION_OPS:
            raise GuardError(f"unsupported operator `{tok}`; put a space between the separator and the redirection")
    return tokens


def is_separator(tok):
    """;, &, |, &&, ||, ;;, |&, ( and ) end a command, and so do <( and >( (process substitution runs a command).
    Other tokens made of < > & | are redirections."""
    if not tok or not set(tok) <= set(";&|()<>"):
        return False
    if set(tok) & set("()"):
        return True
    return not set(tok) & set("<>")


def strip_redirections(tokens):
    """Drops redirections and their targets (2>&1, >out, &>/dev/null, <in, <<EOF), wherever they are. Keeps `<<<`
    and its word, which a shell runs as a script."""
    out, i = [], 0
    while i < len(tokens):
        t = tokens[i]
        if t and set(t) <= set("<>&|") and ("<" in t or ">" in t):
            if t == "<<<":
                out += tokens[i:i + 2]
                i += 2
                continue
            i += 2
            continue
        out.append(t)
        i += 1
    return out


def split_commands(line, depth=0):
    """Yield token lists, one per simple command, including nested scripts, substitutions and heredoc bodies."""
    if depth > 6:
        raise GuardError("command nesting too deep")
    line, bodies = split_heredoc_bodies(line)
    for body_line in bodies:
        yield from check_body_line(body_line, depth + 1)
    for inner in SUBSTITUTION.findall(line) + re.findall(r"`([^`]*)`", line):
        yield from split_commands(inner, depth + 1)
    cur = []
    for tok in lex(line) + ["\n"]:
        if tok == "\n" or is_separator(tok):
            if cur:
                yield from unwrap(cur, depth)
            cur = []
        else:
            cur.append(tok)


def known_option(opt, spec, name):
    """A wrapper option the guard can read: a listed flag or value option, `--opt=value`, or a short cluster of
    listed flags (-nE) whose last letter may take an attached value (-n10, -oL)."""
    base = opt.split("=", 1)[0]
    if base in spec["flags"] or base in spec["values"]:
        return True
    if name == "env" and (opt.startswith("-S") or base == "--split-string"):
        return True
    if name == "flock" and (base in ("-c", "--command")):
        return True
    if opt.startswith("-") and not opt.startswith("--") and len(opt) > 2:
        for k, ch in enumerate(opt[1:], 1):
            if f"-{ch}" in spec["values"]:
                return True                                        # the rest of the cluster is its value
            if f"-{ch}" not in spec["flags"]:
                return False
        return True
    return False


def env_split_string(opt, tokens, i):
    """The command string of `env -S STR`, `env -SSTR`, `env --split-string[=]STR`, or None."""
    if opt in ("-S", "--split-string"):
        return tokens[i] if i < len(tokens) else ""
    if opt.startswith("--split-string="):
        return opt.split("=", 1)[1]
    if opt.startswith("-S"):
        return opt[2:]
    return None


def unwrap(tokens, depth):
    """Strip redirections, env assignments, shell keywords and wrappers; recurse into shell -c scripts, here-strings
    fed to a shell, env -S, watch, flock -c and eval."""
    tokens = strip_redirections(tokens)
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in KEYWORDS:
            i += 1
            continue
        if t in NAMED_KEYWORDS:                                    # function f { ... } / coproc g { ... }
            i += 1
            if i + 1 < len(tokens) and tokens[i + 1] == "{":
                i += 1
            elif t == "function" and i < len(tokens):
                i += 1
            continue
        name = os.path.basename(t)
        if name not in WRAPPERS:
            break
        spec = WRAPPERS[name]
        with_value, positional = spec["values"], spec["positional"]
        i += 1
        while i < len(tokens) and tokens[i].startswith("-") and tokens[i] != "-":
            opt = tokens[i]
            i += 1
            if opt == "--":
                break
            if not known_option(opt, spec, name):
                raise GuardError(f"`{name}` option `{opt}` is not one the guard knows; it blocks what it cannot read")
            if name == "env":
                script = env_split_string(opt, tokens, i)
                if script is not None:
                    yield from split_commands(script, depth + 1)   # env -S "git push" runs the string
                    return
            if name == "flock" and (opt in ("-c", "--command") or opt.startswith("--command=")):
                script = opt.split("=", 1)[1] if "=" in opt else (tokens[i] if i < len(tokens) else "")
                yield from split_commands(script, depth + 1)       # flock -c 'cmd' FILE
                return
            if opt in with_value or opt.split("=", 1)[0] in with_value and "=" not in opt:
                i += 1
        if name == "watch":                                        # watch runs its arguments through sh -c
            yield from split_commands(" ".join(tokens[i:]), depth + 1)
            return
        i += positional                                            # timeout 60 / flock FILE
        if name == "flock" and i < len(tokens) and (tokens[i] in ("-c", "--command")):
            yield from split_commands(tokens[i + 1] if i + 1 < len(tokens) else "", depth + 1)
            return                                                 # flock FILE -c 'cmd'
    tokens = tokens[i:]
    if not tokens:
        return
    prog = os.path.basename(tokens[0])
    if prog in SHELLS:
        script = shell_c_script(tokens)
        if script is None and "<<<" in tokens[1:-1]:
            script = tokens[tokens.index("<<<") + 1]               # bash <<< 'git push'
        if script is not None:
            yield from split_commands(script, depth + 1)
            return
    if "<<<" in tokens:                                            # a here-string given to anything else is data
        k = tokens.index("<<<")
        tokens = tokens[:k] + tokens[k + 2:]
    if prog == "eval":
        yield from split_commands(" ".join(tokens[1:]), depth + 1)
        return
    runner = prog in ("npx", "bunx") or (prog in ("pnpm", "yarn") and len(tokens) > 1 and tokens[1] in ("dlx", "exec")) \
        or (prog == "npm" and len(tokens) > 1 and tokens[1] in ("exec", "x"))
    if runner:                                                     # npx pkg / pnpm dlx pkg: the package's program
        rest = tokens[1:]
        if prog in ("pnpm", "yarn", "npm"):
            rest = rest[1:]
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            k += 2 if rest[k] in VALUE_OPTIONS["npx"] else 1
        if k < len(rest):
            yield [package_bin(rest[k])] + rest[k + 1:]
            return
    yield [prog] + tokens[1:]
    if prog in ("pnpm", "yarn"):                                   # yarn <bin> runs node_modules/.bin/<bin>
        k = 1
        while k < len(tokens) and tokens[k].startswith("-"):
            opt = tokens[k].split("=", 1)[0]
            if opt in YARN_PNPM_VALUES and "=" not in tokens[k]:
                k += 2
            elif opt in YARN_PNPM_VALUES or opt in YARN_PNPM_FLAGS:
                k += 1
            else:                                                  # unknown option: which program runs is unclear
                yield [AMBIGUOUS, prog] + tokens[k:]               # blocked only if a rule could match it
                return
        if k < len(tokens) and tokens[k] in ("run", "exec", "dlx") and k + 1 < len(tokens):
            k += 1                                                 # yarn run <bin> also runs a binary
        if k < len(tokens) and tokens[k] not in YARN_PNPM_COMMANDS:
            yield [package_bin(tokens[k])] + tokens[k + 1:]


def shell_c_script(tokens):
    """The script of `bash [options] -c [options] [--] SCRIPT`: the first argument that is not an option once a short
    cluster with `c` was seen (long options like --norc are not -c; -o takes a value). None when the shell runs a
    file or reads stdin."""
    j, want = 1, False
    while j < len(tokens):
        a = tokens[j]
        if a == "--":
            return tokens[j + 1] if want and j + 1 < len(tokens) else None
        if a.startswith("--"):
            j += 2 if a in SHELL_LONG_WITH_VALUE else 1
            continue
        if a[:1] in ("-", "+") and len(a) > 1:
            cluster = a[1:]
            j += 1
            if "o" in cluster or "O" in cluster:
                j += 1                                             # -o pipefail
            want = want or "c" in cluster
            continue
        return a if want else None
    return None


def positionals(prog, args):
    out, opts, skip = [], [], False
    values = VALUE_OPTIONS.get(prog, set())
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("-") and a != "-":
            opts.append(a.split("=", 1)[0])
            if a in values:
                skip = True
            continue
        if prog == "make" and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\??:?=", a):
            continue                                    # make VAR=value
        out.append(a)
    return out, opts


def glob_any(value, patterns):
    pats = patterns if isinstance(patterns, list) else [patterns]
    return any(fnmatch.fnmatchcase(value, p) for p in pats)


def matches(rule, cmd):
    progs = rule["command"] if isinstance(rule["command"], list) else [rule["command"]]
    if cmd[0] == AMBIGUOUS:                                    # any word that could be the program it runs
        words = [w for w in cmd[2:] if not w.startswith("-")]
        return bool(set(progs) & (set(words) | {package_bin(w) for w in words}))
    if cmd[0] not in progs:
        return False
    pos, opts = positionals(cmd[0], cmd[1:])
    for k, want in enumerate(rule.get("args", [])):
        if k >= len(pos) or not glob_any(pos[k], want):
            return False
    if rule.get("flags") and not any(glob_any(o, rule["flags"]) for o in opts):
        return False
    if rule.get("without") and any(glob_any(o, rule["without"]) for o in opts):
        return False                                           # the option that makes the command acceptable is there
    if rule.get("any") and not any(glob_any(a, rule["any"]) for a in cmd[1:]):
        return False
    return True


def load_policy(root):
    p = root / ".agent-kit" / "guard.json"
    if not p.exists():
        return None
    try:
        policy = json.loads(p.read_text())
    except ValueError as e:
        raise GuardError(f"{p} is not valid JSON: {e}") from e
    rules = policy.get("rules")
    if not isinstance(rules, list):
        raise GuardError(f"{p}: `rules` must be a list")
    for i, r in enumerate(rules):
        if not isinstance(r, dict) or "command" not in r or not isinstance(r.get("reason"), str):
            raise GuardError(f"{p}: rules[{i}] needs `command` and `reason`")
        unknown = set(r) - {"id", "command", "args", "flags", "without", "any", "reason"}
        if unknown:
            raise GuardError(f"{p}: rules[{i}] has unknown keys {sorted(unknown)}")
        check_rule_types(r, f"{p}: rules[{i}]")
    return rules


def check_rule_types(r, where):
    """A condition of the wrong type is an error, never a guess: `"args": "push"` would be read letter by letter and
    the rule would match nothing, so the command it was written to block would pass."""
    text = lambda x: isinstance(x, str) and x != ""
    globs = lambda x: text(x) or (isinstance(x, list) and x != [] and all(text(g) for g in x))
    if "id" in r and not text(r["id"]):
        raise GuardError(f"{where}.id must be a non-empty string")
    if not globs(r["command"]):
        raise GuardError(f"{where}.command must be a program name or a non-empty list of names")
    if "args" in r and not (isinstance(r["args"], list) and r["args"] != [] and all(globs(a) for a in r["args"])):
        raise GuardError(f"{where}.args must be a non-empty list, one entry per positional argument, each a pattern or a "
                         'non-empty list of patterns (for one argument write ["push"], not "push")')
    for key in ("flags", "without", "any"):
        if key in r and not globs(r[key]):
            raise GuardError(f"{where}.{key} must be a pattern or a non-empty list of patterns")


def decide(rules, line):
    """(blocked, message) for one command line."""
    for cmd in split_commands(line):
        for r in rules:
            if matches(r, cmd):
                rid = f" [{r['id']}]" if r.get("id") else ""
                if cmd[0] == AMBIGUOUS:
                    shown = " ".join(cmd[1:])[:160]
                    return True, (f"Blocked by this repository's command guard{rid}: `{shown}` has an option the "
                                  "guard does not know, so it cannot tell which program runs, and a rule covers one "
                                  f"of them. {r['reason']}")
                return True, f"Blocked by this repository's command guard{rid}: `{' '.join(cmd)[:160]}`. {r['reason']}"
    return False, ""


def repo_root(cwd):
    """The folder whose `.agent-kit/guard.json` rules this command. In a linked worktree that is the main checkout,
    when it has a policy: the worktree holds whatever revision was checked out there (an old commit, or the branch
    under review), and that copy must not choose the rules. Otherwise the top of the repository `cwd` is in."""
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True)
    top = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else Path(cwd)
    w = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=cwd, capture_output=True, text=True)
    first = next((line[len("worktree "):] for line in w.stdout.splitlines() if line.startswith("worktree ")), "")
    if w.returncode == 0 and first:
        main = Path(first)
        if main != top and (main / ".agent-kit" / "guard.json").exists():
            return main
    return top


def deny(message):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": message}}))


def hook():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        tool_input = payload.get("tool_input") or {}
        line = tool_input.get("command")
        if isinstance(line, list):
            line = " ".join(shlex.quote(x) for x in line)
        if not isinstance(line, str) or not line.strip():
            return 0
        cwd = payload.get("cwd") or os.getcwd()
        rules = load_policy(repo_root(cwd if os.path.isdir(cwd) else os.getcwd()))
        if not rules:
            return 0
        blocked, message = decide(rules, line)
        if blocked:
            deny(message)
        return 0
    except Exception as e:                              # fail closed: an unreadable command or policy is blocked
        msg = f"command guard could not check this command ({type(e).__name__}: {e}); blocked to stay safe"
        deny(msg)
        print(msg, file=sys.stderr)
        return 2


def check(argv):
    line = " ".join(argv)
    rules = load_policy(repo_root(os.getcwd()))
    if not rules:
        print("no policy (.agent-kit/guard.json): allowed")
        return 0
    blocked, message = decide(rules, line)
    print(message if blocked else "allowed")
    return 1 if blocked else 0


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "hook":
        sys.exit(hook())
    if len(sys.argv) >= 2 and sys.argv[1] == "check":
        args = sys.argv[2:]
        if args and args[0] == "--":
            args = args[1:]
        try:
            sys.exit(check(args))
        except GuardError as e:
            print(f"command_guard: {e}", file=sys.stderr)
            sys.exit(2)
    print(__doc__)
    sys.exit(2)


if __name__ == "__main__":
    main()
