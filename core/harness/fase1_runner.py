"""
core/harness/fase1_runner.py
========================================================================================
Coordenador modular da Fase 1 (MT5 Determinístico + VWAP/SMC + Shadow Limit 2m +
Profit RTD Shadow + Telemetria Assíncrona CSV/JSONL).

Ativado apenas quando `ENABLE_VWAP_SMC_FASE1=True` (ou `--fase1` em `run_auto_demo_mt5.py`).
Não altera nenhuma fórmula legada de `ScalperGlaucio` nem depende do Profit para disparar
ordens no MetaTrader 5.
========================================================================================
"""

from __future__ import annotations

import contextlib
import io
import logging
import threading
import time
from datetime import datetime, time as dt_time, timedelta
from typing import Any, Callable, Optional, Tuple

from core.contract import (
    EXPIRY_MONTHS,
    TZ_BRASILIA,
    get_asset_spec,
    get_current_win_contract,
    get_wednesday_nearest_15th,
)
from core.harness.fase1_telemetry import Fase1TelemetryLogger
from core.models import Candle, Trade
from core.smc.htf_zone_service import HTFZoneService
from core.smc.scalper_glaucio import (
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_RESET,
    ANSI_YELLOW,
)
from core.smc.shadow_limit_simulator import ShadowLimitOrder, ShadowLimitSimulator
from core.smc.vwap_intraday_tracker import VwapIntradayTracker
from core.smc.vwap_smc_config import Fase1Config
from core.smc.vwap_smc_engine import VwapSmcEngine, VwapSmcSignal
from feeds.base_feed import FeedConnectionStatus
from feeds.mt5_feed import MT5MarketFeed
from feeds.mt5_order_router import MT5OrderRouter, RouterMode
from feeds.mt5_provider import MT5Provider
from feeds.profit_rtd_collector import ProfitRtdCollector, RtdSnapshot, sanitize_rtd_symbol
from feeds.profit_saldo_ocr_collector import ProfitSaldoOcrCollector

logger = logging.getLogger(__name__)


def check_win_expiry_warning(
    symbol: str,
    now: Optional[datetime] = None,
    roll_on_expiry_day: bool = False,
) -> Tuple[str, Optional[str]]:
    """
    Verifica, sem alterar `core/contract.py`, se a data atual é quarta-feira de vencimento
    do Mini-Índice (ex.: 16/12/2026) enquanto o símbolo ainda aponta para o contrato vencendo.
    Retorna `(effective_symbol, warning_message)`.
    """
    ref = now or datetime.now(TZ_BRASILIA)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=TZ_BRASILIA)
    sym = (symbol or "").strip().upper()
    if not sym.startswith(("WIN", "IND")):
        return sym, None
    if ref.month not in EXPIRY_MONTHS:
        return sym, None

    exp_date = get_wednesday_nearest_15th(ref.year, ref.month)
    if ref.date() != exp_date:
        return sym, None

    expiring_contract = get_current_win_contract(ref)
    next_contract = get_current_win_contract(ref + timedelta(days=1))
    clean_sym = sanitize_rtd_symbol(sym, now=ref)

    if clean_sym != expiring_contract:
        return sym, None

    if roll_on_expiry_day:
        msg = (
            f"[ROLAGEM AUTOMÁTICA VENCIMENTO WIN] Hoje ({exp_date.strftime('%d/%m/%Y')}) é vencimento de "
            f"{expiring_contract}. Flag FASE1_ROLL_ON_EXPIRY_DAY=true ativa -> operando {next_contract}."
        )
        return next_contract, msg

    msg = (
        f"[ALERTA VENCIMENTO WIN] Hoje ({exp_date.strftime('%d/%m/%Y')}) é o dia de vencimento de {expiring_contract}! "
        f"A liquidez na B3 migra para {next_contract}. Recomenda-se reiniciar com `--symbol {next_contract}` "
        f"(ou definir FASE1_ROLL_ON_EXPIRY_DAY=true no .env)."
    )
    return sym, msg


