from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, status

from ai_engine import AISignalError, build_signal
from broker import BrokerExecutionError, close_order, place_order
from db import get_connection


class TradingConfigError(RuntimeError):
    pass


_scheduler_tasks: dict[int, asyncio.Task] = {}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _live_trading_enabled() -> bool:
    return os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"


def _validate_mode(mode: str) -> str:
    normalized = mode.lower()
    if normalized not in {"paper", "live"}:
        raise HTTPException(status_code=400, detail="Mode deve ser 'paper' ou 'live'.")
    if normalized == "live" and not _live_trading_enabled():
        raise HTTPException(
            status_code=400,
            detail="Modo live desabilitado. Ative LIVE_TRADING_ENABLED=true apos validar em paper trading.",
        )
    return normalized


def upsert_trading_bot(user_id: int, payload) -> dict[str, Any]:
    mode = _validate_mode(payload.mode)
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM trading_bots WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        values = (
            payload.symbol.upper(),
            payload.timeframe,
            mode,
            int(payload.auto_trading_enabled),
            payload.capital_per_trade,
            payload.max_open_positions,
            payload.stop_loss_pct,
            payload.take_profit_pct,
            payload.polling_interval_seconds,
            payload.ai_provider.lower(),
            payload.broker_provider.lower(),
            user_id,
        )

        if existing:
            conn.execute(
                """
                UPDATE trading_bots
                SET symbol = ?,
                    timeframe = ?,
                    mode = ?,
                    auto_trading_enabled = ?,
                    capital_per_trade = ?,
                    max_open_positions = ?,
                    stop_loss_pct = ?,
                    take_profit_pct = ?,
                    polling_interval_seconds = ?,
                    ai_provider = ?,
                    broker_provider = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?
                """,
                values,
            )
            bot_id = existing["id"]
        else:
            cursor = conn.execute(
                """
                INSERT INTO trading_bots (
                    user_id, symbol, timeframe, mode, status, auto_trading_enabled,
                    capital_per_trade, max_open_positions, stop_loss_pct, take_profit_pct,
                    polling_interval_seconds, ai_provider, broker_provider
                )
                VALUES (?, ?, ?, ?, 'idle', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    payload.symbol.upper(),
                    payload.timeframe,
                    mode,
                    int(payload.auto_trading_enabled),
                    payload.capital_per_trade,
                    payload.max_open_positions,
                    payload.stop_loss_pct,
                    payload.take_profit_pct,
                    payload.polling_interval_seconds,
                    payload.ai_provider.lower(),
                    payload.broker_provider.lower(),
                ),
            )
            bot_id = cursor.lastrowid

        conn.execute(
            """
            INSERT INTO bot_jobs (bot_id, is_running, updated_at)
            VALUES (?, 0, CURRENT_TIMESTAMP)
            ON CONFLICT(bot_id) DO NOTHING
            """,
            (bot_id,),
        )
        bot = conn.execute("SELECT * FROM trading_bots WHERE id = ?", (bot_id,)).fetchone()
    return dict(bot)


def get_trading_bot(user_id: int):
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM trading_bots WHERE user_id = ?",
            (user_id,),
        ).fetchone()


def _ensure_bot(user_id: int):
    bot = get_trading_bot(user_id)
    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Configure o robo antes de iniciar operacoes automaticas.",
        )
    return bot


def _open_positions_count(conn, bot_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS total FROM trades WHERE bot_id = ? AND status = 'open'",
        (bot_id,),
    ).fetchone()
    return int(row["total"])


def save_market_snapshot(user_id: int, bot_id: int | None, bot, payload):
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO market_snapshots (
                user_id, bot_id, symbol, timeframe, price, trend_strength,
                ai_confidence, volatility_index, source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                bot_id,
                bot["symbol"] if bot else "UNKNOWN",
                bot["timeframe"] if bot else "15m",
                payload.price,
                payload.trend_strength,
                payload.ai_confidence,
                payload.volatility_index,
                payload.source,
            ),
        )
        snapshot = conn.execute(
            "SELECT * FROM market_snapshots WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
    return snapshot


def get_latest_snapshot(user_id: int, bot_id: int | None):
    with get_connection() as conn:
        if bot_id is None:
            return conn.execute(
                """
                SELECT * FROM market_snapshots
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return conn.execute(
            """
            SELECT * FROM market_snapshots
            WHERE user_id = ? AND bot_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (user_id, bot_id),
        ).fetchone()


def _create_trade(conn, user_id: int, bot, signal: dict[str, Any]) -> None:
    quantity = round(bot["capital_per_trade"] / signal["price"], 8)
    stop_loss_price = round(signal["price"] * (1 - bot["stop_loss_pct"] / 100), 6)
    take_profit_price = round(signal["price"] * (1 + bot["take_profit_pct"] / 100), 6)
    broker_order_id = place_order(
        bot,
        {
            "side": "buy",
            "quantity": quantity,
            "price": signal["price"],
        },
    )

    conn.execute(
        """
        INSERT INTO trades (
            user_id, bot_id, symbol, side, quantity, entry_price, current_price,
            stop_loss_price, take_profit_price, status, mode, entry_reason, broker_order_id
        )
        VALUES (?, ?, ?, 'buy', ?, ?, ?, ?, ?, 'open', ?, ?, ?)
        """,
        (
            user_id,
            bot["id"],
            bot["symbol"],
            quantity,
            signal["price"],
            signal["price"],
            stop_loss_price,
            take_profit_price,
            bot["mode"],
            signal["reason"],
            broker_order_id,
        ),
    )


def _close_trade(conn, bot, trade_id: int, price: float, reason: str) -> None:
    trade = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    close_order(bot, trade)
    pnl_percent = round(((price - trade["entry_price"]) / trade["entry_price"]) * 100, 4)
    conn.execute(
        """
        UPDATE trades
        SET current_price = ?,
            exit_price = ?,
            pnl_percent = ?,
            status = 'closed',
            exit_reason = ?,
            closed_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (price, price, pnl_percent, reason, trade_id),
    )


def _update_open_trades(conn, bot, market_price: float) -> list[dict[str, Any]]:
    trades = conn.execute(
        "SELECT * FROM trades WHERE bot_id = ? AND status = 'open'",
        (bot["id"],),
    ).fetchall()
    closed = []
    for trade in trades:
        pnl_percent = round(((market_price - trade["entry_price"]) / trade["entry_price"]) * 100, 4)
        conn.execute(
            """
            UPDATE trades
            SET current_price = ?,
                pnl_percent = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (market_price, pnl_percent, trade["id"]),
        )

        if market_price <= trade["stop_loss_price"]:
            _close_trade(conn, bot, trade["id"], market_price, "Stop loss acionado automaticamente.")
            closed.append({"trade_id": trade["id"], "reason": "stop_loss"})
        elif market_price >= trade["take_profit_price"]:
            _close_trade(conn, bot, trade["id"], market_price, "Take profit executado automaticamente.")
            closed.append({"trade_id": trade["id"], "reason": "take_profit"})

    return closed


def _snapshot_to_dict(snapshot) -> dict[str, Any]:
    return {
        "price": snapshot["price"],
        "trend_strength": snapshot["trend_strength"],
        "ai_confidence": snapshot["ai_confidence"],
        "volatility_index": snapshot["volatility_index"],
        "source": snapshot["source"],
    }


def _set_job_state(bot_id: int, is_running: bool, last_error: str | None = None, ran: bool = False) -> None:
    now = _utc_now()
    next_run = now + timedelta(seconds=5)
    with get_connection() as conn:
        interval_row = conn.execute(
            "SELECT polling_interval_seconds FROM trading_bots WHERE id = ?",
            (bot_id,),
        ).fetchone()
        if interval_row:
            next_run = now + timedelta(seconds=int(interval_row["polling_interval_seconds"]))
        conn.execute(
            """
            INSERT INTO bot_jobs (bot_id, is_running, last_run_at, next_run_at, last_error, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(bot_id) DO UPDATE SET
                is_running = excluded.is_running,
                last_run_at = CASE WHEN ? THEN excluded.last_run_at ELSE bot_jobs.last_run_at END,
                next_run_at = excluded.next_run_at,
                last_error = excluded.last_error,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                bot_id,
                int(is_running),
                now.isoformat(),
                next_run.isoformat(),
                last_error,
                int(ran),
            ),
        )


def get_scheduler_status(bot_id: int):
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT j.*, b.polling_interval_seconds
            FROM bot_jobs j
            JOIN trading_bots b ON b.id = j.bot_id
            WHERE j.bot_id = ?
            """,
            (bot_id,),
        ).fetchone()


def run_trading_cycle(user_id: int, snapshot_payload=None) -> dict[str, Any]:
    bot = _ensure_bot(user_id)

    if not bot["auto_trading_enabled"]:
        raise HTTPException(status_code=400, detail="Ative o auto trading antes de rodar o ciclo.")

    snapshot = snapshot_payload
    if snapshot is None:
        snapshot = get_latest_snapshot(user_id, bot["id"])
        if not snapshot:
            raise HTTPException(
                status_code=400,
                detail="Envie um snapshot de mercado antes de iniciar o robo automatico.",
            )
        snapshot_data = _snapshot_to_dict(snapshot)
    else:
        stored_snapshot = save_market_snapshot(user_id, bot["id"], bot, snapshot_payload)
        snapshot_data = _snapshot_to_dict(stored_snapshot)

    try:
        signal = build_signal(snapshot_data, bot["ai_provider"])
    except AISignalError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    with get_connection() as conn:
        try:
            closed = _update_open_trades(conn, bot, snapshot_data["price"])
            open_positions = _open_positions_count(conn, bot["id"])
            action = signal["action"]
            reason = signal["reason"]

            if not closed and signal["signal"] == "buy" and open_positions < bot["max_open_positions"]:
                _create_trade(conn, user_id, bot, signal)
                action = "opened_trade"
                status_text = "running"
            elif closed:
                action = "closed_trade"
                reason = "Posicao encerrada automaticamente por regra de risco."
                status_text = "running"
            else:
                status_text = "monitoring"
        except BrokerExecutionError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        conn.execute(
            """
            UPDATE trading_bots
            SET status = ?,
                last_signal = ?,
                last_signal_reason = ?,
                last_market_price = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status_text, signal["signal"], signal["reason"], snapshot_data["price"], bot["id"]),
        )

        updated_bot = conn.execute(
            "SELECT * FROM trading_bots WHERE id = ?",
            (bot["id"],),
        ).fetchone()

    _set_job_state(bot["id"], is_running=bot["auto_trading_enabled"], last_error=None, ran=True)
    return {
        "bot_id": updated_bot["id"],
        "action": action,
        "signal": signal["signal"],
        "reason": reason,
        "market_price": snapshot_data["price"],
        "mode": updated_bot["mode"],
    }


