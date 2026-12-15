# Deploy da demo — EC2 dedicada

Servidor dedicado. No servidor vai **só a pasta `clinicas/`**, gerada com `git archive` (nunca leva `.env`).

```
Internet ──443──> caddy (HTTPS automático) ──> api:8010 (interno)
                                              worker
                                              postgres:16 (sem porta exposta)
cron no host ──> backup.sh ──> S3
```

Público: só `/clinicas/webhook/whatsapp` e `/clinicas/health`. Todo o resto responde 404.

## 0. Antes de começar

- Acesso ao DNS de `andradeautomacoes.com.br`
- Conta AWS; região sugerida: `sa-east-1` (São Paulo)
- App na Meta com WhatsApp e um **número próprio no seu portfólio empresarial** (o número de teste da Meta não serve em produção: ver seção 8)
- Chave da API do LLM
- Os arquivos de `clinicas/` **commitados** no git (o envio usa `git archive`, que só leva o que está commitado — e por isso nunca leva `.env`)

## 1. Bucket de backup (S3) e role da instância

Rode no **CloudShell** (console da AWS, região São Paulo, link "CloudShell" no rodapé): ele já tem credenciais. Cria um bucket privado, criptografado, que apaga backups com mais de 30 dias (o dump contém mensagens de clientes; sem essa regra o backup guardaria por mais tempo do que a retenção de 90 dias do banco), e uma role que só pode **gravar** nele.

```bash
set -e
REGION=sa-east-1
BUCKET=andrade-clinicas-backup-$(openssl rand -hex 4)
ROLE=clinicas-backup-ec2
aws s3api create-bucket --bucket $BUCKET --region $REGION --create-bucket-configuration LocationConstraint=$REGION
aws s3api put-public-access-block --bucket $BUCKET --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket $BUCKET --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-lifecycle-configuration --bucket $BUCKET --lifecycle-configuration '{"Rules":[{"ID":"expira-30-dias","Status":"Enabled","Filter":{"Prefix":"clinicas/"},"Expiration":{"Days":30}}]}'
aws iam create-role --role-name $ROLE --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
aws iam put-role-policy --role-name $ROLE --policy-name grava-backup --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"s3:PutObject\",\"Resource\":\"arn:aws:s3:::$BUCKET/clinicas/*\"}]}"
aws iam create-instance-profile --instance-profile-name $ROLE >/dev/null
aws iam add-role-to-instance-profile --instance-profile-name $ROLE --role-name $ROLE
echo "BUCKET=$BUCKET"
```

Anote o nome do bucket (vai para `BACKUP_BUCKET` no `.env`). Depois de criar a EC2 (passo 2), ligue a role nela:

```bash
ID=$(aws ec2 describe-instances --region sa-east-1 --filters Name=ip-address,Values=<IP_PUBLICO> --query 'Reservations[0].Instances[0].InstanceId' --output text)
aws ec2 associate-iam-instance-profile --region sa-east-1 --instance-id $ID --iam-instance-profile Name=clinicas-backup-ec2
```

O servidor não consegue listar nem ler o bucket, de propósito. Para ver os backups, use o CloudShell: `aws s3 ls s3://<BUCKET>/clinicas/`.

## 2. EC2

