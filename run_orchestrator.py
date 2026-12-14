"""
run_orchestrator.py
Serviço Daemon do Comitê Multi-Agente & Orquestrador de Mesa.
Roda em segundo plano, consolida os pareceres dos 3 agentes especialistas
(Macro, Cesta/DI e Sentinela) e atualiza 'data/runtime_state.json' a cada ciclo.
Alimenta os agentes em tempo real via MetaTrader 5 (PETR4, VALE3, ITUB4, DI1F29, WSP, WDO e WIN).
"""

import os
import sys
import time
import argparse
from datetime import datetime
from typing import Optional

# Garante path do projeto
base_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, base_dir)

from core.agents.macro_agent import MacroAgent
from core.agents.basket_agent import BasketAgent
from core.agents.sentinel_agent import SentinelAgent
from core.agents.orchestrator import Orchestrator
from core.contract import (
    get_current_sp500_contract,
    get_current_wdo_contract,
    get_current_win_contract,
)
from core.harness.contracts import ExecutionMode
from core.smc import DynamicRangeManager, DynamicRangeState, M5CandleBuilder
from feeds.mt5_provider import MT5Config, MT5Provider


def poll_mt5_feed(provider: MT5Provider, basket: BasketAgent, macro: MacroAgent) -> Optional[float]:
    """Lê cotações e variações percentuais em tempo real via MetaTrader 5 e retorna o último preço de WIN."""
    if not provider.is_connected() and not provider.connect():
        return None

    # Mini-Índice B3 (WIN)
    ult_win = None
    win_candidates = list(dict.fromkeys([get_current_win_contract(), "WIN$N", "WINFUT", "WIN", "IND"]))
    for win_sym in win_candidates:
        snap = provider.get_quote_snapshot(win_sym)
        if snap and snap.last is not None and snap.last > 1000.0:
            ult_win = snap.last
            break

    # Blue Chips da Cesta
    for stock in ["VALE3", "PETR4", "ITUB4"]:
        snap = provider.get_quote_snapshot(stock)
        if snap and snap.change_pct is not None:
            basket.update_stock(stock, snap.change_pct)

    # Curva de Juros DI (DI1F29)
    snap_di29 = provider.get_quote_snapshot("DI1F29")
    if snap_di29 and snap_di29.change_pct is not None:
        basket.update_di("DI1F29", snap_di29.change_pct * 5.0)

    # Macro S&P 500 Futuro
    sp_candidates = list(dict.fromkeys([get_current_sp500_contract("WSP"), "WSP$N", "WSPFUT", "WSP", "ISP"]))
    for sp_sym in sp_candidates:
        snap_sp = provider.get_quote_snapshot(sp_sym)
        if snap_sp and snap_sp.change_pct is not None:
            macro.update_sp500(price=snap_sp.last or 6000.0, change_pct=snap_sp.change_pct)
            break

    # Dólar Futuro (WDO / DOL)
    wdo_candidates = list(dict.fromkeys([get_current_wdo_contract(), "WDO$N", "WDOFUT", "WDO", "DOL"]))
    for wdo_sym in wdo_candidates:
        snap_wdo = provider.get_quote_snapshot(wdo_sym)
        if snap_wdo and snap_wdo.change_pct is not None:
            macro.update_dxy(dxy_val=104.0, change_pct=snap_wdo.change_pct)
            break

    return ult_win


