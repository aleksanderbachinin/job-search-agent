"""Бэкенд eval через `claude -p`: вместо настоящего CLI — скрипт, который пишет, что получил."""

import asyncio
import json
import stat
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from jobagent import claude_code
from jobagent.claude_code import (
    ClaudeCodeBusyError,
    ClaudeCodeClient,
    ClaudeCodeError,
    ClaudeCodeKilledError,
    ClaudeCodeLimitError,
    ClaudeCodeLoginError,
    ClaudeCodeSleepError,
    communicate,
    limit_pause,
    parse_result,
)
from jobagent.scoring import Scorer, Triage
from test_scoring_wire import CRITERIA_MARKER, RESUME_MARKER, SCORING_MODEL, TRIAGE_MODEL, knowledge  # noqa: F401
from test_service import CARD, assessment, detail

FAKE = """import json, os, sys
log = {{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "env_key": os.environ.get("ANTHROPIC_API_KEY")}}
with open({log!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(log, ensure_ascii=False) + "\\n")
sys.stdout.write(open({reply!r}, encoding="utf-8").read())
"""


def result(structured=None, **over):
    data = {
        "type": "result",
        "is_error": False,
        "stop_reason": "end_turn",
        "structured_output": structured,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 3,
            "cache_creation_input_tokens": 7,
        },
        "modelUsage": {"claude-real-model": {}},
    }
    data.update(over)
    return data


@pytest.fixture
def fake_claude(tmp_path):
    """Возвращает (client, calls, set_reply): calls() — список вызовов CLI с argv, stdin и ключом из env."""
    log, reply = tmp_path / "calls.jsonl", tmp_path / "reply.json"
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE.format(log=str(log), reply=str(reply)), encoding="utf-8")
    # Обёртка на sh: в пути к Python есть пробелы («Agent Job Search»), shebang их не переносит.
    binary = tmp_path / "claude"
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)

    def set_reply(data):
        reply.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    return ClaudeCodeClient(binary=str(binary)), calls, set_reply


def flag(argv, name):
    return argv[argv.index(name) + 1]


async def test_triage_goes_through_cli_without_api_key(knowledge, fake_claude, monkeypatch):  # noqa: F811
    # Ключ API из agent/.env не должен дойти до `claude -p`: иначе прогон спишет кредиты API.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    client, calls, set_reply = fake_claude
    set_reply(result({"reason": "дизайнер", "role_family": "designer"}))
    scorer = Scorer(knowledge, TRIAGE_MODEL, SCORING_MODEL, client=client)
    triage, usage = await scorer.triage(CARD)
    assert triage.relevant is False and triage.reason.startswith("дизайнер (designer)")
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (10, 3, 7)
    [call] = calls()
    assert call["env_key"] is None
    argv = call["argv"]
    assert argv[0] == "-p" and flag(argv, "--model") == TRIAGE_MODEL
    assert flag(argv, "--system-prompt") == scorer.triage_system
    assert flag(argv, "--effort") == "low" and flag(argv, "--output-format") == "json"
    assert flag(argv, "--tools") == "" and flag(argv, "--setting-sources") == ""
    assert "--no-session-persistence" in argv and "--strict-mcp-config" in argv
    assert "role_family" in json.loads(flag(argv, "--json-schema"))["properties"]
    assert "<card>" in call["stdin"]


async def test_assess_passes_full_system_and_vacancy(knowledge, fake_claude):  # noqa: F811
    client, calls, set_reply = fake_claude
    set_reply(result(assessment(score=9).model_dump(mode="json")))
    scorer = Scorer(knowledge, TRIAGE_MODEL, SCORING_MODEL, "high", client=client)
    a, usage = await scorer.assess(detail(), [{"id": 1, "name": "PM remote"}])
    assert a.score == 5  # те же валидаторы Assessment, что и через API
    assert usage.model == "claude-real-model"
    [call] = calls()
    system = flag(call["argv"], "--system-prompt")
    assert CRITERIA_MARKER in system and RESUME_MARKER in system
    assert flag(call["argv"], "--effort") == "high"
    assert "ru_label" in json.loads(flag(call["argv"], "--json-schema"))["properties"]
    assert "Remoteria" in call["stdin"]


