#!/usr/bin/env bash
# Roda uma única vez, na primeira inicialização do volume do Postgres
# (docker-entrypoint-initdb.d), como superusuário.
#
# Cria:
#   clinicas_owner  dono do banco e do schema; usado só pela migração
#   clinicas_app    usado pela API e pelo worker; sem superuser e sem BYPASSRLS,
#                   para o RLS valer (a aplicação se recusa a subir se não for assim)
#
# As senhas vêm do .env. Use só [0-9a-f] (openssl rand -hex 24): elas entram
# na URL de conexão sem escape.
set -eo pipefail   # sem -u: o entrypoint do Postgres faz "source" se o arquivo não for executável

for v in CLINICAS_OWNER_PASSWORD CLINICAS_APP_PASSWORD; do
  if [[ ! "${!v:-}" =~ ^[0-9a-f]{32,}$ ]]; then
    echo "init-db: $v precisa ter 32+ caracteres hexadecimais (openssl rand -hex 24)" >&2
    exit 1
  fi
done

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
	CREATE ROLE clinicas_owner LOGIN PASSWORD '${CLINICAS_OWNER_PASSWORD}';
	CREATE ROLE clinicas_app LOGIN PASSWORD '${CLINICAS_APP_PASSWORD}'
	    NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
	ALTER DATABASE ${POSTGRES_DB} OWNER TO clinicas_owner;
	-- A migração cria btree_gist com IF NOT EXISTS; criar aqui como superusuário
	-- evita depender de o provedor permitir extensão para não-superusuário.
	CREATE EXTENSION IF NOT EXISTS btree_gist;
EOSQL

echo "init-db: papéis clinicas_owner e clinicas_app criados"
