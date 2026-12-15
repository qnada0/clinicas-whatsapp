"""Processo worker: conversas pendentes (a cada 1 s) e jobs (a cada 60 s).

Rodar: python -m clinicas.worker
Pode ter mais de uma instância: conversas usam FOR UPDATE SKIP LOCKED e
lembretes são reivindicados com SKIP LOCKED.
"""
from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timezone

from sqlalchemy import select, text

from clinicas.agente.llm import LLM, criar_llm
from clinicas.config import get_settings
from clinicas.conversa.orquestrador import processar_conversa
from clinicas.db import system_session, tenant_session, verificar_papel_seguro
from clinicas.jobs import handoff, lembretes, resumo, retencao
from clinicas.models import Empresa
from clinicas.whatsapp.client import CloudApi, Mensageiro

logger = logging.getLogger("clinicas.worker")
INTERVALO_CONVERSAS = 1.0
INTERVALO_JOBS = 60.0


def ciclo_conversas(llm: LLM, mensageiro: Mensageiro, debounce: int) -> int:
    with system_session() as s:
        pendentes = s.execute(
            text("SELECT empresa_id, conversa_id FROM clinicas.conversas_pendentes(:d)"), {"d": debounce}
        ).all()
    for empresa_id, conversa_id in pendentes:
        try:
            processar_conversa(int(empresa_id), int(conversa_id), llm, mensageiro)
        except Exception:
            logger.exception("falha ao processar conversa %s", conversa_id)
    return len(pendentes)


def ciclo_jobs(mensageiro: Mensageiro, agora: datetime | None = None) -> None:
    agora = agora or datetime.now(timezone.utc)
    with system_session() as s:
        empresas = s.scalars(select(Empresa.id).where(Empresa.ativo.is_(True))).all()
    for empresa_id in empresas:
        try:
            with tenant_session(empresa_id) as s:
                lembretes.gerar(s, s.get(Empresa, empresa_id), agora)
            lembretes.enviar(empresa_id, mensageiro, agora)
            handoff.devolver_ao_bot(empresa_id, mensageiro, agora)
            resumo.enviar(empresa_id, mensageiro, agora)
            retencao.apagar_conteudo_antigo(empresa_id, agora)
        except Exception:
            logger.exception("falha nos jobs da empresa %s", empresa_id)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = get_settings()
    verificar_papel_seguro()
    llm = criar_llm(cfg.llm_provider, cfg.llm_api_key, cfg.llm_model)
    mensageiro = CloudApi(cfg.whatsapp_access_token, cfg.graph_api_version)

    rodando = True

    def parar(*_):
        nonlocal rodando
        rodando = False

    signal.signal(signal.SIGTERM, parar)
    signal.signal(signal.SIGINT, parar)
    proximo_job = 0.0
    logger.info("worker iniciado")
    while rodando:
        inicio = time.monotonic()
        try:
            ciclo_conversas(llm, mensageiro, cfg.debounce_segundos)
            if inicio >= proximo_job:
                ciclo_jobs(mensageiro)
                proximo_job = inicio + INTERVALO_JOBS
        except Exception:
            logger.exception("erro no ciclo do worker")
        time.sleep(max(0.0, INTERVALO_CONVERSAS - (time.monotonic() - inicio)))
    logger.info("worker encerrado")


if __name__ == "__main__":
    main()
