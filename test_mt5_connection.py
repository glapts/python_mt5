"""
test_mt5_connection.py
========================================================================================
Script de validação rápida da integração nativa com o MetaTrader 5 (B3).
Valida:
  1. Inicialização (`mt5.initialize`) e informações da conta/terminal.
  2. Resolução e habilitação do símbolo (`mt5.symbol_select`).
  3. Cotação instantânea (Last, Bid, Ask, Abertura, Máxima, Mínima, Volume, Var%).
  4. Leitura de ticks recentes (`COPY_TICKS_TRADE`) com agressão BUY/SELL.
  5. Leitura de candles fechados nos timeframes 1m, 2m, 5m, 60m e 240m.
  6. Cálculo da VWAP Diária (`MT5_TICKS` ou fallback `MT5_M1_FALLBACK`).
  7. Consulta do Prior Cote / Ajuste Anterior (com indicação da origem).
========================================================================================
Uso:
  .venv\\Scripts\\python.exe test_mt5_connection.py
  .venv\\Scripts\\python.exe test_mt5_connection.py --symbol WINZ26 --ticks 10
  .venv\\Scripts\\python.exe test_mt5_connection.py --symbol WIN$N --candles 5
========================================================================================
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.contract import TZ_BRASILIA, resolve_symbol
from core.models import AggressorSide
from feeds.mt5_provider import MT5Config, MT5Provider


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Validação rápida de conexão e dados via MetaTrader 5")
    parser.add_argument("--symbol", type=str, default=None, help="Ticker alvo (ex.: WIN, WINZ26, WIN$N)")
    parser.add_argument("--terminal-path", type=str, default=None, help="Caminho para terminal64.exe")
    parser.add_argument("--ticks", type=int, default=10, help="Quantidade de ticks recentes a exibir (padrão: 10)")
    parser.add_argument("--candles", type=int, default=3, help="Quantidade de candles por timeframe (padrão: 3)")
    parser.add_argument("--lookback-hours", type=float, default=24.0, help="Janela de busca para ticks recentes (padrão: 24h)")
    args = parser.parse_args()

    cfg = MT5Config.from_env()
    if args.terminal_path:
        cfg.terminal_path = args.terminal_path
    requested_symbol = resolve_symbol(args.symbol or cfg.default_symbol)

    print("=" * 76)
    print("VALIDAÇÃO DE INTEGRAÇÃO NATIVA — METATRADER 5 (Python_MT5)")
    print("=" * 76)
    print(f"Terminal configurado : {cfg.terminal_path or '(detecção automática)'}")
    print(f"Símbolo solicitado   : {requested_symbol}")
    print(f"Horário local (BRT)  : {datetime.now(TZ_BRASILIA).strftime('%Y-%m-%d %H:%M:%S')}")
    print("-" * 76)

    provider = MT5Provider(config=cfg)
    if not provider.connect():
        print(f"[FALHA] Não foi possível conectar ao MetaTrader 5: {provider.last_error}")
        print("\nChecklist rápido:")
        print("  1. Abra o MetaTrader 5 da sua corretora B3 e faça login (Demo ou Real).")
        print("  2. Confirme MT5_TERMINAL_PATH no arquivo .env se houver mais de um MT5 instalado.")
        print("  3. Ative a negociação algorítmica apenas se desejar roteamento no futuro (leitura é gratuita).")
        return 1

    try:
        summary = provider.get_account_summary()
        print("[1/5] CONEXÃO OK")
        print(f"      Terminal  : {summary.get('terminal_name')} | {summary.get('terminal_company')}")
        print(f"      Caminho   : {summary.get('terminal_path')}")
        print(f"      Versão    : {summary.get('version')} | Conectado ao broker: {summary.get('connected')}")
        print(f"      Conta     : {summary.get('account_login')} | Servidor: {summary.get('account_server')} ({summary.get('account_currency')})")

        resolved = provider.ensure_symbol(requested_symbol)
        if not resolved:
            print(f"\n[FALHA] {provider.last_error}")
            print("        Adicione o ativo na Observação do Mercado (Ctrl+M) do MT5.")
            return 2

        print(f"\n[2/5] SÍMBOLO SELECIONADO: {resolved}")
        snap = provider.get_quote_snapshot(resolved)
        if snap:
            var_str = f"{snap.change_pct:+.2f}%" if snap.change_pct is not None else "N/D"
            print(f"      Last / Bid / Ask   : {snap.last} / {snap.bid} / {snap.ask}")
            print(f"      Open / High / Low  : {snap.open_price} / {snap.high_price} / {snap.low_price}")
            print(f"      Prev Close / Var%  : {snap.prev_close} / {var_str}")
            print(f"      Volume / Negócios  : {snap.volume} / {snap.trades_count}")
            print(f"      Último tick (BRT)  : {snap.last_update}")
        else:
            print("      [AVISO] Sem snapshot de cotação disponível no momento.")

        now = datetime.now(TZ_BRASILIA)
        anchor = snap.last_update if (snap and snap.last_update is not None) else now
        ticks = provider.get_ticks_range(resolved, anchor - timedelta(minutes=5), anchor, trade_only=True)
        if not ticks:
            start_dt = now - timedelta(hours=max(0.5, args.lookback_hours))
            ticks = provider.get_ticks_from(resolved, start_dt, count=5000, trade_only=True)
        buy_vol = sum(t.volume for t in ticks if t.aggressor == AggressorSide.BUY)
        sell_vol = sum(t.volume for t in ticks if t.aggressor == AggressorSide.SELL)
        undef_vol = sum(t.volume for t in ticks if t.aggressor == AggressorSide.UNDEFINED)

        print(f"\n[3/5] TICKS DE NEGÓCIO (COPY_TICKS_TRADE) — {len(ticks)} carregados")
        print(f"      Volume Agressão    : BUY={buy_vol:.0f} | SELL={sell_vol:.0f} | UNDEF={undef_vol:.0f} | Delta={buy_vol - sell_vol:+.0f}")
        for tk in ticks[-max(1, args.ticks) :]:
            print(
                f"      {tk.timestamp.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} | "
                f"Preço={tk.last:>10.2f} | Vol={tk.volume:>6.0f} | "
                f"Agr={tk.aggressor.value:<9} | Flags={tk.flags}"
            )

        print(f"\n[4/5] CANDLES FECHADOS (últimos {args.candles} por timeframe)")
        for tf in (1, 2, 5, 60, 240):
            bars = provider.get_candles(resolved, timeframe_minutes=tf, count=args.candles, include_forming=False)
            if not bars:
                print(f"      {tf:>3}m : sem dados retornados")
                continue
            last_bar = bars[-1]
            print(
                f"      {tf:>3}m : {len(bars)} barras | Última {last_bar.open_time.strftime('%Y-%m-%d %H:%M')} "
                f"O={last_bar.open:.2f} H={last_bar.high:.2f} L={last_bar.low:.2f} C={last_bar.close:.2f} Vol={last_bar.volume:.0f}"
            )

        print("\n[5/5] INDICADORES INSTITUCIONAIS")
        vwap = provider.get_daily_vwap(resolved, now=now)
        sett = provider.get_prior_settlement(resolved)
        vwap_str = f"{vwap.value:.2f}" if vwap.value is not None else "N/D"
        sett_str = f"{sett.value:.2f}" if sett.value is not None else "N/D"
        print(f"      VWAP Diária        : {vwap_str} (origem={vwap.source}, registros={vwap.trades_count})")
        print(f"      Ajuste Anterior    : {sett_str} (origem={sett.source})")

        book = provider.get_book_snapshot(resolved, depth=5)
        if book:
            print(f"      Book Topo (Bid/Ask): {book.best_bid} / {book.best_ask} (níveis B={len(book.bids)}, A={len(book.asks)})")
        else:
            print("      Book Topo (Bid/Ask): indisponível no momento")

        print("=" * 76)
        print("[SUCESSO] Validação concluída sem erros.")
        return 0
    finally:
        provider.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
