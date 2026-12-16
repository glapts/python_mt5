"""
tests/test_vwap_smc_fase1.py
========================================================================================
Testes determinísticos unitários e de integração offline da Fase 1
(`SPEC_MT5_VWAP_SMC_FASE1.md`):
  - Feature flags e restrições invioláveis (`Fase1Config`)
  - VWAP Intraday + Desvio-Padrão ponderado por volume (`VwapIntradayTracker`)
  - Zonas HTF em tempo real (`HTFZoneService`: FVG 5M..60M + LiquidityPool)
  - Máquina de estados M1 espelhada (`VwapSmcEngine`: Pivôs/CHoCH/BoS, Recusa M1,
    TENDENCIA_VWAP vs RETORNO_VWAP, corredor de stop <60 / 60-150 / >150)
  - Shadow Simulator de Ordem Limite 2m (`ShadowLimitSimulator`)
  - Coletor Profit RTD Shadow (`InstitutionalPlayerWindow` + `ProfitRtdCollector` OFFLINE)
  - Fast-path `MT5OrderRouter.place_market_order()` (`DEMO_ONLY` + `PAPER_LIVE` + trava REAL)
  - Sessão completa `Fase1VwapSmcSession` + Telemetria CSV/JSONL + Relatório Pós-Pregão
========================================================================================
"""

from __future__ import annotations

import csv
import json
import logging
import math
import queue
import tempfile
import threading
import time
import unittest
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from core.contract import TZ_BRASILIA
from core.harness.fase1_runner import Fase1VwapSmcSession, check_win_expiry_warning
from core.harness.fase1_telemetry import (
    CSV_HEADERS,
    DEAL_ENTRY_OUT,
    DEAL_REASON_CLIENT,
    DEAL_REASON_SL,
    DEAL_REASON_TP,
    Fase1TelemetryLogger,
)
from core.models import AggressorSide, Candle, Trade
from core.smc.htf_zone_service import HTFZoneService
from core.smc.shadow_limit_simulator import ShadowLimitSimulator
from core.smc.vwap_intraday_tracker import VwapIntradayTracker
from core.smc.vwap_smc_config import Fase1Config
from core.smc.vwap_smc_engine import VwapSmcEngine
from feeds.mt5_order_router import (
    ACCOUNT_TRADE_MODE_DEMO,
    ACCOUNT_TRADE_MODE_REAL,
    MT5OrderRouter,
    ORDER_FILLING_FOK,
    ORDER_FILLING_IOC,
    ORDER_FILLING_RETURN,
    ORDER_TYPE_BUY,
    ORDER_TYPE_SELL,
    RouterConfig,
    RouterMode,
    SYMBOL_TRADE_EXEMODE_EXCHANGE,
    TRADE_ACTION_DEAL,
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_INVALID_FILL,
    TRADE_RETCODE_REQUOTE,
)
from feeds.mt5_provider import MT5Config, MT5Provider
from feeds.profit_rtd_collector import (
    InstitutionalPlayerWindow,
    ProfitRtdCollector,
    _rtd_com_worker_loop,
    sanitize_rtd_symbol,
)
from scripts.relatorio_fase1_pos_pregao import (
    analyze_phase1_records,
    load_records,
    render_markdown_report,
)


def _c1m(
    minute_offset: int,
    o: float,
    h: float,
    l: float,
    c: float,
    vol: float = 1000.0,
    base_dt: datetime | None = None,
    tf: int = 1,
    is_closed: bool = True,
) -> Candle:
    t0 = base_dt or datetime(2026, 12, 14, 10, 0, tzinfo=TZ_BRASILIA)
    ot = t0 + timedelta(minutes=minute_offset)
    ct = ot + timedelta(minutes=tf)
    return Candle(
        timeframe=tf,
        open_time=ot,
        close_time=ct,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=vol,
        trades_count=50,
        is_closed=is_closed,
    )


class _FakeMT5MarketClient:
    """Mock determinístico da API MetaTrader5 para testes de `place_market_order`."""

    TRADE_ACTION_DEAL = TRADE_ACTION_DEAL
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    ORDER_TYPE_BUY = ORDER_TYPE_BUY
    ORDER_TYPE_SELL = ORDER_TYPE_SELL
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_FILLING_RETURN = ORDER_FILLING_RETURN
    ORDER_TIME_DAY = 1
    ORDER_TIME_SPECIFIED = 2
    SYMBOL_TRADE_EXEMODE_EXCHANGE = SYMBOL_TRADE_EXEMODE_EXCHANGE
    ACCOUNT_TRADE_MODE_DEMO = ACCOUNT_TRADE_MODE_DEMO
    ACCOUNT_TRADE_MODE_REAL = ACCOUNT_TRADE_MODE_REAL
    TRADE_RETCODE_DONE = TRADE_RETCODE_DONE
    TRADE_RETCODE_PLACED = 10008
    COPY_TICKS_TRADE = 2
    COPY_TICKS_ALL = 0xFFFFFFFF

    def __init__(self, trade_mode: int = ACCOUNT_TRADE_MODE_DEMO, server: str = "Corretora-DEMO"):
        self.trade_mode = trade_mode
        self.server = server
        self.trade_allowed = True
        self.bid = 175000.0
        self.ask = 175005.0
        self.last = 175000.0
        self.time_msc = int(datetime(2026, 12, 14, 10, 30).timestamp() * 1000)
        self.order_check_calls = 0
        self.order_send_calls = 0
        self.last_request = None
        self.open_positions = []
        self.open_orders = []
        self.ticks_queue = []
        self.deals_history = []
        self.filling_mode_mask = 0
        self.send_plan = []  # lista opcional de funções/respostas por chamada de order_send
        self.sent_requests = []

    def initialize(self, *args, **kwargs):
        return True

    def shutdown(self):
        return True

    def last_error(self):
        return (1, "OK")

    def version(self):
        return (500, 4600, "2026")

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=self.trade_allowed, name="MT5", company="Test", path="")

    def account_info(self):
        return SimpleNamespace(
            login=12345,
            server=self.server,
            company="Test",
            currency="BRL",
            trade_mode=self.trade_mode,
            trade_allowed=True,
        )

    def symbol_select(self, symbol, enable=True):
        return True

    def symbol_info(self, symbol):
        return SimpleNamespace(
            visible=True,
            trade_tick_size=5.0,
            trade_tick_value=1.0,
            point=1.0,
            trade_stops_level=0,
            trade_exemode=SYMBOL_TRADE_EXEMODE_EXCHANGE,
            filling_mode=self.filling_mode_mask,
            bid=self.bid,
            ask=self.ask,
            last=self.last,
            session_open=175000.0,
            session_high=175500.0,
            session_low=174500.0,
            session_close=174900.0,
            session_price_settlement=174900.0,
            session_interest=0.0,
            session_volume=10000.0,
            session_deals=500,
            session_buy_orders_volume=100.0,
            session_sell_orders_volume=100.0,
            time=self.time_msc // 1000,
        )

    def symbol_info_tick(self, symbol):
        return SimpleNamespace(
            bid=self.bid,
            ask=self.ask,
            last=self.last,
            volume=10.0,
            volume_real=10.0,
            time=self.time_msc // 1000,
            time_msc=self.time_msc,
        )

    def orders_get(self, symbol=None):
        return list(self.open_orders)

    def positions_get(self, symbol=None):
        return list(self.open_positions)

    def history_deals_get(self, dt_from, dt_to):
        return list(self.deals_history)

    def copy_ticks_range(self, symbol, dt_from, dt_to, flags):
        return list(self.ticks_queue)

    def copy_rates_from_pos(self, symbol, tf, pos, count):
        return []

    def copy_rates_range(self, symbol, tf, dt_from, dt_to):
        return []

    def order_check(self, request):
        self.order_check_calls += 1
        return SimpleNamespace(retcode=0, comment="OK")

    def order_send(self, request):
        self.order_send_calls += 1
        req_copy = dict(request)
        self.last_request = req_copy
        self.sent_requests.append(req_copy)
        if self.send_plan:
            step = self.send_plan.pop(0)
            if callable(step):
                return step(req_copy)
            return step
        return SimpleNamespace(retcode=TRADE_RETCODE_DONE, order=777001, deal=777001, price=request["price"], comment="DONE")


class TestFase1Config(unittest.TestCase):
    def test_defaults_and_inviolable_phase1_flags(self):
        cfg = Fase1Config(enable_profit_veto=True, enable_profit_target_extender=True)
        self.assertFalse(cfg.enable_vwap_smc_fase1)
        # Inviolável na Fase 1 (Seção 3.2): sempre forçados para False
        self.assertFalse(cfg.enable_profit_veto)
        self.assertFalse(cfg.enable_profit_target_extender)
        self.assertEqual(cfg.target_pts, 175.0)
        self.assertEqual(cfg.max_stop_pts, 150.0)
        self.assertEqual(cfg.min_stop_pts, 60.0)
        self.assertEqual(cfg.stop_buffer_pts, 20.0)


class TestVwapIntradayTracker(unittest.TestCase):
    def test_incremental_west_matches_numpy_exact_on_win_scale(self):
        prices = np.array([175000.0, 175050.0, 174900.0, 174800.0, 175200.0, 175150.0, 174700.0], dtype=np.float64)
        vols = np.array([120.0, 45.0, 310.0, 80.0, 200.0, 95.0, 150.0], dtype=np.float64)

        expected_vwap = float(np.dot(prices, vols) / np.sum(vols))
        expected_std = math.sqrt(float(np.dot(vols, (prices - expected_vwap) ** 2) / np.sum(vols)))

        tracker = VwapIntradayTracker(min_samples_for_sigma=3)
        t0 = datetime(2026, 12, 14, 9, 5, tzinfo=TZ_BRASILIA)
        for i, (p, w) in enumerate(zip(prices, vols)):
            tracker.update_sample(float(p), float(w), t0 + timedelta(seconds=i))

        self.assertAlmostEqual(tracker.vwap, expected_vwap, places=6)
        self.assertAlmostEqual(tracker.std_vwap, expected_std, places=6)

        # Avalia fechamento abaixo da VWAP
        c = _c1m(10, 174700.0, 174720.0, 174580.0, 174600.0)
        snap = tracker.evaluate_candle_close(c, update_vwap_with_candle=False)
        self.assertEqual(snap.regime_vwap, "ABAIXO_VWAP")
        self.assertAlmostEqual(snap.dist_vwap_pts, 174600.0 - expected_vwap, places=6)
        self.assertAlmostEqual(snap.dist_vwap_sigma, (174600.0 - expected_vwap) / expected_std, places=6)

    def test_session_date_reset(self):
        tracker = VwapIntradayTracker(min_samples_for_sigma=2)
        d1 = datetime(2026, 12, 14, 10, 0, tzinfo=TZ_BRASILIA)
        d2 = datetime(2026, 12, 15, 9, 5, tzinfo=TZ_BRASILIA)
        tracker.update_sample(170000.0, 100.0, d1)
        tracker.update_sample(170200.0, 100.0, d1 + timedelta(seconds=10))
        self.assertAlmostEqual(tracker.vwap, 170100.0)
        tracker.update_sample(175000.0, 50.0, d2)
        self.assertAlmostEqual(tracker.vwap, 175000.0)
        self.assertEqual(tracker.samples_count, 1)


class TestHTFZoneService(unittest.TestCase):
    def test_fvg_detection_and_macro_precedence(self):
        svc = HTFZoneService(timeframes=(5, 15, 60), min_fvg_size=10.0)
        base = datetime(2026, 12, 14, 9, 0, tzinfo=TZ_BRASILIA)

        # FVG Bearish em 15m: c1.low=175300, c3.high=175150 -> zona [175150, 175300]
        svc.register_htf_candle(_c1m(0, 175400, 175450, 175300, 175320, base_dt=base, tf=15))
        svc.register_htf_candle(_c1m(15, 175320, 175340, 175100, 175120, base_dt=base, tf=15))
        svc.register_htf_candle(_c1m(30, 175120, 175150, 175000, 175020, base_dt=base, tf=15))

        # FVG Bearish em 60m na mesma região: c1.low=175320, c3.high=175180 -> [175180, 175320]
        svc.register_htf_candle(_c1m(0, 175450, 175500, 175320, 175350, base_dt=base, tf=60))
        svc.register_htf_candle(_c1m(60, 175350, 175360, 175100, 175120, base_dt=base, tf=60))
        svc.register_htf_candle(_c1m(120, 175120, 175180, 174950, 175000, base_dt=base, tf=60))

        # Candle M1 testando a região 175200 -> deve priorizar FVG_60M (macro > micro)
        test_m1 = _c1m(185, 175160, 175220, 175140, 175150, base_dt=base, tf=1)
        conf = svc.find_confluence(test_m1, "SELL", tolerance_pts=20.0)
        self.assertTrue(conf.has_confluence)
        self.assertEqual(conf.tag, "FVG_60M")
        self.assertEqual(conf.timeframe, 60)

        # Longe da zona -> NONE
        far_m1 = _c1m(186, 174500, 174550, 174480, 174500, base_dt=base, tf=1)
        conf_far = svc.find_confluence(far_m1, "SELL", tolerance_pts=20.0)
        self.assertFalse(conf_far.has_confluence)
        self.assertEqual(conf_far.tag, "NONE")


class TestVwapSmcEngine(unittest.TestCase):
    def _seed_vwap(self, engine: VwapSmcEngine, vwap_center: float, std_target: float = 150.0):
        t0 = datetime(2026, 12, 14, 9, 1, tzinfo=TZ_BRASILIA)
        # Alterna +std e -std com mesmo volume -> média exata = vwap_center, std exato = std_target
        for i in range(10):
            p = vwap_center + std_target if (i % 2 == 0) else vwap_center - std_target
            engine.vwap_tracker.update_sample(p, 100.0, t0 + timedelta(seconds=i))

    def _seed_m1_history(self, engine: VwapSmcEngine, base_price: float, count: int = 21, vol: float = 1000.0):
        for i in range(count):
            c = _c1m(i, base_price, base_price + 20.0, base_price - 20.0, base_price + 5.0, vol=vol)
            engine.on_candle_closed(c, update_vwap_with_candle=False, warmup_only=True)

    def test_ignores_open_candle(self):
        eng = VwapSmcEngine("WINZ26", config=Fase1Config())
        open_c = _c1m(0, 175000, 175050, 174950, 175020, is_closed=False)
        self.assertEqual(eng.on_candle_closed(open_c), [])
        self.assertEqual(len(eng.candles), 0)

    def test_setup_a_tendencia_sell_engolfo_corredor_mercado(self):
        cfg = Fase1Config(enable_htf_confluence_filter=False)
        eng = VwapSmcEngine("WINZ26", config=cfg)
        self._seed_vwap(eng, 175000.0, std_target=150.0)
        self._seed_m1_history(eng, 174850.0, count=20, vol=1000.0)

        # Candle t-1 de alta (bullish): O=174850, H=174890, L=174840, C=174885
        eng.on_candle_closed(_c1m(20, 174850, 174890, 174840, 174885, vol=1000.0), warmup_only=True)
        # Candle t: Engolfo estrito de baixa (C_t < L_{t-1}=174840) com volume >= 1.2x SMA(1000)=1200
        # max(H_t, H_{t-1}) = 174895 -> SL = 174895 + 20 = 174915; entry=174820 -> STOP_DIST = 95 pts (60..150 OK!)
        sigs = eng.on_candle_closed(_c1m(21, 174885, 174895, 174815, 174820, vol=1500.0))
        self.assertEqual(len(sigs), 1)
        s = sigs[0]
        self.assertEqual(s.setup, "TENDENCIA_VWAP")
        self.assertEqual(s.direcao, "SELL")
        self.assertEqual(s.regime_vwap, "ABAIXO_VWAP")
        self.assertEqual(s.gatilho_tipo, "ENGOLFO")
        self.assertEqual(s.decisao, "EXECUTADO_MERCADO")
        self.assertEqual(s.sl_price, 174915.0)
        self.assertEqual(s.sl_pontos, 95.0)
        self.assertEqual(s.tp_pontos, 175.0)
        self.assertEqual(s.tp_price, 174820.0 - 175.0)

    def test_setup_a_tendencia_buy_mirrored_pavio_defesa_and_short_stop_adjustment(self):
        cfg = Fase1Config(enable_htf_confluence_filter=False, adjust_short_stop_to_min=True)
        eng = VwapSmcEngine("WINZ26", config=cfg)
        self._seed_vwap(eng, 175000.0, std_target=150.0)
        self._seed_m1_history(eng, 175150.0, count=21, vol=1000.0)

        # Candle t: Pavio inferior de defesa em ACIMA_VWAP (+155 pts)
        # O=175150, C=175155 (body=5), H=175160, L=175130 (lower_wick=20 >= 2*5; (H-C)/rng=5/30=0.167 <= 0.35)
        # raw_sl = min(175130, 175130) - 20 = 175110 -> raw_stop_dist = 45 < 60 -> ajusta para 60 pts!
        sigs = eng.on_candle_closed(_c1m(21, 175150, 175160, 175130, 175155, vol=1400.0))
        self.assertEqual(len(sigs), 1)
        s = sigs[0]
        self.assertEqual(s.setup, "TENDENCIA_VWAP")
        self.assertEqual(s.direcao, "BUY")
        self.assertEqual(s.regime_vwap, "ACIMA_VWAP")
        self.assertEqual(s.gatilho_tipo, "PAVIO_DEFESA")
        self.assertEqual(s.decisao, "EXECUTADO_MERCADO")
        self.assertEqual(s.raw_stop_dist_pts, 45.0)
        self.assertEqual(s.sl_pontos, 60.0)
        self.assertEqual(s.sl_price, 175155.0 - 60.0)
        self.assertEqual(s.tp_price, 175155.0 + 175.0)

    def test_setup_a_blocked_when_stretched_beyond_600pts(self):
        cfg = Fase1Config(enable_htf_confluence_filter=False)
        eng = VwapSmcEngine("WINZ26", config=cfg)
        self._seed_vwap(eng, 175000.0, std_target=200.0)
        self._seed_m1_history(eng, 174350.0, count=20, vol=1000.0)
        eng.on_candle_closed(_c1m(20, 174350, 174380, 174340, 174375, vol=1000.0), warmup_only=True)
        # 680 pts abaixo da VWAP -> venda em fundo esticado deve ser SKIP_ZONA_PROIBIDA
        sigs = eng.on_candle_closed(_c1m(21, 174375, 174385, 174315, 174320, vol=1500.0))
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].setup, "TENDENCIA_VWAP")
        self.assertEqual(sigs[0].decisao, "SKIP_ZONA_PROIBIDA")

    def test_stop_estirado_triggers_skip_stop_estirado(self):
        cfg = Fase1Config(enable_htf_confluence_filter=False)
        eng = VwapSmcEngine("WINZ26", config=cfg)
        self._seed_vwap(eng, 175000.0, std_target=150.0)
        self._seed_m1_history(eng, 174850.0, count=20, vol=1000.0)
        eng.on_candle_closed(_c1m(20, 174850, 174920, 174840, 174910, vol=1000.0), warmup_only=True)
        # Candle t gigante: H=174950, L=174740, C=174750 -> SL=174970 -> stop_dist = 220 > 150!
        sigs = eng.on_candle_closed(_c1m(21, 174910, 174950, 174740, 174750, vol=2000.0))
        self.assertEqual(len(sigs), 1)
        s = sigs[0]
        self.assertEqual(s.decisao, "SKIP_STOP_ESTIRADO")
        self.assertEqual(s.raw_stop_dist_pts, 220.0)
        self.assertEqual(s.candle_mid_50, 174845.0)

    def test_setup_b_retorno_vwap_requires_stretch_and_htf_confluence(self):
        htf = HTFZoneService(timeframes=(15,), min_fvg_size=10.0)
        base = datetime(2026, 12, 14, 9, 0, tzinfo=TZ_BRASILIA)
        # Cria FVG BULLISH 15M em [174320, 174400] (suporte forte)
        htf.register_htf_candle(_c1m(0, 174250, 174320, 174200, 174310, base_dt=base, tf=15))
        htf.register_htf_candle(_c1m(15, 174310, 174450, 174300, 174440, base_dt=base, tf=15))
        htf.register_htf_candle(_c1m(30, 174440, 174520, 174400, 174500, base_dt=base, tf=15))

        cfg = Fase1Config(enable_htf_confluence_filter=True)
        eng = VwapSmcEngine("WINZ26", config=cfg, htf_service=htf)
        self._seed_vwap(eng, 175000.0, std_target=250.0)
        self._seed_m1_history(eng, 174360.0, count=20, vol=1000.0)

        # Candle t-1 de baixa em 174360..174330
        eng.on_candle_closed(_c1m(20, 174365, 174370, 174330, 174335, vol=1000.0), warmup_only=True)
        # Candle t: Sweep mínima anterior (L=174325 <= 174330) + Engolfo estrito de alta (C=174385 > H_{t-1}=174370)
        # Preço -615 pts abaixo da VWAP (>= 600 pts) E dentro do FVG_15M [174320, 174400]
        # SL = 174325 - 20 = 174305 -> stop_dist = 80 pts (60..150 OK!)
        sigs = eng.on_candle_closed(_c1m(21, 174335, 174390, 174325, 174385, vol=1600.0))
        self.assertEqual(len(sigs), 1)
        s = sigs[0]
        self.assertEqual(s.setup, "RETORNO_VWAP")
        self.assertEqual(s.direcao, "BUY")
        self.assertEqual(s.htf_zona_confluente, "FVG_15M")
        self.assertEqual(s.decisao, "EXECUTADO_MERCADO")
        self.assertEqual(s.sl_pontos, 80.0)
        self.assertEqual(s.tp_pontos, 175.0)

    def test_choch_and_bos_detection_by_body_close_only(self):
        cfg = Fase1Config(pivot_k=2, min_swing_pts=100.0, enable_htf_confluence_filter=False)
        eng = VwapSmcEngine("WINZ26", config=cfg)
        self._seed_vwap(eng, 175000.0, std_target=200.0)

        # Sequência formando Pivot HIGH em idx=2 (174900) com amplitude >= 100 pts (vizinhos em 174750)
        bars = [
            (0, 174780, 174800, 174750, 174790),
            (1, 174790, 174840, 174780, 174830),
            (2, 174830, 174900, 174820, 174880),  # Pivot HIGH (174900 - 174750 = 150 >= 100)
            (3, 174880, 174885, 174800, 174810),
            (4, 174810, 174820, 174760, 174770),  # Confirma Pivot HIGH idx=2 aqui!
        ]
        for idx, o, h, l, c in bars:
            eng.on_candle_closed(_c1m(idx, o, h, l, c, vol=500.0), warmup_only=True)
        self.assertIsNotNone(eng.last_swing_high)
        self.assertEqual(eng.last_swing_high.price, 174900.0)

        # Pavio acima de 174900 mas fechamento abaixo -> NÃO pode disparar CHoCH
        sigs_wick = eng.on_candle_closed(_c1m(5, 174770, 174930, 174770, 174895, vol=500.0))
        self.assertFalse(eng.last_swing_high.broken)
        self.assertEqual(sigs_wick, [])

        # Fechamento de corpo acima de 174900 -> dispara CHoCH de alta
        sigs_body = eng.on_candle_closed(_c1m(6, 174895, 174950, 174880, 174920, vol=500.0))
        self.assertTrue(eng.last_swing_high.broken)
        self.assertEqual(eng.micro_trend, "BULL")
        self.assertEqual(len(sigs_body), 1)
        self.assertTrue(sigs_body[0].is_choch)
        self.assertEqual(sigs_body[0].gatilho_tipo, "CHOCH_BOS")


