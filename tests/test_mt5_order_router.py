"""
tests/test_mt5_order_router.py
========================================================================================
Testes unitários determinísticos das travas físicas e guardrails do `MT5OrderRouter`.
Executa 100% offline usando cliente MT5 simulado (nunca envia ordens reais).
========================================================================================
"""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from core.contract import TZ_BRASILIA
from feeds.mt5_order_router import (
    ACCOUNT_TRADE_MODE_CONTEST,
    ACCOUNT_TRADE_MODE_DEMO,
    ACCOUNT_TRADE_MODE_REAL,
    DEAL_ENTRY_INOUT,
    DEAL_ENTRY_OUT,
    MT5OrderRouter,
    ORDER_FILLING_RETURN,
    ORDER_TIME_DAY,
    ORDER_TIME_SPECIFIED,
    ORDER_TYPE_BUY,
    ORDER_TYPE_BUY_LIMIT,
    ORDER_TYPE_SELL,
    ORDER_TYPE_SELL_LIMIT,
    POSITION_TYPE_BUY,
    POSITION_TYPE_SELL,
    RouterConfig,
    RouterMode,
    SYMBOL_TRADE_EXEMODE_EXCHANGE,
    TRADE_ACTION_DEAL,
    TRADE_ACTION_PENDING,
    TRADE_ACTION_REMOVE,
    TRADE_ACTION_SLTP,
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_INVALID_EXPIRATION,
    TRADE_RETCODE_PLACED,
)
from feeds.mt5_provider import MT5Config, MT5Provider


def _wall_epoch(hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(2026, 12, 11, hour, minute, second, tzinfo=timezone.utc).timestamp())


