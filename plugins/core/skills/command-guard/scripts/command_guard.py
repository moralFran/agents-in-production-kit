#!/usr/bin/env python3
"""Command guard (agent-kit skill core:command-guard): blocks shell commands a repository forbids, before they run.

Runs as a PreToolUse hook on the shell tool in Claude Code and Codex. The repository's policy is
<repo>/.agent-kit/guard.json; without it the guard does nothing. On any internal error it blocks (fails closed).

    command_guard.py hook                    read the hook JSON on stdin (called by the plugin's hooks.json)
    command_guard.py check -- "<command>"    show the decision for one command line (exit 1 when blocked)
    command_guard.py false-block --rule ID [--note TEXT]    record that a block by this rule was wrong
    command_guard.py hook --locked --tool claude|codex      the copy installed by `kit lock`: locked policies only

Locked policies (`kit lock install`, run with sudo) live in a root-owned folder (/Library/AgentKit on macOS,
/opt/agent-kit on Linux; AGENT_KIT_LOCK_ROOT moves it, for tests). Each holds {"repo": <path>, "rules": [...]}. The
root-owned copy of this script, run from Claude Code's managed settings and Codex's system hooks, applies only those.
This copy applies them too, added to the repository's own guard.json: a repository file can add rules, never remove
a locked one.

Every decision in a repository with a policy leaves one line in the user's hook log (~/.agent-kit/log/hooks.jsonl,
see lib/hooklog.py): when, where, allow or deny, and the rule. Never the command.
Trying a new parser: put it next to this file as command_guard_candidate.py. The hook then also asks the candidate,
after its own decision is out, and logs both; a command on which they disagree is kept in guard-shadow.jsonl so it
can become a regression test. The candidate never changes the decision.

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
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

LIB = Path(__file__).resolve().parents[3] / "lib"
LOCK_HOME = {"darwin": "/Library/AgentKit"}.get(sys.platform, "/opt/agent-kit")
# every file `kit lock` installs, except the policies (lock_install.py holds the same list and check)
LOCK_FILES = [LOCK_HOME + "/core/skills/command-guard/scripts/command_guard.py", LOCK_HOME + "/core/lib/hooklog.py",
              LOCK_HOME + "/core/lib/ledger.py", LOCK_HOME + "/bin/lock_admin.py",
              ("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")
              + "/managed-settings.d/50-agent-kit.json", "/etc/codex/hooks.json", "/etc/codex/requirements.toml"]
CANDIDATE = Path(__file__).with_name("command_guard_candidate.py")
CANDIDATE_SECONDS = 2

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
VALUE_OPTIONS = {"git": {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "-m", "--message", "-F",
                         "--file", "--author", "--date"},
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


LITERAL = "\ue000"                                         # a "$" the shell passes on as it is ('$5', \$5)
REPLACED = "$__output__"                                   # stands for a $(command), a `command` or $((1 + 1))


def closing_paren(line, i):
    """Index of the `)` that closes a `$(` whose content starts at i, or None. Quotes hide parentheses."""
    depth, quote = 1, None
    while i < len(line):
        c = line[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            quote = None if c == "'" else quote
        elif line.startswith("$(", i):
            i = closing_paren(line, i + 2)
            if i is None:
                return None
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return i
        i += 1
    return None


def shell_words(line):
    """(the line with each substitution as one unknown word and each literal `$` marked, the commands inside the
    substitutions). None when its quotes or parentheses do not close."""
    out, inner, quote, i = [], [], None, 0
    while i < len(line):
        c = line[i]
        if quote == "'":
            quote = None if c == "'" else quote
            out.append(LITERAL if c == "$" else c)
        elif c == "\\" and i + 1 < len(line):
            out.append(LITERAL if line[i + 1] == "$" else line[i:i + 2])
            i += 1
        elif line.startswith("$(", i):
            end = closing_paren(line, i + 2)
            if end is None:
                return None
            inner.append(line[i + 2:end])
            out.append(REPLACED)
            i = end
        elif c == "`":
            end = i + 1
            while end < len(line) and line[end] != "`":
                end += 2 if line[end] == "\\" else 1
            if end >= len(line):
                return None
            inner.append(line[i + 1:end].replace("\\`", "`"))
            out.append(REPLACED)
            i = end
        else:
            if c == '"':
                quote = None if quote else '"'
            elif c == "'" and not quote:
                quote = c
            out.append(c)
        i += 1
    return None if quote else ("".join(out), inner)


def shown(cmd):
    return " ".join(cmd).replace(LITERAL, "$").replace(REPLACED, "$(...)")[:160]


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
    line, bodies = split_heredoc_bodies(line.replace(LITERAL, "$"))
    for body_line in bodies:
        yield from check_body_line(body_line, depth + 1)
    line, scripts = shell_words(line) or (line, SUBSTITUTION.findall(line) + re.findall(r"`([^`]*)`", line))
    for inner in scripts:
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


def matches_any(value, patterns):
    pats = patterns if isinstance(patterns, list) else [patterns]
    return any(fnmatch.fnmatchcase(value, p) for p in pats)


VARIABLE = re.compile(r"\$([A-Za-z_{(@*#?!$0-9]|$)")     # $x, ${x}, $1, and the "$" a $(...) leaves behind


def is_variable(word):
    return bool(VARIABLE.search(word))


def matches(rule, cmd):
    """True when the rule matches; "var" when it may match, depending on the value of a shell variable the guard
    cannot see (zsh passes `$t` as one word, bash splits it: either way the text does not say what runs); False."""
    progs = rule["command"] if isinstance(rule["command"], list) else [rule["command"]]
    if cmd[0] == AMBIGUOUS:                                    # any word that could be the program it runs
        words = [w for w in cmd[2:] if not w.startswith("-")]
        return bool(set(progs) & (set(words) | {package_bin(w) for w in words}))
    if cmd[0] not in progs:
        return False
    pos, opts = positionals(cmd[0], cmd[1:])
    unknown = False

    def glob_any(word, patterns):                              # a literal "$" is text here
        return matches_any(word.replace(LITERAL, "$"), patterns)
    for k, want in enumerate(rule.get("args", [])):
        if k >= len(pos):
            if not (pos and is_variable(pos[-1])):
                return False
            unknown = True                                     # bash splits the last variable into several words
            break
        if not glob_any(pos[k], want):
            if not is_variable(pos[k]):
                return False
            unknown = True                                     # the rule decides here, on a value the guard cannot read
    if rule.get("flags") and not any(glob_any(o, rule["flags"]) for o in opts):
        if not any(is_variable(a) for a in pos):               # a variable may hold one of the flags
            return False
        unknown = True
    if rule.get("without") and any(glob_any(o, rule["without"]) for o in opts):
        return False                                           # the option that makes the command acceptable is there
    if rule.get("any") and not any(glob_any(a, rule["any"]) for a in cmd[1:]):
        if not any(is_variable(a) for a in pos):
            return False
        unknown = True
    return "var" if unknown else True


def load_policy(root):
    p = root / ".agent-kit" / "guard.json"
    if not p.exists():
        return None
    try:
        policy = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise GuardError(f"{p} is not valid JSON: {e}") from e
    return policy_rules(policy, p)


def policy_rules(policy, p):
    """The rules of a parsed policy, checked; GuardError names `p` for anything malformed."""
    if not isinstance(policy, dict):
        raise GuardError(f"{p}: a policy is a JSON object with `rules`")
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


def decide_rule(rules, line, enter=None):
    """(blocked, message, id of the rule that blocked) for one command line. `enter` (see Entered) adds the rules of
    the locked repositories the line goes into, whatever folder it starts in."""
    try:
        commands = list(split_commands(line))
    except GuardError:
        if not rules and not (enter and enter.named_in(line)):
            return False, "", ""                               # no rule could apply: not ours to judge
        raise
    if enter:
        for cmd in commands:
            enter.follow(cmd)
        rules = rules + enter.rules
    for cmd in commands:
        for r in rules:
            m = matches(r, cmd)
            if m:
                rid = f" [{r['id']}]" if r.get("id") else ""
                if m == "var":
                    return True, (f"Blocked by this repository's command guard{rid}: `{shown(cmd)}` has a shell variable or a "
                                  "$(command) where this rule decides, and the guard cannot see its value (zsh and bash "
                                  f"also split it differently). Write the value itself. {r['reason']}"), r.get("id") or ""
                if cmd[0] == AMBIGUOUS:
                    return True, (f"Blocked by this repository's command guard{rid}: `{shown(cmd[1:])}` has an option the "
                                  "guard does not know, so it cannot tell which program runs, and a rule covers one "
                                  f"of them. {r['reason']}"), r.get("id") or ""
                return True, f"Blocked by this repository's command guard{rid}: `{shown(cmd)}`. {r['reason']}", r.get("id") or ""
    return False, "", ""


def decide(rules, line):
    """(blocked, message) for one command line."""
    return decide_rule(rules, line)[:2]


def lock_home():
    """Where the plugin's copy looks for locked policies. AGENT_KIT_LOCK_ROOT, a prefix for every system path, exists
    for tests. The installed copy never uses this: see installed_home()."""
    prefix = os.environ.get("AGENT_KIT_LOCK_ROOT")
    return Path(prefix + LOCK_HOME) if prefix else Path(LOCK_HOME)


def installed_home():
    """The locked folder of the root-owned copy: the one this script sits in (<lock>/core/skills/command-guard/scripts/).
    No environment variable can point it elsewhere."""
    return Path(__file__).resolve().parents[4]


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


def listed_policy(m, repo):
    """The policy file a manifest has for `repo`, or None. While an install or removal is unfinished, a repository it
    is unlocking still counts: it stays blocked until the end."""
    return m["repos"].get(str(repo)) or m.get("previous_repos", {}).get(str(repo))


def true_path(path):
    """The path of an existing file or folder as the disk has it: links followed and, on macOS, the case and the accents
    of each name as stored, so that one folder always has one path."""
    path = os.path.realpath(path)
    if sys.platform == "darwin":
        import fcntl
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return path
        try:
            found = fcntl.fcntl(fd, 50, b"\0" * 1024).partition(b"\0")[0]          # 50: F_GETPATH
            return os.fsdecode(found) or path
        except OSError:
            return path
        finally:
            os.close(fd)
    return path


def is_git_dir(g):
    """What git itself accepts as a repository folder. An empty `.git` folder is not one: git goes on to the parent."""
    return os.path.lexists(g / "HEAD") and ((g / "commondir").is_file() or ((g / "objects").is_dir() and (g / "refs").is_dir()))


def git_dir(top):
    """The git folder of a checkout (`.git`, or the folder a `.git` file names), or None when there is none."""
    g = top / ".git"
    if g.is_file():
        try:
            text = g.read_text(encoding="utf-8", errors="surrogateescape").strip()
        except OSError:
            return None
        if not text.startswith("gitdir:"):
            return None
        g = Path(true_path(top / text[len("gitdir:"):].strip()))
    return g if is_git_dir(g) else None


def common_dir(top):
    """The folder that a main checkout and its linked worktrees share, or None."""
    g = git_dir(top)
    if g is None:
        return None
    try:
        return true_path(g / (g / "commondir").read_text(encoding="utf-8", errors="surrogateescape").strip())
    except OSError:
        return true_path(g)                              # a main checkout has no `commondir`


def is_linked_worktree(top):
    g = git_dir(top)
    return g is not None and (g / "commondir").is_file()


def find_repo(cwd):
    """The repository `cwd` is in, found without running git: the nearest folder above it that git would take. A linked
    worktree gives its main checkout, when the git folder is the usual <main>/.git. None outside a repository."""
    p = Path(true_path(cwd))
    for d in (p, *p.parents):
        if git_dir(d) is None:
            continue
        common = Path(common_dir(d))
        return common.parent if is_linked_worktree(d) and common.name == ".git" else d
    return None


def locked_repo(m, top):
    """The locked repository that `top` belongs to, or None: itself, or the one it shares its git folder with (a
    worktree of a repository whose git folder is somewhere else)."""
    repos = [*m["repos"], *m.get("previous_repos", {})]
    if str(top) in repos:
        return top
    common = common_dir(top)
    return next((Path(r) for r in repos if common and common_dir(Path(r)) == common), None)


def read_lock(home, required):
    """The lock's manifest. Missing: None for the plugin's copy, which then applies no locked policy; the root-owned copy
    (`required`) blocks, because nothing can say what is locked. Damaged or incomplete: both block."""
    f = home / "MANIFEST.json"
    if not required and not os.path.lexists(f):
        return None
    way = "Run `kit lock status` in a terminal: it prints the way back"
    try:
        m = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GuardError(f"{f} cannot be read: {e}. {way}") from e
    problem = manifest_problem(m)
    if problem:
        raise GuardError(f"{f} cannot be trusted: {problem}. {way}")
    return m


def locked_rules(cwd, locked=False):
    """The locked rules for the repository `cwd` is in, and that repository (or None). `locked`: the root-owned copy is
    asking. It also checks that its policy is the one installed, and counts the policies marked `locked_only` (the
    self-test of `verify`). A file the manifest does not list, or another repository's broken policy, changes nothing."""
    top = find_repo(cwd)
    if top is None:
        return [], None
    home = installed_home() if locked else lock_home()
    m = read_lock(home, required=locked)
    repo = locked_repo(m, top) if m else None
    if repo is None:
        return [], None
    name = listed_policy(m, repo)
    f = home / "policies" / name
    if locked and m["state"] != "installed":
        raise GuardError(f"the lock is in state {m['state']!r} (an install or removal did not finish); "
                         "run the install again or remove it")
    try:
        data = f.read_bytes()
        if locked and hashlib.sha256(data).hexdigest() != m["files"].get(f"{LOCK_HOME}/policies/{name}"):
            raise GuardError(f"the locked policy {name} for {repo} is missing or changed since install")
        policy = json.loads(data)
    except OSError as e:
        raise GuardError(f"the locked policy {name} for {repo} is missing or changed since install ({e})") from e
    except ValueError as e:
        raise GuardError(f"locked policy {f} cannot be read: {e}") from e
    if not isinstance(policy, dict) or policy.get("repo") != str(repo):
        raise GuardError(f"locked policy {f} is not the one of {repo}: it names another repository")
    rules = policy_rules(policy, f)
    if policy.get("locked_only") is True and not locked:
        return [], None
    return rules, repo if rules else None


