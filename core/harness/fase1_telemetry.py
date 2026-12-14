"""
core/harness/fase1_telemetry.py
========================================================================================
Telemetria Estruturada (CSV + JSONL) e Rastreamento MFE/MAE da Fase 1 (Seção 6 da SPEC).

Características:
  - Escrita assíncrona em thread daemon dedicada via fila (`queue.Queue`), garantindo
    ZERO bloqueio de I/O no caminho crítico de disparo de ordens no MT5.
  - Grava integralmente todos os campos exigidos pela Seção 6 de
    `SPEC_MT5_VWAP_SMC_FASE1.md`, incluindo snapshot do Profit RTD (modo sombra) e
    desfecho do `shadow_limite_2m`.
  - Mantém `LivePositionMfeTracker` para calcular `mfe_pts`, `mae_pts`,
    `resultado_pontos` e `motivo_saida` tanto em `PAPER_LIVE` quanto em `DEMO_ONLY`.
========================================================================================
"""

from __future__ import annotations

import csv
import json
import logging
import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.contract import TZ_BRASILIA
from core.smc.shadow_limit_simulator import ShadowLimitOrder
from core.smc.vwap_smc_engine import VwapSmcSignal

logger = logging.getLogger(__name__)

# Constantes oficiais MT5 para reconciliação de deals de fechamento em DEMO/REAL
DEAL_ENTRY_OUT = 1
DEAL_ENTRY_INOUT = 2
DEAL_ENTRY_OUT_BY = 3

DEAL_REASON_CLIENT = 0
DEAL_REASON_MOBILE = 1
DEAL_REASON_WEB = 2
DEAL_REASON_EXPERT = 3
DEAL_REASON_SL = 4
DEAL_REASON_TP = 5
DEAL_REASON_SO = 6


def _deal_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    val = getattr(obj, name, default)
    return val.item() if hasattr(val, "item") else val


def _ensure_brt_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_BRASILIA)
    return dt.astimezone(TZ_BRASILIA)


CSV_HEADERS: Tuple[str, ...] = (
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
)


@dataclass
class TrackedSignalRecord:
    """Registro consolidado de um sinal (executado, shadow limite 2m ou descartado)."""

    signal_id: str
    timestamp_sinal: str
    timestamp_ordem_mt5: str
    latencia_envio_ms: float
    ativo: str
    direcao: str  # "BUY" | "SELL"
    setup: str  # "TENDENCIA_VWAP" | "RETORNO_VWAP"
    regime_vwap: str
    vwap_valor: float
    dist_vwap_pts: float
    dist_vwap_sigma: float
    htf_zona_confluente: str
    gatilho_tipo: str
    decisao: str
    preco_entrada: float
    sl_pontos: float
    tp_pontos: float
    resultado_pontos: float = 0.0
    motivo_saida: str = "NAO_APLICAVEL"  # "TP" | "SL" | "ZERAGEM_HORARIO" | "NAO_APLICAVEL" | "ABERTO"
    mfe_pts: float = 0.0
    mae_pts: float = 0.0
    shadow_limite_2m_status: str = "NAO_APLICAVEL"
    rtd_status: str = "OFFLINE"
    rtd_inst_saldo_15s: float = 0.0
    rtd_inst_saldo_30s: float = 0.0
    rtd_players_ativos: str = ""
    motivo_decisao: str = ""
    shadow_limite_pts: float = 0.0
    cross_market_dir: str = "OFF"
    ticket: Optional[int] = None
    # Metadados internos para rastrear MFE/MAE ao vivo e reconciliação em DEMO/REAL
    entry_price_live: float = 0.0
    sl_price_live: float = 0.0
    tp_price_live: float = 0.0
    opened_at_dt: Optional[datetime] = None
    position_id: Optional[int] = None
    broker_position_seen: bool = False
    is_finalized: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "timestamp_sinal": self.timestamp_sinal,
            "timestamp_ordem_mt5": self.timestamp_ordem_mt5,
            "latencia_envio_ms": round(float(self.latencia_envio_ms), 2),
            "ativo": self.ativo,
            "direcao": self.direcao,
            "setup": self.setup,
            "regime_vwap": self.regime_vwap,
            "vwap_valor": round(float(self.vwap_valor), 2),
            "dist_vwap_pts": round(float(self.dist_vwap_pts), 2),
            "dist_vwap_sigma": round(float(self.dist_vwap_sigma), 3),
            "htf_zona_confluente": self.htf_zona_confluente,
            "gatilho_tipo": self.gatilho_tipo,
            "decisao": self.decisao,
            "preco_entrada": round(float(self.preco_entrada), 2),
            "sl_pontos": round(float(self.sl_pontos), 2),
            "tp_pontos": round(float(self.tp_pontos), 2),
            "resultado_pontos": round(float(self.resultado_pontos), 2),
            "motivo_saida": self.motivo_saida,
            "mfe_pts": round(float(self.mfe_pts), 2),
            "mae_pts": round(float(self.mae_pts), 2),
            "shadow_limite_2m_status": self.shadow_limite_2m_status,
            "rtd_status": self.rtd_status,
            "rtd_inst_saldo_15s": round(float(self.rtd_inst_saldo_15s), 2),
            "rtd_inst_saldo_30s": round(float(self.rtd_inst_saldo_30s), 2),
            "rtd_players_ativos": self.rtd_players_ativos,
            "motivo_decisao": self.motivo_decisao,
            "shadow_limite_pts": round(float(self.shadow_limite_pts), 2),
            "cross_market_dir": self.cross_market_dir,
            "ticket": "" if self.ticket is None else str(self.ticket),
        }