class _FakeRoutingMT5:
    ACCOUNT_TRADE_MODE_DEMO = ACCOUNT_TRADE_MODE_DEMO
    ACCOUNT_TRADE_MODE_REAL = ACCOUNT_TRADE_MODE_REAL
    TRADE_ACTION_DEAL = TRADE_ACTION_DEAL
    TRADE_ACTION_PENDING = TRADE_ACTION_PENDING
    TRADE_ACTION_REMOVE = TRADE_ACTION_REMOVE
    TRADE_ACTION_SLTP = TRADE_ACTION_SLTP
    ORDER_TYPE_BUY = ORDER_TYPE_BUY
    ORDER_TYPE_SELL = ORDER_TYPE_SELL
    ORDER_TYPE_BUY_LIMIT = ORDER_TYPE_BUY_LIMIT
    ORDER_TYPE_SELL_LIMIT = ORDER_TYPE_SELL_LIMIT
    ORDER_FILLING_RETURN = ORDER_FILLING_RETURN
    ORDER_TIME_DAY = ORDER_TIME_DAY
    ORDER_TIME_SPECIFIED = ORDER_TIME_SPECIFIED
    SYMBOL_TRADE_EXEMODE_EXCHANGE = SYMBOL_TRADE_EXEMODE_EXCHANGE
    POSITION_TYPE_BUY = POSITION_TYPE_BUY
    POSITION_TYPE_SELL = POSITION_TYPE_SELL
    DEAL_ENTRY_OUT = DEAL_ENTRY_OUT
    DEAL_ENTRY_INOUT = DEAL_ENTRY_INOUT
    TRADE_RETCODE_DONE = TRADE_RETCODE_DONE
    TRADE_RETCODE_PLACED = TRADE_RETCODE_PLACED
    TRADE_RETCODE_INVALID_EXPIRATION = TRADE_RETCODE_INVALID_EXPIRATION

    def __init__(
        self,
        trade_mode: int = ACCOUNT_TRADE_MODE_DEMO,
        server: str = "BancoBTGPactual-DEMO",
        term_trade_allowed: bool = True,
        acct_trade_allowed: bool = True,
        broker_connected: bool = True,
        bid: float = 166000.0,
        ask: float = 166005.0,
        last: float | None = None,
        reject_specified_exp: bool = False,
        check_retcode: int = 0,
        check_comment: str = "Done",
        ticks_range: list[SimpleNamespace] | None = None,
    ):
        self.trade_mode = trade_mode
        self.server = server
        self.term_trade_allowed = term_trade_allowed
        self.acct_trade_allowed = acct_trade_allowed
        self.broker_connected = broker_connected
        self.bid = bid
        self.ask = ask
        self.last = last
        self.reject_specified_exp = reject_specified_exp
        self.check_retcode = check_retcode
        self.check_comment = check_comment
        self.ticks_range = list(ticks_range) if ticks_range is not None else []
        self.tick_epoch_s = _wall_epoch(10, 30)
        self.orders: list[SimpleNamespace] = []
        self.positions: list[SimpleNamespace] = []
        self.deals: list[SimpleNamespace] = []
        self.check_calls: list[dict] = []
        self.send_calls: list[dict] = []
        self._next_ticket = 50001

    def initialize(self, path=None, **kwargs):
        return True

    def shutdown(self):
        return None

    def last_error(self):
        return (0, "OK")

    def terminal_info(self):
        return SimpleNamespace(connected=self.broker_connected, trade_allowed=self.term_trade_allowed, name="MT5", company="BTG", path="")

    def account_info(self):
        return SimpleNamespace(login=999001, server=self.server, trade_mode=self.trade_mode, trade_allowed=self.acct_trade_allowed, currency="BRL")

    def symbol_info(self, symbol: str):
        if symbol != "WINZ26":
            return None
        last_val = self.bid if self.last is None else self.last
        return SimpleNamespace(
            name="WINZ26",
            visible=True,
            last=last_val,
            bid=self.bid,
            ask=self.ask,
            point=1.0,
            trade_tick_size=5.0,
            trade_tick_value=1.0,
            trade_stops_level=0,
            trade_exemode=SYMBOL_TRADE_EXEMODE_EXCHANGE,
            filling_mode=0,
            time=self.tick_epoch_s,
        )

    def symbol_select(self, symbol: str, enable: bool):
        return symbol == "WINZ26"

    def symbol_info_tick(self, symbol: str):
        last_val = self.bid if self.last is None else self.last
        return SimpleNamespace(
            time=self.tick_epoch_s,
            time_msc=self.tick_epoch_s * 1000,
            last=last_val,
            bid=self.bid,
            ask=self.ask,
            volume=5,
            volume_real=5.0,
        )

    def copy_ticks_range(self, symbol: str, date_from, date_to, flags: int):
        return tuple(self.ticks_range)

    def orders_get(self, symbol=None):
        return tuple(self.orders)

    def positions_get(self, symbol=None):
        return tuple(self.positions)

    def history_deals_get(self, date_from, date_to):
        return tuple(self.deals)

    def order_check(self, request: dict):
        self.check_calls.append(dict(request))
        if self.reject_specified_exp and request.get("type_time") == ORDER_TIME_SPECIFIED:
            return SimpleNamespace(retcode=TRADE_RETCODE_INVALID_EXPIRATION, comment="Invalid expiration")
        return SimpleNamespace(retcode=self.check_retcode, comment=self.check_comment)

    def order_send(self, request: dict):
        self.send_calls.append(dict(request))
        if request["action"] == TRADE_ACTION_PENDING:
            t = self._next_ticket
            self._next_ticket += 1
            return SimpleNamespace(retcode=TRADE_RETCODE_PLACED, order=t, comment="Placed")
        return SimpleNamespace(retcode=TRADE_RETCODE_DONE, order=request.get("order", 0), comment="Done")