DIRECTORY_OPTIONS = {"-C", "--directory", "--cwd", "--prefix", "--dir", "--chdir", "-chdir", "--git-dir", "--work-tree"}


class Entered:
    """The locked repositories a command line goes into from another folder: `cd /repo && git push`, `git -C /repo push`.
    Their rules hold for the whole line. A folder in a variable the guard cannot see is not followed."""

    def __init__(self, cwd, locked, here=None):
        self.cwd, self.locked, self.rules, self.repos = cwd, locked, [], []
        self.known = {str(here)}

    def folders(self, cmd):
        program, args = cmd[0], cmd[1:]
        if program in ("cd", "pushd"):
            yield next((a for a in args if not re.fullmatch(r"-[A-Za-z@]*|--", a)), "~"), True
            return
        chained = program in ("git", "make", "gmake")
        base, later = "", []           # git and make: each relative -C goes on from the one before, and git reads
        for k, a in enumerate(args):   # --git-dir and --work-tree from the last one
            name, equals, value = a.partition("=")
            if a.startswith("-C") and len(a) > 2 and chained:
                name, equals, value = "-C", "=", a[2:]
            if name not in DIRECTORY_OPTIONS or not (equals or k + 1 < len(args)):
                continue
            value = value if equals else args[k + 1]
            yield value, False
            if not chained:
                continue
            if name in ("-C", "--directory"):
                if base is not None:
                    value = self.expand(value)
                    base = None if value is None else os.path.join(base, value)
                    if base is not None:
                        yield base, False
            elif base is not None:
                later.append(value)
        for value in later:
            if base:
                yield os.path.join(base, value), False

    def expand(self, word):
        """The word with $HOME and $PWD replaced, or None when another variable decides it."""
        home = os.path.expanduser("~")
        word = re.sub(r"\$(?:HOME\b|\{HOME\})", lambda _: home, word)
        word = re.sub(r"\$(?:PWD\b|\{PWD\})", lambda _: str(self.cwd), word)
        return None if is_variable(word) else word

    def follow(self, cmd):
        for word, moves in self.folders(cmd):
            word = self.expand(word)
            if word is None:
                continue
            path = os.path.join(self.cwd, os.path.expanduser(word.replace(LITERAL, "$")))
            if not os.path.isdir(path):
                continue
            if moves:
                self.cwd = path
            rules, repo = locked_rules(path, self.locked)
            if repo is not None and str(repo) not in self.known:
                self.known.add(str(repo))
                self.repos.append(repo)
                self.rules = self.rules + rules

    def named_in(self, line):
        """Whether a line the guard cannot read names a locked repository."""
        try:
            m = read_lock(installed_home() if self.locked else lock_home(), self.locked)
        except GuardError:
            return False
        return any(r in line for r in (m or {"repos": {}})["repos"])


