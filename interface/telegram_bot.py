from typing import Callable, Dict, Any, Awaitable
import aiosqlite
from aiogram import Dispatcher, Router, F, BaseMiddleware
from aiogram.filters import Command
from aiogram.types import Message, TelegramObject
from loguru import logger

from config.settings import settings
from agents.div3_bank_risk import BankAndRiskAgent
from agents.div5_qc_ops import QCOpsAgent


class AdminOnlyMiddleware(BaseMiddleware):
    """Middleware Keamanan: Hanya merespons pesan dari ADMIN_TELEGRAM_ID."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id != settings.ADMIN_TELEGRAM_ID:
            logger.warning(f"[SECURITY] Akses ditolak dari user tidak dikenal: {getattr(user, 'id', 'UNKNOWN')}")
            return None
        return await handler(event, data)


def setup_telegram_handlers(
    bank: BankAndRiskAgent,
    ops: QCOpsAgent,
    get_macro_regime: Callable[[], str],
) -> Dispatcher:
    dp = Dispatcher()
    router = Router()
    router.message.middleware(AdminOnlyMiddleware())

    @router.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        mode_str = "TESTNET" if settings.HL_USE_TESTNET else "MAINNET LIVE"
        await message.answer(
            f"⚡ <b>CRYPTONE AGENT COMMAND CENTER ({mode_str})</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "• <code>/bank</code>   — Cek saldo aktif, posisi terbuka, & total brankas\n"
            "• <code>/panic</code>  — 🚨 KILL SWITCH (Cancel semua order & close posisi)\n"
            "• <code>/resume</code> — Buka kunci sistem setelah mode /panic\n\n"
            "💬 <i>Atau ketik pesan bebas kapan saja untuk ngobrol & cek kondisi kantor ke J.A.R.V.I.S.</i>",
            parse_mode="HTML",
        )

    @router.message(Command("bank"))
    async def cmd_bank(message: Message) -> None:
        open_symbols = await bank.get_open_symbols()
        vault_total = 0.0
        ops_total = 0.0

        async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
            async with db.execute(
                "SELECT COALESCE(SUM(vault_usdc_50), 0.0), COALESCE(SUM(ops_fund_20), 0.0) FROM vault_ledger"
            ) as cur:
                row = await cur.fetchone()
                if row:
                    vault_total = float(row[0])
                    ops_total = float(row[1])

        status_str = (
            "🚨 EMERGENCY HALT (/PANIC)"
            if bank.emergency_halted
            else ("🔴 COOLDOWN 12 JAM" if bank.is_cooldown_active() else "🟢 AKTIF & NORMAL")
        )
        open_str = ", ".join(open_symbols) if open_symbols else "Tidak ada"

        await message.answer(
            "🏦 <b>STATUS BRANKAS & GUARDRAIL | CRYPTONE BANK</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Status Sistem   : <b>{status_str}</b>\n"
            f"• Cuaca Makro     : <b>{get_macro_regime()}</b>\n"
            f"• Modal Aktif     : <b>${bank.active_capital_usd:.2f}</b>\n"
            f"• Net PnL Harian  : <b>${bank.daily_pnl_usd:+.2f}</b>\n"
            f"• Posisi Terbuka  : <code>{open_str}</code> (Maks {bank.max_concurrent_positions})\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💰 <b>AKUMULASI AUTO-SIPHONING:</b>\n"
            f"• Brankas USDC (50%) : <b>${vault_total:.2f}</b>\n"
            f"• Kas Ops API (20%)  : <b>${ops_total:.2f}</b>",
            parse_mode="HTML",
        )

    @router.message(Command("panic"))
    async def cmd_panic(message: Message) -> None:
        await message.answer(
            "🚨 <b>MENGAKTIFKAN KILL SWITCH...</b> Membersihkan seluruh order & posisi di Hyperliquid...",
            parse_mode="HTML",
        )
        res = await bank.trigger_panic_kill_switch()
        await message.answer(
            "🛑 <b>SYSTEM HALTED (/PANIC AKTIF)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Aksi   : <code>{res['action']}</code>\n"
            f"• Waktu  : {res['timestamp']}\n\n"
            "Eksekusi trading dibekukan permanen hingga kamu mengirim perintah <code>/resume</code>.",
            parse_mode="HTML",
        )

    @router.message(Command("resume"))
    async def cmd_resume(message: Message) -> None:
        if not bank.emergency_halted:
            await message.answer("🟢 Sistem sudah dalam keadaan aktif (tidak sedang terkunci /panic).")
            return
        bank.emergency_halted = False
        await bank._save_state("emergency_halted", "FALSE")
        logger.info("[COMMAND] CEO membuka kembali kunci emergency_halted via /resume.")
        await message.answer(
            "✅ <b>SISTEM DIBUKA KEMBALI</b>\n"
            "Status <code>/PANIC</code> telah dinonaktifkan. Radar dan eksekutor kembali beroperasi normal.",
            parse_mode="HTML",
        )

    @router.message(F.text)
    async def handle_jarvis_chat(message: Message) -> None:
        """Router chat bebas dua arah ke J.A.R.V.I.S. dengan data kantor real-time."""
        if not message.text:
            return
        reply = await ops.chat_with_jarvis(
            user_message=message.text,
            macro_regime=get_macro_regime(),
        )
        await message.answer(reply)

    dp.include_router(router)
    return dp
