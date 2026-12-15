"""API das clínicas (processo separado do BarberOS).

Rodar: uvicorn clinicas.main:app --port 8010
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from clinicas.db import verificar_papel_seguro
from clinicas.whatsapp.webhook import router as webhook_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    verificar_papel_seguro()
    yield


def criar_app(verificar_papel: bool = True) -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    app = FastAPI(title="Andrade Automações — Clínicas", lifespan=lifespan if verificar_papel else None)
    app.include_router(webhook_router)

    @app.get("/clinicas/health")
    def health():
        return {"ok": True}

    return app


app = criar_app()
