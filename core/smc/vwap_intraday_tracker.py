"""
core/smc/vwap_intraday_tracker.py
========================================================================================
Rastreador determinístico de VWAP Intraday + Desvio-Padrão Ponderado por Volume (sigma).

Características:
  - Calcula VWAP acumulada desde a abertura do pregão (`09:00 BRT`) e sua variância
    ponderada por volume usando algoritmo incremental numericamente estável (West, 1979),
    evitando cancelamento catastrófico em preços na casa de 170.000+ pts no WIN.
  - Suporta bootstrap vetorizado (NumPy) sobre ticks reais (`COPY_TICKS_TRADE`) do MT5
    com fallback determinístico para barras M1 fechadas `(H + L + C) / 3`.
  - Não modifica nenhuma fórmula legada de `ScalperGlaucio` ou `MT5Provider`.
========================================================================================
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from typing import Any, Iterable, Optional

import numpy as np

from core.contract import TZ_BRASILIA
from core.models import Candle


@dataclass(frozen=True)
class VwapSnapshot:
    """Fotografia determinística da VWAP e distância elástica no fechamento do candle M1."""

    timestamp: datetime
    close_price: float
    vwap_valor: Optional[float]
    std_vwap: float
    dist_vwap_pts: float
    dist_vwap_sigma: float
    regime_vwap: str  # "ACIMA_VWAP" | "ABAIXO_VWAP" | "NA_VWAP" | "INDEFINIDO"
    sustained_bars: int
    cum_volume: float
    samples_count: int
    source: str


class VwapIntradayTracker:
    """
    Calcula VWAP intraday e desvio-padrão ponderado por volume desde a abertura do pregão.

    Fórmulas:
      - VWAP_t = sum(w_i * p_i) / sum(w_i)
      - var_vwap_t = sum(w_i * (p_i - VWAP_t)^2) / sum(w_i)
      - std_vwap_t = sqrt(var_vwap_t)
      - dist_vwap_pts = C_t - VWAP_t
      - dist_vwap_sigma = (C_t - VWAP_t) / std_vwap_t
    """

    def __init__(
        self,
        session_start_time: dt_time = dt_time(9, 0),
        min_samples_for_sigma: int = 5,
        sustained_bars_required: int = 1,
    ):
        self.session_start_time = session_start_time
        self.min_samples_for_sigma = max(2, int(min_samples_for_sigma))
        self.sustained_bars_required = max(1, int(sustained_bars_required))

        self.session_date: Optional[date] = None
        self.cum_volume: float = 0.0
        self.mean_vwap: Optional[float] = None
        self.m2_weighted: float = 0.0
        self.samples_count: int = 0
        self.source: str = "UNAVAILABLE"

        self._last_side: Optional[str] = None
        self._side_streak: int = 0
        self.last_snapshot: Optional[VwapSnapshot] = None

    def reset_session(self, new_date: date) -> None:
        self.session_date = new_date
        self.cum_volume = 0.0
        self.mean_vwap = None
        self.m2_weighted = 0.0
        self.samples_count = 0
        self.source = "UNAVAILABLE"
        self._last_side = None
        self._side_streak = 0
        self.last_snapshot = None

    def _ensure_session_date(self, ts: datetime) -> None:
        d = ts.date()
        if self.session_date is None or d != self.session_date:
            self.reset_session(d)

    def update_sample(self, price: float, volume: float, timestamp: datetime, source: str = "MT5_TICKS") -> None:
        """Atualiza VWAP e M2 ponderado incrementalmente via algoritmo estável de West (1979)."""
        p = float(price)
        w = float(volume)
        if not (math.isfinite(p) and math.isfinite(w)) or p <= 0.0 or w <= 0.0:
            return
        self._ensure_session_date(timestamp)
        if self.mean_vwap is None or self.cum_volume <= 0.0:
            self.mean_vwap = p
            self.cum_volume = w
            self.m2_weighted = 0.0
            self.samples_count = 1
            self.source = source
            return

        new_vol = self.cum_volume + w
        delta = p - self.mean_vwap
        new_mean = self.mean_vwap + (w / new_vol) * delta
        delta2 = p - new_mean
        self.m2_weighted = max(0.0, self.m2_weighted + w * delta * delta2)
        self.mean_vwap = new_mean
        self.cum_volume = new_vol
        self.samples_count += 1
        self.source = source

    def update_from_candle(self, candle: Candle, source: str = "MT5_M1") -> None:
        """Alimenta o acumulador com o preço típico `(H + L + C) / 3` de um candle M1 fechado."""
        if candle.high <= 0.0 or candle.low <= 0.0 or candle.close <= 0.0:
            return
        typical = (float(candle.high) + float(candle.low) + float(candle.close)) / 3.0
        vol = float(candle.volume) if float(candle.volume) > 0.0 else 1.0
        self.update_sample(typical, vol, candle.open_time, source=source)

    def bootstrap_from_arrays(
        self,
        prices: np.ndarray,
        volumes: np.ndarray,
        session_date: date,
        source: str = "MT5_TICKS",
    ) -> int:
        """Inicializa VWAP e variância ponderada em bloco (NumPy, 2-pass estável)."""
        self.reset_session(session_date)
        p = np.asarray(prices, dtype=np.float64)
        w = np.asarray(volumes, dtype=np.float64)
        valid = np.isfinite(p) & np.isfinite(w) & (p > 0.0) & (w > 0.0)
        p_v = p[valid]
        w_v = w[valid]
        if p_v.size == 0:
            return 0
        tot_w = float(np.sum(w_v))
        if tot_w <= 0.0:
            return 0
        mean = float(np.dot(p_v, w_v) / tot_w)
        diff = p_v - mean
        m2 = float(np.dot(w_v, diff * diff))
        self.mean_vwap = mean
        self.cum_volume = tot_w
        self.m2_weighted = max(0.0, m2)
        self.samples_count = int(p_v.size)
        self.source = source
        return self.samples_count

    def warmup_from_provider(
        self,
        provider: Any,
        symbol: str,
        now: Optional[datetime] = None,
    ) -> int:
        """
        Carrega ticks da sessão corrente (`09:00 -> now`) direto do `MT5Provider` para
        inicializar VWAP e sigma exatos, com fallback automático para barras M1.
        """
        ref_now = now or datetime.now(TZ_BRASILIA)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=TZ_BRASILIA)
        session_start = datetime.combine(ref_now.date(), self.session_start_time, tzinfo=TZ_BRASILIA)
        self.reset_session(ref_now.date())
        if ref_now < session_start:
            return 0

        # 1. Tentativa primária: ticks reais vetorizados via copy_ticks_range
        try:
            with provider._lock:
                resolved = provider.ensure_symbol(symbol)
                client = provider._client
                if resolved and client is not None:
                    flags_mode = provider._const("COPY_TICKS_TRADE", 2)
                    raw = client.copy_ticks_range(
                        resolved,
                        provider.brt_to_mt5_datetime(session_start),
                        provider.brt_to_mt5_datetime(ref_now),
                        flags_mode,
                    )
                else:
                    raw = None
            if raw is not None and len(raw) > 0:
                dtype_names = getattr(getattr(raw, "dtype", None), "names", None)
                if dtype_names and "last" in dtype_names:
                    last = np.asarray(raw["last"], dtype=np.float64)
                    vol_real = np.asarray(raw["volume_real"], dtype=np.float64) if "volume_real" in dtype_names else np.zeros_like(last)
                    vol_int = np.asarray(raw["volume"], dtype=np.float64) if "volume" in dtype_names else np.zeros_like(last)
                    vol = np.where(vol_real > 0.0, vol_real, vol_int)
                    n = self.bootstrap_from_arrays(last, vol, ref_now.date(), source="MT5_TICKS")
                    if n > 0:
                        return n
                else:
                    ticks = provider._convert_ticks(resolved or symbol, raw)
                    if ticks:
                        prices = np.array([t.last for t in ticks], dtype=np.float64)
                        vols = np.array([t.volume for t in ticks], dtype=np.float64)
                        n = self.bootstrap_from_arrays(prices, vols, ref_now.date(), source="MT5_TICKS")
                        if n > 0:
                            return n
        except Exception:
            pass

        # 2. Fallback determinístico: barras M1 fechadas da sessão
        try:
            bars: Iterable[Candle] = provider.get_candles_range(symbol, 1, session_start, ref_now)
            count = 0
            for bar in bars:
                if bar.close_time <= ref_now:
                    self.update_from_candle(bar, source="MT5_M1_FALLBACK")
                    count += 1
            return count
        except Exception:
            return 0

    @property
    def vwap(self) -> Optional[float]:
        return self.mean_vwap

    @property
    def std_vwap(self) -> float:
        if self.mean_vwap is None or self.cum_volume <= 0.0 or self.samples_count < self.min_samples_for_sigma:
            return 0.0
        var = max(0.0, self.m2_weighted / self.cum_volume)
        return math.sqrt(var)

    def evaluate_candle_close(
        self,
        candle: Candle,
        update_vwap_with_candle: bool = False,
    ) -> VwapSnapshot:
        """
        Calcula o snapshot VWAP no fechamento do candle M1 (`C_t`).
        Se `update_vwap_with_candle=True` (ex.: em replay/testes sem stream de ticks),
        também incorpora o candle ao acumulador VWAP antes de medir a distância.
        """
        self._ensure_session_date(candle.open_time)
        if update_vwap_with_candle or self.mean_vwap is None:
            self.update_from_candle(candle, source="MT5_M1")

        vwap_val = self.mean_vwap
        std_val = self.std_vwap
        close_p = float(candle.close)

        if vwap_val is None:
            snap = VwapSnapshot(
                timestamp=candle.close_time,
                close_price=close_p,
                vwap_valor=None,
                std_vwap=0.0,
                dist_vwap_pts=0.0,
                dist_vwap_sigma=0.0,
                regime_vwap="INDEFINIDO",
                sustained_bars=0,
                cum_volume=self.cum_volume,
                samples_count=self.samples_count,
                source=self.source,
            )
            self.last_snapshot = snap
            return snap

        dist_pts = close_p - vwap_val
        dist_sigma = (dist_pts / std_val) if std_val > 1e-6 else 0.0

        if dist_pts > 0.0:
            side = "ACIMA_VWAP"
        elif dist_pts < 0.0:
            side = "ABAIXO_VWAP"
        else:
            side = "NA_VWAP"

        if side in ("ACIMA_VWAP", "ABAIXO_VWAP"):
            if self._last_side == side:
                self._side_streak += 1
            else:
                self._last_side = side
                self._side_streak = 1
            regime = side if self._side_streak >= self.sustained_bars_required else "NA_VWAP"
        else:
            self._last_side = None
            self._side_streak = 0
            regime = "NA_VWAP"

        snap = VwapSnapshot(
            timestamp=candle.close_time,
            close_price=close_p,
            vwap_valor=vwap_val,
            std_vwap=std_val,
            dist_vwap_pts=dist_pts,
            dist_vwap_sigma=dist_sigma,
            regime_vwap=regime,
            sustained_bars=self._side_streak,
            cum_volume=self.cum_volume,
            samples_count=self.samples_count,
            source=self.source,
        )
        self.last_snapshot = snap
        return snap
