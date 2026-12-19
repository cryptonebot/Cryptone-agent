import json
from typing import Dict, Any
from loguru import logger
from config.settings import settings
from core.llm_router import LLMRouter


TICK_SIZE_MAP: Dict[str, float] = {
    "BTC": 1.0,
    "ETH": 0.1,
    "SOL": 0.01,
    "SUI": 0.0001,
    "HYPE": 0.001,
    "XRP": 0.0001,
    "DOGE": 0.00001,
    "kPEPE": 0.000001,
}


def round_to_tick(price: float, symbol: str) -> float:
    """Membulatkan harga presisi sesuai tick size bursa."""
    tick = TICK_SIZE_MAP.get(symbol)
    if tick is None:
        if price >= 10000:
            tick = 1.0
        elif price >= 100:
            tick = 0.1
        elif price >= 1:
            tick = 0.001
        else:
            tick = 0.00001
    decimals = len(str(tick).split(".")[1]) if "." in str(tick) and not str(tick).endswith(".0") else 0
    return round(round(price / tick) * tick, decimals)


class QuantTraderAgent:
    """
    Divisi 2: Agen Quant Trader (Devil's Advocate + Validator Matematis Python).
    - Mengaudit sinyal dari Intelligence untuk mencari celah kegagalan (timeout 10 detik).
    - Jika LLM gagal/timeout -> Auto-Abort demi keamanan modal.
    - Python memvalidasi urutan harga logis, tick size, dan RR minimal 1:2.
    """

    def __init__(self, llm_router: LLMRouter):
        self.llm = llm_router

    async def evaluate_setup(self, signal: Dict[str, Any]) -> Dict[str, Any]:
        symbol = signal["symbol"]
        side = signal["side"].upper()

        system_prompt = (
            "Kamu adalah Kepala Risk & Quant Auditor yang sangat skeptis (Devil's Advocate) di Cryptone Hedge Fund. "
            "Tugasmu mengaudit kandidat setup orderflow/likuidasi dan mencari alasan kuat untuk MEMBATALKANNYA "
            "jika setup terlihat rapuh, melawan struktur likuiditas, atau terlalu berisiko. "
            "Kamu HANYA boleh menyetujui jika mekanika sapuan likuidasi, reset OI, dan CVD benar-benar solid. "
            "Balas HANYA dalam format JSON valid dengan kunci: "
            '{"approve": bool, "entry_price": float, "sl_price": float, "tp_price": float, "core_thesis": str, "reject_reason": str}'
        )

        user_prompt = (
            f"Audit kandidat setup berikut:\n"
            f"- Aset & Arah: {symbol} {side}\n"
            f"- Skor Konfluensi: {signal['score']}/4\n"
            f"- Cuaca Makro: {signal.get('macro_regime', 'GREEN')} | Bias On-Chain: {signal.get('onchain_bias', 'NEUTRAL')}\n"
            f"- Harga Pasar Saat Ini: {signal['mark_price']}\n"
            f"- Titik Ekstrem Sapuan Likuidasi: {signal['structural_extreme']}\n"
            f"- Estimasi Entry: {signal['suggested_entry']}\n"
            f"- Estimasi SL Struktural: {signal['suggested_sl']}\n"
            f"- Estimasi TP Likuidasi Lawan: {signal['suggested_tp']}\n"
            f"- Bukti Orderflow: {signal['summary']}\n\n"
            "Pastikan SL berada di balik titik ekstrem sapuan dan RR minimal 1:2.1."
        )

        raw_response = await self.llm.generate_reasoning(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_mode=True,
            temperature=0.15,
        )

        if not raw_response:
            logger.warning(f"[QUANT TRADER] LLM timeout/gagal untuk {symbol}, Auto-Abort aktif.")
            return {"valid": False, "reason": "LLM_TIMEOUT_AUTO_ABORT"}

        try:
            audit = json.loads(raw_response)
        except json.JSONDecodeError as exc:
            logger.warning(f"[QUANT TRADER] JSON AI tidak valid untuk {symbol}: {exc}")
            return {"valid": False, "reason": "INVALID_LLM_JSON"}

        if not audit.get("approve", False):
            reason = audit.get("reject_reason", "Ditolak oleh Devil's Advocate")
            logger.info(f"[QUANT TRADER] Setup {symbol} {side} ditolak auditor: {reason}")
            return {"valid": False, "reason": reason}

        try:
            entry_px = round_to_tick(float(audit["entry_price"]), symbol)
            sl_px = round_to_tick(float(audit["sl_price"]), symbol)
            tp_px = round_to_tick(float(audit["tp_price"]), symbol)
        except (KeyError, ValueError, TypeError):
            return {"valid": False, "reason": "MISSING_PRICE_LEVELS"}

        if side == "LONG":
            if not (sl_px < entry_px < tp_px):
                return {"valid": False, "reason": "ILLOGICAL_LONG_LEVELS"}
        elif side == "SHORT":
            if not (tp_px < entry_px < sl_px):
                return {"valid": False, "reason": "ILLOGICAL_SHORT_LEVELS"}
        else:
            return {"valid": False, "reason": "UNKNOWN_SIDE"}

        risk_dist = abs(entry_px - sl_px)
        reward_dist = abs(tp_px - entry_px)
        if risk_dist <= 0:
            return {"valid": False, "reason": "ZERO_SL_DISTANCE"}

        true_rr = reward_dist / risk_dist
        if true_rr < settings.MIN_RR_RATIO:
            return {"valid": False, "reason": f"RR_BELOW_MINIMUM ({true_rr:.2f})"}

        return {
            "valid": True,
            "symbol": symbol,
            "side": side,
            "entry_price": entry_px,
            "sl_price": sl_px,
            "tp_price": tp_px,
            "rr_ratio": round(true_rr, 2),
            "core_thesis": str(audit.get("core_thesis", signal["summary"])).strip(),
        }