class TestShadowLimitSimulator(unittest.TestCase):
    def _dummy_signal(self, direction: str, ref_px: float, mid_50: float, sl: float, ts: datetime):
        from core.smc.vwap_smc_engine import VwapSmcSignal
        return VwapSmcSignal(
            signal_id=f"SIG_{direction}",
            timestamp_sinal=ts,
            ativo="WINZ26",
            direcao=direction,
            setup="TENDENCIA_VWAP",
            regime_vwap="ABAIXO_VWAP" if direction == "SELL" else "ACIMA_VWAP",
            vwap_valor=175000.0,
            dist_vwap_pts=-150.0 if direction == "SELL" else 150.0,
            dist_vwap_sigma=-1.0 if direction == "SELL" else 1.0,
            htf_zona_confluente="NONE",
            gatilho_tipo="ENGOLFO",
            decisao="SKIP_STOP_ESTIRADO",
            motivo_decisao="STOP_ESTIRADO",
            preco_referencia=ref_px,
            sl_price=sl,
            tp_price=(ref_px - 175.0) if direction == "SELL" else (ref_px + 175.0),
            sl_pontos=abs(sl - ref_px),
            tp_pontos=175.0,
            raw_stop_dist_pts=abs(sl - ref_px),
            candle_mid_50=mid_50,
            candle_volume=2000.0,
            vol_sma_20=1000.0,
        )

    def test_all_four_outcomes(self):
        t0 = datetime(2026, 12, 14, 10, 15, tzinfo=TZ_BRASILIA)

        # 1. PREENCHIDO_TP (SELL: ref=174750, mid=174850, sl=174970, tp=174675)
        sim1 = ShadowLimitSimulator(ttl_seconds=120, invalidate_favor_pts=100.0, target_pts=175.0)
        sim1.register_signal(self._dummy_signal("SELL", 174750.0, 174850.0, 174970.0, t0))
        self.assertEqual(sim1.on_tick(174855.0, t0 + timedelta(seconds=30)), [])  # Fill @ 174850
        res1 = sim1.on_tick(174670.0, t0 + timedelta(seconds=90))  # Hit TP 174675
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1[0].status, "PREENCHIDO_TP")
        self.assertEqual(res1[0].result_pts, 175.0)

        # 2. PREENCHIDO_SL (BUY: ref=175250, mid=175150, sl=175030)
        sim2 = ShadowLimitSimulator()
        sim2.register_signal(self._dummy_signal("BUY", 175250.0, 175150.0, 175030.0, t0))
        sim2.on_tick(175145.0, t0 + timedelta(seconds=20))  # Fill @ 175150
        res2 = sim2.on_tick(175025.0, t0 + timedelta(seconds=60))  # Hit SL 175030
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0].status, "PREENCHIDO_SL")
        self.assertEqual(res2[0].result_pts, -120.0)

        # 3. INVALIDADO_100PTS (SELL anda 100 pts a favor: 174750 -> 174650 antes de voltar ao 50%)
        sim3 = ShadowLimitSimulator()
        sim3.register_signal(self._dummy_signal("SELL", 174750.0, 174850.0, 174970.0, t0))
        res3 = sim3.on_tick(174650.0, t0 + timedelta(seconds=45))
        self.assertEqual(len(res3), 1)
        self.assertEqual(res3[0].status, "INVALIDADO_100PTS")

        # 4. EXPIRADO_2M (120s sem preencher nem invalidar)
        sim4 = ShadowLimitSimulator()
        sim4.register_signal(self._dummy_signal("SELL", 174750.0, 174850.0, 174970.0, t0))
        res4 = sim4.on_tick(174780.0, t0 + timedelta(seconds=121))
        self.assertEqual(len(res4), 1)
        self.assertEqual(res4[0].status, "EXPIRADO_2M")