async def test_limit_error_stops_the_rest_of_the_run(fake_claude):
    client, calls, set_reply = fake_claude
    set_reply(result(is_error=True, result="Failed to authenticate: OAuth session expired"))
    with pytest.raises(ClaudeCodeLimitError, match="claude auth login"):
        await client.messages.parse(
            model="m", system="s", messages=[{"role": "user", "content": "x"}], output_format=Triage
        )
    with pytest.raises(ClaudeCodeLimitError):
        await client.messages.parse(
            model="m", system="s", messages=[{"role": "user", "content": "x"}], output_format=Triage
        )
    assert len(calls()) == 1  # второй запрос CLI уже не запускал


def test_parse_result_errors():
    with pytest.raises(ClaudeCodeError, match="не JSON"):
        parse_result("oops", "m", Triage)
    with pytest.raises(ClaudeCodeLimitError):
        parse_result(json.dumps(result(is_error=True, result="You've hit your limit · resets 5pm")), "m", Triage)
    err = None
    try:
        parse_result(json.dumps(result(is_error=True, result="Overloaded")), "m", Triage)
    except ClaudeCodeError as e:
        err = e
    assert err is not None and not isinstance(err, ClaudeCodeLimitError)


def test_parse_result_without_structured_output_is_not_parsed():
    resp = parse_result(json.dumps(result(None, stop_reason="max_tokens")), "m", Triage)
    assert resp.parsed_output is None and resp.stop_reason == "max_tokens"


def test_missing_binary(monkeypatch):
    monkeypatch.setattr("jobagent.claude_code.shutil.which", lambda _: None)
    with pytest.raises(ClaudeCodeError, match="Не найден"):
        ClaudeCodeClient()


# ---------- лимит, вход и сон Mac ----------


def test_five_hour_and_weekly_limits_are_limit_errors():
    # 07.12 и 10.12 «5-hour limit» не узнавался, и очередь откликов сгорала по три секунды на запрос.
    for text in (
        "You've hit your 5-hour limit · resets 3:10pm (Europe/Moscow)",
        "You've hit your weekly limit · resets Dec 15, 9am (Europe/Moscow)",
    ):
        with pytest.raises(ClaudeCodeLimitError) as e:
            parse_result(json.dumps(result(is_error=True, result=text)), "m", Triage)
        assert not isinstance(e.value, ClaudeCodeLoginError)
    for text in ("You're out of usage credits · resets 3:10pm (Europe/Moscow)", "You've reached your weekly limit"):
        with pytest.raises(ClaudeCodeLimitError):
            parse_result(json.dumps(result(is_error=True, result=text)), "m", Triage)
    with pytest.raises(ClaudeCodeLoginError):
        parse_result(json.dumps(result(is_error=True, result="Not logged in · Please run /login")), "m", Triage)


def test_short_throttle_is_not_a_subscription_limit():
    for text in ("Server is temporarily limiting requests (not your usage limit)", "API Error: Overloaded"):
        with pytest.raises(ClaudeCodeBusyError):
            parse_result(json.dumps(result(is_error=True, result=text)), "m", Triage)
    assert not issubclass(ClaudeCodeBusyError, ClaudeCodeLimitError)


def test_secrets_do_not_reach_claude(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "HIRIFY_API_KEY", "TELEGRAM_BOT_TOKEN", "HIRIFY_WEBHOOK_SECRET"):
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oat")
    env = claude_code.child_env()
    assert "secret" not in env.values() and env["CLAUDE_CODE_OAUTH_TOKEN"] == "oat" and env["PATH"]


async def run_script(tmp_path, body, timeout=10):
    script = tmp_path / "claude"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    client = ClaudeCodeClient(binary=str(script), timeout=timeout)
    return await client.exec([str(script)], "x")


async def test_process_stopped_by_signal_is_told_from_failure(tmp_path):
    for body in ("kill -TERM $$\nsleep 5", "exit 143", "echo '{}'\nexit 143"):  # сам процесс или обёртка, как `claude`
        with pytest.raises(ClaudeCodeKilledError):
            await run_script(tmp_path, body)
    with pytest.raises(ClaudeCodeError) as e:
        await run_script(tmp_path, "exit 1")
    assert not isinstance(e.value, ClaudeCodeKilledError)


async def test_orphan_holding_stdout_does_not_hang_the_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "KILL_WAIT_SEC", 0.2)
    for body in ("sleep 3 &\nexit 0", "sleep 3 &\nsleep 3"):  # вышел сам или убит по таймауту
        with pytest.raises(ClaudeCodeError, match="не ответил"):
            await asyncio.wait_for(run_script(tmp_path, body, timeout=0.5), 5)