def rules_for(cwd, root, locked=False):
    """(rules that hold in `cwd`, how many of them are locked, the locked repository it is in or None, Entered or None).
    `root`: where the plugin's copy reads guard.json; the root-owned copy reads none."""
    extra, repo = locked_rules(cwd, locked)
    rules = extra if locked else (load_policy(root) or []) + extra
    installed = locked or os.path.lexists(lock_home() / "MANIFEST.json")
    return rules, len(extra), repo, Entered(cwd, locked, repo) if installed else None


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


def hooklog():
    """The hook log module, or None when it cannot be loaded: the log is never a reason to fail."""
    try:
        if str(LIB) not in sys.path:
            sys.path.insert(0, str(LIB))
        import hooklog as module
        return module
    except Exception:                                   # noqa: BLE001
        return None


def note(payload, result, started, root, hook_name="guard", tool_name=None):
    log = hooklog()
    if log:
        log.record(hook_name, "PreToolUse", payload, result, started, root, tool_name)


def policy_hash(root):
    try:
        return hashlib.sha256((root / ".agent-kit" / "guard.json").read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


def ask_candidate(line, cwd, root, blocked, payload):
    """The candidate guard's decision for the same command, when one is on trial. Runs after the real decision is on
    stdout, in its own process and under a time limit; whatever it does, the decision stands."""
    if not CANDIDATE.is_file():
        return
    log = hooklog()
    if not log:
        return
    started = time.time()
    try:
        r = subprocess.run([sys.executable, str(CANDIDATE), "check", "--", line], cwd=cwd, capture_output=True,
                           text=True, errors="replace", timeout=CANDIDATE_SECONDS)
        # `check` exits 1 for a block, and so does a script that crashes: only its own words count as an answer
        said = r.stdout.strip()
        theirs = ("allow" if r.returncode == 0 and said.endswith("allowed") else
                  "deny" if r.returncode == 1 and said.startswith("Blocked by") else "error")
    except (OSError, subprocess.SubprocessError):
        theirs = "error"
    mine = "deny" if blocked else "allow"
    result = {"result": "error" if theirs == "error" else "agree" if theirs == mine else "disagree",
              "current": mine, "candidate": theirs}
    log.record("guard-candidate", "PreToolUse", payload, result, started, root)
    if result["result"] == "disagree":                  # the one place a command is kept: it is the test to write
        log.write(log.SHADOW, {"v": 1, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "t": round(time.time(), 3),
                               "repo": str(root), "session": str(payload.get("session_id") or ""),
                               "current": mine, "candidate": theirs, "command": line})


def hook(locked=False, tool_name=None):
    """The PreToolUse hook. `locked`: the root-owned copy, which applies only the locked policies and runs no git."""
    started, payload, root = time.time(), {}, None
    name = "guard-locked" if locked else "guard"
    try:
        payload = json.loads(sys.stdin.buffer.read() or b"{}")    # JSON is UTF-8, whatever the locale says
        tool_input = payload.get("tool_input") or {}
        line = tool_input.get("command")
        if isinstance(line, list):
            line = " ".join(shlex.quote(x) for x in line)
        if not isinstance(line, str) or not line.strip():
            return 0
        cwd = payload.get("cwd") or os.getcwd()
        cwd = cwd if os.path.isdir(cwd) else os.getcwd()
        root = None if locked else repo_root(cwd)
        rules, held, repo, enter = rules_for(cwd, root, locked)
        if not rules and not enter:
            return 0
        blocked, message, rule = decide_rule(rules, line, enter)
        if not rules and not enter.repos:
            return 0
        root = (repo or enter.repos[0]) if locked else root
        if blocked:
            deny(message)
        sys.stdout.flush()
        result = {"result": "deny", "rule": rule} if blocked else {"result": "allow"}
        token = re.search(r"agent-kit-lock-selftest-([0-9a-f]{8,32})", line) if rule == "lock-selftest" else None
        if token:                                       # `kit lock verify` tells its own run from any other this way
            result["selftest_token"] = token.group(1)
        if not locked:
            result["policy"] = policy_hash(root)
        held += len(enter.rules) if enter else 0
        if held and not locked:
            result["locked_rules"] = held
        note(payload, result, started, root, name, tool_name)
        if not locked:
            try:                                        # the decision is out: nothing the candidate does may change it
                ask_candidate(line, cwd, root, blocked, payload)
            except Exception:                           # noqa: BLE001
                pass
        return 0
    except Exception as e:                              # fail closed: an unreadable command or policy is blocked
        msg = f"command guard could not check this command ({type(e).__name__}: {e}); blocked to stay safe"
        deny(msg)
        print(msg, file=sys.stderr)
        sys.stdout.flush()
        note(payload, {"result": "error", "error": type(e).__name__}, started, root, name, tool_name)
        return 2


def false_block(argv):
    """Records that a block was wrong, so the scorecard can show it next to the rule's denies."""
    rule, text = "", ""
    while argv:
        a = argv.pop(0)
        if a == "--rule" and argv:
            rule = argv.pop(0)
        elif a == "--note" and argv:
            text = argv.pop(0)
        else:
            raise GuardError(f"false-block: unknown argument {a!r}; use --rule ID [--note TEXT]")
    root = repo_root(os.getcwd())
    rules = (load_policy(root) or []) + locked_rules(os.getcwd())[0]
    if not rules:
        raise GuardError("false-block: this repository has no .agent-kit/guard.json")
    ids = sorted(r["id"] for r in rules if r.get("id"))
    if rule not in ids:
        raise GuardError(f"false-block: --rule must be one of {', '.join(ids)}")
    log = hooklog()
    row = {"v": 1, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "t": round(time.time(), 3), "hook": "guard",
           "event": "false_block", "repo": str(root), "rule": rule, "note": text[:300]}
    if not log or not log.write(log.HOOKS, {**row, "tool": log.tool()}):
        raise GuardError("false-block: the hook log could not be written")
    print(f"recorded: a block by [{rule}] was wrong. `kit scorecard` shows it with the rule's denies.")
    return 0


def check(argv):
    line = " ".join(argv)
    rules, _, _, enter = rules_for(os.getcwd(), repo_root(os.getcwd()))
    blocked, message, _ = decide_rule(rules, line, enter)
    if not rules and not blocked:
        print("no policy (.agent-kit/guard.json): allowed")
        return 0
    print(message if blocked else "allowed")
    return 1 if blocked else 0


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "hook":
        args, locked, tool_name = sys.argv[2:], False, None
        while args:
            a = args.pop(0)
            if a == "--locked":
                locked = True
            elif a == "--tool" and args and args[0] in ("claude", "codex"):
                tool_name = args.pop(0)
            else:                                       # a hook line it does not understand: fail closed
                deny(f"command guard: unknown hook argument {a!r}; blocked to stay safe")
                sys.exit(2)
        sys.exit(hook(locked, tool_name))
    if len(sys.argv) >= 2 and sys.argv[1] == "check":
        args = sys.argv[2:]
        if args and args[0] == "--":
            args = args[1:]
        try:
            sys.exit(check(args))
        except GuardError as e:
            print(f"command_guard: {e}", file=sys.stderr)
            sys.exit(2)
    if len(sys.argv) >= 2 and sys.argv[1] == "false-block":
        try:
            sys.exit(false_block(sys.argv[2:]))
        except GuardError as e:
            print(f"command_guard: {e}", file=sys.stderr)
            sys.exit(2)
    print(__doc__)
    sys.exit(2)


if __name__ == "__main__":
    main()