class Fase1VwapSmcSession:
    """Encapsula o ciclo completo da Fase 1 desacoplado do loop legado."""

    def __init__(
        self,
        *,
        provider: MT5Provider,
        router: MT5OrderRouter,
        symbol: str,
        fase1_cfg: Fase1Config,
        cross_market_getter: Optional[Callable[[], Any]] = None,
        rtd_collector: Optional[ProfitRtdCollector] = None,
        saldo_ocr_collector: Optional[ProfitSaldoOcrCollector] = None,
        async_telemetry: bool = True,
    ):
        self.provider = provider
        self.router = router
        self.symbol = symbol
        self.cfg = fase1_cfg
        self.cross_market_getter = cross_market_getter

        spec = get_asset_spec(symbol)
        self.vwap_tracker = VwapIntradayTracker(
            min_samples_for_sigma=self.cfg.min_vwap_bars_for_sigma,
            sustained_bars_required=self.cfg.vwap_sustained_bars,
        )
        self.htf_service = HTFZoneService(
            timeframes=self.cfg.htf_timeframes,
            min_fvg_size=self.cfg.htf_min_fvg_size,
            asset_spec=spec,
        )
        self.engine = VwapSmcEngine(
            symbol=symbol,
            config=self.cfg,
            vwap_tracker=self.vwap_tracker,
            htf_service=self.htf_service,
        )
        self.telemetry = Fase1TelemetryLogger(
            csv_path=self.cfg.telemetry_csv_path,
            jsonl_path=self.cfg.telemetry_jsonl_path,
            async_writer=async_telemetry,
        )
        self.shadow_sim = ShadowLimitSimulator(
            ttl_seconds=self.cfg.shadow_limit_ttl_seconds,
            invalidate_favor_pts=self.cfg.shadow_limit_invalidate_favor_pts,
            target_pts=self.cfg.target_pts,
            tick_size=self.cfg.tick_size,
            on_resolved=self._on_shadow_resolved,
        )
        rtd_sym = sanitize_rtd_symbol(self.provider.get_resolved_symbol(symbol))
        self.rtd_collector = rtd_collector or ProfitRtdCollector(
            symbol=rtd_sym,
            enabled=self.cfg.enable_profit_rtd_shadow,
            prog_id=self.cfg.rtd_prog_id,
            topic_suffix=self.cfg.rtd_topic_suffix,
            players=self.cfg.rtd_players,
            poll_interval_ms=self.cfg.rtd_poll_interval_ms,
            window_short_sec=self.cfg.rtd_window_short_sec,
            window_long_sec=self.cfg.rtd_window_long_sec,
            use_subprocess=self.cfg.rtd_use_subprocess,
            topic_fallback_timeout_sec=self.cfg.rtd_topic_fallback_timeout_sec,
        )
        self.saldo_ocr_collector = saldo_ocr_collector or ProfitSaldoOcrCollector(
            enabled=(self.cfg.enable_profit_rtd_shadow and self.cfg.enable_profit_saldo_ocr),
            players=self.cfg.rtd_players,
            poll_interval_ms=self.cfg.saldo_ocr_poll_interval_ms,
            window_short_sec=self.cfg.rtd_window_short_sec,
            window_long_sec=self.cfg.rtd_window_long_sec,
            scale=self.cfg.saldo_ocr_scale,
        )

        self._tick_lock = threading.Lock()
        self._eod_shadow_closed = False

    def get_profit_telemetry_snapshot(self) -> RtdSnapshot:
        """
        Retorna snapshot O(1) em RAM priorizando players institucionais via OCR silencioso
        da aba `Saldo` do Profit Pro; se indisponível, usa automaticamente o fluxo RTD B3.
        """
        ocr_snap = self.saldo_ocr_collector.get_snapshot()
        if ocr_snap.rtd_status == "ONLINE" and ocr_snap.flow_source == "SALDO_OCR":
            return ocr_snap
        return self.rtd_collector.get_snapshot()

    def _on_shadow_resolved(self, order: ShadowLimitOrder) -> None:
        self.telemetry.resolve_shadow_outcome(order)
        col = ANSI_GREEN if order.status == "PREENCHIDO_TP" else (ANSI_RED if order.status == "PREENCHIDO_SL" else ANSI_YELLOW)
        print(
            f"{col}[SHADOW LIMITE 2M]{ANSI_RESET} {order.signal_id} ({order.direction}) -> "
            f"{order.status} | Res={order.result_pts:+.0f} pts | MFE={order.mfe_pts:.0f} / MAE={order.mae_pts:.0f}"
        )

    def warmup(self, open_time: dt_time, now: Optional[datetime] = None) -> dict[str, Any]:
        """Executa warm-up pré-operacional: template de ordem, VWAP+sigma, HTF e candles M1."""
        now_brt = now or datetime.now(TZ_BRASILIA)
        if now_brt.tzinfo is None:
            now_brt = now_brt.replace(tzinfo=TZ_BRASILIA)

        template_ok = self.router.prepare_market_template(self.symbol)
        vwap_samples = self.vwap_tracker.warmup_from_provider(self.provider, self.symbol, now=now_brt)
        htf_loaded = self.htf_service.warmup_from_provider(
            self.provider,
            self.symbol,
            bars_per_tf=self.cfg.htf_warmup_bars,
        )

        open_dt = datetime.combine(now_brt.date(), open_time, tzinfo=TZ_BRASILIA)
        m1_warmed = 0
        if now_brt > open_dt:
            prior_bars = self.provider.get_candles_range(self.symbol, 1, open_dt, now_brt)
            for bar in prior_bars:
                if bar.close_time <= now_brt and bar.open_time.time() >= open_time:
                    self.engine.on_candle_closed(
                        bar,
                        update_vwap_with_candle=(vwap_samples == 0),
                        warmup_only=True,
                    )
                    m1_warmed += 1

        if self.cfg.enable_profit_rtd_shadow:
            self.rtd_collector.start()
            if self.cfg.enable_profit_saldo_ocr:
                self.saldo_ocr_collector.start()

        return {
            "template_ok": template_ok,
            "vwap_samples": vwap_samples,
            "vwap": self.vwap_tracker.vwap,
            "std_vwap": self.vwap_tracker.std_vwap,
            "htf_loaded": htf_loaded,
            "htf_active_fvgs": self.htf_service.get_active_fvg_summary(),
            "m1_warmed": m1_warmed,
        }

    def on_pre_open_vwap_tick(self, price: float, volume: float, timestamp: datetime) -> None:
        """Alimenta VWAP/sigma com negócios da sessão (`09:00–09:03`) sem disparar candles/sinais."""
        if price <= 0.0 or volume <= 0.0:
            return
        with self._tick_lock:
            self.vwap_tracker.update_sample(float(price), float(volume), timestamp, source="MT5_TICKS")

    def on_trade(self, trade: Trade) -> None:
        """Processamento rápido de tick (VWAP incremental, MFE/MAE ao vivo e Shadow 2m)."""
        if trade.price <= 0.0:
            return
        with self._tick_lock:
            self.vwap_tracker.update_sample(trade.price, float(trade.quantity), trade.timestamp, source="MT5_TICKS")
            self.telemetry.update_live_tick(trade.price)
            if self.cfg.enable_shadow_limit_2m and self.shadow_sim.active_orders:
                self.shadow_sim.on_tick(trade.price, trade.timestamp)

    def on_m1_candle_closed(
        self,
        ticker: str,
        candle: Candle,
        now: Optional[datetime] = None,
    ) -> list[VwapSmcSignal]:
        """Avalia a máquina de estados estritamente no fechamento do candle M1."""
        if not candle.is_closed:
            return []
        update_vwap = self.vwap_tracker.samples_count == 0
        signals = self.engine.on_candle_closed(candle, update_vwap_with_candle=update_vwap, warmup_only=False)
        for sig in signals:
            self._handle_signal(sig, now=now)
        return signals

    def _get_cross_market_label(self) -> str:
        if self.cross_market_getter is None:
            return "OFF"
        try:
            st = self.cross_market_getter()
            if st is None:
                return "UNAVAILABLE"
            return st.allowed_direction.value
        except Exception:
            return "OFF"

    def _cross_market_allows(self, direction: str) -> tuple[bool, str]:
        if not self.cfg.allow_cross_market_veto or self.cross_market_getter is None:
            return True, self._get_cross_market_label()
        st = self.cross_market_getter()
        if st is None:
            return False, "UNAVAILABLE"
        if not st.trading_enabled:
            return False, "TRADING_DISABLED"
        allowed = st.allowed_direction.value
        if allowed == "BOTH":
            return True, allowed
        if allowed == "LONG_ONLY" and direction == "BUY":
            return True, allowed
        if allowed == "SHORT_ONLY" and direction == "SELL":
            return True, allowed
        return False, allowed

    def _handle_signal(self, sig: VwapSmcSignal, now: Optional[datetime] = None) -> None:
        # Snapshot instantâneo O(1) em RAM do Profit (Saldo OCR Players -> fallback RTD Agressão; nunca bloqueia)
        rtd_snap = self.get_profit_telemetry_snapshot()
        rtd_dict = rtd_snap.to_telemetry_dict()
        cm_ok, cm_label = self._cross_market_allows(sig.direcao)

        if sig.decisao == "SKIP_ZONA_PROIBIDA":
            self.telemetry.record_signal(
                sig,
                rtd_snapshot=rtd_dict,
                cross_market_dir=cm_label,
                expect_trade_outcome=False,
                expect_shadow_outcome=False,
            )
            print(
                f"{ANSI_YELLOW}[FASE1 SKIP_ZONA]{ANSI_RESET} {sig.setup} {sig.direcao} ({sig.gatilho_tipo}) | "
                f"dist={sig.dist_vwap_pts:+.0f}pts ({sig.dist_vwap_sigma:+.2f}σ) | HTF={sig.htf_zona_confluente} | "
                f"{sig.motivo_decisao} | RTD={rtd_snap.rtd_status}"
            )
            return

        if sig.decisao == "SKIP_STOP_ESTIRADO":
            expect_shadow = bool(self.cfg.enable_shadow_limit_2m)
            if expect_shadow:
                self.shadow_sim.register_signal(sig)
            self.telemetry.record_signal(
                sig,
                rtd_snapshot=rtd_dict,
                cross_market_dir=cm_label,
                expect_trade_outcome=False,
                expect_shadow_outcome=expect_shadow,
            )
            eff_max_stop = self.cfg.effective_max_stop_pts(sig.timestamp_sinal.time())
            print(
                f"{ANSI_YELLOW}[FASE1 SKIP_STOP_ESTIRADO]{ANSI_RESET} {sig.setup} {sig.direcao} ({sig.gatilho_tipo}) | "
                f"Stop={sig.raw_stop_dist_pts:.0f}pts > {eff_max_stop:.0f}pts | "
                f"Shadow 2m @ {sig.candle_mid_50:.0f} | RTD={rtd_snap.rtd_status} (15s={rtd_snap.rtd_inst_saldo_15s:+.0f})"
            )
            return

        # EXECUTADO_MERCADO
        if not cm_ok:
            self.telemetry.record_signal(
                sig,
                rtd_snapshot=rtd_dict,
                cross_market_dir=cm_label,
                final_decision_override="SKIP_ZONA_PROIBIDA",
                motivo_override=f"CROSS_MARKET_VETO ({cm_label})",
                expect_trade_outcome=False,
                expect_shadow_outcome=False,
            )
            return

        order_ts = now or datetime.now(TZ_BRASILIA)
        decision = self.router.place_market_order(
            signal_id=sig.signal_id,
            symbol=sig.ativo,
            direction="LONG" if sig.direcao == "BUY" else "SHORT",
            stop_price=sig.sl_price,
            target_price=sig.tp_price,
            now=order_ts,
        )

        is_live_fill = decision.accepted and decision.action in ("MARKET_FILLED", "PAPER_FILLED")
        if is_live_fill:
            self.telemetry.record_signal(
                sig,
                order_timestamp=order_ts,
                latency_ms=decision.latency_ms or 0.0,
                executed_price=decision.price,
                ticket=decision.ticket,
                rtd_snapshot=rtd_dict,
                cross_market_dir=cm_label,
                expect_trade_outcome=True,
                expect_shadow_outcome=False,
            )
            col = ANSI_GREEN if sig.direcao == "BUY" else ANSI_RED
            print(
                f"{col}{ANSI_BOLD}[FASE1 {decision.action}]{ANSI_RESET} {sig.setup} {sig.direcao} ({sig.gatilho_tipo}) | "
                f"Px={decision.price:.0f} SL={decision.sl:.0f} (-{sig.sl_pontos:.0f}) TP={decision.tp:.0f} (+{sig.tp_pontos:.0f}) | "
                f"Lat={decision.latency_ms or 0.0:.1f}ms | HTF={sig.htf_zona_confluente} | "
                f"RTD={rtd_snap.rtd_status}[{rtd_snap.flow_source}] (15s={rtd_snap.rtd_inst_saldo_15s:+.0f}, 30s={rtd_snap.rtd_inst_saldo_30s:+.0f}"
                f"{(' | ' + rtd_snap.rtd_players_ativos) if rtd_snap.rtd_players_ativos else ''})"
            )
        else:
            # DRY_RUN_OK ou bloqueado/rejeitado pelo roteador (ex.: posição já aberta)
            dec_lbl = "EXECUTADO_MERCADO" if decision.action == "DRY_RUN_OK" else "SKIP_ZONA_PROIBIDA"
            self.telemetry.record_signal(
                sig,
                order_timestamp=order_ts,
                latency_ms=decision.latency_ms or 0.0,
                executed_price=decision.price,
                ticket=decision.ticket,
                rtd_snapshot=rtd_dict,
                cross_market_dir=cm_label,
                final_decision_override=dec_lbl,
                motivo_override=f"ROUTER_{decision.action}: {decision.reason}",
                expect_trade_outcome=False,
                expect_shadow_outcome=False,
            )
            print(
                f"{ANSI_YELLOW}[FASE1 ROTEADOR:{decision.action}]{ANSI_RESET} {sig.signal_id} ({sig.direcao}) | "
                f"{decision.reason} | Lat={decision.latency_ms or 0.0:.1f}ms"
            )

    def housekeeping(self, last_price: float, now: Optional[datetime] = None) -> list[Any]:
        """Executa manutenção periódica: roteador MT5, expiração shadow 2m e reconciliação MFE/MAE."""
        now_brt = now or datetime.now(TZ_BRASILIA)
        if now_brt.tzinfo is None:
            now_brt = now_brt.replace(tzinfo=TZ_BRASILIA)

        events = self.router.enforce_housekeeping(self.symbol, now=now_brt)
        if self.cfg.enable_shadow_limit_2m:
            self.shadow_sim.force_expire_stale(now_brt)
            if now_brt.time() >= self.router.config.flatten_time and not self._eod_shadow_closed:
                self._eod_shadow_closed = True
                self.shadow_sim.force_close_eod(last_price, now_brt)

        self.telemetry.reconcile_live_broker_closures(
            self.router,
            self.symbol,
            last_price=last_price,
            now=now_brt,
        )
        return events

    def stop(self) -> None:
        self.saldo_ocr_collector.stop()
        self.rtd_collector.stop()
        self.telemetry.close()


