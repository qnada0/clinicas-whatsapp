"""Resumo diário para a dona (19h no fuso da clínica, uma vez por dia)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import TIMESTAMP, insert
from sqlalchemy.orm import Session

from clinicas.conversa.contexto import ConfigBot
from clinicas.db import tenant_session
from clinicas.models import Agendamento, Conversa, Empresa, Lead, ResumoEnviado
from clinicas.whatsapp.client import Mensageiro

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Numeros:
    leads: int
    agendados: int
    amanha_total: int
    amanha_confirmados: int
    cancelamentos: int
    esperando_humano: int
    devolvidas_timeout: int

    def texto(self, nome: str) -> str:
        return (
            f"Resumo de hoje da {nome}:\n"
            f"• {self.leads} novos contatos\n"
            f"• {self.agendados} avaliações agendadas pelo WhatsApp\n"
            f"• Amanhã: {self.amanha_confirmados} de {self.amanha_total} confirmadas\n"
            f"• {self.cancelamentos} cancelamentos\n"
            f"• {self.esperando_humano} conversas esperando a equipe"
            + (f" ({self.devolvidas_timeout} voltaram ao bot sem resposta)" if self.devolvidas_timeout else "")
        )


def calcular(s: Session, tz: ZoneInfo, agora: datetime) -> Numeros:
    local = agora.astimezone(tz)
    ini_hoje = local.replace(hour=0, minute=0, second=0, microsecond=0)
    ini_amanha, ini_depois = ini_hoje + timedelta(days=1), ini_hoje + timedelta(days=2)

    def contar(*filtros) -> int:
        return s.scalar(select(func.count()).where(and_(*filtros))) or 0

    amanha = [Agendamento.status == "agendado", Agendamento.inicio >= ini_amanha, Agendamento.inicio < ini_depois]
    return Numeros(
        leads=contar(Lead.criado_em >= ini_hoje, Lead.criado_em < ini_amanha),
        agendados=contar(Agendamento.origem == "whatsapp", Agendamento.criado_em >= ini_hoje,
                         Agendamento.criado_em < ini_amanha),
        amanha_total=contar(*amanha),
        amanha_confirmados=contar(*amanha, Agendamento.status_confirmacao == "confirmado"),
        cancelamentos=contar(Agendamento.cancelado_em >= ini_hoje, Agendamento.cancelado_em < ini_amanha),
        esperando_humano=contar(Conversa.modo == "humano"),
        devolvidas_timeout=contar(
            Conversa.contexto["devolvida_por_timeout_em"].astext.cast(TIMESTAMP(timezone=True)) >= ini_hoje
        ),
    )


def enviar(empresa_id: int, mensageiro: Mensageiro, agora: datetime, forcar: bool = False) -> bool:
    with tenant_session(empresa_id) as s:
        empresa = s.get(Empresa, empresa_id)
        cfg = ConfigBot.de_dict(empresa.config_bot)
        tz = ZoneInfo(empresa.fuso)
        if not empresa.telefone_dona:
            return False
        local = agora.astimezone(tz)
        if not forcar and local.strftime("%H:%M") < cfg.hora_resumo:
            return False
        if not forcar:
            novo = s.execute(
                insert(ResumoEnviado)
                .values(empresa_id=empresa_id, dia=local.date())
                .on_conflict_do_nothing(index_elements=[ResumoEnviado.empresa_id, ResumoEnviado.dia])
                .returning(ResumoEnviado.id)
            ).scalar_one_or_none()
            if novo is None:
                return False
        numeros = calcular(s, tz, agora)
        janela_dona = s.scalar(
            select(Conversa.janela_24h_expira_em).where(Conversa.wa_phone == empresa.telefone_dona)
        )
        phone_number_id, dona, nome = empresa.wa_phone_number_id, empresa.telefone_dona, empresa.nome

    try:
        if janela_dona and janela_dona > agora:
            mensageiro.enviar_texto(phone_number_id, dona, numeros.texto(nome))
        else:
            # Template de utilidade; ordem: leads, agendados, confirmados amanhã, total amanhã,
            # cancelamentos, esperando equipe.
            mensageiro.enviar_template(
                phone_number_id, dona, cfg.template_resumo,
                parametros=[str(v) for v in (numeros.leads, numeros.agendados, numeros.amanha_confirmados,
                                             numeros.amanha_total, numeros.cancelamentos, numeros.esperando_humano)],
            )
    except Exception:
        logger.exception("falha no resumo da empresa %s", empresa_id)
        return False
    return True