class TestProfitRtdShadow(unittest.TestCase):
    def test_institutional_window_dedup_and_15s_30s_rolloff(self):
        win = InstitutionalPlayerWindow(window_short_sec=15.0, window_long_sec=30.0)
        base = 1_000_000.0

        # t=0: JP Morgan compra 50 cts (não deve casar duplicado com "Morgan")
        s1 = win.ingest_fields({"ULT": 175000, "QUL": 50, "ACP": "JP Morgan", "AVD": "Clear", "NEG": 1001}, now_epoch=base)
        self.assertEqual(s1.rtd_inst_saldo_15s, 50.0)
        self.assertEqual(s1.rtd_inst_saldo_30s, 50.0)
        self.assertIn("JP Morgan:1B", s1.rtd_players_ativos)
        self.assertNotIn(",Morgan:", s1.rtd_players_ativos)

        # Mesmo NEG=1001 repetido em poll subsequente -> deduplicado
        s1_dup = win.ingest_fields({"ULT": 175000, "QUL": 50, "ACP": "JP Morgan", "AVD": "Clear", "NEG": 1001}, now_epoch=base + 1.0)
        self.assertEqual(s1_dup.rtd_inst_saldo_15s, 50.0)

        # t=20s: Goldman vende 30 cts (evento t=0 sai da janela de 15s, mas fica na de 30s!)
        s2 = win.ingest_fields({"ULT": 174990, "QUL": 30, "ACP": "XP", "AVD": "Goldman Sachs", "NEG": 1002}, now_epoch=base + 20.0)
        self.assertEqual(s2.rtd_inst_saldo_15s, -30.0)
        self.assertEqual(s2.rtd_inst_saldo_30s, 20.0)  # +50 - 30
        self.assertIn("Goldman:1S", s2.rtd_players_ativos)

        # Reset de pregão (ex.: NEG do pregão anterior 1002 -> 1 na abertura às 09:00) deve voltar a contabilizar!
        s3 = win.ingest_fields({"ULT": 175010, "QUL": 25, "ACP": "238", "AVD": "Clear", "NEG": 1}, now_epoch=base + 22.0)
        self.assertEqual(s3.neg, 1)
        self.assertEqual(s3.rtd_inst_saldo_15s, -5.0)  # -30 + 25
        # Duplicata do NEG=1 continua deduplicada
        s3_dup = win.ingest_fields({"ULT": 175010, "QUL": 25, "ACP": "238", "AVD": "Clear", "NEG": 1}, now_epoch=base + 23.0)
        self.assertEqual(s3_dup.rtd_inst_saldo_15s, -5.0)

    def test_collector_offline_never_blocks(self):
        col = ProfitRtdCollector("WINZ26", enabled=False)
        t0 = time.perf_counter()
        snap = col.get_snapshot()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(snap.rtd_status, "OFFLINE")
        self.assertLess(elapsed_ms, 5.0)

    def test_aggression_flow_fallback_anchor_rolloff_ticket_and_session_reset(self):
        win = InstitutionalPlayerWindow(window_short_sec=15.0, window_long_sec=30.0)
        base = 2_000_000.0

        # 1a amostra ancora baseline acumulado do dia sem injetar 2.4M na janela
        s0 = win.ingest_fields(
            {"ULT": 164500, "AGRVOLC": 2_400_000, "AGRVOLV": 2_450_000, "AGRNEGC": 800_000, "AGRNEGV": 810_000, "VOC": 35, "VOV": 20},
            now_epoch=base,
        )
        self.assertEqual(s0.rtd_inst_saldo_15s, 0.0)
        self.assertEqual(s0.rtd_inst_saldo_30s, 0.0)
        self.assertEqual(s0.flow_source, "NONE")

        # t=+5s: +300 cts compra (20 neg -> tm=15.0) e +100 cts venda (20 neg -> tm=5.0) -> saldo +200
        s1 = win.ingest_fields(
            {"ULT": 164510, "AGRVOLC": 2_400_300, "AGRVOLV": 2_450_100, "AGRNEGC": 800_020, "AGRNEGV": 810_020, "VOC": 45, "VOV": 20},
            now_epoch=base + 5.0,
        )
        self.assertEqual(s1.flow_source, "AGGRESSION")
        self.assertEqual(s1.rtd_inst_saldo_15s, 200.0)
        self.assertEqual(s1.rtd_inst_saldo_30s, 200.0)
        self.assertIn("AGR_C:300(tm=15.0)", s1.rtd_players_ativos)
        self.assertIn("AGR_V:100(tm=5.0)", s1.rtd_players_ativos)
        self.assertIn("BOOK:45x20", s1.rtd_players_ativos)

        # t=+22s: evento de t=+5s sai da janela de 15s, mas fica na de 30s; +50 compra / +150 venda -> delta -100
        s2 = win.ingest_fields(
            {"ULT": 164495, "AGRVOLC": 2_400_350, "AGRVOLV": 2_450_250, "AGRNEGC": 800_025, "AGRNEGV": 810_030, "VOC": 15, "VOV": 60},
            now_epoch=base + 22.0,
        )
        self.assertEqual(s2.rtd_inst_saldo_15s, -100.0)
        self.assertEqual(s2.rtd_inst_saldo_30s, 100.0)  # +200 - 100

        # Reset de pregão (contadores caem para valores baixos): re-ancora sem delta negativo espúrio
        s3 = win.ingest_fields(
            {"ULT": 164500, "AGRVOLC": 10, "AGRVOLV": 5, "AGRNEGC": 2, "AGRNEGV": 1},
            now_epoch=base + 23.0,
        )
        self.assertEqual(s3.rtd_inst_saldo_15s, -100.0)
        self.assertEqual(s3.rtd_inst_saldo_30s, 100.0)
        # Novo delta pós-reset volta a contar normalmente (+40 compra)
        s4 = win.ingest_fields(
            {"ULT": 164505, "AGRVOLC": 50, "AGRVOLV": 5, "AGRNEGC": 4, "AGRNEGV": 1},
            now_epoch=base + 24.0,
        )
        self.assertEqual(s4.rtd_inst_saldo_15s, -60.0)
        self.assertEqual(s4.rtd_inst_saldo_30s, 140.0)

    def test_profit_saldo_ocr_parser_window_deltas_antiglitch_and_fallback_priority(self):
        from feeds.profit_saldo_ocr_collector import PlayerSaldoWindow, parse_saldo_ocr_words

        # 1. Parser de palavras OCR com layout 2 colunas (Corretora + Vol. Qtd) e aliases OCR reais
        words = [
            {"t": "Corretora", "x": 290, "y": 20, "w": 130, "h": 24},
            {"t": "Vol.", "x": 824, "y": 18, "w": 48, "h": 24},
            {"t": "Qtd", "x": 887, "y": 18, "w": 50, "h": 28},
            {"t": "BTG", "x": 91, "y": 70, "w": 45, "h": 24},
            {"t": "22.829", "x": 1023, "y": 70, "w": 95, "h": 24},
            {"t": "Merrill", "x": 92, "y": 215, "w": 80, "h": 24},
            {"t": "7,821", "x": 1041, "y": 215, "w": 82, "h": 24},
            {"t": "UBS", "x": 92, "y": 262, "w": 50, "h": 24},
            {"t": "7.161", "x": 1041, "y": 262, "w": 82, "h": 24},
            {"t": "-IP", "x": 92, "y": 310, "w": 30, "h": 24},
            {"t": "Morgan", "x": 134, "y": 310, "w": 100, "h": 24},
            {"t": "5.349", "x": 1042, "y": 310, "w": 82, "h": 24},
            {"t": "Morgan", "x": 91, "y": 1415, "w": 100, "h": 24},
            {"t": "-14.278", "x": 1011, "y": 1415, "w": 110, "h": 24},
            {"t": "Goldman", "x": 92, "y": 1460, "w": 115, "h": 24},
            {"t": "-32.076", "x": 1010, "y": 1460, "w": 110, "h": 24},
        ]
        parsed = parse_saldo_ocr_words(words, image_width=1137, row_y_tolerance=18)
        self.assertEqual(
            parsed,
            {
                "BTG": 22829,
                "Merrill": 7821,
                "UBS": 7161,
                "JP Morgan": 5349,
                "Morgan": -14278,
                "Goldman": -32076,
            },
        )

        # 2. PlayerSaldoWindow: deltas 15s e 30s exatos + proteção anti-glitch OCR
        w = PlayerSaldoWindow(window_short_sec=15.0, window_long_sec=30.0)
        t0 = 3_000_000.0
        s0 = w.ingest_balances({"Goldman": -32000, "UBS": 7000, "BTG": 22000}, now_epoch=t0)
        self.assertEqual(s0.flow_source, "SALDO_OCR")
        self.assertEqual(s0.rtd_inst_saldo_15s, 0.0)
        self.assertIn("OCR:", s0.rtd_players_ativos)

        # t=+10s: Goldman vende -150 (-32150), UBS compra +50 (7050) -> líquido -100
        s1 = w.ingest_balances({"Goldman": -32150, "UBS": 7050, "BTG": 22000}, now_epoch=t0 + 10.0)
        self.assertEqual(s1.rtd_inst_saldo_15s, -100.0)
        self.assertEqual(s1.rtd_inst_saldo_30s, -100.0)
        self.assertIn("Goldman:-150", s1.rtd_players_ativos)
        self.assertIn("UBS:+50", s1.rtd_players_ativos)

        # t=+11s: glitch único de OCR (sinal '-' omitido -> Goldman +32150) deve ser descartado!
        s_glitch = w.ingest_balances({"Goldman": 32150, "UBS": 7050, "BTG": 22000}, now_epoch=t0 + 11.0)
        self.assertEqual(s_glitch.rtd_inst_saldo_15s, -100.0)

        # t=+26s: variação de t=+10s sai de 15s mas segue em 30s; UBS compra +40 (7090) -> 15s=+40, 30s=-60
        s2 = w.ingest_balances({"Goldman": -32150, "UBS": 7090, "BTG": 22000}, now_epoch=t0 + 26.0)
        self.assertEqual(s2.rtd_inst_saldo_15s, 40.0)
        self.assertEqual(s2.rtd_inst_saldo_30s, -60.0)

    def test_profit_saldo_ocr_resilience_transient_errors_and_ring_buffer(self):
        from unittest.mock import patch
        import numpy as np
        from feeds.profit_saldo_ocr_collector import ProfitSaldoOcrCollector

        c = ProfitSaldoOcrCollector(enabled=True, stale_timeout_sec=12.0)
        c.enabled = True  # permite testar lógica pura independentemente do SO
        self.assertEqual(len(c._bmp_pairs), 8)

        # 1. Falha transitória única NÃO deve derrubar snapshot ONLINE válido para OFFLINE
        t0 = 4_000_000.0
        c._latest_snapshot = c._window.ingest_balances({"Goldman": -34000, "UBS": 10000}, now_epoch=t0)
        self.assertEqual(c.get_snapshot(now_epoch=t0 + 1.0).rtd_status, "ONLINE")

        for _ in range(4):
            c._record_transient_failure("PermissionError transitório", threshold=5)
        self.assertEqual(c.get_snapshot(now_epoch=t0 + 2.0).rtd_status, "ONLINE")
        self.assertEqual(c.get_snapshot(now_epoch=t0 + 2.0).flow_source, "SALDO_OCR")

        # Após 5ª falha consecutiva deve cair para OFFLINE (permitindo fallback RTD)
        c._record_transient_failure("Falha persistente", threshold=5)
        self.assertEqual(c.get_snapshot(now_epoch=t0 + 3.0).rtd_status, "OFFLINE")

        # 2. Ring buffer deve pular slot bloqueado (PermissionError) e gravar no próximo slot livre
        img = np.zeros((4, 4, 3), dtype=np.uint8)
        calls = {"n": 0}
        real_write = __import__("feeds.profit_saldo_ocr_collector", fromlist=["_write_bgr_bmp"])._write_bgr_bmp

        def flaky_write(path, arr):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError("Arquivo temporariamente bloqueado")
            return real_write(path, arr)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            c._bmp_pairs = tuple((tmp_p / f"l{i}.bmp", tmp_p / f"r{i}.bmp") for i in range(8))
            with patch("feeds.profit_saldo_ocr_collector._write_bgr_bmp", side_effect=flaky_write):
                lp, rp = c._write_bmp_pair_resilient(img, img)
            self.assertTrue(lp.exists() and rp.exists())
            self.assertGreaterEqual(calls["n"], 4)


