"""
scripts/cache_mt5_dec2026.py
========================================================================================
Extrai 100% de dados reais do terminal MetaTrader 5 local para os pregões completos de
dezembro/2026 disponíveis no servidor (`WINZ26`: 04/12 a 14/12/2026) no mesmo formato
compactado sem perda (`.npz` + `.json`) de `data/mt5_cache_nov2026/`, salvando em
`data/mt5_cache_dec2026/` para validação estritamente Out-Of-Sample (OOS) da Fase 1.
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

CACHE_DIR = ROOT / "data" / "mt5_cache_dec2026"
SYMBOL = "WINZ26"
MIN_FULL_DAY_TICKS = 100_000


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
        # Warmup HTF / M1 de novembro -> 15/dez/2026 (último pregão integral de WINZ26)
        start_ctx = datetime(2026, 11, 15, 0, 0, tzinfo=timezone.utc)
        end_ctx = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)

        win_m1_all = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_M1, datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc), end_ctx)
        if win_m1_all is None or len(win_m1_all) == 0:
            # Fallback via copy_rates_from_pos (alguns servidores demo filtram copy_rates_range)
            win_m1_all = mt5.copy_rates_from_pos(SYMBOL, mt5.TIMEFRAME_M1, 0, 20000)
        win_h1_all = mt5.copy_rates_from_pos(SYMBOL, mt5.TIMEFRAME_H1, 0, 400)
        win_d1_all = mt5.copy_rates_from_pos(SYMBOL, mt5.TIMEFRAME_D1, 0, 60)

        ctx_arrays: Dict[str, np.ndarray] = {
            "win_m1_all": win_m1_all if win_m1_all is not None else np.array([]),
            "win_h1": win_h1_all if win_h1_all is not None else np.array([]),
            "win_d1": win_d1_all if win_d1_all is not None else np.array([]),
        }
        np.savez_compressed(CACHE_DIR / "context.npz", **ctx_arrays)
        print(
            f"[CTX] WINZ26 M1={len(ctx_arrays['win_m1_all']):,} | "
            f"H1={len(ctx_arrays['win_h1']):,} | D1={len(ctx_arrays['win_d1']):,}"
        )

        # Dias úteis de 01/12/2026 até 15/12/2026 (WINZ26 pré-vencimento 16/12)
        candidate_days = [
            date(2026, 12, d)
            for d in range(1, 16)
            if date(2026, 12, d).weekday() < 5
        ]

        days_meta: List[Dict[str, object]] = []
        total_ticks = 0
        for idx, day in enumerate(candidate_days, 1):
            out_file = CACHE_DIR / f"{day.isoformat()}.npz"
            meta_file = CACHE_DIR / f"{day.isoformat()}.json"
            if out_file.is_file() and meta_file.is_file():
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                days_meta.append(meta)
                total_ticks += int(meta["raw_ticks"])
                print(f"  [{idx:02d}/{len(candidate_days)}] {day} [CACHE] ticks={meta['raw_ticks']:,} vwap={meta['eod_vwap']:.2f}")
                continue

            t0 = time.perf_counter()
            d_start = datetime(day.year, day.month, day.day, 8, 55, 0, tzinfo=timezone.utc)
            d_end = datetime(day.year, day.month, day.day, 18, 40, 0, tzinfo=timezone.utc)
            raw = mt5.copy_ticks_range(SYMBOL, d_start, d_end, mt5.COPY_TICKS_TRADE)
            n_raw = len(raw) if raw is not None else 0
            if n_raw < MIN_FULL_DAY_TICKS:
                print(f"  [{idx:02d}/{len(candidate_days)}] {day} [SKIP] ticks insuficientes ({n_raw:,} < {MIN_FULL_DAY_TICKS:,})")
                continue

            arrays, meta = _extract_day_arrays(raw, day)
            meta["symbol"] = SYMBOL
            np.savez_compressed(out_file, **arrays)
            meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            days_meta.append(meta)
            total_ticks += int(meta["raw_ticks"])
            dt_s = time.perf_counter() - t0
            size_mb = out_file.stat().st_size / (1024 * 1024)
            print(
                f"  [{idx:02d}/{len(candidate_days)}] {day} | ticks={meta['raw_ticks']:>9,} | "
                f"traj={meta['traj_points']:>7,} | m1={meta['m1_bars']:>3} | "
                f"vwap={meta['eod_vwap']:.2f} | spr={(meta['mean_spread_rth'] or 0):.2f} | "
                f"{size_mb:.1f}MB ({dt_s:.1f}s)"
            )

        summary = {
            "symbol": SYMBOL,
            "server": provider.get_account_summary().get("account_server", ""),
            "extracted_at": datetime.now().isoformat(),
            "trading_days_count": len(days_meta),
            "total_raw_ticks": total_ticks,
            "days": days_meta,
        }
        (CACHE_DIR / "meta.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[OK] Cache Dez/2026 concluído: {len(days_meta)} pregões | {total_ticks:,} ticks reais em {time.perf_counter() - t_total:.1f}s.")
        return 0
    finally:
        provider.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
