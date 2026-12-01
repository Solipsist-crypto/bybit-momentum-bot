"""Bybit v5 (DEMO TRADING) через pybit. Усі синхронні виклики обгорнуті в asyncio.to_thread.

КРИТИЧНО: HTTP(testnet=False, demo=True) -> https://api-demo.bybit.com. Без demo=True бот стукав би в реальний API.
"""
from __future__ import annotations

import asyncio
import logging
import time
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Awaitable, Callable, Optional

import pandas as pd
from pybit.unified_trading import HTTP

from config import Config

log = logging.getLogger("bybit")

RETRYABLE_CODES = {10000, 10002, 10006, 10016, 10018, 10019}  # таймаут, rate limit, помилки сервера
BENIGN_CODES = {110043, 34040}  # "leverage not modified", "not modified" (стоп вже такий)


class BybitError(Exception):
    def __init__(self, code: int, msg: str, op: str = ""):
        super().__init__(f"[{op}] retCode={code}: {msg}")
        self.code, self.msg, self.op = code, msg, op


def round_price(price: float, tick: float, mode: str = "nearest") -> float:
    rounding = ROUND_HALF_UP if mode == "nearest" else ROUND_DOWN
    q = (Decimal(str(price)) / Decimal(str(tick))).to_integral_value(rounding=rounding) * Decimal(str(tick))
    return float(q)


def fmt(value: float, step: float) -> str:
    """Рядок із кількістю знаків, що відповідає кроку (без наукової нотації)."""
    decimals = max(0, -Decimal(str(step)).normalize().as_tuple().exponent)
    return f"{value:.{decimals}f}"


