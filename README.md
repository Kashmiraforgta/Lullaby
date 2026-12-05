# On-call AI Engineer (Homingo B3)

> Watches a running service, finds the root cause of a failure, proposes a fix, waits for one human approval, executes it, and **verifies recovery from post-fix traffic only**.

```
alert fired
  → dedupe + idempotency → SQLite queue
  → LLM agent (search_logs, query_metrics, get_recent_deploys, read_file, search_past_incidents)
  → structured diagnosis (root cause, confidence, cited evidence)
  → notify (stdout / Slack with Approve/Reject buttons)
  → human approves → execute allowlisted action
  → verify: error rate + p95 on post-fix requests only
  → RESOLVED or FAILED (escalate to human)
```

## Eval results (qwen2.5:7b via Ollama, local GPU, 15 runs)

| Scenario | Correct action | Cause identified | Auto-resolved |
|----------|---------------|-----------------|---------------|
| bad_deploy | 3/3 | 3/3 | 3/3 |
| missing_env | 3/3 | 3/3 | 3/3 |
| db_pool_exhausted | 3/3 | 3/3 | 3/3 |
| downstream_timeout | 3/3 | 3/3 | 2/3 (1 escalated to a human, which is acceptable) |
| slow_query | 3/3 | 3/3 | 0/3 (escalated correctly: needs a code or index change) |
| **Overall** | **15/15 (100%)** | **15/15 (100%)** | **11/15** (the other 4 were escalated; none acted wrongly) |

**Median time to diagnosis: 29 seconds. Median time from alert to verified recovery: ~35 seconds.**
Against an *assumed* 25-minute manual response (an assumption, not a measurement), that is roughly
24 minutes saved per auto-resolved incident.

> **Caveats:** the prompt and safety guards were tuned on these same five faults; 3 runs per fault
> on one small local model shows a trend, not a guarantee; the faults are synthetic and run against
> a demo service; cause correctness is a keyword check.
> Full results: `evals/results/`

---

## Project layout

| Path | What |
|------|------|
| `demo_app/` | "Victim" checkout service, 5 injectable faults, traffic generator |
| `oncall/store.py` | Incidents, audit trail, alert idempotency, work queue (SQLite) |
| `oncall/agent.py` | Investigation loop with tool-calling, safety guards, diagnosis validation |
| `oncall/tools.py` | Five agent tools: logs, metrics, deploys, source code, past incidents |
| `oncall/llm.py` | LiteLLM wrapper — retry, fallback, token counting |
| `oncall/actions.py` | Action allowlist, approval gate, executors, post-fix verification |
| `oncall/server.py` | Webhook + incident API (FastAPI) |
| `oncall/worker.py` | Queue worker — claims incidents, runs the agent |
| `oncall/watchdog.py` | Lightweight alert source (no Prometheus needed) |
| `oncall/slack.py` | Block-kit messages with interactive Approve/Reject buttons |
| `oncall/github_pr.py` | Opens a GitHub PR with the missing-index migration (slow_query fix) |
| `oncall/check_setup.py` | Pre-flight config check |
| `dashboard/app.py` | Streamlit dashboard: incident list, agent reasoning, live metrics |
| `evals/` | Evaluation harness — inject fault, diagnose, score, report |
| `tests/` | 45 offline tests (no network, no API key needed) |

---

## Setup

```
python -m venv .venv
.venv\Scripts\activate        # Windows
pip install -r requirements.txt
copy .env.example .env
python -m oncall.check_setup  # verify config before running anything
python -m unittest -v         # 45 tests, all offline
```

### Model options (pick one, set in `.env`)

**Ollama (local, recommended for demos — no key, no rate limits, works offline):**
```
ollama serve
ollama pull qwen2.5:7b        # ~4 GB, fits in 8 GB VRAM
# or for better quality if you have 12+ GB VRAM:
ollama pull qwen2.5:14b
```
```
LLM_MODEL=ollama/qwen2.5:7b
```

