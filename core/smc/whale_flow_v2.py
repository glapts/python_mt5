"""
core/smc/whale_flow_v2.py
===============================================================================
Motor desacoplado Whale Flow v2 (custo R$ 0, pronto para ProfitDLL).

Preserva integralmente `whale_ny_monitor.py` como fallback (nenhuma edição lá)
e corrige os vazamentos de assertividade identificados na auditoria:
  1. Preserva corretora compradora E vendedora (detecta agressor e absorvedor
     passivo quando os dados vêm da aba 'Negócios', CSV ou ProfitDLL).
  2. Corrige o reset prematuro em 400 cts via janela de atualização incremental
     (evita fatiar uma varredura de 1.200 cts em três alertas de 400 cts) e não
     descarta negócios atômicos < 20 cts antes de reagrupar por corretora.
  3. Calcula ancoragem de entrada por reteste (POC quando concentra >= 35% do
     bloco, senão VWAP), arredondada para o tick do WIN (5 pts).
  4. Substitui `choch_confirmed=True` / `delta_inverting=True` fixos por
     rastreamento real de candles 1m/2m/5m e Delta acumulado (alimentado por
     ticks de CSV/DLL ou pelas tags acumuladas do DDE: AGRVOLC/AGRVOLV/AGRSALDO).
  5. Aplica máquina de estados (ARMED -> TRIGGERED / INVALIDATED / EXPIRED)
     para separar absorção/defesa de rompimento real da zona.
  6. Respeita `allowed_direction` e `basket_regime` de `data/runtime_state.json`,
     não congela `wdo_change_pct` em 0.25, aplica Premium & Discount (50%),
     corrige hierarquia de `TIER_3_DMA`/`OUTROS` e aplica reforço `TIER_1_US`
     em `NY_CASH_OPEN` (11:33:01–12:30:00).
  7. Expõe contrato único `NormalizedTapeTrade` + adaptador `from_mt5_tick`
     para acoplar `feeds/mt5_provider.py` diretamente sem reescrever regras.
===============================================================================
"""

from __future__ import annotations

import copy
import csv
import json
import os
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

