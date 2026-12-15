from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from typing import Optional

from clinicas.conversa.repositorio import registrar_entrada
from clinicas.db import tenant_session
from clinicas.whatsapp.parser import MensagemRecebida

_contador = [0]


def payload_texto(pnid: str, de: str, texto: str, wamid: str, nome: str = "Maria", ts: int = 1790000000) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": pnid, "display_phone_number": "558100000000"},
                    "contacts": [{"wa_id": de, "profile": {"name": nome}}],
                    "messages": [{"from": de, "id": wamid, "timestamp": str(ts), "type": "text",
                                  "text": {"body": texto}}],
                },
            }],
        }],
    }


def assinar(corpo: bytes, segredo: str) -> str:
    return "sha256=" + hmac.new(segredo.encode(), corpo, hashlib.sha256).hexdigest()


def corpo_json(payload: dict) -> bytes:
    return json.dumps(payload).encode()


def entrada(empresa_id: int, de: str, texto: Optional[str], quando: datetime, tipo: str = "texto",
            payload: Optional[str] = None, nome: str = "Maria") -> int:
    """Grava mensagem de entrada e devolve o id da conversa."""
    from sqlalchemy import select

    from clinicas.models import Conversa

    _contador[0] += 1
    msg = MensagemRecebida("PNID", f"wamid.t{_contador[0]}", de, nome, tipo, texto, payload, quando)
    with tenant_session(empresa_id) as s:
        registrar_entrada(s, empresa_id, msg)
        return s.scalar(select(Conversa.id).where(Conversa.wa_phone == de))
