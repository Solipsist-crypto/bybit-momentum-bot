"""Торговий рушій: моніторинг позиції, двоетапний вихід, Chandelier-трейлінг, пошук входу, звіти."""
from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from calendar_fetcher import CalendarService
from config import Config
from database import Database
from exchange import BybitClient, BybitError, round_price
from indicators import atr
from risk_manager import RiskManager, RiskStatus, floor_to_step
from stats import compute_stats
from strategy import Regime, Signal, evaluate_regime, evaluate_signal

log = logging.getLogger("engine")
H1_MS, D1_MS = 3_600_000, 86_400_000
esc = html.escape


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}г {sec % 3600 // 60}хв"


class TradingEngine:
    def __init__(self, cfg: Config, symbol: str, db: Database, ex: BybitClient, risk: RiskManager,
                 calendar: CalendarService, notify: Callable[[str], Awaitable[None]]):
        self.cfg, self.db, self.ex, self.risk, self.calendar, self.notify = cfg, db, ex, risk, calendar, notify
        self.symbol = symbol
        self.regime: Optional[Regime] = None
        self._regime_checked_at = 0.0
        self._last_eval_ts = 0
        self._cycle_failures = 0
        self._last_alert: dict[str, float] = {}
        self._last_block_log = ""

    # ------------------------------------------------------------------ життєвий цикл
    async def startup(self) -> None:
        await self.ex.load_instrument()
        await self.ex.set_leverage(self.cfg.leverage)
        equity = await self.ex.get_equity()
        await self.risk.refresh(equity)
        self._last_eval_ts = int(await self.db.get_state(f"last_eval_ts:{self.symbol}", 0) or 0)
        log.info("Старт: equity=%.2f USDT, символ=%s", equity, self.symbol)

    async def run_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.cycle()
                self._cycle_failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self._cycle_failures += 1
                log.exception("Помилка циклу (%d підряд)", self._cycle_failures)
                if self._cycle_failures >= 3:
                    await self._alert("cycle", f"🚨 <b>Критична помилка циклу</b> ({self._cycle_failures} поспіль):\n<code>{esc(str(e))[:500]}</code>")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.cfg.loop_interval_sec)
            except asyncio.TimeoutError:
                pass

    async def _alert(self, key: str, text: str, every_sec: int = 900) -> None:
        now = time.time()
        if now - self._last_alert.get(key, 0) >= every_sec:
            self._last_alert[key] = now
            await self.notify(text)

    # ------------------------------------------------------------------ головний цикл
    async def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        equity = await self.ex.get_equity()
        status = await self.risk.refresh(equity, now)
        trade = await self.db.get_open_trade(self.symbol)
        pos = await self.ex.get_position()

        if trade:
            await self._manage(trade, pos, now)
        elif pos:
            await self._alert("orphan", f"⚠️ На біржі є позиція {esc(pos['side'])} {pos['size']} {self.symbol} без запису в БД. "
                                        "Бот нові угоди не відкриває — закрийте її вручну.", 3600)
        else:
            await self._look_for_entry(now, equity, status)

    # ------------------------------------------------------------------ режим (1D)
    async def _get_regime(self, now: datetime) -> Regime:
        expected = (int(now.timestamp() * 1000) // D1_MS) * D1_MS - D1_MS  # start останньої закритої денної свічки
        if self.regime and self.regime.daily_ts == expected:
            return self.regime
        if self.regime and time.time() - self._regime_checked_at < 300:
            return self.regime  # біржа ще не віддала нову денну свічку — не спамимо запитами
        self._regime_checked_at = time.time()
        daily = self.ex.closed_only(await self.ex.get_klines("D", 1000), D1_MS)
        new = evaluate_regime(daily)
        if not self.regime or new.label() != self.regime.label():
            log.info("Режим 1D: %s %s", new.label(), {k: round(v, 3) if isinstance(v, float) else v for k, v in new.details.items()})
        self.regime = new
        return new

    # ------------------------------------------------------------------ вхід
    def _entry_time_ok(self, now: datetime) -> tuple[bool, str]:
        s, e = self.cfg.session_start_hour, self.cfg.session_end_hour
        if s == 0 and e == 24:
            return True, "ok"
        if not (s <= now.hour < e):
            return False, f"поза торговою сесією {s:02d}:00–{e:02d}:00 UTC"
        if now.hour == s and now.minute == 0:
            return False, "перша хвилина сесії"
        if now >= now.replace(hour=e, minute=0, second=0, microsecond=0) - timedelta(minutes=self.cfg.no_entry_last_minutes):
            return False, f"останні {self.cfg.no_entry_last_minutes} хв сесії"
        return True, "ok"

    def _is_night(self, now: datetime) -> bool:
        s, e = self.cfg.session_start_hour, self.cfg.session_end_hour
        return not (s == 0 and e == 24) and not (s <= now.hour < e)

    async def _look_for_entry(self, now: datetime, equity: float, status: RiskStatus) -> None:
        if not status.can_trade:
            key = "; ".join(status.reasons)
            if key != self._last_block_log:
                log.info("Торгівля недоступна: %s", key)
                self._last_block_log = key
            return
        self._last_block_log = ""

        now_ms = int(now.timestamp() * 1000)
        expected = (now_ms // H1_MS) * H1_MS - H1_MS  # start останньої закритої 1H свічки
        if expected <= self._last_eval_ts:
            return  # цю свічку вже оцінено

        regime = await self._get_regime(now)
        h1 = self.ex.closed_only(await self.ex.get_klines("60", 300), H1_MS)
        if h1.empty or int(h1["start"].iloc[-1]) != expected:
            return  # біржа ще не віддала щойно закриту свічку — спробуємо в наступному циклі
        await self._mark_evaluated(expected)

        if now_ms - (expected + H1_MS) > 10 * 60_000:
            log.info("Свічка %s застаріла (>10 хв після закриття) — пропуск", h1["dt"].iloc[-1])
            return
        side = "Buy" if regime.allow_long else "Sell" if regime.allow_short else None
        if side is None:
            log.info("Режим 1D: торгівля не дозволена (%s)", regime.details)
            return

        sig, why = evaluate_signal(h1, side, self.cfg.vwap_strict)
        if sig is None:
            log.info("Сигналу %s немає: %s", side, why)
            return
        log.info("СИГНАЛ %s: тригер=%s ref=%.2f stop=%.2f ATR=%.2f vwap_ok=%s", side, sig.trigger, sig.ref_price,
                 sig.stop_price, sig.atr_1h, sig.vwap_ok)

        ok, why_time = self._entry_time_ok(now)
        if not ok:
            log.info("Сигнал проігноровано: %s", why_time)
            return
        blocked, why_cal = await self.calendar.is_trading_blocked(now)
        if blocked:
            log.warning("Сигнал проігноровано (календар): %s", why_cal)
            await self.notify(f"📅 Сигнал {side} проігноровано: {esc(why_cal)}")
            return
        await self._execute_entry(sig, equity, status, now)

    async def _mark_evaluated(self, ts: int) -> None:
        self._last_eval_ts = ts
        await self.db.set_state(f"last_eval_ts:{self.symbol}", ts)

    def _tp1_qty(self, total: float) -> float:
        return floor_to_step(total * self.cfg.tp1_fraction, self.ex.instr["qty_step"])

    async def _execute_entry(self, sig: Signal, equity: float, status: RiskStatus, now: datetime) -> None:
        ex, cfg = self.ex, self.cfg
        sgn = 1.0 if sig.side == "Buy" else -1.0
        last = await ex.get_last_price()
        if (last - sig.stop_price) * sgn <= 0:
            log.warning("Ціна %.2f вже за стопом %.2f — пропуск", last, sig.stop_price)
            return
        if abs(last - sig.stop_price) > 1.8 * sig.atr_1h:
            log.info("Після руху ціни стоп став > 1.8×ATR — пропуск")
            return

        # Баланс читається з Bybit безпосередньо перед угодою -> ризик (RISK_TIERS) завжди від ПОТОЧНОГО балансу
        equity = await ex.get_equity()
        status = await self.risk.refresh(equity)
        if not status.can_trade:
            log.info("Торгівля стала недоступною перед входом: %s", "; ".join(status.reasons))
            return

        sizing = self.risk.calculate_position_size(sig.side, equity, last, sig.stop_price, ex.instr, status)
        if not sizing.ok:
            log.warning("Сигнал пропущено: %s", sizing.reason)
            await self.notify(f"⛔ Сигнал {sig.side} {self.symbol} пропущено: {esc(sizing.reason)}")
            return
        for w in sizing.warnings:
            await self.notify(esc(w))

        await ex.place_market(sig.side, sizing.qty, sig.stop_price)
        pos = None
        for _ in range(10):
            pos = await ex.get_position()
            if pos:
                break
            await asyncio.sleep(1)
        if not pos:
            await self.notify("🚨 Market-ордер надіслано, але позицію не знайдено. Перевірте біржу вручну!")
            return

        entry, size = pos["avg_price"], pos["size"]
        r = abs(entry - sig.stop_price)
        tp1_price = round_price(entry + sgn * cfg.tp1_r * r, ex.instr["tick"])
        tp1_qty = 0.0 if sizing.single_stage else self._tp1_qty(size)
        trade_id = await self.db.insert_trade({
            "symbol": self.symbol, "side": sig.side, "entry_time": now, "entry_price": entry, "initial_qty": size,
            "initial_stop": sig.stop_price, "r_value": r, "risk_amount": size * r, "tp1_price": tp1_price,
            "equity_before": equity, "single_stage": sizing.single_stage, "risk_pct": size * r / equity,
            "signal": {"trigger": sig.trigger, "atr_1h": sig.atr_1h, "depth": sig.pullback_depth,
                       "vwap_ok": sig.vwap_ok, "candle_ts": sig.candle_ts, "regime": self.regime.details if self.regime else {}},
        })
        tp1_note = ""
        if sizing.single_stage:
            tp1_line = (f"TP1: часткового виходу немає (мін. лот) → при +{cfg.tp1_r}R ({tp1_price:.2f}) стоп цілої позиції "
                        f"→ беззбиток, далі Chandelier {cfg.chandelier_mult}×ATR")
        else:
            tp1_line = (f"TP1 ({cfg.tp1_r}R, {tp1_qty}): <b>{tp1_price:.2f}</b> → решта {round(size - tp1_qty, 8)}: "
                        f"Chandelier {cfg.chandelier_mult}×ATR")
            try:
                oid = await ex.place_limit_reduce("Sell" if sig.side == "Buy" else "Buy", tp1_qty, tp1_price)
                await self.db.update_trade(trade_id, tp1_order_id=oid)
            except Exception as e:  # noqa: BLE001
                tp1_note = "\n⚠️ TP1-ордер не виставлено, бот повторить спробу."
                log.error("TP1 ордер не виставлено: %s", e)

        await self.notify(
            f"{'🟢 LONG' if sig.side == 'Buy' else '🔴 SHORT'} <b>{self.symbol}</b> відкрито\n"
            f"Вхід: <b>{entry:.2f}</b> | Розмір: <b>{size}</b> (≈{size * entry:.1f} USDT) | Баланс: {equity:.2f}\n"
            f"Стоп: <b>{sig.stop_price:.2f}</b> (R = {r:.2f}, ризик ≈ {size * r:.2f} USDT / {size * r / equity * 100:.2f}%)\n"
            f"{tp1_line}\n"
            f"R:R до TP1 = 1:{cfg.tp1_r} (TP2 — трейлінг, ціль 3–6R)\n"
            f"Тригер: {esc(sig.trigger)} | VWAP: {'✔' if sig.vwap_ok else '✖'} | ATR(1H): {sig.atr_1h:.2f}{tp1_note}")

    # ------------------------------------------------------------------ супровід позиції
    async def _move_to_breakeven(self, trade: dict, pos: dict, label: str) -> bool:
        """Переносить біржовий стоп у беззбиток (+буфер на комісії). False — якщо позицію закрито ринком."""
        ex, cfg = self.ex, self.cfg
        sgn = 1.0 if trade["side"] == "Buy" else -1.0
        be = round_price(trade["entry_price"] * (1 + sgn * cfg.fee_buffer_pct), ex.instr["tick"])
        try:
            await ex.set_stop(be)
        except BybitError as e:
            last = await ex.get_last_price()
            if (last - be) * sgn <= 0:  # ціна вже повернулась за беззбиток — стоп виставити неможливо
                log.warning("Беззбиток %.2f за ціною %.2f (%s) — закриваємо ринком", be, last, e)
                await self._close(trade, pos, "BE")
                return False
            raise
        await self.db.update_trade(trade["id"], tp1_done=True, remaining_qty=pos["size"], stop_price=be)
        trade.update(tp1_done=True, remaining_qty=pos["size"], stop_price=be)
        await self.notify(f"🎯 <b>{label}</b> {self.symbol}: стоп {pos['size']} → беззбиток <b>{be:.2f}</b>. Далі — Chandelier-трейлінг.")
        return True

    async def _manage(self, trade: dict, pos: Optional[dict], now: datetime) -> None:
        if pos is None:
            await self._finalize(trade)
            return

        ex, cfg = self.ex, self.cfg
        sgn = 1.0 if trade["side"] == "Buy" else -1.0
        entry, r = trade["entry_price"], trade["r_value"]
        size, min_qty = pos["size"], ex.instr["min_qty"]

        h1_all = await ex.get_klines("60", 200)
        h1 = ex.closed_only(h1_all, H1_MS)
        entry_ms = int(trade["entry_time"].timestamp() * 1000)

        # --- MFE у R (для часового стопу, single-stage TP1 та статистики)
        since = h1_all[h1_all["start"] + H1_MS > entry_ms]
        if not since.empty:
            fav = (since["high"].max() - entry) if sgn > 0 else (entry - since["low"].min())
            mfe_r = max(0.0, float(fav) / r)
            if mfe_r > trade["max_favorable_r"] + 0.01:
                await self.db.update_trade(trade["id"], max_favorable_r=mfe_r)
                trade["max_favorable_r"] = mfe_r

        # --- TP1
        if trade.get("single_stage"):
            # мін. лот: часткового виходу немає, на +TP1_R переносимо стоп усієї позиції в беззбиток
            if not trade["tp1_done"] and trade["max_favorable_r"] >= cfg.tp1_r:
                if not await self._move_to_breakeven(trade, pos, "TP1 (без часткового виходу)"):
                    return
        elif not trade["tp1_done"] and size < trade["initial_qty"] - min_qty / 2:
            # reduce-only лімітка на 50% виконана -> стоп решти в беззбиток (якщо set_stop впаде — повтор у наступному циклі)
            if not await self._move_to_breakeven(trade, pos, f"TP1 (зафіксовано {round(trade['initial_qty'] - size, 8)} @ ≈{trade['tp1_price']:.2f})"):
                return
        elif not trade["tp1_done"]:
            await self._ensure_tp1_order(trade, pos)

        # --- Часовий стоп
        if not trade["tp1_done"] and (now - trade["entry_time"]) >= timedelta(hours=cfg.time_stop_bars) \
                and trade["max_favorable_r"] < cfg.time_stop_min_r:
            await self._close(trade, pos, "Time")
            return
        # --- Позиції на ніч лише для Частини 2 (після TP1/беззбитку)
        if not trade["tp1_done"] and self._is_night(now):
            await self._close(trade, pos, "Session")
            return
        # --- Режимний вихід
        regime = await self._get_regime(now)
        if not regime.allows(trade["side"]):
            await self._close(trade, pos, "Regime")
            return

        # --- Chandelier-трейлінг (ручне оновлення біржового стопу на закритих 1H-свічках; лише в бік прибутку)
        if trade["tp1_done"] and len(h1) >= cfg.chandelier_period + 15:
            window = h1.iloc[-cfg.chandelier_period:]
            a = float(atr(h1, 14).iloc[-1])
            if sgn > 0:
                new_stop = float(window["high"].max()) - cfg.chandelier_mult * a
            else:
                new_stop = float(window["low"].min()) + cfg.chandelier_mult * a
            new_stop = round_price(new_stop, ex.instr["tick"])
            cur = float(trade["stop_price"])
            if (new_stop - cur) * sgn > ex.instr["tick"]:
                last = await ex.get_last_price()
                if (last - new_stop) * sgn <= 0:
                    await self._close(trade, pos, "TP2")  # ціна вже за рівнем трейлінгу
                    return
                try:
                    await ex.set_stop(new_stop)
                except BybitError as e:
                    last = await ex.get_last_price()
                    if (last - new_stop) * sgn <= 0:
                        await self._close(trade, pos, "TP2")
                        return
                    raise
                await self.db.update_trade(trade["id"], stop_price=new_stop)
                log.info("Chandelier: стоп %.2f → %.2f", cur, new_stop)

    async def _ensure_tp1_order(self, trade: dict, pos: dict) -> None:
        orders = await self.ex.get_open_orders()
        if trade.get("tp1_order_id") and any(o["orderId"] == trade["tp1_order_id"] for o in orders):
            return
        sgn = 1.0 if trade["side"] == "Buy" else -1.0
        qty = self._tp1_qty(trade["initial_qty"])
        last = await self.ex.get_last_price()
        if (last - trade["tp1_price"]) * sgn >= 0:  # TP1 вже перетнуто, а ордера немає — закриваємо частину ринком
            await self.ex.close_market(trade["side"], qty)
            log.warning("TP1 виконано ринком (ордер був відсутній)")
            return
        oid = await self.ex.place_limit_reduce("Sell" if trade["side"] == "Buy" else "Buy", qty, trade["tp1_price"])
        await self.db.update_trade(trade["id"], tp1_order_id=oid)
        trade["tp1_order_id"] = oid
        log.warning("TP1-ордер перевиставлено: %s", oid)

    async def _close(self, trade: dict, pos: dict, reason: str) -> None:
        log.info("Закриваємо позицію ринком: %s", reason)
        await self.db.update_trade(trade["id"], pending_reason=reason)
        trade["pending_reason"] = reason
        try:
            await self.ex.cancel_all()
        except Exception as e:  # noqa: BLE001
            log.warning("cancel_all: %s", e)
        await self.ex.close_market(pos["side"], pos["size"])
        await asyncio.sleep(2)
        if await self.ex.get_position() is None:
            await self._finalize(trade)

    # ------------------------------------------------------------------ фіналізація
    async def _finalize(self, trade: dict) -> None:
        ex = self.ex
        try:
            await ex.cancel_all()
        except Exception as e:  # noqa: BLE001
            log.warning("cancel_all при фіналізації: %s", e)

        entry_ms = int(trade["entry_time"].timestamp() * 1000)
        rows: list[dict] = []
        for _ in range(5):
            rows = [x for x in await ex.get_closed_pnl(entry_ms - 5000)
                    if int(x.get("createdTime", 0)) >= entry_ms - 5000]
            if rows:
                break
            await asyncio.sleep(2)

        estimated = False
        if rows:
            pnl = sum(float(x["closedPnl"]) for x in rows)
            qty_sum = sum(float(x.get("closedSize") or x.get("qty") or 0) for x in rows) or 1.0
            exit_price = sum(float(x["avgExitPrice"]) * float(x.get("closedSize") or x.get("qty") or 0) for x in rows) / qty_sum
        else:
            estimated = True
            exit_price = await ex.get_last_price()
            sgn = 1.0 if trade["side"] == "Buy" else -1.0
            pnl = (exit_price - trade["entry_price"]) * sgn * trade["remaining_qty"]

        sgn = 1.0 if trade["side"] == "Buy" else -1.0
        reason = trade.get("pending_reason")
        if not reason:
            if trade["tp1_done"]:
                be = trade["entry_price"] * (1 + sgn * self.cfg.fee_buffer_pct)
                reason = "TP2" if (trade["stop_price"] - be) * sgn > ex.instr["tick"] else "BE"
            else:
                reason = "Stop"
        exit_time = datetime.now(timezone.utc)
        duration = (exit_time - trade["entry_time"]).total_seconds()
        pnl_r = pnl / trade["risk_amount"] if trade["risk_amount"] else 0.0

        await self.db.update_trade(trade["id"], status="closed", exit_time=exit_time, exit_price=exit_price, pnl=pnl,
                                   pnl_r=pnl_r, duration_sec=int(duration), exit_reason=reason, remaining_qty=0.0)
        await self.risk.on_trade_closed(pnl)
        equity = await ex.get_equity()
        day = exit_time.astimezone(self.cfg.tz).date()
        await self.db.bump_daily_stats(day, pnl, self.risk.state.get("day_start_equity"), equity)
        status = await self.risk.refresh(equity)

        emoji = "✅" if pnl > 0 else "❌" if pnl < 0 else "➖"
        await self.notify(
            f"{emoji} <b>{self.symbol}</b> {'LONG' if trade['side'] == 'Buy' else 'SHORT'} закрито — <b>{esc(reason)}</b>\n"
            f"PnL: <b>{pnl:+.2f} USDT</b> ({pnl_r:+.2f}R){' (оцінка)' if estimated else ''}\n"
            f"Вхід {trade['entry_price']:.2f} → вихід {exit_price:.2f} | Тривалість: {fmt_dur(duration)}\n"
            f"MFE: {trade['max_favorable_r']:.2f}R | Серія збитків: {status.loss_streak}")
        await self.notify(await self.report_text(short=True))

    # ------------------------------------------------------------------ тексти для Telegram
    async def report_text(self, short: bool = False) -> str:
        trades = await self.db.closed_trades(symbol=self.symbol)
        s = compute_stats(trades)
        st = self.risk.last_status
        pf = "∞" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
        active = "✅ активна" if (st and st.can_trade) else "⛔ зупинена: " + esc("; ".join(st.reasons) if st else "н/д")
        lines = [
            f"📊 <b>Звіт {self.symbol}</b>" if short else f"📊 <b>Повна статистика {self.symbol}</b>",
            f"Загальний PnL: <b>{s['total_pnl']:+.2f} USDT</b> | Угод: {s['n']} (W{s['wins']}/L{s['losses']})",
            f"Win Rate: {s['win_rate']:.1f}% | Profit Factor: {pf}",
        ]
        if st:
            lines.append(f"Equity: {st.equity:.2f} | Піка: {st.peak_equity:.2f} | Просадка: {st.drawdown_pct:.2f}%")
            lines.append(f"Серія збитків: {st.loss_streak}" + (f" (ризик знижено до {st.current_risk * 100:.1f}%)" if st.loss_streak >= 3 else ""))
        if not short:
            lines += [
                f"Сер. виграш: {s['avg_win']:+.2f} | Сер. програш: {s['avg_loss']:+.2f}",
                f"Очікування: {s['expectancy_r']:+.2f}R/угоду",
                f"Валовий прибуток: {s['gross_profit']:.2f} | Валовий збиток: {s['gross_loss']:.2f}",
            ]
            if st:
                lines.append(f"PnL день: {st.daily_pnl:+.2f} (ліміт {st.daily_limit:.2f}) | тиждень: {st.weekly_pnl:+.2f} (ліміт {st.weekly_limit:.2f})")
        lines.append(f"Статус: {active}")
        return "\n".join(lines)

    async def status_text(self) -> str:
        now = datetime.now(timezone.utc)
        st = self.risk.last_status
        reg = self.regime
        trade, pos = await self.db.get_open_trade(self.symbol), None
        try:
            pos = await self.ex.get_position()
        except Exception:  # noqa: BLE001
            pass
        blocked, why = await self.calendar.is_trading_blocked(now)
        t_ok, t_why = self._entry_time_ok(now)
        lines = ["🤖 <b>Статус</b>", f"Символ: {self.symbol} (Bybit DEMO) | {now:%Y-%m-%d %H:%M} UTC"]
        if reg:
            d = reg.details
            lines.append(f"Режим 1D: <b>{reg.label()}</b>" + (f" | ADX {d['adx']:.1f}, ATR-перцентиль {d['atr_pctile']:.0f}" if "adx" in d else ""))
        else:
            lines.append("Режим 1D: ще не обчислено")
        if trade and pos:
            tp1_txt = "виконано" if trade["tp1_done"] else f"{trade['tp1_price']:.2f}"
            lines.append(f"Позиція: {'LONG' if trade['side'] == 'Buy' else 'SHORT'} {pos['size']} @ {trade['entry_price']:.2f} | стоп {trade['stop_price']:.2f} | "
                         f"TP1: {tp1_txt} | нереаліз. {pos['unrealised']:+.2f}")
        elif pos:
            lines.append(f"⚠️ Позиція на біржі без запису в БД: {pos['side']} {pos['size']}")
        else:
            lines.append("Позиція: немає")
        if st:
            lines.append(f"Ризик на угоду: {st.current_risk * 100:.2f}% (баланс {st.equity:.2f}, RISK_TIERS + серія збитків)")
            lines += [f"Equity: {st.equity:.2f} | Просадка: {st.drawdown_pct:.2f}% (ліміт {self.cfg.max_drawdown * 100:.0f}%)",
                      f"День: {st.daily_pnl:+.2f}/{st.daily_limit:.2f} | Тиждень: {st.weekly_pnl:+.2f}/{st.weekly_limit:.2f}",
                      f"Серія збитків: {st.loss_streak} | Торгівля: {'✅' if st.can_trade else '⛔ ' + esc('; '.join(st.reasons))}"]
        lines.append(f"Календар: {'⛔ ' + esc(why) if blocked else '✅ вікно вільне'}")
        lines.append(f"Сесія: {'✅' if t_ok else '⛔ ' + esc(t_why)}")
        return "\n".join(lines)