"""
scripts/run_abc_study.py
========================================================================================
Executa o Estudo Integrado A, B e C sobre dados 100% reais do MetaTrader 5 BTG com
separação estrita In-Sample (Novembro/2026) vs Out-of-Sample (Outubro/2026) e
custos estimados da B3 (2,5 pts/trade ≈ R$ 0,50/ct e estresse 5,0 pts/trade ≈ R$ 1,00/ct):

  - Bloco A: Calibração de `min_institutional_absorption` no `ExecutionHarness`
             (100, 500, 1.500, 3.000, 5.000, 8.000, 12.000 cts) em spread L1 real
             (BOTH e Orquestrador Cross-Market + CB 2 stops/dia), Nov IS -> Out OOS.
  - Bloco B: Filtragem simétrica (Compra & Venda) de famílias de setups do `SetupEngine`
             (`ALL`, `CORE_CONT_BOS2M_OD5M`, `TREND_BOS_ALL`, `NO_NOISE_1M_SWEEP`)
             em `Base_L1`, `Full_L1` e `Full_CB2_L1`, Nov IS -> Out OOS + custos B3.
  - Bloco C: Validação Out-of-Sample completa em Outubro/2026 (`WINV26` 01..13/10 e
             `WINZ26` 14..30/10, feriado 12/10 excluído, NY Open 10:28-10:35 BRT) de
             `ScalperGlaucio` (S1a..S1g + S1h_TradeThrough_CB3), `SetupEngine` e
             `ExecutionHarness`, além do consolidado Out + Nov/2026.

Saídas:
  - data/relatorios/ESTUDO_ABC_MT5_OUT_NOV_2026.md
  - data/relatorios/resumo_abc_mt5_out_nov_2026.json
  - data/relatorios/trades_abc_mt5_out_nov_2026.csv
========================================================================================
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import sys
import tempfile
import time
import winsound
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

winsound.Beep = lambda *args, **kwargs: None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis.book_analyzer import BookAnalyzer
from analysis.market_structure import MultiTimeframeMarketEngine
from analysis.sp500_macro_filter import SP500MacroFilter
from analysis.tape_reading import TapeReadingAnalyzer
from core.agents.basket_agent import BasketAgent
from core.agents.macro_agent import MacroAgent
from core.agents.orchestrator import Orchestrator
from core.agents.sentinel_agent import SentinelAgent
from core.candle_aggregator import MultiTimeframeCandleAggregator
from core.contract import WIN_SPEC
from core.harness.contracts import CircuitBreakerState, ExecutionMode, RuntimeStateContract, TradingDirection
from core.harness.data_quality_filter import DataQualityConfig, DataQualityFilter
from core.harness.execution_harness import ExecutionHarness
from core.harness.microstructure_filter import MicrostructureFilter
from core.models import AggressorSide, BookLevel, BookSnapshot, Candle, Direction, SetupStatus, Trade
from core.smc.scalper_glaucio import ScalperGlaucio
from feeds.base_feed import FeedConnectionStatus, FeedHealth
from setups.setup_engine import SetupEngine

from scripts.backtest_mt5_nov2026 import (
    POINT_VALUE_5CT,
    TradeResult,
    _direction_allowed,
    _ms_to_hhmmss,
    _utc_wall_dt,
    build_causal_h1_contract,
    make_neutral_runtime,
    simulate_limit_trade,
    simulate_market_trade,
    summarize_trades,
)

CACHE_NOV = ROOT / "data" / "mt5_cache_nov2026"
CACHE_OCT = ROOT / "data" / "mt5_cache_oct2026"
OUT_MD = ROOT / "data" / "relatorios" / "ESTUDO_ABC_MT5_OUT_NOV_2026.md"
OUT_JSON = ROOT / "data" / "relatorios" / "resumo_abc_mt5_out_nov_2026.json"
OUT_CSV = ROOT / "data" / "relatorios" / "trades_abc_mt5_out_nov_2026.csv"

FEE_STD_PTS = 2.5     # ~R$ 0,50/ct ida-e-volta (5 ct = R$ 2,50/trade; emolumentos/registro B3)
FEE_STRESS_PTS = 5.0  # ~R$ 1,00/ct ida-e-volta (5 ct = R$ 5,00/trade; estresse)

ABSORPTION_GRID = (100, 500, 1500, 3000, 5000, 8000, 12000)


def in_window(t: dtime, ny_start: dtime, ny_end: dtime) -> bool:
    if t < dtime(10, 0) or t > dtime(17, 0):
        return False
    return not (ny_start <= t <= ny_end)


def net_metrics(trades: Sequence[TradeResult], fee_pts: float) -> Tuple[float, float, float, float]:
    """Retorna (total_net_pts, exp_net_pts, pf_net, max_dd_net_pts) subtraindo taxa fixa por trade."""
    n = len(trades)
    if n == 0:
        return 0.0, 0.0, 0.0, 0.0
    adj = [t.points - fee_pts for t in trades]
    total = float(sum(adj))
    pos = float(sum(p for p in adj if p > 0))
    neg = float(abs(sum(p for p in adj if p < 0)))
    pf = (pos / neg) if neg > 0 else (999.0 if pos > 0 else 0.0)
    eq = peak = dd = 0.0
    for p in adj:
        eq += p
        if eq > peak:
            peak = eq
        if peak - eq > dd:
            dd = peak - eq
    return round(total, 1), round(total / n, 2), round(pf, 2), round(dd, 1)


def summarize_with_fees(
    variant: str,
    engine: str,
    description: str,
    signals_count: int,
    trades: Sequence[TradeResult],
    all_days: Sequence[str],
    rr_nominal: float,
) -> Dict[str, Any]:
    row = summarize_trades(variant, engine, description, signals_count, trades, all_days, rr_nominal)
    t25, e25, pf25, dd25 = net_metrics(trades, FEE_STD_PTS)
    t50, e50, pf50, dd50 = net_metrics(trades, FEE_STRESS_PTS)
    row.update(
        {
            "net25_pts": t25,
            "net25_exp": e25,
            "net25_pf": pf25,
            "net25_dd": dd25,
            "net25_brl_5ct": round(t25 * POINT_VALUE_5CT, 2),
            "net50_pts": t50,
            "net50_exp": e50,
            "net50_pf": pf50,
            "net50_dd": dd50,
        }
    )
    return row


class FlexibleCrossMarket:
    """Cross-market causal parametrizado pelo contrato vigente de dólar (`WDOX26` ou `WDOZ26`)."""

    def __init__(self, ctx: Any, win_symbols: Sequence[str], wdo_symbol: str):
        self.wdo_symbol = wdo_symbol
        self.cross_symbols = (wdo_symbol, "WSPZ26", "DI1F29", "DI1F31", "PETR4", "VALE3", "ITUB4")
        self.m1_sec: Dict[str, np.ndarray] = {}
        self.m1_close: Dict[str, np.ndarray] = {}
        self.d1_dates: Dict[str, List[date]] = {}
        self.d1_close: Dict[str, List[float]] = {}

        for wsym in win_symbols:
            d_key = f"{wsym}_d1" if f"{wsym}_d1" in ctx.files else "win_d1"
            d_arr = ctx[d_key]
            self.d1_dates[wsym] = [_utc_wall_dt(int(r["time"])).date() for r in d_arr]
            self.d1_close[wsym] = [float(r["close"]) for r in d_arr]

        for sym in self.cross_symbols:
            d_arr = ctx[f"{sym}_d1"]
            self.d1_dates[sym] = [_utc_wall_dt(int(r["time"])).date() for r in d_arr] if len(d_arr) else []
            self.d1_close[sym] = [float(r["close"]) for r in d_arr] if len(d_arr) else []
            m_arr = ctx[f"{sym}_m1"]
            if len(m_arr):
                self.m1_sec[sym] = np.asarray(m_arr["time"], dtype=np.int64) + 60
                self.m1_close[sym] = np.asarray(m_arr["close"], dtype=np.float64)
            else:
                self.m1_sec[sym] = np.array([], dtype=np.int64)
                self.m1_close[sym] = np.array([], dtype=np.float64)

    def prev_close(self, sym: str, day: date) -> Optional[float]:
        prev = None
        for d, c in zip(self.d1_dates.get(sym, []), self.d1_close.get(sym, [])):
            if d < day:
                prev = c
            else:
                break
        return prev

    def latest_close(self, sym: str, ref_sec: int, day_midnight_s: int) -> Optional[float]:
        secs = self.m1_sec.get(sym)
        if secs is None or secs.size == 0:
            return None
        idx = int(np.searchsorted(secs, ref_sec, side="right")) - 1
        if idx < 0 or secs[idx] < day_midnight_s:
            return None
        return float(self.m1_close[sym][idx])

    def build_day_states(
        self,
        day: date,
        day_midnight_s: int,
        m1_close_secs: Sequence[int],
        tmp_dir: Path,
    ) -> Dict[int, RuntimeStateContract]:
        macro = MacroAgent(ttl_seconds=900.0)
        basket = BasketAgent(ttl_seconds=900.0)
        sentinel = SentinelAgent()
        orch = Orchestrator(
            macro_agent=macro,
            basket_agent=basket,
            sentinel_agent=sentinel,
            output_state_path=str(tmp_dir / f"rt_{day.isoformat()}.json"),
            execution_mode=ExecutionMode.FULL_AUTO,
            ttl_seconds=900.0,
        )
        orch._write_state_atomic = lambda _st: None  # type: ignore[method-assign]
        prev = {sym: self.prev_close(sym, day) for sym in self.cross_symbols}
        states: Dict[int, RuntimeStateContract] = {}
        with contextlib.redirect_stdout(io.StringIO()):
            for c_sec in m1_close_secs:
                ts = _utc_wall_dt(c_sec)
                for sym in ("VALE3", "PETR4", "ITUB4"):
                    c = self.latest_close(sym, c_sec, day_midnight_s)
                    pc = prev[sym]
                    if c is not None and pc and pc > 0:
                        basket.update_stock(sym, (c - pc) / pc * 100.0, timestamp=ts)
                for di_sym in ("DI1F29", "DI1F31"):
                    c = self.latest_close(di_sym, c_sec, day_midnight_s)
                    pc = prev[di_sym]
                    if c is not None and pc and pc > 0:
                        bps = (c - pc) * 100.0 if pc < 100.0 else ((c - pc) / pc * 100.0) * 5.0
                        basket.update_di(di_sym, bps, timestamp=ts)
                c_wsp = self.latest_close("WSPZ26", c_sec, day_midnight_s)
                pc_wsp = prev["WSPZ26"]
                if c_wsp is not None and pc_wsp and pc_wsp > 0:
                    macro.update_sp500(price=c_wsp, change_pct=(c_wsp - pc_wsp) / pc_wsp * 100.0, timestamp=ts)
                c_wdo = self.latest_close(self.wdo_symbol, c_sec, day_midnight_s)
                pc_wdo = prev[self.wdo_symbol]
                if c_wdo is not None and pc_wdo and pc_wdo > 0:
                    macro.update_dxy(dxy_val=104.0, change_pct=(c_wdo - pc_wdo) / pc_wdo * 100.0, timestamp=ts)
                states[int(c_sec)] = orch.run_cycle(current_time=ts)
        return states


def load_month_bundle(
    label: str,
    cache_dir: Path,
    wdo_symbol: str,
    ny_start: dtime,
    ny_end: dtime,
    tmp_dir: Path,
) -> Dict[str, Any]:
    meta = json.loads((cache_dir / "meta.json").read_text(encoding="utf-8"))
    ctx = np.load(cache_dir / "context.npz", allow_pickle=False)
    win_symbols = sorted({dm.get("symbol", "WINZ26") for dm in meta["days"]})
    cross = FlexibleCrossMarket(ctx, win_symbols=win_symbols, wdo_symbol=wdo_symbol)

    h1_map: Dict[str, np.ndarray] = {}
    m1_full_map: Dict[str, np.ndarray] = {}
    for wsym in win_symbols:
        h1_map[wsym] = ctx[f"{wsym}_h1"] if f"{wsym}_h1" in ctx.files else ctx["win_h1"]
        if f"{wsym}_m1" in ctx.files:
            m1_full_map[wsym] = ctx[f"{wsym}_m1"]
        else:
            m1_full_map[wsym] = ctx["win_m1_warmup"]

    days_data: List[Dict[str, Any]] = []
    for idx, dm in enumerate(meta["days"]):
        d_str = dm["date"]
        day_obj = date.fromisoformat(d_str)
        wsym = dm.get("symbol", "WINZ26")
        npz = np.load(cache_dir / f"{d_str}.npz", allow_pickle=False)
        arr = {k: npz[k] for k in npz.files}
        npz.close()
        m1_close_secs = [int(s) + 60 for s in arr["m1_sec"]]
        orch_states = cross.build_day_states(day_obj, int(dm["day_midnight_s"]), m1_close_secs, tmp_dir)
        prev_c = cross.prev_close(wsym, day_obj) or float(dm["open"])
        h1_contract = build_causal_h1_contract(h1_map[wsym], day_obj, prev_c)
        h1_contract.ativo = wsym

        # Pré-constrói Candles M1 do próprio pregão
        m_sec = arr["m1_sec"]
        m1_candles = [
            Candle(
                timeframe=1,
                open_time=_utc_wall_dt(int(m_sec[i])),
                close_time=_utc_wall_dt(int(m_sec[i]) + 60),
                open=float(arr["m1_open"][i]),
                high=float(arr["m1_high"][i]),
                low=float(arr["m1_low"][i]),
                close=float(arr["m1_close"][i]),
                volume=float(arr["m1_vol"][i]),
                trades_count=int(arr["m1_trades"][i]),
                buy_volume=float(arr["m1_buy_vol"][i]),
                sell_volume=float(arr["m1_sell_vol"][i]),
                is_closed=True,
            )
            for i in range(len(m_sec))
        ]
        # Warm-up causal estritamente no MESMO contrato (últimas ~1.150 barras M1 anteriores às 09:00)
        midnight_s = int(dm["day_midnight_s"])
        same_contract_prev = [d["m1_candles"] for d in days_data if d["symbol"] == wsym]
        if len(same_contract_prev) >= 2:
            prior_m1 = same_contract_prev[-2] + same_contract_prev[-1]
        else:
            raw_m1 = m1_full_map[wsym]
            slc = raw_m1[raw_m1["time"] < midnight_s][-1150:]
            prior_m1 = [
                Candle(
                    1,
                    _utc_wall_dt(int(r["time"])),
                    _utc_wall_dt(int(r["time"]) + 60),
                    float(r["open"]),
                    float(r["high"]),
                    float(r["low"]),
                    float(r["close"]),
                    volume=float(r["real_volume"]) if float(r["real_volume"]) > 0 else float(r["tick_volume"]),
                    is_closed=True,
                )
                for r in slc
            ]
            if len(same_contract_prev) == 1:
                prior_m1 = prior_m1[-575:] + same_contract_prev[0]

        days_data.append(
            {
                "idx": idx,
                "date": day_obj,
                "date_str": d_str,
                "symbol": wsym,
                "midnight_s": midnight_s,
                "prev_close": prev_c,
                "meta": dm,
                "arr": arr,
                "m1_candles": m1_candles,
                "prior_m1": prior_m1,
                "orch_states": orch_states,
                "h1_contract": h1_contract,
            }
        )
    ctx.close()
    return {
        "label": label,
        "meta": meta,
        "cross": cross,
        "ny_start": ny_start,
        "ny_end": ny_end,
        "days": days_data,
        "day_strs": [d["date_str"] for d in days_data],
    }


# ---------------------------------------------------------------------------
# BLOCO A — Varredura de min_institutional_absorption (ExecutionHarness)
# ---------------------------------------------------------------------------
class _CachedMicroFilter(MicrostructureFilter):
    """MicrostructureFilter com cache por (timestamp, target_price, tolerance) — 100% idêntico."""

    def __init__(self, min_hft_lot: int = 20, min_institutional_absorption: int = 100, window_seconds: int = 30):
        super().__init__(min_hft_lot, min_institutional_absorption, window_seconds)
        self._cache_key: Optional[Tuple[datetime, float, float]] = None
        self._cache_vals: Tuple[int, int] = (0, 0)

    def on_trade(self, price: float, qty: int, aggressor: str, timestamp: datetime):
        self._cache_key = None
        return super().on_trade(price, qty, aggressor, timestamp)

    def evaluate_absorption(self, target_price: float, expected_defense: str, tolerance_pts: float = 100.0):
        last_ts = self.trades_history[-1][0] if self.trades_history else datetime.min
        ck = (last_ts, target_price, tolerance_pts)
        if self._cache_key != ck:
            min_p = target_price - tolerance_pts
            max_p = target_price + tolerance_pts
            tb = ts_q = 0
            for _, p, q, aggr in self.trades_history:
                if min_p <= p <= max_p:
                    if aggr == "BUY":
                        tb += q
                    elif aggr == "SELL":
                        ts_q += q
            self._cache_key = ck
            self._cache_vals = (tb, ts_q)
        else:
            tb, ts_q = self._cache_vals

        if expected_defense == "BUY_DEFENSE":
            return (ts_q >= self.min_institutional_absorption, ts_q, "")
        if expected_defense == "SELL_DEFENSE":
            return (tb >= self.min_institutional_absorption, tb, "")
        return False, 0, ""


def run_block_a(bundle: Dict[str, Any], tmp_dir: Path) -> Dict[str, Tuple[int, List[TradeResult]]]:
    days_data = bundle["days"]
    regimes = [
        ("BOTH", False, 99, (("BOTH_L1", "l1_spread"), ("BOTH_Last", "last_0"))),
        ("ORCH", True, 2, (("ORCH_CB2_L1", "l1_spread"),)),
    ]
    out: Dict[str, Tuple[int, List[TradeResult]]] = {}
    sig_counts: Dict[str, int] = defaultdict(int)
    trades_map: Dict[str, List[TradeResult]] = defaultdict(list)

    for reg_tag, use_orch, max_stops, outputs in regimes:
        t_reg = time.perf_counter()
        for dd in days_data:
            arr = dd["arr"]
            midnight_s = dd["midnight_s"]
            zone_bands = [(z.bottom - 160.0, z.top + 160.0) for z in dd["h1_contract"].zonas_fvg]

            shared_micro = _CachedMicroFilter(min_hft_lot=20, min_institutional_absorption=100)
            harnesses: Dict[int, ExecutionHarness] = {}
            busy_until: Dict[Tuple[str, int], int] = {}
            stops_today: Dict[int, int] = {}
            pending_stops: Dict[int, List[int]] = {}
            has_cd: Dict[int, bool] = {}

            for thr in ABSORPTION_GRID:
                contract = dd["h1_contract"].model_copy(deep=True)
                for z in contract.zonas_fvg:
                    z.touch_count = 0
                h = ExecutionHarness(
                    niveis_contract=contract,
                    runtime_state=make_neutral_runtime(_utc_wall_dt(midnight_s + 9 * 3600), 0, max_stops),
                    mode=ExecutionMode.FULL_AUTO,
                    signals_output_path=str(tmp_dir / f"a_{reg_tag}_{thr}.json"),
                    session_storage_path=None,
                )
                h.microstructure = shared_micro
                h._persist_signals = lambda: None  # type: ignore[method-assign]
                harnesses[thr] = h
                for out_name, _ in outputs:
                    busy_until[(out_name, thr)] = -1
                stops_today[thr] = 0
                pending_stops[thr] = []
                has_cd[thr] = False

            inst_ms = arr["inst_ms"]
            inst_p = arr["inst_price"]
            inst_q = arr["inst_qty"]
            inst_s = arr["inst_side"]
            m_sec = arr["m1_sec"]
            traj_ms, traj_last, traj_bid, traj_ask = arr["traj_ms"], arr["traj_last"], arr["traj_bid"], arr["traj_ask"]

            s_ptr = 0
            inst_len = len(inst_ms)
            m5_buf: List[Candle] = []
            last_cd_sec = -1

            with contextlib.redirect_stdout(io.StringIO()):
                for i in range(len(m_sec)):
                    o_sec = int(m_sec[i])
                    c_sec = o_sec + 60
                    o_ms = (o_sec - midnight_s) * 1000
                    c_ms = (c_sec - midnight_s) * 1000
                    o_dt = _utc_wall_dt(o_sec)
                    c_dt = _utc_wall_dt(c_sec)
                    vwap = float(arr["m1_vwap"][i])
                    base_orch = dd["orch_states"].get(c_sec) if use_orch else None

                    for thr in ABSORPTION_GRID:
                        while pending_stops[thr] and pending_stops[thr][0] <= o_ms:
                            pending_stops[thr].pop(0)
                            stops_today[thr] += 1
                        if base_orch is not None:
                            st = base_orch.model_copy(deep=True)
                            st.circuit_breaker = CircuitBreakerState(
                                daily_stops_count=stops_today[thr],
                                max_daily_stops=max_stops,
                                lockout_active=stops_today[thr] >= max_stops,
                            )
                            if stops_today[thr] >= max_stops:
                                st.trading_enabled = False
                                st.allowed_direction = TradingDirection.NONE
                            harnesses[thr].gatekeeper.update_runtime_state(st)
                        else:
                            harnesses[thr].gatekeeper.update_runtime_state(make_neutral_runtime(o_dt, stops_today[thr], max_stops))

                    while s_ptr < inst_len and int(inst_ms[s_ptr]) <= c_ms:
                        tms = int(inst_ms[s_ptr])
                        t_sec = tms // 1000
                        price = float(inst_p[s_ptr])
                        qty = int(inst_q[s_ptr])
                        sd = int(inst_s[s_ptr])
                        aggr = "BUY" if sd == 1 else ("SELL" if sd == -1 else "UNDEFINED")
                        ts = _utc_wall_dt(midnight_s + tms / 1000.0)
                        shared_micro.on_trade(price, qty, aggr, ts)

                        if 32700 <= t_sec <= 63000:  # 09:05..17:30 BRT
                            near = False
                            for zlo, zhi in zone_bands:
                                if zlo <= price <= zhi:
                                    near = True
                                    break
                            tick_cd = t_sec != last_cd_sec
                            if near or tick_cd:
                                if tick_cd:
                                    last_cd_sec = t_sec
                                for thr in ABSORPTION_GRID:
                                    if not near and not has_cd[thr]:
                                        continue
                                    while pending_stops[thr] and pending_stops[thr][0] <= tms:
                                        pending_stops[thr].pop(0)
                                        stops_today[thr] += 1
                                        rt = harnesses[thr].gatekeeper.runtime_state
                                        if rt is not None and stops_today[thr] >= max_stops:
                                            rt.trading_enabled = False
                                            rt.allowed_direction = TradingDirection.NONE
                                            rt.circuit_breaker.daily_stops_count = stops_today[thr]
                                            rt.circuit_breaker.lockout_active = True
                                    shared_micro.min_institutional_absorption = thr
                                    sig = harnesses[thr].on_tick(price, ts)
                                    if sig is not None:
                                        has_cd[thr] = True
                                        d_str = sig.direction.value
                                        for out_name, cost_mode in outputs:
                                            key = f"A_{out_name}_abs{thr}"
                                            sig_counts[key] += 1
                                            if tms > busy_until[(out_name, thr)]:
                                                sim = simulate_market_trade(
                                                    traj_ms, traj_last, traj_bid, traj_ask,
                                                    start_ms=tms,
                                                    direction=d_str,
                                                    stop_pts=float(sig.risk_points),
                                                    target_pts=float(sig.gain_points),
                                                    cost_mode=cost_mode,
                                                )
                                                if sim is not None:
                                                    e_ms, ex_ms, ep, xp, sl, tp, outc, pts, spr = sim
                                                    busy_until[(out_name, thr)] = ex_ms
                                                    if use_orch and outc == "LOSS":
                                                        pending_stops[thr].append(ex_ms)
                                                        pending_stops[thr].sort()
                                                    trades_map[key].append(
                                                        TradeResult(
                                                            variant=key,
                                                            engine="ExecutionHarness",
                                                            date=dd["date_str"],
                                                            signal_time=_ms_to_hhmmss(tms),
                                                            entry_time=_ms_to_hhmmss(e_ms),
                                                            exit_time=_ms_to_hhmmss(ex_ms),
                                                            direction=d_str,
                                                            setup_name=f"{sig.setup_name.split(' (')[0]} [{dd['symbol']}]",
                                                            entry_price=ep,
                                                            exit_price=xp,
                                                            stop_price=sl,
                                                            target_price=tp,
                                                            outcome=outc,
                                                            points=pts,
                                                            spread_at_entry=spr,
                                                            vwap_at_signal=round(vwap, 2),
                                                        )
                                                    )
                        s_ptr += 1

                    c_obj = dd["m1_candles"][i]
                    for thr in ABSORPTION_GRID:
                        harnesses[thr].on_candle_closed(1, c_obj.open, c_obj.high, c_obj.low, c_obj.close, c_dt)
                    m5_buf.append(c_obj)
                    if c_dt.minute % 5 == 0 and m5_buf:
                        o5 = m5_buf[0].open
                        h5 = max(b.high for b in m5_buf)
                        l5 = min(b.low for b in m5_buf)
                        c5 = m5_buf[-1].close
                        for thr in ABSORPTION_GRID:
                            harnesses[thr].on_candle_closed(5, o5, h5, l5, c5, c_dt)
                        m5_buf.clear()

        print(f"      [{bundle['label']}] Bloco A ({reg_tag}) OK em {time.perf_counter() - t_reg:.1f}s")
        for out_name, _ in outputs:
            for thr in ABSORPTION_GRID:
                key = f"A_{out_name}_abs{thr}"
                out[key] = (sig_counts[key], trades_map[key])
    return out


# ---------------------------------------------------------------------------
# BLOCO B — Famílias simétricas do SetupEngine (respeitando BLOQUEADO)
# ---------------------------------------------------------------------------
def _is_core_cont_bos2m_od5m(name: str) -> bool:
    return (
        "Continuidade em Tendência" in name
        or "(BOS 2m /" in name
        or "(Opening Drive 5m)" in name
    )


def _is_trend_bos_all(name: str) -> bool:
    return _is_core_cont_bos2m_od5m(name) or "(BOS 5m /" in name


def _is_no_noise(name: str) -> bool:
    blocked_tokens = (
        "(CHoCH 1m)",
        "(CHoCH 2m)",
        "Defesa Institucional",
        "(Sweep 1m)",
        "(Sweep 10m)",
        "Sweep em 15m",
        "Sweep em 60m",
    )
    return not any(tok in name for tok in blocked_tokens)


SETUP_FAMILIES: List[Tuple[str, str, Callable[[str], bool]]] = [
    ("ALL", "Todos os setups (sem curadoria)", lambda _n: True),
    ("CORE_CBO", "Continuidade + BOS 2m + Opening Drive 5m (Compra & Venda)", _is_core_cont_bos2m_od5m),
    ("TREND_BOS", "CORE_CBO + BOS 5m (Compra & Venda)", _is_trend_bos_all),
    ("NO_NOISE", "Exclui CHoCH 1m/2m, Defesa 1m e Sweep 1m/10m/15m/60m", _is_no_noise),
]


def run_block_b(bundle: Dict[str, Any]) -> Tuple[Dict[str, Tuple[int, List[TradeResult]]], Dict[str, List[TradeResult]]]:
    days_data = bundle["days"]
    cross: FlexibleCrossMarket = bundle["cross"]
    ny_s, ny_e = bundle["ny_start"], bundle["ny_end"]
    wsp_secs = cross.m1_sec["WSPZ26"]
    wsp_closes = cross.m1_close["WSPZ26"]

    raw_sp: List[Dict[str, Any]] = []
    for dd in days_data:
        arr = dd["arr"]
        midnight_s = dd["midnight_s"]
        structure = MultiTimeframeMarketEngine(asset_spec=WIN_SPEC)
        agg = MultiTimeframeCandleAggregator(on_candle_closed=structure.process_closed_candle)
        for wc in dd["prior_m1"]:
            agg.process_1m_candle(wc)

        flow = TapeReadingAnalyzer(window_seconds=300, asset_spec=WIN_SPEC)
        book = BookAnalyzer(depth_levels=10)
        sp_filter = SP500MacroFilter(preferred_symbol="WSPZ26")
        eng_sp = SetupEngine(mode="FIXO", asset_spec=WIN_SPEC, enable_smc_filters=False)

        inst_ms, inst_p, inst_q, inst_s = arr["inst_ms"], arr["inst_price"], arr["inst_qty"], arr["inst_side"]
        inst_ptr = 0
        inst_len = len(inst_ms)
        day_open = float(dd["meta"]["open"])
        run_hi = run_lo = day_open
        m_sec = arr["m1_sec"]
        wsp_ptr = int(np.searchsorted(wsp_secs, midnight_s, side="left"))

        for i in range(len(m_sec)):
            o_sec = int(m_sec[i])
            c_sec = o_sec + 60
            c_ms = (c_sec - midnight_s) * 1000
            c_dt = _utc_wall_dt(c_sec)

            while inst_ptr < inst_len and int(inst_ms[inst_ptr]) <= c_ms:
                sd = int(inst_s[inst_ptr])
                aggr = AggressorSide.BUY if sd == 1 else (AggressorSide.SELL if sd == -1 else AggressorSide.UNDEFINED)
                flow.add_trade(
                    Trade(
                        trade_id=str(inst_ptr),
                        timestamp=_utc_wall_dt(midnight_s + int(inst_ms[inst_ptr]) / 1000.0),
                        price=float(inst_p[inst_ptr]),
                        quantity=int(inst_q[inst_ptr]),
                        aggressor=aggr,
                    )
                )
                inst_ptr += 1

            cutoff_flow = c_dt - timedelta(seconds=305)
            while len(flow.trades_history) > 1 and flow.trades_history[0].timestamp < cutoff_flow:
                flow.trades_history.popleft()

            while wsp_ptr < len(wsp_secs) and int(wsp_secs[wsp_ptr]) <= c_sec:
                sp_filter.register_tick(float(wsp_closes[wsp_ptr]), _utc_wall_dt(int(wsp_secs[wsp_ptr])), "WSPZ26")
                wsp_ptr += 1

            c_obj = dd["m1_candles"][i]
            cl = c_obj.close
            run_hi = max(run_hi, c_obj.high)
            run_lo = min(run_lo, c_obj.low)
            bid = float(arr["m1_close_bid"][i])
            ask = float(arr["m1_close_ask"][i])
            if bid > 0 and ask >= bid:
                book.update_snapshot(BookSnapshot(timestamp=c_dt, bids=[BookLevel(bid, 10)], asks=[BookLevel(ask, 10)]))

            agg.process_1m_candle(c_obj)
            if run_hi > run_lo:
                structure.seed_session_extremes(day_open, run_hi, run_lo, c_dt)

            if c_dt.time() < dtime(9, 5) or c_dt.time() > dtime(17, 30):
                continue

            setup, _ = eng_sp.evaluate(
                symbol=dd["symbol"],
                current_price=cl,
                timestamp=c_dt,
                structure_engine=structure,
                flow_analyzer=flow,
                book_analyzer=book,
                feed_healthy=True,
                sp500_filter=sp_filter,
            )
            if setup is not None and setup.status != SetupStatus.BLOQUEADO:
                raw_sp.append(
                    {
                        "day_idx": dd["idx"],
                        "c_sec": c_sec,
                        "c_time": c_dt.time(),
                        "c_ms": c_ms,
                        "direction": "LONG" if setup.direction == Direction.COMPRA else "SHORT",
                        "setup_name": setup.setup_name,
                        "stop_pts": float(setup.stop_points or 250.0),
                        "target_pts": float(setup.target_points or 400.0),
                        "close": cl,
                        "vwap": float(arr["m1_vwap"][i]),
                        "spread": (ask - bid) if (bid > 0 and ask >= bid) else 999.0,
                    }
                )
        if (dd["idx"] + 1) % 7 == 0 or (dd["idx"] + 1) == len(days_data):
            print(f"      [{bundle['label']}] SetupEngine: {dd['idx'] + 1}/{len(days_data)} pregões (sinais={len(raw_sp)})")

    modes = [
        ("Base_L1", False, False, False, 99),
        ("Full_L1", True, True, True, 99),
        ("Full_CB2_L1", True, True, True, 2),
    ]
    out: Dict[str, Tuple[int, List[TradeResult]]] = {}
    brk_all: Dict[str, List[TradeResult]] = defaultdict(list)

    for fam_id, _fam_desc, fam_fn in SETUP_FAMILIES:
        for mode_id, use_orch, use_vwap, use_win, max_stops in modes:
            key = f"B_{fam_id}_{mode_id}"
            busy: Dict[int, int] = defaultdict(lambda: -1)
            stops: Dict[int, int] = defaultdict(int)
            sigs = 0
            trs: List[TradeResult] = []
            for s in raw_sp:
                if not fam_fn(s["setup_name"]):
                    continue
                if use_win and not in_window(s["c_time"], ny_s, ny_e):
                    continue
                if use_vwap:
                    if s["spread"] > 10.0:
                        continue
                    if s["direction"] == "LONG" and s["close"] < s["vwap"]:
                        continue
                    if s["direction"] == "SHORT" and s["close"] > s["vwap"]:
                        continue
                dd = days_data[s["day_idx"]]
                if use_orch:
                    st = dd["orch_states"].get(s["c_sec"])
                    if st is None or not st.trading_enabled or not _direction_allowed(st.allowed_direction, s["direction"]):
                        continue
                if stops[s["day_idx"]] >= max_stops:
                    continue
                sigs += 1
                if s["c_ms"] <= busy[s["day_idx"]]:
                    continue
                arr = dd["arr"]
                sim = simulate_market_trade(
                    arr["traj_ms"], arr["traj_last"], arr["traj_bid"], arr["traj_ask"],
                    start_ms=s["c_ms"],
                    direction=s["direction"],
                    stop_pts=s["stop_pts"],
                    target_pts=s["target_pts"],
                    cost_mode="l1_spread",
                )
                if sim is None:
                    continue
                e_ms, ex_ms, ep, xp, sl, tp, outc, pts, spr = sim
                busy[s["day_idx"]] = ex_ms
                if outc == "LOSS":
                    stops[s["day_idx"]] += 1
                tr = TradeResult(
                    variant=key,
                    engine="SetupEngine",
                    date=dd["date_str"],
                    signal_time=_ms_to_hhmmss(s["c_ms"]),
                    entry_time=_ms_to_hhmmss(e_ms),
                    exit_time=_ms_to_hhmmss(ex_ms),
                    direction=s["direction"],
                    setup_name=s["setup_name"],
                    entry_price=ep,
                    exit_price=xp,
                    stop_price=sl,
                    target_price=tp,
                    outcome=outc,
                    points=pts,
                    spread_at_entry=spr,
                    vwap_at_signal=round(s["vwap"], 2),
                )
                trs.append(tr)
                if key == "B_ALL_Base_L1":
                    brk_all[s["setup_name"]].append(tr)
            out[key] = (sigs, trs)
    return out, brk_all


# ---------------------------------------------------------------------------
# BLOCO C — ScalperGlaucio (S1a..S1g + S1h_TradeThrough_CB3)
# ---------------------------------------------------------------------------
SG_SPECS = [
    ("C_S1a_Puro_1m", "ScalperGlaucio puro, ce_50 válido 1 min (toque)", True, 1, False, False, False, False, False, 99),
    ("C_S1b_Puro_15m", "ScalperGlaucio puro, ce_50 válido 15 min (toque)", True, 15, False, False, False, False, False, 99),
    ("C_S1c_DQF_L1", "S1b + DataQualityFilter MT5 L1", True, 15, True, False, False, False, False, 99),
    ("C_S1d_DQF_Delta", "S1c + VWAP tick real + Delta 1m alinhado", True, 15, True, True, False, False, False, 99),
    ("C_S1e_Completo", "S1c + Orquestrador + 10-17h (sem NY Open), toque", True, 15, True, False, True, True, False, 99),
    ("C_S1f_TradeThrough", "S1e com fill trade-through estrito (ask<=ce_50 / bid>=ce_50)", True, 15, True, False, True, True, True, 99),
    ("C_S1g_SemTend_15m", "ScalperGlaucio filter_trend=False, válido 15 min (toque)", False, 15, False, False, False, False, False, 99),
    ("C_S1h_TT_CB3", "S1f Trade-Through + Circuit Breaker máx. 3 stops/dia", True, 15, True, False, True, True, True, 3),
]


def run_block_c_scalper(bundle: Dict[str, Any]) -> Dict[str, Tuple[int, List[TradeResult]]]:
    days_data = bundle["days"]
    ny_s, ny_e = bundle["ny_start"], bundle["ny_end"]
    healthy = FeedHealth(connected=True, source_name="MT5", status=FeedConnectionStatus.CONNECTED, is_flow_available=True, is_book_available=True)
    sig_cache: Dict[bool, List[Dict[str, Any]]] = {}

    for ft in (True, False):
        pool: List[Dict[str, Any]] = []
        for dd in days_data:
            arr = dd["arr"]
            midnight_s = dd["midnight_s"]
            scalper = ScalperGlaucio(
                min_gap_pts=5.0,
                target_pts=100.0,
                stop_pts=150.0,
                filter_trend=ft,
                beep_on_signal=False,
                market_open_time=dtime(9, 3),
            )
            qf = DataQualityFilter(DataQualityConfig())
            cum_vol = 0.0
            m_sec = arr["m1_sec"]
            with contextlib.redirect_stdout(io.StringIO()):
                for i in range(len(m_sec)):
                    o_sec = int(m_sec[i])
                    c_sec = o_sec + 60
                    c_obj = dd["m1_candles"][i]
                    cum_vol += c_obj.volume
                    if c_obj.open_time.time() < dtime(9, 3) or c_obj.open_time.time() > dtime(17, 30):
                        continue
                    bid = float(arr["m1_close_bid"][i]) or None
                    ask = float(arr["m1_close_ask"][i]) or None
                    qf.update_candle(dd["symbol"], c_obj)
                    sigs = scalper.on_candle_closed(c_obj.open_time, c_obj.open, c_obj.high, c_obj.low, c_obj.close, volume=c_obj.volume)
                    if not sigs:
                        continue
                    dqf_ok = qf.evaluate(dd["symbol"], c_obj, bid, ask, cum_vol, c_obj.close_time, healthy, now=c_obj.close_time).approved
                    start_ms = (c_sec - midnight_s) * 1000
                    for sig in sigs:
                        pool.append(
                            {
                                "day_idx": dd["idx"],
                                "c_sec": c_sec,
                                "c_time": c_obj.close_time.time(),
                                "start_ms": start_ms,
                                "direction": sig.direction,
                                "signal_type": sig.signal_type,
                                "ce_50": sig.ce_50,
                                "stop_price": sig.stop_price,
                                "target_price": sig.target_price,
                                "dqf_ok": dqf_ok,
                                "delta_1m": c_obj.buy_volume - c_obj.sell_volume,
                                "close": c_obj.close,
                                "vwap": float(arr["m1_vwap"][i]),
                            }
                        )
        sig_cache[ft] = pool

    out: Dict[str, Tuple[int, List[TradeResult]]] = {}
    for v_name, _desc, ft, exp_min, use_dqf, use_delta, use_orch, use_win, strict_tt, max_stops in SG_SPECS:
        busy: Dict[int, int] = defaultdict(lambda: -1)
        stops: Dict[int, int] = defaultdict(int)
        sig_cnt = 0
        trs: List[TradeResult] = []
        for s in sig_cache[ft]:
            if use_win and not in_window(s["c_time"], ny_s, ny_e):
                continue
            if use_dqf and not s["dqf_ok"]:
                continue
            if use_delta:
                if s["direction"] == "LONG" and not (s["delta_1m"] > 0 and s["close"] > s["vwap"]):
                    continue
                if s["direction"] == "SHORT" and not (s["delta_1m"] < 0 and s["close"] < s["vwap"]):
                    continue
            dd = days_data[s["day_idx"]]
            if use_orch:
                st = dd["orch_states"].get(s["c_sec"])
                if st is None or not st.trading_enabled or not _direction_allowed(st.allowed_direction, s["direction"]):
                    continue
            if stops[s["day_idx"]] >= max_stops:
                continue
            sig_cnt += 1
            if s["start_ms"] <= busy[s["day_idx"]]:
                continue
            arr = dd["arr"]
            sim = simulate_limit_trade(
                arr["traj_ms"], arr["traj_last"], arr["traj_bid"], arr["traj_ask"],
                start_ms=s["start_ms"],
                expire_ms=s["start_ms"] + exp_min * 60 * 1000,
                direction=s["direction"],
                limit_price=s["ce_50"],
                stop_price=s["stop_price"],
                target_price=s["target_price"],
                strict_through=strict_tt,
            )
            if sim is None:
                continue
            f_ms, ex_ms, ep, xp, sl, tp, outc, pts, spr = sim
            busy[s["day_idx"]] = ex_ms
            if outc == "LOSS":
                stops[s["day_idx"]] += 1
            trs.append(
                TradeResult(
                    variant=v_name,
                    engine="ScalperGlaucio",
                    date=dd["date_str"],
                    signal_time=_ms_to_hhmmss(s["start_ms"]),
                    entry_time=_ms_to_hhmmss(f_ms),
                    exit_time=_ms_to_hhmmss(ex_ms),
                    direction=s["direction"],
                    setup_name=s["signal_type"],
                    entry_price=ep,
                    exit_price=xp,
                    stop_price=sl,
                    target_price=tp,
                    outcome=outc,
                    points=pts,
                    spread_at_entry=spr,
                    vwap_at_signal=round(s["vwap"], 2),
                )
            )
        out[v_name] = (sig_cnt, trs)
    return out


def _fmt_pf(v: float) -> str:
    return "∞" if v >= 900 else f"{v:.2f}"


def _build_compare_table(rows_nov: Dict[str, Dict[str, Any]], rows_oct: Dict[str, Dict[str, Any]], rows_all: Dict[str, Dict[str, Any]], keys: Sequence[str]) -> List[str]:
    lines = [
        "| Variante | Nov IS (TRD / WR% / Bruto / Líq 2,5 / PF) | Out OOS (TRD / WR% / Bruto / Líq 2,5 / PF) | **Out+Nov** TRD | **WR%** | **Bruto (pts)** | **Líq -2,5 pts** | **R$ Líq (5ct)** | **PF Líq 2,5** | **DD Líq 2,5** | **Líq -5,0 pts** |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for k in keys:
        rn, ro, ra = rows_nov[k], rows_oct[k], rows_all[k]
        s_nov = f"{rn['trades']} / {rn['win_rate_pct']:.1f}% / {rn['total_pts']:+.0f} / {rn['net25_pts']:+.0f} / {_fmt_pf(rn['net25_pf'])}"
        s_oct = f"{ro['trades']} / {ro['win_rate_pct']:.1f}% / {ro['total_pts']:+.0f} / {ro['net25_pts']:+.0f} / {_fmt_pf(ro['net25_pf'])}"
        lines.append(
            f"| `{k}` | {s_nov} | {s_oct} | {ra['trades']} | **{ra['win_rate_pct']:.2f}%** | "
            f"{ra['total_pts']:+.0f} | **{ra['net25_pts']:+.0f}** | R$ {ra['net25_brl_5ct']:+,.0f} | "
            f"{_fmt_pf(ra['net25_pf'])} | {ra['net25_dd']:.0f} | {ra['net50_pts']:+.0f} |"
        )
    return lines


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="mt5_abc_") as tmp_str:
        tmp_dir = Path(tmp_str)
        print("Carregando Outubro/2026 (OOS) e Novembro/2026 (IS)...")
        b_oct = load_month_bundle("OUT_OOS", CACHE_OCT, wdo_symbol="WDOX26", ny_start=dtime(10, 28), ny_end=dtime(10, 35), tmp_dir=tmp_dir)
        b_nov = load_month_bundle("NOV_IS", CACHE_NOV, wdo_symbol="WDOZ26", ny_start=dtime(11, 28), ny_end=dtime(11, 35), tmp_dir=tmp_dir)
        all_days = b_oct["day_strs"] + b_nov["day_strs"]
        total_ticks = int(b_oct["meta"]["total_raw_ticks"]) + int(b_nov["meta"]["total_raw_ticks"])
        print(
            f"Pronto em {time.perf_counter() - t0:.1f}s | "
            f"OUT={len(b_oct['days'])} pregões ({b_oct['meta']['total_raw_ticks']:,} ticks) | "
            f"NOV={len(b_nov['days'])} pregões ({b_nov['meta']['total_raw_ticks']:,} ticks) | "
            f"TOTAL={len(all_days)} pregões ({total_ticks:,} ticks reais)."
        )

        ta = time.perf_counter()
        print("\n[BLOCO A] Varrendo min_institutional_absorption no ExecutionHarness (7 limiares x 3 regimes x 2 meses)...")
        a_oct = run_block_a(b_oct, tmp_dir)
        a_nov = run_block_a(b_nov, tmp_dir)
        print(f"          Concluído em {time.perf_counter() - ta:.1f}s.")

        tb = time.perf_counter()
        print("\n[BLOCO B] Avaliando famílias simétricas do SetupEngine (respeitando BLOQUEADO) em Out OOS e Nov IS...")
        b_res_oct, brk_oct = run_block_b(b_oct)
        b_res_nov, brk_nov = run_block_b(b_nov)
        print(f"          Concluído em {time.perf_counter() - tb:.1f}s.")

        tc = time.perf_counter()
        print("\n[BLOCO C] Validando ScalperGlaucio (S1a..S1h) em Out OOS e Nov IS...")
        c_oct = run_block_c_scalper(b_oct)
        c_nov = run_block_c_scalper(b_nov)
        print(f"          Concluído em {time.perf_counter() - tc:.1f}s.")

    rows_nov: Dict[str, Dict[str, Any]] = {}
    rows_oct: Dict[str, Dict[str, Any]] = {}
    rows_all: Dict[str, Dict[str, Any]] = {}
    all_trades: List[TradeResult] = []

    def _register(res_nov, res_oct, engine: str, rr: float, keys: Sequence[str]):
        for k in keys:
            sn, tn = res_nov[k]
            so, to = res_oct[k]
            comb = to + tn  # ordem cronológica: outubro -> novembro
            rows_nov[k] = summarize_with_fees(k, engine, k, sn, tn, b_nov["day_strs"], rr)
            rows_oct[k] = summarize_with_fees(k, engine, k, so, to, b_oct["day_strs"], rr)
            rows_all[k] = summarize_with_fees(k, engine, k, so + sn, comb, all_days, rr)
            all_trades.extend(comb)

    a_keys = [f"A_{reg}_abs{thr}" for reg in ("BOTH_L1", "BOTH_Last", "ORCH_CB2_L1") for thr in ABSORPTION_GRID]
    b_keys = [f"B_{fid}_{mid}" for fid, _, _ in SETUP_FAMILIES for mid in ("Base_L1", "Full_L1", "Full_CB2_L1")]
    c_keys = [sp[0] for sp in SG_SPECS]

    _register(a_nov, a_oct, "ExecutionHarness", 1.60, a_keys)
    _register(b_res_nov, b_res_oct, "SetupEngine", 1.60, b_keys)
    _register(c_nov, c_oct, "ScalperGlaucio", 0.67, c_keys)

    # Top setups individuais combinados (Out + Nov) em B_ALL_Base_L1
    all_setup_names = sorted(set(brk_oct.keys()) | set(brk_nov.keys()))
    setup_comp_lines = [
        "| Setup (`B_ALL_Base_L1`, Spread L1 Real) | Nov IS (TRD / WR% / Bruto) | Out OOS (TRD / WR% / Bruto) | **Out+Nov** TRD | **WR%** | **Bruto (pts)** | **Líq -2,5 pts** | **PF Líq** |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    ranked_setups = sorted(all_setup_names, key=lambda n: -(len(brk_oct.get(n, [])) + len(brk_nov.get(n, []))))
    for sname in ranked_setups[:18]:
        tn = brk_nov.get(sname, [])
        to = brk_oct.get(sname, [])
        tc_list = to + tn
        rn = summarize_with_fees(sname, "Setup", sname, len(tn), tn, b_nov["day_strs"], 1.60)
        ro = summarize_with_fees(sname, "Setup", sname, len(to), to, b_oct["day_strs"], 1.60)
        ra = summarize_with_fees(sname, "Setup", sname, len(tc_list), tc_list, all_days, 1.60)
        setup_comp_lines.append(
            f"| `{sname}` | {rn['trades']} / {rn['win_rate_pct']:.1f}% / {rn['total_pts']:+.0f} | "
            f"{ro['trades']} / {ro['win_rate_pct']:.1f}% / {ro['total_pts']:+.0f} | "
            f"{ra['trades']} | **{ra['win_rate_pct']:.1f}%** | {ra['total_pts']:+.0f} | **{ra['net25_pts']:+.0f}** | {_fmt_pf(ra['net25_pf'])} |"
        )

    md_lines = [
        "# Estudo A, B e C — Calibração MT5, Custos B3 e Validação Out-of-Sample (Out + Nov/2026)",
        "",
        f"- **Gerado em:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- **Servidor MT5:** `{b_oct['meta'].get('server') or b_nov['meta'].get('server')}`",
        f"- **Outubro/2026 (Out-of-Sample):** `{len(b_oct['days'])}` pregões (`2026-10-01` → `2026-10-30`, feriado `12/10` excluído) | `WINV26` (`01..13/10`) → `WINZ26` (`14..30/10`) | Dólar: `WDOX26` | NY Open blackout: `10:28–10:35 BRT` | **{b_oct['meta']['total_raw_ticks']:,} ticks reais**",
        f"- **Novembro/2026 (In-Sample):** `{len(b_nov['days'])}` pregões (`2026-11-03` → `2026-11-30`, feriados `02/11` e `20/11` excluídos) | `WINZ26` | Dólar: `WDOZ26` | NY Open blackout: `11:28–11:35 BRT` | **{b_nov['meta']['total_raw_ticks']:,} ticks reais**",
        f"- **Total consolidado:** **{len(all_days)} pregões reais** | **{total_ticks:,} ticks `COPY_TICKS_TRADE`**",
        "- **Custos estimados B3 (ida-e-volta por operação):** padrão **`-2,5 pts/trade`** (`~R$ 0,50/ct` → `R$ 2,50` em 5 ct) e estresse **`-5,0 pts/trade`** (`~R$ 1,00/ct` → `R$ 5,00` em 5 ct), aplicados **em cima** do spread L1 real (`Bid`/`Ask`).",
        "- **Sem salto artificial de rolagem:** cada pregão utiliza `H1`, `D1` e warm-up `M1` (2 pregões anteriores) estritamente do **mesmo** contrato vigente.",
        "",
        "## Bloco A — Calibração de `min_institutional_absorption` (`ExecutionHarness`, R:R 1,60)",
        "",
        *(_build_compare_table(rows_nov, rows_oct, rows_all, a_keys)),
        "",
        "## Bloco B — Famílias Simétricas do `SetupEngine` (Compra & Venda, Spread L1 Real, R:R 1,60)",
        "",
        *(_build_compare_table(rows_nov, rows_oct, rows_all, b_keys)),
        "",
        "### Top 18 Setups Individuais — Nov IS vs Out OOS (`B_ALL_Base_L1`)",
        "",
        *setup_comp_lines,
        "",
        "## Bloco C — `ScalperGlaucio` Out-of-Sample & Custos B3 (Alvo 100 / Stop 150, Break-even bruto = 60,0%)",
        "",
        "*(Nota: com `-2,5 pts` de taxa B3, o break-even efetivo sobe de `60,0%` para `61,0%`; com `-5,0 pts`, para `62,0%`.)*",
        "",
        *(_build_compare_table(rows_nov, rows_oct, rows_all, c_keys)),
    ]

    OUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    OUT_JSON.write_text(
        json.dumps(
            {
                "oct_meta": {k: v for k, v in b_oct["meta"].items() if k != "days"},
                "nov_meta": {k: v for k, v in b_nov["meta"].items() if k != "days"},
                "fee_std_pts": FEE_STD_PTS,
                "fee_stress_pts": FEE_STRESS_PTS,
                "nov_is": rows_nov,
                "oct_oos": rows_oct,
                "combined": rows_all,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with OUT_CSV.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["variant", "engine", "date", "signal_time", "entry_time", "exit_time", "direction", "setup_name",
                    "entry_price", "exit_price", "stop_price", "target_price", "outcome", "points_gross", "points_net25", "points_net50", "spread_at_entry"])
        for t in all_trades:
            w.writerow([t.variant, t.engine, t.date, t.signal_time, t.entry_time, t.exit_time, t.direction, t.setup_name,
                        f"{t.entry_price:.1f}", f"{t.exit_price:.1f}", f"{t.stop_price:.1f}", f"{t.target_price:.1f}",
                        t.outcome, f"{t.points:.1f}", f"{t.points - FEE_STD_PTS:.1f}", f"{t.points - FEE_STRESS_PTS:.1f}", f"{t.spread_at_entry:.1f}"])

    print("\n" + "=" * 124)
    print(f"{'VARIANTE':<24} | {'NOV (N/WR/L2.5)':<20} | {'OUT (N/WR/L2.5)':<20} | {'ALL_N':>5} {'WR%':>6} {'BRUTO':>8} {'LIQ2.5':>8} {'PF2.5':>5} {'DD2.5':>6} {'LIQ5.0':>8}")
    print("-" * 124)
    for group in (a_keys, b_keys, c_keys):
        for k in group:
            rn, ro, ra = rows_nov[k], rows_oct[k], rows_all[k]
            sn = f"{rn['trades']:>3}/{rn['win_rate_pct']:>4.1f}%/{rn['net25_pts']:>+7.0f}"
            so = f"{ro['trades']:>3}/{ro['win_rate_pct']:>4.1f}%/{ro['net25_pts']:>+7.0f}"
            print(f"{k:<24} | {sn:<20} | {so:<20} | {ra['trades']:>5} {ra['win_rate_pct']:>5.1f}% {ra['total_pts']:>+8.0f} {ra['net25_pts']:>+8.0f} {_fmt_pf(ra['net25_pf']):>5} {ra['net25_dd']:>6.0f} {ra['net50_pts']:>+8.0f}")
        print("-" * 124)
    print(f"[OK] Estudo A/B/C concluído em {time.perf_counter() - t0:.1f}s -> {OUT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