from core.contract import TZ_BRASILIA, round_to_tick
from whale_ny_monitor import (
    NYCashOpenManager,
    TIER_1_US_KEYWORDS,
    TIER_2_GLOBAL_KEYWORDS,
    TIER_3_DMA_KEYWORDS,
    classify_magnitude,
    sanitize_price,
    sanitize_quantity,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# No WIN, Genial opera fortemente como DMA/varejo/institucional e não deve cair em OUTROS
TIER_3_DMA_V2_KEYWORDS = frozenset(set(TIER_3_DMA_KEYWORDS) | {"GENIAL"})
EMPTY_BROKER_TOKENS = frozenset({"", "-", "--", "N/D", "ND", "NONE", "NULL", "0", "DESCONHECIDO"})

# Códigos DDE leves validados em profitchart|cot (reutilizados no pregão inteiro)
WHALE_V2_DDE_WIN_TAGS: Tuple[str, ...] = (
    "ULT",
    "MED",
    "OCP",
    "OVD",
    "VOC",
    "VOV",
    "NEG",
    "AGRVOLC",
    "AGRVOLV",
    "AGRSALDO",
    "AGRNEGC",
    "AGRNEGV",
)


def normalize_timestamp(ts: datetime) -> datetime:
    """Padroniza datetimes para horário local naive de Brasília."""
    if ts.tzinfo is not None:
        return ts.astimezone(TZ_BRASILIA).replace(tzinfo=None)
    return ts


def clean_broker_name(raw: Optional[str]) -> str:
    """Normaliza nome da corretora; retorna string vazia quando ausente ('-')."""
    if not raw:
        return ""
    cleaned = re.sub(r"\s+", " ", str(raw).strip())
    if cleaned.upper() in EMPTY_BROKER_TOKENS:
        return ""
    return cleaned


def classify_broker_v2(
    broker_name: Optional[str],
    extra_tier3: Sequence[str] = (),
) -> Tuple[str, float]:
    """
    Classifica a corretora conforme taxonomia B3 refinada da v2.
    Retorna (tier, peso): TIER_1_US | TIER_2_GLOBAL | TIER_3_DMA | OUTROS.
    """
    cleaned = clean_broker_name(broker_name)
    if not cleaned:
        return "OUTROS", 0.0
    b = cleaned.upper()
    b_norm = re.sub(r"[.\-_]", " ", b)
    b_norm = re.sub(r"\s+", " ", b_norm).strip()

    for kw in TIER_1_US_KEYWORDS:
        if kw in b_norm or kw in b:
            return "TIER_1_US", 1.00

    for kw in TIER_2_GLOBAL_KEYWORDS:
        if kw in b_norm or kw in b:
            return "TIER_2_GLOBAL", 0.90

    tier3_set = TIER_3_DMA_V2_KEYWORDS if not extra_tier3 else (TIER_3_DMA_V2_KEYWORDS | {k.upper() for k in extra_tier3})
    for kw in tier3_set:
        if kw in b_norm or kw in b:
            return "TIER_3_DMA", 0.60

    return "OUTROS", 0.30


# ---------------------------------------------------------------------------
# 1. CONTRATOS DE DADOS (AGNÓSTICOS A CSV / CLIPBOARD / DDE / PROFITDLL)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class NormalizedTapeTrade:
    """Negócio individual ou consolidado (Ordem Original) normalizado."""
    timestamp: datetime
    price: float
    quantity: int
    aggressor: str           # "BUY" | "SELL" | "DIRECT" | "AUCTION" | "RLP" | "UNDEFINED"
    buyer_broker: str = ""
    seller_broker: str = ""
    trade_type: str = "BOOK" # "BOOK" | "DIRECT" | "AUCTION" | "RLP" | "OTHER"
    trade_id: str = ""
    is_direct_mark: bool = False

    @property
    def aggressor_broker(self) -> str:
        if self.aggressor == "BUY":
            return self.buyer_broker
        if self.aggressor == "SELL":
            return self.seller_broker
        return ""

    @property
    def passive_broker(self) -> str:
        if self.aggressor == "BUY":
            return self.seller_broker
        if self.aggressor == "SELL":
            return self.buyer_broker
        return ""

    @property
    def passive_side(self) -> str:
        if self.aggressor == "BUY":
            return "SELL"
        if self.aggressor == "SELL":
            return "BUY"
        return "UNDEFINED"

    @property
    def has_both_brokers(self) -> bool:
        return bool(self.buyer_broker and self.seller_broker)


def from_mt5_tick(tick: Any) -> NormalizedTapeTrade:
    """
    Adaptador direto de `feeds.mt5_provider.MT5Tick` (ou `core.models.Trade`)
    para `NormalizedTapeTrade`.
    Nota: a API nativa do MetaTrader 5 na B3 não expõe corretora compradora/vendedora,
    portanto `buyer_broker` e `seller_broker` permanecem vazios quando ausentes no tick.
    """
    raw_aggr_obj = getattr(tick, "aggressor", None)
    if raw_aggr_obj is not None:
        raw_aggr = str(getattr(raw_aggr_obj, "value", raw_aggr_obj)).upper()
    else:
        flags = int(getattr(tick, "flags", 0) or 0)
        is_buy = bool(flags & 0x20)
        is_sell = bool(flags & 0x40)
        raw_aggr = "BUY" if (is_buy and not is_sell) else ("SELL" if (is_sell and not is_buy) else "UNDEFINED")

    aggr = raw_aggr if raw_aggr in ("BUY", "SELL") else "UNDEFINED"
    t_type = "BOOK" if aggr in ("BUY", "SELL") else "OTHER"

    price_val = getattr(tick, "last", None)
    if price_val is None or float(price_val) <= 0.0:
        price_val = getattr(tick, "price", 0.0)
    qty_val = getattr(tick, "volume", None)
    if qty_val is None:
        qty_val = getattr(tick, "quantity", 0)
    trade_id = getattr(tick, "trade_id", None) or getattr(tick, "time_msc", "") or ""

    return NormalizedTapeTrade(
        timestamp=normalize_timestamp(tick.timestamp),
        price=float(price_val),
        quantity=int(round(float(qty_val))),
        aggressor=aggr,
        buyer_broker=clean_broker_name(getattr(tick, "buyer_broker", None) or getattr(tick, "broker_buyer", None)),
        seller_broker=clean_broker_name(getattr(tick, "seller_broker", None) or getattr(tick, "broker_seller", None)),
        trade_type=t_type,
        trade_id=str(trade_id),
    )


@dataclass
class SMCZoneV2:
    zone_id: str
    zone_type: str  # "SUPPLY_RESISTENCIA" | "DEMAND_SUPORTE"
    top: float
    bottom: float
    ce_50: float
    inversion_level: Optional[float] = None
    setup_name: str = ""
    stop_pts: float = 250.0
    alvo_pts: float = 400.0
    notes: str = ""


class SMCZoneRepository:
    """Carrega zonas estruturais e `inversion_level` de `data/niveis_60m.json`."""

    def __init__(
        self,
        json_path: Optional[str] = "data/niveis_60m.json",
        include_inactive: bool = False,
        zones: Optional[Sequence[SMCZoneV2]] = None,
        dealing_range_eq: Optional[float] = None,
    ):
        if json_path is None:
            self.json_path: Optional[str] = None
        else:
            self.json_path = json_path if os.path.isabs(json_path) else os.path.abspath(os.path.join(BASE_DIR, json_path))
        self.include_inactive = include_inactive
        self.zones: List[SMCZoneV2] = list(zones) if zones is not None else []
        self.dealing_range_topo: Optional[float] = None
        self.dealing_range_fundo: Optional[float] = None
        self.dealing_range_eq: Optional[float] = dealing_range_eq
        self.reference_date: str = ""
        self.asset: str = ""
        if zones is None and self.json_path:
            self.reload()

    def reload(self) -> int:
        if not self.json_path or not os.path.exists(self.json_path):
            return len(self.zones)
        with open(self.json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        dr = data.get("dealing_range", {})
        if "topo_estrutural" in dr:
            self.dealing_range_topo = float(dr["topo_estrutural"])
        if "fundo_estrutural" in dr:
            self.dealing_range_fundo = float(dr["fundo_estrutural"])
        if "equilibrium_50" in dr:
            self.dealing_range_eq = float(dr["equilibrium_50"])
        self.reference_date = str(data.get("data_referencia", ""))
        self.asset = str(data.get("ativo", ""))

        parsed: List[SMCZoneV2] = []
        for z in data.get("zonas_fvg", []):
            status = str(z.get("status", "UNMITIGATED")).upper()
            if not self.include_inactive and status in ("EXHAUSTED", "INVALIDATED", "STANDBY_DEEP_PULLBACK"):
                continue
            top_p = float(z.get("top", 0.0))
            bot_p = float(z.get("bottom", 0.0))
            if top_p <= 0 or bot_p <= 0:
                continue
            hi, lo = max(top_p, bot_p), min(top_p, bot_p)
            ce_p = float(z.get("ce_50", (hi + lo) / 2.0))
            inv_raw = z.get("inversion_level")
            inv_lvl = float(inv_raw) if inv_raw not in (None, "") else None
            setup = str(z.get("setup_primario", ""))
            tipo = str(z.get("tipo_original", ""))
            setup_u, tipo_u = setup.upper(), tipo.upper()

            if "BUY" in setup_u:
                z_type = "DEMAND_SUPORTE"
            elif "SELL" in setup_u:
                z_type = "SUPPLY_RESISTENCIA"
            elif tipo_u in ("BULLISH", "SWEEP_SSL"):
                z_type = "DEMAND_SUPORTE"
            elif tipo_u in ("BEARISH", "BREAKER", "SWEEP_BSL"):
                z_type = "SUPPLY_RESISTENCIA"
            elif self.dealing_range_eq is not None and ce_p >= self.dealing_range_eq:
                z_type = "SUPPLY_RESISTENCIA"
            else:
                z_type = "DEMAND_SUPORTE"

            parsed.append(
                SMCZoneV2(
                    zone_id=str(z.get("id", f"ZONA_{int(ce_p)}")),
                    zone_type=z_type,
                    top=hi,
                    bottom=lo,
                    ce_50=ce_p,
                    inversion_level=inv_lvl,
                    setup_name=setup,
                    stop_pts=float(z.get("stop_sugerido_pts", 250.0)),
                    alvo_pts=float(z.get("alvo_sugerido_pts", 400.0)),
                    notes=str(z.get("notes", "")),
                )
            )
        self.zones = parsed
        return len(self.zones)

    def find_nearest(self, price: float, threshold_pts: float = 100.0) -> Optional[Tuple[SMCZoneV2, float, str]]:
        best: Optional[Tuple[SMCZoneV2, float, str]] = None
        best_dist = float("inf")
        for z in self.zones:
            if z.bottom <= price <= z.top:
                ce_dist = abs(price - z.ce_50)
                if best is None or best[1] > 0.0 or ce_dist < abs(price - best[0].ce_50):
                    best = (z, 0.0, "DENTRO")
                    best_dist = 0.0
                continue
            dist = min(abs(price - z.top), abs(price - z.bottom))
            if dist <= threshold_pts and dist < best_dist:
                best_dist = dist
                rel = "BORDA_SUPERIOR" if price > z.top else "BORDA_INFERIOR"
                best = (z, dist, rel)
        return best


@dataclass
class CrossMarketContext:
    """
    Contexto cross-market sem valores falsos congelados.
    Campos `None` indicam fonte indisponível e NÃO somam pontos indevidos.
    """
    wsp_change_pct: Optional[float] = None
    wdo_change_pct: Optional[float] = None
    di1f29_change_bps: Optional[float] = None
    blue_chips_alignment: str = "UNKNOWN"  # "BULLISH" | "BEARISH" | "NEUTRAL" | "UNKNOWN"
    allowed_direction: str = "BOTH"        # "BOTH" | "LONG_ONLY" | "SHORT_ONLY" | "NONE"
    trading_enabled: bool = True
    active_vetos: Tuple[str, ...] = ()
    daily_stops_count: int = 0
    max_daily_stops: int = 2
    circuit_breaker_active: bool = False
    runtime_stale: bool = False
    source_summary: str = "NEUTRO"
    timestamp: Optional[datetime] = None

    def direction_allowed(self, direction: str) -> Tuple[bool, str]:
        ad = (self.allowed_direction or "BOTH").upper()
        if ad == "NONE":
            return False, "Orquestrador definiu allowed_direction=NONE"
        if ad == "SHORT_ONLY" and direction == "LONG":
            veto = self.active_vetos[0] if self.active_vetos else "allowed_direction=SHORT_ONLY"
            return False, veto
        if ad == "LONG_ONLY" and direction == "SHORT":
            veto = self.active_vetos[0] if self.active_vetos else "allowed_direction=LONG_ONLY"
            return False, veto
        return True, "OK"

    def evaluate_alignment(self, direction: str) -> Tuple[int, int, int, str]:
        """
        Retorna (score_0_a_20, alinhados, disponiveis, descricao).
        Só contabiliza fatores com leitura real (não-None).
        """
        aligned = 0
        available = 0
        details: List[str] = []

        if self.wsp_change_pct is not None:
            available += 1
            if (direction == "SHORT" and self.wsp_change_pct < 0) or (direction == "LONG" and self.wsp_change_pct > 0):
                aligned += 1
                details.append(f"WSP {self.wsp_change_pct:+.2f}%")

        if self.wdo_change_pct is not None:
            available += 1
            if (direction == "SHORT" and self.wdo_change_pct > 0) or (direction == "LONG" and self.wdo_change_pct < 0):
                aligned += 1
                details.append(f"WDO {self.wdo_change_pct:+.2f}%")

        if self.di1f29_change_bps is not None:
            available += 1
            if (direction == "SHORT" and self.di1f29_change_bps > 0) or (direction == "LONG" and self.di1f29_change_bps < 0):
                aligned += 1
                details.append(f"DI1F29 {self.di1f29_change_bps:+.2f}")

        if self.blue_chips_alignment in ("BULLISH", "BEARISH"):
            available += 1
            if (direction == "SHORT" and self.blue_chips_alignment == "BEARISH") or (
                direction == "LONG" and self.blue_chips_alignment == "BULLISH"
            ):
                aligned += 1
                details.append(f"BlueChips {self.blue_chips_alignment}")

        if available == 0:
            return 0, 0, 0, "Macro sem telemetria ao vivo (0/0)"
        if aligned >= 3:
            return 20, aligned, available, f"Macro Alinhado ({aligned}/{available}): {', '.join(details)}"
        if aligned == 2:
            return 10, aligned, available, f"Macro Parcial ({aligned}/{available}): {', '.join(details)}"
        return 0, aligned, available, f"Macro Divergente ({aligned}/{available})"

    @classmethod
    def from_runtime_json(
        cls,
        state_path: str,
        dde_overrides: Optional[Dict[str, Optional[float]]] = None,
        now: Optional[datetime] = None,
    ) -> "CrossMarketContext":
        """
        Carrega `data/runtime_state.json` (lendo `allowed_direction` e `basket_regime`
        reais) e sobrepõe percentuais vivos do DDE (`wsp`, `wdo`, `di1f29`, `blue_chips`).
        """
        ctx = cls()
        sources: List[str] = []
        ref_now = normalize_timestamp(now or datetime.now())

        if state_path and os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    st = json.load(f)
                ts_raw = st.get("timestamp")
                ttl = float(st.get("ttl_seconds", 120.0))
                if ts_raw:
                    st_dt = normalize_timestamp(datetime.fromisoformat(ts_raw))
                    ctx.timestamp = st_dt
                    ctx.runtime_stale = (st_dt.date() < ref_now.date()) or ((ref_now - st_dt).total_seconds() > max(ttl, 300.0))

                if not ctx.runtime_stale:
                    macro = st.get("macro_regime", {})
                    sp_bias = str(macro.get("sp500_bias", "")).upper()
                    if sp_bias == "BEARISH":
                        ctx.wsp_change_pct = -0.50
                    elif sp_bias == "BULLISH":
                        ctx.wsp_change_pct = 0.50

                    di_bias = str(macro.get("di_curve_bias", "")).upper()
                    if di_bias == "STRESSED":
                        ctx.di1f29_change_bps = 3.0
                    elif di_bias == "RELIEVING":
                        ctx.di1f29_change_bps = -3.0

                    # Lê o basket_regime real em vez de copiar cegamente o S&P 500
                    basket = st.get("basket_regime", {})
                    vp = str(basket.get("vale3_petr4_status", "")).upper()
                    if vp in ("POSITIVE", "BULLISH"):
                        ctx.blue_chips_alignment = "BULLISH"
                    elif vp in ("NEGATIVE", "BEARISH"):
                        ctx.blue_chips_alignment = "BEARISH"
                    elif vp:
                        ctx.blue_chips_alignment = "NEUTRAL"

                    ctx.allowed_direction = str(st.get("allowed_direction", "BOTH")).upper()
                    ctx.trading_enabled = bool(st.get("trading_enabled", True))
                    ctx.active_vetos = tuple(str(v) for v in st.get("active_vetos", []))

                cb = st.get("circuit_breaker", {})
                ctx.daily_stops_count = int(cb.get("daily_stops_count", 0))
                ctx.max_daily_stops = int(cb.get("max_daily_stops", 2))
                ctx.circuit_breaker_active = bool(
                    cb.get("lockout_active", False) or ctx.daily_stops_count >= ctx.max_daily_stops
                )
                sources.append("runtime_state" + ("(stale)" if ctx.runtime_stale else ""))
            except Exception:
                pass

        if dde_overrides:
            if dde_overrides.get("wsp") is not None:
                ctx.wsp_change_pct = float(dde_overrides["wsp"])
            if dde_overrides.get("wdo") is not None:
                ctx.wdo_change_pct = float(dde_overrides["wdo"])
            if dde_overrides.get("di1f29") is not None:
                ctx.di1f29_change_bps = float(dde_overrides["di1f29"])
            bc_vals = [dde_overrides.get(k) for k in ("petr4", "vale3", "itub4") if dde_overrides.get(k) is not None]
            if len(bc_vals) >= 2:
                pos = sum(1 for v in bc_vals if v > 0.05)
                neg = sum(1 for v in bc_vals if v < -0.05)
                if pos >= 2 and pos > neg:
                    ctx.blue_chips_alignment = "BULLISH"
                elif neg >= 2 and neg > pos:
                    ctx.blue_chips_alignment = "BEARISH"
                else:
                    ctx.blue_chips_alignment = "NEUTRAL"
            if any(v is not None for v in dde_overrides.values()):
                sources.append("DDE_live")

        ctx.source_summary = "+".join(sources) if sources else "NEUTRO"
        return ctx


# ---------------------------------------------------------------------------
# 2. PARSER RESILIENTE DE TIMES & TRADES (NEGÓCIOS E ORDEM ORIGINAL)
# ---------------------------------------------------------------------------
def _detect_delimiter(sample_lines: Sequence[str]) -> str:
    joined = "\n".join(sample_lines[:10])
    for cand in ("\t", ";", ","):
        if joined.count(cand) >= max(1, len(sample_lines[:5])):
            return cand
    return "\t" if "\t" in joined else (";" if ";" in joined else ",")


def _normalize_header_token(token: str) -> str:
    t = token.strip().lower().lstrip("\ufeff")
    repl = (("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"), ("é", "e"), ("ê", "e"), ("í", "i"), ("ó", "o"), ("ô", "o"), ("õ", "o"), ("ú", "u"), ("ç", "c"))
    for src, dst in repl:
        t = t.replace(src, dst)
    return t


def detect_tt_column_map(row: Sequence[str]) -> Optional[Dict[str, int]]:
    """Detecta cabeçalho de exportação Times & Trades do Profit Pro."""
    norm = [_normalize_header_token(c) for c in row]
    hits = sum(
        1
        for c in norm
        if any(k in c for k in ("compradora", "vendedora", "agressor", "quantidade", "qtd", "valor", "preco", "data", "hora"))
    )
    if hits < 3:
        return None
    col_map: Dict[str, int] = {}
    for i, c in enumerate(norm):
        if "data" in c and "hora" in c and "datetime" not in col_map:
            col_map["datetime"] = i
        elif c == "data" or (c.startswith("data") and "data" not in col_map):
            col_map["data"] = i
        elif "hora" in c and "hora" not in col_map:
            col_map["hora"] = i
        elif ("comprador" in c or c in ("compra", "buyer", "buy_agent", "agente compra")) and "agress" not in c:
            col_map["buyer"] = i
        elif ("vendedor" in c or c in ("venda", "seller", "sell_agent", "agente venda")) and "agress" not in c:
            col_map["seller"] = i
        elif any(k in c for k in ("valor", "preco", "price", "ultimo")) and "price" not in col_map:
            col_map["price"] = i
        elif any(k in c for k in ("quantidade", "qtde", "qtd", "lote", "qty")) and "qty" not in col_map:
            col_map["qty"] = i
        elif any(k in c for k in ("agressor", "agressao", "lado", "side")) and "aggressor" not in col_map:
            col_map["aggressor"] = i
        elif any(k in c for k in ("tipo", "condicao", "estado", "trade_type", "origem")) and "trade_type" not in col_map:
            col_map["trade_type"] = i
        elif any(k in c for k in ("numero", "num", "trade_id", "id")) and "trade_id" not in col_map:
            col_map["trade_id"] = i
    if "price" in col_map or "qty" in col_map or "aggressor" in col_map:
        return col_map
    return None


def _parse_dt_fields(date_str: str, time_str: str = "", ref_date: Optional[datetime] = None) -> Optional[datetime]:
    d_s = (date_str or "").strip()
    t_s = (time_str or "").strip()
    if " " in d_s and not t_s:
        parts = d_s.split(" ", 1)
        d_s, t_s = parts[0].strip(), parts[1].strip()
    elif ":" in d_s and "/" not in d_s and "-" not in d_s and not t_s:
        d_s, t_s = "", d_s

    ref = normalize_timestamp(ref_date or datetime.now())
    year, month, day = ref.year, ref.month, ref.day
    if d_s:
        dp = re.split(r"[/.-]", d_s)
        if len(dp) != 3 or not all(p.isdigit() for p in dp):
            return None
        if len(dp[0]) == 4:
            year, month, day = int(dp[0]), int(dp[1]), int(dp[2])
        else:
            day, month, year = int(dp[0]), int(dp[1]), int(dp[2])
            if year < 100:
                year += 2000

    if not t_s or ":" not in t_s:
        return None
    tp = t_s.split(":")
    if len(tp) < 2:
        return None
    try:
        hour = int(tp[0])
        minute = int(tp[1])
        sec_raw = tp[2] if len(tp) > 2 else "0"
        if "." in sec_raw or "," in sec_raw:
            sep = "." if "." in sec_raw else ","
            sec_s, frac_s = sec_raw.split(sep, 1)
            sec = int(sec_s)
            micro = int((re.sub(r"\D", "", frac_s) + "000000")[:6])
        else:
            sec = int(re.sub(r"\D", "", sec_raw) or "0")
            micro = 0
        return datetime(year, month, day, hour, minute, sec, micro)
    except ValueError:
        return None


def _classify_aggressor_and_type(aggr_raw: str, type_raw: str, buyer: str, seller: str) -> Tuple[str, str]:
    combined = f"{_normalize_header_token(aggr_raw)} {_normalize_header_token(type_raw)}".strip()
    if "rlp" in combined:
        return "RLP", "RLP"
    if "leilao" in combined or "auction" in combined:
        return "AUCTION", "AUCTION"
    if "direto" in combined or "direct" in combined or "cross" in combined:
        return "DIRECT", "DIRECT"

    ag = _normalize_header_token(aggr_raw)
    if "compr" in ag or ag in ("c", "b", "buy", "buyer", "agressor comprador"):
        return "BUY", "BOOK"
    if "vend" in ag or ag in ("v", "s", "sell", "seller", "agressor vendedor"):
        return "SELL", "BOOK"
    if buyer and not seller:
        return "BUY", "BOOK"
    if seller and not buyer:
        return "SELL", "BOOK"
    return "UNDEFINED", "OTHER"


def parse_times_trades_row(
    parts: Sequence[str],
    col_map: Optional[Dict[str, int]] = None,
    ref_date: Optional[datetime] = None,
    min_valid_price: float = 10000.0,
) -> Optional[NormalizedTapeTrade]:
    """Converte uma linha dividida de Times & Trades preservando compradora e vendedora."""
    cells = [c.strip() for c in parts]
    if len(cells) < 4:
        return None

    def cell(key: str) -> str:
        if not col_map or key not in col_map:
            return ""
        idx = col_map[key]
        return cells[idx] if 0 <= idx < len(cells) else ""

    if col_map:
        if "datetime" in col_map:
            ts = _parse_dt_fields(cell("datetime"), "", ref_date=ref_date)
        else:
            ts = _parse_dt_fields(cell("data"), cell("hora"), ref_date=ref_date)
        raw_price = cell("price")
        price_val = sanitize_price(raw_price)
        qty_val = sanitize_quantity(cell("qty"))
        buyer = clean_broker_name(cell("buyer"))
        seller = clean_broker_name(cell("seller"))
        aggr_raw = cell("aggressor")
        type_raw = cell("trade_type")
        trade_id = cell("trade_id")
    else:
        # Formato sem cabeçalho (ex.: Ctrl+C da aba 'Ordem Original' ou 'Negócios')
        ts = None
        ts_end_idx = 0
        if len(cells) >= 2 and re.fullmatch(r"\d{2,4}[/.-]\d{2}[/.-]\d{2,4}", cells[0]) and ":" in cells[1]:
            ts = _parse_dt_fields(cells[0], cells[1], ref_date=ref_date)
            ts_end_idx = 1
        else:
            for idx in range(min(3, len(cells))):
                if ":" in cells[idx]:
                    ts = _parse_dt_fields(cells[idx], "", ref_date=ref_date)
                    if ts is not None:
                        ts_end_idx = idx
                        break

        price_val = None
        price_idx = -1
        raw_price = ""
        for idx in range(ts_end_idx + 1, len(cells)):
            p = sanitize_price(cells[idx])
            if p is not None and p >= min_valid_price:
                # Evita confundir número sequencial do negócio (inteiro > 500000 sem vírgula/ponto/asterisco)
                if p > 500000.0 and "*" not in cells[idx] and "," not in cells[idx] and "." not in cells[idx]:
                    continue
                price_val = p
                price_idx = idx
                raw_price = cells[idx]
                break
        if price_val is None or price_idx == -1:
            return None

        qty_val = 0
        qty_idx = -1
        for idx in (price_idx + 1, price_idx - 1):
            if ts_end_idx < idx < len(cells):
                q = sanitize_quantity(cells[idx])
                if q > 0:
                    qty_val = q
                    qty_idx = idx
                    break

        buyer = clean_broker_name(cells[price_idx - 1]) if (price_idx - 1) > ts_end_idx and (price_idx - 1) != qty_idx else ""
        after_start = max(price_idx, qty_idx) + 1
        seller = clean_broker_name(cells[after_start]) if after_start < len(cells) else ""
        aggr_raw = cells[after_start + 1] if (after_start + 1) < len(cells) else ""
        type_raw = cells[after_start + 2] if (after_start + 2) < len(cells) else ""
        trade_id = ""
        # Caso exista coluna numérica de ID entre timestamp e compradora
        if (price_idx - 2) > ts_end_idx and cells[price_idx - 2].isdigit():
            trade_id = cells[price_idx - 2]

    if ts is None or price_val is None or price_val < min_valid_price or qty_val <= 0:
        return None

    aggressor, trade_type = _classify_aggressor_and_type(aggr_raw, type_raw, buyer, seller)
    is_direct_mark = "*" in raw_price
    return NormalizedTapeTrade(
        timestamp=ts,
        price=float(price_val),
        quantity=int(qty_val),
        aggressor=aggressor,
        buyer_broker=buyer,
        seller_broker=seller,
        trade_type=trade_type,
        trade_id=trade_id,
        is_direct_mark=is_direct_mark,
    )


def parse_times_trades_text(
    text: str,
    ref_date: Optional[datetime] = None,
    min_valid_price: float = 10000.0,
) -> Tuple[List[NormalizedTapeTrade], Dict[str, Any]]:
    """
    Faz parsing de texto completo (CSV ou clipboard), preservando a ordem real
    de negócios no mesmo milissegundo quando o Profit exporta em ordem decrescente.
    """
    cleaned_text = text.lstrip("\ufeff").strip()
    if len(cleaned_text) >= 2 and cleaned_text[0] == '"' and cleaned_text[-1] == '"' and "\n" in cleaned_text:
        cleaned_text = cleaned_text[1:-1]
    raw_lines = [ln for ln in cleaned_text.splitlines() if ln and ln.strip()]
    stats: Dict[str, Any] = {
        "raw_lines": len(raw_lines),
        "parsed_trades": 0,
        "skipped_lines": 0,
        "has_header": False,
        "both_brokers_count": 0,
        "rlp_count": 0,
        "direct_count": 0,
        "auction_count": 0,
        "detected_format": "DESCONHECIDO",
    }
    if not raw_lines:
        return [], stats

    delim = _detect_delimiter(raw_lines)
    reader = csv.reader(raw_lines, delimiter=delim)
    col_map: Optional[Dict[str, int]] = None
    trades: List[NormalizedTapeTrade] = []

    for idx, row in enumerate(reader):
        if not row or not any(c.strip() for c in row):
            continue
        if col_map is None and idx < 5:
            detected = detect_tt_column_map(row)
            if detected is not None:
                col_map = detected
                stats["has_header"] = True
                continue
        trade = parse_times_trades_row(row, col_map=col_map, ref_date=ref_date, min_valid_price=min_valid_price)
        if trade is None:
            stats["skipped_lines"] += 1
            continue
        trades.append(trade)
        if trade.has_both_brokers:
            stats["both_brokers_count"] += 1
        if trade.trade_type == "RLP":
            stats["rlp_count"] += 1
        elif trade.trade_type == "DIRECT":
            stats["direct_count"] += 1
        elif trade.trade_type == "AUCTION":
            stats["auction_count"] += 1

    if len(trades) >= 2 and trades[0].timestamp > trades[-1].timestamp:
        trades.reverse()
    trades.sort(key=lambda t: t.timestamp)

    stats["parsed_trades"] = len(trades)
    if trades:
        both_ratio = stats["both_brokers_count"] / len(trades)
        stats["detected_format"] = "NEGOCIOS_COMPLETO" if both_ratio >= 0.30 else "ORDEM_ORIGINAL"
    return trades, stats


def _cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y %H:%M:%S.%f")[:-3]
    if isinstance(value, dtime):
        return value.strftime("%H:%M:%S.%f")[:-3]
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value)


def _read_xlsx_as_text(file_path: str) -> str:
    """
    Converte planilha `.xlsx` do Profit Pro em texto TSV/linhas.
    Suporta tanto exportação tabular normal (várias linhas/colunas) quanto
    texto multilinha colado dentro de uma única célula (ex.: A1).
    """
    import openpyxl

    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        lines: List[str] = []
        for row in ws.iter_rows(values_only=True):
            if not row or not any(v is not None and str(v).strip() for v in row):
                continue
            non_empty = [v for v in row if v is not None and str(v).strip()]
            if len(non_empty) == 1 and isinstance(non_empty[0], str) and ("\n" in non_empty[0] or "\r" in non_empty[0]):
                lines.append(non_empty[0])
            else:
                lines.append("\t".join(_cell_to_text(v) for v in row))
        return "\n".join(lines)
    finally:
        wb.close()


def load_times_trades_csv(
    file_path: str,
    ref_date: Optional[datetime] = None,
    min_valid_price: float = 10000.0,
) -> Tuple[List[NormalizedTapeTrade], Dict[str, Any]]:
    """Lê arquivo CSV/TSV/TXT/XLSX do Profit Pro com fallback de encoding."""
    if file_path.lower().endswith(".xlsx"):
        content: Optional[str] = _read_xlsx_as_text(file_path)
    else:
        content = None
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                with open(file_path, "r", encoding=enc) as f:
                    content = f.read()
                break
            except UnicodeDecodeError:
                continue
        if content is None:
            with open(file_path, "r", encoding="latin-1", errors="replace") as f:
                content = f.read()
    trades, stats = parse_times_trades_text(content, ref_date=ref_date, min_valid_price=min_valid_price)
    stats["file_path"] = file_path
    return trades, stats


# ---------------------------------------------------------------------------
# 3. ESTRUTURA INTRADIÁRIA REAL (CANDLES 1M/2M/5M, DELTA & RADAR DDE)
# ---------------------------------------------------------------------------
@dataclass
class StructureBar:
    timeframe: int
    open_time: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    buy_vol: float = 0.0
    sell_vol: float = 0.0
    buy_trades: int = 0
    sell_trades: int = 0

    @property
    def delta(self) -> float:
        return self.buy_vol - self.sell_vol

    @property
    def range_pts(self) -> float:
        return max(0.0, self.high - self.low)

    @property
    def body_pts(self) -> float:
        return abs(self.close - self.open)

    @property
    def body_ratio(self) -> float:
        rng = self.range_pts
        return (self.body_pts / rng) if rng > 0 else 0.0


@dataclass
class ZoneRadarAlert:
    timestamp: datetime
    zone_id: str
    zone_type: str
    direction: str
    price: float
    dist_pts: float
    avg_ticket: float
    baseline_ticket: float
    ticket_ratio: float
    recent_volume: float
    recent_delta: float
    message: str


class IntradayStructureTracker:
    """
    Mantém candles reais de 1m, 2m e 5m e Delta acumulado real, alimentado
    tanto por negócios tick-a-tick (CSV/DLL) quanto pelos acumuladores DDE
    do Profit Pro (`AGRVOLC`, `AGRVOLV`, `AGRNEGC`, `AGRNEGV`).
    """

    TIMEFRAMES: Tuple[int, ...] = (1, 2, 5)

    def __init__(self, max_bars: int = 120):
        self.closed_bars: Dict[int, Deque[StructureBar]] = {tf: deque(maxlen=max_bars) for tf in self.TIMEFRAMES}
        self.current_bars: Dict[int, Optional[StructureBar]] = {tf: None for tf in self.TIMEFRAMES}
        self.cumulative_delta: float = 0.0
        self.last_price: Optional[float] = None
        self.last_time: Optional[datetime] = None

        # Histórico compacto (ts, buy_v, sell_v, buy_n, sell_n) para janela de delta e radar
        self._flow_slices: Deque[Tuple[datetime, float, float, int, int]] = deque(maxlen=4000)

        # Estado anterior dos acumuladores DDE para cálculo seguro de incremento
        self._prev_dde_date: Optional[Any] = None
        self._prev_agr_vol_buy: Optional[float] = None
        self._prev_agr_vol_sell: Optional[float] = None
        self._prev_agr_neg_buy: Optional[int] = None
        self._prev_agr_neg_sell: Optional[int] = None
        self._last_radar_by_zone: Dict[str, datetime] = {}

    def on_trade(self, timestamp: datetime, price: float, quantity: int, aggressor: str) -> None:
        if price <= 0 or quantity <= 0:
            return
        ts = normalize_timestamp(timestamp)
        bv = float(quantity) if aggressor == "BUY" else 0.0
        sv = float(quantity) if aggressor == "SELL" else 0.0
        bn = 1 if aggressor == "BUY" else 0
        sn = 1 if aggressor == "SELL" else 0
        self._ingest_increment(ts, float(price), float(quantity), bv, sv, bn, sn)

    def on_dde_sample(
        self,
        timestamp: datetime,
        price: float,
        agr_vol_buy: Optional[float] = None,
        agr_vol_sell: Optional[float] = None,
        agr_neg_buy: Optional[int] = None,
        agr_neg_sell: Optional[int] = None,
    ) -> None:
        if price <= 0:
            return
        ts = normalize_timestamp(timestamp)
        cur_date = ts.date()
        if self._prev_dde_date is not None and cur_date != self._prev_dde_date:
            self._prev_agr_vol_buy = None
            self._prev_agr_vol_sell = None
            self._prev_agr_neg_buy = None
            self._prev_agr_neg_sell = None
        self._prev_dde_date = cur_date

        def diff_non_neg(cur: Optional[float], prev: Optional[float]) -> float:
            if cur is None or prev is None:
                return 0.0
            return max(0.0, cur - prev) if cur >= prev else 0.0

        bv = diff_non_neg(agr_vol_buy, self._prev_agr_vol_buy)
        sv = diff_non_neg(agr_vol_sell, self._prev_agr_vol_sell)
        bn = int(diff_non_neg(float(agr_neg_buy) if agr_neg_buy is not None else None, float(self._prev_agr_neg_buy) if self._prev_agr_neg_buy is not None else None))
        sn = int(diff_non_neg(float(agr_neg_sell) if agr_neg_sell is not None else None, float(self._prev_agr_neg_sell) if self._prev_agr_neg_sell is not None else None))

        if agr_vol_buy is not None:
            self._prev_agr_vol_buy = float(agr_vol_buy)
        if agr_vol_sell is not None:
            self._prev_agr_vol_sell = float(agr_vol_sell)
        if agr_neg_buy is not None:
            self._prev_agr_neg_buy = int(agr_neg_buy)
        if agr_neg_sell is not None:
            self._prev_agr_neg_sell = int(agr_neg_sell)

        self._ingest_increment(ts, float(price), bv + sv, bv, sv, bn, sn)

    def _ingest_increment(
        self,
        ts: datetime,
        price: float,
        total_vol: float,
        buy_vol: float,
        sell_vol: float,
        buy_trades: int,
        sell_trades: int,
    ) -> None:
        self.last_price = price
        self.last_time = ts
        self.cumulative_delta += buy_vol - sell_vol

        if buy_vol > 0 or sell_vol > 0 or buy_trades > 0 or sell_trades > 0:
            ts_sec = ts.replace(microsecond=0)
            if self._flow_slices and self._flow_slices[-1][0] == ts_sec:
                prev_ts, pbv, psv, pbn, psn = self._flow_slices[-1]
                self._flow_slices[-1] = (prev_ts, pbv + buy_vol, psv + sell_vol, pbn + buy_trades, psn + sell_trades)
            else:
                self._flow_slices.append((ts_sec, buy_vol, sell_vol, buy_trades, sell_trades))
            cutoff = ts_sec - timedelta(seconds=180.0)
            while self._flow_slices and self._flow_slices[0][0] < cutoff:
                self._flow_slices.popleft()

        for tf in self.TIMEFRAMES:
            bucket_min = (ts.minute // tf) * tf
            bucket_open = ts.replace(minute=bucket_min, second=0, microsecond=0)
            cur = self.current_bars[tf]
            if cur is None:
                self.current_bars[tf] = StructureBar(
                    timeframe=tf,
                    open_time=bucket_open,
                    close_time=ts,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=total_vol,
                    buy_vol=buy_vol,
                    sell_vol=sell_vol,
                    buy_trades=buy_trades,
                    sell_trades=sell_trades,
                )
            elif bucket_open > cur.open_time:
                self.closed_bars[tf].append(cur)
                self.current_bars[tf] = StructureBar(
                    timeframe=tf,
                    open_time=bucket_open,
                    close_time=ts,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=total_vol,
                    buy_vol=buy_vol,
                    sell_vol=sell_vol,
                    buy_trades=buy_trades,
                    sell_trades=sell_trades,
                )
            elif bucket_open == cur.open_time:
                cur.high = max(cur.high, price)
                cur.low = min(cur.low, price)
                cur.close = price
                cur.close_time = max(cur.close_time, ts)
                cur.volume += total_vol
                cur.buy_vol += buy_vol
                cur.sell_vol += sell_vol
                cur.buy_trades += buy_trades
                cur.sell_trades += sell_trades

    def get_recent_delta(
        self,
        ref_time: datetime,
        window_seconds: float = 20.0,
        after_exclusive: Optional[datetime] = None,
    ) -> float:
        cutoff = normalize_timestamp(ref_time) - timedelta(seconds=window_seconds)
        after_ts = normalize_timestamp(after_exclusive) if after_exclusive is not None else None
        total = 0.0
        for ts, bv, sv, _, _ in reversed(self._flow_slices):
            if ts < cutoff:
                break
            if after_ts is not None and ts <= after_ts:
                break
            total += bv - sv
        return total

    def check_5m_no_breakout(
        self,
        zone: SMCZoneV2,
        direction: str,
        armed_at: datetime,
        min_body_ratio: float = 0.45,
    ) -> Tuple[bool, bool, str]:
        """
        Verifica se houve fechamento de corpo cheio no 5m rompendo a zona.
        Retorna (ok_sem_rompimento, rompeu_definitivamente, descricao).
        """
        closed_5m = self.closed_bars[5]
        if not closed_5m:
            return True, False, "5m sem fechamento contra a zona (barra em formação)"

        last_bar = closed_5m[-1]
        if last_bar.close_time < armed_at - timedelta(minutes=5):
            return True, False, "5m prévio sem rompimento ativo"

        if direction == "SHORT":
            barrier = zone.inversion_level if (zone.inversion_level and zone.inversion_level >= zone.top) else zone.top
            if last_bar.close > barrier and last_bar.close > last_bar.open and last_bar.body_ratio >= min_body_ratio:
                return False, True, f"5m rompeu resistência ({last_bar.close:.0f} > {barrier:.0f}, corpo {last_bar.body_ratio:.0%})"
            if last_bar.high >= zone.bottom and last_bar.close <= barrier:
                return True, False, f"5m rejeitou resistência (fech. {last_bar.close:.0f} <= {barrier:.0f})"
            return True, False, f"5m abaixo da barreira {barrier:.0f}"

        barrier = zone.inversion_level if (zone.inversion_level and zone.inversion_level <= zone.bottom) else zone.bottom
        if last_bar.close < barrier and last_bar.close < last_bar.open and last_bar.body_ratio >= min_body_ratio:
            return False, True, f"5m rompeu suporte ({last_bar.close:.0f} < {barrier:.0f}, corpo {last_bar.body_ratio:.0%})"
        if last_bar.low <= zone.top and last_bar.close >= barrier:
            return True, False, f"5m rejeitou suporte (fech. {last_bar.close:.0f} >= {barrier:.0f})"
        return True, False, f"5m acima da barreira {barrier:.0f}"

    def check_2m_choch(self, direction: str, current_price: float, lookback_bars: int = 5) -> Tuple[bool, str]:
        """
        CHoCH real no 2m conforme especificação:
          - SHORT: preço perde a mínima do último candle comprador fechado de 2m.
          - LONG : preço rompe a máxima do último candle vendedor fechado de 2m.
        """
        recent = list(self.closed_bars[2])[-lookback_bars:]
        if not recent:
            return False, "Aguardando histórico mínimo de candles 2m"

        if direction == "SHORT":
            for bar in reversed(recent):
                if bar.close > bar.open:
                    if current_price < bar.low:
                        return True, f"CHoCH 2m baixa ({current_price:.0f} < mín {bar.low:.0f})"
                    return False, f"Aguardando CHoCH 2m < {bar.low:.0f}"
            return False, "Sem candle 2m comprador recente para pivô de CHoCH"

        for bar in reversed(recent):
            if bar.close < bar.open:
                if current_price > bar.high:
                    return True, f"CHoCH 2m alta ({current_price:.0f} > máx {bar.high:.0f})"
                return False, f"Aguardando CHoCH 2m > {bar.high:.0f}"
        return False, "Sem candle 2m vendedor recente para pivô de CHoCH"

    def check_delta_inversion(
        self,
        direction: str,
        armed_delta: float,
        armed_at: datetime,
        ref_time: datetime,
        min_delta_flip: float = 50.0,
        recent_window_seconds: float = 20.0,
    ) -> Tuple[bool, float, str]:
        delta_since_arm = self.cumulative_delta - armed_delta
        # Exclui o próprio negócio que armou o setup para não mascarar a virada pós-absorção
        if (normalize_timestamp(ref_time) - normalize_timestamp(armed_at)).total_seconds() <= recent_window_seconds:
            recent_delta = delta_since_arm
        else:
            recent_delta = self.get_recent_delta(ref_time, window_seconds=recent_window_seconds, after_exclusive=armed_at)
        if direction == "LONG":
            ok = delta_since_arm >= min_delta_flip and recent_delta > 0
            return ok, delta_since_arm, f"Delta +{delta_since_arm:.0f} (pós-arm 20s: {recent_delta:+.0f})"
        ok = delta_since_arm <= -min_delta_flip and recent_delta < 0
        return ok, delta_since_arm, f"Delta {delta_since_arm:+.0f} (pós-arm 20s: {recent_delta:+.0f})"

    def check_dde_radar_spike(
        self,
        timestamp: datetime,
        price: float,
        zones_repo: SMCZoneRepository,
        cross_market: CrossMarketContext,
        proximity_pts: float = 100.0,
        require_premium_discount: bool = True,
        enforce_allowed_direction: bool = True,
        recent_seconds: float = 10.0,
        min_recent_volume: float = 350.0,
        min_ticket_ratio: float = 1.6,
        min_avg_ticket: float = 12.0,
        cooldown_seconds: float = 45.0,
    ) -> Optional[ZoneRadarAlert]:
        """
        Emite aviso automático via DDE (sem ProfitDLL) quando o WIN entra em zona
        SMC válida e o ticket médio/volume salta — orientando o momento exato do F8.
        """
        ts = normalize_timestamp(timestamp)
        prox = zones_repo.find_nearest(price, threshold_pts=proximity_pts)
        if not prox:
            return None
        zone, dist_pts, _ = prox
        direction = "SHORT" if zone.zone_type == "SUPPLY_RESISTENCIA" else "LONG"

        if enforce_allowed_direction:
            ok_dir, _ = cross_market.direction_allowed(direction)
            if not ok_dir:
                return None

        if require_premium_discount and zones_repo.dealing_range_eq is not None:
            if direction == "SHORT" and price < zones_repo.dealing_range_eq:
                return None
            if direction == "LONG" and price > zones_repo.dealing_range_eq:
                return None

        last_fired = self._last_radar_by_zone.get(zone.zone_id)
        if last_fired and (ts - last_fired).total_seconds() < cooldown_seconds:
            return None

        recent_cut = ts - timedelta(seconds=recent_seconds)
        base_cut = ts - timedelta(seconds=120.0)
        rec_vol = rec_delta = 0.0
        rec_neg = 0
        base_vol = 0.0
        base_neg = 0
        for s_ts, bv, sv, bn, sn in self._flow_slices:
            if s_ts >= recent_cut:
                rec_vol += bv + sv
                rec_delta += bv - sv
                rec_neg += bn + sn
            elif s_ts >= base_cut:
                base_vol += bv + sv
                base_neg += bn + sn

        if rec_vol < min_recent_volume or rec_neg <= 0:
            return None
        avg_ticket = rec_vol / rec_neg
        baseline_ticket = (base_vol / base_neg) if base_neg >= 20 else avg_ticket
        ratio = (avg_ticket / baseline_ticket) if baseline_ticket > 0 else 1.0
        if avg_ticket < min_avg_ticket or (base_neg >= 20 and ratio < min_ticket_ratio):
            return None

        self._last_radar_by_zone[zone.zone_id] = ts
        msg = (
            f"Zona {zone.zone_id} (dist {dist_pts:.0f} pts) | "
            f"Vol {rec_vol:.0f} cts/{recent_seconds:.0f}s | Ticket médio {avg_ticket:.1f} cts "
            f"({ratio:.1f}x base) | Delta {rec_delta:+.0f} -> PRESSIONE F8 AGORA"
        )
        return ZoneRadarAlert(
            timestamp=ts,
            zone_id=zone.zone_id,
            zone_type=zone.zone_type,
            direction=direction,
            price=price,
            dist_pts=dist_pts,
            avg_ticket=round(avg_ticket, 2),
            baseline_ticket=round(baseline_ticket, 2),
            ticket_ratio=round(ratio, 2),
            recent_volume=rec_vol,
            recent_delta=rec_delta,
            message=msg,
        )


# ---------------------------------------------------------------------------
# 4. AGREGADOR DUAL-SIDE (AGRESSOR + ABSORVEDOR PASSIVO) COM VWAP / POC
# ---------------------------------------------------------------------------
@dataclass
class InstitutionalCluster:
    cluster_id: str
    role: str              # "AGGRESSOR" | "PASSIVE_ABSORBER"
    start_time: datetime
    last_time: datetime
    broker: str
    tier: str
    side: str              # Direção do posicionamento da corretora ("BUY" | "SELL")
    total_quantity: int
    trades_count: int
    first_price: float
    last_price: float
    vwap_price: float
    poc_price: float
    anchor_price: float    # Preço-alvo de defesa/reteste (arredondado para tick de 5 pts)
    poc_share: float
    magnitude: str         # "WHALE_BLOCK" | "MEGA_CLIMAX"
    is_upgrade: bool = False
    _notional: float = 0.0
    _price_volumes: Dict[float, int] = field(default_factory=dict, repr=False)
    _last_emitted_qty: int = 0

    @property
    def displacement_pts(self) -> float:
        return self.last_price - self.first_price

    def recompute_metrics(self, tick_size: float = 5.0) -> None:
        if self.total_quantity <= 0:
            return
        self.vwap_price = round(self._notional / self.total_quantity, 2)
        if self._price_volumes:
            poc_p, poc_q = max(self._price_volumes.items(), key=lambda kv: (kv[1], -abs(kv[0] - self.vwap_price)))
            self.poc_price = poc_p
            self.poc_share = round(poc_q / self.total_quantity, 3)
        else:
            self.poc_price = round_to_tick(self.vwap_price, tick_size)
            self.poc_share = 0.0
        raw_anchor = self.poc_price if self.poc_share >= 0.35 else self.vwap_price
        self.anchor_price = round_to_tick(raw_anchor, tick_size)
        self.magnitude = classify_magnitude(self.total_quantity) or "WHALE_BLOCK"


@dataclass
class Tier1FlowSummary:
    net_qty: int
    aggr_buy_qty: int
    aggr_sell_qty: int
    passive_buy_qty: int
    passive_sell_qty: int
    buy_vwap: Optional[float]
    sell_vwap: Optional[float]
    top_buy_poc: Optional[float]
    top_sell_poc: Optional[float]
    active_brokers: Tuple[str, ...]


def _snapshot_cluster(cluster: InstitutionalCluster) -> InstitutionalCluster:
    """Retorna cópia rasa isolando `_price_volumes` contra mutação in-place posterior."""
    snap = copy.copy(cluster)
    snap._price_volumes = dict(cluster._price_volumes)
    return snap


class InstitutionalFlowAggregator:
    """
    Reconstrói clusters institucionais sem zerar prematuramente em 400 cts e
    rastreia também o lado passivo (absorção) quando ambas corretoras existem.
    """

    def __init__(
        self,
        aggr_window_seconds: float = 3.0,
        burst_gap_seconds: float = 1.5,
        max_cluster_span_seconds: float = 5.0,
        passive_window_seconds: float = 30.0,
        passive_band_pts: float = 30.0,
        min_qty_by_tier: Optional[Dict[str, int]] = None,
        passive_min_qty_by_tier: Optional[Dict[str, int]] = None,
        exclude_rlp: bool = True,
        tick_size: float = 5.0,
    ):
        self.aggr_window_seconds = aggr_window_seconds
        self.burst_gap_seconds = burst_gap_seconds
        self.max_cluster_span_seconds = max_cluster_span_seconds
        self.passive_window_seconds = passive_window_seconds
        self.passive_band_pts = passive_band_pts
        self.min_qty_by_tier = dict(min_qty_by_tier) if min_qty_by_tier is not None else {
            "TIER_1_US": 400,
            "TIER_2_GLOBAL": 400,
            "TIER_3_DMA": 600,
            "OUTROS": 1000,
        }
        self.passive_min_qty_by_tier = dict(passive_min_qty_by_tier) if passive_min_qty_by_tier is not None else {}
        self.exclude_rlp = exclude_rlp
        self.tick_size = tick_size

        self._aggr_windows: Dict[Tuple[str, str], Deque[NormalizedTapeTrade]] = {}
        self._open_aggr: Dict[Tuple[str, str], InstitutionalCluster] = {}
        self._passive_windows: Dict[Tuple[str, str], Deque[NormalizedTapeTrade]] = {}
        self._open_passive: Dict[Tuple[str, str], InstitutionalCluster] = {}
        self._tier1_ledger: Deque[Tuple[datetime, str, str, str, float, int]] = deque(maxlen=50000)

    def _required_qty(self, tier: str, role: str = "AGGRESSOR") -> int:
        if role == "PASSIVE_ABSORBER" and tier in self.passive_min_qty_by_tier:
            return int(self.passive_min_qty_by_tier[tier])
        return int(self.min_qty_by_tier.get(tier, 1000))

    def _build_cluster(
        self,
        role: str,
        broker: str,
        tier: str,
        side: str,
        records: Sequence[NormalizedTapeTrade],
    ) -> InstitutionalCluster:
        p_vols: Dict[float, int] = {}
        notional = 0.0
        total_qty = 0
        for r in records:
            tp = round_to_tick(r.price, self.tick_size)
            p_vols[tp] = p_vols.get(tp, 0) + r.quantity
            notional += r.price * r.quantity
            total_qty += r.quantity
        first_r, last_r = records[0], records[-1]
        cluster = InstitutionalCluster(
            cluster_id=f"{role[:4]}_{broker.upper()}_{side}_{last_r.timestamp.strftime('%H%M%S%f')[:9]}",
            role=role,
            start_time=first_r.timestamp,
            last_time=last_r.timestamp,
            broker=broker,
            tier=tier,
            side=side,
            total_quantity=total_qty,
            trades_count=len(records),
            first_price=first_r.price,
            last_price=last_r.price,
            vwap_price=first_r.price,
            poc_price=round_to_tick(first_r.price, self.tick_size),
            anchor_price=round_to_tick(first_r.price, self.tick_size),
            poc_share=0.0,
            magnitude="WHALE_BLOCK",
            is_upgrade=False,
            _notional=notional,
            _price_volumes=p_vols,
            _last_emitted_qty=total_qty,
        )
        cluster.recompute_metrics(self.tick_size)
        return cluster

    def _update_open_or_create(
        self,
        role: str,
        broker: str,
        tier: str,
        side: str,
        trade: NormalizedTapeTrade,
        records: Sequence[NormalizedTapeTrade],
        open_map: Dict[Tuple[str, str], InstitutionalCluster],
        gap_limit: float,
        span_limit: float,
        band_limit_pts: Optional[float] = None,
    ) -> Tuple[Optional[InstitutionalCluster], bool]:
        key = (broker.upper(), side)
        existing = open_map.get(key)
        now = trade.timestamp

        if existing is not None:
            gap = (now - existing.last_time).total_seconds()
            span = (now - existing.start_time).total_seconds()
            in_band = True if band_limit_pts is None else (abs(trade.price - existing.anchor_price) <= band_limit_pts)
            if 0.0 <= gap <= gap_limit and span <= span_limit and in_band:
                prev_mag = existing.magnitude
                tp = round_to_tick(trade.price, self.tick_size)
                existing._price_volumes[tp] = existing._price_volumes.get(tp, 0) + trade.quantity
                existing._notional += trade.price * trade.quantity
                existing.total_quantity += trade.quantity
                existing.trades_count += 1
                existing.last_time = now
                existing.last_price = trade.price
                existing.recompute_metrics(self.tick_size)

                grew_enough = (existing.total_quantity - existing._last_emitted_qty) >= max(250, int(existing._last_emitted_qty * 0.5))
                if existing.magnitude != prev_mag or grew_enough:
                    existing._last_emitted_qty = existing.total_quantity
                    existing.is_upgrade = True
                    return _snapshot_cluster(existing), True
                return None, True
            open_map.pop(key, None)

        req = self._required_qty(tier, role)
        if sum(r.quantity for r in records) >= req:
            cluster = self._build_cluster(role, broker, tier, side, records)
            open_map[key] = cluster
            return _snapshot_cluster(cluster), True
        return None, False

    def add_trade(self, trade: NormalizedTapeTrade) -> List[InstitutionalCluster]:
        """Processa um negócio normalizado e retorna clusters novos ou atualizados."""
        if trade.quantity <= 0 or trade.price <= 0:
            return []
        if trade.trade_type in ("DIRECT", "AUCTION", "OTHER"):
            return []
        if self.exclude_rlp and trade.trade_type == "RLP":
            return []
        if trade.aggressor not in ("BUY", "SELL"):
            return []

        emitted: List[InstitutionalCluster] = []
        ts = trade.timestamp

        # 1. Lado agressor
        aggr_broker = trade.aggressor_broker
        if aggr_broker:
            tier, _ = classify_broker_v2(aggr_broker)
            if tier == "TIER_1_US":
                self._tier1_ledger.append((ts, aggr_broker, "AGGRESSOR", trade.aggressor, trade.price, trade.quantity))
            key = (aggr_broker.upper(), trade.aggressor)
            buf = self._aggr_windows.setdefault(key, deque())
            cutoff = ts - timedelta(seconds=self.aggr_window_seconds)
            while buf and buf[0].timestamp < cutoff:
                buf.popleft()
            buf.append(trade)
            cl, consumed_aggr = self._update_open_or_create(
                role="AGGRESSOR",
                broker=aggr_broker,
                tier=tier,
                side=trade.aggressor,
                trade=trade,
                records=list(buf),
                open_map=self._open_aggr,
                gap_limit=self.burst_gap_seconds,
                span_limit=self.max_cluster_span_seconds,
            )
            if consumed_aggr:
                buf.clear()
            if cl is not None:
                emitted.append(cl)

        # 2. Lado passivo (absorvedor — exige ambas as corretoras preenchidas)
        pass_broker = trade.passive_broker
        if pass_broker and pass_broker.upper() != aggr_broker.upper():
            pass_side = trade.passive_side
            p_tier, _ = classify_broker_v2(pass_broker)
            if p_tier == "TIER_1_US":
                self._tier1_ledger.append((ts, pass_broker, "PASSIVE_ABSORBER", pass_side, trade.price, trade.quantity))
            p_key = (pass_broker.upper(), pass_side)
            p_buf = self._passive_windows.setdefault(p_key, deque())
            p_cutoff = ts - timedelta(seconds=self.passive_window_seconds)
            while p_buf and p_buf[0].timestamp < p_cutoff:
                p_buf.popleft()
            p_buf.append(trade)
            half_band = self.passive_band_pts / 2.0
            band_records = [r for r in p_buf if abs(r.price - trade.price) <= half_band]
            p_cl, consumed_passive = self._update_open_or_create(
                role="PASSIVE_ABSORBER",
                broker=pass_broker,
                tier=p_tier,
                side=pass_side,
                trade=trade,
                records=band_records,
                open_map=self._open_passive,
                gap_limit=min(6.0, self.passive_window_seconds),
                span_limit=self.passive_window_seconds,
                band_limit_pts=self.passive_band_pts,
            )
            if consumed_passive:
                # Remove apenas registros efetivamente incorporados ao cluster passivo
                consumed_ids = {id(r) for r in band_records} if p_cl is not None else {id(trade)}
                self._passive_windows[p_key] = deque(r for r in p_buf if id(r) not in consumed_ids)
            if p_cl is not None:
                emitted.append(p_cl)

        return emitted

    def get_tier1_summary(
        self,
        ref_time: Optional[datetime] = None,
        window_seconds: Optional[float] = 300.0,
    ) -> Tier1FlowSummary:
        """Consolida saldo líquido, VWAP e POC acumulados apenas dos players TIER_1_US."""
        cutoff: Optional[datetime] = None
        if window_seconds is not None and self._tier1_ledger:
            anchor_ts = normalize_timestamp(ref_time) if ref_time else self._tier1_ledger[-1][0]
            cutoff = anchor_ts - timedelta(seconds=window_seconds)

        ab = a_s = pb = ps = 0
        buy_not = sell_not = 0.0
        buy_p: Dict[float, int] = {}
        sell_p: Dict[float, int] = {}
        brokers = set()

        for ts, broker, role, side, price, qty in self._tier1_ledger:
            if cutoff is not None and ts < cutoff:
                continue
            brokers.add(broker)
            tp = round_to_tick(price, self.tick_size)
            if side == "BUY":
                buy_not += price * qty
                buy_p[tp] = buy_p.get(tp, 0) + qty
                if role == "AGGRESSOR":
                    ab += qty
                else:
                    pb += qty
            else:
                sell_not += price * qty
                sell_p[tp] = sell_p.get(tp, 0) + qty
                if role == "AGGRESSOR":
                    a_s += qty
                else:
                    ps += qty

        tot_b = ab + pb
        tot_s = a_s + ps
        return Tier1FlowSummary(
            net_qty=tot_b - tot_s,
            aggr_buy_qty=ab,
            aggr_sell_qty=a_s,
            passive_buy_qty=pb,
            passive_sell_qty=ps,
            buy_vwap=round(buy_not / tot_b, 2) if tot_b > 0 else None,
            sell_vwap=round(sell_not / tot_s, 2) if tot_s > 0 else None,
            top_buy_poc=max(buy_p.items(), key=lambda kv: kv[1])[0] if buy_p else None,
            top_sell_poc=max(sell_p.items(), key=lambda kv: kv[1])[0] if sell_p else None,
            active_brokers=tuple(sorted(brokers)),
        )


# ---------------------------------------------------------------------------
# 5. MOTOR DE DECISÃO COM MÁQUINA DE ESTADOS (ARMED -> TRIGGERED / INVALIDATED)
# ---------------------------------------------------------------------------
@dataclass
class WhaleV2Config:
    proximity_pts: float = 100.0
    min_qty_tier1: int = 400
    min_qty_tier1_passive: int = 300
    min_qty_tier2: int = 400
    min_qty_tier2_passive: Optional[int] = None
    min_qty_tier3: int = 600
    min_qty_outros: int = 1000
    passive_window_seconds: float = 30.0
    passive_band_pts: float = 30.0
    allow_tier3_trigger: bool = True
    allow_outros_trigger: bool = False
    tier1_only: bool = False
    passive_only: bool = False
    exclude_rlp: bool = True
    require_premium_discount: bool = True
    enforce_allowed_direction: bool = True
    require_structure_confirmation: bool = True
    min_score: int = 80
    confirm_window_seconds: float = 180.0
    min_absorption_hold_seconds: float = 10.0
    min_delta_flip_qty: float = 50.0
    max_breakout_beyond_pts: float = 50.0
    retest_tolerance_pts: float = 15.0
    defense_stop_pts: float = 150.0
    cooldown_seconds: float = 120.0
    ny_cash_open_tier1_bonus: int = 10
    observe_only_09_10: bool = False
    block_ny_1030_window: bool = False
    tick_size: float = 5.0


def make_passive_defense_fast_config(**overrides: Any) -> WhaleV2Config:
    """
    Preset do modo piloto C4 (`PASSIVE_DEFENSE_FAST`) validado na Etapa 4:
    absorção passiva `TIER_1_US >= 300` / `TIER_2_GLOBAL >= 400`, janela 30s,
    banda 30 pts, proximidade 100 pts, filtro 5m sem rompimento (sem aguardar
    `CHoCH 2m + Delta`), `min_score = 60`.
    """
    params: Dict[str, Any] = dict(
        proximity_pts=100.0,
        min_qty_tier1=400,
        min_qty_tier1_passive=300,
        min_qty_tier2=400,
        min_qty_tier2_passive=None,
        passive_window_seconds=30.0,
        passive_band_pts=30.0,
        allow_tier3_trigger=False,
        allow_outros_trigger=False,
        tier1_only=False,
        passive_only=True,
        require_structure_confirmation=False,
        min_score=60,
    )
    params.update(overrides)
    return WhaleV2Config(**params)


@dataclass
class ArmedWhaleSetup:
    setup_id: str
    zone: SMCZoneV2
    dist_pts: float
    rel_pos: str
    direction: str          # "LONG" | "SHORT"
    setup_kind: str         # "PASSIVE_DEFENSE" | "EXHAUSTION_ABSORPTION" | "AGGRESSIVE_PULLBACK"
    cluster: InstitutionalCluster
    armed_at: datetime
    expires_at: datetime
    armed_price: float
    armed_delta: float
    defense_price: float
    retest_low: float
    retest_high: float
    invalidation_price: float
    status: str = "ARMED"   # "ARMED" | "TRIGGERED" | "INVALIDATED" | "EXPIRED"
    status_reason: str = ""
    _score_below_min_logged: bool = False


@dataclass
class WhaleV2Signal:
    signal_id: str
    timestamp: datetime
    armed_at: datetime
    broker: str
    tier: str
    role: str
    quantity: int
    magnitude: str
    setup_kind: str
    direction: str          # "LONG" | "SHORT"
    zone_id: str
    market_entry_price: float
    retest_entry_price: float
    retest_low: float
    retest_high: float
    cluster_vwap: float
    cluster_poc: float
    structural_stop: float
    defense_stop: float
    take_profit: float
    score: int
    ny_regime: str
    macro_details: str
    reasons: List[str]
    tier1_net_qty: int = 0
    tier1_vwap: Optional[float] = None


class WhaleFlowV2Engine:
    """Orquestra agregador dual-side, estrutura real e máquina de estados."""

    def __init__(
        self,
        zones_repo: SMCZoneRepository,
        config: Optional[WhaleV2Config] = None,
        structure: Optional[IntradayStructureTracker] = None,
    ):
        self.zones_repo = zones_repo
        self.config = config or WhaleV2Config()
        self.structure = structure or IntradayStructureTracker()
        passive_min_qty: Dict[str, int] = {
            "TIER_1_US": self.config.min_qty_tier1_passive,
        }
        if self.config.min_qty_tier2_passive is not None:
            passive_min_qty["TIER_2_GLOBAL"] = self.config.min_qty_tier2_passive
        self.aggregator = InstitutionalFlowAggregator(
            passive_window_seconds=self.config.passive_window_seconds,
            passive_band_pts=self.config.passive_band_pts,
            min_qty_by_tier={
                "TIER_1_US": self.config.min_qty_tier1,
                "TIER_2_GLOBAL": self.config.min_qty_tier2,
                "TIER_3_DMA": self.config.min_qty_tier3,
                "OUTROS": self.config.min_qty_outros,
            },
            passive_min_qty_by_tier=passive_min_qty,
            exclude_rlp=self.config.exclude_rlp,
            tick_size=self.config.tick_size,
        )
        self.armed_setups: List[ArmedWhaleSetup] = []
        self.emitted_signals: List[WhaleV2Signal] = []
        self._last_trigger_by_key: Dict[Tuple[str, str], datetime] = {}
        self.rejection_counts: Dict[str, int] = {}

    def _reject(self, reason_key: str) -> None:
        self.rejection_counts[reason_key] = self.rejection_counts.get(reason_key, 0) + 1

    def _is_time_blocked(self, ts: datetime) -> Tuple[bool, str, str]:
        regime_id, regime_desc, ny_blocked = NYCashOpenManager.get_regime(ts)
        if ny_blocked:
            return True, "NY_AUCTION_1130_1133", regime_desc
        t = ts.time()
        if self.config.observe_only_09_10 and dtime(9, 0) <= t < dtime(10, 0):
            return True, "OBSERVE_ONLY_09_10", regime_desc
        if self.config.block_ny_1030_window and dtime(10, 28) <= t <= dtime(10, 35):
            return True, "NY_OPEN_1028_1035", regime_desc
        return False, regime_id, regime_desc

    def _cluster_eligible(self, cluster: InstitutionalCluster) -> Tuple[bool, str]:
        if self.config.passive_only and cluster.role != "PASSIVE_ABSORBER":
            return False, "NOT_PASSIVE"
        if self.config.tier1_only and cluster.tier != "TIER_1_US":
            return False, "NOT_TIER1"
        if cluster.tier == "OUTROS" and not self.config.allow_outros_trigger:
            return False, "OUTROS_BLOCKED"
        if cluster.tier == "TIER_3_DMA" and not self.config.allow_tier3_trigger:
            return False, "TIER3_BLOCKED"
        return True, "OK"

    def _compute_invalidation(self, zone: SMCZoneV2, direction: str, defense_price: float) -> float:
        pad = self.config.max_breakout_beyond_pts
        if direction == "LONG":
            base_inv = min(zone.bottom, defense_price) - pad
            if zone.inversion_level is not None and zone.inversion_level <= zone.bottom:
                base_inv = min(base_inv, zone.inversion_level - (self.config.tick_size * 2))
            return round_to_tick(base_inv, self.config.tick_size)
        base_inv = max(zone.top, defense_price) + pad
        if zone.inversion_level is not None and zone.inversion_level >= zone.top:
            base_inv = max(base_inv, zone.inversion_level + (self.config.tick_size * 2))
        return round_to_tick(base_inv, self.config.tick_size)

    def _arm_cluster(
        self,
        cluster: InstitutionalCluster,
        ref_price: float,
        cross_market: CrossMarketContext,
    ) -> Optional[ArmedWhaleSetup]:
        ts = cluster.last_time
        blocked, block_key, _ = self._is_time_blocked(ts)
        if blocked:
            self._reject(block_key)
            return None

        ok_cl, cl_reason = self._cluster_eligible(cluster)
        if not ok_cl:
            self._reject(cl_reason)
            return None

        prox = self.zones_repo.find_nearest(ref_price, threshold_pts=self.config.proximity_pts)
        if not prox:
            self._reject("OUTSIDE_SMC_ZONE")
            return None
        zone, dist_pts, rel_pos = prox
        direction = "SHORT" if zone.zone_type == "SUPPLY_RESISTENCIA" else "LONG"

        # Filtro Premium & Discount (50% do Dealing Range)
        if self.config.require_premium_discount and self.zones_repo.dealing_range_eq is not None:
            eq = self.zones_repo.dealing_range_eq
            if direction == "SHORT" and ref_price < eq:
                self._reject("PREMIUM_DISCOUNT_VETO")
                return None
            if direction == "LONG" and ref_price > eq:
                self._reject("PREMIUM_DISCOUNT_VETO")
                return None

        if self.config.enforce_allowed_direction:
            ok_dir, _ = cross_market.direction_allowed(direction)
            if not ok_dir:
                self._reject("ALLOWED_DIRECTION_VETO")
                return None

        # Regra da especificação: TIER_3_DMA exige macro parcialmente/totalmente alinhado (>= 2 fatores)
        if cluster.tier == "TIER_3_DMA":
            _, aligned, _, _ = cross_market.evaluate_alignment(direction)
            if aligned < 2:
                self._reject("TIER3_MACRO_REQUIRED")
                return None

        last_trig = self._last_trigger_by_key.get((zone.zone_id, direction))
        if last_trig and (ts - last_trig).total_seconds() < self.config.cooldown_seconds:
            self._reject("COOLDOWN_ACTIVE")
            return None

        # Classifica o papel real do fluxo em relação à direção da zona
        aligned_side = (direction == "LONG" and cluster.side == "BUY") or (direction == "SHORT" and cluster.side == "SELL")
        if cluster.role == "PASSIVE_ABSORBER":
            if not aligned_side:
                # Absorção passiva *contra* o lado esperado da zona não confirma reversão a favor
                self._reject("PASSIVE_OPPOSITE_TO_ZONE")
                return None
            setup_kind = (
                "PASSIVE_DEFENSE_FAST"
                if (self.config.passive_only and not self.config.require_structure_confirmation)
                else "PASSIVE_DEFENSE"
            )
        else:
            setup_kind = "AGGRESSIVE_PULLBACK" if aligned_side else "EXHAUSTION_ABSORPTION"

        defense = cluster.anchor_price
        tol = self.config.retest_tolerance_pts
        invalidation = self._compute_invalidation(zone, direction, defense)

        # Atualiza setup já armado para o mesmo (zona, direção) sem nunca rebaixar o tier
        tier_rank = {"TIER_1_US": 3, "TIER_2_GLOBAL": 2, "TIER_3_DMA": 1, "OUTROS": 0}
        new_rank = tier_rank.get(cluster.tier, 0)
        for armed in self.armed_setups:
            if armed.status == "ARMED" and armed.zone.zone_id == zone.zone_id and armed.direction == direction:
                cur_rank = tier_rank.get(armed.cluster.tier, 0)
                same_id = cluster.cluster_id == armed.cluster.cluster_id
                higher_tier = new_rank > cur_rank
                same_tier_better = new_rank == cur_rank and (
                    (cluster.role == "PASSIVE_ABSORBER" and armed.cluster.role != "PASSIVE_ABSORBER")
                    or (cluster.role == armed.cluster.role and cluster.total_quantity > armed.cluster.total_quantity)
                )
                if same_id or higher_tier or same_tier_better:
                    armed.cluster = cluster
                    armed.setup_kind = setup_kind
                    armed.defense_price = defense
                    armed.retest_low = round_to_tick(defense - tol, self.config.tick_size)
                    armed.retest_high = round_to_tick(defense + tol, self.config.tick_size)
                    armed.invalidation_price = invalidation
                    armed.expires_at = max(armed.expires_at, ts + timedelta(seconds=self.config.confirm_window_seconds))
                    armed._score_below_min_logged = False
                return None

        setup = ArmedWhaleSetup(
            setup_id=f"ARM_{ts.strftime('%H%M%S')}_{zone.zone_id[:12]}_{direction}",
            zone=zone,
            dist_pts=dist_pts,
            rel_pos=rel_pos,
            direction=direction,
            setup_kind=setup_kind,
            cluster=cluster,
            armed_at=ts,
            expires_at=ts + timedelta(seconds=self.config.confirm_window_seconds),
            armed_price=ref_price,
            armed_delta=self.structure.cumulative_delta,
            defense_price=defense,
            retest_low=round_to_tick(defense - tol, self.config.tick_size),
            retest_high=round_to_tick(defense + tol, self.config.tick_size),
            invalidation_price=invalidation,
        )
        self.armed_setups.append(setup)
        return setup

    def _score_and_build_signal(
        self,
        setup: ArmedWhaleSetup,
        timestamp: datetime,
        current_price: float,
        cross_market: CrossMarketContext,
    ) -> Optional[WhaleV2Signal]:
        blocked, _, regime_desc = self._is_time_blocked(timestamp)
        if blocked:
            return None
        regime_id, _, _ = NYCashOpenManager.get_regime(timestamp)

        if self.config.enforce_allowed_direction:
            ok_dir, _ = cross_market.direction_allowed(setup.direction)
            if not ok_dir:
                setup.status = "INVALIDATED"
                setup.status_reason = f"Direção {setup.direction} vetada pelo orquestrador"
                self._reject("ALLOWED_DIRECTION_VETO")
                return None

        # Para exaustão contra-fluxo, exige retenção mínima para não disparar em faca caindo
        elapsed = (timestamp - setup.armed_at).total_seconds()
        if setup.setup_kind == "EXHAUSTION_ABSORPTION" and elapsed < self.config.min_absorption_hold_seconds:
            return None

        ok_5m, broke_5m, desc_5m = self.structure.check_5m_no_breakout(setup.zone, setup.direction, setup.armed_at)
        if broke_5m:
            setup.status = "INVALIDATED"
            setup.status_reason = desc_5m
            self._reject("BREAKOUT_5M_INVALIDATED")
            return None

        ok_2m, desc_2m = self.structure.check_2m_choch(setup.direction, current_price)
        ok_delta, _, desc_delta = self.structure.check_delta_inversion(
            setup.direction,
            setup.armed_delta,
            setup.armed_at,
            timestamp,
            min_delta_flip=self.config.min_delta_flip_qty,
        )
        structure_confirmed = ok_5m and ok_2m and ok_delta
        if self.config.require_structure_confirmation and not structure_confirmed:
            return None

        score = 30
        reasons = [
            f"Zona SMC {setup.zone.zone_id} [{setup.zone.bottom:.0f}-{setup.zone.top:.0f}] "
            f"({setup.rel_pos}, dist={setup.dist_pts:.0f}pts) [+30]"
        ]

        cl = setup.cluster
        base_map = {"TIER_1_US": 30, "TIER_2_GLOBAL": 25, "TIER_3_DMA": 20, "OUTROS": 10}
        flow_pts = base_map.get(cl.tier, 10)
        flow_tags = [cl.magnitude, cl.role]
        if cl.total_quantity >= 1000:
            flow_pts += 10 if cl.tier in ("TIER_1_US", "TIER_2_GLOBAL") else 5
        if cl.role == "PASSIVE_ABSORBER" and cl.tier in ("TIER_1_US", "TIER_2_GLOBAL"):
            flow_pts += 5
        if regime_id == "NY_CASH_OPEN" and cl.tier == "TIER_1_US":
            flow_pts += self.config.ny_cash_open_tier1_bonus
            flow_tags.append("NY_OPEN_BOOST")
        # Teto de 40 pts para fluxo garante que nenhum lote isole Score 80 sem estrutura ou macro real
        flow_pts = min(40, flow_pts)
        score += flow_pts
        reasons.append(
            f"{cl.tier} ({cl.broker}) {cl.total_quantity} cts @ VWAP {cl.vwap_price:.0f} / POC {cl.poc_price:.0f} "
            f"[{' | '.join(flow_tags)}] [+{flow_pts}]"
        )

        if structure_confirmed:
            score += 20
            reasons.append(f"{desc_5m} + {desc_2m} + {desc_delta} [+20]")
        elif ok_5m and (ok_2m or ok_delta):
            score += 10
            reasons.append(f"Confirmação parcial: {desc_5m} | {desc_2m} | {desc_delta} [+10]")

        macro_pts, _, _, macro_desc = cross_market.evaluate_alignment(setup.direction)
        score += macro_pts
        if macro_pts > 0:
            reasons.append(f"{macro_desc} [+{macro_pts}]")

        if score < self.config.min_score:
            if not setup._score_below_min_logged:
                setup._score_below_min_logged = True
                self._reject("SCORE_BELOW_MIN")
            return None

        retest_px = setup.defense_price
        if setup.direction == "LONG":
            structural_stop = round_to_tick(retest_px - setup.zone.stop_pts, self.config.tick_size)
            defense_stop = round_to_tick(retest_px - self.config.defense_stop_pts, self.config.tick_size)
            take_profit = round_to_tick(retest_px + setup.zone.alvo_pts, self.config.tick_size)
        else:
            structural_stop = round_to_tick(retest_px + setup.zone.stop_pts, self.config.tick_size)
            defense_stop = round_to_tick(retest_px + self.config.defense_stop_pts, self.config.tick_size)
            take_profit = round_to_tick(retest_px - setup.zone.alvo_pts, self.config.tick_size)

        t1 = self.aggregator.get_tier1_summary(ref_time=timestamp, window_seconds=300.0)
        t1_vwap = t1.buy_vwap if setup.direction == "LONG" else t1.sell_vwap

        setup.status = "TRIGGERED"
        setup.status_reason = "Confirmado"
        self._last_trigger_by_key[(setup.zone.zone_id, setup.direction)] = timestamp

        sig_prefix = "WV2_FAST" if setup.setup_kind == "PASSIVE_DEFENSE_FAST" else "WV2"
        sig = WhaleV2Signal(
            signal_id=f"{sig_prefix}_{timestamp.strftime('%H%M%S')}_{cl.broker.upper()}_{setup.direction}",
            timestamp=timestamp,
            armed_at=setup.armed_at,
            broker=cl.broker,
            tier=cl.tier,
            role=cl.role,
            quantity=cl.total_quantity,
            magnitude=cl.magnitude,
            setup_kind=setup.setup_kind,
            direction=setup.direction,
            zone_id=setup.zone.zone_id,
            market_entry_price=round_to_tick(current_price, self.config.tick_size),
            retest_entry_price=retest_px,
            retest_low=setup.retest_low,
            retest_high=setup.retest_high,
            cluster_vwap=cl.vwap_price,
            cluster_poc=cl.poc_price,
            structural_stop=structural_stop,
            defense_stop=defense_stop,
            take_profit=take_profit,
            score=min(100, score),
            ny_regime=regime_desc,
            macro_details=macro_desc,
            reasons=reasons,
            tier1_net_qty=t1.net_qty,
            tier1_vwap=t1_vwap,
        )
        self.emitted_signals.append(sig)
        return sig

    def evaluate_market_state(
        self,
        timestamp: datetime,
        current_price: float,
        cross_market: CrossMarketContext,
    ) -> Tuple[List[WhaleV2Signal], List[ArmedWhaleSetup]]:
        """Avança a máquina de estados para todos os setups armados."""
        ts = normalize_timestamp(timestamp)
        triggered: List[WhaleV2Signal] = []
        closed_invalid: List[ArmedWhaleSetup] = []
        remaining: List[ArmedWhaleSetup] = []

        for setup in self.armed_setups:
            if setup.status != "ARMED":
                continue
            if ts > setup.expires_at:
                setup.status = "EXPIRED"
                setup.status_reason = f"Janela de confirmação ({self.config.confirm_window_seconds:.0f}s) expirada sem CHoCH/Delta"
                self._reject("CONFIRM_EXPIRED")
                closed_invalid.append(setup)
                continue
            if (setup.direction == "LONG" and current_price < setup.invalidation_price) or (
                setup.direction == "SHORT" and current_price > setup.invalidation_price
            ):
                setup.status = "INVALIDATED"
                setup.status_reason = f"Nível defendido rompido ({current_price:.0f} além de {setup.invalidation_price:.0f})"
                self._reject("DEFENSE_LEVEL_BROKEN")
                closed_invalid.append(setup)
                continue

            sig = self._score_and_build_signal(setup, ts, current_price, cross_market)
            if sig is not None:
                triggered.append(sig)
            elif setup.status == "INVALIDATED":
                closed_invalid.append(setup)
            else:
                remaining.append(setup)

        self.armed_setups = remaining
        return triggered, closed_invalid

    def on_trade(
        self,
        trade: NormalizedTapeTrade,
        cross_market: CrossMarketContext,
        update_structure: bool = True,
    ) -> Dict[str, List[Any]]:
        """
        Consome um negócio normalizado (CSV, Clipboard/F8 ou ProfitDLL).
        No modo híbrido ao vivo com DDE contínuo ativo, passe `update_structure=False`
        para evitar contagem dupla de Delta com as tags `AGRVOLC/AGRVOLV`.
        """
        if update_structure:
            self.structure.on_trade(trade.timestamp, trade.price, trade.quantity, trade.aggressor)

        clusters = self.aggregator.add_trade(trade)
        newly_armed: List[ArmedWhaleSetup] = []
        for cl in clusters:
            armed = self._arm_cluster(cl, trade.price, cross_market)
            if armed is not None:
                newly_armed.append(armed)

        triggered, invalidated = self.evaluate_market_state(trade.timestamp, trade.price, cross_market)
        return {
            "clusters": clusters,
            "armed": newly_armed,
            "signals": triggered,
            "invalidated": invalidated,
        }


def build_causal_hourly_zones(trades: Sequence[NormalizedTapeTrade], half_width_pts: float = 40.0) -> Dict[datetime, List[SMCZoneV2]]:
    """
    Constrói zonas proxy de suporte/resistência estritamente causais a partir da
    máxima e mínima de cada hora *já encerrada* (usado somente quando o usuário
    ativa `--auto-zones` no validador offline para CSVs de datas sem JSON 60m).
    """
    by_hour: Dict[datetime, List[float]] = {}
    for t in trades:
        h_key = t.timestamp.replace(minute=0, second=0, microsecond=0)
        mm = by_hour.get(h_key)
        if mm is None:
            by_hour[h_key] = [t.price, t.price]
        else:
            if t.price > mm[0]:
                mm[0] = t.price
            if t.price < mm[1]:
                mm[1] = t.price

    sorted_hours = sorted(by_hour.keys())
    schedule: Dict[datetime, List[SMCZoneV2]] = {}
    prior_highs: List[Tuple[datetime, float]] = []
    prior_lows: List[Tuple[datetime, float]] = []

    for h_key in sorted_hours:
        zones: List[SMCZoneV2] = []
        for ph_time, hi in prior_highs[-4:]:
            hi_r = round_to_tick(hi, 5.0)
            zones.append(
                SMCZoneV2(
                    zone_id=f"AUTO_H60_RES_{ph_time.strftime('%H%M')}_{int(hi_r)}",
                    zone_type="SUPPLY_RESISTENCIA",
                    top=hi_r + half_width_pts,
                    bottom=hi_r - half_width_pts,
                    ce_50=hi_r,
                    inversion_level=hi_r + half_width_pts + 50.0,
                )
            )
        for pl_time, lo in prior_lows[-4:]:
            lo_r = round_to_tick(lo, 5.0)
            zones.append(
                SMCZoneV2(
                    zone_id=f"AUTO_H60_SUP_{pl_time.strftime('%H%M')}_{int(lo_r)}",
                    zone_type="DEMAND_SUPORTE",
                    top=lo_r + half_width_pts,
                    bottom=lo_r - half_width_pts,
                    ce_50=lo_r,
                    inversion_level=lo_r - half_width_pts - 50.0,
                )
            )
        schedule[h_key] = zones
        hi_cur, lo_cur = by_hour[h_key]
        prior_highs.append((h_key, hi_cur))
        prior_lows.append((h_key, lo_cur))

    return schedule
