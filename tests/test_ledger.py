"""ledger.py: the kit version, the run ledger and the line prints."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import KIT

sys.path.insert(0, str(KIT / "plugins" / "core" / "lib"))
import ledger  # noqa: E402


class KitVersion(unittest.TestCase):
    def copy(self, base, name):
        dst = base / name
        for rel in ("lib", "hooks", ".claude-plugin"):
            shutil.copytree(KIT / "plugins" / "core" / rel, dst / rel, ignore=shutil.ignore_patterns("__pycache__"))
        for s in (KIT / "plugins" / "core" / "skills").glob("*/scripts"):
            shutil.copytree(s, dst / "skills" / s.parent.name / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        return dst

    def test_the_content_is_equal_for_identical_copies_and_changes_with_a_script(self):
        """AC-2 (the version itself)."""
        base = Path(tempfile.mkdtemp(prefix="kit-test-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        a, b = self.copy(base, "a"), self.copy(base, "b")

        def version(plugin):
            with mock.patch.object(ledger, "PLUGIN", plugin):
                return ledger.kit_version()
        va, vb = version(a), version(b)
        self.assertEqual(va["content"], vb["content"])
        self.assertEqual(len(va["content"]), 12)
        self.assertNotIn("commit", va, "a copy outside a checkout that tracks it has no commit of its own")
        (b / "skills" / "command-guard" / "scripts" / "command_guard.py").write_text("# changed\n")
        self.assertNotEqual(version(b)["content"], va["content"])
        (a / "skills" / "command-guard" / "scripts" / ledger.CANDIDATE).write_text("# a guard on trial\n")
        self.assertEqual(version(a)["content"], va["content"], "a candidate under trial is not the kit that decided")

    def test_the_checkout_reports_its_commit(self):
        v = ledger.kit_version()
        self.assertRegex(v.get("commit", ""), r"^[0-9a-f]{12}$")
        self.assertIn("dirty", v)
        self.assertEqual(ledger.kit_version(False).get("commit"), None)


class Prints(unittest.TestCase):
    def test_added_removed_moved_and_short_lines(self):
        old = b"def pay(total):\n    return total * 2\n}\nx = 1\n    keep_this_line()\n"
        new = b"    keep_this_line()\ndef pay(total):\n    return total * 3\n}\ny = 2\n"
        added, removed = ledger.changed_prints(old, new)
        self.assertEqual(added, [ledger.line_hash(b"return total * 3")])
        self.assertEqual(removed, [ledger.line_hash(b"    return total * 2  ")], "indentation is not part of a print")
        self.assertIsNone(ledger.line_hash(b"x = 1"))
        self.assertIsNone(ledger.changed_prints(b"\0binary", b"other line of text"), "a binary side is unknown, not empty")
        self.assertEqual(ledger.changed_prints(b"", b"other line of text"), ([ledger.line_hash(b"other line of text")], []))
        self.assertIsNone(ledger.changed_prints(None, b"other line of text"), "an object that could not be read is unknown")

    def test_the_prints_are_cut_at_the_limit_and_say_so(self):
        big = b"".join(b"line number %d of the file\n" % i for i in range(ledger.MAX_PRINTS + 50))
        got = ledger.prints_of(["a.py", "b.py"], lambda p: b"", lambda p: big)
        self.assertTrue(got["cut"])
        self.assertEqual(sum(len(v["added"]) + len(v["removed"]) for v in got["files"].values()), ledger.MAX_PRINTS)


class Files(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="kit-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_the_last_row_of_a_run_wins_and_a_broken_line_is_skipped(self):
        st = {"host": "claude", "verifier": "codex", "status": "work", "round": 1, "kit": {"content": "abc"}}
        self.assertTrue(ledger.record_run(self.root, self.root / "pr-review-x-1", "pr-review", st))
        with open(self.root / ".agent-kit" / "ledger" / "runs.jsonl", "a") as f:
            f.write('{"run": "half a li')
            f.write("\n")
        self.assertTrue(ledger.record_run(self.root, self.root / "pr-review-x-1", "pr-review", {**st, "status": "agreed"},
                                          prints={"files": {"a.py": {"added": ["h1"], "removed": []}}, "cut": False}))
        runs = ledger.read_runs(self.root)
        self.assertEqual([(r["run"], r["status"]) for r in runs.values()], [("pr-review-x-1", "agreed")])
        self.assertEqual(ledger.read_prints(self.root, "pr-review-x-1")["files"]["a.py"]["added"], ["h1"])
        self.assertEqual((self.root / ".agent-kit" / "ledger" / ".gitignore").read_text(), "*\n")

    def test_a_linked_ledger_is_never_written(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.root / ".agent-kit").mkdir()
        os.symlink(elsewhere, self.root / ".agent-kit" / "ledger")
        self.assertFalse(ledger.record_run(self.root, self.root / "bugfix-x-1", "bug-fix", {"status": "red"}))
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(ledger.read_runs(self.root), {})

    def test_a_linked_agent_kit_folder_is_never_written_through(self):
        """Review of 15/12, P1: the link was checked only at the last component of the path."""
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, self.root / ".agent-kit")
        self.assertFalse(ledger.record_run(self.root, self.root / "bugfix-x-1", "bug-fix", {"status": "red"},
                                           prints={"files": {}, "cut": False}))
        self.assertEqual(list(elsewhere.iterdir()), [])
        (elsewhere / "ledger").mkdir()
        (elsewhere / "ledger" / "runs.jsonl").write_text(json.dumps({"run": "planted"}) + "\n")
        self.assertEqual(ledger.read_runs(self.root), {})

    def test_a_linked_file_inside_is_never_followed(self):
        self.assertTrue(ledger.append(self.root, "runs.jsonl", {"run": "a"}))
        target = self.root / "target.txt"
        target.write_text("mine\n")
        f = self.root / ".agent-kit" / "ledger" / "runs.jsonl"
        f.unlink()
        os.symlink(target, f)
        self.assertFalse(ledger.append(self.root, "runs.jsonl", {"run": "b"}))
        self.assertEqual(target.read_text(), "mine\n")


if __name__ == "__main__":
    unittest.main()
