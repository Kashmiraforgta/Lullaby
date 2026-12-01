"""Webhook + incident API.  Run: uvicorn oncall.server:app --port 8000"""
from __future__ import annotations

import hmac
from typing import Any

from fastapi import BackgroundTasks, Body, FastAPI, Header, HTTPException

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

    return app


app = create_app()
