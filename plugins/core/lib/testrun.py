"""Declared test plans (D1): what the kit runs to prove red, green and the full suite, and how it reads the result.

A plan is a list of steps. Each step is an argument list run without a shell, in a folder of the copy, with a declared
environment, and is judged by its own evidence: `pytest` (a JUnit report the kit asks for, read case by case) or `exit`
(the exit status only: it proves no test). The whole plan is checked before any project process runs, and a refusal
names the step and a stable code. A legacy `test_command` string is accepted only when it converts exactly; the
converter refuses, it never interprets. See docs/specs/2026-12-15-test-runner-architecture.md.

  {"v": 1, "steps": [{"run": ["pytest", "-q", "--junitxml={report}"], "cwd": "app", "env": {"PYTHONPATH": "src"},
                      "venv": ".venv", "evidence": "pytest"}]}
"""
import json
import os
import re
import xml.etree.ElementTree as ET
from typing import NamedTuple

VERSION = 1
FIELDS = {"run", "cwd", "env", "venv", "python", "evidence"}
EVIDENCE = ("pytest", "exit")
REPORT = "{report}"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"}
# Words that mean something only to a shell: as the program of a step they would run nothing, or something else
BUILTINS = {"exec", "eval", "source", ".", "set", "unset", "trap", "alias", "unalias", "read", "pushd", "popd", "dirs",
            "shopt", "ulimit", "umask", "return", "exit", "shift", "local", "declare", "typeset", "readonly", "let",
            "wait", "builtin", "command", "hash", "type", "jobs", "fg", "bg", "disown", "enable", "history", "fc",
            "caller", "complete", "compgen", "mapfile", "readarray", "getopts", "suspend", "logout", "times"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "select",
            "function", "coproc", "time", "!", "[[", "]]", "{", "}", "in"}


class Refused(Exception):
    """A plan the kit will not run. `step` is 1-based (0: the plan as a whole); `code` is stable, for people and tests."""

    def __init__(self, code, message, step=0):
        super().__init__(message)
        self.code, self.message, self.step = code, message, step

    def __str__(self):
        where = f" at step {self.step}" if self.step else ""
        return f"test plan refused{where} ({self.code}): {self.message}"


class Step(NamedTuple):
    run: tuple
    cwd: str = "."
    env: tuple = ()                 # (name, value) pairs, added to the environment
    venv: str = ""
    python: str = ""
    evidence: str = "exit"
    number: int = 1                 # 1-based position in what the user wrote (a legacy part, or a declared step)
    cd_checks: tuple = ()           # legacy: the folders each `cd` before this step entered, which must exist, in order

    def as_dict(self):
        out = {"run": list(self.run), "evidence": self.evidence}
        if self.cwd != ".":
            out["cwd"] = self.cwd
        if self.env:
            out["env"] = dict(self.env)
        for k in ("venv", "python"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        return out


class Plan(NamedTuple):
    steps: tuple
    source: str                     # "steps" (declared) or "command" (a converted legacy string)
    text: str                       # what the user wrote

    def to_json(self):
        return json.dumps({"v": VERSION, "steps": [s.as_dict() for s in self.steps]}, separators=(",", ":"))

    def stored(self):
        """What a run keeps to run the same plan again: the declared JSON, or the legacy text it converts from."""
        return {"kind": self.source, "text": self.text}


def plan_from_stored(data):
    return parse_steps(data["text"]) if data.get("kind") == "steps" else convert_command(data["text"])


# ------------------------------------------------------------------------------------------- 1. declared plans
def _no_duplicates(pairs):
    seen = {}
    for k, v in pairs:
        if k in seen:
            raise Refused("duplicate-key", f"the key `{k}` appears twice")
        seen[k] = v
    return seen


def _relative(value, what, number):
    norm = os.path.normpath(value) if isinstance(value, str) and value else ""
    if not norm or value.startswith(("/", "~")) or norm == ".." or norm.startswith("../"):
        raise Refused("field", f"`{what}` must be a path inside the copy, got `{value}`", number)
    return norm


def parse_steps(text, source="steps"):
    """A declared plan from its JSON text. Everything not in the format is refused, with the field and step."""
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates)
    except Refused:
        raise
    except ValueError as e:
        raise Refused("json", f"the plan is not valid JSON ({e})") from e
    if not isinstance(data, dict) or set(data) != {"v", "steps"}:
        raise Refused("field", 'the plan must be {"v": 1, "steps": [...]}')
    if data["v"] != VERSION or isinstance(data["v"], bool):
        raise Refused("field", f"`v` must be {VERSION}, got `{data['v']}`")
    if not isinstance(data["steps"], list) or not data["steps"]:
        raise Refused("empty", "the plan has no step")
    steps = []
    for n, raw in enumerate(data["steps"], 1):
        if not isinstance(raw, dict):
            raise Refused("field", "a step must be an object", n)
        unknown = sorted(set(raw) - FIELDS)
        if unknown:
            raise Refused("field", f"unknown field `{unknown[0]}` (known: {', '.join(sorted(FIELDS))})", n)
        run = raw.get("run")
        if not isinstance(run, list) or not run or not all(isinstance(a, str) for a in run) or not run[0]:
            raise Refused("field", "`run` must be a non-empty list of strings, the program first", n)
        if "evidence" not in raw:
            raise Refused("field", f"`evidence` is required: one of {', '.join(EVIDENCE)}", n)
        if raw["evidence"] not in EVIDENCE:
            raise Refused("field", f"`evidence` must be one of {', '.join(EVIDENCE)}, got `{raw['evidence']}`", n)
        env = raw.get("env", {})
        if not isinstance(env, dict) or not all(NAME.match(k) and isinstance(v, str) for k, v in env.items()):
            raise Refused("field", "`env` must map variable names to strings", n)
        cwd = _relative(raw["cwd"], "cwd", n) if "cwd" in raw else "."
        venv = _relative(raw["venv"], "venv", n) if "venv" in raw else ""
        python = _relative(raw["python"], "python", n) if "python" in raw else ""
        if python and os.path.basename(run[0]) not in ("python", "python3"):
            raise Refused("field", "`python` replaces a `python` or `python3` program; this step runs "
                          f"`{run[0]}`", n)
        steps.append(Step(tuple(run), cwd, tuple(sorted(env.items())), venv, python, raw["evidence"], n))
    plan = Plan(tuple(steps), source, text)
    check(plan)
    return plan


