"""Modelos do banco das clínicas (schema `clinicas`, banco separado do BarberOS).

Toda tabela com `empresa_id` tem RLS (ver migrations/versions/0001_inicial.py).
`empresas` não tem RLS: é consultada pelo webhook para achar o tenant a partir
do phone_number_id, e não guarda dado de paciente.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    ForeignKey,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SCHEMA = "clinicas"
TS = TIMESTAMP(timezone=True)


class Base(DeclarativeBase):
    pass


class Empresa(Base):
    __tablename__ = "empresas"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    nome: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text, unique=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    wa_phone_number_id: Mapped[Optional[str]] = mapped_column(Text, unique=True)
    telefone_dona: Mapped[Optional[str]] = mapped_column(Text)
    telefone_equipe: Mapped[Optional[str]] = mapped_column(Text)
    fuso: Mapped[str] = mapped_column(Text, default="America/Sao_Paulo", server_default="America/Sao_Paulo")
    config_bot: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    criado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Profissional(Base):
    __tablename__ = "profissionais"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    nome: Mapped[str] = mapped_column(Text)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class Procedimento(Base):
    __tablename__ = "procedimentos"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    nome: Mapped[str] = mapped_column(Text)
    preco_min: Mapped[Optional[float]] = mapped_column(Numeric(10, 2))
    preco_max: Mapped[Optional[float]] = mapped_column(Numeric(10, 2))
    duracao_avaliacao_min: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    ativo: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class Cliente(Base):
    __tablename__ = "clientes"
    __table_args__ = (UniqueConstraint("empresa_id", "wa_phone"), {"schema": SCHEMA})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    nome: Mapped[str] = mapped_column(Text)
    wa_phone: Mapped[str] = mapped_column(Text)
    criado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Agendamento(Base):
    __tablename__ = "agendamentos"
    __table_args__ = {"schema": SCHEMA}
    # EXCLUDE USING gist (empresa_id, profissional_id, tstzrange(inicio, fim))
    # WHERE status <> 'cancelado' está na migração: é o que impede dois
    # agendamentos no mesmo horário, mesmo com requisições simultâneas.

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    cliente_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.clientes.id"))
    profissional_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.profissionais.id"))
    procedimento_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.procedimentos.id"))
    inicio: Mapped[datetime] = mapped_column(TS)
    fim: Mapped[datetime] = mapped_column(TS)
    status: Mapped[str] = mapped_column(Text, default="agendado", server_default="agendado")
    status_confirmacao: Mapped[str] = mapped_column(Text, default="pendente", server_default="pendente")
    origem: Mapped[str] = mapped_column(Text, default="whatsapp", server_default="whatsapp")
    criado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    cancelado_em: Mapped[Optional[datetime]] = mapped_column(TS)


class Conversa(Base):
    __tablename__ = "conversas"
    __table_args__ = (UniqueConstraint("empresa_id", "wa_phone"), {"schema": SCHEMA})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    cliente_id: Mapped[Optional[int]] = mapped_column(ForeignKey(f"{SCHEMA}.clientes.id"))
    wa_phone: Mapped[str] = mapped_column(Text)
    nome_perfil: Mapped[Optional[str]] = mapped_column(Text)
    estado: Mapped[str] = mapped_column(Text, default="novo", server_default="novo")
    modo: Mapped[str] = mapped_column(Text, default="bot", server_default="bot")
    humano_desde: Mapped[Optional[datetime]] = mapped_column(TS)
    falhas_seguidas: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    contexto: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    ultimo_contato_em: Mapped[Optional[datetime]] = mapped_column(TS)
    janela_24h_expira_em: Mapped[Optional[datetime]] = mapped_column(TS)
    criado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Mensagem(Base):
    __tablename__ = "mensagens"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    conversa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.conversas.id"))
    direcao: Mapped[str] = mapped_column(Text)  # entrada | saida
    tipo: Mapped[str] = mapped_column(Text, default="texto", server_default="texto")
    conteudo: Mapped[Optional[str]] = mapped_column(Text)
    payload: Mapped[Optional[str]] = mapped_column(Text)  # id de botão/lista
    wa_message_id: Mapped[Optional[str]] = mapped_column(Text, unique=True)
    processada_em: Mapped[Optional[datetime]] = mapped_column(TS)
    criado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Lead(Base):
    __tablename__ = "leads"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    conversa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.conversas.id"), unique=True)
    procedimento_id: Mapped[Optional[int]] = mapped_column(ForeignKey(f"{SCHEMA}.procedimentos.id"))
    primeira_vez: Mapped[Optional[bool]] = mapped_column(Boolean)
    origem: Mapped[str] = mapped_column(Text, default="whatsapp", server_default="whatsapp")
    status: Mapped[str] = mapped_column(Text, default="novo", server_default="novo")
    criado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    atualizado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Lembrete(Base):
    __tablename__ = "lembretes"
    __table_args__ = (UniqueConstraint("agendamento_id", "tipo"), {"schema": SCHEMA})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    agendamento_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.agendamentos.id"))
    tipo: Mapped[str] = mapped_column(Text)  # lembrete_24h | confirmacao_imediata
    agendado_para: Mapped[datetime] = mapped_column(TS)
    enviado_em: Mapped[Optional[datetime]] = mapped_column(TS)
    erro: Mapped[Optional[str]] = mapped_column(Text)
    resposta: Mapped[Optional[str]] = mapped_column(Text)


class ResumoEnviado(Base):
    __tablename__ = "resumos_enviados"
    __table_args__ = (UniqueConstraint("empresa_id", "dia"), {"schema": SCHEMA})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.empresas.id"))
    dia: Mapped[date] = mapped_column(Date)
    enviado_em: Mapped[datetime] = mapped_column(TS, server_default=func.now())
