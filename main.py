"""Точка входу: ініціалізація, фонові задачі, graceful shutdown."""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
from logging.handlers import RotatingFileHandler

from calendar_fetcher import CalendarService
from config import Config, load_config
from database import Database
from engine import TradingEngine
from exchange import BybitClient
from risk_manager import RiskManager
from telegram_bot import Notifier

log = logging.getLogger("main")


def setup_logging(cfg: Config) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]  # Railway збирає stdout
    if cfg.log_file:
        handlers.append(RotatingFileHandler(cfg.log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO), handlers=handlers,
                        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


async def report_loop(cfg: Config, engine: TradingEngine, notify, stop: asyncio.Event) -> None:
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=cfg.report_interval_hours * 3600)
            return
        except asyncio.TimeoutError:
            pass
        try:
            await notify(await engine.report_text())
        except Exception:  # noqa: BLE001
            log.exception("Помилка періодичного звіту")


async def main() -> None:
    cfg = load_config()
    setup_logging(cfg)
    log.info("Запуск бота: %s, Bybit DEMO, TZ=%s", cfg.symbol, cfg.timezone)

    db = Database(cfg.database_url)
    await db.connect()
    await db.init_schema()

    notifier = Notifier(cfg)
    ex = BybitClient(cfg, on_failure=lambda m: notifier.send_throttled("bybit_fail", m, 600))
    calendar = CalendarService(cfg, db)
    risk = RiskManager(cfg, db)
    await risk.load()
    engine = TradingEngine(cfg, db, ex, risk, calendar, notifier.send)
    notifier.bind(engine, risk)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: stop.set())

    try:
        await engine.startup()
        await calendar.refresh()  # перше завантаження до старту торгового циклу
    except Exception as e:  # noqa: BLE001
        log.exception("Збій старту")
        await notifier.send(f"🚨 Збій старту бота: <code>{str(e)[:500]}</code>")
        await notifier.close()
        await db.close()
        raise

    await notifier.send(f"🚀 Бот запущено: <b>{cfg.symbol}</b> (Bybit DEMO). Ризик (RISK_TIERS): {risk.last_status.current_risk * 100:.1f}% на угоду.\n"
                        "Команди: /status /stats /pause /resume")

    tasks = [
        asyncio.create_task(engine.run_loop(stop), name="engine"),
        asyncio.create_task(calendar.run_loop(stop), name="calendar"),
        asyncio.create_task(report_loop(cfg, engine, notifier.send, stop), name="report"),
        asyncio.create_task(notifier.start_polling(), name="telegram"),
    ]
    await stop.wait()
    log.info("Отримано сигнал зупинки — graceful shutdown…")

    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await notifier.send("🛑 Бот зупинено. Відкрита позиція (якщо є) лишається на біржі зі стопом.")
    await notifier.close()
    await db.close()
    log.info("Зупинено коректно")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass