"""Retenção LGPD: apaga o conteúdo das mensagens antigas.

Mantém a linha (data, direção, tipo) para métricas; some o texto. Leads e
agendamentos ficam, conforme o plano.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import update

from clinicas.conversa.contexto import ConfigBot
from clinicas.db import tenant_session
from clinicas.models import Empresa, Mensagem


def apagar_conteudo_antigo(empresa_id: int, agora: datetime) -> int:
    with tenant_session(empresa_id) as s:
        cfg = ConfigBot.de_dict(s.get(Empresa, empresa_id).config_bot)
        limite = agora - timedelta(days=cfg.retencao_dias)
        return s.execute(
            update(Mensagem)
            .where(Mensagem.criado_em < limite, Mensagem.conteudo.isnot(None))
            .values(conteudo=None, payload=None)
        ).rowcount
