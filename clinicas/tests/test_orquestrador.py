from datetime import timedelta

from sqlalchemy import func, select

from clinicas.agente.llm import ChamadaTool, LLMRoteirizado, RespostaLLM
from clinicas.conversa.orquestrador import TEXTO_PRECO_INSEGURO, processar_conversa
from clinicas.db import tenant_session
from clinicas.models import Agendamento, Conversa, Lead, Mensagem, Procedimento
from clinicas.whatsapp.client import MensageiroFake

from .conftest import AGORA
from .helpers import entrada

TEL = "5581988887777"


def _proc_id(eid):
    with tenant_session(eid) as s:
        return s.scalar(select(Procedimento.id).where(Procedimento.nome == "Toxina botulínica"))


def _conversa(eid):
    with tenant_session(eid) as s:
        return s.scalar(select(Conversa).where(Conversa.wa_phone == TEL))


def _rodar(eid, cid, llm, agora=AGORA):
    fake = MensageiroFake()
    processar_conversa(eid, cid, llm, fake, agora=agora)
    return fake


def test_pergunta_clinica_vai_para_humano_sem_llm(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "Posso fazer botox estando grávida?", AGORA)
    llm = LLMRoteirizado([])
    fake = _rodar(eid, cid, llm)
    assert llm.chamadas_recebidas == []
    assert _conversa(eid).modo == "humano"
    tipos = [(e["tipo"], e["para"]) for e in fake.enviados]
    assert ("texto", TEL) in tipos and ("texto", "5581900000001") in tipos  # cliente + equipe


def test_modo_humano_bot_fica_calado(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "gestante pode?", AGORA)
    _rodar(eid, cid, LLMRoteirizado([]))
    entrada(eid, TEL, "alguém aí?", AGORA + timedelta(minutes=1))
    llm = LLMRoteirizado([RespostaLLM("não deveria", [])])
    fake = _rodar(eid, cid, llm, AGORA + timedelta(minutes=1))
    assert fake.enviados == [] and llm.chamadas_recebidas == []
    with tenant_session(eid) as s:
        assert s.scalar(select(func.count()).where(Mensagem.processada_em.is_(None))) == 0


def test_preco_inventado_e_descartado(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "quanto custa botox?", AGORA)
    llm = LLMRoteirizado([RespostaLLM("Sai por R$ 499!", []), RespostaLLM("Fica R$ 450 só hoje", [])])
    fake = _rodar(eid, cid, llm)
    assert [e["texto"] for e in fake.enviados] == [TEXTO_PRECO_INSEGURO]
    assert len(llm.chamadas_recebidas) == 2  # tentou corrigir uma vez


def test_preco_do_cadastro_passa(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "quanto custa botox?", AGORA)
    llm = LLMRoteirizado([RespostaLLM("A avaliação de toxina fica entre R$ 900 e R$ 1.500. É sua primeira vez?", [])])
    fake = _rodar(eid, cid, llm)
    assert "R$ 1.500" in fake.enviados[0]["texto"]


def test_tool_recusa_empresa_id_vindo_do_llm(empresas):
    eid, outra = empresas["a"], empresas["b"]
    cid = entrada(eid, TEL, "agenda pra mim", AGORA)
    ataque = ChamadaTool("t1", "buscar_horarios", {"procedimento_id": _proc_id(eid), "empresa_id": outra})
    llm = LLMRoteirizado([RespostaLLM("", [ataque]), RespostaLLM("Não consegui agora.", [])])
    _rodar(eid, cid, llm)
    resultado = llm.chamadas_recebidas[1]["turnos"][-1].resultados[0][1]
    assert resultado["erro"] == "Argumentos inválidos"


def test_procedimento_de_outra_clinica_nao_existe(empresas):
    eid, outra = empresas["a"], empresas["b"]
    cid = entrada(eid, TEL, "quero agendar", AGORA)
    chamada = ChamadaTool("t1", "buscar_horarios", {"procedimento_id": _proc_id(outra)})
    llm = LLMRoteirizado([RespostaLLM("", [chamada]), RespostaLLM("Qual procedimento?", [])])
    _rodar(eid, cid, llm)
    resultado = llm.chamadas_recebidas[1]["turnos"][-1].resultados[0][1]
    assert resultado == {"erro": "Procedimento não encontrado."}


