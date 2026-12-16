"""
run_auto_demo_mt5.py
========================================================================================
Executor Automatizado do Perfil Validado `ScalperGlaucio` (`C_S1h_TT_CB3`) via MT5.
  - Estratégia intocada: `ScalperGlaucio` (1m FVG/iFVG, alvo +100 pts, stop -150 pts,
    filtro de tendência VWAP/Abertura, pós-leilão 09:03).
  - Filtro de microestrutura: `DataQualityFilter` (Bid/Ask, spread <= 10 pts, vol, ATR).
  - Filtro Cross-Market embutido: `Orchestrator(MacroAgent, BasketAgent, SentinelAgent)`
    atualizado a cada 10s diretamente pelo `MT5Provider` (sem sobrescrever `data/*.json`).
  - Roteamento com trava física fail-closed: `MT5OrderRouter` (padrão `DEMO_ONLY`,
    1 contrato, ordem limitada no `ce_50` com expiração de 15 min, máx. 3 stops/dia no
    histórico da corretora, janela 10:00-17:00 BRT sem blackout NY 11:28-11:35 BRT,
    cancelamento de pendentes às 17:45 e zeragem compulsória às 17:55 BRT).
========================================================================================
Uso:
  .venv\\Scripts\\python.exe -u run_auto_demo_mt5.py --mode DRY_RUN --symbol WIN
  .venv\\Scripts\\python.exe -u run_auto_demo_mt5.py --mode PAPER_LIVE --symbol WIN --contracts 1 --max-stops 3
  .venv\\Scripts\\python.exe -u run_auto_demo_mt5.py --mode DEMO_ONLY --symbol WIN --contracts 1
  .venv\\Scripts\\python.exe -u run_auto_demo_mt5.py --mode REAL_1CT --symbol WIN --contracts 1 --max-stops 3 --confirm-real
========================================================================================
"""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
import tempfile
import threading
import time
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.agents.basket_agent import BasketAgent
from core.agents.macro_agent import MacroAgent
from core.agents.orchestrator import Orchestrator
from core.agents.sentinel_agent import SentinelAgent
from core.contract import TZ_BRASILIA, resolve_symbol
from core.harness.contracts import ExecutionMode, RuntimeStateContract, TradingDirection
from core.harness.data_quality_filter import (
    AssetQualityProfile,
    DataQualityConfig,
    DataQualityFilter,
    resolve_quality_profile,
)
from core.harness.scalper_mt5_bridge import FilteredSignalResult, ScalperMT5Bridge
from core.smc.vwap_smc_config import Fase1Config
from core.smc.scalper_glaucio import (
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_RESET,
    ANSI_YELLOW,
)
from feeds.base_feed import FeedConnectionStatus
from feeds.mt5_feed import MT5MarketFeed
from feeds.mt5_order_router import ACCOUNT_TRADE_MODE_REAL, MT5OrderRouter, RouterConfig, RouterMode
from feeds.mt5_provider import MT5Config, MT5Provider
from run_orchestrator import poll_mt5_feed


