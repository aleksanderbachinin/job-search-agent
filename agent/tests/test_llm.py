import anthropic
import httpx
import pytest

from jobagent.llm import OPENROUTER_BASE_URL, canonical_model, make_client, openrouter_model, out_of_credits
from jobagent.pricing import usage_cost


@pytest.mark.parametrize(
    "name, expected",
    [
        ("claude-sonnet-5-5", "anthropic/claude-sonnet-5.5"),
        ("claude-haiku-5-5", "anthropic/claude-haiku-5.5"),
        ("claude-opus-5", "anthropic/claude-opus-5"),
        ("anthropic/claude-opus-5.5", "anthropic/claude-opus-5.5"),
        ("some-other-model", "some-other-model"),
    ],
)
def test_openrouter_model(name, expected):
    assert openrouter_model(name) == expected


def test_canonical_model_round_trip():
    assert canonical_model(openrouter_model("claude-sonnet-5-5")) == "claude-sonnet-5-5"


def test_usage_cost_prices_openrouter_model_names():
    u = {"model": "anthropic/claude-sonnet-5.5", "input_tokens": 1_000_000, "output_tokens": 0}
    assert usage_cost(u) == pytest.approx(2.0)


def test_make_client_openrouter_does_not_leak_anthropic_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    client = make_client("sk-or-test")
    assert str(client.base_url).rstrip("/") == OPENROUTER_BASE_URL
    assert "sk-ant-secret" not in str(client.auth_headers)
    assert "sk-or-test" in str(client.auth_headers)


def test_make_client_without_openrouter_uses_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    client = make_client("")
    assert "openrouter" not in str(client.base_url)


def _status_error(code: int, msg: str) -> anthropic.APIStatusError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/messages")
    return anthropic.APIStatusError(msg, response=httpx.Response(code, request=request), body=None)


def test_out_of_credits_openrouter_402():
    assert out_of_credits(_status_error(402, "Insufficient credits. Add more using https://openrouter.ai/settings/credits"))


def test_out_of_credits_ignores_other_errors():
    assert not out_of_credits(_status_error(400, "prompt is too long"))


def test_settings_map_models_for_openrouter(monkeypatch):
    from jobagent.config import Settings

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    for name in ("TRIAGE_MODEL", "SCORING_MODEL", "PACKAGE_MODEL", "PACKAGE_CHECK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert s.openrouter_api_key == "sk-or-test"
    assert s.triage_model == "anthropic/claude-haiku-5.5"
    assert s.scoring_model == "anthropic/claude-sonnet-5.5"
    assert s.package_model == "anthropic/claude-opus-5.5"
    assert s.package_check_model == "anthropic/claude-haiku-5.5"


def test_settings_keep_anthropic_models_without_openrouter(monkeypatch):
    from jobagent.config import Settings

    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.delenv("SCORING_MODEL", raising=False)
    s = Settings.from_env()
    assert s.scoring_model == "claude-sonnet-5-5"


def test_usage_cost_free_openrouter_model_is_zero():
    u = {"model": "particle-ai/particle-1:free", "input_tokens": 50_000, "output_tokens": 3_000}
    assert usage_cost(u) == 0.0


@pytest.mark.parametrize(
    "code, msg, expected",
    [
        (404, "No endpoints found for anthropic/claude-haiku-5.5", True),
        (403, "Key limit exceeded", True),
        (403, "Input was flagged by moderation: violence", False),
        (400, "anthropic/claude-sonet-5.5 is not a valid model ID", True),
        (400, "model: claude-x does not exist", True),
        (400, "Unsupported parameter: output_config.effort", True),
        (400, "prompt is too long: 250000 tokens > 200000 maximum", False),
        (500, "internal error", False),
        (402, "Insufficient credits", False),
    ],
)
def test_config_error(code, msg, expected):
    from jobagent.llm import config_error

    assert config_error(_status_error(code, msg)) is expected


def _capturing_transport(captured: list):
    import httpx2

    def handler(request):
        captured.append(request)
        return httpx2.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": "m",
            "content": [{"type": "text", "text": "{}"}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    return httpx2.MockTransport(handler)


async def _ask(client, system, text, model="anthropic/claude-sonnet-5.5"):
    await client.messages.create(
        model=model, max_tokens=10, system=system, messages=[{"role": "user", "content": text}]
    )


async def test_openrouter_session_id_follows_system_prompt_not_vacancy():
    """OpenRouter держит запросы у провайдера с тёплым кешем только при общем session_id.

    Без него ключ липкости считается и по первому сообщению, а это вакансия, каждый раз новая
    (10.12: половина оценок Sonnet заново писала кеш 20k токенов)."""
    captured = []
    client = make_client("sk-or-test", transport=_capturing_transport(captured))
    scoring = [{"type": "text", "text": "правила оценки", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    await _ask(client, scoring, "вакансия 1")
    await _ask(client, scoring, "вакансия 2")
    await _ask(client, "правила отсева", "вакансия 1")
    await _ask(client, scoring, "вакансия 1", model="anthropic/claude-haiku-5.5")
    ids = [r.headers.get("x-session-id") for r in captured]
    assert all(ids) and all(len(i) <= 256 for i in ids)
    assert ids[0] == ids[1]
    assert ids[2] != ids[0] and ids[3] != ids[0]


async def test_anthropic_client_sends_no_session_id(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    captured = []
    client = make_client("", transport=_capturing_transport(captured))
    await _ask(client, "правила", "вакансия")
    assert "x-session-id" not in captured[0].headers


def test_openrouter_client_keeps_sdk_tcp_keepalive():
    client = make_client("sk-or-test")
    pool = client._client._transport._pool
    assert pool._socket_options, "без socket_options зависшее соединение ждёт read timeout 600 с"