# ------------------------------------------------------------------------------------------- 2. legacy strings
def _var(text, i):
    m = re.match(r"\$(\{[^}]*\}?|[A-Za-z_][A-Za-z0-9_]*|.)", text[i:])
    return m.group(0) if m else "$"


def _words(text):
    """(part number, [words]) of a legacy command, one part at a time: words split as a shell would, `&&` between
    parts. Anything a shell would interpret, outside or inside quotes, is refused with the part it is in; a part is
    yielded (and judged by the caller) before the next one is read, so the first problem is the one reported."""
    words, cur, has_word, i, n, part, any_part = [], [], False, 0, len(text), 1, False

    def refuse(code, what):
        raise Refused(code, what, part)

    def end_word():
        nonlocal cur, has_word
        if has_word:
            words.append("".join(cur))
        cur, has_word = [], False

    while i < n:
        c = text[i]
        if c == "\\":
            if i + 1 < n and text[i + 1] == "\n":                # a line continued on the next
                i += 2
                continue
            if i + 1 >= n:
                refuse("shell-operator", "a `\\` ends the command")
            cur.append(text[i + 1])
            has_word, i = True, i + 2
            continue
        if c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                refuse("quote", "a `'` is not closed")
            cur.append(text[i + 1:j])
            has_word, i = True, j + 1
            continue
        if c == '"':
            j, buf = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n and text[j + 1] in '"\\$`':
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
                    j += 2
                    continue
                if text[j] == "`" or text.startswith("$(", j):
                    refuse("substitution", "`$( )` and backquotes run a command whose exit code is lost")
                if text[j] == "$" and j + 1 < n and (text[j + 1] in "{_" or text[j + 1].isalnum() or text[j + 1] in "@*#?$!-"):
                    refuse("variable", f"`{_var(text, j)}` needs a shell to expand; give the value in `env`")
                buf.append(text[j])
                j += 1
            if j >= n:
                refuse("quote", 'a `"` is not closed')
            cur.append("".join(buf))
            has_word, i = True, j + 1
            continue
        if c in " \t":
            end_word()
            i += 1
            continue
        if c == "#" and not has_word:                            # a comment runs to the end of the line
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("&&", i):
            end_word()
            if not words:
                refuse("empty", "a step between `&&` is empty")
            yield part, words
            any_part = True
            words, part, i = [], part + 1, i + 2
            while i < n and text[i] in " \t\n":                   # `&&` may end a line
                i += 1
            if i >= n:
                refuse("empty", "the command ends with `&&`")
            continue
        if c == "\n":
            end_word()
            rest = text[i:].strip()
            if rest and not rest.startswith("#"):
                refuse("shell-operator", "a new line runs the next command whatever the one before returned; join "
                       "the steps with `&&`")
            i += 1
            continue
        if c in "|;&":
            op = text[i:i + 2] if text[i:i + 2] in ("||", ";;", "|&", "&>") else c
            if op == "&>":
                refuse("redirection", "`&>` sends the output elsewhere; the kit reads it itself")
            refuse("shell-operator", f"`{op}` is shell logic: the kit runs each step on its own and stops at the first "
                   "that fails; put the logic in a script")
        if c in "<>":
            refuse("redirection", f"`{c}` needs a shell; the kit reads the output itself, and a report goes in "
                   "`--junitxml={report}`")
        if c in "()":
            refuse("shell-operator", f"`{c}` is shell syntax (a subshell or a group)")
        if c == "`" or text.startswith("$(", i):
            refuse("substitution", "`$( )` and backquotes run a command whose exit code is lost")
        if c == "$":
            refuse("variable", f"`{_var(text, i)}` needs a shell to expand; give the value in `env`")
        if c == "~" and not has_word:
            refuse("variable", "`~` needs a shell to expand; give the path inside the copy")
        if c == "[" and not has_word and text[i + 1:i + 2] in (" ", "\t"):    # the program `[` (test), not a pattern
            cur.append(c)
            has_word, i = True, i + 1
            continue
        if c in "*?[":
            refuse("glob", f"`{c}` needs a shell to expand the file names; name the files or a folder")
        if c == "{" and not has_word and (i + 1 >= n or text[i + 1] in " \t\n"):
            refuse("shell-operator", "`{ }` is shell syntax (a group)")
        cur.append(c)
        has_word, i = True, i + 1
    end_word()
    if words:
        yield part, words
    elif any_part:
        refuse("empty", "the command ends with `&&`")