class Fase1TelemetryLogger:
    """
    Gerencia persistência assíncrona (CSV + JSONL) e ciclo de vida dos sinais da Fase 1.
    """

    def __init__(
        self,
        csv_path: Path,
        jsonl_path: Path,
        async_writer: bool = True,
        demo_close_grace_seconds: float = 3.0,
    ):
        self.csv_path = Path(csv_path)
        self.jsonl_path = Path(jsonl_path)
        self.async_writer = bool(async_writer)
        self.demo_close_grace_seconds = max(0.0, float(demo_close_grace_seconds))

        self._lock = threading.RLock()
        self._open_trades: Dict[str, TrackedSignalRecord] = {}
        self._pending_shadows: Dict[str, TrackedSignalRecord] = {}
        self._finalized_records: List[TrackedSignalRecord] = []
        self._consumed_deal_tickets: Set[int] = set()

        self._queue: queue.Queue[Optional[tuple[str, Dict[str, Any]]]] = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        if self.async_writer:
            self._worker = threading.Thread(
                target=self._writer_loop,
                name="Fase1TelemetryWriter",
                daemon=True,
            )
            self._worker.start()

    def _writer_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                kind, payload = item
                if kind == "CSV":
                    self._write_csv_row(payload)
                elif kind == "JSONL":
                    self._write_jsonl_row(payload)
            except Exception as exc:
                logger.warning("Erro na thread de telemetria Fase 1: %s", exc)
            finally:
                self._queue.task_done()

    def _enqueue(self, kind: str, payload: Dict[str, Any]) -> None:
        if self.async_writer:
            self._queue.put((kind, payload))
        elif kind == "CSV":
            self._write_csv_row(payload)
        elif kind == "JSONL":
            self._write_jsonl_row(payload)

    def _write_csv_row(self, row: Dict[str, Any]) -> None:
        try:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not self.csv_path.is_file() or self.csv_path.stat().st_size == 0
            with self.csv_path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh, delimiter=";")
                if is_new:
                    writer.writerow(CSV_HEADERS)
                writer.writerow([row.get(col, "") for col in CSV_HEADERS])
        except OSError as exc:
            logger.warning("Falha ao gravar CSV Fase 1 (%s): %s", self.csv_path, exc)

    def _write_jsonl_row(self, payload: Dict[str, Any]) -> None:
        try:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("Falha ao gravar JSONL Fase 1 (%s): %s", self.jsonl_path, exc)

    def record_signal(
        self,
        signal: VwapSmcSignal,
        *,
        order_timestamp: Optional[datetime] = None,
        latency_ms: float = 0.0,
        executed_price: Optional[float] = None,
        ticket: Optional[int] = None,
        rtd_snapshot: Optional[Dict[str, Any]] = None,
        cross_market_dir: str = "OFF",
        final_decision_override: Optional[str] = None,
        motivo_override: Optional[str] = None,
        expect_trade_outcome: bool = False,
        expect_shadow_outcome: bool = False,
    ) -> TrackedSignalRecord:
        """
        Registra um sinal recém-gerado.
        - Se não aguarda trade nem shadow (`SKIP_ZONA_PROIBIDA` ou ordem bloqueada), finaliza
          e grava imediatamente em CSV + JSONL.
        - Caso contrário, grava snapshot imediato em JSONL (`event_type="SIGNAL_OPEN"`) e
          retém em memória até resolução do trade ou do `shadow_limite_2m`.
        """
        rtd = rtd_snapshot or {}
        rtd_status = str(rtd.get("rtd_status", "OFFLINE"))
        saldo_15 = float(rtd.get("rtd_inst_saldo_15s", 0.0) or 0.0)
        saldo_30 = float(rtd.get("rtd_inst_saldo_30s", 0.0) or 0.0)
        players_raw = rtd.get("rtd_players_ativos", "")
        if isinstance(players_raw, (list, tuple)):
            players_str = ",".join(str(x) for x in players_raw)
        else:
            players_str = str(players_raw or "")

        entry_px = float(executed_price) if (executed_price is not None and executed_price > 0.0) else signal.preco_referencia
        dec = final_decision_override or signal.decisao
        motivo = motivo_override or signal.motivo_decisao

        rec = TrackedSignalRecord(
            signal_id=signal.signal_id,
            timestamp_sinal=signal.timestamp_sinal.isoformat(),
            timestamp_ordem_mt5=order_timestamp.isoformat() if order_timestamp is not None else "",
            latencia_envio_ms=float(latency_ms or 0.0),
            ativo=signal.ativo,
            direcao=signal.direcao,
            setup=signal.setup,
            regime_vwap=signal.regime_vwap,
            vwap_valor=signal.vwap_valor,
            dist_vwap_pts=signal.dist_vwap_pts,
            dist_vwap_sigma=signal.dist_vwap_sigma,
            htf_zona_confluente=signal.htf_zona_confluente,
            gatilho_tipo=signal.gatilho_tipo,
            decisao=dec,
            preco_entrada=entry_px,
            sl_pontos=signal.sl_pontos,
            tp_pontos=signal.tp_pontos,
            resultado_pontos=0.0,
            motivo_saida="ABERTO" if expect_trade_outcome else "NAO_APLICAVEL",
            mfe_pts=0.0,
            mae_pts=0.0,
            shadow_limite_2m_status="PENDING" if expect_shadow_outcome else "NAO_APLICAVEL",
            rtd_status=rtd_status,
            rtd_inst_saldo_15s=saldo_15,
            rtd_inst_saldo_30s=saldo_30,
            rtd_players_ativos=players_str,
            motivo_decisao=motivo,
            shadow_limite_pts=0.0,
            cross_market_dir=cross_market_dir,
            ticket=ticket,
            entry_price_live=entry_px,
            sl_price_live=signal.sl_price,
            tp_price_live=signal.tp_price,
            opened_at_dt=_ensure_brt_dt(order_timestamp or signal.timestamp_sinal),
            position_id=int(ticket) if ticket else None,
            broker_position_seen=False,
            is_finalized=False,
        )

        with self._lock:
            if expect_trade_outcome:
                self._open_trades[rec.signal_id] = rec
                self._enqueue("JSONL", {"event_type": "SIGNAL_OPEN", **rec.to_dict()})
            elif expect_shadow_outcome:
                self._pending_shadows[rec.signal_id] = rec
                self._enqueue("JSONL", {"event_type": "SHADOW_PENDING", **rec.to_dict()})
            else:
                self._finalize_unlocked(rec)
        return rec

    def _finalize_unlocked(self, rec: TrackedSignalRecord) -> None:
        if rec.is_finalized:
            return
        rec.is_finalized = True
        self._open_trades.pop(rec.signal_id, None)
        self._pending_shadows.pop(rec.signal_id, None)
        self._finalized_records.append(rec)
        row = rec.to_dict()
        self._enqueue("CSV", row)
        self._enqueue("JSONL", {"event_type": "SIGNAL_FINAL", **row})

    def update_live_tick(self, price: float) -> None:
        """Atualiza MFE e MAE tick-a-tick de trades abertos em modo DEMO/REAL."""
        if price <= 0.0:
            return
        px = float(price)
        with self._lock:
            for rec in self._open_trades.values():
                if rec.entry_price_live <= 0.0:
                    continue
                is_buy = rec.direcao == "BUY"
                delta = (px - rec.entry_price_live) if is_buy else (rec.entry_price_live - px)
                if delta > rec.mfe_pts:
                    rec.mfe_pts = round(delta, 2)
                if -delta > rec.mae_pts:
                    rec.mae_pts = round(-delta, 2)

    def resolve_trade_outcome(
        self,
        signal_id: str,
        *,
        resultado_pontos: float,
        motivo_saida: str,
        mfe_pts: Optional[float] = None,
        mae_pts: Optional[float] = None,
    ) -> Optional[TrackedSignalRecord]:
        """Fecha o registro de um trade executado e persiste a linha consolidada."""
        with self._lock:
            rec = self._open_trades.get(signal_id)
            if rec is None:
                return None
            rec.resultado_pontos = round(float(resultado_pontos), 2)
            rec.motivo_saida = str(motivo_saida).upper()
            if mfe_pts is not None:
                rec.mfe_pts = round(max(rec.mfe_pts, float(mfe_pts)), 2)
            if mae_pts is not None:
                rec.mae_pts = round(max(rec.mae_pts, float(mae_pts)), 2)
            self._finalize_unlocked(rec)
            return rec

    def resolve_shadow_outcome(self, shadow: ShadowLimitOrder) -> Optional[TrackedSignalRecord]:
        """Fecha o registro de um sinal `SKIP_STOP_ESTIRADO` após desfecho do shadow 2m."""
        with self._lock:
            rec = self._pending_shadows.get(shadow.signal_id)
            if rec is None:
                return None
            rec.shadow_limite_2m_status = shadow.status
            rec.shadow_limite_pts = round(float(shadow.result_pts), 2)
            rec.mfe_pts = round(float(shadow.mfe_pts), 2)
            rec.mae_pts = round(float(shadow.mae_pts), 2)
            self._finalize_unlocked(rec)
            return rec

    def reconcile_live_broker_closures(
        self,
        router: Any,
        symbol: str,
        last_price: float = 0.0,
        now: Optional[datetime] = None,
    ) -> List[TrackedSignalRecord]:
        """
        Detecta posições fechadas no servidor MT5 (modo `DEMO_ONLY`/`REAL_1CT`) ou
        em `PAPER_LIVE` e fecha os respectivos registros com `resultado_pontos`,
        `motivo_saida`, `mfe_pts` e `mae_pts`.
        """
        resolved_list: List[TrackedSignalRecord] = []
        with self._lock:
            open_ids = list(self._open_trades.keys())
        if not open_ids:
            return resolved_list

        # Caso 1: PAPER_LIVE — lê diretamente da lista `_paper_closed` do roteador
        if getattr(router, "_is_paper", lambda: False)():
            closed_by_id = {str(t.get("signal_id")): t for t in getattr(router, "_paper_closed", [])}
            for sid in open_ids:
                trade = closed_by_id.get(sid)
                if trade is None:
                    continue
                outcome_raw = str(trade.get("outcome", "")).upper()
                if outcome_raw == "GAIN":
                    motivo = "TP"
                elif outcome_raw == "LOSS":
                    motivo = "SL"
                elif outcome_raw == "EOD":
                    motivo = "ZERAGEM_HORARIO"
                else:
                    motivo = outcome_raw or "SL"
                done = self.resolve_trade_outcome(
                    sid,
                    resultado_pontos=float(trade.get("gross_pts", 0.0)),
                    motivo_saida=motivo,
                    mfe_pts=float(trade.get("mfe_pts", 0.0)),
                    mae_pts=float(trade.get("mae_pts", 0.0)),
                )
                if done is not None:
                    resolved_list.append(done)
            return resolved_list

        # Caso 2: DEMO_ONLY / REAL_1CT — reconcilia estritamente via `history_deals_get()`
        # com grace period anti-race condition (evita finalizar antes da posição propagar)
        open_positions = router.get_open_positions(symbol)
        if open_positions is None:
            return resolved_list

        ref_now = _ensure_brt_dt(now or datetime.now(TZ_BRASILIA))

        if len(open_positions) > 0:
            # Captura o position_id oficial do MT5 (identifier/ticket) para matching exato no histórico
            pos_ids = []
            for p in open_positions:
                pid = int(_deal_field(p, "identifier", 0) or _deal_field(p, "ticket", 0) or 0)
                if pid > 0:
                    pos_ids.append(pid)
            with self._lock:
                for rec in self._open_trades.values():
                    rec.broker_position_seen = True
                    if len(pos_ids) == 1:
                        rec.position_id = pos_ids[0]
            return resolved_list

        # Nenhuma posição aberta no broker: só reconcilia cada trade após grace period
        # E somente quando o(s) deal(s) real(is) de fechamento forem encontrados no histórico.
        provider = getattr(router, "provider", None)
        client = getattr(provider, "_client", None) if provider is not None else None
        if provider is None or client is None:
            return resolved_list

        closing_entries = {
            int(router._const("DEAL_ENTRY_OUT", DEAL_ENTRY_OUT)),
            int(router._const("DEAL_ENTRY_INOUT", DEAL_ENTRY_INOUT)),
            int(router._const("DEAL_ENTRY_OUT_BY", DEAL_ENTRY_OUT_BY)),
        }
        reason_tp = int(router._const("DEAL_REASON_TP", DEAL_REASON_TP))
        reason_sl = int(router._const("DEAL_REASON_SL", DEAL_REASON_SL))
        reason_so = int(router._const("DEAL_REASON_SO", DEAL_REASON_SO))
        reason_expert = int(router._const("DEAL_REASON_EXPERT", DEAL_REASON_EXPERT))
        reason_manual_set = {
            int(router._const("DEAL_REASON_CLIENT", DEAL_REASON_CLIENT)),
            int(router._const("DEAL_REASON_MOBILE", DEAL_REASON_MOBILE)),
            int(router._const("DEAL_REASON_WEB", DEAL_REASON_WEB)),
        }
        magic_expected = int(router.config.magic)
        flatten_t = getattr(router.config, "flatten_time", datetime.max.time())

        for sid in open_ids:
            with self._lock:
                rec = self._open_trades.get(sid)
            if rec is None:
                continue

            opened_dt = rec.opened_at_dt or ref_now
            elapsed_since_open = (ref_now - opened_dt).total_seconds()
            if elapsed_since_open < self.demo_close_grace_seconds:
                # Grace period ativo: aguarda propagação da posição/deals no servidor MT5
                continue

            query_from = opened_dt - timedelta(seconds=2)
            query_to = ref_now + timedelta(minutes=1)
            with provider._lock:
                deals = client.history_deals_get(
                    provider.brt_to_mt5_datetime(query_from),
                    provider.brt_to_mt5_datetime(query_to),
                )
            if not deals:
                continue

            candidate_deals: List[Tuple[int, datetime, float, float, int, int, str]] = []
            for dl in deals:
                dl_magic = int(_deal_field(dl, "magic", -1) if _deal_field(dl, "magic", None) is not None else -1)
                if dl_magic != magic_expected:
                    continue
                dl_entry = int(_deal_field(dl, "entry", -1) if _deal_field(dl, "entry", None) is not None else -1)
                if dl_entry not in closing_entries:
                    continue
                dl_ticket = int(_deal_field(dl, "ticket", 0) or 0)
                if dl_ticket > 0 and dl_ticket in self._consumed_deal_tickets:
                    continue

                t_msc = int(_deal_field(dl, "time_msc", 0) or 0)
                t_sec = float(_deal_field(dl, "time", 0.0) or 0.0)
                dl_dt = provider.mt5_timestamp_to_brt(t_sec, t_msc) if (t_msc > 0 or t_sec > 0.0) else ref_now
                if dl_dt < query_from:
                    continue

                dl_price = float(_deal_field(dl, "price", 0.0) or 0.0)
                dl_vol = float(_deal_field(dl, "volume", 0.0) or 0.0)
                dl_pos_id = int(_deal_field(dl, "position_id", 0) or 0)
                dl_reason = int(_deal_field(dl, "reason", -1) if _deal_field(dl, "reason", None) is not None else -1)
                dl_comment = str(_deal_field(dl, "comment", "") or "")
                if dl_price <= 0.0:
                    continue
                candidate_deals.append((dl_ticket, dl_dt, dl_price, max(dl_vol, 1.0), dl_pos_id, dl_reason, dl_comment))

            if not candidate_deals:
                # Deal de fechamento ainda não disponível no histórico -> não finaliza prematuramente
                continue

            # Filtra por position_id quando disponível (match exato para saídas parciais da mesma posição)
            if rec.position_id:
                exact_pos = [d for d in candidate_deals if d[4] == rec.position_id]
                if exact_pos:
                    matched_deals = exact_pos
                elif any(d[4] > 0 for d in candidate_deals):
                    # Existem deals de OUTRA posição -> não cruza deals de posições diferentes!
                    continue
                else:
                    matched_deals = candidate_deals
            else:
                matched_deals = candidate_deals

            matched_deals.sort(key=lambda item: item[1])
            tot_vol = sum(d[3] for d in matched_deals)
            exit_vwap = sum(d[2] * d[3] for d in matched_deals) / tot_vol if tot_vol > 0.0 else matched_deals[-1][2]

            is_buy = rec.direcao == "BUY"
            res_pts = (exit_vwap - rec.entry_price_live) if is_buy else (rec.entry_price_live - exit_vwap)

            # Mapeamento oficial do motivo de saída pelo deal.reason do MT5 (último deal da posição)
            last_dt = matched_deals[-1][1]
            last_reason = matched_deals[-1][5]
            last_comment = matched_deals[-1][6].upper()

            if last_reason == reason_tp:
                motivo = "TP"
            elif last_reason in (reason_sl, reason_so):
                motivo = "SL"
            elif last_reason == reason_expert:
                if "FLAT" in last_comment or last_dt.time() >= flatten_t:
                    motivo = "ZERAGEM_HORARIO"
                else:
                    motivo = "ZERAGEM_EXPERT"
            elif last_reason in reason_manual_set:
                motivo = "ZERAGEM_MANUAL"
            else:
                if "FLAT" in last_comment or last_dt.time() >= flatten_t:
                    motivo = "ZERAGEM_HORARIO"
                elif res_pts > 0.0:
                    motivo = "TP"
                else:
                    motivo = "SL"

            for d in matched_deals:
                if d[0] > 0:
                    self._consumed_deal_tickets.add(d[0])

            done = self.resolve_trade_outcome(
                sid,
                resultado_pontos=round(res_pts, 2),
                motivo_saida=motivo,
                mfe_pts=max(0.0, res_pts),
                mae_pts=max(0.0, -res_pts),
            )
            if done is not None:
                resolved_list.append(done)

        return resolved_list

    def flush(self) -> None:
        if self.async_writer:
            self._queue.join()

    def close(self) -> None:
        with self._lock:
            for rec in list(self._open_trades.values()):
                self._finalize_unlocked(rec)
            for rec in list(self._pending_shadows.values()):
                if rec.shadow_limite_2m_status == "PENDING":
                    rec.shadow_limite_2m_status = "EXPIRADO_2M"
                self._finalize_unlocked(rec)
        if self.async_writer and self._worker is not None:
            self._queue.put(None)
            self._queue.join()
            self._worker.join(timeout=3.0)
