"""Режимний тренд-пулбек: фільтр режиму (1D) + тригер входу (1H).

Усі функції працюють лише на ЗАКРИТИХ свічках. Шорт реалізовано дзеркально: 1H-датафрейм
інвертується (ціни * -1, high<->low), після чого застосовується та сама long-логіка.
RSI(-x) = 100 - RSI(x), EMA/ATR лінійні, тож дзеркало математично точне.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

from indicators import adx, atr, ema, percentile_rank, rsi, session_vwap, sma

MIN_DAILY_BARS = 270  # SMA200 + 10 для нахилу + запас під 250-денне вікно ATR
RSI_LOOKBACK_BARS = 2  # RSI(5) < 30 на свічці пулбеку або на попередній


@dataclass
class Regime:
    allow_long: bool = False
    allow_short: bool = False
    daily_ts: int = 0  # start-time (ms) останньої закритої денної свічки
    details: dict = field(default_factory=dict)

    def allows(self, side: str) -> bool:
        return self.allow_long if side == "Buy" else self.allow_short

    def label(self) -> str:
        if self.allow_long:
            return "LONG"
        if self.allow_short:
            return "SHORT"
        return "NONE"


@dataclass
class Signal:
    side: str  # "Buy" | "Sell"
    candle_ts: int  # start-time свічки-підтвердження (ms)
    ref_price: float  # close свічки-підтвердження (орієнтир входу)
    stop_price: float
    atr_1h: float
    pullback_depth: float
    trigger: str
    vwap_ok: bool
    details: dict = field(default_factory=dict)


def evaluate_regime(daily: pd.DataFrame) -> Regime:
    """Фільтр режиму на закритих денних свічках."""
    if len(daily) < MIN_DAILY_BARS:
        return Regime(details={"error": f"мало денних свічок: {len(daily)} < {MIN_DAILY_BARS}"})

    close = daily["close"]
    sma50, sma200 = sma(close, 50), sma(close, 200)
    atr14 = atr(daily, 14)
    adx14 = adx(daily, 14)

    c, s50, s200 = float(close.iloc[-1]), float(sma50.iloc[-1]), float(sma200.iloc[-1])
    slope = float(sma50.iloc[-1] - sma50.iloc[-11])  # нахил SMA50 за 10 днів
    adx_v = float(adx14.iloc[-1])
    atr_pct = percentile_rank(atr14, 250)
    atr_ok = 25.0 <= atr_pct <= 85.0

    allow_long = c > s200 and s50 > s200 and slope > 0 and adx_v >= 20.0 and atr_ok
    allow_short = c < s200 and s50 < s200 and slope < 0 and adx_v >= 25.0 and atr_ok

    return Regime(
        allow_long=bool(allow_long),
        allow_short=bool(allow_short),
        daily_ts=int(daily["start"].iloc[-1]),
        details={
            "close": c, "sma50": s50, "sma200": s200, "slope10": slope,
            "adx": adx_v, "atr": float(atr14.iloc[-1]), "atr_pctile": atr_pct,
        },
    )


def _mirror(df: pd.DataFrame) -> pd.DataFrame:
    m = df.copy()
    m["open"] = -df["open"]
    m["close"] = -df["close"]
    m["high"] = -df["low"]
    m["low"] = -df["high"]
    return m


def evaluate_signal(h1: pd.DataFrame, side: str, vwap_strict: bool = False) -> tuple[Optional[Signal], str]:
    """Повертає (Signal|None, причина). `h1` — лише закриті 1H свічки, останній рядок = свічка-підтвердження."""
    if len(h1) < 80:
        return None, f"мало 1H свічок ({len(h1)})"

    d = h1 if side == "Buy" else _mirror(h1)
    sgn = 1.0 if side == "Buy" else -1.0

    ema20, ema50 = ema(d["close"], 20), ema(d["close"], 50)
    atr14 = atr(d, 14)
    rsi5 = rsi(d["close"], 5)
    vol_avg20 = d["volume"].shift(1).rolling(20).mean()

    i0, i1 = len(d) - 1, len(d) - 2  # c0 = підтвердження, c1 = свічка пулбеку
    c0, c1 = d.iloc[i0], d.iloc[i1]
    atr0 = float(atr14.iloc[i0])
    if pd.isna(atr0) or pd.isna(ema50.iloc[i0]) or pd.isna(vol_avg20.iloc[i0]):
        return None, "індикатори ще не прогріті"

    # 1) Підтвердження: закриття вище максимуму попередньої свічки
    if not c0["close"] > c1["high"]:
        return None, "немає підтвердження (close <= high попередньої)"

    # 2) Локальний максимум за 20 свічок ДО свічки-підтвердження та вікно відкату
    lookback = d.iloc[i0 - 20:i0]
    hi_pos = i0 - 20 + int(lookback["high"].values.argmax())
    local_high = float(d["high"].iloc[hi_pos])
    window = d.iloc[hi_pos:i0]  # від максимуму до свічки пулбеку включно
    pb_low = float(window["low"].min())
    depth = local_high - pb_low
    if depth <= 0:
        return None, "відкату немає"
    if depth > 2.0 * float(atr14.iloc[i1]):
        return None, f"відкат занадто глибокий ({depth:.2f} > 2×ATR)"

    # 3) Тригер: RSI(5)<30  АБО  дотик EMA20 після >=3 ведмежих свічок
    rsi_min = float(rsi5.iloc[i0 - RSI_LOOKBACK_BARS:i0].min())
    trig_rsi = rsi_min < 30.0
    last3 = d.iloc[i1 - 2:i1 + 1]
    bearish3 = bool((last3["close"] < last3["open"]).all())
    touch = any(
        float(d["low"].iloc[k]) <= float(ema20.iloc[k]) for k in (i1, i1 - 1, i1 - 2)
        if not pd.isna(ema20.iloc[k])
    )
    trig_ema = bearish3 and touch
    if not (trig_rsi or trig_ema):
        return None, f"тригера немає (RSI5 min={rsi_min:.1f}, 3 ведмежі+EMA20={trig_ema})"
    trigger = "RSI(5)<30" if trig_rsi else "EMA20 touch після 3 ведмежих"

    # 4) Ціна >= EMA50 (1H)
    if not c0["close"] >= ema50.iloc[i0]:
        return None, "ціна нижче EMA50(1H)"

    # 5) Обсяг на свічці-підтвердженні >= середнього за 20
    if not c0["volume"] >= vol_avg20.iloc[i0]:
        return None, "обсяг підтвердження нижче середнього"

    # 6) Нахил EMA20 збігається з денним режимом
    if not ema20.iloc[i0] > ema20.iloc[i0 - 3]:
        return None, "нахил EMA20(1H) не збігається з режимом"

    # 7) VWAP сесії (м'яка умова; жорстка — якщо VWAP_STRICT=true). Рахуємо на оригінальних даних.
    vwap = session_vwap(h1)
    last_close, last_vwap = float(h1["close"].iloc[-1]), float(vwap.iloc[-1])
    vwap_ok = (last_close > last_vwap) if side == "Buy" else (last_close < last_vwap)
    if vwap_strict and not vwap_ok:
        return None, "VWAP-умова не виконана (strict)"

    # 8) Стоп: свінг відкату (враховуємо low підтвердження) − 0.25×ATR; обмеження 1.8×ATR
    swing_low = min(pb_low, float(c0["low"]))
    stop_m = swing_low - 0.25 * atr0
    entry_m = float(c0["close"])
    dist = entry_m - stop_m
    if dist <= 0:
        return None, "некоректний стоп"
    if dist > 1.8 * atr0:
        return None, f"стоп занадто далеко ({dist:.2f} > 1.8×ATR={1.8 * atr0:.2f})"

    return Signal(
        side=side,
        candle_ts=int(h1["start"].iloc[-1]),
        ref_price=float(h1["close"].iloc[-1]),
        stop_price=sgn * stop_m,
        atr_1h=atr0,
        pullback_depth=depth,
        trigger=trigger,
        vwap_ok=bool(vwap_ok),
        details={"rsi5_min": rsi_min, "ema20": float(ema20.iloc[i0]) * sgn, "ema50": float(ema50.iloc[i0]) * sgn,
                 "stop_dist": dist, "vwap": last_vwap},
    ), "ok"
