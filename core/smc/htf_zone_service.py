"""
core/smc/htf_zone_service.py
========================================================================================
Serviço de Zonas HTF (FVG + Liquidez EQH/EQL) em Tempo Real para Confluência no M1.

Reutiliza por composição (sem alterar fórmulas legadas):
  - `MultiTimeframeCandleAggregator` (`core/candle_aggregator.py`)
  - `FGVMTFScanner(auto_load=False)` (`analysis/fvg_mtf_scanner.py`)
  - `MultiTimeframeMarketEngine` (`analysis/market_structure.py`)
  - `LiquidityPoolEngine` (`analysis/smc_advanced.py`)

Monitora os tempos gráficos maiores configurados (padrão: 5M, 10M, 15M, 30M, 60M),
faz warm-up histórico no arranque via `MT5Provider.get_candles()` e responde em O(N)
reduzido (apenas zonas abertas) no fechamento de cada candle M1.
========================================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from analysis.fvg_mtf_scanner import ActiveMTFFVG, FGVMTFScanner
from analysis.market_structure import MultiTimeframeMarketEngine
from analysis.smc_advanced import LiquidityPoolEngine
from core.candle_aggregator import MultiTimeframeCandleAggregator
from core.contract import AssetSpec, WIN_SPEC
from core.models import Candle, LiquidityPool


@dataclass(frozen=True)
class HTFConfluenceResult:
    """Resultado da consulta espacial de confluência HTF no fechamento de um candle M1."""

    has_confluence: bool
    tag: str  # ex.: "FVG_60M", "FVG_15M", "LIQ_EQH_30M", "NONE"
    zone_kind: str  # "FVG" | "LIQUIDITY_POOL" | "NONE"
    timeframe: int = 0
    zone_bottom: float = 0.0
    zone_top: float = 0.0
    distance_pts: float = 0.0
    details: str = ""


class HTFZoneService:
    """Mantém zonas FVG e pools de liquidez (EQH/EQL) HTF sincronizados no fechamento M1."""

    def __init__(
        self,
        timeframes: Iterable[int] = (5, 10, 15, 30, 60),
        min_fvg_size: float = 10.0,
        liquidity_tolerance_pts: float = 15.0,
        asset_spec: Optional[AssetSpec] = None,
    ):
        self.spec = asset_spec or WIN_SPEC
        # Ordenado de maior para menor timeframe para precedência macro -> micro
        self.timeframes: Tuple[int, ...] = tuple(sorted({int(tf) for tf in timeframes if int(tf) >= 5}, reverse=True))
        self.min_fvg_size = float(min_fvg_size)

        self.structure_engine = MultiTimeframeMarketEngine(asset_spec=self.spec)
        self.fvg_scanner = FGVMTFScanner(
            min_fvg_size=self.min_fvg_size,
            default_approach_radius=150.0,
            asset_spec=self.spec,
            auto_load=False,  # estritamente em memória (zero escrita/leitura de disco no caminho quente)
        )
        self.liquidity_engines: Dict[int, LiquidityPoolEngine] = {
            tf: LiquidityPoolEngine(tolerance_pts=liquidity_tolerance_pts, asset_spec=self.spec)
            for tf in self.timeframes
        }
        self.aggregator = MultiTimeframeCandleAggregator(on_candle_closed=self._on_aggregated_candle)
        self._warmed_counts: Dict[int, int] = {tf: 0 for tf in self.timeframes}

    def _on_aggregated_candle(self, candle: Candle) -> None:
        tf = candle.timeframe
        if tf == 1:
            return
        if tf not in self.timeframes:
            return
        self.register_htf_candle(candle)

    def register_htf_candle(self, candle: Candle) -> None:
        """Alimenta um candle HTF fechado diretamente (warm-up ou fechamento agregado)."""
        if not candle.is_closed:
            return
        tf = candle.timeframe
        if tf not in self.timeframes:
            return
        self.structure_engine.process_closed_candle(candle)
        self.fvg_scanner.register_candle(candle)
        self.fvg_scanner.sync_from_engine(self.structure_engine)

        analyzer = self.structure_engine.analyzers.get(tf)
        liq_engine = self.liquidity_engines.get(tf)
        if analyzer is not None and liq_engine is not None:
            if analyzer.pivots:
                liq_engine.update_from_pivots(analyzer.pivots, timeframe=tf)
            liq_engine.check_pool_sweep(candle)

    def warmup_from_provider(
        self,
        provider: Any,
        symbol: str,
        bars_per_tf: int = 120,
    ) -> Dict[int, int]:
        """Carrega barras históricas fechadas de cada timeframe HTF no arranque."""
        loaded: Dict[int, int] = {}
        for tf in self.timeframes:
            try:
                candles = provider.get_candles(
                    symbol=symbol,
                    timeframe_minutes=tf,
                    count=int(bars_per_tf),
                    include_forming=False,
                )
            except Exception:
                candles = []
            cnt = 0
            for c in candles:
                if c.is_closed:
                    self.register_htf_candle(c)
                    cnt += 1
            loaded[tf] = cnt
            self._warmed_counts[tf] = cnt
        return loaded

    def on_m1_candle_closed(self, candle: Candle) -> None:
        """Atualiza agregação HTF e checa liquidação de FVGs com os extremos do candle M1 fechado."""
        if not candle.is_closed:
            return
        self.fvg_scanner.register_price_tick(candle.close)
        self.aggregator.process_1m_candle(candle)

    def get_active_fvg_summary(self) -> Dict[int, int]:
        """Retorna contagem de FVGs abertos por timeframe monitorado."""
        return {tf: len(self.fvg_scanner.get_unliquidated_fvgs(timeframe=tf)) for tf in self.timeframes}

    def get_active_liquidity_pools(self, timeframe: int) -> List[LiquidityPool]:
        eng = self.liquidity_engines.get(timeframe)
        if eng is None:
            return []
        return [p for p in eng.active_pools if not p.is_swept]

    def find_confluence(
        self,
        candle: Candle,
        direction: str,
        tolerance_pts: float = 40.0,
    ) -> HTFConfluenceResult:
        """
        Verifica se o candle M1 (`candle.low`..`candle.high` / `candle.close`) está
        em confluência espacial com uma zona HTF de FVG ou liquidez alinhada à direção:
          - `SELL`/`SHORT`: FVG BEARISH (resistência) ou pool EQH (Buy-Side Liquidity acima).
          - `BUY`/`LONG`  : FVG BULLISH (suporte) ou pool EQL (Sell-Side Liquidity abaixo).

        Precedência: maior timeframe primeiro (`60M > 30M > 15M > 10M > 5M`), priorizando FVG
        e, na ausência deste, pool de liquidez no mesmo ou maior timeframe.
        """
        d = (direction or "").strip().upper()
        is_sell = d in ("SELL", "SHORT", "VENDA")
        expected_fvg_dir = "BEARISH" if is_sell else "BULLISH"
        expected_pool_type = "EQH" if is_sell else "EQL"
        tol = max(0.0, float(tolerance_pts))

        c_low = float(candle.low)
        c_high = float(candle.high)
        c_close = float(candle.close)

        best_liq: Optional[HTFConfluenceResult] = None

        for tf in self.timeframes:
            # 1. FVG HTF aberto não liquidado
            fvgs: List[ActiveMTFFVG] = self.fvg_scanner.get_unliquidated_fvgs(timeframe=tf)
            best_fvg_match: Optional[Tuple[float, ActiveMTFFVG]] = None
            for fvg in fvgs:
                if fvg.direction != expected_fvg_dir:
                    continue
                # Sobreposição do range do candle com a zona expandida por tolerância
                overlaps = (c_high >= (fvg.bottom - tol)) and (c_low <= (fvg.top + tol))
                if not overlaps:
                    continue
                if fvg.bottom <= c_close <= fvg.top:
                    dist = 0.0
                else:
                    dist = min(abs(c_close - fvg.bottom), abs(c_close - fvg.top))
                if best_fvg_match is None or dist < best_fvg_match[0]:
                    best_fvg_match = (dist, fvg)

            if best_fvg_match is not None:
                dist, fvg = best_fvg_match
                return HTFConfluenceResult(
                    has_confluence=True,
                    tag=f"FVG_{tf}M",
                    zone_kind="FVG",
                    timeframe=tf,
                    zone_bottom=fvg.bottom,
                    zone_top=fvg.top,
                    distance_pts=round(dist, 2),
                    details=f"FVG {expected_fvg_dir} {tf}M [{fvg.bottom:.0f}-{fvg.top:.0f}] (CE {fvg.ce_50:.0f})",
                )

            # 2. Pool de liquidez HTF (EQH para venda / EQL para compra)
            if best_liq is None:
                eng = self.liquidity_engines.get(tf)
                if eng is not None:
                    for pool in eng.active_pools:
                        if pool.pool_type != expected_pool_type:
                            continue
                        # Aceita pools ainda ativos ou recém-varridos no próprio nível
                        lvl = float(pool.price_level)
                        near_high = is_sell and (c_high >= lvl - tol and c_low <= lvl + tol)
                        near_low = (not is_sell) and (c_low <= lvl + tol and c_high >= lvl - tol)
                        if near_high or near_low:
                            dist = abs(c_close - lvl)
                            best_liq = HTFConfluenceResult(
                                has_confluence=True,
                                tag=f"LIQ_{expected_pool_type}_{tf}M",
                                zone_kind="LIQUIDITY_POOL",
                                timeframe=tf,
                                zone_bottom=lvl - pool.tolerance_pts,
                                zone_top=lvl + pool.tolerance_pts,
                                distance_pts=round(dist, 2),
                                details=f"Pool {expected_pool_type} {tf}M em {lvl:.0f}",
                            )
                            break

        if best_liq is not None:
            return best_liq

        return HTFConfluenceResult(
            has_confluence=False,
            tag="NONE",
            zone_kind="NONE",
            timeframe=0,
            zone_bottom=0.0,
            zone_top=0.0,
            distance_pts=0.0,
            details="",
        )
