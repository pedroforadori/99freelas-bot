"""
Provedor de IA "openrouter" (proposal.ia_provider): API compatível com a da OpenAI chamada
direto com `requests`. Nada toca a rede — `requests.post` é trocado por um fake.
"""
import pytest
import requests

from bot import ai_writer

CONFIG = {"proposal": {"ia_provider": "openrouter", "ia_model": "anthropic/claude-sonnet-5"}}


class _Resp:
    def __init__(self, status: int, data):
        self.status_code = status
        self._data = data

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


@pytest.fixture
def openrouter(monkeypatch):
    """Fila de respostas; grava cada chamada (url, headers, json)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    estado = {"respostas": [], "chamadas": []}

    def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
        estado["chamadas"].append({"url": url, "headers": headers, "json": json})
        resp = estado["respostas"].pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(requests, "post", fake_post)
    return estado


def _ok(texto):
    return _Resp(200, {"choices": [{"message": {"role": "assistant", "content": texto}}]})


def test_gera_texto_com_system_prompt_e_modelo_do_config(openrouter):
    openrouter["respostas"] = [_ok("  Olá, tudo bem?  ")]
    texto = ai_writer._generate_with_openrouter("prompt do usuário", "anthropic/claude-sonnet-5", system_prompt="SYS")
    assert texto == "Olá, tudo bem?"
    chamada = openrouter["chamadas"][0]
    assert chamada["url"] == ai_writer._OPENROUTER_URL
    assert chamada["headers"]["Authorization"] == "Bearer sk-or-test"
    assert chamada["json"]["model"] == "anthropic/claude-sonnet-5"
    assert chamada["json"]["messages"] == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "prompt do usuário"},
    ]


def test_sem_api_key_nao_chama(openrouter, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert ai_writer._generate_with_openrouter("p", "m") is None
    assert openrouter["chamadas"] == []


def test_transitorio_tenta_de_novo(openrouter):
    openrouter["respostas"] = [_Resp(429, {}), _Resp(503, {}), requests.ConnectionError("caiu"), _ok("ok")]
    assert ai_writer._generate_with_openrouter("p", "m") == "ok"
    assert len(openrouter["chamadas"]) == 4


def test_transitorio_esgota_tentativas(openrouter):
    openrouter["respostas"] = [_Resp(503, {})] * 4
    assert ai_writer._generate_with_openrouter("p", "m") is None


@pytest.mark.parametrize("resp", [
    _Resp(401, {"error": {"message": "No auth credentials found", "code": 401}}),
    _Resp(200, {"error": {"message": "model not found"}}),
    _Resp(200, {"choices": []}),
    _Resp(200, ValueError("não é JSON")),
])
def test_erro_definitivo_devolve_none_sem_retry(openrouter, resp):
    openrouter["respostas"] = [resp]
    assert ai_writer._generate_with_openrouter("p", "m") is None
    assert len(openrouter["chamadas"]) == 1


def test_classify_project_pelo_openrouter(openrouter):
    openrouter["respostas"] = [_ok('{"tipo": "pedido", "programacao": false}')]
    r = ai_writer.classify_project({"title": "Logo"}, "Quero um logotipo", CONFIG)
    assert r == {"anuncio": False, "programacao": False}


def test_describe_file_imagem_e_pdf(openrouter):
    openrouter["respostas"] = [_ok("tela de login"), _ok("contrato")]
    assert ai_writer.describe_file(b"\x89PNG", "image/png", CONFIG) == "tela de login"
    assert ai_writer.describe_file(b"%PDF", "application/pdf", CONFIG) == "contrato"
    img = openrouter["chamadas"][0]["json"]["messages"][0]["content"][1]
    pdf = openrouter["chamadas"][1]["json"]["messages"][0]["content"][1]
    assert img["type"] == "image_url" and img["image_url"]["url"].startswith("data:image/png;base64,")
    assert pdf["type"] == "file" and pdf["file"]["file_data"].startswith("data:application/pdf;base64,")


def test_provider_desconhecido_cita_openrouter():
    assert "'openrouter'" in ai_writer._PROVIDERS_HINT