**OpenRouter (free cloud option):**
Sign up at [openrouter.ai](https://openrouter.ai), create a key, then:
```
LLM_MODEL=openrouter/meta-llama/llama-3.3-70b-instruct
OPENROUTER_API_KEY=sk-or-your-key
```

**Any other LiteLLM provider:** change `LLM_MODEL` to any supported model string.
See [docs.litellm.ai/docs/providers](https://docs.litellm.ai/docs/providers).

---

## Run the demo

### Option A — Single terminal (fastest, in-process, no servers needed)

```
python demo.py bad_deploy           # inject → investigate → approve → verify
python demo.py missing_env
python demo.py db_pool_exhausted
python demo.py downstream_timeout
python demo.py slow_query           # agent correctly escalates (no index fix without GitHub)
python demo.py --list               # show all fault modes
```

### Option B — Live 5-terminal demo with dashboard

```
# terminal 1 — demo service
uvicorn demo_app.app:app --port 8001

# terminal 2 — webhook + API
uvicorn oncall.server:app --port 8000

# terminal 3 — agent worker
python -m oncall.worker

# terminal 4 — alert source
python -m oncall.watchdog

# terminal 5 — dashboard
pip install streamlit pandas
streamlit run dashboard/app.py      # opens at localhost:8501
```

Inject a fault and send traffic:
```
python -m demo_app.inject bad_deploy
python -m demo_app.traffic --n 200 --rps 10
```

Approve via dashboard, Slack, or curl:
```
curl -X POST localhost:8000/incidents/1/approve
python -m demo_app.traffic --n 100 --rps 10   # post-fix traffic for verification
curl localhost:8000/incidents/1               # full event timeline
```

### Option C — Docker Compose

```
docker compose up --build
```

Dashboard: http://localhost:8501. Inject faults from your host:
```
python -m demo_app.inject bad_deploy
python -m demo_app.traffic --n 200 --rps 10 --url http://localhost:8001/checkout
```

---

## Fault modes

| Mode | What breaks | Symptom | Expected action |
|------|-------------|---------|-----------------|
| `bad_deploy` | `KeyError: 'pct'` in coupon parser | 500s on all requests | `rollback_deploy` |
| `missing_env` | Missing `PAYMENT_API_URL_V2` | 500s, ConfigError | `rollback_deploy` |
| `db_pool_exhausted` | QueuePool timeout | 503s | `restart_service` |
| `downstream_timeout` | Payment gateway timeout | 504s | `restart_service` |
| `slow_query` | Seq scan, no index | High p95 latency, 2xx | Escalate / `open_pr` |

Clear any fault: `python -m demo_app.inject none`

---

## Evaluation

```
python -m evals.run_eval --runs 3                    # all 5 faults, 15 total runs
python -m evals.run_eval --runs 1                    # quick smoke test
python -m evals.run_eval --scenarios bad_deploy      # one fault only
```

No servers needed. Approval is automatic. Results saved to `evals/results/` as `.md` and `.json`.

---

## Optional integrations

**Slack interactive buttons** — set in `.env`:
```
SLACK_BOT_TOKEN=xoxb-...        # bot token (scopes: chat:write, chat:write.public)
SLACK_CHANNEL=#oncall
SLACK_SIGNING_SECRET=...        # from App settings → Basic Information
```
Point Slack's interactivity request URL to `https://your-server/slack/interact`.

**GitHub PR for slow_query** — set in `.env`:
```
GITHUB_TOKEN=ghp_...            # needs repo write access
GITHUB_REPO=owner/repo
```
When the agent diagnoses a missing index it opens a PR with:
```sql
CREATE INDEX IF NOT EXISTS idx_orders_customer_id ON orders(customer_id);
```

**Public URL for demos** — expose locally with ngrok:
```
ngrok http 8000    # API
ngrok http 8501    # dashboard
```

---

## Safety properties

- **Idempotency:** the same alert delivered twice never creates two incidents or runs a fix twice.
- **Approval gate:** every action requires a human `POST /incidents/{id}/approve` before it runs.
- **Safety guards:** rollback requires a recent human-authored deploy; restart requires failing requests (5xx). These are code checks, not LLM judgment — a clever prompt cannot bypass them.
- **Verified recovery:** after the action, the system waits for post-fix traffic and confirms error rate and latency are within thresholds. A wrong fix is marked `failed` and escalated.
- **Confidence threshold:** diagnoses below 60% confidence never propose an action.
- **Redaction:** secrets and emails are stripped before any text reaches the model.
- **Crash recovery:** incidents stuck in `investigating` are re-queued automatically after 5 minutes.

---

## Known limits

- Executors act on the demo app only. Real targets need `kubectl rollout undo`, etc.
- Metrics come from request logs, not Prometheus.
- Past-incident search uses keyword overlap, not embeddings.
- Dashboard requires `pip install streamlit pandas` (kept out of core requirements).
- `open_pr` creates the migration file but does not run CI.
