"""
scripts/backtest_mt5_nov2026.py
========================================================================================
Backtest histórico determinístico de NOVEMBRO/2026 (19 pregões reais da B3, excluindo
finais de semana e feriados de 02/11 Finados e 20/11 Consciência Negra) usando 100% de
dados reais extraídos do MetaTrader 5 (`data/mt5_cache_nov2026/`):
  - Ticks reais `COPY_TICKS_TRADE` (`WINZ26`) com agressão nativa `BUY`/`SELL`
  - Melhor `Bid`/`Ask` (L1) e spread real em cada negócio
  - VWAP Diária exata acumulada tick-a-tick
  - Cross-market `M1` real (`WDOZ26`, `WSPZ26`, `DI1F29`, `DI1F31`, `PETR4`, `VALE3`, `ITUB4`)
  - Zonas `H1` e Dealing Range gerados de forma estritamente causal (`close_time <= D 09:00`)

Motores oficiais avaliados (sem alterar suas regras internas e sem gravar em `data/*.json`):
  1. ScalperGlaucio (`core/smc/scalper_glaucio.py`) + `DataQualityFilter`
  2. SetupEngine / 8 Setups SMC MTF (`setups/setup_engine.py`) + `TapeReadingAnalyzer` + `SP500MacroFilter`
  3. ExecutionHarness (`core/harness/execution_harness.py`) + `MicrostructureFilter` + `Orchestrator`
  4. B3OpeningDrive (`core/smc/b3_opening_drive.py` via `WhaleNYMonitor.ingest_opening_snapshot`)
  5. WhaleFlowV2 (`core/smc/whale_flow_v2.py` via `from_mt5_tick` — diagnóstico sem corretoras)

Regras rígidas de realismo:
  - Zero look-ahead bias (candles/zonas/cross-market somente com barras já fechadas).
  - Máximo de 1 posição aberta por vez por variante.
  - Preenchimento limitado (`ce_50`), toque vs trade-through, spread L1 e saída TP/SL
    avaliados na trajetória exata sem perda de `(last, bid, ask)` em milissegundos.
  - Zeragem intraday compulsória às 17:55:00 BRT.
========================================================================================
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import os
import sys
import tempfile
import time
import winsound
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

# Silencia bipes durante execução em lote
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
from core.contract import WIN_SPEC, round_to_tick
from core.harness.contracts import (
    BasketRegimeState,
    CircuitBreakerState,
    DealingRange,
    ExecutionMode,
    FVGZone as HarnessFVGZone,
    MacroRegimeState,
    Niveis60mContract,
    PrimarySetup,
    RuntimeStateContract,
    TradingDirection,
    ZoneType,
)
from core.harness.data_quality_filter import DataQualityConfig, DataQualityFilter
from core.harness.execution_harness import ExecutionHarness
from core.models import AggressorSide, BookLevel, BookSnapshot, Candle, Direction, SetupStatus, Trade
from core.smc.b3_opening_drive import DDEMarketSnapshot
from core.smc.scalper_glaucio import ScalperGlaucio
from core.smc.whale_flow_v2 import (
    CrossMarketContext,
    SMCZoneRepository,
    WhaleFlowV2Engine,
    WhaleV2Config,
    from_mt5_tick,
)
from feeds.base_feed import FeedConnectionStatus, FeedHealth
from setups.setup_engine import SetupEngine

CACHE_DIR = ROOT / "data" / "mt5_cache_nov2026"
REPORT_MD = ROOT / "data" / "relatorios" / "BACKTEST_REAL_MT5_NOVEMBRO_2026.md"
REPORT_CSV = ROOT / "data" / "relatorios" / "trades_mt5_novembro_2026.csv"
REPORT_JSON = ROOT / "data" / "relatorios" / "resumo_mt5_novembro_2026.json"

POINT_VALUE_5CT = 0.20 * 5  # R$ 1,00 por ponto com 5 minicontratos WIN
EOD_FLAT_MS = (17 * 3600 + 55 * 60) * 1000
NY_OPEN_START = dtime(11, 28)
NY_OPEN_END = dtime(11, 35)
CROSS_SYMBOLS = ("WDOZ26", "WSPZ26", "DI1F29", "DI1F31", "PETR4", "VALE3", "ITUB4")


def _utc_wall_dt(sec: float) -> datetime:
    return datetime.fromtimestamp(sec, tz=timezone.utc).replace(tzinfo=None)


def _ms_to_hhmmss(ms: int) -> str:
    total_s = max(0, ms // 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _in_prime_window(t: dtime) -> bool:
    if t < dtime(10, 0) or t > dtime(17, 0):
        return False
    if NY_OPEN_START <= t <= NY_OPEN_END:
        return False
    return True


def _direction_allowed(allowed: TradingDirection, direction: str) -> bool:
    d = direction.upper()
    if allowed == TradingDirection.BOTH:
        return True
    if allowed == TradingDirection.LONG_ONLY:
        return d == "LONG"
    if allowed == TradingDirection.SHORT_ONLY:
        return d == "SHORT"
    return False


@dataclass
class TradeResult:
    variant: str
    engine: str
    date: str
    signal_time: str
    entry_time: str
    exit_time: str
    direction: str
    setup_name: str
    entry_price: float
    exit_price: float
    stop_price: float
    target_price: float
    outcome: str  # "GAIN" | "LOSS" | "EOD"
    points: float
    spread_at_entry: float
    vwap_at_signal: float


def _first_tp_sl_hit(
    arr: np.ndarray,
    is_long: bool,
    tp: float,
    sl: float,
    chunk: int = 16384,
) -> Tuple[Optional[int], Optional[int]]:
    """Retorna o primeiro índice relativo de TP ou SL em blocos (100% idêntico ao scan completo)."""
    n = arr.size
    for pos in range(0, n, chunk):
        slc = arr[pos : pos + chunk]
        hi_tp = (slc >= tp) if is_long else (slc <= tp)
        hi_sl = (slc <= sl) if is_long else (slc >= sl)
        has_tp = bool(np.any(hi_tp))
        has_sl = bool(np.any(hi_sl))
        if has_tp or has_sl:
            i_tp = (pos + int(np.argmax(hi_tp))) if has_tp else None
            i_sl = (pos + int(np.argmax(hi_sl))) if has_sl else None
            return i_tp, i_sl
    return None, None


def simulate_market_trade(
    traj_ms: np.ndarray,
    traj_last: np.ndarray,
    traj_bid: np.ndarray,
    traj_ask: np.ndarray,
    start_ms: int,
    direction: str,
    stop_pts: float,
    target_pts: float,
    cost_mode: str = "l1_spread",  # "last_0" | "l1_spread" | "l1_plus_5"
) -> Optional[Tuple[int, int, float, float, float, float, str, float, float]]:
    """Simula entrada a mercado e saída OCO na trajetória exata de `(last, bid, ask)`."""
    if start_ms >= EOD_FLAT_MS:
        return None
    start_idx = int(np.searchsorted(traj_ms, start_ms, side="left"))
    eod_idx = int(np.searchsorted(traj_ms, EOD_FLAT_MS, side="right"))
    if start_idx >= eod_idx - 1:
        return None

    last_0 = float(traj_last[start_idx])
    bid_0 = float(traj_bid[start_idx]) if traj_bid[start_idx] > 0 else last_0
    ask_0 = float(traj_ask[start_idx]) if traj_ask[start_idx] > 0 else last_0
    spr = max(0.0, ask_0 - bid_0)
    is_long = direction.upper() == "LONG"

    if cost_mode == "last_0":
        entry = last_0
        exit_series = traj_last[start_idx + 1 : eod_idx]
        extra_slip = 0.0
    else:
        entry = ask_0 if is_long else bid_0
        raw_exit = traj_bid[start_idx + 1 : eod_idx] if is_long else traj_ask[start_idx + 1 : eod_idx]
        exit_series = np.where(raw_exit > 0, raw_exit, traj_last[start_idx + 1 : eod_idx])
        extra_slip = 5.0 if cost_mode == "l1_plus_5" else 0.0

    tp = entry + target_pts if is_long else entry - target_pts
    sl = entry - stop_pts if is_long else entry + stop_pts

    idx_tp, idx_sl = _first_tp_sl_hit(exit_series, is_long, tp, sl)

    if idx_tp is not None and (idx_sl is None or idx_tp < idx_sl):
        ex_i = start_idx + 1 + idx_tp
        ex_price = tp
        outcome = "GAIN"
        pts = target_pts - extra_slip
    elif idx_sl is not None:
        ex_i = start_idx + 1 + idx_sl
        ex_tick = float(exit_series[idx_sl])
        ex_price = min(sl, ex_tick) if is_long else max(sl, ex_tick)
        outcome = "LOSS"
        pts = ((ex_price - entry) if is_long else (entry - ex_price)) - extra_slip
    else:
        ex_i = eod_idx - 1
        ex_price = float(exit_series[-1])
        outcome = "EOD"
        pts = ((ex_price - entry) if is_long else (entry - ex_price)) - extra_slip

    return int(traj_ms[start_idx]), int(traj_ms[ex_i]), entry, ex_price, sl, tp, outcome, pts, spr


def simulate_limit_trade(
    traj_ms: np.ndarray,
    traj_last: np.ndarray,
    traj_bid: np.ndarray,
    traj_ask: np.ndarray,
    start_ms: int,
    expire_ms: int,
    direction: str,
    limit_price: float,
    stop_price: float,
    target_price: float,
    strict_through: bool = False,
) -> Optional[Tuple[int, int, float, float, float, float, str, float, float]]:
    """Simula ordem limitada (`ce_50`) com opção de toque (`last`) ou trade-through (`ask`/`bid`)."""
    if start_ms >= EOD_FLAT_MS:
        return None
    s_idx = int(np.searchsorted(traj_ms, start_ms, side="left"))
    exp_idx = int(np.searchsorted(traj_ms, min(expire_ms, EOD_FLAT_MS), side="right"))
    eod_idx = int(np.searchsorted(traj_ms, EOD_FLAT_MS, side="right"))
    if s_idx >= exp_idx or s_idx >= eod_idx - 1:
        return None

    is_long = direction.upper() == "LONG"
    win_last = traj_last[s_idx:exp_idx]
    win_bid = traj_bid[s_idx:exp_idx]
    win_ask = traj_ask[s_idx:exp_idx]

    if is_long:
        if strict_through:
            fill_mask = ((win_ask > 0) & (win_ask <= limit_price)) | (win_last < limit_price)
        else:
            fill_mask = win_last <= limit_price
    else:
        if strict_through:
            fill_mask = ((win_bid > 0) & (win_bid >= limit_price)) | (win_last > limit_price)
        else:
            fill_mask = win_last >= limit_price

    if not bool(np.any(fill_mask)):
        return None

    fill_rel = int(np.argmax(fill_mask))
    fill_idx = s_idx + fill_rel
    if fill_idx >= eod_idx - 1:
        return None

    bid_f = float(traj_bid[fill_idx]) if traj_bid[fill_idx] > 0 else float(traj_last[fill_idx])
    ask_f = float(traj_ask[fill_idx]) if traj_ask[fill_idx] > 0 else float(traj_last[fill_idx])
    spr = max(0.0, ask_f - bid_f)
    entry = limit_price

    if strict_through:
        raw_ex = traj_bid[fill_idx + 1 : eod_idx] if is_long else traj_ask[fill_idx + 1 : eod_idx]
        ex_series = np.where(raw_ex > 0, raw_ex, traj_last[fill_idx + 1 : eod_idx])
    else:
        ex_series = traj_last[fill_idx + 1 : eod_idx]

    idx_tp, idx_sl = _first_tp_sl_hit(ex_series, is_long, target_price, stop_price)

    if idx_tp is not None and (idx_sl is None or idx_tp < idx_sl):
        ex_i = fill_idx + 1 + idx_tp
        ex_price = target_price
        outcome = "GAIN"
        pts = (target_price - entry) if is_long else (entry - target_price)
    elif idx_sl is not None:
        ex_i = fill_idx + 1 + idx_sl
        ex_tick = float(ex_series[idx_sl])
        if strict_through:
            ex_price = min(stop_price, ex_tick) if is_long else max(stop_price, ex_tick)
        else:
            ex_price = stop_price
        outcome = "LOSS"
        pts = (ex_price - entry) if is_long else (entry - ex_price)
    else:
        ex_i = eod_idx - 1
        ex_price = float(ex_series[-1])
        outcome = "EOD"
        pts = (ex_price - entry) if is_long else (entry - ex_price)

    return int(traj_ms[fill_idx]), int(traj_ms[ex_i]), entry, ex_price, stop_price, target_price, outcome, pts, spr


def summarize_trades(
    variant: str,
    engine: str,
    description: str,
    signals_count: int,
    trades: Sequence[TradeResult],
    all_days: Sequence[str],
    rr_nominal: float,
) -> Dict[str, Any]:
    n = len(trades)
    gains = [t for t in trades if t.outcome == "GAIN"]
    losses = [t for t in trades if t.outcome == "LOSS"]
    eods = [t for t in trades if t.outcome == "EOD"]
    pts_list = [t.points for t in trades]
    total_pts = float(sum(pts_list))
    pos_pts = float(sum(p for p in pts_list if p > 0))
    neg_pts = float(abs(sum(p for p in pts_list if p < 0)))

    win_count = len([p for p in pts_list if p > 0])
    loss_count = len([p for p in pts_list if p < 0])
    wr_all = (win_count / n * 100.0) if n else 0.0
    gl_n = len(gains) + len(losses)
    wr_gl = (len(gains) / gl_n * 100.0) if gl_n else 0.0
    avg_win = (pos_pts / win_count) if win_count else 0.0
    avg_loss = (neg_pts / loss_count) if loss_count else 0.0
    payoff = (avg_win / avg_loss) if avg_loss > 0 else (math.inf if avg_win > 0 else 0.0)
    pf = (pos_pts / neg_pts) if neg_pts > 0 else (math.inf if pos_pts > 0 else 0.0)
    expectancy = (total_pts / n) if n else 0.0

    # Drawdown máximo na curva de capital por trade
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pts_list:
        eq += p
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd

    by_day: Dict[str, float] = {d: 0.0 for d in all_days}
    for t in trades:
        by_day[t.date] = by_day.get(t.date, 0.0) + t.points
    days_pos = sum(1 for v in by_day.values() if v > 0)
    days_neg = sum(1 for v in by_day.values() if v < 0)
    days_zero = sum(1 for v in by_day.values() if v == 0)

    return {
        "variant": variant,
        "engine": engine,
        "description": description,
        "rr_nominal": rr_nominal,
        "signals": signals_count,
        "trades": n,
        "gains": len(gains),
        "losses": len(losses),
        "eods": len(eods),
        "win_rate_pct": round(wr_all, 2),
        "win_rate_gl_pct": round(wr_gl, 2),
        "avg_win_pts": round(avg_win, 1),
        "avg_loss_pts": round(avg_loss, 1),
        "payoff": round(payoff, 2) if math.isfinite(payoff) else 999.0,
        "profit_factor": round(pf, 2) if math.isfinite(pf) else 999.0,
        "expectancy_pts": round(expectancy, 2),
        "total_pts": round(total_pts, 1),
        "brl_5ct": round(total_pts * POINT_VALUE_5CT, 2),
        "max_dd_pts": round(max_dd, 1),
        "days_pos": days_pos,
        "days_neg": days_neg,
        "days_zero": days_zero,
        "avg_spread": round(float(np.mean([t.spread_at_entry for t in trades])), 2) if trades else 0.0,
    }


class CausalCrossMarket:
    """Fornece variações percentuais / bps causais a cada minuto a partir do cache MT5."""

    def __init__(self, ctx: Any):
        self.m1_sec: Dict[str, np.ndarray] = {}
        self.m1_close: Dict[str, np.ndarray] = {}
        self.d1_dates: Dict[str, List[date]] = {}
        self.d1_close: Dict[str, List[float]] = {}

        for sym in ("WINZ26", *CROSS_SYMBOLS):
            d_key = "win_d1" if sym == "WINZ26" else f"{sym}_d1"
            d_arr = ctx[d_key]
            if len(d_arr):
                self.d1_dates[sym] = [_utc_wall_dt(int(r["time"])).date() for r in d_arr]
                self.d1_close[sym] = [float(r["close"]) for r in d_arr]
            else:
                self.d1_dates[sym] = []
                self.d1_close[sym] = []

            if sym != "WINZ26":
                m_arr = ctx[f"{sym}_m1"]
                if len(m_arr):
                    # Usa close_time = open_time + 60s para garantir causalidade estrita
                    self.m1_sec[sym] = np.asarray(m_arr["time"], dtype=np.int64) + 60
                    self.m1_close[sym] = np.asarray(m_arr["close"], dtype=np.float64)
                else:
                    self.m1_sec[sym] = np.array([], dtype=np.int64)
                    self.m1_close[sym] = np.array([], dtype=np.float64)

    def prev_close(self, sym: str, day: date) -> Optional[float]:
        dates = self.d1_dates.get(sym, [])
        closes = self.d1_close.get(sym, [])
        prev = None
        for d, c in zip(dates, closes):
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

    def build_day_orchestrator_states(
        self,
        day: date,
        day_midnight_s: int,
        m1_close_secs: Sequence[int],
        tmp_dir: Path,
    ) -> Tuple[Dict[int, RuntimeStateContract], Dict[int, Dict[str, Optional[float]]]]:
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
        prev = {sym: self.prev_close(sym, day) for sym in CROSS_SYMBOLS}
        states: Dict[int, RuntimeStateContract] = {}
        raw_vars: Dict[int, Dict[str, Optional[float]]] = {}

        for c_sec in m1_close_secs:
            ts = _utc_wall_dt(c_sec)
            vals: Dict[str, Optional[float]] = {}
            for sym in ("VALE3", "PETR4", "ITUB4"):
                c = self.latest_close(sym, c_sec, day_midnight_s)
                pc = prev[sym]
                if c is not None and pc and pc > 0:
                    pct = (c - pc) / pc * 100.0
                    basket.update_stock(sym, pct, timestamp=ts)
                    vals[sym.lower()] = pct
                else:
                    vals[sym.lower()] = None

            for di_sym in ("DI1F29", "DI1F31"):
                c = self.latest_close(di_sym, c_sec, day_midnight_s)
                pc = prev[di_sym]
                if c is not None and pc and pc > 0:
                    # Taxa em % (ex.: 14.50 -> 14.58 = +8.0 bps)
                    bps = (c - pc) * 100.0 if pc < 100.0 else ((c - pc) / pc * 100.0) * 5.0
                    pct = (c - pc) / pc * 100.0
                    basket.update_di(di_sym, bps, timestamp=ts)
                    vals[di_sym.lower()] = pct
                else:
                    vals[di_sym.lower()] = None

            c_wsp = self.latest_close("WSPZ26", c_sec, day_midnight_s)
            pc_wsp = prev["WSPZ26"]
            if c_wsp is not None and pc_wsp and pc_wsp > 0:
                pct_wsp = (c_wsp - pc_wsp) / pc_wsp * 100.0
                macro.update_sp500(price=c_wsp, change_pct=pct_wsp, timestamp=ts)
                vals["wsp"] = pct_wsp
            else:
                vals["wsp"] = None

            c_wdo = self.latest_close("WDOZ26", c_sec, day_midnight_s)
            pc_wdo = prev["WDOZ26"]
            if c_wdo is not None and pc_wdo and pc_wdo > 0:
                pct_wdo = (c_wdo - pc_wdo) / pc_wdo * 100.0
                macro.update_dxy(dxy_val=104.0, change_pct=pct_wdo, timestamp=ts)
                vals["wdo"] = pct_wdo
            else:
                vals["wdo"] = None

            with contextlib.redirect_stdout(io.StringIO()):
                st = orch.run_cycle(current_time=ts)
            states[int(c_sec)] = st
            raw_vars[int(c_sec)] = vals

        return states, raw_vars


def build_causal_h1_contract(win_h1: np.ndarray, day: date, prev_close: float) -> Niveis60mContract:
    """Constrói Dealing Range e até 10 zonas FVG 60m usando APENAS barras H1 fechadas antes das 09:00 do dia."""
    open_cut_s = int(datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc).timestamp())
    closed = win_h1[(win_h1["time"] + 3600) <= open_cut_s]
    dr_slice = closed[-27:] if len(closed) >= 27 else closed
    topo = round_to_tick(float(np.max(dr_slice["high"])), 5.0)
    fundo = round_to_tick(float(np.min(dr_slice["low"])), 5.0)
    if topo <= fundo:
        topo = fundo + 500.0
    eq = round_to_tick((topo + fundo) / 2.0, 5.0)
    dr = DealingRange(topo_estrutural=topo, fundo_estrutural=fundo, equilibrium_50=eq)

    scan = closed[-50:] if len(closed) >= 50 else closed
    candidates: List[Tuple[float, HarnessFVGZone]] = []
    n = len(scan)
    for i in range(2, n):
        c1, c3 = scan[i - 2], scan[i]
        c1_h, c1_l = float(c1["high"]), float(c1["low"])
        c3_h, c3_l = float(c3["high"]), float(c3["low"])
        tag = _utc_wall_dt(int(c3["time"])).strftime("%d%m_%H%M")
        subsequent = scan[i + 1 :] if i + 1 < n else []

        if c3_l - c1_h >= 50.0:
            # Invalidado se algum H1 posterior fechou abaixo do fundo do FVG
            if any(float(b["close"]) < c1_h for b in subsequent):
                continue
            top, bot = round_to_tick(c3_l, 5.0), round_to_tick(c1_h, 5.0)
            ce = round_to_tick((top + bot) / 2.0, 5.0)
            z = HarnessFVGZone(
                id=f"H1_FVG_BULL_{tag}",
                tipo_original=ZoneType.BULLISH,
                top=top,
                ce_50=ce,
                bottom=bot,
                setup_primario=PrimarySetup.CONTINUATION_BUY,
                stop_sugerido_pts=250.0,
                alvo_sugerido_pts=400.0,
            )
            candidates.append((abs(ce - prev_close), z))
        elif c1_l - c3_h >= 50.0:
            if any(float(b["close"]) > c1_l for b in subsequent):
                continue
            top, bot = round_to_tick(c1_l, 5.0), round_to_tick(c3_h, 5.0)
            ce = round_to_tick((top + bot) / 2.0, 5.0)
            z = HarnessFVGZone(
                id=f"H1_FVG_BEAR_{tag}",
                tipo_original=ZoneType.BEARISH,
                top=top,
                ce_50=ce,
                bottom=bot,
                setup_primario=PrimarySetup.CONTINUATION_SELL,
                stop_sugerido_pts=250.0,
                alvo_sugerido_pts=400.0,
            )
            candidates.append((abs(ce - prev_close), z))

    candidates.sort(key=lambda item: item[0])
    zones = [z for _, z in candidates[:10]]
    # Garante zonas de extremo estrutural se houver poucos FVGs abertos
    if len(zones) < 4:
        zones.append(
            HarnessFVGZone(
                id=f"H1_TOP_{day.strftime('%d%m')}",
                tipo_original=ZoneType.BEARISH,
                top=topo,
                ce_50=round_to_tick(topo - 75.0, 5.0),
                bottom=round_to_tick(topo - 150.0, 5.0),
                setup_primario=PrimarySetup.CONTINUATION_SELL,
            )
        )
        zones.append(
            HarnessFVGZone(
                id=f"H1_BOT_{day.strftime('%d%m')}",
                tipo_original=ZoneType.BULLISH,
                top=round_to_tick(fundo + 150.0, 5.0),
                ce_50=round_to_tick(fundo + 75.0, 5.0),
                bottom=fundo,
                setup_primario=PrimarySetup.CONTINUATION_BUY,
            )
        )

    return Niveis60mContract(
        versao_contrato="2.0",
        ativo="WINZ26",
        data_referencia=day.isoformat(),
        dealing_range=dr,
        zonas_fvg=zones,
    )


def make_neutral_runtime(ts: datetime, daily_stops: int = 0, max_stops: int = 2) -> RuntimeStateContract:
    return RuntimeStateContract(
        timestamp=ts.isoformat(),
        state_version=1,
        ttl_seconds=900.0,
        data_quality="INTEGRITY_OK",
        execution_mode=ExecutionMode.FULL_AUTO,
        trading_enabled=daily_stops < max_stops,
        allowed_direction=TradingDirection.BOTH if daily_stops < max_stops else TradingDirection.NONE,
        confidence_score=0.80,
        circuit_breaker=CircuitBreakerState(
            daily_stops_count=daily_stops,
            max_daily_stops=max_stops,
            lockout_active=daily_stops >= max_stops,
        ),
        macro_regime=MacroRegimeState(status="NEUTRAL", sp500_bias="NEUTRAL", di_curve_bias="STABLE", dxy_bias="NEUTRAL"),
        basket_regime=BasketRegimeState(synthetic_ibov_alignment="ALIGNED", vale3_petr4_status="NEUTRAL"),
    )


def run_scalper_glaucio_suite(days_data: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[TradeResult]]:
    specs = [
        ("S1a_SG_Puro_1m", "ScalperGlaucio puro (tend. VWAP/abe), ordem no ce_50 válida 1 min (toque)", True, 1, False, False, False, False, False),
        ("S1b_SG_Puro_15m", "ScalperGlaucio puro (tend. VWAP/abe), ordem no ce_50 válida 15 min (toque)", True, 15, False, False, False, False, False),
        ("S1c_SG_DQF_L1", "S1b + DataQualityFilter MT5 L1 (spread<=10, vol>=100, ATR 10..450)", True, 15, True, False, False, False, False),
        ("S1d_SG_DQF_Delta", "S1c + VWAP tick real + Delta 1m alinhado à direção", True, 15, True, True, False, False, False),
        ("S1e_SG_Completo", "S1c + Orquestrador Cross-Market + janela 10:00-17:00 (sem 11:28-11:35)", True, 15, True, False, True, True, False),
        ("S1f_SG_TradeThrough", "S1e com fill trade-through estrito (ask<=ce_50 / bid>=ce_50)", True, 15, True, False, True, True, True),
        ("S1g_SG_SemTend_15m", "ScalperGlaucio filter_trend=False, ordem válida 15 min (toque)", False, 15, False, False, False, False, False),
    ]
    all_days = [d["date_str"] for d in days_data]
    summaries: List[Dict[str, Any]] = []
    all_trades: List[TradeResult] = []
    healthy = FeedHealth(connected=True, source_name="MT5", status=FeedConnectionStatus.CONNECTED, is_flow_available=True, is_book_available=True)

    # Coleta sinais do ScalperGlaucio apenas 2 vezes (filter_trend=True e False) com DQF pré-avaliado
    signal_cache: Dict[bool, List[Dict[str, Any]]] = {}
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
            cum_session_vol = 0.0
            m_sec = arr["m1_sec"]
            with contextlib.redirect_stdout(io.StringIO()):
                for i in range(len(m_sec)):
                    o_sec = int(m_sec[i])
                    c_sec = o_sec + 60
                    o_dt = _utc_wall_dt(o_sec)
                    c_dt = _utc_wall_dt(c_sec)
                    vol = float(arr["m1_vol"][i])
                    cum_session_vol += vol
                    if o_dt.time() < dtime(9, 3) or o_dt.time() > dtime(17, 30):
                        continue
                    op = float(arr["m1_open"][i])
                    hi = float(arr["m1_high"][i])
                    lo = float(arr["m1_low"][i])
                    cl = float(arr["m1_close"][i])
                    bv = float(arr["m1_buy_vol"][i])
                    sv = float(arr["m1_sell_vol"][i])
                    vwap = float(arr["m1_vwap"][i])
                    bid = float(arr["m1_close_bid"][i]) or None
                    ask = float(arr["m1_close_ask"][i]) or None
                    c_obj = Candle(1, o_dt, c_dt, op, hi, lo, cl, volume=vol, buy_volume=bv, sell_volume=sv, is_closed=True)
                    qf.update_candle("WINZ26", c_obj)
                    sigs = scalper.on_candle_closed(o_dt, op, hi, lo, cl, volume=vol)
                    if not sigs:
                        continue
                    dqf_ok = qf.evaluate("WINZ26", c_obj, bid, ask, cum_session_vol, c_dt, healthy, now=c_dt).approved
                    start_ms = (c_sec - midnight_s) * 1000
                    for sig in sigs:
                        pool.append(
                            {
                                "day_idx": dd["idx"],
                                "c_sec": c_sec,
                                "c_time": c_dt.time(),
                                "start_ms": start_ms,
                                "direction": sig.direction,
                                "signal_type": sig.signal_type,
                                "ce_50": sig.ce_50,
                                "stop_price": sig.stop_price,
                                "target_price": sig.target_price,
                                "dqf_ok": dqf_ok,
                                "delta_1m": bv - sv,
                                "close": cl,
                                "vwap": vwap,
                            }
                        )
        signal_cache[ft] = pool

    for v_name, desc, filter_trend, exp_min, use_dqf, use_delta, use_orch, use_window, strict_tt in specs:
        sig_count = 0
        trades: List[TradeResult] = []
        busy_by_day: Dict[int, int] = defaultdict(lambda: -1)
        for s in signal_cache[filter_trend]:
            if use_window and not _in_prime_window(s["c_time"]):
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
            sig_count += 1
            if s["start_ms"] <= busy_by_day[s["day_idx"]]:
                continue
            arr = dd["arr"]
            sim = simulate_limit_trade(
                arr["traj_ms"],
                arr["traj_last"],
                arr["traj_bid"],
                arr["traj_ask"],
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
            busy_by_day[s["day_idx"]] = ex_ms
            trades.append(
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
        summaries.append(summarize_trades(v_name, "ScalperGlaucio", desc, sig_count, trades, all_days, rr_nominal=0.67))
        all_trades.extend(trades)
    return summaries, all_trades


def run_setup_engine_suite(
    days_data: List[Dict[str, Any]],
    warmup_m1: np.ndarray,
    cross: CausalCrossMarket,
) -> Tuple[List[Dict[str, Any]], List[TradeResult], List[Dict[str, Any]]]:
    all_days = [d["date_str"] for d in days_data]

    # Converte barras de warm-up pré-novembro e cada pregão em Candles M1 uma única vez
    history_by_day: List[List[Candle]] = []
    warmup_candles: List[Candle] = []
    for r in warmup_m1:
        o_dt = _utc_wall_dt(int(r["time"]))
        vol = float(r["real_volume"]) if float(r["real_volume"]) > 0 else float(r["tick_volume"])
        warmup_candles.append(
            Candle(1, o_dt, o_dt + timedelta(minutes=1), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), volume=vol, is_closed=True)
        )
    for dd in days_data:
        arr = dd["arr"]
        m_sec = arr["m1_sec"]
        day_cs: List[Candle] = []
        for i in range(len(m_sec)):
            o_dt = _utc_wall_dt(int(m_sec[i]))
            day_cs.append(
                Candle(
                    timeframe=1,
                    open_time=o_dt,
                    close_time=o_dt + timedelta(minutes=1),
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
            )
        history_by_day.append(day_cs)

    raw_base: List[Dict[str, Any]] = []
    raw_sp: List[Dict[str, Any]] = []
    raw_smc_sp: List[Dict[str, Any]] = []
    wsp_secs = cross.m1_sec["WSPZ26"]
    wsp_closes = cross.m1_close["WSPZ26"]

    # Passagem única por pregão com warm-up causal rolante dos 2 pregões anteriores (espelha arranque diário ao vivo)
    for dd in days_data:
        d_idx = dd["idx"]
        arr = dd["arr"]
        midnight_s = dd["midnight_s"]
        structure = MultiTimeframeMarketEngine(asset_spec=WIN_SPEC)
        agg = MultiTimeframeCandleAggregator(on_candle_closed=structure.process_closed_candle)
        prior_bars: List[Candle] = []
        if d_idx == 0:
            prior_bars = warmup_candles[-1150:]
        elif d_idx == 1:
            prior_bars = warmup_candles[-575:] + history_by_day[0]
        else:
            prior_bars = history_by_day[d_idx - 2] + history_by_day[d_idx - 1]
        for wc in prior_bars:
            agg.process_1m_candle(wc)

        flow = TapeReadingAnalyzer(window_seconds=300, asset_spec=WIN_SPEC)
        book = BookAnalyzer(depth_levels=10)
        sp_filter = SP500MacroFilter(preferred_symbol="WSPZ26")
        eng_base = SetupEngine(mode="FIXO", asset_spec=WIN_SPEC, enable_smc_filters=False)
        eng_sp = SetupEngine(mode="FIXO", asset_spec=WIN_SPEC, enable_smc_filters=False)
        eng_smc_sp = SetupEngine(mode="FIXO", asset_spec=WIN_SPEC, enable_smc_filters=True)

        inst_ms = arr["inst_ms"]
        inst_p = arr["inst_price"]
        inst_q = arr["inst_qty"]
        inst_s = arr["inst_side"]
        inst_ptr = 0
        inst_len = len(inst_ms)

        day_open = float(dd["meta"]["open"])
        run_hi = day_open
        run_lo = day_open
        m_sec = arr["m1_sec"]
        day_cs = history_by_day[d_idx]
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

            # Poda exata fora da janela de 300s usada por get_window_metrics(seconds=300)
            cutoff_flow = c_dt - timedelta(seconds=305)
            while len(flow.trades_history) > 1 and flow.trades_history[0].timestamp < cutoff_flow:
                flow.trades_history.popleft()

            while wsp_ptr < len(wsp_secs) and int(wsp_secs[wsp_ptr]) <= c_sec:
                sp_filter.register_tick(float(wsp_closes[wsp_ptr]), _utc_wall_dt(int(wsp_secs[wsp_ptr])), "WSPZ26")
                wsp_ptr += 1

            c_obj = day_cs[i]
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

            spr = (ask - bid) if (bid > 0 and ask >= bid) else 999.0
            vwap_v = float(arr["m1_vwap"][i])
            d1m = c_obj.buy_volume - c_obj.sell_volume
            for eng, spf, bucket in (
                (eng_base, None, raw_base),
                (eng_sp, sp_filter, raw_sp),
                (eng_smc_sp, sp_filter, raw_smc_sp),
            ):
                setup, _ = eng.evaluate(
                    symbol="WINZ26",
                    current_price=cl,
                    timestamp=c_dt,
                    structure_engine=structure,
                    flow_analyzer=flow,
                    book_analyzer=book,
                    feed_healthy=True,
                    sp500_filter=spf,
                )
                if setup is not None and setup.status != SetupStatus.BLOQUEADO:
                    bucket.append(
                        {
                            "day_idx": d_idx,
                            "c_sec": c_sec,
                            "c_dt": c_dt,
                            "c_ms": c_ms,
                            "direction": "LONG" if setup.direction == Direction.COMPRA else "SHORT",
                            "setup_name": setup.setup_name,
                            "stop_pts": float(setup.stop_points or 250.0),
                            "target_pts": float(setup.target_points or 400.0),
                            "close": cl,
                            "vwap": vwap_v,
                            "delta_1m": d1m,
                            "spread": spr,
                        }
                    )
        if (d_idx + 1) % 5 == 0 or (d_idx + 1) == len(days_data):
            print(f"      SetupEngine progresso: {d_idx + 1}/{len(days_data)} pregões (base={len(raw_base)}, sp500={len(raw_sp)}, smc={len(raw_smc_sp)})")

    configs = [
        ("S2a_SMC_Base_Last", "SetupEngine FIXO (flow>=20 + book L1), 09:05-17:30, Last 0 slip", raw_base, "last_0", False, False, False, 99),
        ("S2b_SMC_SP500_Last", "S2a + SP500MacroFilter (WSPZ26 M1 real), Last 0 slip", raw_sp, "last_0", False, False, False, 99),
        ("S2c_SMC_SP500_L1", "S2b com spread L1 real (Bid/Ask)", raw_sp, "l1_spread", False, False, False, 99),
        ("S2d_SMC_SP500_L1_5pt", "S2b com spread L1 real + 5 pts slippage", raw_sp, "l1_plus_5", False, False, False, 99),
        ("S2e_SMC_Avancado_L1", "enable_smc_filters=True + WSPZ26 real, spread L1 real", raw_smc_sp, "l1_spread", False, False, False, 99),
        ("S2f_SMC_Full_MT5_L1", "S2b + Orquestrador Cross-Market + VWAP + 10-17h (sem NY) + spread<=10", raw_sp, "l1_spread", True, True, True, 99),
        ("S2g_SMC_Full_CB2_L1", "S2f + Circuit Breaker máx. 2 stops/dia", raw_sp, "l1_spread", True, True, True, 2),
    ]

    summaries: List[Dict[str, Any]] = []
    all_trades: List[TradeResult] = []
    breakdown_s2c: Dict[str, List[TradeResult]] = defaultdict(list)

    for v_name, desc, pool, cost_mode, use_orch, use_vwap, use_win, max_stops in configs:
        busy_by_day: Dict[int, int] = defaultdict(lambda: -1)
        stops_by_day: Dict[int, int] = defaultdict(int)
        sig_count = 0
        trades: List[TradeResult] = []
        for s in pool:
            dd = days_data[s["day_idx"]]
            c_dt = s["c_dt"]
            if use_win and not _in_prime_window(c_dt.time()):
                continue
            if use_vwap:
                if s["spread"] > 10.0:
                    continue
                if s["direction"] == "LONG" and s["close"] < s["vwap"]:
                    continue
                if s["direction"] == "SHORT" and s["close"] > s["vwap"]:
                    continue
            if use_orch:
                st = dd["orch_states"].get(s["c_sec"])
                if st is None or not st.trading_enabled or not _direction_allowed(st.allowed_direction, s["direction"]):
                    continue
            if stops_by_day[s["day_idx"]] >= max_stops:
                continue
            sig_count += 1
            if s["c_ms"] <= busy_by_day[s["day_idx"]]:
                continue
            arr = dd["arr"]
            sim = simulate_market_trade(
                arr["traj_ms"], arr["traj_last"], arr["traj_bid"], arr["traj_ask"],
                start_ms=s["c_ms"],
                direction=s["direction"],
                stop_pts=s["stop_pts"],
                target_pts=s["target_pts"],
                cost_mode=cost_mode,
            )
            if sim is None:
                continue
            e_ms, ex_ms, ep, xp, sl, tp, outc, pts, spr = sim
            busy_by_day[s["day_idx"]] = ex_ms
            if outc == "LOSS":
                stops_by_day[s["day_idx"]] += 1
            tr = TradeResult(
                variant=v_name,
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
            trades.append(tr)
            if v_name == "S2c_SMC_SP500_L1":
                breakdown_s2c[s["setup_name"]].append(tr)
        summaries.append(summarize_trades(v_name, "SetupEngine", desc, sig_count, trades, all_days, rr_nominal=1.60))
        all_trades.extend(trades)

    setup_rows: List[Dict[str, Any]] = []
    for s_name, s_trades in sorted(breakdown_s2c.items(), key=lambda kv: -len(kv[1])):
        row = summarize_trades(s_name, "SetupEngine_Breakdown", s_name, len(s_trades), s_trades, all_days, rr_nominal=1.60)
        setup_rows.append(row)
    return summaries, all_trades, setup_rows


def run_execution_harness_suite(days_data: List[Dict[str, Any]], tmp_dir: Path) -> Tuple[List[Dict[str, Any]], List[TradeResult]]:
    all_days = [d["date_str"] for d in days_data]
    configs = [
        ("S3a_Harness_NoAbs_Last", "Zonas H1 causais + P/D 50% (sem absorção, BOTH, 09:05-17:30, Last)", 1, False, 99, False, False, "last_0"),
        ("S3b_Harness_Abs100_Last", "S3a + Anti-HFT>=20 + Absorção real>=100 cts (BOTH, Last)", 100, False, 99, False, False, "last_0"),
        ("S3c_Harness_Orch_CB2_Last", "S3b + Orquestrador Cross-Market + CB 2 stops/dia (Last)", 100, True, 2, False, False, "last_0"),
        ("S3d_Harness_Orch_CB2_L1", "S3c com spread L1 real (Bid/Ask)", 100, True, 2, False, False, "l1_spread"),
        ("S3e_Harness_Orch_CB2_L1_5pt", "S3c com spread L1 real + 5 pts slippage", 100, True, 2, False, False, "l1_plus_5"),
        ("S3f_Harness_Prime_L1", "S3c + janela 10:00-17:00 (sem 11:28-11:35) + spread<=10 (L1)", 100, True, 2, True, False, "l1_spread"),
        ("S3g_Harness_Prime_VWAP_L1", "S3f + alinhamento à VWAP tick real", 100, True, 2, True, True, "l1_spread"),
    ]
    summaries: List[Dict[str, Any]] = []
    all_trades: List[TradeResult] = []

    for v_name, desc, min_abs, use_orch, max_stops, use_win, use_vwap, cost_mode in configs:
        sig_count = 0
        trades: List[TradeResult] = []
        sig_file = str(tmp_dir / f"{v_name}.json")
        for dd in days_data:
            arr = dd["arr"]
            midnight_s = dd["midnight_s"]
            contract = dd["h1_contract"].model_copy(deep=True)
            for z in contract.zonas_fvg:
                z.touch_count = 0
            harness = ExecutionHarness(
                niveis_contract=contract,
                runtime_state=make_neutral_runtime(_utc_wall_dt(midnight_s + 9 * 3600), 0, max_stops),
                mode=ExecutionMode.FULL_AUTO,
                signals_output_path=sig_file,
                session_storage_path=None,
            )
            harness.microstructure.min_institutional_absorption = min_abs

            zone_bands = [(z.bottom - 160.0, z.top + 160.0) for z in contract.zonas_fvg]
            inst_ms = arr["inst_ms"]
            inst_p = arr["inst_price"]
            inst_q = arr["inst_qty"]
            inst_s = arr["inst_side"]
            inst_b = arr["inst_bid"]
            inst_a = arr["inst_ask"]
            m_sec = arr["m1_sec"]
            traj_ms, traj_last, traj_bid, traj_ask = arr["traj_ms"], arr["traj_last"], arr["traj_bid"], arr["traj_ask"]

            s_ptr = 0
            inst_len = len(inst_ms)
            busy_until_ms = -1
            stops_today = 0
            pending_stop_times: List[int] = []
            m5_buf: List[Candle] = []

            for i in range(len(m_sec)):
                o_sec = int(m_sec[i])
                c_sec = o_sec + 60
                c_ms = (c_sec - midnight_s) * 1000
                o_dt = _utc_wall_dt(o_sec)
                c_dt = _utc_wall_dt(c_sec)
                vwap = float(arr["m1_vwap"][i])

                # Atualiza stops já efetivamente encerrados até o início deste minuto (sem look-ahead!)
                o_ms = (o_sec - midnight_s) * 1000
                while pending_stop_times and pending_stop_times[0] <= o_ms:
                    pending_stop_times.pop(0)
                    stops_today += 1

                if use_orch and c_sec in dd["orch_states"]:
                    base_st = dd["orch_states"][c_sec].model_copy(deep=True)
                    base_st.circuit_breaker = CircuitBreakerState(
                        daily_stops_count=stops_today,
                        max_daily_stops=max_stops,
                        lockout_active=stops_today >= max_stops,
                    )
                    if stops_today >= max_stops:
                        base_st.trading_enabled = False
                        base_st.allowed_direction = TradingDirection.NONE
                    harness.gatekeeper.update_runtime_state(base_st)
                else:
                    harness.gatekeeper.update_runtime_state(make_neutral_runtime(o_dt, stops_today, max_stops))

                has_cooldown = any(z.status.value == "COOLDOWN" for z in harness.state_machine.zones.values())
                last_cd_check_s = -1

                while s_ptr < inst_len and int(inst_ms[s_ptr]) <= c_ms:
                    tms = int(inst_ms[s_ptr])
                    t_sec = tms // 1000
                    while pending_stop_times and pending_stop_times[0] <= tms:
                        pending_stop_times.pop(0)
                        stops_today += 1
                        rt = harness.gatekeeper.runtime_state
                        if rt is not None and stops_today >= max_stops:
                            rt.trading_enabled = False
                            rt.allowed_direction = TradingDirection.NONE
                            rt.circuit_breaker.daily_stops_count = stops_today
                            rt.circuit_breaker.lockout_active = True

                    price = float(inst_p[s_ptr])
                    qty = int(inst_q[s_ptr])
                    sd = int(inst_s[s_ptr])
                    bid = float(inst_b[s_ptr])
                    ask = float(inst_a[s_ptr])
                    aggr = "BUY" if sd == 1 else ("SELL" if sd == -1 else "UNDEFINED")
                    ts = _utc_wall_dt(midnight_s + tms / 1000.0)
                    harness.on_trade(price, qty, aggr, ts)

                    t_only = ts.time()
                    if dtime(9, 5) <= t_only <= dtime(17, 30):
                        near = any(lo <= price <= hi for lo, hi in zone_bands)
                        if near or (has_cooldown and t_sec != last_cd_check_s):
                            last_cd_check_s = t_sec
                            with contextlib.redirect_stdout(io.StringIO()):
                                sig = harness.on_tick(price, ts)
                            if sig is not None:
                                has_cooldown = True
                                d_str = sig.direction.value
                                spr_now = (ask - bid) if (bid > 0 and ask >= bid) else 999.0
                                if use_win and (not _in_prime_window(t_only) or spr_now > 10.0):
                                    s_ptr += 1
                                    continue
                                if use_vwap and ((d_str == "LONG" and price < vwap) or (d_str == "SHORT" and price > vwap)):
                                    s_ptr += 1
                                    continue
                                sig_count += 1
                                if tms > busy_until_ms:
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
                                        busy_until_ms = ex_ms
                                        if outc == "LOSS":
                                            pending_stop_times.append(ex_ms)
                                            pending_stop_times.sort()
                                        trades.append(
                                            TradeResult(
                                                variant=v_name,
                                                engine="ExecutionHarness",
                                                date=dd["date_str"],
                                                signal_time=_ms_to_hhmmss(tms),
                                                entry_time=_ms_to_hhmmss(e_ms),
                                                exit_time=_ms_to_hhmmss(ex_ms),
                                                direction=d_str,
                                                setup_name=sig.setup_name.split(" (")[0],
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

                op = float(arr["m1_open"][i])
                hi = float(arr["m1_high"][i])
                lo = float(arr["m1_low"][i])
                cl = float(arr["m1_close"][i])
                with contextlib.redirect_stdout(io.StringIO()):
                    harness.on_candle_closed(1, op, hi, lo, cl, c_dt)
                m5_buf.append(Candle(1, o_dt, c_dt, op, hi, lo, cl, volume=float(arr["m1_vol"][i]), is_closed=True))
                if c_dt.minute % 5 == 0 and m5_buf:
                    with contextlib.redirect_stdout(io.StringIO()):
                        harness.on_candle_closed(
                            5,
                            m5_buf[0].open,
                            max(b.high for b in m5_buf),
                            min(b.low for b in m5_buf),
                            m5_buf[-1].close,
                            c_dt,
                        )
                    m5_buf.clear()

        summaries.append(summarize_trades(v_name, "ExecutionHarness", desc, sig_count, trades, all_days, rr_nominal=1.60))
        all_trades.extend(trades)
        print(f"      Harness {v_name}: sinais={sig_count}, trades={len(trades)}")
    return summaries, all_trades


def run_b3_opening_drive_suite(days_data: List[Dict[str, Any]], tmp_dir: Path) -> Tuple[List[Dict[str, Any]], List[TradeResult], Dict[str, int]]:
    from whale_ny_monitor import WhaleNYMonitor

    all_days = [d["date_str"] for d in days_data]
    trades_last: List[TradeResult] = []
    trades_l1: List[TradeResult] = []
    diag = {"total_alerts": 0, "operational_alerts": 0, "radar_alerts": 0}

    for dd in days_data:
        z_path = tmp_dir / f"niveis_{dd['date_str']}.json"
        z_path.write_text(dd["h1_contract"].model_dump_json(indent=2), encoding="utf-8")
        rt_path = tmp_dir / f"rt_open_{dd['date_str']}.json"
        first_c_sec = int(dd["arr"]["m1_sec"][0]) + 60
        rt_obj = dd["orch_states"].get(first_c_sec) or make_neutral_runtime(_utc_wall_dt(dd["midnight_s"] + 9 * 3600))
        rt_path.write_text(rt_obj.model_dump_json(indent=2), encoding="utf-8")

        with contextlib.redirect_stdout(io.StringIO()):
            mon = WhaleNYMonitor(
                symbol="WINZ26",
                zones_json_path=str(z_path),
                enable_b3_open=True,
                opening_log_path=None,
                opening_2m_log_path=None,
            )

        arr = dd["arr"]
        midnight_s = dd["midnight_s"]
        prev_c = dd["prev_close"]
        s1_sec = arr["s1_sec"]
        day_open: Optional[float] = None
        run_hi = 0.0
        run_lo = 1e12
        emitted_day = False

        for i in range(len(s1_sec)):
            sec = int(s1_sec[i])
            dt = _utc_wall_dt(sec)
            if dt.time() < dtime(9, 0) or dt.time() > dtime(9, 16):
                continue
            ult = float(arr["s1_last"][i])
            if day_open is None:
                day_open = ult
            run_hi = max(run_hi, ult)
            run_lo = min(run_lo, ult)
            ac = float(arr["s1_cum_buy_vol"][i])
            av = float(arr["s1_cum_sell_vol"][i])
            tot_a = ac + av
            nc = int(arr["s1_cum_buy_trades"][i])
            nv = int(arr["s1_cum_sell_trades"][i])
            bid = float(arr["s1_bid"][i]) or None
            ask = float(arr["s1_ask"][i]) or None
            snap = DDEMarketSnapshot(
                timestamp=dt,
                ult=ult,
                abe=day_open,
                max_p=run_hi,
                min_p=run_lo,
                fec=prev_c,
                var_pct=((ult - prev_c) / prev_c * 100.0) if prev_c else None,
                med=float(arr["s1_vwap"][i]),
                dat=dt.date(),
                hor=dt.time(),
                flei="-",
                neg=int(arr["s1_trades"][i]),
                qtt=float(arr["s1_vol"][i]),
                qul=float(arr["s1_last_qty"][i]),
                ocp=bid,
                ovd=ask,
                agrvolc=ac,
                agrvolv=av,
                agrsaldo=ac - av,
                agrnegc=nc,
                agrnegv=nv,
                agrsaldoneg=nc - nv,
                agrvolcp=(ac / tot_a * 100.0) if tot_a > 0 else None,
                agrvolvp=(av / tot_a * 100.0) if tot_a > 0 else None,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                alerts = mon.ingest_opening_snapshot(snap, emit_console=False, persist=False)
            for al in alerts:
                diag["total_alerts"] += 1
                is_radar = "RADAR" in str(getattr(al, "alert_type", getattr(al, "setup_type", ""))).upper() or str(getattr(al, "severity", "")).upper() == "RADAR"
                direction = str(getattr(al, "direction", "")).upper()
                if is_radar or direction not in ("LONG", "SHORT"):
                    diag["radar_alerts"] += 1
                    continue
                diag["operational_alerts"] += 1
                if emitted_day:
                    continue
                emitted_day = True
                start_ms = (sec - midnight_s) * 1000
                stop_pts = float(getattr(al, "stop_pts", 250.0) or 250.0)
                target_pts = float(getattr(al, "target_pts", 400.0) or 400.0)
                s_name = str(getattr(al, "setup_type", getattr(al, "alert_type", "B3_OPENING_DRIVE")))
                vwap_val = round(float(arr["s1_vwap"][i]), 2)
                for mode, bucket, v_id in (("last_0", trades_last, "S4a_OpenDrive_Last"), ("l1_spread", trades_l1, "S4b_OpenDrive_L1")):
                    sim = simulate_market_trade(
                        arr["traj_ms"], arr["traj_last"], arr["traj_bid"], arr["traj_ask"],
                        start_ms=start_ms,
                        direction=direction,
                        stop_pts=stop_pts,
                        target_pts=target_pts,
                        cost_mode=mode,
                    )
                    if sim:
                        e_ms, ex_ms, ep, xp, sl, tp, outc, pts, spr = sim
                        bucket.append(
                            TradeResult(
                                variant=v_id,
                                engine="B3OpeningDrive",
                                date=dd["date_str"],
                                signal_time=_ms_to_hhmmss(start_ms),
                                entry_time=_ms_to_hhmmss(e_ms),
                                exit_time=_ms_to_hhmmss(ex_ms),
                                direction=direction,
                                setup_name=s_name,
                                entry_price=ep,
                                exit_price=xp,
                                stop_price=sl,
                                target_price=tp,
                                outcome=outc,
                                points=pts,
                                spread_at_entry=spr,
                                vwap_at_signal=vwap_val,
                            )
                        )

    summaries = [
        summarize_trades("S4a_OpenDrive_Last", "B3OpeningDrive", "Abertura B3 09:00-09:15 (ticks/VWAP/zonas H1 causais, sem tags PRT/QTE), Last", diag["operational_alerts"], trades_last, all_days, rr_nominal=1.60),
        summarize_trades("S4b_OpenDrive_L1", "B3OpeningDrive", "S4a com spread L1 real (Bid/Ask)", diag["operational_alerts"], trades_l1, all_days, rr_nominal=1.60),
    ]
    return summaries, [*trades_last, *trades_l1], diag


def run_whale_v2_mt5_diagnostic(days_data: List[Dict[str, Any]], tmp_dir: Path) -> Dict[str, Any]:
    """Executa WhaleFlowV2Engine com `from_mt5_tick` (sem corretora) para medir impacto objetivo."""
    from types import SimpleNamespace

    results: Dict[str, Any] = {}
    for label, tier1_only in (("tier1_only_true", True), ("tier1_only_false", False)):
        total_signals = 0
        total_armed = 0
        total_clusters = 0
        total_trades_fed = 0
        rejections: Dict[str, int] = defaultdict(int)
        for dd in days_data:
            z_path = tmp_dir / f"niveis_w2_{dd['date_str']}.json"
            z_path.write_text(dd["h1_contract"].model_dump_json(indent=2), encoding="utf-8")
            repo = SMCZoneRepository(json_path=str(z_path))
            cfg = WhaleV2Config(tier1_only=tier1_only, passive_only=False)
            eng = WhaleFlowV2Engine(zones_repo=repo, config=cfg)

            arr = dd["arr"]
            midnight_s = dd["midnight_s"]
            # Usa lotes grandes (>= 100 cts) para diagnóstico rápido de disparo via from_mt5_tick
            mask = arr["inst_qty"] >= 100
            ms_arr = arr["inst_ms"][mask]
            p_arr = arr["inst_price"][mask]
            q_arr = arr["inst_qty"][mask]
            s_arr = arr["inst_side"][mask]
            cm = CrossMarketContext(timestamp=_utc_wall_dt(midnight_s + 10 * 3600), allowed_direction="BOTH", trading_enabled=True)

            for idx in range(len(ms_arr)):
                sd = int(s_arr[idx])
                aggr = "BUY" if sd == 1 else ("SELL" if sd == -1 else "UNDEFINED")
                tk = SimpleNamespace(
                    timestamp=_utc_wall_dt(midnight_s + int(ms_arr[idx]) / 1000.0),
                    last=float(p_arr[idx]),
                    volume=float(q_arr[idx]),
                    aggressor=aggr,
                    time_msc=midnight_s * 1000 + int(ms_arr[idx]),
                )
                nt = from_mt5_tick(tk)
                res_ev = eng.on_trade(nt, cm)
                total_clusters += len(res_ev.get("clusters", []))
                total_armed += len(res_ev.get("armed", []))
                total_signals += len(res_ev.get("signals", []))
                total_trades_fed += 1
            for k, v in eng.rejection_counts.items():
                rejections[k] += int(v)
        results[label] = {
            "large_ticks_fed_ge100": total_trades_fed,
            "clusters_formed": total_clusters,
            "setups_armed": total_armed,
            "signals_emitted": total_signals,
            "top_rejections": dict(sorted(rejections.items(), key=lambda kv: -kv[1])[:6]),
        }
    return results


def write_markdown_report(
    meta: Dict[str, Any],
    summaries: Sequence[Dict[str, Any]],
    setup_breakdown: Sequence[Dict[str, Any]],
    open_diag: Dict[str, int],
    whale_diag: Dict[str, Any],
    days_meta: Sequence[Dict[str, Any]],
) -> None:
    def fmt_table(rows: Sequence[Dict[str, Any]]) -> List[str]:
        lines = [
            "| Variante | Descrição | Sinais | Trades | Gain | Loss | EOD | Win Rate | WR (G/L) | Payoff | Expect. (pts) | Total (pts) | R$ (5 ct) | PF | DD Máx (pts) | Dias (+/-) |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
        ]
        for r in rows:
            pf_s = f"{r['profit_factor']:.2f}" if r["profit_factor"] < 900 else "∞"
            po_s = f"{r['payoff']:.2f}" if r["payoff"] < 900 else "∞"
            lines.append(
                f"| `{r['variant']}` | {r['description']} | {r['signals']} | {r['trades']} | "
                f"{r['gains']} | {r['losses']} | {r['eods']} | **{r['win_rate_pct']:.2f}%** | "
                f"{r['win_rate_gl_pct']:.2f}% | {po_s} | **{r['expectancy_pts']:+.1f}** | "
                f"**{r['total_pts']:+.0f}** | R$ {r['brl_5ct']:+,.0f} | {pf_s} | {r['max_dd_pts']:.0f} | "
                f"{r['days_pos']}/{r['days_neg']} |"
            )
        return lines

    lines: List[str] = [
        "# Backtest Histórico Real via MetaTrader 5 — Novembro/2026 (`WINZ26`)",
        "",
        f"- **Gerado em:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- **Servidor MT5:** `{meta.get('server', 'N/D')}`",
        f"- **Ativo principal:** `WINZ26` (Mini-Índice B3, `R$ 0,20/pt/contrato` → `R$ 1,00/pt` em 5 contratos, bruto antes de emolumentos)",
        f"- **Período:** `2026-11-03` a `2026-11-30` (**{meta['trading_days_count']} pregões reais**)",
        f"- **Feriados excluídos:** `2026-11-02` (Finados), `2026-11-20` (Consciência Negra) + finais de semana",
        f"- **Total de ticks reais processados (`COPY_TICKS_TRADE`):** **{meta['total_raw_ticks']:,}**",
        "- **Cross-market `M1` real:** `WDOZ26`, `WSPZ26`, `DI1F29`, `DI1F31`, `PETR4`, `VALE3`, `ITUB4`",
        "- **Referência (Baseline do usuário):** Assertividade `53,85%` | R:R `1,60` (Stop `250` / Alvo `400`) | Expectativa `+100,0 pts/trade`",
        "",
        "## Premissas Metodológicas & Transparência",
        "1. **Zero dado sintético e zero look-ahead bias:** candles `1m` foram agregados diretamente dos ticks reais `COPY_TICKS_TRADE` (com `buy_volume`, `sell_volume`, `delta` e `VWAP` acumulada exata). O `SetupEngine` usou warm-up causal rolante dos 2 pregões anteriores (~1.150 barras `M1`, espelhando o arranque diário ao vivo), e o Dealing Range / zonas `H1` de cada pregão usaram **exclusivamente** barras `H1` fechadas antes das `09:00 BRT` do respectivo dia.",
        "2. **Execução tick-a-tick exata:** preenchimentos limitados (`ce_50`), spread real `Bid`/`Ask` (L1), alvo e stop foram verificados na trajetória comprimida sem perda de toda alteração de `(last, bid, ask)` em milissegundos.",
        "3. **Gestão de posição:** máximo de **1 posição aberta por vez** por variante; encerramento intraday compulsório às `17:55:00 BRT` (`EOD`).",
        "4. **Horário EUA:** Wall Street abriu às `11:30 BRT` durante todo novembro/2026 (blackout NY nas variantes filtradas: `11:28–11:35 BRT`).",
        "5. **Diferenças do MT5 histórico vs Profit DLL paga:** sem `buy_agent`/`sell_agent` (corretoras), sem Book L2 histórico (usado L1 `Bid`/`Ask` real sincronizado no tick) e sem tags Profit-only de pré-leilão (`PRT`/`QTE`/`FLEI`) ou `TTradeType.RLP` explícito.",
        "",
        "## 1. Resumo Consolidado — Todas as Estratégias",
        "",
        *fmt_table(summaries),
        "",
        "## 2. Breakdown por Setup — `SetupEngine` (`S2c_SMC_SP500_L1`, Spread L1 Real)",
        "",
        *(fmt_table(setup_breakdown) if setup_breakdown else ["Nenhum trade emitido."]),
        "",
        "## 3. Diagnóstico `B3OpeningDrive` (09:00–09:15 BRT)",
        f"- Total de alertas emitidos: `{open_diag['total_alerts']}` (Operacionais `>= 80 pts`: `{open_diag['operational_alerts']}` | Radares informativos: `{open_diag['radar_alerts']}`).",
        "- Sem as tags Profit-only de pré-leilão (`PRT`/`QTE`/`FLEI`), a abertura foi ancorada no primeiro negócio real `COPY_TICKS_TRADE` de cada dia.",
        "",
        "## 4. Diagnóstico `WhaleFlowV2` com MT5 Puro (`from_mt5_tick`, sem corretoras)",
        f"- **`tier1_only=True`:** `{whale_diag['tier1_only_true']['large_ticks_fed_ge100']:,}` negócios `>= 100 cts` → clusters: `{whale_diag['tier1_only_true']['clusters_formed']}`, armados: `{whale_diag['tier1_only_true']['setups_armed']}`, **sinais: `{whale_diag['tier1_only_true']['signals_emitted']}`** (rejeições: `{whale_diag['tier1_only_true']['top_rejections']}`).",
        f"- **`tier1_only=False`:** `{whale_diag['tier1_only_false']['large_ticks_fed_ge100']:,}` negócios `>= 100 cts` → clusters: `{whale_diag['tier1_only_false']['clusters_formed']}`, armados: `{whale_diag['tier1_only_false']['setups_armed']}`, **sinais: `{whale_diag['tier1_only_false']['signals_emitted']}`** (rejeições: `{whale_diag['tier1_only_false']['top_rejections']}`).",
        "- *Conclusão técnica:* confirma que a camada de atribuição institucional por corretora (`TIER_1_US`) depende de `buy_agent`/`sell_agent`, ausente na API nativa do MT5.",
        "",
        "## 5. Pregões Processados (Novembro/2026 — `WINZ26`)",
        "",
        "| Data | Ticks Reais | Inst. (`>=20`) | Grandes (`>=100`) | Open | High | Low | Close | VWAP EOD | Spread Médio (RTH) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for dm in days_meta:
        spr_s = f"{dm['mean_spread_rth']:.2f}" if dm["mean_spread_rth"] is not None else "N/D"
        lines.append(
            f"| {dm['date']} | {dm['raw_ticks']:,} | {dm['inst_ticks_ge20']:,} | {dm['large_ticks_ge100']:,} | "
            f"{dm['open']:.0f} | {dm['high']:.0f} | {dm['low']:.0f} | {dm['close']:.0f} | "
            f"{dm['eod_vwap']:.2f} | {spr_s} |"
        )

    REPORT_MD.parent.mkdir(parents=True, exist_ok=True)
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    refresh_s2 = "--refresh-s2" in sys.argv[1:]
    t0 = time.perf_counter()
    meta_path = CACHE_DIR / "meta.json"
    if not meta_path.is_file():
        print(f"[ERRO] Cache não encontrado em {meta_path}. Execute scripts/cache_mt5_nov2026.py primeiro.")
        return 1

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    ctx = np.load(CACHE_DIR / "context.npz", allow_pickle=False)
    cross = CausalCrossMarket(ctx)
    win_h1 = ctx["win_h1"]
    warmup_m1 = ctx["win_m1_warmup"]

    with tempfile.TemporaryDirectory(prefix="mt5_bt_nov2026_") as tmp_str:
        tmp_dir = Path(tmp_str)
        print(f"Carregando {meta['trading_days_count']} pregões ({meta['total_raw_ticks']:,} ticks reais) e construindo estados Cross-Market + zonas H1 causais...")
        days_data: List[Dict[str, Any]] = []
        for idx, dm in enumerate(meta["days"]):
            d_str = dm["date"]
            day_obj = date.fromisoformat(d_str)
            npz = np.load(CACHE_DIR / f"{d_str}.npz", allow_pickle=False)
            arr = {k: npz[k] for k in npz.files}
            npz.close()
            m1_close_secs = [int(s) + 60 for s in arr["m1_sec"]]
            orch_states, _ = cross.build_day_orchestrator_states(day_obj, int(dm["day_midnight_s"]), m1_close_secs, tmp_dir)
            prev_c = cross.prev_close("WINZ26", day_obj) or float(dm["open"])
            h1_contract = build_causal_h1_contract(win_h1, day_obj, prev_c)
            days_data.append(
                {
                    "idx": idx,
                    "date": day_obj,
                    "date_str": d_str,
                    "midnight_s": int(dm["day_midnight_s"]),
                    "prev_close": prev_c,
                    "meta": dm,
                    "arr": arr,
                    "orch_states": orch_states,
                    "h1_contract": h1_contract,
                }
            )
        print(f"Pré-processamento concluído em {time.perf_counter() - t0:.1f}s.")

        if refresh_s2 and REPORT_JSON.is_file() and REPORT_CSV.is_file():
            prev_json = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
            t2 = time.perf_counter()
            print("[2/5] Reexecutando SetupEngine / 8 Setups SMC MTF (respeitando SetupStatus.BLOQUEADO)...")
            s2_sum, s2_tr, s2_brk = run_setup_engine_suite(days_data, warmup_m1, cross)
            print(f"      OK em {time.perf_counter() - t2:.1f}s ({len(s2_tr)} trades totais nas variantes).")
            s1_sum = [r for r in prev_json["summaries"] if r["engine"] == "ScalperGlaucio"]
            s3_sum = [r for r in prev_json["summaries"] if r["engine"] == "ExecutionHarness"]
            s4_sum = [r for r in prev_json["summaries"] if r["engine"] == "B3OpeningDrive"]
            open_diag = prev_json["b3_opening_drive_diag"]
            whale_diag = prev_json["whale_flow_v2_diag"]
            kept_trades: List[TradeResult] = []
            with REPORT_CSV.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh, delimiter=";")
                for row in reader:
                    if row["engine"] == "SetupEngine":
                        continue
                    kept_trades.append(
                        TradeResult(
                            variant=row["variant"],
                            engine=row["engine"],
                            date=row["date"],
                            signal_time=row["signal_time"],
                            entry_time=row["entry_time"],
                            exit_time=row["exit_time"],
                            direction=row["direction"],
                            setup_name=row["setup_name"],
                            entry_price=float(row["entry_price"]),
                            exit_price=float(row["exit_price"]),
                            stop_price=float(row["stop_price"]),
                            target_price=float(row["target_price"]),
                            outcome=row["outcome"],
                            points=float(row["points"]),
                            spread_at_entry=float(row["spread_at_entry"]),
                            vwap_at_signal=float(row["vwap_at_signal"]),
                        )
                    )
            s1_tr = [t for t in kept_trades if t.engine == "ScalperGlaucio"]
            s3_tr = [t for t in kept_trades if t.engine == "ExecutionHarness"]
            s4_tr = [t for t in kept_trades if t.engine == "B3OpeningDrive"]
        else:
            t1 = time.perf_counter()
            print("[1/5] Executando ScalperGlaucio (7 variantes A/B)...")
            s1_sum, s1_tr = run_scalper_glaucio_suite(days_data)
            print(f"      OK em {time.perf_counter() - t1:.1f}s ({len(s1_tr)} trades totais nas variantes).")

            t2 = time.perf_counter()
            print("[2/5] Executando SetupEngine / 8 Setups SMC MTF (7 variantes A/B)...")
            s2_sum, s2_tr, s2_brk = run_setup_engine_suite(days_data, warmup_m1, cross)
            print(f"      OK em {time.perf_counter() - t2:.1f}s ({len(s2_tr)} trades totais nas variantes).")

            t3 = time.perf_counter()
            print("[3/5] Executando ExecutionHarness + MicrostructureFilter tick-a-tick (7 variantes A/B)...")
            s3_sum, s3_tr = run_execution_harness_suite(days_data, tmp_dir)
            print(f"      OK em {time.perf_counter() - t3:.1f}s ({len(s3_tr)} trades totais nas variantes).")

            t4 = time.perf_counter()
            print("[4/5] Executando B3OpeningDrive 09:00-09:15 (snapshots 1s reais)...")
            s4_sum, s4_tr, open_diag = run_b3_opening_drive_suite(days_data, tmp_dir)
            print(f"      OK em {time.perf_counter() - t4:.1f}s (alertas={open_diag}).")

            t5 = time.perf_counter()
            print("[5/5] Executando diagnóstico WhaleFlowV2 via from_mt5_tick (sem corretoras)...")
            whale_diag = run_whale_v2_mt5_diagnostic(days_data, tmp_dir)
            print(f"      OK em {time.perf_counter() - t5:.1f}s ({whale_diag}).")

    all_summaries = [*s1_sum, *s2_sum, *s3_sum, *s4_sum]
    all_trades = [*s1_tr, *s2_tr, *s3_tr, *s4_tr]

    write_markdown_report(meta, all_summaries, s2_brk, open_diag, whale_diag, meta["days"])

    REPORT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with REPORT_CSV.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(
            ["variant", "engine", "date", "signal_time", "entry_time", "exit_time", "direction", "setup_name",
             "entry_price", "exit_price", "stop_price", "target_price", "outcome", "points", "spread_at_entry", "vwap_at_signal"]
        )
        for tr in all_trades:
            writer.writerow(
                [tr.variant, tr.engine, tr.date, tr.signal_time, tr.entry_time, tr.exit_time, tr.direction, tr.setup_name,
                 f"{tr.entry_price:.1f}", f"{tr.exit_price:.1f}", f"{tr.stop_price:.1f}", f"{tr.target_price:.1f}",
                 tr.outcome, f"{tr.points:.1f}", f"{tr.spread_at_entry:.1f}", f"{tr.vwap_at_signal:.2f}"]
            )

    REPORT_JSON.write_text(
        json.dumps(
            {
                "meta": {k: v for k, v in meta.items() if k != "days"},
                "summaries": all_summaries,
                "setup_engine_breakdown_s2c": s2_brk,
                "b3_opening_drive_diag": open_diag,
                "whale_flow_v2_diag": whale_diag,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    print("\n" + "=" * 112)
    print(f"{'VARIANTE':<28} {'SIG':>5} {'TRD':>5} {'G':>4} {'L':>4} {'EOD':>4} {'WR%':>7} {'WR_GL%':>7} {'PAYOFF':>6} {'EXP':>7} {'TOTAL':>8} {'PF':>5} {'DD':>6}")
    print("-" * 112)
    for r in all_summaries:
        pf_s = f"{r['profit_factor']:.2f}" if r["profit_factor"] < 900 else "inf"
        po_s = f"{r['payoff']:.2f}" if r["payoff"] < 900 else "inf"
        print(
            f"{r['variant']:<28} {r['signals']:>5} {r['trades']:>5} {r['gains']:>4} {r['losses']:>4} {r['eods']:>4} "
            f"{r['win_rate_pct']:>6.2f}% {r['win_rate_gl_pct']:>6.2f}% {po_s:>6} {r['expectancy_pts']:>+7.1f} "
            f"{r['total_pts']:>+8.0f} {pf_s:>5} {r['max_dd_pts']:>6.0f}"
        )
    print("=" * 112)
    print(f"\nRelatórios gerados em {time.perf_counter() - t0:.1f}s:")
    print(f"  - {REPORT_MD}")
    print(f"  - {REPORT_CSV}")
    print(f"  - {REPORT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
