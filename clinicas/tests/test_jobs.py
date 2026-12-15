from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update

from clinicas.agenda import servico as agenda
from clinicas.conversa.contexto import Contexto
from clinicas.db import tenant_session
from clinicas.jobs import handoff, lembretes, resumo
from clinicas.models import Agendamento, Conversa, Empresa, Lembrete, Procedimento
from clinicas.whatsapp.client import MensageiroFake

from .conftest import AGORA
from .helpers import entrada

TEL = "5581988887777"


def _agendar_amanha(eid, dono, hora_utc=14):
    """Cria agendamento para amanhã e finge que foi criado há 2 dias."""
    entrada(eid, TEL, "oi", AGORA)
    inicio = datetime(2026, 10, 6, hora_utc, 0, tzinfo=timezone.utc)
    with tenant_session(eid) as s:
        conversa = s.scalar(select(Conversa))
        ctx = Contexto(s.get(Empresa, eid), conversa, AGORA)
        proc = s.scalar(select(Procedimento.id).where(Procedimento.nome == "Toxina botulínica"))
        prof = agenda.horarios_livres(s, ctx, proc)[0].profissional_id
        ag = agenda.criar_agendamento(s, ctx, proc, prof, inicio, "Maria Silva")
        ag_id = ag.id
    with dono.begin() as c:
        c.execute(text("UPDATE clinicas.agendamentos SET criado_em = :t WHERE id = :i"),
                  {"t": AGORA - timedelta(days=2), "i": ag_id})
    return ag_id, inicio


def _gerar(eid, agora):
    with tenant_session(eid) as s:
        return lembretes.gerar(s, s.get(Empresa, eid), agora)


def test_lembrete_gerado_uma_vez_e_enviado_uma_vez(empresas, dono):
    eid = empresas["a"]
    ag_id, inicio = _agendar_amanha(eid, dono)
    momento = inicio - timedelta(hours=24)
    assert _gerar(eid, momento) == 1
    assert _gerar(eid, momento) == 0  # idempotente

    fake = MensageiroFake()
    assert lembretes.enviar(eid, fake, momento) == 1
    assert lembretes.enviar(eid, fake, momento) == 0  # nunca duplica
    t = fake.enviados[0]
    assert (t["tipo"], t["nome"], t["parametros"][0]) == ("template", "lembrete_avaliacao", "Maria")
    assert t["payloads"] == [f"CONFIRMAR:{ag_id}", f"REMARCAR:{ag_id}"]


def test_agendamento_cancelado_nao_recebe_lembrete(empresas, dono):
    eid = empresas["a"]
    ag_id, inicio = _agendar_amanha(eid, dono)
    momento = inicio - timedelta(hours=24)
    _gerar(eid, momento)
    with tenant_session(eid) as s:
        s.execute(update(Agendamento).values(status="cancelado"))
    assert lembretes.enviar(eid, MensageiroFake(), momento) == 0


def test_lembrete_nao_sai_na_janela_de_silencio(empresas, dono):
    eid = empresas["a"]
    _, inicio = _agendar_amanha(eid, dono, hora_utc=15)  # 12:00 local amanhã
    noite = datetime(2026, 10, 6, 1, 0, tzinfo=timezone.utc)  # 22:00 local de hoje
    with tenant_session(eid) as s:
        s.execute(update(Lembrete).values(agendado_para=noite))
    _gerar(eid, inicio - timedelta(hours=24))
    assert lembretes.enviar(eid, MensageiroFake(), noite) == 0


def test_falha_de_envio_registrada_sem_reenvio(empresas, dono):
    eid = empresas["a"]
    _, inicio = _agendar_amanha(eid, dono)
    momento = inicio - timedelta(hours=24)
    _gerar(eid, momento)
    assert lembretes.enviar(eid, MensageiroFake(falhar=True), momento) == 0
    with tenant_session(eid) as s:
        l = s.scalar(select(Lembrete))
    assert l.enviado_em is not None and "falha simulada" in l.erro


