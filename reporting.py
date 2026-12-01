"""Звіт для валідації (/report) та вивантаження угод у CSV (/export). Рахується на льоту з таблиці trades."""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone

from config import Config
from database import Database
from stats import compute_stats


def max_drawdown(trades: list[dict], start_equity: float) -> tuple[float, float]:
    """Макс. просадка кривої балансу, побудованої з закритих угод: (USDT, %)."""
    eq = peak = start_equity
    dd_abs = dd_pct = 0.0
    for t in trades:
        eq += float(t["pnl"] or 0.0)
        peak = max(peak, eq)
        if peak > 0:
            dd_abs = max(dd_abs, peak - eq)
            dd_pct = max(dd_pct, (peak - eq) / peak * 100.0)
    return dd_abs, dd_pct


def _side_line(name: str, trades: list[dict]) -> str:
    s = compute_stats(trades)
    return f"{name}: {s['n']} угод | WR {s['win_rate']:.1f}% | PnL {s['total_pnl']:+.2f}"


async def build_report(db: Database, cfg: Config, equity: float) -> str:
    trades = await db.closed_trades()
    s = compute_stats(trades)
    longs = [t for t in trades if t["side"] == "Buy"]
    shorts = [t for t in trades if t["side"] == "Sell"]
    start = cfg.fallback_capital
    dd_abs, dd_pct = max_drawdown(trades, start)
    pf = "∞" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
    change = (equity / start - 1.0) * 100.0 if start > 0 else 0.0
    n_min = cfg.min_trades_for_verdict

    lines = [
        "📋 <b>Звіт для валідації</b>",
        f"Усього угод: <b>{s['n']}</b>  (Long {len(longs)} / Short {len(shorts)})",
        f"Win Rate: <b>{s['win_rate']:.1f}%</b>  ({_side_line('Long', longs)})",
        f"                  ({_side_line('Short', shorts)})",
        f"Profit Factor: <b>{pf}</b>",
        f"Expected Value: <b>{s['expectancy_r']:+.2f}R</b> на угоду",
        f"Макс. просадка: <b>{dd_pct:.2f}%</b> ({dd_abs:.2f} USDT)",
        f"Баланс: ${start:.0f} → <b>${equity:.2f}</b> ({change:+.1f}%)",
        "",
    ]
    if s["n"] < n_min:
        lines.append(f"Для статистичної значущості потрібно ще <b>{n_min - s['n']}</b> угод ({s['n']}/{n_min})")
        lines.append("")
    if s["n"] >= n_min:
        lines.append(f"✅ Статистично значуща вибірка (N ≥ {n_min}) — можна розглядати перехід на реал")
        if s["expectancy_r"] <= 0 or s["profit_factor"] < 1.0:
            lines.append("⚠️ Але EV ≤ 0 або PF &lt; 1: вибірка достатня, проте переваги немає — перехід на реал не обґрунтований.")
    else:
        lines.append(f"⏳ Потрібно більше угод (N &lt; {n_min}): зараз {s['n']}, бракує {n_min - s['n']}")
    return "\n".join(lines)


CSV_COLUMNS = [
    "id", "symbol", "side", "status", "entry_time", "exit_time", "entry_price", "exit_price", "initial_qty",
    "initial_stop", "stop_price", "r_value", "risk_amount", "risk_pct", "single_stage", "tp1_price", "tp1_done",
    "max_favorable_r", "exit_reason", "pnl", "pnl_r", "duration_sec", "equity_before", "signal",
]


def build_csv(trades: list[dict]) -> tuple[bytes, str]:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
    w.writeheader()
    for t in trades:
        row = {}
        for c in CSV_COLUMNS:
            v = t.get(c)
            if isinstance(v, datetime):
                v = v.astimezone(timezone.utc).isoformat()
            elif isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            row[c] = "" if v is None else v
        w.writerow(row)
    name = f"trades_{datetime.now(timezone.utc):%Y%m%d_%H%M}.csv"
    return buf.getvalue().encode("utf-8-sig"), name  # utf-8-sig — коректно відкривається в Excel