def main():
    parser = argparse.ArgumentParser(description="Daemon do Comitê de Agentes e Orquestrador")
    parser.add_argument("--interval", type=int, default=10, help="Intervalo em segundos entre ciclos (padrão: 10s)")
    parser.add_argument("--mode", type=str, choices=["COPILOT", "FULL_AUTO"], default="COPILOT", help="Modo operacional")
    parser.add_argument("--terminal-path", type=str, default=None, help="Caminho opcional para terminal64.exe do MT5")
    args = parser.parse_args()

    print("=" * 80)
    print("🧠 INICIANDO COMITÊ MULTI-AGENTE & ORQUESTRADOR DE MESA (ASSÍNCRONO)")
    print("=" * 80)
    print(" Agentes Ativos:")
    print("   1. Macro & Global (S&P 500, Treasuries, DXY, Calendário EUA)")
    print("   2. Cesta IBOV & Arbitragem (PETR4, VALE3, Bancos, Curva DI)")
    print("   3. Sentinela Político (Notícias de Brasília, Risco Fiscal, Black Swan)")
    print(f" Destino de Estado : data/runtime_state.json")
    print(f" Intervalo do Loop : {args.interval}s")
    print(f" Modo Configurado  : {args.mode}")
    print("=" * 80)

    macro = MacroAgent()
    basket = BasketAgent()
    sentinel = SentinelAgent()
    cfg = MT5Config.from_env()
    if args.terminal_path:
        cfg.terminal_path = args.terminal_path
    provider = MT5Provider(config=cfg)
    if provider.connect():
        print("[FEED] Conectado ao MetaTrader 5 para leitura Cross-Market.")
    else:
        print(f"[FEED AVISO] MT5 indisponível no arranque ({provider.last_error}). Tentando reconectar a cada ciclo.")

    orchestrator = Orchestrator(
        macro_agent=macro,
        basket_agent=basket,
        sentinel_agent=sentinel,
        execution_mode=ExecutionMode(args.mode.upper())
    )

    dynamic_range_mgr = DynamicRangeManager()
    candle_builder = M5CandleBuilder()

    cycle_count = 0
    try:
        while True:
            cycle_count += 1
            now = datetime.now()
            
            # Atualiza Cesta, Macro e cotação de WIN via MetaTrader 5
            ult_win = poll_mt5_feed(provider, basket, macro)

            # Atualiza agregador M5 e avalia expansão de Dealing Range / Breakers
            if ult_win is not None:
                closed_m5 = candle_builder.update_tick(price=ult_win, timestamp=now)
                if closed_m5:
                    macro_op = macro.evaluate(now)
                    delta_est = 3500.0 if macro_op.bias == "BULLISH" else (-3500.0 if macro_op.bias == "BEARISH" else 0.0)
                    dynamic_range_mgr.on_candle_closed(
                        candle=closed_m5,
                        delta_15m=delta_est,
                        macro_veto_buy=macro_op.veto_buy,
                        macro_veto_sell=macro_op.veto_sell
                    )
            
            state = orchestrator.run_cycle(current_time=now)
            
            status_symbol = "🟢 OPERAÇÃO LIBERADA" if state.trading_enabled else "🔴 OPERAÇÃO BLOQUEADA"
            opinion_summary = f"Dir: {state.allowed_direction.value} | Confiança: {state.confidence_score*100:.0f}%"
            print(f"[{now.strftime('%H:%M:%S')}] Ciclo #{cycle_count:04d} | {status_symbol} | {opinion_summary}")

            # Log informativo do DynamicRangeManager
            niveis_atual = dynamic_range_mgr.cached_niveis
            if niveis_atual:
                dr = niveis_atual.dealing_range
                st_dr = dynamic_range_mgr.state.value
                standby_count = sum(1 for z in niveis_atual.zonas_fvg if getattr(z.status, 'value', str(z.status)) == "STANDBY_DEEP_PULLBACK")
                active_count = len(niveis_atual.zonas_fvg) - standby_count
                color_tag = "\033[1;36m" if st_dr == "EXPANSION_ACTIVE" else ("\033[1;33m" if st_dr == "BREAKER_PROMOTED" else "\033[1;32m")
                print(f"   {color_tag}[DYNAMIC RANGE: {st_dr}]\033[0m DR: Topo {dr.topo_estrutural:.0f} / Fundo {dr.fundo_estrutural:.0f} | 50% Eq: {dr.equilibrium_50:.0f} | Zonas Ativas: {active_count} (Standby: {standby_count})")
            if not state.trading_enabled:
                vetos = getattr(state, "active_vetos", [])
                if vetos:
                    for v in vetos:
                        print(f"   -> Motivo do Bloqueio: {v}")
                elif getattr(state.macro_regime, "lockout_reason", None):
                    print(f"   -> Motivo do Bloqueio: {state.macro_regime.lockout_reason}")
                else:
                    print(f"   -> Motivo do Bloqueio: Operação desabilitada pelas travas do sistema.")
            elif getattr(state, "active_vetos", []):
                for v in state.active_vetos:
                    print(f"   -> Alerta/Restrição: {v}")
            
            time.sleep(args.interval)

    except KeyboardInterrupt:
        print("\n[ORQUESTRADOR] Encerrando serviço a pedido do operador.")
    finally:
        provider.disconnect()


if __name__ == "__main__":
    main()
