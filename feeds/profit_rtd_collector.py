"""
feeds/profit_rtd_collector.py
========================================================================================
Coletor Assíncrono Profit RTD via COM direto (`RTDTrading.RtdServer`, sem Excel)
em Modo Sombra para a Fase 1 (Seção 3.2 da SPEC_MT5_VWAP_SMC_FASE1.md).

Princípios arquiteturais invioláveis:
  1. Isolamento total do motor MT5: roda em subprocesso isolado (ou thread STA dedicada)
     com `CoInitialize()`. Se o Profit estiver fechado, travar ou o servidor COM cair,
     o coletor reporta `rtd_status = "OFFLINE"` e o robô MT5 nunca bloqueia.
  2. Leitura O(1) em memória (`get_snapshot()`): retorna objeto imutável em cache RAM
     (< 0.01 ms), nunca realiza chamada COM no caminho crítico do sinal/ordem MT5.
  3. Atributos assinados do contrato vigente de WIN:
     `ULT`, `QUL`, `ACP`, `AVD`, `OCP`, `OVD`, `NEG`.
  4. Janelas móveis de `15s` e `30s` para os players institucionais configuráveis
     (`Goldman`, `Merrill`, `UBS`, `JP Morgan`, `Morgan`, `BTG`), com deduplicação por
     `NEG` para evitar dupla contagem entre ciclos de polling RTD.
========================================================================================
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import queue
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

from core.contract import TZ_BRASILIA, get_current_wdo_contract, get_current_win_contract
from core.smc.vwap_smc_config import DEFAULT_RTD_PLAYERS

logger = logging.getLogger(__name__)

RTD_ATTRIBUTES: Tuple[str, ...] = (
    "ULT",
    "QUL",
    "ACP",
    "AVD",
    "OCP",
    "OVD",
    "NEG",
    "AGRVOLC",
    "AGRVOLV",
    "AGRNEGC",
    "AGRNEGV",
    "AGRSALDO",
    "VOC",
    "VOV",
)
_EMPTY_TOKENS = frozenset({"", "-", "--", "N/D", "ND", "NONE", "NULL", "0"})
_EMPTY_SIGNED_TOKENS = frozenset({"", "-", "--", "N/D", "ND", "NONE", "NULL"})

# Códigos numéricos oficiais de corretoras B3 (matching EXATO por token, nunca substring)
B3_BROKER_CODE_TO_PLAYER: Dict[str, str] = {
    "238": "Goldman",
    "13": "Merrill",
    "8": "UBS",
    "16": "JP Morgan",
    "40": "Morgan",
    "85": "BTG",
}

# Aliases normalizados por player canônico (ordenados por comprimento desc na inicialização)
PLAYER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "JP Morgan": ("JP MORGAN", "J P MORGAN", "JPMORGAN"),
    "Merrill": ("MERRILL", "BOFA", "BANK OF AMERICA"),
    "Goldman": ("GOLDMAN", "GOLDMAN SACHS"),
    "UBS": ("UBS",),
    "Morgan": ("MORGAN", "MORGAN STANLEY"),
    "BTG": ("BTG", "BTG PACTUAL"),
}


def sanitize_rtd_symbol(symbol: str, now: Optional[datetime] = None) -> str:
    """
    Sanitiza o símbolo repassado ao Profit RTD:
    se o MT5 resolveu série contínua (ex.: `WIN$N`, `WIN$`, `WDO$N`) ou ticker genérico
    (`WIN`, `WINFUT`, `IND`, `WDO`, `WDOFUT`), converte para o contrato nominal vigente
    (ex.: `WINZ26` / `WING27`), pois o Profit RTD não aceita séries contínuas `$`.
    """
    raw = (symbol or "").strip().upper()
    if not raw:
        return get_current_win_contract(now)
    # Remove sufixo RTD caso já tenha sido informado
    base = re.sub(r"_F_\d+$", "", raw)
    if "$" in base or base in ("WIN", "WINFUT", "IND", "INDFUT"):
        if base.startswith(("WDO", "DOL")):
            return get_current_wdo_contract(now)
        return get_current_win_contract(now)
    if base in ("WDO", "WDOFUT", "DOL", "DOLFUT"):
        return get_current_wdo_contract(now)
    return base


def _has_useful_rtd_data(fields: Dict[str, Any]) -> bool:
    """Retorna True se ao menos um campo numérico ou textual válido foi recebido do RTD."""
    for attr in ("ULT", "NEG", "OCP", "OVD", "QUL", "AGRVOLC", "AGRVOLV", "VOC", "VOV"):
        val = _to_optional_float(fields.get(attr))
        if val is not None and val > 0.0:
            return True
    for attr in ("ACP", "AVD"):
        if _normalize_text(fields.get(attr)):
            return True
    return False


@dataclass(frozen=True)
class RtdSnapshot:
    """Snapshot imutável lido em O(1) pelo motor MT5 no milissegundo do sinal."""

    rtd_status: str = "OFFLINE"  # "ONLINE" | "OFFLINE" | "DEGRADED"
    rtd_inst_saldo_15s: float = 0.0
    rtd_inst_saldo_30s: float = 0.0
    rtd_players_ativos: str = ""
    events_15s: int = 0
    events_30s: int = 0
    ult: Optional[float] = None
    qul: Optional[float] = None
    acp: str = ""
    avd: str = ""
    ocp: Optional[float] = None
    ovd: Optional[float] = None
    neg: Optional[int] = None
    voc: Optional[float] = None
    vov: Optional[float] = None
    flow_source: str = "NONE"  # "BROKER" | "AGGRESSION" | "NONE"
    updated_at_epoch: float = 0.0
    error_message: str = ""
    active_topic: str = ""

    def to_telemetry_dict(self) -> Dict[str, Any]:
        return {
            "rtd_status": self.rtd_status,
            "rtd_inst_saldo_15s": round(self.rtd_inst_saldo_15s, 2),
            "rtd_inst_saldo_30s": round(self.rtd_inst_saldo_30s, 2),
            "rtd_players_ativos": self.rtd_players_ativos,
        }


def _normalize_text(raw: Any) -> str:
    if raw is None:
        return ""
    s = re.sub(r"[.\-_]+", " ", str(raw).strip().upper())
    s = re.sub(r"\s+", " ", s).strip()
    return "" if s in _EMPTY_TOKENS else s


def _to_optional_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if v == v else None
    s = str(raw).strip()
    if not s or s.upper() in _EMPTY_TOKENS:
        return None
    # Trata separadores pt-BR (ex.: "171.250,00" ou "171250.0")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _to_optional_int(raw: Any) -> Optional[int]:
    val = _to_optional_float(raw)
    return int(round(val)) if val is not None else None


def _to_optional_signed_float(raw: Any) -> Optional[float]:
    """Converte número com sinal preservando zero (`0`, `"0"`) e valores negativos."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if v == v else None
    s = str(raw).strip()
    if not s or s.upper() in _EMPTY_SIGNED_TOKENS:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _to_optional_signed_int(raw: Any) -> Optional[int]:
    val = _to_optional_signed_float(raw)
    return int(round(val)) if val is not None else None


