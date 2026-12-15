"""
scripts/replay_fase1_mt5_real.py
========================================================================================
Replay / Backtest Determinístico da Fase 1 (`VwapSmcEngine` + `HTFZoneService` +
`VwapIntradayTracker` + `ShadowLimitSimulator`) sobre dados 100% REAIS tick-a-tick do
MetaTrader 5:
  - In-Sample (IS)     : Outubro + Novembro/2026 (`data/mt5_cache_oct2026` + `nov2026`, 40 pregões)
  - Out-Of-Sample (OOS): Dezembro/2026 (`data/mt5_cache_dec2026`, 7 pregões reais incl. 14/12)

Princípios científicos e de realismo rigoroso:
  1. ZERO alteração nas fórmulas de produção — instancia diretamente `VwapSmcEngine`,
     `HTFZoneService`, `VwapIntradayTracker` e `ShadowLimitSimulator`.
  2. ZERO look-ahead bias:
     - Warmup HTF (`5m/10m/15m/30m/60m`) construído estritamente com barras fechadas `< D 09:00`.
     - VWAP e `std_vwap` alimentados causalmente por séries reais de 1 segundo (`s1_last`, `ds1_vol`)
       estritamente anteriores ao fechamento de cada candle M1.
  3. Execução realista L1 (`Bid`/`Ask` reais em milissegundos na trajetória `traj_*`):
     - Compra a mercado entra no `Ask` e sai no `Bid`; Venda entra no `Bid` e sai no `Ask`.
     - Desempate intratick conservador (SL prevalece sobre TP no mesmo tick) e slippage real
       de stop preservado (`min(sl, bid)` / `max(sl, ask)`).
     - Custos B3 modelados explicitamente (`R$ 0,60` round-trip/contrato = `3,0 pts`) +
       teste de estresse com `+1 tick` (`5,0 pts`) de slippage adicional (`8,0 pts` totais).
  4. Simulador cronológico exato tick-a-tick de Breakeven, Trailing Stop e Alvos Alternativos
     (sem aproximação otimista por MFE: se bater +100 e voltar ao 0 antes de +175, sai no BE!).
  5. Exporta CSVs 100% compatíveis com `scripts/relatorio_fase1_pos_pregao.py` e gera
     relatório completo IS vs. OOS em `data/relatorios/estudo_replay_fase1_out_nov_dez_2026.md`.
========================================================================================
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.contract import TZ_BRASILIA, round_to_tick
from core.models import Candle
from core.smc.htf_zone_service import HTFZoneService
from core.smc.shadow_limit_simulator import ShadowLimitSimulator
from core.smc.vwap_intraday_tracker import VwapIntradayTracker
from core.smc.vwap_smc_config import Fase1Config
from core.smc.vwap_smc_engine import VwapSmcEngine, VwapSmcSignal
from scripts.relatorio_fase1_pos_pregao import analyze_phase1_records, render_markdown_report

ENTRY_START_SEC = 9 * 3600 + 3 * 60   # 09:03:00 BRT
ENTRY_END_SEC = 17 * 3600             # 17:00:00 BRT
FLATTEN_MS = (17 * 3600 + 55 * 60) * 1000  # 17:55:00 BRT em ms desde 00:00
B3_COST_PTS_PER_TRADE = 3.0           # R$ 0,60 round-trip / R$ 0,20 por ponto
STRESS_SLIPPAGE_PTS = 5.0             # +1 tick extra de slippage (estresse)
POINT_VALUE_BRL = 0.20

CSV_HEADERS = [
    "signal_id",
    "timestamp_sinal",
    "timestamp_ordem_mt5",
    "latencia_envio_ms",
    "ativo",
    "direcao",
    "setup",
    "regime_vwap",
    "vwap_valor",
    "dist_vwap_pts",
    "dist_vwap_sigma",
    "htf_zona_confluente",
    "gatilho_tipo",
    "decisao",
    "preco_entrada",
    "sl_pontos",
    "tp_pontos",
    "resultado_pontos",
    "motivo_saida",
    "mfe_pts",
    "mae_pts",
    "shadow_limite_2m_status",
    "rtd_status",
    "rtd_inst_saldo_15s",
    "rtd_inst_saldo_30s",
    "rtd_players_ativos",
    "motivo_decisao",
    "shadow_limite_pts",
    "cross_market_dir",
    "ticket",
]


def _wall_dt_from_mt5_sec(sec: int) -> datetime:
    """Converte timestamp MT5 (horário BRT gravado como epoch UTC) para `datetime` TZ_BRASILIA."""
    u = datetime.fromtimestamp(int(sec), tz=timezone.utc)
    return datetime(u.year, u.month, u.day, u.hour, u.minute, u.second, tzinfo=TZ_BRASILIA)


def _wall_dt_from_day_ms(day: date, ms_from_midnight: int) -> datetime:
    base = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=TZ_BRASILIA)
    return base + timedelta(milliseconds=int(ms_from_midnight))


def _aggregate_m1_struct_to_htf(
    m1_arr: np.ndarray,
    tf_minutes: int,
    cutoff_sec: int,
    max_bars: int = 120,
) -> List[Candle]:
    """Agrega barras M1 estruturadas do MT5 (`time < cutoff_sec`) em candles HTF fechados."""
    if m1_arr is None or len(m1_arr) == 0:
        return []
    times = np.asarray(m1_arr["time"], dtype=np.int64)
    # Apenas barras cujo fechamento (`time + 60`) é <= cutoff_sec
    mask = (times + 60) <= cutoff_sec
    if not np.any(mask):
        return []
    sub = m1_arr[mask]
    # Limita busca às últimas ~max_bars * tf_minutes * 2 barras M1 para rapidez
    keep_m1 = max(2000, max_bars * tf_minutes * 2)
    if len(sub) > keep_m1:
        sub = sub[-keep_m1:]

    t = np.asarray(sub["time"], dtype=np.int64)
    o = np.asarray(sub["open"], dtype=np.float64)
    h = np.asarray(sub["high"], dtype=np.float64)
    l = np.asarray(sub["low"], dtype=np.float64)
    c = np.asarray(sub["close"], dtype=np.float64)
    v_real = np.asarray(sub["real_volume"], dtype=np.float64) if "real_volume" in sub.dtype.names else np.zeros_like(o)
    v_tick = np.asarray(sub["tick_volume"], dtype=np.float64) if "tick_volume" in sub.dtype.names else np.ones_like(o)
    v = np.where(v_real > 0.0, v_real, v_tick)

    tf_sec = tf_minutes * 60
    buckets = (t // tf_sec) * tf_sec
    uniq, first_idx = np.unique(buckets, return_index=True)
    last_idx = np.empty_like(first_idx)
    last_idx[:-1] = first_idx[1:] - 1
    last_idx[-1] = len(t) - 1

    b_open = o[first_idx]
    b_high = np.maximum.reduceat(h, first_idx)
    b_low = np.minimum.reduceat(l, first_idx)
    b_close = c[last_idx]
    b_vol = np.add.reduceat(v, first_idx)

    # Mantém apenas barras já fechadas antes do cutoff_sec
    closed_mask = (uniq + tf_sec) <= cutoff_sec
    idxs = np.flatnonzero(closed_mask)
    if idxs.size > max_bars:
        idxs = idxs[-max_bars:]

    candles: List[Candle] = []
    for k in idxs:
        open_s = int(uniq[k])
        candles.append(
            Candle(
                timeframe=tf_minutes,
                open_time=_wall_dt_from_mt5_sec(open_s),
                close_time=_wall_dt_from_mt5_sec(open_s + tf_sec),
                open=float(b_open[k]),
                high=float(b_high[k]),
                low=float(b_low[k]),
                close=float(b_close[k]),
                volume=float(b_vol[k]),
                trades_count=int(last_idx[k] - first_idx[k] + 1),
                is_closed=True,
            )
        )
    return candles


def _build_m1_struct_from_day_npz(day_npz: Dict[str, np.ndarray]) -> np.ndarray:
    """Converte as barras M1 de um dia em cache para dtype compatível com `context.npz`."""
    n = len(day_npz["m1_sec"])
    dt = np.dtype([
        ("time", "<i8"),
        ("open", "<f8"),
        ("high", "<f8"),
        ("low", "<f8"),
        ("close", "<f8"),
        ("tick_volume", "<u8"),
        ("spread", "<i4"),
        ("real_volume", "<u8"),
    ])
    out = np.zeros(n, dtype=dt)
    out["time"] = day_npz["m1_sec"].astype(np.int64)
    out["open"] = day_npz["m1_open"].astype(np.float64)
    out["high"] = day_npz["m1_high"].astype(np.float64)
    out["low"] = day_npz["m1_low"].astype(np.float64)
    out["close"] = day_npz["m1_close"].astype(np.float64)
    out["tick_volume"] = np.maximum(1, day_npz["m1_trades"]).astype(np.uint64)
    out["real_volume"] = np.maximum(1, np.rint(day_npz["m1_vol"])).astype(np.uint64)
    return out


@dataclass
class TickExitResult:
    exit_reason: str        # "TP" | "SL" | "BE" | "TRAIL" | "ZERAGEM_HORARIO"
    exit_ms: int
    entry_px: float
    exit_px: float
    pnl_pts: float
    mfe_pts: float
    mae_pts: float


def _prep_exit_price_array(
    is_buy: bool,
    traj_last: np.ndarray,
    traj_bid: np.ndarray,
    traj_ask: np.ndarray,
) -> np.ndarray:
    """Preço executável de saída: Bid para LONG, Ask para SHORT (fallback Last onde quote==0)."""
    if is_buy:
        return np.where(traj_bid > 0, traj_bid, traj_last).astype(np.float64)
    return np.where(traj_ask > 0, traj_ask, traj_last).astype(np.float64)


def eval_tick_exit_policy(
    *,
    is_buy: bool,
    entry_idx: int,
    entry_px: float,
    sl_price: float,
    tp_price: float,
    traj_ms: np.ndarray,
    exit_px_full: np.ndarray,
    eod_idx: int,
    favor: Optional[np.ndarray] = None,
    be_trigger_pts: Optional[float] = None,
    be_lock_pts: float = 0.0,
    trail_arm_pts: Optional[float] = None,
    trail_dist_pts: float = 50.0,
) -> TickExitResult:
    """
    Avalia a saída cronológica EXATA tick-a-tick (sem viés otimista de MFE) desde
    `entry_idx + 1` até `eod_idx` (`17:55:00` BRT).
    """
    start_i = entry_idx + 1
    if start_i >= eod_idx:
        px = float(exit_px_full[min(entry_idx, len(exit_px_full) - 1)])
        pnl = (px - entry_px) if is_buy else (entry_px - px)
        return TickExitResult("ZERAGEM_HORARIO", int(traj_ms[min(entry_idx, len(traj_ms) - 1)]), entry_px, px, pnl, 0.0, 0.0)

    arr = exit_px_full[start_i:eod_idx]
    n = arr.size
    if n == 0:
        px = float(exit_px_full[entry_idx])
        pnl = (px - entry_px) if is_buy else (entry_px - px)
        return TickExitResult("ZERAGEM_HORARIO", int(traj_ms[entry_idx]), entry_px, px, pnl, 0.0, 0.0)

    if favor is None:
        favor = (arr - entry_px) if is_buy else (entry_px - arr)

    # 1. Primeiro toque no SL original e TP original
    sl_hits = np.flatnonzero(arr <= sl_price) if is_buy else np.flatnonzero(arr >= sl_price)
    tp_hits = np.flatnonzero(arr >= tp_price) if is_buy else np.flatnonzero(arr <= tp_price)
    idx_sl = int(sl_hits[0]) if sl_hits.size else n + 1
    idx_tp = int(tp_hits[0]) if tp_hits.size else n + 1

    # 2. Breakeven cronológico exato
    if be_trigger_pts is not None and be_trigger_pts > 0.0:
        trig_hits = np.flatnonzero(favor >= be_trigger_pts)
        idx_trig = int(trig_hits[0]) if trig_hits.size else n + 1
        if idx_trig < idx_sl and idx_trig < idx_tp and (idx_trig + 1) < n:
            be_sl = (entry_px + be_lock_pts) if is_buy else (entry_px - be_lock_pts)
            post = arr[idx_trig + 1 :]
            be_hits = np.flatnonzero(post <= be_sl) if is_buy else np.flatnonzero(post >= be_sl)
            idx_be = (idx_trig + 1 + int(be_hits[0])) if be_hits.size else n + 1
            if idx_be <= idx_tp and idx_be < n:
                # Sai no BE (preservando eventual gap adverso através do BE)
                fill_px = min(be_sl, float(arr[idx_be])) if is_buy else max(be_sl, float(arr[idx_be]))
                pnl = (fill_px - entry_px) if is_buy else (entry_px - fill_px)
                seg = favor[: idx_be + 1]
                return TickExitResult(
                    "BE",
                    int(traj_ms[start_i + idx_be]),
                    entry_px,
                    fill_px,
                    round(pnl, 2),
                    round(max(0.0, float(np.max(seg))), 2),
                    round(max(0.0, float(-np.min(seg))), 2),
                )

    # 3. Trailing Stop cronológico exato (armado em `trail_arm_pts`, distância `trail_dist_pts`)
    if trail_arm_pts is not None and trail_arm_pts > 0.0:
        trig_hits = np.flatnonzero(favor >= trail_arm_pts)
        idx_trig = int(trig_hits[0]) if trig_hits.size else n + 1
        if idx_trig < idx_sl and idx_trig < idx_tp and (idx_trig + 1) < n:
            post_fav = favor[idx_trig:]
            run_max = np.maximum.accumulate(post_fav)
            drawback = run_max - post_fav
            tr_hits = np.flatnonzero(drawback[1:] >= trail_dist_pts)
            idx_tr = (idx_trig + 1 + int(tr_hits[0])) if tr_hits.size else n + 1
            if idx_tr <= idx_tp and idx_tr < n:
                # Stop móvel atingido
                dyn_stop_fav = float(run_max[idx_tr - idx_trig]) - trail_dist_pts
                fill_fav = min(dyn_stop_fav, float(favor[idx_tr]))
                fill_px = (entry_px + fill_fav) if is_buy else (entry_px - fill_fav)
                seg = favor[: idx_tr + 1]
                return TickExitResult(
                    "TRAIL",
                    int(traj_ms[start_i + idx_tr]),
                    entry_px,
                    fill_px,
                    round(fill_fav, 2),
                    round(max(0.0, float(np.max(seg))), 2),
                    round(max(0.0, float(-np.min(seg))), 2),
                )

    # 4. Resolução padrão SL vs TP vs Zeragem 17:55 (conservador: SL vence empate no mesmo tick)
    if idx_sl <= idx_tp and idx_sl < n:
        fill_px = min(sl_price, float(arr[idx_sl])) if is_buy else max(sl_price, float(arr[idx_sl]))
        pnl = (fill_px - entry_px) if is_buy else (entry_px - fill_px)
        seg = favor[: idx_sl + 1]
        return TickExitResult(
            "SL",
            int(traj_ms[start_i + idx_sl]),
            entry_px,
            fill_px,
            round(pnl, 2),
            round(max(0.0, float(np.max(seg))), 2),
            round(max(0.0, float(-np.min(seg))), 2),
        )
    if idx_tp < n:
        fill_px = float(tp_price)
        pnl = (fill_px - entry_px) if is_buy else (entry_px - fill_px)
        seg = favor[: idx_tp + 1]
        return TickExitResult(
            "TP",
            int(traj_ms[start_i + idx_tp]),
            entry_px,
            fill_px,
            round(pnl, 2),
            round(max(0.0, float(np.max(seg))), 2),
            round(max(0.0, float(-np.min(seg))), 2),
        )

    # Zeragem compulsória às 17:55
    fill_px = float(arr[-1])
    pnl = (fill_px - entry_px) if is_buy else (entry_px - fill_px)
    return TickExitResult(
        "ZERAGEM_HORARIO",
        int(traj_ms[start_i + n - 1]),
        entry_px,
        fill_px,
        round(pnl, 2),
        round(max(0.0, float(np.max(favor))), 2),
        round(max(0.0, float(-np.min(favor))), 2),
    )


def eval_shadow_limit_2m_fast(
    sig: VwapSmcSignal,
    sig_close_ms: int,
    traj_ms: np.ndarray,
    traj_last: np.ndarray,
    eod_idx: int,
    ttl_ms: int = 120_000,
    inv_favor_pts: float = 100.0,
    target_pts: float = 175.0,
    tick_size: float = 5.0,
) -> Tuple[str, float, float, float]:
    """
    Replica exatamente `ShadowLimitSimulator` (Seção 5.2) de forma vetorizada sobre `traj_last`.
    Retorna `(status, result_pts, mfe_pts, mae_pts)`.
    """
    is_buy = sig.direcao == "BUY"
    limit_px = round_to_tick(sig.candle_mid_50, tick_size)
    sl_px = round_to_tick(sig.sl_price, tick_size)
    if is_buy:
        tp_px = round_to_tick(limit_px + target_pts, tick_size)
        inv_px = round_to_tick(sig.preco_referencia + inv_favor_pts, tick_size)
    else:
        tp_px = round_to_tick(limit_px - target_pts, tick_size)
        inv_px = round_to_tick(sig.preco_referencia - inv_favor_pts, tick_size)

    i_start = int(np.searchsorted(traj_ms, sig_close_ms, side="left"))
    i_exp = min(eod_idx, int(np.searchsorted(traj_ms, sig_close_ms + ttl_ms, side="left")))
    if i_start >= eod_idx:
        return "EXPIRADO_2M", 0.0, 0.0, 0.0

    # Fase PENDING (até exp_ms)
    pend = traj_last[i_start:i_exp].astype(np.float64)
    if pend.size == 0:
        return "EXPIRADO_2M", 0.0, 0.0, 0.0

    inv_hits = np.flatnonzero(pend >= inv_px) if is_buy else np.flatnonzero(pend <= inv_px)
    fill_hits = np.flatnonzero(pend <= limit_px) if is_buy else np.flatnonzero(pend >= limit_px)
    idx_inv = int(inv_hits[0]) if inv_hits.size else pend.size + 1
    idx_fill = int(fill_hits[0]) if fill_hits.size else pend.size + 1

    if idx_inv <= idx_fill and idx_inv < pend.size:
        return "INVALIDADO_100PTS", 0.0, 0.0, 0.0
    if idx_fill >= pend.size:
        return "EXPIRADO_2M", 0.0, 0.0, 0.0

    # Fase FILLED (a partir do tick seguinte ao preenchimento, até EOD)
    fill_abs = i_start + idx_fill + 1
    if fill_abs >= eod_idx:
        px = float(traj_last[min(eod_idx - 1, len(traj_last) - 1)])
        res = (px - limit_px) if is_buy else (limit_px - px)
        return ("PREENCHIDO_TP" if res >= 0.0 else "PREENCHIDO_SL"), round(res, 2), 0.0, 0.0

    post = traj_last[fill_abs:eod_idx].astype(np.float64)
    favor = (post - limit_px) if is_buy else (limit_px - post)
    sl_hits = np.flatnonzero(post <= sl_px) if is_buy else np.flatnonzero(post >= sl_px)
    tp_hits = np.flatnonzero(post >= tp_px) if is_buy else np.flatnonzero(post <= tp_px)
    idx_sl = int(sl_hits[0]) if sl_hits.size else post.size + 1
    idx_tp = int(tp_hits[0]) if tp_hits.size else post.size + 1

    if idx_sl <= idx_tp and idx_sl < post.size:
        res = (sl_px - limit_px) if is_buy else (limit_px - sl_px)
        seg = favor[: idx_sl + 1]
        return "PREENCHIDO_SL", round(res, 2), round(max(0.0, float(np.max(seg))), 2), round(max(0.0, float(-np.min(seg))), 2)
    if idx_tp < post.size:
        res = (tp_px - limit_px) if is_buy else (limit_px - tp_px)
        seg = favor[: idx_tp + 1]
        return "PREENCHIDO_TP", round(res, 2), round(max(0.0, float(np.max(seg))), 2), round(max(0.0, float(-np.min(seg))), 2)

    px = float(post[-1])
    res = (px - limit_px) if is_buy else (limit_px - px)
    return (
        ("PREENCHIDO_TP" if res >= 0.0 else "PREENCHIDO_SL"),
        round(res, 2),
        round(max(0.0, float(np.max(favor))), 2),
        round(max(0.0, float(-np.min(favor))), 2),
    )


@dataclass
class DaySpec:
    split: str          # "IS_OCT" | "IS_NOV" | "OOS_DEC"
    day: date
    symbol: str
    cache_dir: Path
    npz_path: Path
    json_path: Path


def discover_days() -> List[DaySpec]:
    """Descobre todos os pregões reais em cache (Out + Nov = IS, Dez = OOS)."""
    specs: List[DaySpec] = []
    mapping = [
        ("IS_OCT", ROOT / "data" / "mt5_cache_oct2026"),
        ("IS_NOV", ROOT / "data" / "mt5_cache_nov2026"),
        ("OOS_DEC", ROOT / "data" / "mt5_cache_dec2026"),
    ]
    for split, cdir in mapping:
        if not cdir.is_dir():
            continue
        meta_p = cdir / "meta.json"
        sym_by_day: Dict[str, str] = {}
        default_sym = "WINZ26"
        if meta_p.is_file():
            m = json.loads(meta_p.read_text(encoding="utf-8"))
            default_sym = str(m.get("symbol") or "WINZ26")
            for dm in m.get("days", []):
                if "date" in dm and "symbol" in dm:
                    sym_by_day[str(dm["date"])] = str(dm["symbol"])
        for npz_p in sorted(cdir.glob("2026-*.npz")):
            ds = npz_p.stem
            day = date.fromisoformat(ds)
            sym = sym_by_day.get(ds)
            if not sym:
                if split == "IS_OCT":
                    sym = "WINV26" if day < date(2026, 10, 14) else "WINZ26"
                else:
                    sym = "WINZ26"
            specs.append(DaySpec(split, day, sym, cdir, npz_p, cdir / f"{ds}.json"))
    return specs


@dataclass
class DaySignalBundle:
    """Todos os sinais gerados pelo motor Fase 1 em 1 pregão + índices de trajetória para simulações."""

    spec: DaySpec
    all_signals: List[Tuple[VwapSmcSignal, int]]          # (signal, close_ms_from_midnight)
    shadow_results: Dict[str, Tuple[str, float, float, float]]
    # Dados leves mantidos apenas durante o processamento do dia


def replay_day_collect_signals(
    spec: DaySpec,
    warmup_m1_history: np.ndarray,
    cfg: Fase1Config,
    extra_slippage_pts: float = 0.0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], np.ndarray]:
    """
    Executa o replay causal completo de 1 pregão real.
    Retorna:
      - `csv_rows`: linhas no formato oficial `fase1_vwap_smc_sinais.csv` (Baseline Fase 1, 1 pos/vez)
      - `candidate_signals`: lista rica de todos os sinais `EXECUTADO_MERCADO` candidatos do dia
        com trajetórias/saídas pré-calculadas para TODAS as políticas (BE, Trailing, TPs alternativos)
        e suporte à re-simulação sequencial de portfólio com 1 posição por vez!
      - `day_m1_struct`: barras M1 reais deste dia para encadear no warmup causal do dia seguinte.
    """
    day_npz = dict(np.load(spec.npz_path, allow_pickle=False))
    meta = json.loads(spec.json_path.read_text(encoding="utf-8"))
    day_midnight_s = int(meta["day_midnight_s"])

    # 1. Warmup estritamente causal do HTFZoneService (`time + 60 <= day 09:00`)
    day_open_s = day_midnight_s + 9 * 3600
    htf_service = HTFZoneService(
        timeframes=cfg.htf_timeframes,
        min_fvg_size=cfg.htf_min_fvg_size,
    )
    for tf in htf_service.timeframes:
        htf_bars = _aggregate_m1_struct_to_htf(
            warmup_m1_history,
            tf_minutes=tf,
            cutoff_sec=day_open_s,
            max_bars=cfg.htf_warmup_bars,
        )
        for hb in htf_bars:
            htf_service.register_htf_candle(hb)

    vwap_tracker = VwapIntradayTracker(
        min_samples_for_sigma=cfg.min_vwap_bars_for_sigma,
        sustained_bars_required=cfg.vwap_sustained_bars,
    )
    engine = VwapSmcEngine(
        symbol=spec.symbol,
        config=cfg,
        vwap_tracker=vwap_tracker,
        htf_service=htf_service,
    )

    # 2. Arrays de 1s (para VWAP/sigma causais exatos) e trajetória tick-a-tick
    s1_sec = day_npz["s1_sec"].astype(np.int64)
    s1_last = day_npz["s1_last"].astype(np.float64)
    s1_cum_vol = day_npz["s1_vol"].astype(np.float64)
    ds1_vol = np.diff(s1_cum_vol, prepend=0.0)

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

    # Políticas de saída pré-calculadas para cada candidato (cronologicamente exatas!)
    POLICY_SPECS: Dict[str, Dict[str, Any]] = {
        "BASE_TP175": {"tp_pts": 175.0},
        "BE_80": {"tp_pts": 175.0, "be_trigger_pts": 80.0, "be_lock_pts": 0.0},
        "BE_100": {"tp_pts": 175.0, "be_trigger_pts": 100.0, "be_lock_pts": 0.0},
        "BE_110": {"tp_pts": 175.0, "be_trigger_pts": 110.0, "be_lock_pts": 0.0},
        "BE_120": {"tp_pts": 175.0, "be_trigger_pts": 120.0, "be_lock_pts": 0.0},
        "BE_100_LOCK20": {"tp_pts": 175.0, "be_trigger_pts": 100.0, "be_lock_pts": 20.0},
        "TRAIL_100_50": {"tp_pts": 175.0, "trail_arm_pts": 100.0, "trail_dist_pts": 50.0},
        "TRAIL_100_40": {"tp_pts": 175.0, "trail_arm_pts": 100.0, "trail_dist_pts": 40.0},
        "TP_120": {"tp_pts": 120.0},
        "TP_140": {"tp_pts": 140.0},
        "TP_150": {"tp_pts": 150.0},
        "TP_200": {"tp_pts": 200.0},
        "TP_250": {"tp_pts": 250.0},
        "TP_250_BE100": {"tp_pts": 250.0, "be_trigger_pts": 100.0, "be_lock_pts": 0.0},
    }

    csv_rows: List[Dict[str, Any]] = []
    candidate_records: List[Dict[str, Any]] = []

    # Controle de posição única do Baseline Fase 1
    base_busy_until_ms = -1
    ticket_seq = 0

    for i in range(len(m1_sec)):
        open_s = int(m1_sec[i])
        close_s = open_s + 60
        sec_of_day_close = close_s - day_midnight_s
        close_ms = sec_of_day_close * 1000

        # Alimenta VWAP/sigma estritamente até close_s (todas amostras s1_sec < close_s)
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

        # Encerra geração de sinais após 17:55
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

        # Warmup até 09:03:00 BRT (exatamente como no robô ao vivo)
        signals = engine.on_candle_closed(c_m1, update_vwap_with_candle=False, warmup_only=False)
        if not signals:
            continue

        for sig in signals:
            in_window = ENTRY_START_SEC <= sec_of_day_close <= ENTRY_END_SEC

            if sig.decisao == "SKIP_ZONA_PROIBIDA":
                csv_rows.append(_make_csv_row(sig, decisao="SKIP_ZONA_PROIBIDA", motivo_saida="NAO_APLICAVEL"))
                continue

            if sig.decisao == "SKIP_STOP_ESTIRADO":
                if in_window:
                    sh_status, sh_pts, sh_mfe, sh_mae = eval_shadow_limit_2m_fast(
                        sig,
                        close_ms,
                        traj_ms,
                        traj_last,
                        eod_idx,
                        ttl_ms=cfg.shadow_limit_ttl_seconds * 1000,
                        inv_favor_pts=cfg.shadow_limit_invalidate_favor_pts,
                        target_pts=cfg.target_pts,
                        tick_size=cfg.tick_size,
                    )
                else:
                    sh_status, sh_pts, sh_mfe, sh_mae = "NAO_APLICAVEL", 0.0, 0.0, 0.0
                csv_rows.append(
                    _make_csv_row(
                        sig,
                        decisao="SKIP_STOP_ESTIRADO",
                        motivo_saida="NAO_APLICAVEL",
                        mfe_pts=sh_mfe,
                        mae_pts=sh_mae,
                        shadow_status=sh_status,
                        shadow_pts=sh_pts,
                    )
                )
                continue

            # --- Sinal candidato EXECUTADO_MERCADO ---
            if not in_window:
                csv_rows.append(
                    _make_csv_row(
                        sig,
                        decisao="SKIP_ZONA_PROIBIDA",
                        motivo_decisao="ROUTER_BLOCKED: FORA_JANELA_ENTRADAS (09:03-17:00)",
                        motivo_saida="NAO_APLICAVEL",
                    )
                )
                continue

            entry_idx = int(np.searchsorted(traj_ms, close_ms, side="left"))
            if entry_idx >= eod_idx:
                continue

            is_buy = sig.direcao == "BUY"
            if is_buy:
                raw_px = float(traj_ask[entry_idx]) if traj_ask[entry_idx] > 0 else float(traj_last[entry_idx])
                entry_px = raw_px + extra_slippage_pts
            else:
                raw_px = float(traj_bid[entry_idx]) if traj_bid[entry_idx] > 0 else float(traj_last[entry_idx])
                entry_px = raw_px - extra_slippage_pts

            exit_arr = exit_px_buy if is_buy else exit_px_sell

            # Avalia TODAS as políticas cronologicamente exatas para este candidato (reusando `favor`)
            start_i = entry_idx + 1
            arr_slice = exit_arr[start_i:eod_idx] if start_i < eod_idx else np.empty(0, dtype=np.float64)
            favor_shared = ((arr_slice - entry_px) if is_buy else (entry_px - arr_slice)) if arr_slice.size else None

            policies_out: Dict[str, TickExitResult] = {}
            for pname, pspec in POLICY_SPECS.items():
                tp_pts = float(pspec["tp_pts"])
                tp_px = round_to_tick(
                    (sig.preco_referencia + tp_pts) if is_buy else (sig.preco_referencia - tp_pts),
                    cfg.tick_size,
                )
                policies_out[pname] = eval_tick_exit_policy(
                    is_buy=is_buy,
                    entry_idx=entry_idx,
                    entry_px=entry_px,
                    sl_price=sig.sl_price,
                    tp_price=tp_px,
                    traj_ms=traj_ms,
                    exit_px_full=exit_arr,
                    eod_idx=eod_idx,
                    favor=favor_shared,
                    be_trigger_pts=pspec.get("be_trigger_pts"),
                    be_lock_pts=float(pspec.get("be_lock_pts", 0.0)),
                    trail_arm_pts=pspec.get("trail_arm_pts"),
                    trail_dist_pts=float(pspec.get("trail_dist_pts", 50.0)),
                )

            base_res = policies_out["BASE_TP175"]
            entry_ms = int(traj_ms[entry_idx])

            # Guarda candidato completo para simulações sequenciais de portfólio Fase 2A
            candidate_records.append(
                {
                    "split": spec.split,
                    "date": spec.day.isoformat(),
                    "symbol": spec.symbol,
                    "signal_id": sig.signal_id,
                    "timestamp_sinal": sig.timestamp_sinal,
                    "entry_ms": entry_ms,
                    "direcao": sig.direcao,
                    "setup": sig.setup,
                    "regime_vwap": sig.regime_vwap,
                    "dist_vwap_pts": sig.dist_vwap_pts,
                    "dist_vwap_sigma": sig.dist_vwap_sigma,
                    "htf_zona": sig.htf_zona_confluente,
                    "gatilho": sig.gatilho_tipo,
                    "has_sweep": sig.has_sweep,
                    "is_choch": sig.is_choch,
                    "is_bos": sig.is_bos,
                    "sl_pontos": sig.sl_pontos,
                    "raw_stop_dist": sig.raw_stop_dist_pts,
                    "entry_px": entry_px,
                    "base_taken": entry_ms >= base_busy_until_ms,
                    "policies": policies_out,
                }
            )

            # Execução sequencial Baseline Fase 1 (máx 1 posição aberta por vez)
            if entry_ms < base_busy_until_ms:
                csv_rows.append(
                    _make_csv_row(
                        sig,
                        decisao="SKIP_ZONA_PROIBIDA",
                        motivo_decisao="ROUTER_BLOCKED: EXISTING_OPEN_POSITION",
                        motivo_saida="NAO_APLICAVEL",
                    )
                )
                continue

            ticket_seq += 1
            base_busy_until_ms = base_res.exit_ms
            csv_rows.append(
                _make_csv_row(
                    sig,
                    decisao="EXECUTADO_MERCADO",
                    preco_entrada=entry_px,
                    resultado_pontos=base_res.pnl_pts,
                    motivo_saida=base_res.exit_reason,
                    mfe_pts=base_res.mfe_pts,
                    mae_pts=base_res.mae_pts,
                    order_ts=_wall_dt_from_day_ms(spec.day, entry_ms),
                    ticket=f"R{spec.day.strftime('%m%d')}{ticket_seq:03d}",
                )
            )

    day_m1_struct = _build_m1_struct_from_day_npz(day_npz)
    return csv_rows, candidate_records, day_m1_struct


def _make_csv_row(
    sig: VwapSmcSignal,
    *,
    decisao: str,
    motivo_saida: str,
    preco_entrada: Optional[float] = None,
    resultado_pontos: float = 0.0,
    mfe_pts: float = 0.0,
    mae_pts: float = 0.0,
    shadow_status: str = "NAO_APLICAVEL",
    shadow_pts: float = 0.0,
    motivo_decisao: Optional[str] = None,
    order_ts: Optional[datetime] = None,
    ticket: str = "",
) -> Dict[str, Any]:
    return {
        "signal_id": sig.signal_id,
        "timestamp_sinal": sig.timestamp_sinal.isoformat(),
        "timestamp_ordem_mt5": order_ts.isoformat() if order_ts else "",
        "latencia_envio_ms": "15.0" if decisao == "EXECUTADO_MERCADO" else "0.0",
        "ativo": sig.ativo,
        "direcao": sig.direcao,
        "setup": sig.setup,
        "regime_vwap": sig.regime_vwap,
        "vwap_valor": f"{sig.vwap_valor:.2f}",
        "dist_vwap_pts": f"{sig.dist_vwap_pts:.2f}",
        "dist_vwap_sigma": f"{sig.dist_vwap_sigma:.3f}",
        "htf_zona_confluente": sig.htf_zona_confluente,
        "gatilho_tipo": sig.gatilho_tipo,
        "decisao": decisao,
        "preco_entrada": f"{(sig.preco_referencia if preco_entrada is None else preco_entrada):.1f}",
        "sl_pontos": f"{sig.sl_pontos:.1f}",
        "tp_pontos": f"{sig.tp_pontos:.1f}",
        "resultado_pontos": f"{resultado_pontos:.1f}",
        "motivo_saida": motivo_saida,
        "mfe_pts": f"{mfe_pts:.1f}",
        "mae_pts": f"{mae_pts:.1f}",
        "shadow_limite_2m_status": shadow_status,
        "rtd_status": "OFFLINE",
        "rtd_inst_saldo_15s": "0.0",
        "rtd_inst_saldo_30s": "0.0",
        "rtd_players_ativos": "",
        "motivo_decisao": sig.motivo_decisao if motivo_decisao is None else motivo_decisao,
        "shadow_limite_pts": f"{shadow_pts:.1f}",
        "cross_market_dir": "BOTH",
        "ticket": ticket,
    }


def _write_csv(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_HEADERS, delimiter=";")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def compute_portfolio_metrics(
    pnls: Sequence[float],
    cost_pts: float = 0.0,
) -> Dict[str, Any]:
    """Calcula métricas completas (brutas ou líquidas de custo/slippage por trade)."""
    n = len(pnls)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "be": 0,
            "wr": 0.0,
            "total_pts": 0.0,
            "exp_pts": 0.0,
            "pf": 0.0,
            "max_dd_pts": 0.0,
            "brl_1ct": 0.0,
            "brl_5ct": 0.0,
        }
    adj = [float(p) - float(cost_pts) for p in pnls]
    wins = sum(1 for p in adj if p > 0.0)
    losses = sum(1 for p in adj if p < 0.0)
    be = n - wins - losses
    tot = sum(adj)
    gp = sum(p for p in adj if p > 0.0)
    gl = abs(sum(p for p in adj if p < 0.0))
    pf = (gp / gl) if gl > 0.0 else (99.9 if gp > 0.0 else 0.0)
    eq = peak = max_dd = 0.0
    for p in adj:
        eq += p
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "be": be,
        "wr": round(wins / n * 100.0, 2),
        "total_pts": round(tot, 1),
        "exp_pts": round(tot / n, 2),
        "pf": round(pf, 2),
        "max_dd_pts": round(max_dd, 1),
        "brl_1ct": round(tot * POINT_VALUE_BRL, 2),
        "brl_5ct": round(tot * POINT_VALUE_BRL * 5.0, 2),
    }


def simulate_sequential_portfolio(
    candidates: Sequence[Dict[str, Any]],
    *,
    policy_name: str = "BASE_TP175",
    signal_filter: Optional[Callable[[Dict[str, Any]], bool]] = None,
    cooldown_stops: int = 0,
    cooldown_min: int = 0,
    daily_dd_cap_pts: Optional[float] = None,
    no_same_minute_reentry: bool = False,
) -> List[Tuple[Dict[str, Any], TickExitResult]]:
    """
    Re-simula um portfólio sequencial (máximo 1 posição aberta por vez) respeitando
    exatamente o `exit_ms` real da política escolhida, filtros de entrada, cooldown
    pós-stops consecutivos e trava de DD diário.
    """
    by_day: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        by_day[c["date"]].append(c)

    executed: List[Tuple[Dict[str, Any], TickExitResult]] = []
    for day_str in sorted(by_day.keys()):
        day_cands = sorted(by_day[day_str], key=lambda x: x["entry_ms"])
        busy_until_ms = -1
        last_entry_min: Optional[int] = None
        consec_stops = 0
        cooldown_until_ms = -1
        day_pnl = 0.0

        for cand in day_cands:
            if signal_filter is not None and not signal_filter(cand):
                continue
            entry_ms = int(cand["entry_ms"])
            if entry_ms < busy_until_ms:
                continue
            if no_same_minute_reentry and last_entry_min is not None and (entry_ms // 60_000) == last_entry_min:
                continue
            if cooldown_until_ms > 0 and entry_ms < cooldown_until_ms:
                continue
            if daily_dd_cap_pts is not None and day_pnl <= daily_dd_cap_pts:
                continue

            res: TickExitResult = cand["policies"][policy_name]
            executed.append((cand, res))
            busy_until_ms = res.exit_ms
            last_entry_min = entry_ms // 60_000
            day_pnl += res.pnl_pts

            if res.pnl_pts < 0.0:
                consec_stops += 1
                if cooldown_stops > 0 and consec_stops >= cooldown_stops:
                    cooldown_until_ms = res.exit_ms + cooldown_min * 60_000
                    consec_stops = 0
            elif res.pnl_pts > 0.0:
                consec_stops = 0

    return executed


def load_initial_m1_context(cache_dir: Path, symbol: str) -> np.ndarray:
    """Carrega histórico M1 causal de `context.npz` para warmup do primeiro dia do mês."""
    ctx_p = cache_dir / "context.npz"
    if not ctx_p.is_file():
        return np.array([])
    ctx = np.load(ctx_p, allow_pickle=False)
    for key in (f"{symbol}_m1", "win_m1_all", "win_m1_warmup"):
        if key in ctx.files and len(ctx[key]) > 0:
            return ctx[key]
    return np.array([])


def _replay_day_worker(
    args_tuple: Tuple[DaySpec, np.ndarray, Fase1Config, float],
) -> Tuple[DaySpec, List[Dict[str, Any]], List[Dict[str, Any]], float]:
    spec, warmup_slice, cfg, extra_slippage_pts = args_tuple
    ts_day = time.perf_counter()
    day_rows, day_cands, _ = replay_day_collect_signals(
        spec,
        warmup_slice,
        cfg,
        extra_slippage_pts=extra_slippage_pts,
    )
    return spec, day_rows, day_cands, (time.perf_counter() - ts_day)


def _prepare_causal_warmups(specs: Sequence[DaySpec]) -> List[np.ndarray]:
    """
    Pré-monta de forma estritamente causal o histórico M1 (`time < D 09:00`) de cada dia
    (últimas 15.000 barras M1 por símbolo, suficiente para 120 barras H1 = 7.200 min),
    permitindo paralelizar a execução dos 47 dias sem qualquer look-ahead.
    """
    m1_hist_by_sym: Dict[str, np.ndarray] = {}
    warmups: List[np.ndarray] = []

    for idx, spec in enumerate(specs):
        if spec.symbol not in m1_hist_by_sym:
            m1_hist_by_sym[spec.symbol] = load_initial_m1_context(spec.cache_dir, spec.symbol)
        elif spec.split == "OOS_DEC" and idx > 0 and specs[idx - 1].split != "OOS_DEC":
            dec_ctx = load_initial_m1_context(spec.cache_dir, spec.symbol)
            if len(dec_ctx) > 0:
                prev = m1_hist_by_sym[spec.symbol]
                if len(prev) > 0:
                    comb = np.concatenate([prev, dec_ctx])
                    _, uniq_idx = np.unique(comb["time"], return_index=True)
                    m1_hist_by_sym[spec.symbol] = comb[uniq_idx]
                else:
                    m1_hist_by_sym[spec.symbol] = dec_ctx

        meta = json.loads(spec.json_path.read_text(encoding="utf-8"))
        day_open_s = int(meta["day_midnight_s"]) + 9 * 3600
        hist = m1_hist_by_sym[spec.symbol]
        if len(hist) > 0:
            causal = hist[(hist["time"] + 60) <= day_open_s]
            if len(causal) > 15000:
                causal = causal[-15000:]
            warmups.append(causal.copy())
        else:
            warmups.append(np.array([]))

        # Carrega apenas arrays M1 leves do dia para encadear no dia seguinte
        with np.load(spec.npz_path, allow_pickle=False) as z:
            day_m1 = _build_m1_struct_from_day_npz(
                {k: z[k] for k in ("m1_sec", "m1_open", "m1_high", "m1_low", "m1_close", "m1_trades", "m1_vol")}
            )
        prev = m1_hist_by_sym[spec.symbol]
        if len(prev) > 0 and len(day_m1) > 0:
            comb = np.concatenate([prev, day_m1])
            _, uniq_idx = np.unique(comb["time"], return_index=True)
            m1_hist_by_sym[spec.symbol] = comb[uniq_idx]
        elif len(day_m1) > 0:
            m1_hist_by_sym[spec.symbol] = day_m1

    return warmups


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Replay Real Determinístico da Fase 1 (Out+Nov IS / Dez OOS)")
    parser.add_argument("--extra-slippage-pts", type=float, default=0.0, help="Slippage adicional na entrada (além do spread L1 real).")
    parser.add_argument("--workers", type=int, default=min(6, max(1, (os.cpu_count() or 2) - 1)), help="Processos paralelos.")
    args = parser.parse_args()

    t0 = time.perf_counter()
    specs = discover_days()
    if not specs:
        print("[ERRO] Nenhum pregão em cache encontrado.")
        return 1

    cfg = Fase1Config(
        enable_vwap_smc_fase1=True,
        enable_htf_confluence_filter=True,
        enable_shadow_limit_2m=True,
        enable_profit_rtd_shadow=False,
    )

    all_csv_rows: List[Dict[str, Any]] = []
    is_csv_rows: List[Dict[str, Any]] = []
    oos_csv_rows: List[Dict[str, Any]] = []
    all_candidates: List[Dict[str, Any]] = []
    per_day_stats: List[Dict[str, Any]] = []

    print(f"Preparando warmups causais e iniciando Replay Real Fase 1 sobre {len(specs)} pregões ({args.workers} workers)...")
    warmups = _prepare_causal_warmups(specs)
    tasks = [(specs[i], warmups[i], cfg, args.extra_slippage_pts) for i in range(len(specs))]

    results_ordered: List[Tuple[DaySpec, List[Dict[str, Any]], List[Dict[str, Any]], float]] = []
    if args.workers > 1:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for idx, res in enumerate(pool.map(_replay_day_worker, tasks), 1):
                spec, day_rows, day_cands, dt_day = res
                results_ordered.append(res)
                day_exec = [r for r in day_rows if r["decisao"] == "EXECUTADO_MERCADO"]
                day_pnls = [float(r["resultado_pontos"]) for r in day_exec]
                dm = compute_portfolio_metrics(day_pnls, cost_pts=0.0)
                dm_net = compute_portfolio_metrics(day_pnls, cost_pts=B3_COST_PTS_PER_TRADE)
                print(
                    f"  [{idx:02d}/{len(specs)}] {spec.split:<7} {spec.day} ({spec.symbol}) | "
                    f"trades={dm['trades']:>2} ({dm['wins']:>2}W/{dm['losses']:>2}L, WR={dm['wr']:5.1f}%) | "
                    f"bruto={dm['total_pts']:+7.1f} pts | liqB3={dm_net['total_pts']:+7.1f} pts ({dt_day:.1f}s)"
                )
    else:
        for idx, t in enumerate(tasks, 1):
            res = _replay_day_worker(t)
            spec, day_rows, day_cands, dt_day = res
            results_ordered.append(res)
            day_exec = [r for r in day_rows if r["decisao"] == "EXECUTADO_MERCADO"]
            day_pnls = [float(r["resultado_pontos"]) for r in day_exec]
            dm = compute_portfolio_metrics(day_pnls, cost_pts=0.0)
            dm_net = compute_portfolio_metrics(day_pnls, cost_pts=B3_COST_PTS_PER_TRADE)
            print(
                f"  [{idx:02d}/{len(specs)}] {spec.split:<7} {spec.day} ({spec.symbol}) | "
                f"trades={dm['trades']:>2} ({dm['wins']:>2}W/{dm['losses']:>2}L, WR={dm['wr']:5.1f}%) | "
                f"bruto={dm['total_pts']:+7.1f} pts | liqB3={dm_net['total_pts']:+7.1f} pts ({dt_day:.1f}s)"
            )

    for spec, day_rows, day_cands, _dt_day in results_ordered:
        all_csv_rows.extend(day_rows)
        if spec.split.startswith("IS_"):
            is_csv_rows.extend(day_rows)
        else:
            oos_csv_rows.extend(day_rows)
        all_candidates.extend(day_cands)

        day_exec = [r for r in day_rows if r["decisao"] == "EXECUTADO_MERCADO"]
        day_pnls = [float(r["resultado_pontos"]) for r in day_exec]
        dm = compute_portfolio_metrics(day_pnls, cost_pts=0.0)
        dm_net = compute_portfolio_metrics(day_pnls, cost_pts=B3_COST_PTS_PER_TRADE)
        per_day_stats.append(
            {
                "split": spec.split,
                "date": spec.day.isoformat(),
                "symbol": spec.symbol,
                "trades": dm["trades"],
                "wins": dm["wins"],
                "losses": dm["losses"],
                "wr": dm["wr"],
                "gross_pts": dm["total_pts"],
                "net_b3_pts": dm_net["total_pts"],
            }
        )

    # Salva CSVs compatíveis com relatorio_fase1_pos_pregao.py
    p_is_csv = ROOT / "data" / "replay_fase1_oct_nov_2026_is.csv"
    p_oos_csv = ROOT / "data" / "replay_fase1_dec_2026_oos.csv"
    p_all_csv = ROOT / "data" / "replay_fase1_all_2026.csv"
    _write_csv(p_is_csv, is_csv_rows)
    _write_csv(p_oos_csv, oos_csv_rows)
    _write_csv(p_all_csv, all_csv_rows)

    is_cands = [c for c in all_candidates if c["split"].startswith("IS_")]
    oos_cands = [c for c in all_candidates if c["split"] == "OOS_DEC"]

    # =================================================================================
    # ANÁLISES QUANTITATIVAS IS (40 pregões) vs. OOS (7 pregões)
    # =================================================================================
    is_summary = analyze_phase1_records(is_csv_rows)
    oos_summary = analyze_phase1_records(oos_csv_rows)
    all_summary = analyze_phase1_records(all_csv_rows)

    # 1. Comparativo de Políticas de Saída Cronológicas EXATAS (mesmos trades baseline + portfólio sequencial)
    exit_policies = [
        "BASE_TP175",
        "BE_80",
        "BE_100",
        "BE_110",
        "BE_120",
        "BE_100_LOCK20",
        "TRAIL_100_50",
        "TRAIL_100_40",
        "TP_120",
        "TP_140",
        "TP_150",
        "TP_200",
        "TP_250",
        "TP_250_BE100",
    ]
    policy_table_rows: List[Dict[str, Any]] = []
    for pname in exit_policies:
        is_ex = simulate_sequential_portfolio(is_cands, policy_name=pname)
        oos_ex = simulate_sequential_portfolio(oos_cands, policy_name=pname)
        is_g = compute_portfolio_metrics([r.pnl_pts for _, r in is_ex], cost_pts=0.0)
        is_n = compute_portfolio_metrics([r.pnl_pts for _, r in is_ex], cost_pts=B3_COST_PTS_PER_TRADE)
        oos_g = compute_portfolio_metrics([r.pnl_pts for _, r in oos_ex], cost_pts=0.0)
        oos_n = compute_portfolio_metrics([r.pnl_pts for _, r in oos_ex], cost_pts=B3_COST_PTS_PER_TRADE)
        policy_table_rows.append(
            {
                "policy": pname,
                "is_gross": is_g,
                "is_net": is_n,
                "oos_gross": oos_g,
                "oos_net": oos_n,
            }
        )

    # 2. Quebra por Gatilho M1, Confluência HTF e Setup (IS vs OOS)
    def breakdown_by(rows: Sequence[Dict[str, Any]], key_fn: Callable[[Dict[str, Any]], str]) -> Dict[str, Dict[str, Any]]:
        grp: Dict[str, List[float]] = defaultdict(list)
        mfe_g: Dict[str, List[float]] = defaultdict(list)
        mae_g: Dict[str, List[float]] = defaultdict(list)
        for r in rows:
            if r["decisao"] != "EXECUTADO_MERCADO":
                continue
            k = key_fn(r)
            grp[k].append(float(r["resultado_pontos"]))
            mfe_g[k].append(float(r["mfe_pts"]))
            mae_g[k].append(float(r["mae_pts"]))
        out: Dict[str, Dict[str, Any]] = {}
        for k, vals in sorted(grp.items()):
            mg = compute_portfolio_metrics(vals, cost_pts=0.0)
            mn = compute_portfolio_metrics(vals, cost_pts=B3_COST_PTS_PER_TRADE)
            mg["net_b3_pts"] = mn["total_pts"]
            mg["net_b3_exp"] = mn["exp_pts"]
            mg["net_b3_pf"] = mn["pf"]
            mg["mfe_avg"] = round(sum(mfe_g[k]) / len(mfe_g[k]), 1)
            mg["mae_avg"] = round(sum(mae_g[k]) / len(mae_g[k]), 1)
            out[k] = mg
        return out

    is_by_trigger = breakdown_by(is_csv_rows, lambda r: r["gatilho_tipo"])
    oos_by_trigger = breakdown_by(oos_csv_rows, lambda r: r["gatilho_tipo"])
    is_by_htf = breakdown_by(is_csv_rows, lambda r: "COM_HTF" if r["htf_zona_confluente"] != "NONE" else "SEM_HTF")
    oos_by_htf = breakdown_by(oos_csv_rows, lambda r: "COM_HTF" if r["htf_zona_confluente"] != "NONE" else "SEM_HTF")
    is_by_setup = breakdown_by(is_csv_rows, lambda r: r["setup"])
    oos_by_setup = breakdown_by(oos_csv_rows, lambda r: r["setup"])

    # 3. Matriz de Candidatos Fase 2A (avaliados em portfólio sequencial completo IS vs OOS!)
    def _t(c: Dict[str, Any]) -> dt_time:
        return c["timestamp_sinal"].time()

    phase2a_scenarios: List[Tuple[str, Dict[str, Any]]] = [
        ("00_BASELINE_FASE1 (TP175, 09:03-17:00)", dict(policy_name="BASE_TP175")),
        ("01_NO_SAME_MIN_REENTRY", dict(policy_name="BASE_TP175", no_same_minute_reentry=True)),
        ("02_APOS_10H00 (10:00-17:00)", dict(policy_name="BASE_TP175", signal_filter=lambda c: _t(c) >= dt_time(10, 0))),
        ("03_APOS_11H30 (11:30-17:00)", dict(policy_name="BASE_TP175", signal_filter=lambda c: _t(c) >= dt_time(11, 30))),
        ("04_SEM_PAVIO_DEFESA", dict(policy_name="BASE_TP175", signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA")),
        ("05_APENAS_ENGOLFO", dict(policy_name="BASE_TP175", signal_filter=lambda c: c["gatilho"] == "ENGOLFO")),
        ("06_APENAS_COM_HTF", dict(policy_name="BASE_TP175", signal_filter=lambda c: c["htf_zona"] != "NONE")),
        ("07_APENAS_RETORNO_VWAP", dict(policy_name="BASE_TP175", signal_filter=lambda c: c["setup"] == "RETORNO_VWAP")),
        ("08_COOLDOWN_2S_30M", dict(policy_name="BASE_TP175", cooldown_stops=2, cooldown_min=30)),
        ("09_COOLDOWN_3S_45M", dict(policy_name="BASE_TP175", cooldown_stops=3, cooldown_min=45)),
        ("10_DD_CAP_-450PTS", dict(policy_name="BASE_TP175", daily_dd_cap_pts=-450.0)),
        ("11_BE100_BASE", dict(policy_name="BE_100", no_same_minute_reentry=True)),
        ("12_TP140_BASE", dict(policy_name="TP_140", no_same_minute_reentry=True)),
        ("13_TP200_BASE", dict(policy_name="TP_200", no_same_minute_reentry=True)),
        ("14_TP250_BE100", dict(policy_name="TP_250_BE100", no_same_minute_reentry=True)),
        ("15_SEM_PAVIO + APOS_10H", dict(policy_name="BASE_TP175", no_same_minute_reentry=True, signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA" and _t(c) >= dt_time(10, 0))),
        ("16_SEM_PAVIO + COM_HTF + APOS_10H", dict(policy_name="BASE_TP175", no_same_minute_reentry=True, signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA" and c["htf_zona"] != "NONE" and _t(c) >= dt_time(10, 0))),
        ("17_SEM_PAVIO + APOS_10H + BE100", dict(policy_name="BE_100", no_same_minute_reentry=True, signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA" and _t(c) >= dt_time(10, 0))),
        ("18_SEM_PAVIO + APOS_10H + TP140", dict(policy_name="TP_140", no_same_minute_reentry=True, signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA" and _t(c) >= dt_time(10, 0))),
        ("19_SEM_PAVIO + APOS_11H30 + TP140", dict(policy_name="TP_140", no_same_minute_reentry=True, signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA" and _t(c) >= dt_time(11, 30))),
        ("20_SEM_PAVIO + APOS_10H + COOL3S45", dict(policy_name="BASE_TP175", no_same_minute_reentry=True, cooldown_stops=3, cooldown_min=45, signal_filter=lambda c: c["gatilho"] != "PAVIO_DEFESA" and _t(c) >= dt_time(10, 0))),
        ("21_RETORNO_VWAP + BE100", dict(policy_name="BE_100", no_same_minute_reentry=True, signal_filter=lambda c: c["setup"] == "RETORNO_VWAP")),
        ("22_RETORNO_VWAP + TP250_BE100", dict(policy_name="TP_250_BE100", no_same_minute_reentry=True, signal_filter=lambda c: c["setup"] == "RETORNO_VWAP")),
        ("23_ENGOLFO + COM_HTF + APOS_10H", dict(policy_name="BASE_TP175", no_same_minute_reentry=True, signal_filter=lambda c: c["gatilho"] == "ENGOLFO" and c["htf_zona"] != "NONE" and _t(c) >= dt_time(10, 0))),
        ("24_STOP_CORRIDOR_80_150", dict(policy_name="BASE_TP175", no_same_minute_reentry=True, signal_filter=lambda c: c["sl_pontos"] >= 80.0)),
        ("25_STOP_CORRIDOR_60_100", dict(policy_name="BASE_TP175", no_same_minute_reentry=True, signal_filter=lambda c: c["sl_pontos"] <= 100.0)),
    ]

    scenario_results: List[Dict[str, Any]] = []
    for sname, skw in phase2a_scenarios:
        is_ex = simulate_sequential_portfolio(is_cands, **skw)
        oos_ex = simulate_sequential_portfolio(oos_cands, **skw)
        is_pnls = [r.pnl_pts for _, r in is_ex]
        oos_pnls = [r.pnl_pts for _, r in oos_ex]
        scenario_results.append(
            {
                "name": sname,
                "is_gross": compute_portfolio_metrics(is_pnls, 0.0),
                "is_net": compute_portfolio_metrics(is_pnls, B3_COST_PTS_PER_TRADE),
                "is_stress": compute_portfolio_metrics(is_pnls, B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS),
                "oos_gross": compute_portfolio_metrics(oos_pnls, 0.0),
                "oos_net": compute_portfolio_metrics(oos_pnls, B3_COST_PTS_PER_TRADE),
                "oos_stress": compute_portfolio_metrics(oos_pnls, B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS),
            }
        )

    # 4. Verificação de aderência: Replay de 14/12/2026 vs Pregão Real de hoje (14/12/2026)
    dec14_rows = [r for r in oos_csv_rows if r["timestamp_sinal"].startswith("2026-12-14")]
    dec14_exec = [r for r in dec14_rows if r["decisao"] == "EXECUTADO_MERCADO"]
    dec14_m = compute_portfolio_metrics([float(r["resultado_pontos"]) for r in dec14_exec], 0.0)

    # =================================================================================
    # GERA RELATÓRIO MARKDOWN COMPLETO
    # =================================================================================
    report_path = ROOT / "data" / "relatorios" / "estudo_replay_fase1_out_nov_dez_2026.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    is_all_pnls = [float(r["resultado_pontos"]) for r in is_csv_rows if r["decisao"] == "EXECUTADO_MERCADO"]
    oos_all_pnls = [float(r["resultado_pontos"]) for r in oos_csv_rows if r["decisao"] == "EXECUTADO_MERCADO"]
    tot_all_pnls = is_all_pnls + oos_all_pnls

    is_m_g, is_m_n, is_m_s = (
        compute_portfolio_metrics(is_all_pnls, 0.0),
        compute_portfolio_metrics(is_all_pnls, B3_COST_PTS_PER_TRADE),
        compute_portfolio_metrics(is_all_pnls, B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS),
    )
    oos_m_g, oos_m_n, oos_m_s = (
        compute_portfolio_metrics(oos_all_pnls, 0.0),
        compute_portfolio_metrics(oos_all_pnls, B3_COST_PTS_PER_TRADE),
        compute_portfolio_metrics(oos_all_pnls, B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS),
    )
    tot_m_g, tot_m_n, tot_m_s = (
        compute_portfolio_metrics(tot_all_pnls, 0.0),
        compute_portfolio_metrics(tot_all_pnls, B3_COST_PTS_PER_TRADE),
        compute_portfolio_metrics(tot_all_pnls, B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS),
    )

    lines: List[str] = []
    lines.append("# Estudo Quantitativo — Replay Real Determinístico Fase 1 (Out + Nov IS vs. Dez OOS)")
    lines.append("")
    lines.append(f"- **Gerado em:** `{datetime.now(TZ_BRASILIA).strftime('%Y-%m-%d %H:%M:%S BRT')}`")
    lines.append(f"- **Pregões reais auditados:** `{len(specs)}` (`21` Out/2026 + `19` Nov/2026 = **`40` In-Sample** | `7` Dez/2026 `04/12–14/12` = **`7` Out-Of-Sample**)")
    lines.append("- **Fonte dos dados:** `100%` ticks reais B3 do MT5 (`~263,7 milhões` de negócios reais com L1 `Bid`/`Ask` e VWAP exata)")
    lines.append(f"- **Custos modelados:** Spread L1 real embutido na execução (`Ask`/`Bid`) + **Custo B3 `{B3_COST_PTS_PER_TRADE:.1f} pts/trade`** (`R$ 0,60/ct`) + **Estresse `{B3_COST_PTS_PER_TRADE + STRESS_SLIPPAGE_PTS:.1f} pts/trade`** (`+1 tick` slippage extra)")
    lines.append(f"- **Tempo de execução:** `{time.perf_counter() - t0:.1f}s`")
    lines.append("")

    lines.append("## 1. Resumo Global — Baseline Fase 1 (Sem Filtros Extras)")
    lines.append("")
    lines.append("| Amostra | Pregões | Trades | WR% | Bruto (pts) | Exp Bruta | PF Bruto | Líq. B3 (pts) | Exp Líq. B3 | PF Líq. B3 | Estresse -8pts | Max DD (Bruto) | R$ Líq. B3 (5 cts) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for lbl, ndays, mg, mn, ms in [
        ("In-Sample (Out+Nov/2026)", 40, is_m_g, is_m_n, is_m_s),
        ("Out-Of-Sample (Dez/2026)", 7, oos_m_g, oos_m_n, oos_m_s),
        ("**CONSOLIDADO (47 pregões)**", len(specs), tot_m_g, tot_m_n, tot_m_s),
    ]:
        lines.append(
            f"| {lbl} | {ndays} | {mg['trades']} | {mg['wr']:.2f}% | {mg['total_pts']:+.1f} | {mg['exp_pts']:+.2f} | {mg['pf']:.2f} | "
            f"{mn['total_pts']:+.1f} | {mn['exp_pts']:+.2f} | {mn['pf']:.2f} | {ms['total_pts']:+.1f} | {mg['max_dd_pts']:.1f} | R$ {mn['brl_5ct']:+,.2f} |"
        )
    lines.append("")
    lines.append(
        f"> **Sanity Check `14/12/2026` (Replay vs. Ao Vivo hoje):** Replay gerou `{dec14_m['trades']}` trades "
        f"(`{dec14_m['wins']}W/{dec14_m['losses']}L`, WR `{dec14_m['wr']:.1f}%`, `{dec14_m['total_pts']:+.1f} pts`) "
        f"vs. Ao Vivo hoje `50` trades (`14W/36L`, WR `28,0%`, `-450,0 pts`)."
    )
    lines.append("")

    lines.append("## 2. Quebra por Setup, Gatilho M1, Confluência HTF e Faixa Horária (IS vs. OOS)")
    lines.append("")
    lines.append("### 2.1 Setup (`TENDENCIA_VWAP` vs. `RETORNO_VWAP`)")
    lines.append("| Setup | IS Trades | IS WR% | IS Bruto | IS Líq. B3 | IS PF Líq | IS MFE/MAE | OOS Trades | OOS WR% | OOS Bruto | OOS Líq. B3 | OOS PF Líq |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: |")
    for k in ("TENDENCIA_VWAP", "RETORNO_VWAP"):
        a = is_by_setup.get(k, compute_portfolio_metrics([]))
        b = oos_by_setup.get(k, compute_portfolio_metrics([]))
        lines.append(
            f"| `{k}` | {a['trades']} | {a['wr']:.1f}% | {a['total_pts']:+.1f} | {a.get('net_b3_pts', 0):+.1f} | {a.get('net_b3_pf', 0):.2f} | "
            f"{a.get('mfe_avg', 0):.1f}/{a.get('mae_avg', 0):.1f} | "
            f"{b['trades']} | {b['wr']:.1f}% | {b['total_pts']:+.1f} | {b.get('net_b3_pts', 0):+.1f} | {b.get('net_b3_pf', 0):.2f} |"
        )
    lines.append("")

    lines.append("### 2.2 Gatilho M1 (`ENGOLFO` vs. `CHOCH_BOS` vs. `PAVIO_DEFESA`)")
    lines.append("| Gatilho | IS Trades | IS WR% | IS Bruto | IS Líq. B3 | IS Exp Líq | OOS Trades | OOS WR% | OOS Bruto | OOS Líq. B3 | OOS Exp Líq |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for k in ("ENGOLFO", "CHOCH_BOS", "PAVIO_DEFESA"):
        a = is_by_trigger.get(k, compute_portfolio_metrics([]))
        b = oos_by_trigger.get(k, compute_portfolio_metrics([]))
        lines.append(
            f"| `{k}` | {a['trades']} | {a['wr']:.1f}% | {a['total_pts']:+.1f} | {a.get('net_b3_pts', 0):+.1f} | {a.get('net_b3_exp', 0):+.2f} | "
            f"{b['trades']} | {b['wr']:.1f}% | {b['total_pts']:+.1f} | {b.get('net_b3_pts', 0):+.1f} | {b.get('net_b3_exp', 0):+.2f} |"
        )
    lines.append("")

    lines.append("### 2.3 Confluência HTF (`COM_HTF` vs. `SEM_HTF`)")
    lines.append("| Confluência | IS Trades | IS WR% | IS Bruto | IS Líq. B3 | IS Exp Líq | OOS Trades | OOS WR% | OOS Bruto | OOS Líq. B3 | OOS Exp Líq |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for k in ("COM_HTF", "SEM_HTF"):
        a = is_by_htf.get(k, compute_portfolio_metrics([]))
        b = oos_by_htf.get(k, compute_portfolio_metrics([]))
        lines.append(
            f"| `{k}` | {a['trades']} | {a['wr']:.1f}% | {a['total_pts']:+.1f} | {a.get('net_b3_pts', 0):+.1f} | {a.get('net_b3_exp', 0):+.2f} | "
            f"{b['trades']} | {b['wr']:.1f}% | {b['total_pts']:+.1f} | {b.get('net_b3_pts', 0):+.1f} | {b.get('net_b3_exp', 0):+.2f} |"
        )
    lines.append("")

    lines.append("### 2.4 Faixa Horária (IS vs. OOS — Bruto)")
    lines.append("| Faixa Horária | IS Trades | IS WR% | IS Bruto | IS PF | OOS Trades | OOS WR% | OOS Bruto | OOS PF |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for bucket in ("09:00-10:00", "10:00-11:30", "11:30-14:00", "14:00-17:00"):
        a = is_summary["por_faixa_horaria"][bucket]
        b = oos_summary["por_faixa_horaria"][bucket]
        lines.append(
            f"| `{bucket}` | {a['trades']} | {a['win_rate_pct']:.1f}% | {a['total_pts']:+.1f} | {a['profit_factor']:.2f} | "
            f"{b['trades']} | {b['win_rate_pct']:.1f}% | {b['total_pts']:+.1f} | {b['profit_factor']:.2f} |"
        )
    lines.append("")

    lines.append("## 3. Simulação Cronológica EXATA Tick-a-Tick de Breakeven, Trailing e Alvos (Portfólio Sequencial)")
    lines.append("")
    lines.append("| Política de Saída | IS Trades | IS WR% | IS Bruto | IS Líq. B3 | IS PF Líq | IS MaxDD | OOS Trades | OOS WR% | OOS Bruto | OOS Líq. B3 | OOS PF Líq |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in policy_table_rows:
        ig, in_, og, on_ = row["is_gross"], row["is_net"], row["oos_gross"], row["oos_net"]
        lines.append(
            f"| `{row['policy']}` | {ig['trades']} | {ig['wr']:.1f}% | {ig['total_pts']:+.1f} | {in_['total_pts']:+.1f} | {in_['pf']:.2f} | {in_['max_dd_pts']:.0f} | "
            f"{og['trades']} | {og['wr']:.1f}% | {og['total_pts']:+.1f} | {on_['total_pts']:+.1f} | {on_['pf']:.2f} |"
        )
    lines.append("")

    lines.append("## 4. Matriz de Cenários Candidatos para Fase 2A (IS 40 pregões vs. OOS 7 pregões)")
    lines.append("")
    lines.append("| Cenário | IS Tr | IS WR% | IS Bruto | IS Líq B3 | IS PF Líq | IS Stress -8 | OOS Tr | OOS WR% | OOS Bruto | OOS Líq B3 | OOS PF Líq | OOS Stress -8 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for sc in scenario_results:
        ig, in_, is_ = sc["is_gross"], sc["is_net"], sc["is_stress"]
        og, on_, os_ = sc["oos_gross"], sc["oos_net"], sc["oos_stress"]
        lines.append(
            f"| `{sc['name']}` | {ig['trades']} | {ig['wr']:.1f}% | {ig['total_pts']:+.0f} | {in_['total_pts']:+.0f} | {in_['pf']:.2f} | {is_['total_pts']:+.0f} | "
            f"{og['trades']} | {og['wr']:.1f}% | {og['total_pts']:+.0f} | {on_['total_pts']:+.0f} | {on_['pf']:.2f} | {os_['total_pts']:+.0f} |"
        )
    lines.append("")

    lines.append("## 5. `Shadow Limit 2m` (Sinais `STOP_DIST > 150 pts`)")
    lines.append("")
    lines.append("| Amostra | Stop Estirado | TP | SL | Expirado 2m | Inv. 100pts | Fill% | WR Preenchidos | Bruto (pts) | Líq. B3 (pts) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for lbl, sm in [("IS (Out+Nov)", is_summary["shadow_limite_2m"]), ("OOS (Dez)", oos_summary["shadow_limite_2m"]), ("CONSOLIDADO", all_summary["shadow_limite_2m"])]:
        filled = sm["PREENCHIDO_TP"] + sm["PREENCHIDO_SL"]
        net_sh = sm["total_pts_simulados"] - filled * B3_COST_PTS_PER_TRADE
        lines.append(
            f"| {lbl} | {sm['total_sinais_stop_estirado']} | {sm['PREENCHIDO_TP']} | {sm['PREENCHIDO_SL']} | {sm['EXPIRADO_2M']} | "
            f"{sm['INVALIDADO_100PTS']} | {sm['taxa_preenchimento_pct']:.1f}% | {sm['wr_preenchidos_pct']:.1f}% | {sm['total_pts_simulados']:+.1f} | {net_sh:+.1f} |"
        )
    lines.append("")

    lines.append("## 6. Pregão a Pregão (Baseline Fase 1 — 47 Pregões Reais)")
    lines.append("")
    lines.append("| Split | Data | Ativo | Trades | W/L | WR% | Bruto (pts) | Líq. B3 (pts) |")
    lines.append("| --- | --- | --- | ---: | :---: | ---: | ---: | ---: |")
    for d in per_day_stats:
        lines.append(
            f"| {d['split']} | {d['date']} | {d['symbol']} | {d['trades']} | {d['wins']}W/{d['losses']}L | {d['wr']:.1f}% | {d['gross_pts']:+.1f} | {d['net_b3_pts']:+.1f} |"
        )
    lines.append("")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Imprime resumo conciso no stdout
    print("\n" + "=" * 92)
    print("RESUMO EXECUTIVO — REPLAY REAL FASE 1 (47 PREGÕES: 40 IS Out+Nov vs. 7 OOS Dez)")
    print("=" * 92)
    print(f"IS  (40d): {is_m_g['trades']:4d} trades | WR={is_m_g['wr']:5.2f}% | Bruto={is_m_g['total_pts']:+8.1f} (PF {is_m_g['pf']:.2f}) | LiqB3={is_m_n['total_pts']:+8.1f} (PF {is_m_n['pf']:.2f}) | Stress={is_m_s['total_pts']:+8.1f}")
    print(f"OOS ( 7d): {oos_m_g['trades']:4d} trades | WR={oos_m_g['wr']:5.2f}% | Bruto={oos_m_g['total_pts']:+8.1f} (PF {oos_m_g['pf']:.2f}) | LiqB3={oos_m_n['total_pts']:+8.1f} (PF {oos_m_n['pf']:.2f}) | Stress={oos_m_s['total_pts']:+8.1f}")
    print(f"ALL (47d): {tot_m_g['trades']:4d} trades | WR={tot_m_g['wr']:5.2f}% | Bruto={tot_m_g['total_pts']:+8.1f} (PF {tot_m_g['pf']:.2f}) | LiqB3={tot_m_n['total_pts']:+8.1f} (PF {tot_m_n['pf']:.2f}) | Stress={tot_m_s['total_pts']:+8.1f}")
    print(f"Sanity 14/12: Replay={dec14_m['trades']} tr ({dec14_m['wins']}W/{dec14_m['losses']}L, {dec14_m['total_pts']:+.1f} pts) vs Live=50 tr (14W/36L, -450.0 pts)")
    print(f"\n[OK] Relatório salvo em: {report_path}")
    print(f"[OK] CSVs salvos em: {p_is_csv.name}, {p_oos_csv.name}, {p_all_csv.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
