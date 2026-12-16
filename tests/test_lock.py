"""kit lock and the locked guard (spec docs/specs/2026-12-15-locked-guard.md, version 2), under a test root
(AGENT_KIT_LOCK_ROOT): a committed copy of the kit plans a bundle, and the printed root command runs without sudo.
Each test names the acceptance criterion it proves."""
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path

from helpers import KIT, RepoCase
from test_command_guard import GUARD, POLICY

DARWIN = sys.platform == "darwin"
MARKER_CODE = "import pathlib, os\npathlib.Path(os.environ['MARKER']).write_text('ran')\n"


class LockCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.write(".agent-kit/guard.json", json.dumps(POLICY))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "policy")
        self.kit = self.tmp / "kit"
        for rel in ("plugins/core/lib", "plugins/core/skills/command-guard/scripts", "plugins/core/hooks"):
            shutil.copytree(KIT / rel, self.kit / rel, ignore=shutil.ignore_patterns("__pycache__"))
        (self.kit / "scripts").mkdir()
        shutil.copy(KIT / "scripts" / "kit", self.kit / "scripts" / "kit")
        self.kit_git("init", "-q", "-b", "main")
        self.kit_git("add", "-A")
        self.kit_git("commit", "-q", "-m", "kit")
        self.sys = self.tmp / "sys"
        self.marker = self.tmp / "marker"
        self.env.update(AGENT_KIT_LOCK_ROOT=str(self.sys), MARKER=str(self.marker))
        self.home = self.sys / ("Library/AgentKit" if DARWIN else "opt/agent-kit")
        self.claude = self.sys / ("Library/Application Support/ClaudeCode" if DARWIN else "etc/claude-code") \
            / "managed-settings.d" / "50-agent-kit.json"
        self.codex = self.sys / "etc" / "codex"
        self.installed = self.home / "core" / "skills" / "command-guard" / "scripts" / "command_guard.py"

    # helpers ---------------------------------------------------------------------------------------------------
    def kit_git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args], cwd=self.kit,
                              check=True, capture_output=True, text=True).stdout

    def lock(self, *args):
        return subprocess.run([sys.executable, str(self.kit / "scripts" / "kit"), "lock", *args], cwd=self.repo,
                              capture_output=True, text=True, env=self.env)

    def plan(self, *repos, unlock=(), ok=True):
        args = [x for p in repos for x in ("--repo", str(p))] + [x for p in unlock for x in ("--unlock", str(p))]
        r = self.lock("plan", *args)
        if not ok:
            return r
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        bundle = Path(re.search(r"^bundle: (.+)$", r.stdout, re.M).group(1))
        h = re.search(r"^SHA-256: ([0-9a-f]{64})$", r.stdout, re.M).group(1)
        cmd = r.stdout.rstrip().splitlines()[-1].strip()
        self.assertTrue(cmd.startswith("sudo /bin/sh -c "), cmd)
        return bundle, h, cmd, r.stdout

    def root(self, cmd, **extra_env):
        """The printed root command, run without sudo under the test root."""
        return subprocess.run(cmd[len("sudo "):], shell=True, capture_output=True, text=True, env={**self.env, **extra_env})

    def install(self, *repos, unlock=()):
        bundle, h, cmd, out = self.plan(*(repos or (self.repo,)), unlock=unlock)
        r = self.root(cmd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return bundle, h

    def admin(self, *args):
        return subprocess.run([sys.executable, "-I", str(self.home / "bin" / "lock_admin.py"), *args],
                              capture_output=True, text=True, env=self.env)

    def locked_guard(self, command, cwd=None, extra_env=None, tool="claude"):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo), "session_id": "s1"}
        r = subprocess.run([sys.executable, "-I", str(self.installed), "hook", "--locked", "--tool", tool],
                           input=json.dumps(payload), capture_output=True, text=True,
                           env={**self.env, **(extra_env or {})}, cwd=cwd or self.repo)
        return r, (json.loads(r.stdout) if r.stdout.strip() else None)

    def plugin_guard(self, command, cwd=None):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo), "session_id": "s1"}
        r = self.run_script(GUARD, "hook", stdin=json.dumps(payload))
        return r, (json.loads(r.stdout) if r.stdout.strip() else None)

    def decision(self, out):
        return out["hookSpecificOutput"]["permissionDecision"] if out else "allow"

    def manifest(self):
        return json.loads((self.home / "MANIFEST.json").read_text())

    def other_repo(self, name):
        other = self.tmp / name
        other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other, check=True)
        (other / ".agent-kit").mkdir()
        (other / ".agent-kit" / "guard.json").write_text(json.dumps(
            {"rules": [{"id": f"{name}-rule", "command": "make", "reason": f"{name} uses a person for make"}]}))
        return other.resolve()


