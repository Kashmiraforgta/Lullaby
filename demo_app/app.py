"""FastAPI wrapper around the demo service.  Run: uvicorn demo_app.app:app --port 8001"""
from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI
from fastapi.responses import JSONResponse

from demo_app.service import handle_checkout
from oncall.config import get_settings

app = FastAPI(title="demo-checkout")


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/checkout")
def checkout_get() -> JSONResponse:
    status, body = handle_checkout(get_settings())
    return JSONResponse(body, status_code=status)


@app.post("/checkout")
def checkout_post(order: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
    status, body = handle_checkout(get_settings(), order)
    return JSONResponse(body, status_code=status)
