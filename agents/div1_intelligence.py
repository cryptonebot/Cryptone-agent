import asyncio
import json
from collections import deque
from datetime import datetime, timezone
from typing import Dict, Any, List, Set
import httpx
import websockets
from loguru import logger
from config.settings import settings


class IntelligenceAgent:
    """
    Divisi 1: Agen Intelligence (3 Gerbang Lengkap + Dynamic Screener + WS Auto-Subscribe).
    - Gerbang 1 Makro: Jadwal rilis ekonomi US (ForexFactory JSON feed) -> GREEN / YELLOW / RED.
    - Gerbang 2 On-Chain: Arus netflow stablecoin 24H (DefiLlama API) -> LONG_ONLY / SHORT_ONLY / NEUTRAL.
    - Gerbang 3 Mikrostruktur: Skor Konfluensi (0-4) dengan normalisasi Funding 1H * 8.
    """

    def __init__(self):
        self.hl_api_url = (
            "https://api.hyperliquid-testnet.xyz/info"
            if settings.HL_USE_TESTNET
            else "https://api.hyperliquid.xyz/info"
        )
        self.hl_ws_url = (
            "wss://api.hyperliquid-testnet.xyz/ws"
            if settings.HL_USE_TESTNET
            else "wss://api.hyperliquid.xyz/ws"
        )
        self.watchlist: List[str] = ["BTC", "ETH", "SOL"]
        self.subscribed_coins: Set[str] = set()
        self.sz_decimals_map: Dict[str, int] = {"BTC": 4, "ETH": 3, "SOL": 2}
        self.cvd_buffers: Dict[str, deque] = {}
        self.price_buffers: Dict[str, deque] = {}
        self.oi_history: Dict[str, deque] = {}
        self.macro_regime: str = "GREEN"
        self.onchain_bias: str = "NEUTRAL"
        self._ws_conn = None
        self._ws_running: bool = False

    def _ensure_buffers(self, symbol: str) -> None:
        if symbol not in self.cvd_buffers:
            self.cvd_buffers[symbol] = deque(maxlen=1000)
            self.price_buffers[symbol] = deque(maxlen=500)
            self.oi_history[symbol] = deque(maxlen=60)

    async def refresh_macro_and_onchain(self) -> None:
        """Memperbarui Gerbang 1 (Kalender Makro US) dan Gerbang 2 (Arus Stablecoin DefiLlama)."""
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json")
                if resp.status_code == 200:
                    events = resp.json()
                    now_ts = datetime.now(timezone.utc).timestamp()
                    new_regime = "GREEN"
                    high_impact_keywords = ("CPI", "FOMC", "Non-Farm", "Federal Funds Rate", "Powell")

                    for ev in events:
                        if ev.get("country") == "USD" and ev.get("impact") == "High":
                            title = ev.get("title", "")
                            if any(k.lower() in title.lower() for k in high_impact_keywords):
                                ev_dt = datetime.fromisoformat(ev["date"]).astimezone(timezone.utc)
                                diff_minutes = (ev_dt.timestamp() - now_ts) / 60.0
                                if -30.0 <= diff_minutes <= 90.0:
                                    new_regime = "RED"
                                    break
                                elif 90.0 < diff_minutes <= 240.0 and new_regime != "RED":
                                    new_regime = "YELLOW"
                    self.macro_regime = new_regime
        except Exception as exc:
            logger.warning(f"[MAKRO] Gagal tarik kalender ekonomi, mempertahankan {self.macro_regime}: {exc}")

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get("https://stablecoins.llama.fi/stablecoincharts/all")
                if resp.status_code == 200:
                    history = resp.json()
                    if len(history) >= 2:
                        prev_mcap = float(history[-2]["totalCirculatingUSD"]["peggedUSD"])
                        curr_mcap = float(history[-1]["totalCirculatingUSD"]["peggedUSD"])
                        change_pct = ((curr_mcap - prev_mcap) / prev_mcap) * 100.0
                        if change_pct >= 0.15:
                            self.onchain_bias = "LONG_ONLY"
                        elif change_pct <= -0.15:
                            self.onchain_bias = "SHORT_ONLY"
                        else:
                            self.onchain_bias = "NEUTRAL"
        except Exception as exc:
            logger.warning(f"[ON-CHAIN] Gagal tarik data DefiLlama, mempertahankan {self.onchain_bias}: {exc}")

        logger.info(f"[GATE UPDATE] Macro Regime: {self.macro_regime} | On-Chain Bias: {self.onchain_bias}")

    async def refresh_dynamic_watchlist(self) -> List[str]:
        """Menyaring koin likuid di Hyperliquid & otomatis subscribe koin baru ke WebSocket."""
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(self.hl_api_url, json={"type": "metaAndAssetCtxs"})
                resp.raise_for_status()
                data = resp.json()
                universe = data[0]["universe"]
                ctxs = data[1]

                candidates = []
                for idx, asset in enumerate(universe):
                    sym = asset["name"]
                    self.sz_decimals_map[sym] = int(asset.get("szDecimals", 2))
                    ctx = ctxs[idx]
                    mark_px = float(ctx.get("markPx", 0.0))
                    day_ntl_vlm = float(ctx.get("dayNtlVlm", 0.0))
                    oi_usd = float(ctx.get("openInterest", 0.0)) * mark_px

                    if day_ntl_vlm >= settings.MIN_24H_VOLUME_USD and oi_usd >= settings.MIN_OPEN_INTEREST_USD:
                        candidates.append((sym, day_ntl_vlm))

                candidates.sort(key=lambda x: x[1], reverse=True)
                selected = [sym for sym, _ in candidates[: settings.TOP_WATCHLIST_COUNT]]
                if selected:
                    self.watchlist = selected
                    for sym in self.watchlist:
                        self._ensure_buffers(sym)
                        if self._ws_conn is not None and sym not in self.subscribed_coins:
                            sub_msg = {"method": "subscribe", "subscription": {"type": "trades", "coin": sym}}
                            await self._ws_conn.send(json.dumps(sub_msg))
                            self.subscribed_coins.add(sym)
                    logger.info(f"[SCREENER] Watchlist aktif ({len(self.watchlist)} koin): {self.watchlist}")
        except Exception as exc:
            logger.warning(f"[SCREENER] Gagal refresh watchlist: {exc}")
        return self.watchlist

    async def start_websocket_stream(self) -> None:
        """Stream real-time trades dari Hyperliquid WebSocket untuk menghitung CVD & sapuan harga."""
        self._ws_running = True
        while self._ws_running:
            try:
                async with websockets.connect(self.hl_ws_url, ping_interval=20, ping_timeout=10) as ws:
                    self._ws_conn = ws
                    self.subscribed_coins.clear()
                    for sym in self.watchlist:
                        self._ensure_buffers(sym)
                        sub_msg = {"method": "subscribe", "subscription": {"type": "trades", "coin": sym}}
                        await ws.send(json.dumps(sub_msg))
                        self.subscribed_coins.add(sym)
                    logger.info(f"[WEBSOCKET] Terhubung ke stream Hyperliquid ({len(self.subscribed_coins)} koin).")

                    async for raw_msg in ws:
                        msg = json.loads(raw_msg)
                        if msg.get("channel") == "trades":
                            for trade in msg.get("data", []):
                                sym = trade.get("coin")
                                if sym in self.cvd_buffers:
                                    px = float(trade["px"])
                                    sz = float(trade["sz"])
                                    side = trade["side"]
                                    delta = sz if side == "B" else -sz
                                    last_cvd = self.cvd_buffers[sym][-1] if self.cvd_buffers[sym] else 0.0
                                    self.cvd_buffers[sym].append(last_cvd + delta)
                                    self.price_buffers[sym].append(px)
            except Exception as exc:
                self._ws_conn = None
                logger.warning(f"[WEBSOCKET] Koneksi terputus ({exc}), menyambung ulang dalam 3 detik...")
                await asyncio.sleep(3)

    async def scan_all_candidates(self) -> List[Dict[str, Any]]:
        """Memindai seluruh koin di watchlist dan mengembalikan sinyal dengan Skor Konfluensi >= 3/4."""
        if self.macro_regime == "RED":
            return []

        valid_signals: List[Dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.post(self.hl_api_url, json={"type": "metaAndAssetCtxs"})
                resp.raise_for_status()
                data = resp.json()
                universe = data[0]["universe"]
                ctxs = data[1]
                ctx_map = {universe[i]["name"]: ctxs[i] for i in range(len(universe))}

                for sym in self.watchlist:
                    if sym not in ctx_map:
                        continue
                    self._ensure_buffers(sym)
                    ctx = ctx_map[sym]
                    mark_px = float(ctx["markPx"])
                    funding_8h_equiv = float(ctx["funding"]) * 8.0
                    curr_oi = float(ctx["openInterest"])

                    self.oi_history[sym].append(curr_oi)
                    if len(self.oi_history[sym]) < 5 or len(self.price_buffers[sym]) < 30:
                        continue

                    prev_oi = self.oi_history[sym][0]
                    oi_change_pct = ((curr_oi - prev_oi) / prev_oi * 100.0) if prev_oi > 0 else 0.0

                    prices = list(self.price_buffers[sym])
                    cvds = list(self.cvd_buffers[sym])
                    recent_low = min(prices[-30:-5])
                    recent_high = max(prices[-30:-5])
                    sweep_low = min(prices[-5:])
                    sweep_high = max(prices[-5:])

                    for side in ("LONG", "SHORT"):
                        if self.onchain_bias == "LONG_ONLY" and side != "LONG":
                            continue
                        if self.onchain_bias == "SHORT_ONLY" and side != "SHORT":
                            continue

                        score = 0
                        reasons = []

                        if side == "LONG":
                            if sweep_low < recent_low and mark_px > recent_low:
                                score += 1
                                reasons.append(f"Sapuan likuidasi bawah ({sweep_low:.4f})")
                            if oi_change_pct <= settings.OI_DROP_THRESHOLD_PCT:
                                score += 1
                                reasons.append(f"Reset OI {oi_change_pct:.1f}%")
                            if funding_8h_equiv <= settings.FUNDING_LONG_EXTREME_8H:
                                score += 1
                                reasons.append("Funding negatif ekstrem")
                            if cvds[-1] > cvds[-20]:
                                score += 1
                                reasons.append("Absorpsi CVD buyer")
                            structural_extreme = sweep_low
                        else:
                            if sweep_high > recent_high and mark_px < recent_high:
                                score += 1
                                reasons.append(f"Sapuan likuidasi atas ({sweep_high:.4f})")
                            if oi_change_pct <= settings.OI_DROP_THRESHOLD_PCT:
                                score += 1
                                reasons.append(f"Reset OI {oi_change_pct:.1f}%")
                            if funding_8h_equiv >= settings.FUNDING_SHORT_EXTREME_8H:
                                score += 1
                                reasons.append("Funding positif ekstrem")
                            if cvds[-1] < cvds[-20]:
                                score += 1
                                reasons.append("Distribusi CVD seller")
                            structural_extreme = sweep_high

                        if score >= 3:
                            valid_signals.append({
                                "symbol": sym,
                                "side": side,
                                "score": score,
                                "mark_price": mark_px,
                                "structural_extreme": structural_extreme,
                                "sz_decimals": self.sz_decimals_map.get(sym, 2),
                                "macro_regime": self.macro_regime,
                                "onchain_bias": self.onchain_bias,
                                "summary": " + ".join(reasons),
                            })
        except Exception as exc:
            logger.error(f"[INTELLIGENCE] Error pemindaian pasar: {exc}")

        valid_signals.sort(key=lambda x: x["score"], reverse=True)
        return valid_signals
