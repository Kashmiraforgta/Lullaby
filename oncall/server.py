"""Webhook + incident API.  Run: uvicorn oncall.server:app --port 8000"""
from __future__ import annotations

import hmac
from typing import Any

from fastapi import BackgroundTasks, Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from oncall import actions
from oncall.alerts import normalize
from oncall.config import get_settings
from oncall.store import Store


def create_app() -> FastAPI:
    settings = get_settings()
    store = Store(settings.db_path)
    app = FastAPI(title="on-call AI engineer")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.post("/webhook/alert")
    def webhook(payload: dict[str, Any] = Body(...), x_webhook_token: str = Header(default="")) -> dict:
        if settings.webhook_token and not hmac.compare_digest(x_webhook_token, settings.webhook_token):
            raise HTTPException(401, "bad webhook token")
        try:
            alerts = normalize(payload)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        results = []
        for alert in alerts:
            incident_id, created = store.ingest_alert(alert)
            results.append({"incident_id": incident_id, "created": created})
        return {"results": results}

    @app.get("/incidents")
    def list_incidents(limit: int = 50) -> list:
        return store.list_incidents(min(max(limit, 1), 200))

    @app.get("/incidents/{incident_id}")
    def get_incident(incident_id: int) -> dict:
        incident = store.get_incident(incident_id)
        if incident is None:
            raise HTTPException(404, "incident not found")
        return {**incident, "events": store.events(incident_id)}

    @app.post("/incidents/{incident_id}/approve")
    def approve(incident_id: int, background: BackgroundTasks, who: str = "api") -> dict:
        incident = store.get_incident(incident_id)
        if incident is None:
            raise HTTPException(404, "incident not found")
        if not actions.approve(store, incident_id, who):
            raise HTTPException(409, f"incident is '{incident['status']}', not awaiting approval")
        background.add_task(actions.execute_and_verify, store, settings, incident_id)
        return {"incident_id": incident_id, "status": "remediating"}

    @app.post("/incidents/{incident_id}/reject")
    def reject(incident_id: int, who: str = "api") -> dict:
        if store.get_incident(incident_id) is None:
            raise HTTPException(404, "incident not found")
        if not actions.reject(store, incident_id, who):
            raise HTTPException(409, "incident is not awaiting approval")
        return {"incident_id": incident_id, "status": "rejected"}

    # ── Slack interactive callback ────────────────────────────────────────────
    @app.post("/slack/interact")
    async def slack_interact(request: Request, background: BackgroundTasks) -> Any:
        """Receive Slack button clicks (approve / reject)."""
        try:
            from oncall import slack as slack_mod
        except ImportError:
            raise HTTPException(500, "Slack integration not available")

        body = await request.body()
        ts = request.headers.get("X-Slack-Request-Timestamp", "0")
        sig = request.headers.get("X-Slack-Signature", "")
        if not slack_mod.verify_signature(body, ts, sig):
            raise HTTPException(403, "invalid Slack signature")

        try:
            interaction = slack_mod.parse_interaction(body)
        except Exception as exc:
            raise HTTPException(400, f"could not parse payload: {exc}") from exc

        iid = interaction["incident_id"]
        who = interaction.get("user", "slack-user")
        incident = store.get_incident(iid)
        if incident is None:
            return JSONResponse({"text": f"Incident #{iid} not found."})

        if interaction["action"] == "approve":
            if not actions.approve(store, iid, who):
                return JSONResponse({"text": f"Incident #{iid} is already {incident['status']}."})
            background.add_task(actions.execute_and_verify, store, settings, iid)
            return JSONResponse({"text": f":white_check_mark: Approved by {who}. Running the fix…"})
        elif interaction["action"] == "reject":
            if not actions.reject(store, iid, who):
                return JSONResponse({"text": f"Incident #{iid} is already {incident['status']}."})
            return JSONResponse({"text": f":x: Rejected by {who}."})
        else:
            return JSONResponse({"text": f"Unknown action: {interaction['action']}"})

    return app


app = create_app()
