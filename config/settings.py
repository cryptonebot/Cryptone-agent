from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- TELEGRAM COMMAND CENTER ---
    TELEGRAM_BOT_TOKEN: str
    ADMIN_TELEGRAM_ID: int

    # --- AI BRAINS (GEMINI + GROQ) ---
    GEMINI_API_KEY: str
    GROQ_API_KEY: str
    GEMINI_REASONING_MODEL: str = "gemini-2.5-flash"
    GROQ_FAST_MODEL: str = "llama-3.1-8b-instant"

    # --- HYPERLIQUID API WALLET (TRADING ONLY, TANPA WITHDRAW) ---
    HL_ACCOUNT_ADDRESS: str
    HL_API_WALLET_PRIVATE_KEY: str
    HL_USE_TESTNET: bool = True

    # --- STORAGE & PERSISTENT VOLUME ---
    REDIS_URL: str = "redis://localhost:6379/0"
    SQLITE_DB_PATH: str = "data/cryptone_ledger.db"

    # --- GUARDRAIL MUTLAK (DIVISI 3: BANK & RISK - 0 AI) ---
    INITIAL_DAILY_CAPITAL_USD: float = 1000.0
    RISK_PER_TRADE_PCT: float = 0.015       # 1.5% risiko per transaksi
    MAX_DAILY_LOSS_PCT: float = 0.20        # 20% batas rugi harian (circuit breaker)
    COOLDOWN_HOURS: int = 12                # Kunci eksekusi 12 jam jika kena batas
    MIN_RR_RATIO: float = 2.0               # Minimal Risk-to-Reward 1:2
    MAX_SLIPPAGE_PCT: float = 0.005         # Toleransi slippage entry max 0.5%
    MAX_CONCURRENT_POSITIONS: int = 3       # Maksimal 3 koin terbuka bersamaan
    MAX_HOLD_HOURS: int = 24                # Time-stop posisi basi > 24 jam

    # --- PARAMETER SCREENER & KONFLUENSI (DIVISI 1: INTELLIGENCE) ---
    MIN_24H_VOLUME_USD: float = 20_000_000.0
    MIN_OPEN_INTEREST_USD: float = 5_000_000.0
    TOP_WATCHLIST_COUNT: int = 12
    OI_DROP_THRESHOLD_PCT: float = -2.5     # OI turun >= 2.5% pasca sapuan
    FUNDING_LONG_EXTREME_8H: float = -0.0002
    FUNDING_SHORT_EXTREME_8H: float = 0.0004


settings = Settings()
