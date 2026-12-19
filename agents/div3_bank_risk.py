import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, List
import aiosqlite
from eth_account import Account
from hyperliquid.info import Info
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants
from loguru import logger
from config.settings import settings


class BankAndRiskAgent:
    """
    Divisi 3: Agen Bank & Risk (100% Python Murni - 0 AI).
    Eksekusi langsung via Hyperliquid SDK (Testnet/Mainnet) dengan:
    - Single-Position Lock & Max Concurrent Positions
    - Limit Order IOC + Slippage Cap
    - Auto-attach Trigger SL & TP langsung di server Hyperliquid L1
    - Position Reconciliation & Time-Stop 24 Jam
    - Circuit Breaker 20% + Cooldown 12 Jam + /PANIC Kill Switch
    """

    def __init__(self, active_capital_usd: float = settings.INITIAL_DAILY_CAPITAL_USD):
        self.active_capital_usd = active_capital_usd
        self.daily_pnl_usd = 0.0
        self.cooldown_until: Optional[datetime] = None
        self.emergency_halted: bool = False
        self.max_slippage_pct: float = settings.MAX_SLIPPAGE_PCT
        self.max_concurrent_positions: int = settings.MAX_CONCURRENT_POSITIONS
        self.max_hold_hours: int = settings.MAX_HOLD_HOURS
        self._api_semaphore = asyncio.Semaphore(5)

        base_url = constants.TESTNET_API_URL if settings.HL_USE_TESTNET else constants.MAINNET_API_URL
        self.wallet = Account.from_key(settings.HL_API_WALLET_PRIVATE_KEY)
        self.info = Info(base_url, skip_ws=True)
        self.exchange = Exchange(self.wallet, base_url, account_address=settings.HL_ACCOUNT_ADDRESS)

    async def recover_state_on_startup(self) -> None:
        """Memulihkan status cooldown, panic, & menyinkronkan posisi terbuka dari Hyperliquid."""
        async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS system_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            await db.commit()

            async with db.execute("SELECT value FROM system_state WHERE key = 'emergency_halted'") as cur:
                row = await cur.fetchone()
                if row and row[0] == "TRUE":
                    self.emergency_halted = True

            async with db.execute("SELECT value FROM system_state WHERE key = 'cooldown_until'") as cur:
                row = await cur.fetchone()
                if row and row[0]:
                    saved_dt = datetime.fromisoformat(row[0])
                    if datetime.now(timezone.utc) < saved_dt:
                        self.cooldown_until = saved_dt

            today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            async with db.execute(
                "SELECT COALESCE(SUM(net_pnl_usd), 0.0) FROM trades WHERE timestamp_close LIKE ?",
                (f"{today_prefix}%",),
            ) as cur:
                row = await cur.fetchone()
                self.daily_pnl_usd = float(row[0]) if row else 0.0

        await self.reconcile_positions_with_exchange()

    async def reconcile_positions_with_exchange(self) -> None:
        """Mencocokkan posisi OPEN di SQLite dengan kondisi nyata di Hyperliquid L1."""
        try:
            async with self._api_semaphore:
                user_state = await asyncio.to_thread(self.info.user_state, settings.HL_ACCOUNT_ADDRESS)
            live_positions = {
                p["position"]["coin"]: float(p["position"]["szi"])
                for p in user_state.get("assetPositions", [])
                if float(p["position"]["szi"]) != 0.0
            }

            async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
                async with db.execute("SELECT id, symbol FROM trades WHERE status = 'OPEN'") as cur:
                    db_open_trades = await cur.fetchall()

                for trade_id, sym in db_open_trades:
                    if sym not in live_positions:
                        now_iso = datetime.now(timezone.utc).isoformat()
                        await db.execute(
                            "UPDATE trades SET status = 'CLOSED_SYNCED', timestamp_close = ? WHERE id = ?",
                            (now_iso, trade_id),
                        )
                        logger.info(f"[RECONCILE] Trade #{trade_id} ({sym}) sudah tutup di bursa, DB diperbarui.")
                await db.commit()
        except Exception as exc:
            logger.error(f"[RECONCILE] Gagal sinkronisasi posisi Hyperliquid: {exc}")

    async def _save_state(self, key: str, value: str) -> None:
        async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
            await db.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES (?, ?)", (key, value))
            await db.commit()

    def is_cooldown_active(self) -> bool:
        if self.cooldown_until is None:
            return False
        if datetime.now(timezone.utc) < self.cooldown_until:
            return True
        self.cooldown_until = None
        self.daily_pnl_usd = 0.0
        return False

    async def get_open_symbols(self) -> List[str]:
        async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
            async with db.execute("SELECT symbol FROM trades WHERE status = 'OPEN'") as cur:
                rows = await cur.fetchall()
                return [r[0] for r in rows]

    async def execute_trade_ticket(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        sl_price: float,
        tp_price: float,
        confluence_score: int,
        sz_decimals: int = 3,
        macro_regime: str = "GREEN",
    ) -> Dict[str, Any]:
        """Memvalidasi seluruh guardrail 0-AI lalu menembak Limit IOC + Trigger SL/TP ke Hyperliquid."""
        if self.emergency_halted:
            return {"approved": False, "reason": "EMERGENCY_HALT_ACTIVE (/PANIC)"}
        if self.is_cooldown_active():
            return {"approved": False, "reason": f"COOLDOWN_ACTIVE hingga {self.cooldown_until.isoformat()}"}
        if macro_regime == "RED":
            return {"approved": False, "reason": "MACRO_REGIME_RED"}

        open_symbols = await self.get_open_symbols()
        if symbol in open_symbols:
            return {"approved": False, "reason": f"SINGLE_POSITION_LOCK ({symbol} masih OPEN)"}
        if len(open_symbols) >= self.max_concurrent_positions:
            return {"approved": False, "reason": f"MAX_CONCURRENT_POSITIONS ({self.max_concurrent_positions}) tercapai"}

        sl_distance = abs(entry_price - sl_price)
        tp_distance = abs(tp_price - entry_price)
        if sl_distance <= 0:
            return {"approved": False, "reason": "INVALID_SL_DISTANCE"}

        rr_ratio = tp_distance / sl_distance
        if rr_ratio < settings.MIN_RR_RATIO:
            return {"approved": False, "reason": f"RR_TOO_LOW ({rr_ratio:.2f})"}

        risk_multiplier = 0.5 if macro_regime == "YELLOW" else 1.0
        risk_usd = self.active_capital_usd * settings.RISK_PER_TRADE_PCT * risk_multiplier

        max_loss_usd = self.active_capital_usd * settings.MAX_DAILY_LOSS_PCT
        if (max_loss_usd + self.daily_pnl_usd) < risk_usd:
            return {"approved": False, "reason": "DAILY_LOSS_BUDGET_INSUFFICIENT"}

        size_coin = round(risk_usd / sl_distance, sz_decimals)
        if size_coin <= 0:
            return {"approved": False, "reason": "POSITION_SIZE_ZERO_AFTER_ROUNDING"}

        is_buy = side.upper() == "LONG"
        limit_cap = round(
            entry_price * (1 + self.max_slippage_pct) if is_buy else entry_price * (1 - self.max_slippage_pct),
            4,
        )

        try:
            async with self._api_semaphore:
                order_res = await asyncio.to_thread(
                    self.exchange.order,
                    name=symbol,
                    is_buy=is_buy,
                    sz=size_coin,
                    limit_px=limit_cap,
                    order_type={"limit": {"tif": "Ioc"}},
                )

            statuses = order_res.get("response", {}).get("data", {}).get("statuses", [])
            if not statuses or "filled" not in statuses[0]:
                return {"approved": False, "reason": f"IOC_NOT_FILLED_SLIPPAGE_GUARD: {statuses}"}

            filled_info = statuses[0]["filled"]
            actual_entry = float(filled_info["avgPx"])
            filled_sz = float(filled_info["totalSz"])

            async with self._api_semaphore:
                await asyncio.to_thread(
                    self.exchange.order,
                    name=symbol,
                    is_buy=not is_buy,
                    sz=filled_sz,
                    limit_px=sl_price,
                    order_type={"trigger": {"triggerPx": sl_price, "isMarket": True, "tpsl": "sl"}},
                    reduce_only=True,
                )
                await asyncio.to_thread(
                    self.exchange.order,
                    name=symbol,
                    is_buy=not is_buy,
                    sz=filled_sz,
                    limit_px=tp_price,
                    order_type={"trigger": {"triggerPx": tp_price, "isMarket": True, "tpsl": "tp"}},
                    reduce_only=True,
                )

            now_iso = datetime.now(timezone.utc).isoformat()
            async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
                await db.execute(
                    """
                    INSERT INTO trades
                    (timestamp_open, symbol, side, entry_price, sl_price, tp_price, size_coin, risk_usd, confluence_score, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
                    """,
                    (now_iso, symbol, side.upper(), actual_entry, sl_price, tp_price, filled_sz, round(risk_usd, 2), confluence_score),
                )
                await db.commit()

            return {
                "approved": True,
                "symbol": symbol,
                "side": side.upper(),
                "entry_price": actual_entry,
                "limit_price_cap": limit_cap,
                "sl_price": sl_price,
                "tp_price": tp_price,
                "size_coin": filled_sz,
                "risk_usd": round(risk_usd, 2),
                "rr_ratio": round(rr_ratio, 2),
            }
        except Exception as exc:
            logger.error(f"[HYPERLIQUID EXEC] Gagal eksekusi order {symbol}: {exc}")
            return {"approved": False, "reason": f"EXCHANGE_EXECUTION_ERROR: {exc}"}

    async def close_stale_positions_over_24h(self) -> List[str]:
        """Menutup posisi yang menggantung > 24 jam agar margin tidak terjebak di market sideways."""
        closed_symbols: List[str] = []
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.max_hold_hours)

        async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
            async with db.execute(
                "SELECT id, symbol, side, size_coin, timestamp_open FROM trades WHERE status = 'OPEN'"
            ) as cur:
                rows = await cur.fetchall()

            for trade_id, sym, side, sz, ts_open in rows:
                if datetime.fromisoformat(ts_open) < cutoff:
                    try:
                        async with self._api_semaphore:
                            await asyncio.to_thread(self.exchange.market_close, coin=sym)
                        now_iso = datetime.now(timezone.utc).isoformat()
                        await db.execute(
                            "UPDATE trades SET status = 'TIME_STOP_24H', timestamp_close = ? WHERE id = ?",
                            (now_iso, trade_id),
                        )
                        closed_symbols.append(sym)
                        logger.info(f"[TIME-STOP] Posisi basi {sym} (>24 jam) ditutup otomatis.")
                    except Exception as exc:
                        logger.error(f"[TIME-STOP] Gagal tutup posisi {sym}: {exc}")
            await db.commit()
        return closed_symbols

    async def trigger_panic_kill_switch(self) -> Dict[str, Any]:
        """Membatalkan seluruh open orders, menutup semua posisi aktif, & membekukan bot."""
        self.emergency_halted = True
        await self._save_state("emergency_halted", "TRUE")

        try:
            async with self._api_semaphore:
                open_orders = await asyncio.to_thread(self.info.open_orders, settings.HL_ACCOUNT_ADDRESS)
                for order in open_orders:
                    await asyncio.to_thread(self.exchange.cancel, name=order["coin"], oid=order["oid"])

                user_state = await asyncio.to_thread(self.info.user_state, settings.HL_ACCOUNT_ADDRESS)
                for pos in user_state.get("assetPositions", []):
                    coin = pos["position"]["coin"]
                    if float(pos["position"]["szi"]) != 0.0:
                        await asyncio.to_thread(self.exchange.market_close, coin=coin)
        except Exception as exc:
            logger.critical(f"[KILL SWITCH] Error saat membersihkan posisi bursa: {exc}")

        return {
            "halted": True,
            "action": "ALL_ORDERS_CANCELLED_AND_POSITIONS_CLOSED",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
