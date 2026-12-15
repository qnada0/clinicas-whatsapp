"""schema inicial das clínicas: tabelas, RLS, trava de agenda, função do worker

Revision ID: 0001_inicial
Revises:
Create Date: 2026-09-25
"""
from __future__ import annotations

import os

from alembic import op

revision = "0001_inicial"
down_revision = None
branch_labels = None
depends_on = None

S = "clinicas"
TABELAS_TENANT = [
    "profissionais",
    "procedimentos",
    "clientes",
    "agendamentos",
    "conversas",
    "mensagens",
    "leads",
    "lembretes",
    "resumos_enviados",
]


def upgrade() -> None:
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")

    op.execute(f"""
    CREATE TABLE {S}.empresas (
        id bigserial PRIMARY KEY,
        nome text NOT NULL,
        slug text NOT NULL UNIQUE,
        ativo boolean NOT NULL DEFAULT true,
        wa_phone_number_id text UNIQUE,
        telefone_dona text,
        telefone_equipe text,
        fuso text NOT NULL DEFAULT 'America/Sao_Paulo',
        config_bot jsonb NOT NULL DEFAULT '{{}}'::jsonb,
        criado_em timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE {S}.profissionais (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        nome text NOT NULL,
        ativo boolean NOT NULL DEFAULT true
    );

    CREATE TABLE {S}.procedimentos (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        nome text NOT NULL,
        preco_min numeric(10,2),
        preco_max numeric(10,2),
        duracao_avaliacao_min integer NOT NULL DEFAULT 30 CHECK (duracao_avaliacao_min > 0),
        ativo boolean NOT NULL DEFAULT true
    );

    CREATE TABLE {S}.clientes (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        nome text NOT NULL,
        wa_phone text NOT NULL,
        criado_em timestamptz NOT NULL DEFAULT now(),
        UNIQUE (empresa_id, wa_phone)
    );

    CREATE TABLE {S}.agendamentos (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        cliente_id bigint NOT NULL REFERENCES {S}.clientes(id),
        profissional_id bigint NOT NULL REFERENCES {S}.profissionais(id),
        procedimento_id bigint NOT NULL REFERENCES {S}.procedimentos(id),
        inicio timestamptz NOT NULL,
        fim timestamptz NOT NULL,
        status text NOT NULL DEFAULT 'agendado'
            CHECK (status IN ('agendado', 'cancelado', 'concluido', 'faltou')),
        status_confirmacao text NOT NULL DEFAULT 'pendente'
            CHECK (status_confirmacao IN ('pendente', 'confirmado', 'cancelado')),
        origem text NOT NULL DEFAULT 'whatsapp' CHECK (origem IN ('whatsapp', 'manual')),
        criado_em timestamptz NOT NULL DEFAULT now(),
        cancelado_em timestamptz,
        CHECK (fim > inicio),
        -- Trava de conflito no banco: dois agendamentos ativos do mesmo
        -- profissional não podem se sobrepor, mesmo em requisições simultâneas.
        CONSTRAINT agendamentos_sem_sobreposicao EXCLUDE USING gist (
            empresa_id WITH =,
            profissional_id WITH =,
            tstzrange(inicio, fim, '[)') WITH &&
        ) WHERE (status <> 'cancelado')
    );
    CREATE INDEX ix_agendamentos_empresa_inicio ON {S}.agendamentos (empresa_id, inicio);

    CREATE TABLE {S}.conversas (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        cliente_id bigint REFERENCES {S}.clientes(id),
        wa_phone text NOT NULL,
        nome_perfil text,
        estado text NOT NULL DEFAULT 'novo'
            CHECK (estado IN ('novo', 'qualificando', 'oferecendo_horarios', 'agendado', 'confirmado')),
        modo text NOT NULL DEFAULT 'bot' CHECK (modo IN ('bot', 'humano')),
        humano_desde timestamptz,
        falhas_seguidas integer NOT NULL DEFAULT 0,
        contexto jsonb NOT NULL DEFAULT '{{}}'::jsonb,
        ultimo_contato_em timestamptz,
        janela_24h_expira_em timestamptz,
        criado_em timestamptz NOT NULL DEFAULT now(),
        UNIQUE (empresa_id, wa_phone),
        CHECK ((modo = 'humano') = (humano_desde IS NOT NULL))
    );

    CREATE TABLE {S}.mensagens (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        conversa_id bigint NOT NULL REFERENCES {S}.conversas(id),
        direcao text NOT NULL CHECK (direcao IN ('entrada', 'saida')),
        tipo text NOT NULL DEFAULT 'texto',
        conteudo text,
        payload text,
        wa_message_id text UNIQUE,
        processada_em timestamptz,
        criado_em timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX ix_mensagens_conversa_criado ON {S}.mensagens (conversa_id, criado_em);
    CREATE INDEX ix_mensagens_pendentes ON {S}.mensagens (conversa_id)
        WHERE direcao = 'entrada' AND processada_em IS NULL;

    CREATE TABLE {S}.leads (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        conversa_id bigint NOT NULL UNIQUE REFERENCES {S}.conversas(id),
        procedimento_id bigint REFERENCES {S}.procedimentos(id),
        primeira_vez boolean,
        origem text NOT NULL DEFAULT 'whatsapp',
        status text NOT NULL DEFAULT 'novo' CHECK (status IN ('novo', 'agendado', 'perdido')),
        criado_em timestamptz NOT NULL DEFAULT now(),
        atualizado_em timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE {S}.lembretes (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        agendamento_id bigint NOT NULL REFERENCES {S}.agendamentos(id),
        tipo text NOT NULL CHECK (tipo IN ('lembrete_24h', 'confirmacao_imediata')),
        agendado_para timestamptz NOT NULL,
        enviado_em timestamptz,
        erro text,
        resposta text,
        UNIQUE (agendamento_id, tipo)
    );
    CREATE INDEX ix_lembretes_pendentes ON {S}.lembretes (empresa_id, agendado_para)
        WHERE enviado_em IS NULL;

    CREATE TABLE {S}.resumos_enviados (
        id bigserial PRIMARY KEY,
        empresa_id bigint NOT NULL REFERENCES {S}.empresas(id),
        dia date NOT NULL,
        enviado_em timestamptz NOT NULL DEFAULT now(),
        UNIQUE (empresa_id, dia)
    );
    """)

    # Sem tenant definido a função devolve NULL, e as policies abaixo não liberam
    # nenhuma linha (coberto por tests/test_seguranca.py::test_sem_tenant_nao_ve_nada).
    op.execute(f"""
    CREATE OR REPLACE FUNCTION {S}.current_empresa_id_safe()
    RETURNS bigint LANGUAGE plpgsql STABLE AS $$
    DECLARE v text;
    BEGIN
      v := current_setting('app.current_empresa_id', true);
      IF v IS NULL OR v = '' THEN RETURN NULL; END IF;
      RETURN v::bigint;
    EXCEPTION WHEN OTHERS THEN RETURN NULL;
    END; $$;
    """)

    # ENABLE sem FORCE: o dono das tabelas (papel da migração) fica fora do RLS,
    # o que permite a função SECURITY DEFINER abaixo. A aplicação conecta com
    # clinicas_app, que não é dono, então o RLS vale para ela.
    for t in TABELAS_TENANT:
        op.execute(f"ALTER TABLE {S}.{t} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_isolation ON {S}.{t}
            USING (empresa_id = {S}.current_empresa_id_safe())
            WITH CHECK (empresa_id = {S}.current_empresa_id_safe())
        """)

    # Única janela entre tenants que o worker precisa: quais conversas têm
    # mensagem pendente há mais que o debounce. Devolve só ids, nunca conteúdo.
    op.execute(f"""
    CREATE OR REPLACE FUNCTION {S}.conversas_pendentes(debounce_segundos integer, limite integer DEFAULT 50)
    RETURNS TABLE (empresa_id bigint, conversa_id bigint)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = {S}, pg_temp AS $$
        SELECT m.empresa_id, m.conversa_id
        FROM {S}.mensagens m
        WHERE m.direcao = 'entrada' AND m.processada_em IS NULL
        GROUP BY m.empresa_id, m.conversa_id
        HAVING max(m.criado_em) <= now() - make_interval(secs => debounce_segundos)
        ORDER BY min(m.criado_em)
        LIMIT limite
    $$;
    REVOKE ALL ON FUNCTION {S}.conversas_pendentes(integer, integer) FROM PUBLIC;
    """)

    papel = os.getenv("CLINICAS_APP_ROLE", "clinicas_app")
    op.execute(f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{papel}') THEN
        EXECUTE 'GRANT USAGE ON SCHEMA {S} TO {papel}';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {S} TO {papel}';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {S} TO {papel}';
        EXECUTE 'GRANT EXECUTE ON FUNCTION {S}.current_empresa_id_safe() TO {papel}';
        EXECUTE 'GRANT EXECUTE ON FUNCTION {S}.conversas_pendentes(integer, integer) TO {papel}';
      ELSE
        RAISE NOTICE 'Papel {papel} não existe; crie-o e rode os GRANTs do README.';
      END IF;
    END $$;
    """)


def downgrade() -> None:
    op.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
