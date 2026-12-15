"""empresas: papel da aplicação só lê e insere

A 0001 concede SELECT, INSERT, UPDATE, DELETE em todas as tabelas ao papel da
aplicação. `empresas` não tem RLS (o webhook procura a clínica pelo
phone_number_id antes de existir tenant), então UPDATE/DELETE ali alcançaria
qualquer clínica. O código só lê `empresas`; o único INSERT é o `cli seed-demo`.

Idempotente: REVOKE de um privilégio que já não existe não dá erro (caso do
servidor da demo, onde o REVOKE foi aplicado à mão antes desta migração).

Revision ID: 0002_empresas_sem_update_delete
Revises: 0001_inicial
Create Date: 2026-10-22
"""
from __future__ import annotations

import os

from alembic import op

revision = "0002_empresas_sem_update_delete"
down_revision = "0001_inicial"
branch_labels = None
depends_on = None

S = "clinicas"


def _papel() -> str:
    return os.getenv("CLINICAS_APP_ROLE", "clinicas_app")


def upgrade() -> None:
    papel = _papel()
    op.execute(f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{papel}') THEN
        EXECUTE 'REVOKE UPDATE, DELETE ON {S}.empresas FROM {papel}';
      END IF;
    END $$;
    """)


def downgrade() -> None:
    papel = _papel()
    op.execute(f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{papel}') THEN
        EXECUTE 'GRANT UPDATE, DELETE ON {S}.empresas TO {papel}';
      END IF;
    END $$;
    """)
