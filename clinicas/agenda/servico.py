"""Agenda: horários livres, criação com trava no banco, cancelamento e confirmação.

A trava de conflito é a EXCLUDE constraint da migração: se dois pedidos chegam
juntos para o mesmo horário, o banco aceita um e recusa o outro
(coberto por tests/test_agenda.py::test_dois_clientes_no_mesmo_horario_so_um_agenda).
Todos os horários são timezone-aware (fuso da clínica) e gravados em UTC.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from clinicas.conversa.contexto import Contexto
from clinicas.models import Agendamento, Cliente, Procedimento, Profissional


class ErroAgenda(Exception):
    """Erro de regra de negócio; a mensagem pode ser mostrada ao LLM."""


class JaTemAgendamento(ErroAgenda):
    """O cliente já tem avaliação futura ativa: remarcar ou cancelar antes de marcar outra."""

    def __init__(self, agendamento: "Agendamento"):
        self.agendamento = agendamento
        super().__init__("O cliente já tem uma avaliação agendada. Pergunte se quer remarcar ou cancelar; "
                         "se ele já disse, chame remarcar_ou_cancelar.")


class ConflitoHorario(ErroAgenda):
    pass


@dataclass(frozen=True)
class Slot:
    profissional_id: int
    profissional_nome: str
    inicio: datetime
    fim: datetime

    @property
    def id_lista(self) -> str:
        return f"SLOT:{self.profissional_id}:{int(self.inicio.timestamp())}"


def procedimento_ativo(s: Session, procedimento_id: int) -> Procedimento:
    proc = s.scalar(
        select(Procedimento).where(Procedimento.id == procedimento_id, Procedimento.ativo.is_(True))
    )
    if not proc:
        raise ErroAgenda("Procedimento não encontrado.")
    return proc


def _ocupados(s: Session, inicio: datetime, fim: datetime) -> dict[int, list[tuple[datetime, datetime]]]:
    rows = s.execute(
        select(Agendamento.profissional_id, Agendamento.inicio, Agendamento.fim).where(
            Agendamento.status != "cancelado",
            Agendamento.inicio < fim,
            Agendamento.fim > inicio,
        )
    ).all()
    ocupados: dict[int, list[tuple[datetime, datetime]]] = {}
    for prof_id, ini, f in rows:
        ocupados.setdefault(prof_id, []).append((ini, f))
    return ocupados


def _livre(ocupados: list[tuple[datetime, datetime]], ini: datetime, fim: datetime) -> bool:
    return all(not (o_ini < fim and o_fim > ini) for o_ini, o_fim in ocupados)


def _candidatos_do_dia(ctx: Contexto, dia: date, duracao: timedelta, turno: Optional[str]):
    """Inícios possíveis no dia (horário local da clínica), já filtrados por
    expediente, turno e antecedência mínima."""
    cfg = ctx.config
    expediente = cfg.expediente(dia.weekday())
    if not expediente:
        return
    abre, fecha = expediente
    faixa_turno = cfg.turno(turno) if turno else None
    limite_inicio = ctx.agora + timedelta(hours=cfg.antecedencia_minima_horas)
    cursor = datetime.combine(dia, abre, tzinfo=ctx.tz)
    fim_expediente = datetime.combine(dia, fecha, tzinfo=ctx.tz)
    passo = timedelta(minutes=cfg.passo_minutos)
    while cursor + duracao <= fim_expediente:
        ok_turno = faixa_turno is None or faixa_turno[0] <= cursor.time() < faixa_turno[1]
        if ok_turno and cursor >= limite_inicio:
            yield cursor
        cursor += passo


def horarios_livres(
    s: Session,
    ctx: Contexto,
    procedimento_id: int,
    dia: Optional[date] = None,
    turno: Optional[str] = None,
    limite: int = 3,
) -> list[Slot]:
    cfg = ctx.config
    if turno and not cfg.turno(turno):
        raise ErroAgenda(f"Turno inválido. Use um de: {', '.join(cfg.turnos)}.")
    proc = procedimento_ativo(s, procedimento_id)
    duracao = timedelta(minutes=proc.duracao_avaliacao_min)
    hoje = ctx.agora.astimezone(ctx.tz).date()
    ultimo_dia = hoje + timedelta(days=cfg.janela_max_dias)
    if dia is not None and not (hoje <= dia <= ultimo_dia):
        raise ErroAgenda(f"Só agendamos até {cfg.janela_max_dias} dias à frente.")
    dias = [dia] if dia else [hoje + timedelta(days=i) for i in range(cfg.janela_max_dias + 1)]

    profissionais = s.execute(
        select(Profissional.id, Profissional.nome).where(Profissional.ativo.is_(True)).order_by(Profissional.id)
    ).all()
    if not profissionais:
        return []
    janela_ini = datetime.combine(dias[0], datetime.min.time(), tzinfo=ctx.tz)
    janela_fim = datetime.combine(dias[-1] + timedelta(days=1), datetime.min.time(), tzinfo=ctx.tz)
    ocupados = _ocupados(s, janela_ini, janela_fim)

    slots: list[Slot] = []
    for d in dias:
        for ini in _candidatos_do_dia(ctx, d, duracao, turno):
            fim = ini + duracao
            for prof_id, prof_nome in profissionais:
                if _livre(ocupados.get(prof_id, []), ini, fim):
                    slots.append(Slot(prof_id, prof_nome, ini.astimezone(timezone.utc), fim.astimezone(timezone.utc)))
                    break
            if len(slots) >= limite:
                return slots
    return slots


def slot_valido(ctx: Contexto, inicio: datetime, duracao: timedelta) -> bool:
    local = inicio.astimezone(ctx.tz)
    hoje = ctx.agora.astimezone(ctx.tz).date()
    if not (hoje <= local.date() <= hoje + timedelta(days=ctx.config.janela_max_dias)):
        return False
    return any(c == local for c in _candidatos_do_dia(ctx, local.date(), duracao, None))


def cliente_da_conversa(s: Session, ctx: Contexto, nome: str) -> Cliente:
    nome = (nome or "").strip()[:120] or (ctx.conversa.nome_perfil or "Cliente")
    cliente = s.scalar(select(Cliente).where(Cliente.wa_phone == ctx.wa_phone))
    if cliente is None:
        cliente = Cliente(empresa_id=ctx.empresa_id, wa_phone=ctx.wa_phone, nome=nome)
        s.add(cliente)
        s.flush()
    elif nome and cliente.nome != nome:
        cliente.nome = nome
    ctx.conversa.cliente_id = cliente.id
    return cliente


def criar_agendamento(
    s: Session,
    ctx: Contexto,
    procedimento_id: int,
    profissional_id: int,
    inicio: datetime,
    nome: str,
) -> Agendamento:
    if inicio.tzinfo is None:
        raise ErroAgenda("Horário sem fuso.")
    proc = procedimento_ativo(s, procedimento_id)
    prof = s.scalar(
        select(Profissional).where(Profissional.id == profissional_id, Profissional.ativo.is_(True))
    )
    if not prof:
        raise ErroAgenda("Profissional não encontrado.")
    duracao = timedelta(minutes=proc.duracao_avaliacao_min)
    if not slot_valido(ctx, inicio, duracao):
        raise ErroAgenda("Esse horário não está disponível para agendamento.")

    existentes = proximos_do_cliente(s, ctx)
    if existentes:
        raise JaTemAgendamento(existentes[0])

    cliente = cliente_da_conversa(s, ctx, nome)
    ag = Agendamento(
        empresa_id=ctx.empresa_id,
        cliente_id=cliente.id,
        profissional_id=prof.id,
        procedimento_id=proc.id,
        inicio=inicio.astimezone(timezone.utc),
        fim=(inicio + duracao).astimezone(timezone.utc),
        origem="whatsapp",
    )
    try:
        with s.begin_nested():
            s.add(ag)
            s.flush()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23P01":  # exclusion_violation
            raise ConflitoHorario("Esse horário acabou de ser ocupado.") from exc
        raise
    return ag


def _agendamento_do_cliente(s: Session, ctx: Contexto, agendamento_id: int) -> Agendamento:
    ag = s.scalar(
        select(Agendamento)
        .join(Cliente, Cliente.id == Agendamento.cliente_id)
        .where(
            Agendamento.id == agendamento_id,
            Cliente.wa_phone == ctx.wa_phone,  # só agendamentos do próprio telefone
            Agendamento.status == "agendado",
        )
        .with_for_update(of=Agendamento)
    )
    if not ag:
        raise ErroAgenda("Agendamento não encontrado.")
    if ag.inicio <= ctx.agora:
        raise ErroAgenda("Esse agendamento já passou.")
    return ag


def proximos_do_cliente(s: Session, ctx: Contexto) -> list[Agendamento]:
    return list(
        s.scalars(
            select(Agendamento)
            .join(Cliente, Cliente.id == Agendamento.cliente_id)
            .where(Cliente.wa_phone == ctx.wa_phone, Agendamento.status == "agendado", Agendamento.inicio > ctx.agora)
            .order_by(Agendamento.inicio)
        )
    )


def ultimo_passado_do_cliente(s: Session, ctx: Contexto) -> Optional[Agendamento]:
    """Horário do cliente que já passou e ficou como "agendado" (não há status de comparecimento)."""
    return s.scalar(
        select(Agendamento)
        .join(Cliente, Cliente.id == Agendamento.cliente_id)
        .where(Cliente.wa_phone == ctx.wa_phone, Agendamento.status == "agendado", Agendamento.inicio <= ctx.agora)
        .order_by(Agendamento.inicio.desc())
        .limit(1)
    )


def cancelar(s: Session, ctx: Contexto, agendamento_id: int) -> Agendamento:
    ag = _agendamento_do_cliente(s, ctx, agendamento_id)
    ag.status = "cancelado"
    ag.status_confirmacao = "cancelado"
    ag.cancelado_em = ctx.agora
    s.flush()  # libera o horário na hora (a constraint ignora cancelados)
    return ag


def confirmar(s: Session, ctx: Contexto, agendamento_id: int) -> Agendamento:
    ag = _agendamento_do_cliente(s, ctx, agendamento_id)
    ag.status_confirmacao = "confirmado"
    return ag
