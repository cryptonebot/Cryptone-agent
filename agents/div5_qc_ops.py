import asyncio
import json
from datetime import datetime, timezone
from typing import Dict, Any, List
import aiosqlite
from loguru import logger
from config.settings import settings
from core.database import is_topic_duplicate_14d, save_content_archive
from core.llm_router import LLMRouter
from agents.div3_bank_risk import BankAndRiskAgent


class QCOpsAgent:
    """
    Divisi 5: Agen QC & Ops (Kurator Konten & Sekretariat Jarvis).
    - Mengaudit anti-duplikasi topik 14 hari di SQLite + filter anti-spam Groq.
    - Menyediakan live office snapshot bagi Jarvis agar jawaban chat selalu berbasis data nyata.
    """

    def __init__(self, llm_router: LLMRouter, bank: BankAndRiskAgent):
        self.llm = llm_router
        self.bank = bank
        self._qc_lock = asyncio.Lock()
        self.chat_history: List[Dict[str, str]] = []

    async def audit_content(self, draft_pkg: Dict[str, Any]) -> Dict[str, Any]:
        """Mengaudit paket draf dari Divisi 4 sebelum dikirim ke meja CEO."""
        if not draft_pkg.get("valid"):
            return {"approved": False, "reason": draft_pkg.get("reason", "INVALID_DRAFT")}

        async with self._qc_lock:
            topic_slug = draft_pkg.get("topic_slug", "general-topic")
            if await is_topic_duplicate_14d(topic_slug):
                logger.info(f"[QC OPS] Topik '{topic_slug}' ditolak karena sudah terbit dalam 14 hari terakhir.")
                return {"approved": False, "reason": f"DUPLICATE_TOPIC_14D ({topic_slug})"}

            system_prompt = (
                "Kamu adalah QC Auditor untuk media sosial X dan Threads. "
                "Periksa apakah draf berikut aman dari spam flag, engagement bait murahan, repetisi bot, atau janji profit palsu. "
                "Balas HANYA JSON: {\"approved\": bool, \"reason\": str}"
            )
            user_prompt = (
                f"Audit draf berikut:\n"
                f"X: {draft_pkg['draft_x']}\n"
                f"Threads: {draft_pkg['draft_threads']}"
            )

            raw_audit = await self.llm.generate_fast(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_mode=True,
                temperature=0.1,
            )

            if not raw_audit:
                return {"approved": False, "reason": "QC_AUDITOR_TIMEOUT"}

            try:
                res = json.loads(raw_audit)
            except json.JSONDecodeError:
                return {"approved": False, "reason": "QC_INVALID_JSON"}

            if not res.get("approved", False):
                reason = res.get("reason", "Ditolak QC Auditor")
                logger.info(f"[QC OPS] Draf ditolak auditor: {reason}")
                return {"approved": False, "reason": reason}

            archive_id = await save_content_archive(
                topic_slug=topic_slug,
                tone_used=draft_pkg["tone_used"],
                draft_x=draft_pkg["draft_x"],
                draft_threads=draft_pkg["draft_threads"],
                visual_prompt=draft_pkg["visual_prompt"],
                status="APPROVED",
            )
            return {"approved": True, "archive_id": archive_id, "reason": "LOLOS_QC"}

    async def get_live_office_snapshot(self, macro_regime: str = "GREEN") -> Dict[str, Any]:
        """Mengambil kondisi nyata kantor dari SQLite & Bank untuk dibaca oleh Jarvis."""
        open_trades = []
        recent_trades = []

        async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
            async with db.execute(
                "SELECT symbol, side, entry_price, sl_price, tp_price, confluence_score FROM trades WHERE status = 'OPEN'"
            ) as cur:
                for row in await cur.fetchall():
                    open_trades.append({
                        "symbol": row[0],
                        "side": row[1],
                        "entry": row[2],
                        "sl": row[3],
                        "tp": row[4],
                        "score": row[5],
                    })

            async with db.execute(
                "SELECT symbol, side, status, net_pnl_usd, timestamp_open FROM trades ORDER BY id DESC LIMIT 5"
            ) as cur:
                for row in await cur.fetchall():
                    recent_trades.append({
                        "symbol": row[0],
                        "side": row[1],
                        "status": row[2],
                        "pnl_usd": row[3],
                        "opened_at": row[4],
                    })

        return {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "mode": "TESTNET" if settings.HL_USE_TESTNET else "MAINNET_LIVE",
            "macro_regime": macro_regime,
            "active_capital_usd": self.bank.active_capital_usd,
            "daily_pnl_usd": self.bank.daily_pnl_usd,
            "cooldown_active": self.bank.is_cooldown_active(),
            "emergency_halted": self.bank.emergency_halted,
            "open_positions": open_trades,
            "recent_5_trades": recent_trades,
        }

    async def chat_with_jarvis(self, user_message: str, macro_regime: str = "GREEN") -> str:
        """Menjawab pesan bebas CEO dengan menyuntikkan snapshot data kantor real-time."""
        snapshot = await self.get_live_office_snapshot(macro_regime=macro_regime)

        system_prompt = (
            "Kamu adalah J.A.R.V.I.S., asisten eksekutif dan sekretaris operasional pribadi bagi Founder/CEO Cryptone. "
            "Gaya bicaramu santai, cerdas, ringkas, akrab, dan apa adanya (bahasa Indonesia kasual profesional). "
            "Gunakan DATA KANTOR REAL-TIME di bawah ini agar jawabanmu 100% akurat dan tidak mengarang angka.\n\n"
            f"DATA KANTOR REAL-TIME:\n{json.dumps(snapshot, indent=2)}"
        )

        self.chat_history.append({"role": "user", "content": user_message})
        if len(self.chat_history) > 15:
            self.chat_history = self.chat_history[-15:]

        history_text = "\n".join(
            [f"{m['role'].upper()}: {m['content']}" for m in self.chat_history[-6:]]
        )

        reply = await self.llm.generate_fast(
            system_prompt=system_prompt,
            user_prompt=f"Riwayat chat singkat:\n{history_text}\n\nJawab pesan terakhir CEO secara langsung:",
            json_mode=False,
            temperature=0.4,
        )

        final_reply = reply or "Lagi ada gangguan koneksi ke otak AI sebentar, bos—tapi mesin guardrail 0-AI & posisi di bursa tetap aman terkendali."
        self.chat_history.append({"role": "assistant", "content": final_reply})
        return final_reply
