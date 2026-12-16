"""command_guard.py: parsing of compound and wrapped commands, policy rules, the hook contract, fail-closed."""
import json
import sys
import unittest

from helpers import KIT, RepoCase

GUARD = KIT / "plugins" / "core" / "skills" / "command-guard" / "scripts" / "command_guard.py"
POLICY = {"rules": [
    {"id": "git-write", "command": "git",
     "args": [["add", "commit", "push", "pull", "stash", "checkout", "switch", "merge", "rebase", "reset", "revert",
               "cherry-pick", "clean", "rm", "mv", "apply", "am", "tag", "restore"]],
     "reason": "Git is read-only for agents."},
    {"id": "git-branch-write", "command": "git", "args": ["branch"], "flags": ["-d", "-D", "-m", "-M", "--delete"],
     "reason": "Git is read-only for agents."},
    {"id": "deploy", "command": "make", "any": ["firebase-deploy*", "deploy-*", "release-*", "*-rollback"],
     "reason": "Deploys need a person."},
    {"id": "firebase-deploy", "command": "firebase", "args": [["deploy", "functions:delete"]],
     "reason": "Use the make targets, run by a person."},
    {"id": "gcloud-write", "command": "gcloud", "any": ["deploy", "delete"], "reason": "Read-only cloud access."},
    {"id": "bare-flutter", "command": ["flutter", "dart"], "reason": "Use fvm flutter / fvm dart."},
    {"id": "pnpm-publish", "command": ["pnpm", "yarn"], "args": ["publish"], "reason": "Releases are manual."}]}

BLOCKED = [
    "git push", "git push origin main", "git -C /tmp/x commit -m 'x'", "git -c user.name=x commit -am y",
    "make test && git push", "make test; git stash", "make test || git reset --hard", "true | git add -A",
    "bash -c 'git commit -m x'", "sh -lc \"cd app && git checkout main\"", "echo $(git stash)", "echo `git tag v1`",
    "FOO=1 git push", "env GIT_DIR=x git push", "sudo git push", "(cd lib && git restore .)",
    "git branch -D old", "make firebase-deploy-cf NAME=fn", "make NAME=fn firebase-deploy-cf", "make -C . deploy-landing",
    "make release-stores NOTES=x", "make functions-rollback VERSION=1", "firebase deploy --only rules",
    "npx firebase deploy --only functions", "npx -y firebase-tools@13 deploy", "gcloud functions deploy x",
    "gcloud run services delete svc --region us", "flutter test", "dart format lib", "eval 'git push'",
    "git status\ngit push",
    # reported bypasses (review of 10/12) and their relatives
    "if git push; then echo ok; fi", "bash --norc -c 'git push'", "bash --login -o pipefail -c 'git push'",
    "timeout 60 git push", "timeout -s KILL 60 git push", "nice -n 10 git push", "echo x | xargs git push",
    "for r in a b; do git push; done", "while true; do git push; done", "! git push", "f() { git push; }; f",
    "env -S 'git push'", "flock /tmp/lock git push", "sudo -u root git push", "until git push; do sleep 1; done",
    "pnpm publish", "yarn publish --tag next", "pnpm dlx firebase-tools deploy", "npm exec firebase-tools deploy",
    "bash <<'EOF'\ngit push\nEOF", "sh -s <<EOF\ngit status\ngit push\nEOF", "cat <<EOF\nnote $(git push)\nEOF",
    "bash <<< 'git push'", "cat <<-EOF\n\tline\n\tEOF\ngit push",
    # review of 10/12 (second round): cases the previous parser blocked and the first heredoc version let through
    'echo "<<EOF"\ngit push', "# cat <<EOF\ngit push", "echo $((x<<y))\ngit push",
    "cat <<'EOF' | bash\ngit push\nEOF", "cat <<'EOF' | sudo bash -s\ngit push\nEOF",
    "sudo bash <<'EOF'\ngit push\nEOF", "timeout 5 bash <<EOF\ngit push\nEOF", "bash 2>&1 <<EOF\ngit push\nEOF",
    "eval $(cat <<'EOF'\ngit push\nEOF\n)", 'bash -c "$(cat <<\'EOF\'\ngit push\nEOF\n)"',
    "bash 2>&1 -c 'git push'", "yarn firebase deploy", "pnpm firebase deploy", "yarn --silent firebase deploy",
    "watch 'git push'", "watch -n 5 git push", "flock /tmp/l -c 'git push'", "env -S'git push'",
    "bash <<<'git push'", "cat <<'EOF' | unknown-tool\ngit push\nEOF",
    # review of 10/12 (third round): heredoc bodies are always checked; redirections; flock; bash -c options
    "cat <<EOF-x\nEOF\ngit push\nEOF-x", 'cat <<E"O"F\nx\nEOF\ngit push', "x=$(cat <<EOF\ngit push\nEOF\n)",
    "cat <<'EOF' > >(bash)\ngit push\nEOF", "cat <( git push )",
    "git push&>/dev/null", "git push>/dev/null", ">/dev/null git push", "2>/dev/null git push",
    "flock /tmp/l git -c x=y push", "flock -n /tmp/l -c 'git push'", "flock -c 'git push' /tmp/l",
    "bash -c -x 'git push'", "bash -c -- 'git push'", "cat <<'EOF'\nit's done; git push\nEOF",
    "cat <<'EOF'\n$(git push) runs nowhere, but a body is always checked\nEOF",
    # review of 10/12 (fourth round)
    "cat <<EOF\ngit \\\npush\nEOF", "timeout 60 >/dev/null git push", "timeout 60 2>/dev/null git push",
    "function f { git push; }", "function f() { git push; }", "coproc g { git push; }",
    "yarn --cwd app firebase deploy", "pnpm -C app firebase deploy", "pnpm --filter web firebase deploy",
    "yarn run firebase deploy", "pnpm --dir=app exec firebase deploy", "cat <<< x\ngit push",
    "yarn --mystery x firebase deploy",                     # unknown option, and a rule covers firebase
]
# Commands the parser cannot read are denied as a whole (exit 2 from `check`, deny from the hook).
UNREADABLE = ["echo $'it\\'s <<EOF'\ngit push", "echo 'unclosed", "true&&>/dev/null git push",
              "true;>/dev/null git push", "timeout --weird 60 git push", "sudo --brand-new-flag git push"]
