"""
feeds/mt5_feed.py
========================================================================================
Feed de Mercado em Tempo Real via MetaTrader 5 (herda de `BaseMarketFeed`).
Substitui os feeds legados ProfitDLL e ProfitDDE mantendo compatibilidade com:
  - `WinAnalysisAssistant` (`core/engine.py`)
  - `ExecutionHarness` (`run_harness_copilot.py`)
  - `ScalperGlaucio` e `ScalperMT5Bridge` (`run_scalper_glaucio*.py`)
  - `WhaleNYMonitor` e `WhaleV2LiveMonitor` (`whale_ny_monitor*.py`)

Características principais:
  - Polling incremental de `COPY_TICKS_TRADE` com deduplicação exata no mesmo
    milissegundo (`time_msc` + `Counter` de borda).
  - Construção determinística de candles `1m` com `buy_volume`, `sell_volume` e `delta`
    reais (preenchidos a partir das flags `TICK_FLAG_BUY` / `TICK_FLAG_SELL`).
  - VWAP diária e acumuladores de agressão inicializados a partir do início da sessão
    (sem reemitir ticks antigos como sinais falsos ao conectar no meio do pregão).
  - Monitoramento de saúde (`FeedHealth`) e reconexão automática com backoff.
========================================================================================
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core.contract import TZ_BRASILIA
from core.models import AggressorSide, BookSnapshot, Candle, Trade
from core.smc.b3_opening_drive import DDEMarketSnapshot
from feeds.base_feed import BaseMarketFeed, FeedConnectionStatus
from feeds.mt5_provider import (
    MT5Config,
    MT5Provider,
    MT5QuoteSnapshot,
    MT5Tick,
    SettlementResult,
    TARGET_ASSETS,
    VWAPResult,
    default_open_cutoff_for_ticker,
    default_session_start_for_ticker,
    ensure_brt,
)

logger = logging.getLogger(__name__)


@dataclass
class _SymbolSessionAccumulator:
    """Estado incremental da sessão corrente por ativo (VWAP + saldo de agressão)."""

    session_date: Optional[date] = None
    cum_pv: float = 0.0
    cum_volume: float = 0.0
    trades_count: int = 0
    agr_vol_buy: float = 0.0
    agr_vol_sell: float = 0.0
    agr_neg_buy: int = 0
    agr_neg_sell: int = 0
    vwap_source: str = "UNAVAILABLE"
    last_tick_msc: Optional[int] = None
    watermark_counts: Counter = field(default_factory=Counter)
    trade_seq: int = 0
    actual_market_open: Optional[dt_time] = None

    def reset_for_date(self, new_date: date) -> None:
        self.session_date = new_date
        self.cum_pv = 0.0
        self.cum_volume = 0.0
        self.trades_count = 0
        self.agr_vol_buy = 0.0
        self.agr_vol_sell = 0.0
        self.agr_neg_buy = 0
        self.agr_neg_sell = 0
        self.vwap_source = "UNAVAILABLE"
        self.last_tick_msc = None
        self.watermark_counts.clear()
        self.actual_market_open = None

    def record_trade(self, tk: MT5Tick) -> None:
        if tk.last > 0.0 and tk.volume > 0.0:
            self.cum_pv += tk.last * tk.volume
            self.cum_volume += tk.volume
            self.trades_count += 1
            self.vwap_source = "MT5_TICKS"
        if tk.aggressor == AggressorSide.BUY:
            self.agr_vol_buy += tk.volume
            self.agr_neg_buy += 1
        elif tk.aggressor == AggressorSide.SELL:
            self.agr_vol_sell += tk.volume
            self.agr_neg_sell += 1

    @property
    def vwap(self) -> Optional[float]:
        if self.cum_volume <= 0.0:
            return None
        return self.cum_pv / self.cum_volume


class MT5MarketFeed(BaseMarketFeed):
    """Feed nativo em tempo real sobre o MetaTrader 5 compatível com `BaseMarketFeed`."""

    def __init__(
        self,
        provider: Optional[MT5Provider] = None,
        config: Optional[MT5Config] = None,
        market_open_time: Optional[dt_time] = None,
        ignore_pre_open_trades: bool = True,
        poll_interval_seconds: Optional[float] = None,
        enable_book: Optional[bool] = None,
        enable_polling: bool = True,
        bootstrap_session: bool = True,
        tick_batch_size: int = 5000,
        max_catchup_batches: int = 5,
        stale_flush_grace_seconds: float = 5.0,
    ):
        super().__init__(source_name="MetaTrader 5 (Native API)")
        self.provider = provider or MT5Provider(config=config)
        self.user_market_open_time = market_open_time
        self.ignore_pre_open_trades = ignore_pre_open_trades
        self.poll_interval_seconds = (
            float(poll_interval_seconds)
            if poll_interval_seconds is not None
            else (self.provider.config.poll_interval_ms / 1000.0)
        )
        self.enable_book = self.provider.config.enable_book if enable_book is None else bool(enable_book)
        self.enable_polling = enable_polling
        self.bootstrap_session = bootstrap_session
        self.tick_batch_size = max(100, int(tick_batch_size))
        self.max_catchup_batches = max(1, int(max_catchup_batches))
        self.stale_flush_grace_seconds = max(0.0, float(stale_flush_grace_seconds))

        # Callbacks estendidos compatíveis com WinAnalysisAssistant e ScalperMT5Bridge
        self.on_symbol_candle_callback: Optional[Callable[[str, Candle], None]] = None
        self.on_sp500_callback: Optional[Callable[[float, datetime, str], None]] = None
        self.on_pre_open_trade_callback: Optional[Callable[[float, float, datetime], None]] = None
        self._sp500_symbol: Optional[str] = None
        self._last_sp500_price: Optional[float] = None
        self._last_sp500_time: Optional[datetime] = None

        # Atributos de último estado lidos diretamente por `WinAnalysisAssistant` e `run_scalper_glaucio`
        self.primary_symbol: Optional[str] = None
        self.last_price: float = 0.0
        self.last_open: float = 0.0
        self.last_high: float = 0.0
        self.last_low: float = 0.0
        self.actual_market_open: Optional[dt_time] = market_open_time
        self.daily_vwap: Optional[float] = None
        self.prior_settlement: Optional[float] = None

        self._lock = threading.RLock()
        self._subscribed_symbols: List[str] = []
        self._session_acc: Dict[str, _SymbolSessionAccumulator] = {}
        self._active_1m_candles: Dict[str, Candle] = {}
        self._current_minute_tags: Dict[str, int] = {}
        self._last_dispatched_m1_open: Dict[str, datetime] = {}
        self._last_book_signature: Dict[str, Tuple[Any, ...]] = {}

        self._running = False
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None

    def set_symbol_candle_callback(self, callback: Callable[[str, Candle], None]) -> None:
        """Callback multi-ativo que informa `(ticker, candle_1m_fechado)`."""
        self.on_symbol_candle_callback = callback

    def set_sp500_callback(self, callback: Callable[[float, datetime, str], None]) -> None:
        """Registra callback para ticks de preço do contrato S&P 500 (WSP)."""
        self.on_sp500_callback = callback

    def set_pre_open_trade_callback(
        self,
        callback: Optional[Callable[[float, float, datetime], None]],
    ) -> None:
        """
        Registra callback opcional para negócios ocorridos entre o início da sessão
        (`09:00`) e o corte pós-leilão (`open_cutoff`, ex.: `09:03`), permitindo manter
        `VwapIntradayTracker` sincronizado com a VWAP oficial mesmo ao iniciar antes das 09h.
        """
        self.on_pre_open_trade_callback = callback

    def set_sp500_symbol(self, symbol: str) -> None:
        """Define o ticker do S&P 500 monitorado em paralelo pelo loop de polling."""
        sym = (symbol or "").strip().upper()
        self._sp500_symbol = sym or None
        if self._sp500_symbol and self.health.connected:
            self.provider.ensure_symbol(self._sp500_symbol)

    def connect(self) -> bool:
        self.health.status = FeedConnectionStatus.CONNECTING
        ok = self.provider.connect()
        if not ok:
            self.health.connected = False
            self.health.status = FeedConnectionStatus.DISCONNECTED
            self.health.error_message = self.provider.last_error
            return False

        now = datetime.now(TZ_BRASILIA)
        self.health.connected = True
        self.health.status = FeedConnectionStatus.CONNECTED
        self.health.is_flow_available = True
        self.health.is_book_available = self.enable_book
        self.health.last_received_time = now
        self.health.latency_ms = 0.0
        self.health.error_message = ""

        if self._sp500_symbol:
            self.provider.ensure_symbol(self._sp500_symbol)

        if self.enable_polling:
            self._start_poller()
        return True

    def disconnect(self) -> None:
        self._running = False
        self._stop_event.set()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=2.5)
        self._flush_all_candles()
        self.provider.disconnect()
        self.health.connected = False
        self.health.status = FeedConnectionStatus.DISCONNECTED

    def subscribe_symbol(self, symbol: str) -> bool:
        sym = (symbol or "").strip().upper()
        if not sym:
            return False
        resolved = self.provider.ensure_symbol(sym)
        if not resolved:
            self.health.error_message = self.provider.last_error
            return False

        if self.enable_book:
            self.provider.subscribe_book(sym)

        with self._lock:
            if sym not in self._subscribed_symbols:
                self._subscribed_symbols.append(sym)
            if self.primary_symbol is None:
                self.primary_symbol = sym
            acc = self._session_acc.setdefault(sym, _SymbolSessionAccumulator())

        now = datetime.now(TZ_BRASILIA)
        if self.bootstrap_session:
            self._bootstrap_symbol_session(sym, acc, now)
        else:
            acc.session_date = now.date()

        snap = self.provider.get_quote_snapshot(sym)
        if snap is not None and sym == self.primary_symbol:
            self._update_primary_quote_fields(sym, snap, acc)
            settlement = self.provider.get_prior_settlement(sym)
            self.prior_settlement = settlement.value

        return True

    def subscribe_symbols(self, symbols: Iterable[str] = TARGET_ASSETS) -> Dict[str, bool]:
        """Habilita múltiplos ativos simultaneamente no MetaTrader 5."""
        results: Dict[str, bool] = {}
        for sym in symbols:
            results[sym] = self.subscribe_symbol(sym)
        return results

    def _bootstrap_symbol_session(
        self,
        symbol: str,
        acc: _SymbolSessionAccumulator,
        now: datetime,
    ) -> None:
        """Carrega ticks já ocorridos na sessão para VWAP/agressão e posiciona o cursor no último negócio."""
        acc.reset_for_date(now.date())
        session_start = datetime.combine(now.date(), default_session_start_for_ticker(symbol), tzinfo=TZ_BRASILIA)
        if now < session_start:
            return

        stats = self.provider.get_session_tick_stats(symbol, session_date=now.date(), now=now)
        if stats.cum_volume > 0.0 or stats.last_tick_msc is not None:
            acc.cum_pv = stats.cum_pv
            acc.cum_volume = stats.cum_volume
            acc.trades_count = stats.trades_count
            acc.agr_vol_buy = stats.agr_vol_buy
            acc.agr_vol_sell = stats.agr_vol_sell
            acc.agr_neg_buy = stats.agr_neg_buy
            acc.agr_neg_sell = stats.agr_neg_sell
            acc.vwap_source = "MT5_TICKS" if stats.cum_volume > 0.0 else "UNAVAILABLE"
            acc.last_tick_msc = stats.last_tick_msc
            acc.watermark_counts = Counter(stats.watermark_counts)
            if stats.first_valid_time_msc is not None:
                first_dt = self.provider.mt5_timestamp_to_brt(0.0, stats.first_valid_time_msc)
                acc.actual_market_open = first_dt.time().replace(second=0, microsecond=0)

        if acc.cum_volume <= 0.0:
            vwap_res = self.provider.get_daily_vwap(symbol, session_date=now.date(), now=now)
            if vwap_res.value is not None:
                acc.cum_pv = vwap_res.cum_pv
                acc.cum_volume = vwap_res.cum_volume
                acc.trades_count = vwap_res.trades_count
                acc.vwap_source = vwap_res.source

        if symbol == self.primary_symbol:
            self.daily_vwap = acc.vwap
            if self.actual_market_open is None and acc.actual_market_open is not None:
                self.actual_market_open = acc.actual_market_open

    @staticmethod
    def _tick_dedup_key(tk: MT5Tick) -> Tuple[float, float, int]:
        return (tk.last, tk.volume, tk.flags)

    @classmethod
    def _advance_watermark(cls, acc: _SymbolSessionAccumulator, tk: MT5Tick) -> None:
        key = cls._tick_dedup_key(tk)
        if acc.last_tick_msc is None or tk.time_msc > acc.last_tick_msc:
            acc.last_tick_msc = tk.time_msc
            acc.watermark_counts = Counter({key: 1})
        elif tk.time_msc == acc.last_tick_msc:
            acc.watermark_counts[key] += 1

    @classmethod
    def _filter_new_ticks(cls, acc: _SymbolSessionAccumulator, ticks: List[MT5Tick]) -> List[MT5Tick]:
        """Remove ticks já consumidos tratando múltiplos negócios no mesmo milissegundo."""
        if not ticks:
            return []
        if acc.last_tick_msc is None:
            for tk in ticks:
                cls._advance_watermark(acc, tk)
            return list(ticks)

        last_msc = acc.last_tick_msc
        seen_at_watermark = acc.watermark_counts.copy()
        fresh: List[MT5Tick] = []

        for tk in ticks:
            if tk.time_msc < last_msc:
                continue
            if tk.time_msc == last_msc:
                key = cls._tick_dedup_key(tk)
                if seen_at_watermark[key] > 0:
                    seen_at_watermark[key] -= 1
                    continue
                acc.watermark_counts[key] += 1
                fresh.append(tk)
            else:
                last_msc = tk.time_msc
                key = cls._tick_dedup_key(tk)
                acc.last_tick_msc = last_msc
                acc.watermark_counts = Counter({key: 1})
                seen_at_watermark = Counter()
                fresh.append(tk)

        return fresh

    def _update_primary_quote_fields(
        self,
        symbol: str,
        snap: MT5QuoteSnapshot,
        acc: _SymbolSessionAccumulator,
    ) -> None:
        if symbol != self.primary_symbol:
            return
        if snap.last is not None and snap.last > 0.0:
            self.last_price = snap.last
        if snap.open_price is not None and snap.open_price > 0.0:
            self.last_open = snap.open_price
        if snap.high_price is not None and snap.high_price > 0.0:
            self.last_high = snap.high_price
        if snap.low_price is not None and snap.low_price > 0.0:
            self.last_low = snap.low_price
        if acc.vwap is not None:
            self.daily_vwap = acc.vwap

    # Atalhos diretos compatíveis com ScalperMT5Bridge e DataQualityFilter
    def get_quote_snapshot(self, ticker: str) -> Optional[MT5QuoteSnapshot]:
        return self.provider.get_quote_snapshot(ticker)

    def GetLastPrice(self, ticker: str) -> Optional[float]:
        return self.provider.GetLastPrice(ticker)

    def GetBid(self, ticker: str) -> Optional[float]:
        return self.provider.GetBid(ticker)

    def GetAsk(self, ticker: str) -> Optional[float]:
        return self.provider.GetAsk(ticker)

    def GetVolume(self, ticker: str) -> float:
        vol = self.provider.GetVolume(ticker)
        if vol > 0.0:
            return vol
        acc = self._session_acc.get((ticker or "").strip().upper())
        return acc.cum_volume if acc else 0.0

    def get_candles(
        self,
        symbol: str,
        timeframe_minutes: int = 1,
        count: int = 100,
        include_forming: bool = False,
    ) -> List[Candle]:
        return self.provider.get_candles(
            symbol=symbol,
            timeframe_minutes=timeframe_minutes,
            count=count,
            include_forming=include_forming,
        )

    def get_daily_vwap(self, symbol: str) -> VWAPResult:
        sym = (symbol or "").strip().upper()
        acc = self._session_acc.get(sym)
        if acc and acc.vwap is not None and acc.session_date is not None:
            session_start = datetime.combine(acc.session_date, default_session_start_for_ticker(sym), tzinfo=TZ_BRASILIA)
            return VWAPResult(
                symbol=self.provider.get_resolved_symbol(sym),
                value=acc.vwap,
                cum_pv=acc.cum_pv,
                cum_volume=acc.cum_volume,
                trades_count=acc.trades_count,
                source=acc.vwap_source,
                session_start=session_start,
            )
        return self.provider.get_daily_vwap(sym)

    def get_prior_settlement(self, symbol: str) -> SettlementResult:
        return self.provider.get_prior_settlement(symbol)

    def build_session_snapshot(self, symbol: str, now: Optional[datetime] = None) -> Optional[DDEMarketSnapshot]:
        """Monta snapshot compatível com `b3_opening_drive.py` e `whale_flow_v2.py` usando dados MT5."""
        sym = (symbol or "").strip().upper()
        ref = ensure_brt(now or datetime.now(TZ_BRASILIA))
        quote = self.provider.get_quote_snapshot(sym)
        if quote is None:
            return None

        acc = self._session_acc.get(sym)
        vwap_val = acc.vwap if (acc and acc.vwap is not None) else self.provider.get_daily_vwap(sym, now=ref).value
        settlement = self.provider.get_prior_settlement(sym).value

        agr_c = acc.agr_vol_buy if acc else 0.0
        agr_v = acc.agr_vol_sell if acc else 0.0
        agr_total = agr_c + agr_v
        agr_neg_c = acc.agr_neg_buy if acc else 0
        agr_neg_v = acc.agr_neg_sell if acc else 0
        upd = quote.last_update or ref

        return DDEMarketSnapshot(
            timestamp=ref.replace(tzinfo=None),
            ult=quote.last,
            abe=quote.open_price,
            max_p=quote.high_price,
            min_p=quote.low_price,
            fec=quote.prev_close,
            var_pct=quote.change_pct,
            med=vwap_val,
            dat=upd.date(),
            hor=upd.time().replace(microsecond=0),
            flei="-" if (quote.last and quote.last > 0) else None,
            aju=quote.settlement,
            aja=settlement,
            cab=quote.open_interest,
            neg=quote.trades_count or (acc.trades_count if acc else None),
            qtt=quote.volume or (acc.cum_volume if acc else None),
            qul=quote.last_qty,
            ocp=quote.bid,
            ovd=quote.ask,
            voc=float(quote.bid_qty) if quote.bid_qty else None,
            vov=float(quote.ask_qty) if quote.ask_qty else None,
            agrvolc=agr_c,
            agrvolv=agr_v,
            agrsaldo=agr_c - agr_v,
            agrnegc=agr_neg_c,
            agrnegv=agr_neg_v,
            agrsaldoneg=agr_neg_c - agr_neg_v,
            agrvolcp=(agr_c / agr_total * 100.0) if agr_total > 0 else None,
            agrvolvp=(agr_v / agr_total * 100.0) if agr_total > 0 else None,
        )

    def _poll_symbol_ticks(self, symbol: str, now: datetime) -> int:
        acc = self._session_acc.setdefault(symbol, _SymbolSessionAccumulator())
        if acc.session_date != now.date():
            acc.reset_for_date(now.date())

        total_processed = 0
        for _ in range(self.max_catchup_batches):
            if acc.last_tick_msc is not None:
                cursor_dt = self.provider.mt5_timestamp_to_brt(0.0, acc.last_tick_msc)
            else:
                cursor_dt = datetime.combine(
                    now.date(),
                    default_session_start_for_ticker(symbol),
                    tzinfo=TZ_BRASILIA,
                )
            batch = self.provider.get_ticks_from(symbol, cursor_dt, count=self.tick_batch_size, trade_only=True)
            if not batch:
                break
            fresh = self._filter_new_ticks(acc, batch)
            if not fresh:
                break
            for tk in fresh:
                self._process_tick(symbol, acc, tk, now)
                total_processed += 1
            if len(batch) < self.tick_batch_size:
                break
        return total_processed

    def _process_tick(self, symbol: str, acc: _SymbolSessionAccumulator, tk: MT5Tick, now_recv: datetime) -> None:
        if tk.last <= 0.0 or tk.volume <= 0.0:
            return

        acc.record_trade(tk)
        ts = ensure_brt(tk.timestamp)
        if acc.actual_market_open is None and ts.time() >= default_session_start_for_ticker(symbol):
            acc.actual_market_open = ts.time().replace(second=0, microsecond=0)
            if symbol == self.primary_symbol and self.actual_market_open is None:
                self.actual_market_open = acc.actual_market_open

        if symbol == self.primary_symbol:
            self.last_price = tk.last
            if self.last_open <= 0.0:
                self.last_open = tk.last
            self.last_high = max(self.last_high, tk.last) if self.last_high > 0.0 else tk.last
            self.last_low = min(self.last_low, tk.last) if self.last_low > 0.0 else tk.last
            self.daily_vwap = acc.vwap

        if self.ignore_pre_open_trades:
            open_cutoff = self.user_market_open_time or default_open_cutoff_for_ticker(symbol)
            if ts.time() < open_cutoff:
                if (
                    self.on_pre_open_trade_callback
                    and symbol == self.primary_symbol
                    and ts.time() >= default_session_start_for_ticker(symbol)
                ):
                    try:
                        self.on_pre_open_trade_callback(float(tk.last), float(tk.volume), ts)
                    except Exception as exc:
                        logger.warning("Erro em on_pre_open_trade_callback(%s): %s", symbol, exc)
                return

        self.health.last_event_time = ts
        self.health.last_received_time = now_recv
        if abs((now_recv - ts).total_seconds()) < 3600.0:
            self.health.latency_ms = max(0.0, (now_recv - ts).total_seconds() * 1000.0)
        else:
            self.health.latency_ms = 0.5
        self.health.is_flow_available = True

        acc.trade_seq += 1
        qty_int = max(1, int(round(tk.volume)))
        buy_qty = float(tk.volume) if tk.aggressor == AggressorSide.BUY else 0.0
        sell_qty = float(tk.volume) if tk.aggressor == AggressorSide.SELL else 0.0

        if self.on_trade_callback and symbol == self.primary_symbol:
            try:
                self.on_trade_callback(
                    Trade(
                        trade_id=f"{tk.time_msc}-{acc.trade_seq}",
                        timestamp=ts,
                        price=tk.last,
                        quantity=qty_int,
                        aggressor=tk.aggressor,
                        broker_buyer=None,
                        broker_seller=None,
                        is_estimated_aggressor=False,
                    )
                )
            except Exception as exc:
                logger.warning("Erro em on_trade_callback(%s): %s", symbol, exc)

        min_tag = ts.hour * 60 + ts.minute
        closed_candle: Optional[Candle] = None

        with self._lock:
            prev_tag = self._current_minute_tags.get(symbol)
            active = self._active_1m_candles.get(symbol)
            bar_open_time = ts.replace(second=0, microsecond=0)
            last_disp_open = self._last_dispatched_m1_open.get(symbol)

            if prev_tag is None or active is None:
                # Nunca reabre/reemite um minuto M1 já fechado e despachado
                if last_disp_open is None or bar_open_time > last_disp_open:
                    self._current_minute_tags[symbol] = min_tag
                    self._active_1m_candles[symbol] = Candle(
                        timeframe=1,
                        open_time=bar_open_time,
                        close_time=ts,
                        open=tk.last,
                        high=tk.last,
                        low=tk.last,
                        close=tk.last,
                        volume=float(tk.volume),
                        trades_count=1,
                        buy_volume=buy_qty,
                        sell_volume=sell_qty,
                        is_closed=False,
                    )
            else:
                active_date = active.open_time.date()
                ts_date = ts.date()
                is_newer_minute = (ts_date > active_date) or (ts_date == active_date and min_tag > prev_tag)
                is_older_minute = (ts_date < active_date) or (ts_date == active_date and min_tag < prev_tag)

                if is_older_minute:
                    # Tick atrasado de minuto anterior: nunca fecha o candle mais novo em formação
                    pass
                elif is_newer_minute:
                    active.close_time = active.open_time + timedelta(minutes=1)
                    active.is_closed = True
                    closed_candle = active
                    self._current_minute_tags[symbol] = min_tag
                    self._active_1m_candles[symbol] = Candle(
                        timeframe=1,
                        open_time=bar_open_time,
                        close_time=ts,
                        open=tk.last,
                        high=tk.last,
                        low=tk.last,
                        close=tk.last,
                        volume=float(tk.volume),
                        trades_count=1,
                        buy_volume=buy_qty,
                        sell_volume=sell_qty,
                        is_closed=False,
                    )
                else:
                    active.high = max(active.high, tk.last)
                    active.low = min(active.low, tk.last)
                    active.close = tk.last
                    active.close_time = ts
                    active.volume += float(tk.volume)
                    active.buy_volume += buy_qty
                    active.sell_volume += sell_qty
                    active.trades_count += 1

        if closed_candle is not None:
            self._dispatch_closed_candle(symbol, closed_candle)

    def _poll_book(self, symbol: str) -> None:
        if not self.on_book_callback or symbol != self.primary_symbol:
            return
        book = self.provider.get_book_snapshot(symbol, depth=10)
        if book is None:
            return
        sig = (
            tuple((lv.price, lv.quantity) for lv in book.bids[:5]),
            tuple((lv.price, lv.quantity) for lv in book.asks[:5]),
        )
        if self._last_book_signature.get(symbol) == sig:
            return
        self._last_book_signature[symbol] = sig
        self.health.is_book_available = True
        try:
            self.on_book_callback(book)
        except Exception as exc:
            logger.warning("Erro em on_book_callback(%s): %s", symbol, exc)

    def _poll_sp500(self, now: datetime) -> None:
        if not self.on_sp500_callback or not self._sp500_symbol:
            return
        snap = self.provider.get_quote_snapshot(self._sp500_symbol)
        if snap is None or snap.last is None or snap.last <= 0.0:
            return
        ts = snap.last_update or now
        if self._last_sp500_price == snap.last and self._last_sp500_time == ts:
            return
        self._last_sp500_price = snap.last
        self._last_sp500_time = ts
        try:
            self.on_sp500_callback(snap.last, ts, snap.resolved_symbol)
        except Exception as exc:
            logger.warning("Erro em on_sp500_callback(%s): %s", snap.resolved_symbol, exc)

    def poll_once(self, now: Optional[datetime] = None) -> int:
        """Executa um ciclo completo de saúde, ticks, book, S&P 500 e fechamento de minuto."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        ok, reason = self.provider.check_health()
        if not ok:
            self.health.connected = False
            self.health.status = FeedConnectionStatus.RECONNECTING
            self.health.error_message = reason
            with self._lock:
                symbols = list(self._subscribed_symbols)
            if self.provider.reconnect_with_backoff(symbols):
                self.health.connected = True
                self.health.status = FeedConnectionStatus.CONNECTED
                self.health.error_message = ""
                self.health.last_received_time = ref_now
            return 0

        self.health.connected = True
        self.health.status = FeedConnectionStatus.CONNECTED
        self.health.last_received_time = ref_now

        with self._lock:
            symbols = list(self._subscribed_symbols)

        processed = 0
        for sym in symbols:
            processed += self._poll_symbol_ticks(sym, ref_now)
            snap = self.provider.get_quote_snapshot(sym)
            acc = self._session_acc.get(sym)
            if snap is not None and acc is not None:
                self._update_primary_quote_fields(sym, snap, acc)
            self._poll_book(sym)

        self._poll_sp500(ref_now)
        self.flush_stale_minutes(ref_now)
        return processed

    def flush_stale_minutes(self, now: Optional[datetime] = None) -> List[Tuple[str, Candle]]:
        """
        Fecha barras de `1m` somente quando o relógio local ultrapassou o fechamento real
        (`open_time + 1m + stale_flush_grace_seconds`).

        Impede fechamento prematuro de micro-candles quando o relógio do Windows está
        atrasado ou adiantado alguns segundos em relação ao servidor MT5 (clock skew).
        """
        ref = ensure_brt(now or datetime.now(TZ_BRASILIA))
        grace = timedelta(minutes=1, seconds=self.stale_flush_grace_seconds)
        closed_list: List[Tuple[str, Candle]] = []

        with self._lock:
            for sym in list(self._current_minute_tags.keys()):
                active = self._active_1m_candles.get(sym)
                if active is not None and ref >= (active.open_time + grace):
                    self._active_1m_candles.pop(sym, None)
                    self._current_minute_tags.pop(sym, None)
                    active.close_time = active.open_time + timedelta(minutes=1)
                    active.is_closed = True
                    closed_list.append((sym, active))

        for sym, candle in closed_list:
            self._dispatch_closed_candle(sym, candle)
        return closed_list

    def _flush_all_candles(self) -> None:
        with self._lock:
            items = list(self._active_1m_candles.items())
            self._active_1m_candles.clear()
            self._current_minute_tags.clear()
        for sym, candle in items:
            candle.is_closed = True
            self._dispatch_closed_candle(sym, candle)

    def _dispatch_closed_candle(self, ticker: str, candle: Candle) -> None:
        if candle.timeframe == 1:
            with self._lock:
                prev_open = self._last_dispatched_m1_open.get(ticker)
                if prev_open is not None and candle.open_time <= prev_open:
                    return
                self._last_dispatched_m1_open[ticker] = candle.open_time
        if self.on_symbol_candle_callback:
            try:
                self.on_symbol_candle_callback(ticker, candle)
            except Exception as exc:
                logger.warning("Erro em on_symbol_candle_callback(%s): %s", ticker, exc)
        if self.on_candle_callback and (self.primary_symbol is None or ticker == self.primary_symbol):
            try:
                self.on_candle_callback(candle)
            except Exception as exc:
                logger.warning("Erro em on_candle_callback(%s): %s", ticker, exc)

    def _start_poller(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="MT5MarketFeedPoller",
            daemon=True,
        )
        self._poll_thread.start()

    def _poll_loop(self) -> None:
        while self._running and not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.error("Erro no loop de polling MT5: %s", exc)
            self._stop_event.wait(self.poll_interval_seconds)
