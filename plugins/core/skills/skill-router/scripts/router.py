#!/usr/bin/env python3
"""Skill router (agent-kit skill core:skill-router): reminds the agent to use the kit's skills, in Claude Code and Codex.

    router.py hook session-start     the rule and the catalog of this plugin's skills (hook JSON on stdin)
    router.py hook subagent-start    the same for a subagent, plus the reminder to follow the repository's rules
    router.py hook prompt            per prompt: the skills that fit it, or a one-line reminder (hook JSON on stdin)
    router.py check "<prompt>"       show what the prompt hook would say
    router.py measure PROMPTS.json   how often each skill fires on a JSON list of real prompts, with every hit

The user opts out per request ("sem skill", "no skills", "sem pr-review") or per repository (`skill_routing: false` in
.agent-kit/project.md). The router is a hint, not a control: on any error it says nothing and lets the prompt through.
"""
import functools
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
SKILLS = SKILL.parent
sys.path.insert(0, str(SKILLS.parent / "lib"))
import hooklog  # noqa: E402
import xvendor as xv  # noqa: E402  (shared profile parser)


@functools.cache  # One script invocation. The next prompt starts a fresh process.
def routes():
    """Read when needed, inside the hook's error handling: a broken routes.json must not crash the script on import."""
    return json.loads((SKILL / "routes.json").read_text())


NEGATION = r"(sem|without|no|skip|pula|pular|n[aã]o (precisa|quero|use|usa|usar)( de| do| da| o| a)?)"


def tool():
    """Codex exports PLUGIN_ROOT to plugin hooks; Claude Code does not."""
    return "codex" if os.environ.get("PLUGIN_ROOT") else "claude-code"


def skill_ref(name):
    return f"the `{name}` skill" if tool() == "codex" else f"`core:{name}`"


def repo_root(cwd):
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True,
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return Path(r.stdout.strip()) if r.returncode == 0 else Path(cwd)


def routing_off(root):
    return xv.profile_flag(root, "skill_routing") is False


def catalog():
    # The host already exposes descriptions. Route particular prompts with routes.json.
    return ", ".join(skill_ref(d.name) for d in sorted(SKILLS.iterdir())
                     if d.name != SKILL.name and (d / "SKILL.md").is_file())


def session_text():
    return ("Skills (agent-kit): invoke any matching installed skill first and follow its steps, even when unnamed. "
            "Skip a skill only when the user says so (e.g. 'no skills', 'sem pr-review'). "
            "Explain any other skip in one line.\nThis kit's skills: " + catalog())


def subagent_text():
    return "\n".join([
        "agent-kit subagent rules: you are a subagent, and the main agent's rules apply to you unchanged. Follow the "
        "repository's agent instructions (the root AGENTS.md or CLAUDE.md and the area files it lists; if you have not "
        "read the root file in this run, read it before acting). The same command guard, permissions and project "
        "memory apply to your commands.",
        session_text()])


def opted_out(prompt):
    return any(re.search(p, prompt, re.I) for p in routes()["opt_out"])


def matches(prompt):
    found = []
    for r in routes()["routes"]:
        names = "|".join(re.escape(n) for n in r["names"])
        if re.search(rf"\b{NEGATION} (o |a |the )?({names})\b", prompt, re.I):
            continue                                     # "sem pr-review", "no bug-fix"
        if any(re.search(p, prompt, re.I) for p in r["match"]):
            found.append(r)
    return found


def prompt_text(prompt):
    if opted_out(prompt):
        return ""
    found = matches(prompt)
    if not found:
        return ("Skill check: if an available skill fits this request, use it; skip it only if the user said not "
                "to.")
    hits = "; ".join(f"{skill_ref(r['skill'])} ({r['use']})" for r in found[:3])
    return (f"Skill check: this request may fit {hits}. If it is that kind of work, invoke the skill before acting "
            "and follow it; skip it only if the user said not to.")


def emit(event, text):
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))


HOOK_EVENTS = {"session-start": "SessionStart", "subagent-start": "SubagentStart", "prompt": "UserPromptSubmit"}


def hook(event):
    """Fails open but never in silence: an error does not block the prompt or the session, and the hook says so to the
    user and to the agent instead of leaving them without the skill rule unknowingly."""
    started, payload, root = time.time(), {}, None

    def note(result):                                     # the hook log: where the router ran and what it pointed at
        hooklog.record("router", HOOK_EVENTS[event], payload, result, started, root)
    try:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            payload = {}                                  # an unreadable payload has no prompt to route
        cwd = payload.get("cwd") or os.getcwd()
        root = repo_root(cwd if os.path.isdir(cwd) else os.getcwd())
        if routing_off(root):
            note({"result": "off"})
            return
        skills = []
        if event == "session-start":
            text = session_text()
        elif event == "subagent-start":
            text = subagent_text()
        else:
            prompt = payload.get("prompt") or payload.get("user_prompt") or ""
            text = prompt_text(prompt) if isinstance(prompt, str) and prompt.strip() else ""
            if text and isinstance(prompt, str):
                skills = [r["skill"] for r in matches(prompt)[:3]]
        emit(HOOK_EVENTS[event], text)
        sys.stdout.flush()
        note({"result": "context" if text else "silent", "chars": len(text), **({"skills": skills} if skills else {})})
    except Exception as e:                                # a hint must never block the user's prompt
        note({"result": "error", "error": type(e).__name__})
        why = f"{type(e).__name__}: {e}"
        print(f"skill-router: {why}", file=sys.stderr)
        warning = (f"agent-kit: the skill-router hook failed ({why[:300]}), so the rule to use the installed skills "
                   "was not added here. Skills still work when invoked by name.")
        print(json.dumps({"systemMessage": warning, "hookSpecificOutput": {
            "hookEventName": HOOK_EVENTS[event],
            "additionalContext": warning + " Tell the user about this once, and still use a skill that fits."}}))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "hook" and sys.argv[2] in ("session-start", "subagent-start", "prompt"):
        hook(sys.argv[2])
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "check":
        print(prompt_text(" ".join(sys.argv[2:])) or "(opted out: nothing added)")
        return
    if len(sys.argv) == 3 and sys.argv[1] == "measure":
        prompts = json.loads(Path(sys.argv[2]).read_text())
        if not isinstance(prompts, list):
            print("measure: the file must hold a JSON list of prompt strings", file=sys.stderr)
            sys.exit(2)
        skipped = sum(1 for p in prompts if not isinstance(p, str))
        prompts = [p for p in prompts if isinstance(p, str)]
        hits, fired_ids = {}, set()
        for n, p in enumerate(prompts):                         # counted per prompt, so repeats count each time
            if not opted_out(p):
                for r in matches(p):
                    hits.setdefault(r["skill"], []).append(p)
                    fired_ids.add(n)
        fired = len(fired_ids)
        if skipped:
            print(f"measure: skipped {skipped} entr{'y' if skipped == 1 else 'ies'} that are not strings")
        print(f"{len(prompts)} prompts; {fired} ({100 * fired / max(len(prompts), 1):.0f}%) name a skill")
        for skill, ps in sorted(hits.items(), key=lambda x: -len(x[1])):
            print(f"\n{skill} ({len(ps)}):")
            for p in ps:
                print(f"  - {' '.join(p.split())[:160]}")
        return
    if len(sys.argv) == 2 and sys.argv[1] == "catalog":
        print(session_text())
        return
    print(__doc__)
    sys.exit(2)


if __name__ == "__main__":
    main()
