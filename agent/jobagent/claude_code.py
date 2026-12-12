"""Запросы к моделям через Claude Code (`claude -p`): по подписке, а не за счёт ключа API.

Повторяет ту часть AsyncAnthropic, которой пользуется Scorer: messages.parse и
beta.messages.parse. Каждый вызов — отдельный процесс `claude -p` со своим system prompt,
без инструментов, настроек и MCP; ответ приходит по той же JSON-схеме, что и через API.

Где работает: локальные проверки промптов, сборка резюме и писем на сервере (вход по токену
`claude setup-token` в CLAUDE_CODE_OAUTH_TOKEN), воркер Chrome на Mac. Отсев и оценка вакансий на
сервере идут через API.
Отличия от API: кешем промпта управляет Claude Code, `max_tokens` и fallbacks не передаются.
Сравнивать прогоны между собой стоит внутри одного бэкенда.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import time
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from anthropic import transform_schema
from pydantic import BaseModel

# Секреты в окружение `claude -p` не идут: с ключом API он спишет кредиты, остальные (их кладёт в
# окружение agent/.env) ему не нужны, а на Mac он читает чужие страницы. Своему токену подписки можно.
_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)$")
SUBSCRIPTION_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
TIMEOUT_SEC = 600
LOGIN_HINT = "Войдите в Claude Code по подписке: в терминале `claude auth login`, затем повторите прогон."


class ClaudeCodeError(RuntimeError):
    pass


class ClaudeCodeLimitError(ClaudeCodeError):
    """Лимит подписки или вход: следующие запросы прогона тоже не пройдут."""


class ClaudeCodeLoginError(ClaudeCodeLimitError):
    """Claude Code не вошёл в подписку: само не пройдёт, нужен вход или новый токен."""


class ClaudeCodeSleepError(ClaudeCodeError):
    """Mac спал во время запроса, и ответ так и не пришёл: запрос можно повторить."""


class ClaudeCodeBusyError(ClaudeCodeError):
    """Claude перегружен или придерживает запросы. Это не лимит подписки: пройдёт за минуты."""


class ClaudeCodeKilledError(ClaudeCodeError):
    """Процесс остановили сигналом. systemd при остановке сервиса гасит и его, и `claude` разом."""


def system_text(system: Any) -> str:
    if isinstance(system, str):
        return system
    return "\n\n".join(block["text"] for block in system)


def user_text(messages: list[dict[str, Any]]) -> str:
    if len(messages) != 1 or messages[0].get("role") != "user":
        raise ValueError("ClaudeCodeClient принимает ровно одно сообщение пользователя")
    content = messages[0]["content"]
    if isinstance(content, str):
        return content
    return "\n\n".join(block["text"] for block in content if block.get("type") == "text")


def child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k == SUBSCRIPTION_TOKEN or not _SECRET_ENV.search(k)}


# «out of usage credits»: кончился и Extra usage. Проверяется после _BUSY: «not your usage limit».
_LIMIT = re.compile(r"(hit|reached) your .{0,30}limit|usage limit|out of (extra )?usage", re.IGNORECASE)
_BUSY = re.compile(r"not your usage limit|temporarily limiting|\brate limit|overloaded", re.IGNORECASE)
_LOGIN = re.compile(r"authenticat|log ?in\b|oauth token|bearer token", re.IGNORECASE)


# «resets 3:10pm (Europe/Moscow)». У недельного лимита перед временем дата: такой текст не разбираем.
_RESET = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*\(([^)]+)\)", re.IGNORECASE)
LIMIT_RETRY_SEC = 30 * 60


def limit_pause(text: str, now: datetime | None = None) -> tuple[int, str | None]:
    """Сколько секунд ждать сброса лимита и его время «15:10» из текста ошибки.

    Время не разобрать (недельный лимит, другой текст) — проверять раз в LIMIT_RETRY_SEC, время None."""
    m = _RESET.search(text)
    if m is None:
        return LIMIT_RETRY_SEC, None
    try:
        zone = ZoneInfo(m[4].strip())
        now = (now or datetime.now(zone)).astimezone(zone)
        hour = int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0)
        reset = now.replace(hour=hour, minute=int(m[2] or 0), second=0, microsecond=0)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return LIMIT_RETRY_SEC, None
    label = f"{reset:%H:%M}"
    day = timedelta(days=1)
    passed = (now - reset) % day  # в тексте только время: ближайший такой час назад или вперёд
    if passed < timedelta(hours=1):  # сброс только что был, а ответ ещё старый
        return 5 * 60, label
    return int((day - passed).total_seconds()) + 60, label


# --- сон Mac ---

SLEEP_GAP_SEC = 60  # короче — не сон, а подстройка часов
TICK_SEC = 10
KILL_WAIT_SEC = 5


def suspended_sec() -> float:
    """Сколько машина проспала с загрузки плюс постоянный сдвиг: настенные часы идут и во сне, а
    monotonic на macOS стоит. Важна только разница двух значений."""
    return time.time() - time.monotonic()


async def communicate(
    proc: Any, data: bytes, timeout: float, after_sleep: float | None = None
) -> tuple[bytes, bytes]:
    """proc.communicate с таймаутом. Если машина за это время спала, соединение `claude -p` скорее всего
    мертво, и ждать полный таймаут нет смысла: через after_sleep секунд бодрствования процесс
    снимается с ClaudeCodeSleepError. after_sleep=None — сон не проверяется."""
    task = asyncio.ensure_future(proc.communicate(data))
    deadline = time.monotonic() + timeout
    seen, slept = suspended_sec(), False
    try:
        while True:
            left = deadline - time.monotonic()
            done, _ = await asyncio.wait({task}, timeout=max(0.0, min(TICK_SEC, left)))
            if done:
                return task.result()
            if after_sleep is not None and (now := suspended_sec()) - seen > SLEEP_GAP_SEC:
                seen, slept = now, True
                deadline = min(deadline, time.monotonic() + after_sleep)
            if time.monotonic() >= deadline:
                if slept:
                    raise ClaudeCodeSleepError("Mac спал во время работы, ответ Claude не пришёл")
                raise TimeoutError
    finally:
        if not task.done():
            # Процесс мог выйти сам, а его потомок держит stdout: тогда kill не находит процесса, а wait
            # не возвращается. Ждать его вечно нельзя: за этим запросом стоит вся очередь.
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), KILL_WAIT_SEC)
            task.cancel()
            if transport := getattr(proc, "_transport", None):
                transport.close()  # иначе каналы, которые держит потомок, остались бы открытыми


def build_command(binary: str, model: str, system: str, schema: dict[str, Any], effort: str | None) -> list[str]:
    cmd = [
        binary, "-p",
        "--model", model,
        "--system-prompt", system,
        "--json-schema", json.dumps(schema, ensure_ascii=False),
        "--output-format", "json",
        # Без инструментов, сохранения сессии, пользовательских настроек и MCP: только ответ модели.
        "--tools", "",
        "--no-session-persistence",
        "--setting-sources", "",
        "--strict-mcp-config",
    ]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def load_result(raw: str) -> dict[str, Any]:
    """JSON-ответ `claude -p --output-format json`; ошибки входа и лимита — ClaudeCodeLimitError."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ClaudeCodeError(f"claude -p вернул не JSON: {raw[:300]}") from e
    if data.get("is_error"):
        text = str(data.get("result") or data.get("terminal_reason") or "ошибка без текста")
        if _BUSY.search(text):
            raise ClaudeCodeBusyError(text[:500])
        if _LIMIT.search(text):
            raise ClaudeCodeLimitError(text[:500])
        if _LOGIN.search(text):
            raise ClaudeCodeLoginError(f"{text[:300]}. {LOGIN_HINT}")
        raise ClaudeCodeError(text[:500])
    return data