- AMI Ubuntu Server 24.04 LTS **arm64**, tipo `t4g.small`, disco gp3 de 20 GB
- Security group:
  - 80/tcp e 443/tcp: `0.0.0.0/0` (80 é necessário para o Let's Encrypt emitir o certificado)
  - 22/tcp: **só o seu IP**. Se o seu IP mudar, o `ssh` trava sem resposta: atualize a regra (Instâncias → selecionar a instância → aba Segurança → link do grupo → Editar regras de entrada → SSH com origem "Meu IP"). Nunca `0.0.0.0/0`.
- Anexar a role IAM do passo 1 (comando no fim do passo 1)
- Alocar um **Elastic IP** e associar à instância

## 3. DNS

Registro `A`: `clinicas.andradeautomacoes.com.br` → Elastic IP. Confira antes de seguir:

```bash
dig +short clinicas.andradeautomacoes.com.br   # deve mostrar o Elastic IP
```

## 4. Preparar o servidor

```bash
ssh ubuntu@<ELASTIC_IP>
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu        # saia e entre de novo no ssh depois disto
sudo snap install aws-cli --classic
sudo mkdir -p /opt/clinicas && sudo chown ubuntu:ubuntu /opt/clinicas
```

## 5. Enviar o código (da sua máquina, na raiz do repositório)

No Windows, rode no **Git Bash** ou no **cmd** (não no PowerShell 5, que corrompe dados binários em pipe).

**Fim de linha (CRLF):** `clinicas/.gitattributes` força LF no que o `git archive` gera. Na **primeira vez** depois de criá-lo, normalize o que já estava commitado (se algum arquivo entrou no repositório com CRLF, o atributo sozinho não corrige):

```bash
git add --renormalize clinicas && git commit -m "clinicas: normaliza fim de linha para LF"
```

Conferir antes de enviar (Git Bash) — tem que dar `0`:

```bash
git archive --format=tar HEAD clinicas | tar -xO clinicas/deploy/init-db.sh clinicas/requirements.txt clinicas/Dockerfile | grep -c $'\r'
```

Envio:

```bash
git archive --format=tar.gz -o clinicas.tar.gz HEAD clinicas
scp clinicas.tar.gz ubuntu@<ELASTIC_IP>:/tmp/
ssh ubuntu@<ELASTIC_IP> "tar -xzf /tmp/clinicas.tar.gz -C /opt/clinicas && rm /tmp/clinicas.tar.gz && chmod +x /opt/clinicas/clinicas/deploy/*.sh"
```

## 6. Configurar o `.env` (no servidor)

```bash
cd /opt/clinicas/clinicas/deploy
cp .env.prod.example .env && chmod 600 .env
for v in POSTGRES_SUPERUSER_PASSWORD CLINICAS_OWNER_PASSWORD CLINICAS_APP_PASSWORD; do
  sed -i "s/^$v=.*/$v=$(openssl rand -hex 24)/" .env
done
nano .env      # preencher ACME_EMAIL, tokens da Meta, chave do LLM, BACKUP_BUCKET
```

Conferir o que falta preencher, **sem mostrar os valores**:

```bash
grep -E '^[A-Z_]+=' .env | sed -E 's/=(.+)$/=***preenchido***/; s/=$/=  <-- VAZIO/'
```

## 7. Subir

```bash
cd /opt/clinicas/clinicas/deploy
docker compose -f docker-compose.prod.yml up -d postgres
docker compose -f docker-compose.prod.yml logs postgres | grep init-db   # "papéis ... criados"
docker compose -f docker-compose.prod.yml run --rm migrate
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml ps                              # api "healthy"
```

`init-db.sh` só roda na **primeira** inicialização do volume. Se precisar recomeçar do zero: `docker compose -f docker-compose.prod.yml down -v` (apaga o banco).

Cadastrar a clínica demo:

```bash
docker compose -f docker-compose.prod.yml run --rm api \
  python -m clinicas.cli seed-demo --phone-number-id <PHONE_NUMBER_ID> --dona 5581... --equipe 5581...
```

## 8. Meta (app, número, token, webhook, templates)

Lições do deploy da demo: cada item abaixo, quando faltou, derrubou o bot sem erro óbvio. A tela da Meta muda com frequência; os caminhos abaixo são os de dez/2026.

**8.1 Número próprio, no seu portfólio.** O número de teste da Meta (+1 555...) fica numa conta fora do seu portfólio: o token permanente (8.2) não tem acesso a ele (`Object with ID ... does not exist`). Use um número registrado na sua conta do WhatsApp. Ao registrar na Cloud API, o número sai do aplicativo do WhatsApp no celular.

**8.2 Token permanente (usuário do sistema).** O token do painel do app vence (o da demo venceu e o bot parou com `code=190`). Em business.facebook.com/settings:

1. Usuários do sistema → Adicionar → função **Funcionário** (o portfólio só permite 1 admin).
2. Atribuir ativos → app → **Gerenciar app**.
3. Contas do WhatsApp → a conta → Atribuir pessoas → o usuário → Acesso total. **Repita em Contas de mensagens**: para Funcionário, as duas são separadas.
4. Gerar token: o app, permissões `business_management`, `whatsapp_business_management`, `whatsapp_business_messaging`. Não marque outras.

Troque no `.env` sem mostrar o token e confira (`expires_at:0` = não expira):

```bash
cd /opt/clinicas/clinicas/deploy
read -s -p "Novo token: " NT; echo; echo "tamanho: ${#NT}"
sed -i "s|^CLINICAS_WHATSAPP_ACCESS_TOKEN=.*|CLINICAS_WHATSAPP_ACCESS_TOKEN=$NT|" .env; unset NT
docker compose -f docker-compose.prod.yml up -d --force-recreate api worker
TK=$(grep -E '^CLINICAS_WHATSAPP_ACCESS_TOKEN=' .env | cut -d= -f2-)
GV=$(grep -E '^CLINICAS_GRAPH_API_VERSION=' .env | cut -d= -f2-)
curl -s -G "https://graph.facebook.com/$GV/debug_token" --data-urlencode "input_token=$TK" -H "Authorization: Bearer $TK" | grep -oE '"(is_valid|expires_at|type)":[^,}]*'; echo
```

**8.3 IDs.** Com `TK` e `GV` do bloco acima, liste os números da conta de mensagens (o ID da conta aparece em Configurações → Contas de mensagens):

```bash
WABA=<ID_DA_CONTA>
curl -s "https://graph.facebook.com/$GV/$WABA/phone_numbers?fields=id,display_phone_number,status,name_status" -H "Authorization: Bearer $TK"; echo
```

O `id` do número é o `phone_number_id` do `seed-demo` (ou do `update clinicas.empresas set wa_phone_number_id = ...`). `status` tem que ser `CONNECTED`. Se for `PENDING`, ou se o envio der `code=133010 Account not registered`, registre o número (PIN de 6 dígitos = verificação em duas etapas; guarde-o; limite de 10 tentativas em 72h):

```bash
read -s -p "PIN: " PIN; echo
curl -s -X POST "https://graph.facebook.com/$GV/<PHONE_NUMBER_ID>/register" -H "Authorization: Bearer $TK" -H "Content-Type: application/json" -d "{\"messaging_product\":\"whatsapp\",\"pin\":\"$PIN\"}"; echo; unset PIN
```

**8.4 Inscrever o app na conta.** Sem isso, o teste do painel chega mas mensagem real nunca chega:

```bash
curl -s -X POST "https://graph.facebook.com/$GV/$WABA/subscribed_apps" -H "Authorization: Bearer $TK"; echo   # {"success":true}
curl -s "https://graph.facebook.com/$GV/$WABA/subscribed_apps" -H "Authorization: Bearer $TK"; echo          # o app tem que estar na lista
```

**8.5 Webhook do app.** Painel do app → Casos de uso → Personalizar (WhatsApp) → Etapa 2. Configuração da produção → Configurar webhooks: Callback URL `https://clinicas.andradeautomacoes.com.br/clinicas/webhook/whatsapp`, verify token = `CLINICAS_WHATSAPP_VERIFY_TOKEN`, campo **messages** assinado. O botão "Teste" do campo deve gerar um `POST ... 200` no log da api.

**8.6 Publicar o app.** App não publicado só recebe webhooks de teste do painel. Requisito: URL da política de privacidade em Configurações do app → Básico (`https://clinicas.andradeautomacoes.com.br/privacidade`; instruções de exclusão em `.../privacidade#exclusao`). Depois: Publicar.

**8.7 Templates.** São por conta: trocar de número/conta exige criar de novo. `lembrete_avaliacao` (4 variáveis, 2 botões de resposta rápida: confirmar, remarcar, nessa ordem) e `resumo_diario` (6 variáveis), `UTILITY`, `pt_BR`, com a ordem de variáveis de `jobs/lembretes.py` e `jobs/resumo.py`. Criados por API com `POST /$WABA/message_templates` (corpo JSON com `components` e `example.body_text`). Status:

```bash
curl -s "https://graph.facebook.com/$GV/$WABA/message_templates?fields=name,status,category,rejected_reason" -H "Authorization: Bearer $TK"; echo
unset TK
```

## 9. Verificação

Rode no servidor. Os comandos leem os segredos do `.env` sem imprimi-los.

```bash
cd /opt/clinicas/clinicas/deploy
U=https://clinicas.andradeautomacoes.com.br
VT=$(grep -E '^CLINICAS_WHATSAPP_VERIFY_TOKEN=' .env | cut -d= -f2-)

curl -s $U/clinicas/health                                                    # {"ok":true}
curl -s "$U/clinicas/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=$VT&hub.challenge=42"   # 42
curl -s -o /dev/null -w '%{http_code}\n' "$U/clinicas/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=errado&hub.challenge=42"  # 403
curl -s -o /dev/null -w '%{http_code}\n' -X POST $U/clinicas/webhook/whatsapp -H 'Content-Type: application/json' -d '{}'         # 401
curl -s -o /dev/null -w '%{http_code}\n' $U/docs                              # 404
docker compose -f docker-compose.prod.yml exec postgres psql -U postgres -d clinicas -Atc \
  "select rolname, rolsuper, rolbypassrls from pg_roles where rolname like 'clinicas_%'"   # tudo f
```

Por fim, mande uma mensagem do seu WhatsApp para o número e confira:

```bash
docker compose -f docker-compose.prod.yml logs --tail 50 worker
docker compose -f docker-compose.prod.yml exec postgres psql -U postgres -d clinicas -Atc \
  "select direcao, left(conteudo, 60) from clinicas.mensagens order by id desc limit 5"
```

## 10. Backup

Com a role do passo 1 ligada na instância e `BACKUP_BUCKET` no `.env`:

```bash
cd /opt/clinicas/clinicas/deploy
aws sts get-caller-identity --query Arn --output text   # tem que mostrar clinicas-backup-ec2
./backup.sh                                             # "backup: ok ..."
( crontab -l 2>/dev/null | grep -v clinicas/deploy/backup.sh
  echo 'PATH=/usr/local/bin:/usr/bin:/bin:/snap/bin'
  echo '15 3 * * * /opt/clinicas/clinicas/deploy/backup.sh >> /home/ubuntu/clinicas-backup.log 2>&1'
) | crontab -
crontab -l
```

O `PATH` é necessário porque o cron não carrega o do shell (o `aws` fica em `/snap/bin`). No dia seguinte: `tail -3 ~/clinicas-backup.log`.

Restaurar (em banco vazio): `docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -U postgres -d clinicas --clean --if-exists < arquivo.dump`

## 11. Atualizar a versão

Repita o passo 5 (com a conferência de CRLF) e depois, no servidor:

```bash
cd /opt/clinicas/clinicas/deploy
export COMPOSE_FILE=docker-compose.prod.yml

# 1. Ponto de volta: imagem atual e dump do banco
docker tag clinicas-app:latest clinicas-app:anterior
docker compose exec -T postgres pg_dump -U postgres -Fc clinicas > ~/antes_update.dump && ls -lh ~/antes_update.dump

# 2. Build ANTES da migração (o serviço migrate usa a mesma imagem; sem o build, ele roda o código antigo)
docker compose build

# 3. Migração com o código novo
docker compose run --rm migrate
docker compose exec postgres psql -U postgres -d clinicas -Atc "select version_num from public.alembic_version_clinicas"

# 4. Subir api e worker com a imagem nova
docker compose up -d
docker compose ps                                  # api "healthy", worker "Up"
docker compose logs --tail 30 api worker
```

A migração **não imprime** "Running upgrade" (o `migrations/env.py` não configura log). A prova de que rodou é a consulta do passo 3 mostrar a revisão mais recente de `migrations/versions/`.

Voltar, se der errado: `docker tag clinicas-app:anterior clinicas-app:latest && docker compose up -d`. Se a migração já tiver rodado e o problema for no banco: `docker compose exec -T postgres pg_restore -U postgres -d clinicas --clean --if-exists < ~/antes_update.dump`. Depois que estiver estável, apague `clinicas-app:anterior` e o dump (o dump contém mensagens de clientes).

## Problemas conhecidos

| Sintoma | Causa | Correção |
| --- | --- | --- |
| `ssh` trava sem resposta | Seu IP mudou | Regra SSH do security group → "Meu IP" (passo 2) |
| Log do worker: `code=190 Authentication Error` | Token vencido | Token de usuário do sistema (8.2) |
| Log do worker: `code=133010 Account not registered`; número `PENDING` | Número não registrado na Cloud API | `register` (8.3) |
| Mensagens reais não chegam; teste do painel chega | App não publicado ou app não inscrito na conta | 8.6 e 8.4 |
| `Object with ID ... does not exist` com token válido | O usuário do sistema não tem acesso à conta/número | Atribuir as duas contas (8.2) ou usar número do próprio portfólio (8.1) |
| Resumo ou lembrete falha e conversa funciona | Template ausente ou não aprovado nesta conta | 8.7 |

Para ver erros de envio do worker sem ler o log inteiro:

```bash
docker compose -f docker-compose.prod.yml logs --since 24h worker | grep -oE "code=[0-9]+[^|]*\| (type=[^|]*\| )?message='[^']*'" | sort | uniq -c
```

## O que este deploy não cobre

- Alertas (erro de envio, worker parado, disco cheio): hoje só há restart automático e healthcheck. Sem alerta, uma falha de envio passou 6 dias despercebida
- Banco gerenciado (RDS) e réplica: previsto para o primeiro cliente pagante
- Segredos no Parameter Store em vez de `.env`
