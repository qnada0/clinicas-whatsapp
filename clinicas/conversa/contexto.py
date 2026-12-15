"""Contexto confiável de uma conversa e configuração por clínica.

O contexto é montado pelo orquestrador a partir do banco (tenant vindo do
webhook). Tools recebem este objeto; o LLM nunca fornece empresa ou telefone.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from clinicas.models import Conversa, Empresa

_HORARIO_PADRAO = {str(d): ["09:00", "19:00"] for d in range(5)} | {"5": ["09:00", "13:00"]}
_TURNOS_PADRAO = {"manha": ["06:00", "12:00"], "tarde": ["12:00", "18:00"], "noite": ["18:00", "23:59"]}


def _hora(valor: str) -> time:
    h, m = valor.split(":")
    return time(int(h), int(m))


@dataclass(frozen=True)
class ConfigBot:
    """Tudo que muda por clínica. Chaves ausentes em `empresas.config_bot`
    usam o padrão daqui."""

    tom: str = "acolhedor e objetivo"
    bairro: str = ""
    horario: dict[str, list[str]] = field(default_factory=lambda: dict(_HORARIO_PADRAO))
    turnos: dict[str, list[str]] = field(default_factory=lambda: dict(_TURNOS_PADRAO))
    passo_minutos: int = 30
    antecedencia_minima_horas: float = 2
    janela_max_dias: int = 14
    texto_handoff: str = "Vou chamar a equipe, já te respondem aqui."
    link_privacidade: str = ""
    handoff_timeout_horas: float = 12
    janela_silencio: tuple[str, str] = ("21:00", "08:00")
    hora_resumo: str = "19:00"
    modo_demo: bool = False
    template_lembrete: str = "lembrete_avaliacao"
    template_resumo: str = "resumo_diario"
    retencao_dias: int = 90

    @classmethod
    def de_dict(cls, dados: dict[str, Any] | None) -> "ConfigBot":
        dados = dict(dados or {})
        conhecidos = {f for f in cls.__dataclass_fields__}
        filtrado = {k: v for k, v in dados.items() if k in conhecidos}
        if "janela_silencio" in filtrado:
            filtrado["janela_silencio"] = tuple(filtrado["janela_silencio"])
        return cls(**filtrado)

    def expediente(self, dia_semana: int) -> tuple[time, time] | None:
        """dia_semana: 0 = segunda."""
        faixa = self.horario.get(str(dia_semana))
        if not faixa:
            return None
        return _hora(faixa[0]), _hora(faixa[1])

    def turno(self, nome: str) -> tuple[time, time] | None:
        faixa = self.turnos.get(nome)
        return (_hora(faixa[0]), _hora(faixa[1])) if faixa else None

    def em_silencio(self, momento_local: datetime) -> bool:
        inicio, fim = _hora(self.janela_silencio[0]), _hora(self.janela_silencio[1])
        t = momento_local.time()
        if inicio <= fim:
            return inicio <= t < fim
        return t >= inicio or t < fim


@dataclass
class Contexto:
    empresa: Empresa
    conversa: Conversa
    agora: datetime

    @property
    def empresa_id(self) -> int:
        return self.empresa.id

    @property
    def wa_phone(self) -> str:
        return self.conversa.wa_phone

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.empresa.fuso)

    @property
    def config(self) -> ConfigBot:
        return ConfigBot.de_dict(self.empresa.config_bot)
