"""
core/smc/shadow_limit_simulator.py
========================================================================================
Simulador Shadow de Ordem Limite 2 Minutos (Seção 5.2 da SPEC_MT5_VWAP_SMC_FASE1.md).

Quando um sinal válido possui `STOP_DIST > 150 pts`, o robô NÃO executa a mercado e NÃO
pendura ordem limite real na Fase 1 (`SKIP_STOP_ESTIRADO`). Em vez disso, este módulo
simula internamente, tick-a-tick, uma ordem limite nos 50% do candle `t` com:
  - Validade máxima de `120s` (2 minutos) -> `EXPIRADO_2M`
  - Regra de invalidação imediata se o preço andar `100 pts` a favor antes de preencher
    -> `INVALIDADO_100PTS`
  - Após preenchimento, acompanha SL estrutural e TP (`175 pts`) -> `PREENCHIDO_TP` ou
    `PREENCHIDO_SL` (além de MFE/MAE da simulação).
========================================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, List, Optional

from core.contract import round_to_tick
from core.smc.vwap_smc_engine import VwapSmcSignal


@dataclass
class ShadowLimitOrder:
    """Estado de uma ordem limite simulada em modo sombra."""

    signal_id: str
    direction: str  # "BUY" | "SELL"
    limit_price: float
    sl_price: float
    tp_price: float
    signal_ref_price: float
    invalidation_price: float
    created_at: datetime
    expires_at: datetime
    state: str = "PENDING"  # "PENDING" | "FILLED" | "RESOLVED"
    status: str = "NAO_APLICAVEL"  # "PREENCHIDO_TP" | "PREENCHIDO_SL" | "EXPIRADO_2M" | "INVALIDADO_100PTS"
    filled_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    result_pts: float = 0.0
    mfe_pts: float = 0.0
    mae_pts: float = 0.0


class ShadowLimitSimulator:
    """Gerencia e resolve ordens limite virtuais de 2 minutos sem enviar nada ao MT5."""

    def __init__(
        self,
        ttl_seconds: int = 120,
        invalidate_favor_pts: float = 100.0,
        target_pts: float = 175.0,
        tick_size: float = 5.0,
        on_resolved: Optional[Callable[[ShadowLimitOrder], None]] = None,
    ):
        self.ttl_seconds = max(10, int(ttl_seconds))
        self.invalidate_favor_pts = max(5.0, float(invalidate_favor_pts))
        self.target_pts = max(5.0, float(target_pts))
        self.tick_size = max(0.01, float(tick_size))
        self.on_resolved = on_resolved

        self.active_orders: List[ShadowLimitOrder] = []
        self.resolved_orders: List[ShadowLimitOrder] = []

    def register_signal(self, signal: VwapSmcSignal) -> ShadowLimitOrder:
        """Registra uma ordem limite shadow nos 50% do candle `t` para sinal `SKIP_STOP_ESTIRADO`."""
        limit_px = round_to_tick(signal.candle_mid_50, self.tick_size)
        if signal.direcao == "SELL":
            tp_px = round_to_tick(limit_px - self.target_pts, self.tick_size)
            inv_px = round_to_tick(signal.preco_referencia - self.invalidate_favor_pts, self.tick_size)
        else:
            tp_px = round_to_tick(limit_px + self.target_pts, self.tick_size)
            inv_px = round_to_tick(signal.preco_referencia + self.invalidate_favor_pts, self.tick_size)

        order = ShadowLimitOrder(
            signal_id=signal.signal_id,
            direction=signal.direcao,
            limit_price=limit_px,
            sl_price=round_to_tick(signal.sl_price, self.tick_size),
            tp_price=tp_px,
            signal_ref_price=signal.preco_referencia,
            invalidation_price=inv_px,
            created_at=signal.timestamp_sinal,
            expires_at=signal.timestamp_sinal + timedelta(seconds=self.ttl_seconds),
            state="PENDING",
            status="PENDING",
        )
        self.active_orders.append(order)
        return order

    def _finalize(self, order: ShadowLimitOrder, status: str, ts: datetime, result_pts: float = 0.0) -> ShadowLimitOrder:
        order.state = "RESOLVED"
        order.status = status
        order.resolved_at = ts
        order.result_pts = round(result_pts, 2)
        if order in self.active_orders:
            self.active_orders.remove(order)
        self.resolved_orders.append(order)
        if self.on_resolved is not None:
            try:
                self.on_resolved(order)
            except Exception:
                pass
        return order

    def on_tick(self, price: float, timestamp: datetime) -> List[ShadowLimitOrder]:
        """Avança todas as ordens shadow pendentes/preenchidas com o tick corrente."""
        if price <= 0.0 or not self.active_orders:
            return []

        px = float(price)
        newly_resolved: List[ShadowLimitOrder] = []

        for order in list(self.active_orders):
            is_buy = order.direction == "BUY"

            if order.state == "PENDING":
                if timestamp >= order.expires_at:
                    newly_resolved.append(self._finalize(order, "EXPIRADO_2M", timestamp, 0.0))
                    continue

                # Regra de invalidação imediata se andar 100 pts a favor antes de preencher
                invalidated = (px >= order.invalidation_price) if is_buy else (px <= order.invalidation_price)
                if invalidated:
                    newly_resolved.append(self._finalize(order, "INVALIDADO_100PTS", timestamp, 0.0))
                    continue

                # Checagem de preenchimento nos 50% do candle t
                filled = (px <= order.limit_price) if is_buy else (px >= order.limit_price)
                if filled:
                    order.state = "FILLED"
                    order.filled_at = timestamp
                    # Não avalia TP/SL no mesmo tick do fill para evitar viés intratick
                    continue

            elif order.state == "FILLED":
                delta = (px - order.limit_price) if is_buy else (order.limit_price - px)
                if delta > order.mfe_pts:
                    order.mfe_pts = round(delta, 2)
                if -delta > order.mae_pts:
                    order.mae_pts = round(-delta, 2)

                hit_sl = (px <= order.sl_price) if is_buy else (px >= order.sl_price)
                hit_tp = (px >= order.tp_price) if is_buy else (px <= order.tp_price)

                if hit_sl:
                    loss_pts = (order.sl_price - order.limit_price) if is_buy else (order.limit_price - order.sl_price)
                    newly_resolved.append(self._finalize(order, "PREENCHIDO_SL", timestamp, loss_pts))
                elif hit_tp:
                    gain_pts = (order.tp_price - order.limit_price) if is_buy else (order.limit_price - order.tp_price)
                    newly_resolved.append(self._finalize(order, "PREENCHIDO_TP", timestamp, gain_pts))

        return newly_resolved

    def force_expire_stale(self, now: datetime) -> List[ShadowLimitOrder]:
        """Expira ordens PENDING cujo prazo de 2m venceu mesmo sem novos ticks."""
        expired: List[ShadowLimitOrder] = []
        for order in list(self.active_orders):
            if order.state == "PENDING" and now >= order.expires_at:
                expired.append(self._finalize(order, "EXPIRADO_2M", now, 0.0))
        return expired

    def force_close_eod(self, last_price: float, now: datetime) -> List[ShadowLimitOrder]:
        """Encerra pendências/posições shadow no fim do pregão."""
        closed: List[ShadowLimitOrder] = []
        for order in list(self.active_orders):
            if order.state == "PENDING":
                closed.append(self._finalize(order, "EXPIRADO_2M", now, 0.0))
            elif order.state == "FILLED":
                is_buy = order.direction == "BUY"
                px = float(last_price) if last_price > 0.0 else order.limit_price
                res = (px - order.limit_price) if is_buy else (order.limit_price - px)
                status = "PREENCHIDO_TP" if res >= 0.0 else "PREENCHIDO_SL"
                closed.append(self._finalize(order, status, now, res))
        return closed