def test_fluxo_completo_lista_agenda_e_confirma(empresas):
    eid = empresas["a"]
    proc = _proc_id(eid)
    cid = entrada(eid, TEL, "quero avaliação de botox hoje", AGORA)
    llm = LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t1", "registrar_interesse", {"procedimento_id": proc, "primeira_vez": True})]),
        RespostaLLM("", [ChamadaTool("t2", "buscar_horarios", {"procedimento_id": proc})]),
        RespostaLLM("Separei 3 horários, é só tocar 😊", []),
    ])
    fake = _rodar(eid, cid, llm)
    lista = [e for e in fake.enviados if e["tipo"] == "lista"][0]
    assert len(lista["opcoes"]) == 3
    assert _conversa(eid).estado == "oferecendo_horarios"

    # cliente toca na primeira opção: agenda sem LLM
    entrada(eid, TEL, lista["opcoes"][0].titulo, AGORA, tipo="lista", payload=lista["opcoes"][0].id)
    fake = _rodar(eid, cid, LLMRoteirizado([]))
    botoes = fake.enviados[-1]
    assert botoes["tipo"] == "botoes"  # menos de 24h: confirmação imediata
    confirmar = botoes["botoes"][0].id
    assert confirmar.startswith("CONFIRMAR:")

    entrada(eid, TEL, "Confirmo", AGORA, tipo="botao", payload=confirmar)
    fake = _rodar(eid, cid, LLMRoteirizado([]))
    assert "confirmada" in fake.enviados[0]["texto"]
    with tenant_session(eid) as s:
        ag = s.scalar(select(Agendamento))
        lead = s.scalar(select(Lead))
    assert (ag.status, ag.status_confirmacao) == ("agendado", "confirmado")
    assert (lead.status, lead.primeira_vez) == ("agendado", True)
    assert _conversa(eid).estado == "confirmado"


def test_debounce_junta_mensagens_numa_chamada(empresas):
    eid = empresas["a"]
    for i, t in enumerate(["oi", "quanto é botox?", "tem sábado?"]):
        cid = entrada(eid, TEL, t, AGORA + timedelta(seconds=i))
    llm = LLMRoteirizado([RespostaLLM("Oi! É sua primeira vez?", [])])
    _rodar(eid, cid, llm)
    assert len(llm.chamadas_recebidas) == 1
    assert llm.chamadas_recebidas[0]["turnos"][-1].texto == "oi\nquanto é botox?\ntem sábado?"


def test_duas_respostas_vazias_viram_handoff(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "asdf", AGORA)
    _rodar(eid, cid, LLMRoteirizado([RespostaLLM("", [])]))
    entrada(eid, TEL, "qwer", AGORA)
    _rodar(eid, cid, LLMRoteirizado([RespostaLLM("", [])]))
    assert _conversa(eid).modo == "humano"


class _LLMQuebrado:
    def responder(self, *a):
        raise TimeoutError("provedor fora")


def test_erro_do_llm_vira_handoff(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "oi", AGORA)
    fake = _rodar(eid, cid, _LLMQuebrado())
    assert _conversa(eid).modo == "humano"
    assert fake.enviados[0]["para"] == TEL


def test_audio_pede_texto(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, None, AGORA, tipo="audio")
    fake = _rodar(eid, cid, LLMRoteirizado([]))
    assert "texto" in fake.enviados[0]["texto"]


def test_contraproposta_vai_para_humano_sem_llm(empresas):
    eid = empresas["a"]
    cid = entrada(eid, TEL, "faz o botox por 400 reais?", AGORA)
    llm = LLMRoteirizado([])
    fake = _rodar(eid, cid, llm)
    assert llm.chamadas_recebidas == []
    assert _conversa(eid).modo == "humano"
    aviso = [e for e in fake.enviados if e["para"] == "5581900000001"][0]
    assert "contraproposta de valor" in aviso["texto"]


def test_lista_usa_o_texto_do_modelo_como_corpo(empresas):
    eid = empresas["a"]
    proc = _proc_id(eid)
    cid = entrada(eid, TEL, "quero avaliação de botox hoje", AGORA)
    fake = _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t1", "buscar_horarios", {"procedimento_id": proc})]),
        RespostaLLM("Achei 3 horários! Escolha na lista abaixo.", []),
    ]))
    assert [e["tipo"] for e in fake.enviados] == ["lista"]  # uma mensagem só
    assert fake.enviados[0]["texto"] == "Achei 3 horários! Escolha na lista abaixo."