class InstitutionalPlayerWindow:
    """
    Janela móvel determinística de 15s e 30s para fluxo institucional do Profit RTD.
    100% pura em Python (testável offline sem servidor COM).
    """

    def __init__(
        self,
        players: Sequence[str] = DEFAULT_RTD_PLAYERS,
        window_short_sec: float = 15.0,
        window_long_sec: float = 30.0,
        broker_codes: Optional[Dict[str, str]] = None,
    ):
        # Monta padrões textuais (incluindo aliases normalizados) ordenados por comprimento desc
        # para garantir que "JP MORGAN" / "J P MORGAN" / "JPMORGAN" precedam "MORGAN".
        configured_labels = [p.strip() for p in players if p and p.strip()]
        configured_norm_map = {_normalize_text(p): p for p in configured_labels}

        pattern_pairs: List[Tuple[str, str]] = []
        seen_pats: set[str] = set()
        for label in configured_labels:
            base_pat = _normalize_text(label)
            if base_pat and base_pat not in seen_pats:
                pattern_pairs.append((label, base_pat))
                seen_pats.add(base_pat)
            # Anexa aliases conhecidos para este player canônico
            for canon_name, aliases in PLAYER_ALIASES.items():
                if _normalize_text(canon_name) == base_pat:
                    for al in aliases:
                        al_norm = _normalize_text(al)
                        if al_norm and al_norm not in seen_pats:
                            pattern_pairs.append((label, al_norm))
                            seen_pats.add(al_norm)

        pattern_pairs.sort(key=lambda item: len(item[1]), reverse=True)
        self._player_patterns: Tuple[Tuple[str, str], ...] = tuple(pattern_pairs)

        # Códigos numéricos B3 com matching EXATO de token (apenas para players habilitados)
        raw_codes = B3_BROKER_CODE_TO_PLAYER if broker_codes is None else broker_codes
        self._code_to_label: Dict[str, str] = {}
        for code_str, canon_label in raw_codes.items():
            clean_code = str(int(code_str.strip())) if code_str.strip().isdigit() else code_str.strip()
            matched_cfg = configured_norm_map.get(_normalize_text(canon_label))
            if clean_code and matched_cfg:
                self._code_to_label[clean_code] = matched_cfg

        self.window_short_sec = max(1.0, float(window_short_sec))
        self.window_long_sec = max(self.window_short_sec, float(window_long_sec))

        # Cada evento de corretora: (epoch_sec, player_label, side_sign [+1 BUY / -1 SELL], weight_qty)
        self._events: Deque[Tuple[float, str, int, float]] = deque()
        # Cada evento incremental de agressão RTD (Profit Pro 5.0+): (epoch_sec, d_vol_c, d_vol_v, d_neg_c, d_neg_v)
        self._agr_events: Deque[Tuple[float, float, float, int, int]] = deque()
        self._last_neg: Optional[int] = None
        self._last_sig: Optional[Tuple[Any, ...]] = None

        self._prev_agrvolc: Optional[float] = None
        self._prev_agrvolv: Optional[float] = None
        self._prev_agrnegc: Optional[int] = None
        self._prev_agrnegv: Optional[int] = None
        self._prev_agrsaldo: Optional[float] = None

        self._last_ult: Optional[float] = None
        self._last_qul: Optional[float] = None
        self._last_acp: str = ""
        self._last_avd: str = ""
        self._last_ocp: Optional[float] = None
        self._last_ovd: Optional[float] = None
        self._last_voc: Optional[float] = None
        self._last_vov: Optional[float] = None
        self._active_topic: str = ""
        self._diagnostic_logged: bool = False
        self._agr_diagnostic_logged: bool = False

    def match_player(self, raw_broker: Any) -> Optional[str]:
        """
        Retorna o nome canônico do player monitorado ou `None`.
        1. Matching EXATO de código numérico B3 por token (NUNCA substring, evitando
           colisão de `"8"` com `"85"` ou `"238"`).
        2. Matching de aliases normalizados ordenados por precedência de comprimento
           (`JPMORGAN`/`J P MORGAN`/`JP MORGAN` antes de `MORGAN`; `BOFA`/`BANK OF AMERICA` -> `Merrill`).
        """
        if raw_broker is None:
            return None

        # Caso numérico direto (ex.: int 8, float 8.0, str "008" ou "238.0")
        if isinstance(raw_broker, (int, float)) and not isinstance(raw_broker, bool):
            if raw_broker == raw_broker and float(raw_broker).is_integer():
                return self._code_to_label.get(str(int(raw_broker)))
            return None

        raw_str = str(raw_broker).strip()
        if not raw_str or raw_str.upper() in _EMPTY_TOKENS:
            return None

        # String puramente numérica ou float inteiro (ex.: "8", "08", "238", "85.0")
        if re.fullmatch(r"\d+(?:[.,]0+)?", raw_str):
            code_int = str(int(float(raw_str.replace(",", "."))))
            return self._code_to_label.get(code_int)

        norm = _normalize_text(raw_str)
        if not norm:
            return None

        # Token numérico exato (ex.: "238 GOLDMAN" ou "8 UBS") — igualdade estrita de token!
        tokens = norm.split()
        for tok in tokens:
            if tok.isdigit():
                exact_code = str(int(tok))
                if exact_code in self._code_to_label:
                    return self._code_to_label[exact_code]

        # Matching textual normalizado com precedência (padrões mais longos primeiro)
        for label, pat in self._player_patterns:
            if pat and pat in norm:
                return label
        return None

    def _prune(self, now_epoch: float) -> None:
        cutoff = now_epoch - self.window_long_sec
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()
        while self._agr_events and self._agr_events[0][0] < cutoff:
            self._agr_events.popleft()

    def ingest_fields(
        self,
        fields: Dict[str, Any],
        now_epoch: Optional[float] = None,
    ) -> RtdSnapshot:
        """
        Processa atualização de campos RTD (`ULT`, `QUL`, `ACP`, `AVD`, `OCP`, `OVD`, `NEG`),
        deduplica negócios repetidos e retorna o novo `RtdSnapshot`.
        """
        ts = float(time.time() if now_epoch is None else now_epoch)
        ult = _to_optional_float(fields.get("ULT"))
        qul = _to_optional_float(fields.get("QUL"))
        ocp = _to_optional_float(fields.get("OCP"))
        ovd = _to_optional_float(fields.get("OVD"))
        voc = _to_optional_signed_float(fields.get("VOC"))
        vov = _to_optional_signed_float(fields.get("VOV"))
        neg = _to_optional_int(fields.get("NEG"))
        acp_raw = str(fields.get("ACP") or "").strip()
        avd_raw = str(fields.get("AVD") or "").strip()
        agrvolc = _to_optional_signed_float(fields.get("AGRVOLC"))
        agrvolv = _to_optional_signed_float(fields.get("AGRVOLV"))
        agrnegc = _to_optional_signed_int(fields.get("AGRNEGC"))
        agrnegv = _to_optional_signed_int(fields.get("AGRNEGV"))
        agrsaldo = _to_optional_signed_float(fields.get("AGRSALDO"))

        if ult is not None and ult > 0.0:
            self._last_ult = ult
        if qul is not None and qul > 0.0:
            self._last_qul = qul
        if ocp is not None and ocp > 0.0:
            self._last_ocp = ocp
        if ovd is not None and ovd > 0.0:
            self._last_ovd = ovd
        if voc is not None and voc >= 0.0:
            self._last_voc = voc
        if vov is not None and vov >= 0.0:
            self._last_vov = vov
        if acp_raw and acp_raw.upper() not in _EMPTY_TOKENS:
            self._last_acp = acp_raw
        if avd_raw and avd_raw.upper() not in _EMPTY_TOKENS:
            self._last_avd = avd_raw

        # Ingestão incremental de agressão real B3 via Profit RTD (AGRVOLC/AGRVOLV/AGRNEGC/AGRNEGV)
        if agrvolc is not None and agrvolv is not None and agrvolc >= 0.0 and agrvolv >= 0.0:
            if self._prev_agrvolc is None or self._prev_agrvolv is None:
                # 1ª amostra apenas ancora o baseline acumulado do dia (sem injetar pico histórico na janela)
                self._prev_agrvolc = agrvolc
                self._prev_agrvolv = agrvolv
                self._prev_agrnegc = agrnegc
                self._prev_agrnegv = agrnegv
                self._prev_agrsaldo = agrsaldo
                if not self._agr_diagnostic_logged:
                    self._agr_diagnostic_logged = True
                    logger.info(
                        "[PROFIT RTD DIAG] Fluxo de agressão ancorado | topic=%s | AGRVOLC=%.0f AGRVOLV=%.0f AGRSALDO=%s",
                        self._active_topic or "-",
                        agrvolc,
                        agrvolv,
                        f"{agrsaldo:+.0f}" if agrsaldo is not None else "N/D",
                    )
            elif agrvolc < self._prev_agrvolc or agrvolv < self._prev_agrvolv:
                # Reset de contadores na abertura de novo pregão (ex.: pregão anterior -> 0 às 09:00)
                logger.info(
                    "[PROFIT RTD] Reset de contadores AGRVOLC/AGRVOLV detectado (%.0f/%.0f -> %.0f/%.0f)",
                    self._prev_agrvolc,
                    self._prev_agrvolv,
                    agrvolc,
                    agrvolv,
                )
                self._prev_agrvolc = agrvolc
                self._prev_agrvolv = agrvolv
                self._prev_agrnegc = agrnegc
                self._prev_agrnegv = agrnegv
                self._prev_agrsaldo = agrsaldo
            else:
                d_vc = agrvolc - self._prev_agrvolc
                d_vv = agrvolv - self._prev_agrvolv
                d_nc = (
                    (agrnegc - self._prev_agrnegc)
                    if (agrnegc is not None and self._prev_agrnegc is not None and agrnegc >= self._prev_agrnegc)
                    else 0
                )
                d_nv = (
                    (agrnegv - self._prev_agrnegv)
                    if (agrnegv is not None and self._prev_agrnegv is not None and agrnegv >= self._prev_agrnegv)
                    else 0
                )
                self._prev_agrvolc = agrvolc
                self._prev_agrvolv = agrvolv
                if agrnegc is not None:
                    self._prev_agrnegc = agrnegc
                if agrnegv is not None:
                    self._prev_agrnegv = agrnegv
                if agrsaldo is not None:
                    self._prev_agrsaldo = agrsaldo
                if d_vc > 0.0 or d_vv > 0.0:
                    self._agr_events.append((ts, d_vc, d_vv, d_nc, d_nv))
        elif self._prev_agrvolc is None and agrsaldo is not None:
            # Fallback quando apenas AGRSALDO está disponível
            if self._prev_agrsaldo is None:
                self._prev_agrsaldo = agrsaldo
            else:
                d_s = agrsaldo - self._prev_agrsaldo
                self._prev_agrsaldo = agrsaldo
                if d_s > 0.0:
                    self._agr_events.append((ts, d_s, 0.0, 0, 0))
                elif d_s < 0.0:
                    self._agr_events.append((ts, 0.0, -d_s, 0, 0))

        # Deduplicação de atualização RTD (evita contar o mesmo negócio em polls repetidos)
        is_new_trade = False
        if neg is not None and neg > 0:
            if self._last_neg is None or neg > self._last_neg:
                self._last_neg = neg
                is_new_trade = True
            elif neg < self._last_neg:
                # Reset de contador NEG na abertura do novo pregão (ex.: pregão anterior -> 1 às 09:00)
                logger.info(
                    "[PROFIT RTD] Reset de contador NEG detectado (%d -> %d)",
                    self._last_neg,
                    neg,
                )
                self._last_neg = neg
                is_new_trade = True
        elif neg == 0 and self._last_neg is not None and self._last_neg > 0:
            # Profit zerou o contador na transição para o novo pregão
            self._last_neg = 0
        else:
            sig = (self._last_ult, self._last_qul, self._last_acp, self._last_avd)
            if sig != self._last_sig and any(x for x in sig):
                self._last_sig = sig
                is_new_trade = True

        if is_new_trade:
            qty = float(qul) if (qul is not None and qul > 0.0) else 1.0
            raw_buyer = fields.get("ACP") if acp_raw else self._last_acp
            raw_seller = fields.get("AVD") if avd_raw else self._last_avd
            buyer = self.match_player(raw_buyer)
            seller = self.match_player(raw_seller)
            if not self._diagnostic_logged and (acp_raw or avd_raw):
                self._diagnostic_logged = True
                logger.info(
                    "[PROFIT RTD DIAG] Amostra bruta inicial | topic=%s | ACP=%r -> %s | AVD=%r -> %s | NEG=%s | ULT=%s",
                    self._active_topic or "-",
                    raw_buyer,
                    buyer or "NONE",
                    raw_seller,
                    seller or "NONE",
                    neg,
                    ult,
                )
            if buyer is not None:
                self._events.append((ts, buyer, +1, qty))
            if seller is not None:
                self._events.append((ts, seller, -1, qty))

        return self.build_snapshot(now_epoch=ts, status="ONLINE")

    def build_snapshot(
        self,
        now_epoch: Optional[float] = None,
        status: str = "ONLINE",
        error_message: str = "",
    ) -> RtdSnapshot:
        ts = float(time.time() if now_epoch is None else now_epoch)
        self._prune(ts)
        cutoff_15 = ts - self.window_short_sec

        saldo_15 = 0.0
        saldo_30 = 0.0
        ev_15 = 0
        ev_30 = 0
        parts: List[str] = []
        flow_source = "NONE"

        if self._events:
            flow_source = "BROKER"
            player_counts: Dict[str, List[int]] = defaultdict(lambda: [0, 0])  # [buy_hits, sell_hits]
            for ev_ts, player, sign, qty in self._events:
                signed_qty = float(sign) * float(qty)
                saldo_30 += signed_qty
                ev_30 += 1
                if sign > 0:
                    player_counts[player][0] += 1
                else:
                    player_counts[player][1] += 1
                if ev_ts >= cutoff_15:
                    saldo_15 += signed_qty
                    ev_15 += 1

            # Formato compacto e auditável: "Goldman:3B/1S,UBS:2B,BTG:1S"
            for pname in sorted(player_counts.keys()):
                b_cnt, s_cnt = player_counts[pname]
                if b_cnt and s_cnt:
                    parts.append(f"{pname}:{b_cnt}B/{s_cnt}S")
                elif b_cnt:
                    parts.append(f"{pname}:{b_cnt}B")
                elif s_cnt:
                    parts.append(f"{pname}:{s_cnt}S")
        elif self._agr_events:
            flow_source = "AGGRESSION"
            vol_c_30 = 0.0
            vol_v_30 = 0.0
            neg_c_30 = 0
            neg_v_30 = 0
            vol_c_15 = 0.0
            vol_v_15 = 0.0

            for ev_ts, d_vc, d_vv, d_nc, d_nv in self._agr_events:
                vol_c_30 += d_vc
                vol_v_30 += d_vv
                neg_c_30 += d_nc
                neg_v_30 += d_nv
                ev_30 += 1
                if ev_ts >= cutoff_15:
                    vol_c_15 += d_vc
                    vol_v_15 += d_vv
                    ev_15 += 1

            saldo_15 = vol_c_15 - vol_v_15
            saldo_30 = vol_c_30 - vol_v_30

            # Formato compacto e auditável: "AGR_C:420(tm=14.0),AGR_V:110(tm=5.5),BOOK:45x20"
            if vol_c_30 > 0.0:
                tm_c = (vol_c_30 / neg_c_30) if neg_c_30 > 0 else 0.0
                parts.append(f"AGR_C:{vol_c_30:.0f}(tm={tm_c:.1f})" if tm_c > 0.0 else f"AGR_C:{vol_c_30:.0f}")
            if vol_v_30 > 0.0:
                tm_v = (vol_v_30 / neg_v_30) if neg_v_30 > 0 else 0.0
                parts.append(f"AGR_V:{vol_v_30:.0f}(tm={tm_v:.1f})" if tm_v > 0.0 else f"AGR_V:{vol_v_30:.0f}")
            if self._last_voc is not None and self._last_vov is not None and (self._last_voc > 0.0 or self._last_vov > 0.0):
                parts.append(f"BOOK:{self._last_voc:.0f}x{self._last_vov:.0f}")

        return RtdSnapshot(
            rtd_status=status,
            rtd_inst_saldo_15s=round(saldo_15, 2),
            rtd_inst_saldo_30s=round(saldo_30, 2),
            rtd_players_ativos=",".join(parts),
            events_15s=ev_15,
            events_30s=ev_30,
            ult=self._last_ult,
            qul=self._last_qul,
            acp=self._last_acp,
            avd=self._last_avd,
            ocp=self._last_ocp,
            ovd=self._last_ovd,
            neg=self._last_neg,
            voc=self._last_voc,
            vov=self._last_vov,
            flow_source=flow_source,
            updated_at_epoch=ts,
            error_message=error_message,
            active_topic=self._active_topic,
        )


