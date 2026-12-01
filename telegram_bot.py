"""Telegram (aiogram v3): сповіщення та команди /stats /status /pause /resume. Відповідає лише на TG_CHAT_ID."""
from __future__ import annotations

import logging
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import Config
from reporting import build_csv, build_report

log = logging.getLogger("telegram")


def get_main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊 Статус", callback_data="cmd_status"),
            InlineKeyboardButton(text="📈 Звіт", callback_data="cmd_report"),
        ],
        [
            InlineKeyboardButton(text="📥 Експорт CSV", callback_data="cmd_export"),
            InlineKeyboardButton(text="⏸ Пауза", callback_data="cmd_pause"),
        ],
        [InlineKeyboardButton(text="▶️ Продовжити", callback_data="cmd_resume")],
    ])


class Notifier:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.bot = Bot(token=cfg.tg_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        self.dp = Dispatcher()
        self.router = Router()
        self.router.message.filter(F.chat.id == cfg.tg_chat_id)
        self.dp.include_router(self.router)
        self.engines = []
        self.risk = None
        self._throttle: dict[str, float] = {}
        self._register()

    def bind(self, engines: list, risk) -> None:
        self.engines, self.risk = engines, risk

    async def send(self, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        try:
            await self.bot.send_message(
                self.cfg.tg_chat_id,
                text,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except Exception as e:  # noqa: BLE001  (збій ТГ не повинен валити торгову логіку)
            log.error("Не вдалось надіслати в Telegram: %s", e)

    async def send_throttled(self, key: str, text: str, every_sec: int = 600) -> None:
        if time.time() - self._throttle.get(key, 0) >= every_sec:
            self._throttle[key] = time.time()
            await self.send(text)

    def _register(self) -> None:
        r = self.router

        async def _show_stats(m: Message) -> None:
            reports = [await engine.report_text() for engine in self.engines]
            await m.answer("\n\n".join(reports))

        async def _show_report(m: Message) -> None:
            try:
                engine = self.engines[0]
                equity = await engine.ex.get_equity()
                await m.answer(await build_report(engine.db, self.cfg, equity))
            except Exception as e:  # noqa: BLE001
                log.exception("/report")
                await m.answer(f"Помилка формування звіту: <code>{str(e)[:300]}</code>")

        async def _export(m: Message) -> None:
            try:
                trades = await self.engines[0].db.all_trades()
                if not trades:
                    await m.answer("Угод ще немає.")
                    return
                data, name = build_csv(trades)
                await m.answer_document(BufferedInputFile(data, filename=name), caption=f"Експорт: {len(trades)} угод")
            except Exception as e:  # noqa: BLE001
                log.exception("/export")
                await m.answer(f"Помилка експорту: <code>{str(e)[:300]}</code>")

        async def _show_status(m: Message) -> None:
            statuses = [await engine.status_text() for engine in self.engines]
            await m.answer("\n\n".join(statuses), reply_markup=get_main_keyboard())

        async def _pause(m: Message) -> None:
            await self.risk.set_paused(True)
            await m.answer("⏸ Пауза: нові входи вимкнено. Відкрита позиція супроводжується далі (стоп/трейлінг/виходи активні).")

        async def _resume(m: Message, arg: str = "") -> None:
            await self.risk.set_paused(False)
            if arg == "dd":
                eq = await self.engines[0].ex.get_equity()
                await self.risk.resume_drawdown(eq)
                await m.answer(f"▶️ Відновлено, зупинку за просадкою знято. Нова база піку = {eq:.2f} USDT.")
            elif self.risk.state.get("halt_drawdown"):
                await m.answer("▶️ Пауза знята, але діє зупинка за просадкою. Після перегляду стратегії: <code>/resume dd</code>")
            else:
                await m.answer("▶️ Торгівлю відновлено (денний/тижневий ліміти діють автоматично).")

        @r.message(Command("start", "menu"))
        async def _menu(m: Message) -> None:
            await m.answer("Вітаю! Обери дію:", reply_markup=get_main_keyboard())

        @r.message(Command("help"))
        async def _help(m: Message) -> None:
            await m.answer("Команди:\n/status — стан бота\n/stats — повна статистика\n"
                           "/pause — зупинити нові входи\n/resume — відновити (після просадки: <code>/resume dd</code>)")

        @r.message(Command("stats"))
        async def _stats(m: Message) -> None:
            await _show_stats(m)

        @r.message(Command("report"))
        async def _report(m: Message) -> None:
            await _show_report(m)

        @r.message(Command("export"))
        async def _export_command(m: Message) -> None:
            await _export(m)

        @r.message(Command("status"))
        async def _status(m: Message) -> None:
            await _show_status(m)

        @r.message(Command("pause"))
        async def _pause_command(m: Message) -> None:
            await _pause(m)

        @r.message(Command("resume"))
        async def _resume_command(m: Message, command: CommandObject) -> None:
            arg = (command.args or "").strip().lower()
            await _resume(m, arg)

        @r.callback_query()
        async def _callback(callback: CallbackQuery) -> None:
            await callback.answer()
            if not isinstance(callback.message, Message) or callback.message.chat.id != self.cfg.tg_chat_id:
                return

            handlers = {
                "cmd_status": _show_status,
                "cmd_report": _show_report,
                "cmd_export": _export,
                "cmd_pause": _pause,
                "cmd_resume": _resume,
            }
            handler = handlers.get(callback.data or "")
            if handler is not None:
                await handler(callback.message)

    async def start_polling(self) -> None:
        await self.bot.delete_webhook(drop_pending_updates=True)
        await self.dp.start_polling(self.bot, handle_signals=False, close_bot_session=False)

    async def close(self) -> None:
        try:
            await self.dp.stop_polling()
        except Exception:  # noqa: BLE001
            pass
        await self.bot.session.close()