def test_lista_sem_texto_do_modelo_usa_corpo_padrao(empresas):
    eid = empresas["a"]
    proc = _proc_id(eid)
    cid = entrada(eid, TEL, "quero avaliação de botox hoje", AGORA)
    fake = _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t1", "buscar_horarios", {"procedimento_id": proc})]),
        RespostaLLM("", []),
    ]))
    assert [e["tipo"] for e in fake.enviados] == ["lista"]
    assert fake.enviados[0]["texto"] == "Escolha um horário na lista:"


def _agendar_e_ir_para_humano(eid):
    proc = _proc_id(eid)
    cid = entrada(eid, TEL, "quero avaliação de botox hoje", AGORA)
    fake = _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t1", "buscar_horarios", {"procedimento_id": proc})]),
        RespostaLLM("Separei horários", []),
    ]))
    opcao = fake.enviados[0]["opcoes"][0]
    entrada(eid, TEL, opcao.titulo, AGORA, tipo="lista", payload=opcao.id)
    botoes = _rodar(eid, cid, LLMRoteirizado([])).enviados[-1]["botoes"]
    entrada(eid, TEL, "faz por 300?", AGORA + timedelta(minutes=1))
    _rodar(eid, cid, LLMRoteirizado([]), AGORA + timedelta(minutes=1))
    assert _conversa(eid).modo == "humano"
    return cid, botoes[0].id, botoes[1].id


def test_confirmo_e_processado_mesmo_com_a_equipe(empresas):
    eid = empresas["a"]
    cid, confirmar, _ = _agendar_e_ir_para_humano(eid)
    entrada(eid, TEL, "Confirmo", AGORA + timedelta(minutes=2), tipo="botao", payload=confirmar)
    llm = LLMRoteirizado([])
    fake = _rodar(eid, cid, llm, AGORA + timedelta(minutes=2))
    assert llm.chamadas_recebidas == []
    assert len(fake.enviados) == 1 and "confirmada" in fake.enviados[0]["texto"]
    with tenant_session(eid) as s:
        assert s.scalar(select(Agendamento.status_confirmacao)) == "confirmado"
    assert _conversa(eid).modo == "humano"  # continua com a equipe


def test_remarcar_com_a_equipe_fica_com_a_equipe(empresas):
    eid = empresas["a"]
    cid, _, remarcar = _agendar_e_ir_para_humano(eid)
    entrada(eid, TEL, "Preciso remarcar", AGORA + timedelta(minutes=2), tipo="botao", payload=remarcar)
    fake = _rodar(eid, cid, LLMRoteirizado([]), AGORA + timedelta(minutes=2))
    assert fake.enviados == []
    with tenant_session(eid) as s:
        assert s.scalar(select(Agendamento.status)) == "agendado"  # não cancelou


def _agendar_direto(eid):
    """Agenda pelo fluxo da lista e devolve o id do agendamento."""
    proc = _proc_id(eid)
    cid = entrada(eid, TEL, "quero avaliação de botox", AGORA)
    fake = _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t1", "buscar_horarios", {"procedimento_id": proc})]),
        RespostaLLM("Escolha na lista", []),
    ]))
    opcoes = fake.enviados[0]["opcoes"]
    entrada(eid, TEL, opcoes[0].titulo, AGORA, tipo="lista", payload=opcoes[0].id)
    _rodar(eid, cid, LLMRoteirizado([]))
    return cid, opcoes


def test_buscar_horarios_com_agendamento_ativo_nao_manda_lista(empresas):
    eid = empresas["a"]
    cid, _ = _agendar_direto(eid)
    proc = _proc_id(eid)
    entrada(eid, TEL, "quero agendar outra avaliação", AGORA + timedelta(minutes=1))
    llm = LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t9", "buscar_horarios", {"procedimento_id": proc})]),
        RespostaLLM("Você já tem um horário. Quer remarcar ou cancelar?", []),
    ])
    fake = _rodar(eid, cid, llm, AGORA + timedelta(minutes=1))
    resultado = llm.chamadas_recebidas[1]["turnos"][-1].resultados[0][1]
    assert "agendamento_existente" in resultado and "erro" in resultado
    assert [e["tipo"] for e in fake.enviados] == ["texto"]  # nenhuma lista nova
    with tenant_session(eid) as s:
        assert s.scalar(select(func.count()).select_from(Agendamento).where(Agendamento.status == "agendado")) == 1


