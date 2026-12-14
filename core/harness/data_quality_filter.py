"""
core/harness/data_quality_filter.py
========================================================================================
Camada externa de Filtro de Qualidade de Dados e Microestrutura baseada nos dados
do MetaTrader 5 (Bid, Ask, Spread, Volume e Volatilidade).

REGRA DE OURO: Este módulo NÃO altera a lógica interna das estratégias (como o
ScalperGlaucio). Ele atua externamente antes de confirmar/rotear um sinal gerado,
bloqueando sinais contaminados por spread aberto, baixa liquidez ou volatilidade anômala.
========================================================================================
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Deque, Dict, List, Optional

from core.contract import TZ_BRASILIA
from core.models import Candle
from feeds.base_feed import FeedHealth


@dataclass(frozen=True)
class AssetQualityProfile:
    """Limites de qualidade de microestrutura calibrados por classe de ativo B3."""
    max_spread: float
    min_candle_volume: float
    min_volatility: float
    max_volatility: float
    max_quote_age_ms: float = 5000.0


# Perfis padrão para os 10 ativos alvo do PROJECT_SPEC.md
DEFAULT_ASSET_QUALITY_PROFILES: Dict[str, AssetQualityProfile] = {
    "WIN": AssetQualityProfile(max_spread=10.0, min_candle_volume=100.0, min_volatility=10.0, max_volatility=450.0),
    "WDO": AssetQualityProfile(max_spread=1.0, min_candle_volume=50.0, min_volatility=0.5, max_volatility=25.0),
    "WSP": AssetQualityProfile(max_spread=1.5, min_candle_volume=5.0, min_volatility=0.25, max_volatility=40.0),
    "DI1": AssetQualityProfile(max_spread=0.03, min_candle_volume=50.0, min_volatility=0.005, max_volatility=0.50),
    "EQUITY": AssetQualityProfile(max_spread=0.04, min_candle_volume=500.0, min_volatility=0.01, max_volatility=1.50),
}


def resolve_quality_profile(ticker: str) -> AssetQualityProfile:
    """Seleciona o perfil padrão apropriado para o ticker alvo."""
    sym = (ticker or "").strip().upper()
    if sym.startswith(("WIN", "IND")):
        return DEFAULT_ASSET_QUALITY_PROFILES["WIN"]
    if sym.startswith(("WDO", "DOL")):
        return DEFAULT_ASSET_QUALITY_PROFILES["WDO"]
    if sym.startswith(("WSP", "ISP")):
        return DEFAULT_ASSET_QUALITY_PROFILES["WSP"]
    if sym.startswith("DI1"):
        return DEFAULT_ASSET_QUALITY_PROFILES["DI1"]
    return DEFAULT_ASSET_QUALITY_PROFILES["EQUITY"]


@dataclass
class DataQualityConfig:
    """Configuração global dos filtros de qualidade da camada de market data (MT5)."""
    atr_window: int = 14
    require_book_quotes: bool = True
    require_healthy_feed: bool = True
    min_session_volume: float = 0.0
    overrides: Dict[str, AssetQualityProfile] = field(default_factory=dict)

    def get_profile(self, ticker: str) -> AssetQualityProfile:
        sym = (ticker or "").strip().upper()
        if sym in self.overrides:
            return self.overrides[sym]
        return resolve_quality_profile(sym)


@dataclass
class DataQualityDecision:
    """Resultado auditável da validação de qualidade para um sinal."""
    approved: bool
    ticker: str
    reasons: List[str] = field(default_factory=list)
    spread: Optional[float] = None
    candle_volume: float = 0.0
    session_volume: float = 0.0
    candle_range: float = 0.0
    atr_value: float = 0.0
    quote_age_ms: Optional[float] = None


class DataQualityFilter:
    """
    Filtro externo de qualidade de dados de mercado (MetaTrader 5).

    Verifica:
      1. Saúde e frescor da conexão (`is_healthy` e `quote_age_ms`).
      2. Presença e integridade de Bid/Ask (`bid > 0`, `ask >= bid`) e spread <= limite.
      3. Volume mínimo no candle de gatilho e volume mínimo de sessão (`GetVolume`).
      4. Volatilidade aceitável (amplitude da barra e média móvel de range / ATR).
    """

    def __init__(self, config: Optional[DataQualityConfig] = None):
        self.config = config or DataQualityConfig()
        self._ranges_by_ticker: Dict[str, Deque[float]] = defaultdict(
            lambda: deque(maxlen=max(1, self.config.atr_window))
        )

    def update_candle(self, ticker: str, candle: Candle) -> float:
        """Registra a amplitude do candle fechado de 1m e retorna a volatilidade média (ATR simples)."""
        sym = (ticker or "").strip().upper()
        rng = max(0.0, float(candle.high) - float(candle.low))
        buf = self._ranges_by_ticker[sym]
        buf.append(rng)
        return sum(buf) / len(buf) if buf else 0.0

    def get_atr(self, ticker: str) -> float:
        sym = (ticker or "").strip().upper()
        buf = self._ranges_by_ticker.get(sym)
        if not buf:
            return 0.0
        return sum(buf) / len(buf)

    def evaluate(
        self,
        ticker: str,
        candle: Candle,
        bid: Optional[float],
        ask: Optional[float],
        session_volume: float,
        last_update: Optional[datetime] = None,
        feed_health: Optional[FeedHealth] = None,
        now: Optional[datetime] = None,
    ) -> DataQualityDecision:
        """Avalia se a microestrutura e os dados da DLL permitem confirmar o sinal."""
        sym = (ticker or "").strip().upper()
        profile = self.config.get_profile(sym)
        reasons: List[str] = []

        # 1. Saúde da DLL e frescor da cotação
        if self.config.require_healthy_feed and feed_health is not None and not feed_health.is_healthy:
            reasons.append(f"FEED_UNHEALTHY: {feed_health.status.value} ({feed_health.error_message})")

        quote_age_ms: Optional[float] = None
        if last_update is not None:
            ref_now = now or datetime.now(last_update.tzinfo or TZ_BRASILIA)
            quote_age_ms = max(0.0, (ref_now - last_update).total_seconds() * 1000.0)
            if quote_age_ms > profile.max_quote_age_ms:
                reasons.append(f"STALE_QUOTE: idade {quote_age_ms:.0f}ms > {profile.max_quote_age_ms:.0f}ms")

        # 2. Integridade Bid/Ask e Spread
        spread: Optional[float] = None
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            if self.config.require_book_quotes:
                reasons.append("BOOK_UNAVAILABLE: Bid/Ask ausentes ou zerados na DLL")
        elif ask < bid:
            reasons.append(f"CROSSED_BOOK: Ask({ask}) < Bid({bid}) (possível leilão/anomalia)")
        else:
            spread = round(ask - bid, 6)
            if spread > profile.max_spread + 1e-9:
                reasons.append(f"WIDE_SPREAD: {spread:.4f} > max {profile.max_spread:.4f}")

        # 3. Volume mínimo (candle atual e sessão)
        c_vol = float(candle.volume)
        s_vol = float(session_volume)
        if c_vol < profile.min_candle_volume:
            reasons.append(f"LOW_CANDLE_VOLUME: {c_vol:.0f} < min {profile.min_candle_volume:.0f}")
        if self.config.min_session_volume > 0 and s_vol < self.config.min_session_volume:
            reasons.append(f"LOW_SESSION_VOLUME: {s_vol:.0f} < min {self.config.min_session_volume:.0f}")

        # 4. Volatilidade aceitável (amplitude da barra e ATR recente)
        c_range = max(0.0, float(candle.high) - float(candle.low))
        atr = self.get_atr(sym)
        vol_metric = atr if atr > 0 else c_range
        if vol_metric < profile.min_volatility:
            reasons.append(f"LOW_VOLATILITY: {vol_metric:.4f} < min {profile.min_volatility:.4f}")
        elif vol_metric > profile.max_volatility:
            reasons.append(f"HIGH_VOLATILITY: {vol_metric:.4f} > max {profile.max_volatility:.4f}")

        return DataQualityDecision(
            approved=(len(reasons) == 0),
            ticker=sym,
            reasons=reasons,
            spread=spread,
            candle_volume=c_vol,
            session_volume=s_vol,
            candle_range=c_range,
            atr_value=atr,
            quote_age_ms=quote_age_ms,
        )
