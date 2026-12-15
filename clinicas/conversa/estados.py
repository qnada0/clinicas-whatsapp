"""Máquina de estados da conversa. O LLM conduz a linguagem; quem muda o estado
é o código, e só pelas transições abaixo. `modo` (bot/humano) é separado do
estado: o handoff pausa o bot sem perder em que ponto a conversa estava."""
from __future__ import annotations

from enum import Enum


class Estado(str, Enum):
    NOVO = "novo"
    QUALIFICANDO = "qualificando"
    OFERECENDO_HORARIOS = "oferecendo_horarios"
    AGENDADO = "agendado"
    CONFIRMADO = "confirmado"


TRANSICOES: dict[Estado, set[Estado]] = {
    Estado.NOVO: {Estado.QUALIFICANDO, Estado.OFERECENDO_HORARIOS},
    Estado.QUALIFICANDO: {Estado.OFERECENDO_HORARIOS},
    Estado.OFERECENDO_HORARIOS: {Estado.AGENDADO, Estado.QUALIFICANDO},
    Estado.AGENDADO: {Estado.CONFIRMADO, Estado.OFERECENDO_HORARIOS, Estado.QUALIFICANDO},
    Estado.CONFIRMADO: {Estado.OFERECENDO_HORARIOS, Estado.QUALIFICANDO},
}


class TransicaoInvalida(ValueError):
    pass


def transicionar(atual: str, novo: Estado) -> str:
    atual_e = Estado(atual)
    if novo == atual_e or novo in TRANSICOES[atual_e]:
        return novo.value
    raise TransicaoInvalida(f"{atual_e.value} -> {novo.value}")
