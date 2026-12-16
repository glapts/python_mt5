"""
core/smc/vwap_smc_engine.py
========================================================================================
Máquina de Estados Determinística da Fase 1 (VWAP Intraday + Pivôs/CHoCH/BoS + Recusa M1
+ Confluência HTF + Corredor de Stop 60-150 pts / Alvo 175 pts).

Avaliação estritamente no fechamento do candle M1 (`candle.is_closed == True`),
totalmente espelhada para ALTA (`BUY`) e BAIXA (`SELL`), sem alterar nenhuma fórmula
matemática existente de `ScalperGlaucio` ou `TimeframeStructureAnalyzer`.
========================================================================================
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional, Tuple

from core.contract import round_to_tick
from core.models import Candle
from core.smc.htf_zone_service import HTFConfluenceResult, HTFZoneService
from core.smc.vwap_intraday_tracker import VwapIntradayTracker, VwapSnapshot
from core.smc.vwap_smc_config import Fase1Config


@dataclass(frozen=True)
class SwingPivot:
    """Pivô estrutural M1 confirmado sem look-ahead bias (após `k` barras à direita)."""

    pivot_type: str  # "HIGH" | "LOW"
    price: float
    bar_index: int
    confirmed_bar_index: int
    timestamp: datetime
    broken: bool = False


@dataclass(frozen=True)
class VwapSmcSignal:
    """Sinal estruturado (executado ou descartado) gerado no fechamento de um candle M1."""

    signal_id: str
    timestamp_sinal: datetime
    ativo: str
    direcao: str  # "BUY" | "SELL"
    setup: str  # "TENDENCIA_VWAP" | "RETORNO_VWAP"
    regime_vwap: str  # "ACIMA_VWAP" | "ABAIXO_VWAP"
    vwap_valor: float
    dist_vwap_pts: float
    dist_vwap_sigma: float
    htf_zona_confluente: str  # ex.: "FVG_15M", "FVG_60M", "LIQ_EQH_30M", "NONE"
    gatilho_tipo: str  # "ENGOLFO" | "PAVIO_DEFESA" | "CHOCH_BOS"
    decisao: str  # "EXECUTADO_MERCADO" | "SKIP_STOP_ESTIRADO" | "SKIP_ZONA_PROIBIDA"
    motivo_decisao: str
    preco_referencia: float
    sl_price: float
    tp_price: float
    sl_pontos: float
    tp_pontos: float
    raw_stop_dist_pts: float
    candle_mid_50: float  # 50% do candle t (preço da ordem limite shadow 2m)
    candle_volume: float
    vol_sma_20: float
    has_sweep: bool = False
    is_choch: bool = False
    is_bos: bool = False


class VwapSmcEngine:
    """
    Motor determinístico da Fase 1 em M1 (espelhado Alta/Baixa).

    Fluxo por fechamento de candle M1:
      1. Atualiza histórico de candles e VWAP/sigma.
      2. Atualiza zonas HTF (se `htf_service` acoplado).
      3. Confirma novos pivôs fractais (k=2 ou 3) filtrados por `MIN_SWING_PTS`.
      4. Detecta `CHoCH` e `BoS` por fechamento de corpo (`C_t`).
      5. Detecta Gatilhos de Recusa M1 (Regra A Engolfo / Regra B Pavio + Esforço Volume).
      6. Aplica Matriz de Setups (`TENDENCIA_VWAP` e `RETORNO_VWAP`) espelhada pelo regime VWAP.
      7. Calcula stop estrutural (`max(H_t,H_{t-1})+20` / `min(L_t,L_{t-1})-20`) e corredor de risco.
    """

    def __init__(
        self,
        symbol: str,
        config: Optional[Fase1Config] = None,
        vwap_tracker: Optional[VwapIntradayTracker] = None,
        htf_service: Optional[HTFZoneService] = None,
    ):
        self.symbol = (symbol or "WIN").strip().upper()
        self.config = config or Fase1Config()
        self.vwap_tracker = vwap_tracker or VwapIntradayTracker(
            min_samples_for_sigma=self.config.min_vwap_bars_for_sigma,
            sustained_bars_required=self.config.vwap_sustained_bars,
        )
        self.htf_service = htf_service

        self.session_date: Optional[date] = None
        self.candles: List[Candle] = []

        # Estado de estrutura M1
        self.pivots: List[SwingPivot] = []
        self.last_swing_high: Optional[SwingPivot] = None
        self.last_swing_low: Optional[SwingPivot] = None
        self.micro_trend: str = "NEUTRAL"  # "BULL" | "BEAR" | "NEUTRAL"
        self.last_vwap_snapshot: Optional[VwapSnapshot] = None
        self.signals_history: List[VwapSmcSignal] = []

    def reset_session(self, new_date: date) -> None:
        self.session_date = new_date
        self.candles.clear()
        self.pivots.clear()
        self.last_swing_high = None
        self.last_swing_low = None
        self.micro_trend = "NEUTRAL"
        self.last_vwap_snapshot = None

    def _confirm_pivots(self) -> None:
        """Confirma pivô fractal simétrico `k` filtrado por deslocamento mínimo `MIN_SWING_PTS`."""
        k = self.config.pivot_k
        n = len(self.candles)
        if n < (2 * k + 1):
            return

        mid_idx = n - 1 - k
        mid = self.candles[mid_idx]
        left = self.candles[mid_idx - k : mid_idx]
        right = self.candles[mid_idx + 1 : mid_idx + k + 1]
        neighbors = left + right

        # --- Candidato Pivot HIGH ---
        is_high = all(mid.high >= c.high for c in neighbors) and any(mid.high > c.high for c in neighbors)
        if is_high:
            if self.last_swing_low is not None:
                swing_amp = mid.high - self.last_swing_low.price
            else:
                local_min = min(c.low for c in neighbors)
                swing_amp = mid.high - local_min
            if swing_amp >= self.config.min_swing_pts:
                new_p = SwingPivot(
                    pivot_type="HIGH",
                    price=float(mid.high),
                    bar_index=mid_idx,
                    confirmed_bar_index=n - 1,
                    timestamp=mid.close_time,
                    broken=False,
                )
                # Evita empilhar pivô mais baixo sem fundo estrutural intermediário
                if (
                    self.last_swing_high is None
                    or self.last_swing_high.broken
                    or (self.last_swing_low is not None and self.last_swing_low.bar_index > self.last_swing_high.bar_index)
                    or new_p.price > self.last_swing_high.price
                ):
                    self.pivots.append(new_p)
                    self.last_swing_high = new_p

        # --- Candidato Pivot LOW ---
        is_low = all(mid.low <= c.low for c in neighbors) and any(mid.low < c.low for c in neighbors)
        if is_low:
            if self.last_swing_high is not None:
                swing_amp = self.last_swing_high.price - mid.low
            else:
                local_max = max(c.high for c in neighbors)
                swing_amp = local_max - mid.low
            if swing_amp >= self.config.min_swing_pts:
                new_p = SwingPivot(
                    pivot_type="LOW",
                    price=float(mid.low),
                    bar_index=mid_idx,
                    confirmed_bar_index=n - 1,
                    timestamp=mid.close_time,
                    broken=False,
                )
                if (
                    self.last_swing_low is None
                    or self.last_swing_low.broken
                    or (self.last_swing_high is not None and self.last_swing_high.bar_index > self.last_swing_low.bar_index)
                    or new_p.price < self.last_swing_low.price
                ):
                    self.pivots.append(new_p)
                    self.last_swing_low = new_p

    def _detect_structure_break(self, candle: Candle) -> Tuple[Optional[str], Optional[str]]:
        """
        Detecta CHoCH e BoS por fechamento de corpo (`candle.close`).
        Retorna `(event_type, direction)` onde:
          - `event_type`: `"CHOCH"` | `"BOS"` | `None`
          - `direction`: `"BUY"` | `"SELL"` | `None`
        """
        c_close = float(candle.close)

        # Rompimento de topo estrutural por fechamento de corpo -> ALTA
        if self.last_swing_high is not None and not self.last_swing_high.broken:
            if c_close > self.last_swing_high.price:
                self.last_swing_high = SwingPivot(
                    pivot_type=self.last_swing_high.pivot_type,
                    price=self.last_swing_high.price,
                    bar_index=self.last_swing_high.bar_index,
                    confirmed_bar_index=self.last_swing_high.confirmed_bar_index,
                    timestamp=self.last_swing_high.timestamp,
                    broken=True,
                )
                ev = "BOS" if self.micro_trend == "BULL" else "CHOCH"
                self.micro_trend = "BULL"
                return ev, "BUY"

        # Rompimento de fundo estrutural por fechamento de corpo -> BAIXA
        if self.last_swing_low is not None and not self.last_swing_low.broken:
            if c_close < self.last_swing_low.price:
                self.last_swing_low = SwingPivot(
                    pivot_type=self.last_swing_low.pivot_type,
                    price=self.last_swing_low.price,
                    bar_index=self.last_swing_low.bar_index,
                    confirmed_bar_index=self.last_swing_low.confirmed_bar_index,
                    timestamp=self.last_swing_low.timestamp,
                    broken=True,
                )
                ev = "BOS" if self.micro_trend == "BEAR" else "CHOCH"
                self.micro_trend = "BEAR"
                return ev, "SELL"

        return None, None

    def _compute_vol_sma(self) -> float:
        """Calcula SMA(Vol, 20) estritamente sobre candles ANTERIORES a `t` (zero look-ahead)."""
        prev_candles = self.candles[:-1]
        if not prev_candles:
            return 0.0
        window = prev_candles[-self.config.vol_sma_period :]
        return sum(float(c.volume) for c in window) / float(len(window))

    def _detect_rejection_trigger(
        self,
        curr: Candle,
        prev: Candle,
        direction: str,
        vol_sma: float,
    ) -> Tuple[Optional[str], bool]:
        """
        Avalia Gatilhos de Recusa M1 (Seção 4.3) espelhados para VENDA e COMPRA:
          - Regra A (Engolfo / Stop do Candle Anterior)
          - Regra B (Pavio de Defesa >= 2x corpo + fechamento no terço extremo <= 0.35)
          - Filtro de Esforço: Vol_t >= 1.2 * SMA(Vol, 20)
        Retorna `(gatilho_tipo, has_sweep)`.
        """
        # Exige histórico mínimo para SMA de volume e confirmação de esforço
        if len(self.candles) - 1 < self.config.vol_sma_period:
            return None, False
        if vol_sma <= 0.0 or float(curr.volume) < (self.config.vol_multiplier * vol_sma):
            return None, False

        rng = float(curr.high) - float(curr.low)
        body = abs(float(curr.close) - float(curr.open))

        if direction == "SELL":
            has_sweep = float(curr.high) >= float(prev.high)
            # Regra A: Engolfo de baixa
            is_prev_bull = float(prev.close) > float(prev.open)
            is_curr_bear = float(curr.close) < float(curr.open)
            if self.config.engulf_mode == "STRICT":
                break_ok = float(curr.close) < float(prev.low)
            else:
                break_ok = float(curr.close) < float(prev.open)
            sweep_ok = (not self.config.require_sweep_on_engulf) or has_sweep
            regra_a = is_prev_bull and is_curr_bear and break_ok and sweep_ok

            # Regra B: Pavio de defesa superior
            regra_b = False
            if rng > 0.0:
                upper_wick = float(curr.high) - max(float(curr.open), float(curr.close))
                wick_ok = (
                    (upper_wick >= self.config.wick_body_ratio * body)
                    if body > 0.0
                    else (upper_wick >= self.config.min_doji_wick_pts)
                )
                close_pos = (float(curr.close) - float(curr.low)) / rng
                regra_b = wick_ok and (close_pos <= self.config.close_extreme_pct)

            if regra_a:
                return "ENGOLFO", has_sweep
            if regra_b:
                return "PAVIO_DEFESA", has_sweep
            return None, has_sweep

        # --- Espelhado: COMPRA (`BUY`) ---
        has_sweep = float(curr.low) <= float(prev.low)
        is_prev_bear = float(prev.close) < float(prev.open)
        is_curr_bull = float(curr.close) > float(curr.open)
        if self.config.engulf_mode == "STRICT":
            break_ok = float(curr.close) > float(prev.high)
        else:
            break_ok = float(curr.close) > float(prev.open)
        sweep_ok = (not self.config.require_sweep_on_engulf) or has_sweep
        regra_a = is_prev_bear and is_curr_bull and break_ok and sweep_ok

        regra_b = False
        if rng > 0.0:
            lower_wick = min(float(curr.open), float(curr.close)) - float(curr.low)
            wick_ok = (
                (lower_wick >= self.config.wick_body_ratio * body)
                if body > 0.0
                else (lower_wick >= self.config.min_doji_wick_pts)
            )
            # Fechamento no terço superior: (H_t - C_t) / (H_t - L_t) <= 0.35
            close_from_high = (float(curr.high) - float(curr.close)) / rng
            regra_b = wick_ok and (close_from_high <= self.config.close_extreme_pct)

        if regra_a:
            return "ENGOLFO", has_sweep
        if regra_b:
            return "PAVIO_DEFESA", has_sweep
        return None, has_sweep

    def _has_double_extreme(self, curr: Candle, direction: str, lookback: int = 10, tol_pts: float = 20.0) -> bool:
        """Verifica fundo duplo (BUY) ou topo duplo (SELL) recente no M1 para reforçar Setup B."""
        if len(self.candles) < 4:
            return False
        recent = self.candles[max(0, len(self.candles) - 1 - lookback) : -2]
        if not recent:
            return False
        if direction == "BUY":
            return any(abs(float(curr.low) - float(c.low)) <= tol_pts for c in recent)
        return any(abs(float(curr.high) - float(c.high)) <= tol_pts for c in recent)

    def _build_signal(
        self,
        curr: Candle,
        prev: Candle,
        vwap_snap: VwapSnapshot,
        direction: str,
        setup: str,
        htf: HTFConfluenceResult,
        gatilho_tipo: str,
        vol_sma: float,
        has_sweep: bool,
        is_choch: bool,
        is_bos: bool,
        blocked_reason: Optional[str] = None,
    ) -> VwapSmcSignal:
        """Calcula stop estrutural (Seção 5.1) e classifica corredor de risco (Seção 5.2)."""
        tick = self.config.tick_size
        entry_ref = round_to_tick(float(curr.close), tick)
        mid_50 = round_to_tick((float(curr.high) + float(curr.low)) / 2.0, tick)

        if direction == "SELL":
            raw_sl = round_to_tick(max(float(curr.high), float(prev.high)) + self.config.stop_buffer_pts, tick)
            raw_stop_dist = max(0.0, raw_sl - entry_ref)
            tp_price = round_to_tick(entry_ref - self.config.target_pts, tick)
        else:
            raw_sl = round_to_tick(min(float(curr.low), float(prev.low)) - self.config.stop_buffer_pts, tick)
            raw_stop_dist = max(0.0, entry_ref - raw_sl)
            tp_price = round_to_tick(entry_ref + self.config.target_pts, tick)

        eff_sl_price = raw_sl
        eff_stop_pts = raw_stop_dist
        eff_max_stop = self.config.effective_max_stop_pts(curr.close_time.time())

        if blocked_reason is not None:
            decisao = "SKIP_ZONA_PROIBIDA"
            motivo = blocked_reason
        elif raw_stop_dist < self.config.min_stop_pts:
            if self.config.adjust_short_stop_to_min:
                eff_stop_pts = round_to_tick(self.config.min_stop_pts, tick)
                eff_sl_price = round_to_tick(
                    entry_ref + eff_stop_pts if direction == "SELL" else entry_ref - eff_stop_pts,
                    tick,
                )
                decisao = "EXECUTADO_MERCADO"
                motivo = f"STOP_AJUSTADO_MINIMO ({raw_stop_dist:.0f} -> {eff_stop_pts:.0f} pts)"
            else:
                decisao = "SKIP_ZONA_PROIBIDA"
                motivo = f"STOP_CURTO ({raw_stop_dist:.0f} < {self.config.min_stop_pts:.0f} pts)"
        elif raw_stop_dist <= eff_max_stop:
            decisao = "EXECUTADO_MERCADO"
            motivo = f"CORREDOR_OK ({raw_stop_dist:.0f} pts <= {eff_max_stop:.0f} pts)"
        else:
            decisao = "SKIP_STOP_ESTIRADO"
            motivo = f"STOP_ESTIRADO ({raw_stop_dist:.0f} > {eff_max_stop:.0f} pts; shadow limite 2m @ {mid_50:.0f})"

        sig_id = f"F1_{setup[:4]}_{direction}_{curr.close_time.strftime('%H%M')}_{uuid.uuid4().hex[:6].upper()}"
        return VwapSmcSignal(
            signal_id=sig_id,
            timestamp_sinal=curr.close_time,
            ativo=self.symbol,
            direcao=direction,
            setup=setup,
            regime_vwap=vwap_snap.regime_vwap,
            vwap_valor=round(float(vwap_snap.vwap_valor or 0.0), 2),
            dist_vwap_pts=round(vwap_snap.dist_vwap_pts, 2),
            dist_vwap_sigma=round(vwap_snap.dist_vwap_sigma, 3),
            htf_zona_confluente=htf.tag,
            gatilho_tipo=gatilho_tipo,
            decisao=decisao,
            motivo_decisao=motivo,
            preco_referencia=entry_ref,
            sl_price=eff_sl_price,
            tp_price=tp_price,
            sl_pontos=round(eff_stop_pts, 2),
            tp_pontos=round(self.config.target_pts, 2),
            raw_stop_dist_pts=round(raw_stop_dist, 2),
            candle_mid_50=mid_50,
            candle_volume=float(curr.volume),
            vol_sma_20=round(vol_sma, 2),
            has_sweep=has_sweep,
            is_choch=is_choch,
            is_bos=is_bos,
        )

    def on_candle_closed(
        self,
        candle: Candle,
        update_vwap_with_candle: bool = False,
        warmup_only: bool = False,
    ) -> List[VwapSmcSignal]:
        """
        Processa estritamente um candle M1 FECHADO (`candle.is_closed == True`).
        Em `warmup_only=True`, atualiza estrutura/VWAP/HTF sem emitir sinais.
        """
        if not candle.is_closed:
            return []

        c_date = candle.open_time.date()
        if self.session_date is None or c_date != self.session_date:
            self.reset_session(c_date)

        self.candles.append(candle)
        vwap_snap = self.vwap_tracker.evaluate_candle_close(
            candle,
            update_vwap_with_candle=update_vwap_with_candle,
        )
        self.last_vwap_snapshot = vwap_snap

        if self.htf_service is not None:
            self.htf_service.on_m1_candle_closed(candle)

        self._confirm_pivots()
        struct_ev, struct_dir = self._detect_structure_break(candle)

        if warmup_only or len(self.candles) < 2:
            return []

        if vwap_snap.vwap_valor is None or vwap_snap.regime_vwap not in ("ACIMA_VWAP", "ABAIXO_VWAP"):
            return []

        prev = self.candles[-2]
        vol_sma = self._compute_vol_sma()

        regime = vwap_snap.regime_vwap
        abs_dist = abs(vwap_snap.dist_vwap_pts)
        abs_sigma = abs(vwap_snap.dist_vwap_sigma)

        # Direção a favor (Setup A) e contra-tendência (Setup B) conforme regime macro VWAP
        trend_dir = "SELL" if regime == "ABAIXO_VWAP" else "BUY"
        return_dir = "BUY" if regime == "ABAIXO_VWAP" else "SELL"

        signals: List[VwapSmcSignal] = []

        # ------------------------------------------------------------------
        # SETUP A: TENDENCIA_VWAP (a favor do regime macro VWAP)
        # ------------------------------------------------------------------
        rej_trend, sweep_trend = self._detect_rejection_trigger(candle, prev, trend_dir, vol_sma)
        struct_trend_ok = (struct_dir == trend_dir) and (struct_ev in ("CHOCH", "BOS"))

        if struct_trend_ok or rej_trend is not None:
            htf_trend = (
                self.htf_service.find_confluence(candle, trend_dir, self.config.htf_confluence_tolerance_pts)
                if (self.htf_service is not None and self.config.enable_htf_confluence_filter)
                else HTFConfluenceResult(False, "NONE", "NONE")
            )
            gatilho = "CHOCH_BOS" if struct_trend_ok else (rej_trend or "ENGOLFO")

            blocked_reason: Optional[str] = None
            if abs_dist >= self.config.stretch_min_pts:
                blocked_reason = (
                    f"ESTICADO_CONTRA_TENDENCIA (|dist|={abs_dist:.0f} >= {self.config.stretch_min_pts:.0f} pts)"
                )
            elif abs_dist > self.config.trend_max_dist_pts and (
                not self.config.allow_stretched_trend_with_htf or not htf_trend.has_confluence
            ):
                blocked_reason = (
                    f"TENDENCIA_ESTICADA_H41 (|dist|={abs_dist:.0f} > {self.config.trend_max_dist_pts:.0f} pts)"
                    if not self.config.allow_stretched_trend_with_htf
                    else f"FORA_ZONA_VWAP_SEM_HTF (|dist|={abs_dist:.0f} > {self.config.trend_max_dist_pts:.0f} pts)"
                )
            elif self.config.block_htf_fvg_60m and htf_trend.tag == "FVG_60M":
                blocked_reason = "BLOQUEIO_IMA_FVG_60M (H41)"
            elif vwap_snap.sustained_bars < self.config.trend_min_vwap_sustained_bars:
                blocked_reason = (
                    f"VWAP_CHOP_SUSTAINED ({vwap_snap.sustained_bars} < {self.config.trend_min_vwap_sustained_bars}m)"
                )

            sig = self._build_signal(
                curr=candle,
                prev=prev,
                vwap_snap=vwap_snap,
                direction=trend_dir,
                setup="TENDENCIA_VWAP",
                htf=htf_trend,
                gatilho_tipo=gatilho,
                vol_sma=vol_sma,
                has_sweep=sweep_trend,
                is_choch=(struct_trend_ok and struct_ev == "CHOCH"),
                is_bos=(struct_trend_ok and struct_ev == "BOS"),
                blocked_reason=blocked_reason,
            )
            signals.append(sig)
            self.signals_history.append(sig)
            return signals

        # ------------------------------------------------------------------
        # SETUP B: RETORNO_VWAP (contra-tendência / retorno elástico)
        # Exige gatilho mais rígido: CHoCH M1 OU sweep + engolfo/fundo(topo) duplo
        # ------------------------------------------------------------------
        rej_ret, sweep_ret = self._detect_rejection_trigger(candle, prev, return_dir, vol_sma)
        is_choch_ret = (struct_dir == return_dir) and (struct_ev == "CHOCH")
        double_ext = self._has_double_extreme(candle, return_dir)
        strict_rej_ret = sweep_ret and (rej_ret == "ENGOLFO" or (rej_ret == "PAVIO_DEFESA" and double_ext))

        if is_choch_ret or strict_rej_ret:
            htf_ret = (
                self.htf_service.find_confluence(candle, return_dir, self.config.htf_confluence_tolerance_pts)
                if (self.htf_service is not None and self.config.enable_htf_confluence_filter)
                else HTFConfluenceResult(False, "NONE", "NONE")
            )
            gatilho = "CHOCH_BOS" if is_choch_ret else (rej_ret or "ENGOLFO")

            blocked_reason = None
            # Miolo/proximidade da VWAP bloqueado; esticado exige >= 600 pts OU (>= 2.0 sigma fora do miolo)
            if abs_dist < self.config.trend_max_dist_pts:
                blocked_reason = f"ZONA_MIOLO_VWAP (|dist|={abs_dist:.0f} < {self.config.trend_max_dist_pts:.0f} pts)"
            elif abs_dist < self.config.stretch_min_pts and abs_sigma < self.config.stretch_min_sigma:
                blocked_reason = (
                    f"NAO_ESTICADO (|dist|={abs_dist:.0f} < {self.config.stretch_min_pts:.0f} pts e "
                    f"|sigma|={abs_sigma:.2f} < {self.config.stretch_min_sigma:.2f})"
                )
            elif self.config.enable_htf_confluence_filter and not htf_ret.has_confluence:
                blocked_reason = "RETORNO_SEM_CONFLUENCIA_HTF"
            elif self.config.block_htf_fvg_60m and htf_ret.tag == "FVG_60M":
                blocked_reason = "BLOQUEIO_IMA_FVG_60M (H41)"

            sig = self._build_signal(
                curr=candle,
                prev=prev,
                vwap_snap=vwap_snap,
                direction=return_dir,
                setup="RETORNO_VWAP",
                htf=htf_ret,
                gatilho_tipo=gatilho,
                vol_sma=vol_sma,
                has_sweep=sweep_ret,
                is_choch=is_choch_ret,
                is_bos=False,
                blocked_reason=blocked_reason,
            )
            signals.append(sig)
            self.signals_history.append(sig)

        return signals