def convert_command(text):
    """The plan a legacy `test_command`/`--test-cmd` string means, or Refused. Only direct calls joined by `&&`, with
    `VAR=x` before a call, `cd DIR` and `export VAR=x` between them; nothing a shell would have to interpret."""
    if not (text or "").strip():
        raise Refused("empty", "the test command is empty")
    steps, cwd, env, entered, last_cd = [], ".", {}, [], 0
    for part, words in _words(text):
        local = {}
        while words and "=" in words[0] and NAME.match(words[0].split("=", 1)[0]):
            k, v = words.pop(0).split("=", 1)
            local[k] = v
        if not words:
            if local:
                raise Refused("shell-builtin", "a step that only sets variables changes nothing in a later step; use "
                              "`export VAR=x`", part)
            raise Refused("empty", "a step is empty", part)
        program = words[0]
        if program == "cd":
            if len(words) != 2 or local or words[1] == "-":
                raise Refused("shell-builtin", "`cd` takes exactly one folder", part)
            if words[1].startswith(("/", "~")):
                raise Refused("field", "`cd` must stay inside the copy", part)
            cwd = _relative(os.path.join(cwd, words[1]), "cd", part)
            entered.append(cwd)                         # bash stops here when the folder is missing: so does the kit
            last_cd = part
            continue
        if program == "export":
            if local or len(words) < 2 or not all("=" in w and NAME.match(w.split("=", 1)[0]) for w in words[1:]):
                raise Refused("shell-builtin", "`export` must set values: `export VAR=x`", part)
            env.update(w.split("=", 1) for w in words[1:])
            continue
        if program in BUILTINS or program in KEYWORDS:
            raise Refused("shell-builtin" if program in BUILTINS else "shell-operator",
                          f"`{program}` means something only to a shell; the kit runs programs, without a shell", part)
        if os.path.basename(program) in SHELLS and any(w.startswith("-") and "c" in w.lstrip("-") and not w.startswith("--")
                                                       for w in words[1:]):
            raise Refused("nested-shell", f"`{program} -c` runs shell logic the kit cannot see; put it in a script "
                          "file, or give the steps directly", part)
        step = Step(tuple(words), cwd, tuple(sorted({**env, **local}.items())), number=part, cd_checks=tuple(entered))
        steps.append(step._replace(evidence="pytest" if runner_of(step) else "exit"))
        entered = []
    if not steps:
        raise Refused("empty", "the command runs no program")
    if entered:
        raise Refused("shell-builtin", "a `cd` after the last step changes nothing the kit runs", last_cd)
    plan = Plan(tuple(steps), "command", text)
    check(plan)
    return plan


