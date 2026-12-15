import threading
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from clinicas.agenda import servico as agenda
from clinicas.conversa.contexto import Contexto
from clinicas.db import tenant_session
from clinicas.models import Agendamento, Conversa, Empresa, Procedimento

from .conftest import AGORA
from .helpers import entrada

RECIFE = timedelta(hours=-3)


def _ctx(s, empresa_id, telefone="5581988887777", agora=AGORA):
    conversa = s.scalar(select(Conversa).where(Conversa.wa_phone == telefone))
    return Contexto(s.get(Empresa, empresa_id), conversa, agora)


def _proc(s, nome="Toxina botulínica"):
    return s.scalar(select(Procedimento.id).where(Procedimento.nome == nome))


def test_respeita_antecedencia_turno_e_fuso(empresas):
    entrada(empresas["a"], "5581988887777", "oi", AGORA)
    with tenant_session(empresas["a"]) as s:
        ctx = _ctx(s, empresas["a"])
        slots = agenda.horarios_livres(s, ctx, _proc(s))
        # agora = 09:00 local; antecedência 2h -> primeiro às 11:00 local (14:00 UTC)
        assert slots[0].inicio == datetime(2026, 10, 5, 14, 0, tzinfo=timezone.utc)
        tarde = agenda.horarios_livres(s, ctx, _proc(s), dia=date(2026, 10, 6), turno="tarde")
        assert all(12 <= (sl.inicio + RECIFE).hour < 18 for sl in tarde)


def test_fora_da_janela_de_dias_recusado(empresas):
    entrada(empresas["a"], "5581988887777", "oi", AGORA)
    with tenant_session(empresas["a"]) as s:
        with pytest.raises(agenda.ErroAgenda):
            agenda.horarios_livres(s, _ctx(s, empresas["a"]), _proc(s), dia=date(2026, 11, 30))


def test_horario_ocupado_some_da_lista(empresas):
    entrada(empresas["a"], "5581988887777", "oi", AGORA)
    with tenant_session(empresas["a"]) as s:
        ctx = _ctx(s, empresas["a"])
        primeiro = agenda.horarios_livres(s, ctx, _proc(s))[0]
        agenda.criar_agendamento(s, ctx, _proc(s), primeiro.profissional_id, primeiro.inicio, "Maria")
        assert agenda.horarios_livres(s, ctx, _proc(s))[0].inicio > primeiro.inicio


def test_horario_inventado_recusado(empresas):
    entrada(empresas["a"], "5581988887777", "oi", AGORA)
    with tenant_session(empresas["a"]) as s:
        ctx = _ctx(s, empresas["a"])
        prof = agenda.horarios_livres(s, ctx, _proc(s))[0].profissional_id
        with pytest.raises(agenda.ErroAgenda):  # 11:07 não é um slot
            agenda.criar_agendamento(s, ctx, _proc(s), prof, datetime(2026, 10, 5, 14, 7, tzinfo=timezone.utc), "M")
        with pytest.raises(agenda.ErroAgenda):  # 03:00 local, fora do expediente
            agenda.criar_agendamento(s, ctx, _proc(s), prof, datetime(2026, 10, 6, 6, 0, tzinfo=timezone.utc), "M")


def test_dois_clientes_no_mesmo_horario_so_um_agenda(empresas):
    eid = empresas["a"]
    entrada(eid, "5581911111111", "oi", AGORA)
    entrada(eid, "5581922222222", "oi", AGORA)
    with tenant_session(eid) as s:
        slot = agenda.horarios_livres(s, _ctx(s, eid, "5581911111111"), _proc(s))[0]
        proc = _proc(s)

    barreira = threading.Barrier(2)
    resultados = []

    def tentar(telefone):
        try:
            with tenant_session(eid) as s:
                ctx = _ctx(s, eid, telefone)
                barreira.wait()
                agenda.criar_agendamento(s, ctx, proc, slot.profissional_id, slot.inicio, "X")
            resultados.append("ok")
        except agenda.ConflitoHorario:
            resultados.append("conflito")

    threads = [threading.Thread(target=tentar, args=(t,)) for t in ("5581911111111", "5581922222222")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(resultados) == ["conflito", "ok"]


def test_so_cancela_agendamento_do_proprio_telefone(empresas):
    eid = empresas["a"]
    entrada(eid, "5581911111111", "oi", AGORA)
    entrada(eid, "5581922222222", "oi", AGORA)
    with tenant_session(eid) as s:
        ctx1 = _ctx(s, eid, "5581911111111")
        slot = agenda.horarios_livres(s, ctx1, _proc(s))[0]
        ag = agenda.criar_agendamento(s, ctx1, _proc(s), slot.profissional_id, slot.inicio, "Um")
        with pytest.raises(agenda.ErroAgenda):
            agenda.cancelar(s, _ctx(s, eid, "5581922222222"), ag.id)
        agenda.cancelar(s, ctx1, ag.id)
        # horário volta a ficar livre na hora
        assert agenda.horarios_livres(s, ctx1, _proc(s))[0].inicio == slot.inicio
        assert s.get(Agendamento, ag.id).cancelado_em == AGORA


def test_nao_cria_segundo_agendamento_ativo_para_o_mesmo_cliente(empresas):
    from clinicas.agenda.servico import JaTemAgendamento
    eid = empresas["a"]
    entrada(eid, "5581977776666", "oi", AGORA)
    with tenant_session(eid) as s:
        conversa = s.scalar(select(Conversa).where(Conversa.wa_phone == "5581977776666"))
        ctx = Contexto(s.get(Empresa, eid), conversa, AGORA)
        proc = s.scalar(select(Procedimento.id).where(Procedimento.nome == "Toxina botulínica"))
        slots = agenda.horarios_livres(s, ctx, proc, limite=2)
        primeiro = agenda.criar_agendamento(s, ctx, proc, slots[0].profissional_id, slots[0].inicio, "Ana")
        with pytest.raises(JaTemAgendamento) as exc:
            agenda.criar_agendamento(s, ctx, proc, slots[1].profissional_id, slots[1].inicio, "Ana")
        assert exc.value.agendamento.id == primeiro.id
