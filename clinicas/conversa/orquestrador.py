"""Orquestrador: decide o que é regra fixa e o que vai para o LLM.

Fluxo por conversa (chamado pelo worker depois do debounce):
1. Trava a linha da conversa (FOR UPDATE SKIP LOCKED): um worker por conversa.
2. Junta as mensagens pendentes numa rodada só.
3. Regras fixas primeiro: modo humano, botões/lista, mídia, termos clínicos.
4. Senão, rodada do LLM com tools e trava de preço.
5. Marca como processadas e faz commit; só então envia (at-most-once:
   falha de envio é registrada, não reenviada, para não duplicar mensagem).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from clinicas.agenda import servico as agenda
from clinicas.agente import guardas, tools
from clinicas.agente.llm import LLM, Turno
from clinicas.agente.prompt import montar_system
from clinicas.conversa.contexto import Contexto
from clinicas.conversa.estados import Estado, TransicaoInvalida, transicionar
from clinicas.conversa.repositorio import registrar_saida
from clinicas.db import tenant_session
from clinicas.models import Agendamento, Cliente, Conversa, Empresa, Lembrete, Mensagem, Procedimento
from clinicas.whatsapp.client import MAX_CORPO_INTERATIVO, Botao, Mensageiro, OpcaoLista

logger = logging.getLogger(__name__)

HISTORICO_MAX = 20
ITERACOES_TOOLS_MAX = 4
FALHAS_ATE_HANDOFF = 2
TIPOS_MIDIA = {"audio", "imagem", "video", "figurinha", "documento", "localizacao", "contato", "outro"}

TEXTO_MIDIA = "Por aqui eu só consigo ler texto 🙏 Pode me escrever sua dúvida?"
TEXTO_PRECO_INSEGURO = "Vou confirmar esse valor com a equipe e já te respondem aqui."
TEXTO_SEM_CANCELAMENTO = ("Não encontrei avaliação futura no seu nome para cancelar ou remarcar. "
                          "Quer que eu veja um novo horário?")


@dataclass
class Acao:
    tipo: str  # texto | lista | botoes | aviso_equipe
    texto: str
    opcoes: list[OpcaoLista] = field(default_factory=list)
    botoes: list[Botao] = field(default_factory=list)


@dataclass
class Rodada:
    acoes: list[Acao] = field(default_factory=list)
    handoff_motivo: Optional[str] = None

    def texto(self, t: str) -> None:
        if t:
            self.acoes.append(Acao("texto", t))


def _fmt(ctx: Contexto, momento: datetime) -> str:
    local = momento.astimezone(ctx.tz)
    dias = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
    return f"{dias[local.weekday()]} {local:%d/%m} às {local:%H:%M}"


def _lista_horarios(ctx: Contexto, slots: list[agenda.Slot], corpo: str) -> Acao:
    return Acao(
        "lista",
        corpo,
        opcoes=[OpcaoLista(sl.id_lista, _fmt(ctx, sl.inicio), sl.profissional_nome) for sl in slots],
    )


def _botoes_confirmacao(ag_id: int) -> list[Botao]:
    return [Botao(f"CONFIRMAR:{ag_id}", "Confirmo"), Botao(f"REMARCAR:{ag_id}", "Preciso remarcar")]


def _handoff(s: Session, ctx: Contexto, rodada: Rodada, motivo: str) -> None:
    ctx.conversa.modo = "humano"
    ctx.conversa.humano_desde = ctx.agora
    ctx.conversa.falhas_seguidas = 0
    rodada.handoff_motivo = motivo
    rodada.texto(ctx.config.texto_handoff)
    nome = ctx.conversa.nome_perfil or ctx.wa_phone
    rodada.acoes.append(Acao("aviso_equipe", f"Atendimento humano: {nome} ({ctx.wa_phone}). Motivo: {motivo}"))


def _pos_agendamento(s: Session, ctx: Contexto, rodada: Rodada, ag: Agendamento) -> None:
    """Menos de 24h de antecedência: confirmação imediata com botões (grátis,
    dentro da janela). Com mais: confirmação simples; o lembrete sai depois."""
    quando = _fmt(ctx, ag.inicio)
    if ag.inicio - ctx.agora < timedelta(hours=24):
        rodada.acoes.append(
            Acao("botoes", f"Agendado: avaliação {quando}. Pode confirmar sua presença?", botoes=_botoes_confirmacao(ag.id))
        )
        s.execute(
            insert(Lembrete)
            .values(
                empresa_id=ctx.empresa_id,
                agendamento_id=ag.id,
                tipo="confirmacao_imediata",
                agendado_para=ctx.agora,
                enviado_em=ctx.agora,
            )
            .on_conflict_do_nothing(index_elements=[Lembrete.agendamento_id, Lembrete.tipo])
        )
    else:
        rodada.texto(f"Prontinho! Avaliação agendada para {quando}. Um dia antes eu te lembro por aqui 😊")


def _tratar_payload(s: Session, ctx: Contexto, rodada: Rodada, payload: str) -> bool:
    """Botões e lista são tratados sem LLM. Devolve False se o payload não é nosso."""
    prefixo = payload.split(":", 1)[0]
    try:
        if prefixo == "SLOT":
            proc_id = (ctx.conversa.contexto or {}).get("procedimento_id")
            if not proc_id:
                return False
            prof_id, inicio = tools.parse_slot_id(payload)
            try:
                ctx.conversa.estado = transicionar(ctx.conversa.estado, Estado.OFERECENDO_HORARIOS)
                ag = agenda.criar_agendamento(s, ctx, proc_id, prof_id, inicio, ctx.conversa.nome_perfil or "")
            except agenda.JaTemAgendamento as exc:
                rodada.texto(f"Você já tem avaliação marcada para {_fmt(ctx, exc.agendamento.inicio)}. "
                             "Quer remarcar ou cancelar esse horário?")
                return True
            except agenda.ConflitoHorario:
                slots = agenda.horarios_livres(s, ctx, proc_id, limite=3)
                if slots:
                    rodada.acoes.append(_lista_horarios(ctx, slots, "Esse horário acabou de ser ocupado 😕 Veja outras opções:"))
                else:
                    _handoff(s, ctx, rodada, "sem horários livres após conflito")
                return True
            ctx.conversa.estado = transicionar(ctx.conversa.estado, Estado.AGENDADO)
            tools._upsert_lead(s, ctx, procedimento_id=proc_id, status="agendado")
            _pos_agendamento(s, ctx, rodada, ag)
            return True

        if prefixo in {"CONFIRMAR", "REMARCAR"}:
            ag_id = int(payload.split(":", 1)[1])
            s.execute(
                update(Lembrete)
                .where(Lembrete.agendamento_id == ag_id, Lembrete.resposta.is_(None))
                .values(resposta="confirmado" if prefixo == "CONFIRMAR" else "remarcar")
            )
            if prefixo == "CONFIRMAR":
                ag = agenda.confirmar(s, ctx, ag_id)
                if ctx.conversa.estado == Estado.AGENDADO.value:
                    ctx.conversa.estado = transicionar(ctx.conversa.estado, Estado.CONFIRMADO)
                rodada.texto(f"Presença confirmada ✅ Te esperamos {_fmt(ctx, ag.inicio)}.")
                return True
            ag = agenda.cancelar(s, ctx, ag_id)
            ctx.conversa.estado = transicionar(ctx.conversa.estado, Estado.OFERECENDO_HORARIOS)
            ctx.conversa.contexto = {**(ctx.conversa.contexto or {}), "procedimento_id": ag.procedimento_id}
            slots = agenda.horarios_livres(s, ctx, ag.procedimento_id, limite=3)
            if slots:
                rodada.acoes.append(_lista_horarios(ctx, slots, "Sem problema! Liberei seu horário. Escolha um novo:"))
            else:
                _handoff(s, ctx, rodada, "remarcação sem horários livres")
            return True
    except (agenda.ErroAgenda, TransicaoInvalida, ValueError) as exc:
        logger.info("payload %s recusado: %s", payload, exc)
        rodada.texto("Esse botão não vale mais. Me diz por aqui o que você precisa?")
        return True
    return False


def _historico(s: Session, conversa_id: int) -> list[Turno]:
    msgs = list(
        s.scalars(
            select(Mensagem)
            .where(Mensagem.conversa_id == conversa_id, Mensagem.conteudo.isnot(None))
            .order_by(Mensagem.criado_em.desc(), Mensagem.id.desc())
            .limit(HISTORICO_MAX)
        )
    )[::-1]
    turnos: list[Turno] = []
    for m in msgs:
        papel = "cliente" if m.direcao == "entrada" else "assistente"
        if turnos and turnos[-1].papel == papel:
            turnos[-1].texto += "\n" + m.conteudo
        else:
            turnos.append(Turno(papel, m.conteudo))
    return turnos


def _cancelou_recentemente(s: Session, ctx: Contexto) -> bool:
    """Houve cancelamento de horário deste telefone nas últimas 24h (ex.: o cliente
    pergunta "foi cancelado mesmo?" e o modelo confirma algo que já aconteceu)."""
    return s.scalar(
        select(Agendamento.id)
        .join(Cliente, Cliente.id == Agendamento.cliente_id)
        .where(Cliente.wa_phone == ctx.wa_phone, Agendamento.cancelado_em >= ctx.agora - timedelta(hours=24))
        .limit(1)
    ) is not None


def _precos_permitidos(s: Session) -> list[Any]:
    rows = s.execute(select(Procedimento.preco_min, Procedimento.preco_max).where(Procedimento.ativo.is_(True))).all()
    return [v for r in rows for v in r]


def _rodada_llm(s: Session, ctx: Contexto, rodada: Rodada, llm: LLM) -> None:
    system = montar_system(ctx)
    turnos = _historico(s, ctx.conversa.id)
    schemas = tools.schemas()
    efeitos = tools.Efeitos()
    texto_final = ""
    tentou_corrigir_preco = False

    for _ in range(ITERACOES_TOOLS_MAX + 1):
        resp = llm.responder(system, turnos, schemas)
        if resp.chamadas:
            turnos.append(Turno("assistente", resp.texto, chamadas=resp.chamadas))
            resultados = [(c.id, tools.executar(s, ctx, c.nome, c.argumentos, efeitos)) for c in resp.chamadas]
            turnos.append(Turno("resultado_tools", resultados=resultados))
            if efeitos.handoff_motivo:
                break
            continue
        invalidos = guardas.precos_invalidos(resp.texto, _precos_permitidos(s))
        if invalidos and not tentou_corrigir_preco:
            tentou_corrigir_preco = True
            turnos.append(Turno("assistente", resp.texto))
            turnos.append(Turno("cliente", "[sistema] Sua resposta citou valor que não veio das ferramentas. "
                                           "Reescreva sem inventar preço."))
            continue
        if invalidos:
            texto_final = TEXTO_PRECO_INSEGURO
            ctx.conversa.falhas_seguidas += 1
        else:
            texto_final = resp.texto
        break

    if efeitos.handoff_motivo:
        _handoff(s, ctx, rodada, efeitos.handoff_motivo)
        return
    if (texto_final and not efeitos.cancelou and guardas.afirma_cancelamento(texto_final)
            and not _cancelou_recentemente(s, ctx)):
        # O modelo afirmou um cancelamento que não aconteceu: nunca mandar isso ao cliente.
        logger.warning("conversa %s: resposta afirmava cancelamento sem ferramenta; trocada", ctx.conversa.id)
        texto_final = TEXTO_SEM_CANCELAMENTO
    if not texto_final and not efeitos.enviar_lista and not efeitos.agendamento_criado:
        ctx.conversa.falhas_seguidas += 1
        texto_final = "Não entendi bem 🤔 Pode me explicar de outro jeito?"
    elif texto_final != TEXTO_PRECO_INSEGURO:
        ctx.conversa.falhas_seguidas = 0

    if ctx.conversa.falhas_seguidas >= FALHAS_ATE_HANDOFF:
        _handoff(s, ctx, rodada, "bot não entendeu duas vezes seguidas")
        return

    if efeitos.enviar_lista and texto_final and len(texto_final) <= MAX_CORPO_INTERATIVO:
        # Texto do modelo vira o corpo da lista: uma mensagem só, sem repetir
        # "escolha na lista" no texto e no corpo.
        rodada.acoes.append(_lista_horarios(ctx, efeitos.enviar_lista, texto_final))
    else:
        rodada.texto(texto_final)
        if efeitos.enviar_lista:
            rodada.acoes.append(_lista_horarios(ctx, efeitos.enviar_lista, "Escolha um horário na lista:"))
    if efeitos.agendamento_criado:
        ag = s.get(Agendamento, efeitos.agendamento_criado)
        _pos_agendamento(s, ctx, rodada, ag)


def _primeira_resposta(s: Session, conversa_id: int) -> bool:
    return s.scalar(
        select(Mensagem.id).where(Mensagem.conversa_id == conversa_id, Mensagem.direcao == "saida").limit(1)
    ) is None


def _decidir(s: Session, ctx: Contexto, pendentes: list[Mensagem], llm: LLM) -> Rodada:
    rodada = Rodada()
    if ctx.conversa.modo == "humano":
        # Equipe está atendendo: o bot só registra. Exceção: o botão "Confirmo"
        # (lembrete/confirmação) é resposta estruturada, sem LLM, e a equipe ganha
        # a confirmação de graça. "Preciso remarcar" fica com a equipe, para o bot
        # não oferecer horários no meio do atendimento humano.
        confirmacoes = [m for m in pendentes if (m.payload or "").startswith("CONFIRMAR:")]
        if confirmacoes:
            _tratar_payload(s, ctx, rodada, confirmacoes[-1].payload)
        return rodada

    com_payload = [m for m in pendentes if m.payload]
    if com_payload and _tratar_payload(s, ctx, rodada, com_payload[-1].payload):
        return rodada

    textos = [m.conteudo for m in pendentes if m.tipo in {"texto", "botao", "lista"} and m.conteudo]
    if not textos:
        if any(m.tipo in TIPOS_MIDIA for m in pendentes):
            rodada.texto(TEXTO_MIDIA)
        return rodada

    if guardas.pede_orientacao_clinica("\n".join(textos)):
        _handoff(s, ctx, rodada, "pergunta de saúde")
        return rodada

    if guardas.propoe_valor("\n".join(textos)):
        _handoff(s, ctx, rodada, "contraproposta de valor")
        return rodada

    try:
        with s.begin_nested():
            _rodada_llm(s, ctx, rodada, llm)
    except Exception:  # falha do provedor de LLM não pode travar a conversa
        logger.exception("falha na rodada do LLM, conversa %s", ctx.conversa.id)
        rodada = Rodada()  # o savepoint desfez o que a rodada gravou
        _handoff(s, ctx, rodada, "erro no bot")
    return rodada


def processar_conversa(
    empresa_id: int,
    conversa_id: int,
    llm: LLM,
    mensageiro: Mensageiro,
    agora: Optional[datetime] = None,
) -> Optional[Rodada]:
    agora = agora or datetime.now(timezone.utc)
    with tenant_session(empresa_id) as s:
        conversa = s.scalar(
            select(Conversa).where(Conversa.id == conversa_id).with_for_update(skip_locked=True)
        )
        if conversa is None:
            return None  # outro worker está nela
        pendentes = list(
            s.scalars(
                select(Mensagem)
                .where(Mensagem.conversa_id == conversa_id, Mensagem.direcao == "entrada",
                       Mensagem.processada_em.is_(None))
                .order_by(Mensagem.criado_em, Mensagem.id)
            )
        )
        if not pendentes:
            return None
        empresa = s.get(Empresa, empresa_id)
        ctx = Contexto(empresa=empresa, conversa=conversa, agora=agora)
        primeira = _primeira_resposta(s, conversa_id)

        rodada = _decidir(s, ctx, pendentes, llm)

        cfg = ctx.config
        if primeira and cfg.link_privacidade and rodada.acoes:
            rodada.acoes.insert(0, Acao("texto", f"Seus dados são usados só para este atendimento: {cfg.link_privacidade}"))
        for m in pendentes:
            m.processada_em = agora
        destino = conversa.wa_phone
        phone_number_id = empresa.wa_phone_number_id
        equipe = empresa.telefone_equipe

    enviados = _enviar(rodada, mensageiro, phone_number_id, destino, equipe)
    if enviados:
        with tenant_session(empresa_id) as s:
            for acao, wa_id in enviados:
                registrar_saida(s, empresa_id, conversa_id, acao.texto, tipo=acao.tipo, wa_message_id=wa_id)
    return rodada


def _enviar(rodada: Rodada, m: Mensageiro, phone_number_id: str, destino: str,
            equipe: Optional[str]) -> list[tuple[Acao, Optional[str]]]:
    enviados = []
    for acao in rodada.acoes:
        try:
            if acao.tipo == "texto":
                wa_id = m.enviar_texto(phone_number_id, destino, acao.texto)
            elif acao.tipo == "lista":
                wa_id = m.enviar_lista(phone_number_id, destino, acao.texto, "Ver horários", acao.opcoes)
            elif acao.tipo == "botoes":
                wa_id = m.enviar_botoes(phone_number_id, destino, acao.texto, acao.botoes)
            elif acao.tipo == "aviso_equipe":
                if equipe:
                    # Fora da janela de 24h da equipe isto falha; ver README (template aviso_equipe).
                    m.enviar_texto(phone_number_id, equipe, acao.texto)
                continue
            else:
                continue
            enviados.append((acao, wa_id))
        except Exception:
            logger.exception("falha ao enviar %s para %s", acao.tipo, destino)
    return enviados
