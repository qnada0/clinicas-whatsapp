"""Alembic do banco das clínicas. Independente do alembic/ do BarberOS.

Uso: CLINICAS_MIGRATION_DATABASE_URL=... alembic -c clinicas/alembic_clinicas.ini upgrade head
A URL de migração usa o papel dono do schema (não o clinicas_app).
"""
import os

from alembic import context
from sqlalchemy import create_engine, pool

from clinicas.models import Base

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    url = os.getenv("CLINICAS_MIGRATION_DATABASE_URL")
    if not url:
        raise RuntimeError("Defina CLINICAS_MIGRATION_DATABASE_URL (papel dono do schema).")
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        version_table_schema="public",
        version_table="alembic_version_clinicas",
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table_schema="public",
            version_table="alembic_version_clinicas",
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
