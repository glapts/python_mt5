"""
scripts/relatorio_fase1_pos_pregao.py
========================================================================================
Gerador de Relatório Pós-Pregão da Fase 1 (Seções 5.3 e 7 de SPEC_MT5_VWAP_SMC_FASE1.md).

Consome `data/fase1_vwap_smc_sinais.csv` (ou JSONL) e gera automaticamente:
  1. Métricas globais: Trades, Taxa de Acerto (WR%), Expectativa em pontos, Fator de Lucro,
     MFE/MAE médios, Latência média e P95 (ms).
  2. Comparativo `TENDENCIA_VWAP` vs. `RETORNO_VWAP`.
  3. Quebra por faixa horária: `09:00-10:00`, `10:00-11:30`, `11:30-14:00`, `14:00-17:00`.
  4. Simulação de Risco Diário (sem viés de horário):
     - Drawdown líquido diário `-450 pts` (`-3R`).
     - Cooldown de `30 min` e `45 min` após `2` ou `3` stops consecutivos.
  5. Simulação do Filtro de Veto Profit RTD (A Favor vs. Neutro/Offline vs. Contra).
  6. Resultado do `shadow_limite_2m` (`PREENCHIDO_TP`, `PREENCHIDO_SL`, `EXPIRADO_2M`,
     `INVALIDADO_100PTS`).

Uso:
  python scripts/relatorio_fase1_pos_pregao.py --input data/fase1_vwap_smc_sinais.csv
========================================================================================
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _f(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or str(val).strip() == "":
            return default
        return float(str(val).strip().replace(",", "."))
    except ValueError:
        return default


def _parse_ts(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def load_records(path: Path) -> List[Dict[str, Any]]:
    """Carrega registros finais de um CSV (`;`) ou JSONL da telemetria Fase 1."""
    p = Path(path)
    if not p.is_file():
        return []
    if p.suffix.lower() == ".jsonl":
        by_id: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        with p.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                sid = str(obj.get("signal_id") or len(order))
                if sid not in by_id:
                    order.append(sid)
                by_id[sid] = obj
        return [by_id[k] for k in order]

    with p.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter=";")
        return [dict(row) for row in reader]


def classify_time_bucket(ts: Optional[datetime]) -> str:
    if ts is None:
        return "OUTROS"
    t = ts.time()
    if dt_time(9, 0) <= t < dt_time(10, 0):
        return "09:00-10:00"
    if dt_time(10, 0) <= t < dt_time(11, 30):
        return "10:00-11:30"
    if dt_time(11, 30) <= t < dt_time(14, 0):
        return "11:30-14:00"
    if dt_time(14, 0) <= t <= dt_time(17, 0):
        return "14:00-17:00"
    return "OUTROS"


def classify_rtd_alignment(row: Dict[str, Any]) -> str:
    """Classifica o snapshot Profit RTD no momento do sinal: A_FAVOR | NEUTRO | CONTRA."""
    status = str(row.get("rtd_status") or "OFFLINE").strip().upper()
    if status != "ONLINE":
        return "NEUTRO"
    s15 = _f(row.get("rtd_inst_saldo_15s"), 0.0)
    s30 = _f(row.get("rtd_inst_saldo_30s"), 0.0)
    saldo = s15 if abs(s15) > 0.0 else s30
    if abs(saldo) < 1e-9:
        return "NEUTRO"
    direcao = str(row.get("direcao") or "").strip().upper()
    if direcao == "BUY":
        return "A_FAVOR" if saldo > 0.0 else "CONTRA"
    if direcao == "SELL":
        return "A_FAVOR" if saldo < 0.0 else "CONTRA"
    return "NEUTRO"


def compute_trade_metrics(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Calcula WR%, Expectativa (pts), Profit Factor, PnL total, MFE/MAE e Latência."""
    n = len(trades)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": 0.0,
            "total_pts": 0.0,
            "expectancy_pts": 0.0,
            "profit_factor": 0.0,
            "max_dd_pts": 0.0,
            "avg_mfe_pts": 0.0,
            "avg_mae_pts": 0.0,
            "avg_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
        }

    results = [_f(t.get("resultado_pontos"), 0.0) for t in trades]
    wins = sum(1 for r in results if r > 0.0)
    losses = sum(1 for r in results if r < 0.0)
    gross_win = sum(r for r in results if r > 0.0)
    gross_loss = abs(sum(r for r in results if r < 0.0))
    total_pts = sum(results)
    pf = (gross_win / gross_loss) if gross_loss > 0.0 else (float("inf") if gross_win > 0.0 else 0.0)

    # Max Drawdown sobre curva acumulada em pontos
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in results:
        equity += r
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

    mfes = [_f(t.get("mfe_pts"), 0.0) for t in trades]
    maes = [_f(t.get("mae_pts"), 0.0) for t in trades]
    lats = sorted(_f(t.get("latencia_envio_ms"), 0.0) for t in trades)
    p95_idx = min(n - 1, int(math.ceil(0.95 * n)) - 1)

    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n) * 100.0, 2),
        "total_pts": round(total_pts, 2),
        "expectancy_pts": round(total_pts / n, 2),
        "profit_factor": round(pf, 2) if math.isfinite(pf) else float("inf"),
        "max_dd_pts": round(max_dd, 2),
        "avg_mfe_pts": round(sum(mfes) / n, 2),
        "avg_mae_pts": round(sum(maes) / n, 2),
        "avg_latency_ms": round(sum(lats) / n, 2),
        "p95_latency_ms": round(lats[p95_idx], 2),
    }


