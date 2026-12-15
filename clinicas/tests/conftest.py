"""Testes contra Postgres real (RLS, EXCLUDE e SKIP LOCKED não dá para simular).

Variáveis:
  CLINICAS_TEST_ADMIN_URL  papel com CREATEDB/CREATEROLE (padrão: postgres local na 5433)
A aplicação roda como clinicas_app (sem superuser, sem BYPASSRLS).
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from clinicas.config import Settings, set_settings
from clinicas.db import reset_engine, tenant_session
from clinicas.models import Empresa, Procedimento, Profissional

ADMIN_URL = os.getenv("CLINICAS_TEST_ADMIN_URL", "postgresql+psycopg://postgres@/postgres?host=/tmp&port=5433")
DB = "clinicas_test"
APP_ROLE, APP_SENHA = "clinicas_app", "teste"
APP_SECRET = "segredo-de-teste"
VERIFY = "verify-teste"
AQUI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Segunda-feira, 05/10/2026 09:00 em Recife.
AGORA = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
HORARIO_TODO_DIA = {str(d): ["08:00", "20:00"] for d in range(7)}


def _url(db: str, user: str | None = None, senha: str | None = None) -> str:
    u = make_url(ADMIN_URL).set(database=db)
    if user:
        u = u.set(username=user, password=senha)
    return u.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def bancos():
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        c.execute(text(f"CREATE DATABASE {DB}"))
        existe = c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": APP_ROLE}).first()
        if not existe:
            c.execute(text(f"CREATE ROLE {APP_ROLE} LOGIN PASSWORD '{APP_SENHA}' NOSUPERUSER NOBYPASSRLS"))
    admin.dispose()

    os.environ["CLINICAS_MIGRATION_DATABASE_URL"] = _url(DB)
    os.environ["CLINICAS_APP_ROLE"] = APP_ROLE
    cfg = Config(os.path.join(AQUI, "alembic_clinicas.ini"))
    command.upgrade(cfg, "head")

    app_url = _url(DB, APP_ROLE, APP_SENHA)
    set_settings(
        Settings(
            database_url=app_url,
            whatsapp_access_token="x",
            whatsapp_app_secret=APP_SECRET,
            whatsapp_verify_token=VERIFY,
            debounce_segundos=0,
        )
    )
    app_engine = create_engine(app_url, pool_size=5)
    reset_engine(app_engine)
    dono = create_engine(_url(DB))
    yield {"app": app_engine, "dono": dono}
    reset_engine(None)
    dono.dispose()


def _nova_empresa(nome: str, slug: str, pnid: str, config: dict) -> int:
    from clinicas.db import system_session

    with system_session() as s:
        e = Empresa(nome=nome, slug=slug, wa_phone_number_id=pnid, telefone_dona="5581900000000",
                    telefone_equipe="5581900000001", config_bot=config)
        s.add(e)
        s.flush()
        eid = e.id
    with tenant_session(eid) as s:
        s.add(Profissional(empresa_id=eid, nome="Dra. Ana"))
        s.add(Procedimento(empresa_id=eid, nome="Toxina botulínica", preco_min=900, preco_max=1500,
                           duracao_avaliacao_min=30))
        s.add(Procedimento(empresa_id=eid, nome="Limpeza de pele", preco_min=180, preco_max=280,
                           duracao_avaliacao_min=60))
    return eid


@pytest.fixture
def empresas(bancos):
    with bancos["dono"].begin() as c:
        c.execute(text(
            "TRUNCATE clinicas.empresas, clinicas.profissionais, clinicas.procedimentos, clinicas.clientes, "
            "clinicas.agendamentos, clinicas.conversas, clinicas.mensagens, clinicas.leads, clinicas.lembretes, "
            "clinicas.resumos_enviados RESTART IDENTITY CASCADE"
        ))
    cfg = {"horario": HORARIO_TODO_DIA, "antecedencia_minima_horas": 2, "janela_silencio": ["21:00", "08:00"]}
    a = _nova_empresa("Clínica A", "clinica-a", "PNID_A", cfg)
    b = _nova_empresa("Clínica B", "clinica-b", "PNID_B", cfg)
    return {"a": a, "b": b}


@pytest.fixture
def dono(bancos):
    return bancos["dono"]
