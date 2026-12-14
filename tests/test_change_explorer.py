"""change_explorer.py: facts from git, import graph, analysis validation, node marking and the rendered page."""
import json
import re
import unittest

from helpers import KIT, PROFILE, RepoCase

CE = KIT / "plugins" / "core" / "skills" / "change-explorer" / "scripts" / "change_explorer.py"


class Explorer(RepoCase):
    def setUp(self):
        super().setUp()
        # a small package: service imports app, a test imports service, an unrelated module
        self.git("checkout", "-q", "main")                     # the package exists before the branch's change
        self.write("pkg/__init__.py", "")
        self.write("pkg/service.py", "from app import pay\n\n\ndef checkout(t):\n    return pay(t, 10)\n")
        self.write("pkg/unrelated.py", "X = 1\n")
        self.write("tests/test_service.py", "from pkg.service import checkout\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "package")
        self.git("checkout", "-q", "feature/x")
        self.git("merge", "-q", "--no-edit", "main")
        self.write("app.py", (self.repo / "app.py").read_text() + "\n\ndef fee(total):\n    return total * 0.02\n")
        self.git("commit", "-q", "-am", "add fee")

    def test_non_utf8_text_and_accented_names_are_read(self):
        (self.repo / "notes.txt").write_bytes("café = 1\n".encode("latin-1"))
        self.write("café.py", "from app import fee\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "latin-1 and accents")
        paths = {f["path"] for f in self.facts()["files"]}
        self.assertIn("café.py", paths)
        self.assertIn("notes.txt", paths)
        self.assertTrue(all((self.repo / p).exists() for p in paths), paths)

    def ce(self, *args):
        return self.run_script(CE, *args)

    def facts(self, *args):
        r = self.ce("facts", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run = sorted((self.repo / ".agent-kit" / "runs").glob("explorer-*"))[-1]
        return json.loads((self.run / "facts.json").read_text())

    def analysis(self, **over):
        a = {"model": "m", "tool": "t", "summary": "Adds a fee.", "flows": [{"title": "Payment", "nodes": [
            {"id": "app", "label": "app", "role": "payment helpers", "kind": "module", "files": ["app.py"],
             "evidence": [{"file": "app.py", "line": 1}]},
            {"id": "svc", "label": "service", "role": "checkout", "kind": "service", "files": ["pkg/service.py"]},
            {"id": "x", "label": "unrelated", "role": "constants", "kind": "module", "files": ["pkg/unrelated.py"]},
            {"id": "db", "label": "ledger", "role": "store", "kind": "store", "review": True}],
            "edges": [{"from": "svc", "to": "app", "label": "calls"}]}],
             "risks": [{"priority": "P2", "title": "r", "why": "w", "evidence": [{"file": "app.py", "line": 2}]}],
             "checks": [{"what": "c", "how": "pytest", "where": "local"}]}
        a.update(over)
        (self.run / "analysis.json").write_text(json.dumps(a))
        return a

    def test_facts_cover_the_branch_with_imports_and_tests(self):
        f = self.facts()
        self.assertEqual(f["kind"], "branch")
        paths = {x["path"] for x in f["files"]}
        self.assertIn("app.py", paths)
        self.assertTrue(all("hunks" in x for x in f["files"]))
        near = {n["path"]: n for n in f["deps"]["nodes"]}
        self.assertTrue(near["app.py"]["changed"])
        self.assertIn("pkg/service.py", near)                  # imports app
        self.assertNotIn("pkg/unrelated.py", near)
        self.assertIn(["pkg/service.py", "app.py"], f["deps"]["edges"])
        self.assertNotIn(".agent-kit/runs", self.git("status", "--porcelain"))

    def test_a_file_name_with_the_rename_arrow_is_its_own_name(self):
        # the numstat text for a rename is "old => new", and " => " is legal in a file name: an added file called
        # "before => after.md" used to be reported as "after.md", modified
        self.write("before => after.md", "# Notes\n")
        self.write("docs/{old => new}/x.md", "braces too\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "odd names")
        by_path = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual(sorted(by_path), ["before => after.md", "docs/{old => new}/x.md"])
        self.assertEqual({f["status"] for f in by_path.values()}, {"A"})
        self.assertTrue(all((self.repo / p).exists() for p in by_path))

    def test_a_rename_keeps_both_names_and_its_status(self):
        self.git("mv", "pkg/unrelated.py", "pkg/renamed.py")
        self.write("pkg/sub/deep.py", "Y = 2\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "prepare")
        self.git("mv", "pkg/sub", "pkg/moved")                          # git writes this one as pkg/{sub => moved}/deep.py
        self.git("commit", "-q", "-m", "move a folder")
        one = self.facts("--commit", "HEAD")["files"]
        self.assertEqual([(f["path"], f["status"], f.get("old_path")) for f in one],
                         [("pkg/moved/deep.py", "R", "pkg/sub/deep.py")])
        both = {f["path"]: f for f in self.facts("--commit", "HEAD~1")["files"]}
        self.assertEqual((both["pkg/renamed.py"]["status"], both["pkg/renamed.py"]["old_path"]),
                         ("R", "pkg/unrelated.py"))
        self.assertEqual(both["pkg/sub/deep.py"]["status"], "A")
        self.assertNotIn("old_path", both["pkg/sub/deep.py"])

    def test_lines_that_look_like_patch_headers_stay_in_their_hunk(self):
        # an added line "++ Title" is "+++ Title" in the patch, a removed "-- old" is "--- old": both used to be taken
        # for file headers and dropped, so a file showed a count of changed lines and an empty hunk
        self.write("notes.md", "keep\n-- old\n@@ not a hunk\ndiff --git a/x b/x\nend\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "notes")
        self.write("notes.md", "keep\n++ Title\n@@ still not a hunk\ndiff --git a/y b/y\nend\n++ tail\n")
        self.write("plus.md", "++ Title\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "header-like lines")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual(sorted(files), ["notes.md", "plus.md"])
        for path, f in files.items():
            lines = [l for h in f["hunks"] for l in h["lines"]]
            self.assertEqual(len([l for l in lines if l.startswith("+")]), f["additions"], (path, lines))
            self.assertEqual(len([l for l in lines if l.startswith("-")]), f["deletions"], (path, lines))
            self.assertFalse(f["truncated"])
        notes = [l for h in files["notes.md"]["hunks"] for l in h["lines"]]
        for expected in ("+++ Title", "--- old", "+@@ still not a hunk", "-@@ not a hunk", "+diff --git a/y b/y",
                         "-diff --git a/x b/x", "+++ tail"):
            self.assertIn(expected, notes)
        self.assertEqual([l for h in files["plus.md"]["hunks"] for l in h["lines"]], ["+++ Title"])

    def test_no_newline_markers_binary_files_and_several_hunks_keep_their_place(self):
        body = "".join(f"line {n}\n" for n in range(40))
        self.write("long.txt", body)
        (self.repo / "tail.txt").write_bytes(b"one\ntwo")                    # no newline at the end
        (self.repo / "blob.bin").write_bytes(bytes(range(256)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base files")
        self.write("long.txt", body.replace("line 2\n", "++ two\n").replace("line 35\n", "-- thirty-five\n"))
        (self.repo / "tail.txt").write_bytes(b"one\n+++ two")
        (self.repo / "blob.bin").write_bytes(bytes(range(255, -1, -1)))
        self.git("commit", "-q", "-am", "edits")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual(sorted(files), ["blob.bin", "long.txt", "tail.txt"])
        self.assertTrue(files["blob.bin"]["binary"])
        self.assertEqual(files["blob.bin"]["hunks"], [])
        self.assertEqual(len(files["long.txt"]["hunks"]), 2)
        self.assertEqual([h["new"] for h in files["long.txt"]["hunks"]], [1, 33])
        self.assertIn("+++ two", files["long.txt"]["hunks"][0]["lines"])
        self.assertIn("+-- thirty-five", files["long.txt"]["hunks"][1]["lines"])
        tail = files["tail.txt"]["hunks"][0]["lines"]
        self.assertEqual(tail, [" one", "-two", "\\ No newline at end of file", "++++ two",
                                "\\ No newline at end of file"])

    def lines_of(self, f):
        return [l for h in f.get("hunks", []) for l in h["lines"]]

    def test_a_file_turned_into_a_link_does_not_shift_the_diffs_of_the_files_after_it(self):
        # git writes a type change as two patches (the file removed, the link added) and one line of numstat: taking
        # the patches by position gave every later file the diff of the one before it
        import os
        self.write("a_first.txt", "first\n")
        self.write("b_becomes_link.txt", "was a file\n")
        self.write("c_after.txt", "after: old\n")
        self.write("d_last.txt", "last: old\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "four files")
        (self.repo / "b_becomes_link.txt").unlink()
        os.symlink("a_first.txt", self.repo / "b_becomes_link.txt")
        self.write("c_after.txt", "after: new\n")
        self.write("d_last.txt", "last: new\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "type change in the middle")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual(sorted(files), ["b_becomes_link.txt", "c_after.txt", "d_last.txt"])
        self.assertEqual(files["b_becomes_link.txt"]["status"], "T")
        self.assertEqual(self.lines_of(files["b_becomes_link.txt"])[:2], ["-was a file", "+a_first.txt"])
        self.assertEqual(self.lines_of(files["c_after.txt"]), ["-after: old", "+after: new"])
        self.assertEqual(self.lines_of(files["d_last.txt"]), ["-last: old", "+last: new"])

    def test_a_line_is_what_git_ends_with_a_newline_and_nothing_else(self):
        # form feed, vertical tab, a lone carriage return, NEL, U+2028 and U+2029 are characters inside a line
        odd = ["page\x0cbreak", "unicode\u2028separator", "paragraph\u2029mark", "vertical\x0btab", "lone\rreturn",
               "nel\x85here", "group\x1dsep"]
        text = "".join(f"{x}\n" for x in odd) + "plain 1\nplain 2\nwindows\r\n"
        (self.repo / "odd.txt").write_bytes(text.encode())
        (self.repo / "zz_next.txt").write_bytes(b"next\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "odd line contents")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        got = self.lines_of(files["odd.txt"])
        self.assertEqual(len(got), files["odd.txt"]["additions"], got)
        self.assertEqual(got, ["+" + x for x in odd] + ["+plain 1", "+plain 2", "+windows\r"])
        self.assertEqual(self.lines_of(files["zz_next.txt"]), ["+next"])

    def test_a_copy_is_a_copy_with_the_name_it_came_from(self):
        self.write("pkg/big.py", "".join(f"V{n} = {n}\n" for n in range(30)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a module")
        self.write("pkg/big_copy.py", (self.repo / "pkg/big.py").read_text() + "EXTRA = 1\n")
        self.write("pkg/big.py", (self.repo / "pkg/big.py").read_text() + "MORE = 2\n")      # the source changes too
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "copy and edit")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual((files["pkg/big_copy.py"]["status"], files["pkg/big_copy.py"].get("old_path")),
                         ("C", "pkg/big.py"))
        self.assertEqual([l for l in self.lines_of(files["pkg/big_copy.py"]) if l[:1] in "+-"], ["+EXTRA = 1"])
        self.assertEqual([l for l in self.lines_of(files["pkg/big.py"]) if l[:1] in "+-"], ["+MORE = 2"])

    def test_a_renamed_and_edited_file_shows_only_its_own_edit(self):
        self.write("pkg/long.py", "".join(f"W{n} = {n}\n" for n in range(30)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a module")
        self.git("mv", "pkg/long.py", "pkg/longer name.py")
        self.write("pkg/longer name.py", (self.repo / "pkg/longer name.py").read_text().replace("W3 = 3", "W3 = 33"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "rename and edit")
        (f,) = self.facts("--commit", "HEAD")["files"]
        self.assertEqual((f["path"], f["status"], f["old_path"]), ("pkg/longer name.py", "R", "pkg/long.py"))
        self.assertEqual([l for l in self.lines_of(f) if l[:1] in "+-"], ["-W3 = 3", "+W3 = 33"])

    def test_names_subjects_and_line_counts_break_at_newlines_only(self):
        self.write("pkg/odd\u2028name.py", "from app import pay\n")
        self.write("pages.txt", "one\x0cstill one\ntwo\u2028still two\n")           # two lines
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "subject with a form\x0cfeed and a separator\u2028inside")
        f = self.facts("--commit", "HEAD")
        self.assertEqual(sorted(x["path"] for x in f["files"]), ["pages.txt", "pkg/odd\u2028name.py"])
        self.assertEqual([sorted(c) for c in f["commits"]], [["author", "date", "sha", "subject"]])
        self.assertIn("feed and a separator", f["commits"][0]["subject"])
        self.assertIn("pkg/odd\u2028name.py", {n["path"] for n in f["deps"]["nodes"]})
        cite = lambda line: self.analysis(flows=[{"title": "Pages", "nodes": [
            {"id": "p", "label": "pages", "role": "text", "kind": "module", "files": ["pages.txt"],
             "evidence": [{"file": "pages.txt", "line": line}]}], "edges": []}],
            risks=[], checks=[{"what": "c", "how": "read", "where": "local"}])
        cite(2)
        self.assertEqual(self.ce("render").returncode, 0)
        cite(3)                                                # the file has two lines, whatever is inside them
        r = self.ce("render")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("pages.txt", r.stderr)

    def test_a_file_replaced_by_a_folder_and_back_keeps_each_diff_with_its_file(self):
        # the path of the old file is also the folder of the new ones: asked by path, git gave the parent the
        # patches of its children as well
        self.write("node", "was a file\n")
        self.write("tree/a.txt", "a: old\n")
        self.write("tree/b.txt", "b: old\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a file and a folder")
        (self.repo / "node").unlink()
        self.write("node/a.txt", "child a\n")
        self.write("node/b.txt", "child b\n")
        import shutil
        shutil.rmtree(self.repo / "tree")
        self.write("tree", "now a file\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "swap kinds")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        expected = {"node": ["-was a file"], "node/a.txt": ["+child a"], "node/b.txt": ["+child b"],
                    "tree": ["+now a file"], "tree/a.txt": ["-a: old"], "tree/b.txt": ["-b: old"]}
        self.assertEqual({p: self.lines_of(f) for p, f in files.items()}, expected)

    def test_names_with_pattern_characters_are_taken_literally(self):
        for name in ("weird.txt", "we[i]rd*.txt", "we?rd.txt", ":(top)x.txt", "dir*/x.txt", "dirA/x.txt"):
            self.write(name, f"{name}\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "pattern characters")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual({p: self.lines_of(f) for p, f in files.items()}, {p: ["+" + p] for p in files})
        self.assertEqual(len(files), 6)

    def submodule(self):
        import subprocess
        other = self.tmp / "library"
        other.mkdir()
        run = lambda *a, cwd=other: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True)
        run("init", "-q", "-b", "main")
        for n in (1, 2):
            (other / "lib.txt").write_text(f"v{n}\n")
            run("add", "-A")
            run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", f"v{n}")
        first, second = run("rev-parse", "HEAD~1").stdout.strip(), run("rev-parse", "HEAD").stdout.strip()
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "vendor/lib")
        run("checkout", "-q", first, cwd=self.repo / "vendor" / "lib")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "add a submodule")
        return first, second

    def test_a_renamed_submodule_does_not_stop_the_report(self):
        import subprocess
        first, second = self.submodule()
        self.git("mv", "vendor/lib", "vendor/library")
        self.git("commit", "-q", "-m", "rename the submodule")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        moved = files["vendor/library"]
        self.assertEqual((moved["status"], moved["old_path"], self.lines_of(moved)), ("R", "vendor/lib", []))
        subprocess.run(["git", "checkout", "-q", second], cwd=self.repo / "vendor" / "library", check=True)
        self.git("mv", "vendor/library", "vendor/lib2")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "then rename it again and move its commit")    # sorts after the first run
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        # git pairs a renamed submodule only when its commit is the same: this one is a removal and an addition
        self.assertEqual({p: (f["status"], self.lines_of(f)) for p, f in files.items() if p.startswith("vendor/")},
                         {"vendor/library": ("D", [f"-Subproject commit {first}"]),
                          "vendor/lib2": ("A", [f"+Subproject commit {second}"])})

    def test_a_submodule_replaced_by_a_folder_and_back_keeps_each_diff_with_its_file(self):
        # the submodule's path is the folder of the new files: without a filter the submodule's entry took the
        # patches of every file below it, and the files (and whatever came after them) were left with none
        import shutil
        first, second = self.submodule()
        self.write("zz_unrelated.txt", "before\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "an unrelated file")
        self.git("rm", "-q", "--cached", "vendor/lib")
        shutil.rmtree(self.repo / "vendor" / "lib")
        for n in range(3):
            self.write(f"vendor/lib/f{n}.txt", f"plain file {n}\n")
        self.write("zz_unrelated.txt", "after\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "submodule becomes a folder")
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"] if f["path"] != ".gitmodules"}
        expected = {"vendor/lib": ("D", [f"-Subproject commit {first}"]),
                    **{f"vendor/lib/f{n}.txt": ("A", [f"+plain file {n}"]) for n in range(3)},
                    "zz_unrelated.txt": ("M", ["-before", "+after"])}
        self.assertEqual({p: (f["status"], self.lines_of(f)) for p, f in files.items()}, expected)
        # and back: the folder's files go, a submodule takes the path
        self.git("rm", "-q", "-r", "vendor/lib")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", "--force", str(self.tmp / "library"),
                 "vendor/lib")
        self.write("zz_unrelated.txt", "later\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "the folder becomes a submodule again")        # sorts after the first run
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"] if f["path"] != ".gitmodules"}
        pinned = self.git("rev-parse", "HEAD:vendor/lib").strip()       # whichever commit the re-added submodule is at
        expected = {"vendor/lib": ("A", [f"+Subproject commit {pinned}"]),
                    **{f"vendor/lib/f{n}.txt": ("D", [f"-plain file {n}"]) for n in range(3)},
                    "zz_unrelated.txt": ("M", ["-after", "+later"])}
        self.assertEqual({p: (f["status"], self.lines_of(f)) for p, f in files.items()}, expected)

    def test_a_submodule_that_only_moves_its_commit_shows_the_two_commits(self):
        import subprocess
        first, second = self.submodule()
        added = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual(self.lines_of(added["vendor/lib"]), [f"+Subproject commit {first}"])
        subprocess.run(["git", "checkout", "-q", second], cwd=self.repo / "vendor" / "lib", check=True)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "bump the submodule")                         # sorts after the first run
        files = {f["path"]: f for f in self.facts("--commit", "HEAD")["files"]}
        self.assertEqual(self.lines_of(files["vendor/lib"]),
                         [f"-Subproject commit {first}", f"+Subproject commit {second}"])

    def test_single_commit(self):
        f = self.facts("--commit", "HEAD")
        self.assertEqual(f["kind"], "commit")
        self.assertEqual(f["title"], "add fee")
        self.assertEqual([x["path"] for x in f["files"]], ["app.py"])

    def test_render_marks_nodes_from_facts_and_embeds_safely(self):
        self.facts()
        self.analysis(summary="Adds a fee. </script><script>alert(1)</script>")
        r = self.ce("render")
        self.assertEqual(r.returncode, 0, r.stderr)
        page = (self.run / "report.html").read_text()
        self.assertNotIn("</script><script>alert", page)
        data = json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S).group(1))
        status = {n["id"]: n["status"] for n in data["analysis"]["flows"][0]["nodes"]}
        self.assertEqual(status, {"app": "changed", "svc": "impacted", "x": "context", "db": "review"})
        self.assertNotRegex(page, r"""(src|href)=["']https?://""")   # nothing loaded from the network

    def test_bad_citations_and_fields_are_rejected(self):
        self.facts()
        self.analysis(flows=[{"title": "F", "nodes": [
            {"id": "a", "label": "a", "role": "r", "kind": "spaceship", "files": ["nope.py"],
             "evidence": [{"file": "app.py", "line": 999}, {"file": "ghost.py", "line": 1}]}],
            "edges": [{"from": "a", "to": "b"}]}],
            risks=[{"priority": "P9", "title": "t"}], checks=[{"what": "w", "how": "h", "where": "mars"}])
        r = self.ce("render")
        self.assertEqual(r.returncode, 2)
        for text in ("kind", "nope.py", "line 999", "ghost.py", "from/to", "P9", "mars"):
            self.assertIn(text, r.stderr)

    def test_malformed_analysis_is_rejected_not_crashed(self):
        self.facts()
        cases = [({"summary": None}, "`summary`: required text"),
                 ({"flows": [{"title": "F"}]}, "flows[0].nodes: at least one node"),
                 ({"flows": ["not an object"]}, "flows[0]: must be an object"),
                 ({"risks": "none"}, "`risks`: a list of objects"),
                 ({"flows": [{"title": "F", "nodes": [{"id": ["x"], "label": "a", "role": "r", "kind": "module"}]}]},
                  "flows[0].nodes[0].id: must be text"),
                 ({"flows": [{"title": "F", "nodes": [{"id": "a", "label": "a", "role": "r", "kind": "module",
                                                       "files": [["app.py"]]}], "edges": ["a->b"]}]},
                  "flows[0].edges[0]: must be an object"),
                 ({"risks": [{"priority": "P2", "title": "t", "evidence": "app.py:1"}]},
                  "risks[0].evidence: must be a list")]
        for over, text in cases:
            with self.subTest(over=over):
                self.analysis(**over)
                r = self.ce("render")
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn(text, r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_an_analysis_that_is_not_an_object_is_rejected(self):
        self.facts()
        (self.run / "analysis.json").write_text("[]")
        r = self.ce("render")
        self.assertEqual(r.returncode, 2)
        self.assertIn("must be a JSON object", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_the_base_follows_the_head_being_explored(self):
        self.git("checkout", "-q", "main")
        data = self.facts("--head", "feature/x")
        self.assertIn("app.py", [f["path"] for f in data["files"]])
        self.git("checkout", "-q", "feature/x")
        self.replace_base_profile(None)                                   # nothing on main decides the base
        self.git("tag", "self-alias")
        self.write(".agent-kit/project.md", PROFILE.replace("base_branch: main", "base_branch: self-alias"))
        self.git("add", ".agent-kit/project.md")
        self.git("commit", "-q", "-m", "the branch names itself through a tag")
        self.git("tag", "-f", "self-alias")
        r = self.ce("facts")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ignoring base_branch", r.stderr)

    def test_nothing_to_explore(self):
        self.git("checkout", "-q", "main")
        r = self.ce("facts")
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
