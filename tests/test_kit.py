"""scripts/kit: Codex agent names must be unique across plugins, and codex-agents removes what it installed when the
source is gone. Runs on a copy of the kit, so the real one is never changed."""
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import KIT

AGENT = "---\nname: {name}\ndescription: Reviews {what}.\n---\nYou review {what}.\n"
TOML_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def toml_basic_string(toml, key):
    """The value of `key = "..."`, read by the TOML rules for a basic string; fails on anything TOML refuses (a raw
    control character, an unknown escape, a surrogate written as \\uD83D). Stands in for tomllib before Python 3.11."""
    m = re.search(rf'^{re.escape(key)} = "((?:[^"\\\n]|\\.)*)"$', toml, re.M)
    if not m:
        raise AssertionError(f"no one-line basic string for {key!r}")
    raw, out, i = m.group(1), [], 0
    while i < len(raw):
        c = raw[i]
        if c != "\\":
            if (ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F or 0xD800 <= ord(c) <= 0xDFFF:
                raise AssertionError(f"character U+{ord(c):04X} is not allowed in a TOML string")
            out.append(c)
            i += 1
            continue
        e = raw[i + 1]
        if e in TOML_ESCAPES:
            out.append(TOML_ESCAPES[e])
            i += 2
        elif e in "uU":
            n = 4 if e == "u" else 8
            code = int(raw[i + 2:i + 2 + n], 16)
            if len(raw[i + 2:i + 2 + n]) != n or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
                raise AssertionError(f"\\{e}{raw[i + 2:i + 2 + n]} is not a Unicode scalar value")
            out.append(chr(code))
            i += 2 + n
        else:
            raise AssertionError(f"\\{e} is not a TOML escape")
    return "".join(out)


class Kit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-copy-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.kit = self.tmp / "kit"
        shutil.copytree(KIT, self.kit, ignore=shutil.ignore_patterns(".git", ".test-tmp", "__pycache__"))
        self.dest = self.tmp / "target"

    def kit_cmd(self, *args):
        return subprocess.run([sys.executable, str(self.kit / "scripts" / "kit"), *args], cwd=self.kit,
                              capture_output=True, text=True)

    def agent(self, plugin, name, what="code"):
        p = self.kit / "plugins" / plugin / "agents" / f"{name}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(AGENT.format(name=name, what=what))
        return p

    def test_a_description_with_emoji_and_accents_makes_valid_toml(self):
        text = 'Review 🔎 do código, "quoted" \\ path'
        r = self.kit_cmd("new", "agent", "core", "lens", "--description", text)
        self.assertEqual(r.returncode, 0, r.stderr)
        toml = (self.kit / "plugins" / "core" / "codex-agents" / "lens.toml").read_text(encoding="utf-8")
        self.assertEqual(toml_basic_string(toml, "description"), text)     # runs on every supported Python
        try:
            import tomllib                                                 # Python 3.11+: the real parser too
        except ImportError:
            tomllib = None
        if tomllib:
            self.assertEqual(tomllib.loads(toml)["description"], text)
        self.assertEqual(self.kit_cmd("check").returncode, 0)

    def test_generated_files_never_land_outside_their_folder(self):
        import json
        p = self.kit / "plugins" / "core" / "agents" / "evil.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\nname: ../../../../escaped\ndescription: x\n---\nbody\n")
        r = self.kit_cmd("build")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kebab-case", r.stdout + r.stderr)
        self.assertEqual(list(self.tmp.rglob("escaped.toml")), [])
        p.unlink()
        mkt = self.kit / ".claude-plugin" / "marketplace.json"
        data = json.loads(mkt.read_text())
        outside = self.tmp / "outside"
        (outside / ".claude-plugin").mkdir(parents=True)
        (outside / ".claude-plugin" / "plugin.json").write_text('{"name": "outside"}')
        data["plugins"].append({"name": "outside", "source": "./../outside"})
        mkt.write_text(json.dumps(data))
        r = self.kit_cmd("build")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("resolves outside", r.stdout + r.stderr)
        self.assertFalse((outside / ".codex-plugin").exists())

    def test_no_write_or_removal_follows_a_link_out_of_its_place(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        core = self.kit / "plugins" / "core"

        def refused(what):
            for cmd in ("build", "check"):
                r = self.kit_cmd(cmd)
                self.assertNotEqual(r.returncode, 0, f"{cmd} accepted {what}")
                self.assertIn("own place", r.stdout + r.stderr, what)

        # the Codex manifest folder is a link
        shutil.move(str(core / ".codex-plugin"), str(self.tmp / "kept-manifest"))
        (core / ".codex-plugin").symlink_to(outside, target_is_directory=True)
        refused("a linked manifest folder")
        self.assertEqual(list(outside.iterdir()), [])
        (core / ".codex-plugin").unlink()
        shutil.move(str(self.tmp / "kept-manifest"), str(core / ".codex-plugin"))

        # the Codex catalog file is a link
        catalog = self.kit / ".agents" / "plugins" / "marketplace.json"
        catalog.unlink()
        catalog.symlink_to(outside / "catalog.json")
        refused("a linked catalog")
        self.assertFalse((outside / "catalog.json").exists())
        catalog.unlink()

        # the generated agents folder is a link to a folder holding someone else's .toml
        self.assertEqual(self.kit_cmd("build").returncode, 0)
        (outside / "theirs.toml").write_text('name = "theirs"\n')
        kept = self.tmp / "kept-agents"
        if (core / "codex-agents").exists():
            shutil.move(str(core / "codex-agents"), str(kept))
        (core / "codex-agents").symlink_to(outside, target_is_directory=True)
        refused("a linked agents folder")
        self.assertTrue((outside / "theirs.toml").exists(), "the build removed a file outside the kit")
        (core / "codex-agents").unlink()

        # a .toml in the real folder that the build did not write is never removed either
        (core / "codex-agents").mkdir()
        (core / "codex-agents" / "handmade.toml").write_text('name = "handmade"\n')
        r = self.kit_cmd("build")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("was not generated by the build", r.stdout + r.stderr)
        self.assertTrue((core / "codex-agents" / "handmade.toml").exists())

    def test_codex_agents_never_follows_a_link_or_a_path_from_its_record(self):
        import json
        self.agent("core", "reviewer")
        self.assertEqual(self.kit_cmd("build").returncode, 0)
        agents = self.dest / ".codex" / "agents"
        agents.mkdir(parents=True)
        marker = "# generated by agent-kit (scripts/kit build); edit the source, not this file\n"
        victim = self.tmp / "victim.toml"                                # generated-looking, outside the folder
        victim.write_text(marker)
        linked = self.tmp / "linked.toml"
        linked.write_text("mine\n")
        (agents / "reviewer.toml").symlink_to(linked)
        (agents / ".agent-kit-installed.json").write_text(json.dumps(["../../../victim.toml", "reviewer.toml"]))
        r = self.kit_cmd("codex-agents", "--repo", str(self.dest))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("symlink", r.stdout)
        self.assertEqual(linked.read_text(), "mine\n")                   # the copy did not go through the link
        self.assertTrue(victim.exists(), "a path in the record removed a file outside the agents folder")

    def live(self, body):
        """`kit test --live` on a copy of the kit whose live folder holds only these made-up cases (no model calls)."""
        live = self.kit / "tests" / "live"
        shutil.rmtree(live)
        live.mkdir()
        (live / "test_made_up.py").write_text("import unittest\n\n\nclass Made(unittest.TestCase):\n" + body)
        return self.kit_cmd("test", "--live")

    def test_live_says_what_ran_and_fails_when_nothing_did(self):
        ok = "    def test_claude(self):\n        pass\n"
        skip = "    def test_codex(self):\n        self.skipTest('the core plugin is not installed in Codex')\n"
        fail = "    def test_claude(self):\n        self.fail('guard did not refuse')\n"
        r = self.live(skip.replace("test_codex", "test_claude") + skip)           # every case skipped
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("live: no case ran, so nothing was verified", r.stdout)
        self.assertIn("live: NOT TESTED  Made.test_codex (skipped: the core plugin is not installed in Codex)", r.stdout)
        r = self.live(ok + skip)                                                 # one ran, one did not
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("live: ok          Made.test_claude", r.stdout)
        self.assertIn("live: NOT TESTED  Made.test_codex", r.stdout)
        r = self.live(fail + skip)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("live: FAILED      Made.test_claude", r.stdout)

    def test_calibrate_runs_only_its_folder_and_keeps_its_log_in_the_users_log_folder(self):
        """`kit test --calibrate` on made-up cases (no model calls): it runs tests/calibrate/ and nothing else, turns
        the cases on, and names a log file in the user's log folder, which outlives the test run's own state folder."""
        import json
        import os
        folder = self.kit / "tests" / "calibrate"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
        (folder / "test_made_up.py").write_text(
            "import json, os, unittest\n\n\nclass Made(unittest.TestCase):\n    def test_codex(self):\n"
            "        log = os.environ['AGENT_KIT_CALIBRATION_LOG']\n        os.makedirs(os.path.dirname(log), exist_ok=True)\n"
            "        open(log, 'a').write(json.dumps({'on': os.environ.get('AGENT_KIT_CALIBRATE'),\n"
            "                                         'live': os.environ.get('AGENT_KIT_LIVE'),\n"
            "                                         'state': os.environ['AGENT_KIT_STATE']}) + '\\n')\n")
        live = self.kit / "tests" / "live"
        shutil.rmtree(live)
        live.mkdir()
        (live / "test_other.py").write_text("import unittest\n\n\nclass Other(unittest.TestCase):\n"
                                            "    def test_live(self):\n        self.fail('a live eval ran')\n")
        users = self.tmp / "users-state"
        r = subprocess.run([sys.executable, str(self.kit / "scripts" / "kit"), "test", "--calibrate"], cwd=self.kit,
                           capture_output=True, text=True, env={**os.environ, "AGENT_KIT_STATE": str(users)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("live: ok          Made.test_codex", r.stdout)
        self.assertNotIn("Other", r.stdout)
        row, = [json.loads(line) for line in (users / "log" / "calibration.jsonl").read_text().splitlines()]
        self.assertEqual((row["on"], row["live"]), ("1", None))
        self.assertNotEqual(row["state"], str(users))               # hooks run by the cases still use a throwaway folder
        self.assertFalse(Path(row["state"]).exists())

    def test_the_real_calibration_cases_are_skipped_without_the_option(self):
        """The fast suite and `--live` never spend a verifier call on calibration."""
        import os
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(KIT / "tests" / "calibrate"), "-v"],
                           capture_output=True, text=True, cwd=KIT,
                           env={k: v for k, v in os.environ.items() if k != "AGENT_KIT_CALIBRATE"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.count("skipped 'verifier calibration: run `kit test --calibrate`'"), 2, r.stderr)
        self.assertIn("OK (skipped=2)", r.stderr)

    def test_live_reports_ok_only_for_a_case_unittest_recorded_as_passed(self):
        body = "    def test_claude(self):\n        pass\n"
        class_skip = ("    @classmethod\n    def setUpClass(cls):\n"
                      "        raise unittest.SkipTest('claude CLI not installed')\n\n")
        r = self.live(class_skip + body)                                         # the body never runs
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("live: NOT TESTED  Made.test_claude (did not run: claude CLI not installed)", r.stdout)
        self.assertNotIn("live: ok", r.stdout)
        sub = ("    def test_claude(self):\n        for n in (1, 2):\n            with self.subTest(n=n):\n"
               "                self.assertEqual(n, 1)\n")
        r = self.live(sub)                                                       # one subTest fails
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("live: FAILED      Made.test_claude", r.stdout)
        self.assertNotIn("live: ok", r.stdout)
        class_error = "    @classmethod\n    def setUpClass(cls):\n        raise RuntimeError('boom')\n\n"
        r = self.live(class_error + body)                                        # the class cannot start
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("live: FAILED      Made.test_claude (did not run: RuntimeError: boom)", r.stdout)
        self.assertNotIn("live: ok", r.stdout)
        teardown = "    @classmethod\n    def tearDownClass(cls):\n        raise RuntimeError('cleanup failed')\n\n"
        r = self.live(teardown + body)                                           # passes, then the class fails
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("live: FAILED      Made.test_claude (passed, then its class or module failed: RuntimeError: "
                      "cleanup failed)", r.stdout)
        self.assertNotIn("live: ok", r.stdout)
        expected = "    @unittest.expectedFailure\n    def test_claude(self):\n        self.fail('known gap')\n"
        r = self.live(expected)                                                  # it ran, and it did not pass
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("live: EXPECTED FAILURE  Made.test_claude", r.stdout)
        self.assertNotIn("live: ok", r.stdout)                                   # `ok` is only for a case that passed
        self.assertNotIn("NOT TESTED", r.stdout)
        passing = "\n    def test_codex(self):\n        pass\n"
        r = self.live(expected + passing)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("live: ok"), 1)
        self.assertIn("live: ok          Made.test_codex", r.stdout)

    def test_the_same_agent_name_in_two_plugins_is_refused(self):
        self.agent("core", "reviewer")
        self.agent("kit-dev", "reviewer", what="skills")
        r = self.kit_cmd("build")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("defined twice", r.stdout + r.stderr)
        r = self.kit_cmd("codex-agents", "--repo", str(self.dest))
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.dest / ".codex" / "agents" / "reviewer.toml").exists())

    def test_codex_agents_removes_what_it_installed_when_the_source_is_gone(self):
        src = self.agent("core", "reviewer")
        self.assertEqual(self.kit_cmd("build").returncode, 0)
        agents = self.dest / ".codex" / "agents"
        agents.mkdir(parents=True)
        (agents / "mine.toml").write_text('name = "mine"\n')            # written by the user, never touched
        r = self.kit_cmd("codex-agents", "--repo", str(self.dest))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((agents / "reviewer.toml").exists())
        src.unlink()
        self.assertEqual(self.kit_cmd("build").returncode, 0)
        r = self.kit_cmd("codex-agents", "--repo", str(self.dest))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removed 1", r.stdout)
        self.assertFalse((agents / "reviewer.toml").exists())
        self.assertTrue((agents / "mine.toml").exists())



class KitTest(unittest.TestCase):
    """Spec 2026-12-15-failure-catalogue-gaps: `kit test` and `kit test --pythons` (cases 01 and 05)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def kit(self, *args, env=None):
        import os
        return subprocess.run([sys.executable, str(KIT / "scripts" / "kit"), *args], capture_output=True, text=True,
                              env={**os.environ, **(env or {})}, timeout=300)

    def fake_python(self, name, version, extra_env=""):
        f = self.tmp / name
        f.write_text(f'''#!/bin/sh
case "$*" in *version_info*) echo {version}; exit 0;; esac
{extra_env} exec "{sys.executable}" "$@"
''')
        f.chmod(0o755)
        return str(f)

    def suite(self, failing_when_marked=False):
        d = self.tmp / "suite"
        d.mkdir()
        body = "import os, unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n"
        body += "        self.assertNotEqual(os.environ.get('MARK'), 'b')\n" if failing_when_marked else "        pass\n"
        (d / "test_one.py").write_text(body)
        return str(d)

    def test_a_suite_that_ran_no_test_fails(self):
        """AC-1 (the kit's own suite)."""
        empty = self.tmp / "empty"
        empty.mkdir()
        r = self.kit("test", env={"AGENT_KIT_TEST_DIR": str(empty)})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ran no test", r.stderr)

    def test_a_suite_whose_every_test_was_skipped_fails(self):
        """External review F7 (15/12/2026): `Ran 1 test ... OK (skipped=1)` passed `kit test`."""
        for skip, code in ((True, 1), (False, 0)):
            with self.subTest(skip=skip):
                d = self.tmp / f"skipped-{skip}"
                d.mkdir()
                (d / "test_one.py").write_text("import unittest\nclass T(unittest.TestCase):\n"
                                               f"    @unittest.skipIf({skip}, 'not here')\n    def test_x(self): pass\n")
                r = self.kit("test", env={"AGENT_KIT_TEST_DIR": str(d)})
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                if skip:
                    self.assertIn("ran no test", r.stderr)

    def test_a_class_skipped_in_setup_next_to_a_passing_test_is_a_pass(self):
        """Re-review of the S round, S7: "Ran 1 test" and "skipped=1" counted the skipped class, not the passed test."""
        d = self.tmp / "mixed"
        d.mkdir()
        (d / "test_one.py").write_text("import unittest\nclass Cash(unittest.TestCase):\n    def test_real(self): pass\n"
                                       "class Offline(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n"
                                       "        raise unittest.SkipTest('no server')\n    def test_x(self): pass\n")
        r = self.kit("test", env={"AGENT_KIT_TEST_DIR": str(d)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Ran 1 test", r.stderr)

    def test_pythons_runs_one_suite_per_version_and_fails_on_one_failure(self):
        """AC-3."""
        import os
        a = self.fake_python("py39", "3.9")
        b = self.fake_python("py311", "3.11", "MARK=b")
        r = self.kit("test", "--pythons", env={"AGENT_KIT_TEST_DIR": self.suite(True), "AGENT_KIT_PYTHONS": os.pathsep.join([a, b, a])})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"python 3\.9 \(.*py39\): ok")
        self.assertRegex(r.stdout, r"python 3\.11 \(.*py311\): FAILED")
        self.assertEqual(len(re.findall(r"^== python 3\.9 \(", r.stdout, re.M)), 1, "one run per version")

    def test_pythons_needs_the_oldest_supported_version(self):
        import os
        b = self.fake_python("py311", "3.11")
        r = self.kit("test", "--pythons", env={"AGENT_KIT_TEST_DIR": self.suite(), "AGENT_KIT_PYTHONS": b})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("python 3.11", r.stdout)
        self.assertIn("no Python 3.9 interpreter was found", r.stdout)


if __name__ == "__main__":
    unittest.main()
