import httpx
import pytest

from clinicas.whatsapp.client import CloudApi, ErroGraphApi

TOKEN = "TOKEN-SECRETO-NAO-PODE-VAZAR"
TELEFONE = "5581988887777"


def _api(resposta: httpx.Response) -> CloudApi:
    api = CloudApi(TOKEN, "v23.0")
    api._client = httpx.Client(transport=httpx.MockTransport(lambda req: resposta))
    return api


def test_sucesso_devolve_id_da_mensagem():
    api = _api(httpx.Response(200, json={"messages": [{"id": "wamid.ok"}]}))
    assert api.enviar_texto("PNID", TELEFONE, "oi") == "wamid.ok"


def test_erro_de_template_traz_o_motivo_da_meta_sem_dados_sensiveis():
    # Formato do corpo de erro da Graph API; os valores são ilustrativos.
    corpo = {"error": {
        "message": "(#132001) Template name does not exist in the translation",
        "type": "OAuthException", "code": 132001,
        "error_data": {"messaging_product": "whatsapp", "details": "template name (resumo_diario) does not exist in pt_BR"},
        "fbtrace_id": "AbCdEf123",
    }}
    api = _api(httpx.Response(404, json=corpo))
    with pytest.raises(ErroGraphApi) as exc:
        api.enviar_template("PNID", TELEFONE, "resumo_diario", parametros=["1", "2"])
    e = exc.value
    assert (e.status, e.codigo, e.fbtrace_id) == (404, 132001, "AbCdEf123")
    texto = str(e)
    assert "template='resumo_diario'" in texto and "idioma='pt_BR'" in texto
    assert "does not exist" in texto
    assert TOKEN not in texto and TELEFONE not in texto


def test_erro_sem_json_nao_quebra():
    api = _api(httpx.Response(502, text="<html>Bad Gateway</html>"))
    with pytest.raises(ErroGraphApi, match="HTTP 502"):
        api.enviar_texto("PNID", TELEFONE, "conteúdo da mensagem")
