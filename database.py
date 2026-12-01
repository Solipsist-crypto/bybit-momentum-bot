"""PostgreSQL (asyncpg): схема, угоди, стан бота, статистика, календар."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import asyncpg

log = logging.getLogger("db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id               BIGSERIAL PRIMARY KEY,
    symbol           TEXT        NOT NULL,
    side             TEXT        NOT NULL,              -- Buy | Sell
    status           TEXT        NOT NULL DEFAULT 'open', -- open | closed
    entry_time       TIMESTAMPTZ NOT NULL,
    exit_time        TIMESTAMPTZ,
    entry_price      DOUBLE PRECISION NOT NULL,
    exit_price       DOUBLE PRECISION,
    initial_qty      DOUBLE PRECISION NOT NULL,
    remaining_qty    DOUBLE PRECISION NOT NULL,
    initial_stop     DOUBLE PRECISION NOT NULL,
    stop_price       DOUBLE PRECISION NOT NULL,
    r_value          DOUBLE PRECISION NOT NULL,          -- відстань входу до стопу (в ціні)
    risk_amount      DOUBLE PRECISION NOT NULL,          -- ризик в USDT
    tp1_price        DOUBLE PRECISION NOT NULL,
    tp1_order_id     TEXT,
    tp1_done         BOOLEAN     NOT NULL DEFAULT FALSE,
    max_favorable_r  DOUBLE PRECISION NOT NULL DEFAULT 0,
    pending_reason   TEXT,
    exit_reason      TEXT,
    pnl              DOUBLE PRECISION,
    pnl_r            DOUBLE PRECISION,
    duration_sec     BIGINT,
    equity_before    DOUBLE PRECISION,
    signal           JSONB,
    single_stage     BOOLEAN NOT NULL DEFAULT FALSE,  -- мін. лот: без часткового TP1
    risk_pct         DOUBLE PRECISION                 -- фактичний ризик (частка капіталу)
);
ALTER TABLE trades ADD COLUMN IF NOT EXISTS single_stage BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS risk_pct DOUBLE PRECISION;
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_trades_exit_time ON trades(exit_time);

CREATE TABLE IF NOT EXISTS daily_stats (
    day          DATE PRIMARY KEY,
    start_equity DOUBLE PRECISION,
    end_equity   DOUBLE PRECISION,
    pnl          DOUBLE PRECISION NOT NULL DEFAULT 0,
    trades       INTEGER NOT NULL DEFAULT 0,
    wins         INTEGER NOT NULL DEFAULT 0,
    losses       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bot_state (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS economic_events (
    id             BIGSERIAL PRIMARY KEY,
    title          TEXT        NOT NULL,
    currency       TEXT        NOT NULL,
    impact         TEXT        NOT NULL,
    event_time_utc TIMESTAMPTZ NOT NULL,
    fetched_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (title, currency, event_time_utc)
);
CREATE INDEX IF NOT EXISTS idx_events_time ON economic_events(event_time_utc);
"""

