"""Project memory retention and context budgets, with synthetic repositories only."""
import datetime as dt
import json
import re
import subprocess
import sys
from unittest import mock

from helpers import MEMORY
from test_memory import HANDOFF, LEARNING, SYNC, MemoryCase

sys.path.insert(0, str(MEMORY.parent))
import memory as mem


class Rotation(MemoryCase):
    def age(self, name, days=8):
        stamp = (dt.datetime.now().astimezone() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M %z")
        p = self.dir / name
        p.write_text(re.sub(r"\d{4}-\d\d-\d\d \d\d:\d\d [+-]\d{4}", stamp, p.read_text()))

    def hook(self, event="session-start"):
        r = self.mem("hook", event, stdin=json.dumps({"cwd": str(self.repo), "session_id": "s1"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout else {}

    def history(self):
        return "".join(p.read_text() for p in (self.dir / "archive").glob("*.md"))

    def test_automatic_rotation_and_explicit_recall(self):
        self.new("sync", SYNC)
        self.new("warning", {"title": "Keep out", "text": "Pending"})
        self.new("handoff", HANDOFF)
        self.new("learning", LEARNING)
        for eid in ("S-0001", "H-0001", "W-0001"):
            self.mem("done", eid, "--note", "finished")
        for name in ("sync.md", "handoff.md", "learnings.md"):
            self.age(name)
        ctx = self.hook()["hookSpecificOutput"]["additionalContext"]
        backup = self.history()
        for eid in ("S-0001", "W-0001", "H-0001", "L-0001"):
            self.assertEqual(backup.count("### " + eid), 1)
            self.assertNotIn(eid, ctx)
        self.assertNotIn("L-0001", self.text("learnings.md"))
        self.assertNotIn("S-0001", self.text("sync.md"))
        self.assertNotIn("H-0001", self.text("handoff.md"))
        self.assertNotIn(LEARNING["rule"], self.mem("list").stdout)
        self.assertIn(LEARNING["cause"], self.mem("history", "L-0001").stdout)
        self.assertIn("L-0001", self.mem("history", "client").stdout)
        self.assertNotIn("H-0001", self.mem("history", "L-0001").stdout)
        self.assertEqual(self.history(), backup)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_old_unresolved_items_and_recent_closure(self):
        self.new("sync", SYNC)
        self.new("sync", SYNC)
        self.new("warning", {"title": "Active warning", "text": "Do not edit"})
        self.new("handoff", {**HANDOFF, "to": "any"})
        self.new("handoff", HANDOFF)
        self.mem("take", "H-0002", "--model", "m", "--tool", "t", "--session", "s1")
        self.age("sync.md")
        self.age("handoff.md")
        self.mem("done", "S-0002")
        text = self.hook()["hookSpecificOutput"]["additionalContext"]
        for eid in ("W-0001", "S-0001", "H-0001"):
            self.assertIn(eid, text)
        self.assertIn("S-0002", self.text("sync.md"))
        self.assertIn("H-0002", self.hook("stop")["reason"])
        self.assertEqual(self.history(), "")

    def test_list_and_new_rotate_old_rules_and_use_unique_ids(self):
        self.new("learning", LEARNING)
        self.age("learnings.md", 6)
        self.assertIn("L-0001", self.mem("list").stdout)
        self.age("learnings.md")
        self.assertNotIn("L-0001", self.mem("list").stdout)
        self.assertIn("L-0002", self.new("learning", LEARNING).stdout)
        self.age("learnings.md")
        self.assertIn("L-0003", self.new("learning", LEARNING).stdout)
        self.assertNotIn("L-0002", self.text("learnings.md"))
        self.assertIn("L-0002", self.history())
        self.assertIn("L-0003", self.mem("list").stdout)
        self.assertEqual(self.mem("archive", "--days", "-1").returncode, 2)

    def test_concurrent_start_and_retry_do_not_duplicate_backups(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        old = self.text("learnings.md")
        jobs = [subprocess.Popen([sys.executable, str(MEMORY), "hook", "session-start"], cwd=self.repo,
                                 env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) for _ in range(5)]
        for job in jobs:
            self.assertNotIn(b"systemMessage", job.communicate()[0])
            self.assertEqual(job.returncode, 0)
        self.assertEqual(self.history().count("### L-0001"), 1)
        (self.dir / "learnings.md").write_text(old)  # crash after backup, before removing the live entry
        self.hook()
        self.assertNotIn("L-0001", self.text("learnings.md"))
        self.assertEqual(self.history().count("### L-0001"), 1)
        (self.dir / "learnings.md").write_text(old.replace(LEARNING["cause"], "different evidence"))
        self.assertIn("systemMessage", self.hook())
        self.assertIn("different evidence", self.text("learnings.md"))
        self.assertIn(LEARNING["cause"], self.history())

    def test_archive_reads_only_when_needed(self):
        self.new("sync", SYNC)
        self.mem("done", "S-0001")
        self.mem("archive", "--days", "0")
        original = type(self.dir).read_text

        def read(path, *args, **kw):
            self.assertNotEqual(path.parent, self.dir / "archive", str(path))
            return original(path, *args, **kw)

        with mock.patch.object(type(self.dir), "read_text", read), mock.patch.object(mem, "mem_dir", return_value=self.dir):
            self.assertEqual(mem.next_id("S"), "S-0002")
            mem.session_context(self.dir, "codex")
        legacy = self.dir / "archive/2020.md"
        legacy.write_text("# Archive\n## Done\n### S-9999 · 2020-01-02 12:34 +0000 · m · t · old\n")
        self.assertIn("S-10000", self.new("sync", SYNC).stdout)
        self.assertIn("S-10001", self.new("sync", SYNC).stdout)
        self.assertIn("S-10000", self.hook("stop")["reason"])

    def test_context_budget_and_older_content_never_in_subagent(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        ctx = self.hook("subagent-start")["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn(LEARNING["rule"], ctx)
        self.assertEqual(self.history(), "")  # subagent startup never writes
        self.hook()
        for i in range(22):
            self.new("learning", {**LEARNING, "rule": f"Rule {i} " + "a" * 160})
        for event in ("session-start", "subagent-start"):
            ctx = self.hook(event)["hookSpecificOutput"]["additionalContext"]
            self.assertLessEqual(len(ctx), 3200)
            self.assertIn("more", ctx)
            self.assertIn("Rule 21 ", ctx)
        self.assertIn("more", self.mem("list").stdout)
        self.assertIn("Rule 0 ", self.mem("list", "--all").stdout)

    def test_exact_boundary_and_calendar_weeks(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        dated = self.text("learnings.md")
        stamp = re.search(r"^### L-0001 · ([^·]+) · ", dated, re.M).group(1)
        now = dt.datetime.strptime(stamp, mem.STAMP).astimezone(dt.timezone.utc)
        self.assertEqual(mem.partition(dated, "Entries", now - dt.timedelta(minutes=1)), ([], dated))
        self.assertEqual(len(mem.partition(dated, "Entries", now)[0]), 1)
        self.assertIn("would archive 1", self.mem("archive", "--dry-run").stdout)
        self.assertEqual(self.history(), "")
        self.assertEqual(self.text("learnings.md"), dated)
        self.assertIn(LEARNING["cause"], self.mem("show", "L-0001").stdout)
        self.hook()
        self.assertNotEqual(self.mem("show", "L-0001").returncode, 0)
        self.assertEqual(self.mem("history", "  ").returncode, 2)
        self.assertIn("L-0001", self.mem("history", "l-0001").stdout)

    def test_two_weeks_cache_rebuild_and_no_idle_rewrite(self):
        for i in range(2):
            self.new("learning", LEARNING)
        self.age("learnings.md")
        p = self.dir / "learnings.md"
        p.write_text(re.sub(r"### L-0001 · [^·]+ ·", "### L-0001 · 2020-12-31 21:00 +0000 ·", p.read_text()))
        self.hook()
        self.assertTrue((self.dir / "archive/2020-W53.md").exists())
        self.assertEqual(len(list((self.dir / "archive").glob("*.md"))), 2)
        cache = self.dir / ".state/archive-ids.json"
        self.assertNotIn(LEARNING["rule"], cache.read_text())
        files = {f: f.stat().st_mtime_ns for f in self.dir.rglob("*") if f.is_file()}
        self.hook()
        self.mem("list")
        self.assertEqual(files, {f: f.stat().st_mtime_ns for f in self.dir.rglob("*") if f.is_file()})
        cache.write_text("{")
        self.assertIn("L-0003", self.new("learning", LEARNING).stdout)

    def test_new_repairs_changed_maximum_in_valid_json(self):
        for i in range(1, 4):
            self.assertIn(f"L-{i:04d}", self.new("learning", LEARNING).stdout)
        self.age("learnings.md")
        self.assertEqual(self.mem("archive").returncode, 0)
        backup = self.history()
        cache = self.dir / ".state/archive-ids.json"
        expected = cache.read_text()
        damaged = json.loads(expected)
        next(iter(damaged.values()))[1]["L"] = 2
        cache.write_text(json.dumps(damaged))
        before = self.mem("check")
        self.assertEqual(json.loads(cache.read_text()), damaged)

        result = self.new("learning", LEARNING)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("L-0004", result.stdout)
        self.assertIn("archive-ids.json", before.stdout)
        self.assertEqual(cache.read_text(), expected)
        self.assertEqual(self.history(), backup)
        after = self.mem("check")
        self.assertEqual(after.returncode, 0, after.stdout)
        self.assertNotIn("archive-ids.json", after.stdout)

    def test_only_unverified_backups_are_reread_when_allocating_ids(self):
        self.new("learning", LEARNING)
        self.age("learnings.md", 21)
        self.assertEqual(self.mem("archive").returncode, 0)
        older = next((self.dir / "archive").glob("*.md"))
        self.new("sync", SYNC)
        self.mem("done", "S-0001")
        self.age("sync.md")
        cache = self.dir / ".state/archive-ids.json"
        damaged = json.loads(cache.read_text())
        damaged[older.name][1].clear()
        cache.write_text(json.dumps(damaged))
        # Rotating a different week must not give the damaged maxima a new checksum.
        self.assertEqual(self.mem("archive").returncode, 0)
        data = json.loads(cache.read_text())
        missing_prefix = data[older.name]
        unsigned = [mem.signature(older), {}]
        # Python considers True equal to 1, but a damaged type still needs to be rewritten.
        wrong_type = [mem.signature(older), {"L": True}, *missing_prefix[2:]]
        for entry in (missing_prefix, unsigned, wrong_type):
            with self.subTest(entry=entry), mock.patch.object(mem, "mem_dir", return_value=self.dir):
                data[older.name] = entry
                cache.write_text(json.dumps(data))
                with mock.patch.object(mem, "need", wraps=mem.need) as read:
                    self.assertEqual(mem.next_id("L"), "L-0002")
                    self.assertEqual(mem.next_id("L"), "L-0002")
                    reads = [call.args[0] for call in read.call_args_list if call.args[0].parent == older.parent]
                    self.assertEqual(reads, [older])

    def test_new_repairs_non_utf8_index_without_backups(self):
        cache = self.dir / ".state/archive-ids.json"
        cache.write_bytes(b"\xff")
        result = self.new("sync", SYNC)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("S-0001", result.stdout)
        self.assertEqual(json.loads(cache.read_text()), {})

    def test_new_rebuilds_non_utf8_archive_index(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        self.assertEqual(self.mem("archive").returncode, 0)
        backup = self.history()
        cache = self.dir / ".state/archive-ids.json"
        expected = json.loads(cache.read_text())
        cache.write_bytes(b"\xff")
        result = self.new("learning", LEARNING)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("L-0002", result.stdout)
        self.assertEqual(json.loads(cache.read_text()), expected)
        self.assertEqual(self.history(), backup)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_rotation_rebuilds_non_utf8_archive_index(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        cache = self.dir / ".state/archive-ids.json"
        cache.write_bytes(b"\xff")
        result = self.mem("archive")
        self.assertEqual(result.returncode, 0, result.stderr)
        week = next((self.dir / "archive").glob("*.md"))
        entry = json.loads(cache.read_text())[week.name]
        self.assertEqual(entry[:2], [mem.signature(week), {"L": 1}])
        self.assertTrue(mem.valid_id_entry(week.name, entry))
        self.assertEqual(self.history().count("### L-0001"), 1)
        self.assertNotIn("L-0001", self.text("learnings.md"))
        self.assertFalse(mem.pending_moves(self.dir))
        self.assertEqual(self.mem("check").returncode, 0)

    def test_rotation_preserves_concurrent_edit_to_non_utf8_index(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        cache = self.dir / ".state/archive-ids.json"
        cache.write_bytes(b"\xff")
        original = mem.write

        def edit(path, text):
            if path == cache:
                cache.write_bytes(b"\xfe")
            original(path, text)

        with mock.patch.object(mem, "write", edit):
            warning = mem.try_rotate(self.dir)
        self.assertIn("archive-ids.json changed", warning or "")
        self.assertEqual(cache.read_bytes(), b"\xfe")
        self.assertIn("L-0001", self.text("learnings.md"))
        self.assertIn("L-0001", mem.pending_moves(self.dir))
        self.assertEqual(self.mem("archive").returncode, 0)
        self.assertEqual(self.history().count("### L-0001"), 1)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_a_broken_backup_preserves_source_and_visible_warnings(self):
        self.new("warning", {"title": "Keep out", "text": "Pending"})
        self.new("sync", SYNC)
        self.mem("done", "S-0001")
        self.age("sync.md")
        text = self.text("sync.md")
        ts = re.search(r"done ([^\n]+)", text).group(1)
        target = self.dir / "archive" / dt.datetime.strptime(ts, mem.STAMP).strftime("%G-W%V.md")
        target.write_text("unrecognized file")
        out = self.hook()
        self.assertIn("rotation failed", out["systemMessage"])
        self.assertIn("Keep out", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(text, self.text("sync.md"))
        self.assertEqual(target.read_text(), "unrecognized file")

    def test_rotation_refuses_linked_archive(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        archive = self.dir / "archive"
        archive.rmdir()
        other = self.tmp / "outside"
        other.mkdir()
        archive.symlink_to(other, target_is_directory=True)
        self.assertIn("systemMessage", self.hook())
        self.assertEqual(list(other.iterdir()), [])
        self.assertIn("L-0001", self.text("learnings.md"))

    def test_promotions_supersessions_and_legacy_imports(self):
        for i in range(3):
            self.new("learning", LEARNING)
        self.assertEqual(self.mem("supersede", "L-0001", "--by", "L-0001").returncode, 2)
        self.assertEqual(self.mem("supersede", "L-0001", "--by", "L-0002").returncode, 0)
        self.assertEqual(self.mem("promote", "L-0002", "--to", "tests/check.py").returncode, 0)
        self.age("learnings.md")
        self.hook()
        self.assertIn("superseded by L-0002", self.history())
        self.assertIn("promoted to tests/check.py", self.history())
        self.write("sync.md", "original")
        self.assertEqual(self.mem("import-sync", "sync.md").returncode, 0)
        self.write("sync.md", "next")
        self.assertEqual(self.mem("import-sync", "sync.md").returncode, 2)
        self.assertIn("original", self.history())

    def test_invalid_weekly_backup_fails_check_before_appending(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        self.hook()
        path = next((self.dir / "archive").glob("*.md"))
        path.write_text(path.read_text() + "\n## Unexpected section\n")
        self.assertNotEqual(self.mem("check").returncode, 0)
        self.new("learning", LEARNING)
        self.age("learnings.md")
        self.assertIn("systemMessage", self.hook())
        self.assertIn("L-0002", self.text("learnings.md"))
        self.assertNotIn("L-0002", self.history())

    def test_metadata_cannot_create_extra_markdown_sections(self):
        self.assertEqual(self.new("learning", []).returncode, 2)
        result = self.mem("new", "learning", "--model", "m\n## Entries", "--tool", "t", stdin=json.dumps(LEARNING))
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("L-0001", self.text("learnings.md"))

    def test_conflicted_backup_blocks_pruning(self):
        self.assertEqual(self.new("learning", LEARNING).returncode, 0)
        self.age("learnings.md", 10)
        self.hook()
        p = next((self.dir / "archive").glob("*.md"))
        rel = str(p.relative_to(self.repo))
        base = p.read_text()
        self.assertEqual(self.new("learning", dict(LEARNING, title="Unique second entry")).returncode, 0)
        self.age("learnings.md", 10)
        live = str((self.dir / "learnings.md").relative_to(self.repo))
        self.git("add", "-f", "--", rel, live)
        self.git("commit", "-qm", "Shared archive and live entry")
        original_branch = self.git("branch", "--show-current").strip()
        self.git("checkout", "-qb", "side")
        p.write_text(base.replace(LEARNING["cause"], "One explanation."))
        self.git("commit", "-qm", "One explanation", "--", rel)
        self.git("checkout", "-q", original_branch)
        p.write_text(base.replace(LEARNING["cause"], "The other explanation."))
        self.git("commit", "-qm", "Another explanation", "--", rel)
        merge = subprocess.run(["git", "merge", "--no-edit", "side"], cwd=self.repo, capture_output=True)
        self.assertEqual(merge.returncode, 1)
        self.assertIn("<<<<<<< HEAD", p.read_text())
        self.assertIn("L-0002", self.text("learnings.md"))
        for side in ("2", "3"):
            self.assertNotIn("L-0002", self.git("show", f":{side}:{rel}"))
        before = p.read_text()
        reply = self.hook()
        actual = ("L-0002" in self.text("learnings.md"), before == p.read_text(),
                  "systemMessage" in reply, self.mem("check").returncode != 0)
        self.assertEqual(actual, (True, True, True, True), "Keep live, leave backup intact, warn and fail check")

        # Resolving the text alone leaves unmerged stages in the index.
        p.write_text(base)
        self.assertIn("systemMessage", self.hook())
        self.assertEqual(p.read_text(), base)
        self.assertNotEqual(self.mem("check").returncode, 0)
        self.git("add", "-f", "--", rel)
        self.hook()
        self.assertIn("L-0002", p.read_text())
        self.assertNotIn("L-0002", self.text("learnings.md"))

    def test_interrupted_rotation_then_status_change_preserves_unique_id(self):
        self.assertEqual(self.new("learning", LEARNING).returncode, 0)
        self.age("learnings.md", 22)
        original = mem.write

        def fail_before_prune(path, data):
            if path.name == "learnings.md":
                raise OSError("interrupted before pruning")
            original(path, data)

        with mock.patch.object(mem, "write", fail_before_prune):
            with self.assertRaisesRegex(OSError, "interrupted"):
                mem.rotate(self.dir)
        self.assertIn("### L-0001", self.text("learnings.md"))
        self.assertEqual(self.history().count("### L-0001"), 1)
        self.assertNotEqual(self.mem("promote", "L-0001", "--to", "tests/example.py").returncode, 0)
        self.mem("archive", "--days", "0")
        self.assertEqual(self.history().count("### L-0001"), 1, self.mem("check").stdout)

    def interrupt_before_sync_prune(self):
        original = mem.write

        def interrupt(path, text):
            if path.name == "sync.md":
                raise OSError("interrupted before pruning")
            original(path, text)

        with mock.patch.object(mem, "write", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            mem.rotate(self.dir)

    def interrupt_shared_claim(self):
        self.dir.rename(self.tmp / "local-memory")
        self.assertEqual(self.mem("init", "--shared").returncode, 0)
        self.new("warning", {"title": "Keep out", "text": "Wait"})
        live = ".agent-kit/memory/sync.md"
        self.git("add", "--", live)
        self.git("commit", "-qm", "Shared memory before the claim")
        self.git("branch", "before-claim")
        self.new("sync", SYNC)
        self.git("commit", "-qm", "Open claim", "--", live)
        branch = self.git("branch", "--show-current").strip()
        self.git("checkout", "-qb", "finished")
        self.assertEqual(self.mem("done", "S-0001").returncode, 0)
        self.age("sync.md", 22)
        self.git("commit", "-qm", "Completed claim", "--", live)
        self.interrupt_before_sync_prune()
        return branch, self.dir / ".state/rotation.json"

    def test_branch_switch_restoring_open_claim_keeps_rotation_pending(self):
        branch, journal = self.interrupt_shared_claim()
        pending, backup = journal.read_bytes(), self.history()
        self.assertEqual(backup.count("### S-0001"), 1)

        self.git("checkout", "-q", branch)
        self.assertIn("S-0001", self.section("sync.md", "In progress"))
        reply = self.hook()
        self.assertIn("S-0001", reply.get("systemMessage", ""))
        for eid in ("S-0001", "W-0001"):
            self.assertIn(eid, reply["hookSpecificOutput"]["additionalContext"])
        self.assertNotEqual(self.mem("done", "S-0001").returncode, 0)
        self.assertNotEqual(self.mem("archive", "--days", "0").returncode, 0)
        self.assertEqual(journal.read_bytes(), pending)
        self.assertEqual(self.history(), backup)
        self.assertIn("S-0001", self.section("sync.md", "In progress"))

        self.git("checkout", "-q", "finished")
        self.assertNotIn("systemMessage", self.hook())
        self.assertFalse(journal.exists())
        self.assertEqual(self.history(), backup)
        self.assertNotIn("S-0001", self.text("sync.md"))
        self.assertEqual(self.mem("check").returncode, 0)

    def test_branch_predating_claim_cannot_clear_interrupted_rotation(self):
        active, journal = self.interrupt_shared_claim()
        pending, backup = journal.read_bytes(), self.history()
        origin = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", active)
        self.assertIn("S-0001", self.hook().get("systemMessage", ""))
        self.git("checkout", "-q", "before-claim")
        self.assertNotIn("S-0001", self.text("sync.md"))
        git_before = self.git_dir_state()
        reply = self.hook()
        self.assertIn("S-0001", reply.get("systemMessage", ""))
        self.assertIn(origin[:12], reply["systemMessage"])
        self.assertIn("W-0001", reply["hookSpecificOutput"]["additionalContext"])
        self.assertIn("S-0001", self.mem("list", "--all").stderr)
        self.assertNotEqual(self.mem("archive", "--dry-run").returncode, 0)
        self.assertNotEqual(self.mem("archive").returncode, 0)
        self.assertNotEqual(self.new("sync", SYNC).returncode, 0)
        self.assertEqual(journal.read_bytes(), pending)
        self.assertEqual(self.git_dir_state(), git_before)

        self.git("checkout", "-q", active)
        self.assertNotEqual(self.mem("done", "S-0001").returncode, 0)
        self.assertIn("S-0001", self.section("sync.md", "In progress"))
        self.assertEqual(self.history(), backup)
        self.git("checkout", "-q", "finished")
        self.assertNotIn("systemMessage", self.hook())
        self.assertFalse(journal.exists())
        self.assertEqual(self.history(), backup)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_legacy_journal_requires_live_record_when_origin_is_unknown(self):
        _, journal = self.interrupt_shared_claim()
        legacy = json.dumps(mem.pending_moves(self.dir))
        journal.write_text(legacy)
        self.git("checkout", "-q", "before-claim")
        self.assertIn("S-0001", self.hook().get("systemMessage", ""))
        self.assertEqual(journal.read_text(), legacy)
        self.git("checkout", "-q", "finished")
        self.assertEqual(self.mem("archive").returncode, 0)
        self.assertFalse(journal.exists())
        self.assertEqual(self.history().count("### S-0001"), 1)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_second_interruption_preserves_already_pruned_ids_until_completion(self):
        self.new("sync", SYNC)
        self.mem("done", "S-0001")
        self.new("learning", LEARNING)
        self.age("sync.md")
        self.age("learnings.md")
        original = mem.write

        def interrupt(path, text):
            if path.name == "learnings.md":
                raise OSError("interrupted during pruning")
            original(path, text)

        with mock.patch.object(mem, "write", interrupt):
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    mem.rotate(self.dir)
                self.assertNotIn("S-0001", self.text("sync.md"))
                self.assertEqual(set(mem.pending_moves(self.dir)), {"S-0001", "L-0001"})
        self.assertEqual(self.mem("archive").returncode, 0)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_pending_ids_in_warnings_and_handoffs_block_the_whole_retry(self):
        self.new("warning", {"title": "Pending", "text": "Wait"})
        self.new("handoff", HANDOFF)
        warning, opened = self.text("sync.md"), self.text("handoff.md")
        self.assertEqual(self.mem("take", "H-0001", "--model", "m", "--tool", "t").returncode, 0)
        taken = self.text("handoff.md")
        for eid in ("W-0001", "H-0001"):
            self.assertEqual(self.mem("done", eid).returncode, 0)
        self.age("sync.md")
        self.age("handoff.md")
        self.interrupt_before_sync_prune()
        for name, live, eid, section in (("sync.md", warning, "W-0001", "Warnings"),
                                         ("handoff.md", opened, "H-0001", "Open"),
                                         ("handoff.md", taken, "H-0001", "Taken")):
            with self.subTest(section=section):
                path = self.dir / name
                completed = path.read_text()
                path.write_text(live)
                result = self.mem("archive", "--dry-run")
                path.write_text(completed)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(eid, result.stderr)

    def test_overflow_warnings_stay_discoverable_after_rotation_failure(self):
        for i in range(13):
            r = self.new("warning", {"title": f"Warning {i}", "text": "Reserved until release"})
            self.assertEqual(r.returncode, 0)
        self.assertEqual(self.new("learning", LEARNING).returncode, 0)
        self.age("learnings.md")
        t = re.search(r"### L-0001 · ([^·]+) ·", self.text("learnings.md")).group(1)
        dest = self.dir / "archive" / dt.datetime.strptime(t, mem.STAMP).strftime("%G-W%V.md")
        dest.write_text("incomplete backup")
        reply = self.hook()
        self.assertIn("systemMessage", reply)
        result = self.mem("list", "--all")
        self.assertIn("W-0001", result.stdout, result.stderr)

    def test_literal_rule_marker_in_evidence_cannot_disable_memory(self):
        self.assertEqual(self.new("warning", {"title": "Keep out", "text": "Wait"}).returncode, 0)
        self.new("learning", dict(LEARNING, evidence="The closing marker <!-- rules:end --> was missing."))
        self.assertIn("W-0001", self.hook()["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.mem("list").returncode, 0)
        self.assertEqual(self.new("sync", SYNC).returncode, 0)
        self.assertIn("The closing marker <!-- rules:end --> was missing.", self.mem("show", "L-0001").stdout)

    def test_literal_markers_in_rule_survive_index_rebuild_and_archive(self):
        rule = f"Quote {mem.RULES_START} and {mem.RULES_END} inside a field."
        self.assertEqual(self.new("learning", dict(LEARNING, rule=rule)).returncode, 0)
        self.assertEqual(self.new("learning", LEARNING).returncode, 0)
        self.assertIn(rule, self.mem("list").stdout)
        self.assertEqual(self.mem("check").returncode, 0)
        self.mem("archive", "--days", "0")
        self.assertIn(rule, self.mem("history", "L-0001").stdout)
        self.assertNotIn(rule, self.text("learnings.md"))

    def test_plain_conflict_markers_in_live_file_stop_mutations(self):
        self.new("sync", SYNC)
        self.new("learning", LEARNING)
        self.age("learnings.md")
        live = self.dir / "sync.md"
        old = live.read_text().replace("## Done", "<<<<<<< local\nleft\n=======\nright\n>>>>>>> remote\n## Done")
        live.write_text(old)
        self.assertIn("systemMessage", self.hook())
        self.assertNotEqual(self.mem("check").returncode, 0)
        self.assertNotEqual(self.mem("done", "S-0001").returncode, 0)
        self.assertEqual(live.read_text(), old)
        self.assertEqual(self.history(), "")

    def test_invalid_second_destination_prevents_first_write(self):
        for _ in range(2):
            self.new("learning", LEARNING)
        self.age("learnings.md")
        p = self.dir / "learnings.md"
        p.write_text(re.sub(r"### L-0001 · [^·]+ ·", "### L-0001 · 2020-12-31 21:00 +0000 ·", p.read_text()))
        dest = self.dir / "archive/2020-W53.md"
        dest.write_text(mem.weekly_header(dest.stem) + "### L-0050 · 2020-12-31 21:00 +0000 · m · t · old\n"
                        "<<<<<<< HEAD\nleft\n=======\nright\n>>>>>>> side\n- **Status:** active\n")
        before = p.read_text(), dest.read_text()
        self.assertIn("systemMessage", self.hook())
        self.assertEqual(before, (p.read_text(), dest.read_text()))
        self.assertEqual([dest], list(dest.parent.glob("*.md")))
        self.assertNotEqual(self.mem("check").returncode, 0)
        listed = self.mem("list", "--all")
        self.assertIn("rotation failed", listed.stderr)
        self.assertNotIn(LEARNING["rule"], listed.stdout)
        self.assertEqual(listed.returncode, 0)

    def test_partial_prune_recovers_forced_rotation_without_changing_status(self):
        self.new("sync", SYNC)
        self.mem("done", "S-0001")
        self.new("learning", LEARNING)
        original = mem.write

        def interrupted(path, text):
            if path.name == "learnings.md":
                raise OSError("disk full")
            original(path, text)

        with mock.patch.object(mem, "write", interrupted), mem.locked(self.dir):
            with self.assertRaises(OSError):
                mem.archive_locked(self.dir, mem.cutoff_for(0))
        self.assertNotIn("S-0001", self.text("sync.md"))
        self.assertIn("L-0001", self.text("learnings.md"))
        self.assertNotEqual(self.mem("promote", "L-0001", "--to", "test.py").returncode, 0)
        self.assertEqual(self.mem("archive", "--dry-run").returncode, 0)
        self.assertIn("L-0001", self.text("learnings.md"))
        self.hook()
        self.assertNotIn("L-0001", self.text("learnings.md"))
        self.assertEqual(self.history().count("### L-0001"), 1)
        self.assertEqual(self.history().count("### S-0001"), 1)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_interruption_before_journaling_was_available(self):
        self.new("learning", LEARNING)
        self.age("learnings.md", 22)
        before = self.text("learnings.md")
        self.hook()
        (self.dir / "learnings.md").write_text(before)
        self.assertNotEqual(self.mem("promote", "L-0001", "--to", "tests/example.py").returncode, 0)
        self.hook()
        self.assertNotIn("L-0001", self.text("learnings.md"))
        self.assertEqual(self.history().count("### L-0001"), 1)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_switch_during_retry_keeps_new_branch_intact(self):
        active, journal = self.interrupt_shared_claim()
        pending, backup = journal.read_bytes(), self.history()
        original = mem.weekly_records

        def switch_after_read(text, week):
            records = original(text, week)
            self.git("checkout", "-q", active)
            return records

        with mock.patch.object(mem, "weekly_records", switch_after_read):
            warning = mem.try_rotate(self.dir)
        self.assertIn("S-0001", self.section("sync.md", "In progress"))
        self.assertIn("HEAD", warning or "")
        self.assertEqual(journal.read_bytes(), pending)
        self.assertEqual(self.history(), backup)
        self.git("checkout", "-q", "finished")
        self.assertEqual(self.mem("archive").returncode, 0)
        self.assertEqual(self.mem("check").returncode, 0)

    def shared_rotation_branches(self):
        self.dir.rename(self.tmp / "local-memory")
        self.assertEqual(self.mem("init", "--shared").returncode, 0)
        self.assertEqual(self.new("sync", SYNC).returncode, 0)
        self.assertEqual(self.new("handoff", HANDOFF).returncode, 0)
        files = [".agent-kit/memory/" + name for name in ("sync.md", "handoff.md", "learnings.md")]
        self.git("add", "--", *files)
        self.git("commit", "-qm", "Open claim and handoff")
        self.git("branch", "active")
        self.assertEqual(self.mem("done", "S-0001").returncode, 0)
        self.age("sync.md", 21)
        self.git("commit", "-qm", "Close claim", "--", *files)
        self.git("branch", "open-handoff")
        self.assertEqual(self.mem("done", "H-0001").returncode, 0)
        self.age("handoff.md", 21)
        self.git("commit", "-qm", "Close handoff", "--", *files)
        return self.git("branch", "--show-current").strip()

    def test_checkout_after_first_read_cancels_rotation_before_any_write(self):
        self.shared_rotation_branches()
        original = mem.need
        expected = self.git("show", "active:.agent-kit/memory/sync.md")
        switched = False

        def checkout(path):
            nonlocal switched
            text = original(path)
            if path == self.dir / "sync.md" and not switched:
                switched = True
                self.git("checkout", "-q", "active")
            return text

        with mock.patch.object(mem, "need", checkout):
            warning = mem.try_rotate(self.dir)
        self.assertTrue(switched)
        self.assertEqual(self.text("sync.md"), expected)
        self.assertIn("HEAD", warning or "")
        self.assertFalse((self.dir / ".state/rotation.json").exists())
        self.assertEqual(self.history(), "")
        self.assertIn("S-0001", self.hook()["hookSpecificOutput"]["additionalContext"])

    def test_checkout_between_prunes_keeps_open_handoff_and_journal(self):
        branch = self.shared_rotation_branches()
        original = mem.write
        expected = self.git("show", "open-handoff:.agent-kit/memory/handoff.md")

        def checkout(path, text):
            original(path, text)
            if path == self.dir / "sync.md":
                self.git("checkout", "-q", "open-handoff")

        with mock.patch.object(mem, "write", checkout):
            warning = mem.try_rotate(self.dir)
        self.assertEqual(self.git("branch", "--show-current").strip(), "open-handoff")
        self.assertEqual(self.text("handoff.md"), expected)
        self.assertIn("HEAD", warning or "")
        self.assertEqual(set(mem.pending_moves(self.dir)), {"S-0001", "H-0001"})
        self.assertNotEqual(self.mem("done", "H-0001").returncode, 0)
        self.git("checkout", "-q", branch)
        self.assertNotIn("systemMessage", self.hook())
        self.assertFalse(mem.pending_moves(self.dir))
        for eid in ("S-0001", "H-0001"):
            self.assertEqual(self.history().count("### " + eid), 1)
        self.assertEqual(self.mem("check").returncode, 0)

    def test_same_head_live_edit_during_temp_write_survives(self):
        self.shared_rotation_branches()
        active = self.git("show", "active:.agent-kit/memory/sync.md")
        path = self.dir / "sync.md"
        original, flush = mem.write, mem.os.fsync

        def edit(fd):
            flush(fd)
            path.write_text(active)

        def write(target, text):
            if target == path:
                with mock.patch.object(mem.os, "fsync", edit):
                    return original(target, text)
            return original(target, text)

        with mock.patch.object(mem, "write", write):
            warning = mem.try_rotate(self.dir)
        self.assertEqual(path.read_text(), active)
        self.assertIn("sync.md", warning or "")
        self.assertIn("S-0001", mem.pending_moves(self.dir))

    def test_week_created_during_rotation_is_not_overwritten(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        original = mem.write
        live = self.text("learnings.md")

        def create(path, text):
            if path.parent == self.dir / "archive":
                path.write_text("external content")
            original(path, text)

        with mock.patch.object(mem, "write", create):
            warning = mem.try_rotate(self.dir)
        self.assertEqual(self.history(), "external content")
        self.assertEqual(self.text("learnings.md"), live)
        self.assertIn(".md", warning or "")
        self.assertIn("L-0001", mem.pending_moves(self.dir))

    def test_changed_backup_between_prunes_preserves_remaining_live_record(self):
        self.shared_rotation_branches()
        original = mem.write
        handoff = self.text("handoff.md")

        def edit(path, text):
            original(path, text)
            if path == self.dir / "sync.md":
                next((self.dir / "archive").glob("*.md")).write_text("edited outside the lock")

        with mock.patch.object(mem, "write", edit):
            warning = mem.try_rotate(self.dir)
        self.assertEqual(self.text("handoff.md"), handoff)
        self.assertIn(".md", warning or "")
        self.assertIn("H-0001", mem.pending_moves(self.dir))

    def test_replaced_backup_cannot_be_adopted_as_the_written_copy(self):
        self.new("learning", LEARNING)
        self.age("learnings.md")
        live = self.text("learnings.md")
        original = mem.os.replace

        def edit(tmp, path):
            original(tmp, path)
            if path.parent == self.dir / "archive":
                path.write_text("changed before indexing")

        with mock.patch.object(mem.os, "replace", edit):
            warning = mem.try_rotate(self.dir)
        self.assertEqual(self.history(), "changed before indexing")
        self.assertEqual(self.text("learnings.md"), live)
        self.assertIn("L-0001", mem.pending_moves(self.dir))
        self.assertIn(".md", warning or "")
