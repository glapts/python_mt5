"""
scripts/cache_mt5_nov2026.py
========================================================================================
Extrai 100% de dados reais do terminal MetaTrader 5 local para todos os pregões de
novembro/2026 (excluindo finais de semana e feriados nacionais da B3: 02/11 e 20/11)
e salva um cache compactado (`.npz` + `meta.json`) em `data/mt5_cache_nov2026/`.

Preserva com fidelidade determinística (zero dado sintético):
  1. `m1`: barras de 1 minuto agregadas diretamente de `COPY_TICKS_TRADE`, com
     `buy_volume`, `sell_volume`, `undef_volume`, contagem de negócios por agressor,
     `close_bid`, `close_ask`, `mean_spread`, `max_spread` e `vwap` acumulada exata.
  2. `sec`: série de 1 segundo (OHLC, bid/ask, volume, agressão e VWAP acumulada) para
     reprodução fiel de snapshots (ex.: `B3OpeningDrive`).
  3. `inst`: TODOS os negócios institucionais (`volume_real >= 20`) com `time_msc`,
     `last`, `bid`, `ask`, `qty` e `side` (`+1` BUY / `-1` SELL / `0` UNDEF).
  4. `traj`: trajetória comprimida sem perda de toda mudança de `(last, bid, ask)`
     para avaliação exata tick-a-tick de preenchimentos limitados, spread L1, alvo e stop.
  5. `context.npz`: `WINZ26` `H1`/`D1`, warm-up `M1` pré-novembro e `M1`/`D1` de
     `WDOZ26`, `WSPZ26`, `DI1F29`, `DI1F31`, `PETR4`, `VALE3` e `ITUB4`.
========================================================================================
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List

import MetaTrader5 as mt5
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from feeds.mt5_provider import MT5Provider

CACHE_DIR = ROOT / "data" / "mt5_cache_nov2026"
SYMBOL = "WINZ26"
CROSS_SYMBOLS = ("WDOZ26", "WSPZ26", "DI1F29", "DI1F31", "PETR4", "VALE3", "ITUB4")
HOLIDAYS_NOV_2026 = {date(2026, 11, 2), date(2026, 11, 20)}

BUY_FLAG = int(mt5.TICK_FLAG_BUY)
SELL_FLAG = int(mt5.TICK_FLAG_SELL)


def _extract_day_arrays(raw: np.ndarray, day: date) -> tuple[Dict[str, np.ndarray], Dict[str, object]]:
    day_midnight_s = int(datetime(day.year, day.month, day.day, 0, 0, tzinfo=timezone.utc).timestamp())
    time_msc = np.asarray(raw["time_msc"], dtype=np.int64)
    sec = time_msc // 1000
    last = np.asarray(raw["last"], dtype=np.float64)
    bid = np.asarray(raw["bid"], dtype=np.float64)
    ask = np.asarray(raw["ask"], dtype=np.float64)
    vol_r = np.asarray(raw["volume_real"], dtype=np.float64)
    vol_i = np.asarray(raw["volume"], dtype=np.float64)
    vol = np.where(vol_r > 0.0, vol_r, vol_i)
    flags = np.asarray(raw["flags"], dtype=np.int64)

    valid = (last > 0.0) & (vol > 0.0)
    time_msc = time_msc[valid]
    sec = sec[valid]
    last = last[valid]
    bid = bid[valid]
    ask = ask[valid]
    vol = vol[valid]
    flags = flags[valid]

    n = int(last.size)
    if n == 0:
        raise ValueError(f"Dia {day} sem ticks válidos.")

    # Garante ordenação estável por time_msc
    if n > 1 and np.any(time_msc[1:] < time_msc[:-1]):
        order = np.argsort(time_msc, kind="mergesort")
        time_msc = time_msc[order]
        sec = sec[order]
        last = last[order]
        bid = bid[order]
        ask = ask[order]
        vol = vol[order]
        flags = flags[order]

    # Forward-fill leve apenas onde bid/ask vier 0 pontualmente em negócio após primeiro quote válido
    valid_ba = (bid > 0.0) & (ask >= bid)
    spread = np.where(valid_ba, ask - bid, np.nan)

    is_buy = ((flags & BUY_FLAG) != 0) & ((flags & SELL_FLAG) == 0)
    is_sell = ((flags & SELL_FLAG) != 0) & ((flags & BUY_FLAG) == 0)
    side = np.where(is_buy, 1, np.where(is_sell, -1, 0)).astype(np.int8)

    buy_vol = np.where(is_buy, vol, 0.0)
    sell_vol = np.where(is_sell, vol, 0.0)
    undef_vol = np.where((~is_buy) & (~is_sell), vol, 0.0)
    buy_cnt = is_buy.astype(np.int64)
    sell_cnt = is_sell.astype(np.int64)

    inst_mask = vol >= 20.0
    large_mask = vol >= 100.0
    inst_buy_vol = np.where(inst_mask & is_buy, vol, 0.0)
    inst_sell_vol = np.where(inst_mask & is_sell, vol, 0.0)
    large_buy_vol = np.where(large_mask & is_buy, vol, 0.0)
    large_sell_vol = np.where(large_mask & is_sell, vol, 0.0)

    # VWAP acumulada exata tick-a-tick
    cum_pv = np.cumsum(last * vol)
    cum_vol = np.cumsum(vol)
    vwap_all = cum_pv / cum_vol
    cum_bv = np.cumsum(buy_vol)
    cum_sv = np.cumsum(sell_vol)
    cum_bc = np.cumsum(buy_cnt)
    cum_sc = np.cumsum(sell_cnt)

    # --- 1. Agregação 1 minuto ---
    min_bucket = (sec // 60) * 60
    m_uniq, m_first = np.unique(min_bucket, return_index=True)
    m_last = np.empty_like(m_first)
    m_last[:-1] = m_first[1:] - 1
    m_last[-1] = n - 1
    m_counts = m_last - m_first + 1

    # Spread médio/máximo por minuto ignorando NaN
    sp_zero = np.where(valid_ba, ask - bid, 0.0)
    sp_valid_cnt = np.add.reduceat(valid_ba.astype(np.int64), m_first)
    sp_sum = np.add.reduceat(sp_zero, m_first)
    m_mean_spread = np.where(sp_valid_cnt > 0, sp_sum / np.maximum(sp_valid_cnt, 1), np.nan)
    m_max_spread = np.where(sp_valid_cnt > 0, np.maximum.reduceat(sp_zero, m_first), np.nan)

    # Último bid/ask válido por minuto (forward-fill)
    b_ff = bid.copy()
    a_ff = ask.copy()
    if np.any(valid_ba):
        idx_ba = np.where(valid_ba, np.arange(n), 0)
        np.maximum.accumulate(idx_ba, out=idx_ba)
        b_ff = np.where(valid_ba[idx_ba], bid[idx_ba], 0.0)
        a_ff = np.where(valid_ba[idx_ba], ask[idx_ba], 0.0)

    arrays: Dict[str, np.ndarray] = {
        "m1_sec": m_uniq.astype(np.int64),
        "m1_open": last[m_first],
        "m1_high": np.maximum.reduceat(last, m_first),
        "m1_low": np.minimum.reduceat(last, m_first),
        "m1_close": last[m_last],
        "m1_vol": np.add.reduceat(vol, m_first),
        "m1_trades": m_counts.astype(np.int64),
        "m1_buy_vol": np.add.reduceat(buy_vol, m_first),
        "m1_sell_vol": np.add.reduceat(sell_vol, m_first),
        "m1_undef_vol": np.add.reduceat(undef_vol, m_first),
        "m1_buy_trades": np.add.reduceat(buy_cnt, m_first),
        "m1_sell_trades": np.add.reduceat(sell_cnt, m_first),
        "m1_inst_buy_vol": np.add.reduceat(inst_buy_vol, m_first),
        "m1_inst_sell_vol": np.add.reduceat(inst_sell_vol, m_first),
        "m1_inst_trades": np.add.reduceat(inst_mask.astype(np.int64), m_first),
        "m1_large_buy_vol": np.add.reduceat(large_buy_vol, m_first),
        "m1_large_sell_vol": np.add.reduceat(large_sell_vol, m_first),
        "m1_close_bid": b_ff[m_last],
        "m1_close_ask": a_ff[m_last],
        "m1_mean_spread": m_mean_spread,
        "m1_max_spread": m_max_spread,
        "m1_vwap": vwap_all[m_last],
        "m1_cum_buy_vol": cum_bv[m_last],
        "m1_cum_sell_vol": cum_sv[m_last],
        "m1_cum_buy_trades": cum_bc[m_last],
        "m1_cum_sell_trades": cum_sc[m_last],
    }

    # --- 2. Série de 1 segundo (09:00..09:20 completa + resto do pregão compacto) ---
    s_uniq, s_first = np.unique(sec, return_index=True)
    s_last = np.empty_like(s_first)
    s_last[:-1] = s_first[1:] - 1
    s_last[-1] = n - 1
    arrays.update(
        {
            "s1_sec": s_uniq.astype(np.int64),
            "s1_last": last[s_last].astype(np.float32),
            "s1_bid": b_ff[s_last].astype(np.float32),
            "s1_ask": a_ff[s_last].astype(np.float32),
            "s1_vol": cum_vol[s_last],
            "s1_trades": (s_last + 1).astype(np.int64),
            "s1_vwap": vwap_all[s_last],
            "s1_cum_buy_vol": cum_bv[s_last],
            "s1_cum_sell_vol": cum_sv[s_last],
            "s1_cum_buy_trades": cum_bc[s_last],
            "s1_cum_sell_trades": cum_sc[s_last],
            "s1_last_qty": vol[s_last].astype(np.float32),
        }
    )

    # --- 3. Todos os ticks institucionais reais (qty >= 20) ---
    arrays.update(
        {
            "inst_ms": (time_msc[inst_mask] - day_midnight_s * 1000).astype(np.int32),
            "inst_price": np.rint(last[inst_mask]).astype(np.int32),
            "inst_bid": np.rint(b_ff[inst_mask]).astype(np.int32),
            "inst_ask": np.rint(a_ff[inst_mask]).astype(np.int32),
            "inst_qty": np.rint(vol[inst_mask]).astype(np.int32),
            "inst_side": side[inst_mask],
        }
    )

    # --- 4. Trajetória exata sem perda de toda mudança de (last, bid, ask) ---
    last_i = np.rint(last).astype(np.int32)
    bid_i = np.rint(b_ff).astype(np.int32)
    ask_i = np.rint(a_ff).astype(np.int32)
    changed = np.empty(n, dtype=bool)
    changed[0] = True
    changed[1:] = (last_i[1:] != last_i[:-1]) | (bid_i[1:] != bid_i[:-1]) | (ask_i[1:] != ask_i[:-1])
    arrays.update(
        {
            "traj_ms": (time_msc[changed] - day_midnight_s * 1000).astype(np.int32),
            "traj_last": last_i[changed],
            "traj_bid": bid_i[changed],
            "traj_ask": ask_i[changed],
        }
    )

    valid_spreads = spread[valid_ba & (sec >= day_midnight_s + 9 * 3600 + 300) & (sec <= day_midnight_s + 17 * 3600 + 3300)]
    meta = {
        "date": day.isoformat(),
        "day_midnight_s": day_midnight_s,
        "raw_ticks": n,
        "inst_ticks_ge20": int(np.count_nonzero(inst_mask)),
        "large_ticks_ge100": int(np.count_nonzero(large_mask)),
        "traj_points": int(np.count_nonzero(changed)),
        "m1_bars": int(m_uniq.size),
        "first_trade_utc_wall": datetime.fromtimestamp(time_msc[0] / 1000.0, tz=timezone.utc).strftime("%H:%M:%S.%f")[:-3],
        "last_trade_utc_wall": datetime.fromtimestamp(time_msc[-1] / 1000.0, tz=timezone.utc).strftime("%H:%M:%S.%f")[:-3],
        "open": float(last[0]),
        "high": float(np.max(last)),
        "low": float(np.min(last)),
        "close": float(last[-1]),
        "total_volume": float(cum_vol[-1]),
        "buy_volume": float(cum_bv[-1]),
        "sell_volume": float(cum_sv[-1]),
        "undef_volume": float(np.sum(undef_vol)),
        "eod_vwap": float(vwap_all[-1]),
        "mean_spread_rth": float(np.mean(valid_spreads)) if valid_spreads.size else None,
        "p95_spread_rth": float(np.percentile(valid_spreads, 95)) if valid_spreads.size else None,
    }
    return arrays, meta


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    t_total = time.perf_counter()

    provider = MT5Provider()
    if not provider.connect():
        print(f"[ERRO] Falha ao conectar ao MT5: {provider.last_error}")
        return 1

    try:
        assert mt5.symbol_select(SYMBOL, True), f"Não foi possível selecionar {SYMBOL}"
        start_ctx = datetime(2026, 10, 15, 0, 0, tzinfo=timezone.utc)
        end_ctx = datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc)

        win_m1_all = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_M1, datetime(2026, 10, 28, 0, 0, tzinfo=timezone.utc), end_ctx)
        win_h1_all = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_H1, start_ctx, end_ctx)
        win_d1_all = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_D1, start_ctx, end_ctx)
        if win_m1_all is None or len(win_m1_all) == 0:
            raise RuntimeError("WINZ26 M1 vazio no intervalo.")

        trading_days: List[date] = sorted(
            {
                datetime.fromtimestamp(int(r["time"]), tz=timezone.utc).date()
                for r in win_m1_all
                if date(2026, 11, 1) <= datetime.fromtimestamp(int(r["time"]), tz=timezone.utc).date() <= date(2026, 11, 30)
            }
        )
        trading_days = [d for d in trading_days if d.weekday() < 5 and d not in HOLIDAYS_NOV_2026]
        print(f"Extraindo {len(trading_days)} pregões reais de novembro/2026 ({trading_days[0]} -> {trading_days[-1]})...")

        ctx_arrays: Dict[str, np.ndarray] = {
            "win_m1_warmup": win_m1_all[win_m1_all["time"] < int(datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc).timestamp())],
            "win_h1": win_h1_all,
            "win_d1": win_d1_all,
        }
        cross_summary: Dict[str, Dict[str, int]] = {}
        for sym in CROSS_SYMBOLS:
            mt5.symbol_select(sym, True)
            cm1 = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M1, datetime(2026, 10, 28, 0, 0, tzinfo=timezone.utc), end_ctx)
            cd1 = mt5.copy_rates_range(sym, mt5.TIMEFRAME_D1, datetime(2026, 10, 20, 0, 0, tzinfo=timezone.utc), end_ctx)
            ctx_arrays[f"{sym}_m1"] = cm1 if cm1 is not None else np.array([])
            ctx_arrays[f"{sym}_d1"] = cd1 if cd1 is not None else np.array([])
            cross_summary[sym] = {"m1": len(ctx_arrays[f"{sym}_m1"]), "d1": len(ctx_arrays[f"{sym}_d1"])}
            print(f"  [CROSS] {sym:<8}: M1={cross_summary[sym]['m1']:>6} | D1={cross_summary[sym]['d1']:>3}")

        np.savez_compressed(CACHE_DIR / "context.npz", **ctx_arrays)

        days_meta: List[Dict[str, object]] = []
        total_ticks = 0
        for idx, day in enumerate(trading_days, 1):
            out_file = CACHE_DIR / f"{day.isoformat()}.npz"
            meta_file = CACHE_DIR / f"{day.isoformat()}.json"
            if out_file.is_file() and meta_file.is_file():
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                days_meta.append(meta)
                total_ticks += int(meta["raw_ticks"])
                print(f"  [{idx:02d}/{len(trading_days)}] {day} [CACHE] ticks={meta['raw_ticks']:,} vwap={meta['eod_vwap']:.2f}")
                continue

            t0 = time.perf_counter()
            d_start = datetime(day.year, day.month, day.day, 8, 55, 0, tzinfo=timezone.utc)
            d_end = datetime(day.year, day.month, day.day, 18, 40, 0, tzinfo=timezone.utc)
            raw = mt5.copy_ticks_range(SYMBOL, d_start, d_end, mt5.COPY_TICKS_TRADE)
            if raw is None or len(raw) == 0:
                print(f"  [{idx:02d}/{len(trading_days)}] {day} [AVISO] sem ticks!")
                continue
            arrays, meta = _extract_day_arrays(raw, day)
            np.savez_compressed(out_file, **arrays)
            meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            days_meta.append(meta)
            total_ticks += int(meta["raw_ticks"])
            dt_s = time.perf_counter() - t0
            size_mb = out_file.stat().st_size / (1024 * 1024)
            print(
                f"  [{idx:02d}/{len(trading_days)}] {day} | ticks={meta['raw_ticks']:>9,} | "
                f"inst>=20={meta['inst_ticks_ge20']:>7,} | traj={meta['traj_points']:>7,} | "
                f"vwap={meta['eod_vwap']:.2f} | spr={meta['mean_spread_rth']:.2f} | "
                f"{size_mb:.1f}MB ({dt_s:.1f}s)"
            )

        summary = {
            "symbol": SYMBOL,
            "server": provider.get_account_summary().get("account_server", ""),
            "extracted_at": datetime.now().isoformat(),
            "holidays_excluded": sorted(d.isoformat() for d in HOLIDAYS_NOV_2026),
            "trading_days_count": len(days_meta),
            "total_raw_ticks": total_ticks,
            "cross_market": cross_summary,
            "days": days_meta,
        }
        (CACHE_DIR / "meta.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[OK] Cache concluído: {len(days_meta)} pregões | {total_ticks:,} ticks reais em {time.perf_counter() - t_total:.1f}s.")
        return 0
    finally:
        provider.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
