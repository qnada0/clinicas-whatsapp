"""Acesso ao banco das clínicas com isolamento por tenant.

O tenant é definido com `set_config(..., true)`, que vale só até o fim da
transação: o Postgres descarta o valor no commit ou rollback, então uma conexão
devolvida ao pool nunca carrega o tenant da requisição anterior (coberto por
tests/test_seguranca.py::test_tenant_nao_vaza_para_a_proxima_conexao_do_pool).
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from clinicas.config import get_settings

_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


class PapelInseguroError(RuntimeError):
    pass


def get_engine() -> Engine:
    global _engine, _SessionLocal
    if _engine is None:
        _engine = create_engine(get_settings().database_url, pool_pre_ping=True)
        _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _engine


def reset_engine(engine: Engine | None = None) -> None:
    """Troca o engine (testes)."""
    global _engine, _SessionLocal
    if _engine is not None and engine is not _engine:
        _engine.dispose()
    _engine = engine
    _SessionLocal = (
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False) if engine else None
    )


def _session_factory() -> sessionmaker:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


@contextmanager
def tenant_session(empresa_id: int) -> Iterator[Session]:
    """Sessão com uma transação e o tenant fixado só dentro dela.

    `empresa_id` precisa vir de fonte confiável (lookup pelo phone_number_id do
    webhook, ou iteração de jobs). Nunca de texto do cliente ou do LLM.
    """
    if not isinstance(empresa_id, int) or empresa_id <= 0:
        raise ValueError("empresa_id inválido")
    with _session_factory()() as session, session.begin():
        session.execute(
            text("SELECT set_config('app.current_empresa_id', :eid, true)"),
            {"eid": str(empresa_id)},
        )
        yield session


@contextmanager
def system_session() -> Iterator[Session]:
    """Sessão sem tenant. Com RLS ativo, só enxerga `empresas` e as funções
    SECURITY DEFINER; tabelas de tenant voltam vazias."""
    with _session_factory()() as session, session.begin():
        yield session


def verificar_papel_seguro(engine: Engine | None = None) -> None:
    """Recusa subir com um papel para o qual o RLS não vale, porque nesses casos
    ele é ignorado em silêncio:

    - superusuário ou BYPASSRLS;
    - dono (ou membro do dono) de alguma tabela do schema `clinicas`. As
      tabelas usam ENABLE sem FORCE ROW LEVEL SECURITY, então o dono ignora as
      policies. FORCE não é a saída: a função SECURITY DEFINER do worker
      (conversas_pendentes) roda como dono e deixaria de enxergar as pendências.
    """
    if get_settings().permitir_papel_privilegiado:
        return
    engine = engine or get_engine()
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT r.rolsuper, r.rolbypassrls,
                       EXISTS (
                           SELECT 1 FROM pg_tables t
                           WHERE t.schemaname = 'clinicas'
                             AND pg_has_role(current_user, t.tableowner, 'MEMBER')
                       ) AS dono_de_tabela
                FROM pg_roles r WHERE r.rolname = current_user
                """
            )
        ).one()
    if row.rolsuper or row.rolbypassrls:
        raise PapelInseguroError(
            "Conectado com papel que ignora RLS (superuser ou BYPASSRLS). "
            "Use o papel clinicas_app; veja clinicas/README.md."
        )
    if row.dono_de_tabela:
        raise PapelInseguroError(
            "Conectado com o dono das tabelas (ou um papel que herda dele), que ignora RLS. "
            "A URL da aplicação deve usar clinicas_app; a do dono é só para a migração."
        )
