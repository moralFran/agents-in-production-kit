"""Local synthetic transcripts. Both log roots always point into a disposable directory."""
import datetime as dt
import json

from helpers import KIT, RepoCase


class SessionReport(RepoCase):
    def setUp(self):
        super().setUp()
        self.now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
        self.env.update(CODEX_HOME=str(self.tmp / "cx"), CLAUDE_CONFIG_DIR=str(self.tmp / "cc"))
        self.cx = self.tmp / "cx/sessions/2025/04/01/a.jsonl"
        self.cc = self.tmp / "cc/projects/example/b.jsonl"
        self.secret = "PRIVATE_TRANSCRIPT_123"

    def add(self, path, kind, days=0, **fields):
        path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = (self.now - dt.timedelta(days=days)).isoformat().replace("+00:00", "Z")
        with path.open("a") as f:
            f.write(json.dumps(dict(type=kind, timestamp=timestamp, **fields)) + "\n")

    def start(self, path=None, session="session-a", cwd=None):
        path = path or self.cx
        self.add(path, "session_meta", 30, payload=dict(cwd=str(cwd or self.repo), id=session))
        self.add(path, "turn_context", 30, payload=dict(model="gpt-test"))

    def usage(self, total, size, cached, days=0, path=None):
        data = dict(input_tokens=size, output_tokens=10)
        if cached is not None:
            data["cached_input_tokens"] = cached
        info = dict(last_token_usage=data, total_token_usage=dict(total_tokens=total), model_context_window=10000)
        self.add(path or self.cx, "event_msg", days, payload=dict(type="token_count", info=info))

    def claude(self, kind, **kw):
        self.add(self.cc, kind, cwd=str(self.repo), sessionId="session-b", **kw)

    def reply(self, mid, output=1):
        usage = dict(input_tokens=100, cache_creation_input_tokens=300, cache_read_input_tokens=600, output_tokens=output)
        self.claude("assistant", message=dict(model="claude-test", id=mid, usage=usage, content=self.secret))

    def report(self, *args):
        r = self.mem("analyze", "--json", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        for private in (str(self.repo), self.secret, "session-a", "session-b"):
            self.assertNotIn(private, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def test_codex_repeated_totals_time_scope_and_compaction(self):
        self.start()
        self.usage(10, 300, 0, days=8)
        self.usage(10, 300, 0)  # repeated snapshot from before the reporting window
        self.usage(20, 1000, 0)
        self.usage(20, 1000, 0)
        self.usage(30, 9000, 8000)
        self.add(self.cx, "compacted", payload=dict(message=self.secret))
        self.add(self.cx, "event_msg", payload=dict(type="context_compacted"))
        self.add(self.cx, "event_msg", payload=dict(type="item_completed", item=dict(type="ContextCompaction")))
        m = self.report()["models"][0]
        self.assertEqual((m["requests"], m["input_tokens"], m["output_tokens"]), (2, 10000, 20))
        self.assertEqual((m["cache_read_pct"], m["peak_window_pct"], m["compactions"]), (80, 90, 1))
        self.assertEqual(self.report("--days", "10")["models"][0]["requests"], 3)
        self.assertIn("handoff", str(m["advice"]).lower())

    def test_claude_fragments_prompt_tool_and_missing_window(self):
        self.claude("user", message={"content": self.secret * 140})
        self.reply("m1")
        self.reply("m1", 25)
        self.claude("system", subtype="compact_boundary")
        self.claude("user", message={"content": [{"type": "tool_result", "content": self.secret * 1000}]})
        self.reply("m2", 15)
        self.claude("user", isMeta=True, message={"content": self.secret})
        self.claude("user", isCompactSummary=True, message={"content": self.secret})
        self.claude("user", isSidechain=True, message={"content": self.secret})
        m = self.report()["models"][0]
        self.assertEqual((m["input_tokens"], m["cache_read_tokens"], m["cache_write_tokens"]), (2000, 1200, 600))
        self.assertEqual((m["output_tokens"], m["cache_read_pct"], m["requests"]), (40, 60, 2))
        self.assertEqual((m["prompts"], m["tool_results"], m["compactions"]), (1, 1, 1))
        self.assertIsNone(m["peak_window_pct"])
        self.assertIn("tool", str(m["advice"]).lower())

    def test_active_session_models_and_project_boundary(self):
        self.start()
        self.usage(10, 1000, 50)
        self.add(self.cx, "turn_context", payload=dict(model="gpt-next"))
        self.usage(20, 500, 200)
        self.reply("m")
        other = self.cx.with_name("other.jsonl")
        self.start(other, "third", str(self.repo) + "-another")
        self.usage(1, 1000, 1, path=other)
        self.env["CODEX_THREAD_ID"] = "session-a"
        r = self.report()
        self.assertEqual(r["sessions"], 2)
        self.assertEqual(len(r["models"]), 3)
        self.assertEqual(r["focus"], {"source": "current", "provider": "codex", "model": "gpt-next"})
        self.assertEqual(self.report("--current")["sessions"], 1)
        self.assertEqual(len(self.report("--provider", "claude")["models"]), 1)
        self.assertEqual(self.report("--model", "gpt-test")["models"][0]["requests"], 1)
        self.env["CODEX_THREAD_ID"] = "unmatched"
        self.assertEqual(self.report("--current")["sessions"], 0)
        self.assertEqual(self.report()["focus"]["source"], "latest")

    def test_codex_prompts_once_ignore_injected_text_and_no_raw_output(self):
        self.start()
        content = [{"type": "input_text", "text": self.secret * 150}]
        for i in range(2):
            self.add(self.cx, "response_item", payload=dict(type="message", role="user", content=content))
            self.add(self.cx, "event_msg", payload=dict(type="user_message", message=self.secret * 150))
            self.add(self.cx, "event_msg", payload=dict(type="item_completed", item=dict(type="UserMessage", content=content)))
            self.add(self.cx, "response_item", payload=dict(type="function_call_output", output=self.secret * 900))
            self.usage(i + 1, 8000, 200)
        self.add(self.cx, "response_item", payload=dict(type="message", role="user", content="<environment_context>"))
        m = self.report()["models"][0]
        self.assertEqual((m["prompts"], m["repeated_prompts"], m["tool_results"]), (2, 1, 2))
        self.assertEqual(m["max_prompt_chars"], len(self.secret)*150)
        self.assertIn("prompt", str(m["advice"]).lower())
        self.assertIn("cache", str(m["advice"]).lower())
        r = self.run_script(KIT / "scripts/kit", "analyze")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gpt-test", r.stdout)
        self.assertNotIn(self.secret, r.stdout)
        self.assertFalse((self.repo / ".agent-kit/memory").exists())

    def test_incomplete_files_no_fabricated_cache_and_read_only(self):
        self.start()
        self.usage(3, 500, None)
        with self.cx.open("ab") as f:
            f.write(b"null\n{bad\n" + b"x" * (9*1024*1024) + b"\n")
        self.usage(4, 400, None)
        self.write(".agent-kit/memory/archive/old.md", self.secret)
        self.write(".agent-kit/memory/sync.md", self.secret)
        before = {p:p.stat().st_mtime_ns for p in self.tmp.rglob("*") if p.is_file()}
        r = self.report()
        m = r["models"][0]
        self.assertIsNone(m["cache_read_pct"])
        self.assertEqual(m["requests"], 2)
        self.assertGreaterEqual(r["skipped_records"], 3)
        self.assertEqual(r["project_file_bytes"]["sync.md"], len(self.secret))
        self.assertNotIn("old.md", str(r))
        self.assertEqual(before, {p:p.stat().st_mtime_ns for p in self.tmp.rglob("*") if p.is_file()})

    def test_empty_and_invalid_options(self):
        self.assertEqual(self.report()["models"], [])
        for flag in ("0", "-1", "invalid"):
            self.assertEqual(self.mem("analyze", "--days", flag).returncode, 2)
        self.assertIn("No matching", self.mem("analyze").stdout)

    def test_nested_projects_and_disposable_checkouts_do_not_count(self):
        self.write("nested/.git", "gitdir: elsewhere\n")
        for i, folder in enumerate(["docs", "nested", ".test-tmp/live-repo", ".agent-kit/runs/a"]):
            path = self.cx.with_name(f"repo-{i}.jsonl")
            self.start(path, session=str(i), cwd=self.repo / folder)
            self.usage(1, 700, 200, path=path)
        self.assertEqual(self.report()["sessions"], 1)

    def test_compaction_before_after_and_partial_cache_coverage(self):
        self.start()
        self.usage(1, 9000, 8000)
        self.add(self.cx, "compacted", payload={})
        self.add(self.cx, "event_msg", payload=dict(type="context_compacted"))
        self.usage(2, 3000, 1000)
        self.usage(3, 5000, None)
        m = self.report()["models"][0]
        self.assertEqual((m["cache_samples"], m["cache_read_pct"]), (2, 75))
        self.assertEqual(m["compaction_pairs"], 1)
        self.assertEqual(m["median_input_change_after_compaction_pct"], -66.7)
        self.assertEqual(m["cache_after_compaction_pct"], 33.3)
        self.assertEqual(m["compactions"], 1)

    def test_current_ignores_unrelated_transcript_and_unknown_model_environment(self):
        self.start()
        self.usage(1, 100, 250)
        self.env["CODEX_SESSION_ID"] = "session-a"
        self.env["MODEL"] = self.secret
        self.reply("abc")
        with self.cc.open("a") as f:
            f.write("invalid\n")
        r = self.report("--current")
        self.assertEqual((r["sessions"], r["skipped_records"]), (1, 0))
        self.assertIsNone(r["models"][0]["cache_read_pct"])

    def test_no_duplicates_between_main_and_subagent_and_no_disclosure(self):
        self.start()
        self.usage(50, 50, 0)
        child = self.cx.with_name("child.jsonl")
        self.add(child, "session_meta", payload=dict(id="child", cwd=str(self.repo), source={"subagent": {}}))
        self.usage(20, 20, 0, path=child)
        self.reply("reply")
        self.cc.with_name("agent-child.jsonl").write_bytes(self.cc.read_bytes())
        self.cx.with_name("link.jsonl").symlink_to(self.cx)
        self.assertEqual(self.report()["sessions"], 2)
        self.assertEqual(self.report("--provider", "codex")["models"][0]["cache_read_pct"], 0)
        self.assertIn("Local usage", self.mem("analyze", "--provider", "claude").stdout)

    def test_missing_claude_usage_and_control_characters(self):
        self.claude("assistant", message=dict(id="1", model="claude-1\n" + self.secret,
                                              usage=dict(input_tokens=15, output_tokens=40)))
        m = self.report()["models"][0]
        self.assertEqual(m["model"], "unknown")
        self.assertIsNone(m["cache_read_pct"])
        self.assertIsNone(m["input_tokens"])
        self.assertEqual(m["output_tokens"], 40)

    def test_distinct_codex_prompts_with_different_record_types(self):
        self.start()
        self.add(self.cx, "event_msg", payload=dict(type="item_completed",
              item=dict(type="UserMessage", content=[dict(type="input_text", text="First request")])))
        self.usage(1, 200, 100)
        self.now += dt.timedelta(seconds=10)
        self.add(self.cx, "event_msg", payload=dict(type="user_message", message="Second request " + "x" * 2200))
        self.usage(2, 500, 100)
        m = self.report()["models"][0]
        self.assertEqual((m["prompts"], m["long_prompts"]), (2, 1))

    def test_distinct_codex_compactions_with_different_record_types(self):
        self.start()
        self.usage(1, 9000, 1000)
        self.add(self.cx, "compacted", payload={})
        self.now += dt.timedelta(seconds=10)
        self.usage(2, 3000, 500)
        self.add(self.cx, "event_msg", payload={"type": "context_compacted"})
        self.now += dt.timedelta(seconds=10)
        self.usage(3, 2000, 500)
        m = self.report()["models"][0]
        self.assertEqual((m["compactions"], m["compaction_pairs"]), (2, 2))

    def test_distinct_prompts_same_window_and_matching_copies(self):
        self.start()
        for text in ("a", "b"):
            self.add(self.cx, "response_item", payload=dict(type="message", role="user", content=text))
        self.add(self.cx, "event_msg", payload=dict(type="user_message", message="b"))
        self.add(self.cx, "event_msg", payload=dict(type="user_message", message="c"))
        self.usage(1, 100, 0)
        self.assertEqual(self.report()["models"][0]["prompts"], 3)

    def test_turns_disambiguate_identical_prompts_and_compactions_without_usage(self):
        self.start()
        self.add(self.cx, "turn_context", payload=dict(turn_id="a", model="gpt-test"))
        self.add(self.cx, "response_item", payload=dict(type="message", role="user", content="again"))
        self.add(self.cx, "compacted", payload={})
        self.add(self.cx, "turn_context", payload=dict(turn_id="b", model="gpt-test"))
        self.add(self.cx, "event_msg", payload=dict(type="user_message", message="again"))
        self.add(self.cx, "event_msg", payload=dict(type="context_compacted"))
        m = self.report()["models"][0]
        self.assertEqual((m["prompts"], m["compactions"], m["compaction_pairs"]), (2, 2, 0))

    def test_image_wrapper_is_not_an_extra_prompt(self):
        self.start()
        before = dict(type="input_text", text='<image name="sample" path="example.png">')
        after = dict(type="input_text", text="</image>")
        user = dict(type="input_text", text="Check this image.")
        wrapped = [before, dict(type="input_image"), after, user]
        self.add(self.cx, "response_item", payload=dict(type="message", role="user", content=wrapped))
        message = dict(type="UserMessage", content=[dict(type="local_image"), dict(type="text", text=user["text"])])
        self.add(self.cx, "event_msg", payload=dict(type="item_completed", item=message))
        self.usage(1, 100, 0)
        # Literal tags in a text-only question are part of the prompt.
        self.add(self.cx, "response_item", payload=dict(type="message", role="user", content=[before, after, user]))
        self.usage(2, 100, 0)
        m = self.report()["models"][0]
        self.assertEqual(m["prompts"], 2)
        self.assertEqual(m["max_prompt_chars"], sum(len(x["text"]) for x in (before, after, user)))