def usage_of(data: dict[str, Any]) -> SimpleNamespace:
    u = data.get("usage") or {}
    return SimpleNamespace(
        input_tokens=u.get("input_tokens") or 0,
        output_tokens=u.get("output_tokens") or 0,
        cache_read_input_tokens=u.get("cache_read_input_tokens") or 0,
        cache_creation_input_tokens=u.get("cache_creation_input_tokens") or 0,
    )


def model_of(data: dict[str, Any], model: str) -> str:
    used = list((data.get("modelUsage") or {}).keys())
    return used[0] if len(used) == 1 else model


def create_result(raw: str, model: str) -> SimpleNamespace:
    """Ответ в форме messages.create: структурированный JSON одним текстовым блоком."""
    data = load_result(raw)
    structured = data.get("structured_output")
    content = [SimpleNamespace(type="text", text=json.dumps(structured, ensure_ascii=False))] if structured is not None else []
    return SimpleNamespace(
        content=content,
        stop_reason="end_turn" if structured is not None else (data.get("stop_reason") or "refusal"),
        usage=usage_of(data),
        model=model_of(data, model),
    )


def parse_result(raw: str, model: str, output_format: type[BaseModel]) -> SimpleNamespace:
    data = load_result(raw)
    u = data.get("usage") or {}
    usage = SimpleNamespace(
        input_tokens=u.get("input_tokens") or 0,
        output_tokens=u.get("output_tokens") or 0,
        cache_read_input_tokens=u.get("cache_read_input_tokens") or 0,
        cache_creation_input_tokens=u.get("cache_creation_input_tokens") or 0,
    )
    structured = data.get("structured_output")
    parsed = output_format.model_validate(structured) if structured is not None else None
    used = list((data.get("modelUsage") or {}).keys())
    return SimpleNamespace(
        parsed_output=parsed,
        stop_reason="end_turn" if parsed is not None else data.get("stop_reason"),
        usage=usage,
        model=used[0] if len(used) == 1 else model,
    )