class TestMT5OrderRouter(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.audit_path = Path(self._tmp.name) / "execucoes.csv"
        self.paper_state_path = Path(self._tmp.name) / "paper_state.json"
        self.paper_trades_path = Path(self._tmp.name) / "paper_trades.csv"
        self.t_ok = datetime(2026, 12, 11, 10, 30, 0, tzinfo=TZ_BRASILIA)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_router(self, fake: _FakeRoutingMT5, **cfg_kwargs) -> MT5OrderRouter:
        provider = MT5Provider(config=MT5Config(default_symbol="WINZ26", enable_book=False), client=fake)
        provider.connect()
        cfg_kwargs.setdefault("paper_state_path", self.paper_state_path)
        cfg_kwargs.setdefault("paper_trades_csv_path", self.paper_trades_path)
        cfg = RouterConfig(audit_csv_path=self.audit_path, **cfg_kwargs)
        return MT5OrderRouter(provider=provider, config=cfg)

    def test_physical_lock_blocks_real_contest_and_prd_server_in_demo_mode(self):
        for mode_code, srv, expected_token in (
            (ACCOUNT_TRADE_MODE_REAL, "BancoBTGPactual-PRD", "PHYSICAL_LOCK_BLOCKED_NON_DEMO"),
            (ACCOUNT_TRADE_MODE_CONTEST, "Corretora-Contest", "PHYSICAL_LOCK_BLOCKED_NON_DEMO"),
            (ACCOUNT_TRADE_MODE_DEMO, "BancoBTGPactual-PRD", "PHYSICAL_LOCK_BLOCKED_PRD_SERVER"),
        ):
            fake = _FakeRoutingMT5(trade_mode=mode_code, server=srv)
            router = self._make_router(fake, mode=RouterMode.DEMO_ONLY)
            dec = router.place_limit_order("SIG1", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
            self.assertFalse(dec.accepted)
            self.assertEqual(dec.action, "BLOCKED")
            self.assertIn(expected_token, dec.reason)
            self.assertEqual(len(fake.send_calls), 0)

    def test_blocks_when_algo_trading_disabled(self):
        fake = _FakeRoutingMT5(term_trade_allowed=False)
        router = self._make_router(fake, mode=RouterMode.DEMO_ONLY)
        dec = router.place_limit_order("SIG_OFF", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertFalse(dec.accepted)
        self.assertIn("ALGO_TRADING_DISABLED", dec.reason)
        self.assertEqual(len(fake.send_calls), 0)

    def test_real_1ct_requires_double_unlock_and_caps_at_one_contract(self):
        fake = _FakeRoutingMT5(trade_mode=ACCOUNT_TRADE_MODE_REAL, server="BancoBTGPactual-PRD")
        r_no_env = self._make_router(fake, mode=RouterMode.REAL_1CT, allow_real_trading=False, confirm_real_cli=True)
        self.assertIn("REAL_LOCK_ENV_MISSING", r_no_env.validate_account_safety()[1])

        r_no_cli = self._make_router(fake, mode=RouterMode.REAL_1CT, allow_real_trading=True, confirm_real_cli=False)
        self.assertIn("REAL_LOCK_CLI_MISSING", r_no_cli.validate_account_safety()[1])

        r_2ct = self._make_router(fake, mode=RouterMode.REAL_1CT, allow_real_trading=True, confirm_real_cli=True, contracts=2, max_contracts=2)
        dec_2 = r_2ct.place_limit_order("SIG_R2", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertFalse(dec_2.accepted)
        self.assertIn("REAL_1CT_VOLUME_LOCK", dec_2.reason)

        r_ok = self._make_router(fake, mode=RouterMode.REAL_1CT, allow_real_trading=True, confirm_real_cli=True, contracts=1, max_contracts=1)
        dec_ok = r_ok.place_limit_order("SIG_R1", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertTrue(dec_ok.accepted)
        self.assertEqual(len(fake.send_calls), 1)
        self.assertEqual(fake.send_calls[0]["volume"], 1.0)

    def test_dry_run_checks_without_sending_even_on_real_account(self):
        fake = _FakeRoutingMT5(trade_mode=ACCOUNT_TRADE_MODE_REAL, server="BancoBTGPactual-PRD", term_trade_allowed=False)
        router = self._make_router(fake, mode=RouterMode.DRY_RUN)
        dec = router.place_limit_order("SIG_DRY", "WINZ26", "SHORT", 166030.0, 166180.0, 165930.0, now=self.t_ok)
        self.assertTrue(dec.accepted)
        self.assertEqual(dec.action, "DRY_RUN_OK")
        self.assertEqual(len(fake.check_calls), 1)
        self.assertEqual(len(fake.send_calls), 0)
        self.assertTrue(self.audit_path.is_file())

    def test_valid_demo_limit_order_idempotency_and_expiration_fallback(self):
        fake = _FakeRoutingMT5(reject_specified_exp=True)
        router = self._make_router(fake, mode=RouterMode.DEMO_ONLY, contracts=1)
        dec = router.place_limit_order("FVG_BUY_C10", "WINZ26", "LONG", 165982.0, 165832.0, 166082.0, now=self.t_ok)
        self.assertTrue(dec.accepted)
        self.assertEqual(dec.action, "PENDING_SENT")
        self.assertEqual(dec.price, 165980.0)  # arredondado ao tick de 5 pts
        self.assertEqual(dec.request["type"], ORDER_TYPE_BUY_LIMIT)
        self.assertEqual(dec.request["type_filling"], ORDER_FILLING_RETURN)
        self.assertEqual(dec.request["type_time"], ORDER_TIME_DAY)
        self.assertEqual(len(fake.send_calls), 1)

        # Idempotência bloqueia reenvio do mesmo signal_id
        dup = router.place_limit_order("FVG_BUY_C10", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertFalse(dup.accepted)
        self.assertIn("DUPLICATE_SIGNAL", dup.reason)

    def test_exposure_window_spread_geometry_and_circuit_breaker(self):
        fake = _FakeRoutingMT5(bid=166000.0, ask=166005.0)
        router = self._make_router(fake, mode=RouterMode.DEMO_ONLY, max_daily_stops=3, magic=777)

        # Ordem manual de outro magic NÃO bloqueia o robô
        fake.orders = [SimpleNamespace(ticket=1, magic=999)]
        # Mas blackout de NY (11:30) bloqueia
        t_ny = datetime(2026, 12, 11, 11, 30, 0, tzinfo=TZ_BRASILIA)
        self.assertIn("NY_OPEN_BLACKOUT", router.place_limit_order("S1", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=t_ny).reason)

        # Fora da janela (09:30) bloqueia
        t_early = datetime(2026, 12, 11, 9, 30, 0, tzinfo=TZ_BRASILIA)
        self.assertIn("OUTSIDE_ENTRY_WINDOW", router.place_limit_order("S2", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=t_early).reason)

        # Ordem pendente do mesmo magic bloqueia
        fake.orders = [SimpleNamespace(ticket=2, magic=777)]
        self.assertIn("EXISTING_PENDING_ORDER", router.place_limit_order("S3", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok).reason)
        fake.orders = []

        # Preço já cruzado bloqueia
        self.assertIn("LIMIT_ALREADY_CROSSED", router.place_limit_order("S4", "WINZ26", "LONG", 166010.0, 165860.0, 166110.0, now=self.t_ok).reason)

        # Spread aberto bloqueia
        fake.ask = 166025.0
        self.assertIn("WIDE_SPREAD", router.place_limit_order("S5", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok).reason)
        fake.ask = 166005.0

        # Circuit breaker de 3 stops no broker (ignora stops de outro magic)
        fake.deals = [
            SimpleNamespace(magic=777, entry=DEAL_ENTRY_OUT, profit=-30.0, commission=0.0, swap=0.0, fee=-0.5),
            SimpleNamespace(magic=777, entry=DEAL_ENTRY_OUT, profit=-30.0, commission=0.0, swap=0.0, fee=-0.5),
            SimpleNamespace(magic=999, entry=DEAL_ENTRY_OUT, profit=-50.0, commission=0.0, swap=0.0, fee=-0.5),
        ]
        self.assertEqual(router.get_daily_broker_stats("WINZ26", now=self.t_ok)["stops_count"], 2)
        fake.deals.append(SimpleNamespace(magic=777, entry=DEAL_ENTRY_OUT, profit=-30.0, commission=0.0, swap=0.0, fee=-0.5))
        dec_cb = router.place_limit_order("S6", "WINZ26", "SHORT", 166030.0, 166180.0, 165930.0, now=self.t_ok)
        self.assertFalse(dec_cb.accepted)
        self.assertIn("CIRCUIT_BREAKER_STOPS", dec_cb.reason)

    def test_housekeeping_expires_cancels_and_flattens(self):
        fake = _FakeRoutingMT5()
        router = self._make_router(fake, mode=RouterMode.DEMO_ONLY, order_expiry_minutes=15, magic=777)

        # Ordem criada às 10:10 expira às 10:25
        fake.orders = [SimpleNamespace(ticket=101, magic=777, time_setup=_wall_epoch(10, 10), time_setup_msc=0)]
        ev_exp = router.enforce_housekeeping("WINZ26", now=datetime(2026, 12, 11, 10, 26, tzinfo=TZ_BRASILIA))
        self.assertEqual(len(ev_exp), 1)
        self.assertEqual(ev_exp[0].action, "CANCELLED")
        self.assertEqual(fake.send_calls[-1]["action"], TRADE_ACTION_REMOVE)

        # Às 17:55 cancela pendente e zera posição comprada com ordem SELL
        fake.orders = [SimpleNamespace(ticket=102, magic=777, time_setup=_wall_epoch(17, 40), time_setup_msc=0)]
        fake.positions = [SimpleNamespace(ticket=202, magic=777, type=POSITION_TYPE_BUY, volume=1.0, price_current=166000.0)]
        ev_eod = router.enforce_housekeeping("WINZ26", now=datetime(2026, 12, 11, 17, 55, tzinfo=TZ_BRASILIA))
        self.assertEqual([e.action for e in ev_eod], ["CANCELLED", "FLATTENED"])
        self.assertEqual(fake.send_calls[-1]["action"], TRADE_ACTION_DEAL)
        self.assertEqual(fake.send_calls[-1]["type"], ORDER_TYPE_SELL)
        self.assertEqual(fake.send_calls[-1]["position"], 202)

    def test_max_daily_stops_zero_disables_stop_circuit_breaker(self):
        fake = _FakeRoutingMT5(bid=166000.0, ask=166005.0)
        router = self._make_router(fake, mode=RouterMode.DEMO_ONLY, magic=777)
        self.assertEqual(router.config.max_daily_stops, 0)
        fake.deals = [
            SimpleNamespace(magic=777, entry=DEAL_ENTRY_OUT, profit=-30.0, commission=0.0, swap=0.0, fee=-0.5)
            for _ in range(5)
        ]
        dec = router.place_limit_order("SIG_UNLIM", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertTrue(dec.accepted)
        self.assertEqual(dec.action, "PENDING_SENT")

    def test_breakeven_long_short_idempotency_disabled_and_dry_run(self):
        # Padrão vem desativado (0.0); quando configurado com 70.0: +65 pts não aciona; +70 pts move SL para price_open (0 a 0); já protegido não reenvia
        fake = _FakeRoutingMT5(bid=166065.0, ask=166070.0)
        self.assertEqual(self._make_router(fake, mode=RouterMode.DEMO_ONLY, magic=777).config.breakeven_trigger_pts, 0.0)
        router = self._make_router(fake, mode=RouterMode.DEMO_ONLY, magic=777, breakeven_trigger_pts=70.0)
        self.assertEqual(router.config.breakeven_trigger_pts, 70.0)
        fake.positions = [
            SimpleNamespace(ticket=301, magic=777, type=POSITION_TYPE_BUY, volume=1.0, price_open=166000.0, price_current=166065.0, sl=165850.0, tp=166100.0)
        ]
        self.assertEqual(router.enforce_housekeeping("WINZ26", now=self.t_ok), [])
        self.assertEqual(len(fake.send_calls), 0)

        fake.bid = 166070.0
        fake.ask = 166075.0
        ev_long = router.enforce_housekeeping("WINZ26", now=self.t_ok)
        self.assertEqual(len(ev_long), 1)
        self.assertTrue(ev_long[0].accepted)
        self.assertEqual(ev_long[0].action, "BREAKEVEN_SET")
        self.assertEqual(fake.send_calls[-1]["action"], TRADE_ACTION_SLTP)
        self.assertEqual(fake.send_calls[-1]["position"], 301)
        self.assertEqual(fake.send_calls[-1]["sl"], 166000.0)
        self.assertEqual(fake.send_calls[-1]["tp"], 166100.0)

        fake.positions[0].sl = 166000.0
        fake.bid = 166085.0
        self.assertEqual(router.apply_breakeven("WINZ26", now=self.t_ok), [])
        self.assertEqual(len(fake.send_calls), 1)

        # SHORT: +70 pts no ask move SL para 166000.0; já melhor não piora
        fake.positions = [
            SimpleNamespace(ticket=302, magic=777, type=POSITION_TYPE_SELL, volume=1.0, price_open=166000.0, price_current=165930.0, sl=166150.0, tp=165900.0)
        ]
        fake.bid = 165925.0
        fake.ask = 165935.0
        self.assertEqual(router.apply_breakeven("WINZ26", now=self.t_ok), [])

        fake.ask = 165930.0
        ev_short = router.apply_breakeven("WINZ26", now=self.t_ok)
        self.assertEqual(len(ev_short), 1)
        self.assertEqual(ev_short[0].action, "BREAKEVEN_SET")
        self.assertEqual(fake.send_calls[-1]["sl"], 166000.0)
        self.assertEqual(fake.send_calls[-1]["tp"], 165900.0)

        fake.positions[0].sl = 165995.0
        self.assertEqual(router.apply_breakeven("WINZ26", now=self.t_ok), [])

        # Desativado (breakeven_trigger_pts=0) e DRY_RUN não chamam order_send
        fake.positions[0].sl = 166150.0
        r_off = self._make_router(fake, mode=RouterMode.DEMO_ONLY, magic=777, breakeven_trigger_pts=0.0)
        self.assertEqual(r_off.apply_breakeven("WINZ26", now=self.t_ok), [])
        self.assertEqual(len(fake.send_calls), 2)

        r_dry = self._make_router(fake, mode=RouterMode.DRY_RUN, magic=777, breakeven_trigger_pts=70.0)
        ev_dry = r_dry.apply_breakeven("WINZ26", now=self.t_ok)
        self.assertEqual(len(ev_dry), 1)
        self.assertEqual(ev_dry[0].action, "DRY_RUN_OK")
        self.assertEqual(len(fake.send_calls), 2)

    def test_paper_live_check_modes_and_never_calls_order_send_on_real_prd(self):
        fake = _FakeRoutingMT5(
            trade_mode=ACCOUNT_TRADE_MODE_REAL,
            server="BancoBTGPactual-PRD",
            term_trade_allowed=False,
            check_retcode=10019,
            check_comment="No money",
        )
        r_adv = self._make_router(fake, mode=RouterMode.PAPER_LIVE, paper_check_mode="ADVISORY")
        ok, msg = r_adv.validate_account_safety()
        self.assertTrue(ok)
        self.assertIn("PAPER_LIVE_SAFE", msg)
        self.assertIn("algo_trading=OFF", msg)
        dec_adv = r_adv.place_limit_order("P_ADV", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertTrue(dec_adv.accepted)
        self.assertEqual(dec_adv.action, "PAPER_PENDING")
        self.assertIn("WARN(10019:No money)", dec_adv.reason)
        self.assertEqual(len(fake.check_calls), 1)
        self.assertEqual(len(fake.send_calls), 0)

        # Barreira em runtime impede chamada direta acidental a order_send fora de DEMO_ONLY/REAL_1CT
        with self.assertRaises(RuntimeError):
            r_adv._send_order_or_block(fake, {"action": TRADE_ACTION_PENDING})

        r_strict = self._make_router(
            fake,
            mode=RouterMode.PAPER_LIVE,
            paper_check_mode="STRICT",
            paper_state_path=Path(self._tmp.name) / "strict.json",
        )
        dec_strict = r_strict.place_limit_order("P_STRICT", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertFalse(dec_strict.accepted)
        self.assertEqual(dec_strict.action, "REJECTED")
        self.assertIn("10019", dec_strict.reason)

        fake.check_calls.clear()
        r_off = self._make_router(
            fake,
            mode=RouterMode.PAPER_LIVE,
            paper_check_mode="OFF",
            paper_state_path=Path(self._tmp.name) / "off.json",
        )
        dec_off = r_off.place_limit_order("P_OFF", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertTrue(dec_off.accepted)
        self.assertEqual(len(fake.check_calls), 0)
        self.assertEqual(len(fake.send_calls), 0)

    def test_paper_live_long_trade_through_fill_exposure_and_tp_csv(self):
        fake = _FakeRoutingMT5(
            trade_mode=ACCOUNT_TRADE_MODE_REAL,
            server="BancoBTGPactual-PRD",
            term_trade_allowed=False,
            bid=166000.0,
            ask=166005.0,
        )
        router = self._make_router(
            fake,
            mode=RouterMode.PAPER_LIVE,
            contracts=1,
            paper_fill_mode="TRADE_THROUGH",
            paper_cost_pts=2.5,
            magic=888,
        )
        dec = router.place_limit_order("P_LONG_1", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=self.t_ok)
        self.assertTrue(dec.accepted)
        self.assertEqual(dec.action, "PAPER_PENDING")

        # Bloqueia 2o sinal enquanto ordem virtual está pendente
        dup_exp = router.place_limit_order("P_LONG_2", "WINZ26", "LONG", 165975.0, 165825.0, 166075.0, now=self.t_ok + timedelta(seconds=5))
        self.assertFalse(dup_exp.accepted)
        self.assertIn("EXISTING_PENDING_ORDER", dup_exp.reason)

        # Toque apenas em last == 165980 com ask == 165985 NÃO preenche em TRADE_THROUGH
        fake.bid = 165980.0
        fake.ask = 165985.0
        fake.last = 165980.0
        self.assertEqual(router.enforce_housekeeping("WINZ26", now=self.t_ok + timedelta(minutes=1)), [])
        self.assertEqual(len(router.get_active_orders("WINZ26")), 1)
        self.assertEqual(len(router.get_open_positions("WINZ26")), 0)

        # Ask <= 165980 preenche a limitada em 165980
        fake.bid = 165975.0
        fake.ask = 165980.0
        fake.last = 165980.0
        ev_fill = router.enforce_housekeeping("WINZ26", now=self.t_ok + timedelta(minutes=2))
        self.assertEqual([e.action for e in ev_fill], ["PAPER_FILLED"])
        self.assertEqual(len(router.get_open_positions("WINZ26")), 1)

        # Bloqueia 2o sinal enquanto posição virtual está aberta
        open_exp = router.place_limit_order("P_LONG_3", "WINZ26", "LONG", 165960.0, 165810.0, 166060.0, now=self.t_ok + timedelta(minutes=3))
        self.assertIn("EXISTING_OPEN_POSITION", open_exp.reason)

        # Bid atinge alvo 166080 -> +100 bruto, +97.5 líquido -> R$ +19.50 (1 ct WIN @ R$ 0.20/pt)
        fake.bid = 166080.0
        fake.ask = 166085.0
        fake.last = 166080.0
        ev_tp = router.enforce_housekeeping("WINZ26", now=self.t_ok + timedelta(minutes=4))
        self.assertEqual([e.action for e in ev_tp], ["PAPER_CLOSED"])
        stats = router.get_daily_broker_stats("WINZ26", now=self.t_ok + timedelta(minutes=4))
        self.assertEqual(stats["wins_count"], 1)
        self.assertEqual(stats["stops_count"], 0)
        self.assertEqual(stats["net_pnl_pts"], 97.5)
        self.assertEqual(stats["net_pnl_brl"], 19.5)
        self.assertEqual(len(fake.send_calls), 0)

        with self.paper_trades_path.open("r", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh, delimiter=";"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "GAIN")
        self.assertEqual(rows[0]["net_pts"], "97.50")
        self.assertEqual(rows[0]["net_brl"], "19.50")

    def test_paper_live_short_ticks_slippage_stop_and_circuit_breaker(self):
        fake = _FakeRoutingMT5(trade_mode=ACCOUNT_TRADE_MODE_REAL, server="BancoBTGPactual-PRD", bid=166000.0, ask=166005.0)
        router = self._make_router(
            fake,
            mode=RouterMode.PAPER_LIVE,
            max_daily_stops=1,
            paper_fill_mode="TRADE_THROUGH",
            paper_cost_pts=2.5,
            magic=889,
        )
        dec = router.place_limit_order("P_SH_1", "WINZ26", "SHORT", 166030.0, 166180.0, 165930.0, now=self.t_ok)
        self.assertTrue(dec.accepted)

        # Sequência de ticks rápidos entre polls: fill (bid=166030), favor (+40 pts), stop com slippage de 10 pts (ask=166190)
        t0 = _wall_epoch(10, 30)
        fake.ticks_range = [
            SimpleNamespace(time=t0 + 10, time_msc=(t0 + 10) * 1000, bid=166030.0, ask=166035.0, last=166030.0),
            SimpleNamespace(time=t0 + 15, time_msc=(t0 + 15) * 1000, bid=165985.0, ask=165990.0, last=165990.0),
            SimpleNamespace(time=t0 + 20, time_msc=(t0 + 20) * 1000, bid=166185.0, ask=166190.0, last=166190.0),
        ]
        events = router.enforce_housekeeping("WINZ26", now=self.t_ok + timedelta(seconds=25))
        self.assertEqual([e.action for e in events], ["PAPER_FILLED", "PAPER_CLOSED"])
        stats = router.get_daily_broker_stats("WINZ26", now=self.t_ok + timedelta(seconds=30))
        self.assertEqual(stats["stops_count"], 1)
        self.assertEqual(stats["gross_pnl_pts"], -160.0)
        self.assertEqual(stats["net_pnl_pts"], -162.5)
        self.assertEqual(stats["net_pnl_brl"], -32.5)

        blocked = router.place_limit_order("P_SH_2", "WINZ26", "SHORT", 166030.0, 166180.0, 165930.0, now=self.t_ok + timedelta(minutes=1))
        self.assertFalse(blocked.accepted)
        self.assertIn("CIRCUIT_BREAKER_STOPS", blocked.reason)
        self.assertEqual(len(fake.send_calls), 0)

    def test_paper_live_expiry_touch_only_breakeven_eod_and_persistence(self):
        today = datetime.now(TZ_BRASILIA).date()
        t_start = datetime(today.year, today.month, today.day, 10, 30, 0, tzinfo=TZ_BRASILIA)
        fake = _FakeRoutingMT5(trade_mode=ACCOUNT_TRADE_MODE_REAL, server="BancoBTGPactual-PRD", bid=166000.0, ask=166005.0)
        fake.tick_epoch_s = int(datetime(today.year, today.month, today.day, 10, 30, 0, tzinfo=timezone.utc).timestamp())

        r1 = self._make_router(fake, mode=RouterMode.PAPER_LIVE, order_expiry_minutes=15, breakeven_trigger_pts=50.0, paper_cost_pts=2.5, magic=890)
        r1.place_limit_order("P_EXP", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=t_start)
        # Toque sem trade-through
        fake.bid, fake.ask, fake.last = 165980.0, 165985.0, 165980.0
        r1.enforce_housekeeping("WINZ26", now=t_start + timedelta(minutes=5))
        ev_exp = r1.enforce_housekeeping("WINZ26", now=t_start + timedelta(minutes=16))
        self.assertEqual([e.action for e in ev_exp], ["PAPER_CANCELLED"])
        self.assertIn("TOUCH_ONLY_NO_THROUGH", ev_exp[0].reason)

        # Nova ordem em modo TOUCH + reload do disco na mesma data + breakeven + flatten 17:55
        fake.bid, fake.ask, fake.last = 166000.0, 166005.0, 166000.0
        r2 = self._make_router(fake, mode=RouterMode.PAPER_LIVE, paper_fill_mode="TOUCH", breakeven_trigger_pts=50.0, paper_cost_pts=0.0, magic=890)
        self.assertFalse(r2.place_limit_order("P_EXP", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=t_start + timedelta(minutes=17)).accepted)
        self.assertTrue(r2.place_limit_order("P_EOD", "WINZ26", "LONG", 165980.0, 165830.0, 166080.0, now=t_start + timedelta(minutes=18)).accepted)

        # Recria roteador simulando reinício do terminal Python no mesmo pregão
        r3 = self._make_router(fake, mode=RouterMode.PAPER_LIVE, paper_fill_mode="TOUCH", breakeven_trigger_pts=50.0, paper_cost_pts=0.0, magic=890)
        self.assertTrue(r3.get_paper_summary(now=t_start + timedelta(minutes=19))["resumed"])
        self.assertEqual(len(r3.get_active_orders("WINZ26")), 1)

        fake.bid, fake.ask, fake.last = 165980.0, 165985.0, 165980.0
        self.assertEqual([e.action for e in r3.enforce_housekeeping("WINZ26", now=t_start + timedelta(minutes=20))], ["PAPER_FILLED"])
        fake.bid, fake.ask, fake.last = 166030.0, 166035.0, 166030.0
        self.assertEqual([e.action for e in r3.enforce_housekeeping("WINZ26", now=t_start + timedelta(minutes=21))], ["PAPER_BREAKEVEN_SET"])
        self.assertEqual(r3.get_open_positions("WINZ26")[0].sl, 165980.0)

        t_eod = datetime(today.year, today.month, today.day, 17, 55, 0, tzinfo=TZ_BRASILIA)
        ev_flat = r3.enforce_housekeeping("WINZ26", now=t_eod)
        self.assertEqual([e.action for e in ev_flat], ["PAPER_FLATTENED"])
        self.assertEqual(r3.get_daily_broker_stats("WINZ26", now=t_eod)["net_pnl_pts"], 50.0)

        # Virada de pregão limpa livro intraday e libera contagem diária
        t_next = t_start + timedelta(days=1)
        self.assertEqual(r3.get_daily_broker_stats("WINZ26", now=t_next)["closed_count"], 0)
        self.assertEqual(len(fake.send_calls), 0)

    def test_smoke_test_gate_and_far_price_guardrails(self):
        from scripts.smoke_test_mt5_order_btg import build_far_buy_limit_price, validate_smoke_send_gate

        self.assertEqual(build_far_buy_limit_price(166002.0, 1000.0, 5.0), 165000.0)
        with self.assertRaises(ValueError):
            build_far_buy_limit_price(166000.0, 200.0, 5.0)

        self.assertIn("OFFSET_TOO_CLOSE", validate_smoke_send_gate(ACCOUNT_TRADE_MODE_DEMO, "XP-Demo", 100.0, False, False, True, True)[1])
        self.assertIn("REAL_LOCK_ENV_MISSING", validate_smoke_send_gate(ACCOUNT_TRADE_MODE_REAL, "BancoBTGPactual-PRD", 1000.0, False, True, True, True)[1])
        self.assertIn("REAL_LOCK_CLI_MISSING", validate_smoke_send_gate(ACCOUNT_TRADE_MODE_REAL, "BancoBTGPactual-PRD", 1000.0, True, False, True, True)[1])
        self.assertTrue(validate_smoke_send_gate(ACCOUNT_TRADE_MODE_REAL, "BancoBTGPactual-PRD", 1000.0, True, True, True, True)[0])


if __name__ == "__main__":
    unittest.main()
