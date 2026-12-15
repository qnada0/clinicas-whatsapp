"""Gravação de mensagens de entrada e saída."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from clinicas.models import Conversa, Empresa, Mensagem
from clinicas.whatsapp.parser import MensagemRecebida

JANELA_ATENDIMENTO = timedelta(hours=24)


def empresa_por_phone_number_id(session: Session, phone_number_id: str) -> Optional[Empresa]:
    return session.scalar(
        select(Empresa).where(Empresa.wa_phone_number_id == phone_number_id, Empresa.ativo.is_(True))
    )


def registrar_entrada(session: Session, empresa_id: int, msg: MensagemRecebida) -> bool:
    """Grava a mensagem e atualiza a conversa. Devolve False se já existia
    (reenvio da Meta). Precisa rodar dentro de tenant_session(empresa_id)."""
    janela = msg.recebida_em + JANELA_ATENDIMENTO
    base = insert(Conversa).values(
        empresa_id=empresa_id,
        wa_phone=msg.wa_phone,
        nome_perfil=msg.nome_perfil,
        ultimo_contato_em=msg.recebida_em,
        janela_24h_expira_em=janela,
    )
    stmt = base.on_conflict_do_update(
        index_elements=[Conversa.empresa_id, Conversa.wa_phone],
        set_={
            # nome novo pode vir nulo; não apaga o que já existia
            "nome_perfil": func.coalesce(base.excluded.nome_perfil, Conversa.nome_perfil),
            # reenvio antigo da Meta não pode encurtar a janela
            "ultimo_contato_em": func.greatest(Conversa.ultimo_contato_em, base.excluded.ultimo_contato_em),
            "janela_24h_expira_em": func.greatest(
                Conversa.janela_24h_expira_em, base.excluded.janela_24h_expira_em
            ),
        },
    ).returning(Conversa.id)
    conversa_id = session.execute(stmt).scalar_one()

    inserida = session.execute(
        insert(Mensagem)
        .values(
            empresa_id=empresa_id,
            conversa_id=conversa_id,
            direcao="entrada",
            tipo=msg.tipo,
            conteudo=msg.texto,
            payload=msg.payload,
            wa_message_id=msg.wa_message_id,
        )
        .on_conflict_do_nothing(index_elements=[Mensagem.wa_message_id])
        .returning(Mensagem.id)
    ).scalar_one_or_none()
    return inserida is not None


def registrar_saida(
    session: Session,
    empresa_id: int,
    conversa_id: int,
    conteudo: str,
    tipo: str = "texto",
    wa_message_id: Optional[str] = None,
) -> None:
    session.add(
        Mensagem(
            empresa_id=empresa_id,
            conversa_id=conversa_id,
            direcao="saida",
            tipo=tipo,
            conteudo=conteudo,
            wa_message_id=wa_message_id,
            processada_em=datetime.now(timezone.utc),
        )
    )
