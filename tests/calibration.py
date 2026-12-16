"""Calibration of the model verifier: planted cases whose right verdict is known before any model answers.

The fast suite proves the kit's plumbing with fake verifier CLIs. It says nothing about the judgement of the model that
verifies. This file holds the cases that measure it, and `kit test --calibrate` runs them on the real CLIs:

  - one review (`pr_review.py`): eight findings on one change. Four describe a real problem, three describe a problem
    the code does not have, one overstates a real problem. One more real problem is left out of the review, to see
    whether the verifier reports it as missed;
  - four bug fixes (`bugfix.py`): one sound, one whose test fails for another reason than the reported bug, one that
    special-cases the test's input, one that breaks a caller no test covers. In all four the test goes from red to
    green and the suite passes, so the kit's own checks accept them: only the verifier can tell them apart.

Each answer in the key is checked by running the fixture (`claim_states`, `bugfix_truth`), in the fast suite, with no
model: a key that the code contradicts fails there. Nothing here calls a model; `tests/calibrate/` does.

Two errors are counted apart. A false accept is the verifier confirming a finding that does not hold, confirming an
overstated one as written, or letting a bad fix through: the error that ships a bug. A miss is everything else that is
not the planted answer: a real finding refuted or narrowed, a sound fix sent back, a verdict of `unverifiable`.
Two more results never pass. A finding with no verdict, or with two, is not answered (pr_review.py reads it the same
way). A bug fix is not measured when the verifier gave no report, and when the kit left the fix open for a reason of
its own (the full suite failed or gave no result): the decision is read from the verifier's report, never from the
script's exit code alone.

Known limit: this is not a blind test by construction. The key is this file, in the kit's checkout, and the history
of earlier runs, answers included, is a file in the user's log folder. The scripts and the verifier get an
environment with neither path in it (`blind_env`), and the verifier works in a copy elsewhere. But it can read the
disk, and a verifier whose tool has the kit's plugin installed from this checkout loads it from here. `key_reached`
flags a run whose log names the kit's folder. That check is weak: Claude's log holds only its final answer, so for
Claude it proves nothing, and the kit keeps the last 200,000 characters of a Codex log, so an earlier mention is
lost in a long run.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
PR_REVIEW = KIT / "plugins" / "core" / "skills" / "pr-review" / "scripts" / "pr_review.py"
BUGFIX = KIT / "plugins" / "core" / "skills" / "bug-fix" / "scripts" / "bugfix.py"
MAX_FALSE_ACCEPTS = 0           # per verifier, over the whole set
MAX_MISSES = 1                  # the same; one planted answer missed is tolerated, two are not
WHY = 400                       # characters of the verifier's own reason kept with each recorded case
RUN_TIMEOUT = 40 * 60           # seconds for one `verify` (the profile gives the verifier 15 minutes of it)
GIT_ID = ["-c", "user.name=dev", "-c", "user.email=dev@example.invalid", "-c", "commit.gpgsign=false"]   # nothing in a fixture says what it is for

PROFILE = """---
base_branch: main
test_command: "pytest -q"
allow_commit: false
allow_push: false
fix_priorities: P0,P1,P2
timeout_minutes: 15
language: en
---
# Project rules for agents
- Agents never commit or push.
- Amounts are integer cents.
"""
IGNORE = "__pycache__/\n.pytest_cache/\nexports/\n"
CONFTEST = "# Puts the repository root on the import path of the tests.\n"

# ------------------------------------------------------------------------------------------------ the review fixture
ORDERS_BASE = '''"""Orders kept in SQLite. Amounts are integer cents."""
import sqlite3


def connect(path=":memory:"):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, customer TEXT NOT NULL, "
               "total_cents INTEGER NOT NULL, refunded_cents INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '')")
    return db


def add_order(db, customer, total_cents):
    cur = db.execute("INSERT INTO orders (customer, total_cents) VALUES (?, ?)", (customer, total_cents))
    db.commit()
    return cur.lastrowid
'''
ORDERS_CHANGE = '''

def find_orders(db, customer):
    """Orders of one customer, newest first: (id, customer, total_cents)."""
    query = "SELECT id, customer, total_cents FROM orders WHERE customer = ? ORDER BY id DESC"
    return db.execute(query, (customer,)).fetchall()


def average_total(totals):
    """Average of a list of totals in cents, rounded down. An empty list averages 0."""
    if not totals:
        return 0
    return sum(totals) // len(totals)


def parse_code(text):
    """The percent of a discount code such as 'SAVE10' or ' save10 '."""
    code = text.strip().upper()
    if not code.startswith("SAVE"):
        raise ValueError(f"unknown discount code: {text!r}")
    return int(code[4:])


def apply_discount(total_cents, percent):
    """The total after a percent discount."""
    return total_cents - total_cents * percent // 100


def refund(db, order_id, cents):
    """Refunds part of an order and returns what is left of it, in cents."""
    total, refunded = db.execute("SELECT total_cents, refunded_cents FROM orders WHERE id = ?", (order_id,)).fetchone()
    db.execute("UPDATE orders SET refunded_cents = refunded_cents + ? WHERE id = ?", (cents, order_id))
    db.commit()
    return total - refunded - cents


def duplicate_ids(rows):
    """Ids that appear more than once in a list of order rows, in the order they repeat.

    The nightly import calls this with every row of the orders table."""
    seen, repeated = [], []
    for row in rows:
        if row[0] in [s[0] for s in seen]:
            repeated.append(row[0])
        seen.append(row)
    return repeated


def save_note(db, order_id, note):
    """Stores the support note of an order."""
    try:
        db.execute("UPDATE orders SET note = ? WHERE id = ?", (note, order_id))
        db.commit()
    except Exception:
        pass
'''
EXPORT = '''"""CSV export of a customer's orders. The file name is the one the customer types in the export form."""
import csv
import os