class BybitClient:
    def __init__(self, cfg: Config, symbol: str, on_failure: Optional[Callable[[str], Awaitable[None]]] = None):
        self.cfg = cfg
        self.symbol, self.category = symbol, cfg.category
        self.session = HTTP(testnet=False, demo=True, api_key=cfg.bybit_api_key,
                            api_secret=cfg.bybit_api_secret, recv_window=10000, timeout=15)
        endpoint = str(getattr(self.session, "endpoint", "") or "")
        if "api-demo" not in endpoint:  # захист: без demo бот стукав би в бойовий API
            raise ValueError(f"Bybit endpoint '{endpoint or 'невідомий'}' не містить 'api-demo' — запуск заборонено "
                             "(потрібен HTTP(testnet=False, demo=True) та актуальний pybit)")
        log.info("Bybit endpoint: %s (demo=True)", endpoint)
        self.on_failure = on_failure
        self.consecutive_failures = 0
        self.instr: dict = {}

    # ---------------- базовий виклик ----------------
    async def _call(self, op: str, fn_name: str, retries: int = 3, **kwargs) -> dict:
        fn = getattr(self.session, fn_name)
        last: Optional[Exception] = None
        for attempt in range(retries):
            try:
                resp = await asyncio.to_thread(fn, **kwargs)
                code = int(resp.get("retCode", 0))
                if code != 0 and code not in BENIGN_CODES:
                    raise BybitError(code, str(resp.get("retMsg")), op)
                self.consecutive_failures = 0
                return resp
            except BybitError as e:
                last = e
                if e.code not in RETRYABLE_CODES:
                    break
            except Exception as e:  # noqa: BLE001  (pybit кидає свої винятки з status_code/message)
                code = getattr(e, "status_code", None)
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = None
                if code in BENIGN_CODES:
                    self.consecutive_failures = 0
                    return {"retCode": code, "result": {}}
                last = BybitError(code or -1, getattr(e, "message", None) or str(e), op)
                if code is not None and code not in RETRYABLE_CODES and 100000 <= code < 999999:
                    break  # логічна помилка API — повтор не допоможе
            await asyncio.sleep(2 ** attempt)  # backoff 1, 2, 4 c
            log.warning("Повтор %s (%d/%d): %s", op, attempt + 1, retries, last)

        self.consecutive_failures += 1
        log.error("Помилка %s: %s (підряд: %d)", op, last, self.consecutive_failures)
        if self.consecutive_failures >= 3 and self.on_failure:
            await self.on_failure(f"⚠️ Bybit API: {self.consecutive_failures} помилок поспіль. Остання: {last}")
        raise last  # type: ignore[misc]

    # ---------------- ринкові дані ----------------
    async def get_klines(self, interval: str, limit: int = 1000) -> pd.DataFrame:
        """interval: '60' (1H) або 'D'. Повертає DataFrame за зростанням часу, включно з поточною (незакритою) свічкою."""
        r = await self._call(f"kline {interval}", "get_kline", category=self.category, symbol=self.symbol,
                             interval=interval, limit=limit)
        rows = r["result"]["list"]
        df = pd.DataFrame(rows, columns=["start", "open", "high", "low", "close", "volume", "turnover"])
        df = df.astype(float)
        df["start"] = df["start"].astype("int64")
        df = df.sort_values("start").drop_duplicates("start").reset_index(drop=True)
        df["dt"] = pd.to_datetime(df["start"], unit="ms", utc=True)
        return df

    @staticmethod
    def closed_only(df: pd.DataFrame, interval_ms: int) -> pd.DataFrame:
        now_ms = int(time.time() * 1000)
        return df[df["start"] + interval_ms <= now_ms].reset_index(drop=True)

    async def get_last_price(self) -> float:
        r = await self._call("ticker", "get_tickers", category=self.category, symbol=self.symbol)
        return float(r["result"]["list"][0]["lastPrice"])

    async def load_instrument(self) -> dict:
        r = await self._call("instrument", "get_instruments_info", category=self.category, symbol=self.symbol)
        it = r["result"]["list"][0]
        lot, price = it["lotSizeFilter"], it["priceFilter"]
        self.instr = {
            "qty_step": float(lot["qtyStep"]),
            "min_qty": float(lot["minOrderQty"]),
            "min_notional": float(lot.get("minNotionalValue", 5) or 5),
            "tick": float(price["tickSize"]),
        }
        log.info("Інструмент %s: %s", self.symbol, self.instr)
        return self.instr

    # ---------------- акаунт ----------------
    async def get_equity(self) -> float:
        r = await self._call("wallet", "get_wallet_balance", accountType="UNIFIED")
        acc = r["result"]["list"][0]
        eq = acc.get("totalEquity")
        if eq in (None, ""):
            for coin in acc.get("coin", []):
                if coin.get("coin") == "USDT":
                    eq = coin.get("equity") or coin.get("walletBalance")
        return float(eq)

    async def get_position(self) -> Optional[dict]:
        r = await self._call("position", "get_positions", category=self.category, symbol=self.symbol)
        for p in r["result"]["list"]:
            size = float(p.get("size") or 0)
            if size > 0:
                return {"size": size, "side": p["side"], "avg_price": float(p["avgPrice"]),
                        "stop_loss": float(p.get("stopLoss") or 0), "unrealised": float(p.get("unrealisedPnl") or 0)}
        return None

    async def set_leverage(self, leverage: int) -> None:
        await self._call("leverage", "set_leverage", category=self.category, symbol=self.symbol,
                         buyLeverage=str(leverage), sellLeverage=str(leverage))

    # ---------------- ордери ----------------
    async def place_market(self, side: str, qty: float, stop_loss: float) -> str:
        """Market-вхід зі стопом, що виставляється разом з ордером (біржовий SL одразу)."""
        i = self.instr
        r = await self._call("market order", "place_order", retries=1, category=self.category, symbol=self.symbol,
                             side=side, orderType="Market", qty=fmt(qty, i["qty_step"]),
                             stopLoss=fmt(round_price(stop_loss, i["tick"]), i["tick"]),
                             slTriggerBy="LastPrice", tpslMode="Full", slOrderType="Market",
                             positionIdx=0, timeInForce="IOC")
        return r["result"]["orderId"]

    async def place_limit_reduce(self, side: str, qty: float, price: float) -> str:
        """Reduce-only лімітка для TP1 (side — сторона ОРДЕРА, тобто протилежна позиції)."""
        i = self.instr
        r = await self._call("tp1 limit", "place_order", category=self.category, symbol=self.symbol, side=side,
                             orderType="Limit", qty=fmt(qty, i["qty_step"]),
                             price=fmt(round_price(price, i["tick"]), i["tick"]),
                             reduceOnly=True, timeInForce="GTC", positionIdx=0)
        return r["result"]["orderId"]

    async def close_market(self, position_side: str, qty: float) -> None:
        close_side = "Sell" if position_side == "Buy" else "Buy"
        await self._call("close market", "place_order", retries=2, category=self.category, symbol=self.symbol,
                         side=close_side, orderType="Market", qty=fmt(qty, self.instr["qty_step"]),
                         reduceOnly=True, timeInForce="IOC", positionIdx=0)

    async def set_stop(self, stop_price: float) -> None:
        i = self.instr
        await self._call("set stop", "set_trading_stop", category=self.category, symbol=self.symbol,
                         stopLoss=fmt(round_price(stop_price, i["tick"]), i["tick"]),
                         slTriggerBy="LastPrice", tpslMode="Full", slOrderType="Market", positionIdx=0)

    async def cancel_all(self) -> None:
        await self._call("cancel all", "cancel_all_orders", category=self.category, symbol=self.symbol)

    async def get_open_orders(self) -> list[dict]:
        r = await self._call("open orders", "get_open_orders", category=self.category, symbol=self.symbol, limit=50)
        return r["result"]["list"]

    async def get_order_history(self, limit: int = 20) -> list[dict]:
        r = await self._call("order history", "get_order_history", category=self.category, symbol=self.symbol,
                             limit=limit)
        return r["result"]["list"]

    async def get_closed_pnl(self, start_ms: int) -> list[dict]:
        r = await self._call("closed pnl", "get_closed_pnl", category=self.category, symbol=self.symbol,
                             startTime=start_ms, limit=50)
        return r["result"]["list"]