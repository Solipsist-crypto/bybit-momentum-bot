"""Ризик-менеджмент: розмір позиції, денні/тижневі ліміти, просадка, серія збитків."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Optional

from config import Config
from database import Database

log = logging.getLogger("risk")
STATE_KEY = "risk_state"


def floor_to_step(value: float, step: float) -> float:
    d = (Decimal(str(value)) / Decimal(str(step))).to_integral_value(rounding=ROUND_DOWN) * Decimal(str(step))
    return float(d)


def ceil_to_step(value: float, step: float) -> float:
    d = (Decimal(str(value)) / Decimal(str(step))).to_integral_value(rounding=ROUND_CEILING) * Decimal(str(step))
    return float(d)


@dataclass
class RiskStatus:
    can_trade: bool
    reasons: list = field(default_factory=list)
    equity: float = 0.0
    peak_equity: float = 0.0
    drawdown_pct: float = 0.0
    daily_pnl: float = 0.0
    weekly_pnl: float = 0.0
    daily_limit: float = 0.0
    weekly_limit: float = 0.0
    loss_streak: int = 0
    current_risk: float = 0.0  # ризик на наступну угоду з урахуванням серії збитків (частка)
    paused: bool = False
    halt_drawdown: bool = False


@dataclass
class Sizing:
    ok: bool
    reason: str = ""
    qty: float = 0.0
    qty_tp1: float = 0.0
    qty_rest: float = 0.0
    risk_amount: float = 0.0
    risk_pct: float = 0.0  # фактичний ризик, частка капіталу
    notional: float = 0.0
    single_stage: bool = False  # True, якщо позицію неможливо розділити (мін. лот) — без часткового TP1
    warnings: list = field(default_factory=list)


class RiskManager:
    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self.state: dict = {}
        self.last_status: Optional[RiskStatus] = None

    # ---------- стан ----------
    async def load(self) -> None:
        self.state = await self.db.get_state(STATE_KEY, {}) or {}
        for k, v in {"peak_equity": 0.0, "loss_streak": 0, "paused": False, "halt_drawdown": False,
                     "day_key": "", "day_start_equity": 0.0, "week_key": "", "week_start_equity": 0.0}.items():
            self.state.setdefault(k, v)

    async def _save(self) -> None:
        await self.db.set_state(STATE_KEY, self.state)

    def _local_now(self, now: datetime) -> datetime:
        return now.astimezone(self.cfg.tz)

    def _day_start_utc(self, now: datetime) -> datetime:
        ln = self._local_now(now)
        return ln.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    def _week_start_utc(self, now: datetime) -> datetime:
        ln = self._local_now(now)
        monday = (ln - timedelta(days=ln.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        return monday.astimezone(timezone.utc)

    # ---------- оновлення статусу ----------
    async def refresh(self, equity: float, now: Optional[datetime] = None) -> RiskStatus:
        now = now or datetime.now(timezone.utc)
        st, changed = self.state, False
        ln = self._local_now(now)
        day_key, week_key = ln.strftime("%Y-%m-%d"), f"{ln.isocalendar().year}-W{ln.isocalendar().week:02d}"

        if st["day_key"] != day_key or st["day_start_equity"] <= 0:
            st["day_key"], st["day_start_equity"], changed = day_key, equity, True
        if st["week_key"] != week_key or st["week_start_equity"] <= 0:
            st["week_key"], st["week_start_equity"], changed = week_key, equity, True
        if equity > st["peak_equity"]:
            st["peak_equity"], changed = equity, True

        peak = st["peak_equity"] or equity
        dd = max(0.0, (peak - equity) / peak) if peak > 0 else 0.0
        if dd >= self.cfg.max_drawdown and not st["halt_drawdown"]:
            st["halt_drawdown"], changed = True, True
            log.critical("Просадка %.2f%% >= %.2f%% — торгівлю зупинено до /resume dd", dd * 100, self.cfg.max_drawdown * 100)

        daily_pnl = await self.db.realized_pnl_since(self._day_start_utc(now))
        weekly_pnl = await self.db.realized_pnl_since(self._week_start_utc(now))
        daily_limit = -self.cfg.max_daily_loss * st["day_start_equity"]
        weekly_limit = -self.cfg.max_weekly_loss * st["week_start_equity"]

        reasons = []
        if st["paused"]:
            reasons.append("ручна пауза (/pause)")
        if st["halt_drawdown"]:
            reasons.append(f"зупинка за просадкою ≥{self.cfg.max_drawdown * 100:.1f}% (потрібен /resume dd)")
        if daily_pnl <= daily_limit:
            reasons.append(f"денний ліміт збитку ({daily_pnl:.2f} ≤ {daily_limit:.2f} USDT) — до наступної сесії")
        if weekly_pnl <= weekly_limit:
            reasons.append(f"тижневий ліміт збитку ({weekly_pnl:.2f} ≤ {weekly_limit:.2f} USDT) — до наступного тижня")

        if changed:
            await self._save()
        self.last_status = RiskStatus(
            can_trade=not reasons, reasons=reasons, equity=equity, peak_equity=peak, drawdown_pct=dd * 100,
            daily_pnl=daily_pnl, weekly_pnl=weekly_pnl, daily_limit=daily_limit, weekly_limit=weekly_limit,
            loss_streak=st["loss_streak"],
            current_risk=self.get_streak_adjusted_risk(equity, st["loss_streak"], log_it=False),
            paused=st["paused"], halt_drawdown=st["halt_drawdown"],
        )
        return self.last_status

    # ---------- події ----------
    async def on_trade_closed(self, pnl: float) -> None:
        if pnl < 0:
            self.state["loss_streak"] += 1
        elif pnl > 0:
            self.state["loss_streak"] = 0
        await self._save()

    async def set_paused(self, paused: bool) -> None:
        self.state["paused"] = paused
        await self._save()

    async def resume_drawdown(self, equity: float) -> None:
        self.state["halt_drawdown"] = False
        self.state["peak_equity"] = equity  # новий відлік просадки після ручного перегляду
        await self._save()

    # ---------- динамічний ризик ----------
    def get_current_risk(self, balance: float, log_it: bool = True) -> float:
        """БАЗОВИЙ ризик на угоду (частка) за RISK_TIERS. Однаковий для Long і Short.

        Поріг — верхня межа рівня: баланс < поріг -> ризик цього рівня; 'inf' — усе, що вище.
        """
        risk = self.cfg.risk_tiers[-1][1]
        for threshold, tier_risk in self.cfg.risk_tiers:
            if balance < threshold:
                risk = tier_risk
                break
        if log_it:
            log.info("Баланс $%.2f → ризик %.1f%%", balance, risk * 100)
        return risk

    def get_streak_adjusted_risk(self, balance: float, consecutive_losses: int, log_it: bool = True) -> float:
        """Ризик з запобіжником від серії збитків (замість повної зупинки).

        ≥3 збиткових поспіль -> не вище STREAK3_RISK_PCT (1.5%); ≥5 -> не вище STREAK5_RISK_PCT (1.0%).
        Ліміт лише ЗНИЖУЄ базовий ризик (min), тож на великому балансі з ризиком 0.5% він не зростає.
        Після першої прибуткової угоди серія скидається і діє базовий рівень з RISK_TIERS.
        """
        base = self.get_current_risk(balance, log_it=False)
        risk = base
        if consecutive_losses >= 5:
            risk = min(base, self.cfg.streak5_risk)
        elif consecutive_losses >= 3:
            risk = min(base, self.cfg.streak3_risk)
        if log_it:
            if risk < base:
                log.info("Баланс $%.2f, серія збитків %d → ризик %.1f%% (базовий %.1f%%)", balance, consecutive_losses, risk * 100, base * 100)
            else:
                log.info("Баланс $%.2f → ризик %.1f%%", balance, risk * 100)
        return risk

    # ---------- розмір позиції ("не пропускати сигнали") ----------
    def calculate_position_size(self, side: str, equity: float, entry: float, stop: float, instr: dict,
                                status: RiskStatus) -> Sizing:
        """Контракти = (Капітал × Ризик) / (Відстань до стопу × Вартість пункту).

        Округлення вниз до кроку лота; якщо < мін. лота — вгору до мін. лота. Після округлення вгору
        фактичний ризик має бути ≤ MAX_ACTUAL_RISK_PCT капіталу, інакше сигнал пропускається.
        Для USDT-лінійних контрактів вартість пункту = 1 USDT на 1 монету.
        """
        target_pct = self.get_streak_adjusted_risk(equity, status.loss_streak)
        target_amount = equity * target_pct
        dist = abs(entry - stop)
        if dist <= 0:
            return Sizing(False, "нульова відстань до стопу")

        step, min_qty = instr["qty_step"], instr["min_qty"]
        max_notional = equity * self.cfg.max_notional_ratio  # ліміт плеча (MAX_NOTIONAL_RATIO)
        raw = target_amount / dist
        qty = floor_to_step(min(raw, max_notional / entry), step)
        warnings: list[str] = []

        rounded_up = False
        if qty < min_qty:
            qty, rounded_up = min_qty, True
        if qty * entry < instr["min_notional"]:  # мінімальний номінал біржі
            qty, rounded_up = max(qty, ceil_to_step(instr["min_notional"] / entry, step)), True

        actual_amount = qty * dist
        actual_pct = actual_amount / equity
        if rounded_up:
            log.warning("Розмір округлено ВГОРУ до %s (розрахунковий %.6f): ризик %.2f%% замість %.2f%% ($%.2f)",
                        qty, raw, actual_pct * 100, target_pct * 100, actual_amount)
            if actual_pct > self.cfg.max_actual_risk:
                reason = (f"фактичний ризик {actual_pct * 100:.1f}% (${actual_amount:.2f}) після округлення до мін. лота {qty} "
                          f"перевищує ліміт {self.cfg.max_actual_risk * 100:.0f}% капіталу — сигнал пропущено")
                log.warning(reason)
                return Sizing(False, reason, risk_amount=actual_amount, risk_pct=actual_pct)
            warnings.append(f"⚠️ Розмір округлено вгору до мін. лота {qty}: фактичний ризик {actual_pct * 100:.2f}% "
                            f"(${actual_amount:.2f}) замість запланованих {target_pct * 100:.2f}%. Вхід дозволено (ліміт {self.cfg.max_actual_risk * 100:.0f}%).")
        if qty * entry > max_notional + 1e-9:
            reason = f"номінал {qty * entry:.2f} USDT перевищує ліміт плеча {self.cfg.max_notional_ratio}:1 ({max_notional:.2f}) — сигнал пропущено"
            log.warning(reason)
            return Sizing(False, reason, risk_amount=actual_amount, risk_pct=actual_pct)

        qty_tp1 = floor_to_step(qty * self.cfg.tp1_fraction, step)
        qty_rest = floor_to_step(qty - qty_tp1, step)
        single = qty_tp1 < min_qty or qty_rest < min_qty
        if single:
            qty_tp1, qty_rest = 0.0, qty
            msg = (f"ℹ️ Розмір {qty} не ділиться на дві частини ≥ {min_qty}: часткового TP1 не буде — при +{self.cfg.tp1_r}R "
                   f"стоп усієї позиції переноситься в беззбиток, далі Chandelier-трейлінг.")
            log.warning(msg)
            warnings.append(msg)
        return Sizing(True, "ok", qty=qty, qty_tp1=qty_tp1, qty_rest=qty_rest, risk_amount=actual_amount,
                      risk_pct=actual_pct, notional=qty * entry, single_stage=single, warnings=warnings)