def test_toque_em_lista_antiga_com_agendamento_ativo_pergunta(empresas):
    eid = empresas["a"]
    cid, opcoes = _agendar_direto(eid)
    # cliente toca em outra opção da lista antiga
    entrada(eid, TEL, opcoes[1].titulo, AGORA + timedelta(minutes=1), tipo="lista", payload=opcoes[1].id)
    fake = _rodar(eid, cid, LLMRoteirizado([]), AGORA + timedelta(minutes=1))
    assert len(fake.enviados) == 1 and "remarcar ou cancelar" in fake.enviados[0]["texto"]
    with tenant_session(eid) as s:
        assert s.scalar(select(func.count()).select_from(Agendamento).where(Agendamento.status == "agendado")) == 1


def test_remarcar_cancela_e_permite_novo_horario(empresas):
    eid = empresas["a"]
    cid, _ = _agendar_direto(eid)
    entrada(eid, TEL, "pode remarcar", AGORA + timedelta(minutes=1))
    fake = _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("t5", "remarcar_ou_cancelar", {"acao": "remarcar"})]),
        RespostaLLM("Liberei seu horário, escolha outro", []),
    ]), AGORA + timedelta(minutes=1))
    nova = [e for e in fake.enviados if e["tipo"] == "lista"][0]["opcoes"][0]
    entrada(eid, TEL, nova.titulo, AGORA + timedelta(minutes=2), tipo="lista", payload=nova.id)
    _rodar(eid, cid, LLMRoteirizado([]), AGORA + timedelta(minutes=2))
    with tenant_session(eid) as s:
        status = list(s.scalars(select(Agendamento.status).order_by(Agendamento.id)))
    assert status == ["cancelado", "agendado"]


def test_nao_afirma_cancelamento_de_horario_que_ja_passou(empresas):
    """Teste real de 10/12: o horário já tinha passado, a ferramenta não cancelou e o bot
    disse "Cancelado ✅". Agora o texto é trocado e a ferramenta explica que já passou."""
    from clinicas.conversa.orquestrador import TEXTO_SEM_CANCELAMENTO
    eid = empresas["a"]
    cid, _ = _agendar_direto(eid)
    depois = AGORA + timedelta(days=4)  # o horário agendado já passou
    entrada(eid, TEL, "pode cancelar", depois)
    llm = LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("c1", "remarcar_ou_cancelar", {"acao": "cancelar"})]),
        RespostaLLM("Cancelado ✅ Quer agendar outro horário?", []),
    ])
    fake = _rodar(eid, cid, llm, depois)
    resultado = llm.chamadas_recebidas[1]["turnos"][-1].resultados[0][1]
    assert "já passou" in resultado["erro"]
    assert [e["texto"] for e in fake.enviados] == [TEXTO_SEM_CANCELAMENTO]
    with tenant_session(eid) as s:
        assert s.scalar(select(Agendamento.status)) == "agendado"  # nada foi cancelado


def test_cancelamento_de_verdade_passa(empresas):
    eid = empresas["a"]
    cid, _ = _agendar_direto(eid)
    entrada(eid, TEL, "pode cancelar", AGORA + timedelta(minutes=1))
    fake = _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("c1", "remarcar_ou_cancelar", {"acao": "cancelar"})]),
        RespostaLLM("Cancelado ✅ Quer agendar outro horário?", []),
    ]), AGORA + timedelta(minutes=1))
    assert [e["texto"] for e in fake.enviados] == ["Cancelado ✅ Quer agendar outro horário?"]
    with tenant_session(eid) as s:
        assert s.scalar(select(Agendamento.status)) == "cancelado"


def test_confirma_cancelamento_feito_na_rodada_anterior(empresas):
    eid = empresas["a"]
    cid, _ = _agendar_direto(eid)
    entrada(eid, TEL, "cancela", AGORA + timedelta(minutes=1))
    _rodar(eid, cid, LLMRoteirizado([
        RespostaLLM("", [ChamadaTool("c1", "remarcar_ou_cancelar", {"acao": "cancelar"})]),
        RespostaLLM("Cancelado ✅", []),
    ]), AGORA + timedelta(minutes=1))
    entrada(eid, TEL, "foi cancelado mesmo?", AGORA + timedelta(minutes=2))
    fake = _rodar(eid, cid, LLMRoteirizado([RespostaLLM("Sim, sua avaliação foi cancelada.", [])]),
                  AGORA + timedelta(minutes=2))
    assert fake.enviados[0]["texto"] == "Sim, sua avaliação foi cancelada."
