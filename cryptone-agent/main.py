import asyncio
import os
import sys
from datetime import datetime, timezone
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram import Bot
from loguru import logger

from config.settings import settings
from core.database import init_db
from core.llm_router import LLMRouter
from agents.div1_intelligence import IntelligenceAgent
from agents.div2_quant_trader import QuantTraderAgent
from agents.div3_bank_risk import BankAndRiskAgent
from agents.div4_creator import ContentCreatorAgent
from agents.div5_qc_ops import QCOpsAgent
from interface.telegram_bot import setup_telegram_handlers


def setup_secure_logging() -> None:
    """Konfigurasi structured logging dengan penyensoran rahasia (API Key & Private Key)."""
    os.makedirs("logs", exist_ok=True)
    secrets_to_mask = [
        settings.TELEGRAM_BOT_TOKEN,
        settings.GEMINI_API_KEY,
        settings.GROQ_API_KEY,
        settings.HL_API_WALLET_PRIVATE_KEY,
    ]

    def mask_secrets(record):
        msg = record["message"]
        for secret in secrets_to_mask:
            if secret and secret in msg:
                msg = msg.replace(secret, "***REDACTED***")
        record["message"] = msg
        return True

    logger.remove()
    logger.add(
        sys.stdout,
        level="INFO",
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level:<8}</level> | {message}",
        filter=mask_secrets,
    )
    logger.add(
        "logs/cryptone_{time:YYYY-MM-DD}.log",
        rotation="00:00",
        retention="14 days",
        level="INFO",
        filter=mask_secrets,
    )


async def run_trading_pipeline(
    intel: IntelligenceAgent,
    trader: QuantTraderAgent,
    bank: BankAndRiskAgent,
    creator: ContentCreatorAgent,
    ops: QCOpsAgent,
    bot: Bot,
) -> None:
    """Alur estafet otonom: Intelligence -> Quant Trader -> Bank & Risk -> Content Creator."""
    if bank.emergency_halted or bank.is_cooldown_active():
        return

    candidates = await intel.scan_all_candidates()
    if not candidates:
        return

    for signal in candidates:
        px = signal["mark_price"]
        ext = signal["structural_extreme"]

        if signal["side"] == "LONG":
            sl_est = round(ext * 0.9975, 4)
            tp_est = round(px + (abs(px - sl_est) * 2.3), 4)
        else:
            sl_est = round(ext * 1.0025, 4)
            tp_est = round(px - (abs(sl_est - px) * 2.3), 4)

        signal_payload = {
            **signal,
            "suggested_entry": px,
            "suggested_sl": sl_est,
            "suggested_tp": tp_est,
        }

        proposal = await trader.evaluate_setup(signal_payload)
        if not proposal.get("valid"):
            continue

        ticket = await bank.execute_trade_ticket(
            symbol=proposal["symbol"],
            side=proposal["side"],
            entry_price=proposal["entry_price"],
            sl_price=proposal["sl_price"],
            tp_price=proposal["tp_price"],
            confluence_score=signal["score"],
            sz_decimals=signal["sz_decimals"],
            macro_regime=intel.macro_regime,
        )

        if ticket.get("approved"):
            mode_label = "TESTNET" if settings.HL_USE_TESTNET else "MAINNET LIVE"
            await bot.send_message(
                chat_id=settings.ADMIN_TELEGRAM_ID,
                text=(
                    f"🟢 <b>EKSEKUSI ORDER [{mode_label}] | {ticket['symbol']}-PERP</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• Arah & Skor   : <b>{ticket['side']}</b> (Konfluensi {signal['score']}/4)\n"
                    f"• Entry Filled  : ${ticket['entry_price']} (Cap: ${ticket['limit_price_cap']})\n"
                    f"• Stop-Loss     : ${ticket['sl_price']} (Terpasang di L1)\n"
                    f"• Take-Profit   : ${ticket['tp_price']} (RR 1:{ticket['rr_ratio']})\n"
                    f"• Ukuran & Risk : {ticket['size_coin']} {ticket['symbol']} (${ticket['risk_usd']})\n\n"
                    f"💡 <i>{proposal.get('core_thesis', signal['summary'])}</i>"
                ),
                parse_mode="HTML",
            )

            try:
                raw_draft = await creator.create_content_package(
                    trigger_context=(
                        f"Fenomena pasar pada {ticket['symbol']} ({ticket['side']}): "
                        f"{signal['summary']}. Jelaskan psikologi di baliknya tanpa menyebut nominal uang."
                    )
                )
                qc_res = await ops.audit_content(raw_draft)
                if qc_res.get("approved"):
                    await bot.send_message(
                        chat_id=settings.ADMIN_TELEGRAM_ID,
                        text=(
                            f"✍️ <b>PAKET KONTEN LOLOS QC | Siska & Zaskia</b>\n"
                            f"<i>Tone: {raw_draft.get('tone_used')}</i>\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"<b>🐦 DRAF X:</b>\n{raw_draft['draft_x']}\n\n"
                            f"<b>🧵 DRAF THREADS:</b>\n{raw_draft['draft_threads']}\n\n"
                            f"<b>📸 IDE VISUAL DSLR (1:1):</b>\n<code>{raw_draft['visual_prompt']}</code>"
                        ),
                        parse_mode="HTML",
                    )
            except Exception as exc:
                logger.warning(f"[CONTENT PIPELINE] Gagal membuat draf pasca-trade: {exc}")

            break