def _direction_allowed(state: Optional[RuntimeStateContract], direction: str) -> tuple[bool, str]:
    if state is None:
        return False, "CROSS_MARKET_UNAVAILABLE (fail-closed)"
    if not state.trading_enabled:
        return False, "CROSS_MARKET_TRADING_DISABLED"
    d = direction.upper()
    allowed = state.allowed_direction
    if allowed == TradingDirection.BOTH:
        return True, "BOTH"
    if allowed == TradingDirection.LONG_ONLY and d == "LONG":
        return True, "LONG_ONLY"
    if allowed == TradingDirection.SHORT_ONLY and d == "SHORT":
        return True, "SHORT_ONLY"
    return False, f"CROSS_MARKET_VETO (allowed={allowed.value}, signal={d})"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Automação ScalperGlaucio (C_S1h_TT_CB3) com Trava Física MT5")
    parser.add_argument("--mode", choices=["DRY_RUN", "PAPER_LIVE", "DEMO_ONLY", "REAL_1CT"], default="DEMO_ONLY", help="Modo de roteamento (padrão: DEMO_ONLY)")
    parser.add_argument("--symbol", type=str, default=None, help="Ativo alvo (padrão: WIN vigente)")
    parser.add_argument("--contracts", type=int, default=1, help="Quantidade de contratos (padrão: 1)")
    parser.add_argument("--max-stops", type=int, default=0, help="Circuit breaker de stops/dia no broker (padrão: 0 = desativado; recomendado: 3)")
    parser.add_argument("--max-loss-brl", type=float, default=0.0, help="Limite opcional de perda diária em R$ (0 = desativado)")
    parser.add_argument("--be-trigger", type=float, default=0.0, help="Gatilho de breakeven em pontos a favor (padrão: 0 = desativado)")
    parser.add_argument("--be-offset", type=float, default=0.0, help="Offset do stop no breakeven em pontos (padrão: 0 = 0 a 0)")
    parser.add_argument("--expiry-min", type=int, default=15, help="Validade da ordem limitada no ce_50 em minutos (padrão: 15)")
    parser.add_argument("--max-spread", type=float, default=10.0, help="Spread máximo Bid/Ask em pontos (padrão: 10)")
    parser.add_argument("--open-time", type=str, default="09:03", help="Início pós-leilão dos candles 1m (padrão: 09:03)")
    parser.add_argument("--no-cross-market", action="store_true", help="Desativa filtro direcional do Orquestrador Cross-Market")
    parser.add_argument("--terminal-path", type=str, default=None, help="Caminho explícito para terminal64.exe")
    parser.add_argument("--paper-fill-mode", choices=["TRADE_THROUGH", "TOUCH"], default=None, help="Regra de preenchimento em PAPER_LIVE (padrão: TRADE_THROUGH)")
    parser.add_argument("--paper-cost-pts", type=float, default=None, help="Custo B3 estimado ida-e-volta em pts/trade no PAPER_LIVE (padrão: 2.5)")
    parser.add_argument("--paper-check-mode", choices=["ADVISORY", "STRICT", "OFF"], default=None, help="Uso do mt5.order_check() em PAPER_LIVE (padrão: ADVISORY)")
    parser.add_argument("--paper-state-path", type=str, default=None, help="Arquivo JSON de persistência intraday em PAPER_LIVE")
    parser.add_argument("--paper-trades-csv", type=str, default=None, help="Arquivo CSV append-only de trades simulados em PAPER_LIVE")
    parser.add_argument("--confirm-real", action="store_true", help="Confirmação obrigatória junto com MT5_ALLOW_REAL_TRADING=true para REAL_1CT")
    parser.add_argument("--fase1", action="store_true", help="Habilita motor VWAP/SMC + Shadow Limit 2m + Profit RTD Shadow da Fase 1 (feature flag)")
    parser.add_argument("--fase2a", action="store_true", help="Habilita perfil estrutural Fase 2A (H41 adaptativo: 10h-17h, TP +300, Stop 60-200 <13h / 60-150 >=13h, TEND<=350, sem FVG_60M, VWAP_SUST>=10m)")
    parser.add_argument("--rtd-shadow", action="store_true", help="Ativa coletor isolado Profit RTD em modo sombra (requer --fase1/--fase2a ou ENABLE_VWAP_SMC_FASE1=true)")
    args = parser.parse_args()

    fase1_cfg = Fase1Config.from_env(
        enabled_override=(True if (args.fase1 or args.fase2a) else None),
        fase2a_h41_override=(True if args.fase2a else None),
    )
    if args.fase2a:
        fase1_cfg.apply_fase2a_h41_profile(use_dedicated_telemetry=True)
    if args.rtd_shadow:
        fase1_cfg.enable_profit_rtd_shadow = True

    mt5_cfg = MT5Config.from_env()
    if args.terminal_path:
        mt5_cfg.terminal_path = args.terminal_path
    symbol = resolve_symbol(args.symbol or mt5_cfg.default_symbol)

    router_cfg = RouterConfig.from_env(mode_override=args.mode, confirm_real_cli=args.confirm_real)
    router_cfg.contracts = args.contracts
    router_cfg.max_contracts = 1 if router_cfg.mode == RouterMode.REAL_1CT else max(router_cfg.max_contracts, args.contracts)
    router_cfg.max_daily_stops = args.max_stops
    router_cfg.max_daily_loss_brl = args.max_loss_brl
    router_cfg.breakeven_trigger_pts = args.be_trigger
    router_cfg.breakeven_offset_pts = args.be_offset
    router_cfg.order_expiry_minutes = args.expiry_min
    router_cfg.max_spread_pts = args.max_spread
    if args.paper_fill_mode is not None:
        router_cfg.paper_fill_mode = args.paper_fill_mode
    if args.paper_cost_pts is not None:
        router_cfg.paper_cost_pts = max(0.0, float(args.paper_cost_pts))
    if args.paper_check_mode is not None:
        router_cfg.paper_check_mode = args.paper_check_mode
    if args.paper_state_path:
        p_st = Path(args.paper_state_path)
        router_cfg.paper_state_path = p_st if p_st.is_absolute() else (BASE_DIR / p_st)
    if args.paper_trades_csv:
        p_csv = Path(args.paper_trades_csv)
        router_cfg.paper_trades_csv_path = p_csv if p_csv.is_absolute() else (BASE_DIR / p_csv)

    if fase1_cfg.enable_vwap_smc_fase1:
        router_cfg.skip_order_check_on_market = fase1_cfg.skip_order_check_on_market
        if fase1_cfg.full_session_demo and router_cfg.mode != RouterMode.REAL_1CT:
            router_cfg.entry_start = fase1_cfg.entry_start_demo
            router_cfg.entry_end = fase1_cfg.entry_end_demo
            router_cfg.disable_ny_blackout = True
            router_cfg.max_daily_stops = 0

    parts = [int(p) for p in args.open_time.split(":")]
    parsed_open = dt_time(parts[0], parts[1])

    print(f"\n{ANSI_CYAN}{'=' * 86}{ANSI_RESET}")
    print(f"{ANSI_BOLD}PYTHON_MT5 — AUTOMAÇÃO SCALPER GLAUCIO (PERFIL C_S1h_TT_CB3){ANSI_RESET}")
    print(f" Modo Roteamento : {router_cfg.mode.value} | Contratos: {router_cfg.contracts} (teto: {router_cfg.max_contracts}) | Magic: {router_cfg.magic}")
    cb_txt = f"Máx. {router_cfg.max_daily_stops} stops/dia" if router_cfg.max_daily_stops > 0 else "DESATIVADO (sem limite de stops)"
    be_txt = f"+{router_cfg.breakeven_trigger_pts:.0f} pts -> {router_cfg.breakeven_offset_pts:+.0f} pts" if router_cfg.breakeven_trigger_pts > 0 else "DESATIVADO"
    print(f" Ativo           : {symbol} | Alvo: +100 pts | Stop: -150 pts | Breakeven: {be_txt} | Expiração ce_50: {router_cfg.order_expiry_minutes} min")
    print(f" Janela Entradas : {router_cfg.entry_start.strftime('%H:%M')}-{router_cfg.entry_end.strftime('%H:%M')} BRT (blackout NY {router_cfg.ny_blackout_start.strftime('%H:%M')}-{router_cfg.ny_blackout_end.strftime('%H:%M')})")
    print(f" Kill-Switch EOD : Cancela pendentes {router_cfg.cancel_pending_time.strftime('%H:%M')} | Zera posições {router_cfg.flatten_time.strftime('%H:%M')} BRT")
    print(f" Circuit Breaker : {cb_txt} | Spread máx.: {router_cfg.max_spread_pts:.1f} pts | Cross-Market: {'ATIVO' if not args.no_cross_market else 'OFF'}")
    print(f" Auditoria CSV   : {router_cfg.audit_csv_path}")
    if router_cfg.mode == RouterMode.PAPER_LIVE:
        print(f" Simulador Paper : Fill={router_cfg.paper_fill_mode} | Custo B3={router_cfg.paper_cost_pts:.1f} pts/trade | order_check={router_cfg.paper_check_mode}")
        print(f" Trades Paper    : {router_cfg.paper_trades_csv_path}")
        print(f" Estado Intraday : {router_cfg.paper_state_path}")
    print(f"{ANSI_CYAN}{'=' * 86}{ANSI_RESET}\n")

    provider = MT5Provider(config=mt5_cfg)
    if not provider.connect():
        print(f"{ANSI_RED}[ERRO MT5]{ANSI_RESET} {provider.last_error}")
        return 1

    router = MT5OrderRouter(provider=provider, config=router_cfg)
    safe_ok, safe_msg = router.validate_account_safety()
    if not safe_ok:
        print(f"{ANSI_RED}{ANSI_BOLD}[TRAVA FÍSICA ATIVADA — EXECUÇÃO BLOQUEADA]{ANSI_RESET}")
        print(f"{ANSI_RED}  Motivo: {safe_msg}{ANSI_RESET}\n")
        provider.disconnect()
        return 2

    print(f"{ANSI_GREEN}[SEGURANÇA OK]{ANSI_RESET} {safe_msg}")
    if router_cfg.mode == RouterMode.PAPER_LIVE:
        acct_sum = provider.get_account_summary()
        if acct_sum.get("trade_allowed") and acct_sum.get("account_trade_mode") == ACCOUNT_TRADE_MODE_REAL:
            print(
                f"{ANSI_YELLOW}[RECOMENDAÇÃO DE SEGURANÇA]{ANSI_RESET} O botão 'Algo Trading' do MT5 está VERDE em conta REAL. "
                "O modo PAPER_LIVE nunca chama order_send(), mas recomendamos deixá-lo DESLIGADO (vermelho) como segunda barreira física."
            )
        p_sum = router.get_paper_summary()
        if p_sum.get("resumed"):
            print(
                f"{ANSI_CYAN}[PAPER RESUME]{ANSI_RESET} Sessão {p_sum['session_date']} retomada: "
                f"Pend={p_sum['pending_count']} | Pos={p_sum['open_count']} | "
                f"Trades={p_sum['closed_count']} ({p_sum['wins_count']}W/{p_sum['stops_count']}L) | "
                f"Líq={p_sum['net_pnl_pts']:+.1f} pts (R$ {p_sum['net_pnl_brl']:+.2f})"
            )
    resolved = provider.ensure_symbol(symbol)
    if not resolved:
        print(f"{ANSI_RED}[ERRO MT5]{ANSI_RESET} {provider.last_error}")
        provider.disconnect()
        return 1

    state_lock = threading.Lock()
    latest_orch_state: list[Optional[RuntimeStateContract]] = [None]
    macro = MacroAgent(ttl_seconds=180.0)
    basket = BasketAgent(ttl_seconds=180.0)
    sentinel = SentinelAgent()
    isolated_state_path = str(Path(tempfile.gettempdir()) / f"python_mt5_auto_rt_{router_cfg.magic}.json")
    orchestrator = Orchestrator(
        macro_agent=macro,
        basket_agent=basket,
        sentinel_agent=sentinel,
        output_state_path=isolated_state_path,
        execution_mode=ExecutionMode.COPILOT,
        ttl_seconds=180.0,
    )
    orchestrator._write_state_atomic = lambda _st: None  # type: ignore[method-assign]

    def refresh_cross_market() -> None:
        if args.no_cross_market:
            return
        now_naive = datetime.now(TZ_BRASILIA).replace(tzinfo=None)
        with contextlib.redirect_stdout(io.StringIO()):
            poll_mt5_feed(provider, basket, macro)
            st = orchestrator.run_cycle(current_time=now_naive)
        with state_lock:
            latest_orch_state[0] = st

    refresh_cross_market()

    # Hook mínimo protegido por feature flag: Fase 1 (VWAP/SMC + Shadow Limit 2m + Profit RTD Shadow)
    if fase1_cfg.enable_vwap_smc_fase1:
        from core.harness.fase1_runner import run_fase1_loop

        def _get_orch_state() -> Optional[RuntimeStateContract]:
            with state_lock:
                return latest_orch_state[0]

        try:
            return run_fase1_loop(
                provider=provider,
                router=router,
                symbol=symbol,
                resolved_symbol=resolved,
                fase1_cfg=fase1_cfg,
                parsed_open=parsed_open,
                refresh_cross_market=refresh_cross_market,
                get_orch_state=_get_orch_state,
                enable_cross_market_polling=not args.no_cross_market,
            )
        finally:
            provider.disconnect()

    base_profile = resolve_quality_profile(symbol)
    qf = DataQualityFilter(
        DataQualityConfig(
            overrides={
                symbol: AssetQualityProfile(
                    max_spread=router_cfg.max_spread_pts,
                    min_candle_volume=base_profile.min_candle_volume,
                    min_volatility=base_profile.min_volatility,
                    max_volatility=base_profile.max_volatility,
                    max_quote_age_ms=base_profile.max_quote_age_ms,
                )
            }
        )
    )

    def on_approved(res: FilteredSignalResult) -> None:
        sig = res.signal
        if not args.no_cross_market:
            with state_lock:
                st = latest_orch_state[0]
            ok_dir, reason_dir = _direction_allowed(st, sig.direction)
            if not ok_dir:
                print(f"{ANSI_YELLOW}[SINAL VETADO CROSS-MARKET]{ANSI_RESET} {sig.fvg_id} ({sig.direction}): {reason_dir}")
                return

        decision = router.place_limit_order(
            signal_id=sig.fvg_id,
            symbol=res.ticker,
            direction=sig.direction,
            limit_price=sig.ce_50,
            stop_price=sig.stop_price,
            target_price=sig.target_price,
        )
        color = ANSI_GREEN if decision.accepted else ANSI_YELLOW
        print(
            f"{color}{ANSI_BOLD}[ROTEADOR: {decision.action}]{ANSI_RESET} {sig.fvg_id} | "
            f"{sig.direction} {decision.volume or router_cfg.contracts:.0f}ct @ {sig.ce_50:.0f} "
            f"(SL {sig.stop_price:.0f} / TP {sig.target_price:.0f}) | Ticket={decision.ticket} | {decision.reason}"
        )

    def on_rejected(res: FilteredSignalResult) -> None:
        print(
            f"{ANSI_YELLOW}[FILTRO QUALIDADE]{ANSI_RESET} {res.signal.fvg_id} ({res.signal.direction}): "
            f"{', '.join(res.quality.reasons)}"
        )

    feed = MT5MarketFeed(provider=provider, market_open_time=parsed_open, enable_book=False)
    bridge = ScalperMT5Bridge(
        feed=feed,
        strategy_tickers=(symbol,),
        watch_tickers=(symbol,),
        quality_filter=qf,
        filter_trend=True,
        beep_on_signal=True,
        market_open_time=parsed_open,
        on_approved_signal=on_approved,
        on_rejected_signal=on_rejected,
    )

    # Warm-up silencioso dos candles M1 já fechados no pregão atual (para VWAP, tendência e ATR 14)
    now_brt = datetime.now(TZ_BRASILIA)
    open_dt = datetime.combine(now_brt.date(), parsed_open, tzinfo=TZ_BRASILIA)
    if now_brt > open_dt:
        prior_bars = provider.get_candles_range(symbol, 1, open_dt, now_brt)
        scalper_inst = bridge.strategies[symbol]
        warmed = 0
        with contextlib.redirect_stdout(io.StringIO()):
            for bar in prior_bars:
                if bar.close_time <= now_brt and bar.open_time.time() >= parsed_open:
                    qf.update_candle(symbol, bar)
                    scalper_inst.on_candle_closed(
                        timestamp=bar.open_time,
                        open_price=bar.open,
                        high_price=bar.high,
                        low_price=bar.low,
                        close_price=bar.close,
                        volume=bar.volume,
                    )
                    warmed += 1
        if warmed:
            vwap_txt = f"{scalper_inst.vwap:.2f}" if scalper_inst.vwap is not None else "N/D"
            print(f"{ANSI_CYAN}[WARM-UP]{ANSI_RESET} {warmed} barras 1m da sessão carregadas | Tendência={scalper_inst.trend_day} | VWAP={vwap_txt}")

    feed.health.connected = True
    feed.health.status = FeedConnectionStatus.CONNECTED
    feed.health.is_flow_available = True
    feed.health.last_received_time = now_brt
    feed.subscribe_symbol(symbol)
    feed._start_poller()

    print(f"{ANSI_GREEN}[ATIVO]{ANSI_RESET} Monitorando {resolved} em {router_cfg.mode.value}. Pressione Ctrl+C para encerrar.\n")
    last_cm = time.monotonic()
    last_hb = time.monotonic()
    try:
        while True:
            now_mono = time.monotonic()
            for ev in router.enforce_housekeeping(symbol):
                if not ev.accepted or "[LOSS]" in ev.reason:
                    col = ANSI_RED
                elif ev.action in ("PAPER_FILLED",) or "[GAIN]" in ev.reason:
                    col = ANSI_GREEN
                elif ev.action == "PAPER_CANCELLED":
                    col = ANSI_YELLOW
                else:
                    col = ANSI_CYAN
                print(f"{col}[HOUSEKEEPING: {ev.action}]{ANSI_RESET} Ticket={ev.ticket} | {ev.reason}")

            if not args.no_cross_market and (now_mono - last_cm) >= 10.0:
                last_cm = now_mono
                refresh_cross_market()

            if (now_mono - last_hb) >= 60.0:
                last_hb = now_mono
                stats = router.get_daily_broker_stats(symbol)
                with state_lock:
                    st = latest_orch_state[0]
                dir_lbl = st.allowed_direction.value if st else "OFF"
                stops_lim = str(router_cfg.max_daily_stops) if router_cfg.max_daily_stops > 0 else "OFF"
                if router_cfg.mode == RouterMode.PAPER_LIVE:
                    p_sum = router.get_paper_summary()
                    print(
                        f"[{datetime.now(TZ_BRASILIA).strftime('%H:%M:%S')}] "
                        f"PAPER | Status={feed.health.status.value} | Last={feed.last_price:.0f} | "
                        f"Macro={dir_lbl} | Pend={p_sum['pending_count']} | Pos={p_sum['open_count']} | "
                        f"Trades={p_sum['closed_count']} ({p_sum['wins_count']}W/{p_sum['stops_count']}L) | "
                        f"Stops={stats['stops_count']}/{stops_lim} | "
                        f"Líq={p_sum['net_pnl_pts']:+.1f} pts | PnL=R$ {p_sum['net_pnl_brl']:+.2f}"
                    )
                else:
                    print(
                        f"[{datetime.now(TZ_BRASILIA).strftime('%H:%M:%S')}] "
                        f"Status={feed.health.status.value} | Last={feed.last_price:.0f} | "
                        f"Macro={dir_lbl} | Stops={stats['stops_count']}/{stops_lim} | "
                        f"PnL=R$ {stats['net_pnl_brl']:+.2f}"
                    )
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("\n[AUTO MT5] Encerrando monitoramento (ordens pendentes e posições já possuem SL/TP no servidor).")
        return 0
    finally:
        bridge.stop()


if __name__ == "__main__":
    raise SystemExit(main())
