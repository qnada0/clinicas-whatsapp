"""Comandos de desenvolvimento e demo.

  python -m clinicas.cli seed-demo --phone-number-id 123 --dona 5581999990000 --equipe 5581999990001
  python -m clinicas.cli simular --slug clinica-demo --de 5581988887777 "quanto custa botox?"
  python -m clinicas.cli devolver --slug clinica-demo --conversa 42
  python -m clinicas.cli resumo-agora --slug clinica-demo

`simular` grava a mensagem como se viesse do webhook, processa na hora com o
LLM real e imprime o que seria enviado, sem precisar da Meta.
"""
from __future__ import annotations

import argparse
import os
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from clinicas.agente.llm import criar_llm
from clinicas.config import Settings, set_settings
from clinicas.conversa.orquestrador import processar_conversa
from clinicas.conversa.repositorio import registrar_entrada
from clinicas.db import system_session, tenant_session
from clinicas.jobs import handoff, resumo
from clinicas.models import Conversa, Empresa, Procedimento, Profissional
from clinicas.whatsapp.client import CloudApi, MensageiroFake
from clinicas.whatsapp.parser import MensagemRecebida, normalizar_telefone

# Valores FICTÍCIOS para a demo. Troque pelos da clínica real em config/cadastro.
PROCEDIMENTOS_DEMO = [
    ("Toxina botulínica", 900, 1500),
    ("Preenchimento labial", 1200, 2000),
    ("Bioestimulador de colágeno", 1800, 3000),
    ("Limpeza de pele", 180, 280),
    ("Peeling químico", 250, 450),
    ("Depilação a laser", 150, 600),
]


def _settings_cli() -> None:
    set_settings(
        Settings(
            database_url=os.environ["CLINICAS_DATABASE_URL"],
            whatsapp_access_token=os.getenv("CLINICAS_WHATSAPP_ACCESS_TOKEN", ""),
            whatsapp_app_secret=os.getenv("CLINICAS_WHATSAPP_APP_SECRET", ""),
            whatsapp_verify_token=os.getenv("CLINICAS_WHATSAPP_VERIFY_TOKEN", ""),
            graph_api_version=os.getenv("CLINICAS_GRAPH_API_VERSION", "v23.0"),
            llm_provider=os.getenv("CLINICAS_LLM_PROVIDER", "anthropic"),
            llm_api_key=os.getenv("CLINICAS_LLM_API_KEY", ""),
            llm_model=os.getenv("CLINICAS_LLM_MODEL", ""),
        )
    )


def _empresa_id(slug: str) -> int:
    with system_session() as s:
        eid = s.scalar(select(Empresa.id).where(Empresa.slug == slug))
    if eid is None:
        raise SystemExit(f"Empresa não encontrada: {slug}")
    return eid


def seed_demo(args) -> None:
    with system_session() as s:
        if s.scalar(select(Empresa.id).where(Empresa.slug == "clinica-demo")):
            raise SystemExit("clinica-demo já existe")
        empresa = Empresa(
            nome="Clínica Demo",
            slug="clinica-demo",
            wa_phone_number_id=args.phone_number_id,
            telefone_dona=normalizar_telefone(args.dona) if args.dona else None,
            telefone_equipe=normalizar_telefone(args.equipe) if args.equipe else None,
            config_bot={"bairro": "Boa Viagem, Recife", "modo_demo": True, "link_privacidade": args.link_privacidade or ""},
        )
        s.add(empresa)
        s.flush()
        eid = empresa.id
    with tenant_session(eid) as s:
        for nome in ("Dra. Ana", "Dra. Beatriz"):
            s.add(Profissional(empresa_id=eid, nome=nome))
        for nome, pmin, pmax in PROCEDIMENTOS_DEMO:
            s.add(Procedimento(empresa_id=eid, nome=nome, preco_min=pmin, preco_max=pmax, duracao_avaliacao_min=30))
    print(f"clinica-demo criada (empresa_id={eid}, modo_demo ligado)")


def simular(args) -> None:
    eid = _empresa_id(args.slug)
    with system_session() as s:
        phone_number_id = s.scalar(select(Empresa.wa_phone_number_id).where(Empresa.id == eid)) or "simulado"
    msg = MensagemRecebida(
        phone_number_id=phone_number_id,
        wa_message_id=f"sim.{uuid.uuid4()}",
        wa_phone=normalizar_telefone(args.de),
        nome_perfil=args.nome,
        tipo="lista" if args.payload and args.payload.startswith("SLOT") else ("botao" if args.payload else "texto"),
        texto=args.texto,
        payload=args.payload,
        recebida_em=datetime.now(timezone.utc),
    )
    with tenant_session(eid) as s:
        registrar_entrada(s, eid, msg)
        conversa_id = s.scalar(select(Conversa.id).where(Conversa.wa_phone == msg.wa_phone))
    from clinicas.config import get_settings

    cfg = get_settings()
    fake = MensageiroFake()
    processar_conversa(eid, conversa_id, criar_llm(cfg.llm_provider, cfg.llm_api_key, cfg.llm_model), fake)
    for e in fake.enviados:
        print(f"[{e['tipo']} → {e['para']}] {e.get('texto', e.get('nome', ''))}")
        for o in e.get("opcoes", []):
            print(f"    • {o.titulo} ({o.descricao})   payload={o.id}")
        for b in e.get("botoes", []):
            print(f"    [{b.titulo}]   payload={b.id}")


def devolver(args) -> None:
    ok = handoff.devolver_manual(_empresa_id(args.slug), args.conversa)
    print("devolvida ao bot" if ok else "conversa não está em modo humano")


def resumo_agora(args) -> None:
    from clinicas.config import get_settings

    cfg = get_settings()
    mensageiro = MensageiroFake() if args.seco else CloudApi(cfg.whatsapp_access_token, cfg.graph_api_version)
    ok = resumo.enviar(_empresa_id(args.slug), mensageiro, datetime.now(timezone.utc), forcar=True)
    if args.seco:
        for e in mensageiro.enviados:
            print(e.get("texto") or e)
    print("enviado" if ok else "não enviado (sem telefone da dona?)")


def main() -> None:
    _settings_cli()
    p = argparse.ArgumentParser(prog="clinicas.cli")
    sub = p.add_subparsers(required=True)

    a = sub.add_parser("seed-demo")
    a.add_argument("--phone-number-id", required=True)
    a.add_argument("--dona")
    a.add_argument("--equipe")
    a.add_argument("--link-privacidade")
    a.set_defaults(func=seed_demo)

    a = sub.add_parser("simular")
    a.add_argument("--slug", required=True)
    a.add_argument("--de", required=True)
    a.add_argument("--nome", default="Cliente Teste")
    a.add_argument("--payload", help="ex.: SLOT:1:1790000000 ou CONFIRMAR:5")
    a.add_argument("texto", nargs="?", default=None)
    a.set_defaults(func=simular)

    a = sub.add_parser("devolver")
    a.add_argument("--slug", required=True)
    a.add_argument("--conversa", type=int, required=True)
    a.set_defaults(func=devolver)

    a = sub.add_parser("resumo-agora")
    a.add_argument("--slug", required=True)
    a.add_argument("--seco", action="store_true", help="só imprime, não envia")
    a.set_defaults(func=resumo_agora)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