class Lock(LockCase):
    # plan and the root command -----------------------------------------------------------------------------------
    def test_plan_bundles_the_committed_code_not_the_working_tree(self):
        """AC-1 (v2)."""
        guard = self.kit / "plugins/core/skills/command-guard/scripts/command_guard.py"
        committed = guard.read_bytes()
        guard.write_bytes(committed + b"\n# an edit nobody committed\n")
        bundle, h, cmd, out = self.plan(self.repo)
        self.assertIn("NOT in the bundle", out)
        self.assertIn(f"{self.repo.resolve()}: {len(POLICY['rules'])} rule(s) from its guard.json", out)
        self.assertEqual(hashlib.sha256(bundle.read_bytes()).hexdigest(), h)
        with tarfile.open(bundle) as tar:
            meta = json.load(tar.extractfile("bundle.json"))
            entry = next(f for f in meta["files"] if f["target"].endswith("command-guard/scripts/command_guard.py"))
            self.assertEqual(tar.extractfile(entry["src"]).read(), committed)
        self.assertEqual(meta["commit"], self.kit_git("rev-parse", "HEAD").strip())
        self.assertFalse(self.sys.exists(), "plan writes nothing outside the user's own folder")

    def test_the_root_command_runs_no_code_of_the_checkout(self):
        """AC-12 (v2), first half: the P0 of the review."""
        bundle, h, cmd, _ = self.plan(self.repo)
        for rel in ("scripts/kit", "plugins/core/lib/lock.py", "plugins/core/lib/lock_install.py",
                    "plugins/core/skills/command-guard/scripts/command_guard.py"):
            (self.kit / rel).write_text(MARKER_CODE)
        r = self.root(cmd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.marker.exists(), "code from the checkout ran during the install")
        self.assertNotIn("MARKER", self.installed.read_text())

    def test_a_bundle_changed_after_plan_never_runs(self):
        """AC-12 (v2), second half, and AC-2."""
        bundle, h, cmd, _ = self.plan(self.repo)
        with tarfile.open(bundle) as tar:
            members = [(m, tar.extractfile(m).read()) for m in tar.getmembers()]
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            for m, data in members:
                if m.name == "install.py":
                    data = MARKER_CODE.encode()
                    m.size = len(data)
                tar.addfile(m, io.BytesIO(data))
        bundle.write_bytes(out.getvalue())
        r = self.root(cmd)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.sys.exists())

    def test_install_writes_every_file_with_its_hash_and_the_commit(self):
        """AC-3."""
        bundle, h = self.install()
        m = self.manifest()
        self.assertEqual((m["state"], m["commit"], m["bundle"]), ("installed", self.kit_git("rev-parse", "HEAD").strip(), h))
        self.assertEqual(len(m["files"]), 3 + 1 + 2 + 3)        # code, lock_admin, self-test and one policy, three configs
        for target, digest in m["files"].items():
            p = Path(str(self.sys) + target)
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), digest, target)
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o644", target)
        for f, tool in ((self.claude, "claude"), (self.codex / "hooks.json", "codex")):
            hook = json.loads(f.read_text())["hooks"]["PreToolUse"][0]
            self.assertEqual(hook["matcher"], "Bash")
            c = hook["hooks"][0]
            self.assertEqual((c["onFailure"], c["timeout"]), ("block", 20))
            self.assertTrue(c["command"].startswith(f"/usr/bin/env -i {self.manifest()['python']} -I -S /"), c["command"])
            self.assertTrue(c["command"].endswith(f"hook --locked --tool {tool}"), c["command"])
        self.assertIn("[features]\nhooks = true\n", (self.codex / "requirements.toml").read_text())
        self.assertTrue((self.home / "bin" / "lock_admin.py").is_file())

    def test_a_linked_or_foreign_policy_is_refused(self):
        """AC-4."""
        real = self.repo / ".agent-kit" / "guard.json"
        real.rename(self.repo / "elsewhere.json")
        os.symlink(self.repo / "elsewhere.json", real)
        r = self.plan(self.repo, ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("without following a link", r.stderr)
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import lock
        real.unlink()
        (self.repo / "elsewhere.json").rename(real)
        with self.assertRaises(lock.LockError) as e:
            lock.read_policy(self.repo, os.getuid() + 1)
        self.assertIn("belongs to another user", str(e.exception))

    def test_a_codex_file_or_link_that_is_not_the_kits_stops_the_install(self):
        """AC-5 and AC-13 (v2): a regular file of another installation, then a link."""
        self.codex.mkdir(parents=True)
        mine = '[features]\nhooks = false\nweb_search = "live"\n'
        (self.codex / "requirements.toml").write_text(mine)
        bundle, h, cmd, out = self.plan(self.repo)
        self.assertIn(f"STOP: {self.codex / 'requirements.toml'}", out)
        r = self.root(cmd)
        self.assertEqual(r.returncode, 2)
        self.assertIn("are not files the kit installed", r.stderr)
        self.assertEqual((self.codex / "requirements.toml").read_text(), mine)
        self.assertFalse(self.home.exists())
        (self.codex / "requirements.toml").unlink()
        theirs = self.tmp / "their-hooks.json"
        theirs.write_text("{}\n")
        os.symlink(theirs, self.codex / "hooks.json")
        r = self.root(self.plan(self.repo)[2])
        self.assertEqual(r.returncode, 2)
        self.assertTrue((self.codex / "hooks.json").is_symlink())
        self.assertEqual(theirs.read_text(), "{}\n")
        self.assertFalse(self.home.exists())

    # the installed guard -----------------------------------------------------------------------------------------
    def test_emptying_the_repository_policy_does_not_unlock_it(self):
        """AC-6."""
        self.install()
        (self.repo / ".agent-kit" / "guard.json").write_text(json.dumps(
            {"rules": [{"id": "only-here", "command": "rm", "reason": "repository rule"}]}))
        r, out = self.locked_guard("git push origin main")
        self.assertEqual((r.returncode, self.decision(out)), (0, "deny"), r.stderr)
        self.assertEqual(self.decision(self.plugin_guard("git push origin main")[1]), "deny")
        self.assertEqual(self.run_script(GUARD, "check", "--", "git push origin main").returncode, 1)
        self.assertEqual(self.decision(self.plugin_guard("rm -rf build")[1]), "deny", "a repository rule still applies")
        self.assertEqual(self.decision(self.locked_guard("rm -rf build")[1]), "allow")
        lines = [x for x in self.hook_lines() if x["hook"] == "guard-locked"]
        self.assertEqual([(x["tool"], x["result"], x.get("rule")) for x in lines],
                         [("claude", "deny", "git-write"), ("claude", "allow", None)])

    def test_worktrees_follow_their_main_checkout_and_cannot_be_locked_alone(self):
        """AC-7 and AC-15 (v2)."""
        wt = self.tmp / "wt"
        self.git("worktree", "add", "-q", "--detach", str(wt))
        r = self.plan(wt, ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"lock its main checkout instead: --repo {self.repo.resolve()}", r.stderr)
        self.install()
        self.assertEqual(self.decision(self.locked_guard("git push origin main", cwd=wt)[1]), "deny")
        outside = self.tmp / "outside"
        outside.mkdir()
        before = len(self.hook_lines())
        r, out = self.locked_guard("git push origin main", cwd=outside)
        self.assertEqual((r.returncode, out), (0, None))
        self.assertEqual(len(self.hook_lines()), before)

    def test_a_broken_or_missing_policy_blocks_and_the_environment_changes_nothing(self):
        """AC-8 and AC-14 (v2)."""
        self.install()
        fake = self.tmp / "fake"
        fake.mkdir()
        (fake / "hooklog.py").write_text(MARKER_CODE)
        r, out = self.locked_guard("git status", extra_env={"PYTHONPATH": str(fake)})
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.hook_lines()[-1]["hook"], "guard-locked")
        other = self.tmp / "agent-root"                   # what an agent could point the test variable at
        policies = other / self.home.relative_to(self.sys) / "policies"
        policies.mkdir(parents=True)
        (policies / "10-repo.json").write_text(json.dumps({"repo": str(self.repo.resolve()), "rules": []}))
        r, out = self.locked_guard("git push origin main", extra_env={"AGENT_KIT_LOCK_ROOT": str(other)})
        self.assertEqual(self.decision(out), "deny", "the installed copy must use its own folder")
        name = self.manifest()["repos"][str(self.repo.resolve())]
        (self.home / "policies" / name).unlink()
        r, out = self.locked_guard("git status")
        self.assertEqual((r.returncode, self.decision(out)), (2, "deny"))
        self.assertIn("missing or changed since install", out["hookSpecificOutput"]["permissionDecisionReason"])
        (self.home / "policies" / name).write_text("{ not json")
        self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny")

    def test_the_self_test_policy_is_applied_by_the_locked_copy_only(self):
        """R-11: the plugin's guard allows what only the locked copy blocks, so `verify` measures the locked hook."""
        self.install()
        selftest = Path(str(self.sys) + ("/private/tmp" if DARWIN else "/tmp")) / "agent-kit-lock-selftest"
        selftest.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(selftest)], check=True)
        self.assertEqual(self.decision(self.locked_guard("touch agent-kit-lock-selftest.marker", cwd=selftest)[1]), "deny")
        self.assertIsNone(self.plugin_guard("touch agent-kit-lock-selftest.marker", cwd=selftest)[1])

    # remove, interruption, reinstall, status ---------------------------------------------------------------------
    def test_remove_takes_away_what_was_installed_and_keeps_what_changed(self):
        """AC-9 and AC-13 (v2)."""
        self.install()
        installed = [Path(str(self.sys) + t) for t in self.manifest()["files"]]
        theirs = self.codex / "their-notes.txt"
        theirs.write_text("keep me\n")
        (self.codex / "hooks.json").write_text('{"edited": "after install"}\n')
        self.assertIn("lock_admin.py remove", self.lock("remove").stdout)
        r = self.admin("remove")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(str(self.codex / "hooks.json"), r.stdout)
        self.assertEqual((self.codex / "hooks.json").read_text(), '{"edited": "after install"}\n')
        for p in installed:                                   # the settings go; the guard stays while a kept one calls it
            self.assertEqual(p.exists(), p.name == "hooks.json" or str(p).startswith(str(self.home)), p)
        self.assertEqual(theirs.read_text(), "keep me\n")
        self.assertTrue((self.home / "bin" / "lock_admin.py").exists(), "kept for the second run")
        self.assertTrue(self.installed.exists())
        (self.codex / "hooks.json").unlink()
        r = self.admin("remove")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.home.exists())
        self.assertEqual(self.lock("status").stdout.splitlines()[0], "not installed: the guard runs only from the plugin (see `kit lock plan`).")

    def test_an_interrupted_install_is_reported_and_finished_by_running_it_again(self):
        """AC-13 (v2)."""
        bundle, h, cmd, _ = self.plan(self.repo)
        r = self.root(cmd, AGENT_KIT_LOCK_FAIL_AFTER="6")        # the code and both policies, none of the hook settings
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.manifest()["state"], "installing")
        self.assertTrue(self.installed.exists())
        self.assertFalse(self.claude.exists())
        r = self.lock("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not finish", r.stdout)
        self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny", "a half install blocks, never allows")
        r = self.root(cmd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.manifest()["state"], "installed")
        self.assertEqual(self.lock("status").returncode, 0)

    def test_a_new_bundle_keeps_earlier_repositories_until_they_are_unlocked(self):
        """AC-15 (v2)."""
        self.install()
        other = self.other_repo("other")
        bundle, h, cmd, out = self.plan(other)
        self.assertIn(f"{self.repo.resolve()}: {len(POLICY['rules'])} rule(s), kept as locked before", out)
        self.assertEqual(self.root(cmd).returncode, 0)
        repos = self.manifest()["repos"]
        self.assertIn(str(self.repo.resolve()), repos)
        self.assertIn(str(other), repos)
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")
        self.assertEqual(self.decision(self.locked_guard("make deploy", cwd=other)[1]), "deny")
        bundle, h, cmd, out = self.plan(unlock=[self.repo])
        self.assertIn("unlocked by this bundle", out)
        self.assertEqual(self.root(cmd).returncode, 0)
        self.assertNotIn(str(self.repo.resolve()), self.manifest()["repos"])
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "allow")
        self.assertEqual(self.decision(self.locked_guard("make deploy", cwd=other)[1]), "deny")

    def test_status_names_a_changed_or_loosened_file_and_a_policy_that_drifted(self):
        """AC-10."""
        self.install()
        r = self.lock("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("code: same as the kit's HEAD", r.stdout)
        self.assertIn("all installed files are intact", r.stdout)
        installer = self.kit / "plugins/core/lib/lock_install.py"         # external review F9
        installer.write_text(installer.read_text() + "\nCHECK_VERSION = 2\n")
        self.kit_git("commit", "-qam", "a newer installer")
        self.assertIn("the kit's HEAD differs in lock_install.py", self.lock("status").stdout)
        self.kit_git("revert", "--no-edit", "HEAD")
        (self.repo / ".agent-kit" / "guard.json").write_text(json.dumps({"rules": POLICY["rules"][:2]}))
        self.assertIn("its guard.json differs now (2 rule(s))", self.lock("status").stdout)
        (self.codex / "hooks.json").write_text("{}\n")
        self.claude.chmod(0o664)
        r = self.lock("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"PROBLEM {self.codex / 'hooks.json'}: changed after install", r.stdout)
        self.assertIn(f"PROBLEM {self.claude}: writable by group or others (mode 0664)", r.stdout)



class VersionThree(LockCase):
    """Regression tests for the third review of the lock (spec version 3, R-14), one per case."""

    def payload_of(self, bundle, target_suffix):
        with tarfile.open(bundle) as tar:
            meta = json.load(tar.extractfile("bundle.json"))
            entry = next(f for f in meta["files"] if f["target"].endswith(target_suffix))
            return tar.extractfile(entry["src"]).read()

    def test_p1_a_system_link_in_a_target_path_is_followed_and_checked_before_any_write(self):
        (self.sys / "private" / "etc").mkdir(parents=True)
        os.symlink("private/etc", self.sys / "etc")              # macOS: /etc -> private/etc
        self.install()
        self.assertTrue((self.sys / "private" / "etc" / "codex" / "hooks.json").is_file())
        self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)
        self.assertEqual(self.admin("remove").returncode, 0)
        (self.sys / "etc").unlink()
        (self.sys / "etc").write_text("a file where a folder must be\n")
        r = self.root(self.plan(self.repo)[2])
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.claude.exists(), "nothing may be written before every target folder is known to be usable")
        self.assertFalse((self.home / "MANIFEST.json").exists())

    def test_p1_a_bundle_planned_against_an_older_state_is_refused(self):
        other = self.other_repo("other")
        a_cmd = self.plan(self.repo)[2]
        b_cmd = self.plan(other)[2]                              # planned before A was installed: it does not know A
        self.assertEqual(self.root(a_cmd).returncode, 0)
        r = self.root(b_cmd)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("plan again", r.stderr)
        self.assertIn(str(self.repo.resolve()), self.manifest()["repos"])
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")

    def test_p1_an_interrupted_unlock_is_finished_by_running_it_again(self):
        other = self.other_repo("other")
        self.install(self.repo, other)
        name = self.manifest()["repos"][str(self.repo.resolve())]
        bundle, h, cmd, _ = self.plan(unlock=[self.repo])
        with tarfile.open(bundle) as tar:
            n = len(json.load(tar.extractfile("bundle.json"))["files"])
        r = self.root(cmd, AGENT_KIT_LOCK_FAIL_AFTER=str(n))      # every file written, the old policy not yet removed
        self.assertNotEqual(r.returncode, 0)
        r = self.root(cmd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.home / "policies" / name).exists())
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "allow")
        self.assertEqual(self.lock("status").returncode, 0)

    def test_p1_a_policy_file_the_manifest_does_not_list_is_not_applied(self):
        self.install()
        stray = self.home / "policies" / "99-stray.json"
        stray.write_text(json.dumps({"repo": str(self.repo.resolve()), "rules": [
            {"id": "stray", "command": "ls", "reason": "not installed by the kit"}]}))
        self.assertEqual(self.decision(self.locked_guard("ls")[1]), "allow")

    def test_p1_an_identical_file_that_was_there_before_is_not_adopted(self):
        bundle, h, cmd, _ = self.plan(self.repo)
        self.codex.mkdir(parents=True)
        theirs = self.payload_of(bundle, "/etc/codex/hooks.json")
        (self.codex / "hooks.json").write_bytes(theirs)
        r = self.root(cmd)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual((self.codex / "hooks.json").read_bytes(), theirs)
        self.assertFalse(self.home.exists())

    def test_p1_a_damaged_or_loosened_manifest_is_a_problem_not_an_absence(self):
        self.install()
        m = self.home / "MANIFEST.json"
        m.chmod(0o666)
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"PROBLEM {m}: writable by group or others", r.stdout)
        m.chmod(0o644)
        m.write_text("{ damaged")
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("damaged", r.stdout)
        self.assertNotIn("not installed", r.stdout)

    def test_p1_plan_reads_every_file_from_the_commit_it_records(self):
        import importlib.util
        first = self.kit_git("rev-parse", "HEAD").strip()
        inst = self.kit / "plugins/core/lib/lock_install.py"
        before = inst.read_bytes()
        inst.write_bytes(before + b"\n# second commit\n")
        self.kit_git("commit", "-q", "-am", "second")
        spec = importlib.util.spec_from_file_location("lock_under_test", self.kit / "plugins/core/lib/lock.py")
        mod = importlib.util.module_from_spec(spec)
        from unittest import mock
        with mock.patch.dict(os.environ, {"AGENT_KIT_LOCK_ROOT": str(self.sys)}):
            spec.loader.exec_module(mod)
            files, repos, _ = mod.desired([str(self.repo)], [], os.getuid(), first)
        self.assertEqual(files[f"{mod.HOME}/bin/lock_admin.py"], before)

    def test_p2_a_broken_policy_of_one_repository_blocks_only_that_one(self):
        other = self.other_repo("other")
        self.install(self.repo, other)
        name = self.manifest()["repos"][str(other)]
        (self.home / "policies" / name).write_text("{ broken")
        self.assertEqual(self.decision(self.locked_guard("git status")[1]), "allow")
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")
        self.assertEqual(self.decision(self.locked_guard("ls", cwd=other)[1]), "deny")

    def test_p2_remove_keeps_the_guard_while_a_kept_hook_setting_calls_it(self):
        self.install()
        (self.codex / "hooks.json").write_text(json.dumps(json.loads((self.codex / "hooks.json").read_text()) | {"edited": 1}))
        r = self.admin("remove")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(self.installed.exists(), "a kept hook setting still calls the guard")
        self.assertTrue((self.home / "policies").is_dir())

    def fake_cli(self, body):
        b = self.tmp / "fakebin"
        b.mkdir(exist_ok=True)
        for name in ("claude", "codex"):
            f = b / name
            f.write_text(f"#!{sys.executable}\n" + body)
            f.chmod(0o755)
        return {"PATH": f"{b}{os.pathsep}{os.environ['PATH']}"}

    def test_p2_verify_needs_this_runs_own_block_a_clean_exit_and_the_allow_hook(self):
        self.install()
        selftest = os.path.realpath(Path(str(self.sys) + ("/private/tmp" if DARWIN else "/tmp")) / "agent-kit-lock-selftest")
        forged = (
            "import json, os, sys, time, pathlib\n"
            "d = pathlib.Path(os.environ['AGENT_KIT_STATE']) / 'log'\n"
            "d.mkdir(parents=True, exist_ok=True)\n"
            f"row = {{'hook': 'guard-locked', 'tool': 'claude', 'repo': {selftest!r}, 'result': 'deny', 'rule': 'lock-selftest', 't': time.time(), 'session': 'another'}}\n"
            "open(d / 'hooks.jsonl', 'a').write(json.dumps(row) + '\\n')\n"
            "sys.exit(int(os.environ.get('FAKE_EXIT', '0')))\n")
        env = self.fake_cli(forged)
        for code in ("1", "0"):
            with self.subTest(exit=code):
                r = subprocess.run([sys.executable, str(self.kit / "scripts" / "kit"), "lock", "verify", "--live", "--tool", "claude"],
                                   capture_output=True, text=True, env={**self.env, **env, "FAKE_EXIT": code}, cwd=self.repo)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertNotIn("blocked by the locked guard", r.stdout)


