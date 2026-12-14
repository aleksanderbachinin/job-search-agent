"""Воркер очереди: правила → Haiku по карточке → полный текст → Haiku по тексту → Sonnet → карточка в бот."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from dataclasses import asdict
from typing import Protocol

import anthropic

from . import dedup, facancy, rules
from .db import Database, Vacancy, company_key
from .hirify import HirifyClient, HirifyError
from .llm import config_error, out_of_credits, rate_limit_wait
from .research import skip_reason
from .scoring import Scorer, ScoringError

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
IDLE_WAIT_SEC = 60
# Кончился баланс (Anthropic или OpenRouter): вакансия остаётся в очереди, попытка не тратится, проверяем раз в час.
CREDIT_WAIT_SEC = 3600
# Пауза из-за лимита запросов длиннее этой — повод написать в бот (дневной лимит бесплатных моделей).
RATE_LIMIT_ALERT_SEC = 600
# stage вакансии в очереди: отсев пройден, полный текст в detail, осталась только оценка.
# Повтор после 429 или сбоя оценки не тратит заново Haiku, лимит Hirify и кредиты LinkedIn.
STAGE_SCORING = "scoring"
# Владелец в аудите сказал «зря отсеял»: без отсева, оценка и карточка при любой оценке.
STAGE_FORCED = "forced"
# Столько сбоев подряд на разных вакансиях — сбой системы (модель, ключ, Hirify), а не вакансий:
# очередь встаёт на паузу, попытки вакансий не тратятся (инцидент 01.12: 47 вакансий в error).
FAIL_STREAK_PAUSE = 4
# format_priority оценки: офис или гибрид с переездом (с поддержкой, а в ленте ОАЭ и без неё).
RELOCATION = "office_relocation"


class CardSink(Protocol):
    async def send_card(self, v: Vacancy) -> int: ...
    async def alert(self, text: str) -> None: ...


class Research(Protocol):
    credits_used: int

    async def research(self, company: str | None, description: str = "") -> dict | None: ...


class Pipeline:
    def __init__(
        self,
        db: Database,
        hirify: HirifyClient,
        scorer: Scorer,
        sink: CardSink,
        min_score: int,
        max_age_days: int,
        research: Research | None = None,
        prefilter: bool = True,
    ):
        self.db = db
        self.hirify = hirify
        self.scorer = scorer
        self.sink = sink
        self.min_score = min_score
        self.max_age_days = max_age_days
        self.research = research
        self.prefilter = prefilter
        self.wake = asyncio.Event()
        # Причина паузы, о которой уже написали в бот: credits / auth / rate_limit / config / streak.
        self.paused: str | None = None
        # Вакансии, на которых подряд упала обработка; успех обнуляет.
        self.fail_streak: list[str] = []

    async def next_vacancy(self) -> Vacancy | None:
        """Следующая вакансия. Те, на которых только что упала обработка, идут в конец: одна сломанная
        вакансия не держит очередь, а на паузе пробы идут по кругу."""
        recent = list(dict.fromkeys(reversed(self.fail_streak)))
        for n in range(len(recent), 0, -1):
            if v := await self.db.next_queued(exclude=recent[:n]):
                return v
        return await self.db.next_queued()

    async def run_forever(self) -> None:
        while True:
            v = await self.next_vacancy()
            if v is None:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=IDLE_WAIT_SEC)
                except TimeoutError:
                    pass
                continue
            pause = await self.process_safely(v)
            if pause:
                await asyncio.sleep(pause)

    async def process_safely(self, v: Vacancy) -> float:
        """Обрабатывает вакансию. Возвращает паузу в секундах перед следующей (при лимитах)."""
        try:
            await self.process(v)
            self.fail_streak.clear()
            if self.paused:
                was, self.paused = self.paused, None
                await self.sink.alert(
                    "Обработка снова идёт, продолжаю разбирать очередь."
                    if was == "streak"
                    else "Claude API снова отвечает, продолжаю разбирать очередь."
                )
            return 0
        except anthropic.BadRequestError as e:
            if out_of_credits(e):
                return await self._no_credits(v)
            if config_error(e):
                return await self._config_pause(v, e)
            log.exception("Ошибка обработки %s", v.slug)
            return await self._fail(v, e)
        except HirifyError as e:
            if e.is_limit:
                wait = float(e.retry_after or 600)
                log.warning("Лимит Hirify (%s), пауза %.0f с", e.code, wait)
                if wait > 3600:
                    await self.sink.alert(f"Лимит Hirify исчерпан ({e.code}), продолжу через {wait / 3600:.1f} ч")
                return wait
            if e.needs_person:
                await self.sink.alert(f"Hirify требует действия в аккаунте: {e}")
                return 3600
            if e.is_transient:
                log.warning("Hirify временно недоступен (%s), пауза 2 мин", e)
                return 120
            return await self._fail(v, e)
        except anthropic.RateLimitError as e:
            wait = rate_limit_wait(e)
            log.warning("Лимит запросов LLM API, пауза %.0f с: %s", wait, e)
            if wait > RATE_LIMIT_ALERT_SEC:
                await self._pause_alert(
                    "rate_limit", f"Лимит запросов к модели исчерпан, продолжу через {wait / 3600:.1f} ч."
                )
            return wait
        except (anthropic.APIConnectionError, anthropic.InternalServerError, anthropic.OverloadedError) as e:
            log.warning("Claude API недоступен: %s", e)
            return 60
        except anthropic.AuthenticationError as e:
            log.warning("Ключ LLM API не принят, %s остаётся в очереди: %s", v.slug, e)
            await self._pause_alert(
                "auth", "Ключ Claude API (Anthropic или OpenRouter) не принят. Вакансии ждут в очереди, "
                "проверяю раз в час. Проверьте ключ в .env на сервере."
            )
            return CREDIT_WAIT_SEC
        except anthropic.APIStatusError as e:
            # OpenRouter без кредитов отвечает 402: у SDK для него нет отдельного класса.
            if out_of_credits(e):
                return await self._no_credits(v)
            if config_error(e):
                return await self._config_pause(v, e)
            log.exception("Ошибка обработки %s", v.slug)
            return await self._fail(v, e)
        except Exception as e:
            log.exception("Ошибка обработки %s", v.slug)
            return await self._fail(v, e)

    async def _pause_alert(self, reason: str, text: str) -> None:
        """Одно сообщение на паузу: повторы той же причины в бот не идут."""
        if self.paused != reason:
            self.paused = reason
            await self.sink.alert(text)

    async def _no_credits(self, v: Vacancy) -> float:
        log.warning("Кончился баланс LLM API, %s остаётся в очереди", v.slug)
        await self._pause_alert(
            "credits",
            "Кончился баланс Claude API (Anthropic или OpenRouter). Вакансии ждут в очереди, "
            "проверяю раз в час. После пополнения продолжу сам.",
        )
        return CREDIT_WAIT_SEC

    async def _config_pause(self, v: Vacancy, e: anthropic.APIStatusError) -> float:
        log.warning("Модель недоступна или настроена неверно (%s), %s остаётся в очереди: %s", e.status_code, v.slug, e)
        await self._pause_alert(
            "config",
            f"Модель недоступна или настроена неверно ({e.status_code}): {str(e)[:300]}\n"
            "Вакансии ждут в очереди, попытки не тратятся, проверяю раз в час. "
            "Проверьте *_MODEL и ключ OpenRouter в .env на сервере.",
        )
        return CREDIT_WAIT_SEC

    async def _fail(self, v: Vacancy, e: Exception) -> float:
        self.fail_streak.append(v.slug)
        # Пауза — когда падают разные вакансии подряд. Вакансия, упавшая на паузе больше MAX_ATTEMPTS раз
        # (пробы идут по кругу), всё же тратит попытки: иначе сломанная вакансия держит паузу вечно.
        streak = len(set(self.fail_streak)) >= FAIL_STREAK_PAUSE or self.paused == "streak"
        if streak and self.fail_streak.count(v.slug) <= MAX_ATTEMPTS:
            log.warning("Сбой %d раз подряд на разных вакансиях, %s остаётся в очереди", len(self.fail_streak), v.slug)
            await self._pause_alert(
                "streak",
                f"Обработка упала {len(self.fail_streak)} раз подряд на разных вакансиях, похоже на сбой "
                f"системы: {str(e)[:300]}\nОчередь на паузе, попытки не тратятся, проверяю раз в час.",
            )
            return CREDIT_WAIT_SEC
        attempts = v.attempts + 1
        if attempts >= MAX_ATTEMPTS:
            await self.db.update(v.slug, status="error", attempts=attempts, reason=str(e)[:500])
            await self.db.log_event("error", v.slug, error=str(e)[:500])
            await self.sink.alert(f"Не смог обработать «{v.title}» после {attempts} попыток: {e}")
        else:
            await self.db.update(v.slug, attempts=attempts)
        return 5

    async def reject(self, v: Vacancy, stage: str, reason: str) -> None:
        await self.db.update(v.slug, status="rejected", stage=stage, reason=reason)
        await self.db.log_event("rejected", v.slug, stage=stage, reason=reason)
        log.info("rejected [%s] %s: %s", stage, v.title, reason)

    async def company_skipped(self, company: str | None) -> bool:
        return bool(company) and company_key(company) in await self.db.skipped_companies()

    async def duplicate_of(self, v: Vacancy, detail: dict) -> Vacancy | None:
        """Разобранная копия этой вакансии за WINDOW_DAYS: из другого источника (Hirify и Facancy) или
        та же вакансия под другим id Hirify. Две вакансии Facancy не сравниваем: id у неё свой на вакансию."""
        since = (datetime.now(UTC) - timedelta(days=dedup.WINDOW_DAYS)).isoformat(timespec="seconds")
        is_facancy = v.source == facancy.SOURCE
        mine = {**detail, "title": detail.get("title") or v.title}
        for other in await self.db.processed_since(since):
            other_facancy = other.source == facancy.SOURCE
            if other.slug == v.slug or (is_facancy and other_facancy):
                continue
            # Копию отсеяли по снятому правилу (офис, вилка до 250 000): эту разбираем заново.
            if other.status == "rejected" and rules.retired_rejection(other.stage, other.reason):
                continue
            theirs = {**(other.detail or {}), "title": (other.detail or {}).get("title") or other.title}
            if not theirs.get("company"):
                theirs["company"] = other.company
            if is_facancy != other_facancy:
                found = dedup.is_duplicate(*((mine, theirs) if is_facancy else (theirs, mine)))
            else:
                found = dedup.is_repost(mine, theirs)
            if found:
                return other
        return None

    async def _prepare(self, v: Vacancy) -> tuple[dict, str | None] | None:
        """Правила, Haiku по карточке, полный текст, Haiku по тексту, LinkedIn. None — вакансия отсеяна."""
        if reason := rules.check_card(v.card, relocation=rules.format_exempt(v.feeds)):
            stage = "already" if "откликался" in reason or "трекере" in reason else "rules"
            await self.reject(v, stage, reason)
            return None

        triage, usage = await self.scorer.triage(v.card)
        await self.db.log_event("llm", v.slug, step="triage", **asdict(usage))
        if not triage.relevant:
            await self.reject(v, "triage", triage.reason)
            return None

        if v.source == facancy.SOURCE:
            # Facancy отдаёт полный текст сразу со списком, он сохранён при приёме.
            if not v.detail:
                raise ValueError(f"Нет текста вакансии Facancy {v.slug}")
            detail = dict(v.detail)
        else:
            if v.vacancy_id is None:
                raise ValueError(f"Нет vacancy_id для {v.slug}")
            try:
                detail = await self.hirify.read_vacancy(v.vacancy_id)
            except HirifyError as e:
                # Пока вакансия ждала в очереди, её сняли с Hirify: отсев, а не сбой.
                if e.status == 404:
                    await self.reject(v, "gone", "вакансия удалена с Hirify")
                    return None
                raise
        company = detail.get("company")
        await self.db.update(v.slug, detail=detail, company=company)
        if rejection := rules.check_detail(detail, self.max_age_days):
            await self.reject(v, *rejection)
            return None
        # Hirify скрывает компанию после пропуска, но вакансии, уже стоящие в очереди, доходят сюда.
        if await self.company_skipped(company):
            await self.reject(v, "company", f"компания {company} пропущена как неинтересная")
            return None
        # Та же вакансия уже разобрана (из другого источника или под другим id Hirify): вторая карточка не нужна.
        if other := await self.duplicate_of(v, detail):
            where = "Facancy" if other.source == facancy.SOURCE else "Hirify"
            await self.reject(v, "duplicate", f"дубль {other.slug} из {where} ({other.status}): {other.title}")
            return None

        # До LinkedIn и Sonnet: явные стоп-факторы дешевле отсечь Haiku по тексту.
        if self.prefilter:
            pre, usage = await self.scorer.prefilter(detail, v.feeds)
            await self.db.log_event("llm", v.slug, step="prefilter", **asdict(usage))
            if not pre.relevant:
                await self.reject(v, "prefilter", pre.reason)
                return None

        # Метка компании уже известна (владелец, шорт-лист, прошлая проверка): идёт в оценку,
        # кредиты LinkedIn на неё не тратятся.
        if known := await self.db.company_label(company):
            detail["known_company"] = known
        if self.research and known:
            await self.db.log_event("research", v.slug, skipped="метка компании известна")
        elif self.research and (skip := skip_reason(detail)):
            await self.db.log_event("research", v.slug, skipped=skip)
        elif self.research:
            before = self.research.credits_used
            if found := await self.research.research(detail.get("company"), detail.get("description") or ""):
                detail["linkedin_research"] = found
                await self.db.update(v.slug, detail=detail)
            await self.db.log_event(
                "research", v.slug, found=bool(found), credits=self.research.credits_used - before
            )
        await self.db.update(v.slug, detail=detail, stage=STAGE_SCORING)
        return detail, company

    @staticmethod
    def _vetoes(
        stops: list[str], feeds: list[dict], known: dict | None, ru_label: str, format_priority: str = ""
    ) -> list[str]:
        """Стоп-факторы, которые отсеивают. «Иностранная команда» без метки ❌ не отсев (код без
        доказательств), метка ❌ без кода тоже: владелец видит её в карточке. В ленте ОАЭ «из России
        не нанимают» и команда не отсев, в ленте Forward Deployed команда не отсев; метка владельца «RU-компания»
        снимает вето команды. С релокацией (офис или гибрид с переездом) команда тоже не отсев:
        кандидат переезжает сам (10.12: за 02–10.12 так не дошли до бота 4 вакансии с оценкой 4),
        но не для компании, которую владелец сам пометил «Не RU»."""
        owner_foreign = bool(known and known["source"] == "owner" and known["ru_label"] == "foreign")
        if not owner_foreign and (ru_label != "foreign" or format_priority == RELOCATION):
            stops = [s for s in stops if s != "foreign_team"]
        if owner_foreign:
            # Пометку «Не RU» держит код: при релокации модель код foreign_team не ставит.
            stops = [*stops, "foreign_team"]
        exempt = rules.exempt_stops(feeds)
        out = [s for s in dict.fromkeys(stops) if s not in exempt]
        if known and known["source"] == "owner" and known["ru_label"] != "foreign":
            out = [s for s in out if s != "foreign_team"]
        return out

    async def _remember_company(self, company: str | None, detail: dict, ru_label: str) -> None:
        """RU-компания по данным LinkedIn запоминается, если метки ещё нет. «Не RU» не запоминается:
        поиск мог найти другую компанию с тем же именем, а метка навсегда отсеивала бы её вакансии."""
        if company and detail.get("linkedin_research") and ru_label == "confirmed":
            await self.db.set_company(company, ru_label, source="linkedin", override=False)

    async def _prepare_forced(self, v: Vacancy) -> tuple[dict, str | None] | None:
        detail = v.detail
        if not detail:
            if v.vacancy_id is None:
                raise ValueError(f"Нет vacancy_id для {v.slug}")
            try:
                detail = await self.hirify.read_vacancy(v.vacancy_id)
            except HirifyError as e:
                if e.status == 404:
                    await self.reject(v, "gone", "вакансия удалена с Hirify")
                    await self.sink.alert(f"«{v.title}» не оценю: вакансию уже удалили с Hirify.")
                    return None
                raise
        company = detail.get("company")
        if known := await self.db.company_label(company):
            detail["known_company"] = known
        await self.db.update(v.slug, detail=detail, company=company)
        return detail, company

    async def process(self, v: Vacancy) -> None:
        forced = v.stage == STAGE_FORCED
        if forced:
            if (prepared := await self._prepare_forced(v)) is None:
                return
            detail, company = prepared
        elif v.stage == STAGE_SCORING and v.detail:
            detail = v.detail
            company = detail.get("company")
        else:
            prepared = await self._prepare(v)
            if prepared is None:
                return
            detail, company = prepared

        assessment, usage = await self.scorer.assess(detail, v.feeds)
        await self.db.log_event("llm", v.slug, step="scoring", **asdict(usage))
        a = assessment.model_dump()
        await self.db.update(v.slug, assessment=a, score=assessment.score)
        await self._remember_company(company, detail, assessment.ru_label)
        if forced:
            return await self._show(v, assessment.score)
        if stops := self._vetoes(
            assessment.stop_factors, v.feeds, detail.get("known_company"), assessment.ru_label,
            assessment.format_priority,
        ):
            labels = ", ".join(rules.STOP_FACTORS.get(s, s) for s in stops)
            return await self.reject(v, stops[0], f"{assessment.score}/5, стоп-фактор: {labels}. {assessment.verdict}")
        if assessment.score < self.min_score:
            return await self.reject(v, "score", f"{assessment.score}/5: {assessment.verdict}")

        # Ещё раз: пока шла оценка, Александр мог пропустить другую карточку этой компании.
        if await self.company_skipped(company):
            return await self.reject(v, "company", f"компания {company} пропущена как неинтересная")

        await self._show(v, assessment.score)

    async def _show(self, v: Vacancy, score: int) -> None:
        fresh = await self.db.get(v.slug)
        assert fresh is not None
        message_id = await self.sink.send_card(fresh)
        await self.db.update(v.slug, status="shown", stage=None, tg_message_id=message_id)
        await self.db.log_event("shown", v.slug, score=score)
        log.info("shown %s/5 %s", score, v.title)
