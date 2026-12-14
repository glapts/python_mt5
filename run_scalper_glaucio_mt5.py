"""
run_scalper_glaucio_mt5.py
========================================================================================
EXECUTOR DO SCALPER GLAUCIO VIA METATRADER 5 + DATA QUALITY FILTER
Conecta gratuitamente ao terminal local do MetaTrader 5, monitora os ativos alvo B3,
executa o módulo `ScalperGlaucio` sem alterar suas regras originais e aplica o
`DataQualityFilter` (Bid/Ask, Spread, Volume mínimo e Volatilidade aceitável).
========================================================================================
Uso:
  python run_scalper_glaucio_mt5.py --symbol WINZ26
  python run_scalper_glaucio_mt5.py --symbol WIN --open-time 09:03
  python run_scalper_glaucio_mt5.py --symbol WIN$N --min-volume 150 --max-spread 10
========================================================================================
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import time as dt_time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.contract import resolve_symbol
from core.harness.data_quality_filter import (
    AssetQualityProfile,
    DataQualityConfig,
    DataQualityFilter,
    resolve_quality_profile,
)
from core.harness.scalper_mt5_bridge import FilteredSignalResult, ScalperMT5Bridge
from core.smc.scalper_glaucio import (
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_RESET,
    ANSI_YELLOW,
)
from feeds.mt5_feed import MT5MarketFeed
from feeds.mt5_provider import MT5Config, MT5Provider, TARGET_ASSETS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ScalperMT5Runner")


def connect_mt5(
    terminal_path: Optional[str] = None,
    market_open_time: Optional[dt_time] = dt_time(9, 3),
    poll_interval_ms: Optional[int] = None,
    provider: Optional[MT5Provider] = None,
) -> MT5MarketFeed:
    """Inicializa e conecta um `MT5MarketFeed` ao terminal local do MetaTrader 5."""
    if provider is None:
        cfg = MT5Config.from_env()
        if terminal_path:
            cfg.terminal_path = terminal_path
        if poll_interval_ms is not None:
            cfg.poll_interval_ms = max(25, int(poll_interval_ms))
        provider = MT5Provider(config=cfg)

    feed = MT5MarketFeed(
        provider=provider,
        market_open_time=market_open_time,
    )
    if not feed.connect():
        raise ConnectionError(
            f"Falha ao conectar no MetaTrader 5: {feed.health.error_message or provider.last_error}. "
            "Verifique se o terminal está aberto, logado na corretora e com MT5_TERMINAL_PATH correto."
        )
    return feed


def persist_approved_signal(result: FilteredSignalResult) -> None:
    """Persiste sinais aprovados pelo DataQualityFilter em `data/sinais_scalper_glaucio.json`."""
    out_dir = BASE_DIR / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "sinais_scalper_glaucio.json"

    signals = []
    if out_path.exists():
        try:
            signals = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            signals = []

    sig = result.signal
    signals.append(
        {
            "source": "MT5",
            "ticker": result.ticker,
            "timestamp": sig.timestamp.isoformat(),
            "signal_type": sig.signal_type,
            "direction": sig.direction,
            "candle_ids": sig.candle_ids,
            "trigger_candle_id": sig.trigger_candle_id,
            "ce_50": sig.ce_50,
            "target_price": sig.target_price,
            "stop_price": sig.stop_price,
            "gap_size": sig.gap_size,
            "trend_day": sig.trend_day,
            "description": sig.description,
            "candle_times": sig.candle_times,
            "trigger_candle_time": sig.trigger_candle_time,
            "market_quality": {
                "spread": result.quality.spread,
                "candle_volume": result.quality.candle_volume,
                "session_volume": result.quality.session_volume,
                "atr": result.quality.atr_value,
                "quote_age_ms": result.quality.quote_age_ms,
            },
        }
    )

    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(signals, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, out_path)


def main(
    symbol: Optional[str] = None,
    open_time_str: str = "09:03",
    terminal_path: Optional[str] = None,
    no_filter_trend: bool = False,
    min_volume: Optional[float] = None,
    max_spread: Optional[float] = None,
    poll_ms: Optional[int] = None,
    watch_all: bool = False,
) -> None:
    cfg = MT5Config.from_env()
    strategy_symbol = resolve_symbol(symbol or cfg.default_symbol)
    parts = [int(p) for p in open_time_str.split(":")]
    parsed_open = dt_time(parts[0], parts[1])
    watch_list = TARGET_ASSETS if watch_all else (strategy_symbol,)

    print(f"\n{ANSI_CYAN}{'=' * 88}{ANSI_RESET}")
    print(f"{ANSI_BOLD}[ScalperGlaucio] - COLETOR NATIVO METATRADER 5 + DATA QUALITY FILTER{ANSI_RESET}")
    print(f"Estratégia principal: {strategy_symbol} | Abertura pós-leilão: {parsed_open.strftime('%H:%M')}")
    print(f"Ativos assinados    : {', '.join(watch_list)}")
    print(f"{ANSI_CYAN}{'=' * 88}{ANSI_RESET}\n")

    try:
        feed = connect_mt5(
            terminal_path=terminal_path,
            market_open_time=parsed_open,
            poll_interval_ms=poll_ms,
        )
    except Exception as exc:
        print(f"{ANSI_RED}[ERRO MT5]{ANSI_RESET} {exc}")
        sys.exit(1)

    base_profile = resolve_quality_profile(strategy_symbol)
    overrides = {}
    if min_volume is not None or max_spread is not None:
        overrides[strategy_symbol] = AssetQualityProfile(
            max_spread=max_spread if max_spread is not None else base_profile.max_spread,
            min_candle_volume=min_volume if min_volume is not None else base_profile.min_candle_volume,
            min_volatility=base_profile.min_volatility,
            max_volatility=base_profile.max_volatility,
            max_quote_age_ms=base_profile.max_quote_age_ms,
        )

    quality_filter = DataQualityFilter(DataQualityConfig(overrides=overrides))

    def _on_approved(res: FilteredSignalResult) -> None:
        persist_approved_signal(res)
        print(
            f"{ANSI_GREEN}{ANSI_BOLD}[SINAL MT5 APROVADO]{ANSI_RESET} {res.ticker} | "
            f"{res.signal.direction} @ {res.signal.ce_50} | Spread={res.quality.spread} | "
            f"Vol={res.quality.candle_volume:.0f} | ATR={res.quality.atr_value:.2f}"
        )

    def _on_rejected(res: FilteredSignalResult) -> None:
        print(
            f"{ANSI_YELLOW}[SINAL MT5 FILTRADO]{ANSI_RESET} {res.ticker} | "
            f"{res.signal.direction} @ {res.signal.ce_50} | Motivos: {', '.join(res.quality.reasons)}"
        )

    bridge = ScalperMT5Bridge(
        feed=feed,
        strategy_tickers=(strategy_symbol,),
        watch_tickers=watch_list,
        quality_filter=quality_filter,
        filter_trend=not no_filter_trend,
        beep_on_signal=True,
        market_open_time=parsed_open,
        on_approved_signal=_on_approved,
        on_rejected_signal=_on_rejected,
    )

    sub_map = bridge.feed.subscribe_symbols(bridge.watch_tickers)
    if not sub_map.get(strategy_symbol, False):
        print(
            f"{ANSI_RED}[ERRO MT5]{ANSI_RESET} Não foi possível habilitar '{strategy_symbol}' "
            "na Observação do Mercado do MetaTrader 5."
        )
        bridge.stop()
        sys.exit(1)

    resolved_name = bridge.feed.provider.get_resolved_symbol(strategy_symbol)
    print(f"{ANSI_GREEN}[MT5 CONECTADO]{ANSI_RESET} Ativo ativo: {resolved_name} | Aguardando fechamento de barras 1m...\n")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[ScalperGlaucio] Encerrando monitor MetaTrader 5...")
    finally:
        bridge.stop()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="ScalperGlaucio + MetaTrader 5 + DataQualityFilter")
    parser.add_argument("--symbol", type=str, default=None, help="Ticker principal (ex: WIN, WINZ26, WIN$N)")
    parser.add_argument("--open-time", type=str, default="09:03", help="Abertura pós-leilão (padrão: 09:03)")
    parser.add_argument("--terminal-path", type=str, default=None, help="Caminho para terminal64.exe do MT5")
    parser.add_argument("--no-filter-trend", action="store_true", help="Desativa filtro de tendência do dia")
    parser.add_argument("--min-volume", type=float, default=None, help="Override de volume mínimo do candle de gatilho")
    parser.add_argument("--max-spread", type=float, default=None, help="Override de spread máximo Bid/Ask")
    parser.add_argument("--poll-ms", type=int, default=None, help="Intervalo de polling em milissegundos")
    parser.add_argument("--watch-all", action="store_true", help="Habilita todos os ativos de TARGET_ASSETS no MT5")

    args = parser.parse_args()
    main(
        symbol=args.symbol,
        open_time_str=args.open_time,
        terminal_path=args.terminal_path,
        no_filter_trend=args.no_filter_trend,
        min_volume=args.min_volume,
        max_spread=args.max_spread,
        poll_ms=args.poll_ms,
        watch_all=args.watch_all,
    )
