"""Конфігурація бота. Усі секрети та параметри читаються ТІЛЬКИ зі змінних середовища.

Ризикові параметри в .env задаються у ВІДСОТКАХ (0.5 = 0.5%), тут конвертуються у частки.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана обов'язкова змінна середовища: {name}")
    return value


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)).strip())


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)).strip())


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "y", "on")


def _parse_tiers(raw: str) -> tuple:
    """'500:0.03,1000:0.02,2000:0.01,inf:0.005' -> ((500.0, 0.03), ..., (inf, 0.005)).

    Ризик — частка капіталу (0.03 = 3%). Поріг — ВЕРХНЯ межа рівня: баланс < поріг -> цей ризик;
    'inf' — усе, що вище попередніх порогів.
    """
    tiers = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            thr, risk = part.split(":")
            tiers.append((float(thr), float(risk)))  # float("inf") підтримується
        except ValueError as e:
            raise RuntimeError(f"Некоректний RISK_TIERS '{raw}': очікується 'поріг:ризик,...' (ризик у частках, напр. 0.03)") from e
    if not tiers:
        raise RuntimeError("RISK_TIERS порожній")
    if any(r <= 0 or r > 0.10 for _, r in tiers):
        raise RuntimeError("Ризик у RISK_TIERS — частка в межах (0; 0.10], напр. 0.03 = 3%")
    return tuple(sorted(tiers))


def _pct_env(new: str, old: str, default: float) -> float:
    """Читає відсотки з нової змінної (…_PCT), а за її відсутності — зі старої назви. Повертає частку."""
    raw = os.getenv(new) or os.getenv(old)
    return (float(raw) if raw else default) / 100.0


@dataclass(frozen=True)
class Config:
    # --- Bybit (Demo Trading) ---
    bybit_api_key: str
    bybit_api_secret: str
    symbols: tuple[str, ...]
    category: str
    leverage: int
    max_notional_ratio: float  # макс. номінал / капітал (5.0 = плече 5:1 на демо; на реалі повернути 2.0)

    # --- Telegram ---
    tg_token: str
    tg_chat_id: int

    # --- DB ---
    database_url: str

    # --- Ризик (частки, не відсотки) ---
    risk_tiers: tuple  # ((поріг_балансу_USDT, ризик_частка), ...) відсортовано за порогом
    max_actual_risk: float  # макс. фактичний ризик після округлення лота вгору (частка капіталу)
    min_trades_for_verdict: int
    max_daily_loss: float
    max_weekly_loss: float
    max_drawdown: float
    streak3_risk: float  # ризик після 3 збиткових поспіль (частка)
    streak5_risk: float  # ризик після 5 збиткових поспіль (частка)
    fallback_capital: float

    # --- Стратегія ---
    tp1_r: float
    tp1_fraction: float
    time_stop_bars: int
    time_stop_min_r: float
    chandelier_period: int
    chandelier_mult: float
    fee_buffer_pct: float  # буфер на комісії для беззбитку (частка від ціни)
    vwap_strict: bool

    # --- Сесія (UTC-години). 0 та 24 = торгівля цілодобово ---
    session_start_hour: int
    session_end_hour: int
    no_entry_last_minutes: int

    # --- Календар ---
    calendar_currencies: tuple
    calendar_refresh_hours: float
    block_before_min: int
    block_after_min: int
    calendar_max_stale_days: int

    # --- Цикли ---
    loop_interval_sec: int
    report_interval_hours: float

    # --- Загальне ---
    timezone: str
    log_level: str
    log_file: str

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_config() -> Config:
    currencies = tuple(
        c.strip().upper() for c in os.getenv("CALENDAR_CURRENCIES", "USD").split(",") if c.strip()
    )
    cfg = Config(
        bybit_api_key=_required("BYBIT_API_KEY"),
        bybit_api_secret=_required("BYBIT_API_SECRET"),
        symbols=tuple(s.strip().upper() for s in os.getenv("SYMBOLS", "BTCUSDT,ETHUSDT,XRPUSDT").split(",") if s.strip()),
        category="linear",
        leverage=_int("LEVERAGE", 5),
        max_notional_ratio=_float("MAX_NOTIONAL_RATIO", 5.0),
        tg_token=_required("TG_TOKEN"),
        tg_chat_id=int(_required("TG_CHAT_ID")),
        database_url=_required("DATABASE_URL"),
        risk_tiers=_parse_tiers(os.getenv("RISK_TIERS", "500:0.03,1000:0.02,2000:0.01,inf:0.005")),
        max_actual_risk=_float("MAX_ACTUAL_RISK_PCT", 10.0) / 100.0,
        min_trades_for_verdict=_int("MIN_TRADES_FOR_VERDICT", 50),
        max_daily_loss=_pct_env("MAX_DAILY_LOSS_PCT", "MAX_DAILY_LOSS", 6.0),
        max_weekly_loss=_pct_env("MAX_WEEKLY_LOSS_PCT", "MAX_WEEKLY_LOSS", 10.0),
        max_drawdown=_pct_env("MAX_DRAWDOWN_PCT", "MAX_DRAWDOWN", 20.0),
        streak3_risk=_float("STREAK3_RISK_PCT", 1.5) / 100.0,
        streak5_risk=_float("STREAK5_RISK_PCT", 1.0) / 100.0,
        fallback_capital=_float("START_CAPITAL", 190.0),
        tp1_r=_float("TP1_R", 1.5),
        tp1_fraction=_float("TP1_FRACTION", 0.5),
        time_stop_bars=_int("TIME_STOP_BARS", 12),
        time_stop_min_r=_float("TIME_STOP_MIN_R", 0.5),
        chandelier_period=_int("CHANDELIER_PERIOD", 22),
        chandelier_mult=_float("CHANDELIER_MULT", 3.0),
        fee_buffer_pct=_float("FEE_BUFFER_PCT", 0.12) / 100.0,
        vwap_strict=_bool("VWAP_STRICT", False),
        session_start_hour=_int("SESSION_START_HOUR_UTC", 7),
        session_end_hour=_int("SESSION_END_HOUR_UTC", 21),
        no_entry_last_minutes=_int("NO_ENTRY_LAST_MINUTES", 30),
        calendar_currencies=currencies or ("USD",),
        calendar_refresh_hours=_float("CALENDAR_REFRESH_HOURS", 6.0),
        block_before_min=_int("CALENDAR_BLOCK_BEFORE_MIN", 60),
        block_after_min=_int("CALENDAR_BLOCK_AFTER_MIN", 30),
        calendar_max_stale_days=_int("CALENDAR_MAX_STALE_DAYS", 8),
        loop_interval_sec=_int("LOOP_INTERVAL_SEC", 60),
        report_interval_hours=_float("REPORT_INTERVAL_HOURS", 6.0),
        timezone=os.getenv("TIMEZONE", "UTC").strip(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        log_file=os.getenv("LOG_FILE", "").strip(),
    )
    if not cfg.symbols:
        raise RuntimeError("SYMBOLS має містити хоча б одну торгову пару")
    if not (0 < cfg.tp1_fraction < 1):
        raise RuntimeError("TP1_FRACTION має бути між 0 та 1")
    if cfg.leverage < 1:
        raise RuntimeError("LEVERAGE має бути >= 1")
    if cfg.leverage < cfg.max_notional_ratio:
        raise RuntimeError(f"LEVERAGE ({cfg.leverage}) має бути ≥ MAX_NOTIONAL_RATIO ({cfg.max_notional_ratio}), "
                           "інакше біржа відхилятиме ордери через нестачу маржі")
    return cfg