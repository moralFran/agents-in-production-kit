# PR review guidelines

Both reviewers follow this file: the author of the review and the second reviewer from the other vendor.

## Scope
- Review the changed lines and the code they directly affect: callers, contracts, and the data they read or write.
- A problem that existed before the change counts only when the change makes it worse or depends on it. Say so in
  the finding.
- Formatting that a linter or formatter owns (whitespace, import order) is out of scope, unless the project profile
  says otherwise.
- The project profile (`.agent-kit/project.md`) overrides these guidelines where they conflict.

## Results that look right and are not
Whatever the axis, check these when the change touches them; each one has let a wrong result pass as a good one:
- **Amounts:** a number is checked with its unit, currency and period, not alone. A test that accepts `500` for
  "500 per year" when the code says "per month" passes; ask for one near miss that changes only the unit.
- **Evals and graders:** the answer key, expected outputs and grader prompts must not be reachable by the system
  under test (its context, its files, its tools), or the score measures copying.
- **Searches:** a search piped to `head` (or cut by a limit) can hide the one match that matters. Count the matches
  first, or limit the search to code and tests, before concluding that something is unused.
- **Test runs:** a suite that ran zero tests proves nothing, whatever its exit code; compare the tests that ran with
  the ones expected.

## The four axes

### 1. Clean code and clean architecture (`clean-code`)
- Names that hide intent; functions or classes doing several jobs; duplicated logic; dead code; comments that
  contradict the code.
- Layer violations: UI calling the data layer directly, domain code depending on frameworks or infrastructure,
  circular dependencies, business rules in the wrong layer, implementation details leaking across module boundaries.
- Code that ignores the patterns the project already uses (see the profile's "Architecture and conventions").

### 2. Maintainability and simplicity (`maintainability`)
- More abstraction than the problem needs: speculative generality, wrappers with one caller, configuration nobody sets.
- Hidden coupling or global state; code that is hard to test (no seams, side effects in constructors).
- New behaviour or a bug fix without a test that would fail without it.
- Magic numbers and strings; error handling that swallows errors or loses their context.
- Changes that make the next change harder.

### 3. Scalability (`scalability`)
- Work that grows with data in a hot path: N+1 queries, nested loops over collections, whole-collection reads,
  unbounded listeners or subscriptions.
- Missing pagination, limits or indexes; blocking calls in async paths; expensive set-up per request.
- Unbounded caches, queues or memory; retries without backoff or idempotency.
- Contention: global locks, a single hot document or row.
- Cost that grows with usage, such as billable reads or writes per user action.

### 4. Security (`security`)
- Missing authentication or authorization, or checks done only on the client.
- Trusting client input: ids, roles, prices, file paths.
- Injection: SQL, NoSQL, shell, path, template.
- Secrets or tokens in code, logs or client bundles; database or storage rules broader than needed.
- Personal or sensitive data in logs, errors or analytics, or kept without need.
- SSRF, open redirects, unsafe deserialization, weak randomness or crypto.
- No rate limit on sensitive actions; a new dependency with known risk.

## Priorities

| Priority | Meaning |
|---|---|
| **P0** | Blocker: do not merge. An exploitable security flaw, data loss or corruption, a crash or broken core flow, a build or test suite broken by the change, an irreversible or costly production effect. |
| **P1** | Fix before merge. A real bug on a realistic path, an authorization gap with limited exposure, a scalability problem at the expected load, an architecture violation that will force rework soon. |
| **P2** | Fix soon; can merge with a follow-up. Maintainability or clean-code problems that make the code harder to change or test, missing tests for new logic, moderate inefficiency. |
| **P3** | Suggestion. An optional improvement. |

- Priority follows impact and likelihood, not the axis. A security finding can be P3 and a naming finding can be P1.
- Between two levels, pick the lower one and say what evidence would raise it.

## What every finding needs
Another engineer must be able to check it without asking you:
- **location**: `file:line` at the PR head. One finding per root cause; list every location in it.
- **problem**: what is wrong, in one or two sentences.
- **impact**: what happens, to whom, and when.
- **evidence**: the code you quote, the input or scenario that triggers it, and a command or test that shows it when
  possible. Mark anything you assume as an assumption.
- **fix**: a concrete change, as code or precise steps.

Fewer solid findings beat many weak ones. No finding without evidence.

## `findings.json`
The review lives in `findings.json` in the run folder. `scripts/pr_review.py` checks it and renders `review.md`.

```json
{
  "summary": "What the PR does and the overall assessment, in one paragraph.",
  "findings": [
    {
      "id": "F1",
      "priority": "P1",
      "axis": "security",
      "title": "Order total is taken from the client",
      "location": "lib/checkout/checkout_service.dart:42",
      "problem": "createOrder() stores the total sent by the app without recomputing it.",
      "impact": "Any user can pay any amount for any cart.",
      "evidence": "Line 42: `order.total = request.total;` and no server-side recomputation in the call path.",
      "fix": "Recompute the total from the cart items and prices on the server; ignore request.total.",
      "status": "open",
      "response": "",
      "fix_files": []
    }
  ]
}
```

- `axis`: `clean-code`, `maintainability`, `scalability` or `security`.
- `status`:
  - `open`: the finding stands and is not fixed yet;
  - `fixed`: you changed the code; list the files in `fix_files`;
  - `withdrawn`: you accept that it does not hold;
  - `deferred`: left for later by a project rule or by the user (say which in `response`). A confirmed finding with a
    priority in `fix_priorities` can be deferred only by the user: the script sends it to the human gate.
    One the verifier only partly confirms gets another round first, withdrawn or deferred.
- Once a finding has been verified it stays in the file; its outcome goes in `status`.
- `response`: your reply to the second reviewer, such as why you withdrew it, why you keep it, or how you fixed it.
