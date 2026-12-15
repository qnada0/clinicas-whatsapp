from clinicas.whatsapp.parser import extrair_mensagens

from .helpers import payload_texto


def _com_mensagem(msg: dict) -> dict:
    p = payload_texto("PN", "5581988887777", "x", "w1")
    p["entry"][0]["changes"][0]["value"]["messages"] = [msg]
    return p


def test_texto_normaliza_telefone():
    [m] = extrair_mensagens(payload_texto("PN", "+55 81 98888-7777", "oi", "w1"))
    assert (m.tipo, m.texto, m.wa_phone) == ("texto", "oi", "5581988887777")


def test_nome_do_perfil_casado_pelo_telefone():
    [m] = extrair_mensagens(payload_texto("PN", "5581988887777", "oi", "w1", nome="Maria"))
    assert m.nome_perfil == "Maria"


def test_resposta_de_template():
    [m] = extrair_mensagens(_com_mensagem(
        {"from": "5581988887777", "id": "w2", "timestamp": "1", "type": "button",
         "button": {"text": "Confirmo", "payload": "CONFIRMAR:7"}}))
    assert (m.tipo, m.payload) == ("botao", "CONFIRMAR:7")


def test_resposta_de_lista():
    [m] = extrair_mensagens(_com_mensagem(
        {"from": "5581988887777", "id": "w3", "timestamp": "1", "type": "interactive",
         "interactive": {"type": "list_reply", "list_reply": {"id": "SLOT:1:1790000000", "title": "seg 05/10"}}}))
    assert (m.tipo, m.payload) == ("lista", "SLOT:1:1790000000")


def test_audio_vira_tipo_sem_texto():
    [m] = extrair_mensagens(_com_mensagem({"from": "5581988887777", "id": "w4", "timestamp": "1", "type": "audio"}))
    assert (m.tipo, m.texto) == ("audio", None)


def test_status_e_objeto_estranho_ignorados():
    status = payload_texto("PN", "5581988887777", "x", "w1")
    v = status["entry"][0]["changes"][0]["value"]
    del v["messages"]
    v["statuses"] = [{"id": "w1", "status": "read"}]
    assert list(extrair_mensagens(status)) == []
    assert list(extrair_mensagens({"object": "page"})) == []


def test_varias_entries_no_mesmo_post():
    p1 = payload_texto("PN1", "5581911111111", "a", "w1")
    p2 = payload_texto("PN2", "5581922222222", "b", "w2")
    p1["entry"].extend(p2["entry"])
    assert [m.phone_number_id for m in extrair_mensagens(p1)] == ["PN1", "PN2"]
