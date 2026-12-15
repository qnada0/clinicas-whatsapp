import pytest

from clinicas.agente.guardas import propoe_valor

CONTRAPROPOSTAS = [
    "faz o botox por 400 reais?",
    "fecha em 600?",
    "consegue por 500?",
    "deixa por 350 no pix?",
    "R$ 400 dá pra fazer?",
    "se fizer por r$300 eu fecho hoje",
    "sai por 1.200?",
    "faria por 800 conto?",
    "fazem a limpeza por 150?",
    "400 reais tá bom?",
]

NAO_SAO = [
    "quanto custa botox?",
    "tem horário amanhã às 14?",
    "posso ir às 10h?",
    "dia 15 de outubro tem vaga?",
    "fica pronto em 15 dias?",
    "fica em boa viagem?",
    "consegue por volta das 16h?",
    "faz em 2 sessões?",
    "meu número é 81999990000",
    "tenho 35 anos, posso fazer?",
]


@pytest.mark.parametrize("texto", CONTRAPROPOSTAS)
def test_detecta_contraproposta(texto):
    assert propoe_valor(texto)


@pytest.mark.parametrize("texto", NAO_SAO)
def test_nao_dispara_em_horario_data_ou_pergunta_de_preco(texto):
    assert not propoe_valor(texto)


def test_afirma_cancelamento():
    from clinicas.agente.guardas import afirma_cancelamento
    for t in ["Cancelado ✅ Quer agendar outro horário?", "Pronto, cancelei sua avaliação.",
              "Sua avaliação foi desmarcada.", "Remarcado! Escolha o novo horário.", "Já está CANCELADA."]:
        assert afirma_cancelamento(t), t
    for t in ["Quer cancelar ou remarcar esse horário?", "Posso cancelar pra você?",
              "Não encontrei avaliação futura no seu nome para cancelar ou remarcar.", "", None]:
        assert not afirma_cancelamento(t), t