class _Messages:
    def __init__(self, client: ClaudeCodeClient):
        self._client = client

    async def parse(
        self,
        *,
        model: str,
        system: Any,
        messages: list[dict[str, Any]],
        output_format: type[BaseModel],
        output_config: dict[str, Any] | None = None,
        **_ignored: Any,  # max_tokens, betas, fallbacks: в `claude -p` их не передать
    ) -> SimpleNamespace:
        effort = (output_config or {}).get("effort")
        return await self._client.run(model, system_text(system), user_text(messages), output_format, effort)

    async def create(
        self,
        *,
        model: str,
        system: Any,
        messages: list[dict[str, Any]],
        output_config: dict[str, Any],
        **_ignored: Any,
    ) -> SimpleNamespace:
        """Как messages.create со схемой в output_config.format: так зовёт модели сборщик пакета."""
        schema = (output_config.get("format") or {}).get("schema")
        if not schema:
            raise ValueError("ClaudeCodeClient.create работает только со схемой ответа")
        raw = await self._client.exec(
            build_command(self._client.binary, model, system_text(system), schema, output_config.get("effort")),
            user_text(messages),
        )
        return create_result(raw, model)


class ClaudeCodeClient:
    """Подставляется вместо anthropic.AsyncAnthropic в Scorer(client=...) и PackageBuilder(client=...).

    sticky_limit — после лимита или ошибки входа остальные запросы не запускаются: так нужно прогону
    eval. Сервису, который живёт неделями и ждёт сброса лимита, нужен False.
    env, cwd — окружение и рабочая папка процесса; без env берётся своё без ключей API.
    after_sleep — см. communicate: для Mac, который может уснуть посреди запроса."""

    def __init__(
        self,
        binary: str | None = None,
        timeout: float = TIMEOUT_SEC,
        *,
        sticky_limit: bool = True,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        after_sleep: float | None = None,
    ):
        found = binary or shutil.which("claude")
        if not found:
            raise ClaudeCodeError("Не найден `claude` (Claude Code CLI) в PATH")
        self.binary = found
        self.timeout = timeout
        self.sticky_limit = sticky_limit
        self.env = env
        self.cwd = cwd
        self.after_sleep = after_sleep
        self.messages = _Messages(self)
        self.beta = SimpleNamespace(messages=self.messages)
        self.stopped: ClaudeCodeLimitError | None = None

    async def run(
        self, model: str, system: str, prompt: str, output_format: type[BaseModel], effort: str | None
    ) -> SimpleNamespace:
        raw = await self.exec(build_command(self.binary, model, system, transform_schema(output_format), effort), prompt)
        return parse_result(raw, model, output_format)

    async def exec(self, cmd: list[str], prompt: str) -> str:
        """Запускает `claude -p`, отдаёт промпт на stdin, возвращает stdout."""
        if self.stopped:
            raise self.stopped
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_env() if self.env is None else self.env,
            cwd=self.cwd,
        )
        try:
            out, err = await communicate(proc, prompt.encode("utf-8"), self.timeout, self.after_sleep)
        except TimeoutError:
            raise ClaudeCodeError(f"claude -p не ответил за {self.timeout:.0f} с") from None
        if proc.returncode in (-signal.SIGTERM, 128 + signal.SIGTERM):
            raise ClaudeCodeKilledError("claude -p остановлен сигналом")
        if not out.strip():
            raise ClaudeCodeError(f"claude -p завершился с кодом {proc.returncode}: {err.decode(errors='replace')[:300]}")
        raw = out.decode("utf-8")
        try:
            load_result(raw)
        except ClaudeCodeLimitError as e:
            if self.sticky_limit:
                self.stopped = e
            raise
        except ClaudeCodeError:
            pass  # обычную ошибку разберёт вызывающий
        return raw
