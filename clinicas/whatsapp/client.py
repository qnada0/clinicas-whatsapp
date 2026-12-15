"""Envio pela Cloud API. O phone_number_id é passado por chamada (um por
empresa), para atender várias clínicas com números diferentes."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol, Sequence

import httpx

# Limites da Meta para mensagens interativas.
MAX_TITULO_LINHA = 24
MAX_DESCRICAO_LINHA = 72
MAX_TEXTO_BOTAO = 20
MAX_LINHAS_LISTA = 10
MAX_BOTOES = 3
MAX_CORPO_INTERATIVO = 1024


@dataclass(frozen=True)
class OpcaoLista:
    id: str
    titulo: str
    descricao: str = ""


@dataclass(frozen=True)
class Botao:
    id: str
    titulo: str


class ErroGraphApi(RuntimeError):
    """Erro devolvido pela Graph API, com o que a Meta explica no corpo.

    Sem token, telefone ou conteúdo da mensagem: só status HTTP, código,
    subcódigo, tipo e o texto de erro da Meta, mais o que foi tentado (ex.:
    nome do template). Quem chama costuma fazer logger.exception, então a
    mensagem vai inteira para o log.
    """

    def __init__(self, status: int, contexto: str, erro: dict[str, Any]):
        self.status = status
        self.codigo = erro.get("code")
        self.subcodigo = erro.get("error_subcode")
        self.tipo = erro.get("type")
        self.mensagem = erro.get("message")
        self.detalhes = (erro.get("error_data") or {}).get("details")
        self.fbtrace_id = erro.get("fbtrace_id")
        partes = [f"HTTP {status}", contexto, f"code={self.codigo}"]
        if self.subcodigo is not None:
            partes.append(f"subcode={self.subcodigo}")
        if self.tipo:
            partes.append(f"type={self.tipo}")
        partes.append(f"message={self.mensagem!r}")
        if self.detalhes:
            partes.append(f"details={self.detalhes!r}")
        if self.fbtrace_id:
            partes.append(f"fbtrace_id={self.fbtrace_id}")
        super().__init__(" | ".join(partes))


def _contexto(payload: dict[str, Any]) -> str:
    tipo = payload.get("type", "?")
    if tipo == "template":
        t = payload.get("template") or {}
        return f"template={t.get('name')!r} idioma={(t.get('language') or {}).get('code')!r}"
    return f"tipo={tipo}"


def _corta(texto: str, limite: int) -> str:
    return texto if len(texto) <= limite else texto[: limite - 1] + "…"


class Mensageiro(Protocol):
    def enviar_texto(self, phone_number_id: str, para: str, texto: str) -> Optional[str]: ...

    def enviar_lista(
        self, phone_number_id: str, para: str, corpo: str, botao: str, opcoes: Sequence[OpcaoLista]
    ) -> Optional[str]: ...

    def enviar_botoes(
        self, phone_number_id: str, para: str, corpo: str, botoes: Sequence[Botao]
    ) -> Optional[str]: ...

    def enviar_template(
        self,
        phone_number_id: str,
        para: str,
        nome: str,
        parametros: Sequence[str] = (),
        payloads_botoes: Sequence[str] = (),
        idioma: str = "pt_BR",
    ) -> Optional[str]: ...


class CloudApi:
    def __init__(self, access_token: str, api_version: str, timeout: float = 15.0):
        self._token = access_token
        self._base = f"https://graph.facebook.com/{api_version}"
        self._client = httpx.Client(timeout=timeout)

    def _post(self, phone_number_id: str, payload: dict[str, Any]) -> Optional[str]:
        resp = self._client.post(
            f"{self._base}/{phone_number_id}/messages",
            json={"messaging_product": "whatsapp", **payload},
            headers={"Authorization": f"Bearer {self._token}"},
        )
        if resp.is_error:
            try:
                erro = (resp.json() or {}).get("error") or {}
            except ValueError:
                erro = {"message": resp.text[:300]}
            raise ErroGraphApi(resp.status_code, _contexto(payload), erro)
        mensagens = resp.json().get("messages") or []
        return mensagens[0].get("id") if mensagens else None

    def enviar_texto(self, phone_number_id: str, para: str, texto: str) -> Optional[str]:
        return self._post(phone_number_id, {"to": para, "type": "text", "text": {"body": texto}})

    def enviar_lista(self, phone_number_id, para, corpo, botao, opcoes):
        linhas = [
            {
                "id": o.id,
                "title": _corta(o.titulo, MAX_TITULO_LINHA),
                **({"description": _corta(o.descricao, MAX_DESCRICAO_LINHA)} if o.descricao else {}),
            }
            for o in list(opcoes)[:MAX_LINHAS_LISTA]
        ]
        return self._post(
            phone_number_id,
            {
                "to": para,
                "type": "interactive",
                "interactive": {
                    "type": "list",
                    "body": {"text": corpo},
                    "action": {
                        "button": _corta(botao, MAX_TEXTO_BOTAO),
                        "sections": [{"title": "Horários", "rows": linhas}],
                    },
                },
            },
        )

    def enviar_botoes(self, phone_number_id, para, corpo, botoes):
        return self._post(
            phone_number_id,
            {
                "to": para,
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": corpo},
                    "action": {
                        "buttons": [
                            {"type": "reply", "reply": {"id": b.id, "title": _corta(b.titulo, MAX_TEXTO_BOTAO)}}
                            for b in list(botoes)[:MAX_BOTOES]
                        ]
                    },
                },
            },
        )

    def enviar_template(self, phone_number_id, para, nome, parametros=(), payloads_botoes=(), idioma="pt_BR"):
        componentes: list[dict[str, Any]] = []
        if parametros:
            componentes.append(
                {"type": "body", "parameters": [{"type": "text", "text": p} for p in parametros]}
            )
        for i, payload in enumerate(payloads_botoes):
            componentes.append(
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": str(i),
                    "parameters": [{"type": "payload", "payload": payload}],
                }
            )
        return self._post(
            phone_number_id,
            {
                "to": para,
                "type": "template",
                "template": {"name": nome, "language": {"code": idioma}, "components": componentes},
            },
        )


@dataclass
class MensageiroFake:
    """Guarda o que seria enviado. Usado nos testes e em `cli simular`."""

    enviados: list[dict[str, Any]] = field(default_factory=list)
    falhar: bool = False

    def _registra(self, **dados: Any) -> str:
        if self.falhar:
            raise RuntimeError("falha simulada de envio")
        self.enviados.append(dados)
        return f"wamid.fake.{uuid.uuid4().hex}"

    def enviar_texto(self, phone_number_id, para, texto):
        return self._registra(tipo="texto", phone_number_id=phone_number_id, para=para, texto=texto)

    def enviar_lista(self, phone_number_id, para, corpo, botao, opcoes):
        return self._registra(
            tipo="lista", phone_number_id=phone_number_id, para=para, texto=corpo, opcoes=list(opcoes)
        )

    def enviar_botoes(self, phone_number_id, para, corpo, botoes):
        return self._registra(
            tipo="botoes", phone_number_id=phone_number_id, para=para, texto=corpo, botoes=list(botoes)
        )

    def enviar_template(self, phone_number_id, para, nome, parametros=(), payloads_botoes=(), idioma="pt_BR"):
        return self._registra(
            tipo="template",
            phone_number_id=phone_number_id,
            para=para,
            nome=nome,
            parametros=list(parametros),
            payloads=list(payloads_botoes),
        )