ALLOWED = [
    "git status", "git log --oneline -5", "git diff HEAD~1", "git branch", "git branch -a", "git show HEAD",
    "make test-functions TEST=x", "make flutter-test", "make functions-version-stamp SUMMARY=x", "fvm flutter test",
    "fvm dart format lib/x.dart", "echo 'git push is forbidden'", "gcloud logging read 'x' --limit 5",
    "firebase emulators:start", "ls -la && cat README.md", "python3 -c 'print(1)'", "grep -rn 'git push' docs",
    "bash scripts/run.sh", "bash --norc scripts/run.sh", "timeout 60 make test-functions", "echo 'if git push'",
    "nice -n 5 make flutter-test", "if git diff --quiet; then echo clean; fi", "for f in a b; do echo $f; done",
    "pnpm install", "yarn add left-pad", "pnpm dlx prettier --check .",
    "cat <<'EOF' > notes.md\nit's a note that mentions git push\nEOF",
    "python3 - <<'EOF'\nprint(\"it's fine\")\nimport subprocess  # git push in a comment\nEOF",
    "cat <<'EOF' | tee out.txt\nit's text about git push\nEOF", "gh pr create --body-file - <<'EOF'\nit's done\nEOF",
    "yarn test", "pnpm run build", "yarn add -D jest", "make test 2>&1 | tail -5",
    "cat <<'EOF'\nit's about git push, in prose\nEOF", "git status >/dev/null 2>&1", "git log > /tmp/log.txt",
    "flock /tmp/l make test", "bash -c 'echo ok' 2>&1",
    "timeout --foreground 60 make test", "timeout -s KILL 60 make test", "sudo -E make test", "nice -n10 make test",
    "stdbuf -oL make test", "yarn --cwd app install", "pnpm -C app test", "pnpm --filter web run build",
    "echo $((1 << 2))", "(( x << 2 )); echo ok", "cat <<< 'a here-string'", "make test 2>&1 >/dev/null",
    "pnpm --version", "yarn --immutable", "yarn --mystery x lint",  # unknown option, but no rule could match
]


