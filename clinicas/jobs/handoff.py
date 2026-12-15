"""Devolve ao bot conversas em modo humano sem resposta da equipe."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import JSONB

from clinicas.conversa.contexto import ConfigBot
from clinicas.conversa.repositorio import registrar_saida
from clinicas.db import tenant_session
from clinicas.models import Conversa, Empresa
from clinicas.whatsapp.client import Mensageiro

logger = logging.getLogger(__name__)
TEXTO_VOLTA = "Oi! Ainda posso te ajudar por aqui 😊 Se quiser, já vejo horários para sua avaliação."


def devolver_ao_bot(empresa_id: int, mensageiro: Mensageiro, agora: datetime) -> int:
    with tenant_session(empresa_id) as s:
        empresa = s.get(Empresa, empresa_id)
        cfg = ConfigBot.de_dict(empresa.config_bot)
        limite = agora - timedelta(hours=cfg.handoff_timeout_horas)
        devolvidas = s.execute(
            update(Conversa)
            .where(Conversa.modo == "humano", Conversa.humano_desde <= limite)
            .values(
                modo="bot",
                humano_desde=None,
                contexto=Conversa.contexto.op("||")(
                    func.jsonb_build_object("devolvida_por_timeout_em", agora.isoformat()).cast(JSONB)
                ),
            )
            .returning(Conversa.id, Conversa.wa_phone, Conversa.janela_24h_expira_em)
        ).all()
        phone_number_id = empresa.wa_phone_number_id

    avisadas = []
    for conversa_id, wa_phone, janela in devolvidas:
        if janela and janela > agora:  # fora da janela só template; não vale gastar
            try:
                wa_id = mensageiro.enviar_texto(phone_number_id, wa_phone, TEXTO_VOLTA)
                avisadas.append((conversa_id, wa_id))
            except Exception:
                logger.exception("falha ao avisar volta ao bot, conversa %s", conversa_id)
    if avisadas:
        with tenant_session(empresa_id) as s:
            for conversa_id, wa_id in avisadas:
                registrar_saida(s, empresa_id, conversa_id, TEXTO_VOLTA, wa_message_id=wa_id)
    return len(devolvidas)


def devolver_manual(empresa_id: int, conversa_id: int) -> bool:
    """Equipe devolve a conversa ao bot (CLI hoje; painel/coexistência depois)."""
    with tenant_session(empresa_id) as s:
        r = s.execute(
            update(Conversa)
            .where(Conversa.id == conversa_id, Conversa.modo == "humano")
            .values(modo="bot", humano_desde=None, falhas_seguidas=0)
            .returning(Conversa.id)
        ).scalar_one_or_none()
    return r is not None
