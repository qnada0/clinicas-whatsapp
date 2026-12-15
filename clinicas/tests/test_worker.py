from datetime import datetime, timezone

from clinicas.agente.llm import LLMRoteirizado, RespostaLLM
from clinicas.whatsapp.client import MensageiroFake
from clinicas.worker import ciclo_conversas, ciclo_jobs

from .helpers import entrada


def test_ciclo_processa_as_duas_clinicas_e_respeita_debounce(empresas):
    agora = datetime.now(timezone.utc)
    entrada(empresas["a"], "5581911111111", "oi", agora)
    entrada(empresas["b"], "5581922222222", "oi", agora)
    fake = MensageiroFake()
    llm = LLMRoteirizado([RespostaLLM("Olá A!", []), RespostaLLM("Olá B!", [])])

    assert ciclo_conversas(llm, fake, debounce=60) == 0  # ainda dentro do debounce
    assert ciclo_conversas(llm, fake, debounce=0) == 2
    assert {(e["phone_number_id"], e["para"]) for e in fake.enviados} == {
        ("PNID_A", "5581911111111"),
        ("PNID_B", "5581922222222"),
    }
    assert ciclo_conversas(llm, fake, debounce=0) == 0  # nada pendente


def test_ciclo_de_jobs_roda_sem_erro(empresas):
    ciclo_jobs(MensageiroFake())