TRADE_COLUMNS = {
    "exit_time", "exit_price", "remaining_qty", "stop_price", "tp1_order_id", "tp1_done",
    "max_favorable_r", "pending_reason", "exit_reason", "pnl", "pnl_r", "duration_sec", "status",
}


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class Database:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=4, init=_init_conn, command_timeout=30)
        log.info("PostgreSQL підключено")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    async def init_schema(self) -> None:
        async with self.pool.acquire() as c:
            await c.execute(SCHEMA)
        log.info("Схему БД перевірено/створено")

    # ---------------- bot_state ----------------
    async def get_state(self, key: str, default: Any = None) -> Any:
        async with self.pool.acquire() as c:
            row = await c.fetchrow("SELECT value FROM bot_state WHERE key=$1", key)
        return row["value"] if row else default

    async def set_state(self, key: str, value: Any) -> None:
        async with self.pool.acquire() as c:
            await c.execute(
                """INSERT INTO bot_state(key, value, updated_at) VALUES($1, $2, NOW())
                   ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()""",
                key, value,
            )

    # ---------------- trades ----------------
    async def insert_trade(self, t: dict) -> int:
        async with self.pool.acquire() as c:
            return await c.fetchval(
                """INSERT INTO trades(symbol, side, status, entry_time, entry_price, initial_qty, remaining_qty,
                       initial_stop, stop_price, r_value, risk_amount, tp1_price, tp1_order_id, equity_before, signal,
                       single_stage, risk_pct)
                   VALUES($1,$2,'open',$3,$4,$5,$5,$6,$6,$7,$8,$9,$10,$11,$12,$13,$14) RETURNING id""",
                t["symbol"], t["side"], t["entry_time"], t["entry_price"], t["initial_qty"], t["initial_stop"],
                t["r_value"], t["risk_amount"], t["tp1_price"], t.get("tp1_order_id"), t.get("equity_before"),
                t.get("signal", {}), bool(t.get("single_stage", False)), t.get("risk_pct"),
            )

    async def update_trade(self, trade_id: int, **fields: Any) -> None:
        bad = set(fields) - TRADE_COLUMNS
        if bad:
            raise ValueError(f"Недозволені поля trades: {bad}")
        if not fields:
            return
        cols = list(fields)
        sets = ", ".join(f"{col}=${i + 2}" for i, col in enumerate(cols))
        async with self.pool.acquire() as c:
            await c.execute(f"UPDATE trades SET {sets} WHERE id=$1", trade_id, *[fields[k] for k in cols])

    async def get_open_trade(self, symbol: str) -> Optional[dict]:
        async with self.pool.acquire() as c:
            row = await c.fetchrow(
                "SELECT * FROM trades WHERE status='open' AND symbol=$1 ORDER BY id DESC LIMIT 1", symbol)
        return dict(row) if row else None

    async def closed_trades(self, limit: Optional[int] = None, symbol: Optional[str] = None) -> list[dict]:
        q = "SELECT * FROM trades WHERE status='closed'"
        args: tuple = ()
        if symbol is not None:
            q += " AND symbol=$1"
            args = (symbol,)
        q += " ORDER BY exit_time ASC"
        async with self.pool.acquire() as c:
            rows = await c.fetch(q, *args)
        out = [dict(r) for r in rows]
        return out[-limit:] if limit else out

    async def all_trades(self) -> list[dict]:
        async with self.pool.acquire() as c:
            rows = await c.fetch("SELECT * FROM trades ORDER BY id ASC")
        return [dict(r) for r in rows]

    async def realized_pnl_since(self, since: datetime) -> float:
        async with self.pool.acquire() as c:
            v = await c.fetchval(
                "SELECT COALESCE(SUM(pnl),0) FROM trades WHERE status='closed' AND exit_time >= $1", since)
        return float(v or 0.0)

    async def bump_daily_stats(self, day: date, pnl: float, start_equity: Optional[float], end_equity: float) -> None:
        win, loss = (1, 0) if pnl > 0 else (0, 1)
        async with self.pool.acquire() as c:
            await c.execute(
                """INSERT INTO daily_stats(day, start_equity, end_equity, pnl, trades, wins, losses)
                   VALUES($1,$2,$3,$4,1,$5,$6)
                   ON CONFLICT (day) DO UPDATE SET end_equity=EXCLUDED.end_equity,
                       pnl=daily_stats.pnl+EXCLUDED.pnl, trades=daily_stats.trades+1,
                       wins=daily_stats.wins+EXCLUDED.wins, losses=daily_stats.losses+EXCLUDED.losses""",
                day, start_equity, end_equity, pnl, win, loss,
            )

    # ---------------- economic_events ----------------
    async def upsert_events(self, events: list[dict]) -> int:
        if not events:
            return 0
        async with self.pool.acquire() as c:
            await c.executemany(
                """INSERT INTO economic_events(title, currency, impact, event_time_utc, fetched_at)
                   VALUES($1,$2,$3,$4,NOW())
                   ON CONFLICT (title, currency, event_time_utc) DO UPDATE SET fetched_at=NOW(), impact=EXCLUDED.impact""",
                [(e["title"], e["currency"], e["impact"], e["datetime_utc"]) for e in events],
            )
        return len(events)

    async def events_between(self, start: datetime, end: datetime) -> list[dict]:
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "SELECT * FROM economic_events WHERE event_time_utc BETWEEN $1 AND $2 ORDER BY event_time_utc",
                start, end)
        return [dict(r) for r in rows]

    async def count_events(self) -> int:
        async with self.pool.acquire() as c:
            return int(await c.fetchval("SELECT COUNT(*) FROM economic_events") or 0)

    async def purge_old_events(self, keep_days: int = 14) -> None:
        async with self.pool.acquire() as c:
            await c.execute("DELETE FROM economic_events WHERE event_time_utc < $1",
                            datetime.now(timezone.utc) - timedelta(days=keep_days))