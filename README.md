# On-call AI Engineer (Homingo B3)

Watches a running service, finds the root cause of a failure, proposes a fix, waits for one human approval,
executes it, and **verifies recovery from post-fix traffic only**. See `REQUIREMENTS.md` for scope and milestones.

```
watchdog / Alertmanager --> POST /webhook/alert --> dedupe + idempotency --> SQLite queue
      --> worker: LLM agent (search_logs, query_metrics, get_recent_deploys, read_file, search_past_incidents)
      --> diagnosis (evidence + confidence) --> notify --> POST /incidents/{id}/approve
      --> execute allowlisted action --> verify (error rate + p95 on post-fix requests) --> resolved | failed
```

## Layout

| Path | What |
|------|------|
| `demo_app/` | The "victim" checkout service, 5 injectable faults, traffic generator |
| `oncall/store.py` | Incidents, audit trail, alert idempotency, work queue (SQLite) |
| `oncall/agent.py`, `tools.py`, `llm.py` | Investigation loop, tools, Gemini/Ollama wrapper with retry + fallback |
| `oncall/actions.py` | Allowlist, approval gate, executors (the seam to swap for real infra), verification |
| `oncall/server.py`, `worker.py`, `watchdog.py` | Webhook + API, queue worker, demo alert source |
| `tests/` | Offline test suite (no network, no API key) |

## Setup

```
python -m venv .venv
.venv\Scripts\activate          # Windows;  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # macOS/Linux: cp .env.example .env   then add GEMINI_API_KEY
python -m unittest -v           # works before any API key exists
```

Local fallback model: install Ollama, then `ollama pull qwen2.5:7b`. Check your GPU memory with `nvidia-smi`;
8 GB VRAM fits a 7-8B model, 12 GB+ can try a 14B.

## Run the demo (5 terminals)

```
uvicorn demo_app.app:app --port 8001          # 1. the service being watched
uvicorn oncall.server:app --port 8000         # 2. webhook + API
python -m oncall.worker                       # 3. agent worker
python -m oncall.watchdog                     # 4. alert source
python -m demo_app.inject bad_deploy          # 5. break it...
python -m demo_app.traffic --n 200 --rps 10   #    ...and send traffic
```

Approve the proposed fix, then send more traffic so verification has requests to judge:

```
curl -X POST localhost:8000/incidents/1/approve
python -m demo_app.traffic --n 100 --rps 10
curl localhost:8000/incidents/1               # full timeline: every tool call, decision, verification
```

Faults: `bad_deploy`, `missing_env`, `db_pool_exhausted`, `downstream_timeout`, `slow_query`
(`python -m demo_app.inject list`). `slow_query` has no safe automatic action yet, so it escalates to a human:
that is the target for the PR-based fix milestone.

## Evaluation (the numbers for your slides)

Runs every fault in-process (no servers needed, only Ollama or a Gemini key), lets the agent diagnose, auto-approves,
executes, and checks real recovery. Results land in `evals/results/` as `.md` (for slides) and `.json` (full timelines).

```
python -m evals.run_eval --runs 1                                   # quick smoke run, all 5 faults
python -m evals.run_eval --runs 3                                   # the real run: 15 incidents
python -m evals.run_eval --runs 3 --model gemini/gemini-2.5-flash   # same faults, other model, to compare
python -m evals.run_eval --scenarios bad_deploy --runs 1            # one fault only
```

Stop the demo servers first so the worker tab doesn't compete for the model. Keep `LLM_FALLBACK_MODEL` empty
while evaluating, so a fallback model does not hide the primary model's failures.
The manual-response baseline (default 25 min) is an assumption: change it with `--baseline-minutes` and say so on the slide.

## Known limits (honest list)

- The executors only act on the demo app. Real targets need real executors (kubectl, docker, GitHub revert PR).
- Metrics come from request logs, not Prometheus. Same questions, no extra infra.
- Past-incident search is keyword overlap, not embeddings.
- The agent has not yet been run against a real model; prompt tuning on all five faults is milestone M1.
