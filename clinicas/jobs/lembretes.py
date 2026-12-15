"""Lembrete de 24h: gerar (idempotente) e enviar (at-most-once)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from clinicas.conversa.contexto import ConfigBot
from clinicas.db import tenant_session
from clinicas.models import Agendamento, Cliente, Empresa, Lembrete, Procedimento
from clinicas.whatsapp.client import Mensageiro

logger = logging.getLogger(__name__)
DEMO_ATRASO = timedelta(seconds=60)
LOTE = 50


def _fora_do_silencio(momento: datetime, cfg: ConfigBot, tz) -> datetime:
    """Se o horário cair na janela de silêncio, empurra para o fim dela."""
    local = momento.astimezone(tz)
    if not cfg.em_silencio(local):
        return momento
    h, m = (int(x) for x in cfg.janela_silencio[1].split(":"))
    fim = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if fim <= local:
        fim += timedelta(days=1)
    return fim


def gerar(s: Session, empresa: Empresa, agora: datetime) -> int:
    cfg = ConfigBot.de_dict(empresa.config_bot)
    tz = ZoneInfo(empresa.fuso)
    ja_tem = exists().where(Lembrete.agendamento_id == Agendamento.id, Lembrete.tipo == "lembrete_24h")
    # Quem já confirmou (pelos botões da confirmação imediata) não recebe "você confirma?".
    filtro = [Agendamento.status == "agendado", Agendamento.status_confirmacao != "confirmado",
              Agendamento.inicio > agora, ~ja_tem]
    if cfg.modo_demo:
        filtro.append(Agendamento.criado_em >= agora - timedelta(hours=1))
    else:
        filtro += [
            Agendamento.inicio.between(agora + timedelta(hours=23), agora + timedelta(hours=25)),
            # quem agendou com menos de 24h já recebeu confirmação imediata
            Agendamento.inicio - Agendamento.criado_em >= timedelta(hours=24),
        ]
    criados = 0
    for ag in s.scalars(select(Agendamento).where(and_(*filtro))):
        if cfg.modo_demo:
            quando = ag.criado_em + DEMO_ATRASO
        else:
            quando = _fora_do_silencio(max(ag.inicio - timedelta(hours=24), agora), cfg, tz)
            if quando > ag.inicio - timedelta(hours=2):
                continue  # empurrado para perto demais da consulta; não vale mandar
        r = s.execute(
            insert(Lembrete)
            .values(empresa_id=empresa.id, agendamento_id=ag.id, tipo="lembrete_24h", agendado_para=quando)
            .on_conflict_do_nothing(index_elements=[Lembrete.agendamento_id, Lembrete.tipo])
            .returning(Lembrete.id)
        ).scalar_one_or_none()
        criados += r is not None
    return criados


def enviar(empresa_id: int, mensageiro: Mensageiro, agora: datetime) -> int:
    # 1) Reivindica o lote e grava enviado_em antes de enviar (at-most-once).
    with tenant_session(empresa_id) as s:
        empresa = s.get(Empresa, empresa_id)
        cfg = ConfigBot.de_dict(empresa.config_bot)
        tz = ZoneInfo(empresa.fuso)
        if cfg.em_silencio(agora.astimezone(tz)) and not cfg.modo_demo:
            return 0
        ids = (
            select(Lembrete.id)
            .join(Agendamento, Agendamento.id == Lembrete.agendamento_id)
            .where(
                Lembrete.tipo == "lembrete_24h",
                Lembrete.enviado_em.is_(None),
                Lembrete.agendado_para <= agora,
                Agendamento.status == "agendado",
                # pode ter confirmado entre gerar e enviar (no modo demo são ~60 s)
                Agendamento.status_confirmacao != "confirmado",
            )
            .order_by(Lembrete.agendado_para)
            .limit(LOTE)
            .with_for_update(of=Lembrete, skip_locked=True)
        )
        reivindicados = s.execute(
            update(Lembrete).where(Lembrete.id.in_(ids)).values(enviado_em=agora).returning(Lembrete.id)
        ).scalars().all()
        if not reivindicados:
            return 0
        dados = s.execute(
            select(Lembrete.id, Agendamento.id, Agendamento.inicio, Cliente.nome, Cliente.wa_phone, Procedimento.nome)
            .join(Agendamento, Agendamento.id == Lembrete.agendamento_id)
            .join(Cliente, Cliente.id == Agendamento.cliente_id)
            .join(Procedimento, Procedimento.id == Agendamento.procedimento_id)
            .where(Lembrete.id.in_(reivindicados))
        ).all()
        phone_number_id = empresa.wa_phone_number_id

    # 2) Envia fora da transação.
    erros: dict[int, str] = {}
    for lembrete_id, ag_id, inicio, nome, wa_phone, proc_nome in dados:
        local = inicio.astimezone(tz)
        try:
            # Ordem das variáveis do template: {{1}} nome, {{2}} procedimento, {{3}} data, {{4}} hora.
            mensageiro.enviar_template(
                phone_number_id,
                wa_phone,
                cfg.template_lembrete,
                parametros=[nome.split(" ")[0], proc_nome, f"{local:%d/%m}", f"{local:%H:%M}"],
                payloads_botoes=[f"CONFIRMAR:{ag_id}", f"REMARCAR:{ag_id}"],
            )
        except Exception as exc:
            logger.exception("falha no lembrete %s", lembrete_id)
            erros[lembrete_id] = str(exc)[:500]

    if erros:
        with tenant_session(empresa_id) as s:
            for lembrete_id, erro in erros.items():
                s.execute(update(Lembrete).where(Lembrete.id == lembrete_id).values(erro=erro))
    return len(dados) - len(erros)
