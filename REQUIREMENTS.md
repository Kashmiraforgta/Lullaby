# On-call AI Engineer: Requirements (Homingo B3)

> Watch a running system, find the root cause of a failure, propose or ship the fix, prove it worked.

## 1. Goal

Cut the human work in an incident from "wake up, read logs, trace, fix, verify" to "approve one button".
Everything judged on this track maps to three things: **measurable time saved**, **reliability**, **observability**.

**Non-goals (MVP):** supporting every stack, autonomous production changes without approval, multi-region setups.

## 2. Core loop

```
alert -> dedupe -> queue -> investigate (LLM + tools) -> diagnosis
      -> propose action -> human approval -> execute -> verify recovery -> report
```

## 3. Functional requirements

| ID | Requirement | Phase |
|----|-------------|-------|
| FR1 | Accept alerts via webhook (simple JSON and Alertmanager format) | MVP |
| FR2 | Dedupe: one incident per (service, alertname) while active; repeated alerts become timeline events | MVP |
| FR3 | Idempotent ingestion: the same delivery twice never creates two incidents or two fixes | MVP |
| FR4 | Investigation agent with tools: `search_logs`, `query_metrics`, `get_recent_deploys`, `read_file`, `search_past_incidents` | MVP |
| FR5 | Structured diagnosis: root cause, confidence, cited evidence, recommended action | MVP |
| FR6 | Action allowlist (`rollback_deploy`, `restart_service`); anything else escalates to a human | MVP |
| FR7 | Human approval gate before any action runs | MVP |
| FR8 | Verification: after the action, confirm error rate and latency recovered using only post-action traffic | MVP |
| FR9 | Notifications (Slack webhook or stdout) at diagnosis and at resolution | MVP |
| FR10 | Incident timeline API (every tool call, decision and state change) | MVP |
| FR11 | Open a GitHub PR with a code patch and run CI | Stretch |
| FR12 | Slack approve/reject buttons | Stretch |
| FR13 | Dashboard (incident list, agent reasoning, before/after graph) | Stretch |
| FR14 | Semantic search over past incidents (embeddings) | Stretch |
| FR15 | Correlate several alerts into one incident | Stretch |

## 4. Reliability requirements (what judges probe)

- **Idempotency:** alert ids are recorded; approval transitions are atomic (double-click runs the action once).
- **Retries:** exponential backoff with jitter on every LLM call; incident-level retries with backoff, then escalate to a human after `MAX_ATTEMPTS`.
- **Fallback:** if the primary model fails after retries, fall back to a local model.
- **Crash recovery:** incidents stuck in `investigating` are re-queued after `STALE_SECONDS`.
- **Safety:** secrets and emails redacted before any text reaches the model; file reads confined to allowed code directories; tool output treated as untrusted (prompt-injection aware); low-confidence diagnoses never propose an action.
- **Honest failure:** if verification fails, the incident is marked `failed` and escalated, not silently closed.

## 5. Observability requirements

- Append-only `events` table: every state change, tool call (args and result preview), diagnosis and verification result.
- Per-incident timeline via `GET /incidents/{id}`.
- Token and call counters on the LLM client (feeds cost-per-incident in the eval harness).

## 6. Failure scenarios (demo + eval)

| Scenario | Symptom | Expected diagnosis | Expected action |
|----------|---------|--------------------|-----------------|
| `bad_deploy` | 500s, `KeyError: 'pct'` | New coupon format vs old parser, right after a deploy | `rollback_deploy` |
| `missing_env` | 500s, missing env var | Config deploy referenced an unset variable | `rollback_deploy` |
| `db_pool_exhausted` | 503s, QueuePool timeout | Connection pool exhausted, no recent deploy | `restart_service` |
| `downstream_timeout` | 504s | Payment gateway timing out | `restart_service` (or escalate) |
| `slow_query` | 200s but p95 high | Missing index, seq scan | Escalate (needs a code/DB fix: PR stretch goal) |

## 7. Success metrics (eval harness, to build)

Run each scenario N times and report: root-cause accuracy, time to diagnosis, fix success rate, escalation rate, cost/tokens per incident, and the same scenarios against a baseline human time (e.g. 20-30 min).

## 8. Milestones

1. **M0 (done in scaffold):** demo app + fault injector, alert pipeline, store, agent skeleton, offline tests.
2. **M1:** run against a real model (Gemini key + Ollama fallback); tune the prompt on all five scenarios.
3. **M2:** eval harness with numbers.
4. **M3:** Slack notifications with approve buttons, or a small dashboard.
5. **M4:** PR-based fix for `slow_query` (real code change + CI).
6. **M5:** demo script, recorded backup video, slides with the eval numbers.

## 9. Open questions

- Deadline and team size (decides how many stretch items fit).
- Is the target a fake demo app (current plan) or a real system from your team/college?
