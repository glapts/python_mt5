"""
tests/test_whale_flow_v2.py
Testes unitários e de integração do motor Whale Flow v2 (custo R$ 0) e do
validador offline A/B (`validate_whale_ab.py`).
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.smc.whale_flow_v2 import (
    CrossMarketContext,
    InstitutionalFlowAggregator,
    IntradayStructureTracker,
    NormalizedTapeTrade,
    SMCZoneRepository,
    SMCZoneV2,
    WhaleFlowV2Engine,
    WhaleV2Config,
    classify_broker_v2,
    from_mt5_tick,
    make_passive_defense_fast_config,
    parse_times_trades_text,
)
from validate_whale_ab import (
    infer_ref_date_from_filename,
    make_neutral_v1_cross_market,
    merge_and_deduplicate_file_trades,
    run_ab_validation,
)
from whale_ny_monitor import (
    CrossMarketState,
    SMCZoneContext,
    SMCZonesManager,
    TTRecord,
    WhaleClusterAggregator,
    WhaleDecisionEngine,
    classify_broker,
)
from whale_ny_monitor_v2 import WhaleV2LiveMonitor, _parse_dde_float


def _make_support_repo(eq: float = 166000.0) -> SMCZoneRepository:
    zone = SMCZoneV2(
        zone_id="ZONA_28_SUPORTE_165200",
        zone_type="DEMAND_SUPORTE",
        top=165250.0,
        bottom=165160.0,
        ce_50=165200.0,
        inversion_level=165120.0,
        stop_pts=250.0,
        alvo_pts=400.0,
    )
    return SMCZoneRepository(json_path=None, zones=[zone], dealing_range_eq=eq)


class TestWhaleFlowV2(unittest.TestCase):
    def test_parse_negocios_and_ordem_original_and_rlp(self):
        negocios_csv = "\n".join([
            "Data;Hora;Compradora;Valor;Quantidade;Vendedora;Agressor;Tipo",
            "10/12/2026;11:35:02.200;Morgan;165.220,00;250;XP;Vendedor;Normal",
            "10/12/2026;11:35:01.100;Goldman;165.225,00;300;Genial;Comprador;Normal",
            "10/12/2026;11:35:01.500;XP;165.225,00;500;XP;Comprador;RLP",
        ])
        trades, stats = parse_times_trades_text(negocios_csv)
        self.assertEqual(stats["detected_format"], "NEGOCIOS_COMPLETO")
        self.assertEqual(stats["parsed_trades"], 3)
        self.assertEqual(stats["rlp_count"], 1)
        # Reordenado cronologicamente
        self.assertEqual(trades[0].buyer_broker, "Goldman")
        self.assertEqual(trades[1].trade_type, "RLP")
        self.assertEqual(trades[2].buyer_broker, "Morgan")
        self.assertEqual(trades[2].passive_broker, "Morgan")
        self.assertEqual(trades[2].aggressor_broker, "XP")

        ordem_orig = "15:45:44.090\tGenial\t165.325*\t1.023\t-\tComprador\n"
        t_oo, st_oo = parse_times_trades_text(ordem_orig, ref_date=datetime(2026, 12, 10))
        self.assertEqual(st_oo["detected_format"], "ORDEM_ORIGINAL")
        self.assertEqual(len(t_oo), 1)
        self.assertEqual(t_oo[0].price, 165325.0)
        self.assertEqual(t_oo[0].quantity, 1023)
        self.assertEqual(t_oo[0].buyer_broker, "Genial")
        self.assertEqual(t_oo[0].seller_broker, "")

    def test_broker_hierarchy_and_dll_adapter(self):
        self.assertEqual(classify_broker_v2("Morgan Stanley")[0], "TIER_1_US")
        self.assertEqual(classify_broker_v2("UBS")[0], "TIER_2_GLOBAL")
        self.assertEqual(classify_broker_v2("Genial")[0], "TIER_3_DMA")
        self.assertEqual(classify_broker_v2("Agora")[0], "OUTROS")

        tk = SimpleNamespace(
            timestamp=datetime(2026, 12, 10, 11, 40, 0),
            last=165230.0,
            volume=120.0,
            flags=0x40,
            time_msc=1765366800123,
        )
        tr = from_mt5_tick(tk)
        self.assertEqual(tr.aggressor, "SELL")
        self.assertEqual(tr.price, 165230.0)
        self.assertEqual(tr.quantity, 120)
        self.assertEqual(tr.trade_type, "BOOK")
        self.assertEqual(tr.buyer_broker, "")
        self.assertEqual(tr.seller_broker, "")
        self.assertEqual(tr.trade_id, "1765366800123")

    def test_no_premature_reset_and_atomic_sub20_aggregation(self):
        agg = InstitutionalFlowAggregator()
        t0 = datetime(2026, 12, 10, 11, 35, 0)
        emitted = []
        # 50 ticks atômicos de 10 cts = 500 cts (varredura não deve sumir por ser < 20)
        for i in range(50):
            emitted.extend(
                agg.add_trade(
                    NormalizedTapeTrade(
                        timestamp=t0 + timedelta(milliseconds=i * 10),
                        price=165225.0,
                        quantity=10,
                        aggressor="BUY",
                        buyer_broker="Morgan",
                        seller_broker="XP",
                    )
                )
            )
        self.assertEqual(len(emitted), 1)
        # Snapshot emitido exatamente ao cruzar o piso de 400 cts (sem mutação in-place nos ticks 41..50)
        self.assertEqual(emitted[0].total_quantity, 400)
        self.assertEqual(emitted[0].magnitude, "WHALE_BLOCK")
        self.assertFalse(emitted[0].is_upgrade)

        # Continuação do mesmo burst dentro de 1.5s preserva os 100 cts intermediários (400 + 100 + 600 = 1100)
        emitted.extend(
            agg.add_trade(
                NormalizedTapeTrade(
                    timestamp=t0 + timedelta(milliseconds=900),
                    price=165235.0,
                    quantity=600,
                    aggressor="BUY",
                    buyer_broker="Morgan",
                    seller_broker="Clear",
                )
            )
        )
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[0].total_quantity, 400)
        self.assertFalse(emitted[0].is_upgrade)
        self.assertTrue(emitted[1].is_upgrade)
        self.assertEqual(emitted[1].total_quantity, 1100)
        self.assertEqual(emitted[1].magnitude, "MEGA_CLIMAX")

    def test_passive_absorber_cluster_anchor_poc(self):
        agg = InstitutionalFlowAggregator()
        t0 = datetime(2026, 12, 10, 11, 40, 0)
        passive_clusters = []
        # Vários vendedores agram 500 cts em cima da passiva da Morgan concentrada em 165220
        for i, (seller, px, qty) in enumerate([
            ("XP", 165225.0, 100),
            ("Clear", 165220.0, 200),
            ("Rico", 165220.0, 200),
        ]):
            out = agg.add_trade(
                NormalizedTapeTrade(
                    timestamp=t0 + timedelta(seconds=i * 2),
                    price=px,
                    quantity=qty,
                    aggressor="SELL",
                    buyer_broker="Morgan",
                    seller_broker=seller,
                )
            )
            passive_clusters.extend(c for c in out if c.role == "PASSIVE_ABSORBER")

        self.assertEqual(len(passive_clusters), 1)
        pc = passive_clusters[0]
        self.assertEqual(pc.broker, "Morgan")
        self.assertEqual(pc.side, "BUY")
        self.assertEqual(pc.total_quantity, 500)
        self.assertEqual(pc.poc_price, 165220.0)
        self.assertEqual(pc.anchor_price, 165220.0)

    def test_blocks_genial_screenshot_false_positive_while_v1_fires(self):
        ts = datetime(2026, 12, 10, 15, 45, 44, 90000)
        # v1 intocado dispara Score 80 com macro divergente e sem CHoCH/Delta real
        v1_mgr = SMCZonesManager(json_path="__unused__")
        v1_mgr.zones = [SMCZoneContext("ZONA_28_SUPORTE_165200", "DEMAND_SUPORTE", 165250.0, 165160.0, 165200.0, "BUY", 250.0, 400.0, "")]
        v1_agg = WhaleClusterAggregator()
        v1_eng = WhaleDecisionEngine(v1_mgr)
        tier_v1, weight_v1 = classify_broker("Genial")
        cl_v1 = v1_agg.add_trade(TTRecord(ts, "Genial", 165325.0, 1023, "COMPRA", tier_v1, weight_v1))
        al_v1 = v1_eng.evaluate_cluster(cl_v1, 165325.0, CrossMarketState(), current_time=ts)
        self.assertIsNotNone(al_v1)
        self.assertEqual(al_v1.score, 80)

        # v2 bloqueia por allowed_direction e/ou falta de macro para TIER_3_DMA e falta de CHoCH/Delta real
        repo = _make_support_repo(eq=166000.0)
        eng_v2 = WhaleFlowV2Engine(repo, WhaleV2Config())
        cm = CrossMarketContext(wsp_change_pct=-2.67, wdo_change_pct=0.40, allowed_direction="SHORT_ONLY")
        out = eng_v2.on_trade(
            NormalizedTapeTrade(ts, 165325.0, 1023, "BUY", buyer_broker="Genial", seller_broker=""),
            cm,
        )
        self.assertEqual(out["signals"], [])
        self.assertEqual(out["armed"], [])
        self.assertGreater(eng_v2.rejection_counts.get("ALLOWED_DIRECTION_VETO", 0), 0)

    def test_state_machine_invalidates_breakout_and_triggers_on_real_choch_delta(self):
        repo = _make_support_repo(eq=166000.0)
        cm = CrossMarketContext(allowed_direction="BOTH")

        # Caso 1: venda forte no suporte que ROMPE direto -> NÃO dispara LONG (diferente da v1)
        eng_brk = WhaleFlowV2Engine(repo, WhaleV2Config())
        t0 = datetime(2026, 12, 10, 11, 34, 0)
        eng_brk.on_trade(NormalizedTapeTrade(t0, 165240.0, 50, "SELL", buyer_broker="XP", seller_broker="Morgan"), cm)
        eng_brk.on_trade(NormalizedTapeTrade(t0 + timedelta(minutes=2), 165200.0, 600, "SELL", buyer_broker="XP", seller_broker="Morgan"), cm)
        self.assertEqual(len(eng_brk.armed_setups), 1)
        res_brk = eng_brk.on_trade(NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=20), 165090.0, 100, "SELL", buyer_broker="XP", seller_broker="BofA"), cm)
        self.assertEqual(res_brk["signals"], [])
        self.assertEqual(len(res_brk["invalidated"]), 1)
        self.assertEqual(res_brk["invalidated"][0].status, "INVALIDATED")

        # Caso 2: candle 2m vendedor prévio (165260 -> 165210), Morgan absorve 600 cts em 165220, depois rompe 165260 com Delta positivo
        eng_ok = WhaleFlowV2Engine(repo, WhaleV2Config())
        t_bar = datetime(2026, 12, 10, 11, 34, 5)
        eng_ok.on_trade(NormalizedTapeTrade(t_bar, 165260.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"), cm)
        eng_ok.on_trade(NormalizedTapeTrade(t_bar + timedelta(seconds=90), 165210.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"), cm)
        # Fecha a barra de 11:34 ao entrar em 11:36 e Morgan absorve passivamente em 165220
        t_arm = datetime(2026, 12, 10, 11, 36, 10)
        res_arm = eng_ok.on_trade(NormalizedTapeTrade(t_arm, 165220.0, 600, "SELL", buyer_broker="Morgan", seller_broker="XP"), cm)
        self.assertEqual(res_arm["signals"], [])
        self.assertEqual(len(res_arm["armed"]), 1)
        self.assertEqual(res_arm["armed"][0].defense_price, 165220.0)
        # Sem romper máxima de 165260 ainda não dispara
        res_mid = eng_ok.on_trade(NormalizedTapeTrade(t_arm + timedelta(seconds=12), 165250.0, 80, "BUY", buyer_broker="Goldman", seller_broker="XP"), cm)
        self.assertEqual(res_mid["signals"], [])
        # Rompe 165260 com delta positivo >= 50 -> dispara com âncora exata em 165220
        res_go = eng_ok.on_trade(NormalizedTapeTrade(t_arm + timedelta(seconds=18), 165265.0, 120, "BUY", buyer_broker="Goldman", seller_broker="XP"), cm)
        self.assertEqual(len(res_go["signals"]), 1)
        sig = res_go["signals"][0]
        self.assertEqual(sig.direction, "LONG")
        self.assertEqual(sig.retest_entry_price, 165220.0)
        self.assertEqual(sig.market_entry_price, 165265.0)
        self.assertGreaterEqual(sig.score, 80)

    def test_dde_tracker_radar_spike_and_runtime_json(self):
        repo = _make_support_repo(eq=166000.0)
        tracker = IntradayStructureTracker()
        cm = CrossMarketContext(allowed_direction="LONG_ONLY")
        t0 = datetime(2026, 12, 10, 11, 40, 0)
        tracker.on_dde_sample(t0, 165230.0, agr_vol_buy=1000, agr_vol_sell=1000, agr_neg_buy=200, agr_neg_sell=200)
        # Linha de base: ticket médio = 5 cts
        tracker.on_dde_sample(t0 + timedelta(seconds=30), 165230.0, agr_vol_buy=1100, agr_vol_sell=1100, agr_neg_buy=220, agr_neg_sell=220)
        # Salto súbito 15s depois (fora da janela recente de 10s da base): +500 cts em 10 negócios (ticket médio = 50 cts = 10x base)
        tracker.on_dde_sample(t0 + timedelta(seconds=45), 165220.0, agr_vol_buy=1500, agr_vol_sell=1200, agr_neg_buy=225, agr_neg_sell=225)
        radar = tracker.check_dde_radar_spike(t0 + timedelta(seconds=45), 165220.0, repo, cm)
        self.assertIsNotNone(radar)
        self.assertEqual(radar.direction, "LONG")
        self.assertGreaterEqual(radar.ticket_ratio, 5.0)

        self.assertEqual(_parse_dde_float("170.350"), 170350.0)
        self.assertEqual(_parse_dde_float("-1,90%"), -1.9)
        self.assertEqual(_parse_dde_float("0.25"), 0.25)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump({
                "timestamp": "2026-12-10T11:40:00",
                "ttl_seconds": 120.0,
                "allowed_direction": "SHORT_ONLY",
                "macro_regime": {"sp500_bias": "BEARISH", "di_curve_bias": "STABLE"},
                "basket_regime": {"vale3_petr4_status": "POSITIVE"},
                "active_vetos": ["VETO DE COMPRA"],
            }, tmp)
            tmp_path = tmp.name
        try:
            loaded = CrossMarketContext.from_runtime_json(
                tmp_path,
                dde_overrides={"wdo": 0.45},
                now=datetime(2026, 12, 10, 11, 41, 0),
            )
            self.assertEqual(loaded.allowed_direction, "SHORT_ONLY")
            self.assertEqual(loaded.blue_chips_alignment, "BULLISH")
            self.assertEqual(loaded.wdo_change_pct, 0.45)
        finally:
            os.remove(tmp_path)

    def test_live_monitor_watermark_dedup_keeps_same_ms_trades(self):
        mon = WhaleV2LiveMonitor(zones_path="__unused__", runtime_path="__unused__", enable_dde=False)
        ts = datetime(2026, 12, 10, 11, 42, 0, 500000)
        batch = [
            NormalizedTapeTrade(ts, 165220.0, 250, "BUY", buyer_broker="Morgan", seller_broker="XP"),
            NormalizedTapeTrade(ts, 165220.0, 250, "BUY", buyer_broker="Morgan", seller_broker="XP"),
        ]
        mon.ingest_trades(batch, check_staleness=False, now=ts)
        self.assertEqual(mon.engine.aggregator.get_tier1_summary().aggr_buy_qty, 500)
        # Reenviar exatamente o mesmo clipboard não duplica
        mon.ingest_trades(batch, check_staleness=False, now=ts)
        self.assertEqual(mon.engine.aggregator.get_tier1_summary().aggr_buy_qty, 500)

    def test_ab_validator_retest_fill_and_win(self):
        repo = _make_support_repo(eq=166000.0)
        t0 = datetime(2026, 12, 10, 11, 34, 5)
        trades = [
            # Barra 2m vendedora (165260 -> 165210)
            NormalizedTapeTrade(t0, 165260.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"),
            NormalizedTapeTrade(t0 + timedelta(seconds=90), 165210.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"),
            # Morgan absorve passivamente 600 cts em 165220
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=5), 165220.0, 600, "SELL", buyer_broker="Morgan", seller_broker="XP"),
            # CHoCH 2m + Delta positivo em 165270
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=20), 165270.0, 150, "BUY", buyer_broker="Goldman", seller_broker="XP"),
            # Reteste exato no VWAP/POC 165220
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=45), 165220.0, 25, "SELL", buyer_broker="Clear", seller_broker="Morgan"),
            # Alvo +400 pts (165620 para reteste, 165670 para mercado)
            NormalizedTapeTrade(t0 + timedelta(minutes=6), 165630.0, 30, "BUY", buyer_broker="Morgan", seller_broker="XP"),
            NormalizedTapeTrade(t0 + timedelta(minutes=7), 165680.0, 30, "BUY", buyer_broker="Morgan", seller_broker="XP"),
        ]
        report = run_ab_validation(trades, repo, require_premium_discount=True)
        by_name = {s["name"]: s for s in report["scenarios"]}
        self.assertTrue(report["has_passive_counterparty"])
        self.assertEqual(by_name["V2_TIER1_PASSIVE_RETEST"]["wins"], 1)
        self.assertEqual(by_name["V2_TIER1_PASSIVE_RETEST"]["total_pts"], 400.0)
        self.assertEqual(by_name["V2_INSTITUTIONAL_PASSIVE_RETEST"]["wins"], 1)
        self.assertEqual(by_name["V2_TIER1_MARKET"]["wins"], 1)
        self.assertGreater(by_name["V2_TIER1_RETEST"]["avg_fill_delay_sec"], 0.0)
        self.assertEqual(report["v1_macro_mode"], "NEUTRAL")

    def test_score_below_min_logged_once_and_tier_never_downgraded(self):
        repo = _make_support_repo(eq=166000.0)
        cm = CrossMarketContext(allowed_direction="BOTH")

        # 1. UBS agressor < 1000 cts offline soma 30+25+20=75 < 80 e registra SCORE_BELOW_MIN uma única vez
        eng_score = WhaleFlowV2Engine(repo, WhaleV2Config())
        t0 = datetime(2026, 12, 10, 11, 34, 5)
        eng_score.on_trade(NormalizedTapeTrade(t0, 165260.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"), cm)
        eng_score.on_trade(NormalizedTapeTrade(t0 + timedelta(seconds=90), 165210.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"), cm)
        t_arm = datetime(2026, 12, 10, 11, 36, 10)
        eng_score.on_trade(NormalizedTapeTrade(t_arm, 165220.0, 500, "BUY", buyer_broker="UBS", seller_broker="XP"), cm)
        for step in (15, 20, 25):
            out = eng_score.on_trade(
                NormalizedTapeTrade(t_arm + timedelta(seconds=step), 165270.0 + step, 100, "BUY", buyer_broker="Ideal", seller_broker="XP"),
                cm,
            )
            self.assertEqual(out["signals"], [])
        self.assertEqual(eng_score.rejection_counts.get("SCORE_BELOW_MIN", 0), 1)

        # 2. Cluster TIER_2_GLOBAL maior NÃO rebaixa setup já armado por TIER_1_US
        eng_tier = WhaleFlowV2Engine(repo, WhaleV2Config())
        eng_tier.on_trade(NormalizedTapeTrade(t_arm, 165200.0, 500, "BUY", buyer_broker="Goldman", seller_broker="XP"), cm)
        self.assertEqual(len(eng_tier.armed_setups), 1)
        eng_tier.on_trade(NormalizedTapeTrade(t_arm + timedelta(seconds=10), 165240.0, 800, "BUY", buyer_broker="UBS", seller_broker="XP"), cm)
        self.assertEqual(eng_tier.armed_setups[0].cluster.tier, "TIER_1_US")
        self.assertEqual(eng_tier.armed_setups[0].cluster.total_quantity, 500)
        self.assertEqual(eng_tier.armed_setups[0].defense_price, 165200.0)

    def test_filename_ref_date_overlap_dedup_and_stale_pd_warning(self):
        fb = datetime(2026, 12, 15, 10, 0)
        self.assertEqual(infer_ref_date_from_filename("dia10_10_45_11_16h.txt", fallback=fb), datetime(2026, 12, 10))
        self.assertEqual(infer_ref_date_from_filename("WINZ26_20261203.csv", fallback=fb), datetime(2026, 12, 3))

        ts_dup = datetime(2026, 12, 10, 11, 15, 30, 100000)
        tr_same = NormalizedTapeTrade(ts_dup, 165500.0, 5, "BUY", buyer_broker="XP", seller_broker="Ideal")
        b1 = [
            NormalizedTapeTrade(datetime(2026, 12, 10, 11, 14, 0), 165510.0, 10, "SELL", buyer_broker="UBS", seller_broker="XP"),
            tr_same,
            tr_same,
        ]
        b2 = [
            tr_same,
            tr_same,
            NormalizedTapeTrade(datetime(2026, 12, 10, 11, 16, 0), 165520.0, 15, "BUY", buyer_broker="Morgan", seller_broker="XP"),
        ]
        merged, removed = merge_and_deduplicate_file_trades([b1, b2])
        self.assertEqual(len(merged), 4)
        self.assertEqual(removed, 2)

        cm_neutral = make_neutral_v1_cross_market()
        self.assertEqual(cm_neutral.evaluate_alignment("SHORT")[0], 0)
        self.assertEqual(cm_neutral.evaluate_alignment("LONG")[0], 0)

        # Zona de resistência abaixo do equilibrium (preço dentro da zona) gera alerta de pd_ok_pct=0.0%
        res_below_eq = SMCZoneRepository(
            json_path=None,
            zones=[SMCZoneV2("RES_STALE", "SUPPLY_RESISTENCIA", 165550.0, 165450.0, 165500.0)],
            dealing_range_eq=170000.0,
        )
        rep = run_ab_validation(merged, SMCZoneRepository(json_path=None), zones_by_day={ts_dup.date(): res_below_eq})
        self.assertGreater(rep["day_coverage"]["2026-12-10"]["in_zone_pct"], 0.0)
        self.assertEqual(rep["day_coverage"]["2026-12-10"]["pd_ok_pct"], 0.0)
        self.assertEqual(len(rep["warnings"]), 1)

    def test_emitted_cluster_snapshot_is_isolated_from_inplace_growth(self):
        agg = InstitutionalFlowAggregator()
        t0 = datetime(2026, 12, 10, 11, 35, 0)
        first = agg.add_trade(NormalizedTapeTrade(t0, 165220.0, 500, "BUY", buyer_broker="UBS", seller_broker="XP"))
        self.assertEqual(len(first), 1)
        snap = first[0]
        # Crescimento abaixo do limiar de reemissão NÃO pode mutar o snapshot já emitido
        mid = [
            c for c in agg.add_trade(NormalizedTapeTrade(t0 + timedelta(milliseconds=500), 165225.0, 150, "BUY", buyer_broker="UBS", seller_broker="Clear"))
            if c.broker == "UBS"
        ]
        self.assertEqual(mid, [])
        self.assertEqual(snap.total_quantity, 500)
        self.assertEqual(snap.trades_count, 1)
        self.assertFalse(snap.is_upgrade)
        self.assertEqual(snap._price_volumes, {165220.0: 500})
        # Upgrade formal emite novo snapshot sem alterar o primeiro
        upg = [
            c for c in agg.add_trade(NormalizedTapeTrade(t0 + timedelta(milliseconds=900), 165230.0, 450, "BUY", buyer_broker="UBS", seller_broker="Rico"))
            if c.broker == "UBS"
        ]
        self.assertEqual(len(upg), 1)
        self.assertIsNot(snap, upg[0])
        self.assertEqual(snap.total_quantity, 500)
        self.assertFalse(snap.is_upgrade)
        self.assertEqual(upg[0].total_quantity, 1100)
        self.assertTrue(upg[0].is_upgrade)

    def test_separate_tier1_passive_threshold_and_30s_window(self):
        repo = _make_support_repo(eq=166000.0)
        eng = WhaleFlowV2Engine(repo, WhaleV2Config())
        cm = CrossMarketContext(allowed_direction="BOTH")
        t0 = datetime(2026, 12, 10, 11, 36, 0)

        # Agressão TIER_1_US com 350 cts continua abaixo do piso agressivo (400)
        res_aggr = eng.on_trade(NormalizedTapeTrade(t0, 165220.0, 350, "BUY", buyer_broker="Goldman", seller_broker="XP"), cm)
        self.assertEqual(res_aggr["clusters"], [])

        # Passiva UBS (TIER_2_GLOBAL) com 350 cts continua abaixo de 400
        res_ubs = eng.on_trade(NormalizedTapeTrade(t0 + timedelta(seconds=10), 165220.0, 350, "SELL", buyer_broker="UBS", seller_broker="XP"), cm)
        self.assertEqual(res_ubs["clusters"], [])

        # Passiva TIER_1_US acumula 300 cts ao longo de 20s (acima dos antigos 15s, dentro de 30s)
        t_p = datetime(2026, 12, 10, 11, 37, 0)
        for sec, qty in ((0, 100), (10, 100), (20, 100)):
            out = eng.on_trade(NormalizedTapeTrade(t_p + timedelta(seconds=sec), 165220.0, qty, "SELL", buyer_broker="Morgan", seller_broker="XP"), cm)
        self.assertEqual(len(out["clusters"]), 1)
        self.assertEqual(out["clusters"][0].role, "PASSIVE_ABSORBER")
        self.assertEqual(out["clusters"][0].total_quantity, 300)
        self.assertEqual(len(out["armed"]), 1)

    def test_passive_scenarios_use_structural_stop_and_include_c4_and_c3(self):
        repo = _make_support_repo(eq=166000.0)
        t0 = datetime(2026, 12, 10, 11, 34, 5)
        trades = [
            NormalizedTapeTrade(t0, 165260.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"),
            NormalizedTapeTrade(t0 + timedelta(seconds=90), 165210.0, 20, "SELL", buyer_broker="XP", seller_broker="Clear"),
            # Morgan absorve passivamente 300 cts em 165220
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=5), 165220.0, 300, "SELL", buyer_broker="Morgan", seller_broker="XP"),
            # CHoCH 2m + Delta positivo em 165270
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=20), 165270.0, 150, "BUY", buyer_broker="Ideal", seller_broker="XP"),
            # Reteste exato em 165220
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=45), 165220.0, 25, "SELL", buyer_broker="Clear", seller_broker="Ideal"),
            # Drawdown de -190 pts (165030): estopa SL150 (165070), mas sobrevive no SL estrutural 250 (164970)
            NormalizedTapeTrade(t0 + timedelta(minutes=4), 165030.0, 20, "SELL", buyer_broker="Clear", seller_broker="Ideal"),
            # Alvo +400 pts (165620)
            NormalizedTapeTrade(t0 + timedelta(minutes=6), 165630.0, 25, "BUY", buyer_broker="Ideal", seller_broker="XP"),
        ]
        rep = run_ab_validation(trades, repo, require_premium_discount=True)
        by_name = {s["name"]: s for s in rep["scenarios"]}
        self.assertEqual(by_name["V2_TIER1_RETEST_SL150"]["losses"], 1)
        self.assertEqual(by_name["V2_TIER1_PASSIVE_RETEST"]["wins"], 1)
        self.assertEqual(by_name["V2_INSTITUTIONAL_PASSIVE_RETEST"]["wins"], 1)
        self.assertEqual(by_name["V2_INST_PASSIVE_FAST_PILOT"]["wins"], 1)
        self.assertEqual(by_name["V2_INST_PASSIVE_C3"]["wins"], 1)

        # C3 captura TIER_1_US passivo de 200 cts (tracking offline), enquanto o padrão institucional (300) ignora
        trades_200 = [
            trades[0],
            trades[1],
            NormalizedTapeTrade(t0 + timedelta(minutes=2, seconds=5), 165220.0, 200, "SELL", buyer_broker="Morgan", seller_broker="XP"),
            trades[3],
            trades[4],
            trades[6],
        ]
        rep_200 = run_ab_validation(trades_200, repo, require_premium_discount=True)
        by_200 = {s["name"]: s for s in rep_200["scenarios"]}
        self.assertEqual(by_200["V2_INSTITUTIONAL_PASSIVE_RETEST"]["signals"], 0)
        self.assertEqual(by_200["V2_INST_PASSIVE_C3"]["wins"], 1)

    def test_live_monitor_passive_fast_pilot_runs_parallel_without_double_delta(self):
        cfg_c4 = make_passive_defense_fast_config()
        self.assertTrue(cfg_c4.passive_only)
        self.assertFalse(cfg_c4.require_structure_confirmation)
        self.assertEqual(cfg_c4.min_score, 60)
        self.assertEqual(cfg_c4.min_qty_tier1_passive, 300)
        self.assertEqual(cfg_c4.passive_window_seconds, 30.0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            zones_path = os.path.join(tmp_dir, "zones.json")
            main_log = os.path.join(tmp_dir, "main.json")
            pilot_log = os.path.join(tmp_dir, "pilot.json")
            with open(zones_path, "w", encoding="utf-8") as f:
                json.dump({
                    "dealing_range": {"equilibrium_50": 166000.0},
                    "zonas_fvg": [{
                        "id": "ZONA_28_SUPORTE_165200",
                        "tipo_original": "BULLISH",
                        "top": 165250.0,
                        "bottom": 165160.0,
                        "ce_50": 165200.0,
                        "inversion_level": 165120.0,
                        "stop_sugerido_pts": 250.0,
                        "alvo_sugerido_pts": 400.0,
                    }],
                }, f)

            mon = WhaleV2LiveMonitor(
                zones_path=zones_path,
                runtime_path="__unused__",
                signals_log_path=main_log,
                pilot_signals_log_path=pilot_log,
                enable_dde=False,
                enable_passive_fast_pilot=True,
            )
            ts = datetime(2026, 12, 10, 11, 40, 0)
            # Sem candle 2m/CHoCH nem inversão de delta: motor padrão apenas arma; piloto C4 dispara em paralelo
            sigs = mon.ingest_trades(
                [NormalizedTapeTrade(ts, 165220.0, 300, "SELL", buyer_broker="Morgan", seller_broker="XP")],
                check_staleness=False,
                now=ts,
            )
            self.assertEqual(len(sigs), 1)
            self.assertEqual(sigs[0].setup_kind, "PASSIVE_DEFENSE_FAST")
            self.assertTrue(sigs[0].signal_id.startswith("WV2_FAST_"))
            self.assertEqual(len(mon.engine.emitted_signals), 0)
            self.assertEqual(len(mon.engine.armed_setups), 1)
            self.assertEqual(mon.engine.structure.cumulative_delta, -300.0)
            self.assertFalse(os.path.exists(main_log))
            self.assertTrue(os.path.exists(pilot_log))


if __name__ == "__main__":
    unittest.main()