def _rtd_com_worker_loop(
    symbol: str,
    prog_id: str,
    topic_suffix: str,
    players: Tuple[str, ...],
    poll_interval_ms: int,
    window_short_sec: float,
    window_long_sec: float,
    out_queue: Any,
    stop_event: Any,
    topic_fallback_timeout_sec: float = 3.0,
    server_adapter: Optional[Any] = None,
) -> None:
    """
    Loop COM STA totalmente isolado (roda em subprocesso ou thread dedicada).
    Suporta fallback automático de tópico (`{SYMBOL}_F_0` -> `{SYMBOL}` sem sufixo)
    quando o tópico primário não retorna dados após `topic_fallback_timeout_sec`.
    Aceita `server_adapter` opcional para testes unitários determinísticos offline.
    """
    clean_symbol = sanitize_rtd_symbol(symbol)
    window = InstitutionalPlayerWindow(
        players=players,
        window_short_sec=window_short_sec,
        window_long_sec=window_long_sec,
    )

    def publish(snap: RtdSnapshot) -> None:
        try:
            # Descarta snapshots antigos para manter a fila sempre com o estado mais fresco
            while True:
                try:
                    out_queue.get_nowait()
                except Exception:
                    break
            out_queue.put_nowait(snap)
        except Exception:
            pass

    poll_sec = max(0.02, float(poll_interval_ms) / 1000.0)
    fallback_timeout = max(0.05, float(topic_fallback_timeout_sec))

    # Caminho testável com adapter injetado (permite testar fallback de tópico sem COM real)
    if server_adapter is not None:
        primary_topic = (
            f"{clean_symbol}{topic_suffix}"
            if (topic_suffix and not clean_symbol.endswith(topic_suffix))
            else clean_symbol
        )
        active_topic = primary_topic
        window._active_topic = active_topic
        fallback_attempted = (active_topic == clean_symbol)
        topic_confirmed = False
        connected_topics: Dict[int, str] = {}
        current_fields: Dict[str, Any] = {}

        def _connect_adapter_topic(topic_name: str, tid_base: int) -> Dict[int, str]:
            mapping: Dict[int, str] = {}
            for idx, attr in enumerate(RTD_ATTRIBUTES, start=tid_base):
                val = server_adapter.connect_data(idx, topic_name, attr)
                mapping[idx] = attr
                if val is not None:
                    current_fields[attr] = val
            return mapping

        try:
            if not server_adapter.start():
                publish(RtdSnapshot(rtd_status="OFFLINE", error_message="RTD adapter start retornou False"))
                return
            connected_topics = _connect_adapter_topic(active_topic, 1)
            connect_started = time.monotonic()
            if _has_useful_rtd_data(current_fields):
                topic_confirmed = True
                logger.info("[PROFIT RTD] Tópico ativo confirmado: %s", active_topic)
            publish(window.ingest_fields(current_fields))

            while not stop_event.is_set():
                updates = server_adapter.refresh_data()
                updated = False
                for tid, val in updates:
                    attr_name = connected_topics.get(int(tid))
                    if attr_name:
                        current_fields[attr_name] = val
                        updated = True

                if not topic_confirmed and _has_useful_rtd_data(current_fields):
                    topic_confirmed = True
                    logger.info("[PROFIT RTD] Tópico ativo confirmado: %s", active_topic)
                elif (
                    not topic_confirmed
                    and not fallback_attempted
                    and (time.monotonic() - connect_started) >= fallback_timeout
                ):
                    for tid in list(connected_topics.keys()):
                        server_adapter.disconnect_data(tid)
                    current_fields.clear()
                    old_topic = active_topic
                    active_topic = clean_symbol
                    window._active_topic = active_topic
                    fallback_attempted = True
                    connected_topics = _connect_adapter_topic(active_topic, 101)
                    logger.info(
                        "[PROFIT RTD] Fallback de tópico: '%s' sem dados após %.1fs -> alternado para '%s'",
                        old_topic,
                        fallback_timeout,
                        active_topic,
                    )
                    if _has_useful_rtd_data(current_fields):
                        topic_confirmed = True
                        logger.info("[PROFIT RTD] Tópico ativo confirmado após fallback: %s", active_topic)
                    updated = True

                if updated:
                    publish(window.ingest_fields(current_fields))
                else:
                    publish(window.build_snapshot(status="ONLINE"))
                stop_event.wait(poll_sec)
        except Exception as exc:
            publish(RtdSnapshot(rtd_status="OFFLINE", error_message=str(exc), active_topic=active_topic))
        finally:
            for tid in list(connected_topics.keys()):
                try:
                    server_adapter.disconnect_data(tid)
                except Exception:
                    pass
            try:
                server_adapter.terminate()
            except Exception:
                pass
        return

    try:
        import ctypes
        from ctypes.wintypes import MSG, VARIANT_BOOL
        import comtypes
        import comtypes.automation
        import comtypes.client
        from comtypes import COMMETHOD, GUID, HRESULT, dispid
    except ImportError as exc:
        publish(RtdSnapshot(rtd_status="OFFLINE", error_message=f"comtypes ausente: {exc}"))
        return

    def _load_rtd_interfaces() -> Tuple[Any, Any]:
        """
        Carrega `IRtdServer` e `IRTDUpdateEvent` da TypeLib registrada pelo Profit
        (`RTDTrading`, dual/IDispatch) com fallback manual compatível com `IDispatch`.
        """
        try:
            rtd_mod = comtypes.client.GetModule(("{EFCFBDCA-78A5-450B-8228-346C4F44D5B8}", 1, 0))
            return rtd_mod.IRtdServer, rtd_mod.IRTDUpdateEvent
        except Exception:
            pass

        class _FallbackIRTDUpdateEvent(comtypes.automation.IDispatch):
            _case_insensitive_ = True
            _iid_ = GUID("{A43788C1-D91B-11D3-8F39-00C04F3651B8}")
            _idlflags_ = ["dual", "oleautomation"]
            _methods_ = [
                COMMETHOD([dispid(10)], HRESULT, "UpdateNotify"),
                COMMETHOD(
                    [dispid(11), "propget"],
                    HRESULT,
                    "HeartbeatInterval",
                    (["out", "retval"], ctypes.POINTER(ctypes.c_int), "Value"),
                ),
                COMMETHOD(
                    [dispid(11), "propput"],
                    HRESULT,
                    "HeartbeatInterval",
                    (["in"], ctypes.c_int, "Value"),
                ),
                COMMETHOD([dispid(12)], HRESULT, "Disconnect"),
            ]

        class _FallbackIRtdServer(comtypes.automation.IDispatch):
            _case_insensitive_ = True
            _iid_ = GUID("{EC0E6191-DB51-11D3-8F3E-00C04F3651B8}")
            _idlflags_ = ["dual", "oleautomation"]
            _methods_ = [
                COMMETHOD(
                    [dispid(10)],
                    HRESULT,
                    "ServerStart",
                    (["in"], ctypes.POINTER(_FallbackIRTDUpdateEvent), "CallbackObject"),
                    (["out", "retval"], ctypes.POINTER(ctypes.c_int), "Result"),
                ),
                COMMETHOD(
                    [dispid(11)],
                    HRESULT,
                    "ConnectData",
                    (["in"], ctypes.c_int, "TopicID"),
                    (["in"], ctypes.POINTER(comtypes.automation._midlSAFEARRAY(comtypes.automation.VARIANT)), "Strings"),
                    (["in", "out"], ctypes.POINTER(VARIANT_BOOL), "GetNewValues"),
                    (["out", "retval"], ctypes.POINTER(comtypes.automation.VARIANT), "Result"),
                ),
                COMMETHOD(
                    [dispid(12)],
                    HRESULT,
                    "RefreshData",
                    (["in", "out"], ctypes.POINTER(ctypes.c_int), "TopicCount"),
                    (["out", "retval"], ctypes.POINTER(comtypes.automation._midlSAFEARRAY(comtypes.automation.VARIANT)), "Result"),
                ),
                COMMETHOD([dispid(13)], HRESULT, "DisconnectData", (["in"], ctypes.c_int, "TopicID")),
                COMMETHOD(
                    [dispid(14)],
                    HRESULT,
                    "Heartbeat",
                    (["out", "retval"], ctypes.POINTER(ctypes.c_int), "Result"),
                ),
                COMMETHOD([dispid(15)], HRESULT, "ServerTerminate"),
            ]

        return _FallbackIRtdServer, _FallbackIRTDUpdateEvent

    def _pump_sta_messages(max_messages: int = 64) -> None:
        """Processa mensagens STA pendentes para receber `UpdateNotify`/`Disconnect` sem travar."""
        try:
            user32 = ctypes.windll.user32
            msg = MSG()
            for _ in range(max_messages):
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    break
        except Exception:
            pass

    com_initialized = False
    server = None
    server_started = False
    connected_topics: Dict[int, str] = {}

    def _connect_com_topic(srv: Any, topic_name: str, tid_base: int, target_fields: Dict[str, Any]) -> Dict[int, str]:
        mapping: Dict[int, str] = {}
        for tid, attr in enumerate(RTD_ATTRIBUTES, start=tid_base):
            try:
                res = srv.ConnectData(tid, [topic_name, attr], VARIANT_BOOL(-1))
                val = res[1] if (isinstance(res, (tuple, list)) and len(res) == 2) else res
                mapping[tid] = attr
                if val is not None:
                    target_fields[attr] = val
            except Exception as exc:
                logger.debug("RTD ConnectData(%s, %s) falhou: %s", topic_name, attr, exc)
        return mapping

    try:
        comtypes.CoInitialize()
        com_initialized = True

        IRtdServer, IRTDUpdateEvent = _load_rtd_interfaces()

        class _UpdateCallback(comtypes.COMObject):
            _com_interfaces_ = [IRTDUpdateEvent]

            def __init__(self) -> None:
                super().__init__()
                self._interval = 1000
                self.notified = False
                self.disconnected = False

            def IRTDUpdateEvent_UpdateNotify(self) -> int:
                self.notified = True
                return 0

            def IRTDUpdateEvent__get_HeartbeatInterval(self) -> int:
                return self._interval

            def IRTDUpdateEvent__set_HeartbeatInterval(self, val: int) -> int:
                self._interval = int(val)
                return 0

            def IRTDUpdateEvent_Disconnect(self) -> int:
                self.disconnected = True
                return 0

        primary_topic = (
            f"{clean_symbol}{topic_suffix}"
            if (topic_suffix and not clean_symbol.endswith(topic_suffix))
            else clean_symbol
        )
        active_topic = primary_topic
        window._active_topic = active_topic
        fallback_attempted = (active_topic == clean_symbol)
        topic_confirmed = False

        server = comtypes.client.CreateObject(prog_id, interface=IRtdServer)
        cb = _UpdateCallback()
        cb_ptr = cb.QueryInterface(IRTDUpdateEvent)

        start_res = server.ServerStart(cb_ptr)
        if start_res <= 0:
            publish(
                RtdSnapshot(
                    rtd_status="OFFLINE",
                    error_message=f"ServerStart retornou {start_res} (verifique se RTD está ativo no Profit)",
                )
            )
            return
        server_started = True

        current_fields: Dict[str, Any] = {}
        connected_topics = _connect_com_topic(server, active_topic, 1, current_fields)
        connect_started = time.monotonic()

        if not connected_topics:
            publish(RtdSnapshot(rtd_status="OFFLINE", error_message="Nenhum tópico RTD conectado"))
            return

        if _has_useful_rtd_data(current_fields):
            topic_confirmed = True
            logger.info("[PROFIT RTD] Tópico ativo confirmado: %s", active_topic)

        last_hb = time.monotonic()
        publish(window.ingest_fields(current_fields))

        while not stop_event.is_set():
            try:
                _pump_sta_messages()
                refresh_res = server.RefreshData(0)
                if isinstance(refresh_res, (tuple, list)) and len(refresh_res) == 2:
                    topic_count_val, data = refresh_res
                else:
                    topic_count_val, data = 0, None
                updated = False
                if data is not None and topic_count_val and int(topic_count_val) > 0:
                    # RefreshData retorna matriz 2 x N: linha 0 = TopicIDs, linha 1 = Valores
                    try:
                        ids_row, vals_row = data[0], data[1]
                        if not isinstance(ids_row, (tuple, list)):
                            ids_row = (ids_row,)
                        if not isinstance(vals_row, (tuple, list)):
                            vals_row = (vals_row,)
                        for tid, val in zip(ids_row, vals_row):
                            attr_name = connected_topics.get(int(tid))
                            if attr_name:
                                current_fields[attr_name] = val
                                updated = True
                    except Exception:
                        pass

                now_mono = time.monotonic()
                if not topic_confirmed and _has_useful_rtd_data(current_fields):
                    topic_confirmed = True
                    logger.info("[PROFIT RTD] Tópico ativo confirmado: %s", active_topic)
                elif (
                    not topic_confirmed
                    and not fallback_attempted
                    and (now_mono - connect_started) >= fallback_timeout
                ):
                    for tid in list(connected_topics.keys()):
                        try:
                            server.DisconnectData(tid)
                        except Exception:
                            pass
                    current_fields.clear()
                    old_topic = active_topic
                    active_topic = clean_symbol
                    window._active_topic = active_topic
                    fallback_attempted = True
                    connected_topics = _connect_com_topic(server, active_topic, 101, current_fields)
                    logger.info(
                        "[PROFIT RTD] Fallback de tópico: '%s' sem dados após %.1fs -> alternado para '%s'",
                        old_topic,
                        fallback_timeout,
                        active_topic,
                    )
                    if _has_useful_rtd_data(current_fields):
                        topic_confirmed = True
                        logger.info("[PROFIT RTD] Tópico ativo confirmado após fallback: %s", active_topic)
                    updated = True

                if now_mono - last_hb >= 5.0:
                    last_hb = now_mono
                    hb = server.Heartbeat()
                    if hb <= 0 or cb.disconnected:
                        publish(RtdSnapshot(rtd_status="OFFLINE", error_message="Profit RTD Heartbeat falhou", active_topic=active_topic))
                        break

                if updated:
                    publish(window.ingest_fields(current_fields))
                else:
                    publish(window.build_snapshot(status="ONLINE"))
            except Exception as exc:
                publish(RtdSnapshot(rtd_status="OFFLINE", error_message=f"Erro RTD RefreshData: {exc}", active_topic=active_topic))
                break

            stop_event.wait(poll_sec)
    except Exception as exc:
        publish(RtdSnapshot(rtd_status="OFFLINE", error_message=f"Profit RTD indisponível: {exc}"))
    finally:
        if server is not None:
            for tid in list(connected_topics.keys()):
                try:
                    server.DisconnectData(tid)
                except Exception:
                    pass
            if server_started:
                try:
                    server.ServerTerminate()
                except Exception:
                    pass
        if com_initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


