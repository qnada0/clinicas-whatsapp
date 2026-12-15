"""Converte o payload do webhook da Cloud API em eventos simples.

Percorre todas as entries e changes do POST, já que a Meta pode agrupar vários
eventos numa mesma entrega.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator, Optional


@dataclass(frozen=True)
class MensagemRecebida:
    phone_number_id: str
    wa_message_id: str
    wa_phone: str
    nome_perfil: Optional[str]
    tipo: str  # texto | botao | lista | audio | imagem | outro...
    texto: Optional[str]
    payload: Optional[str]  # id do botão ou da linha da lista
    recebida_em: datetime


_TIPOS_MIDIA = {
    "audio": "audio",
    "image": "imagem",
    "video": "video",
    "sticker": "figurinha",
    "document": "documento",
    "location": "localizacao",
    "contacts": "contato",
    "reaction": "reacao",
}


def normalizar_telefone(numero: str) -> str:
    return "".join(c for c in numero if c.isdigit())


def _timestamp(msg: dict[str, Any]) -> datetime:
    try:
        return datetime.fromtimestamp(int(msg["timestamp"]), tz=timezone.utc)
    except (KeyError, ValueError, TypeError):
        return datetime.now(timezone.utc)


def _converter(msg: dict[str, Any], phone_number_id: str, nomes: dict[str, str]) -> Optional[MensagemRecebida]:
    wa_id = msg.get("id")
    origem = msg.get("from")
    if not wa_id or not origem:
        return None
    tipo_meta = msg.get("type", "unknown")
    texto: Optional[str] = None
    payload: Optional[str] = None

    if tipo_meta == "text":
        tipo = "texto"
        texto = (msg.get("text") or {}).get("body")
    elif tipo_meta == "button":  # resposta rápida de template
        tipo = "botao"
        botao = msg.get("button") or {}
        texto, payload = botao.get("text"), botao.get("payload")
    elif tipo_meta == "interactive":
        inter = msg.get("interactive") or {}
        if inter.get("type") == "list_reply":
            tipo = "lista"
            resp = inter.get("list_reply") or {}
        else:
            tipo = "botao"
            resp = inter.get("button_reply") or {}
        texto, payload = resp.get("title"), resp.get("id")
    else:
        tipo = _TIPOS_MIDIA.get(tipo_meta, "outro")

    telefone = normalizar_telefone(origem)
    return MensagemRecebida(
        phone_number_id=phone_number_id,
        wa_message_id=wa_id,
        wa_phone=telefone,
        nome_perfil=nomes.get(telefone),
        tipo=tipo,
        texto=texto,
        payload=payload,
        recebida_em=_timestamp(msg),
    )


def extrair_mensagens(body: dict[str, Any]) -> Iterator[MensagemRecebida]:
    """Eventos de status (entregue/lido) e formatos desconhecidos são ignorados."""
    if not isinstance(body, dict) or body.get("object") != "whatsapp_business_account":
        return
    for entry in body.get("entry") or []:
        for change in entry.get("changes") or []:
            if change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            phone_number_id = (value.get("metadata") or {}).get("phone_number_id")
            if not phone_number_id:
                continue
            nomes = {
                normalizar_telefone(c.get("wa_id", "")): (c.get("profile") or {}).get("name")
                for c in value.get("contacts") or []
            }
            for msg in value.get("messages") or []:
                convertido = _converter(msg, phone_number_id, nomes)
                if convertido:
                    yield convertido
