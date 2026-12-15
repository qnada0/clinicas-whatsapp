import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from clinicas.db import tenant_session
from clinicas.main import criar_app
from clinicas.models import Conversa, Mensagem

from .conftest import APP_SECRET, VERIFY
from .helpers import assinar, corpo_json, payload_texto


@pytest.fixture
def client(empresas):
    return TestClient(criar_app(verificar_papel=False))


def _post(client, payload, segredo=APP_SECRET):
    corpo = corpo_json(payload)
    return client.post("/clinicas/webhook/whatsapp", content=corpo,
                       headers={"X-Hub-Signature-256": assinar(corpo, segredo), "Content-Type": "application/json"})


def _contar(empresa_id, modelo):
    with tenant_session(empresa_id) as s:
        return s.scalar(select(func.count()).select_from(modelo))


def test_verificacao_do_webhook(client):
    ok = client.get("/clinicas/webhook/whatsapp",
                    params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    ruim = client.get("/clinicas/webhook/whatsapp",
                      params={"hub.mode": "subscribe", "hub.verify_token": "errado", "hub.challenge": "42"})
    assert ruim.status_code == 403


def test_assinatura_invalida_recusada(client, empresas):
    r = _post(client, payload_texto("PNID_A", "5581988887777", "oi", "w1"), segredo="outro")
    assert r.status_code == 401
    assert _contar(empresas["a"], Mensagem) == 0


def test_grava_no_tenant_certo_e_ignora_reenvio(client, empresas):
    p = payload_texto("PNID_A", "5581988887777", "quanto custa botox?", "wamid.1")
    assert _post(client, p).json()["gravadas"] == 1
    assert _post(client, p).json()["duplicadas"] == 1
    assert _contar(empresas["a"], Mensagem) == 1
    assert _contar(empresas["b"], Mensagem) == 0
    with tenant_session(empresas["a"]) as s:
        c = s.scalar(select(Conversa))
    assert (c.wa_phone, c.nome_perfil, c.estado, c.modo) == ("5581988887777", "Maria", "novo", "bot")


def test_numero_sem_empresa_responde_200(client, empresas):
    r = _post(client, payload_texto("PNID_DESCONHECIDO", "5581988887777", "oi", "w9"))
    assert r.status_code == 200 and r.json()["sem_empresa"] == 1
