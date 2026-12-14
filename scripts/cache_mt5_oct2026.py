"""
scripts/cache_mt5_oct2026.py
========================================================================================
Extrai 100% de dados reais do terminal MetaTrader 5 local para todos os pregões de
outubro/2026 (excluindo finais de semana e o feriado nacional da B3 de 12/10),
respeitando a rolagem oficial de liquidez do Mini-Índice:
  - 2026-10-01 a 2026-10-13: WINV26
  - 2026-10-14 a 2026-10-30: WINZ26

Mantém H1, D1 e M1 separados por contrato (zero salto artificial de rolagem) e usa
`WDOX26` + `WSPZ26`, `DI1F29`, `DI1F31`, `PETR4`, `VALE3`, `ITUB4` para cross-market.
Salva o cache compactado em `data/mt5_cache_oct2026/`.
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
from scripts.cache_mt5_nov2026 import _extract_day_arrays

CACHE_DIR = ROOT / "data" / "mt5_cache_oct2026"
ROLLOVER_DATE = date(2026, 10, 14)  # WINZ26 assume liquidez (20.0M vs 2.4M)
HOLIDAYS_OCT_2026 = {date(2026, 10, 12)}
CROSS_SYMBOLS = ("WDOX26", "WSPZ26", "DI1F29", "DI1F31", "PETR4", "VALE3", "ITUB4")


def active_win_symbol(d: date) -> str:
    return "WINV26" if d < ROLLOVER_DATE else "WINZ26"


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
        start_h1 = datetime(2026, 9, 14, 0, 0, tzinfo=timezone.utc)
        start_m1 = datetime(2026, 9, 25, 0, 0, tzinfo=timezone.utc)
        end_ctx = datetime(2026, 10, 31, 23, 59, tzinfo=timezone.utc)

        ctx_arrays: Dict[str, np.ndarray] = {}
        day_set = set()
        for wsym in ("WINV26", "WINZ26"):
            assert mt5.symbol_select(wsym, True), f"Falha ao selecionar {wsym}"
            m1 = mt5.copy_rates_range(wsym, mt5.TIMEFRAME_M1, start_m1, end_ctx)
            h1 = mt5.copy_rates_range(wsym, mt5.TIMEFRAME_H1, start_h1, end_ctx)
            d1 = mt5.copy_rates_range(wsym, mt5.TIMEFRAME_D1, start_h1, end_ctx)
            ctx_arrays[f"{wsym}_m1"] = m1 if m1 is not None else np.array([])
            ctx_arrays[f"{wsym}_h1"] = h1 if h1 is not None else np.array([])
            ctx_arrays[f"{wsym}_d1"] = d1 if d1 is not None else np.array([])
            print(f"  [WIN]   {wsym:<8}: M1={len(ctx_arrays[f'{wsym}_m1']):>6} | H1={len(ctx_arrays[f'{wsym}_h1']):>4} | D1={len(ctx_arrays[f'{wsym}_d1']):>3}")
            for r in ctx_arrays[f"{wsym}_m1"]:
                d = datetime.fromtimestamp(int(r["time"]), tz=timezone.utc).date()
                if date(2026, 10, 1) <= d <= date(2026, 10, 30) and active_win_symbol(d) == wsym:
                    day_set.add(d)

        trading_days: List[date] = sorted(d for d in day_set if d.weekday() < 5 and d not in HOLIDAYS_OCT_2026)
        print(f"Extraindo {len(trading_days)} pregões reais de outubro/2026 ({trading_days[0]} -> {trading_days[-1]})...")

        cross_summary: Dict[str, Dict[str, int]] = {}
        for sym in CROSS_SYMBOLS:
            mt5.symbol_select(sym, True)
            cm1 = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M1, start_m1, end_ctx)
            cd1 = mt5.copy_rates_range(sym, mt5.TIMEFRAME_D1, start_h1, end_ctx)
            ctx_arrays[f"{sym}_m1"] = cm1 if cm1 is not None else np.array([])
            ctx_arrays[f"{sym}_d1"] = cd1 if cd1 is not None else np.array([])
            cross_summary[sym] = {"m1": len(ctx_arrays[f"{sym}_m1"]), "d1": len(ctx_arrays[f"{sym}_d1"])}
            print(f"  [CROSS] {sym:<8}: M1={cross_summary[sym]['m1']:>6} | D1={cross_summary[sym]['d1']:>3}")

        np.savez_compressed(CACHE_DIR / "context.npz", **ctx_arrays)

        days_meta: List[Dict[str, object]] = []
        total_ticks = 0
        for idx, day in enumerate(trading_days, 1):
            wsym = active_win_symbol(day)
            out_file = CACHE_DIR / f"{day.isoformat()}.npz"
            meta_file = CACHE_DIR / f"{day.isoformat()}.json"
            if out_file.is_file() and meta_file.is_file():
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                days_meta.append(meta)
                total_ticks += int(meta["raw_ticks"])
                print(f"  [{idx:02d}/{len(trading_days)}] {day} ({wsym}) [CACHE] ticks={meta['raw_ticks']:,} vwap={meta['eod_vwap']:.2f}")
                continue

            t0 = time.perf_counter()
            d_start = datetime(day.year, day.month, day.day, 8, 55, 0, tzinfo=timezone.utc)
            d_end = datetime(day.year, day.month, day.day, 18, 40, 0, tzinfo=timezone.utc)
            raw = mt5.copy_ticks_range(wsym, d_start, d_end, mt5.COPY_TICKS_TRADE)
            if raw is None or len(raw) == 0:
                print(f"  [{idx:02d}/{len(trading_days)}] {day} ({wsym}) [AVISO] sem ticks!")
                continue
            arrays, meta = _extract_day_arrays(raw, day)
            meta["symbol"] = wsym
            np.savez_compressed(out_file, **arrays)
            meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            days_meta.append(meta)
            total_ticks += int(meta["raw_ticks"])
            dt_s = time.perf_counter() - t0
            size_mb = out_file.stat().st_size / (1024 * 1024)
            spr_str = f"{meta['mean_spread_rth']:.2f}" if meta["mean_spread_rth"] is not None else "N/D"
            print(
                f"  [{idx:02d}/{len(trading_days)}] {day} ({wsym}) | ticks={meta['raw_ticks']:>9,} | "
                f"inst>=20={meta['inst_ticks_ge20']:>7,} | traj={meta['traj_points']:>7,} | "
                f"vwap={meta['eod_vwap']:.2f} | spr={spr_str} | {size_mb:.1f}MB ({dt_s:.1f}s)"
            )

        summary = {
            "symbol": "WINV26->WINZ26",
            "rollover_date": ROLLOVER_DATE.isoformat(),
            "wdo_symbol": "WDOX26",
            "server": provider.get_account_summary().get("account_server", ""),
            "extracted_at": datetime.now().isoformat(),
            "holidays_excluded": sorted(d.isoformat() for d in HOLIDAYS_OCT_2026),
            "trading_days_count": len(days_meta),
            "total_raw_ticks": total_ticks,
            "cross_market": cross_summary,
            "days": days_meta,
        }
        (CACHE_DIR / "meta.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[OK] Cache outubro/2026 concluído: {len(days_meta)} pregões | {total_ticks:,} ticks reais em {time.perf_counter() - t_total:.1f}s.")
        return 0
    finally:
        provider.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