class TestMarketOrderFastPathAndTelemetry(unittest.TestCase):
    def test_place_market_order_demo_fast_path_skips_order_check_and_blocks_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            # 1. DEMO_ONLY fast-path: pre-aloca template e pula order_check
            client_demo = _FakeMT5MarketClient(trade_mode=ACCOUNT_TRADE_MODE_DEMO, server="Corretora-DEMO")
            prov = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=client_demo)
            self.assertTrue(prov.connect())
            rcfg = RouterConfig(
                mode=RouterMode.DEMO_ONLY,
                contracts=1,
                max_contracts=1,
                entry_start=dt_time(9, 3),
                entry_end=dt_time(17, 0),
                disable_ny_blackout=True,
                skip_order_check_on_market=True,
                audit_csv_path=tmp_p / "audit.csv",
            )
            router = MT5OrderRouter(prov, rcfg)
            self.assertTrue(router.prepare_market_template("WINZ26"))

            dec = router.place_market_order(
                signal_id="F1_TEST_01",
                symbol="WINZ26",
                direction="SHORT",
                stop_price=175100.0,
                target_price=174825.0,
                now=datetime(2026, 12, 14, 10, 30, tzinfo=TZ_BRASILIA),
            )
            self.assertTrue(dec.accepted)
            self.assertEqual(dec.action, "MARKET_FILLED")
            self.assertEqual(client_demo.order_check_calls, 0)
            self.assertEqual(client_demo.order_send_calls, 1)
            self.assertEqual(client_demo.last_request["action"], TRADE_ACTION_DEAL)
            self.assertEqual(client_demo.last_request["type"], ORDER_TYPE_SELL)
            self.assertLessEqual(len(client_demo.last_request["comment"]), 28)
            self.assertIsNotNone(dec.latency_ms)

            # Comentário de signal_id longo da Fase 1 deve ficar <= 28 chars (MT5 rejeita >= 30)
            from feeds.mt5_order_router import _sanitize_comment
            long_cm = _sanitize_comment("PYMT5_SG", "F1_TEND_SELL_0935_015FF6")
            self.assertLessEqual(len(long_cm), 28)
            self.assertEqual(long_cm, "PYMT5_SG:F1_TEND_SELL_0935_0")

            # 2. Conta REAL em modo DEMO_ONLY continua bloqueada fail-closed
            client_real = _FakeMT5MarketClient(trade_mode=ACCOUNT_TRADE_MODE_REAL, server="BancoBTGPactual-PRD")
            prov_real = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=client_real)
            prov_real.connect()
            router_real = MT5OrderRouter(prov_real, rcfg)
            dec_real = router_real.place_market_order(
                signal_id="F1_TEST_REAL",
                symbol="WINZ26",
                direction="SHORT",
                stop_price=175100.0,
                target_price=174825.0,
                now=datetime(2026, 12, 14, 10, 30, tzinfo=TZ_BRASILIA),
            )
            self.assertFalse(dec_real.accepted)
            self.assertEqual(dec_real.action, "BLOCKED")
            self.assertEqual(client_real.order_send_calls, 0)

    def test_end_to_end_session_paper_live_telemetry_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            client = _FakeMT5MarketClient(trade_mode=ACCOUNT_TRADE_MODE_REAL, server="BancoBTGPactual-PRD")
            client.bid = 174820.0
            client.ask = 174825.0
            client.last = 174820.0
            prov = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=client)
            prov.connect()

            rcfg = RouterConfig(
                mode=RouterMode.PAPER_LIVE,
                contracts=1,
                max_contracts=1,
                entry_start=dt_time(9, 3),
                entry_end=dt_time(17, 0),
                disable_ny_blackout=True,
                paper_check_mode="OFF",
                audit_csv_path=tmp_p / "audit.csv",
                paper_state_path=tmp_p / "paper_state.json",
                paper_trades_csv_path=tmp_p / "paper_trades.csv",
            )
            router = MT5OrderRouter(prov, rcfg)

            f1_cfg = Fase1Config(
                enable_vwap_smc_fase1=True,
                enable_htf_confluence_filter=False,
                enable_profit_rtd_shadow=False,
                telemetry_csv_path=tmp_p / "fase1.csv",
                telemetry_jsonl_path=tmp_p / "fase1.jsonl",
            )
            session = Fase1VwapSmcSession(
                provider=prov,
                router=router,
                symbol="WINZ26",
                fase1_cfg=f1_cfg,
                async_telemetry=False,
            )

            # Seed VWAP em 175000 e 21 candles M1 em ~174850
            t_start = datetime(2026, 12, 14, 9, 1, tzinfo=TZ_BRASILIA)
            for i in range(10):
                p = 175150.0 if i % 2 == 0 else 174850.0
                session.vwap_tracker.update_sample(p, 100.0, t_start + timedelta(seconds=i))
            for i in range(20):
                session.engine.on_candle_closed(_c1m(i, 174850, 174870, 174830, 174855, vol=1000.0), warmup_only=True)
            session.engine.on_candle_closed(_c1m(20, 174850, 174890, 174840, 174885, vol=1000.0), warmup_only=True)

            # Dispara sinal de VENDA a mercado no candle 21 (entry ~174820, SL=174915, TP=174645)
            c21 = _c1m(21, 174885, 174895, 174815, 174820, vol=1600.0)
            sigs = session.on_m1_candle_closed("WINZ26", c21, now=c21.close_time)
            self.assertEqual(len(sigs), 1)
            self.assertEqual(sigs[0].decisao, "EXECUTADO_MERCADO")
            self.assertEqual(client.order_send_calls, 0)  # PAPER_LIVE nunca chama order_send!
            self.assertEqual(len(router._paper_positions), 1)

            # Simula ticks batendo TP (174645)
            t_fill = datetime(2026, 12, 14, 10, 23, tzinfo=TZ_BRASILIA)
            client.time_msc = int(t_fill.timestamp() * 1000) + 5000
            client.bid = 174640.0
            client.ask = 174645.0
            client.last = 174640.0
            session.on_trade(Trade("t1", t_fill, 174640.0, 10, AggressorSide.SELL))
            session.housekeeping(last_price=174640.0, now=t_fill)
            session.stop()

            # Valida CSV e JSONL gerados com todos os campos da Seção 6
            rows = load_records(f1_cfg.telemetry_csv_path)
            self.assertEqual(len(rows), 1)
            for col in CSV_HEADERS:
                self.assertIn(col, rows[0])
            self.assertEqual(rows[0]["decisao"], "EXECUTADO_MERCADO")
            self.assertEqual(rows[0]["motivo_saida"], "TP")
            self.assertEqual(float(rows[0]["resultado_pontos"]), 175.0)
            self.assertEqual(rows[0]["rtd_status"], "OFFLINE")

            # Valida relatório pós-pregão
            summary = analyze_phase1_records(rows)
            self.assertEqual(summary["global"]["trades"], 1)
            self.assertEqual(summary["global"]["win_rate_pct"], 100.0)
            self.assertEqual(summary["por_setup"]["TENDENCIA_VWAP"]["trades"], 1)
            md = render_markdown_report(summary, source_label="test")
            self.assertIn("TENDENCIA_VWAP", md)
            self.assertIn("shadow_limite_2m", md)
            self.assertIn("DD_DIARIO_-450PTS", md)
            self.assertIn("SIM_VETO_CONTRA_ATIVO", md)

    def test_report_risk_simulation_cooldown_and_rtd_veto_comparison(self):
        sample_rows = [
            {
                "signal_id": "S1", "timestamp_sinal": "2026-12-14T09:15:00-03:00",
                "direcao": "SELL", "setup": "TENDENCIA_VWAP", "decisao": "EXECUTADO_MERCADO",
                "motivo_saida": "SL", "resultado_pontos": "-150", "sl_pontos": "150", "tp_pontos": "175",
                "mfe_pts": "20", "mae_pts": "150", "latencia_envio_ms": "12.0",
                "shadow_limite_2m_status": "NAO_APLICAVEL", "rtd_status": "ONLINE",
                "rtd_inst_saldo_15s": "80", "rtd_inst_saldo_30s": "100",
            },
            {
                "signal_id": "S2", "timestamp_sinal": "2026-12-14T09:25:00-03:00",
                "direcao": "SELL", "setup": "TENDENCIA_VWAP", "decisao": "EXECUTADO_MERCADO",
                "motivo_saida": "SL", "resultado_pontos": "-150", "sl_pontos": "150", "tp_pontos": "175",
                "mfe_pts": "10", "mae_pts": "150", "latencia_envio_ms": "10.0",
                "shadow_limite_2m_status": "NAO_APLICAVEL", "rtd_status": "ONLINE",
                "rtd_inst_saldo_15s": "50", "rtd_inst_saldo_30s": "60",
            },
            # Dentro da janela de cooldown de 30m após 2 stops consecutivos (09:25 + 30m = 09:55)
            {
                "signal_id": "S3", "timestamp_sinal": "2026-12-14T09:40:00-03:00",
                "direcao": "SELL", "setup": "TENDENCIA_VWAP", "decisao": "EXECUTADO_MERCADO",
                "motivo_saida": "SL", "resultado_pontos": "-150", "sl_pontos": "150", "tp_pontos": "175",
                "mfe_pts": "5", "mae_pts": "150", "latencia_envio_ms": "11.0",
                "shadow_limite_2m_status": "NAO_APLICAVEL", "rtd_status": "ONLINE",
                "rtd_inst_saldo_15s": "40", "rtd_inst_saldo_30s": "40",
            },
            # Após -450 pts no dia -> DD cap bloqueia este trade, mas cooldown 2S+30m permite (10:15 >= 09:55)
            {
                "signal_id": "S4", "timestamp_sinal": "2026-12-14T10:15:00-03:00",
                "direcao": "BUY", "setup": "RETORNO_VWAP", "decisao": "EXECUTADO_MERCADO",
                "motivo_saida": "TP", "resultado_pontos": "175", "sl_pontos": "120", "tp_pontos": "175",
                "mfe_pts": "180", "mae_pts": "30", "latencia_envio_ms": "8.5",
                "shadow_limite_2m_status": "NAO_APLICAVEL", "rtd_status": "ONLINE",
                "rtd_inst_saldo_15s": "120", "rtd_inst_saldo_30s": "140",
            },
            # Shadow limite 2m preenchido com TP
            {
                "signal_id": "S5", "timestamp_sinal": "2026-12-14T14:10:00-03:00",
                "direcao": "SELL", "setup": "TENDENCIA_VWAP", "decisao": "SKIP_STOP_ESTIRADO",
                "motivo_saida": "NAO_APLICAVEL", "resultado_pontos": "0", "sl_pontos": "180", "tp_pontos": "175",
                "mfe_pts": "175", "mae_pts": "40", "latencia_envio_ms": "0",
                "shadow_limite_2m_status": "PREENCHIDO_TP", "shadow_limite_pts": "175",
                "rtd_status": "OFFLINE", "rtd_inst_saldo_15s": "0", "rtd_inst_saldo_30s": "0",
            },
        ]
        summary = analyze_phase1_records(sample_rows)
        self.assertEqual(summary["global"]["trades"], 4)
        self.assertEqual(summary["por_faixa_horaria"]["09:00-10:00"]["trades"], 3)
        self.assertEqual(summary["por_faixa_horaria"]["10:00-11:30"]["trades"], 1)
        # DD -450 pts para após S1+S2+S3 (-450 pts), bloqueando S4
        self.assertEqual(summary["simulacao_risco_diario"]["DD_DIARIO_-450PTS (-3R)"]["trades"], 3)
        # Cooldown 2 stops + 30m pula S3 (09:40) e mantém S1, S2, S4
        self.assertEqual(summary["simulacao_risco_diario"]["COOLDOWN_2_STOPS_30M"]["trades"], 3)
        self.assertEqual(summary["simulacao_risco_diario"]["COOLDOWN_2_STOPS_30M"]["total_pts"], -125.0)
        # RTD Veto: S1/S2/S3 eram SELL com saldo RTD positivo (CONTRA); S4 era BUY com saldo positivo (A_FAVOR)
        self.assertEqual(summary["simulacao_veto_rtd"]["CONTRA"]["trades"], 3)
        self.assertEqual(summary["simulacao_veto_rtd"]["A_FAVOR"]["trades"], 1)
        self.assertEqual(summary["simulacao_veto_rtd"]["SIM_VETO_CONTRA_ATIVO"]["total_pts"], 175.0)
        self.assertEqual(summary["shadow_limite_2m"]["PREENCHIDO_TP"], 1)
        self.assertEqual(summary["shadow_limite_2m"]["total_pts_simulados"], 175.0)


