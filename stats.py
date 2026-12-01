"""Статистика по закритих угодах."""
from __future__ import annotations


def compute_stats(trades: list[dict]) -> dict:
    pnls = [float(t["pnl"] or 0.0) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit, gross_loss = sum(wins), -sum(losses)
    rs = [float(t["pnl_r"]) for t in trades if t.get("pnl_r") is not None]
    return {
        "n": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / len(pnls) * 100.0) if pnls else 0.0,
        "total_pnl": sum(pnls),
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0),
        "avg_win": (gross_profit / len(wins)) if wins else 0.0,
        "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
        "expectancy_r": (sum(rs) / len(rs)) if rs else 0.0,
    }