# ------------------------------------------------------------------------------------------- 3. checks and runners
def runner_of(step):
    """"pytest" when the step itself starts pytest (`pytest`, `py.test`, `python -m pytest`), else ""."""
    run = list(step.run)
    if os.path.basename(run[0]) in ("pytest", "py.test"):
        return "pytest"
    if (re.fullmatch(r"python[\d.]*|pypy[\d.]*", os.path.basename(run[0])) or step.python) and run[1:3] == ["-m", "pytest"]:
        return "pytest"
    return ""


def report_options(step):
    """[(first index, number of words, path)] of every --junitxml option of the step; after `--` there are only files."""
    run, out = list(step.run), []
    run = run[:run.index("--")] if "--" in run else run
    for k, a in enumerate(run):
        for name in ("--junitxml", "--junit-xml"):
            if a == name and k + 1 < len(run):
                out.append((k, 2, run[k + 1]))
            elif a.startswith(name + "="):
                out.append((k, 1, a.split("=", 1)[1]))
    return out


def report_option(step):
    """(index in run, path) of the step's own --junitxml option, or (None, None)."""
    found = report_options(step)
    return (found[0][0], found[0][2]) if found else (None, None)


def with_report(step, path):
    """The step's arguments with its report written to `path`, a fresh file of the kit: an own --junitxml option is
    replaced (the kit never writes or removes a path the project chose), and the report names each case's file."""
    run = list(step.run)
    for k, n, _ in reversed(report_options(step)):
        del run[k:k + n]
    at = run.index("--") if "--" in run else len(run)
    return run[:at] + [f"--junitxml={path}", "-o", "junit_family=xunit1"] + run[at:]


def check(plan):
    """Problems of a plan that do not depend on the copy: evidence that the step cannot give, a report the runner is
    told not to write, a placeholder outside a pytest step."""
    for s in plan.steps:
        values = [*s.run, *(k for k, _ in s.env), *(v for _, v in s.env), s.cwd, s.venv, s.python]
        if any("\0" in v for v in values):
            raise Refused("field", "a NUL character cannot be passed to a program", s.number)
        pytest = runner_of(s) == "pytest"
        if s.evidence == "pytest" and not pytest:
            raise Refused("evidence", f"evidence `pytest` needs a step that starts pytest itself; `{s.run[0]}` does "
                          "not (use `exit`, which proves no test)", s.number)
        if any(REPORT in a for a in s.run) and not (pytest and s.evidence == "pytest"):
            raise Refused("field", f"`{REPORT}` is only for a pytest step with evidence `pytest`", s.number)
        if pytest and s.evidence == "pytest":
            if "no:junitxml" in s.run:
                raise Refused("no-report", "`-p no:junitxml` turns off the report the kit reads", s.number)
            if len(report_options(s)) > 1:
                raise Refused("field", "the step names more than one JUnit report; keep one, or none", s.number)
            _, path = report_option(s)
            if path is not None and path != REPORT and (os.path.isabs(path) or ".." in path.split("/")):
                raise Refused("field", f"the report `{path}` must be inside the copy, or `{REPORT}`", s.number)
    return plan


def reproducer_problem(plan):
    """Why a plan cannot prove red and green (bug-fix needs a step whose runner the kit reads), or None."""
    proving = [s for s in plan.steps if s.evidence == "pytest"]
    if not proving:
        last = next((s for s in plan.steps if runner_of(s) == "pytest"), None)
        if last:
            return Refused("no-adapter", "no step can prove a test: the pytest step is declared with evidence `exit`; "
                           "declare it with evidence `pytest`", last.number)
        last = plan.steps[-1]
        what = f"`{os.path.basename(last.run[0])}`"
        return Refused("no-adapter", f"no step can prove a test: {what} has no adapter yet (this version reads pytest "
                       "only), and an `exit` step proves no test. `bugfix.py start --verifier-reads-output` runs it and "
                       "has the verifier read the output", last.number)
    return None


