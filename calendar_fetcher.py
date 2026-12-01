"""Автоматичний економічний календар (Forex Factory) з кешем у PostgreSQL та fallback.

Джерело: безкоштовний JSON-фід Forex Factory (faireconomy.media) — той самий тижневий календар,
який скрейпить fx-calendar, але без HTML-парсингу (стабільніше, не ламається від верстки/Cloudflare).
Кеш: оновлення раз на CALENDAR_REFRESH_HOURS, дані зберігаються в таблиці economic_events.
Fallback: при збої беремо останні дані з БД; якщо їх немає/вони застарілі — відкриття позицій БЛОКУЄТЬСЯ.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import aiohttp

from config import Config
from database import Database

log = logging.getLogger("calendar")

FEEDS = [
    ("this_week", "https://nfs.faireconomy.media/ff_calendar_thisweek.json", True),
    ("next_week", "https://nfs.faireconomy.media/ff_calendar_nextweek.json", False),  # необов'язковий
]
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; trend-pullback-bot/1.0)", "Accept": "application/json"}
STATE_KEY_OK = "calendar_last_ok"


def _parse_item(item: dict) -> dict | None:
    try:
        dt = datetime.fromisoformat(str(item["date"]).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return {
            "title": str(item.get("title", "")).strip(),
            "currency": str(item.get("country", "")).strip().upper(),
            "impact": str(item.get("impact", "")).strip().capitalize(),
            "datetime_utc": dt.astimezone(timezone.utc),
        }
    except (KeyError, ValueError, TypeError) as e:
        log.debug("Пропущено некоректний запис календаря: %s (%s)", item, e)
        return None


async def _get_json(session: aiohttp.ClientSession, url: str, attempts: int = 3) -> list:
    last: Exception | None = None
    for i in range(attempts):
        try:
            async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 429:
                    raise RuntimeError("HTTP 429 (rate limit)")
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                data = await r.json(content_type=None)
                if not isinstance(data, list):
                    raise RuntimeError("неочікуваний формат відповіді")
                return data
        except Exception as e:  # noqa: BLE001
            last = e
            await asyncio.sleep(2 ** (i + 1))
    raise RuntimeError(f"{url}: {last}")


async def fetch_economic_events(cfg: Config) -> list[dict]:
    """Повертає події з полями title, currency, impact, datetime_utc; лише High та потрібні валюти."""
    events: list[dict] = []
    async with aiohttp.ClientSession() as session:
        for name, url, required in FEEDS:
            try:
                raw = await _get_json(session, url)
            except Exception as e:  # noqa: BLE001
                if required:
                    raise
                log.info("Необов'язковий фід %s недоступний: %s", name, e)
                continue
            for item in raw:
                ev = _parse_item(item)
                if ev and ev["impact"] == "High" and ev["currency"] in cfg.calendar_currencies:
                    events.append(ev)
    return events


class CalendarService:
    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self._feed_failing = False

    async def refresh(self) -> bool:
        try:
            events = await fetch_economic_events(self.cfg)
        except Exception as e:  # noqa: BLE001
            self._feed_failing = True
            cached = await self.db.count_events()
            last_ok = await self.db.get_state(STATE_KEY_OK)
            if cached > 0 and last_ok:
                log.warning("Фід календаря недоступний (%s). FALLBACK: використовуємо %d збережених подій з БД "
                            "(остання успішна синхронізація: %s)", e, cached, last_ok)
            else:
                log.error("Фід календаря недоступний (%s), а БД порожня — відкриття нових позицій ЗАБЛОКОВАНО", e)
            return False
        self._feed_failing = False
        n = await self.db.upsert_events(events)
        await self.db.purge_old_events()
        await self.db.set_state(STATE_KEY_OK, datetime.now(timezone.utc).isoformat())
        log.info("Календар оновлено: %d High-подій (%s)", n, ",".join(self.cfg.calendar_currencies))
        return True

    async def run_loop(self, stop: asyncio.Event) -> None:
        interval = self.cfg.calendar_refresh_hours * 3600
        while not stop.is_set():
            ok = await self.refresh()
            wait = interval if ok else 600  # при збої пробуємо частіше
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def is_trading_blocked(self, now: datetime | None = None) -> tuple[bool, str]:
        """True, якщо now у вікні [-block_before; +block_after] навколо High-події, або календар недоступний."""
        now = now or datetime.now(timezone.utc)
        last_ok = await self.db.get_state(STATE_KEY_OK)
        if not last_ok:
            return True, "календар жодного разу не завантажувався (БД порожня) — вхід заблоковано"
        if self._feed_failing and await self.db.count_events() == 0:
            return True, "фід календаря недоступний і БД порожня — вхід заблоковано"
        age = now - datetime.fromisoformat(last_ok)
        if age > timedelta(days=self.cfg.calendar_max_stale_days):
            return True, f"дані календаря застарілі ({age.days} дн.) — вхід заблоковано"
        events = await self.db.events_between(
            now - timedelta(minutes=self.cfg.block_after_min),
            now + timedelta(minutes=self.cfg.block_before_min),
        )
        if events:
            e = events[0]
            return True, f"вікно новини: {e['currency']} {e['title']} о {e['event_time_utc']:%Y-%m-%d %H:%M} UTC"
        return False, "ok"