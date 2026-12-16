#!/usr/bin/env python3
"""Stand-in for the `codex` and `claude` CLIs in the kit's tests. Installed under both names in a temp bin dir.

Controlled by environment variables:
  FAKE_LOGGED_OUT=1   status commands report logged out
  FAKE_FAIL=1         verification calls fail with exit 1
  FAKE_REPORTS=DIR    DIR/round-N.json is the report returned in round N (N read from the prompt)
  FAKE_CAPTURE=DIR    copy of .verify-input/ saved as DIR/round-N/, plus DIR/round-N.env.json
  FAKE_WRITE_FILE=1   the verifier also writes tests/test_from_verifier.py in its working copy
  FAKE_NO_OUTPUT=1    codex exits 0 without writing its -o report
  FAKE_APPEND_LATIN1=PATH  the verifier appends a Latin-1 line to PATH in its working copy
  FAKE_WRITE_BINARY=PATH   the verifier writes a small binary file at PATH in its working copy
  FAKE_ENV_DUMP=FILE  a verification call writes its whole environment to FILE, as JSON
"""
import json
import os
import re
import shutil
import sys
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]

if name == "codex" and args[:2] == ["login", "status"]:
    if os.environ.get("FAKE_LOGGED_OUT"):
        print("Not logged in")
        sys.exit(1)
    print("Logged in using ChatGPT")
    sys.exit(0)
if name == "claude" and args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": not os.environ.get("FAKE_LOGGED_OUT")}))
    sys.exit(0)

prompt = sys.stdin.read() if not sys.stdin.isatty() else ""
if any("Reply with the single word OK" in a for a in args):
    print("OK")
    sys.exit(0)
if os.environ.get("FAKE_FAIL"):
    print(os.environ.get("FAKE_STDERR", "fake verifier failure"), file=sys.stderr)
    sys.exit(1)

workdir = Path(args[args.index("-C") + 1]) if "-C" in args else Path.cwd()
m = re.search(r"Round (\d+) of", prompt)
rnd = int(m.group(1)) if m else 0
report = json.loads((Path(os.environ["FAKE_REPORTS"]) / f"round-{rnd}.json").read_text())

if os.environ.get("FAKE_ENV_DUMP"):
    Path(os.environ["FAKE_ENV_DUMP"]).write_text(json.dumps(dict(os.environ)))
cap = os.environ.get("FAKE_CAPTURE")
if cap:
    dest = Path(cap) / f"round-{rnd}"
    shutil.copytree(workdir / ".verify-input", dest)
    (Path(cap) / f"round-{rnd}.env.json").write_text(json.dumps({
        "tool": name, "args": args, "has_api_key": "ANTHROPIC_API_KEY" in os.environ,
        "workdir": str(workdir), "files": sorted(str(p.relative_to(workdir)) for p in workdir.rglob("*")
                                                 if ".git" not in p.parts and p.is_file()),
        "symlinks": sorted(p.name for p in workdir.iterdir() if p.is_symlink()),
        "setup_ran": (workdir / "build" / "setup-ran").exists()}))
if os.environ.get("FAKE_WRITE_FILE"):
    (workdir / "tests").mkdir(exist_ok=True)
    (workdir / "tests" / "test_from_verifier.py").write_text("def test_written_by_verifier():\n    assert True\n")
if os.environ.get("FAKE_WRITE_BINARY"):
    (workdir / os.environ["FAKE_WRITE_BINARY"]).write_bytes(bytes(range(256)) * 4)
if os.environ.get("FAKE_APPEND_LATIN1"):
    with open(workdir / os.environ["FAKE_APPEND_LATIN1"], "ab") as f:
        f.write("maçã = 2\n".encode("latin-1"))

if name == "codex":
    if not os.environ.get("FAKE_NO_OUTPUT"):
        Path(args[args.index("-o") + 1]).write_text(json.dumps(report))
else:
    print(json.dumps({"type": "result", "is_error": False, "structured_output": report}))
sys.exit(int(os.environ.get("FAKE_EXIT_CODE", "0")))      # a report and then an error exit
