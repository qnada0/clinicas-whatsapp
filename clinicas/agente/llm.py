"""Interface do LLM, independente de provedor.

O orquestrador conversa com `LLM.responder()` usando turnos genéricos; o
adaptador converte para o formato do provedor. Trocar de provedor = escrever
outro adaptador, sem mexer no orquestrador.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

import httpx


@dataclass(frozen=True)
class ChamadaTool:
    id: str
    nome: str
    argumentos: dict[str, Any]


@dataclass
class Turno:
    papel: str  # "cliente" | "assistente" | "resultado_tools"
    texto: str = ""
    chamadas: list[ChamadaTool] = field(default_factory=list)
    resultados: list[tuple[str, dict]] = field(default_factory=list)  # (id da chamada, resultado)


@dataclass
class RespostaLLM:
    texto: str
    chamadas: list[ChamadaTool]


class LLM(Protocol):
    def responder(self, system: str, turnos: Sequence[Turno], tools: Sequence[dict]) -> RespostaLLM: ...


class AnthropicLLM:
    """Adaptador para a Messages API da Anthropic (tool use)."""

    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, api_key: str, modelo: str, temperatura: float = 0.2, max_tokens: int = 400,
                 timeout: float = 30.0):
        if not api_key or not modelo:
            raise ValueError("CLINICAS_LLM_API_KEY e CLINICAS_LLM_MODEL são obrigatórios")
        self._headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        self._modelo = modelo
        self._temperatura = temperatura
        self._max_tokens = max_tokens
        self._client = httpx.Client(timeout=timeout)

    @staticmethod
    def _mensagens(turnos: Sequence[Turno]) -> list[dict]:
        msgs: list[dict] = []
        for t in turnos:
            if t.papel == "cliente":
                bloco = [{"type": "text", "text": t.texto}]
                papel = "user"
            elif t.papel == "assistente":
                bloco = ([{"type": "text", "text": t.texto}] if t.texto else []) + [
                    {"type": "tool_use", "id": c.id, "name": c.nome, "input": c.argumentos} for c in t.chamadas
                ]
                papel = "assistant"
            else:
                bloco = [
                    {"type": "tool_result", "tool_use_id": cid, "content": json.dumps(r, ensure_ascii=False, default=str)}
                    for cid, r in t.resultados
                ]
                papel = "user"
            if not bloco:
                continue
            if msgs and msgs[-1]["role"] == papel:
                msgs[-1]["content"].extend(bloco)
            else:
                msgs.append({"role": papel, "content": bloco})
        # A API exige começar com "user".
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        return msgs

    def responder(self, system, turnos, tools):
        resp = self._client.post(
            self.URL,
            headers=self._headers,
            json={
                "model": self._modelo,
                "system": system,
                "max_tokens": self._max_tokens,
                "temperature": self._temperatura,
                "tools": list(tools),
                "messages": self._mensagens(turnos),
            },
        )
        resp.raise_for_status()
        dados = resp.json()
        texto = "".join(b.get("text", "") for b in dados.get("content", []) if b.get("type") == "text")
        chamadas = [
            ChamadaTool(b["id"], b["name"], b.get("input") or {})
            for b in dados.get("content", [])
            if b.get("type") == "tool_use"
        ]
        return RespostaLLM(texto.strip(), chamadas)


class LLMRoteirizado:
    """LLM falso para testes: devolve respostas em sequência e guarda o que recebeu."""

    def __init__(self, respostas: Sequence[RespostaLLM]):
        self._respostas = list(respostas)
        self.chamadas_recebidas: list[dict] = []

    def responder(self, system, turnos, tools):
        self.chamadas_recebidas.append({"system": system, "turnos": list(turnos), "tools": list(tools)})
        if not self._respostas:
            return RespostaLLM("", [])
        return self._respostas.pop(0)


def criar_llm(provider: str, api_key: str, modelo: str) -> LLM:
    if provider == "anthropic":
        return AnthropicLLM(api_key, modelo)
    raise ValueError(f"Provedor de LLM não suportado: {provider}")
