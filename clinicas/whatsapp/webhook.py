"""Webhook da Cloud API: valida assinatura, grava e responde 200.

Nada de LLM nem envio aqui: o processamento é do worker. Assim o webhook
responde em milissegundos e a Meta não reenvia por timeout.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from starlette.concurrency import run_in_threadpool

from clinicas.config import get_settings
from clinicas.conversa.repositorio import empresa_por_phone_number_id, registrar_entrada
from clinicas.db import system_session, tenant_session
from clinicas.whatsapp.parser import extrair_mensagens

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/clinicas/webhook/whatsapp", tags=["clinicas-whatsapp"])


def assinatura_valida(corpo: bytes, cabecalho: str | None, app_secret: str) -> bool:
    if not cabecalho or not cabecalho.startswith("sha256="):
        return False
    esperado = hmac.new(app_secret.encode(), corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, cabecalho.removeprefix("sha256="))


@router.get("")
def verificar(
    hub_mode: str = Query(alias="hub.mode"),
    hub_verify_token: str = Query(alias="hub.verify_token"),
    hub_challenge: str = Query(alias="hub.challenge"),
):
    token = get_settings().whatsapp_verify_token
    if hub_mode == "subscribe" and hmac.compare_digest(hub_verify_token, token):
        return PlainTextResponse(hub_challenge)
    raise HTTPException(status_code=403, detail="verify token inválido")


def processar_corpo(body: dict) -> dict[str, int]:
    """Grava as mensagens do payload. Separado da rota para testes e CLI."""
    contagem = {"gravadas": 0, "duplicadas": 0, "sem_empresa": 0}
    empresas: dict[str, int | None] = {}
    for msg in extrair_mensagens(body):
        if msg.phone_number_id not in empresas:
            with system_session() as s:
                empresa = empresa_por_phone_number_id(s, msg.phone_number_id)
                empresas[msg.phone_number_id] = empresa.id if empresa else None
        empresa_id = empresas[msg.phone_number_id]
        if empresa_id is None:
            contagem["sem_empresa"] += 1
            logger.warning("phone_number_id sem empresa: %s", msg.phone_number_id)
            continue
        with tenant_session(empresa_id) as s:
            nova = registrar_entrada(s, empresa_id, msg)
        contagem["gravadas" if nova else "duplicadas"] += 1
    return contagem


@router.post("")
async def receber(request: Request):
    corpo = await request.body()
    if not assinatura_valida(
        corpo, request.headers.get("X-Hub-Signature-256"), get_settings().whatsapp_app_secret
    ):
        raise HTTPException(status_code=401, detail="assinatura inválida")
    try:
        body = json.loads(corpo)
    except json.JSONDecodeError:
        return {"status": "ignorado"}
    # Gravação síncrona e curta (1–2 INSERTs por mensagem), fora do event loop.
    contagem = await run_in_threadpool(processar_corpo, body)
    return {"status": "ok", **contagem}