def list_trades(user_id: int, status_filter: str):
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT * FROM trades
            WHERE user_id = ? AND status = ?
            ORDER BY updated_at DESC, opened_at DESC
            """,
            (user_id, status_filter),
        ).fetchall()


def serialize_trade(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "symbol": row["symbol"],
        "side": row["side"],
        "quantity": row["quantity"],
        "entry_price": row["entry_price"],
        "current_price": row["current_price"],
        "stop_loss_price": row["stop_loss_price"],
        "take_profit_price": row["take_profit_price"],
        "status": row["status"],
        "pnl_percent": row["pnl_percent"],
        "opened_at": row["opened_at"],
        "closed_at": row["closed_at"],
    }


def serialize_snapshot(row) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": row["id"],
        "symbol": row["symbol"],
        "timeframe": row["timeframe"],
        "price": row["price"],
        "trend_strength": row["trend_strength"],
        "ai_confidence": row["ai_confidence"],
        "volatility_index": row["volatility_index"],
        "source": row["source"],
        "created_at": row["created_at"],
    }


def serialize_scheduler(row) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "is_running": bool(row["is_running"]),
        "polling_interval_seconds": row["polling_interval_seconds"],
        "last_run_at": row["last_run_at"],
        "next_run_at": row["next_run_at"],
        "last_error": row["last_error"],
    }


async def _scheduler_loop(user_id: int, bot_id: int):
    while True:
        bot = _ensure_bot(user_id)
        if not bot["auto_trading_enabled"]:
            _set_job_state(bot_id, is_running=False, last_error="Auto trading desativado.", ran=False)
            break

        try:
            run_trading_cycle(user_id)
            _set_job_state(bot_id, is_running=True, last_error=None, ran=True)
        except Exception as exc:
            _set_job_state(bot_id, is_running=True, last_error=str(exc), ran=True)

        await asyncio.sleep(int(bot["polling_interval_seconds"]))


def start_scheduler(user_id: int, loop: asyncio.AbstractEventLoop) -> dict[str, Any]:
    bot = _ensure_bot(user_id)
    if bot["id"] in _scheduler_tasks and not _scheduler_tasks[bot["id"]].done():
        return serialize_scheduler(get_scheduler_status(bot["id"]))

    _set_job_state(bot["id"], is_running=True, last_error=None, ran=False)
    _scheduler_tasks[bot["id"]] = loop.create_task(_scheduler_loop(user_id, bot["id"]))
    return serialize_scheduler(get_scheduler_status(bot["id"]))


def stop_scheduler(user_id: int) -> dict[str, Any]:
    bot = _ensure_bot(user_id)
    task = _scheduler_tasks.get(bot["id"])
    if task and not task.done():
        task.cancel()
    _set_job_state(bot["id"], is_running=False, last_error=None, ran=False)
    return serialize_scheduler(get_scheduler_status(bot["id"]))