class TestPreflightHardeningAdjustments(unittest.TestCase):
    """Testes específicos para os 4 ajustes cirúrgicos de pré-voo."""

    def test_1_market_filling_bitmask_fallback_10030_caches_winner_and_requote_10004_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            client = _FakeMT5MarketClient(trade_mode=ACCOUNT_TRADE_MODE_DEMO, server="XPMT5-DEMO")
            client.filling_mode_mask = 3  # FOK | IOC (exatamente como WINZ26 na XPMT5-DEMO)
            prov = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=client)
            prov.connect()

            rcfg = RouterConfig(
                mode=RouterMode.DEMO_ONLY,
                contracts=1,
                max_contracts=1,
                entry_start=dt_time(9, 3),
                entry_end=dt_time(17, 0),
                disable_ny_blackout=True,
                skip_order_check_on_market=True,
                audit_csv_path=tmp_p / "audit.csv",
            )
            router = MT5OrderRouter(prov, rcfg)
            # Garante que select_filling_mode legado continua intocado retornando RETURN
            self.assertEqual(router.select_filling_mode(client.symbol_info("WINZ26")), ORDER_FILLING_RETURN)

            # Template de mercado prioriza bitmask IOC (1)
            self.assertTrue(router.prepare_market_template("WINZ26"))
            self.assertEqual(router._market_request_templates["WINZ26"]["type_filling"], ORDER_FILLING_IOC)

            # Cenário A: servidor rejeita IOC (10030) e aceita RETURN (fallback) -> memoriza RETURN!
            client.send_plan = [
                SimpleNamespace(retcode=TRADE_RETCODE_INVALID_FILL, order=0, deal=0, price=0.0, comment="Unsupported filling"),
                SimpleNamespace(retcode=TRADE_RETCODE_DONE, order=88001, deal=88001, price=175000.0, comment="DONE"),
            ]
            d1 = router.place_market_order(
                signal_id="F1_FB_01",
                symbol="WINZ26",
                direction="SHORT",
                stop_price=175100.0,
                target_price=174825.0,
                now=datetime(2026, 12, 14, 10, 30, tzinfo=TZ_BRASILIA),
            )
            self.assertTrue(d1.accepted)
            self.assertEqual(d1.action, "MARKET_FILLED")
            self.assertEqual([r["type_filling"] for r in client.sent_requests], [ORDER_FILLING_IOC, ORDER_FILLING_RETURN])
            # Template em cache foi atualizado para RETURN
            self.assertEqual(router._market_request_templates["WINZ26"]["type_filling"], ORDER_FILLING_RETURN)

            # Próxima ordem já vai direto com RETURN sem repetir fallback!
            client.sent_requests.clear()
            d2 = router.place_market_order(
                signal_id="F1_FB_02",
                symbol="WINZ26",
                direction="SHORT",
                stop_price=175100.0,
                target_price=174825.0,
                now=datetime(2026, 12, 14, 10, 35, tzinfo=TZ_BRASILIA),
            )
            self.assertTrue(d2.accepted)
            self.assertEqual([r["type_filling"] for r in client.sent_requests], [ORDER_FILLING_RETURN])

            # Cenário B: retcode 10004 (Requote) -> executa exatamente 1 retry com preço atualizado
            client.sent_requests.clear()

            def _requote_then_move_price(_req):
                client.bid = 174990.0
                client.ask = 174995.0
                return SimpleNamespace(retcode=TRADE_RETCODE_REQUOTE, order=0, deal=0, price=0.0, comment="Requote")

            client.send_plan = [
                _requote_then_move_price,
                SimpleNamespace(retcode=TRADE_RETCODE_DONE, order=88003, deal=88003, price=174990.0, comment="DONE"),
            ]
            d3 = router.place_market_order(
                signal_id="F1_REQ_03",
                symbol="WINZ26",
                direction="SHORT",
                stop_price=175100.0,
                target_price=174815.0,
                now=datetime(2026, 12, 14, 10, 40, tzinfo=TZ_BRASILIA),
            )
            self.assertTrue(d3.accepted)
            self.assertEqual(len(client.sent_requests), 2)
            self.assertEqual(client.sent_requests[0]["price"], 175000.0)
            self.assertEqual(client.sent_requests[1]["price"], 174990.0)
            self.assertIn("requote_retry@174990", d3.reason)

    def test_2_rtd_symbol_sanitization_expiry_warning_and_topic_fallback(self):
        # A. Sanitização de série contínua WIN$N -> contrato nominal vigente
        dt_dec14 = datetime(2026, 12, 14, 9, 0, tzinfo=TZ_BRASILIA)
        self.assertEqual(sanitize_rtd_symbol("WIN$N", now=dt_dec14), "WINZ26")
        self.assertEqual(sanitize_rtd_symbol("WIN$", now=dt_dec14), "WINZ26")
        self.assertEqual(sanitize_rtd_symbol("WINFUT", now=dt_dec14), "WINZ26")
        self.assertEqual(sanitize_rtd_symbol("WINZ26_F_0", now=dt_dec14), "WINZ26")
        self.assertEqual(sanitize_rtd_symbol("WING27", now=dt_dec14), "WING27")

        # B. Alerta explícito no dia de vencimento (16/12/2026) sem alterar core/contract.py
        dt_exp = datetime(2026, 12, 16, 9, 0, tzinfo=TZ_BRASILIA)
        eff_no_roll, warn = check_win_expiry_warning("WINZ26", now=dt_exp, roll_on_expiry_day=False)
        self.assertEqual(eff_no_roll, "WINZ26")
        self.assertIsNotNone(warn)
        self.assertIn("WING27", warn)
        self.assertIn("--symbol WING27", warn)

        eff_roll, warn_roll = check_win_expiry_warning("WINZ26", now=dt_exp, roll_on_expiry_day=True)
        self.assertEqual(eff_roll, "WING27")
        self.assertIsNotNone(warn_roll)

        # Em 14/12 não dispara alerta de vencimento
        _, warn_normal = check_win_expiry_warning("WINZ26", now=dt_dec14, roll_on_expiry_day=False)
        self.assertIsNone(warn_normal)

        # C. Fallback automático de tópico RTD: WINZ26_F_0 sem dados -> alterna para WINZ26
        class _FakeRtdAdapter:
            def __init__(self):
                self.connected_topics = []
                self.disconnected = []
                self.tid_map = {}

            def start(self):
                return True

            def connect_data(self, tid, topic, attr):
                self.connected_topics.append((topic, attr))
                self.tid_map[tid] = (topic, attr)
                # Tópico _F_0 retorna vazio; tópico sem sufixo retorna dados reais
                if topic == "WINZ26":
                    return {"ULT": 175100.0, "QUL": 20, "ACP": "238", "AVD": "85", "NEG": 500}.get(attr)
                return None

            def refresh_data(self):
                return []

            def disconnect_data(self, tid):
                self.disconnected.append(tid)

            def terminate(self):
                pass

        adapter = _FakeRtdAdapter()
        out_q: queue.Queue = queue.Queue()
        stop_ev = threading.Event()
        with self.assertLogs("feeds.profit_rtd_collector", level="INFO") as cm:
            th = threading.Thread(
                target=_rtd_com_worker_loop,
                args=("WIN$N", "RTDTrading.RtdServer", "_F_0", ("Goldman", "BTG"), 25, 15.0, 30.0, out_q, stop_ev, 0.08, adapter),
                daemon=True,
            )
            th.start()
            time.sleep(0.25)
            stop_ev.set()
            th.join(timeout=2.0)

        # Confirmar que tentou primeiro WINZ26_F_0 (sanitizado de WIN$N) e depois alternou para WINZ26
        topics_seen = [t for t, _a in adapter.connected_topics]
        self.assertIn("WINZ26_F_0", topics_seen)
        self.assertIn("WINZ26", topics_seen)
        self.assertTrue(any("Fallback de tópico" in line and "WINZ26" in line for line in cm.output))
        last_snap = out_q.get_nowait()
        self.assertEqual(last_snap.active_topic, "WINZ26")
        self.assertEqual(last_snap.rtd_status, "ONLINE")
        self.assertEqual(last_snap.ult, 175100.0)

    def test_3_b3_numeric_codes_exact_token_no_collision_and_aliases_and_diag_log(self):
        win = InstitutionalPlayerWindow()

        # Matching exato de códigos numéricos B3
        self.assertEqual(win.match_player("238"), "Goldman")
        self.assertEqual(win.match_player(238), "Goldman")
        self.assertEqual(win.match_player("13"), "Merrill")
        self.assertEqual(win.match_player("8"), "UBS")
        self.assertEqual(win.match_player("008"), "UBS")
        self.assertEqual(win.match_player(8.0), "UBS")
        self.assertEqual(win.match_player("16"), "JP Morgan")
        self.assertEqual(win.match_player("40"), "Morgan")
        self.assertEqual(win.match_player("85"), "BTG")

        # ZERO colisão de substring: "8" NÃO pode casar em "85", "238", "18", "80", "108", "88"
        self.assertEqual(win.match_player("85"), "BTG")
        self.assertEqual(win.match_player("238"), "Goldman")
        self.assertIsNone(win.match_player("18"))
        self.assertIsNone(win.match_player("80"))
        self.assertIsNone(win.match_player("108"))
        self.assertIsNone(win.match_player("88"))
        self.assertIsNone(win.match_player("130"))
        self.assertIsNone(win.match_player("400"))

        # Aliases normalizados e precedência correta (JP Morgan antes de Morgan; BofA -> Merrill)
        self.assertEqual(win.match_player("JPMORGAN"), "JP Morgan")
        self.assertEqual(win.match_player("J.P. Morgan"), "JP Morgan")
        self.assertEqual(win.match_player("J P MORGAN"), "JP Morgan")
        self.assertEqual(win.match_player("Morgan Stanley"), "Morgan")
        self.assertEqual(win.match_player("BofA"), "Merrill")
        self.assertEqual(win.match_player("Bank of America"), "Merrill")
        self.assertEqual(win.match_player("Goldman Sachs"), "Goldman")
        self.assertIsNone(win.match_player("BGC Liquidez"))

        # Log de diagnóstico INFO emitido uma única vez nos primeiros negócios
        with self.assertLogs("feeds.profit_rtd_collector", level="INFO") as cm:
            win.ingest_fields({"ULT": 175000, "QUL": 10, "ACP": "8", "AVD": "85", "NEG": 10}, now_epoch=1000.0)
            win.ingest_fields({"ULT": 175005, "QUL": 10, "ACP": "238", "AVD": "16", "NEG": 11}, now_epoch=1001.0)
        diag_lines = [l for l in cm.output if "[PROFIT RTD DIAG]" in l]
        self.assertEqual(len(diag_lines), 1)
        self.assertIn("ACP='8' -> UBS", diag_lines[0])
        self.assertIn("AVD='85' -> BTG", diag_lines[0])

    def test_4_demo_only_reconciliation_via_history_deals_with_grace_period_and_partial_vwap(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            client = _FakeMT5MarketClient(trade_mode=ACCOUNT_TRADE_MODE_DEMO, server="XPMT5-DEMO")
            prov = MT5Provider(config=MT5Config(default_symbol="WINZ26"), client=client)
            prov.connect()

            rcfg = RouterConfig(
                mode=RouterMode.DEMO_ONLY,
                contracts=2,
                max_contracts=2,
                magic=20261211,
                entry_start=dt_time(9, 3),
                entry_end=dt_time(17, 0),
                disable_ny_blackout=True,
                skip_order_check_on_market=True,
                audit_csv_path=tmp_p / "audit.csv",
            )
            router = MT5OrderRouter(prov, rcfg)
            telemetry = Fase1TelemetryLogger(
                csv_path=tmp_p / "fase1.csv",
                jsonl_path=tmp_p / "fase1.jsonl",
                async_writer=False,
                demo_close_grace_seconds=3.0,
            )

            t_open = datetime(2026, 12, 14, 10, 30, 0, tzinfo=TZ_BRASILIA)
            from core.smc.vwap_smc_engine import VwapSmcSignal
            sig = VwapSmcSignal(
                signal_id="F1_DEMO_01",
                timestamp_sinal=t_open,
                ativo="WINZ26",
                direcao="BUY",
                setup="TENDENCIA_VWAP",
                regime_vwap="ACIMA_VWAP",
                vwap_valor=174900.0,
                dist_vwap_pts=100.0,
                dist_vwap_sigma=0.8,
                htf_zona_confluente="FVG_15M",
                gatilho_tipo="ENGOLFO",
                decisao="EXECUTADO_MERCADO",
                motivo_decisao="CORREDOR_OK",
                preco_referencia=175000.0,
                sl_price=174900.0,
                tp_price=175175.0,
                sl_pontos=100.0,
                tp_pontos=175.0,
                raw_stop_dist_pts=100.0,
                candle_mid_50=174980.0,
                candle_volume=1500.0,
                vol_sma_20=1000.0,
            )
            telemetry.record_signal(
                sig,
                order_timestamp=t_open,
                latency_ms=4.5,
                executed_price=175000.0,
                ticket=901001,
                expect_trade_outcome=True,
            )

            # 1. Grace period (< 3s): mesmo com positions_get=[] (race condition), NÃO finaliza!
            client.open_positions = []
            res_early = telemetry.reconcile_live_broker_closures(
                router, "WINZ26", last_price=175005.0, now=t_open + timedelta(seconds=1.5)
            )
            self.assertEqual(res_early, [])
            self.assertFalse((tmp_p / "fase1.csv").exists())

            # 2. Posição aparece aberta em positions_get -> captura position_id oficial (555123)
            client.open_positions = [
                SimpleNamespace(ticket=555123, identifier=555123, magic=20261211, symbol="WINZ26")
            ]
            res_open = telemetry.reconcile_live_broker_closures(
                router, "WINZ26", last_price=175120.0, now=t_open + timedelta(seconds=4.0)
            )
            self.assertEqual(res_open, [])
            telemetry.update_live_tick(175180.0)
            telemetry.update_live_tick(174970.0)

            # 3. Após grace period, positions_get=[], mas history_deals_get ainda vazio -> NÃO finaliza!
            client.open_positions = []
            client.deals_history = []
            res_wait_deal = telemetry.reconcile_live_broker_closures(
                router, "WINZ26", last_price=175175.0, now=t_open + timedelta(seconds=10.0)
            )
            self.assertEqual(res_wait_deal, [])
            self.assertFalse((tmp_p / "fase1.csv").exists())

            # 4. Chegam 2 deals parciais de saída (1ct @ 175170 + 1ct @ 175180 => preço médio 175175, +175 pts)
            #    + 1 deal distrator de outra posição (position_id=999999) que deve ser ignorado!
            t_close = t_open + timedelta(seconds=15.0)
            mt5_close_sec = int(prov.brt_to_mt5_datetime(t_close).timestamp())
            client.deals_history = [
                SimpleNamespace(
                    ticket=10001, magic=20261211, entry=DEAL_ENTRY_OUT, position_id=999999,
                    price=174500.0, volume=1.0, reason=DEAL_REASON_SL, time=mt5_close_sec, time_msc=mt5_close_sec * 1000, comment="other",
                ),
                SimpleNamespace(
                    ticket=10002, magic=20261211, entry=DEAL_ENTRY_OUT, position_id=555123,
                    price=175170.0, volume=1.0, reason=DEAL_REASON_TP, time=mt5_close_sec, time_msc=mt5_close_sec * 1000, comment="tp1",
                ),
                SimpleNamespace(
                    ticket=10003, magic=20261211, entry=DEAL_ENTRY_OUT, position_id=555123,
                    price=175180.0, volume=1.0, reason=DEAL_REASON_TP, time=mt5_close_sec, time_msc=mt5_close_sec * 1000 + 50, comment="tp2",
                ),
            ]
            res_done = telemetry.reconcile_live_broker_closures(
                router, "WINZ26", last_price=175160.0, now=t_close + timedelta(seconds=1.0)
            )
            self.assertEqual(len(res_done), 1)
            self.assertEqual(res_done[0].motivo_saida, "TP")
            self.assertEqual(res_done[0].resultado_pontos, 175.0)
            self.assertEqual(res_done[0].mfe_pts, 180.0)
            self.assertEqual(res_done[0].mae_pts, 30.0)

            # Uma única linha gravada no CSV e sem duplicação em chamadas subsequentes
            res_repeat = telemetry.reconcile_live_broker_closures(
                router, "WINZ26", last_price=175160.0, now=t_close + timedelta(seconds=2.0)
            )
            self.assertEqual(res_repeat, [])
            rows = load_records(tmp_p / "fase1.csv")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["motivo_saida"], "TP")
            self.assertEqual(float(rows[0]["resultado_pontos"]), 175.0)

            # 5. Segundo trade encerrado manualmente pelo cliente (DEAL_REASON_CLIENT -> ZERAGEM_MANUAL)
            t_open2 = t_open + timedelta(minutes=5)
            sig2 = VwapSmcSignal(**{**sig.__dict__, "signal_id": "F1_DEMO_02", "timestamp_sinal": t_open2})
            telemetry.record_signal(sig2, order_timestamp=t_open2, executed_price=175000.0, ticket=555999, expect_trade_outcome=True)
            t_close2 = t_open2 + timedelta(seconds=20)
            mt5_close2 = int(prov.brt_to_mt5_datetime(t_close2).timestamp())
            client.deals_history.append(
                SimpleNamespace(
                    ticket=10004, magic=20261211, entry=DEAL_ENTRY_OUT, position_id=555999,
                    price=174950.0, volume=1.0, reason=DEAL_REASON_CLIENT, time=mt5_close2, time_msc=mt5_close2 * 1000, comment="manual",
                )
            )
            res_manual = telemetry.reconcile_live_broker_closures(
                router, "WINZ26", last_price=174950.0, now=t_close2 + timedelta(seconds=1.0)
            )
            self.assertEqual(len(res_manual), 1)
            self.assertEqual(res_manual[0].motivo_saida, "ZERAGEM_MANUAL")
            self.assertEqual(res_manual[0].resultado_pontos, -50.0)
            telemetry.close()


