import os
from datetime import datetime, timedelta, timezone
from typing import Dict
import aiosqlite
from loguru import logger
from config.settings import settings


async def init_db() -> None:
    """Inisialisasi direktori volume dan seluruh tabel SQLite permanen."""
    db_dir = os.path.dirname(settings.SQLITE_DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL;")

        # 1. Jurnal Transaksi Trading
        await db.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_open TEXT NOT NULL,
                timestamp_close TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                entry_price REAL NOT NULL,
                sl_price REAL NOT NULL,
                tp_price REAL NOT NULL,
                size_coin REAL NOT NULL,
                risk_usd REAL NOT NULL,
                net_pnl_usd REAL DEFAULT 0.0,
                confluence_score INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'OPEN'
            )
        """)

        # 2. Buku Besar Auto-Siphoning Profit (50% USDC Vault / 30% Kompaun / 20% Kas Ops)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS vault_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                trade_id INTEGER,
                net_profit_usd REAL NOT NULL,
                vault_usdc_50 REAL NOT NULL,
                compound_active_30 REAL NOT NULL,
                ops_fund_20 REAL NOT NULL
            )
        """)

        # 3. Arsip Konten Siska & Zaskia (Anti-Duplikasi Topik 14 Hari)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS content_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                topic_slug TEXT NOT NULL,
                tone_used TEXT NOT NULL,
                draft_x TEXT NOT NULL,
                draft_threads TEXT NOT NULL,
                visual_prompt TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'APPROVED'
            )
        """)

        # 4. State Sistem Tahan Restart (Cooldown 12 Jam & /PANIC Kill Switch)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS system_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        await db.commit()
    logger.info(f"[DATABASE] SQLite siap digunakan di: {settings.SQLITE_DB_PATH}")


async def record_profit_siphoning(trade_id: int, net_profit_usd: float) -> Dict[str, float]:
    """Membagi profit bersih secara otomatis: 50% Brankas USDC, 30% Kompaun, 20% Kas Ops."""
    if net_profit_usd <= 0:
        return {"vault_usdc_50": 0.0, "compound_active_30": 0.0, "ops_fund_20": 0.0}

    vault_50 = round(net_profit_usd * 0.50, 2)
    compound_30 = round(net_profit_usd * 0.30, 2)
    ops_20 = round(net_profit_usd - vault_50 - compound_30, 2)
    now_iso = datetime.now(timezone.utc).isoformat()

    async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO vault_ledger
            (timestamp, trade_id, net_profit_usd, vault_usdc_50, compound_active_30, ops_fund_20)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (now_iso, trade_id, round(net_profit_usd, 2), vault_50, compound_30, ops_20),
        )
        await db.commit()

    return {
        "vault_usdc_50": vault_50,
        "compound_active_30": compound_30,
        "ops_fund_20": ops_20,
    }


async def is_topic_duplicate_14d(topic_slug: str) -> bool:
    """Memeriksa apakah topik serupa sudah pernah dibuat dalam 14 hari terakhir."""
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    clean_slug = topic_slug.strip().lower()

    async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(1) FROM content_archive WHERE LOWER(topic_slug) = ? AND created_at >= ?",
            (clean_slug, cutoff_iso),
        ) as cur:
            row = await cur.fetchone()
            return bool(row and row[0] > 0)


async def save_content_archive(
    topic_slug: str,
    tone_used: str,
    draft_x: str,
    draft_threads: str,
    visual_prompt: str,
    status: str = "APPROVED",
) -> int:
    """Menyimpan paket konten yang lolos QC ke arsip permanen."""
    now_iso = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.SQLITE_DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO content_archive
            (created_at, topic_slug, tone_used, draft_x, draft_threads, visual_prompt, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (now_iso, topic_slug.strip().lower(), tone_used, draft_x, draft_threads, visual_prompt, status),
        )
        await db.commit()
        return cur.lastrowid or 0