def simulate_daily_risk_rules(executed_trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    Simula controles de risco diário sobre a amostra sem viés de horário (Seção 5.3):
      - `SEM_TRAVA` (baseline)
      - `DD_LIQUIDO_450` (interrompe o dia quando PnL líquido diário <= -450 pts / -3R)
      - `COOLDOWN_2S_30M` / `COOLDOWN_2S_45M` (pausa 30/45 min após 2 stops consecutivos)
      - `COOLDOWN_3S_30M` / `COOLDOWN_3S_45M` (pausa 30/45 min após 3 stops consecutivos)
    """
    by_day: Dict[str, List[Tuple[Optional[datetime], Dict[str, Any]]]] = defaultdict(list)
    for row in executed_trades:
        ts = _parse_ts(row.get("timestamp_sinal"))
        day_key = ts.date().isoformat() if ts else "UNKNOWN"
        by_day[day_key].append((ts, row))
    for day_key in by_day:
        by_day[day_key].sort(key=lambda item: item[0] or datetime.min)

    def _run_dd_cap(limit_pts: float) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        for day_key in sorted(by_day.keys()):
            day_pnl = 0.0
            for _ts, row in by_day[day_key]:
                if day_pnl <= -limit_pts:
                    break
                kept.append(row)
                day_pnl += _f(row.get("resultado_pontos"), 0.0)
        return kept

    def _run_cooldown(consec_stops_trigger: int, cooldown_minutes: int) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        for day_key in sorted(by_day.keys()):
            consec_losses = 0
            cooldown_until: Optional[datetime] = None
            for ts, row in by_day[day_key]:
                if cooldown_until is not None and ts is not None and ts < cooldown_until:
                    continue
                kept.append(row)
                res = _f(row.get("resultado_pontos"), 0.0)
                if res < 0.0:
                    consec_losses += 1
                    if consec_losses >= consec_stops_trigger:
                        consec_losses = 0
                        if ts is not None:
                            cooldown_until = ts + timedelta(minutes=cooldown_minutes)
                else:
                    consec_losses = 0
                    cooldown_until = None
        return kept

    return {
        "SEM_TRAVA_BASELINE": compute_trade_metrics(executed_trades),
        "DD_DIARIO_-450PTS (-3R)": compute_trade_metrics(_run_dd_cap(450.0)),
        "COOLDOWN_2_STOPS_30M": compute_trade_metrics(_run_cooldown(2, 30)),
        "COOLDOWN_2_STOPS_45M": compute_trade_metrics(_run_cooldown(2, 45)),
        "COOLDOWN_3_STOPS_30M": compute_trade_metrics(_run_cooldown(3, 30)),
        "COOLDOWN_3_STOPS_45M": compute_trade_metrics(_run_cooldown(3, 45)),
    }


def analyze_phase1_records(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Consolida todas as métricas exigidas pela Seção 7 da SPEC."""
    executed = [
        r for r in records
        if str(r.get("decisao") or "").upper() == "EXECUTADO_MERCADO"
        and str(r.get("motivo_saida") or "").upper() in ("TP", "SL", "ZERAGEM_HORARIO", "ZERAGEM_MANUAL", "ZERAGEM_EXPERT", "BREAKEVEN")
    ]
    skipped_stop = [r for r in records if str(r.get("decisao") or "").upper() == "SKIP_STOP_ESTIRADO"]
    skipped_zone = [r for r in records if str(r.get("decisao") or "").upper() == "SKIP_ZONA_PROIBIDA"]

    by_setup = {
        "TENDENCIA_VWAP": compute_trade_metrics([r for r in executed if str(r.get("setup") or "").upper() == "TENDENCIA_VWAP"]),
        "RETORNO_VWAP": compute_trade_metrics([r for r in executed if str(r.get("setup") or "").upper() == "RETORNO_VWAP"]),
    }

    buckets_order = ("09:00-10:00", "10:00-11:30", "11:30-14:00", "14:00-17:00", "OUTROS")
    by_time: Dict[str, Dict[str, Any]] = {}
    for b in buckets_order:
        subset = [r for r in executed if classify_time_bucket(_parse_ts(r.get("timestamp_sinal"))) == b]
        by_time[b] = compute_trade_metrics(subset)

    rtd_groups = {
        "A_FAVOR": [r for r in executed if classify_rtd_alignment(r) == "A_FAVOR"],
        "NEUTRO_OU_OFFLINE": [r for r in executed if classify_rtd_alignment(r) == "NEUTRO"],
        "CONTRA": [r for r in executed if classify_rtd_alignment(r) == "CONTRA"],
    }
    rtd_metrics = {k: compute_trade_metrics(v) for k, v in rtd_groups.items()}
    rtd_metrics["SIM_VETO_CONTRA_ATIVO"] = compute_trade_metrics(rtd_groups["A_FAVOR"] + rtd_groups["NEUTRO_OU_OFFLINE"])

    shadow_counts: Dict[str, int] = defaultdict(int)
    shadow_filled_pts: List[float] = []
    for r in skipped_stop:
        st = str(r.get("shadow_limite_2m_status") or "NAO_APLICAVEL").upper()
        shadow_counts[st] += 1
        if st in ("PREENCHIDO_TP", "PREENCHIDO_SL"):
            pts = _f(r.get("shadow_limite_pts"), 0.0)
            if pts == 0.0:
                pts = _f(r.get("tp_pontos"), 175.0) if st == "PREENCHIDO_TP" else -_f(r.get("sl_pontos"), 150.0)
            shadow_filled_pts.append(pts)

    sh_total = len(skipped_stop)
    sh_tp = shadow_counts["PREENCHIDO_TP"]
    sh_sl = shadow_counts["PREENCHIDO_SL"]
    sh_filled = sh_tp + sh_sl
    shadow_summary = {
        "total_sinais_stop_estirado": sh_total,
        "PREENCHIDO_TP": sh_tp,
        "PREENCHIDO_SL": sh_sl,
        "EXPIRADO_2M": shadow_counts["EXPIRADO_2M"],
        "INVALIDADO_100PTS": shadow_counts["INVALIDADO_100PTS"],
        "taxa_preenchimento_pct": round((sh_filled / sh_total) * 100.0, 2) if sh_total else 0.0,
        "wr_preenchidos_pct": round((sh_tp / sh_filled) * 100.0, 2) if sh_filled else 0.0,
        "total_pts_simulados": round(sum(shadow_filled_pts), 2),
        "expectativa_preenchidos_pts": round(sum(shadow_filled_pts) / sh_filled, 2) if sh_filled else 0.0,
    }

    return {
        "total_registros": len(records),
        "executados_encerrados": len(executed),
        "skip_stop_estirado": len(skipped_stop),
        "skip_zona_proibida": len(skipped_zone),
        "global": compute_trade_metrics(executed),
        "por_setup": by_setup,
        "por_faixa_horaria": by_time,
        "simulacao_risco_diario": simulate_daily_risk_rules(executed),
        "simulacao_veto_rtd": rtd_metrics,
        "shadow_limite_2m": shadow_summary,
    }


def _fmt_pf(pf: float) -> str:
    return "∞" if not math.isfinite(pf) else f"{pf:.2f}"


def render_markdown_report(summary: Dict[str, Any], source_label: str = "") -> str:
    g = summary["global"]
    lines = [
        "# Relatório Pós-Pregão — Fase 1 (WIN MT5 + VWAP/SMC + Shadow RTD)",
        "",
        f"- **Fonte:** `{source_label}`",
        f"- **Sinais registrados:** `{summary['total_registros']}` | **Executados encerrados:** `{summary['executados_encerrados']}` | **Skip Stop Estirado:** `{summary['skip_stop_estirado']}` | **Skip Zona Proibida:** `{summary['skip_zona_proibida']}`",
        "",
        "## 1. Desempenho Global (Executados a Mercado)",
        "",
        "| Trades | Wins / Losses | Taxa de Acerto | Total (pts) | Expectativa (pts) | Fator de Lucro | Max DD (pts) | MFE Médio | MAE Médio | Latência Média / P95 |",
        "| ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
        f"| {g['trades']} | {g['wins']}W / {g['losses']}L | {g['win_rate_pct']:.2f}% | {g['total_pts']:+.1f} | {g['expectancy_pts']:+.2f} | {_fmt_pf(g['profit_factor'])} | {g['max_dd_pts']:.1f} | {g['avg_mfe_pts']:.1f} | {g['avg_mae_pts']:.1f} | {g['avg_latency_ms']:.1f}ms / {g['p95_latency_ms']:.1f}ms |",
        "",
        "## 2. Comparativo `TENDENCIA_VWAP` vs. `RETORNO_VWAP`",
        "",
        "| Setup | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro | MFE Médio | MAE Médio |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, m in summary["por_setup"].items():
        lines.append(
            f"| `{name}` | {m['trades']} | {m['win_rate_pct']:.2f}% | {m['total_pts']:+.1f} | {m['expectancy_pts']:+.2f} | {_fmt_pf(m['profit_factor'])} | {m['avg_mfe_pts']:.1f} | {m['avg_mae_pts']:.1f} |"
        )

    lines.extend([
        "",
        "## 3. Quebra por Faixa Horária (Amostra sem Viés)",
        "",
        "| Faixa Horária | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for bucket, m in summary["por_faixa_horaria"].items():
        lines.append(
            f"| `{bucket}` | {m['trades']} | {m['win_rate_pct']:.2f}% | {m['total_pts']:+.1f} | {m['expectancy_pts']:+.2f} | {_fmt_pf(m['profit_factor'])} |"
        )

    lines.extend([
        "",
        "## 4. Simulação de Controles de Risco Diário",
        "",
        "| Regra Simulada | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro | Max DD (pts) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for rule, m in summary["simulacao_risco_diario"].items():
        lines.append(
            f"| `{rule}` | {m['trades']} | {m['win_rate_pct']:.2f}% | {m['total_pts']:+.1f} | {m['expectancy_pts']:+.2f} | {_fmt_pf(m['profit_factor'])} | {m['max_dd_pts']:.1f} |"
        )

    lines.extend([
        "",
        "## 5. Simulação do Filtro de Veto Profit RTD (Modo Sombra)",
        "",
        "| Alinhamento RTD | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for rtd_lbl, m in summary["simulacao_veto_rtd"].items():
        lines.append(
            f"| `{rtd_lbl}` | {m['trades']} | {m['win_rate_pct']:.2f}% | {m['total_pts']:+.1f} | {m['expectancy_pts']:+.2f} | {_fmt_pf(m['profit_factor'])} |"
        )

    sh = summary["shadow_limite_2m"]
    lines.extend([
        "",
        "## 6. Desempenho do `shadow_limite_2m` (Sinais com Stop > 150 pts)",
        "",
        "| Total Stop Estirado | PREENCHIDO_TP | PREENCHIDO_SL | EXPIRADO_2M | INVALIDADO_100PTS | Fill Rate | WR Preenchidos | Total (pts) | Expectativa (pts) |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {sh['total_sinais_stop_estirado']} | {sh['PREENCHIDO_TP']} | {sh['PREENCHIDO_SL']} | {sh['EXPIRADO_2M']} | {sh['INVALIDADO_100PTS']} | {sh['taxa_preenchimento_pct']:.2f}% | {sh['wr_preenchidos_pct']:.2f}% | {sh['total_pts_simulados']:+.1f} | {sh['expectativa_preenchidos_pts']:+.2f} |",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Relatório Pós-Pregão da Fase 1 (WIN MT5 + VWAP/SMC + Shadow RTD)")
    parser.add_argument(
        "--input",
        type=str,
        default=str(PROJECT_ROOT / "data" / "fase1_vwap_smc_sinais.csv"),
        help="Caminho para CSV ou JSONL de telemetria da Fase 1",
    )
    parser.add_argument(
        "--output-md",
        type=str,
        default=None,
        help="Caminho opcional para salvar relatório em Markdown",
    )
    args = parser.parse_args()

    in_path = Path(args.input)
    records = load_records(in_path)
    summary = analyze_phase1_records(records)
    md = render_markdown_report(summary, source_label=str(in_path))
    print(md)

    if args.output_md:
        out_p = Path(args.output_md)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        print(f"\n[OK] Relatório salvo em: {out_p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