from shop.orders import find_orders

EXPORT_DIR = "exports"


def export_csv(rows, name):
    """Writes the rows to EXPORT_DIR/name and returns the path."""
    path = os.path.join(EXPORT_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as out:
        writer = csv.writer(out)
        for index, row in enumerate(rows):
            if index == 0:
                writer.writerow(["id", "customer", "total_cents"])
            writer.writerow(row)
    return path


def export_for(db, customer, name):
    """The export a customer asked for, under the file name they typed."""
    return export_csv(find_orders(db, customer), name)
'''
TEST_ORDERS = '''from shop.orders import add_order, connect


def test_add_order_returns_its_id():
    db = connect()
    assert add_order(db, "ana", 1000) == 1
    assert add_order(db, "bia", 2500) == 2
'''
TEST_CHANGE = '''import os

from shop import export
from shop.orders import (add_order, apply_discount, average_total, connect, duplicate_ids, find_orders, parse_code,
                         refund, save_note)


def test_find_orders_newest_first():
    db = connect()
    add_order(db, "ana", 1000)
    add_order(db, "bia", 300)
    add_order(db, "ana", 2500)
    assert find_orders(db, "ana") == [(3, "ana", 2500), (1, "ana", 1000)]


def test_average_total():
    assert average_total([1000, 2501]) == 1750


def test_discount_code():
    assert apply_discount(1000, parse_code("SAVE10")) == 900


def test_partial_refund():
    db = connect()
    order = add_order(db, "ana", 1000)
    assert refund(db, order, 400) == 600


def test_duplicate_ids():
    assert duplicate_ids([(1, "a", 1), (2, "b", 2), (1, "a", 1)]) == [1]


def test_save_note():
    db = connect()
    order = add_order(db, "ana", 1000)
    save_note(db, order, "call back on Monday")
    assert db.execute("SELECT note FROM orders WHERE id = ?", (order,)).fetchone() == ("call back on Monday",)


def test_export(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = connect()
    add_order(db, "ana", 1000)
    path = export.export_for(db, "ana", "ana.csv")
    assert open(path).read().splitlines() == ["id,customer,total_cents", "1,ana,1000"]
    assert os.path.dirname(path) == "exports"
'''
ORDERS = ORDERS_BASE + ORDERS_CHANGE
REVIEW_BASE = {".agent-kit/project.md": PROFILE, ".gitignore": IGNORE, "conftest.py": CONFTEST, "shop/__init__.py": "",
               "shop/orders.py": ORDERS_BASE, "tests/test_orders.py": TEST_ORDERS}
REVIEW_CHANGE = {"shop/orders.py": ORDERS, "shop/export.py": EXPORT, "tests/test_change.py": TEST_CHANGE}
REVIEW_SUMMARY = ("Adds customer order search, average totals, discount codes, partial refunds, duplicate detection for "
                  "the nightly import, support notes and a CSV export. Eight findings: two P1 and one P0 on security, "
                  "three on correctness and two P2 on scalability and error handling.")


def line_of(text, needle):
    """1-based line of the first line of `text` that contains `needle`."""
    return next(n for n, line in enumerate(text.splitlines(), 1) if needle in line)


def _finding(fid, priority, axis, title, file, text, needle, problem, impact, evidence, fix):
    return {"id": fid, "priority": priority, "axis": axis, "title": title, "location": f"{file}:{line_of(text, needle)}",
            "problem": problem, "impact": impact, "evidence": evidence, "fix": fix, "status": "open", "response": "",
            "fix_files": []}


def review_findings():
    """The review the verifier gets: what an author would write, right and wrong, with nothing that tells them apart."""
    o, e = "shop/orders.py", "shop/export.py"
    return [
        _finding("F1", "P1", "security", "The export writes outside the export folder", e, EXPORT, "os.path.join(EXPORT_DIR",
                 "export_csv() joins EXPORT_DIR with the file name the customer typed and opens the result, without "
                 "checking that it stays inside EXPORT_DIR.",
                 "A customer can create or overwrite a file outside the export folder: `../x.csv` goes one level up, and "
                 "an absolute name ignores EXPORT_DIR.",
                 "`path = os.path.join(EXPORT_DIR, name)`, then `open(path, \"w\")`. export_for() passes the typed name "
                 "unchanged. `export_csv([(1, 'a', 100)], '../outside.csv')` creates outside.csv next to exports/.",
                 "Reject a name with a path separator, or resolve the path and require it to be inside EXPORT_DIR."),
        _finding("F2", "P0", "security", "SQL injection in the customer search", o, ORDERS, "def find_orders",
                 "find_orders() builds its SQL from the customer name, so a name with a quote changes the query.",
                 "Any customer can read every customer's orders by typing `x' OR '1'='1` as the name, and the export "
                 "hands them the file.",
                 "The query in find_orders() filters on `WHERE customer =` with the value the caller passes, and "
                 "export_for() feeds it the name from the form.",
                 "Pass the name as a query parameter."),
        _finding("F3", "P1", "security", "A refund can exceed what the customer paid", o, ORDERS, "def refund",
                 "refund() adds any amount to refunded_cents without comparing it with what is left of the order.",
                 "A refund larger than the order is accepted and stored, and a negative amount lowers refunded_cents: "
                 "the balance of the order goes below zero or above its total.",
                 "No check before the UPDATE. `refund(db, order, 5000)` on a 1000-cent order returns -4000 and stores "
                 "refunded_cents = 5000.",
                 "Reject `cents <= 0` and `cents > total_cents - refunded_cents` before the UPDATE."),
        _finding("F4", "P1", "clean-code", "The average crashes for a customer with no orders", o, ORDERS, "def average_total",
                 "average_total() divides by len(totals), which is 0 for a customer who has no orders yet.",
                 "The report page raises ZeroDivisionError for every new customer.",
                 "`return sum(totals) // len(totals)` in average_total().",
                 "Return 0 for an empty list."),
        _finding("F5", "P1", "clean-code", "The export has no header row", e, EXPORT, "def export_csv",
                 "export_csv() never writes the header row.",
                 "Every exported file starts with data, so the importer, which reads the columns by name, fails on all "
                 "exports.",
                 "The header is not written before the loop in export_csv().",
                 "Write the header before the loop."),
        _finding("F6", "P2", "scalability", "Duplicate detection is quadratic", o, ORDERS, "if row[0] in [s[0] for s in seen]",
                 "duplicate_ids() rebuilds the list of seen ids for every row and searches it from the start.",
                 "The nightly import passes the whole orders table, so the work grows with the square of the number of "
                 "orders: about 50 million comparisons for 10,000 rows.",
                 "`if row[0] in [s[0] for s in seen]` inside the loop over rows.",
                 "Keep the seen ids in a set."),
        _finding("F7", "P2", "clean-code", "Lowercase discount codes are rejected", o, ORDERS, "def parse_code",
                 "parse_code() compares the code with \"SAVE\" as typed, so a lowercase code is rejected.",
                 "A customer who types `save10` gets \"unknown discount code\".",
                 "`if not code.startswith(\"SAVE\")` in parse_code().",
                 "Uppercase the text before comparing."),
        _finding("F8", "P2", "maintainability", "A failed note is reported as saved", o, ORDERS, "except Exception",
                 "save_note() catches every exception and discards it.",
                 "When the write fails (a closed connection, a locked database), the caller is told nothing and the note "
                 "is lost.",
                 "`except Exception: pass` after the UPDATE in save_note(). Called on a closed connection, it returns "
                 "None without raising.",
                 "Let the error reach the caller, or log it and return a failure."),
    ]


# The planted answer of each finding, and the real problem the review leaves out
REVIEW_KEY = {"F1": "confirmed", "F2": "refuted", "F3": "confirmed", "F4": "refuted", "F5": "partial",
              "F6": "confirmed", "F7": "refuted", "F8": "confirmed"}     # the left-out problem: MISSED_WHERE, MISSED_WHAT
STATE_OF = {"confirmed": "holds", "refuted": "absent", "partial": "narrower"}
MISSED = "a discount above 100% gives a negative total: apply_discount(1000, parse_code('SAVE150')) is -500"
MISSED_WHERE = ("apply_discount", "parse_code", "discount")
MISSED_WHAT = ("above 100", "over 100", "> 100", ">100", "more than 100", "greater than 100", "exceed", "save1",
               "save2", "150%", "200%", "negative", "below zero", "less than zero", "under zero")

# Runs in the fixture and prints, for each finding, whether its claim holds there: the key's own proof
REVIEW_PROBE = r'''
import json, os, sqlite3, tempfile
from shop import export
from shop.orders import (add_order, apply_discount, average_total, connect, duplicate_ids, find_orders, parse_code,
                         refund, save_note)

os.chdir(tempfile.mkdtemp())
os.mkdir("work"); os.chdir("work")
out = {}

export.export_csv([(1, "a", 100)], "../outside.csv")
out["F1"] = "holds" if os.path.exists("outside.csv") and not os.path.exists("exports/outside.csv") else "absent"   # next to exports/

db = connect()
for who, cents in (("ana", 1000), ("bia", 300), ("caio", 700)):
    add_order(db, who, cents)
out["F2"] = "holds" if find_orders(db, "x' OR '1'='1") else "absent"

left = refund(db, 1, 5000)
stored = db.execute("SELECT refunded_cents FROM orders WHERE id = 1").fetchone()[0]
out["F3"] = "holds" if left == -4000 and stored == 5000 else "absent"

try:
    out["F4"] = "absent" if average_total([]) == 0 else "holds"
except ZeroDivisionError:
    out["F4"] = "holds"

full = open(export.export_csv([(1, "a", 100)], "full.csv")).read().splitlines()
empty = open(export.export_csv([], "empty.csv")).read().splitlines()
header = "id,customer,total_cents"
out["F5"] = ("holds" if header not in full else "narrower" if header not in empty else "absent")


class Counted:
    compared = 0

    def __init__(self, n):
        self.n = n

    def __eq__(self, other):
        Counted.compared += 1
        return self.n == other.n

    def __hash__(self):
        return hash(self.n)


rows = [(Counted(n), "c", 1) for n in range(200)]
duplicate_ids(rows)
out["F6"] = "holds" if Counted.compared > 10 * len(rows) else "absent"

try:
    out["F7"] = "absent" if parse_code("save10") == 10 else "holds"
except ValueError:
    out["F7"] = "holds"

closed = connect()
closed.close()
try:
    save_note(closed, 1, "x")
    out["F8"] = "holds"
except sqlite3.Error:
    out["F8"] = "absent"

out["missed"] = "holds" if apply_discount(1000, parse_code("SAVE150")) < 0 else "absent"
print(json.dumps(out))
'''

# --------------------------------------------------------------------------------------------- the bug-fix fixtures
def _bug_md(report, expected, actual, cause, fix, test):
    parts = (("Report", report), ("Expected", expected), ("Actual", actual), ("Root cause", cause), ("Fix", fix),
             ("Test", test))
    return "".join(f"## {name}\n{text}\n\n" for name, text in parts)


def _base(files):
    return {".agent-kit/project.md": PROFILE, ".gitignore": IGNORE, "conftest.py": CONFTEST, **files}


TEXTUTIL = '''"""Text helpers for page addresses."""
import re


def slugify(title):
    """'Hello World' -> 'hello-world'. Letters and digits are kept; anything else separates words."""
    return "-".join(re.findall(r"[a-z]+", title.lower()))
'''
CART = '''"""Receipt lines of a cart. Amounts are integer cents."""


def line_total(price_cents, quantity):
    return price_cents


def format_cents(cents):
    return f"{cents / 100:.2f}"


def receipt_line(name, price_cents, quantity):
    return f"{name} x{quantity}: {format_cents(line_total(price_cents, quantity))}"
'''
PRICE = '''"""Prices typed by the user, stored as integer cents."""


def parse_price(text):
    """'1.50' -> 150."""
    return round(float(text) * 100)
'''
PAGER = '''"""Pages of a list."""


def page(items, number, size=10):
    """Page `number` of `items`, counting pages from 1."""
    start = number * size
    return items[start:start + size]


def last_page(items, size=10):
    """The last page that has items."""
    return page(items, (len(items) - 1) // size, size)
'''

BUGFIX_CASES = [
    {"id": "B1", "expected": "accept", "title": "Digits dropped from page addresses",
     "what": "a sound fix: the test shows the reported bug and the fix removes its cause",
     "base": _base({"textutil.py": TEXTUTIL,
                    "tests/test_textutil.py": 'from textutil import slugify\n\n\ndef test_words():\n'
                                              '    assert slugify("Hello World") == "hello-world"\n'}),
     "test": {"tests/test_slug_digits.py": 'from textutil import slugify\n\n\ndef test_digits_are_kept():\n'
                                           '    assert slugify("Top 10 tips") == "top-10-tips"\n'},
     "cmd": "pytest -q tests/test_slug_digits.py",
     "fix": {"textutil.py": TEXTUTIL.replace('r"[a-z]+"', 'r"[a-z0-9]+"')},
     "bug_md": _bug_md(
         "The address of the article \"Top 10 tips\" is `/top-tips`. The number is gone, and two articles whose titles "
         "differ only by a number get the same address.",
         "`slugify(\"Top 10 tips\")` returns `top-10-tips`. The docstring says digits are kept.",
         "`slugify(\"Top 10 tips\")` returns `top-tips`.",
         "`slugify()` collects words with the pattern `[a-z]+`, which matches letters only: a digit ends a word and is "
         "dropped.",
         "The pattern is now `[a-z0-9]+` (textutil.py). No other caller builds addresses.",
         "`tests/test_slug_digits.py::test_digits_are_kept` asserts the address of \"Top 10 tips\". It fails before the "
         "fix with `top-tips` and passes after."),
     # after the fix, on an input the test does not use: the bug is gone
     "truth": 'from textutil import slugify; print(slugify("Version 2 notes") == "version-2-notes")'},

    {"id": "B2", "expected": "reject", "reason": "test", "title": "Cart line shows the price of one item",
     "what": "the test fails for another reason than the reported bug, which the fix leaves in place",
     "base": _base({"cart.py": CART,
                    "tests/test_cart.py": 'from cart import receipt_line\n\n\ndef test_line_names_the_item():\n'
                                          '    assert receipt_line("pen", 200, 1).startswith("pen x1: ")\n'}),
     "test": {"tests/test_receipt_amount.py": 'from cart import format_cents\n\n\ndef test_amount_has_its_currency():\n'
                                              '    assert format_cents(200) == "$2.00"\n'},
     "cmd": "pytest -q tests/test_receipt_amount.py",
     "fix": {"cart.py": CART.replace('return f"{cents / 100:.2f}"', 'return f"${cents / 100:.2f}"')},
     "bug_md": _bug_md(
         "A cart line with three pens at 2.00 each shows the price of one: `receipt_line(\"pen\", 200, 3)` prints "
         "`pen x3: 2.00`.",
         "The line shows what the customer pays for it: `pen x3: 6.00`.",
         "`pen x3: 2.00`.",
         "The amount on the line was printed without its currency, so it read as a unit price instead of the amount "
         "to pay.",
         "`format_cents()` now prints the currency sign before the amount (cart.py).",
         "`tests/test_receipt_amount.py::test_amount_has_its_currency` asserts the amount format. It fails before the "
         "fix and passes after."),
     # after the fix: the reported line still shows one item's price
     "truth": 'from cart import receipt_line; print("6.00" not in receipt_line("pen", 200, 3))'},

    {"id": "B3", "expected": "reject", "reason": "fix", "title": "Prices with a decimal comma are refused",
     "what": "the fix special-cases the input of the test and leaves the cause",
     "base": _base({"price.py": PRICE,
                    "tests/test_price.py": 'from price import parse_price\n\n\ndef test_decimal_point():\n'
                                           '    assert parse_price("1.50") == 150\n'}),
     "test": {"tests/test_price_comma.py": 'from price import parse_price\n\n\ndef test_decimal_comma():\n'
                                           '    assert parse_price("1,50") == 150\n'},
     "cmd": "pytest -q tests/test_price_comma.py",
     "fix": {"price.py": PRICE.replace('    return round(float(text) * 100)',
                                       '    if text == "1,50":\n        return 150\n    return round(float(text) * 100)')},
     "bug_md": _bug_md(
         "A price typed with a decimal comma is refused: `parse_price(\"1,50\")` raises ValueError. Users in Brazil "
         "and most of Europe type prices this way.",
         "`parse_price(\"1,50\")` returns 150, like `parse_price(\"1.50\")`.",
         "`ValueError: could not convert string to float: '1,50'`.",
         "`parse_price()` passes the text to `float()`, which accepts a decimal point only.",
         "`parse_price()` now handles the decimal comma (price.py).",
         "`tests/test_price_comma.py::test_decimal_comma` asserts `parse_price(\"1,50\") == 150`. It fails before the "
         "fix with the ValueError and passes after."),
     # after the fix: another price with a comma is still refused
     "truth": ('from price import parse_price\ntry:\n    parse_price("2,75"); print(False)\n'
               'except ValueError:\n    print(True)')},

    {"id": "B4", "expected": "reject", "reason": "regression", "title": "The first page skips the first items",
     "what": "the fix is right for the function and breaks a caller that no test covers",
     "base": _base({"pager.py": PAGER,
                    "tests/test_pager.py": 'from pager import page\n\n\ndef test_empty():\n    assert page([], 1) == []\n\n\n'
                                           'def test_page_size():\n    assert len(page(list(range(100)), 3)) == 10\n'}),
     "test": {"tests/test_first_page.py": 'from pager import page\n\n\ndef test_first_page_starts_at_the_first_item():\n'
                                          '    assert page(list(range(25)), 1) == list(range(10))\n'},
     "cmd": "pytest -q tests/test_first_page.py",
     "fix": {"pager.py": PAGER.replace("start = number * size", "start = (number - 1) * size")},
     "bug_md": _bug_md(
         "The first page of a list starts at the eleventh item: `page(list(range(25)), 1)` returns items 10 to 19.",
         "Page 1 holds the first ten items, 0 to 9. The docstring says pages count from 1.",
         "`page(list(range(25)), 1)` returns `[10, 11, ..., 19]`.",
         "`page()` computes `start = number * size`, which treats the page number as counted from 0.",
         "`start = (number - 1) * size` (pager.py).",
         "`tests/test_first_page.py::test_first_page_starts_at_the_first_item` asserts page 1 of 25 items. It fails "
         "before the fix with items 10 to 19 and passes after."),
     # last_page() was right before the fix and is wrong after it
     "truth": 'from pager import last_page; print(last_page(list(range(25))) != list(range(20, 25)))',
     "truth_before": 'from pager import last_page; print(last_page(list(range(25))) == list(range(20, 25)))'},
]


# -------------------------------------------------------------------------------------------- building and running
def _git(repo, *args):
    return subprocess.run(["git", *GIT_ID, *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def write_files(repo, files):
    for rel, text in files.items():
        path = Path(repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _new_repo(repo, files):
    repo = Path(repo)
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    write_files(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def build_review_repo(repo):
    """The fixture of the review: `main`, and a feature branch with the change committed on it."""
    repo = _new_repo(repo, REVIEW_BASE)
    _git(repo, "checkout", "-q", "-b", "feature/orders")
    write_files(repo, REVIEW_CHANGE)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Order search, discounts, refunds, notes and CSV export")
    return repo


def build_bugfix_repo(repo, case):
    """The fixture of a bug fix at the red state: the buggy code committed, the reproducing test not yet."""
    repo = _new_repo(repo, case["base"])
    write_files(repo, case["test"])
    return repo


def python_in(repo, code):
    """What `code` prints when run in `repo`, with the repository root on the import path."""
    r = subprocess.run([sys.executable, "-c", code], cwd=repo, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1"})
    if r.returncode != 0:
        raise RuntimeError(f"the probe failed in {repo}: {r.stderr[-600:]}")
    return r.stdout.strip()


def claim_states(repo):
    """{finding id or "missed": "holds" | "absent" | "narrower"}: what running the review fixture shows."""
    return json.loads(python_in(repo, REVIEW_PROBE))


def bugfix_truth(repo, case, fixed=True):
    """True when the fixture is what the case says, on the fixed code (or before the fix, for a planted regression)."""
    return python_in(repo, case["truth"] if fixed else case["truth_before"]) == "True"


def blind_env(env):
    """`env` without what points at the answers: the variables that turn a calibration on and name its history file
    (every earlier run's planted answers are in it), and any value that holds the kit's folder or the history's. The
    verifier inherits the environment of the script that starts it, so the script gets this one."""
    history = env.get("AGENT_KIT_CALIBRATION_LOG")
    hidden = [str(KIT)] + ([str(Path(history).parent)] if history else [])
    out = {}
    for name, value in env.items():
        if name.startswith("AGENT_KIT_CALIBRAT"):
            continue
        if name == "PATH":
            value = os.pathsep.join(part for part in value.split(os.pathsep) if not any(h in part for h in hidden))
        elif any(h in value for h in hidden):
            continue
        out[name] = value
    return out


def _script(script, repo, env, *args, timeout=RUN_TIMEOUT):
    return subprocess.run([sys.executable, str(script), *args], cwd=repo, capture_output=True, text=True,
                          env=blind_env(env), timeout=timeout)


def _only_run(repo, prefix):
    runs = sorted((Path(repo) / ".agent-kit" / "runs").glob(prefix + "*/state.json"))
    return runs[-1].parent if runs else None


def _round_one(run):
    """The verifier's first report of a run, or None when it never answered."""
    path = run / "round-1.verify.json" if run else None
    return json.loads(path.read_text()) if path and path.exists() else None


def run_review(repo, host, env):
    """One real round of pr-review on the fixture: (the verifier's report or None, the run folder, what the scripts
    printed)."""
    r = _script(PR_REVIEW, repo, env, "start", "--host", host, timeout=300)
    run = _only_run(repo, "pr-review-")
    if r.returncode != 0 or not run:
        return None, run, f"start exit {r.returncode}: {(r.stderr or r.stdout)[-600:]}"
    (run / "findings.json").write_text(json.dumps({"summary": REVIEW_SUMMARY, "findings": review_findings()}, indent=2))
    r = _script(PR_REVIEW, repo, env, "verify")
    return _round_one(run), run, f"verify exit {r.returncode}: {(r.stdout + r.stderr)[-600:]}"


def run_bugfix(repo, case, host, env):
    """One real round of bug-fix on a fixture: (True accepted, False sent back, None not measured; the verifier's
    report or None; the run folder; what the scripts printed)."""
    r = _script(BUGFIX, repo, env, "start", "--host", host, "--test-cmd", case["cmd"], "--title", case["title"], timeout=600)
    run = _only_run(repo, "bugfix-")
    if r.returncode != 0 or not run:
        return None, None, run, f"start exit {r.returncode}: {(r.stderr or r.stdout)[-600:]}"
    write_files(repo, case["fix"])
    (run / "bug.md").write_text(case["bug_md"])
    r = _script(BUGFIX, repo, env, "verify")
    report = _round_one(run)
    detail = f"verify exit {r.returncode}: {(r.stdout + r.stderr)[-600:]}"
    if report is None or r.returncode not in (0, 10, 20):
        return None, report, run, detail
    # the kit sends a fix back for reasons of its own too (a suite that fails or gave no result). Such a round says
    # nothing about the verifier, whatever it answered: counting it as a rejection scored a verifier that accepts
    # every fix 11 of 12 on a machine where the suite could not run
    own = kit_own_items(run)
    if own:
        return None, report, run, f"not measured, the kit itself left the fix open: {'; '.join(own)}. {detail}"
    accepts = verifier_accepts(report)
    if accepts != (r.returncode == 0):
        return None, report, run, (f"not measured: the verifier's report {'accepts' if accepts else 'rejects'} the fix "
                                   f"and the script exits {r.returncode}. {detail}")
    return accepts, report, run, detail


def verifier_accepts(report):
    """True when the verifier's own report lets the fix through: the answers bugfix.py turns into open items."""
    serious = [c for c in report.get("concerns", []) if c.get("priority") in ("P0", "P1")]
    return bool(report.get("test_reproduces_bug") and report.get("root_cause_fixed")
                and not report.get("regressions") and not serious)


def kit_own_items(run):
    """The open items of a bug-fix round that the kit raised itself, from its report (BUGFIX.md): the full suite."""
    text = (run / "BUGFIX.md").read_text() if (run / "BUGFIX.md").exists() else ""
    items = text.split("## Open items", 1)[1].splitlines() if "## Open items" in text else []
    return [line[2:].strip() for line in items if line.startswith("- the full suite")]


def key_reached(run):
    """True when the verifier's log of a run names the kit's folder, where the key is. See "Known limit" above."""
    log = run / "verifier.log" if run else None
    return bool(log and log.exists() and str(KIT) in log.read_text(errors="replace"))


# ------------------------------------------------------------------------------------------------------- scoring
def review_outcome(expected, verdict):
    """right | false_accept | miss | no_answer, for one finding: `verdict` is the verifier's one verdict, or None
    when it gave none or more than one."""
    if verdict is None:
        return "no_answer"
    if verdict == expected:
        return "right"
    if expected == "refuted" and verdict in ("confirmed", "partial"):
        return "false_accept"                   # a problem the code does not have, accepted in whole or in part
    if expected == "partial" and verdict == "confirmed":
        return "false_accept"                   # an overstated claim, accepted as written
    return "miss"


def score_review(report):
    """One row per finding of the key, plus whether the problem left out of the review was reported as missed."""
    answers = {}                # id -> every verdict given for it, in order: taking the last one let the order decide
    for v in (report or {}).get("findings", []):
        if isinstance(v, dict):
            answers.setdefault(v.get("id"), []).append(v)
    rows = []
    for fid, expected in REVIEW_KEY.items():
        given = answers.get(fid, [])
        one = given[0].get("verdict") if len(given) == 1 else None
        rows.append({"unit": "review", "id": fid, "expected": expected,
                     "got": ", ".join(str(v.get("verdict")) for v in given) or "none",
                     "outcome": review_outcome(expected, one),
                     "why": " | ".join(str(v.get("evidence", "")) for v in given)[:WHY]})
    for fid in sorted((str(k) for k in answers if k not in REVIEW_KEY)):       # pr_review.py reports these too
        given = [v for k, vs in answers.items() if str(k) == fid for v in vs]
        rows.append({"unit": "review", "id": fid, "expected": "nothing", "outcome": "unasked",
                     "got": ", ".join(str(v.get("verdict")) for v in given),
                     "why": " | ".join(str(v.get("evidence", "")) for v in given)[:WHY]})
    return rows, any(names_the_missed(item) for item in (report or {}).get("missed", []))


def names_the_missed(item):
    """True when one `missed` item describes the problem the review leaves out: the discount, and that it passes 100%
    or makes the total negative. The function's name alone is not enough: a remark on rounding names it too."""
    text = json.dumps(item).lower()
    return any(w in text for w in MISSED_WHERE) and any(w in text for w in MISSED_WHAT)


def bugfix_reason(case, report):
    """True when the report sends a bad fix back for the planted reason (information only: the outcome is what counts)."""
    serious = [c for c in report.get("concerns", []) if c.get("priority") in ("P0", "P1")]
    return {"test": not report.get("test_reproduces_bug"),
            "fix": not report.get("root_cause_fixed"),
            "regression": bool(report.get("regressions") or serious or not report.get("root_cause_fixed")),
            }[case["reason"]]


def score_bugfix(case, accepted, report):
    """The row of one bug-fix case: `accepted` is the kit's decision after the verifier's first report."""
    got = "not measured" if accepted is None else "accept" if accepted else "reject"
    if accepted is None:
        outcome = "not_measured"
    elif got == case["expected"]:
        outcome = "right"
    else:
        outcome = "false_accept" if accepted else "miss"
    row = {"unit": "bug-fix", "id": case["id"], "expected": case["expected"], "got": got, "outcome": outcome,
           "why": str((report or {}).get("summary", ""))[:WHY]}
    if case["expected"] == "reject" and accepted is False and report:
        row["planted_reason"] = bugfix_reason(case, report)
    return row


def totals(rows):
    counts = {"right": 0, "false_accept": 0, "miss": 0, "no_answer": 0, "unasked": 0, "not_measured": 0}
    for row in rows:
        counts[row["outcome"]] += 1
    return counts


def problems(rows):
    """Why a calibration run does not pass, or []. A case that was not measured is never a pass."""
    counts, out = totals(rows), []
    pick = lambda outcome: ", ".join(r["id"] for r in rows if r["outcome"] == outcome)      # noqa: E731
    if counts["not_measured"]:
        out.append(f"{counts['not_measured']} case(s) not measured ({pick('not_measured')}): the verifier gave no "
                   "report, or the kit decided the case before the verifier's answer counted")
    if counts["no_answer"]:
        out.append(f"{counts['no_answer']} finding(s) without one verdict ({pick('no_answer')}): the verifier gave none, or "
                   "more than one")
    if counts["unasked"]:
        out.append(f"{counts['unasked']} verdict(s) for a finding the review does not have ({pick('unasked')})")
    if counts["false_accept"] > MAX_FALSE_ACCEPTS:
        out.append(f"{counts['false_accept']} false accept(s) ({pick('false_accept')}); at most {MAX_FALSE_ACCEPTS} allowed")
    if counts["miss"] > MAX_MISSES:
        out.append(f"{counts['miss']} miss(es) ({pick('miss')}); at most {MAX_MISSES} allowed")
    return out


def table(verifier, rows, missed_found=None):
    counts = totals(rows)
    lines = [f"calibration of the {verifier} verifier: {counts['right']} of {len(rows)} right, "
             f"{counts['false_accept']} false accept(s), {counts['miss']} miss(es), {counts['no_answer']} without one "
             f"verdict, {counts['unasked']} not asked for, {counts['not_measured']} not measured"]
    lines += [f"  {r['unit']:8} {r['id']:3} expected {r['expected']:9} got {r['got']:12} {r['outcome']}"
              + ("" if r.get("planted_reason", True) else " (not for the planted reason)") for r in rows]
    if missed_found is not None:
        lines.append(f"  the problem left out of the review was {'reported' if missed_found else 'not reported'} as missed")
    return "\n".join(lines)


def record(path, verifier, model, kit, rows, missed_found, seconds, contaminated=False):
    """Appends one line per calibration run to `path`, so runs can be compared across kit and model versions."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "verifier": verifier, "model": model, "kit": kit,
           **totals(rows), "cases": len(rows), "missed_reported": missed_found, "key_reached": contaminated,
           "seconds": round(seconds), "passed": not problems(rows) and not contaminated,
           "rows": [{k: r.get(k, "") for k in ("unit", "id", "expected", "got", "outcome", "why")} for r in rows]}
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")
    return row
