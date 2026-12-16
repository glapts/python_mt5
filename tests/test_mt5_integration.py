"""
tests/test_mt5_integration.py
========================================================================================
Testes unitários e de integração determinísticos da camada MetaTrader 5:
  - `feeds.mt5_provider` (`MT5Config`, `MT5Provider`, fuso horário, flags, candles,
    VWAP Diária com fallback M1, Ajuste Anterior e Book L2/L1)
  - `feeds.mt5_feed` (`MT5MarketFeed`, bootstrap sem reemissão, deduplicação por
    `time_msc`, agregação de candles 1m com `buy_volume`/`sell_volume`/`delta`,
    snapshot de sessão, S&P 500 e reconexão automática)
  - `core.harness.scalper_mt5_bridge` (`ScalperMT5Bridge` + `DataQualityFilter`)
  - `run_orchestrator.poll_mt5_feed` e `run_scalper_glaucio_mt5.connect_mt5`

Executa 100% offline usando `_FakeMT5Client` compatível com arrays estruturados NumPy.
========================================================================================
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from core.agents.basket_agent import BasketAgent
from core.agents.macro_agent import MacroAgent
from core.contract import TZ_BRASILIA
from core.harness.data_quality_filter import (
    AssetQualityProfile,
    DataQualityConfig,
    DataQualityFilter,
)
from core.harness.scalper_mt5_bridge import ScalperMT5Bridge
from core.models import AggressorSide, Candle
from feeds.base_feed import FeedConnectionStatus
from feeds.mt5_feed import MT5MarketFeed
from feeds.mt5_provider import (
    DEFAULT_TICK_FLAG_BUY,
    DEFAULT_TICK_FLAG_LAST,
    DEFAULT_TICK_FLAG_SELL,
    DEFAULT_TICK_FLAG_VOLUME,
    MT5Config,
    MT5Provider,
    classify_tick_aggressor,
    load_dotenv_file,
)
from run_orchestrator import poll_mt5_feed
from run_scalper_glaucio_mt5 import connect_mt5

TICK_DTYPE = np.dtype(
    [
        ("time", "<i8"),
        ("bid", "<f8"),
        ("ask", "<f8"),
        ("last", "<f8"),
        ("volume", "<u8"),
        ("time_msc", "<i8"),
        ("flags", "<u4"),
        ("volume_real", "<f8"),
    ]
)

RATE_DTYPE = np.dtype(
    [
        ("time", "<i8"),
        ("open", "<f8"),
        ("high", "<f8"),
        ("low", "<f8"),
        ("close", "<f8"),
        ("tick_volume", "<u8"),
        ("spread", "<i4"),
        ("real_volume", "<u8"),
    ]
)


def _wall_epoch_ms(year: int, month: int, day: int, hour: int, minute: int, second: int = 0, ms: int = 0) -> int:
    """Epoch em ms representando horário de parede do servidor MT5 (como UTC)."""
    dt = datetime(year, month, day, hour, minute, second, ms * 1000, tzinfo=timezone.utc)
    return int(round(dt.timestamp() * 1000))


def _make_tick(
    ts_msc: int,
    last: float,
    vol: float,
    flags: int,
    bid: float = 0.0,
    ask: float = 0.0,
    use_real_volume: bool = True,
):
    sec = ts_msc // 1000
    b = bid if bid > 0 else last - 5.0
    a = ask if ask > 0 else last + 5.0
    int_vol = 0 if use_real_volume else int(vol)
    real_vol = float(vol) if use_real_volume else 0.0
    return (sec, b, a, last, int_vol, ts_msc, flags, real_vol)


class _FakeMT5Client:
    """Simula a interface da biblioteca oficial `MetaTrader5`."""

    COPY_TICKS_ALL = 0xFFFFFFFF
    COPY_TICKS_INFO = 1
    COPY_TICKS_TRADE = 2

    TICK_FLAG_BID = 0x02
    TICK_FLAG_ASK = 0x04
    TICK_FLAG_LAST = 0x08
    TICK_FLAG_VOLUME = 0x10
    TICK_FLAG_BUY = 0x20
    TICK_FLAG_SELL = 0x40

    BOOK_TYPE_SELL = 1
    BOOK_TYPE_BUY = 2
    BOOK_TYPE_SELL_MARKET = 3
    BOOK_TYPE_BUY_MARKET = 4

    TIMEFRAME_M1 = 1
    TIMEFRAME_M2 = 2
    TIMEFRAME_M5 = 5
    TIMEFRAME_M10 = 10
    TIMEFRAME_M15 = 15
    TIMEFRAME_M30 = 30
    TIMEFRAME_H1 = 16385
    TIMEFRAME_H4 = 16388
    TIMEFRAME_D1 = 16408

    def __init__(self, fail_init: bool = False):
        self.fail_init = fail_init
        self.initialized = False
        self.broker_connected = True
        self.init_calls = 0
        self.shutdown_calls = 0
        self.symbols: dict[str, SimpleNamespace] = {}
        self.latest_ticks: dict[str, SimpleNamespace] = {}
        self.tick_streams: dict[str, list[tuple]] = {}
        self.rates: dict[tuple[str, int], list[tuple]] = {}
        self.books: dict[str, list[SimpleNamespace]] = {}
        self.book_subscribed: set[str] = set()
        self.book_released: list[str] = []
        self._last_err = (0, "Success")

    def add_symbol(
        self,
        name: str,
        last: float,
        bid: float,
        ask: float,
        prev_close: float = 0.0,
        settlement: float = 0.0,
        session_volume: float = 1000.0,
        open_price: float = 0.0,
        high_price: float = 0.0,
        low_price: float = 0.0,
        visible: bool = False,
        time_msc: int | None = None,
    ) -> None:
        t_msc = time_msc or _wall_epoch_ms(2026, 12, 10, 10, 5, 0)
        self.symbols[name] = SimpleNamespace(
            name=name,
            visible=visible,
            last=last,
            bid=bid,
            ask=ask,
            session_open=open_price or last,
            session_high=high_price or last,
            session_low=low_price or last,
            session_close=prev_close,
            session_price_settlement=settlement,
            session_interest=50000.0,
            session_volume=session_volume,
            session_deals=250,
            session_buy_orders_volume=120.0,
            session_sell_orders_volume=95.0,
            time=t_msc // 1000,
        )
        self.latest_ticks[name] = SimpleNamespace(
            time=t_msc // 1000,
            time_msc=t_msc,
            last=last,
            bid=bid,
            ask=ask,
            volume=5,
            volume_real=5.0,
            flags=DEFAULT_TICK_FLAG_LAST | DEFAULT_TICK_FLAG_VOLUME | DEFAULT_TICK_FLAG_BUY,
        )

    def initialize(self, path: str | None = None, **kwargs) -> bool:
        self.init_calls += 1
        self.last_init_args = (path, kwargs)
        if self.fail_init:
            self._last_err = (-10003, "IPC initialize failed")
            return False
        self.initialized = True
        return True

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.initialized = False

    def last_error(self):
        return self._last_err

    def version(self):
        return (500, 4800, "10 Dec 2026")

    def terminal_info(self):
        if not self.initialized:
            return None
        return SimpleNamespace(
            name="MetaTrader 5",
            company="Corretora B3",
            path=r"C:\Program Files\MetaTrader 5",
            connected=self.broker_connected,
            trade_allowed=True,
        )

    def account_info(self):
        if not self.initialized:
            return None
        return SimpleNamespace(
            login=123456,
            server="B3-Demo",
            company="Corretora B3",
            currency="BRL",
            trade_mode=0,
        )

    def symbol_info(self, symbol: str):
        return self.symbols.get(symbol)

    def symbol_select(self, symbol: str, enable: bool) -> bool:
        info = self.symbols.get(symbol)
        if info is None:
            return False
        info.visible = enable
        return True

    def symbol_info_tick(self, symbol: str):
        return self.latest_ticks.get(symbol)

    def copy_ticks_from(self, symbol: str, date_from: datetime, count: int, flags: int):
        # Simula truncamento conservador para segundos inteiros para testar deduplicação de borda
        from_sec_ms = int(date_from.timestamp()) * 1000
        rows = [r for r in self.tick_streams.get(symbol, []) if r[5] >= from_sec_ms][:count]
        return np.array(rows, dtype=TICK_DTYPE)

    def copy_ticks_range(self, symbol: str, date_from: datetime, date_to: datetime, flags: int):
        start_ms = int(round(date_from.timestamp() * 1000))
        end_ms = int(round(date_to.timestamp() * 1000))
        rows = [r for r in self.tick_streams.get(symbol, []) if start_ms <= r[5] <= end_ms]
        return np.array(rows, dtype=TICK_DTYPE)

    def copy_rates_from_pos(self, symbol: str, timeframe: int, start_pos: int, count: int):
        all_rows = self.rates.get((symbol, timeframe), [])
        if not all_rows:
            return np.array([], dtype=RATE_DTYPE)
        end = len(all_rows) - start_pos
        if end <= 0:
            return np.array([], dtype=RATE_DTYPE)
        start = max(0, end - count)
        return np.array(all_rows[start:end], dtype=RATE_DTYPE)

    def copy_rates_range(self, symbol: str, timeframe: int, date_from: datetime, date_to: datetime):
        start_s = int(date_from.timestamp())
        end_s = int(date_to.timestamp())
        rows = [r for r in self.rates.get((symbol, timeframe), []) if start_s <= r[0] <= end_s]
        return np.array(rows, dtype=RATE_DTYPE)

    def market_book_add(self, symbol: str) -> bool:
        if symbol not in self.symbols:
            return False
        self.book_subscribed.add(symbol)
        return True

    def market_book_get(self, symbol: str):
        return tuple(self.books.get(symbol, []))

    def market_book_release(self, symbol: str) -> bool:
        self.book_subscribed.discard(symbol)
        self.book_released.append(symbol)
        return True


class TestMT5Provider(unittest.TestCase):
    def test_classify_tick_aggressor(self):
        self.assertEqual(classify_tick_aggressor(DEFAULT_TICK_FLAG_BUY), AggressorSide.BUY)
        self.assertEqual(classify_tick_aggressor(DEFAULT_TICK_FLAG_SELL), AggressorSide.SELL)
        self.assertEqual(classify_tick_aggressor(DEFAULT_TICK_FLAG_BUY | DEFAULT_TICK_FLAG_SELL), AggressorSide.UNDEFINED)
        self.assertEqual(classify_tick_aggressor(DEFAULT_TICK_FLAG_LAST), AggressorSide.UNDEFINED)

    def test_timezone_roundtrip_brt_and_offset(self):
        dt_brt = datetime(2026, 12, 10, 10, 30, 15, 250000, tzinfo=TZ_BRASILIA)
        p_brt = MT5Provider(config=MT5Config(server_offset_from_brt_hours=0.0), client=_FakeMT5Client())
        mt5_dt = p_brt.brt_to_mt5_datetime(dt_brt)
        self.assertEqual((mt5_dt.hour, mt5_dt.minute, mt5_dt.second), (10, 30, 15))
        recovered = p_brt.mt5_timestamp_to_brt(0.0, int(round(mt5_dt.timestamp() * 1000)))
        self.assertEqual(recovered, dt_brt)

        p_utc = MT5Provider(config=MT5Config(server_offset_from_brt_hours=3.0), client=_FakeMT5Client())
        mt5_dt_utc = p_utc.brt_to_mt5_datetime(dt_brt)
        self.assertEqual((mt5_dt_utc.hour, mt5_dt_utc.minute), (13, 30))
        self.assertEqual(p_utc.mt5_timestamp_to_brt(mt5_dt_utc.timestamp()), dt_brt)

    def test_dotenv_loading_respects_existing_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "DEFAULT_SYMBOL=WIN$N\nMT5_POLL_INTERVAL_MS=80 # comentário\nMT5_PRIOR_AJUSTE='171250.5'\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"MT5_POLL_INTERVAL_MS": "200"}, clear=True):
                load_dotenv_file(env_file)
                cfg = MT5Config.from_env(env_path=env_file, auto_detect_terminal=False)
                self.assertEqual(cfg.default_symbol, "WIN$N")
                self.assertEqual(cfg.poll_interval_ms, 200)
                self.assertEqual(cfg.prior_ajuste, 171250.5)

    def test_symbol_fallback_and_quotes(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WIN$N", last=170500.0, bid=170495.0, ask=170505.0, prev_close=170000.0, session_volume=42000.0)
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=fake)
        self.assertTrue(provider.connect())

        resolved = provider.ensure_symbol("WIN")
        self.assertEqual(resolved, "WIN$N")
        self.assertTrue(fake.symbols["WIN$N"].visible)

        snap = provider.get_quote_snapshot("WIN")
        self.assertIsNotNone(snap)
        self.assertEqual(provider.GetLastPrice("WIN"), 170500.0)
        self.assertEqual(provider.GetBid("WIN"), 170495.0)
        self.assertEqual(provider.GetAsk("WIN"), 170505.0)
        self.assertEqual(provider.GetVolume("WIN"), 42000.0)
        self.assertAlmostEqual(snap.change_pct, (500.0 / 170000.0) * 100.0, places=6)

    def test_candles_multi_timeframe_and_real_volume_priority(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=171000.0, bid=170995.0, ask=171005.0)
        for tf_min, tf_const in (
            (1, fake.TIMEFRAME_M1),
            (2, fake.TIMEFRAME_M2),
            (5, fake.TIMEFRAME_M5),
            (60, fake.TIMEFRAME_H1),
            (240, fake.TIMEFRAME_H4),
        ):
            t0 = _wall_epoch_ms(2026, 12, 10, 9, 0) // 1000
            t1 = t0 + tf_min * 60
            fake.rates[("WINZ26", tf_const)] = [
                (t0, 170000.0, 170200.0, 169950.0, 170150.0, 45, 5, 3500),
                (t1, 170150.0, 170300.0, 170100.0, 170250.0, 12, 5, 900),
            ]
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=fake)
        provider.connect()

        for tf_min in (1, 2, 5, 60, 240):
            closed_bars = provider.get_candles("WINZ26", timeframe_minutes=tf_min, count=5, include_forming=False)
            self.assertEqual(len(closed_bars), 1)
            self.assertEqual(closed_bars[0].timeframe, tf_min)
            self.assertEqual(closed_bars[0].volume, 3500.0)
            self.assertTrue(closed_bars[0].is_closed)

            all_bars = provider.get_candles("WINZ26", timeframe_minutes=tf_min, count=5, include_forming=True)
            self.assertEqual(len(all_bars), 2)
            self.assertFalse(all_bars[-1].is_closed)

    def test_daily_vwap_ticks_and_m1_fallback(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=170200.0, bid=170195.0, ask=170205.0)
        fake.tick_streams["WINZ26"] = [
            _make_tick(_wall_epoch_ms(2026, 12, 10, 9, 5, 0), 170000.0, 10.0, DEFAULT_TICK_FLAG_BUY),
            _make_tick(_wall_epoch_ms(2026, 12, 10, 9, 6, 0), 170300.0, 30.0, DEFAULT_TICK_FLAG_SELL),
        ]
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=fake)
        provider.connect()

        ref = datetime(2026, 12, 10, 10, 0, tzinfo=TZ_BRASILIA)
        res = provider.get_daily_vwap("WINZ26", now=ref)
        self.assertEqual(res.source, "MT5_TICKS")
        self.assertAlmostEqual(res.value, (170000.0 * 10 + 170300.0 * 30) / 40.0, places=4)

        # Sem ticks: ativa fallback via candles M1 (preço típico)
        fake.tick_streams["WINZ26"] = []
        t0 = _wall_epoch_ms(2026, 12, 10, 9, 5) // 1000
        fake.rates[("WINZ26", fake.TIMEFRAME_M1)] = [
            (t0, 170000.0, 170300.0, 169700.0, 170000.0, 50, 5, 100),  # tp = 170000
            (t0 + 60, 170000.0, 170600.0, 170000.0, 170300.0, 50, 5, 300),  # tp = 170300
        ]
        fb = provider.get_daily_vwap("WINZ26", now=ref)
        self.assertEqual(fb.source, "MT5_M1_FALLBACK")
        self.assertAlmostEqual(fb.value, (170000.0 * 100 + 170300.0 * 300) / 400.0, places=4)

    def test_prior_settlement_precedence(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=170500.0, bid=170495.0, ask=170505.0, prev_close=170100.0, settlement=170220.0)
        d1_t = _wall_epoch_ms(2026, 12, 9, 9, 0) // 1000
        fake.rates[("WINZ26", fake.TIMEFRAME_D1)] = [
            (d1_t, 169500.0, 170400.0, 169400.0, 170050.0, 100, 5, 900000),
            (d1_t + 86400, 170100.0, 170600.0, 170000.0, 170500.0, 50, 5, 300000),
        ]

        p_manual = MT5Provider(config=MT5Config(default_symbol="WINZ26", prior_ajuste=170333.0), client=fake)
        p_manual.connect()
        r1 = p_manual.get_prior_settlement("WINZ26")
        self.assertEqual((r1.value, r1.source), (170333.0, "MANUAL"))

        p_auto = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=fake)
        p_auto.connect()
        r2 = p_auto.get_prior_settlement("WINZ26")
        self.assertEqual((r2.value, r2.source), (170220.0, "MT5_SETTLEMENT"))

        fake.symbols["WINZ26"].session_price_settlement = 0.0
        r3 = p_auto.get_prior_settlement("WINZ26")
        self.assertEqual((r3.value, r3.source), (170100.0, "MT5_SESSION_CLOSE"))

        fake.symbols["WINZ26"].session_close = 0.0
        r4 = p_auto.get_prior_settlement("WINZ26")
        self.assertEqual((r4.value, r4.source), (170050.0, "MT5_D1_CLOSE"))

    def test_book_l2_sorting_and_l1_fallback(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=170500.0, bid=170495.0, ask=170505.0)
        fake.books["WINZ26"] = [
            SimpleNamespace(type=fake.BOOK_TYPE_BUY, price=170490.0, volume=20, volume_real=20.0),
            SimpleNamespace(type=fake.BOOK_TYPE_BUY, price=170495.0, volume=50, volume_real=50.0),
            SimpleNamespace(type=fake.BOOK_TYPE_SELL, price=170510.0, volume=40, volume_real=40.0),
            SimpleNamespace(type=fake.BOOK_TYPE_SELL, price=170505.0, volume=15, volume_real=15.0),
        ]
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=fake)
        provider.connect()
        book = provider.get_book_snapshot("WINZ26", depth=5)
        self.assertIsNotNone(book)
        self.assertEqual((book.best_bid, book.best_ask, book.spread), (170495.0, 170505.0, 10.0))

        fake.books["WINZ26"] = []
        book_l1 = provider.get_book_snapshot("WINZ26", depth=5)
        self.assertIsNotNone(book_l1)
        self.assertEqual((book_l1.best_bid, book_l1.best_ask), (170495.0, 170505.0))

        provider.disconnect()
        self.assertIn("WINZ26", fake.book_released)


class TestMT5MarketFeedAndIntegrations(unittest.TestCase):
    def test_same_ms_deduplication_candle_delta_and_snapshot(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=170100.0, bid=170095.0, ask=170105.0, settlement=169900.0)
        t_ms_1 = _wall_epoch_ms(2026, 12, 10, 9, 5, 10, 250)
        t_ms_2 = _wall_epoch_ms(2026, 12, 10, 9, 6, 1, 100)
        # Dois negócios idênticos no mesmo milissegundo + pré-abertura às 09:01 ignorada
        fake.tick_streams["WINZ26"] = [
            _make_tick(_wall_epoch_ms(2026, 12, 10, 9, 1, 0), 169950.0, 50.0, DEFAULT_TICK_FLAG_BUY),
            _make_tick(t_ms_1, 170100.0, 25.0, DEFAULT_TICK_FLAG_BUY),
            _make_tick(t_ms_1, 170100.0, 25.0, DEFAULT_TICK_FLAG_BUY),
        ]

        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26", enable_book=False), client=fake)
        feed = MT5MarketFeed(
            provider=provider,
            enable_polling=False,
            bootstrap_session=False,
            enable_book=False,
        )
        trades = []
        candles: list[Candle] = []
        feed.set_callbacks(on_trade=trades.append, on_candle=candles.append)
        self.assertTrue(feed.connect())
        self.assertTrue(feed.subscribe_symbol("WINZ26"))

        now_1 = datetime(2026, 12, 10, 9, 5, 12, tzinfo=TZ_BRASILIA)
        feed.poll_once(now=now_1)
        # Re-polling não deve duplicar os dois trades de t_ms_1
        feed.poll_once(now=now_1)
        self.assertEqual(len(trades), 2)
        self.assertEqual(sum(t.quantity for t in trades), 50)

        # Novo 3º negócio idêntico no mesmo ms + negócio de venda no minuto seguinte (fecha barra 09:05)
        fake.tick_streams["WINZ26"].append(_make_tick(t_ms_1, 170100.0, 25.0, DEFAULT_TICK_FLAG_BUY))
        fake.tick_streams["WINZ26"].append(_make_tick(t_ms_2, 170080.0, 40.0, DEFAULT_TICK_FLAG_SELL))
        feed.poll_once(now=datetime(2026, 12, 10, 9, 6, 2, tzinfo=TZ_BRASILIA))

        self.assertEqual(len(trades), 4)
        self.assertEqual(len(candles), 1)
        c0 = candles[0]
        self.assertTrue(c0.is_closed)
        self.assertEqual(c0.open_time.minute, 5)
        self.assertEqual(c0.buy_volume, 75.0)
        self.assertEqual(c0.sell_volume, 0.0)
        self.assertEqual(c0.delta, 75.0)

        snap = feed.build_session_snapshot("WINZ26", now=datetime(2026, 12, 10, 9, 6, 2, tzinfo=TZ_BRASILIA))
        self.assertIsNotNone(snap)
        self.assertEqual(snap.aja, 169900.0)
        self.assertEqual(snap.agrvolc, 125.0)  # inclui 50 cts da sessão às 09:01
        self.assertEqual(snap.agrvolv, 40.0)
        self.assertEqual(snap.agrsaldo, 85.0)
        self.assertIsNotNone(snap.med)

    def test_clock_skew_does_not_flush_phantom_m1_micro_candles(self):
        """
        Regressão crítica: quando o relógio do Windows está ~2s atrás (ou até 5s à frente)
        do servidor MT5, `flush_stale_minutes()` NÃO pode fechar prematuramente o novo candle
        M1 recém-aberto e gerar múltiplos micro-candles duplicados na virada do minuto.
        """
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=163750.0, bid=163745.0, ask=163755.0)
        fake.tick_streams["WINZ26"] = [
            _make_tick(_wall_epoch_ms(2026, 12, 14, 14, 30, 10, 0), 163900.0, 20.0, DEFAULT_TICK_FLAG_SELL),
            _make_tick(_wall_epoch_ms(2026, 12, 14, 14, 30, 59, 999), 163750.0, 15.0, DEFAULT_TICK_FLAG_SELL),
        ]

        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26", enable_book=False), client=fake)
        feed = MT5MarketFeed(
            provider=provider,
            enable_polling=False,
            bootstrap_session=False,
            enable_book=False,
            stale_flush_grace_seconds=5.0,
        )
        candles: list[Candle] = []
        feed.set_callbacks(on_candle=candles.append)
        self.assertTrue(feed.connect())
        self.assertTrue(feed.subscribe_symbol("WINZ26"))

        # PC clock 2.1s atrás do servidor MT5
        feed.poll_once(now=datetime(2026, 12, 14, 14, 30, 57, 800000, tzinfo=TZ_BRASILIA))
        self.assertEqual(len(candles), 0)

        # Ticks do minuto 14:31 chegam enquanto PC ainda marca 14:30:57.9 .. 14:30:59.5
        fake.tick_streams["WINZ26"].append(_make_tick(_wall_epoch_ms(2026, 12, 14, 14, 31, 0, 18), 163745.0, 10.0, DEFAULT_TICK_FLAG_SELL))
        feed.poll_once(now=datetime(2026, 12, 14, 14, 30, 57, 900000, tzinfo=TZ_BRASILIA))

        fake.tick_streams["WINZ26"].append(_make_tick(_wall_epoch_ms(2026, 12, 14, 14, 31, 0, 800), 163765.0, 12.0, DEFAULT_TICK_FLAG_BUY))
        feed.poll_once(now=datetime(2026, 12, 14, 14, 30, 58, 700000, tzinfo=TZ_BRASILIA))

        fake.tick_streams["WINZ26"].append(_make_tick(_wall_epoch_ms(2026, 12, 14, 14, 31, 1, 500), 163780.0, 8.0, DEFAULT_TICK_FLAG_BUY))
        feed.poll_once(now=datetime(2026, 12, 14, 14, 30, 59, 400000, tzinfo=TZ_BRASILIA))

        # Deve ter fechado EXCLUSIVAMENTE o candle real 14:30->14:31 (zero micro-candles de 14:31!)
        self.assertEqual(len(candles), 1)
        self.assertEqual(candles[0].open_time, datetime(2026, 12, 14, 14, 30, 0, tzinfo=TZ_BRASILIA))
        self.assertEqual(candles[0].close_time, datetime(2026, 12, 14, 14, 31, 0, tzinfo=TZ_BRASILIA))
        self.assertEqual(candles[0].volume, 35.0)

        # Clock skew oposto: PC adiantado em +3s (14:32:03) dentro da janela de graça (5s) NÃO fecha antes da hora
        feed.poll_once(now=datetime(2026, 12, 14, 14, 32, 3, tzinfo=TZ_BRASILIA))
        self.assertEqual(len(candles), 1)

        # Passado 14:31 + 1m + 5s (14:32:06) sem ticks de 14:32: flush legítimo fecha 14:31->14:32 uma única vez
        feed.poll_once(now=datetime(2026, 12, 14, 14, 32, 6, tzinfo=TZ_BRASILIA))
        self.assertEqual(len(candles), 2)
        self.assertEqual(candles[1].open_time, datetime(2026, 12, 14, 14, 31, 0, tzinfo=TZ_BRASILIA))
        self.assertEqual(candles[1].close_time, datetime(2026, 12, 14, 14, 32, 0, tzinfo=TZ_BRASILIA))
        self.assertEqual(candles[1].volume, 30.0)

        # Tick tardio de 14:31 após despacho não pode reemitir 14:31->14:32
        fake.tick_streams["WINZ26"].append(_make_tick(_wall_epoch_ms(2026, 12, 14, 14, 31, 59, 900), 163800.0, 5.0, DEFAULT_TICK_FLAG_BUY))
        feed.poll_once(now=datetime(2026, 12, 14, 14, 32, 8, tzinfo=TZ_BRASILIA))
        self.assertEqual(len(candles), 2)

    def test_pre_open_trade_callback_keeps_vwap_synced_without_double_counting(self):
        """
        Regressão: iniciando antes das 09:00 com `ignore_pre_open_trades=True` e corte `09:03`,
        negócios entre `09:00:00` e `09:02:59` devem alimentar `on_pre_open_trade_callback`
        (para sincronizar `VwapIntradayTracker` com a VWAP oficial), sem disparar `on_trade`
        ou candles M1 antes das `09:03` e sem duplicar ticks a partir das `09:03`.
        """
        from core.smc.vwap_intraday_tracker import VwapIntradayTracker

        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=164000.0, bid=163995.0, ask=164005.0)
        fake.tick_streams["WINZ26"] = [
            # Antes da abertura oficial 09:00 -> ignorado no callback pré-abertura
            _make_tick(_wall_epoch_ms(2026, 12, 15, 8, 59, 50), 163000.0, 100.0, DEFAULT_TICK_FLAG_BUY),
            # Entre 09:00 e 09:03 -> entra na VWAP via pre_open callback, mas não entra em on_trade/candles
            _make_tick(_wall_epoch_ms(2026, 12, 15, 9, 0, 15), 164000.0, 100.0, DEFAULT_TICK_FLAG_BUY),
            _make_tick(_wall_epoch_ms(2026, 12, 15, 9, 1, 30), 164200.0, 100.0, DEFAULT_TICK_FLAG_BUY),
            # A partir das 09:03 -> entra apenas em on_trade (não chama pre_open callback)
            _make_tick(_wall_epoch_ms(2026, 12, 15, 9, 3, 5), 164400.0, 200.0, DEFAULT_TICK_FLAG_SELL),
        ]

        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26", enable_book=False), client=fake)
        feed = MT5MarketFeed(
            provider=provider,
            market_open_time=dt_time(9, 3),
            ignore_pre_open_trades=True,
            enable_polling=False,
            bootstrap_session=False,
            enable_book=False,
        )
        tracker = VwapIntradayTracker()
        pre_open_calls: list[tuple[float, float]] = []
        regular_trades = []

        def on_pre_open(px: float, vol: float, ts: datetime) -> None:
            pre_open_calls.append((px, vol))
            tracker.update_sample(px, vol, ts, source="MT5_TICKS")

        def on_trade(tr) -> None:
            regular_trades.append(tr)
            tracker.update_sample(tr.price, float(tr.quantity), tr.timestamp, source="MT5_TICKS")

        feed.set_callbacks(on_trade=on_trade)
        feed.set_pre_open_trade_callback(on_pre_open)
        self.assertTrue(feed.connect())
        self.assertTrue(feed.subscribe_symbol("WINZ26"))

        feed.poll_once(now=datetime(2026, 12, 15, 9, 3, 10, tzinfo=TZ_BRASILIA))

        # Exatamente os 2 negócios de 09:00-09:02 no callback pré-abertura e 1 negócio >=09:03 em on_trade
        self.assertEqual(pre_open_calls, [(164000.0, 100.0), (164200.0, 100.0)])
        self.assertEqual(len(regular_trades), 1)
        self.assertEqual(tracker.samples_count, 3)
        # VWAP ponderada esperada: (164000*100 + 164200*100 + 164400*200) / 400 = 164250.0
        self.assertAlmostEqual(tracker.vwap or 0.0, 164250.0, places=4)

    def test_reconnect_and_sp500_callback(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WINZ26", last=170500.0, bid=170495.0, ask=170505.0)
        fake.add_symbol("WSPZ26", last=6120.5, bid=6120.25, ask=6120.75)
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26", enable_book=False), client=fake)
        feed = MT5MarketFeed(provider=provider, enable_polling=False, bootstrap_session=False, enable_book=False)

        sp_events = []
        feed.set_sp500_symbol("WSPZ26")
        feed.set_sp500_callback(lambda price, ts, sym: sp_events.append((price, sym)))
        feed.connect()
        feed.subscribe_symbol("WINZ26")
        feed.poll_once(now=datetime(2026, 12, 10, 10, 5, tzinfo=TZ_BRASILIA))
        self.assertEqual(sp_events, [(6120.5, "WSPZ26")])

        fake.broker_connected = False
        with patch.object(provider, "reconnect_with_backoff", return_value=True) as mock_reconn:
            feed.poll_once(now=datetime(2026, 12, 10, 10, 5, 5, tzinfo=TZ_BRASILIA))
            mock_reconn.assert_called_once_with(["WINZ26"])
            self.assertEqual(feed.health.status, FeedConnectionStatus.CONNECTED)

    def test_scalper_mt5_bridge_approves_and_filters_by_spread(self):
        fake = _FakeMT5Client()
        t_base = datetime(2026, 12, 10, 9, 3, tzinfo=TZ_BRASILIA)
        fake.add_symbol(
            "WINZ26",
            last=170300.0,
            bid=170295.0,
            ask=170300.0,
            session_volume=5000.0,
            time_msc=_wall_epoch_ms(2026, 12, 10, 9, 6, 0),
        )
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26", enable_book=False), client=fake)
        feed = MT5MarketFeed(provider=provider, enable_polling=False, bootstrap_session=False, enable_book=False)
        feed.connect()
        feed.subscribe_symbol("WINZ26")

        qf = DataQualityFilter(
            DataQualityConfig(
                overrides={
                    "WINZ26": AssetQualityProfile(
                        max_spread=10.0,
                        min_candle_volume=100.0,
                        min_volatility=10.0,
                        max_volatility=500.0,
                    )
                }
            )
        )
        bridge = ScalperMT5Bridge(
            feed=feed,
            strategy_tickers=("WINZ26",),
            watch_tickers=("WINZ26",),
            quality_filter=qf,
            filter_trend=False,
            beep_on_signal=False,
            market_open_time=dt_time(9, 3),
        )

        # Sequência de 3 candles formando FVG de alta claro (low c3 > high c1 em 50 pts)
        bars = [
            Candle(1, t_base, t_base + timedelta(minutes=1), 170000.0, 170050.0, 169980.0, 170040.0, volume=500.0, is_closed=True),
            Candle(1, t_base + timedelta(minutes=1), t_base + timedelta(minutes=2), 170040.0, 170200.0, 170035.0, 170190.0, volume=800.0, is_closed=True),
            Candle(1, t_base + timedelta(minutes=2), t_base + timedelta(minutes=3), 170190.0, 170300.0, 170100.0, 170280.0, volume=600.0, is_closed=True),
        ]
        results = []
        for bar in bars:
            results.extend(bridge.on_symbol_candle_closed("WINZ26", bar))
        self.assertGreaterEqual(len(results), 1)
        self.assertTrue(all(r.quality.approved for r in results))

        # Agora abre spread acima do limite e verifica rejeição
        fake.latest_ticks["WINZ26"].bid = 170250.0
        fake.latest_ticks["WINZ26"].ask = 170320.0
        fake.symbols["WINZ26"].bid = 170250.0
        fake.symbols["WINZ26"].ask = 170320.0
        fake.latest_ticks["WINZ26"].time_msc = _wall_epoch_ms(2026, 12, 10, 9, 8, 0)
        bar4 = Candle(1, t_base + timedelta(minutes=3), t_base + timedelta(minutes=4), 170280.0, 170450.0, 170275.0, 170430.0, volume=700.0, is_closed=True)
        bar5 = Candle(1, t_base + timedelta(minutes=4), t_base + timedelta(minutes=5), 170430.0, 170560.0, 170360.0, 170540.0, volume=700.0, is_closed=True)
        rej = []
        for bar in (bar4, bar5):
            rej.extend(bridge.on_symbol_candle_closed("WINZ26", bar))
        self.assertTrue(any(not r.quality.approved for r in rej))

    def test_orchestrator_poll_mt5_feed_and_connect_error(self):
        fake = _FakeMT5Client()
        fake.add_symbol("WIN$N", last=171500.0, bid=171495.0, ask=171505.0, prev_close=170000.0)
        fake.add_symbol("VALE3", last=62.6, bid=62.59, ask=62.61, prev_close=62.0)
        fake.add_symbol("PETR4", last=38.38, bid=38.37, ask=38.39, prev_close=38.0)
        fake.add_symbol("ITUB4", last=35.35, bid=35.34, ask=35.36, prev_close=35.0)
        fake.add_symbol("DI1F29", last=13.5, bid=13.49, ask=13.51, prev_close=13.5)
        fake.add_symbol("WSP$N", last=6150.0, bid=6149.5, ask=6150.5, prev_close=6100.0)
        fake.add_symbol("WDO$N", last=5450.0, bid=5449.5, ask=5450.5, prev_close=5500.0)
        provider = MT5Provider(config=MT5Config(default_symbol="WIN$N", enable_book=False), client=fake)
        provider.connect()

        basket = BasketAgent()
        macro = MacroAgent()
        ult = poll_mt5_feed(provider, basket, macro)
        self.assertEqual(ult, 171500.0)

        failing_provider = MT5Provider(config=MT5Config(), client=_FakeMT5Client(fail_init=True))
        with self.assertRaises(ConnectionError):
            connect_mt5(provider=failing_provider)


if __name__ == "__main__":
    unittest.main()
