"""Точка входа сервиса: HTTP для вебхуков Hirify + Telegram-бот + воркер + опрос фильтров.

Запуск: uv run python -m jobagent.main
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path

import anthropic
import uvicorn
from aiogram import Bot
from fastapi import FastAPI

from .audit import audit_forever
from .bot import Notifier, make_bot, make_dispatcher, publish_commands
from .claude_code import ClaudeCodeClient, ClaudeCodeError
from .config import AGENT_DIR, Settings
from .db import Database
from .facts import FactFileError
from .warm import keep_warm_forever
from .health import config_summary, load_evaluated_models, unevaluated_models, watchdog_forever
from .chrome import chrome_router
from .facancy import FacancyClient, poll_forever
from .hirify import HirifyClient
from .hiring import HiringSearch
from .hiring_bot import HiringRunner
from .ingest import reconcile_forever, webhook_router
from .llm import canonical_model, make_client
from .package import PackageBuilder
from .package_bot import PackageRunner
from .package_store import PackageStore
from .pdf import Contacts
from .pipeline import Pipeline
from .research import LinkedInResearch
from .scoring import Scorer

log = logging.getLogger("jobagent")

# Коммит, который выложил deploy.sh. По /healthz видно, что работает на сервере.
VERSION_FILE = AGENT_DIR / "VERSION"
# Известные RU-метки компаний (шорт-лист, прошлые проверки). Решения владельца не перезаписывают.
KNOWN_COMPANIES_FILE = AGENT_DIR / "known_companies.json"


def load_known_companies(path: Path = KNOWN_COMPANIES_FILE) -> list[dict[str, str]]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def read_version() -> str:
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip() or "unknown"
    except FileNotFoundError:
        return "unknown"


def make_package_builder(settings: Settings, client: anthropic.AsyncAnthropic | None = None) -> PackageBuilder | None:
    """Сборщик пакетов отклика, если заданы контакты кандидата для резюме и письма; иначе None.

    Общий для сервиса и команд `cli package` / `cli package-eval`.
    """
    if not (settings.candidate_email and settings.candidate_linkedin):
        log.warning("Пакеты отклика выключены: не заданы CANDIDATE_EMAIL и CANDIDATE_LINKEDIN")
        return None
    contacts = Contacts(
        email=settings.candidate_email,
        linkedin=settings.candidate_linkedin,
        telegram=settings.candidate_telegram,
        location_line="",  # строку места и языков подставляет сборщик по языку пакета
    )
    return PackageBuilder(
        settings.knowledge_dir,
        settings.scoring_model,
        settings.package_model,
        settings.package_check_model,
        contacts,
        client=client or make_client(settings.openrouter_api_key),
    )


def make_subscription_client(settings: Settings) -> ClaudeCodeClient | None:
    """Клиент моделей по подписке Claude для сборки пакетов; None — токена нет, работаем через API.

    Процессу `claude` достаётся своё окружение: ключи сервиса (API, Telegram, Hirify) туда не идут.
    Его папка рядом с базой: systemd разрешает запись только туда. Обновления CLI выключены: версия
    на сервере меняется вручную."""
    if not settings.claude_oauth_token:
        return None
    home = settings.db_path.parent / "claude"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home),
        "CLAUDE_CODE_OAUTH_TOKEN": settings.claude_oauth_token,
        "TZ": "Europe/Moscow",  # время сброса лимита в сообщениях бота — по часам владельца
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    return ClaudeCodeClient(sticky_limit=False, env=env, cwd=home)


def make_package_runner(settings: Settings, bot: Bot | None, db: Database) -> PackageRunner | None:
    """Сборка пакетов по кнопке в боте; None — кнопки нет.

    Ошибка разметки файла опыта или нет файла шаблона резюме выключает только пакеты: отбор
    вакансий работает дальше.
    В журнал идёт только класс ошибки, в её тексте цитата из файла опыта. Команды `cli package`
    её не ловят: в консоли нужен полный текст, чтобы найти место в файле.
    """
    try:
        subscription = make_subscription_client(settings)
        if subscription:
            # `claude -p` знает модели по именам Anthropic, а не OpenRouter.
            settings = replace(
                settings,
                scoring_model=canonical_model(settings.scoring_model),
                package_model=canonical_model(settings.package_model),
                package_check_model=canonical_model(settings.package_check_model),
            )
        builder = make_package_builder(settings, subscription)
    except ClaudeCodeError as err:
        # ERROR, а не WARNING: deploy.sh остановит такую выкладку. Молча уйти на платный API нельзя.
        log.error("Пакеты отклика выключены: %s", err)
        return None
    except FactFileError as err:
        log.warning("Пакеты отклика выключены: ошибка разметки файла опыта (%s)", type(err).__name__)
        return None
    except OSError as err:
        log.warning("Пакеты отклика выключены: не прочитан файл знаний (%s)", type(err).__name__)
        return None
    if builder is None:
        return None
    store = PackageStore(db, settings.packages_dir, builder.fb, builder.contacts)
    return PackageRunner(
        bot, db, store, builder, settings.telegram_owner_id, subscription=subscription is not None
    )


def make_hiring_runner(
    settings: Settings, bot: Bot | None, db: Database, client: anthropic.AsyncAnthropic
) -> HiringRunner | None:
    """Поиск нанимающего менеджера в LinkedIn по кнопке; None — нет ключа ScrapeCreators, кнопки тоже нет."""
    if not settings.scrapecreators_api_key:
        return None
    return HiringRunner(
        bot, db, settings.telegram_owner_id,
        # Свой клиент на каждый поиск: он считает кредиты, а оценка вакансий в это время тратит свои.
        lambda v: HiringSearch(
            v, LinkedInResearch(settings.scrapecreators_api_key), client, settings.triage_model
        ),
    )


def create_app(settings: Settings) -> FastAPI:
    settings.require(
        "hirify_api_key", "hirify_webhook_secret", "telegram_bot_token", "telegram_owner_id"
    )
    db = Database(settings.db_path)
    hirify = HirifyClient(settings.hirify_api_key)
    facancy_client = FacancyClient() if settings.facancy else None
    bot = make_bot(settings.telegram_bot_token)
    package_runner = make_package_runner(settings, bot, db)
    chrome = bool(settings.chrome_worker_token)
    claude = make_client(settings.openrouter_api_key)
    hiring_runner = make_hiring_runner(settings, bot, db, claude)
    notifier = Notifier(
        bot, settings.telegram_owner_id, package_button=package_runner is not None, chrome_button=chrome,
        hiring_button=hiring_runner is not None,
    )
    scorer = Scorer(
        settings.knowledge_dir,
        settings.triage_model,
        settings.scoring_model,
        settings.scoring_effort,
        client=claude,
        server_fallback=not settings.openrouter_api_key,
    )
    research = LinkedInResearch(settings.scrapecreators_api_key) if settings.scrapecreators_api_key else None
    pipeline = Pipeline(
        db,
        hirify,
        scorer,
        notifier,
        settings.min_score,
        settings.max_age_days,
        research,
        prefilter=settings.prefilter,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.connect()
        await db.seed_companies(load_known_companies())
        lost = await db.building_packages() if package_runner is None else []
        if package_runner is None:  # собирать некому
            for row in lost:
                await db.set_package(row["slug"], row["version"], status="failed")
                await db.log_event("package_failed", row["slug"], version=row["version"], code="restart")
        elif resumed := await package_runner.resume():
            log.info("Сборок пакетов продолжено после перезапуска: %d", resumed)
        dp = make_dispatcher(db, hirify, settings.telegram_owner_id, package_runner, chrome_button=chrome,
                             hiring_runner=hiring_runner)
        tasks = [
            asyncio.create_task(pipeline.run_forever(), name="pipeline"),
            asyncio.create_task(
                reconcile_forever(
                    db,
                    hirify,
                    settings.feed_ids,
                    settings.reconcile_pages,
                    settings.reconcile_per_page,
                    settings.reconcile_hours,
                    pipeline.wake.set,
                ),
                name="reconcile",
            ),
            asyncio.create_task(dp.start_polling(bot, handle_signals=False), name="bot"),
            asyncio.create_task(publish_commands(bot, chrome), name="bot_commands"),
            asyncio.create_task(watchdog_forever(db, notifier), name="watchdog"),
            asyncio.create_task(keep_warm_forever(scorer, db), name="keep_warm"),
            asyncio.create_task(audit_forever(db, bot, settings.telegram_owner_id), name="audit"),
        ]
        if facancy_client:
            tasks.append(
                asyncio.create_task(
                    poll_forever(
                        db,
                        facancy_client,
                        settings.facancy_hours,
                        settings.facancy_max_pages,
                        settings.facancy_first_days,
                        pipeline.wake.set,
                        notifier.alert,
                    ),
                    name="facancy",
                )
            )
        log.info("Сервис запущен")
        summary = config_summary(settings, version, unevaluated_models(settings, load_evaluated_models()),
                                 packages=package_runner is not None)
        if lost:
            summary += f"\nПрерванных сборок резюме и писем: {len(lost)}. Когда сборка заработает, нажмите кнопку ещё раз."
        log.info(summary.replace("\n", " | "))
        await notifier.info(summary)
        try:
            yield
        finally:
            # Сборки пакетов тоже: оборванная останется building, её продолжит следующий старт.
            tasks += list(package_runner.tasks) if package_runner else []
            tasks += list(hiring_runner.tasks) if hiring_runner else []
            for t in tasks:
                t.cancel()
            for t in tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await t
            await bot.session.close()
            await hirify.aclose()
            if facancy_client:
                await facancy_client.aclose()
            if research:
                await research.aclose()
            await db.close()

    version = read_version()
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    if chrome:
        app.include_router(chrome_router(db, settings.chrome_worker_token, notifier.chrome_result, notifier.info))
    app.include_router(
        webhook_router(db, settings.hirify_webhook_secret, settings.webhook_tolerance_sec, pipeline.wake.set)
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, bool | str]:
        return {"ok": True, "version": version}

    return app


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # На DEBUG aiosqlite пишет параметры SQL-запросов, а в них текст вакансии, резюме и письма.
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    # На INFO httpx пишет адреса запросов, а в запросах к ScrapeCreators ссылки на профили людей.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main() -> None:
    configure_logging()
    settings = Settings.from_env()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
