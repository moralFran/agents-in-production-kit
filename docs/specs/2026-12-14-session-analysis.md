# Analyze local model sessions

The user requested an on-demand diagnostic in the project-memory skill. A developer should be able to identify
the model, see how much input it reused, and find avoidable context growth using actual local transcripts.

## Scope
Run `memory.py analyze` or `kit analyze` inside a project. Default to seven days. Inspect local Codex and Claude
Code JSONL logs. Keep results on stdout. Leave memory, archives, logs, plugin settings and startup hooks alone.
Do not invoke a model or infer cost, quality or the reason a cache missed.

## Acceptance criteria
1. Identify the current session when its ID is available. Label the most recent observation separately otherwise.
   Group by tool and model, filter by repository and event time, and support a narrower selection.
2. Count each recorded request once. Keep token reuse, context pressure, prompt text length, tool output,
   session length and compactions distinct. Mark missing measurements.
3. Provide actionable recommendations tied to observed metrics, a short terminal report and JSON for comparisons.
4. Omit content, identifiers and paths. Handle malformed, partial and large transcripts. Work without memory setup.

## Plan
Reproduce the local record shapes with synthetic tests. Implement the reader, metrics and two CLI entry points.
Run the tests, compare real counts with an independent calculation and document limitations.

## Result
- Scope and model selection passed `test_active_session_models_and_project_boundary` and
  `test_nested_projects_and_disposable_checkouts_do_not_count`.
- Accounting passed the Codex snapshot, Claude fragment, partial cache and compaction tests. An independent
  sum over a live local transcript matched the command for input, cache reads, output and request count.
- The CLI and JSON tests exercised both entry points. The local output contained numeric measurements
  and recommendations. The synthetic transcripts included known private strings to check for disclosure.
- All 11 cases in `tests/test_session_report.py` passed on Python 3.9 and the default Python interpreter.