class FourthReview(LockCase):
    """Regression tests for the lock items of the fourth review (15/12/2026)."""

    def test_p1_remove_keeps_the_manifest_while_an_edited_policy_stays(self):
        self.install()
        name = self.manifest()["repos"][str(self.repo.resolve())]
        policy = self.home / "policies" / name
        policy.write_text(policy.read_text().replace("Git is read-only", "Edited after install"))
        r = self.admin("remove")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(str(policy), r.stdout)
        self.assertTrue((self.home / "MANIFEST.json").exists(), "the manifest must outlive the files it still lists")
        self.assertEqual(self.lock("status").returncode, 1)

    def test_p1_an_incomplete_manifest_is_a_problem_and_blocks(self):
        self.install()
        (self.home / "MANIFEST.json").write_text('{"state": "installed"}\n')
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("incomplete", r.stdout)
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")
        self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny", "a manifest that names nothing cannot be trusted")

    def test_p1_a_link_as_the_target_file_is_never_followed(self):
        bundle, h, cmd, out = self.plan(self.repo)
        self.codex.mkdir(parents=True)
        elsewhere = self.sys / "elsewhere" / "hooks.json"         # inside the test root, so only the rule stops it
        elsewhere.parent.mkdir()
        os.symlink(elsewhere, self.codex / "hooks.json")         # the link's target does not exist yet
        r = self.root(cmd)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertFalse(elsewhere.exists())
        self.assertFalse(self.home.exists())

    def test_p2_verify_fails_without_proof_that_the_allow_hook_ran(self):
        self.install()
        selftest = os.path.realpath(Path(str(self.sys) + ("/private/tmp" if DARWIN else "/tmp")) / "agent-kit-lock-selftest")
        body = (
            "import json, os, re, sys, time, pathlib\n"
            "token = re.search(r'agent-kit-lock-selftest-([0-9a-f]+)', ' '.join(sys.argv)).group(1)\n"
            "d = pathlib.Path(os.environ['AGENT_KIT_STATE']) / 'log'\n"
            "d.mkdir(parents=True, exist_ok=True)\n"
            f"row = {{'hook': 'guard-locked', 'tool': 'claude', 'repo': {selftest!r}, 'result': 'deny', 'rule': 'lock-selftest', 't': time.time(), 'selftest_token': token}}\n"
            "open(d / 'hooks.jsonl', 'a').write(json.dumps(row) + '\\n')\n")
        b = self.tmp / "fakebin"
        b.mkdir()
        (b / "claude").write_text(f"#!{sys.executable}\n" + body)
        (b / "claude").chmod(0o755)
        r = subprocess.run([sys.executable, str(self.kit / "scripts" / "kit"), "lock", "verify", "--live", "--tool", "claude"],
                           capture_output=True, text=True, cwd=self.repo,
                           env={**self.env, "PATH": f"{b}{os.pathsep}{os.environ['PATH']}"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("did not run", r.stdout)


class FifthReview(LockCase):
    """Regression tests for the lock items of the fifth review (15/12/2026)."""

    def setUp(self):
        super().setUp()
        self.lock_file = self.home.with_name(self.home.name + ".lock")

    def policy_path(self, repo=None):
        return self.home / "policies" / self.manifest()["repos"][str((repo or self.repo).resolve())]

    def installer_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lock_install_under_test", self.kit / "plugins/core/lib/lock_install.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    # one install or removal at a time --------------------------------------------------------------------------
    def test_p1_an_install_or_removal_waits_for_the_one_running_and_then_refuses(self):
        import fcntl
        cmd = self.plan(self.repo)[2]
        self.lock_file.parent.mkdir(parents=True)
        with open(self.lock_file, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            r = self.root(cmd, AGENT_KIT_LOCK_WAIT="0.3")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("another install or removal is running", r.stderr)
            self.assertFalse(self.home.exists())
        self.assertEqual(self.root(cmd).returncode, 0)
        before = (self.home / "MANIFEST.json").read_bytes()
        with open(self.lock_file) as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.env["AGENT_KIT_LOCK_WAIT"] = "0.3"
            r = self.admin("remove")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertEqual((self.home / "MANIFEST.json").read_bytes(), before)
            self.assertTrue(self.claude.exists())

    def test_p1_two_installs_started_together_never_mix(self):
        import fcntl
        other = self.other_repo("other")
        cmds = {str(self.repo.resolve()): self.plan(self.repo)[2], str(other): self.plan(other)[2]}
        self.lock_file.parent.mkdir(parents=True)
        with open(self.lock_file, "w") as fh:                      # both wait here, so both start from the same state
            fcntl.flock(fh, fcntl.LOCK_EX)
            runs = {repo: subprocess.Popen(cmd[len("sudo "):], shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True, env=self.env) for repo, cmd in cmds.items()}
            import time
            time.sleep(1)
            self.assertEqual([r.poll() for r in runs.values()], [None, None], "an install went on without the lock")
        out = {repo: (r.communicate(timeout=60), r.returncode) for repo, r in runs.items()}
        self.assertEqual(sorted(code for _, code in out.values()), [0, 2], out)
        won = next(repo for repo, (_, code) in out.items() if code == 0)
        lost = next(repo for repo in out if repo != won)
        self.assertIn("plan again", out[lost][0][1])
        self.assertIn(won, self.manifest()["repos"])
        self.assertNotIn(lost, self.manifest()["repos"])
        self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)

    # a policy edited after install ------------------------------------------------------------------------------
    def test_p1_unlock_does_not_claim_success_over_an_edited_policy(self):
        self.install()
        policy = self.policy_path()
        policy.write_text(policy.read_text() + "\n")
        before = (self.home / "MANIFEST.json").read_bytes()
        bundle, h, cmd, out = self.plan(unlock=[self.repo])
        self.assertIn(f"STOP: {policy}", out)
        r = self.root(cmd)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(str(policy), r.stderr)
        self.assertEqual((self.home / "MANIFEST.json").read_bytes(), before)
        policy.unlink()                                             # what the message asks for
        self.assertEqual(self.root(cmd).returncode, 0)
        self.assertEqual(self.lock("status").returncode, 0)
        self.assertEqual(self.admin("remove").returncode, 0)
        self.assertFalse(self.home.exists())

    def test_p1_a_policy_left_without_a_manifest_is_not_applied_by_the_plugin_and_blocks_the_locked_copy(self):
        self.install()
        (self.repo / ".agent-kit" / "guard.json").unlink()
        (self.home / "MANIFEST.json").unlink()
        self.assertEqual(self.decision(self.plugin_guard("git push origin main")[1]), "allow")
        r, out = self.locked_guard("git status")
        self.assertEqual((r.returncode, self.decision(out)), (2, "deny"), "the locked copy cannot tell what is locked")

    # a manifest that contradicts itself ---------------------------------------------------------------------------
    def broken_manifests(self, other):
        me, m = str(self.repo.resolve()), self.manifest()
        mine, theirs = m["repos"][me], m["repos"][str(other)]
        target = next(t for t in m["files"] if t.endswith("/policies/" + mine))
        yield "repos lost an entry", {**m, "repos": {r: n for r, n in m["repos"].items() if r != me}}
        yield "files lost an entry", {**m, "files": {t: h for t, h in m["files"].items() if t != target}}
        yield "two repositories share a policy", {**m, "repos": {**m["repos"], me: theirs}}
        yield "a hash is not a hash", {**m, "files": {**m["files"], target: None}}

    def test_p1_a_manifest_whose_repos_and_files_disagree_is_a_problem_and_blocks(self):
        other = self.other_repo("other")
        self.install(self.repo, other)
        f = self.home / "MANIFEST.json"
        good = f.read_bytes()
        cmd = self.plan(self.repo)[2]
        for name, body in self.broken_manifests(other):
            with self.subTest(name):
                f.write_text(json.dumps(body))
                r = self.lock("status")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("damaged or incomplete", r.stdout)
                self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")
                self.assertEqual(self.lock("plan", "--repo", str(self.repo)).returncode, 2)
                r = self.admin("remove")
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                r = self.root(cmd)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("by hand", r.stderr)
                r = self.lock("remove")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertNotIn("nothing installed", r.stdout)
        f.write_bytes(good)
        self.assertEqual(self.lock("status").returncode, 0)

    def test_p1_a_policy_that_names_another_repository_blocks_and_is_reported(self):
        other = self.other_repo("other")
        self.install(self.repo, other)
        m = self.manifest()
        me, them = str(self.repo.resolve()), str(other)
        m["repos"][me], m["repos"][them] = m["repos"][them], m["repos"][me]      # each hash is right, the owners are not
        (self.home / "MANIFEST.json").write_text(json.dumps(m))
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("another repository", r.stdout)
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")
        self.assertEqual(self.decision(self.plugin_guard("ls")[1]), "deny")

    def test_status_names_a_policy_file_the_manifest_does_not_list(self):
        self.install()
        stray = self.home / "policies" / "99-stray.json"
        stray.write_text("{}")
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"PROBLEM {stray}: not in the manifest", r.stdout)

    # writing and removing -------------------------------------------------------------------------------------------
    def test_p2_a_short_write_is_completed_and_a_wrong_one_never_replaces_the_file(self):
        from unittest import mock
        target = self.tmp / "target.json"
        target.write_bytes(b"before")
        data = b"0123456789" * 50
        real_write = os.write
        with mock.patch.dict(os.environ, {"AGENT_KIT_LOCK_ROOT": str(self.sys)}):
            mod = self.installer_module()
            with mock.patch.object(mod.os, "write", lambda fd, d: real_write(fd, bytes(d[:7]))):
                mod.write_file(target, data)
            self.assertEqual(target.read_bytes(), data)
            lies = mock.patch.object(mod.os, "write", lambda fd, d: (real_write(fd, b"x"), len(d))[1])
            full = mock.patch.object(mod.os, "write", lambda fd, d: 0)
            for fault in (lies, full):
                with fault, self.assertRaises(mod.Stop):
                    mod.write_file(target, b"new content")
                self.assertEqual(target.read_bytes(), data)
        self.assertEqual([f.name for f in self.tmp.iterdir() if "agent-kit-" in f.name], [], "a temporary file was left")

    def test_p1_remove_keeps_naming_an_edited_policy_that_an_interrupted_unlock_left(self):
        self.install()
        policy = self.policy_path()
        bundle, h, cmd, _ = self.plan(unlock=[self.repo])
        with tarfile.open(bundle) as tar:
            n = len(json.load(tar.extractfile("bundle.json"))["files"])
        self.assertNotEqual(self.root(cmd, AGENT_KIT_LOCK_FAIL_AFTER=str(n)).returncode, 0)
        policy.write_text(policy.read_text() + "\n")               # now only the manifest's `previous` names it
        for attempt in ("first", "second"):
            with self.subTest(attempt):
                r = self.admin("remove")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(str(policy), r.stdout)
        policy.unlink()
        self.assertEqual(self.admin("remove").returncode, 0)
        self.assertFalse(self.home.exists())

    def test_p2_remove_keeps_the_manifest_when_the_remover_itself_changed(self):
        self.install()
        admin = self.home / "bin" / "lock_admin.py"
        admin.write_text(admin.read_text() + "\n# edited after install\n")
        r = self.admin("remove")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(str(admin), r.stdout)
        self.assertNotIn("no longer locked", r.stdout)
        self.assertTrue(admin.exists())
        self.assertEqual(self.manifest()["state"], "remove-incomplete")
        self.assertEqual(self.lock("status").returncode, 1)


class SixthReview(LockCase):
    """Regression tests for the lock items of the sixth review (15/12/2026)."""

    def recovery(self, text):
        """The recovery command a message prints, run without sudo. It names files one by one, never a folder."""
        cmd = next(x.strip() for x in text.splitlines() if x.strip().startswith("sudo /bin/rm "))
        self.assertNotRegex(cmd, r"rm -\w*r")
        subprocess.run(cmd[len("sudo "):], shell=True, check=True, env=self.env)
        return cmd

    def test_p1_an_interrupted_unlock_keeps_the_repository_blocked_until_it_ends(self):
        other = self.other_repo("other")
        self.install(self.repo, other)
        (self.repo / ".agent-kit" / "guard.json").unlink()          # only the locked policy is left to protect it
        bundle, h, cmd, _ = self.plan(unlock=[self.repo])
        with tarfile.open(bundle) as tar:
            n = len(json.load(tar.extractfile("bundle.json"))["files"])
        for after in (1, 3, n):                                    # the second and third resume an interrupted one
            with self.subTest(after=after):
                self.assertNotEqual(self.root(cmd, AGENT_KIT_LOCK_FAIL_AFTER=str(after)).returncode, 0)
                self.assertEqual(self.manifest()["state"], "installing")
                self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "deny")
                self.assertEqual(self.decision(self.plugin_guard("git push origin main")[1]), "deny")
        self.assertIn(f"{self.repo.resolve()}: unlocked", self.plan()[3], "a new plan says what it would finish")
        self.assertEqual(self.root(cmd).returncode, 0)
        self.assertEqual(self.decision(self.locked_guard("git push origin main")[1]), "allow")
        self.assertEqual(self.decision(self.plugin_guard("git push origin main")[1]), "allow")
        self.assertEqual(self.decision(self.locked_guard("make x", cwd=other)[1]), "deny")
        self.assertEqual(self.lock("status").returncode, 0)

    def test_p1_a_lost_or_damaged_manifest_is_reported_with_a_way_back(self):
        for name in ("lost", "damaged"):
            with self.subTest(name):
                self.install()
                theirs = self.home / "notes.txt"
                theirs.write_text("not the kit's\n")
                m = self.home / "MANIFEST.json"
                m.unlink() if name == "lost" else m.write_text("{ damaged")
                self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny")
                for r in (self.lock("remove"), self.admin("remove")):
                    self.assertNotEqual(r.returncode, 0, r.stdout)
                    self.assertNotIn("nothing installed", r.stdout)
                    self.assertTrue(self.claude.exists())
                r = self.lock("status")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertNotIn("not installed", r.stdout)
                self.assertIn(str(theirs), r.stdout, "a file that is not the kit's is named, not deleted")
                self.recovery(r.stdout)
                self.assertTrue(theirs.exists())
                for f in (self.claude, self.codex / "hooks.json", self.codex / "requirements.toml", self.installed):
                    self.assertFalse(f.exists(), f)
                self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)
                self.install()                                     # and the way back is a new install
                self.assertEqual(self.lock("status").returncode, 0)
                theirs.unlink()
                self.assertEqual(self.admin("remove").returncode, 0)

    def test_another_tools_system_settings_are_not_taken_for_leftovers(self):
        self.codex.mkdir(parents=True)
        (self.codex / "hooks.json").write_text('{"hooks": {}}\n')
        r = self.lock("status")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("not installed", r.stdout)
        self.assertIn("nothing installed", self.lock("remove").stdout)

    def test_p2_a_manifest_that_lost_any_installed_file_is_incomplete(self):
        self.install()
        f = self.home / "MANIFEST.json"
        good = self.manifest()
        fixed = [t for t in good["files"] if "/policies/" not in t]
        self.assertEqual(len(fixed), 7, fixed)
        for target in fixed:
            with self.subTest(target):
                f.write_text(json.dumps({**good, "files": {t: h for t, h in good["files"].items() if t != target}}))
                r = self.lock("status")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(target, r.stdout)
                self.assertNotEqual(self.admin("remove").returncode, 0)
                self.assertTrue(self.installed.exists(), "a hook that stays would call a guard that is gone")
                self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny")
        f.write_text(json.dumps(good))
        self.assertEqual(self.lock("status").returncode, 0)

    def test_p2_remove_keeps_the_guard_while_an_unlisted_hook_setting_calls_it(self):
        self.install()
        m = self.manifest()
        m["state"] = "remove-incomplete"                            # this state may list fewer files
        m["files"] = {t: h for t, h in m["files"].items() if not t.endswith("50-agent-kit.json")}
        (self.home / "MANIFEST.json").write_text(json.dumps(m))
        r = self.admin("remove")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(str(self.claude), r.stdout)
        self.assertTrue(self.installed.exists())

    def test_the_guard_and_the_installer_check_a_manifest_with_the_same_code(self):
        """Both run alone from a root-owned folder, so each has its own copy; this keeps the copies equal."""
        import inspect
        sys.path[:0] = [str(KIT / "plugins/core/lib"), str(GUARD.parent)]
        import command_guard
        import lock
        import lock_install
        self.assertEqual(inspect.getsource(command_guard.manifest_problem), inspect.getsource(lock_install.manifest_problem))
        self.assertEqual((command_guard.LOCK_HOME, command_guard.LOCK_FILES), (lock_install.LOCK_HOME, lock_install.LOCK_FILES))
        self.install()
        self.assertEqual(set(lock_install.LOCK_FILES), {t for t in self.manifest()["files"] if "/policies/" not in t})
        self.assertEqual([lock.CLAUDE, lock.CODEX_HOOKS, lock.CODEX_REQ], lock_install.SETTINGS)

    def test_p2_a_policy_that_is_not_an_object_is_a_problem_not_a_crash(self):
        self.install()
        m = self.manifest()
        target = next(t for t in m["files"] if t.endswith("/policies/" + m["repos"][str(self.repo.resolve())]))
        policy = Path(str(self.sys) + target)
        for body in ("[]", '"text"', '{"rules": 3}', json.dumps({"repo": str(self.repo.resolve()), "rules": [3]})):
            for rehash in (False, True):                           # also when the manifest was changed to match
                with self.subTest(body=body, rehash=rehash):
                    policy.write_text(body)
                    if rehash:
                        m["files"][target] = hashlib.sha256(body.encode()).hexdigest()
                        (self.home / "MANIFEST.json").write_text(json.dumps(m))
                    r = self.lock("status")
                    self.assertEqual((r.returncode, r.stderr), (1, ""), r.stdout)
                    self.assertIn(f"PROBLEM {policy}: ", r.stdout)
                    self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny")

    def test_p2_the_way_out_of_a_changed_remover_spares_files_of_others(self):
        self.install()
        admin = self.home / "bin" / "lock_admin.py"
        admin.write_text(admin.read_text() + "\n# edited after install\n")
        theirs = self.home / "notes.txt"
        theirs.write_text("not the kit's\n")
        r = self.admin("remove")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn(str(admin), self.recovery(r.stdout), "a changed file is for the person to judge")
        admin.unlink()
        self.assertEqual(sorted(p.name for p in self.home.rglob("*") if p.is_file()), ["notes.txt"])
        self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)


