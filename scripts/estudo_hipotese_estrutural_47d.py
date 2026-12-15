"""
scripts/estudo_hipotese_estrutural_47d.py
========================================================================================
Estudo Estrutural Científico sobre os 47 Pregões Reais da B3 (`263,7M` ticks reais):
  - Outubro/2026 (21 pregões — IS Mês 1)
  - Novembro/2026 (19 pregões — IS Mês 2)
  - Dezembro/2026 (7 pregões 04/12–14/12 — Out-Of-Sample estrito)

Testa hipóteses estruturais limpas e economicamente fundamentadas (sem data-mining),
avaliando execução L1 real (`Ask`/`Bid`), saída cronológica exata tick-a-tick,
Custo B3 (`-3,0 pts/trade` = R$ 0,60/ct) e Estresse (`-8,0 pts/trade` = B3 + 1 tick).
========================================================================================
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import time as dt_time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.contract import round_to_tick
from core.models import Candle
from core.smc.htf_zone_service import HTFZoneService
from core.smc.vwap_intraday_tracker import VwapIntradayTracker
from core.smc.vwap_smc_config import Fase1Config
from core.smc.vwap_smc_engine import VwapSmcEngine
from scripts.replay_fase1_mt5_real import (
    B3_COST_PTS_PER_TRADE,
    ENTRY_END_SEC,
    ENTRY_START_SEC,
    FLATTEN_MS,
    STRESS_SLIPPAGE_PTS,
    DaySpec,
    TickExitResult,
    _aggregate_m1_struct_to_htf,
    _prep_exit_price_array,
    _prepare_causal_warmups,
    _wall_dt_from_mt5_sec,
    compute_portfolio_metrics,
    discover_days,
    eval_tick_exit_policy,
)

# Políticas cronológicas exatas avaliadas para cada candidato
EXIT_POLICIES: Dict[str, Dict[str, Any]] = {
    "TP175": {"tp_mode": "fixed", "tp_val": 175.0},
    "TP200": {"tp_mode": "fixed", "tp_val": 200.0},
    "TP250": {"tp_mode": "fixed", "tp_val": 250.0},
    "TP300": {"tp_mode": "fixed", "tp_val": 300.0},
    "TP350": {"tp_mode": "fixed", "tp_val": 350.0},
    "TP250_BE100": {"tp_mode": "fixed", "tp_val": 250.0, "be_trigger": 100.0, "be_lock": 0.0},
    "TP250_BE120": {"tp_mode": "fixed", "tp_val": 250.0, "be_trigger": 120.0, "be_lock": 0.0},
    "TP300_BE120": {"tp_mode": "fixed", "tp_val": 300.0, "be_trigger": 120.0, "be_lock": 0.0},
    "RR_20": {"tp_mode": "rr", "tp_val": 2.0},
    "RR_25": {"tp_mode": "rr", "tp_val": 2.5},
    "RR_25_BE120": {"tp_mode": "rr", "tp_val": 2.5, "be_trigger": 120.0, "be_lock": 0.0},
}


def _collect_day_rich_candidates(
    args_tuple: Tuple[DaySpec, np.ndarray, Fase1Config],
) -> List[Dict[str, Any]]:
    """Coleta todos os sinais EXECUTADO_MERCADO candidatos com metadados ricos de regime VWAP."""
    spec, warmup_m1, cfg = args_tuple
    day_npz = dict(np.load(spec.npz_path, allow_pickle=False))
    meta = json.loads(spec.json_path.read_text(encoding="utf-8"))
    day_midnight_s = int(meta["day_midnight_s"])
    day_open_s = day_midnight_s + 9 * 3600

    htf_service = HTFZoneService(timeframes=cfg.htf_timeframes, min_fvg_size=cfg.htf_min_fvg_size)
    for tf in htf_service.timeframes:
        for hb in _aggregate_m1_struct_to_htf(warmup_m1, tf, day_open_s, cfg.htf_warmup_bars):
            htf_service.register_htf_candle(hb)

    vwap_tracker = VwapIntradayTracker(
        min_samples_for_sigma=cfg.min_vwap_bars_for_sigma,
        sustained_bars_required=1,
    )
    engine = VwapSmcEngine(
        symbol=spec.symbol,
        config=cfg,
        vwap_tracker=vwap_tracker,
        htf_service=htf_service,
    )

    s1_sec = day_npz["s1_sec"].astype(np.int64)
    s1_last = day_npz["s1_last"].astype(np.float64)
    ds1_vol = np.diff(day_npz["s1_vol"].astype(np.float64), prepend=0.0)
    traj_ms = day_npz["traj_ms"].astype(np.int64)
    traj_last = day_npz["traj_last"].astype(np.int32)
    traj_bid = day_npz["traj_bid"].astype(np.int32)
    traj_ask = day_npz["traj_ask"].astype(np.int32)
    eod_idx = int(np.searchsorted(traj_ms, FLATTEN_MS, side="right"))
    exit_px_buy = _prep_exit_price_array(True, traj_last, traj_bid, traj_ask)
    exit_px_sell = _prep_exit_price_array(False, traj_last, traj_bid, traj_ask)

    m1_sec = day_npz["m1_sec"].astype(np.int64)
    m1_open = day_npz["m1_open"].astype(np.float64)
    m1_high = day_npz["m1_high"].astype(np.float64)
    m1_low = day_npz["m1_low"].astype(np.float64)
    m1_close = day_npz["m1_close"].astype(np.float64)
    m1_vol = day_npz["m1_vol"].astype(np.float64)
    m1_trades = day_npz["m1_trades"].astype(np.int64)
    m1_buy_vol = day_npz["m1_buy_vol"].astype(np.float64)
    m1_sell_vol = day_npz["m1_sell_vol"].astype(np.float64)

    s1_cursor = 0
    n_s1 = len(s1_sec)
    vwap_hist: List[float] = []
    vwap_side_flips_30m: List[str] = []
    out: List[Dict[str, Any]] = []

    for i in range(len(m1_sec)):
        open_s = int(m1_sec[i])
        close_s = open_s + 60
        sec_of_day_close = close_s - day_midnight_s
        close_ms = sec_of_day_close * 1000

        while s1_cursor < n_s1 and int(s1_sec[s1_cursor]) < close_s:
            w = float(ds1_vol[s1_cursor])
            if w > 0.0:
                vwap_tracker.update_sample(
                    float(s1_last[s1_cursor]),
                    w,
                    _wall_dt_from_mt5_sec(int(s1_sec[s1_cursor])),
                    source="MT5_TICKS",
                )
            s1_cursor += 1

        if close_ms > FLATTEN_MS:
            break

        c_m1 = Candle(
            timeframe=1,
            open_time=_wall_dt_from_mt5_sec(open_s),
            close_time=_wall_dt_from_mt5_sec(close_s),
            open=float(m1_open[i]),
            high=float(m1_high[i]),
            low=float(m1_low[i]),
            close=float(m1_close[i]),
            volume=float(m1_vol[i]),
            trades_count=int(m1_trades[i]),
            buy_volume=float(m1_buy_vol[i]),
            sell_volume=float(m1_sell_vol[i]),
            is_closed=True,
        )
        signals = engine.on_candle_closed(c_m1, update_vwap_with_candle=False, warmup_only=False)
        vsnap = engine.last_vwap_snapshot
        if vsnap and vsnap.vwap_valor is not None:
            vwap_hist.append(float(vsnap.vwap_valor))
            vwap_side_flips_30m.append(vsnap.regime_vwap)

        if not signals:
            continue
        if not (ENTRY_START_SEC <= sec_of_day_close <= ENTRY_END_SEC):
            continue

        # Métricas causais de regime VWAP (anti-chop)
        sustained = int(vsnap.sustained_bars) if vsnap else 0
        vwap_slope_15m = (vwap_hist[-1] - vwap_hist[-16]) if len(vwap_hist) >= 16 else 0.0
        recent_sides = vwap_side_flips_30m[-30:]
        flips_30m = sum(1 for k in range(1, len(recent_sides)) if recent_sides[k] != recent_sides[k - 1])
        m1_delta = float(m1_buy_vol[i] - m1_sell_vol[i])

        for sig in signals:
            if sig.decisao != "EXECUTADO_MERCADO":
                continue

            entry_idx = int(np.searchsorted(traj_ms, close_ms, side="left"))
            if entry_idx >= eod_idx:
                continue

            is_buy = sig.direcao == "BUY"
            entry_px = (
                (float(traj_ask[entry_idx]) if traj_ask[entry_idx] > 0 else float(traj_last[entry_idx]))
                if is_buy
                else (float(traj_bid[entry_idx]) if traj_bid[entry_idx] > 0 else float(traj_last[entry_idx]))
            )
            exit_arr = exit_px_buy if is_buy else exit_px_sell
            start_i = entry_idx + 1
            arr_slice = exit_arr[start_i:eod_idx] if start_i < eod_idx else np.empty(0, dtype=np.float64)
            favor_shared = ((arr_slice - entry_px) if is_buy else (entry_px - arr_slice)) if arr_slice.size else None

            pol_res: Dict[str, TickExitResult] = {}
            for pname, ps in EXIT_POLICIES.items():
                if ps["tp_mode"] == "rr":
                    tp_pts = round_to_tick(max(100.0, sig.sl_pontos * float(ps["tp_val"])), cfg.tick_size)
                else:
                    tp_pts = float(ps["tp_val"])
                tp_px = round_to_tick(
                    (sig.preco_referencia + tp_pts) if is_buy else (sig.preco_referencia - tp_pts),
                    cfg.tick_size,
                )
                pol_res[pname] = eval_tick_exit_policy(
                    is_buy=is_buy,
                    entry_idx=entry_idx,
                    entry_px=entry_px,
                    sl_price=sig.sl_price,
                    tp_price=tp_px,
                    traj_ms=traj_ms,
                    exit_px_full=exit_arr,
                    eod_idx=eod_idx,
                    favor=favor_shared,
                    be_trigger_pts=ps.get("be_trigger"),
                    be_lock_pts=float(ps.get("be_lock", 0.0)),
                )

            slope_aligned = (vwap_slope_15m > 0.0) if is_buy else (vwap_slope_15m < 0.0)
            delta_aligned = (m1_delta > 0.0) if is_buy else (m1_delta < 0.0)

            out.append(
                {
                    "split": spec.split,
                    "month": spec.day.strftime("%Y-%m"),
                    "date": spec.day.isoformat(),
                    "entry_ms": int(traj_ms[entry_idx]),
                    "time_brt": sig.timestamp_sinal.time(),
                    "direcao": sig.direcao,
                    "setup": sig.setup,
                    "dist_abs": abs(float(sig.dist_vwap_pts)),
                    "sigma_abs": abs(float(sig.dist_vwap_sigma)),
                    "htf_zona": sig.htf_zona_confluente,
                    "gatilho": sig.gatilho_tipo,
                    "sl_pontos": float(sig.sl_pontos),
                    "sustained_bars": sustained,
                    "flips_30m": flips_30m,
                    "vwap_slope_15m": vwap_slope_15m,
                    "slope_aligned": slope_aligned,
                    "delta_aligned": delta_aligned,
                    "policies": pol_res,
                }
            )
    return out


def sim_portfolio(
    cands: Sequence[Dict[str, Any]],
    *,
    policy: str = "TP175",
    flt: Optional[Callable[[Dict[str, Any]], bool]] = None,
    cooldown_stops: int = 0,
    cooldown_min: int = 0,
    daily_dd_cap: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Simula portfólio sequencial 1-pos/vez e devolve métricas por split: OCT, NOV, IS(40d), OOS_DEC(7d), ALL(47d)."""
    by_day: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in cands:
        by_day[c["date"]].append(c)

    pnls_by_bucket: Dict[str, List[float]] = defaultdict(list)
    for d in sorted(by_day.keys()):
        day_cands = sorted(by_day[d], key=lambda x: x["entry_ms"])
        busy_until = -1
        last_min: Optional[int] = None
        consec = 0
        cool_until = -1
        day_pnl = 0.0
        for c in day_cands:
            if flt is not None and not flt(c):
                continue
            em = c["entry_ms"]
            if em < busy_until:
                continue
            if last_min is not None and (em // 60_000) == last_min:
                continue
            if cool_until > 0 and em < cool_until:
                continue
            if daily_dd_cap is not None and day_pnl <= daily_dd_cap:
                continue
            res: TickExitResult = c["policies"][policy]
            busy_until = res.exit_ms
            last_min = em // 60_000
            day_pnl += res.pnl_pts
            if res.pnl_pts < 0:
                consec += 1
                if cooldown_stops > 0 and consec >= cooldown_stops:
                    cool_until = res.exit_ms + cooldown_min * 60_000
                    consec = 0
            elif res.pnl_pts > 0:
                consec = 0

            pnls_by_bucket["ALL"].append(res.pnl_pts)
            if c["split"] == "IS_OCT":
                pnls_by_bucket["OCT"].append(res.pnl_pts)
                pnls_by_bucket["IS"].append(res.pnl_pts)
            elif c["split"] == "IS_NOV":
                pnls_by_bucket["NOV"].append(res.pnl_pts)
                pnls_by_bucket["IS"].append(res.pnl_pts)
            else:
                pnls_by_bucket["DEC"].append(res.pnl_pts)

    result: Dict[str, Dict[str, Any]] = {}
    for b in ("OCT", "NOV", "IS", "DEC", "ALL"):
        p = pnls_by_bucket[b]
        result[b] = {
            "gross": compute_portfolio_metrics(p, 0.0),
            "net": compute_portfolio_metrics(p, B3_COST_PTS_PER_TRADE),
            "stress": compute_portfolio_metrics(p, B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS),
        }
    return result


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    t0 = time.perf_counter()
    specs = discover_days()
    cfg = Fase1Config(
        enable_vwap_smc_fase1=True,
        enable_htf_confluence_filter=True,
        enable_shadow_limit_2m=False,
        enable_profit_rtd_shadow=False,
    )
    warmups = _prepare_causal_warmups(specs)
    tasks = [(specs[i], warmups[i], cfg) for i in range(len(specs))]
    workers = min(6, max(1, (os.cpu_count() or 2) - 1))

    print(f"Coletando candidatos estruturais nos {len(specs)} pregões reais ({workers} workers)...")
    all_cands: List[Dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for res in pool.map(_collect_day_rich_candidates, tasks):
            all_cands.extend(res)
    print(f"Coletados {len(all_cands)} sinais candidatos em {time.perf_counter() - t0:.1f}s.\n")

    # Helpers de filtro limpos e interpretáveis
    def is_tend(c): return c["setup"] == "TENDENCIA_VWAP"
    def is_ret(c): return c["setup"] == "RETORNO_VWAP"
    def no_fvg60(c): return c["htf_zona"] != "FVG_60M"
    def tend_cap(max_d): return lambda c: is_ret(c) or (is_tend(c) and c["dist_abs"] <= max_d)
    def tend_band(min_d, max_d): return lambda c: is_ret(c) or (is_tend(c) and min_d <= c["dist_abs"] <= max_d)

    hypotheses: List[Tuple[str, Dict[str, Any]]] = [
        ("H00_BASELINE_FASE1 (TP175)", dict(policy="TP175")),
        # --- Bloco A: Distância VWAP & HTF ---
        ("H01_TEND_MAX350 (corta 350-600)", dict(policy="TP175", flt=tend_cap(350))),
        ("H02_TEND_MAX250 (corta >250)", dict(policy="TP175", flt=tend_cap(250))),
        ("H03_SEM_FVG60M (remove ima 60m)", dict(policy="TP175", flt=no_fvg60)),
        ("H04_TEND_MAX350 + SEM_FVG60M", dict(policy="TP175", flt=lambda c: tend_cap(350)(c) and no_fvg60(c))),
        ("H05_APENAS_SEM_HTF_NONE (TEND <=350 limpo)", dict(policy="TP175", flt=lambda c: c["htf_zona"] == "NONE")),
        ("H06_SEM_HTF_NONE + RETORNO_VWAP", dict(policy="TP175", flt=lambda c: c["htf_zona"] == "NONE" or is_ret(c))),
        # --- Bloco B: Anti-Chop VWAP (sustained_bars / flips / slope / delta M1) ---
        ("H07_VWAP_SUSTAINED>=10m", dict(policy="TP175", flt=lambda c: is_ret(c) or c["sustained_bars"] >= 10)),
        ("H08_VWAP_SUSTAINED>=20m", dict(policy="TP175", flt=lambda c: is_ret(c) or c["sustained_bars"] >= 20)),
        ("H09_VWAP_FLIPS30M<=2 (anti-lateral)", dict(policy="TP175", flt=lambda c: is_ret(c) or c["flips_30m"] <= 2)),
        ("H10_VWAP_SLOPE15M_ALINHADO", dict(policy="TP175", flt=lambda c: is_ret(c) or c["slope_aligned"])),
        ("H11_DELTA_M1_ALINHADO (agressao B3)", dict(policy="TP175", flt=lambda c: c["delta_aligned"])),
        ("H12_TEND_BAND_80_350 (fora miolo 0-80)", dict(policy="TP175", flt=tend_band(80, 350))),
        # --- Bloco C: Horário + Estrutural Limpo ---
        ("H13_APOS11H30 + TEND_MAX350 + SEM_FVG60M", dict(policy="TP175", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and tend_cap(350)(c) and no_fvg60(c))),
        ("H14_APOS11H30 + SEM_HTF_OU_RETORNO", dict(policy="TP175", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        ("H15_APOS10H00 + SEM_HTF_OU_RETORNO", dict(policy="TP175", flt=lambda c: c["time_brt"] >= dt_time(10, 0) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        # --- Bloco D: Payoff / Alvo Estrutural (TP250, TP300, R:R 2.0/2.5) ---
        ("H16_BASELINE + TP250", dict(policy="TP250")),
        ("H17_BASELINE + TP300", dict(policy="TP300")),
        ("H18_BASELINE + RR_25", dict(policy="RR_25")),
        ("H19_APOS11H30 + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(11, 30))),
        ("H20_APOS11H30 + TP300", dict(policy="TP300", flt=lambda c: c["time_brt"] >= dt_time(11, 30))),
        ("H21_APOS11H30 + RR_25", dict(policy="RR_25", flt=lambda c: c["time_brt"] >= dt_time(11, 30))),
        ("H22_SEM_HTF_OU_RETORNO + TP250", dict(policy="TP250", flt=lambda c: c["htf_zona"] == "NONE" or is_ret(c))),
        ("H23_SEM_HTF_OU_RETORNO + TP300", dict(policy="TP300", flt=lambda c: c["htf_zona"] == "NONE" or is_ret(c))),
        ("H24_SEM_HTF_OU_RETORNO + RR_25", dict(policy="RR_25", flt=lambda c: c["htf_zona"] == "NONE" or is_ret(c))),
        ("H25_APOS10H00 + SEM_HTF_OU_RETORNO + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(10, 0) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        ("H26_APOS11H30 + SEM_HTF_OU_RETORNO + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        ("H27_APOS11H30 + SEM_HTF_OU_RETORNO + TP300", dict(policy="TP300", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        ("H28_APOS11H30 + SEM_HTF_OU_RETORNO + RR_25", dict(policy="RR_25", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        ("H29_APOS11H30 + SEM_FVG60M + TEND_MAX350 + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and tend_cap(350)(c) and no_fvg60(c))),
        ("H30_APOS11H30 + SEM_FVG60M + TEND_MAX350 + TP300", dict(policy="TP300", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and tend_cap(350)(c) and no_fvg60(c))),
        ("H31_APOS11H30 + SEM_FVG60M + TEND_MAX350 + RR_25", dict(policy="RR_25", flt=lambda c: c["time_brt"] >= dt_time(11, 30) and tend_cap(350)(c) and no_fvg60(c))),
        # --- Bloco E: RETORNO_VWAP puro em vários payoffs ---
        ("H32_RETORNO_VWAP + TP175", dict(policy="TP175", flt=is_ret)),
        ("H33_RETORNO_VWAP + TP250", dict(policy="TP250", flt=is_ret)),
        ("H34_RETORNO_VWAP + TP300", dict(policy="TP300", flt=is_ret)),
        ("H35_RETORNO_VWAP + TP350", dict(policy="TP350", flt=is_ret)),
        ("H36_RETORNO_VWAP + RR_25", dict(policy="RR_25", flt=is_ret)),
        ("H37_RETORNO_VWAP + TP250_BE120", dict(policy="TP250_BE120", flt=is_ret)),
        # --- Bloco F: Melhores combinações + Cooldown / Anti-Chop ---
        ("H38_APOS10H + SEM_HTF_OU_RET + FLIPS<=2 + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(10, 0) and (c["htf_zona"] == "NONE" or is_ret(c)) and (is_ret(c) or c["flips_30m"] <= 2))),
        ("H39_APOS10H + SEM_HTF_OU_RET + SUST>=10 + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(10, 0) and (c["htf_zona"] == "NONE" or is_ret(c)) and (is_ret(c) or c["sustained_bars"] >= 10))),
        ("H40_APOS10H + SEM_HTF_OU_RET + COOL2S30 + TP250", dict(policy="TP250", cooldown_stops=2, cooldown_min=30, flt=lambda c: c["time_brt"] >= dt_time(10, 0) and (c["htf_zona"] == "NONE" or is_ret(c)))),
        ("H41_APOS10H + SEM_FVG60 + TEND<=350 + SUST>=10 + TP250", dict(policy="TP250", flt=lambda c: c["time_brt"] >= dt_time(10, 0) and tend_cap(350)(c) and no_fvg60(c) and (is_ret(c) or c["sustained_bars"] >= 10))),
    ]

    md_lines: List[str] = [
        "# Estudo de Hipóteses Estruturais — 47 Pregões Reais (Out + Nov IS vs. Dez OOS)",
        "",
        "- **Splits:** `OCT` (`21` pregões) + `NOV` (`19` pregões) = **`IS` (`40` pregões)** | `DEC` = **`OOS` (`7` pregões)**",
        "- **Custos:** Todos os valores `Líq B3` já descontam Spread L1 real + **`3,0 pts/trade`** (R$ 0,60/ct); `Stress` desconta **`8,0 pts/trade`** (+1 tick extra).",
        "",
        "| Hipótese | OCT Líq | NOV Líq | IS (40d) Tr / WR / Líq B3 / PF / Stress | OOS DEC (7d) Tr / WR / Líq B3 / PF / Stress | 3 Meses Positivos? |",
        "| --- | ---: | ---: | :---: | :---: | :---: |",
    ]

    print(f"{'HIPOTESE':<52} | {'OCT':>7} | {'NOV':>7} | {'IS(40d) LiqB3 (PF/Tr)':>22} | {'DEC OOS LiqB3 (PF/Tr)':>22} | {'ALL Stress':>10}")
    print("-" * 136)

    winners: List[Tuple[str, Dict[str, Any]]] = []
    for name, kw in hypotheses:
        r = sim_portfolio(all_cands, **kw)
        oct_n = r["OCT"]["net"]
        nov_n = r["NOV"]["net"]
        is_n = r["IS"]["net"]
        is_s = r["IS"]["stress"]
        dec_n = r["DEC"]["net"]
        dec_s = r["DEC"]["stress"]
        all_s = r["ALL"]["stress"]

        all3_pos = (oct_n["total_pts"] > 0) and (nov_n["total_pts"] > 0) and (dec_n["total_pts"] > 0)
        both_is_oos_pos = (is_n["total_pts"] > 0) and (dec_n["total_pts"] > 0)
        flag = "SIM (3/3)" if all3_pos else ("IS+OOS" if both_is_oos_pos else "NAO")

        if both_is_oos_pos:
            winners.append((name, r))

        print(
            f"{name:<52} | {oct_n['total_pts']:+7.0f} | {nov_n['total_pts']:+7.0f} | "
            f"{is_n['total_pts']:+7.0f} ({is_n['pf']:4.2f}/{is_n['trades']:3d}) | "
            f"{dec_n['total_pts']:+7.0f} ({dec_n['pf']:4.2f}/{dec_n['trades']:2d}) | "
            f"{all_s['total_pts']:+10.0f}  [{flag}]"
        )
        md_lines.append(
            f"| `{name}` | {oct_n['total_pts']:+.0f} | {nov_n['total_pts']:+.0f} | "
            f"{is_n['trades']} / {is_n['wr']:.1f}% / **{is_n['total_pts']:+.0f}** / {is_n['pf']:.2f} / {is_s['total_pts']:+.0f} | "
            f"{dec_n['trades']} / {dec_n['wr']:.1f}% / **{dec_n['total_pts']:+.0f}** / {dec_n['pf']:.2f} / {dec_s['total_pts']:+.0f} | "
            f"{flag} |"
        )

    md_lines.append("")
    md_lines.append(f"## Hipóteses Positivas Líquidas em AMBOS IS (40d) e OOS (7d): `{len(winners)}` de `{len(hypotheses)}`")
    md_lines.append("")
    for name, r in sorted(winners, key=lambda x: x[1]["ALL"]["net"]["total_pts"], reverse=True):
        all_n = r["ALL"]["net"]
        all_s = r["ALL"]["stress"]
        md_lines.append(
            f"- **`{name}`**: ALL `47d` = `{all_n['trades']}` trades, WR `{all_n['wr']:.1f}%`, "
            f"Líq B3 **`{all_n['total_pts']:+.0f} pts`** (PF `{all_n['pf']:.2f}`, MaxDD `{all_n['max_dd_pts']:.0f}`, "
            f"R$ `{all_n['brl_5ct']:+,.2f}` em 5 cts) | Stress `-8 pts`: **`{all_s['total_pts']:+.0f} pts`** "
            f"(OCT `{r['OCT']['net']['total_pts']:+.0f}` / NOV `{r['NOV']['net']['total_pts']:+.0f}` / DEC `{r['DEC']['net']['total_pts']:+.0f}`)"
        )

    out_md = ROOT / "data" / "relatorios" / "estudo_hipotese_estrutural_47d.md"
    out_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"\n[OK] Estudo estrutural salvo em: {out_md} (total {time.perf_counter() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
