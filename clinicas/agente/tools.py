"""Tools do agente. Cada uma valida a entrada com pydantic (campos extras são
recusados), roda com o Contexto confiável e devolve um resultado curto em JSON.

Nenhuma tool aceita empresa_id, telefone ou horário livre: o agendamento só
usa `slot_id` devolvido por buscar_horarios, então o LLM não consegue inventar
horário nem agendar em outra clínica.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from clinicas.agenda import servico as agenda
from clinicas.conversa.contexto import Contexto
from clinicas.conversa.estados import Estado, TransicaoInvalida, transicionar
from clinicas.models import Lead, Procedimento

logger = logging.getLogger(__name__)

Turno = Literal["manha", "tarde", "noite"]


class _Entrada(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListarProcedimentosIn(_Entrada):
    pass


class RegistrarInteresseIn(_Entrada):
    procedimento_id: int
    primeira_vez: Optional[bool] = None
    turno: Optional[Turno] = None


class BuscarHorariosIn(_Entrada):
    procedimento_id: int
    dia: Optional[date] = Field(None, description="YYYY-MM-DD; omita para os próximos dias")
    turno: Optional[Turno] = None


class CriarAgendamentoIn(_Entrada):
    slot_id: str = Field(description="id devolvido por buscar_horarios")
    procedimento_id: int
    nome: str = Field(min_length=2, max_length=120)


class RemarcarOuCancelarIn(_Entrada):
    acao: Literal["cancelar", "remarcar"]
    agendamento_id: Optional[int] = Field(None, description="omita para o próximo agendamento do cliente")


class ChamarHumanoIn(_Entrada):
    motivo: str = Field(min_length=3, max_length=200)


@dataclass
class Efeitos:
    """O que a tool pede para o orquestrador fazer além de responder ao LLM."""

    enviar_lista: list[agenda.Slot] = field(default_factory=list)
    handoff_motivo: Optional[str] = None
    agendamento_criado: Optional[int] = None
    cancelou: bool = False  # remarcar_ou_cancelar cancelou de fato um horário nesta rodada


@dataclass
class ToolDef:
    nome: str
    descricao: str
    entrada: type[_Entrada]
    executar: Callable[[Session, Contexto, Any, Efeitos], dict]

    def schema(self) -> dict:
        s = self.entrada.model_json_schema()
        s.pop("title", None)
        return {"name": self.nome, "description": self.descricao, "input_schema": s}


def _mudar_estado(ctx: Contexto, novo: Estado) -> None:
    ctx.conversa.estado = transicionar(ctx.conversa.estado, novo)


def _formatar_slot(ctx: Contexto, slot: agenda.Slot) -> str:
    local = slot.inicio.astimezone(ctx.tz)
    dias = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
    return f"{dias[local.weekday()]} {local:%d/%m} às {local:%H:%M}"


def _upsert_lead(s: Session, ctx: Contexto, **campos: Any) -> None:
    valores = {"empresa_id": ctx.empresa_id, "conversa_id": ctx.conversa.id, **campos}
    stmt = insert(Lead).values(**valores)
    s.execute(
        stmt.on_conflict_do_update(
            index_elements=[Lead.conversa_id],
            set_={**{k: stmt.excluded[k] for k in campos}, "atualizado_em": ctx.agora},
        )
    )


def _listar_procedimentos(s: Session, ctx: Contexto, _: ListarProcedimentosIn, ef: Efeitos) -> dict:
    procs = s.scalars(select(Procedimento).where(Procedimento.ativo.is_(True)).order_by(Procedimento.nome))
    return {
        "procedimentos": [
            {
                "id": p.id,
                "nome": p.nome,
                "preco_min": float(p.preco_min) if p.preco_min is not None else None,
                "preco_max": float(p.preco_max) if p.preco_max is not None else None,
                "duracao_avaliacao_min": p.duracao_avaliacao_min,
            }
            for p in procs
        ]
    }


def _registrar_interesse(s: Session, ctx: Contexto, e: RegistrarInteresseIn, ef: Efeitos) -> dict:
    agenda.procedimento_ativo(s, e.procedimento_id)
    if ctx.conversa.estado == Estado.NOVO.value:
        _mudar_estado(ctx, Estado.QUALIFICANDO)
    ctx.conversa.contexto = {
        **(ctx.conversa.contexto or {}),
        "procedimento_id": e.procedimento_id,
        **({"primeira_vez": e.primeira_vez} if e.primeira_vez is not None else {}),
        **({"turno": e.turno} if e.turno else {}),
    }
    _upsert_lead(s, ctx, procedimento_id=e.procedimento_id, primeira_vez=e.primeira_vez)
    return {"ok": True}


def _buscar_horarios(s: Session, ctx: Contexto, e: BuscarHorariosIn, ef: Efeitos) -> dict:
    existentes = agenda.proximos_do_cliente(s, ctx)
    if existentes:
        ag = existentes[0]
        return {
            "erro": "O cliente já tem uma avaliação agendada; não ofereça outro horário.",
            "agendamento_existente": {"agendamento_id": ag.id,
                                      "quando": _formatar_slot(ctx, agenda.Slot(ag.profissional_id, "", ag.inicio, ag.fim))},
            "instrucao": "Pergunte se ele quer remarcar ou cancelar esse horário. "
                         "Se ele já disse, chame remarcar_ou_cancelar com essa ação.",
        }
    slots = agenda.horarios_livres(s, ctx, e.procedimento_id, e.dia, e.turno, limite=3)
    ctx.conversa.contexto = {**(ctx.conversa.contexto or {}), "procedimento_id": e.procedimento_id}
    if not slots:
        return {"horarios": [], "observacao": "Sem horários livres com esses filtros."}
    _mudar_estado(ctx, Estado.OFERECENDO_HORARIOS)
    ef.enviar_lista = slots
    return {
        "horarios": [{"slot_id": sl.id_lista, "quando": _formatar_slot(ctx, sl)} for sl in slots],
        "observacao": "Os horários serão enviados ao cliente como lista para ele tocar. "
        "Não repita os horários no texto; só diga para escolher na lista.",
    }


def parse_slot_id(slot_id: str) -> tuple[int, datetime]:
    try:
        prefixo, prof, ts = slot_id.split(":")
        if prefixo != "SLOT":
            raise ValueError
        return int(prof), datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except ValueError as exc:
        raise agenda.ErroAgenda("slot_id inválido; use um id devolvido por buscar_horarios.") from exc


def _criar_agendamento(s: Session, ctx: Contexto, e: CriarAgendamentoIn, ef: Efeitos) -> dict:
    prof_id, inicio = parse_slot_id(e.slot_id)
    if ctx.conversa.estado != Estado.OFERECENDO_HORARIOS.value:
        raise agenda.ErroAgenda("Busque horários antes de agendar.")
    ag = agenda.criar_agendamento(s, ctx, e.procedimento_id, prof_id, inicio, e.nome)
    _mudar_estado(ctx, Estado.AGENDADO)
    _upsert_lead(s, ctx, procedimento_id=e.procedimento_id, status="agendado")
    ef.agendamento_criado = ag.id
    return {"agendamento_id": ag.id, "quando": _formatar_slot(ctx, agenda.Slot(prof_id, "", ag.inicio, ag.fim))}


def _remarcar_ou_cancelar(s: Session, ctx: Contexto, e: RemarcarOuCancelarIn, ef: Efeitos) -> dict:
    ag_id = e.agendamento_id
    if ag_id is None:
        proximos = agenda.proximos_do_cliente(s, ctx)
        if not proximos:
            passado = agenda.ultimo_passado_do_cliente(s, ctx)
            if passado is not None:
                quando = _formatar_slot(ctx, agenda.Slot(passado.profissional_id, "", passado.inicio, passado.fim))
                raise agenda.ErroAgenda(
                    f"O horário do cliente ({quando}) já passou; não há nada para cancelar ou remarcar. "
                    "NÃO diga que cancelou. Diga que esse horário já passou e ofereça um novo."
                )
            raise agenda.ErroAgenda("O cliente não tem agendamento futuro. NÃO diga que cancelou.")
        ag_id = proximos[0].id
    ag = agenda.cancelar(s, ctx, ag_id)
    ef.cancelou = True
    if e.acao == "cancelar":
        _mudar_estado(ctx, Estado.QUALIFICANDO)
        return {"cancelado": True}
    _mudar_estado(ctx, Estado.OFERECENDO_HORARIOS)
    slots = agenda.horarios_livres(s, ctx, ag.procedimento_id, limite=3)
    ctx.conversa.contexto = {**(ctx.conversa.contexto or {}), "procedimento_id": ag.procedimento_id}
    ef.enviar_lista = slots
    return {"cancelado_para_remarcar": True, "novos_horarios_enviados": len(slots)}


def _chamar_humano(s: Session, ctx: Contexto, e: ChamarHumanoIn, ef: Efeitos) -> dict:
    ef.handoff_motivo = e.motivo
    return {"ok": True, "instrucao": "Avise que a equipe vai responder por aqui. Não responda à pergunta."}


TOOLS: dict[str, ToolDef] = {
    t.nome: t
    for t in [
        ToolDef("listar_procedimentos", "Lista procedimentos ativos com faixa de preço e duração da avaliação.",
                ListarProcedimentosIn, _listar_procedimentos),
        ToolDef("registrar_interesse", "Registra o procedimento de interesse, se é a primeira vez e o turno preferido.",
                RegistrarInteresseIn, _registrar_interesse),
        ToolDef("buscar_horarios", "Busca até 3 horários livres de avaliação. O cliente recebe uma lista para tocar.",
                BuscarHorariosIn, _buscar_horarios),
        ToolDef("criar_agendamento", "Agenda a avaliação num slot_id devolvido por buscar_horarios.",
                CriarAgendamentoIn, _criar_agendamento),
        ToolDef("remarcar_ou_cancelar", "Cancela, ou cancela e oferece novos horários, um agendamento do próprio cliente.",
                RemarcarOuCancelarIn, _remarcar_ou_cancelar),
        ToolDef("chamar_humano", "Passa a conversa para a equipe. Use em pergunta de saúde, reclamação, desconto ou pedido fora do roteiro.",
                ChamarHumanoIn, _chamar_humano),
    ]
}


def schemas() -> list[dict]:
    return [t.schema() for t in TOOLS.values()]


def executar(s: Session, ctx: Contexto, nome: str, argumentos: dict, efeitos: Efeitos) -> dict:
    """Nunca levanta exceção de regra de negócio: devolve {"erro": ...} para o LLM."""
    tool = TOOLS.get(nome)
    if tool is None:
        return {"erro": f"Ferramenta desconhecida: {nome}"}
    try:
        entrada = tool.entrada.model_validate(argumentos or {})
    except ValidationError as exc:
        return {"erro": "Argumentos inválidos", "detalhes": exc.errors(include_url=False, include_input=False)}
    try:
        with s.begin_nested():
            resultado = tool.executar(s, ctx, entrada, efeitos)
    except (agenda.ErroAgenda, TransicaoInvalida) as exc:
        logger.info("tool %s conversa=%s erro=%s", nome, ctx.conversa.id, type(exc).__name__)
        return {"erro": str(exc)}
    logger.info("tool %s conversa=%s %s", nome, ctx.conversa.id, "erro" if "erro" in resultado else "ok")
    return resultado