def test_limit_pause_reads_reset_time():
    msk = ZoneInfo("Europe/Moscow")
    text = "You've hit your 5-hour limit · resets 3:10pm (Europe/Moscow)"
    sec, until = limit_pause(text, datetime(2026, 12, 7, 14, 58, tzinfo=msk))
    assert until == "15:10" and 12 * 60 <= sec <= 14 * 60
    # сброс после полуночи
    sec, until = limit_pause("limit · resets 1am (Europe/Moscow)", datetime(2026, 12, 7, 23, 0, tzinfo=msk))
    assert until == "01:00" and 2 * 3600 <= sec <= 2 * 3600 + 120
    # время сброса только что прошло: не ждать сутки
    sec, _ = limit_pause(text, datetime(2026, 12, 7, 15, 11, tzinfo=msk))
    assert sec <= 10 * 60
    sec, _ = limit_pause("resets 11:55pm (Europe/Moscow)", datetime(2026, 12, 8, 0, 5, tzinfo=msk))
    assert sec <= 10 * 60
    # недельный лимит, до сброса меньше суток: дату CLI не пишет, ждём сброса, а не проверяем каждые 5 минут
    sec, until = limit_pause("weekly limit · resets 9am (Europe/Moscow)", datetime(2026, 12, 7, 19, 0, tzinfo=msk))
    assert until == "09:00" and 14 * 3600 <= sec <= 14 * 3600 + 120
    # недельный лимит или незнакомый текст: проверять раз в полчаса
    for other in ("weekly limit · resets Dec 15, 9am (Europe/Moscow)", "limit", "resets 3pm (Нет/Зоны)"):
        assert limit_pause(other, datetime(2026, 12, 7, 15, 0, tzinfo=msk)) == (30 * 60, None)


async def test_server_client_forgets_limit_and_passes_only_its_env(fake_claude, tmp_path, monkeypatch):
    # Сервис живёт неделями: после сброса лимита тот же клиент должен работать. Ключи сервиса в CLI не идут.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    client, calls, set_reply = fake_claude
    server = ClaudeCodeClient(binary=client.binary, sticky_limit=False, env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path)
    ask = dict(model="m", system="s", messages=[{"role": "user", "content": "x"}], output_format=Triage)
    set_reply(result(is_error=True, result="You've hit your 5-hour limit · resets 3:10pm (Europe/Moscow)"))
    with pytest.raises(ClaudeCodeLimitError):
        await server.messages.parse(**ask)
    set_reply(result({"relevant": False, "reason": "ok", "role_family": "designer"}))
    assert (await server.messages.parse(**ask)).parsed_output is not None
    assert [c["env_key"] for c in calls()] == [None, None]


class FakeProc:
    returncode = None

    def __init__(self, seconds):
        self.seconds, self.killed = seconds, False

    async def communicate(self, data):
        await asyncio.sleep(self.seconds)
        return b"out", b""

    def kill(self):
        self.killed = True

    async def wait(self):
        return -9


async def test_hung_process_is_killed_soon_after_mac_sleep(monkeypatch):
    # 06.12: Mac открыли в 10:56, а `claude -p` ждал ответа по мёртвому соединению, пока Mac не перезагрузили.
    slept = iter([0.0, 0.0] + [7200.0] * 100)
    monkeypatch.setattr(claude_code, "suspended_sec", lambda: next(slept))
    monkeypatch.setattr(claude_code, "TICK_SEC", 0.01)
    proc = FakeProc(30)
    with pytest.raises(ClaudeCodeSleepError):
        await communicate(proc, b"", timeout=60, after_sleep=0.05)
    assert proc.killed


async def test_process_that_survived_sleep_returns_result(monkeypatch):
    slept = iter([0.0] + [7200.0] * 100)
    monkeypatch.setattr(claude_code, "suspended_sec", lambda: next(slept))
    monkeypatch.setattr(claude_code, "TICK_SEC", 0.01)
    proc = FakeProc(0.05)
    assert await communicate(proc, b"", timeout=60, after_sleep=5) == (b"out", b"")
    assert not proc.killed


async def test_timeout_without_sleep_is_plain_timeout(monkeypatch):
    monkeypatch.setattr(claude_code, "suspended_sec", lambda: 0.0)
    monkeypatch.setattr(claude_code, "TICK_SEC", 0.01)
    proc = FakeProc(30)
    with pytest.raises(TimeoutError):
        await communicate(proc, b"", timeout=0.05, after_sleep=0.01)
    assert proc.killed