async def send_daily_closing_report(bank: BankAndRiskAgent, bot: Bot) -> None:
    """Laporan tutup buku harian otomatis pukul 23:59 WIB (16:59 UTC)."""
    guardrail_status = (
        "🚨 PANIC HALT"
        if bank.emergency_halted
        else ("🔴 COOLDOWN 12J" if bank.is_cooldown_active() else "🟢 NORMAL")
    )
    await bot.send_message(
        chat_id=settings.ADMIN_TELEGRAM_ID,
        text=(
            "🏦 <b>LAPORAN TUTUP BUKU HARIAN | CRYPTONE BANK</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Tanggal (UTC)   : {datetime.now(timezone.utc).strftime('%Y-%m-%d')}\n"
            f"• Modal Aktif     : <b>${bank.active_capital_usd:.2f}</b>\n"
            f"• Net PnL Harian  : <b>${bank.daily_pnl_usd:+.2f}</b>\n"
            f"• Status Guardrail: {guardrail_status}"
        ),
        parse_mode="HTML",
    )


async def main() -> None:
    setup_secure_logging()
    logger.info("Memulai inisialisasi Cryptone Agent (5 Divisi)...")

    await init_db()

    llm_router = LLMRouter()
    intel = IntelligenceAgent()
    await intel.refresh_macro_and_onchain()
    await intel.refresh_dynamic_watchlist()

    trader = QuantTraderAgent(llm_router)
    bank = BankAndRiskAgent()
    await bank.recover_state_on_startup()

    creator = ContentCreatorAgent(llm_router)
    ops = QCOpsAgent(llm_router, bank)

    bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
    dp = setup_telegram_handlers(bank, ops, lambda: intel.macro_regime)

    ws_task = asyncio.create_task(intel.start_websocket_stream())

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        run_trading_pipeline,
        "interval",
        seconds=30,
        args=[intel, trader, bank, creator, ops, bot],
        max_instances=1,
    )
    scheduler.add_job(intel.refresh_macro_and_onchain, "interval", minutes=30)
    scheduler.add_job(intel.refresh_dynamic_watchlist, "interval", hours=1)
    scheduler.add_job(bank.reconcile_positions_with_exchange, "interval", minutes=5)
    scheduler.add_job(bank.close_stale_positions_over_24h, "interval", minutes=15)
    scheduler.add_job(send_daily_closing_report, "cron", hour=16, minute=59, args=[bank, bot])
    scheduler.start()

    mode_str = "HYPERLIQUID TESTNET" if settings.HL_USE_TESTNET else "HYPERLIQUID MAINNET LIVE"
    await bot.send_message(
        chat_id=settings.ADMIN_TELEGRAM_ID,
        text=(
            f"⚡ <b>Cryptone Agent Online ({mode_str})</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Watchlist Likuid : <code>{', '.join(intel.watchlist)}</code>\n"
            f"• Cuaca Makro      : <b>{intel.macro_regime}</b> | Bias: <b>{intel.onchain_bias}</b>\n"
            f"• Modal Aktif      : <b>${bank.active_capital_usd:.2f}</b>\n"
            f"• Status Guardrail : {'🔴 COOLDOWN' if bank.is_cooldown_active() else '🟢 SIAP'}"
        ),
        parse_mode="HTML",
    )

    try:
        await dp.start_polling(bot)
    finally:
        ws_task.cancel()
        scheduler.shutdown()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