def test_modo_demo_lembrete_em_60s(empresas, dono):
    eid = empresas["a"]
    # empresas é só leitura para o papel da aplicação (migração 0002): altera como dono.
    with dono.begin() as c:
        c.execute(text("UPDATE clinicas.empresas SET config_bot = config_bot || '{\"modo_demo\": true}'::jsonb "
                       "WHERE id = :id"), {"id": eid})
    ag_id, _ = _agendar_amanha(eid, dono)
    with dono.begin() as c:
        c.execute(text("UPDATE clinicas.agendamentos SET criado_em = :t"), {"t": AGORA})
    assert _gerar(eid, AGORA) == 1
    assert lembretes.enviar(eid, MensageiroFake(), AGORA + timedelta(seconds=30)) == 0
    assert lembretes.enviar(eid, MensageiroFake(), AGORA + timedelta(seconds=61)) == 1


def test_timeout_devolve_ao_bot(empresas):
    eid = empresas["a"]
    entrada(eid, TEL, "oi", AGORA)
    with tenant_session(eid) as s:
        s.execute(update(Conversa).values(modo="humano", humano_desde=AGORA))
    fake = MensageiroFake()
    assert handoff.devolver_ao_bot(eid, fake, AGORA + timedelta(hours=11)) == 0
    assert handoff.devolver_ao_bot(eid, fake, AGORA + timedelta(hours=12)) == 1
    assert len(fake.enviados) == 1  # janela de 24h ainda aberta: avisa o cliente
    with tenant_session(eid) as s:
        c = s.scalar(select(Conversa))
    assert c.modo == "bot" and "devolvida_por_timeout_em" in c.contexto


def test_resumo_uma_vez_por_dia_e_so_depois_das_19h(empresas, dono):
    eid = empresas["a"]
    _agendar_amanha(eid, dono)
    fake = MensageiroFake()
    antes = datetime(2026, 10, 5, 21, 0, tzinfo=timezone.utc)  # 18:00 local
    depois = datetime(2026, 10, 5, 22, 5, tzinfo=timezone.utc)  # 19:05 local
    assert resumo.enviar(eid, fake, antes) is False
    assert resumo.enviar(eid, fake, depois) is True
    assert resumo.enviar(eid, fake, depois + timedelta(minutes=5)) is False
    t = fake.enviados[0]
    assert t["tipo"] == "template"  # dona sem conversa aberta
    assert t["parametros"][3] == "1"  # 1 agendamento amanhã


def test_retencao_apaga_so_conteudo_antigo(empresas, dono):
    from clinicas.jobs import retencao
    from clinicas.models import Mensagem

    eid = empresas["a"]
    entrada(eid, TEL, "mensagem velha", AGORA)
    entrada(eid, TEL, "mensagem nova", AGORA)
    with dono.begin() as c:
        c.execute(text("UPDATE clinicas.mensagens SET criado_em = :t WHERE conteudo = 'mensagem velha'"),
                  {"t": AGORA - timedelta(days=91)})
    assert retencao.apagar_conteudo_antigo(eid, AGORA) == 1
    with tenant_session(eid) as s:
        conteudos = sorted(str(c) for c in s.scalars(select(Mensagem.conteudo)))
    assert conteudos == ["None", "mensagem nova"]


def _confirmar(eid, ag_id):
    with tenant_session(eid) as s:
        conversa = s.scalar(select(Conversa))
        agenda.confirmar(s, Contexto(s.get(Empresa, eid), conversa, AGORA), ag_id)


def test_quem_ja_confirmou_nao_recebe_lembrete(empresas, dono):
    eid = empresas["a"]
    ag_id, inicio = _agendar_amanha(eid, dono)
    _confirmar(eid, ag_id)
    momento = inicio - timedelta(hours=24)
    assert _gerar(eid, momento) == 0
    assert lembretes.enviar(eid, MensageiroFake(), momento) == 0


def test_confirmou_entre_gerar_e_enviar_nao_recebe(empresas, dono):
    eid = empresas["a"]
    ag_id, inicio = _agendar_amanha(eid, dono)
    momento = inicio - timedelta(hours=24)
    assert _gerar(eid, momento) == 1
    _confirmar(eid, ag_id)
    fake = MensageiroFake()
    assert lembretes.enviar(eid, fake, momento) == 0
    assert fake.enviados == []
