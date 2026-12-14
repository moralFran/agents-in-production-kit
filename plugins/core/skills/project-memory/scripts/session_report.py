"""On-demand, read-only usage diagnostics for local Codex and Claude Code transcripts."""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Optional

MAX_LINE = 8 * 1024 * 1024
LONG_PROMPT = 2000
LARGE_RESULT = 10000
HIGH_PRESSURE = 80
UNKNOWN = "unknown"


def number(x):
    return x if type(x) is int and 0 <= x < 2**63 else None


def model_name(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}", value):
        return value
    return UNKNOWN


def timestamp(value):
    if isinstance(value, str):
        try:
            stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo:
                return stamp.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def records(path, errors):
    """Bound a single read even for traces with large base64 attachments or an unfinished tail."""
    with path.open("rb") as src:
        while True:
            raw = src.readline(MAX_LINE + 1)
            if not raw:
                return
            if len(raw) > MAX_LINE:
                while raw and not raw.endswith(b"\n"):
                    raw = src.readline(MAX_LINE)
                errors["oversize"] += 1
                continue
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):
                row = None
            if isinstance(row, dict):
                yield row
            else:
                errors["invalid"] += 1


def text_content(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    return "".join(item["text"] for item in value if isinstance(item, dict)
                   and isinstance(item.get("text"), str) and item.get("type") in ("text", "input_text", "Text"))


@dataclass
class Request:
    size: Optional[int]
    output: Optional[int]
    read: Optional[int]
    write: Optional[int]
    window: Optional[int]


def usage(provider, data, window=None):
    if not isinstance(data, dict):
        return None
    size = number(data.get("input_tokens"))
    if size is None:
        return None
    if provider == "claude":
        read = number(data.get("cache_read_input_tokens"))
        write = number(data.get("cache_creation_input_tokens"))
        # Claude logs three disjoint counters. A missing counter leaves the full size unknown.
        size = size + read + write if read is not None and write is not None else None
    else:
        read = number(data.get("cached_input_tokens"))
        write = number(data.get("cache_write_input_tokens"))
        if read is not None and read > size:
            read = None
    return Request(size, number(data.get("output_tokens")), read, write, number(window))


@dataclass
class Part:
    """One model within one session. Keep numbers and digests only."""
    calls: list = field(default_factory=list)
    prompts: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    boundaries: dict = field(default_factory=lambda: defaultdict(list))
    last: tuple = (0, 0)

    def add(self, other):
        self.prompts.extend(other.prompts)
        self.tools.extend(other.tools)
        for source, positions in other.boundaries.items():
            self.boundaries[source].extend(positions)

    def prompt(self, text):
        if text:
            digest = hashlib.sha256(text.encode("utf-8", errors="replace")).digest() if len(text) >= 200 else None
            self.prompts.append((len(text), digest))

    def result(self, text):
        if text:
            self.tools.append(len(text))

    def compact(self, source, turn=0):
        self.boundaries[source].append((len(self.calls), turn))

    @property
    def cuts(self):
        # Take the largest count per request boundary, not per transcript. Streams can change mid-session.
        cuts = Counter()
        for positions in self.boundaries.values():
            cuts |= Counter(positions)
        return [position for position, _ in cuts.elements()]

    @property
    def compactions(self):
        return len(self.cuts)


def codex_user_text(content):
    """The response stream wraps an image in two extra text blocks. The item stream omits them."""
    if not isinstance(content, list):
        return text_content(content)
    wrappers = set()
    for i in range(1, len(content) - 1):
        block = content[i]
        if not isinstance(block, dict) or block.get("type") != "input_image":
            continue
        opening = text_content([content[i - 1]]).strip()
        closing = text_content([content[i + 1]]).strip()
        if closing == "</image>" and re.fullmatch(r"<image(?:\s[^>]*)?>", opening):
            wrappers.update((i - 1, i + 1))
    return text_content([block for i, block in enumerate(content) if i not in wrappers])


def read_codex(rows, start, end, errors):
    parts = defaultdict(Part)
    model, total, window = UNKNOWN, None, None
    # Matching text from multiple streams describes a single prompt within one request.
    # Repeated submissions from the same stream still count separately.
    copies = defaultdict(Counter)
    turn, turn_number = None, 0

    def record_prompt(part, source, text):
        if not text:
            return
        digest = hashlib.sha256(text.encode("utf-8", errors="replace")).digest()
        counts = copies[digest]
        previous = max(counts.values(), default=0)
        counts[source] += 1
        if counts[source] > previous:
            part.prompt(text)

    for seq, r in enumerate(rows):
        p = r.get("payload")
        if not isinstance(p, dict):
            continue
        k, t = r.get("type"), p.get("type")
        ts = timestamp(r.get("timestamp"))
        if k in ("turn_context", "session_meta") or (k == "event_msg" and t == "task_started"):
            if p.get("turn_id") and p["turn_id"] != turn:
                copies.clear()
                turn = p["turn_id"]
                turn_number += 1
            if p.get("model"):
                model = model_name(p["model"])
        if p.get("model_context_window"):
            window = p["model_context_window"]
        info = p.get("info") if k == "event_msg" and t == "token_count" else None
        if isinstance(info, dict):
            # Remember the preceding counter even outside the date range. Some notifications replay it.
            counter = info.get("total_token_usage") or None
            if counter is not None and counter == total:
                continue
            total = counter
            if info.get("model"):
                model = model_name(info["model"])
        if ts is None or not start <= ts <= end:
            continue
        part = parts[model]
        if isinstance(info, dict):
            call = usage("codex", info.get("last_token_usage"), info.get("model_context_window") or window)
            if call:
                copies.clear()
                part.calls.append(call)
                part.last = (ts, seq)
            else:
                errors["usage"] += 1
        elif k == "turn_context":
            part.last = (ts, seq)
        elif k == "compacted":
            part.compact("record", turn_number)
        elif k == "event_msg" and t == "context_compacted":
            part.compact("notification", turn_number)
        elif k == "event_msg" and t == "item_completed" and isinstance(p.get("item"), dict):
            item = p["item"]
            if item.get("type") == "ContextCompaction":
                part.compact("item", turn_number)
            elif item.get("type") == "UserMessage":
                record_prompt(part, "item", text_content(item.get("content")))
        elif k == "event_msg" and t == "user_message":
            record_prompt(part, "event", text_content(p.get("message")))
        elif k == "response_item" and t == "message" and p.get("role") == "user":
            text = codex_user_text(p.get("content"))
            if not text.lstrip().startswith(("<environment_context>", "<turn_aborted>", "# AGENTS.md", "<skill>")):
                record_prompt(part, "message", text)
        elif k == "response_item" and t in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
            part.result(text_content(p.get("output")))
    return parts


def read_claude(rows, start, end, errors):
    parts, seen = defaultdict(Part), {}
    pending = Part()
    model = UNKNOWN
    for seq, r in enumerate(rows):
        ts = timestamp(r.get("timestamp"))
        if r.get("isSidechain") or ts is None or not start <= ts <= end:
            continue
        k, msg = r.get("type"), r.get("message")
        if k == "system" and r.get("subtype") == "compact_boundary":
            (parts[model] if model != UNKNOWN else pending).compact("system")
        if not isinstance(msg, dict):
            continue
        if k == "user" and not (r.get("isMeta") or r.get("isCompactSummary")):
            content = msg.get("content")
            pending.prompt(text_content(content))
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        pending.result(text_content(block.get("content")))
        elif k == "assistant" and msg.get("model") != "<synthetic>":
            model = model_name(msg.get("model"))
            part = parts[model]
            part.add(pending)
            pending = Part()
            part.last = (ts, seq)
            call = usage("claude", msg.get("usage"))
            if not call:
                if msg.get("usage") is not None:
                    errors["usage"] += 1
                continue
            # Each streamed content block can carry the same ID and an updated output counter.
            key = msg.get("id") or r.get("requestId") or r.get("uuid")
            if isinstance(key, str) and key in seen:
                old, index = seen[key]
                old.calls[index] = call
            else:
                if isinstance(key, str):
                    seen[key] = part, len(part.calls)
                part.calls.append(call)
    if pending.prompts or pending.tools or pending.compactions:
        parts[model].add(pending)
    return parts


def in_project(cwd, root):
    folder = Path(os.path.normpath(cwd))
    if not folder.is_relative_to(root) or "\0" in cwd:
        return False
    relative = folder.relative_to(root).parts
    if relative[:1] == (".test-tmp",) or relative[:2] == (".agent-kit", "runs"):
        return False
    for piece in relative:
        root = root / piece
        if root.is_symlink() or (root / ".git").exists():
            return False
    return True


def session(path, provider, root, current, start, end, errors, current_only):
    """Identify the project before processing a transcript. Ignore unscoped files and subagents."""
    rows = records(path, errors)
    try:
        for row in rows:
            if provider == "codex":
                if row.get("type") != "session_meta":
                    continue
                meta = row.get("payload")
                if not isinstance(meta, dict):
                    return None
                source = meta.get("source")
                if isinstance(source, dict) and "subagent" in source:
                    return None
                ids = [meta.get("id"), meta.get("session_id")]
            else:
                meta = row
                ids = [row.get("sessionId"), row.get("session_id")]
            cwd = meta.get("cwd")
            if not isinstance(cwd, str) or not os.path.isabs(cwd):
                continue
            if not in_project(cwd, root):
                return None
            active = any(isinstance(sid, str) and sid in current for sid in ids)
            if current_only and not active:
                return None
            parser = read_codex if provider == "codex" else read_claude
            return active, parser(chain([row], rows), start, end, errors)
    finally:
        rows.close()


def files(provider, start):
    if provider == "codex":
        folder = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    else:
        folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    if not folder.is_dir() or folder.is_symlink():
        return
    for path in folder.rglob("*.jsonl"):
        if provider == "claude" and (path.name.startswith("agent-") or "subagents" in path.relative_to(folder).parts):
            continue
        try:
            if not path.is_symlink() and path.is_file() and path.stat().st_mtime >= start:
                yield path
        except OSError:
            continue


def percent(n, d):
    return round(100 * n / d, 1) if d else None


def percentile(values, p):
    return sorted(values)[math.ceil(len(values) * p / 100) - 1] if values else None


def total(values):
    values = list(values)
    return sum(values) if values and None not in values else None


def reuse(calls):
    complete = [c for c in calls if c.read is not None and c.size is not None]
    return percent(sum(c.read for c in complete), sum(c.size for c in complete))


def advice(m):
    tips = []
    if m["compactions"]:
        tips.append("After compaction, save a short handoff before switching tasks. "
                    "Keep decisions, paths and the next check, then start a fresh session for unrelated work.")
    if m["high_pressure_requests"] and (m["cache_read_pct"] or 0) >= 80:
        tips.append("High cache reuse still leaves the input in context. Reduce the volume of repeated reads first.")
    if m["large_tool_results"]:
        tips.append(f"Tool results of at least {LARGE_RESULT:,} characters totaled {m['large_tool_results']}. "
                    "Filter by file and line, cap test output and keep full logs outside the prompt.")
    if m["repeated_prompts"]:
        tips.append(f"{m['repeated_prompts']} repeated long prompts. Store stable instructions once and pass just the changes.")
    if m["long_prompts"]:
        tips.append(f"{m['long_prompts']} prompts reached {LONG_PROMPT:,} characters. Lead with the goal and "
                    "acceptance check, then point to specific files instead of pasting them.")
    if m["high_pressure_requests"]:
        tips.append(f"{m['high_pressure_requests']} inputs used at least {HIGH_PRESSURE}% of the reported window. "
                    "Summarize the current state before the next large read. Compact if continuing the same task.")
    if m["followup_cache_pct"] is not None and m["followup_cache_pct"] < 50:
        tips.append(f"Follow-up cache reads covered {m['followup_cache_pct']}% of measured input. "
                    "Try keeping the opening instructions and tool set stable. Put changing data last and compare again.")
    elif m["cache_samples"] < m["requests"]:
        tips.append("Some inputs lack cache counters. Compare reuse only on requests with complete counters.")
    if m["sessions"] >= 3 and m["single_request_sessions"] * 2 >= m["sessions"]:
        tips.append(f"{m['single_request_sessions']} sessions have one recorded request for this model. "
                    "Keep related follow-ups together when they share context.")
    if m["max_requests_in_session"] >= 50 and not m["compactions"]:
        tips.append(f"One session has {m['max_requests_in_session']} calls for this model. "
                    "When changing goals, start a new session with a short handoff.")
    if not m["requests"]:
        tips.append("No request counters recorded for this model. Check the selected period and local logging.")
    if not tips:
        tips.append("No threshold crossed. Compare the same workload after one change, using input p95 and cache reuse.")
    return tips


def summarize(provider, model, parts):
    calls = [c for p in parts for c in p.calls]
    inputs = [c.size for c in calls if c.size is not None]
    pressures = [100*c.size/c.window for c in calls if c.size is not None and c.window]
    prompts = [pair for p in parts for pair in p.prompts]
    hashes = Counter(d for _, d in prompts if d)
    tools = [length for p in parts for length in p.tools]
    counts = [len(p.calls) for p in parts]
    known = [c for c in calls if c.read is not None and c.size is not None]
    pairs = [(p.calls[i-1], p.calls[i]) for p in parts for i in sorted(set(p.cuts))
             if 0 < i < len(p.calls) and p.calls[i-1].size and p.calls[i].size is not None]
    changes = [percent(after.size - before.size, before.size) for before, after in pairs]
    data = dict(provider=provider, model=model, sessions=len(parts), requests=len(calls),
                compaction_pairs=len(pairs), median_input_change_after_compaction_pct=percentile(changes, 50),
                cache_after_compaction_pct=reuse([after for _, after in pairs]),
                max_requests_in_session=max(counts), single_request_sessions=counts.count(1),
                input_tokens=total(c.size for c in calls), output_tokens=total(c.output for c in calls),
                cache_read_tokens=total(c.read for c in calls), cache_write_tokens=total(c.write for c in calls),
                cache_samples=len(known), cache_read_pct=reuse(known),
                first_cache_pct=reuse([p.calls[0] for p in parts if p.calls]),
                followup_cache_pct=reuse([c for p in parts for c in p.calls[1:]]),
                median_input_tokens=percentile(inputs, 50), p95_input_tokens=percentile(inputs, 95),
                peak_input_tokens=max(inputs, default=None), window_samples=len(pressures),
                peak_window_pct=round(max(pressures), 1) if pressures else None,
                high_pressure_requests=sum(v >= HIGH_PRESSURE for v in pressures),
                compactions=sum(p.compactions for p in parts),
                prompts=len(prompts), max_prompt_chars=max((n for n, _ in prompts), default=None),
                long_prompts=sum(n >= LONG_PROMPT for n, _ in prompts),
                repeated_prompts=sum(n-1 for n in hashes.values()), tool_results=len(tools),
                tool_chars=sum(tools), largest_tool_chars=max(tools, default=None),
                large_tool_results=sum(n >= LARGE_RESULT for n in tools))
    data["advice"] = advice(data)
    return data


def project_sizes(root):
    sizes = {}
    for name in ("AGENTS.md", "CLAUDE.md", ".agent-kit/project.md", ".agent-kit/memory/sync.md",
                 ".agent-kit/memory/handoff.md", ".agent-kit/memory/learnings.md"):
        path = root / name
        try:
            if path.is_file() and path.resolve() == path:
                sizes[path.name] = path.stat().st_size
        except (OSError, RuntimeError):
            continue
    return sizes


def analyze(root, args):
    end = dt.datetime.now(dt.timezone.utc)
    start = end - dt.timedelta(days=args.days)
    errors = Counter()
    groups = defaultdict(list)
    selected, sessions = None, 0
    for provider, keys in (("codex", ("CODEX_THREAD_ID", "CODEX_SESSION_ID")),
                           ("claude", ("CLAUDE_CODE_SESSION_ID",))):
        if args.provider not in ("both", provider):
            continue
        current = {os.environ[k] for k in keys if os.environ.get(k)}
        if args.current and not current:
            continue
        for path in files(provider, start.timestamp()):
            try:
                result = session(path, provider, root, current, start.timestamp(), end.timestamp(), errors, args.current)
            except OSError:
                errors["unreadable"] += 1
                continue
            if not result:
                continue
            active, parts = result
            matched = False
            for model, part in parts.items():
                if args.model and model != args.model:
                    continue
                if not (part.calls or part.tools or part.compactions or part.prompts):
                    continue
                groups[provider, model].append(part)
                matched = True
                rank = (active, part.last, provider, model)
                if selected is None or rank > selected:
                    selected = rank
            sessions += int(matched)
    focus = None
    if selected:
        focus = dict(source="current" if selected[0] else "latest", provider=selected[2], model=selected[3])
    keys = sorted(groups, key=lambda k: (k != selected[2:], k)) if selected else []
    return dict(start=start.isoformat(), end=end.isoformat(), days=args.days, sessions=sessions, focus=focus,
                models=[summarize(*k, groups[k]) for k in keys], project_file_bytes=project_sizes(root),
                skipped_records=sum(errors[k] for k in ("oversize", "invalid", "usage")),
                oversized_records=errors["oversize"], unreadable_files=errors["unreadable"])


def display(n, unit=""):
    return "n/a" if n is None else f"{n:,}{unit}"


def render(report):
    print(f"Local usage · {report['days']}-day window · project sessions {report['sessions']}")
    focus = report["focus"]
    if not focus:
        print("No matching local records. Check the working directory, filters and log roots. "
              "--current requires an active session ID in the environment.")
    else:
        label = "Current session" if focus["source"] == "current" else "Latest observed"
        print(f"{label} · {focus['provider']} / {focus['model']} · metrics grouped across matching sessions")
    for m in report["models"]:
        print(f"\n{m['provider']} / {m['model']} · sessions {m['sessions']} · calls {m['requests']} "
              f"· busiest session {m['max_requests_in_session']} · compactions {m['compactions']}")
        print(f"  Tokens     {display(m['input_tokens'])} in · {display(m['output_tokens'])} out "
              f"· {display(m['cache_read_tokens'])} cache reads · {display(m['cache_write_tokens'])} cache writes")
        print(f"  Cache      {display(m['cache_read_pct'], '%')} of input ({m['cache_samples']}/{m['requests']} calls) "
              f"· first {display(m['first_cache_pct'], '%')} · later {display(m['followup_cache_pct'], '%')}")
        print(f"  Context    input p50 {display(m['median_input_tokens'])} · p95 {display(m['p95_input_tokens'])} "
              f"· max {display(m['peak_input_tokens'])} · peak window {display(m['peak_window_pct'], '%')}")
        if m["compaction_pairs"]:
            print(f"  Compaction pairs {m['compaction_pairs']} · median input change "
                  f"{display(m['median_input_change_after_compaction_pct'], '%')} "
                  f"· subsequent cache reads {display(m['cache_after_compaction_pct'], '%')}")
        print(f"  Prompts    {m['prompts']} · max {display(m['max_prompt_chars'])} chars · {m['repeated_prompts']} long repeats")
        print(f"  Tools      {m['tool_results']} text results · {m['tool_chars']:,} chars · max {display(m['largest_tool_chars'])}")
        for line in m["advice"]:
            print("  - " + line)
    if report["project_file_bytes"]:
        print("\nLocal file sizes in bytes · " + " · ".join(f"{k} {n:,}" for k, n in report["project_file_bytes"].items()))
    if report["skipped_records"] or report["unreadable_files"]:
        print(f"Partial coverage · {report['skipped_records']} skipped records ({report['oversized_records']} oversized) · {report['unreadable_files']} unreadable files")
    if focus:
        print("First and later refer to observed calls per session and model. Missing counters show as n/a.")


def main(argv):
    ap = argparse.ArgumentParser(prog="analyze", description=__doc__)
    ap.add_argument("--days", type=int, default=7, help="rolling window in days (default 7)")
    ap.add_argument("--provider", choices=["both", "codex", "claude"], default="both")
    ap.add_argument("--model", help="exact model name from the report")
    ap.add_argument("--current", action="store_true", help="only a session identified by the host environment")
    ap.add_argument("--json", action="store_true", help="emit only aggregate JSON")
    args = ap.parse_args(argv)
    if not 1 <= args.days <= 3650:
        ap.error("--days must be between 1 and 3650")
    git = subprocess.run(["git", "rev-parse", "--show-toplevel"], text=True, capture_output=True)
    root = Path(git.stdout.strip() if git.returncode == 0 else Path.cwd()).resolve()
    report = analyze(root, args)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        render(report)
