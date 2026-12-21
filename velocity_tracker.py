"""Rolling 1-Minute Solana Memecoin Velocity Tracker (/workspace/desk/velocity_tracker.py).

Maintains a bounded in-memory ring buffer of recent price samples per Solana mint/pool,
sampled on the fast 15-20s daemon loop using existing DexScreener batch responses.
Computes rolling 1-minute percentage price change (chg_1m) once at least `min_age_s`
(default 40s) of history is available, and prunes stale pools after `stale_ttl_s`
(default 600s = 10 minutes) so memory stays bounded.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple


class VelocityTracker:
    """In-memory rolling 1-minute price velocity buffer per Solana pool/mint."""

    def __init__(
        self,
        window_s: float = 60.0,
        min_age_s: float = 40.0,
        stale_ttl_s: float = 600.0,
        max_samples_per_pool: int = 64,
    ) -> None:
        self.window_s = float(window_s)
        self.min_age_s = float(min_age_s)
        self.stale_ttl_s = float(stale_ttl_s)
        self.max_samples_per_pool = max(4, int(max_samples_per_pool))
        self._buffers: Dict[str, Deque[Tuple[float, float]]] = {}
        self._meta: Dict[str, Dict[str, Any]] = {}
        self._last_sample_ts: float = 0.0

    def record(
        self,
        key: str,
        price: float,
        ts: Optional[float] = None,
        symbol: Optional[str] = None,
    ) -> Optional[float]:
        """Record a price observation for a pool/mint and return rolling 1m % change if ready."""
        k = str(key or "").strip()
        if not k:
            return None
        try:
            px = float(price)
        except (TypeError, ValueError):
            return None
        if px <= 0.0:
            return None

        now = time.time() if ts is None else float(ts)
        buf = self._buffers.get(k)
        if buf is None:
            buf = deque(maxlen=self.max_samples_per_pool)
            self._buffers[k] = buf

        # Keep timestamps monotonic per pool
        if buf and now < buf[-1][0]:
            return self.get_chg_1m(k, now=buf[-1][0])

        buf.append((now, px))
        # Trim old samples beyond 2x window (keeps baseline lookup clean & memory tiny)
        keep_cutoff = now - max(self.window_s * 2.0, 120.0)
        while len(buf) > 2 and buf[0][0] < keep_cutoff:
            buf.popleft()

        self._last_sample_ts = max(self._last_sample_ts, now)
        chg_1m = self.get_chg_1m(k, now=now)
        meta = self._meta.get(k) or {}
        if symbol:
            meta["symbol"] = str(symbol).upper()
        meta["last_ts"] = now
        meta["last_price"] = px
        meta["last_chg_1m"] = chg_1m
        self._meta[k] = meta
        return chg_1m

    def record_batch(
        self,
        dex_batch: Dict[str, Dict[str, Any]],
        ts: Optional[float] = None,
    ) -> Dict[str, Optional[float]]:
        """Ingest a dexscreener_tokens_batch() mapping {mint: {pairs: [...], fetched_at}}."""
        now = time.time() if ts is None else float(ts)
        out: Dict[str, Optional[float]] = {}
        for mint, dex in (dex_batch or {}).items():
            pairs = (dex or {}).get("pairs") or []
            if not pairs:
                continue
            top_pair = pairs[0]
            px = float(top_pair.get("priceUsd") or 0.0)
            if px <= 0.0:
                continue
            sym = ((top_pair.get("baseToken") or {}).get("symbol") or "").strip()
            sample_ts = float((dex or {}).get("fetched_at") or now) if ts is None else now
            out[mint] = self.record(mint, px, ts=sample_ts, symbol=sym)
        self.prune(now=now)
        return out

    def get_chg_1m(self, key: str, now: Optional[float] = None) -> Optional[float]:
        """Compute rolling 1-minute % change for key, or None if < min_age_s of samples exist."""
        buf = self._buffers.get(str(key or "").strip())
        if not buf or len(buf) < 2:
            return None

        latest_ts, latest_px = buf[-1]
        ref_now = latest_ts if now is None else float(now)
        if ref_now - latest_ts > self.stale_ttl_s:
            return None

        span_s = latest_ts - buf[0][0]
        if span_s < self.min_age_s:
            return None

        target_ts = latest_ts - self.window_s
        max_lookback_s = max(self.window_s * 1.5, self.min_age_s + 30.0)
        best_sample: Optional[Tuple[float, float]] = None
        best_dist = float("inf")
        for sample_ts, sample_px in buf:
            age_s = latest_ts - sample_ts
            if age_s < self.min_age_s or age_s > max_lookback_s:
                continue
            dist = abs(sample_ts - target_ts)
            if dist < best_dist:
                best_dist = dist
                best_sample = (sample_ts, sample_px)

        if best_sample is None or best_sample[1] <= 0.0:
            return None

        base_px = best_sample[1]
        return round(((latest_px - base_px) / base_px) * 100.0, 4)

    def prune(self, now: Optional[float] = None) -> int:
        """Drop pools whose latest sample is older than stale_ttl_s (default 10m)."""
        ref_now = time.time() if now is None else float(now)
        cutoff = ref_now - self.stale_ttl_s
        stale_keys = [k for k, buf in self._buffers.items() if not buf or buf[-1][0] < cutoff]
        for k in stale_keys:
            self._buffers.pop(k, None)
            self._meta.pop(k, None)
        return len(stale_keys)

    def tracked_count(self) -> int:
        return len(self._buffers)

    def ready_count(self, now: Optional[float] = None) -> int:
        ref_now = time.time() if now is None else float(now)
        return sum(1 for k in self._buffers if self.get_chg_1m(k, now=ref_now) is not None)

    def status(self, now: Optional[float] = None) -> Dict[str, Any]:
        ref_now = time.time() if now is None else float(now)
        return {
            "tracked_pools": len(self._buffers),
            "ready_pools": self.ready_count(now=ref_now),
            "window_s": self.window_s,
            "min_age_s": self.min_age_s,
            "stale_ttl_s": self.stale_ttl_s,
            "last_sample_ts": round(self._last_sample_ts, 3),
        }
