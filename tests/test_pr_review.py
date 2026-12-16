"""pr_review.py: start, verify rounds, exit codes, isolation and doctor, with fake verifier CLIs."""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

from helpers import KIT, PR_REVIEW, PROFILE, RepoCase, finding, report, verdict

sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
import testrun  # noqa: E402
import xvendor as xv  # noqa: E402


class Start(RepoCase):
    def test_requires_a_profile(self):
        self.replace_base_profile(None)
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("project-profile", r.stderr)

    def test_rejects_a_bad_profile(self):
        self.write(".agent-kit/project.md", "---\nfix_priorities: P0,P9\nallow_push: maybe\ntypo_key: 1\n---\n")
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 2)
        for text in ("P9", "allow_push", "typo_key"):
            self.assertIn(text, r.stderr)

    def test_escaped_quotes_in_a_quoted_value_reach_the_shell(self):
        import sys
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import xvendor as xv
        meta, _ = xv.parse_profile_text('---\nsetup_command: "cp \\"$A/x\\" y"\ntest_command: "python3 -c \'print(42)\'"\n---\n')
        self.assertEqual(meta["setup_command"], 'cp "$A/x" y')
        self.assertEqual(meta["test_command"], "python3 -c 'print(42)'")

    def test_refuses_when_the_verifier_is_logged_out(self):
        self.env["FAKE_LOGGED_OUT"] = "1"
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 2)
        self.assertIn("codex login", r.stderr)

    def test_nothing_to_review_on_the_base_branch(self):
        self.git("checkout", "-q", "main")
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 2)
        self.assertIn("nothing to review", r.stderr)

    def test_diff_includes_uncommitted_and_untracked_changes_without_touching_the_index(self):
        self.write("app.py", (self.repo / "app.py").read_text() + "\n# uncommitted line\n")
        self.write("new_module.py", "X = 1\n")
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        diff = (self.run_dir() / "pr.diff").read_text()
        self.assertIn("uncommitted line", diff)
        self.assertIn("new_module.py", diff)
        self.assertEqual(self.git("diff", "--cached"), "")
        self.assertNotIn(".agent-kit", self.git("status", "--porcelain"))

    def test_a_profile_added_by_the_reviewed_commits_is_refused(self):
        self.replace_base_profile(None)
        self.write(".agent-kit/project.md", PROFILE)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "the branch brings its own profile")
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 2)
        self.assertIn("arrives with the commits under review", r.stderr)

    def test_an_untracked_profile_is_the_users_own(self):
        self.replace_base_profile(None)
        self.write(".agent-kit/project.md", PROFILE)
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)