def plan_from_profile(meta):
    """The plan of the profile's full suite: `test_steps` (declared) or `test_command` (legacy), never both; None
    when the profile has neither. Refused when it is invalid."""
    steps, cmd = meta.get("test_steps"), meta.get("test_command")
    if steps not in (None, "") and cmd not in (None, ""):
        raise Refused("mixed", "the profile has both `test_steps` and `test_command`; keep one")
    if steps not in (None, ""):
        if not isinstance(steps, str):
            raise Refused("field", "`test_steps` must be one line of JSON, in single quotes")
        return parse_steps(steps)
    if "test_steps" in meta:
        raise Refused("field", "`test_steps` is empty; it must be one line of JSON, in single quotes (an indented "
                      "block is not read)")
    return convert_command(cmd) if cmd not in (None, "") else None


def plan_from_json(text):
    return parse_steps(text, source="steps")


def describe(step):
    return " ".join(step.run)


# ------------------------------------------------------------------------------------------- 4. evidence
class Case(NamedTuple):
    id: str
    outcome: str                    # pass | fail | error | skip
    file: str = ""                  # the test's file as the report names it, from a root the report does not give
    files: tuple = ()               # every file of the copy that can be it (case_files)


class StepResult(NamedTuple):
    step: Step
    code: int
    output: str                     # the whole output, colours removed
    cases: tuple = ()               # pytest steps: every case of the report
    problem: str = ""               # why the evidence cannot be used ("" when it can, or for an `exit` step)


PYTEST_EXITS = {0: "", 1: "", 2: "pytest was interrupted", 3: "pytest had an internal error",
                4: "pytest's command line is wrong", 5: "pytest collected or selected no test"}


def read_report(path):
    """(cases, problem) from a JUnit report written by pytest."""
    try:
        root = ET.parse(path).getroot()
    except FileNotFoundError:
        return (), "pytest wrote no report (a plugin, a config or a crash stopped it)"
    except (ET.ParseError, OSError) as e:
        return (), f"the report cannot be read ({e})"
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    cases, seen, declared = [], set(), 0
    for suite in suites:
        try:
            declared += int(suite.get("tests", "0"))
            counts = {k: int(suite.get(k)) for k in ("failures", "errors", "skipped") if suite.get(k) is not None}
        except ValueError:
            return (), "the report has a count that is not a number"
        mine = []
        for tc in suite.findall("testcase"):
            tags = {c.tag for c in tc}
            outcome = "fail" if "failure" in tags else "error" if "error" in tags else "skip" if "skipped" in tags else "pass"
            cid = f"{tc.get('classname', '')}::{tc.get('name', '')}"
            if cid in seen:
                return (), f"the report lists `{cid}` twice"
            seen.add(cid)
            mine.append(Case(cid, outcome, tc.get("file", "")))
        found = {"failures": sum(c.outcome == "fail" for c in mine), "errors": sum(c.outcome == "error" for c in mine),
                 "skipped": sum(c.outcome == "skip" for c in mine)}
        wrong = [k for k, v in counts.items() if v != found[k]]
        if wrong:
            return (), f"the report declares {wrong[0]}={counts[wrong[0]]} but lists {found[wrong[0]]}"
        cases += mine
    if len(cases) != declared:
        return (), f"the report is incomplete ({len(cases)} cases, {declared} declared)"
    return tuple(cases), ""


def judge_pytest(step, code, output, report):
    """The evidence of a pytest step: its cases, or why they cannot be used. Exit status and report must agree."""
    cases, problem = read_report(report)
    if PYTEST_EXITS.get(code):                              # pytest says itself that the tests did not run
        problem = PYTEST_EXITS[code]
    elif code in (126, 127):
        problem = f"the program could not be run (exit {code}: not found, or not executable)"
    elif not problem and code not in PYTEST_EXITS:
        problem = f"pytest ended with {code}, which is not a result of the tests"
    failed = [c for c in cases if c.outcome in ("fail", "error")]
    if not problem and code == 0 and failed:
        problem = f"pytest exited 0, yet its report shows {failed[0].id} as {failed[0].outcome}"
    if not problem and code == 1 and not failed:
        problem = "pytest exited 1, yet its report shows no failed test"
    if not problem and not cases:
        problem = "the report has no test case"
    return StepResult(step, code, output, cases if not problem else (), problem)


def outcome_of(cases, cid):
    return next((c.outcome for c in cases if c.id == cid), "missing")


def text(output):
    return ANSI.sub("", output or "")
