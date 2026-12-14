---
title: "Keep one week of project history in working memory"
version: 1
status: done
created: "2026-12-14 · Codex"
approved: ""
source: "User request to rotate work older than one week and read backups on demand"
---
# Project memory rotation

## Problem and goal
Long-running projects repeat old lessons in every session, and assigning a single ID reads all of history.
Keep recent work small and older records retrievable.

## Scope and constraints
Use the existing project-memory script and plugin events. Keep the current CLI and legacy archives readable.
Leave unresolved work and warnings visible. Avoid scheduled jobs, external services and changes to installed plugins.

## Requirements and acceptance criteria
- AC-1. At the next session, list or entry creation, rotate completed work and learning history once seven days old. Keep recent closures and pending items.
- AC-2. Back up complete records before pruning. Retrying after interruption or concurrent starts preserves each entry once. Malformed or conflicting backups preserve the source.
- AC-3. Startup and routine listing exclude archived records. Fetch a past record explicitly. Normal ID allocation skips unchanged backup contents and never reuses archived IDs.
- AC-4. Bound startup text, list omitted counts, shorten repeated routing context, and preserve the session-specific stop check.

## Plan and tests
1. Measure a synthetic project on the original version. Add regression cases for each criterion.
2. Update rotation, ID allocation, hook output, routing and usage instructions.
3. Remeasure the same data, run build, check and tests, then review the whole repository.

## Retention choice
The request specified seven days. This implementation exempts unresolved work and warnings to avoid hiding an active claim or constraint.

## Implementation log
1. Measured the original hooks with 100 completed sync entries, 100 closed handoffs, 100 old lessons and five current lessons. Five of the six initial rotation tests failed on the original script.
2. Added weekly rotation under the existing lock, an ID cache, targeted lookup, summary limits and compact skill routing. Updated the templates and instructions.
3. Checked retry, conflict, malformed backup, rollover and time boundaries. The same fixture moved 300 entries. Combined startup output fell from 6,704 to 1,097 characters. This measurement covers hook text only.

## Result
Run the tests with `python3 scripts/kit test`. The focused suites also pass on Python 3.9.

| Criterion | Passing tests in `tests/` |
|---|---|
| AC-1 | `test_automatic_rotation_and_explicit_recall`, `test_old_unresolved_items_and_recent_closure`, `test_exact_boundary_and_calendar_weeks` |
| AC-2 | `test_concurrent_start_and_retry_do_not_duplicate_backups`, `test_invalid_weekly_backup_fails_check_before_appending` |
| AC-3 | `test_archive_reads_only_when_needed`, `test_two_weeks_cache_rebuild_and_no_idle_rewrite` |
| AC-4 | `test_context_budget_and_older_content_never_in_subagent`, `test_catalog_is_compact_in_both_runtimes`, `test_one_routes_read_per_invocation`, `test_stop_asks_only_the_session_that_made_the_claim` |