class Rounds(RepoCase):
    def start(self, host="claude"):
        r = self.pr("start", "--host", host)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_invalid_findings_are_rejected_before_any_round(self):
        self.start()
        (self.run_dir() / "findings.json").write_text(json.dumps({"summary": "s", "findings": [
            {**finding("F1"), "priority": "P7"}, {**finding("F1"), "axis": "style"}]}))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2)
        for text in ("priority", "axis", "duplicate"):
            self.assertIn(text, r.stderr)
        self.assertEqual(self.state()["round"], 0)

    def test_work_then_agreed_and_the_user_tree_is_untouched(self):
        self.start()
        self.write_findings([finding("F1"), finding("F2", priority="P2")])
        self.set_report(1, report([verdict("F1"), verdict("F2", "refuted", priority_ok=False)]))
        self.env["FAKE_WRITE_FILE"] = "1"
        status_before = self.git("status", "--porcelain")
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertIn("F2: verifier says refuted", r.stdout)
        self.assertIn("F1: confirmed P1, not fixed yet", r.stdout)
        self.assertEqual(self.git("status", "--porcelain"), status_before)
        self.assertEqual(len(self.worktrees()), 1)
        self.assertTrue((self.run_dir() / "shadow.git").is_dir())
        d = self.run_dir()
        for name in ("review.md", "round-1.verify.md", "round-1.verify.json", "PR-REVIEW.md",
                     "round-1.verifier-files.patch"):
            self.assertTrue((d / name).exists(), name)
        self.assertIn("test_from_verifier.py", (d / "round-1.verifier-files.patch").read_text())
        seen = self.capture / "round-1"
        for name in ("findings.json", "pr.diff", "fixes.diff", "fixes-this-round.diff", "project.md",
                     "guidelines.md", "unslop.md", "unslop-patterns.md"):
            self.assertTrue((seen / name).exists(), name)
        self.assertFalse((seen / "previous-verification.json").exists())

        # the author fixes F1 and withdraws F2
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return 0"))
        self.write_findings([finding("F1", status="fixed", fix_files=["app.py"]),
                             finding("F2", priority="P2", status="withdrawn")])
        self.set_report(2, report([verdict("F1", fix_status="verified"), verdict("F2", "refuted")]))
        self.env.pop("FAKE_WRITE_FILE")
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("return 0", (self.capture / "round-2" / "fixes-this-round.diff").read_text())
        self.assertTrue((self.capture / "round-2" / "previous-verification.json").exists())
        self.assertIn("Agreed", (d / "PR-REVIEW.md").read_text())
        self.assertEqual(self.state()["status"], "agreed")

    def test_the_users_git_directory_is_never_written(self):
        self.write("app.py", (self.repo / "app.py").read_text() + "# uncommitted\n")
        self.write("new_module.py", "X = 1\n")
        before = self.git_dir_state()
        self.start()
        self.write_findings([finding("F1")])
        self.set_report(1, report([verdict("F1")]))
        self.env["FAKE_WRITE_FILE"] = "1"
        self.assertEqual(self.pr("verify").returncode, 10)
        self.write("app.py", (self.repo / "app.py").read_text().replace("return -total", "return 0"))
        self.write_findings([finding("F1", status="fixed", fix_files=["app.py"])])
        self.set_report(2, report([verdict("F1", fix_status="verified")]))
        self.assertEqual(self.pr("verify").returncode, 0)
        self.assertEqual(self.git_dir_state(), before)
        self.assertNotIn(".agent-kit", self.git("status", "--porcelain", "--ignored=no"))

    def test_snapshots_keep_tracked_ignored_and_sparse_files_and_leave_out_kit_files(self):
        self.git("checkout", "-q", "main")                                # tracked on the base branch
        self.write("config/local.json", "{}\n")
        self.write("sparse.txt", "kept by the index\n")
        self.git("add", "config/local.json", "sparse.txt")
        self.git("commit", "-q", "-m", "tracked files")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "main")
        self.write(".gitignore", "__pycache__/\nconfig/\n")            # tracked, yet matches .gitignore
        self.git("commit", "-q", "-am", "ignore config")
        self.git("update-index", "--skip-worktree", "sparse.txt")
        (self.repo / "sparse.txt").unlink()                               # sparse: not on disk
        self.write(".agent-kit/notes.md", "local notes\n")                # kit files are never the change
        self.write(".agent-kit/project.md", PROFILE + "\n- a local edit\n")
        before = self.git_dir_state()
        self.start()
        diff = (self.run_dir() / "pr.diff").read_text()
        self.assertNotIn("config/local.json", diff)
        self.assertNotIn("sparse.txt", diff)
        self.assertNotIn(".agent-kit", diff)
        self.assertIn("refund", diff)
        self.assertEqual(self.git_dir_state(), before)
        self.assertFalse((self.repo / "sparse.txt").exists())             # the work tree was not written

    def test_a_submodule_that_is_not_checked_out_is_not_a_deletion(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        for args in (("init", "-q"), ("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
                                      "-m", "lib")):
            subprocess.run(["git", *args], cwd=sub, check=True)
        self.git("checkout", "-q", "main")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/lib")
        self.git("commit", "-q", "-m", "submodule")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "main")
        self.git("submodule", "deinit", "-q", "-f", "vendor/lib")         # as in a fresh clone: an empty folder
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.start()
        diff = (self.run_dir() / "pr.diff").read_text()
        self.assertNotIn("vendor/lib", diff)
        self.assertIn("refund", diff)

    def test_non_utf8_text_and_accented_file_names_do_not_stop_the_review(self):
        (self.repo / "notes.txt").write_bytes("café = 1\n".encode("latin-1"))
        self.write("café.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "latin-1 notes")
        self.start()
        diff = (self.run_dir() / "pr.diff").read_bytes()
        self.assertIn("b/café.py".encode(), diff)                         # the real name, not "caf\303\251.py"
        self.assertIn("café = 1".encode("latin-1"), diff)                 # the file's own bytes, not �

    def test_the_review_diff_of_a_binary_change_reverses_to_the_base(self):
        (self.repo / "logo.bin").write_bytes(bytes(range(256)) * 8)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a binary file")
        self.start()
        diff = self.run_dir() / "pr.diff"
        self.assertIn(b"GIT binary patch", diff.read_bytes())
        r = subprocess.run(["git", "apply", "--check", "-R", str(diff)], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_patches_of_non_utf8_files_still_apply(self):
        (self.repo / "notes.txt").write_bytes("café = 1\n".encode("latin-1"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "latin-1 notes")
        self.start()
        self.write_findings([finding("F1")])
        self.set_report(1, report([verdict("F1")]))
        self.env["FAKE_APPEND_LATIN1"] = "notes.txt"
        self.env["FAKE_WRITE_BINARY"] = "fixture.bin"
        self.assertEqual(self.pr("verify").returncode, 10)
        d = self.run_dir()
        patch = d / "round-1.verifier-files.patch"
        self.assertIn("maçã = 2".encode("latin-1"), patch.read_bytes())
        self.assertIn(b"GIT binary patch", patch.read_bytes())            # a binary file applies from the patch too
        r = subprocess.run(["git", "apply", "--check", str(patch)], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)                       # applies on the reviewed tree
        subprocess.run(["git", "apply", str(patch)], cwd=self.repo, check=True)
        self.assertEqual((self.repo / "fixture.bin").read_bytes(), bytes(range(256)) * 4)
        (self.repo / "fixture.bin").unlink()
        self.git("checkout", "--", "notes.txt")
        r = subprocess.run(["git", "apply", "--check", "-R", str(d / "pr.diff")], cwd=self.repo, capture_output=True,
                           text=True)
        self.assertEqual(r.returncode, 0, r.stderr)                       # and the review diff reverses to the base

    def test_verify_and_status_never_pick_another_sessions_run(self):
        a = {**self.env, "CLAUDE_CODE_SESSION_ID": "session-a"}
        b = {**self.env, "CLAUDE_CODE_SESSION_ID": "session-b"}
        self.assertEqual(self.pr("start", "--host", "claude", env=a).returncode, 0)
        run_a = self.run_dir()
        self.assertEqual(self.pr("start", "--host", "claude", env=b).returncode, 0)   # newer, another session
        run_b = self.run_dir()
        self.assertNotEqual(run_a, run_b)
        self.assertIn(f"run: {run_a}", self.pr("status", env=a).stdout)
        self.assertIn(f"run: {run_b}", self.pr("status", env=b).stdout)
        r = self.pr("status")                                             # outside any agent session
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--run", r.stderr)
        self.assertIn(f"run: {run_a}", self.pr("status", "--run", str(run_a)).stdout)

    def test_outside_a_session_a_run_is_picked_only_when_it_is_the_only_one(self):
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)          # by hand, no session
        first = self.run_dir()
        self.assertIn(f"run: {first}", self.pr("status").stdout)
        st = json.loads((first / "state.json").read_text())
        del st["session"]                                                 # a run from before sessions were recorded
        (first / "state.json").write_text(json.dumps(st))
        self.assertIn(f"run: {first}", self.pr("status").stdout)
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)          # a second one, also by hand
        r = self.pr("status")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("nothing says which one you mean", r.stderr)
        self.assertIn(f"--run {first.relative_to(self.repo)}", r.stderr)
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"run: {first}", self.pr("status", "--run", str(first)).stdout)

    def test_diffs_ignore_the_users_git_config(self):
        home = self.tmp / "home"                                          # the user's ~/.gitconfig
        home.mkdir()
        (home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n\texternal = false\n\trelative = true\n"
                                         "[color]\n\tui = always\n")
        self.env["HOME"] = str(home)
        self.start()
        diff = (self.run_dir() / "pr.diff").read_text()
        self.assertIn("diff --git a/app.py b/app.py", diff)
        self.assertNotIn("\x1b[", diff)

    def test_a_stale_codex_report_is_never_reused(self):
        self.start()
        self.write_findings([finding("F1")])
        self.set_report(1, report([verdict("F1")]))
        self.assertEqual(self.pr("verify").returncode, 10)
        self.set_report(2, report([verdict("F1")]))
        self.env["FAKE_NO_OUTPUT"] = "1"                                  # codex exits 0 and writes nothing
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("no valid JSON report", r.stderr)
        self.assertEqual(self.state()["round"], 1)

    def test_network_without_domains_is_a_warning(self):
        self.write(".agent-kit/project.md", PROFILE.replace("language: en", "language: en\nverifier_network: true"))
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("without `verifier_domains`", r.stderr)

    def test_a_committed_change_to_kit_files_is_reviewed(self):
        self.git("checkout", "-q", "main")                                  # the guard is on the base branch
        self.write(".agent-kit/guard.json", '{"rules": [{"command": "git", "args": ["push"], "reason": "no"}]}')
        self.git("add", ".agent-kit/guard.json")
        self.git("commit", "-q", "-m", "guard")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "main")
        self.write(".agent-kit/guard.json", '{"rules": []}')               # the branch empties the guard
        self.git("commit", "-q", "-am", "empty the guard")
        self.write(".agent-kit/notes.md", "local, untracked\n")
        self.start()
        diff = (self.run_dir() / "pr.diff").read_text()
        self.assertIn(".agent-kit/guard.json", diff)
        self.assertNotIn(".agent-kit/notes.md", diff)

    def test_a_branch_cannot_choose_its_own_base(self):
        self.write(".agent-kit/project.md", PROFILE.replace("base_branch: main", "base_branch: feature/x"))
        self.git("commit", "-q", "-am", "the branch points the base at itself")
        self.write("app.py", (self.repo / "app.py").read_text() + "# more\n")
        self.start()
        self.assertEqual(self.state()["base"], "main")
        self.assertIn("refund", (self.run_dir() / "pr.diff").read_text())

    def test_an_explicit_base_works_without_a_default_branch(self):
        self.git("branch", "-m", "main", "trunk")
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 2)
        self.assertIn("pass --base", r.stderr)
        r = self.pr("start", "--host", "claude", "--base", "trunk")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state()["base"], "trunk")

    def test_a_gitflow_trunk_is_chosen_with_base_not_by_the_branch_profile(self):
        self.replace_base_profile(None)                                   # main has no profile
        self.git("checkout", "-q", "-b", "develop", "main")
        self.write(".agent-kit/project.md", PROFILE.replace("base_branch: main", "base_branch: develop"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "profile on develop")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "develop")
        r = self.pr("start", "--host", "claude")
        self.assertIn("ignoring base_branch `develop`", r.stderr)          # a committed profile never sets the base
        r = self.pr("start", "--host", "claude", "--base", "develop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state()["base"], "develop")

    def test_a_sparse_file_missing_locally_keeps_the_base_version(self):
        self.git("checkout", "-q", "main")
        self.write("ghost.txt", "on the base\n")
        self.git("add", "ghost.txt")
        self.git("commit", "-q", "-m", "ghost")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "main")
        self.git("update-index", "--cacheinfo", "100644,1111111111111111111111111111111111111111,ghost.txt")
        self.git("update-index", "--skip-worktree", "ghost.txt")         # a partial clone without the blob
        (self.repo / "ghost.txt").unlink()
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not in the local object store", r.stderr)
        self.assertNotIn("ghost.txt", (self.run_dir() / "pr.diff").read_text())

    def test_a_branch_cannot_be_its_own_base_through_an_alias(self):
        self.replace_base_profile(None)                                   # nothing on main decides the base
        self.git("tag", "self-tag")
        for alias in ("feature/x~0", "refs/heads/feature/x", "self-tag", "@~1", "feature/x~1", "HEAD@{0}~1"):
            with self.subTest(alias=alias):
                self.write(".agent-kit/project.md", PROFILE.replace("base_branch: main", f"base_branch: {alias}"))
                self.git("add", ".agent-kit/project.md")
                self.git("commit", "-q", "-m", f"base {alias}")
                self.git("tag", "-f", "self-tag")                         # the tag follows the branch
                r = self.pr("start", "--host", "claude")
                self.assertIn("ignoring base_branch", r.stderr)           # the alias is not the base: main is
                self.assertEqual(r.returncode, 2, r.stderr)               # and the branch's own profile is refused
                self.assertIn("arrives with the commits under review", r.stderr)
                r = self.pr("doctor", "--host", "claude", "--run-tests")
                self.assertIn("base branch: main", r.stdout)
                self.assertNotIn("(trusted profile): exit", r.stdout)     # the branch's command never ran

    def test_an_explicit_base_may_be_any_revision(self):
        r = self.pr("start", "--host", "claude", "--base", "HEAD~1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("refund", (self.run_dir() / "pr.diff").read_text())

    def test_a_boolean_base_branch_does_not_crash(self):
        self.replace_base_profile(None)
        self.write(".agent-kit/project.md", PROFILE.replace("base_branch: main", "base_branch: true"))
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_partial_clone_stops_with_a_clear_message_and_no_fetch(self):
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")       # lets the test's own checkout fetch
        clone = self.tmp / "partial"
        self.git("checkout", "-q", "main")                                 # the clone's default branch is main
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{self.repo}",
                        str(clone)], check=True, capture_output=True)
        self.git("checkout", "-q", "feature/x")
        subprocess.run(["git", "checkout", "-q", "-b", "feature/x", "origin/feature/x"], cwd=clone, check=True,
                       capture_output=True)
        git_dir = clone / ".git"
        before = sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in git_dir.rglob("*") if p.is_file())
        r = subprocess.run([sys.executable, str(PR_REVIEW), "start", "--host", "claude"], cwd=clone,
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("partial clone", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        after = sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in git_dir.rglob("*") if p.is_file())
        self.assertEqual(after, before, "the kit wrote to the partial clone's .git (a lazy fetch?)")

    def test_a_file_ignored_between_rounds_leaves_the_snapshot(self):
        self.write("notes.txt", "draft\n")
        self.start()
        self.write(".gitignore", "__pycache__/\nnotes.txt\n")
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.assertEqual(self.pr("verify").returncode, 0)
        seen = json.loads((self.capture / "round-1.env.json").read_text())
        self.assertNotIn("notes.txt", seen["files"])

    def test_a_large_sparse_checkout_does_not_overflow_the_command_line(self):
        n = 30000                                                         # ids alone exceed macOS's 1 MB ARG_MAX
        entries = "".join(f"100644 {i:040x}\tsparse/f{i:05d}.txt\n" for i in range(1, n + 1))
        subprocess.run(["git", "update-index", "--index-info"], input=entries, cwd=self.repo, text=True, check=True)
        paths = "".join(f"sparse/f{i:05d}.txt\n" for i in range(1, n + 1))
        subprocess.run(["git", "update-index", "--skip-worktree", "--stdin"], input=paths, cwd=self.repo, text=True,
                       check=True)
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertIn(f"{n} sparse file(s) are not in the local object store", r.stderr)

    def test_head_is_never_a_base(self):
        self.replace_base_profile(None)
        self.write(".agent-kit/project.md", PROFILE.replace("base_branch: main", "base_branch: HEAD"))
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot be the base", r.stderr)

    def test_a_tracked_ignored_file_behind_a_symlink_does_not_stop_the_run(self):
        self.git("checkout", "-q", "main")
        self.write("vendor/lib/data.json", "{}\n")
        self.git("add", "vendor/lib/data.json")
        self.git("commit", "-q", "-m", "vendor")
        self.git("checkout", "-q", "feature/x")
        self.git("rebase", "-q", "main")
        self.write(".gitignore", "__pycache__/\nvendor/\n")
        self.git("commit", "-q", "-am", "ignore vendor")
        import shutil
        shutil.rmtree(self.repo / "vendor")
        (self.tmp / "elsewhere" / "lib").mkdir(parents=True)
        (self.repo / "vendor").symlink_to(self.tmp / "elsewhere")
        self.start()

    def test_a_finding_cannot_disappear_between_rounds(self):
        self.start()
        self.write_findings([finding("F1"), finding("F2", priority="P3")])
        self.set_report(1, report([verdict("F1"), verdict("F2")]))
        self.assertEqual(self.pr("verify").returncode, 10)
        self.write_findings([finding("F2", priority="P3")])          # F1 dropped, code unchanged
        self.set_report(2, report([verdict("F2")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: was in an earlier round and is missing", r.stdout)

    def test_withdrawing_a_confirmed_finding_is_a_discrepancy(self):
        self.start()
        self.write_findings([finding("F1", status="withdrawn")])
        self.set_report(1, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("withdrawn by the author, but the verifier confirms it", r.stdout)

    def test_deferring_a_confirmed_p1_goes_to_the_user(self):
        self.start()
        self.write_findings([{**finding("F1", status="deferred"), "response": "later"}])
        self.set_report(1, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 20, r.stdout)
        gate = (self.run_dir() / "HUMAN-GATE.md").read_text()
        self.assertIn("only the user can defer a P1", gate)
        self.assertIn("need the user's decision", gate)

    def test_a_deferred_finding_the_verifier_rates_differently_stays_open(self):
        # the author defers a P3; the verifier confirms it and says it is a P1: not agreed, the priority is discussed
        self.start()
        self.write_findings([{**finding("F1", priority="P3", status="deferred"), "response": "cosmetic"}])
        self.set_report(1, report([verdict("F1", priority_ok=False, proposed="P1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: verifier proposes P1 instead of P3", r.stdout)
        # the author accepts P1 and still defers: now it is the user's call
        self.write_findings([{**finding("F1", priority="P1", status="deferred"), "response": "cosmetic"}])
        self.set_report(2, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 20, r.stdout)
        self.assertIn("only the user can defer a P1", (self.run_dir() / "HUMAN-GATE.md").read_text())

    def test_a_deferred_finding_partly_confirmed_at_another_priority_stays_open(self):
        # "partial" still means there is a real problem: the verifier's P1 for a deferred P3 cannot end as agreed
        self.start()
        self.write_findings([{**finding("F1", priority="P3", status="deferred"), "response": "cosmetic"}])
        self.set_report(1, report([verdict("F1", "partial", priority_ok=False, proposed="P1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: verifier proposes P1 instead of P3", r.stdout)

    def test_a_deferred_finding_the_verifier_refutes_needs_no_priority_talk(self):
        self.start()
        self.write_findings([{**finding("F1", priority="P3", status="deferred"), "response": "cosmetic"}])
        self.set_report(1, report([verdict("F1", "refuted", priority_ok=False, proposed="P1")]))
        self.assertEqual(self.pr("verify").returncode, 0)

    def test_a_priority_answer_that_contradicts_itself_counts_as_a_disagreement(self):
        # the verifier answers twice (priority_ok, proposed_priority); "ok" next to another priority is not agreement
        cases = [("deferred", verdict("F1", priority_ok=True, proposed="P1"), "yet it proposes P1 instead of P3"),
                 ("open", verdict("F1", priority_ok=True, proposed="P1"), "yet it proposes P1 instead of P3"),
                 ("deferred", verdict("F1", "partial", priority_ok=True, proposed="P0"), "yet it proposes P0"),
                 ("open", verdict("F1", priority_ok=False, proposed="P3"), "yet it proposes the same P3")]
        for status, v, text in cases:
            with self.subTest(status=status, v=v):
                self.setUp()
                self.start()
                self.write_findings([{**finding("F1", priority="P3", status=status), "response": "cosmetic"}])
                self.set_report(1, report([v]))
                r = self.pr("verify")
                self.assertEqual(r.returncode, 10, r.stdout)
                self.assertIn("F1: the verifier's priority answer contradicts itself", r.stdout)
                self.assertIn(text, r.stdout)
                self.doCleanups()

    def test_a_proposed_priority_equal_to_the_authors_is_agreement(self):
        self.start()
        self.write_findings([{**finding("F1", priority="P3", status="deferred"), "response": "cosmetic"}])
        self.set_report(1, report([verdict("F1", priority_ok=True, proposed="P3")]))
        self.assertEqual(self.pr("verify").returncode, 0)

    def test_a_deferred_p1_only_partly_confirmed_gets_another_round_then_the_user(self):
        # partial + same priority used to end as agreed: a real P1, narrower than written, deferred with nobody asked
        self.start()
        self.write_findings([{**finding("F1", priority="P1", status="deferred"), "response": "later"}])
        self.set_report(1, report([verdict("F1", "partial")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: deferred P1, but the verifier says partial", r.stdout)
        # the author corrects the finding to what the verifier showed and still defers it: now the user decides
        self.set_report(2, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 20, r.stdout)
        self.assertIn("only the user can defer a P1", (self.run_dir() / "HUMAN-GATE.md").read_text())

    def test_a_deferred_finding_not_confirmed_ends_when_nothing_is_at_stake(self):
        # refuted and unverifiable keep the rule they had; so does a partial P3, which the author may defer alone
        for priority, v in (("P1", "refuted"), ("P1", "unverifiable"), ("P3", "partial")):
            with self.subTest(priority=priority, verdict=v):
                self.setUp()
                self.start()
                self.write_findings([{**finding("F1", priority=priority, status="deferred"), "response": "later"}])
                self.set_report(1, report([verdict("F1", v)]))
                self.assertEqual(self.pr("verify").returncode, 0)
                self.doCleanups()

    def test_withdrawing_a_partly_confirmed_p1_does_not_end_the_review(self):
        # deferred -> another round -> the author just withdraws it, the verifier still says part of it is real
        self.start()
        self.write_findings([{**finding("F1", priority="P1", status="deferred"), "response": "later"}])
        self.set_report(1, report([verdict("F1", "partial")]))
        self.assertEqual(self.pr("verify").returncode, 10)
        self.write_findings([{**finding("F1", priority="P1", status="withdrawn"), "response": "not real"}])
        self.set_report(2, report([verdict("F1", "partial")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: withdrawn by the author, but the verifier says partial", r.stdout)
        self.set_report(3, report([verdict("F1", "partial")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 20, r.stdout)
        self.assertIn("withdrawn by the author, but the verifier says partial",
                      (self.run_dir() / "HUMAN-GATE.md").read_text())

    def test_withdrawn_findings_by_verdict_and_priority(self):
        cases = [("P3", verdict("F1", "partial"), 0, None),                      # a partly real P3 may be dropped
                 ("P3", verdict("F1", "partial", priority_ok=False, proposed="P1"), 10, "verifier proposes P1"),
                 ("P3", verdict("F1", "partial", priority_ok=True, proposed="P0"), 10, "contradicts itself"),
                 ("P2", verdict("F1", "partial"), 10, "the verifier says partial"),
                 ("P1", verdict("F1", "refuted"), 0, None),
                 ("P1", verdict("F1", "unverifiable"), 0, None)]
        for priority, v, code, text in cases:
            with self.subTest(priority=priority, v=v):
                self.setUp()
                self.start()
                self.write_findings([{**finding("F1", priority=priority, status="withdrawn"), "response": "no"}])
                self.set_report(1, report([v]))
                r = self.pr("verify")
                self.assertEqual(r.returncode, code, r.stdout)
                if text:
                    self.assertIn(text, r.stdout)
                self.doCleanups()

    def test_the_human_gate_names_both_the_verdict_and_the_priority_dispute(self):
        self.start()
        self.write_findings([finding("F1", priority="P3")])
        for n in (1, 2, 3):
            self.set_report(n, report([verdict("F1", "partial", priority_ok=True, proposed="P1")]))
            r = self.pr("verify")
        self.assertEqual(r.returncode, 20, r.stdout)
        gate = (self.run_dir() / "HUMAN-GATE.md").read_text()
        self.assertIn("F1: verifier says partial", gate)
        self.assertIn("yet it proposes P1 instead of P3", gate)

    def test_a_deferred_p3_partly_confirmed_at_another_priority_reports_the_verdict_too(self):
        self.start()
        self.write_findings([{**finding("F1", priority="P3", status="deferred"), "response": "cosmetic"}])
        self.set_report(1, report([verdict("F1", "partial", priority_ok=True, proposed="P1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: deferred P3, but the verifier says partial", r.stdout)
        self.assertIn("yet it proposes P1 instead of P3", r.stdout)
        self.assertNotIn("only the user can defer a confirmed P3", r.stdout)     # the author may defer a P3 alone

    def test_two_verdicts_for_one_finding_are_never_an_agreement(self):
        # the last verdict used to win, so the order of the verifier's answers decided the review
        cases = [("withdrawn", [], verdict("F1", "partial"), verdict("F1", "refuted")),
                 ("fixed", ["app.py"], verdict("F1", fix_status="incomplete"), verdict("F1", fix_status="verified"))]
        for status, files, one, two in cases:
            for pair in ([one, two], [two, one]):
                with self.subTest(status=status, pair=pair):
                    self.setUp()
                    self.start()
                    self.write_findings([{**finding("F1", status=status, fix_files=files), "response": "r"}])
                    self.set_report(1, report(pair))
                    r = self.pr("verify")
                    self.assertEqual(r.returncode, 10, r.stdout)
                    self.assertIn("F1: the verifier reported on it 2 times", r.stdout)
                    self.doCleanups()

    def test_the_summary_shows_two_verdicts_as_conflicting_not_the_last_one(self):
        for order in (("incomplete", "verified"), ("verified", "incomplete")):
            with self.subTest(order=order):
                self.setUp()
                self.start()
                self.write_findings([finding("F1", status="fixed", fix_files=["app.py"])])
                self.set_report(1, report([verdict("F1", fix_status=x) for x in order]))
                self.assertEqual(self.pr("verify").returncode, 10)
                row = next(l for l in (self.run_dir() / "PR-REVIEW.md").read_text().splitlines() if l.startswith("| F1 "))
                self.assertIn(f"| conflicting: confirmed / confirmed | conflicting: {order[0]} / {order[1]} |", row)
                self.doCleanups()

    def test_a_verdict_for_a_finding_that_does_not_exist_is_a_discrepancy(self):
        self.start()
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1"), verdict("F9")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F9: the verifier reported on it, but it is not in findings.json", r.stdout)

    def test_a_deferred_p1_the_verifier_rates_lower_is_discussed_before_the_gate(self):
        self.start()
        self.write_findings([{**finding("F1", priority="P1", status="deferred"), "response": "later"}])
        self.set_report(1, report([verdict("F1", priority_ok=False, proposed="P3")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10, r.stdout)
        self.assertIn("F1: verifier proposes P3 instead of P1", r.stdout)

    def test_a_profile_changed_by_the_reviewed_commits_is_not_used(self):
        self.write(".agent-kit/project.md", PROFILE.replace(
            "language: en", "language: en\nsetup_command: mkdir -p build && touch build/setup-ran"))
        self.git("commit", "-q", "-am", "the branch changes the setup")
        r = self.pr("start", "--host", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("using its version at", r.stderr)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(json.loads((self.capture / "round-1.env.json").read_text())["setup_ran"])
        self.assertNotIn("setup_command", (self.capture / "round-1" / "project.md").read_text())

    def test_open_p3_is_not_a_pending_fix(self):
        self.start()
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.assertEqual(self.pr("verify").returncode, 0)

    def test_priority_disagreement_missed_and_regression_count(self):
        self.start()
        self.write_findings([finding("F1", status="fixed", fix_files=["app.py"])])
        self.set_report(1, report([verdict("F1", priority_ok=False, proposed="P0", fix_status="incomplete")],
                                  missed=[{"title": "SQL injection", "priority": "P0", "axis": "security",
                                           "location": "app.py:9", "evidence": "e"}],
                                  regressions=[{"title": "broke refund", "location": "app.py:6", "evidence": "e"}]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10)
        for text in ("proposes P0", "fix is incomplete", "missed P0: SQL injection", "regression: broke refund"):
            self.assertIn(text, r.stdout)

    def test_a_finding_the_verifier_skipped_is_a_discrepancy(self):
        self.start()
        self.write_findings([finding("F1"), finding("F2")])
        self.set_report(1, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 10)
        self.assertIn("F2: the verifier did not report on it", r.stdout)

    def test_human_gate_after_three_rounds_then_no_fourth(self):
        self.start()
        self.write_findings([finding("F1")])
        for n in (1, 2, 3):
            self.set_report(n, report([verdict("F1", "refuted")]))
        self.assertEqual(self.pr("verify").returncode, 10)
        self.assertEqual(self.pr("verify").returncode, 10)
        r = self.pr("verify")
        self.assertEqual(r.returncode, 20, r.stdout)
        self.assertTrue((self.run_dir() / "HUMAN-GATE.md").exists())
        self.assertEqual(self.pr("verify").returncode, 4)

    def test_a_failed_verifier_leaves_no_round_and_no_worktree(self):
        self.start()
        self.write_findings([finding("F1")])
        self.env["FAKE_FAIL"] = "1"
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.state()["round"], 0)
        self.assertEqual(len(self.worktrees()), 1)

    def test_codex_host_runs_claude_without_the_api_key(self):
        self.start(host="codex")
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.env["ANTHROPIC_API_KEY"] = "sk-test-not-real"
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = json.loads((self.capture / "round-1.env.json").read_text())
        self.assertEqual(seen["tool"], "claude")
        self.assertFalse(seen["has_api_key"])
        args = seen["args"]
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertTrue(settings["sandbox"]["failIfUnavailable"])

    def test_codex_verifier_runs_sandboxed_in_the_copy(self):
        self.start(host="claude")
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.assertEqual(self.pr("verify").returncode, 0)
        seen = json.loads((self.capture / "round-1.env.json").read_text())
        args = seen["args"]
        self.assertEqual(seen["tool"], "codex")
        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
        self.assertNotEqual(seen["workdir"], str(self.repo))
        self.assertIn("apps", args)


class WorktreeSetup(RepoCase):
    def test_links_and_setup_reach_the_copy_but_not_the_patch(self):
        self.write(".gitignore", "__pycache__/\ndeps/\n")
        self.git("commit", "-q", "-am", "ignore deps")
        self.replace_base_profile(PROFILE.replace(
            "language: en", "language: en\nworktree_links: deps\nsetup_command: mkdir -p build && touch build/setup-ran"))
        self.write("deps/lib.txt", "a dependency the copy needs\n")          # after: main does not ignore deps/
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.env["FAKE_WRITE_FILE"] = "1"
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = json.loads((self.capture / "round-1.env.json").read_text())
        self.assertIn("deps", seen["symlinks"])
        self.assertTrue(seen["setup_ran"])
        patch = (self.run_dir() / "round-1.verifier-files.patch").read_text()
        self.assertIn("test_from_verifier.py", patch)
        self.assertNotIn("deps", patch)
        self.assertNotIn("setup-ran", patch)                       # made by the setup, not by the verifier

    def test_setup_can_read_the_users_checkout(self):
        self.write(".gitignore", "__pycache__/\ncache/\n")
        self.git("commit", "-q", "-am", "ignore cache")
        self.write("cache/config.json", "{}\n")                      # a local, git-ignored cache
        self.replace_base_profile(PROFILE.replace("language: en", "language: en\nsetup_command: mkdir -p build && "
                                                  "cp \"$AGENT_KIT_SOURCE_ROOT/cache/config.json\" build/setup-ran"))
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads((self.capture / "round-1.env.json").read_text())["setup_ran"])

    def test_failing_setup_stops_the_round(self):
        self.replace_base_profile(PROFILE.replace("language: en", "language: en\nsetup_command: exit 7"))
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1")])
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2)
        self.assertIn("setup_command", r.stderr)
        self.assertEqual(self.state()["round"], 0)
        self.assertEqual(len(self.worktrees()), 1)


# The temp folder every user and process shares. Commands must not write there.
SHARED_TMP = "/private/tmp" if sys.platform == "darwin" else "/tmp"


class Isolation(RepoCase):
    """Setup and test commands run with the verifier's limits: they can write only in the throwaway copy and the
    temp folders. The repository here lives outside the temp folders, so a write into it must be denied."""
    base_dir = str(KIT / ".test-tmp")

    def test_setup_cannot_write_into_the_users_checkout(self):
        target = self.repo / "escaped.txt"
        self.write(".agent-kit/project.md", PROFILE.replace(
            "language: en", f"language: en\nsetup_command: echo x > '{target}'"))
        self.git("commit", "-q", "-am", "setup that escapes")
        self.replace_base_profile(PROFILE.replace("language: en", f"language: en\nsetup_command: echo x > '{target}'"))
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("setup_command", r.stderr)
        self.assertFalse(target.exists())

    def test_doctor_runs_the_tests_in_a_copy_and_cannot_write_into_the_checkout(self):
        target = self.repo / "doctor-escaped.txt"
        self.write("escape.py", f"import os\ntry:\n    open({str(target)!r}, 'w').write('x')\nexcept OSError:\n    pass\n"
                                "if os.path.exists('app.py'):\n    print('ran-in-' + os.path.basename(os.getcwd()))\n")
        self.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'", "python3 escape.py"))
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertIn("(trusted profile): passes", r.stdout, r.stdout + r.stderr)
        self.assertIn("ran-in-repo", r.stdout)                            # the copy has the project's files
        self.assertFalse(target.exists(), "the doctor's test command wrote into the user's checkout")
        self.assertEqual(len(self.worktrees()), 1)                        # no extra worktree left behind
        self.assertEqual(self.git("status", "--porcelain"), "")           # and no run folder or file in the checkout

        shared = Path(SHARED_TMP) / f"agent-kit-escape-{self.tmp.name}"
        self.addCleanup(lambda: shared.unlink(missing_ok=True))
        code, out = xv.run_isolated(f'echo own > "$TMPDIR/own" && cat "$TMPDIR/own" && echo "$TMPDIR"', self.repo,
                                    {"timeout_minutes": 1}, 60)
        self.assertEqual(code, 0, out)
        private = Path(out.splitlines()[-1])
        self.assertIn("agent-kit-tmp-", private.name)
        self.assertFalse(private.exists(), "the private temp folder outlived the command")
        code, out = xv.run_isolated(f"echo x > '{shared}'", self.repo, {"timeout_minutes": 1}, 60)
        if sys.platform == "darwin":
            self.assertNotEqual(code, 0)              # refused
        else:
            self.assertEqual(code, 0, out)            # Linux: /tmp inside is the command's own folder, so it works...
        self.assertFalse(shared.exists(), "a command wrote into the shared temp folder")      # ...and never lands here

    def test_the_linux_sandbox_mounts_in_the_order_that_keeps_the_checkout_read_only(self):
        """bwrap_args is plain data, so the order is checked on every system: a later mount covers an earlier one."""
        private, copy = self.tmp / "private", self.tmp / "copy"
        private.mkdir()
        copy.mkdir()
        sock = "/home/someone/.agent/sock"
        args = xv.bwrap_args([str(self.tmp), str(self.tmp / "missing")], False, protect=[self.repo],
                             own=[copy, private], private=private, chdir=copy, sockets=[sock])
        text = " ".join(args)
        order = [text.index(x) for x in ("--ro-bind / /", "--tmpfs /run", f"--bind {private} /tmp",
                                         f"--bind {self.tmp} {self.tmp}", f"--ro-bind {self.repo} {self.repo}",
                                         f"--bind {copy} {copy}", f"--ro-bind /dev/null {sock}")]
        self.assertEqual(order, sorted(order), text)      # read-only, hidden, wider to narrower, socket masks last
        self.assertNotIn("missing", text)                                 # a folder that does not exist is skipped
        self.assertIn("--unshare-all", args)                              # own processes, IPC and network
        self.assertNotIn("--share-net", args)
        self.assertIn("--tmpfs /var/tmp", text)
        self.assertEqual(args[-3:], ["--new-session", "--die-with-parent", "--"])
        self.assertIn(f"--chdir {copy}", text)
        self.assertIn("--share-net", xv.bwrap_args([], True, own=[copy], private=private))

    def test_a_sandbox_that_never_starts_the_command_is_not_a_failing_command(self):
        """Told apart by the start mark, never by words in the output, in both directions."""
        real = xv.run_argv
        self.addCleanup(setattr, xv, "run_argv", real)
        xv.run_argv = lambda argv, cwd, timeout, env=None, **more: (1, "bwrap: Can't mount proc on /newroot/proc")
        with self.assertRaises(SystemExit):                               # nothing ran: never a red test
            xv.run_isolated("python3 -c 'raise SystemExit(1)'", self.repo, {"timeout_minutes": 1}, 60)

        def started_then_failed(argv, cwd, timeout, env=None, **more):
            self.assertEqual((argv[-1], xv.STARTED in argv), ("run-tests", True))   # an outer sh marks the start
            Path(env["AGENT_KIT_STARTED"]).write_text("started")
            return 7, "FAILED test_x: setting up uid map: Permission denied"      # the test's own words
        xv.run_argv = started_then_failed
        code, out = xv.run_isolated("run-tests", self.repo, {"timeout_minutes": 1}, 60)
        self.assertEqual(code, 7)                                         # the command ran and failed: its exit code
        self.assertIn("setting up uid map", out)

    def test_the_start_mark_needs_the_commands_own_shell(self):
        """A shell that cannot start leaves no mark, so the run is not taken for a failing command."""
        real = xv.shell_argv
        self.addCleanup(setattr, xv, "shell_argv", real)
        xv.shell_argv = lambda cmd: [str(self.tmp / "no-such-shell"), "-c", cmd]
        with self.assertRaises(SystemExit):
            xv.run_isolated("exit 1", self.repo, {"timeout_minutes": 1}, 60)
        xv.shell_argv = real
        code, out = xv.run_isolated('echo "mark=[${AGENT_KIT_STARTED}]"; exit 3', self.repo, {"timeout_minutes": 1}, 60)
        self.assertEqual(code, 3, out)                                    # started, then failed on its own
        self.assertIn("mark=[]", out)                                     # and the command never sees the mark's path

    def test_the_socket_search_enters_git_folders_and_skips_only_the_documented_ones(self):
        import socket
        tree = self.tmp / "s"                                             # a short path: socket paths have a length limit
        made = {}
        for where in (".git", "src/app", "node_modules/pkg", "venv/site-packages", "a/b/c/d/e/f/g"):
            (tree / where).mkdir(parents=True)
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(str(tree / where / "x.sock"))
            self.addCleanup(srv.close)
            made[where] = str(tree / where / "x.sock")
        found = xv.reachable_sockets([(str(tree), xv.MOUNTED_SCAN)])
        self.assertIn(made[".git"], found)                                # git keeps fsmonitor--daemon.ipc there
        self.assertIn(made["src/app"], found)
        self.assertNotIn(made["node_modules/pkg"], found)                 # documented: these trees are not entered
        self.assertNotIn(made["venv/site-packages"], found)
        self.assertNotIn(made["a/b/c/d/e/f/g"], found)                    # documented: deeper than the search goes
        self.assertEqual(xv.SCAN_SKIP, {"node_modules", "site-packages", "__pycache__"})      # the README lists these

    def test_the_shared_temp_folder_can_never_be_made_writable(self):
        for bad in (SHARED_TMP, "/", SHARED_TMP + "/"):
            self.assertIn("shared temp folder", xv.shared_temp_problem(bad), bad)
            with self.assertRaises(SystemExit):
                xv.run_isolated("true", self.repo, {"timeout_minutes": 1, "sandbox_write_paths": [bad]}, 60)
        self.assertEqual(xv.shared_temp_problem(SHARED_TMP + "/my-tool-cache"), "")     # a folder inside it is fine
        self.assertEqual(xv.shared_temp_problem("~/.npm"), "")
        self.assertTrue(any("shared temp folder" in x for x in xv.profile_problems(
            {"base_branch": "main", "sandbox_write_paths": f"~/.npm, {SHARED_TMP}"})))

    def test_commands_cannot_signal_the_hosts_processes(self):
        """Linux also hides them (own process namespace). macOS has no namespaces: the list stays visible."""
        sentinel = subprocess.Popen(["sleep", "300"])
        self.addCleanup(lambda: (sentinel.kill(), sentinel.wait()))
        probe = (f"kill -TERM {sentinel.pid} 2>/dev/null; "
                 "sleep 30 & kill -TERM $! && wait $!; echo own-child-exit=$?; "      # its own processes still obey it
                 f"if [ -e /proc/{sentinel.pid}/cmdline ]; then echo CAN-SEE; fi; "
                 "if [ -d /proc/1 ]; then echo processes=$(ls /proc | grep -c '^[0-9]'); fi")
        code, out = xv.run_isolated(probe, self.repo, {"timeout_minutes": 1}, 60)
        self.assertEqual(code, 0, out)
        time.sleep(0.3)
        self.assertIsNone(sentinel.poll(), "a command inside the sandbox stopped a process outside it")
        self.assertIn("own-child-exit=143", out)                          # 128 + SIGTERM: the signal reached its child
        if sys.platform == "linux":
            self.assertNotIn("CAN-SEE", out)
            self.assertLess(int(out.split("processes=")[1].split()[0]), 10, out)     # only the command's own

    def test_commands_cannot_reach_the_hosts_unix_sockets(self):
        import socket
        home_dir = Path.home() / f".akt-{os.getpid()}"                    # short: socket paths have a length limit
        home_dir.mkdir()
        self.addCleanup(shutil.rmtree, home_dir, ignore_errors=True)
        cache = home_dir / "cache"                                       # listed in sandbox_write_paths below
        deep = self.repo / "tmp" / "sockets"                              # inside the user's checkout
        for d in (cache / "a" / "b", deep):
            d.mkdir(parents=True)
        places = {"home": home_dir / "svc.sock", "shared-tmp": Path(SHARED_TMP) / f"akt-{os.getpid()}.sock",
                  "writable-cache": cache / "a" / "b" / "daemon.sock", "checkout": deep / "app.sock",
                  "git-dir": self.repo / ".git" / "fsmonitor--daemon.ipc"}
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        if runtime.is_dir() and os.access(runtime, os.W_OK):
            places["session"] = runtime / f"akt-{os.getpid()}.sock"
        servers = []
        for where, path in places.items():
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(str(path))
            srv.listen(1)
            servers.append(srv)
            self.addCleanup(path.unlink, missing_ok=True)
        targets = {k: str(v) for k, v in places.items()}
        if sys.platform == "linux":                                       # abstract sockets exist only on Linux
            abstract = socket.socket(socket.AF_UNIX)
            abstract.bind("\0akt-%d" % os.getpid())
            abstract.listen(1)
            servers.append(abstract)
            targets["abstract"] = "\\0akt-%d" % os.getpid()
        for srv in servers:
            self.addCleanup(srv.close)
        probe = ("import socket\n"
                 f"for where, path in {targets!r}.items():\n"
                 "    s = socket.socket(socket.AF_UNIX)\n"
                 "    try:\n"
                 "        s.connect(path.replace('\\\\0', '\\0'))\n"
                 "        print('REACHED', where)\n"
                 "    except OSError as e:\n"
                 "        print('blocked', where, type(e).__name__)\n"
                 "mine = socket.socket(socket.AF_UNIX)\n"                # a socket the command makes in its own copy
                 "mine.bind('mine.sock')\n"
                 "mine.listen(1)\n"
                 "socket.socket(socket.AF_UNIX).connect('mine.sock')\n"
                 "print('own socket ok')\n"
                 "print('localhost', socket.gethostbyname('localhost'))\n")
        copy = self.tmp / "copy"
        copy.mkdir()
        (copy / "probe.py").write_text(probe)
        meta = {"timeout_minutes": 1, "sandbox_write_paths": [str(cache)]}
        # the checkout and the cache are mounted again after the whole file system: their sockets must stay covered
        code, out = xv.run_isolated(f"python3 probe.py && echo x > '{cache}/written'", copy, meta, 60,
                                    protect=[self.repo])
        self.assertEqual(code, 0, out)
        self.assertNotIn("REACHED", out)
        self.assertEqual(out.count("blocked"), len(targets), out)
        self.assertIn("own socket ok", out)                               # its own sockets keep working
        self.assertIn("localhost 127.0.0.1", out)                         # smoke check only: localhost is in the hosts file
        self.assertTrue((cache / "written").exists())                     # the cache folder itself stays writable
        for where in ("SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "DOCKER_HOST"):
            env = {**os.environ, where: "/run/user/0/x"}
            code, out = xv.run_isolated(f'echo "[${{{where}}}]"', self.repo, {"timeout_minutes": 1}, 60, env=env)
            self.assertIn("[]", out, where)                               # the pointer to the session is gone

    @unittest.skipUnless(sys.platform == "darwin", "the allowed-socket list is part of the macOS profile")
    def test_on_macos_a_socket_outside_the_copy_is_reachable_only_when_its_path_is_listed(self):
        import socket
        folder = Path.home() / f".akt-{os.getpid()}-x"                    # short, outside the copy
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        path = (folder / "svc.sock").resolve()
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(path))
        srv.listen(2)
        self.addCleanup(srv.close)
        probe = ("python3 -c \"import socket; s = socket.socket(socket.AF_UNIX); "
                 f"s.connect('{path}'); print('REACHED')\"")
        code, out = xv.run_isolated(probe, self.repo, {"timeout_minutes": 1}, 60)
        self.assertNotEqual(code, 0, out)                                 # not listed: the connect is refused
        self.assertIn("PermissionError", out)
        listed = xv.MAC_SYSTEM_SOCKETS
        self.addCleanup(setattr, xv, "MAC_SYSTEM_SOCKETS", listed)
        xv.MAC_SYSTEM_SOCKETS = (*listed, str(path))
        code, out = xv.run_isolated(probe, self.repo, {"timeout_minutes": 1}, 60)
        self.assertEqual(code, 0, out)                                    # listed: the same connect goes through
        self.assertIn("REACHED", out)
        self.assertEqual(listed, ("/private/var/run/mDNSResponder",))     # the README names exactly this one

    def test_a_protected_checkout_stays_read_only_even_inside_a_writable_folder(self):
        target = self.repo / "escaped.txt"
        meta = {"timeout_minutes": 1, "sandbox_write_paths": [str(self.tmp)]}     # contains the checkout
        copy = self.tmp / "copy"
        copy.mkdir()
        code, _ = xv.run_isolated(f"echo x > '{target}'", copy, meta, 60, protect=[self.repo])
        self.assertNotEqual(code, 0)
        self.assertFalse(target.exists())
        code, out = xv.run_isolated("echo x > made.txt", copy, meta, 60, protect=[self.repo])
        self.assertEqual(code, 0, out)                                    # its own copy stays writable

    def test_isolation_can_be_turned_off_by_the_profile(self):
        target = self.repo / "escaped.txt"
        prof = PROFILE.replace("language: en", f"language: en\nisolate_commands: false\nsetup_command: echo x > '{target}'")
        self.replace_base_profile(prof)
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.assertEqual(self.pr("verify").returncode, 0)
        self.assertTrue(target.exists())


class Timeout(RepoCase):
    @unittest.skipUnless(shutil.which("pytest"), "needs the pytest CLI")
    def test_uncaptured_pytest_can_reach_atexit_with_an_inherited_pipe(self):
        self.write("test_worker.py", """import atexit, subprocess, sys
from pathlib import Path

def test_worker():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])
    def cleanup():
        child.terminate()
        child.wait(timeout=2)
        Path('cleaned').touch()
    atexit.register(cleanup)
    assert child.poll() is None
    Path('passed').touch()
""")
        rc, out = xv.run_shell("pytest -qs test_worker.py", self.repo, 3, env=self.env)
        self.assertTrue((self.repo / "passed").exists(), out)
        self.assertEqual((rc, (self.repo / "cleaned").exists()), (0, True), out)
        self.assertIn("1 passed", out)

    def test_background_test_completes_even_after_its_shell_exits(self):
        self.write("test_slow.py", "import time, unittest\nfrom pathlib import Path\n"
                   "class Slow(unittest.TestCase):\n"
                   "    def test_slow(self):\n"
                   "        time.sleep(0.45)\n        Path('finished').touch()\n        self.fail('late')\n")
        self.write("test_fast.py", "import unittest\nclass Fast(unittest.TestCase):\n    def test_fast(self): pass\n")
        cmd = "python3 -m unittest test_slow & python3 -m unittest test_fast"
        code, out = xv.run_shell(cmd, self.repo, 30, env=self.env)
        self.assertEqual(code, 0, out)
        self.assertTrue((self.repo / "finished").exists(), out)
        with self.assertRaises(testrun.Refused) as e:                     # as a test command it is refused
            testrun.convert_command(cmd)
        self.assertEqual(e.exception.code, "shell-operator")

    def test_background_timeout_after_shell_exit_stops_the_worker(self):
        code, out = xv.run_shell("(touch started; sleep 0.65; touch late) &", self.repo, 0.2, env=self.env)
        time.sleep(0.85)
        self.assertTrue((self.repo / "started").exists())
        self.assertEqual((xv.timed_out(code), (self.repo / "late").exists()), (True, False), out)

    def test_a_timeout_stops_the_processes_the_command_started(self):
        # the shell used to be killed alone: a worker it had started went on running and writing after "timed out"
        marker = self.tmp / "late.txt"
        t0 = time.time()
        code, out = xv.run_shell(f"(sleep 1.2; echo late > '{marker}') & wait", self.repo, 0.3)
        self.assertEqual(code, 124, out)
        self.assertIn("timed out", out)
        self.assertLess(time.time() - t0, 1.1)
        time.sleep(1.4)
        self.assertFalse(marker.exists(), "a child of the timed-out command kept running")

    def test_a_worker_that_ignores_the_first_signal_is_killed(self):
        real = xv.KILL_GRACE
        self.addCleanup(setattr, xv, "KILL_GRACE", real)
        xv.KILL_GRACE = 0.3
        marker = self.tmp / "late.txt"
        started = self.tmp / "started"
        script = f"trap '' TERM; touch '{started}'; sleep 1.2; echo late > '{marker}'"
        code, out = xv.run_shell(f"bash -c \"{script}\" & wait", self.repo, 0.4)
        self.assertEqual(code, 124, out)
        self.assertTrue(started.exists(), "the worker never started, so the test proves nothing")
        time.sleep(1.4)
        self.assertFalse(marker.exists(), "a worker that ignores SIGTERM outlived the timeout")

    def test_a_command_inside_the_time_limit_is_unchanged(self):
        code, out = xv.run_shell("echo one; echo two >&2; exit 3", self.repo, 30)
        self.assertEqual((code, sorted(out.splitlines())), (3, ["one", "two"]))


class IsolationInSharedTemp(Isolation):
    """The same checks with the user's checkout under the shared temp folder, which every process can write to."""
    base_dir = f"{SHARED_TMP}/agent-kit-tests"


class Runs(RepoCase):
    """`pr_review.py runs`: what the run folders cost, and an opt-in cleanup of the finished ones."""

    STATE = {"pr-review": {"host": "claude", "verifier": "codex", "branch": "feature/x", "base": "main",
                           "snapshots": ["a1"], "round": 1},
             "bugfix": {"host": "claude", "verifier": "codex", "test_cmd": "true", "head": "a1", "s_red": "b2",
                        "snapshots": [], "round": 1}}
    FACTS = {"repo": "repo", "title": "t", "label": "l", "kind": "branch", "base": "main", "head": "a1",
             "generated": "2026-01-01 00:00 +0000", "commits": [], "files": [], "deps": {"nodes": [], "edges": []},
             "tests": []}

    def make(self, name, state=None, days=0, extra=None):
        """A run folder as the kit writes it: the state of its kind, the private repository, the explorer's facts."""
        d = self.repo / ".agent-kit" / "runs" / name
        (d / "shadow.git").mkdir(parents=True)
        (d / "shadow.git" / "pack").write_bytes(b"x" * 4096)
        if state:
            kind = "bugfix" if name.startswith("bugfix-") else "pr-review"
            (d / "state.json").write_text(json.dumps({**self.STATE[kind], "status": state}))
        for rel in extra or ():
            (d / rel).write_text(json.dumps(self.FACTS) if rel == "facts.json" else "x")
        old = time.time() - days * 86400
        for f in [*d.rglob("*"), d]:
            os.utime(f, (old, old))
        return d

    def setUp(self):
        super().setUp()
        self.done_old = self.make("pr-review-20260101-000000", "agreed", 90)
        self.fixed_old = self.make("bugfix-x-20260101-000000", "accepted", 45)
        self.done_new = self.make("pr-review-20261201-000000", "agreed", 3)
        self.open_old = self.make("pr-review-20260201-000000", "work", 90)
        self.red_old = self.make("bugfix-y-20260201-000000", "red", 90)
        self.gate_old = self.make("pr-review-20260301-000000", "human_gate", 90, ["HUMAN-GATE.md"])
        self.unknown_old = self.make("local-review-20260101", None, 90)
        self.report_old = self.make("explorer-x-20260101-000000", None, 90, ["facts.json", "report.html"])
        self.analysis_old = self.make("explorer-y-20260101-000000", None, 90, ["facts.json"])   # render not run yet
        self.archive = self.repo / ".agent-kit" / "memory" / "archive" / "2026-W01.md"
        self.archive.parent.mkdir(parents=True)
        self.archive.write_text("old lessons\n")
        self.all = [self.done_old, self.fixed_old, self.done_new, self.open_old, self.red_old, self.gate_old,
                    self.unknown_old, self.report_old, self.analysis_old]

    def test_the_report_deletes_nothing(self):
        for args in ((), ("--older-than", "0"), ("--reports",)):
            r = self.pr("runs", *args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(all(d.exists() for d in self.all), f"`runs {' '.join(args)}` deleted a folder")
        r = self.pr("runs")
        for d in self.all:
            self.assertIn(d.name, r.stdout)
        self.assertIn("2 finished run(s)", r.stdout)
        self.assertRegex(r.stdout, rf"{self.analysis_old.name}\s+open")
        self.assertRegex(r.stdout, rf"{self.report_old.name}\s+report")
        self.assertIn("nothing was deleted", r.stdout)

    def test_delete_removes_only_finished_runs_past_the_age(self):
        r = self.pr("runs", "--delete")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([d.exists() for d in self.all], [False, False, True, True, True, True, True, True, True],
                         r.stdout)
        self.assertTrue(self.archive.exists())
        self.assertIn("removed 2 run(s)", r.stdout)

    def test_age_and_reports_are_choices(self):
        self.pr("runs", "--delete", "--older-than", "60")
        self.assertEqual([self.done_old.exists(), self.fixed_old.exists()], [False, True])
        self.pr("runs", "--delete", "--older-than", "0", "--reports")
        # a Change Explorer run is a report only once report.html exists: facts.json is its first step, not its end
        self.assertEqual([d.exists() for d in self.all], [False, False, False, True, True, True, True, False, True])

    def test_a_link_in_the_runs_folder_is_never_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "state.json").write_text(json.dumps({"status": "agreed"}))
        (outside / "keep.txt").write_text("x")
        old = time.time() - 90 * 86400
        os.utime(outside / "state.json", (old, old))
        link = self.repo / ".agent-kit" / "runs" / "pr-review-20260101-linked"
        link.symlink_to(outside, target_is_directory=True)
        self.pr("runs", "--delete", "--older-than", "0")
        self.assertTrue((outside / "keep.txt").exists() and link.is_symlink())

    def test_a_runs_folder_that_is_a_link_is_another_checkouts_and_is_never_cleaned(self):
        other = self.tmp / "other-repo" / ".agent-kit"
        other.mkdir(parents=True)
        shutil.move(str(self.repo / ".agent-kit" / "runs"), str(other / "runs"))        # the runs are the other repo's
        theirs = other / "runs" / self.done_old.name
        for link_kit_dir in (False, True):
            with self.subTest(link_kit_dir=link_kit_dir):
                mine = self.repo / ".agent-kit"
                if link_kit_dir:
                    (mine / "runs").unlink()
                    shutil.move(str(mine), str(self.tmp / "kit-dir-aside"))
                    mine.symlink_to(other, target_is_directory=True)
                else:
                    (mine / "runs").symlink_to(other / "runs", target_is_directory=True)
                r = self.pr("runs", "--delete", "--older-than", "0", "--reports")
                self.assertTrue(theirs.exists(), f"a run of another repository was deleted: {r.stdout}{r.stderr}")
                self.assertEqual(len(list((other / "runs").iterdir())), len(self.all), r.stdout)     # every run
                self.assertIn("link", r.stdout + r.stderr)

    def test_a_run_that_changed_after_the_listing_is_kept(self):
        rows = xv.runs_overview(self.repo)
        chosen = xv.runs_to_remove(rows, 30)
        self.assertEqual(sorted(r["name"] for r in chosen), sorted([self.done_old.name, self.fixed_old.name]))
        state = self.done_old / "state.json"                       # a verify round ends at the human gate meanwhile
        stamp = state.stat().st_mtime
        state.write_text(json.dumps({**self.STATE["pr-review"], "status": "human_gate"}))
        os.utime(state, (stamp, stamp))
        os.utime(self.done_old, (stamp, stamp))
        removed, kept, _ = xv.runs_delete(self.repo, chosen, 30)
        self.assertTrue(self.done_old.exists(), "a run that reached the human gate during the cleanup was deleted")
        self.assertEqual(([r["name"] for r in removed], [r["name"] for r in kept]),
                         ([self.fixed_old.name], [self.done_old.name]))

    def test_a_recent_change_inside_a_subfolder_counts_for_the_age(self):
        (self.done_old / "shadow.git" / "pack").unlink()         # only the folder's own time says something happened
        r = self.pr("runs", "--delete")
        self.assertTrue(self.done_old.exists(), r.stdout)
        self.assertFalse(self.fixed_old.exists())

    def test_a_state_file_that_is_a_link_says_nothing_about_the_run(self):
        # an open local run whose state.json points at a finished run's file is not finished
        (self.open_old / "state.json").unlink()
        (self.open_old / "state.json").symlink_to(self.done_new / "state.json")
        old = time.time() - 90 * 86400
        os.utime(self.open_old / "state.json", (old, old), follow_symlinks=False)
        os.utime(self.open_old, (old, old))
        r = self.pr("runs", "--delete")
        self.assertTrue(self.open_old.exists(), f"a run was deleted on the word of a linked state.json: {r.stdout}")
        self.assertRegex(r.stdout, rf"{self.open_old.name}\s+unknown")
        for marker in ("facts.json", "report.html"):
            (self.report_old / marker).unlink()
            (self.report_old / marker).symlink_to(self.done_new / "state.json")
        self.pr("runs", "--delete", "--older-than", "0", "--reports")
        self.assertTrue(self.report_old.exists())

    def test_an_analysis_changed_after_its_report_is_not_a_finished_report(self):
        old = time.time() - 90 * 86400
        (self.report_old / "analysis.json").write_text("{}")
        for name, t in (("analysis.json", old + 60), ("report.html", old), ("facts.json", old - 60)):
            os.utime(self.report_old / name, (t, t))
        os.utime(self.report_old, (old + 60, old + 60))
        r = self.pr("runs", "--delete", "--reports")
        self.assertTrue(self.report_old.exists(), f"an analysis newer than its report was deleted: {r.stdout}")
        self.assertRegex(r.stdout, rf"{self.report_old.name}\s+open")
        os.utime(self.report_old / "report.html", (old + 120, old + 120))           # rendered again: finished
        self.pr("runs", "--delete", "--reports")
        self.assertFalse(self.report_old.exists())

    def test_the_runs_folder_swapped_for_a_link_during_the_cleanup_harms_nobody(self):
        other = self.tmp / "other-repo" / ".agent-kit" / "runs"
        theirs = other / self.fixed_old.name                    # same name as a run this cleanup is about to delete
        shutil.copytree(self.fixed_old, theirs)
        chosen = sorted(xv.runs_to_remove(xv.runs_overview(self.repo), 30), key=lambda r: r["name"], reverse=True)
        self.assertEqual([r["name"] for r in chosen], [self.done_old.name, self.fixed_old.name])
        real, mine = xv.remove_tree_at, self.repo / ".agent-kit" / "runs"

        def swap_after_the_first(*a, **k):
            real(*a, **k)
            if not mine.is_symlink():
                mine.rename(mine.with_name("runs-aside"))
                mine.symlink_to(other, target_is_directory=True)
        self.addCleanup(setattr, xv, "remove_tree_at", real)
        xv.remove_tree_at = swap_after_the_first
        removed, kept, _ = xv.runs_delete(self.repo, chosen, 30)
        xv.remove_tree_at = real
        self.assertEqual(len(removed), 2)                       # both were this checkout's: the held folder, not the path
        aside = mine.with_name("runs-aside")
        self.assertFalse((aside / self.done_old.name).exists() or (aside / self.fixed_old.name).exists())
        self.assertTrue((aside / self.open_old.name).exists())
        self.assertTrue(theirs.exists() and (theirs / "state.json").exists(),
                        "a run of another directory was deleted after the runs folder was swapped for a link")

    def test_a_run_folder_replaced_by_a_link_is_not_followed_by_the_delete(self):
        outside = self.tmp / "outside-run"
        shutil.copytree(self.done_old, outside)
        chosen = xv.runs_to_remove(xv.runs_overview(self.repo), 30)
        shutil.rmtree(self.done_old)
        self.done_old.symlink_to(outside, target_is_directory=True)
        removed, kept, _ = xv.runs_delete(self.repo, chosen, 30)
        self.assertTrue((outside / "state.json").exists())
        self.assertIn(self.done_old.name, [r["name"] for r in kept])

    def test_a_folder_that_is_not_a_run_of_the_kit_is_never_deleted(self):
        # a status word, or the explorer's file names, do not make a folder a run: the kit's own structure does
        runs = self.repo / ".agent-kit" / "runs"
        old = time.time() - 90 * 86400
        cases = {"notes": {"state.json": json.dumps({"status": "accepted"})},
                 "pr-review-notes": {"state.json": json.dumps({"status": "agreed"})},
                 "pr-review-no-repository": {"state.json": json.dumps({**self.STATE["pr-review"], "status": "agreed"})},
                 "bugfix-wrong-kind": {"state.json": json.dumps({**self.STATE["pr-review"], "status": "accepted"}),
                                       "shadow.git/x": "x"},
                 "my-report": {"facts.json": json.dumps(self.FACTS), "report.html": "<html>"},
                 "explorer-notes": {"facts.json": "{}", "report.html": "<html>"},
                 "explorer-broken": {"facts.json": "not json", "report.html": "<html>"}}
        for name, files in cases.items():
            for rel, text in files.items():
                (runs / name / rel).parent.mkdir(parents=True, exist_ok=True)
                (runs / name / rel).write_text(text)
            for f in [*(runs / name).rglob("*"), runs / name]:
                os.utime(f, (old, old))
        r = self.pr("runs", "--delete", "--older-than", "0", "--reports")
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in cases:
            self.assertTrue((runs / name).exists(), f"{name} is not a run of the kit and was deleted")
            self.assertRegex(r.stdout, rf"(?m)^{name}\s+unknown")

    def test_a_folder_put_in_the_place_of_a_listed_run_is_not_deleted_for_it(self):
        chosen = xv.runs_to_remove(xv.runs_overview(self.repo), 30)
        aside = self.tmp / "the-listed-run"
        shutil.move(str(self.done_old), str(aside))
        other = self.make(self.done_old.name, "agreed", 90)            # same name, another folder, never listed
        removed, kept, failed = xv.runs_delete(self.repo, chosen, 30)
        self.assertTrue((other / "state.json").exists(), "a folder nobody selected was deleted under a listed name")
        self.assertEqual(([r["name"] for r in removed], [r["name"] for r in kept], failed),
                         ([self.fixed_old.name], [self.done_old.name], []))
        self.assertIn("not the folder that was listed", kept[0]["why"])

    def test_a_run_that_cannot_be_removed_whole_is_left_whole_and_reported(self):
        locked = self.done_old / "shadow.git"
        before = sorted(p.name for p in self.done_old.rglob("*"))
        os.chmod(locked, 0o555)
        self.addCleanup(lambda: locked.exists() and os.chmod(locked, 0o755))
        r = self.pr("runs", "--delete")
        os.chmod(locked, 0o755)
        self.assertEqual(sorted(p.name for p in self.done_old.rglob("*")), before, "a run was deleted in part")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"not removed {self.done_old.name}", r.stdout)
        self.assertNotIn(f"kept {self.done_old.name}", r.stdout)
        self.assertFalse(self.fixed_old.exists())                      # the others still go
        self.assertIn("removed 1 run(s)", r.stdout)

    def test_a_removal_that_stops_halfway_is_a_failure_not_a_kept_run(self):
        chosen = xv.runs_to_remove(xv.runs_overview(self.repo), 30)
        real = xv.os.unlink
        seen = []

        def unlink_once(name, **k):                    # the first file goes, then the disk says no
            if seen:
                raise PermissionError(1, "Operation not permitted", name)
            seen.append(name)
            return real(name, **k)
        self.addCleanup(setattr, xv.os, "unlink", real)
        xv.os.unlink = unlink_once
        removed, kept, failed = xv.runs_delete(self.repo, chosen, 30)
        xv.os.unlink = real
        self.assertEqual((removed, kept), ([], []))
        self.assertEqual(len(failed), 2)
        self.assertIn("removed in part", failed[0]["why"])
        self.assertTrue(all((self.repo / ".agent-kit" / "runs" / f["name"]).is_dir() for f in failed))

    def test_a_run_with_a_part_that_cannot_be_read_is_never_judged_or_deleted(self):
        # an unreadable subfolder used to be skipped in silence: the age came from what was left, and the removal
        # check passed, so the run was deleted around the folder it could not enter
        (self.done_old / "shadow.git" / "objects").mkdir()
        (self.done_old / "shadow.git" / "objects" / "recent").write_text("edited just now")
        hidden = self.done_old / "shadow.git" / "objects"
        before = sorted(str(p.relative_to(self.done_old)) for p in self.done_old.rglob("*"))
        os.chmod(hidden, 0o000)
        self.addCleanup(lambda: hidden.exists() and os.chmod(hidden, 0o755))
        row = next(r for r in xv.runs_overview(self.repo) if r["name"] == self.done_old.name)
        self.assertEqual((row["kind"], row["unreadable"]), ("unknown", True))
        self.assertIn("a part of it cannot be read", row["state"])
        fd = xv.open_runs(self.repo)
        self.addCleanup(os.close, fd)
        self.assertFalse(xv.removable_at(fd, self.done_old.name))
        r = self.pr("runs", "--delete", "--older-than", "0")
        os.chmod(hidden, 0o755)
        self.assertEqual(sorted(str(p.relative_to(self.done_old)) for p in self.done_old.rglob("*")), before,
                         f"a run with an unreadable folder was deleted in part: {r.stdout}")
        self.assertRegex(r.stdout, rf"(?m)^{self.done_old.name}\s+unknown")

    def test_a_runs_folder_that_cannot_be_written_is_an_error_not_a_quiet_nothing(self):
        runs = self.repo / ".agent-kit" / "runs"
        os.chmod(runs, 0o555)
        self.addCleanup(os.chmod, runs, 0o755)
        r = self.pr("runs", "--delete")
        os.chmod(runs, 0o755)
        self.assertTrue(self.done_old.exists() and self.fixed_old.exists())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("removed 0 run(s)", r.stdout)
        self.assertIn(f"not removed {self.done_old.name}", r.stdout)
        gone = xv.runs_to_remove(xv.runs_overview(self.repo), 30)          # a run that is simply gone is no error
        shutil.rmtree(self.done_old)
        removed, kept, failed = xv.runs_delete(self.repo, gone, 30)
        self.assertEqual(([k["name"] for k in kept], [k.get("error", False) for k in kept], failed),
                         ([self.done_old.name], [False], []))

    @unittest.skipUnless(hasattr(os, "chflags"), "file flags are a macOS/BSD thing")
    def test_a_run_with_an_immutable_file_is_left_whole(self):
        # the permission bits say yes and the unlink says no: 52 of 54 items used to be gone before the error
        (self.done_old / "PR-REVIEW.md").write_text("the review")
        old = time.time() - 90 * 86400
        for f in (self.done_old / "PR-REVIEW.md", self.done_old):
            os.utime(f, (old, old))
        before = sorted(str(p.relative_to(self.done_old)) for p in self.done_old.rglob("*"))
        import stat as st
        os.chflags(self.done_old / "PR-REVIEW.md", st.UF_IMMUTABLE)
        self.addCleanup(lambda: (self.done_old / "PR-REVIEW.md").exists()
                        and os.chflags(self.done_old / "PR-REVIEW.md", 0))
        fd = xv.open_runs(self.repo)
        self.addCleanup(os.close, fd)
        self.assertFalse(xv.removable_at(fd, self.done_old.name))
        r = self.pr("runs", "--delete")
        os.chflags(self.done_old / "PR-REVIEW.md", 0)
        self.assertEqual(sorted(str(p.relative_to(self.done_old)) for p in self.done_old.rglob("*")), before,
                         f"a run with an immutable file was deleted in part: {r.stdout}")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"not removed {self.done_old.name}", r.stdout)
        row = next(x for x in xv.runs_overview(self.repo) if x["name"] == self.done_old.name)
        self.assertEqual(row["kind"], "finished")                       # still the run it was, whole

    def test_a_run_that_became_unreadable_after_the_listing_is_an_error(self):
        chosen = xv.runs_to_remove(xv.runs_overview(self.repo), 30)
        hidden = self.done_old / "shadow.git"
        os.chmod(hidden, 0o000)
        self.addCleanup(lambda: hidden.exists() and os.chmod(hidden, 0o755))
        removed, kept, failed = xv.runs_delete(self.repo, chosen, 30)
        os.chmod(hidden, 0o755)
        mine = next(k for k in kept if k["name"] == self.done_old.name)
        self.assertTrue(mine.get("error"), mine)
        self.assertIn("cannot be read", mine["why"])
        self.assertTrue((self.done_old / "state.json").exists())

    def test_a_runs_folder_that_cannot_be_read_is_not_an_empty_one(self):
        runs = self.repo / ".agent-kit" / "runs"
        for mode in (0o444, 0o000):
            with self.subTest(mode=oct(mode)):
                os.chmod(runs, mode)
                self.addCleanup(os.chmod, runs, 0o755)
                r = self.pr("runs")
                d = self.pr("runs", "--delete")
                os.chmod(runs, 0o755)
                for res in (r, d):
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertNotIn("no run folders", res.stdout)
                    self.assertIn("cannot read", res.stderr)
                self.assertTrue(self.done_old.exists())

    def test_anything_that_cannot_be_read_is_an_error_all_the_way_to_the_exit_code(self):
        # the run folder itself, a folder inside it, its state file, the explorer's facts: before the runs are chosen
        # (the listing is incomplete) and after (the cleanup could not judge one it had chosen)
        targets = {"the run folder": lambda: self.done_old, "a folder inside": lambda: self.done_old / "shadow.git",
                   "state.json": lambda: self.done_old / "state.json",
                   "facts.json": lambda: self.report_old / "facts.json"}
        for what, pick in targets.items():
            run = self.report_old if what == "facts.json" else self.done_old
            with self.subTest(what=what, when="before"):
                target = pick()
                mode = target.stat().st_mode & 0o777
                os.chmod(target, 0o000)
                self.addCleanup(lambda t=target, m=mode: t.exists() and os.chmod(t, m))
                listed = self.pr("runs", "--reports")
                cleaned = self.pr("runs", "--delete", "--reports", "--older-than", "9999")    # nothing is old enough
                os.chmod(target, mode)
                for r in (listed, cleaned):
                    self.assertEqual(r.returncode, 1, f"{what}: {r.stdout}{r.stderr}")
                    self.assertIn(f"cannot read {run.name}", r.stdout + r.stderr)
                self.assertTrue(target.exists())
            with self.subTest(what=what, when="after"):
                chosen = [r for r in xv.runs_to_remove(xv.runs_overview(self.repo), 30, reports=True)
                          if r["name"] == run.name]
                self.assertEqual(len(chosen), 1)
                os.chmod(target, 0o000)
                removed, kept, failed = xv.runs_delete(self.repo, chosen, 30, reports=True)
                os.chmod(target, mode)
                self.assertEqual((removed, failed), ([], []))
                self.assertTrue(kept[0].get("error"), f"{what}: {kept[0]['why']}")
                self.assertIn("cannot be read", kept[0]["why"])
                self.assertTrue(target.exists() and run.is_dir())

    def test_no_runs_folder_is_not_created_by_the_report(self):
        shutil.rmtree(self.repo / ".agent-kit" / "runs")
        r = self.pr("runs")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no run folders", r.stdout)
        self.assertFalse((self.repo / ".agent-kit" / "runs").exists())


class Doctor(RepoCase):
    def test_ready(self):
        r = self.pr("doctor", "--host", "claude", "--live", "--run-tests")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("live call to codex: answered", r.stdout)
        self.assertIn("doctor: ready", r.stdout)

    def test_reports_logged_out_verifier_and_missing_profile(self):
        self.env["FAKE_LOGGED_OUT"] = "1"
        (self.repo / ".agent-kit" / "project.md").unlink()
        r = self.pr("doctor", "--host", "codex")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[FAIL] project profile", r.stdout)
        self.assertIn("[FAIL] verifier CLI (claude)", r.stdout)

    def test_a_test_command_that_ran_no_test_is_not_ready(self):
        """Review of 15/12, P1: a suite that runs zero tests passed the doctor. pytest says it selected none."""
        self.replace_base_profile(PROFILE.replace("python3 -c 'print(42)'", "pytest -q test_none.py -k nothing_matches"))
        self.write("test_none.py", "def test_a(): pass\n")
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("selected no test", r.stdout)
        self.assertNotIn("doctor: ready", r.stdout)

    def test_run_tests_uses_the_trusted_profile(self):
        marker = self.repo / "branch-command-ran"
        self.write(".agent-kit/project.md", PROFILE.replace("print(42)", f"open('{marker}', 'w')"))
        self.git("commit", "-q", "-am", "the branch changes the test command")
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertIn("(trusted profile)", r.stdout)
        self.assertIn("print(42)", r.stdout)
        self.assertFalse(marker.exists(), "doctor ran the command the branch chose")

    def test_an_empty_trusted_test_command_is_not_reported_as_passing(self):
        self.replace_base_profile(PROFILE.replace("test_command: \"python3 -c 'print(42)'\"\n", ""))
        self.write(".agent-kit/project.md", PROFILE)                   # the branch commits a command
        self.git("commit", "-q", "-am", "branch adds a test command")
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertIn("the trusted profile has none, so nothing ran", r.stdout)
        self.assertNotIn("(trusted profile): exit 0", r.stdout)

    def test_run_tests_runs_the_base_command_when_the_local_profile_has_none(self):
        self.replace_base_profile(PROFILE.replace("print(42)", "raise SystemExit(3)"))   # the base's tests fail
        self.write(".agent-kit/project.md", PROFILE.replace("test_command: \"python3 -c 'print(42)'\"\n", ""))
        self.git("commit", "-q", "-am", "the branch removes the test command")
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertIn("(trusted profile): fails at step 1", r.stdout, r.stdout + r.stderr)
        self.assertIn("exit 3", r.stdout)
        self.assertEqual(r.returncode, 1)                                 # not "ready"
        self.assertNotIn("doctor: ready", r.stdout)

    def test_doctor_runs_no_tests_without_a_trusted_base(self):
        self.git("branch", "-m", "main", "trunk")
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertIn("not run: no trusted base", r.stdout)
        self.assertNotIn("(trusted profile): passes", r.stdout)
        r = self.pr("doctor", "--host", "claude", "--run-tests", "--base", "trunk")
        self.assertIn("(trusted profile): passes", r.stdout)

    def test_failing_test_command(self):
        self.write(".agent-kit/project.md", (self.repo / ".agent-kit/project.md").read_text()
                   .replace("print(42)", "raise SystemExit(3)"))
        r = self.pr("doctor", "--host", "claude", "--run-tests")
        self.assertEqual(r.returncode, 1)
        self.assertIn("exit 3", r.stdout)



class FailureCatalogue(RepoCase):
    """Spec 2026-12-15-failure-catalogue-gaps: AC-4 and AC-6 to AC-9."""

    def test_a_verifier_failure_is_classified_uses_no_round_and_a_retry_completes(self):
        """AC-4 (cases 06 and 07)."""
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.env["FAKE_FAIL"] = "1"
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual((self.state()["round"], self.state()["status"]), (0, "reviewing"))
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import ledger
        rows = ledger.read_lines(self.repo, "runs.jsonl")
        self.assertEqual((rows[-1]["failure"], rows[-1]["round"]), ("cli-exit", 0))
        self.env.pop("FAKE_FAIL")
        r = self.pr("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.state()["round"], self.state()["status"]), (1, "agreed"))
        card = json.loads(subprocess.run([sys.executable, str(KIT / "plugins/core/lib/scorecard.py"), "--json"], cwd=self.repo,
                                         capture_output=True, text=True, env=self.env).stdout)
        v = card["versions"][0]
        self.assertEqual((v["verifier_failures"], v["reviews"]["rounds"]), ({"cli-exit": 1}, 1))

    def test_the_doctor_checks_that_docker_builds_leave_the_agent_files_out(self):
        """AC-6 (case 16)."""
        self.write("Dockerfile", "FROM scratch\nCOPY . /app\n")
        self.write(".dockerignore", "*.md\n.git\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "docker")
        r = self.pr("doctor", "--host", "claude")
        self.assertIn("[warn] .dockerignore", r.stdout)
        self.assertIn("**/AGENTS.md", r.stdout)
        self.write(".dockerignore", "**/AGENTS.md\n**/CLAUDE.md\n**/.claude\n**/.codex\n**/.agent-kit\n")
        r = self.pr("doctor", "--host", "claude")
        self.assertIn("[ok  ] .dockerignore", r.stdout)

    def test_aliased_mounts_are_found_in_linux_and_macos_mount_tables(self):
        """AC-7 (case 20)."""
        repo = "/home/u/app"
        info = ("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
                "40 22 8:1 /home/u/app /mnt/copy rw - ext4 /dev/sda1 rw\n"
                "41 22 8:1 /home/u/other /mnt/other rw - ext4 /dev/sda1 rw\n"
                "42 22 8:1 /home /srv/homes rw - ext4 /dev/sda1 rw\n"
                "43 22 0:5 / /proc rw - proc proc rw\n")
        found = xv.aliased_mounts(repo, mountinfo=info)
        self.assertEqual(sorted(found), ["/mnt/copy", "/srv/homes"])
        mac = ("/dev/disk3s1 on / (apfs, local, journaled)\n"
               "/Users/u/app on /Volumes/alias (nullfs, local)\n"
               "/Users/u/other on /Volumes/other (nullfs, local)\n"
               "bindfs on /Volumes/fuse (macfuse, nodev, nosuid)\n")
        found = xv.aliased_mounts("/Users/u/app", mount_output=mac)
        self.assertEqual(sorted(found), ["/Volumes/alias", "/Volumes/fuse"])
        self.assertEqual(xv.aliased_mounts("/Users/u/app", mount_output="/dev/disk3s1 on / (apfs, local)\n"), [])

    def test_the_user_folders_of_the_macos_sandbox_can_be_closed(self):
        """AC-8 (case 22)."""
        from unittest import mock
        with mock.patch.object(xv, "user_dirs", return_value=["/var/folders/x/T", "/var/folders/x/C"]):
            self.assertEqual(xv.sandbox_writable({}, ["/extra"]), ["/var/folders/x/T", "/var/folders/x/C", "/extra"])
            self.assertEqual(xv.sandbox_writable({"sandbox_user_dirs": False}, ["/extra"]), ["/extra"])
        meta, _ = xv.parse_profile_text("---\nsandbox_user_dirs: false\n---\n")
        self.assertEqual(xv.profile_problems(meta), [])
        if sys.platform == "darwin":
            r = self.pr("doctor", "--host", "claude")
            self.assertIn("sandbox: your temp and cache folders stay writable", r.stdout)

    def test_the_review_guidelines_ask_for_the_project_side_checks(self):
        """AC-9 (cases 08, 09, 13)."""
        text = (KIT / "plugins/core/skills/pr-review/guidelines.md").read_text()
        for words in ("unit, currency and period", "answer key", "head"):
            self.assertIn(words, text)



class FourthReview(RepoCase):
    """Regression tests for the fourth review (15/12/2026): zero tests, verifier exits, ledger privacy, reports,
    .dockerignore, the trusted profile's sandbox setting, and an unreadable mount table."""

    def ledger_rows(self):
        sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
        import ledger
        return ledger.read_lines(self.repo, "runs.jsonl")

    def test_p1_a_verifier_that_exits_with_an_error_is_not_trusted_even_with_a_report(self):
        self.assertEqual(self.pr("start", "--host", "codex").returncode, 0)       # the verifier is claude
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.env["FAKE_EXIT_CODE"] = "1"
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual((self.state()["round"], self.state()["status"]), (0, "reviewing"))
        self.assertEqual(self.ledger_rows()[-1]["failure"], "cli-exit")

    def test_p2_a_failure_records_no_text_from_the_verifier(self):
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, report([verdict("F1")]))
        self.env.update(FAKE_FAIL="1", FAKE_STDERR="ran: git push --force origin secret-branch")
        self.assertEqual(self.pr("verify").returncode, 2)
        raw = (self.repo / ".agent-kit" / "ledger" / "runs.jsonl").read_text()
        self.assertNotIn("secret-branch", raw)
        self.assertEqual(self.ledger_rows()[-1]["failure"], "cli-exit")

    def test_p2_a_report_without_its_required_fields_is_a_classified_failure(self):
        self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
        self.write_findings([finding("F1", priority="P3")])
        self.set_report(1, {"summary": "valid JSON, but no findings"})
        r = self.pr("verify")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.ledger_rows()[-1]["failure"], "no-report")
        self.assertEqual(self.state()["round"], 0)

    def test_p2_a_verdict_outside_the_schema_is_no_report(self):
        """External review F6 (15/12/2026): `"confirmed "` took a deferred P1 to the human gate."""
        for word, result in (("confirmed ", (2, 0, "reviewing", "no-report")), ("confirmed", (20, 1, "human_gate", None))):
            with self.subTest(word=word):
                shutil.rmtree(self.repo / ".agent-kit" / "runs", ignore_errors=True)
                shutil.rmtree(self.repo / ".agent-kit" / "ledger", ignore_errors=True)
                shutil.rmtree(self.capture / "round-1", ignore_errors=True)
                self.assertEqual(self.pr("start", "--host", "claude").returncode, 0)
                row = finding("F1", priority="P1", status="deferred")
                row["response"] = "Pending user decision"
                self.write_findings([row])
                self.set_report(1, report([verdict("F1", verdict=word)]))
                r = self.pr("verify")
                st = self.state()
                self.assertEqual((r.returncode, st["round"], st["status"], self.ledger_rows()[-1].get("failure")), result,
                                 r.stdout + r.stderr)

    def test_p2_agent_files_that_git_ignores_still_go_into_the_image(self):
        """Re-review of the S round, S8: the inventory came from git, so a git-ignored guard.json was not checked."""
        self.write("Dockerfile", "FROM scratch\nCOPY . /source\n")
        self.write(".agent-kit/guard.json", '{"rules": []}')
        self.write(".claude/settings.local.json", "{}")
        self.write("node_modules/pkg/AGENTS.md", "x\n")
        self.write(".gitignore", ".agent-kit/guard.json\n.claude/\nnode_modules/\n")
        rules = ["**/AGENTS.md", "**/CLAUDE.md", "**/.codex", "**/.agent-kit/project.md", "node_modules"]
        self.write(".dockerignore", "\n".join(rules) + "\n")
        line, = self.doctor_dockerignore()
        self.assertIn("[warn]", line)
        self.assertIn(".agent-kit/guard.json", line)
        self.assertIn(".claude", line)
        self.assertNotIn("node_modules", line)                  # excluded by .dockerignore: not even walked
        self.write(".dockerignore", "\n".join(rules[:3] + ["**/.agent-kit", "**/.claude", "node_modules"]) + "\n")
        self.assertIn("[ok  ]", self.doctor_dockerignore()[0])

    def test_p2_an_ignore_file_that_misses_a_real_agent_file_is_a_warning(self):
        """External review F8 (15/12/2026): `**/.agent-kit/project.md` passed the probe while guard.json was sent."""
        self.write("Dockerfile", "FROM scratch\nCOPY . /source\n")
        self.write(".agent-kit/guard.json", '{"rules": []}')
        rules = ["**/AGENTS.md", "**/CLAUDE.md", "**/.claude", "**/.codex"]
        for last, level in (("**/.agent-kit/project.md", "[warn]"), ("**/.agent-kit", "[ok  ]")):
            with self.subTest(last=last):
                self.write(".dockerignore", "\n".join(rules + [last]) + "\n")
                lines = self.doctor_dockerignore()
                self.assertTrue(lines and level in lines[0], lines)
                if level == "[warn]":
                    self.assertIn(".agent-kit/guard.json", lines[0])

    def doctor_dockerignore(self):
        return [l for l in self.pr("doctor", "--host", "claude").stdout.splitlines() if ".dockerignore" in l]

    def test_an_allow_list_cannot_bring_agent_files_back_unseen(self):
        """Independent review of 15/12/2026, P2: only the root and app/ were probed, so `*` then `!src` passed."""
        self.write("Dockerfile", "FROM scratch\nCOPY . /\n")
        self.write("src/CLAUDE.md", "x\n")
        self.write("src/deep/AGENTS.md", "x\n")
        self.write("src/a.py", "")
        allow = "*\n!src\n"
        for ignore, open_ in ((allow, True), (allow + "**/CLAUDE.md\n**/AGENTS.md\n**/.claude\n**/.codex\n**/.agent-kit\n", False),
                              ("\n".join(xv.AGENT_PROBES) + "\n", False)):
            with self.subTest(ignore=ignore):
                self.write(".dockerignore", ignore)
                gaps = xv.dockerignore_gaps(self.repo)[1]
                self.assertEqual(bool(gaps), open_, gaps)
                if open_:
                    self.assertIn("**/CLAUDE.md", gaps[0][1])
                    self.assertIn("**/AGENTS.md", gaps[0][1])

    def test_p2_dockerignore_negations_untracked_dockerfiles_and_specific_ignore_files(self):
        full = "**/AGENTS.md\n**/CLAUDE.md\n**/.claude\n**/.codex\n**/.agent-kit\n"
        self.write("Dockerfile", "FROM scratch\n")                 # not committed: it still builds an image
        self.write(".dockerignore", full + "!AGENTS.md\n")
        lines = self.doctor_dockerignore()
        self.assertTrue(any("[warn]" in l and "AGENTS.md" in l for l in lines), lines)
        self.write(".dockerignore", full)
        self.assertTrue(any("[ok  ]" in l for l in self.doctor_dockerignore()))
        self.write("Dockerfile.dockerignore", "node_modules\n")       # Docker prefers this one for ./Dockerfile
        self.assertTrue(any("[warn]" in l and "Dockerfile.dockerignore" in l for l in self.doctor_dockerignore()))

    def test_p2_the_sandbox_line_follows_the_trusted_profile(self):
        if sys.platform != "darwin":
            self.skipTest("macOS sandbox setting")
        self.write(".agent-kit/project.md", PROFILE.replace("language: en\n", "language: en\nsandbox_user_dirs: false\n"))
        self.git("commit", "-q", "-am", "the branch closes the user folders")
        out = self.pr("doctor", "--host", "claude").stdout
        self.assertIn("stay writable", out)
        self.assertNotIn("are closed", out)

    def test_p2_an_unreadable_mount_table_is_not_a_clean_one(self):
        from unittest import mock
        failed = subprocess.CompletedProcess(["mount"], 1, "", "mount: permission denied")
        with mock.patch.object(xv.subprocess, "run", return_value=failed), mock.patch.object(xv.sys, "platform", "darwin"):
            self.assertIsNone(xv.aliased_mounts(str(self.repo)))


if __name__ == "__main__":
    unittest.main()