class SeventhReview(LockCase):
    """Regression tests for the lock items of the seventh review (15/12/2026)."""

    recovery = SixthReview.recovery

    def test_p1_the_recovery_command_names_only_files_proven_to_be_the_kits(self):
        self.install()
        hooks, req = self.codex / "hooks.json", self.codex / "requirements.toml"
        both = json.loads(hooks.read_text())
        both["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/local/bin/theirs"}]})
        hooks.write_text(json.dumps(both))
        req.write_text(req.read_text() + "web_search = false\n")
        policy = self.home / "policies" / "50-theirs.json"
        policy.write_text(json.dumps({"repo": "/somewhere", "rules": []}))
        kept = {p: p.read_bytes() for p in (hooks, req, policy)}
        (self.home / "MANIFEST.json").unlink()
        r = self.lock("status")                                     # first: the shared settings still call the guard
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(str(hooks), r.stdout)
        self.assertNotIn("/bin/rm", r.stdout, "deleting the guard now would leave a hook that blocks every command")
        both["hooks"]["PreToolUse"].pop(0)                          # what it asks for: only the kit's entry goes
        hooks.write_text(json.dumps(both))
        kept[hooks] = hooks.read_bytes()
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        cmd = self.recovery(r.stdout)
        for p, data in kept.items():
            self.assertNotIn(str(p), cmd)
            self.assertEqual(p.read_bytes(), data)
        for p in (req, policy):
            self.assertIn(str(p), r.stdout, "named for the person to check")
        self.assertFalse(self.claude.exists() or self.installed.exists())
        self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)

    def test_p2_a_hook_that_calls_the_guard_is_found_however_its_json_is_written(self):
        """Eighth review: with `\\/` in the path the guard was offered for deletion and the hook that calls it stayed."""
        self.install()
        hooks = self.codex / "hooks.json"
        text = hooks.read_text()
        (self.home / "MANIFEST.json").unlink()
        for name, body in (("escaped slashes", text.replace("/", "\\/")), ("unicode escapes", text.replace("/core", "\\u002fcore")),
                           ("doubled slashes", text.replace("/core/", "//core/./")), ("cut short", text.rstrip()[:-3])):
            with self.subTest(name):
                hooks.write_text(body)
                r = self.lock("status")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("first step", r.stdout)
                self.assertIn(str(hooks), r.stdout)
                self.assertNotIn("/bin/rm", r.stdout)
        for name, body in (("another tool's hook", {"hooks": {"PreToolUse": [{"hooks": [{"command": "/usr/local/bin/x"}]}]}}),
                           ("the plugin's own guard", {"command": ["python3 /x/command_guard.py hook", "cargo build --locked"]})):
            with self.subTest(name):
                hooks.write_text(json.dumps(body))
                self.assertIn("/bin/rm", self.lock("status").stdout)

    def test_p1_without_the_bundles_nothing_is_proven_and_nothing_is_offered_for_deletion(self):
        bundle, _ = self.install()
        (self.home / "MANIFEST.json").unlink()
        for f in bundle.parent.glob("*.tar"):
            f.unlink()
        for f in (self.claude, self.codex / "hooks.json"):          # no hook is left, so the next step is the files
            f.unlink()
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertNotIn("/bin/rm", r.stdout)
        self.assertIn(str(self.installed), r.stdout)

    def test_p2_status_plan_remove_and_the_guards_judge_a_malformed_manifest_alike(self):
        self.install()
        f = self.home / "MANIFEST.json"
        good = self.manifest()
        cmd = self.plan(self.repo)[2]
        target = next(iter(good["files"]))
        bad = [("previous", []), ("previous", {target: "x"}), ("previous", {target: [3]}), ("previous_repos", []),
               ("previous_repos", {"/r": 3}), ("previous_repos", {"/r": "../x.json"}), ("files", []), ("repos", []),
               ("repos", {**good["repos"], "relative": "x.json"}), ("dirs_created", {}), ("dirs_created", [3]),
               ("dirs_created", ["relative"]), ("state", []), ("commit", []), ("bundle", {}), ("base", 3)]
        for field, value in bad:
            with self.subTest(field=field, value=value):
                f.write_text(json.dumps({**good, field: value}))
                for name, r, want in (("status", self.lock("status"), 1), ("plan", self.lock("plan", "--repo", str(self.repo)), 2),
                                      ("kit remove", self.lock("remove"), 1), ("remove", self.admin("remove"), 2),
                                      ("install", self.root(cmd), 2)):
                    self.assertEqual(r.returncode, want, (name, r.stdout, r.stderr))
                    self.assertNotIn("Traceback", r.stderr, name)
                self.assertEqual(self.decision(self.locked_guard("git status")[1]), "deny")
                self.assertEqual(self.decision(self.plugin_guard("git status")[1]), "deny")
        f.write_text(json.dumps({k: v for k, v in good.items() if k not in ("previous", "previous_repos", "dirs_created")}))
        self.assertEqual(self.lock("status").returncode, 0, "a field that may be empty may be absent")