class Guard(RepoCase):
    def setUp(self):
        super().setUp()
        self.write(".agent-kit/guard.json", json.dumps(POLICY))

    def check(self, line):
        return self.run_script(GUARD, "check", "--", line)

    def hook(self, payload):
        r = self.run_script(GUARD, "hook", stdin=json.dumps(payload))
        return r, (json.loads(r.stdout) if r.stdout.strip() else None)

    def test_a_shell_variable_where_a_rule_decides_is_blocked(self):
        """Spec failure-catalogue-gaps, AC-5 (case 11: zsh passes `$t` as one word, bash splits it)."""
        for line in ("make -n $t", "make ${TARGET}", "make -n $(echo deploy-x)", "git $sub origin main",
                     "git branch $flags feature", "firebase $what"):
            with self.subTest(line=line):
                r = self.check(line)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("shell variable", r.stdout)
        for line in ("git log $ref", "git diff $base..HEAD", "make -j$(nproc) test", "echo $HOME", "fvm flutter test $args"):
            with self.subTest(line=line):
                r = self.check(line)
                self.assertEqual(r.returncode, 0, r.stdout)

    def test_a_dry_run_of_a_blocked_target_is_blocked_too(self):
        """Spec failure-catalogue-gaps, AC-5 (case 12: `make -n` still runs $(MAKE) lines and $(shell ...))."""
        for line in ("make -n deploy-x", "make --dry-run firebase-deploy-cf", "make -n -C app release-1"):
            with self.subTest(line=line):
                self.assertEqual(self.check(line).returncode, 1)

    def test_blocked_commands(self):
        for line in BLOCKED:
            with self.subTest(line=line):
                r = self.check(line)
                self.assertEqual(r.returncode, 1, f"{line!r} was allowed: {r.stdout}{r.stderr}")
                self.assertIn("Blocked", r.stdout)

    def test_unreadable_commands_are_denied(self):
        for line in UNREADABLE:
            with self.subTest(line=line):
                self.assertEqual(self.check(line).returncode, 2)
                r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": line}})
                self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allowed_commands(self):
        for line in ALLOWED:
            with self.subTest(line=line):
                r = self.check(line)
                self.assertEqual(r.returncode, 0, f"{line!r} was blocked: {r.stdout}{r.stderr}")

    def test_hook_denies_with_the_reason_in_both_tools_shape(self):
        r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "git push"}})
        self.assertEqual(r.returncode, 0)
        spec = out["hookSpecificOutput"]
        self.assertEqual(spec["permissionDecision"], "deny")
        self.assertIn("Git is read-only for agents.", spec["permissionDecisionReason"])
        self.assertIn("[git-write]", spec["permissionDecisionReason"])

    def test_hook_allows_silently_and_accepts_list_commands(self):
        r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "git status"}})
        self.assertIsNone(out)
        r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo),
                            "tool_input": {"command": ["bash", "-lc", "git push"]}})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_no_policy_means_no_guard(self):
        (self.repo / ".agent-kit" / "guard.json").unlink()
        r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "git push"}})
        self.assertIsNone(out)
        self.assertEqual(r.returncode, 0)

    def test_fails_closed_on_a_broken_policy_or_command(self):
        self.write(".agent-kit/guard.json", "{not json")
        r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "ls"}})
        self.assertEqual(r.returncode, 2)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.write(".agent-kit/guard.json", json.dumps(POLICY))
        r, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "echo 'unclosed"}})
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not check", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_policy_with_unknown_keys_is_rejected(self):
        self.write(".agent-kit/guard.json", json.dumps({"rules": [{"command": "git", "reason": "r", "decison": "x"}]}))
        r = self.check("git status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown keys", r.stderr)

    def test_a_condition_of_the_wrong_type_is_rejected_not_misread(self):
        # "args": "push" used to load and be read letter by letter, so the rule matched nothing and `git push` passed
        ok = {"command": "git", "reason": "r"}
        bad = [("args", "push"), ("args", []), ("args", [["push"], 3]), ("args", [[]]), ("args", [""]), ("flags", 5),
               ("flags", ["-D", None]), ("without", {"x": 1}), ("any", [["deploy"]]), ("any", ""), ("command", []),
               ("command", ["git", 1]), ("command", ""), ("id", 7)]
        for key, value in bad:
            self.write(".agent-kit/guard.json", json.dumps({"rules": [dict(ok), {**ok, key: value}]}))
            r = self.check("git push")
            self.assertEqual(r.returncode, 2, f"{key}={value!r} was accepted: {r.stdout}{r.stderr}")
            self.assertIn(f"rules[1].{key}", r.stderr)
            h, out = self.hook({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "ls"}})
            self.assertEqual(h.returncode, 2, f"{key}={value!r}")
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        for key, value in (("args", ["push"]), ("args", [["push", "pull"], "origin"]), ("flags", "-f"), ("any", ["push"])):
            self.write(".agent-kit/guard.json", json.dumps({"rules": [{**ok, key: value}]}))
            self.assertEqual(self.check("git push -f origin").returncode, 1, f"{key}={value!r} did not block")

    def test_without_blocks_a_command_that_lacks_the_required_option(self):
        policy = {"rules": [{"id": "wt-detached", "command": "git", "args": ["worktree", "add"],
                             "without": ["--detach", "-d"], "reason": "Detached worktrees only."}]}
        self.write(".agent-kit/guard.json", json.dumps(policy))
        for line in ("git worktree add ../wt main", "git worktree add ../wt", "git worktree add -b x ../wt main",
                     "cd x && git worktree add ../wt"):
            self.assertEqual(self.check(line).returncode, 1, line)
        for line in ("git worktree add --detach ../wt main", "git worktree add -d ../wt main", "git worktree list",
                     "git worktree remove ../wt", "git status"):
            self.assertEqual(self.check(line).returncode, 0, line)

    def test_a_linked_worktree_is_ruled_by_the_main_checkouts_policy(self):
        """The worktree holds another revision's files; its copy of the policy, or the lack of one, does not count."""
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "policy")
        wt = self.tmp / "wt"
        self.git("worktree", "add", "-q", "--detach", str(wt), "HEAD")
        self.addCleanup(lambda: self.git("worktree", "remove", "--force", str(wt)))
        (wt / ".agent-kit" / "guard.json").write_text(json.dumps({"rules": []}))        # weakened in the worktree
        payload = {"tool_name": "Bash", "tool_input": {"command": BLOCKED[0]}, "cwd": str(wt)}
        r, out = self.hook(payload)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", r.stdout + r.stderr)
        (wt / ".agent-kit" / "guard.json").unlink()                                   # or missing there
        r, out = self.hook(payload)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", r.stdout + r.stderr)
        r, out = self.hook({**payload, "tool_input": {"command": "git status"}})
        self.assertIsNone(out)                                                        # allowed commands still pass

    def test_the_guard_hook_blocks_when_it_cannot_run(self):
        """The script denies on its own errors; `onFailure: block` covers the cases where it never answers (cannot
        start, times out, prints invalid output). Without it the runtime lets the command through."""
        hooks = json.loads((KIT / "plugins" / "core" / "hooks" / "hooks.json").read_text())["hooks"]
        guards = [h for group in hooks["PreToolUse"] for h in group["hooks"] if "command_guard.py" in h["command"]]
        self.assertEqual(len(guards), 1)
        self.assertEqual(guards[0].get("onFailure"), "block")
        others = [h for event, groups in hooks.items() if event != "PreToolUse" for g in groups for h in g["hooks"]]
        self.assertFalse(any("onFailure" in h for h in others), "context and stop hooks fail open, and say so")