class ProfitRtdCollector:
    """
    Fachada isolada do coletor Profit RTD (Modo Sombra Fase 1).

    Garante:
      - `get_snapshot()` nunca bloqueia o loop MT5 (< 0.01ms em memória).
      - Se `enabled=False`, Profit fechado, COM indisponível ou stale > `stale_timeout_sec`,
        retorna `RtdSnapshot(rtd_status="OFFLINE")`.
    """

    def __init__(
        self,
        symbol: str,
        *,
        enabled: bool = False,
        prog_id: str = "RTDTrading.RtdServer",
        topic_suffix: str = "_F_0",
        players: Sequence[str] = DEFAULT_RTD_PLAYERS,
        poll_interval_ms: int = 200,
        window_short_sec: float = 15.0,
        window_long_sec: float = 30.0,
        use_subprocess: bool = True,
        stale_timeout_sec: float = 6.0,
        topic_fallback_timeout_sec: float = 3.0,
    ):
        self.symbol = sanitize_rtd_symbol(symbol)
        self.enabled = bool(enabled)
        self.prog_id = prog_id
        self.topic_suffix = topic_suffix
        self.players = tuple(players)
        self.poll_interval_ms = max(50, int(poll_interval_ms))
        self.window_short_sec = float(window_short_sec)
        self.window_long_sec = float(window_long_sec)
        self.use_subprocess = bool(use_subprocess)
        self.stale_timeout_sec = max(2.0, float(stale_timeout_sec))
        self.topic_fallback_timeout_sec = max(0.05, float(topic_fallback_timeout_sec))

        self._latest_snapshot: RtdSnapshot = RtdSnapshot(rtd_status="OFFLINE")
        self._running = False
        self._stop_event: Any = None
        self._out_queue: Any = None
        self._worker: Any = None
        self._drain_thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        """Inicia o coletor isolado em background. Retorna False se desabilitado ou indisponível."""
        if not self.enabled or self._running:
            return False

        self._running = True
        try:
            if self.use_subprocess:
                ctx = mp.get_context("spawn")
                self._stop_event = ctx.Event()
                self._out_queue = ctx.Queue(maxsize=4)
                self._worker = ctx.Process(
                    target=_rtd_com_worker_loop,
                    args=(
                        self.symbol,
                        self.prog_id,
                        self.topic_suffix,
                        self.players,
                        self.poll_interval_ms,
                        self.window_short_sec,
                        self.window_long_sec,
                        self._out_queue,
                        self._stop_event,
                        self.topic_fallback_timeout_sec,
                    ),
                    name="ProfitRtdShadowWorker",
                    daemon=True,
                )
            else:
                self._stop_event = threading.Event()
                self._out_queue = queue.Queue(maxsize=4)
                self._worker = threading.Thread(
                    target=_rtd_com_worker_loop,
                    args=(
                        self.symbol,
                        self.prog_id,
                        self.topic_suffix,
                        self.players,
                        self.poll_interval_ms,
                        self.window_short_sec,
                        self.window_long_sec,
                        self._out_queue,
                        self._stop_event,
                        self.topic_fallback_timeout_sec,
                    ),
                    name="ProfitRtdShadowThread",
                    daemon=True,
                )

            self._worker.start()
            self._drain_thread = threading.Thread(
                target=self._drain_loop,
                name="ProfitRtdCacheUpdater",
                daemon=True,
            )
            self._drain_thread.start()
            return True
        except Exception as exc:
            self._running = False
            self._latest_snapshot = RtdSnapshot(rtd_status="OFFLINE", error_message=str(exc))
            return False

    def _drain_loop(self) -> None:
        while self._running:
            try:
                snap = self._out_queue.get(timeout=0.5)
                if isinstance(snap, RtdSnapshot):
                    self._latest_snapshot = snap
            except Exception:
                # Verifica se o processo/thread morreu -> marca OFFLINE
                if self._worker is not None and not self._worker.is_alive():
                    cur = self._latest_snapshot
                    if cur.rtd_status == "ONLINE":
                        self._latest_snapshot = RtdSnapshot(
                            rtd_status="OFFLINE",
                            error_message=cur.error_message or "Worker RTD encerrado",
                        )
                    return

    def get_snapshot(self, now_epoch: Optional[float] = None) -> RtdSnapshot:
        """Leitura não-bloqueante O(1) em RAM. Nunca espera pelo Profit."""
        if not self.enabled:
            return RtdSnapshot(rtd_status="OFFLINE")
        snap = self._latest_snapshot
        if snap.rtd_status != "ONLINE":
            return snap
        now_t = float(time.time() if now_epoch is None else now_epoch)
        if snap.updated_at_epoch > 0.0 and (now_t - snap.updated_at_epoch) > self.stale_timeout_sec:
            return RtdSnapshot(
                rtd_status="OFFLINE",
                error_message="Snapshot RTD expirado (stale)",
            )
        return snap

    def stop(self) -> None:
        self._running = False
        if self._stop_event is not None:
            try:
                self._stop_event.set()
            except Exception:
                pass
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=2.0)
            if self.use_subprocess and self._worker.is_alive():
                try:
                    self._worker.terminate()
                except Exception:
                    pass
        if self._drain_thread is not None and self._drain_thread.is_alive():
            self._drain_thread.join(timeout=1.5)
        self._latest_snapshot = RtdSnapshot(rtd_status="OFFLINE")
