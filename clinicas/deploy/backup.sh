#!/usr/bin/env bash
# Backup diário do banco das clínicas para o S3.
#
# Cron no host (03:15 UTC):
#   15 3 * * * /opt/clinicas/clinicas/deploy/backup.sh >> /var/log/clinicas-backup.log 2>&1
#
# Precisa: aws cli no host e a EC2 com role IAM que permita s3:PutObject em
# s3://$BACKUP_BUCKET/clinicas/*. O bucket deve ter criptografia padrão e
# regra de ciclo de vida apagando objetos com mais de 30 dias (ver DEPLOY.md):
# o dump contém mensagens de clientes e segue a mesma lógica de retenção.
set -euo pipefail

AQUI="$(cd "$(dirname "$0")" && pwd)"
cd "$AQUI"

BACKUP_BUCKET="$(grep -E '^BACKUP_BUCKET=' .env | cut -d= -f2-)"
if [[ -z "$BACKUP_BUCKET" ]]; then
  echo "$(date -u +%FT%TZ) backup: BACKUP_BUCKET não definido no .env" >&2
  exit 1
fi

ARQ="$(mktemp /tmp/clinicas_XXXXXX.dump)"
trap 'rm -f "$ARQ"' EXIT
NOME="clinicas_$(date -u +%Y%m%dT%H%M%SZ).dump"

docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U postgres -d clinicas --format=custom > "$ARQ"

# pg_dump de banco com schema criado nunca fica vazio; vazio = falhou.
if [[ ! -s "$ARQ" ]]; then
  echo "$(date -u +%FT%TZ) backup: dump vazio, abortando" >&2
  exit 1
fi

aws s3 cp "$ARQ" "s3://${BACKUP_BUCKET}/clinicas/${NOME}" --sse AES256 --only-show-errors
echo "$(date -u +%FT%TZ) backup: ok ${NOME} ($(stat -c %s "$ARQ") bytes)"