class SubstitutionsAndQuotes(RepoCase):
    """Independent review of 15/12/2026: what the shell replaces, and what it leaves alone."""

    def decide(self, rules, line):
        import command_guard
        return command_guard.decide(rules, line)[0]

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(GUARD.parent))

    def test_p1_a_substitution_is_one_unknown_word(self):
        rules = POLICY["rules"]
        for line in ("git -C $(pwd) push", "git -C $(git rev-parse --show-toplevel) commit -m x", "make -j$(nproc) release-x",
                     "make -j$(sysctl -n hw.ncpu) firebase-deploy-cf", "make VERSION=$(cat VERSION) release-x",
                     "git -C `git rev-parse --show-toplevel` push", "git -C $(dirname $(pwd)) push", "git -C $((1+1)) push",
                     'git -C "$(pwd)" push', "git -C $(echo ')') push", "echo $(git push)", "x=$(git push)", 'echo "$(echo `git push`)"'):
            with self.subTest(line):
                self.assertTrue(self.decide(rules, line))
        for line in ("make -j$(nproc) test", "git -C $(pwd) status", "git log $(git rev-parse HEAD)", "echo $(date) && git status",
                     "git diff $(git merge-base main HEAD)", "cat $(git ls-files)", "make VERSION=$(git describe) build"):
            with self.subTest(control=line):
                self.assertFalse(self.decide(rules, line))

    def test_p2_a_dollar_the_shell_leaves_alone_is_text(self):
        rules = [{"id": "nv", "command": "git", "args": ["commit"], "flags": ["--no-verify"], "reason": "r"}]
        for line in ("git commit -m 'Price is $5'", "git commit -m 'document $HOME'", 'git commit -m "costs \\$5"', "git commit -m costs\\ \\$5",
                     'git commit -m "$msg"', 'git commit --message "$msg" -F "$file"', 'git commit -m "$(cat msg)"'):
            with self.subTest(line):
                self.assertFalse(self.decide(rules, line))
        for line in ('git commit "$flag"', "git commit $flag -m x", "git commit --no-verify -m 'a $5'", "bash -c 'git commit $flag'"):
            with self.subTest(control=line):
                self.assertTrue(self.decide(rules, line))

    def test_p2_one_variable_can_hold_every_word_that_is_left(self):
        rules = [{"id": "pm", "command": "gh", "args": ["pr", "merge"], "reason": "r"}]
        for line, blocked in (("gh $args", True), ("gh pr $x 5", True), ("gh pr merge 5", True), ("gh pr", False), ("gh", False),
                              ("gh issue $x", False), ("gh pr list $x", False), ("gh 'pr $x'", False)):
            with self.subTest(line):
                self.assertEqual(self.decide(rules, line), blocked)

if __name__ == "__main__":
    unittest.main()