def run_fase1_loop(
    *,
    provider: MT5Provider,
    router: MT5OrderRouter,
    symbol: str,
    resolved_symbol: str,
    fase1_cfg: Fase1Config,
    parsed_open: dt_time,
    refresh_cross_market: Callable[[], None],
    get_orch_state: Callable[[], Any],
    enable_cross_market_polling: bool = True,
) -> int:
    """Loop principal isolado para execução ao vivo da Fase 1 em `run_auto_demo_mt5.py`."""
    eff_symbol, expiry_warn = check_win_expiry_warning(
        resolved_symbol or symbol,
        roll_on_expiry_day=fase1_cfg.roll_on_expiry_day,
    )
    if expiry_warn:
        logger.warning(expiry_warn)
        print(f"\n{ANSI_YELLOW}{ANSI_BOLD}{expiry_warn}{ANSI_RESET}\n")
    if eff_symbol != (resolved_symbol or symbol):
        new_resolved = provider.ensure_symbol(eff_symbol)
        if new_resolved:
            symbol = eff_symbol
            resolved_symbol = new_resolved

    session = Fase1VwapSmcSession(
        provider=provider,
        router=router,
        symbol=symbol,
        fase1_cfg=fase1_cfg,
        cross_market_getter=get_orch_state if enable_cross_market_polling else None,
    )

    fase_lbl = (
        "FASE 2A (H41): VWAP/SMC ESTRUTURAL + PROFIT SALDO OCR SHADOW"
        if fase1_cfg.enable_fase2a_h41
        else "FASE 1: VWAP/SMC DETERMINÍSTICO + SHADOW LIMIT 2M + PROFIT RTD SHADOW"
    )
    h41_filters = (
        f"TEND<={fase1_cfg.trend_max_dist_pts:.0f}pts (stretched_htf={fase1_cfg.allow_stretched_trend_with_htf}) | "
        f"Block_FVG60M={fase1_cfg.block_htf_fvg_60m} | VWAP_SUST>={fase1_cfg.trend_min_vwap_sustained_bars}m"
    )
    if fase1_cfg.morning_max_stop_pts is not None:
        cutoff_str = fase1_cfg.morning_max_stop_until.strftime("%H:%M")
        stop_lbl = (
            f"Stop {fase1_cfg.min_stop_pts:.0f}-{fase1_cfg.morning_max_stop_pts:.0f} (<{cutoff_str}) / "
            f"{fase1_cfg.min_stop_pts:.0f}-{fase1_cfg.max_stop_pts:.0f} (>={cutoff_str}) pts"
        )
    else:
        stop_lbl = f"Stop {fase1_cfg.min_stop_pts:.0f}-{fase1_cfg.max_stop_pts:.0f} pts"
    print(f"\n{ANSI_CYAN}{'=' * 88}{ANSI_RESET}")
    print(f"{ANSI_BOLD}PYTHON_MT5 — {fase_lbl}{ANSI_RESET}")
    print(f" Ativo / Modo    : {resolved_symbol} | {router.config.mode.value} | Contratos: {router.config.contracts} | Magic: {router.config.magic}")
    print(f" Payoff / Stop   : Alvo +{fase1_cfg.target_pts:.0f} pts | {stop_lbl} (Buffer +{fase1_cfg.stop_buffer_pts:.0f} pts)")
    print(f" Filtros H41     : {h41_filters}")
    print(f" Janela Entradas : {router.config.entry_start.strftime('%H:%M')}-{router.config.entry_end.strftime('%H:%M')} BRT | NY Blackout: {'OFF' if router.config.disable_ny_blackout else 'ON'} | Max Stops: {router.config.max_daily_stops or 'OFF'}")
    print(f" Profit RTD      : {'SHADOW ON' if fase1_cfg.enable_profit_rtd_shadow else 'OFF'} | Saldo OCR Players: {'ON' if (fase1_cfg.enable_profit_rtd_shadow and fase1_cfg.enable_profit_saldo_ocr) else 'OFF'} (VETO={fase1_cfg.enable_profit_veto}, EXTENDER={fase1_cfg.enable_profit_target_extender})")
    print(f" Fast-Path MT5   : skip_order_check_on_market={router.config.skip_order_check_on_market} | Poll={fase1_cfg.poll_interval_ms}ms")
    print(f" Telemetria      : {fase1_cfg.telemetry_csv_path} & {fase1_cfg.telemetry_jsonl_path}")
    print(f"{ANSI_CYAN}{'=' * 88}{ANSI_RESET}\n")

    warm = session.warmup(open_time=parsed_open)
    vwap_lbl = f"{warm['vwap']:.2f} (σ={warm['std_vwap']:.1f})" if warm["vwap"] is not None else "N/D"
    htf_lbl = ", ".join(f"{tf}m:{cnt}" for tf, cnt in sorted(warm["htf_active_fvgs"].items()))
    print(
        f"{ANSI_CYAN}[WARM-UP FASE 1]{ANSI_RESET} M1={warm['m1_warmed']} | VWAP={vwap_lbl} "
        f"({warm['vwap_samples']} amostras) | FVGs HTF ativos=[{htf_lbl}] | Template={warm['template_ok']}"
    )

    feed = MT5MarketFeed(
        provider=provider,
        market_open_time=parsed_open,
        poll_interval_seconds=fase1_cfg.poll_interval_ms / 1000.0,
        enable_book=False,
        enable_polling=False,
    )
    feed.set_callbacks(on_trade=session.on_trade)
    feed.set_pre_open_trade_callback(session.on_pre_open_vwap_tick)
    feed.set_symbol_candle_callback(session.on_m1_candle_closed)

    now_brt = datetime.now(TZ_BRASILIA)
    feed.health.connected = True
    feed.health.status = FeedConnectionStatus.CONNECTED
    feed.health.is_flow_available = True
    feed.health.last_received_time = now_brt
    feed.subscribe_symbol(symbol)
    feed._start_poller()

    print(f"{ANSI_GREEN}[FASE 1 ATIVA]{ANSI_RESET} Monitorando {resolved_symbol} ({router.config.mode.value}). Ctrl+C para encerrar.\n")
    last_cm = time.monotonic()
    last_hb = time.monotonic()
    try:
        while True:
            now_mono = time.monotonic()
            for ev in session.housekeeping(last_price=feed.last_price):
                if not ev.accepted or "[LOSS]" in ev.reason:
                    col = ANSI_RED
                elif ev.action in ("PAPER_FILLED", "MARKET_FILLED") or "[GAIN]" in ev.reason:
                    col = ANSI_GREEN
                else:
                    col = ANSI_CYAN
                print(f"{col}[HOUSEKEEPING: {ev.action}]{ANSI_RESET} Ticket={ev.ticket} | {ev.reason}")

            if enable_cross_market_polling and (now_mono - last_cm) >= 10.0:
                last_cm = now_mono
                # Evita disputar o lock do MT5 exatamente na virada do segundo :59/:00/:01 do M1
                sec_now = datetime.now(TZ_BRASILIA).second
                if 3 <= sec_now <= 56:
                    refresh_cross_market()

            if (now_mono - last_hb) >= 60.0:
                last_hb = now_mono
                rtd_s = session.get_profit_telemetry_snapshot()
                vw_snap = session.engine.last_vwap_snapshot
                vw_txt = (
                    f"{vw_snap.regime_vwap} ({vw_snap.dist_vwap_pts:+.0f}pts / {vw_snap.dist_vwap_sigma:+.2f}σ)"
                    if vw_snap and vw_snap.vwap_valor is not None
                    else "AGUARDANDO_M1"
                )
                pl_suffix = f" | {rtd_s.rtd_players_ativos}" if rtd_s.rtd_players_ativos else ""
                print(
                    f"[{datetime.now(TZ_BRASILIA).strftime('%H:%M:%S')}] "
                    f"FASE1 | Last={feed.last_price:.0f} | VWAP={vw_txt} | "
                    f"ShadowAtivos={len(session.shadow_sim.active_orders)} | "
                    f"RTD={rtd_s.rtd_status}[{rtd_s.flow_source}] (15s={rtd_s.rtd_inst_saldo_15s:+.0f}, 30s={rtd_s.rtd_inst_saldo_30s:+.0f}{pl_suffix})"
                )
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("\n[FASE 1] Encerrando monitoramento e descarregando telemetria pendente...")
        return 0
    finally:
        feed.disconnect()
        session.stop()