class TestFase2AH41FeatureFlags(unittest.TestCase):
    """Valida todas as feature flags estruturais da Fase 2A (perfil H41) sem afetar Fase 1."""

    def test_profile_defaults_and_inviolable_shadow_rules(self):
        # Default puro preserva 100% da Fase 1
        f1 = Fase1Config()
        self.assertFalse(f1.enable_fase2a_h41)
        self.assertEqual(f1.target_pts, 175.0)
        self.assertEqual(f1.max_stop_pts, 150.0)
        self.assertIsNone(f1.morning_max_stop_pts)
        self.assertEqual(f1.effective_max_stop_pts(dt_time(11, 0)), 150.0)
        self.assertEqual(f1.effective_max_stop_pts(dt_time(14, 0)), 150.0)
        self.assertEqual(f1.entry_start_demo, dt_time(9, 3))
        self.assertTrue(f1.allow_stretched_trend_with_htf)
        self.assertFalse(f1.block_htf_fvg_60m)
        self.assertEqual(f1.trend_min_vwap_sustained_bars, 1)

        # Perfil H41 Adaptativo aplica exatamente os critérios validados nos 47 pregões reais
        f2a = Fase1Config().apply_fase2a_h41_profile(use_dedicated_telemetry=True)
        self.assertTrue(f2a.enable_vwap_smc_fase1)
        self.assertTrue(f2a.enable_fase2a_h41)
        self.assertEqual(f2a.entry_start_demo, dt_time(10, 0))
        self.assertEqual(f2a.entry_end_demo, dt_time(17, 0))
        self.assertEqual(f2a.target_pts, 300.0)
        self.assertEqual(f2a.max_stop_pts, 150.0)
        self.assertEqual(f2a.morning_max_stop_pts, 200.0)
        self.assertEqual(f2a.morning_max_stop_until, dt_time(13, 0))
        self.assertEqual(f2a.effective_max_stop_pts(dt_time(10, 0)), 200.0)
        self.assertEqual(f2a.effective_max_stop_pts(dt_time(12, 59)), 200.0)
        self.assertEqual(f2a.effective_max_stop_pts(dt_time(13, 0)), 150.0)
        self.assertEqual(f2a.effective_max_stop_pts(dt_time(16, 30)), 150.0)
        self.assertEqual(f2a.trend_max_dist_pts, 350.0)
        self.assertFalse(f2a.allow_stretched_trend_with_htf)
        self.assertTrue(f2a.block_htf_fvg_60m)
        self.assertEqual(f2a.trend_min_vwap_sustained_bars, 10)
        # Players Americanos permanecem estritamente em Modo Sombra até Fase 2B
        self.assertFalse(f2a.enable_profit_veto)
        self.assertFalse(f2a.enable_profit_target_extender)
        self.assertEqual(f2a.telemetry_csv_path.name, "fase2a_h41_sinais.csv")
        self.assertEqual(f2a.telemetry_jsonl_path.name, "fase2a_h41_sinais.jsonl")

    def test_h41_guards_stretched_trend_fvg60m_and_vwap_sustained(self):
        from core.smc.htf_zone_service import HTFConfluenceResult

        class _StubHTF:
            def __init__(self, tag: str):
                self.tag = tag
            def on_m1_candle_closed(self, candle: Candle) -> None:
                pass
            def find_confluence(self, candle: Candle, direction: str, tolerance_pts: float = 40.0) -> HTFConfluenceResult:
                if self.tag == "NONE":
                    return HTFConfluenceResult(False, "NONE", "NONE")
                return HTFConfluenceResult(True, self.tag, "FVG", timeframe=60 if "60M" in self.tag else 15)

        def _run_trend_sell(cfg: Fase1Config, dist_below_vwap: float, htf_tag: str, sustained_below: int):
            vt = VwapIntradayTracker(min_samples_for_sigma=5, sustained_bars_required=1)
            eng = VwapSmcEngine(symbol="WINZ26", config=cfg, vwap_tracker=vt, htf_service=_StubHTF(htf_tag))
            # Ancora VWAP em 175000 (com desvio-padrão ~150)
            t0 = datetime(2026, 12, 15, 9, 1, tzinfo=TZ_BRASILIA)
            for i in range(10):
                p = 175150.0 if i % 2 == 0 else 174850.0
                vt.update_sample(p, 100.0, t0 + timedelta(seconds=i))

            # Warmup de 21 barras M1; últimas `sustained_below - 1` barras ficam abaixo da VWAP,
            # e as anteriores ficam acima da VWAP para controlar exatamente `sustained_bars`!
            base_px = 175000.0 - dist_below_vwap
            above_count = max(0, 21 - max(1, sustained_below - 1))
            for i in range(20):
                if i < above_count:
                    eng.on_candle_closed(_c1m(i, 175080, 175110, 175050, 175090, vol=1000.0), warmup_only=True)
                else:
                    eng.on_candle_closed(_c1m(i, base_px, base_px + 20, base_px - 20, base_px + 5, vol=1000.0), warmup_only=True)
            # Barra 20 (anterior ao engolfo): bullish abaixo da VWAP
            eng.on_candle_closed(_c1m(20, base_px, base_px + 30, base_px - 10, base_px + 25, vol=1000.0), warmup_only=True)
            # Barra 21: engolfo estrito de baixa com volume >= 1.2x SMA(20) e stop ~70 pts
            c21 = _c1m(21, base_px + 25, base_px + 35, base_px - 35, base_px - 25, vol=1600.0)
            return eng.on_candle_closed(c21, warmup_only=False)

        # 1. TENDENCIA_VWAP esticado (420 pts > 350) COM FVG_15M:
        #    Fase 1 permite; Fase 2A (H41) bloqueia com TENDENCIA_ESTICADA_H41!
        cfg_f1 = Fase1Config(enable_htf_confluence_filter=True)
        sig_f1 = _run_trend_sell(cfg_f1, dist_below_vwap=420.0, htf_tag="FVG_15M", sustained_below=15)
        self.assertEqual(sig_f1[0].decisao, "EXECUTADO_MERCADO")

        cfg_h41 = Fase1Config(enable_htf_confluence_filter=True).apply_fase2a_h41_profile()
        sig_h41_stretch = _run_trend_sell(cfg_h41, dist_below_vwap=420.0, htf_tag="FVG_15M", sustained_below=15)
        self.assertEqual(sig_h41_stretch[0].decisao, "SKIP_ZONA_PROIBIDA")
        self.assertIn("TENDENCIA_ESTICADA_H41", sig_h41_stretch[0].motivo_decisao)

        # 2. TENDENCIA_VWAP <= 350 pts (200 pts) COM FVG_60M: H41 bloqueia com BLOQUEIO_IMA_FVG_60M!
        sig_h41_fvg60 = _run_trend_sell(cfg_h41, dist_below_vwap=200.0, htf_tag="FVG_60M", sustained_below=15)
        self.assertEqual(sig_h41_fvg60[0].decisao, "SKIP_ZONA_PROIBIDA")
        self.assertIn("BLOQUEIO_IMA_FVG_60M", sig_h41_fvg60[0].motivo_decisao)

        # 3. TENDENCIA_VWAP <= 350 pts (200 pts) com apenas 4 candles abaixo da VWAP (< 10m): H41 bloqueia!
        sig_h41_chop = _run_trend_sell(cfg_h41, dist_below_vwap=200.0, htf_tag="FVG_15M", sustained_below=4)
        self.assertEqual(sig_h41_chop[0].decisao, "SKIP_ZONA_PROIBIDA")
        self.assertIn("VWAP_CHOP_SUSTAINED", sig_h41_chop[0].motivo_decisao)

        # 4. TENDENCIA_VWAP <= 350 pts (200 pts), FVG_15M (não 60M), sustained >= 10m: EXECUTA com TP +300 pts!
        sig_h41_ok = _run_trend_sell(cfg_h41, dist_below_vwap=200.0, htf_tag="FVG_15M", sustained_below=12)
        self.assertEqual(sig_h41_ok[0].decisao, "EXECUTADO_MERCADO")
        self.assertEqual(sig_h41_ok[0].tp_pontos, 300.0)

    def test_h41_adaptive_stop_cutoff_morning_200_vs_afternoon_150(self):
        """
        Valida que no H41 Adaptativo:
          - Antes de 13:00 (ex.: fechamento 12:59), stop de 180 pts passa (`<= 200`) e 215 pts vai para `SKIP_STOP_ESTIRADO`.
          - A partir de 13:00 (ex.: fechamento 13:00), o mesmo stop de 180 pts é barrado (`> 150`).
          - Na Fase 1 pura (`morning_max_stop_pts=None`), 180 pts é barrado mesmo às 11:30.
        """
        def _run_engulf_at(cfg: Fase1Config, close_dt: datetime, raw_stop_pts: float):
            vt = VwapIntradayTracker(min_samples_for_sigma=5, sustained_bars_required=1)
            eng = VwapSmcEngine(symbol="WING27", config=cfg, vwap_tracker=vt, htf_service=None)
            t0 = datetime(2026, 12, 16, 9, 1, tzinfo=TZ_BRASILIA)
            for i in range(10):
                vt.update_sample(175150.0 if i % 2 == 0 else 174850.0, 100.0, t0 + timedelta(seconds=i))

            base_px = 174800.0  # -200 pts abaixo da VWAP (<= 350 pts)
            base_open = close_dt - timedelta(minutes=22)
            for i in range(20):
                eng.on_candle_closed(_c1m(i, base_px, base_px + 20, base_px - 20, base_px + 5, vol=1000.0, base_dt=base_open), warmup_only=True)
            # Barra 20 (anterior): bullish pequeno abaixo da VWAP
            eng.on_candle_closed(_c1m(20, base_px, base_px + 25, base_px - 15, base_px + 20, vol=1000.0, base_dt=base_open), warmup_only=True)
            # Barra 21 (fecha exatamente em close_dt): engolfo estrito SELL com (high - close) + 20 == raw_stop_pts
            body_span = raw_stop_pts - cfg.stop_buffer_pts
            c_close = base_px - 25.0
            c_high = c_close + body_span
            c21 = _c1m(21, base_px + 20, c_high, c_close - 5.0, c_close, vol=1600.0, base_dt=base_open)
            self.assertEqual(c21.close_time, close_dt)
            return eng.on_candle_closed(c21, warmup_only=False)

        cfg_h41 = Fase1Config(enable_htf_confluence_filter=False).apply_fase2a_h41_profile()
        cfg_f1 = Fase1Config(enable_htf_confluence_filter=False)

        # 12:59 (< 13:00) com SL=180 pts -> EXECUTADO_MERCADO no H41 adaptativo (TP 300)
        s_morn_ok = _run_engulf_at(cfg_h41, datetime(2026, 12, 16, 12, 59, tzinfo=TZ_BRASILIA), 180.0)
        self.assertEqual(s_morn_ok[0].decisao, "EXECUTADO_MERCADO")
        self.assertEqual(s_morn_ok[0].sl_pontos, 180.0)
        self.assertEqual(s_morn_ok[0].tp_pontos, 300.0)
        self.assertIn("<= 200", s_morn_ok[0].motivo_decisao)

        # 11:30 (< 13:00) com SL=215 pts (> 200) -> SKIP_STOP_ESTIRADO no H41 adaptativo
        s_morn_hi = _run_engulf_at(cfg_h41, datetime(2026, 12, 16, 11, 30, tzinfo=TZ_BRASILIA), 215.0)
        self.assertEqual(s_morn_hi[0].decisao, "SKIP_STOP_ESTIRADO")
        self.assertIn("> 200", s_morn_hi[0].motivo_decisao)

        # 13:00 (>= 13:00) com SL=180 pts (> 150) -> SKIP_STOP_ESTIRADO no H41 adaptativo
        s_aft_skip = _run_engulf_at(cfg_h41, datetime(2026, 12, 16, 13, 0, tzinfo=TZ_BRASILIA), 180.0)
        self.assertEqual(s_aft_skip[0].decisao, "SKIP_STOP_ESTIRADO")
        self.assertIn("> 150", s_aft_skip[0].motivo_decisao)

        # Fase 1 pura às 11:30 com SL=180 pts -> SKIP_STOP_ESTIRADO (> 150)
        s_f1_skip = _run_engulf_at(cfg_f1, datetime(2026, 12, 16, 11, 30, tzinfo=TZ_BRASILIA), 180.0)
        self.assertEqual(s_f1_skip[0].decisao, "SKIP_STOP_ESTIRADO")
        self.assertIn("> 150", s_f1_skip[0].motivo_decisao)

    def test_from_env_parses_adaptive_morning_stop_and_disable_zero(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"ENABLE_FASE2A_H41": "true"}, clear=True):
                cfg_on = Fase1Config.from_env(env_path=env_file)
                self.assertEqual(cfg_on.target_pts, 300.0)
                self.assertEqual(cfg_on.morning_max_stop_pts, 200.0)
                self.assertEqual(cfg_on.morning_max_stop_until, dt_time(13, 0))

            with patch.dict(
                os.environ,
                {"ENABLE_FASE2A_H41": "true", "FASE1_MORNING_MAX_STOP_PTS": "0", "FASE1_TARGET_PTS": "250"},
                clear=True,
            ):
                cfg_off = Fase1Config.from_env(env_path=env_file)
                self.assertEqual(cfg_off.target_pts, 250.0)
                self.assertIsNone(cfg_off.morning_max_stop_pts)


if __name__ == "__main__":
    unittest.main()
