# WhatsApp AI receptionist for aesthetic clinics

![tests](https://github.com/qnada0/clinicas-whatsapp/actions/workflows/tests.yml/badge.svg)

A WhatsApp bot that answers patients of aesthetic clinics, books evaluation appointments and hands the conversation over to the clinic staff when a human is needed. Running in production as a demo (Brazil, Portuguese-speaking users).

> **Resumo em português:** bot de WhatsApp com IA para clínicas de estética. Responde preços do cadastro, agenda avaliações por lista de horários, confirma por botões, manda lembrete e resumo diário, remarca e cancela, e passa para a equipe quando a pergunta é de saúde, pedido de desconto ou o bot não entende. Multi-clínica com isolamento por RLS no PostgreSQL, travas determinísticas em volta do LLM, 89 testes automatizados e uma avaliação com o modelo real. Em produção como demo. Detalhes técnicos em português em [`clinicas/README.md`](clinicas/README.md) e [`clinicas/deploy/DEPLOY.md`](clinicas/deploy/DEPLOY.md).

## What it does

- Answers prices **only from the clinic's catalog** and books appointments from a tappable list of free slots.
- Confirms attendance with buttons, sends a reminder (WhatsApp template), reschedules and cancels.
- Sends the clinic owner a daily summary.
- Hands over to the staff on health questions, price negotiation, complaints or repeated misunderstandings — the bot never gives clinical advice.

## Architecture

```
WhatsApp Cloud API ──webhook──> Caddy (HTTPS) ──> API (FastAPI)
                                                   │  HMAC-SHA256 signature check
                                                   │  idempotent insert, 200 right away
                                                   ▼
                                             PostgreSQL 16  ◄── Row-Level Security per clinic
                                                   ▲
                                                   │  FOR UPDATE SKIP LOCKED, debounce
                                             Worker ──> LLM (Claude Haiku) with 6 typed tools
                                                   │
                                                   └─> WhatsApp Cloud API (replies, templates)
Jobs in the worker: reminders · daily summary · LGPD retention · return-to-bot timeout
Backups: daily pg_dump to S3 (encrypted, 30-day expiry)
```

## Technical decisions

| Decision | Why |
|---|---|
| **Row-Level Security per clinic**, app connects with a role that is not superuser, not `BYPASSRLS` and not the table owner (the API refuses to start otherwise) | Postgres silently skips RLS for those roles; a startup check turns a silent leak into a hard failure |
| Tenant set with `set_config(..., true)` (transaction-local) | A pooled connection never carries the previous request's tenant — covered by `test_tenant_nao_vaza_para_a_proxima_conexao_do_pool` |
| Tenant comes only from the webhook's phone number id | No tool accepts a clinic id, phone or free-form time; booking only accepts a slot id returned by the search tool |
| Double booking blocked in the database (`EXCLUDE USING gist`) | Two concurrent requests for the same slot: one wins, the other gets new options (tested with two threads) |
| **Deterministic guards around the LLM** | Health terms and counter-offers go to staff without calling the model; replies quoting a price not in the catalog are discarded; replies claiming a cancellation that did not happen are replaced |
| One active appointment per client | Prevents duplicate bookings when the model misreads "cancel" |
| At-most-once sending | Mark as processed, commit, then send — a failure is logged, never resent |
| Evaluation with the real model | 25 scripted conversations (flow, health, price, prompt injection, reschedule, burst messages) with repetitions and measured cost; every bug found in manual testing became a test and a scenario before the fix shipped |

## Running the tests

Requires PostgreSQL 14+ with `btree_gist` and a superuser URL (the tests create their own database and app role).

```bash
pip install -r clinicas/requirements.txt
CLINICAS_TEST_ADMIN_URL="postgresql+psycopg://postgres:<password>@localhost:5432/postgres" \
  python -m pytest clinicas/tests -q
```

LLM evaluation (calls the real model; not part of CI):

```bash
export CLINICAS_LLM_API_KEY=...            # never commit it
export CLINICAS_EVAL_ADMIN_URL="postgresql+psycopg://postgres@localhost:5433/postgres"
python -m clinicas.eval.rodar --modelo claude-haiku-4-5-20251001
```

## Repository layout

```
clinicas/
  whatsapp/   webhook (HMAC, idempotency), payload parser, Graph API client
  conversa/   orchestrator (guards first, LLM after), state machine, context
  agente/     tools, deterministic guards, LLM adapter, system prompt
  agenda/     free slots, booking with DB-level conflict lock
  jobs/       reminders, daily summary, retention, handoff timeout
  migrations/ Alembic (RLS policies, roles, constraints)
  eval/       scenarios + runner against the real LLM
  tests/      89 tests against a real PostgreSQL
  deploy/     Docker Compose, Caddy, backup script, deploy guide
```

---

© 2026 Andrade Automações. Source available for evaluation; all rights reserved.
