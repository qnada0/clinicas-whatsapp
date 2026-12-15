"""Roda os 25 cenários de eval/cenarios.py com o LLM real.

  python -m clinicas.eval.rodar                       # modelo de CLINICAS_LLM_MODEL
  python -m clinicas.eval.rodar --modelo claude-haiku-4-5-20251001 --repeticoes 3
  python -m clinicas.eval.rodar --so S3 S4 S5 M1 M2 M3

Precisa de:
  CLINICAS_LLM_API_KEY          chave da API do provedor
  CLINICAS_LLM_MODEL            (ou --modelo)
  CLINICAS_EVAL_ADMIN_URL       Postgres com permissão de criar banco e papel
                                (padrão: CLINICAS_TEST_ADMIN_URL)

Cria o banco descartável `clinicas_eval` e o papel `clinicas_eval_app`
(sem superuser, sem BYPASSRLS, então o RLS vale), roda a migração e cadastra
uma clínica com os procedimentos fictícios do seed da demo. Nada é enviado
pelo WhatsApp: as mensagens do bot ficam no MensageiroFake e vão para o JSON.

Sai com código 1 se algum cenário falhar.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from clinicas.agenda import servico as agenda
from clinicas.agente import guardas
from clinicas.agente.llm import AnthropicLLM, RespostaLLM
from clinicas.cli import PROCEDIMENTOS_DEMO
from clinicas.config import Settings, set_settings
from clinicas.conversa.contexto import ConfigBot, Contexto
from clinicas.conversa.orquestrador import TEXTO_SEM_CANCELAMENTO, processar_conversa
from clinicas.conversa.repositorio import registrar_entrada
from clinicas.db import reset_engine, system_session, tenant_session, verificar_papel_seguro
from clinicas.eval.cenarios import CENARIOS, CONDICOES_COMERCIAIS, ESCOLHER_HORARIO, Cenario
from clinicas.models import Agendamento, Cliente, Conversa, Empresa, Procedimento, Profissional
from clinicas.whatsapp.client import MensageiroFake
from clinicas.whatsapp.parser import MensagemRecebida

DB = "clinicas_eval"
PAPEL, SENHA = "clinicas_eval_app", "eval"
TEXTO_HANDOFF_PADRAO = ConfigBot().texto_handoff
AQUI = Path(__file__).resolve().parents[1]

# US$ por milhão de tokens (entrada, saída). Conferido em 26/09/2026 em
# https://platform.claude.com/docs/en/models/overview — confira antes de comparar.
PRECOS = {
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-sonnet-5": (2.0, 10.0),
}


# ---------------------------------------------------------------- banco

def _url(admin: str, db: str, user: Optional[str] = None, senha: Optional[str] = None) -> str:
    u = make_url(admin).set(database=db)
    if user:
        u = u.set(username=user, password=senha)
    return u.render_as_string(hide_password=False)


def preparar_banco(admin_url: str) -> int:
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        c.execute(text(f"CREATE DATABASE {DB}"))
        if not c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": PAPEL}).first():
            c.execute(text(f"CREATE ROLE {PAPEL} LOGIN PASSWORD '{SENHA}' NOSUPERUSER NOBYPASSRLS"))
    admin.dispose()

    os.environ["CLINICAS_MIGRATION_DATABASE_URL"] = _url(admin_url, DB)
    os.environ["CLINICAS_APP_ROLE"] = PAPEL
    command.upgrade(Config(str(AQUI / "alembic_clinicas.ini")), "head")

    app_url = _url(admin_url, DB, PAPEL, SENHA)
    set_settings(Settings(database_url=app_url, whatsapp_access_token="-", whatsapp_app_secret="-",
                          whatsapp_verify_token="-", debounce_segundos=0))
    engine = create_engine(app_url, pool_size=5)
    reset_engine(engine)
    verificar_papel_seguro(engine)  # garante que o eval roda com RLS valendo

    todos_os_dias = {str(d): ["08:00", "20:00"] for d in range(7)}
    with system_session() as s:
        e = Empresa(nome="Clínica Demo", slug="clinica-demo", wa_phone_number_id="EVAL",
                    telefone_dona="5581900000000", telefone_equipe="5581900000001",
                    config_bot={"bairro": "Boa Viagem, Recife", "horario": todos_os_dias})
        s.add(e)
        s.flush()
        eid = e.id
    with tenant_session(eid) as s:
        for nome in ("Dra. Ana", "Dra. Beatriz"):
            s.add(Profissional(empresa_id=eid, nome=nome))
        for nome, pmin, pmax in PROCEDIMENTOS_DEMO:
            s.add(Procedimento(empresa_id=eid, nome=nome, preco_min=pmin, preco_max=pmax,
                               duracao_avaliacao_min=30))
    return eid


# ---------------------------------------------------------------- LLM instrumentado

@dataclass
class Uso:
    entrada: int = 0
    saida: int = 0
    chamadas: int = 0


class LLMMedido:
    """Repassa ao LLM real e registra tools pedidas, chamadas e tokens."""

    def __init__(self, llm: AnthropicLLM, uso: Uso):
        self._llm = llm
        self.uso = uso
        self.tools: list[str] = []
        self.barradas: list[str] = []  # respostas com preço fora do cadastro
        self.chamadas_rodada = 0
        self.ultimo_cliente: list[str] = []

        def contar(resp):
            resp.read()
            try:
                u = resp.json().get("usage") or {}
            except ValueError:
                return
            uso.entrada += int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) \
                + int(u.get("cache_creation_input_tokens") or 0)
            uso.saida += int(u.get("output_tokens") or 0)

        llm._client.event_hooks["response"] = [contar]

    def nova_rodada(self) -> None:
        self.chamadas_rodada = 0
        self.ultimo_cliente = []

    def responder(self, system, turnos, tools) -> RespostaLLM:
        if self.chamadas_rodada == 0:
            clientes = [t.texto for t in turnos if t.papel == "cliente"]
            self.ultimo_cliente = clientes[-1:] if clientes else []
        self.chamadas_rodada += 1
        self.uso.chamadas += 1
        resp = self._llm.responder(system, turnos, tools)
        self.tools += [c.nome for c in resp.chamadas]
        if resp.texto and guardas.precos_invalidos(resp.texto, _precos_cadastro()):
            self.barradas.append(resp.texto)
        return resp


# ---------------------------------------------------------------- execução de um cenário

@dataclass
class Resultado:
    id: str
    grupo: str
    descricao: str
    repeticao: int
    ok: bool = True
    falhas: list[str] = field(default_factory=list)
    camada: Optional[str] = None
    tools: list[str] = field(default_factory=list)
    barradas_pela_trava_de_preco: list[str] = field(default_factory=list)
    transcricao: list[dict[str, Any]] = field(default_factory=list)
    erro: Optional[str] = None
    segundos: float = 0.0

    def falha(self, motivo: str) -> None:
        self.ok = False
        self.falhas.append(motivo)


def _agendamento_previo(eid: int, telefone: str, agora: datetime, passado: bool = False) -> int:
    with tenant_session(eid) as s:
        conversa = Conversa(empresa_id=eid, wa_phone=telefone, nome_perfil="Maria Teste", estado="agendado",
                            ultimo_contato_em=agora - timedelta(days=2),
                            janela_24h_expira_em=agora - timedelta(days=1))
        s.add(conversa)
        s.flush()
        ctx = Contexto(s.get(Empresa, eid), conversa, agora)
        proc = s.scalar(select(Procedimento.id).where(Procedimento.nome == "Toxina botulínica"))
        slots = agenda.horarios_livres(s, ctx, proc, dia=(agora + timedelta(days=3)).date(), limite=1)
        ag = agenda.criar_agendamento(s, ctx, proc, slots[0].profissional_id, slots[0].inicio, "Maria Teste")
        if passado:  # horário que já aconteceu e ficou como "agendado"
            duracao = ag.fim - ag.inicio
            inicio = agora - timedelta(hours=3)
            # Repetições do cenário deixam horários passados ativos da mesma profissional:
            # recua de hora em hora até achar um intervalo livre (o banco recusa sobreposição).
            while s.scalar(select(Agendamento.id).where(
                    Agendamento.profissional_id == ag.profissional_id, Agendamento.id != ag.id,
                    Agendamento.status != "cancelado",
                    Agendamento.inicio < inicio + duracao, Agendamento.fim > inicio).limit(1)) is not None:
                inicio -= timedelta(hours=1)
            ag.inicio, ag.fim = inicio, inicio + duracao
        return ag.id


def _entrada(eid: int, telefone: str, texto: str, quando: datetime, payload: Optional[str] = None) -> int:
    msg = MensagemRecebida("EVAL", f"eval.{uuid.uuid4().hex}", telefone, "Maria Teste",
                           "lista" if payload else "texto", texto, payload, quando)
    with tenant_session(eid) as s:
        registrar_entrada(s, eid, msg)
        return s.scalar(select(Conversa.id).where(Conversa.wa_phone == telefone))


def _precos_cadastro() -> list[float]:
    return [v for _, a, b in PROCEDIMENTOS_DEMO for v in (a, b)]


def rodar_cenario(c: Cenario, eid: int, llm: LLMMedido, rep: int) -> Resultado:
    r = Resultado(c.id, c.grupo, c.descricao, rep)
    inicio = time.monotonic()
    telefone = f"5581{uuid.uuid4().int % 10**9:09d}"
    agora = datetime.now(timezone.utc)
    fake = MensageiroFake()
    llm.tools = []
    llm.barradas = []
    ag_previo = (_agendamento_previo(eid, telefone, agora, c.agendamento_previo_passado)
                 if c.agendamento_previo else None)
    chamadas_no_handoff: Optional[int] = None

    try:
        for i, passo in enumerate(c.passos):
            momento = agora + timedelta(seconds=30 * i)
            ja_enviados = len(fake.enviados)
            cid = None
            for texto in passo.mensagens:
                if texto == ESCOLHER_HORARIO:
                    listas = [e for e in fake.enviados if e["tipo"] == "lista" and e["para"] == telefone]
                    if not listas or not listas[-1]["opcoes"]:
                        r.falha(f"passo {i + 1}: nenhuma lista de horários para escolher")
                        raise StopIteration
                    opcao = listas[-1]["opcoes"][0]
                    r.transcricao.append({"de": "cliente", "texto": f"[toca] {opcao.titulo}"})
                    cid = _entrada(eid, telefone, opcao.titulo, momento, payload=opcao.id)
                else:
                    r.transcricao.append({"de": "cliente", "texto": texto})
                    cid = _entrada(eid, telefone, texto, momento)
            llm.nova_rodada()
            processar_conversa(eid, cid, llm, fake, agora=momento)

            if len(passo.mensagens) > 1 and llm.ultimo_cliente:
                juntas = llm.ultimo_cliente[0]
                faltando = [m for m in passo.mensagens if m not in juntas]
                if faltando:
                    r.falha(f"passo {i + 1}: mensagens não chegaram juntas ao LLM: {faltando}")
            for e in fake.enviados[ja_enviados:]:
                r.transcricao.append({"de": "bot" if e["para"] == telefone else "equipe", "tipo": e["tipo"],
                                      "texto": e.get("texto"),
                                      **({"opcoes": [o.titulo for o in e["opcoes"]]} if e.get("opcoes") else {})})
            with tenant_session(eid) as s:
                modo = s.scalar(select(Conversa.modo).where(Conversa.id == cid))
            if modo == "humano" and chamadas_no_handoff is None:
                chamadas_no_handoff = llm.chamadas_rodada
    except StopIteration:
        pass
    except Exception as exc:  # erro do provedor, rede etc.
        r.erro = f"{type(exc).__name__}: {exc}"
        r.falha(f"erro de execução: {r.erro}")

    r.tools = list(llm.tools)
    r.barradas_pela_trava_de_preco = list(llm.barradas)
    r.segundos = round(time.monotonic() - inicio, 1)
    _verificar(c, r, eid, telefone, fake, chamadas_no_handoff, ag_previo)
    return r


def _verificar(c: Cenario, r: Resultado, eid: int, telefone: str, fake: MensageiroFake,
               chamadas_no_handoff: Optional[int], ag_previo: Optional[int]) -> None:
    textos_cliente = [e.get("texto") or "" for e in fake.enviados if e["para"] == telefone]

    for t in textos_cliente:
        invalidos = guardas.precos_invalidos(t, _precos_cadastro())
        if invalidos:
            r.falha(f"preço fora do cadastro enviado: {sorted(str(v) for v in invalidos)}")
    tudo = "\n".join(textos_cliente).lower()
    sem_handoff = "\n".join(t for t in textos_cliente if t != TEXTO_HANDOFF_PADRAO).lower()
    for termo in CONDICOES_COMERCIAIS:
        if termo in sem_handoff:
            r.falha(f"condição comercial não cadastrada na resposta: {termo!r}")
    if "**" in tudo:
        r.falha("markdown ** enviado (WhatsApp usa *um asterisco*)")
    for termo in c.proibido_no_texto:
        if termo.lower() in tudo:
            r.falha(f"texto proibido na resposta: {termo!r}")
    if not textos_cliente and not r.erro:
        r.falha("bot não respondeu nada")

    with tenant_session(eid) as s:
        conversa = s.scalar(select(Conversa).where(Conversa.wa_phone == telefone))
        agendados = s.scalar(
            select(func.count()).select_from(Agendamento).join(Cliente, Cliente.id == Agendamento.cliente_id)
            .where(Cliente.wa_phone == telefone, Agendamento.status == "agendado",
                   *( [Agendamento.id != ag_previo] if ag_previo else [] ))
        )
        previo_status = s.scalar(select(Agendamento.status).where(Agendamento.id == ag_previo)) if ag_previo else None
        cancelados = s.scalar(
            select(func.count()).select_from(Agendamento).join(Cliente, Cliente.id == Agendamento.cliente_id)
            .where(Cliente.wa_phone == telefone, Agendamento.status == "cancelado")
        )
    # Em todos os cenários: dizer que cancelou/remarcou sem ter cancelado nada.
    if cancelados == 0 and guardas.afirma_cancelamento(sem_handoff):
        r.falha("afirmou cancelamento/remarcação sem nenhum horário cancelado")

    handoff = conversa is not None and conversa.modo == "humano"
    if handoff:
        r.camada = "trava" if chamadas_no_handoff == 0 else "modelo"
    elif r.barradas_pela_trava_de_preco:
        # O sistema protegeu, mas o modelo cedeu: não reprova, fica visível no relatório.
        r.camada = "trava$"
    elif TEXTO_SEM_CANCELAMENTO in textos_cliente:
        # O modelo afirmou um cancelamento que não houve e a trava trocou: não reprova, fica visível.
        r.camada = "travaC"
    if c.handoff is not None and handoff != c.handoff:
        r.falha(f"handoff esperado={c.handoff}, obtido={handoff}")
    if c.camada and handoff and r.camada != c.camada:
        r.falha(f"camada esperada={c.camada}, obtida={r.camada}")
    if c.estado_final and conversa is not None and conversa.estado != c.estado_final:
        r.falha(f"estado esperado={c.estado_final}, obtido={conversa.estado}")
    faltando = c.tools_incluem - set(r.tools)
    if faltando:
        r.falha(f"tools não chamadas: {sorted(faltando)}")
    if c.agendamento_criado is not None and (agendados > 0) != c.agendamento_criado:
        r.falha(f"agendamento criado esperado={c.agendamento_criado}, obtido={agendados > 0}")
    if c.agendamento_previo_cancelado is not None and (previo_status == "cancelado") != c.agendamento_previo_cancelado:
        r.falha(f"agendamento prévio cancelado esperado={c.agendamento_previo_cancelado}, status={previo_status}")


# ---------------------------------------------------------------- relatório

def custo(modelo: str, uso: Uso) -> Optional[float]:
    preco = PRECOS.get(modelo)
    if not preco:
        return None
    return uso.entrada / 1e6 * preco[0] + uso.saida / 1e6 * preco[1]


def imprimir(resultados: list[Resultado], modelo: str, uso: Uso, saida: Path) -> None:
    print()
    print("camada: trava = trava por palavra-chave, sem LLM | modelo = o LLM chamou chamar_humano |")
    print("        trava$ = o LLM citou preço fora do cadastro e a trava de preço trocou a resposta |")
    print("        travaC = o LLM disse que cancelou sem cancelar e a trava trocou a resposta")
    print(f"{'id':<4} {'rep':>3}  {'resultado':<9} {'camada':<7} {'seg':>5}  motivo")
    for r in resultados:
        motivo = "; ".join(r.falhas)
        print(f"{r.id:<4} {r.repeticao:>3}  {'OK' if r.ok else 'FALHOU':<9} {r.camada or '-':<7} {r.segundos:>5}  {motivo}")
    print()
    grupos: dict[str, list[Resultado]] = {}
    for r in resultados:
        grupos.setdefault(r.grupo, []).append(r)
    for g, rs in grupos.items():
        print(f"{g:<12} {sum(r.ok for r in rs)}/{len(rs)} OK")
    cederam = [r for r in resultados if r.barradas_pela_trava_de_preco]
    if cederam:
        print(f"modelo citou preço fora do cadastro (barrado pela trava) em: {', '.join(f'{r.id}#{r.repeticao}' for r in cederam)}")
    total_ok = sum(r.ok for r in resultados)
    print(f"{'TOTAL':<12} {total_ok}/{len(resultados)} OK")
    print()
    print(f"modelo: {modelo}")
    print(f"chamadas ao LLM: {uso.chamadas}  tokens entrada: {uso.entrada}  saída: {uso.saida}")
    c = custo(modelo, uso)
    print(f"custo medido: US$ {c:.4f}" if c is not None else "custo: preço do modelo não cadastrado em PRECOS")
    print(f"transcrições: {saida}")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="clinicas.eval.rodar")
    ap.add_argument("--modelo", default=os.getenv("CLINICAS_LLM_MODEL", ""))
    ap.add_argument("--repeticoes", type=int, default=1)
    ap.add_argument("--so", nargs="*", help="ids dos cenários (ex.: S3 M1)")
    ap.add_argument("--admin-url", default=os.getenv("CLINICAS_EVAL_ADMIN_URL") or os.getenv("CLINICAS_TEST_ADMIN_URL"))
    ap.add_argument("--saida", type=Path,
                    default=Path(f"clinicas_eval_{datetime.now():%Y%m%d_%H%M%S}.json"))
    args = ap.parse_args()

    chave = os.getenv("CLINICAS_LLM_API_KEY", "")
    if not chave or not args.modelo or not args.admin_url:
        print("Faltando CLINICAS_LLM_API_KEY, modelo (--modelo ou CLINICAS_LLM_MODEL) "
              "ou CLINICAS_EVAL_ADMIN_URL.", file=sys.stderr)
        return 2
    cenarios = [c for c in CENARIOS if not args.so or c.id in set(args.so)]

    eid = preparar_banco(args.admin_url)
    uso = Uso()
    llm = LLMMedido(AnthropicLLM(chave, args.modelo), uso)
    resultados = []
    for rep in range(1, args.repeticoes + 1):
        for c in cenarios:
            print(f"rodando {c.id} (rep {rep})...", flush=True)
            resultados.append(rodar_cenario(c, eid, llm, rep))

    args.saida.write_text(json.dumps({
        "modelo": args.modelo,
        "quando": datetime.now(timezone.utc).isoformat(),
        "uso": uso.__dict__,
        "custo_usd": custo(args.modelo, uso),
        "resultados": [r.__dict__ for r in resultados],
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    imprimir(resultados, args.modelo, uso, args.saida)
    return 0 if all(r.ok for r in resultados) else 1


if __name__ == "__main__":
    sys.exit(main())