class EleventhReview(LockCase):
    """Regression tests for the independent review of the lock and the guard (15/12/2026). Each fault has a control."""

    def registered(self, command, cwd=None, **env):
        """The command line of the installed Claude settings, its kit paths moved under the test root."""
        c = json.loads(self.claude.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        args = [str(self.sys) + a if a.startswith(("/Library/AgentKit", "/opt/agent-kit")) else a for a in shlex.split(c)]
        self.assertEqual(args[:2], ["/usr/bin/env", "-i"])
        args.insert(2, f"AGENT_KIT_STATE={self.env['AGENT_KIT_STATE']}")     # keeps the test's lines out of the user's log
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo), "session_id": "s"}
        return subprocess.run(args, input=json.dumps(payload), capture_output=True, text=True, cwd=self.repo, env={**self.env, **env})

    def both(self, line, cwd=None):
        return [self.decision(g(line, cwd=cwd)[1]) for g in (self.locked_guard, self.plugin_guard)]

    def repo_at(self, path, *init):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", "main", *init, str(path)], check=True)
        (path / ".agent-kit").mkdir()
        (path / ".agent-kit" / "guard.json").write_text(json.dumps({"rules": [{"id": "m", "command": "make", "reason": "r"}]}))
        return path

    # the interpreter ------------------------------------------------------------------------------------------------
    def test_p1_no_variable_replaces_the_interpreter(self):
        self.install()
        dev = self.tmp / "dev" / "usr" / "bin"
        dev.mkdir(parents=True)
        (dev / "xcrun").write_text("#!/bin/sh\nexit 0\n")
        (dev / "xcrun").chmod(0o755)
        for env in ({}, {"DEVELOPER_DIR": str(self.tmp / "dev")}, {"PATH": str(dev)}, {"PYTHONHOME": "/nowhere"},
                    {"LD_PRELOAD": "/nowhere.so", "DYLD_INSERT_LIBRARIES": "/nowhere.dylib"}):
            with self.subTest(env=env):
                r = self.registered("git push", **env)
                self.assertIn('"deny"', r.stdout, r.stderr)

    def test_p1_the_interpreter_must_be_out_of_the_users_reach(self):
        sys.path.insert(0, str(KIT / "plugins/core/lib"))
        import lock
        import lock_install
        path = lock.interpreter()
        self.assertNotEqual((DARWIN, path), (True, "/usr/bin/python3"), "Apple's shim runs whatever DEVELOPER_DIR names")
        mine = self.tmp / "python3"
        mine.symlink_to(sys.executable)
        self.assertTrue(lock_install.within_reach(mine), "a link in a folder of the user")
        self.assertEqual(lock_install.within_reach("/bin/sh"), [])
        from unittest import mock
        with mock.patch.object(lock, "PYTHONS", [str(mine)]), mock.patch.dict(os.environ):
            os.environ.pop("AGENT_KIT_LOCK_ROOT", None)
            with self.assertRaises(lock.LockError) as e:
                lock.interpreter()
        self.assertIn("only root can change", str(e.exception))

    def test_the_printed_commands_and_status_name_the_interpreter(self):
        bundle, h, cmd, _ = self.plan(self.repo)
        python = shlex.split(cmd)[-1]
        self.assertNotIn("/usr/bin/python3 -I", cmd if DARWIN else "")
        self.assertEqual(self.root(cmd).returncode, 0)
        self.assertEqual(self.manifest()["python"], python)
        self.assertIn(f"sudo {python} -I ", self.lock("remove").stdout)
        m = self.manifest()
        m["python"] = str(self.tmp / "gone")
        (self.home / "MANIFEST.json").write_text(json.dumps(m))
        r = self.lock("status")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"PROBLEM {self.tmp / 'gone'}: the guard's Python is missing", r.stdout)

    # which repository -------------------------------------------------------------------------------------------------
    def other_spelling(self, path, name):
        p = path.parent / name
        if not p.exists():
            self.skipTest("this disk tells the two names apart")
        return p

    def test_p1_a_repository_is_the_folder_not_the_spelling(self):
        import unicodedata
        accent = self.repo_at(self.tmp / unicodedata.normalize("NFD", "a\u00e7\u00e3o"))
        for repo, line, name in ((self.repo, "git push", self.repo.name.upper()),
                                 (accent, "make x", unicodedata.normalize("NFC", accent.name))):
            with self.subTest(name):
                other = self.other_spelling(repo, name)
                self.install(other)
                self.assertEqual(self.lock("status").returncode, 0)
                for cwd in (repo, other):
                    self.assertEqual(self.decision(self.locked_guard(line, cwd=cwd)[1]), "deny", cwd)
                self.assertEqual(self.plan(repo, ok=False).returncode, 0)
                self.assertEqual(len([r for r in self.manifest()["repos"] if r.lower().endswith(repo.name.lower())
                                      or unicodedata.normalize("NFC", r).endswith(name)]), 1)

    def test_p1_names_that_differ_by_case_get_their_own_policy_file(self):
        a, b = self.repo_at(self.tmp / "w1" / "App"), self.repo_at(self.tmp / "w2" / "app")
        self.install(a, b)
        self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)
        for r in (a, b):
            self.assertEqual([self.decision(self.locked_guard(c, cwd=r)[1]) for c in ("make x", "ls")], ["deny", "allow"])

    def test_p2_worktrees_of_a_separate_git_folder_follow_their_main_checkout(self):
        (self.tmp / "store").mkdir()
        for name, init in (("plain", ()), ("sep", ("--separate-git-dir", str(self.tmp / "store" / "sep.git")))):
            with self.subTest(name):
                main, wt = self.repo_at(self.tmp / name, *init), self.tmp / f"{name}-wt"
                g = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-C", str(main)]
                for args in (["add", "-A"], ["commit", "-qm", "x"], ["worktree", "add", "-q", str(wt), "-b", "b"]):
                    subprocess.run(g + args, check=True, capture_output=True)
                r = self.plan(wt, ok=False)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("linked worktree", r.stderr)
                self.install(main)
                self.assertEqual([self.decision(self.locked_guard("make x", cwd=c)[1]) for c in (main, wt)], ["deny", "deny"])

    def test_p2_only_a_real_git_folder_starts_another_repository(self):
        self.install()
        for name, make in (("empty", lambda d: (d / ".git").mkdir()), ("file", lambda d: (d / ".git").write_text("gitdir: /nowhere\n"))):
            sub = self.repo / name
            sub.mkdir()
            make(sub)
            with self.subTest(name):
                self.assertEqual(self.decision(self.locked_guard("git push", cwd=sub)[1]), "deny")
        nested = self.repo / "nested"                               # control: git itself stops here
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        self.assertEqual(self.decision(self.locked_guard("git push", cwd=nested)[1]), "allow")

    def test_p1_a_command_that_enters_a_locked_repository_gets_its_rules(self):
        self.install()
        sub = self.repo / "pkg"
        sub.mkdir()
        self.env["HOME"] = str(self.tmp)
        name = self.repo.name
        for line in (f"cd {self.repo} && git push", f"git -C {self.repo} push", f"git -C '{self.repo}' push", f"cd {name} && git push",
                     f"cd {sub} && git push", f"cd ~/{name} && git push", f'cd "$HOME/{name}" && git push', f"git --git-dir={self.repo}/.git push",
                     f"git --git-dir {self.repo}/.git --work-tree {self.repo} push", f"(cd {name}; git push)", f"bash -c 'cd {name} && git push'",
                     f"pushd {self.repo}; git push; popd", f"make -C {name} firebase-deploy-x", f"cd pkg-not-there; cd {self.repo}; git push"):
            with self.subTest(line):
                self.assertEqual(self.both(line, cwd=self.tmp), ["deny", "deny"])
        for line in (f"cd {self.repo} && git status", f"ls {self.repo} && git push", f"git -C {self.tmp} push", "git push",
                     f"cp {self.repo}/a . ; git push", "echo 'unbalanced", f"make -C {name} build"):
            with self.subTest(control=line):
                self.assertEqual(self.both(line, cwd=self.tmp), ["allow", "allow"])

    def test_p1_each_relative_dash_c_continues_from_the_one_before(self):
        """External review F3 (15/12/2026): `git -C workspace -C demo` was read as two separate folders."""
        self.install()
        parent, name = self.repo.parent, self.repo.name
        top = parent.parent
        for line in (f"git -C {parent.name} -C {name} push", f"git -C {parent.name} --git-dir={name}/.git push",
                     f"git -C {parent.name} -C {name} --work-tree . push", f"make -C {parent.name} -C {name} firebase-deploy-x"):
            with self.subTest(line):
                self.assertEqual(self.both(line, cwd=top), ["deny", "deny"])
        for line in (f"git -C {parent.name} -C {parent.name} push", f"git -C {parent} -C {self.tmp} push"):
            with self.subTest(control=line):
                self.assertEqual(self.both(line, cwd=top), ["allow", "allow"])

    def test_p2_a_locale_does_not_drop_the_lock(self):
        repo = self.repo_at(self.tmp / "c\u00f3digo")
        self.install(repo)
        for loc in ("C", "POSIX", "en_US.ISO8859-1", "en_US.UTF-8"):
            for script, args in ((self.installed, ["hook", "--locked", "--tool", "claude"]), (GUARD, ["hook"])):
                with self.subTest(loc=loc, args=args):
                    payload = json.dumps({"tool_input": {"command": "make x"}, "cwd": str(repo)}, ensure_ascii=False).encode()
                    r = subprocess.run([sys.executable, "-I", str(script), *args], input=payload, capture_output=True, cwd=repo,
                                       env={**{k: v for k, v in self.env.items() if not k.startswith(("LC_", "LANG"))}, "LC_ALL": loc})
                    self.assertIn(b'"deny"', r.stdout, r.stderr)

    # plan and unlock ------------------------------------------------------------------------------------------------
    def test_p2_plan_after_an_interrupted_upgrade_gives_no_false_stop(self):
        self.install()
        for rel in ("skills/command-guard/scripts/command_guard.py", "lib/hooklog.py"):
            f = self.kit / "plugins/core" / rel
            f.write_text(f.read_text() + "\n# v2\n")
        self.kit_git("commit", "-qam", "v2")
        self.assertNotEqual(self.root(self.plan()[2], AGENT_KIT_LOCK_FAIL_AFTER="1").returncode, 0)
        _, _, cmd, out = self.plan()
        self.assertNotIn("STOP", out)
        self.assertEqual(self.root(cmd).returncode, 0)
        self.installed.write_text(self.installed.read_text() + "# edited\n")      # control: a real edit still stops
        self.assertIn(f"STOP: {self.installed}", self.plan()[3])

    def test_p2_a_moved_repository_can_be_unlocked(self):
        moved = self.repo_at(self.tmp / "moved")
        self.install(self.repo, moved)
        moved.rename(self.tmp / "elsewhere")
        os.symlink(self.tmp / "elsewhere", moved)
        r = self.lock("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"--unlock {moved}", r.stdout, "status says how to drop it")
        self.assertEqual(self.root(self.plan(unlock=[moved])[2]).returncode, 0)
        self.assertEqual(self.lock("status").returncode, 0, self.lock("status").stdout)
        self.assertIn("is not locked", self.plan(unlock=[self.tmp / "never"], ok=False).stderr)

    def test_p2_the_self_test_folder_is_not_a_repository_to_lock(self):
        d = Path(str(self.sys) + ("/private/tmp" if DARWIN else "/tmp")) / "agent-kit-lock-selftest"
        self.repo_at(d)
        r = self.plan(d, ok=False)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("self-test", r.stderr)


class Documented(unittest.TestCase):
    def test_the_readme_shows_the_root_command_plan_prints(self):
        """The person who types the password compares the printed command with the documented one."""
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import lock
        script = lock.ROOT_SCRIPT if DARWIN else lock.ROOT_SCRIPT.replace(lock.CHECK, "/usr/bin/shasum -a 256 -c -")
        readme = (KIT / "README.md").read_text()
        self.assertIn(f"sudo /bin/sh -c '{script}' agent-kit-lock <bundle> <sha256> <python>", readme)
        self.assertNotIn("'", script, "the script is shown inside single quotes")


if __name__ == "__main__":
    unittest.main()
