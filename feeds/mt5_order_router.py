"""
feeds/mt5_order_router.py
========================================================================================
Roteador de Ordens Nativo para MetaTrader 5 (B3) com Trava Física Fail-Closed.

Modos de operação (`RouterMode`):
  - `DRY_RUN`    : Executa todas as validações + `mt5.order_check()`, registra auditoria
                   em CSV e **NUNCA** chama `mt5.order_send()`.
  - `PAPER_LIVE` : Simulador local ao vivo sobre as cotações/ticks reais do terminal MT5
                   (ideal quando a corretora não disponibiliza conta Demo, como no BTG).
                   **NUNCA** chama `mt5.order_send()`, funciona com "Algo Trading"
                   desligado, acompanha o ciclo completo (pendente `ce_50`, fill
                   `TRADE_THROUGH` ou `TOUCH`, expiração, SL/TP, breakeven, custos B3,
                   circuit breaker e zeragem EOD) e persiste estado/trades em `data/`.
  - `DEMO_ONLY`  : (PADRÃO) Exige `account_info().trade_mode == ACCOUNT_TRADE_MODE_DEMO`
                   e bloqueia servidores com sufixo `-PRD`/`PROD`. Impossibilita envio
                   acidental para conta Real.
  - `REAL_1CT`   : Exige cumulativamente `mode=REAL_1CT`, `MT5_ALLOW_REAL_TRADING=true`
                   no ambiente/dotenv, flag explícita `confirm_real_cli=True` (`--confirm-real`)
                   e teto rígido de **1 contrato** (`volume <= 1`).

Guardrails ativos em todos os envios:
  1. Trava física de conta (`DEMO` vs `REAL`) e verificação de `terminal_info().trade_allowed`.
  2. Teto rígido de contratos (`max_contracts`).
  3. Idempotência por `signal_id` (evita reenvio do mesmo sinal).
  4. Exposição máxima simultânea: no máximo 1 ordem pendente OU 1 posição aberta (por `magic`).
  5. Validação de janela horária (`10:00–17:00 BRT`) e blackout da abertura de NY (`11:28–11:35`).
  6. Validação de spread L1 máximo, tick size (5 pts no WIN), geometria de Limit/SL/TP e `stops_level`.
  7. `mt5.order_check()` obrigatório antes de cada `mt5.order_send()`.
  8. Fallback automático de expiração `ORDER_TIME_SPECIFIED` -> `ORDER_TIME_DAY` (retcode `10022`),
     com cancelamento ativo em `order_expiry_minutes` (lendo também `order.time_setup` do broker).
  9. Circuit Breaker persistente no histórico real da corretora (`history_deals_get` por `magic`).
 10. Housekeeping de fim de dia: cancela pendentes às `17:45` e zera posições às `17:55 BRT`.
 11. Trilha de auditoria append-only em `data/execucoes_mt5.csv`.
========================================================================================
"""

from __future__ import annotations

import csv
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple

from core.contract import TZ_BRASILIA, get_asset_spec, round_to_tick
from feeds.mt5_provider import (
    MT5Provider,
    PROJECT_ROOT,
    _field,
    _parse_bool,
    _parse_optional_float,
    _parse_optional_int,
    default_session_start_for_ticker,
    ensure_brt,
    load_dotenv_file,
)

logger = logging.getLogger(__name__)

# Constantes oficiais MT5 (usadas como fallback em testes offline)
ACCOUNT_TRADE_MODE_DEMO = 0
ACCOUNT_TRADE_MODE_CONTEST = 1
ACCOUNT_TRADE_MODE_REAL = 2

TRADE_ACTION_DEAL = 1
TRADE_ACTION_PENDING = 5
TRADE_ACTION_SLTP = 6
TRADE_ACTION_REMOVE = 8

ORDER_TYPE_BUY = 0
ORDER_TYPE_SELL = 1
ORDER_TYPE_BUY_LIMIT = 2
ORDER_TYPE_SELL_LIMIT = 3

ORDER_FILLING_FOK = 0
ORDER_FILLING_IOC = 1
ORDER_FILLING_RETURN = 2

SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2
SYMBOL_TRADE_EXEMODE_EXCHANGE = 3

ORDER_TIME_GTC = 0
ORDER_TIME_DAY = 1
ORDER_TIME_SPECIFIED = 2

POSITION_TYPE_BUY = 0
POSITION_TYPE_SELL = 1

DEAL_ENTRY_OUT = 1
DEAL_ENTRY_INOUT = 2
DEAL_ENTRY_OUT_BY = 3

TRADE_RETCODE_REQUOTE = 10004
TRADE_RETCODE_PLACED = 10008
TRADE_RETCODE_DONE = 10009
TRADE_RETCODE_INVALID_EXPIRATION = 10022
TRADE_RETCODE_INVALID_FILL = 10030

_PRD_SERVER_TOKENS = ("-PRD", "_PRD", "PROD", "REAL", "LIVE")
_VALID_PAPER_FILL_MODES = ("TRADE_THROUGH", "TOUCH")
_VALID_PAPER_CHECK_MODES = ("ADVISORY", "STRICT", "OFF")
_LIVE_SEND_MODES = frozenset(("DEMO_ONLY", "REAL_1CT"))
_PAPER_STATE_VERSION = 1


class RouterMode(str, Enum):
    DRY_RUN = "DRY_RUN"
    PAPER_LIVE = "PAPER_LIVE"
    DEMO_ONLY = "DEMO_ONLY"
    REAL_1CT = "REAL_1CT"


def _parse_hhmm(raw: Optional[str], default: dt_time) -> dt_time:
    if not raw or ":" not in str(raw):
        return default
    try:
        parts = [int(p.strip()) for p in str(raw).strip().split(":")]
        return dt_time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
    except (ValueError, IndexError):
        return default


def _normalize_direction(direction: str) -> str:
    d = (direction or "").strip().upper()
    if d in ("LONG", "BUY", "COMPRA"):
        return "LONG"
    if d in ("SHORT", "SELL", "VENDA"):
        return "SHORT"
    raise ValueError(f"Direção inválida: {direction!r}")


def _int_field(obj: Any, name: str, default: int = -1) -> int:
    """Lê campo inteiro preservando `0` como valor válido (fallback apenas para `None`)."""
    val = _field(obj, name, None)
    if val is None:
        return default
    return int(val)


def _sanitize_comment(prefix: str, signal_id: str) -> str:
    """
    Normaliza o comentário de ordem para o limite seguro da API Python do MetaTrader 5.
    Na API oficial (`MetaTrader5` build 500+), comentários com >= 30 caracteres falham
    localmente em `order_check`/`order_send` com `(-2, 'Invalid "comment" argument')`.
    """
    clean = f"{prefix}:{signal_id}".replace(";", "_").replace("\n", "").replace("\r", "")
    return clean[:28]


def _client_last_error(client: Any, fallback: str = "") -> str:
    fn = getattr(client, "last_error", None)
    if callable(fn):
        try:
            err = fn()
            if err:
                return str(err)
        except Exception:
            pass
    return fallback


@dataclass
class RouterConfig:
    """Configuração de segurança e roteamento do `MT5OrderRouter`."""

    mode: RouterMode = RouterMode.DEMO_ONLY
    contracts: int = 1
    max_contracts: int = 1
    magic: int = 20261211
    order_expiry_minutes: int = 15
    max_daily_stops: int = 0  # 0 = desativado (sem limite diário de stops)
    max_daily_loss_brl: float = 0.0
    breakeven_trigger_pts: float = 0.0  # 0 = desativado (alvo/stop cheios); >0 move SL para entrada + offset
    breakeven_offset_pts: float = 0.0
    max_spread_pts: float = 10.0
    deviation_pts: int = 10
    entry_start: dt_time = dt_time(10, 0)
    entry_end: dt_time = dt_time(17, 0)
    ny_blackout_start: dt_time = dt_time(11, 28)
    ny_blackout_end: dt_time = dt_time(11, 35)
    cancel_pending_time: dt_time = dt_time(17, 45)
    flatten_time: dt_time = dt_time(17, 55)
    allow_real_trading: bool = False
    confirm_real_cli: bool = False
    audit_csv_path: Path = PROJECT_ROOT / "data" / "execucoes_mt5.csv"
    comment_prefix: str = "PYMT5_SG"
    paper_fill_mode: str = "TRADE_THROUGH"  # "TRADE_THROUGH" (conservador) | "TOUCH" (`last`)
    paper_cost_pts: float = 2.5  # custo B3 estimado ida-e-volta por trade em pontos
    paper_check_mode: str = "ADVISORY"  # "ADVISORY" (não trava sem margem) | "STRICT" | "OFF"
    paper_state_path: Path = PROJECT_ROOT / "data" / "paper_state_mt5.json"
    paper_trades_csv_path: Path = PROJECT_ROOT / "data" / "paper_trades_mt5.csv"
    skip_order_check_on_market: bool = False  # Fast-path Fase 1: evita round-trip order_check no disparo a mercado
    disable_ny_blackout: bool = False  # Usado apenas em DEMO Fase 1 para amostra sem viés de horário

    def __post_init__(self) -> None:
        if not isinstance(self.mode, RouterMode):
            self.mode = RouterMode(str(self.mode).strip().upper())
        self.contracts = int(self.contracts)
        self.max_contracts = max(1, int(self.max_contracts))
        self.magic = int(self.magic)
        self.order_expiry_minutes = max(1, int(self.order_expiry_minutes))
        self.max_daily_stops = max(0, int(self.max_daily_stops))
        self.max_daily_loss_brl = max(0.0, float(self.max_daily_loss_brl))
        self.breakeven_trigger_pts = max(0.0, float(self.breakeven_trigger_pts))
        self.breakeven_offset_pts = float(self.breakeven_offset_pts)
        self.max_spread_pts = max(0.0, float(self.max_spread_pts))
        self.deviation_pts = max(0, int(self.deviation_pts))
        self.audit_csv_path = Path(self.audit_csv_path)
        self.paper_fill_mode = str(self.paper_fill_mode or "TRADE_THROUGH").strip().upper()
        if self.paper_fill_mode not in _VALID_PAPER_FILL_MODES:
            raise ValueError(f"paper_fill_mode inválido: {self.paper_fill_mode!r}. Use {_VALID_PAPER_FILL_MODES}.")
        self.paper_check_mode = str(self.paper_check_mode or "ADVISORY").strip().upper()
        if self.paper_check_mode not in _VALID_PAPER_CHECK_MODES:
            raise ValueError(f"paper_check_mode inválido: {self.paper_check_mode!r}. Use {_VALID_PAPER_CHECK_MODES}.")
        self.paper_cost_pts = max(0.0, float(self.paper_cost_pts))
        self.paper_state_path = Path(self.paper_state_path)
        self.paper_trades_csv_path = Path(self.paper_trades_csv_path)

    @classmethod
    def from_env(
        cls,
        env_path: Optional[Path] = None,
        mode_override: Optional[str] = None,
        confirm_real_cli: bool = False,
    ) -> "RouterConfig":
        load_dotenv_file(env_path)
        raw_mode = (mode_override or os.getenv("MT5_ROUTER_MODE", "DEMO_ONLY")).strip().upper()
        audit_raw = os.getenv("MT5_AUDIT_CSV_PATH", "").strip()
        audit_path = Path(audit_raw) if audit_raw else (PROJECT_ROOT / "data" / "execucoes_mt5.csv")
        if not audit_path.is_absolute():
            audit_path = PROJECT_ROOT / audit_path

        raw_stops = _parse_optional_int(os.getenv("MT5_ROUTER_MAX_DAILY_STOPS"))
        raw_be = _parse_optional_float(os.getenv("MT5_BREAKEVEN_TRIGGER_PTS"))
        raw_be_off = _parse_optional_float(os.getenv("MT5_BREAKEVEN_OFFSET_PTS"))
        raw_paper_cost = _parse_optional_float(os.getenv("MT5_PAPER_COST_PTS"))
        p_state_raw = os.getenv("MT5_PAPER_STATE_PATH", "").strip()
        p_state_path = Path(p_state_raw) if p_state_raw else (PROJECT_ROOT / "data" / "paper_state_mt5.json")
        if not p_state_path.is_absolute():
            p_state_path = PROJECT_ROOT / p_state_path
        p_trades_raw = os.getenv("MT5_PAPER_TRADES_CSV_PATH", "").strip()
        p_trades_path = Path(p_trades_raw) if p_trades_raw else (PROJECT_ROOT / "data" / "paper_trades_mt5.csv")
        if not p_trades_path.is_absolute():
            p_trades_path = PROJECT_ROOT / p_trades_path

        return cls(
            mode=RouterMode(raw_mode),
            contracts=_parse_optional_int(os.getenv("MT5_ROUTER_CONTRACTS")) or 1,
            max_contracts=_parse_optional_int(os.getenv("MT5_ROUTER_MAX_CONTRACTS")) or 1,
            magic=_parse_optional_int(os.getenv("MT5_ROUTER_MAGIC")) or 20261211,
            order_expiry_minutes=_parse_optional_int(os.getenv("MT5_ORDER_EXPIRY_MINUTES")) or 15,
            max_daily_stops=0 if raw_stops is None else raw_stops,
            max_daily_loss_brl=_parse_optional_float(os.getenv("MT5_ROUTER_MAX_DAILY_LOSS_BRL")) or 0.0,
            breakeven_trigger_pts=0.0 if raw_be is None else raw_be,
            breakeven_offset_pts=0.0 if raw_be_off is None else raw_be_off,
            max_spread_pts=_parse_optional_float(os.getenv("MT5_ROUTER_MAX_SPREAD_PTS")) or 10.0,
            deviation_pts=_parse_optional_int(os.getenv("MT5_ROUTER_DEVIATION_PTS")) or 10,
            entry_start=_parse_hhmm(os.getenv("MT5_ENTRY_START"), dt_time(10, 0)),
            entry_end=_parse_hhmm(os.getenv("MT5_ENTRY_END"), dt_time(17, 0)),
            ny_blackout_start=_parse_hhmm(os.getenv("MT5_NY_BLACKOUT_START"), dt_time(11, 28)),
            ny_blackout_end=_parse_hhmm(os.getenv("MT5_NY_BLACKOUT_END"), dt_time(11, 35)),
            cancel_pending_time=_parse_hhmm(os.getenv("MT5_CANCEL_PENDING_TIME"), dt_time(17, 45)),
            flatten_time=_parse_hhmm(os.getenv("MT5_FLATTEN_TIME"), dt_time(17, 55)),
            allow_real_trading=_parse_bool(os.getenv("MT5_ALLOW_REAL_TRADING"), False),
            confirm_real_cli=bool(confirm_real_cli),
            audit_csv_path=audit_path,
            paper_fill_mode=os.getenv("MT5_PAPER_FILL_MODE", "TRADE_THROUGH").strip().upper() or "TRADE_THROUGH",
            paper_cost_pts=2.5 if raw_paper_cost is None else raw_paper_cost,
            paper_check_mode=os.getenv("MT5_PAPER_CHECK_MODE", "ADVISORY").strip().upper() or "ADVISORY",
            paper_state_path=p_state_path,
            paper_trades_csv_path=p_trades_path,
        )


@dataclass(frozen=True)
class OrderDecision:
    """Resultado auditável de qualquer tentativa de envio, cancelamento ou zeragem."""

    accepted: bool
    action: str  # "PENDING_SENT" | "DRY_RUN_OK" | "BLOCKED" | "REJECTED" | "CANCELLED" | "FLATTENED"
    reason: str
    symbol: str = ""
    direction: str = ""
    signal_id: str = ""
    ticket: Optional[int] = None
    retcode: Optional[int] = None
    price: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    volume: Optional[float] = None
    request: Optional[Dict[str, Any]] = None
    latency_ms: Optional[float] = None


class MT5OrderRouter:
    """Roteador determinístico e fail-closed sobre `MT5Provider`."""

    AUDIT_HEADERS = (
        "timestamp",
        "mode",
        "action",
        "accepted",
        "signal_id",
        "symbol",
        "direction",
        "volume",
        "price",
        "sl",
        "tp",
        "ticket",
        "retcode",
        "reason",
    )

    PAPER_TRADES_HEADERS = (
        "session_date",
        "ticket",
        "signal_id",
        "symbol",
        "direction",
        "volume",
        "magic",
        "fill_mode",
        "entry_price",
        "exit_price",
        "initial_sl",
        "final_sl",
        "tp",
        "created_at",
        "filled_at",
        "closed_at",
        "outcome",
        "gross_pts",
        "cost_pts",
        "net_pts",
        "point_value",
        "gross_brl",
        "net_brl",
        "fill_spread_pts",
        "mfe_pts",
        "mae_pts",
        "be_applied",
        "order_check_note",
    )

    def __init__(self, provider: MT5Provider, config: Optional[RouterConfig] = None):
        self.provider = provider
        self.config = config or RouterConfig.from_env()
        self._submitted_signal_ids: Set[str] = set()
        self._pending_deadlines: Dict[int, datetime] = {}
        self._paper_session_date: Optional[str] = None
        self._paper_next_ticket: int = 900001
        self._paper_orders: List[Dict[str, Any]] = []
        self._paper_positions: List[Dict[str, Any]] = []
        self._paper_closed: List[Dict[str, Any]] = []
        self._paper_last_tick_msc: Dict[str, int] = {}
        self._paper_last_quote: Dict[str, Tuple[float, float, float]] = {}
        self._paper_loaded_from_disk: bool = False
        self._symbol_meta_cache: Dict[str, Dict[str, Any]] = {}
        self._market_request_templates: Dict[str, Dict[str, Any]] = {}
        if self.config.mode == RouterMode.PAPER_LIVE:
            self._load_paper_state()

    def _is_paper(self) -> bool:
        return self.config.mode == RouterMode.PAPER_LIVE

    def _send_order_or_block(self, client: Any, request: Dict[str, Any]) -> Any:
        """Único ponto de chamada a `client.order_send()`, bloqueando modos simulados em runtime."""
        if self.config.mode.value not in _LIVE_SEND_MODES:
            raise RuntimeError(
                f"SAFETY_VIOLATION: tentativa bloqueada de chamar order_send() no modo {self.config.mode.value}."
            )
        return client.order_send(request)

    def _resolve_point_value(self, symbol_info: Any, symbol: str) -> float:
        tick_size = float(_field(symbol_info, "trade_tick_size", 0.0) or 0.0)
        tick_value = float(_field(symbol_info, "trade_tick_value", 0.0) or 0.0)
        if tick_size > 0.0 and tick_value > 0.0:
            return tick_value / tick_size
        return float(get_asset_spec(symbol).point_value)

    def _ensure_paper_session(self, ref_now: datetime) -> None:
        day_str = ensure_brt(ref_now).date().isoformat()
        if self._paper_session_date is None:
            self._paper_session_date = day_str
            return
        if self._paper_session_date != day_str:
            self._paper_session_date = day_str
            self._paper_orders.clear()
            self._paper_positions.clear()
            self._paper_closed.clear()
            self._paper_last_tick_msc.clear()
            self._paper_last_quote.clear()
            self._submitted_signal_ids.clear()
            self._pending_deadlines.clear()
            self._save_paper_state()

    def _load_paper_state(self, ref_now: Optional[datetime] = None) -> None:
        path = self.config.paper_state_path
        today_str = ensure_brt(ref_now or datetime.now(TZ_BRASILIA)).date().isoformat()
        if not path.is_file():
            self._paper_session_date = today_str
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Falha ao carregar estado PAPER_LIVE (%s): %s", path, exc)
            self._paper_session_date = today_str
            return
        if (
            not isinstance(payload, dict)
            or payload.get("magic") != self.config.magic
            or payload.get("session_date") != today_str
        ):
            self._paper_session_date = today_str
            return
        self._paper_session_date = today_str
        self._paper_next_ticket = max(900001, int(payload.get("next_ticket", 900001) or 900001))
        self._paper_orders = list(payload.get("orders") or [])
        self._paper_positions = list(payload.get("positions") or [])
        self._paper_closed = list(payload.get("closed") or [])
        self._paper_last_tick_msc = {str(k): int(v) for k, v in (payload.get("last_tick_msc") or {}).items()}
        for rec in (*self._paper_orders, *self._paper_positions, *self._paper_closed):
            sid = str(rec.get("signal_id") or "").strip()
            if sid:
                self._submitted_signal_ids.add(sid)
        for sid in payload.get("submitted_signal_ids") or ():
            if sid:
                self._submitted_signal_ids.add(str(sid))
        for order in self._paper_orders:
            try:
                self._pending_deadlines[int(order["ticket"])] = ensure_brt(datetime.fromisoformat(order["expires_at"]))
            except (KeyError, ValueError, TypeError):
                pass
        self._paper_loaded_from_disk = bool(self._paper_orders or self._paper_positions or self._paper_closed)

    def _save_paper_state(self) -> None:
        if not self._is_paper():
            return
        path = self.config.paper_state_path
        payload = {
            "version": _PAPER_STATE_VERSION,
            "session_date": self._paper_session_date,
            "magic": self.config.magic,
            "fill_mode": self.config.paper_fill_mode,
            "cost_pts": self.config.paper_cost_pts,
            "next_ticket": self._paper_next_ticket,
            "orders": self._paper_orders,
            "positions": self._paper_positions,
            "closed": self._paper_closed,
            "last_tick_msc": self._paper_last_tick_msc,
            "submitted_signal_ids": sorted(self._submitted_signal_ids),
        }
        tmp_path = path.with_suffix(f"{path.suffix}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError as exc:
            logger.warning("Falha ao persistir estado PAPER_LIVE (%s): %s", path, exc)

    def _append_paper_trade_csv(self, trade: Dict[str, Any]) -> None:
        path = self.config.paper_trades_csv_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.is_file() or path.stat().st_size == 0
            with path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh, delimiter=";")
                if is_new:
                    writer.writerow(self.PAPER_TRADES_HEADERS)
                writer.writerow(
                    [
                        trade["session_date"],
                        trade["ticket"],
                        trade["signal_id"],
                        trade["symbol"],
                        trade["direction"],
                        f"{float(trade['volume']):.0f}",
                        trade["magic"],
                        trade["fill_mode"],
                        f"{float(trade['entry_price']):.2f}",
                        f"{float(trade['exit_price']):.2f}",
                        f"{float(trade['initial_sl']):.2f}",
                        f"{float(trade['final_sl']):.2f}",
                        f"{float(trade['tp']):.2f}",
                        trade["created_at"],
                        trade["filled_at"],
                        trade["closed_at"],
                        trade["outcome"],
                        f"{float(trade['gross_pts']):.2f}",
                        f"{float(trade['cost_pts']):.2f}",
                        f"{float(trade['net_pts']):.2f}",
                        f"{float(trade['point_value']):.4f}",
                        f"{float(trade['gross_brl']):.2f}",
                        f"{float(trade['net_brl']):.2f}",
                        f"{float(trade['fill_spread_pts']):.2f}",
                        f"{float(trade['mfe_pts']):.2f}",
                        f"{float(trade['mae_pts']):.2f}",
                        bool(trade["be_applied"]),
                        trade.get("order_check_note", ""),
                    ]
                )
        except OSError as exc:
            logger.warning("Falha ao gravar trade CSV PAPER_LIVE (%s): %s", path, exc)

    def _paper_order_to_ns(self, order: Dict[str, Any]) -> SimpleNamespace:
        created_dt = ensure_brt(datetime.fromisoformat(order["created_at"]))
        setup_s = int(self.provider.brt_to_mt5_datetime(created_dt).timestamp())
        return SimpleNamespace(
            ticket=int(order["ticket"]),
            magic=int(order["magic"]),
            symbol=order["symbol"],
            volume=float(order["volume"]),
            price_open=float(order["price"]),
            sl=float(order["sl"]),
            tp=float(order["tp"]),
            type=ORDER_TYPE_BUY_LIMIT if order["direction"] == "LONG" else ORDER_TYPE_SELL_LIMIT,
            time_setup=setup_s,
            time_setup_msc=int(order.get("created_msc", setup_s * 1000)),
            comment=order.get("signal_id", ""),
        )

    def _paper_position_to_ns(self, pos: Dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(
            ticket=int(pos["ticket"]),
            magic=int(pos["magic"]),
            symbol=pos["symbol"],
            type=POSITION_TYPE_BUY if pos["direction"] == "LONG" else POSITION_TYPE_SELL,
            volume=float(pos["volume"]),
            price_open=float(pos["entry_price"]),
            price_current=float(pos.get("last_price", pos["entry_price"])),
            sl=float(pos["sl"]),
            tp=float(pos["tp"]),
            comment=pos.get("signal_id", ""),
        )

    def get_paper_summary(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Resumo seguro do estado virtual `PAPER_LIVE` da sessão corrente."""
        if not self._is_paper():
            return {}
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        self._ensure_paper_session(ref_now)
        gross_pts = sum(float(t["gross_pts"]) for t in self._paper_closed)
        net_pts = sum(float(t["net_pts"]) for t in self._paper_closed)
        gross_brl = sum(float(t["gross_brl"]) for t in self._paper_closed)
        net_brl = sum(float(t["net_brl"]) for t in self._paper_closed)
        wins = sum(1 for t in self._paper_closed if float(t["net_brl"]) > 0.0)
        stops = sum(1 for t in self._paper_closed if float(t["net_brl"]) < 0.0)
        return {
            "session_date": self._paper_session_date,
            "resumed": self._paper_loaded_from_disk,
            "pending_count": len(self._paper_orders),
            "open_count": len(self._paper_positions),
            "closed_count": len(self._paper_closed),
            "wins_count": wins,
            "stops_count": stops,
            "gross_pnl_pts": round(gross_pts, 2),
            "net_pnl_pts": round(net_pts, 2),
            "gross_pnl_brl": round(gross_brl, 2),
            "net_pnl_brl": round(net_brl, 2),
        }

    def _const(self, name: str, default: int) -> int:
        return self.provider._const(name, default)

    def _is_in_entry_window(self, now: datetime) -> Tuple[bool, str]:
        t = ensure_brt(now).time()
        if t < self.config.entry_start or t > self.config.entry_end:
            return (
                False,
                f"OUTSIDE_ENTRY_WINDOW: {t.strftime('%H:%M:%S')} fora de "
                f"{self.config.entry_start.strftime('%H:%M')}-{self.config.entry_end.strftime('%H:%M')}",
            )
        if not self.config.disable_ny_blackout and self.config.ny_blackout_start <= t <= self.config.ny_blackout_end:
            return (
                False,
                f"NY_OPEN_BLACKOUT: {t.strftime('%H:%M:%S')} dentro de "
                f"{self.config.ny_blackout_start.strftime('%H:%M')}-{self.config.ny_blackout_end.strftime('%H:%M')}",
            )
        return True, "OK"

    def validate_account_safety(self) -> Tuple[bool, str]:
        """
        Trava física fail-closed que impede envio acidental para conta Real.
        Deve retornar (True, 'OK') no arranque e antes de cada envio de ordem.
        """
        with self.provider._lock:
            client = self.provider._client
            if not self.provider._connected or client is None:
                return False, "MT5_NOT_CONNECTED: provedor MT5 não está inicializado."

            term = client.terminal_info()
            if term is None:
                return False, "TERMINAL_INFO_NONE: terminal MT5 não respondeu."
            if not bool(_field(term, "connected", False)):
                return False, "BROKER_DISCONNECTED: terminal MT5 desconectado da corretora."

            acct = client.account_info()
            if acct is None:
                return False, "ACCOUNT_INFO_NONE: nenhuma conta logada no terminal MT5."

            trade_mode = _field(acct, "trade_mode", None)
            server = str(_field(acct, "server", "") or "")
            login = _field(acct, "login", None)
            server_upper = server.upper()
            demo_code = self._const("ACCOUNT_TRADE_MODE_DEMO", ACCOUNT_TRADE_MODE_DEMO)
            real_code = self._const("ACCOUNT_TRADE_MODE_REAL", ACCOUNT_TRADE_MODE_REAL)

            if self.config.mode == RouterMode.DRY_RUN:
                return True, f"DRY_RUN_SAFE (conta={login}, servidor={server}, trade_mode={trade_mode})"

            if self.config.mode == RouterMode.PAPER_LIVE:
                algo_lbl = "ON" if bool(_field(term, "trade_allowed", False)) else "OFF"
                return (
                    True,
                    f"PAPER_LIVE_SAFE (conta={login}, servidor={server}, trade_mode={trade_mode}, "
                    f"algo_trading={algo_lbl}, fill={self.config.paper_fill_mode}, check={self.config.paper_check_mode})",
                )

            if self.config.mode == RouterMode.DEMO_ONLY:
                if trade_mode != demo_code:
                    mode_label = "REAL" if trade_mode == real_code else str(trade_mode)
                    return (
                        False,
                        f"PHYSICAL_LOCK_BLOCKED_NON_DEMO: conta {login} ({server}) é '{mode_label}' "
                        f"(trade_mode={trade_mode}). Modo DEMO_ONLY exige conta DEMO (trade_mode={demo_code}).",
                    )
                if any(tok in server_upper for tok in _PRD_SERVER_TOKENS):
                    return (
                        False,
                        f"PHYSICAL_LOCK_BLOCKED_PRD_SERVER: servidor '{server}' parece produção/real "
                        f"em modo DEMO_ONLY. Conecte ao servidor DEMO/HML da corretora.",
                    )
            elif self.config.mode == RouterMode.REAL_1CT:
                if not self.config.allow_real_trading:
                    return (
                        False,
                        "REAL_LOCK_ENV_MISSING: defina MT5_ALLOW_REAL_TRADING=true no .env para habilitar REAL_1CT.",
                    )
                if not self.config.confirm_real_cli:
                    return (
                        False,
                        "REAL_LOCK_CLI_MISSING: informe explicitamente a flag --confirm-real para habilitar REAL_1CT.",
                    )
                if self.config.max_contracts > 1:
                    return (
                        False,
                        f"REAL_1CT_CAP_EXCEEDED: max_contracts={self.config.max_contracts} > 1 no modo piloto REAL_1CT.",
                    )
                if trade_mode not in (demo_code, real_code):
                    return False, f"REAL_LOCK_UNKNOWN_MODE: trade_mode={trade_mode} não autorizado."
            else:
                return False, f"UNSUPPORTED_ROUTER_MODE: {self.config.mode}"

            if not bool(_field(term, "trade_allowed", False)):
                return False, "ALGO_TRADING_DISABLED: ative o botão 'Algo Trading' (verde) no terminal MT5."

            if not bool(_field(acct, "trade_allowed", True)):
                return False, f"ACCOUNT_TRADE_DISABLED: conta {login} não permite negociação."

            if self.config.mode == RouterMode.DEMO_ONLY:
                return True, f"DEMO_VERIFIED (conta={login}, servidor={server})"
            return True, f"REAL_1CT_UNLOCKED (conta={login}, servidor={server}, trade_mode={trade_mode})"

    def select_filling_mode(self, symbol_info: Any) -> int:
        """Escolhe filling mode compatível com a B3 (Exchange Execution -> ORDER_FILLING_RETURN)."""
        exemode = int(_field(symbol_info, "trade_exemode", SYMBOL_TRADE_EXEMODE_EXCHANGE) or 0)
        exch_code = self._const("SYMBOL_TRADE_EXEMODE_EXCHANGE", SYMBOL_TRADE_EXEMODE_EXCHANGE)
        ret_fill = self._const("ORDER_FILLING_RETURN", ORDER_FILLING_RETURN)
        ioc_fill = self._const("ORDER_FILLING_IOC", ORDER_FILLING_IOC)
        fok_fill = self._const("ORDER_FILLING_FOK", ORDER_FILLING_FOK)
        if exemode == exch_code:
            return ret_fill
        mask = int(_field(symbol_info, "filling_mode", 0) or 0)
        if mask & SYMBOL_FILLING_IOC:
            return ioc_fill
        if mask & SYMBOL_FILLING_FOK:
            return fok_fill
        return ret_fill

    def get_active_orders(self, symbol: str) -> Optional[List[Any]]:
        """Retorna ordens pendentes abertas pelo `magic` deste roteador (`None` em falha IPC)."""
        with self.provider._lock:
            resolved = self.provider.get_resolved_symbol(symbol)
            if self._is_paper():
                return [
                    self._paper_order_to_ns(o)
                    for o in self._paper_orders
                    if o["symbol"] == resolved and int(o["magic"]) == self.config.magic
                ]
            resolved = self.provider.ensure_symbol(symbol)
            client = self.provider._client
            if not resolved or client is None:
                return None
            orders = client.orders_get(symbol=resolved)
            if orders is None:
                return None
            return [o for o in orders if _int_field(o, "magic", -1) == self.config.magic]

    def get_open_positions(self, symbol: str) -> Optional[List[Any]]:
        """Retorna posições abertas pertencentes ao `magic` deste roteador (`None` em falha IPC)."""
        with self.provider._lock:
            resolved = self.provider.get_resolved_symbol(symbol)
            if self._is_paper():
                return [
                    self._paper_position_to_ns(p)
                    for p in self._paper_positions
                    if p["symbol"] == resolved and int(p["magic"]) == self.config.magic
                ]
            resolved = self.provider.ensure_symbol(symbol)
            client = self.provider._client
            if not resolved or client is None:
                return None
            positions = client.positions_get(symbol=resolved)
            if positions is None:
                return None
            return [p for p in positions if _int_field(p, "magic", -1) == self.config.magic]

    def get_daily_broker_stats(self, symbol: str, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Lê histórico real de negócios encerrados hoje no broker (ou livro virtual em `PAPER_LIVE`)."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        if self._is_paper():
            with self.provider._lock:
                summary = self.get_paper_summary(now=ref_now)
                return {
                    "ok": True,
                    "stops_count": summary["stops_count"],
                    "wins_count": summary["wins_count"],
                    "closed_count": summary["closed_count"],
                    "net_pnl_brl": summary["net_pnl_brl"],
                    "gross_pnl_pts": summary["gross_pnl_pts"],
                    "net_pnl_pts": summary["net_pnl_pts"],
                    "gross_pnl_brl": summary["gross_pnl_brl"],
                }
        session_start = datetime.combine(ref_now.date(), default_session_start_for_ticker(symbol), tzinfo=TZ_BRASILIA)
        with self.provider._lock:
            client = self.provider._client
            if not self.provider._connected or client is None:
                return {"ok": False, "stops_count": 0, "wins_count": 0, "closed_count": 0, "net_pnl_brl": 0.0}
            deals = client.history_deals_get(
                self.provider.brt_to_mt5_datetime(session_start),
                self.provider.brt_to_mt5_datetime(ref_now + timedelta(minutes=1)),
            )
        if deals is None:
            return {"ok": False, "stops_count": 0, "wins_count": 0, "closed_count": 0, "net_pnl_brl": 0.0}

        closing_entries = {
            self._const("DEAL_ENTRY_OUT", DEAL_ENTRY_OUT),
            self._const("DEAL_ENTRY_INOUT", DEAL_ENTRY_INOUT),
            self._const("DEAL_ENTRY_OUT_BY", DEAL_ENTRY_OUT_BY),
        }
        stops = 0
        wins = 0
        closed = 0
        net_pnl = 0.0
        for dl in deals:
            if _int_field(dl, "magic", -1) != self.config.magic:
                continue
            if _int_field(dl, "entry", -1) not in closing_entries:
                continue
            pnl = (
                float(_field(dl, "profit", 0.0) or 0.0)
                + float(_field(dl, "commission", 0.0) or 0.0)
                + float(_field(dl, "swap", 0.0) or 0.0)
                + float(_field(dl, "fee", 0.0) or 0.0)
            )
            closed += 1
            net_pnl += pnl
            if pnl < 0.0:
                stops += 1
            elif pnl > 0.0:
                wins += 1

        return {
            "ok": True,
            "stops_count": stops,
            "wins_count": wins,
            "closed_count": closed,
            "net_pnl_brl": round(net_pnl, 2),
        }

    def _audit(self, decision: OrderDecision, now: datetime) -> OrderDecision:
        try:
            path = self.config.audit_csv_path
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.is_file() or path.stat().st_size == 0
            with path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh, delimiter=";")
                if is_new:
                    writer.writerow(self.AUDIT_HEADERS)
                writer.writerow(
                    [
                        ensure_brt(now).isoformat(),
                        self.config.mode.value,
                        decision.action,
                        decision.accepted,
                        decision.signal_id,
                        decision.symbol,
                        decision.direction,
                        "" if decision.volume is None else f"{decision.volume:.0f}",
                        "" if decision.price is None else f"{decision.price:.2f}",
                        "" if decision.sl is None else f"{decision.sl:.2f}",
                        "" if decision.tp is None else f"{decision.tp:.2f}",
                        "" if decision.ticket is None else str(decision.ticket),
                        "" if decision.retcode is None else str(decision.retcode),
                        decision.reason,
                    ]
                )
        except OSError as exc:
            logger.warning("Falha ao gravar auditoria CSV (%s): %s", self.config.audit_csv_path, exc)
        return decision

    def place_limit_order(
        self,
        signal_id: str,
        symbol: str,
        direction: str,
        limit_price: float,
        stop_price: float,
        target_price: float,
        volume: Optional[int] = None,
        expiry_minutes: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> OrderDecision:
        """Valida todas as travas físicas/operacionais e pendura ordem limitada com SL/TP no servidor MT5."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        if self._is_paper():
            self._ensure_paper_session(ref_now)
        sig_key = (signal_id or "").strip()
        req_vol = int(self.config.contracts if volume is None else volume)
        exp_min = int(self.config.order_expiry_minutes if expiry_minutes is None else expiry_minutes)

        try:
            norm_dir = _normalize_direction(direction)
        except ValueError as exc:
            return self._audit(OrderDecision(False, "BLOCKED", str(exc), symbol, direction, sig_key), ref_now)

        def block(reason: str, sym: str = symbol, px: float = limit_price, sl_v: float = stop_price, tp_v: float = target_price) -> OrderDecision:
            return self._audit(
                OrderDecision(False, "BLOCKED", reason, sym, norm_dir, sig_key, price=px, sl=sl_v, tp=tp_v, volume=float(req_vol)),
                ref_now,
            )

        if not sig_key:
            return block("EMPTY_SIGNAL_ID: signal_id obrigatório para idempotência.")
        if sig_key in self._submitted_signal_ids:
            return block(f"DUPLICATE_SIGNAL: '{sig_key}' já foi processado nesta sessão.")

        if req_vol <= 0:
            return block(f"INVALID_VOLUME: volume={req_vol} deve ser >= 1.")
        if req_vol > self.config.max_contracts:
            return block(f"MAX_CONTRACTS_EXCEEDED: solicitado={req_vol} > teto={self.config.max_contracts}.")
        if self.config.mode == RouterMode.REAL_1CT and req_vol > 1:
            return block(f"REAL_1CT_VOLUME_LOCK: modo REAL_1CT permite estritamente 1 contrato (solicitado={req_vol}).")

        win_ok, win_reason = self._is_in_entry_window(ref_now)
        if not win_ok:
            return block(win_reason)

        safe_ok, safe_reason = self.validate_account_safety()
        if not safe_ok:
            return block(safe_reason)

        with self.provider._lock:
            resolved = self.provider.ensure_symbol(symbol)
            client = self.provider._client
            if not resolved or client is None:
                return block(f"SYMBOL_UNAVAILABLE: {self.provider.last_error}")

            info = client.symbol_info(resolved)
            tick_size = float(_field(info, "trade_tick_size", 5.0) or 5.0)
            point = float(_field(info, "point", 1.0) or 1.0)
            stops_level = int(_field(info, "trade_stops_level", 0) or 0)
            min_stop_dist = stops_level * point

            px = round_to_tick(float(limit_price), tick_size)
            sl_v = round_to_tick(float(stop_price), tick_size)
            tp_v = round_to_tick(float(target_price), tick_size)

            snap = self.provider.get_quote_snapshot(resolved)
            if snap is None or snap.bid is None or snap.ask is None or snap.bid <= 0.0 or snap.ask < snap.bid:
                return block("INVALID_QUOTES: Bid/Ask ausentes ou inválidos no MT5.", resolved, px, sl_v, tp_v)
            spread = snap.ask - snap.bid
            if spread > self.config.max_spread_pts:
                return block(f"WIDE_SPREAD: spread={spread:.2f} > max={self.config.max_spread_pts:.2f}.", resolved, px, sl_v, tp_v)

            is_long = norm_dir == "LONG"
            if is_long:
                if px >= snap.ask:
                    return block(f"LIMIT_ALREADY_CROSSED: BUY_LIMIT {px:.2f} >= ask {snap.ask:.2f}.", resolved, px, sl_v, tp_v)
                if not (sl_v < px < tp_v):
                    return block(f"INVALID_BRACKET: LONG exige sl({sl_v:.2f}) < px({px:.2f}) < tp({tp_v:.2f}).", resolved, px, sl_v, tp_v)
                if min_stop_dist > 0 and ((snap.ask - px) < min_stop_dist or (px - sl_v) < min_stop_dist or (tp_v - px) < min_stop_dist):
                    return block(f"STOPS_LEVEL_VIOLATION: distância mínima do broker={min_stop_dist:.2f}.", resolved, px, sl_v, tp_v)
                order_type = self._const("ORDER_TYPE_BUY_LIMIT", ORDER_TYPE_BUY_LIMIT)
            else:
                if px <= snap.bid:
                    return block(f"LIMIT_ALREADY_CROSSED: SELL_LIMIT {px:.2f} <= bid {snap.bid:.2f}.", resolved, px, sl_v, tp_v)
                if not (tp_v < px < sl_v):
                    return block(f"INVALID_BRACKET: SHORT exige tp({tp_v:.2f}) < px({px:.2f}) < sl({sl_v:.2f}).", resolved, px, sl_v, tp_v)
                if min_stop_dist > 0 and ((px - snap.bid) < min_stop_dist or (sl_v - px) < min_stop_dist or (px - tp_v) < min_stop_dist):
                    return block(f"STOPS_LEVEL_VIOLATION: distância mínima do broker={min_stop_dist:.2f}.", resolved, px, sl_v, tp_v)
                order_type = self._const("ORDER_TYPE_SELL_LIMIT", ORDER_TYPE_SELL_LIMIT)

            active_orders = self.get_active_orders(resolved)
            if active_orders is None:
                return block("ORDERS_GET_FAILED: falha ao consultar ordens abertas (fail-closed).", resolved, px, sl_v, tp_v)
            if len(active_orders) > 0:
                return block(f"EXISTING_PENDING_ORDER: já existe {len(active_orders)} ordem pendente (magic={self.config.magic}).", resolved, px, sl_v, tp_v)

            open_positions = self.get_open_positions(resolved)
            if open_positions is None:
                return block("POSITIONS_GET_FAILED: falha ao consultar posições abertas (fail-closed).", resolved, px, sl_v, tp_v)
            if len(open_positions) > 0:
                return block(f"EXISTING_OPEN_POSITION: já existe {len(open_positions)} posição aberta (magic={self.config.magic}).", resolved, px, sl_v, tp_v)

            if self.config.max_daily_stops > 0 or self.config.max_daily_loss_brl > 0.0:
                stats = self.get_daily_broker_stats(resolved, now=ref_now)
                if not stats["ok"]:
                    return block("DEALS_HISTORY_FAILED: falha ao validar circuit breaker no histórico MT5 (fail-closed).", resolved, px, sl_v, tp_v)
                if self.config.max_daily_stops > 0 and stats["stops_count"] >= self.config.max_daily_stops:
                    return block(
                        f"CIRCUIT_BREAKER_STOPS: {stats['stops_count']}/{self.config.max_daily_stops} stops hoje.",
                        resolved, px, sl_v, tp_v,
                    )
                if self.config.max_daily_loss_brl > 0.0 and stats["net_pnl_brl"] <= -self.config.max_daily_loss_brl:
                    return block(
                        f"CIRCUIT_BREAKER_LOSS: PnL diário R$ {stats['net_pnl_brl']:.2f} <= -R$ {self.config.max_daily_loss_brl:.2f}.",
                        resolved, px, sl_v, tp_v,
                    )

            exp_dt = ref_now + timedelta(minutes=exp_min)
            exp_epoch = int(self.provider.brt_to_mt5_datetime(exp_dt).timestamp())
            filling = self.select_filling_mode(info)
            request: Dict[str, Any] = {
                "action": self._const("TRADE_ACTION_PENDING", TRADE_ACTION_PENDING),
                "symbol": resolved,
                "volume": float(req_vol),
                "type": order_type,
                "price": px,
                "sl": sl_v,
                "tp": tp_v,
                "deviation": self.config.deviation_pts,
                "magic": self.config.magic,
                "comment": _sanitize_comment(self.config.comment_prefix, sig_key),
                "type_time": self._const("ORDER_TIME_SPECIFIED", ORDER_TIME_SPECIFIED),
                "type_filling": filling,
                "expiration": exp_epoch,
            }

            done_code = self._const("TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)
            placed_code = self._const("TRADE_RETCODE_PLACED", TRADE_RETCODE_PLACED)
            inv_exp = self._const("TRADE_RETCODE_INVALID_EXPIRATION", TRADE_RETCODE_INVALID_EXPIRATION)
            run_check = (not self._is_paper()) or (self.config.paper_check_mode != "OFF")
            chk_code: Optional[int] = None
            chk_ok = True
            chk_note = "OFF"
            if run_check:
                check_res = client.order_check(request)
                chk_code = _int_field(check_res, "retcode", -1) if check_res is not None else -1
                if chk_code == inv_exp:
                    request["type_time"] = self._const("ORDER_TIME_DAY", ORDER_TIME_DAY)
                    request.pop("expiration", None)
                    check_res = client.order_check(request)
                    chk_code = _int_field(check_res, "retcode", -1) if check_res is not None else -1
                chk_ok = check_res is not None and chk_code in (0, done_code, placed_code)
                if chk_ok:
                    chk_note = f"OK({chk_code})"
                else:
                    chk_msg = str(_field(check_res, "comment", "") or _client_last_error(client, self.provider.last_error))
                    chk_note = f"WARN({chk_code}:{chk_msg})"
                    if (not self._is_paper()) or self.config.paper_check_mode == "STRICT":
                        return self._audit(
                            OrderDecision(
                                False, "REJECTED", f"ORDER_CHECK_FAILED (retcode={chk_code}): {chk_msg}",
                                resolved, norm_dir, sig_key, retcode=chk_code, price=px, sl=sl_v, tp=tp_v, volume=float(req_vol), request=request,
                            ),
                            ref_now,
                        )

            if self.config.mode == RouterMode.DRY_RUN:
                self._submitted_signal_ids.add(sig_key)
                return self._audit(
                    OrderDecision(
                        True, "DRY_RUN_OK", f"order_check aprovado (retcode={chk_code}); envio suprimido em DRY_RUN.",
                        resolved, norm_dir, sig_key, retcode=chk_code, price=px, sl=sl_v, tp=tp_v, volume=float(req_vol), request=request,
                    ),
                    ref_now,
                )

            if self._is_paper():
                raw_tick = client.symbol_info_tick(resolved)
                snap_msc = int(_field(raw_tick, "time_msc", 0) or 0) if raw_tick is not None else 0
                if snap_msc <= 0:
                    snap_msc = int(self.provider.brt_to_mt5_datetime(ref_now).timestamp() * 1000)
                ticket = self._paper_next_ticket
                self._paper_next_ticket += 1
                self._paper_orders.append(
                    {
                        "ticket": ticket,
                        "signal_id": sig_key,
                        "symbol": resolved,
                        "direction": norm_dir,
                        "volume": float(req_vol),
                        "price": float(px),
                        "sl": float(sl_v),
                        "tp": float(tp_v),
                        "magic": self.config.magic,
                        "point_value": self._resolve_point_value(info, resolved),
                        "created_at": ref_now.isoformat(),
                        "expires_at": exp_dt.isoformat(),
                        "created_msc": snap_msc,
                        "order_check_note": chk_note,
                        "touch_seen": False,
                    }
                )
                self._paper_last_tick_msc[resolved] = max(self._paper_last_tick_msc.get(resolved, 0), snap_msc)
                self._paper_last_quote[resolved] = (
                    float(snap.bid or 0.0),
                    float(snap.ask or 0.0),
                    float(snap.last or 0.0),
                )
                self._submitted_signal_ids.add(sig_key)
                self._pending_deadlines[ticket] = exp_dt
                self._save_paper_state()
                return self._audit(
                    OrderDecision(
                        True,
                        "PAPER_PENDING",
                        f"Ordem virtual registrada ({self.config.paper_fill_mode}, expira {exp_dt.strftime('%H:%M:%S')}, order_check={chk_note}).",
                        resolved,
                        norm_dir,
                        sig_key,
                        ticket=ticket,
                        retcode=chk_code,
                        price=px,
                        sl=sl_v,
                        tp=tp_v,
                        volume=float(req_vol),
                        request=request,
                    ),
                    ref_now,
                )

            send_res = self._send_order_or_block(client, request)
            snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1
            if snd_code == inv_exp and "expiration" in request:
                request["type_time"] = self._const("ORDER_TIME_DAY", ORDER_TIME_DAY)
                request.pop("expiration", None)
                send_res = self._send_order_or_block(client, request)
                snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1

            ticket_raw = _field(send_res, "order", None) if send_res is not None else None
            ticket = int(ticket_raw) if ticket_raw else None
            if send_res is None or snd_code not in (done_code, placed_code):
                snd_msg = str(_field(send_res, "comment", "") or _client_last_error(client, self.provider.last_error))
                return self._audit(
                    OrderDecision(
                        False, "REJECTED", f"ORDER_SEND_FAILED (retcode={snd_code}): {snd_msg}",
                        resolved, norm_dir, sig_key, ticket=ticket, retcode=snd_code, price=px, sl=sl_v, tp=tp_v, volume=float(req_vol), request=request,
                    ),
                    ref_now,
                )

            self._submitted_signal_ids.add(sig_key)
            if ticket is not None:
                self._pending_deadlines[ticket] = exp_dt
            return self._audit(
                OrderDecision(
                    True,
                    "PENDING_SENT",
                    f"Ordem limitada enviada (expira {exp_dt.strftime('%H:%M:%S')}, retcode={snd_code}).",
                    resolved,
                    norm_dir,
                    sig_key,
                    ticket=ticket,
                    retcode=snd_code,
                    price=px,
                    sl=sl_v,
                    tp=tp_v,
                    volume=float(req_vol),
                    request=request,
                ),
                ref_now,
            )

    def _select_market_filling_candidates(self, symbol_info: Any) -> List[int]:
        """
        Determina a ordem de `type_filling` para `TRADE_ACTION_DEAL` respeitando
        `symbol_info.filling_mode` (bitmask FOK=1 / IOC=2) e preservando fallback
        completo `RETURN -> IOC -> FOK` em caso de `retcode == 10030`.
        Não altera `select_filling_mode()` usado por `place_limit_order()`.
        """
        ret_fill = self._const("ORDER_FILLING_RETURN", ORDER_FILLING_RETURN)
        ioc_fill = self._const("ORDER_FILLING_IOC", ORDER_FILLING_IOC)
        fok_fill = self._const("ORDER_FILLING_FOK", ORDER_FILLING_FOK)
        mask = int(_field(symbol_info, "filling_mode", 0) or 0) if symbol_info is not None else 0

        ordered: List[int] = []
        if mask & SYMBOL_FILLING_IOC:
            ordered.append(ioc_fill)
        if mask & SYMBOL_FILLING_FOK:
            ordered.append(fok_fill)
        for fb in (ret_fill, ioc_fill, fok_fill):
            if fb not in ordered:
                ordered.append(fb)
        return ordered

    def prepare_market_template(self, symbol: str) -> bool:
        """
        Pré-aloca o dicionário base de requisição a mercado (`TRADE_ACTION_DEAL`) e cacheia
        metadados do símbolo (`tick_size`, `point`, `stops_level`, `filling`, `point_value`)
        para eliminar chamadas IPC desnecessárias no milissegundo do disparo (Seção 3.1).
        """
        with self.provider._lock:
            resolved = self.provider.ensure_symbol(symbol)
            client = self.provider._client
            if not resolved or client is None:
                return False
            info = client.symbol_info(resolved)
            tick_size = float(_field(info, "trade_tick_size", 5.0) or 5.0)
            point = float(_field(info, "point", 1.0) or 1.0)
            stops_level = int(_field(info, "trade_stops_level", 0) or 0)
            filling_candidates = self._select_market_filling_candidates(info)
            filling = filling_candidates[0]
            point_value = self._resolve_point_value(info, resolved)

            meta = {
                "resolved": resolved,
                "tick_size": tick_size,
                "point": point,
                "min_stop_dist": stops_level * point,
                "filling": filling,
                "filling_candidates": filling_candidates,
                "point_value": point_value,
            }
            self._symbol_meta_cache[symbol.strip().upper()] = meta
            self._symbol_meta_cache[resolved] = meta
            self._market_request_templates[resolved] = {
                "action": self._const("TRADE_ACTION_DEAL", TRADE_ACTION_DEAL),
                "symbol": resolved,
                "volume": float(self.config.contracts),
                "type": self._const("ORDER_TYPE_BUY", ORDER_TYPE_BUY),
                "price": 0.0,
                "sl": 0.0,
                "tp": 0.0,
                "deviation": self.config.deviation_pts,
                "magic": self.config.magic,
                "comment": "",
                "type_time": self._const("ORDER_TIME_DAY", ORDER_TIME_DAY),
                "type_filling": filling,
            }
            return True

    def place_market_order(
        self,
        signal_id: str,
        symbol: str,
        direction: str,
        stop_price: float,
        target_price: float,
        volume: Optional[int] = None,
        now: Optional[datetime] = None,
        quote_bid: Optional[float] = None,
        quote_ask: Optional[float] = None,
        quote_last: Optional[float] = None,
    ) -> OrderDecision:
        """
        Envia ordem A MERCADO (`TRADE_ACTION_DEAL`) com SL/TP usando dicionário base pré-alocado,
        preservando todas as travas físicas fail-closed (`DEMO_ONLY`/`REAL_1CT`/`PAPER_LIVE`/`DRY_RUN`).
        """
        t_perf_start = time.perf_counter()
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        if self._is_paper():
            self._ensure_paper_session(ref_now)
        sig_key = (signal_id or "").strip()
        req_vol = int(self.config.contracts if volume is None else volume)

        def elapsed_ms() -> float:
            return round((time.perf_counter() - t_perf_start) * 1000.0, 2)

        try:
            norm_dir = _normalize_direction(direction)
        except ValueError as exc:
            return self._audit(
                OrderDecision(False, "BLOCKED", str(exc), symbol, direction, sig_key, latency_ms=elapsed_ms()),
                ref_now,
            )

        def block(reason: str, sym: str = symbol, px: Optional[float] = None, sl_v: float = stop_price, tp_v: float = target_price) -> OrderDecision:
            return self._audit(
                OrderDecision(
                    False, "BLOCKED", reason, sym, norm_dir, sig_key,
                    price=px, sl=sl_v, tp=tp_v, volume=float(req_vol), latency_ms=elapsed_ms(),
                ),
                ref_now,
            )

        if not sig_key:
            return block("EMPTY_SIGNAL_ID: signal_id obrigatório para idempotência.")
        if sig_key in self._submitted_signal_ids:
            return block(f"DUPLICATE_SIGNAL: '{sig_key}' já foi processado nesta sessão.")
        if req_vol <= 0:
            return block(f"INVALID_VOLUME: volume={req_vol} deve ser >= 1.")
        if req_vol > self.config.max_contracts:
            return block(f"MAX_CONTRACTS_EXCEEDED: solicitado={req_vol} > teto={self.config.max_contracts}.")
        if self.config.mode == RouterMode.REAL_1CT and req_vol > 1:
            return block(f"REAL_1CT_VOLUME_LOCK: modo REAL_1CT permite estritamente 1 contrato (solicitado={req_vol}).")

        win_ok, win_reason = self._is_in_entry_window(ref_now)
        if not win_ok:
            return block(win_reason)

        safe_ok, safe_reason = self.validate_account_safety()
        if not safe_ok:
            return block(safe_reason)

        with self.provider._lock:
            sym_key = (symbol or "").strip().upper()
            meta = self._symbol_meta_cache.get(sym_key)
            if meta is None:
                if not self.prepare_market_template(symbol):
                    return block(f"SYMBOL_UNAVAILABLE: {self.provider.last_error}")
                meta = self._symbol_meta_cache.get(sym_key)
            assert meta is not None

            resolved = meta["resolved"]
            client = self.provider._client
            if client is None:
                return block("MT5_NOT_CONNECTED: cliente MT5 indisponível.", resolved)

            tick_size = float(meta["tick_size"])
            min_stop_dist = float(meta["min_stop_dist"])
            point_value = float(meta["point_value"])

            # Lê Bid/Ask fresco (usa quote injetada ou consulta rápida symbol_info_tick)
            bid = quote_bid
            ask = quote_ask
            last_px = quote_last
            if bid is None or ask is None or bid <= 0.0 or ask <= 0.0:
                raw_tick = client.symbol_info_tick(resolved)
                if raw_tick is not None:
                    bid = float(_field(raw_tick, "bid", 0.0) or 0.0)
                    ask = float(_field(raw_tick, "ask", 0.0) or 0.0)
                    last_px = float(_field(raw_tick, "last", 0.0) or 0.0)
            if bid is None or ask is None or bid <= 0.0 or ask < bid:
                return block("INVALID_QUOTES: Bid/Ask ausentes ou inválidos no MT5.", resolved)

            spread = ask - bid
            if spread > self.config.max_spread_pts:
                return block(f"WIDE_SPREAD: spread={spread:.2f} > max={self.config.max_spread_pts:.2f}.", resolved)

            is_long = norm_dir == "LONG"
            px = round_to_tick(float(ask if is_long else bid), tick_size)
            sl_v = round_to_tick(float(stop_price), tick_size)
            tp_v = round_to_tick(float(target_price), tick_size)

            if is_long:
                if not (sl_v < px < tp_v):
                    return block(f"INVALID_BRACKET: LONG exige sl({sl_v:.2f}) < px({px:.2f}) < tp({tp_v:.2f}).", resolved, px, sl_v, tp_v)
                if min_stop_dist > 0 and ((px - sl_v) < min_stop_dist or (tp_v - px) < min_stop_dist):
                    return block(f"STOPS_LEVEL_VIOLATION: distância mínima do broker={min_stop_dist:.2f}.", resolved, px, sl_v, tp_v)
                order_type = self._const("ORDER_TYPE_BUY", ORDER_TYPE_BUY)
            else:
                if not (tp_v < px < sl_v):
                    return block(f"INVALID_BRACKET: SHORT exige tp({tp_v:.2f}) < px({px:.2f}) < sl({sl_v:.2f}).", resolved, px, sl_v, tp_v)
                if min_stop_dist > 0 and ((sl_v - px) < min_stop_dist or (px - tp_v) < min_stop_dist):
                    return block(f"STOPS_LEVEL_VIOLATION: distância mínima do broker={min_stop_dist:.2f}.", resolved, px, sl_v, tp_v)
                order_type = self._const("ORDER_TYPE_SELL", ORDER_TYPE_SELL)

            active_orders = self.get_active_orders(resolved)
            if active_orders is None:
                return block("ORDERS_GET_FAILED: falha ao consultar ordens abertas (fail-closed).", resolved, px, sl_v, tp_v)
            if len(active_orders) > 0:
                return block(f"EXISTING_PENDING_ORDER: já existe {len(active_orders)} ordem pendente (magic={self.config.magic}).", resolved, px, sl_v, tp_v)

            open_positions = self.get_open_positions(resolved)
            if open_positions is None:
                return block("POSITIONS_GET_FAILED: falha ao consultar posições abertas (fail-closed).", resolved, px, sl_v, tp_v)
            if len(open_positions) > 0:
                return block(f"EXISTING_OPEN_POSITION: já existe {len(open_positions)} posição aberta (magic={self.config.magic}).", resolved, px, sl_v, tp_v)

            if self.config.max_daily_stops > 0 or self.config.max_daily_loss_brl > 0.0:
                stats = self.get_daily_broker_stats(resolved, now=ref_now)
                if not stats["ok"]:
                    return block("DEALS_HISTORY_FAILED: falha ao validar circuit breaker no histórico MT5 (fail-closed).", resolved, px, sl_v, tp_v)
                if self.config.max_daily_stops > 0 and stats["stops_count"] >= self.config.max_daily_stops:
                    return block(
                        f"CIRCUIT_BREAKER_STOPS: {stats['stops_count']}/{self.config.max_daily_stops} stops hoje.",
                        resolved, px, sl_v, tp_v,
                    )
                if self.config.max_daily_loss_brl > 0.0 and stats["net_pnl_brl"] <= -self.config.max_daily_loss_brl:
                    return block(
                        f"CIRCUIT_BREAKER_LOSS: PnL diário R$ {stats['net_pnl_brl']:.2f} <= -R$ {self.config.max_daily_loss_brl:.2f}.",
                        resolved, px, sl_v, tp_v,
                    )

            # Atualiza o dicionário pré-alocado in-place (zero alocação de chaves novas)
            req = self._market_request_templates[resolved]
            req["volume"] = float(req_vol)
            req["type"] = order_type
            req["price"] = px
            req["sl"] = sl_v
            req["tp"] = tp_v
            req["comment"] = _sanitize_comment(self.config.comment_prefix, sig_key)
            req_snapshot = dict(req)

            done_code = self._const("TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)
            placed_code = self._const("TRADE_RETCODE_PLACED", TRADE_RETCODE_PLACED)

            should_check = (
                (self.config.mode == RouterMode.DRY_RUN)
                or (self._is_paper() and self.config.paper_check_mode != "OFF")
                or (not self._is_paper() and not self.config.skip_order_check_on_market)
            )
            chk_code: Optional[int] = None
            chk_note = "SKIPPED_FAST_PATH"
            if should_check:
                check_res = client.order_check(req)
                chk_code = _int_field(check_res, "retcode", -1) if check_res is not None else -1
                chk_ok = check_res is not None and chk_code in (0, done_code, placed_code)
                if chk_ok:
                    chk_note = f"OK({chk_code})"
                else:
                    chk_msg = str(_field(check_res, "comment", "") or _client_last_error(client, self.provider.last_error))
                    chk_note = f"WARN({chk_code}:{chk_msg})"
                    if (not self._is_paper()) or self.config.paper_check_mode == "STRICT":
                        return self._audit(
                            OrderDecision(
                                False, "REJECTED", f"ORDER_CHECK_FAILED (retcode={chk_code}): {chk_msg}",
                                resolved, norm_dir, sig_key, retcode=chk_code, price=px, sl=sl_v, tp=tp_v,
                                volume=float(req_vol), request=req_snapshot, latency_ms=elapsed_ms(),
                            ),
                            ref_now,
                        )

            if self.config.mode == RouterMode.DRY_RUN:
                self._submitted_signal_ids.add(sig_key)
                return self._audit(
                    OrderDecision(
                        True, "DRY_RUN_OK", f"order_check mercado aprovado (retcode={chk_code}); envio suprimido em DRY_RUN.",
                        resolved, norm_dir, sig_key, retcode=chk_code, price=px, sl=sl_v, tp=tp_v,
                        volume=float(req_vol), request=req_snapshot, latency_ms=elapsed_ms(),
                    ),
                    ref_now,
                )

            if self._is_paper():
                raw_tick = client.symbol_info_tick(resolved)
                snap_msc = int(_field(raw_tick, "time_msc", 0) or 0) if raw_tick is not None else 0
                if snap_msc <= 0:
                    snap_msc = int(self.provider.brt_to_mt5_datetime(ref_now).timestamp() * 1000)
                ticket = self._paper_next_ticket
                self._paper_next_ticket += 1
                pos = {
                    "ticket": ticket,
                    "signal_id": sig_key,
                    "symbol": resolved,
                    "direction": norm_dir,
                    "volume": float(req_vol),
                    "entry_price": float(px),
                    "initial_sl": float(sl_v),
                    "sl": float(sl_v),
                    "tp": float(tp_v),
                    "magic": self.config.magic,
                    "point_value": point_value,
                    "created_at": ref_now.isoformat(),
                    "filled_at": ref_now.isoformat(),
                    "filled_msc": snap_msc,
                    "last_price": float(px),
                    "fill_spread_pts": round(float(spread), 2),
                    "mfe_pts": 0.0,
                    "mae_pts": 0.0,
                    "be_applied": False,
                    "order_check_note": chk_note,
                }
                self._paper_positions.append(pos)
                self._paper_last_tick_msc[resolved] = max(self._paper_last_tick_msc.get(resolved, 0), snap_msc)
                self._paper_last_quote[resolved] = (float(bid), float(ask), float(last_px or px))
                self._submitted_signal_ids.add(sig_key)
                self._save_paper_state()
                return self._audit(
                    OrderDecision(
                        True,
                        "PAPER_FILLED",
                        f"Ordem a mercado virtual preenchida @ {px:.2f} (spread={spread:.1f}, order_check={chk_note}).",
                        resolved, norm_dir, sig_key, ticket=ticket, retcode=chk_code,
                        price=px, sl=sl_v, tp=tp_v, volume=float(req_vol),
                        request=req_snapshot, latency_ms=elapsed_ms(),
                    ),
                    ref_now,
                )

            invalid_fill_code = self._const("TRADE_RETCODE_INVALID_FILL", TRADE_RETCODE_INVALID_FILL)
            requote_code = self._const("TRADE_RETCODE_REQUOTE", TRADE_RETCODE_REQUOTE)
            ret_fill = self._const("ORDER_FILLING_RETURN", ORDER_FILLING_RETURN)
            ioc_fill = self._const("ORDER_FILLING_IOC", ORDER_FILLING_IOC)
            fok_fill = self._const("ORDER_FILLING_FOK", ORDER_FILLING_FOK)

            attempts_log: List[str] = []
            used_filling = int(req["type_filling"])
            send_res = self._send_order_or_block(client, req)
            snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1
            attempts_log.append(f"fill={used_filling}->rc={snd_code}")

            # Fallback automático de filling (RETURN -> IOC -> FOK) em caso de retcode 10030
            if snd_code == invalid_fill_code:
                tried = {used_filling}
                fallback_seq = [f for f in (ret_fill, ioc_fill, fok_fill) if f not in tried]
                for cand_fill in fallback_seq:
                    req["type_filling"] = cand_fill
                    used_filling = cand_fill
                    send_res = self._send_order_or_block(client, req)
                    snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1
                    attempts_log.append(f"fb_fill={cand_fill}->rc={snd_code}")
                    if snd_code != invalid_fill_code:
                        break

            # No máximo 1 retry imediato em caso de requote (retcode 10004) com preço fresco
            if snd_code == requote_code:
                fresh_tick = client.symbol_info_tick(resolved)
                if fresh_tick is not None:
                    f_bid = float(_field(fresh_tick, "bid", 0.0) or 0.0)
                    f_ask = float(_field(fresh_tick, "ask", 0.0) or 0.0)
                    if f_bid > 0.0 and f_ask >= f_bid and (f_ask - f_bid) <= self.config.max_spread_pts:
                        new_px = round_to_tick(float(f_ask if is_long else f_bid), tick_size)
                        bracket_ok = (sl_v < new_px < tp_v) if is_long else (tp_v < new_px < sl_v)
                        if bracket_ok:
                            px = new_px
                            req["price"] = px
                            send_res = self._send_order_or_block(client, req)
                            snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1
                            attempts_log.append(f"requote_retry@{px:.0f}->rc={snd_code}")
                        else:
                            attempts_log.append(f"requote_skip_bracket@{new_px:.0f}")

            lat = elapsed_ms()
            req_snapshot = dict(req)
            ticket_raw = _field(send_res, "order", None) if send_res is not None else None
            if not ticket_raw and send_res is not None:
                ticket_raw = _field(send_res, "deal", None)
            ticket = int(ticket_raw) if ticket_raw else None
            exec_px = float(_field(send_res, "price", 0.0) or 0.0) if send_res is not None else 0.0
            final_px = exec_px if exec_px > 0.0 else px

            if send_res is None or snd_code not in (done_code, placed_code):
                snd_msg = str(_field(send_res, "comment", "") or _client_last_error(client, self.provider.last_error))
                trace_txt = f" [{' ; '.join(attempts_log)}]" if len(attempts_log) > 1 else ""
                return self._audit(
                    OrderDecision(
                        False, "REJECTED",
                        f"MARKET_ORDER_SEND_FAILED (retcode={snd_code}, lat={lat:.2f}ms){trace_txt}: {snd_msg}",
                        resolved, norm_dir, sig_key, ticket=ticket, retcode=snd_code,
                        price=final_px, sl=sl_v, tp=tp_v, volume=float(req_vol),
                        request=req_snapshot, latency_ms=lat,
                    ),
                    ref_now,
                )

            # Memoriza o filling aceito pelo servidor no template pré-alocado
            meta["filling"] = used_filling
            self._market_request_templates[resolved]["type_filling"] = used_filling
            self._submitted_signal_ids.add(sig_key)
            trace_txt = f", attempts={' ; '.join(attempts_log)}" if len(attempts_log) > 1 else ""
            return self._audit(
                OrderDecision(
                    True,
                    "MARKET_FILLED",
                    f"Ordem a mercado executada @ {final_px:.2f} (retcode={snd_code}, fill={used_filling}, lat={lat:.2f}ms, check={chk_note}{trace_txt}).",
                    resolved, norm_dir, sig_key, ticket=ticket, retcode=snd_code,
                    price=final_px, sl=sl_v, tp=tp_v, volume=float(req_vol),
                    request=req_snapshot, latency_ms=lat,
                ),
                ref_now,
            )

    def cancel_order(self, ticket: int, symbol: str, reason: str, now: Optional[datetime] = None) -> OrderDecision:
        """Cancela uma ordem pendente específica via `TRADE_ACTION_REMOVE`."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        resolved = self.provider.get_resolved_symbol(symbol)
        req = {
            "action": self._const("TRADE_ACTION_REMOVE", TRADE_ACTION_REMOVE),
            "order": int(ticket),
            "symbol": resolved,
            "magic": self.config.magic,
        }
        if self.config.mode == RouterMode.DRY_RUN:
            self._pending_deadlines.pop(int(ticket), None)
            return self._audit(OrderDecision(True, "DRY_RUN_OK", f"Cancelamento simulado: {reason}", resolved, ticket=int(ticket), request=req), ref_now)

        if self._is_paper():
            with self.provider._lock:
                self._ensure_paper_session(ref_now)
                target_idx = next((i for i, o in enumerate(self._paper_orders) if int(o["ticket"]) == int(ticket)), None)
                if target_idx is None:
                    return self._audit(OrderDecision(False, "REJECTED", f"PAPER_ORDER_NOT_FOUND: {ticket}", resolved, ticket=int(ticket), request=req), ref_now)
                removed = self._paper_orders.pop(target_idx)
                self._pending_deadlines.pop(int(ticket), None)
                self._save_paper_state()
                suffix = " (TOUCH_ONLY_NO_THROUGH)" if (self.config.paper_fill_mode == "TRADE_THROUGH" and removed.get("touch_seen")) else ""
                return self._audit(
                    OrderDecision(
                        True,
                        "PAPER_CANCELLED",
                        f"{reason}{suffix}",
                        removed["symbol"],
                        removed["direction"],
                        removed["signal_id"],
                        ticket=int(ticket),
                        price=float(removed["price"]),
                        sl=float(removed["sl"]),
                        tp=float(removed["tp"]),
                        volume=float(removed["volume"]),
                        request=req,
                    ),
                    ref_now,
                )

        with self.provider._lock:
            client = self.provider._client
            if client is None:
                return self._audit(OrderDecision(False, "REJECTED", "MT5_NOT_CONNECTED", resolved, ticket=int(ticket)), ref_now)
            res = self._send_order_or_block(client, req)
            code = _int_field(res, "retcode", -1) if res is not None else -1
            done_code = self._const("TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)
            ok = res is not None and code == done_code
            if ok:
                self._pending_deadlines.pop(int(ticket), None)
            return self._audit(
                OrderDecision(ok, "CANCELLED" if ok else "REJECTED", f"{reason} (retcode={code})", resolved, ticket=int(ticket), retcode=code, request=req),
                ref_now,
            )

    def cancel_expired_orders(self, symbol: str, now: Optional[datetime] = None) -> List[OrderDecision]:
        """Cancela pendentes cujo prazo expirou (checa deadline em memória e `time_setup` do broker)."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        orders = self.get_active_orders(symbol) or []
        decisions: List[OrderDecision] = []
        exp_delta = timedelta(minutes=self.config.order_expiry_minutes)
        for order in orders:
            ticket = int(_field(order, "ticket", 0) or 0)
            if ticket <= 0:
                continue
            deadline = self._pending_deadlines.get(ticket)
            if deadline is None:
                setup_msc = int(_field(order, "time_setup_msc", 0) or 0)
                setup_s = float(_field(order, "time_setup", 0.0) or 0.0)
                if setup_msc > 0 or setup_s > 0:
                    deadline = self.provider.mt5_timestamp_to_brt(setup_s, setup_msc) + exp_delta
                    self._pending_deadlines[ticket] = deadline
            if deadline is not None and ref_now >= deadline:
                decisions.append(self.cancel_order(ticket, symbol, "ORDER_EXPIRED", now=ref_now))
        return decisions

    def cancel_all_pending(self, symbol: str, reason: str, now: Optional[datetime] = None) -> List[OrderDecision]:
        """Cancela todas as ordens pendentes pertencentes ao `magic` deste roteador."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        orders = self.get_active_orders(symbol) or []
        return [
            self.cancel_order(int(_field(o, "ticket", 0)), symbol, reason, now=ref_now)
            for o in orders
            if int(_field(o, "ticket", 0) or 0) > 0
        ]

    def flatten_positions(self, symbol: str, reason: str, now: Optional[datetime] = None) -> List[OrderDecision]:
        """Zera a mercado todas as posições abertas pertencentes ao `magic` deste roteador."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        positions = self.get_open_positions(symbol) or []
        if not positions:
            return []

        decisions: List[OrderDecision] = []
        with self.provider._lock:
            resolved = self.provider.ensure_symbol(symbol) or self.provider.get_resolved_symbol(symbol)
            client = self.provider._client
            info = client.symbol_info(resolved) if client else None
            snap = self.provider.get_quote_snapshot(resolved)
            filling = self.select_filling_mode(info) if info else ORDER_FILLING_RETURN
            pos_buy = self._const("POSITION_TYPE_BUY", POSITION_TYPE_BUY)
            done_code = self._const("TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)

            for pos in positions:
                ticket = _int_field(pos, "ticket", 0)
                vol = float(_field(pos, "volume", 0.0) or 0.0)
                p_type = _int_field(pos, "type", -1)
                if vol <= 0.0:
                    continue
                is_long = p_type == pos_buy
                close_type = self._const("ORDER_TYPE_SELL", ORDER_TYPE_SELL) if is_long else self._const("ORDER_TYPE_BUY", ORDER_TYPE_BUY)
                close_price = (snap.bid if is_long else snap.ask) if snap else None
                if not close_price or close_price <= 0.0:
                    close_price = float(_field(pos, "price_current", 0.0) or 0.0)
                req = {
                    "action": self._const("TRADE_ACTION_DEAL", TRADE_ACTION_DEAL),
                    "symbol": resolved,
                    "volume": vol,
                    "type": close_type,
                    "position": ticket,
                    "price": float(close_price),
                    "deviation": max(self.config.deviation_pts, 50),
                    "magic": self.config.magic,
                    "comment": _sanitize_comment(self.config.comment_prefix, "FLAT"),
                    "type_time": self._const("ORDER_TIME_DAY", ORDER_TIME_DAY),
                    "type_filling": filling,
                }
                dir_lbl = "SHORT" if is_long else "LONG"
                if self.config.mode == RouterMode.DRY_RUN:
                    decisions.append(self._audit(OrderDecision(True, "DRY_RUN_OK", f"Zeragem simulada: {reason}", resolved, dir_lbl, ticket=ticket, price=float(close_price), volume=vol, request=req), ref_now))
                    continue
                if self._is_paper():
                    pos_rec = next((p for p in self._paper_positions if int(p["ticket"]) == ticket), None)
                    if pos_rec is not None:
                        decisions.append(self._close_paper_position(pos_rec, float(close_price), "EOD", reason, ref_now, action="PAPER_FLATTENED"))
                    continue
                if client is None:
                    decisions.append(self._audit(OrderDecision(False, "REJECTED", "MT5_NOT_CONNECTED", resolved, dir_lbl, ticket=ticket), ref_now))
                    continue
                res = self._send_order_or_block(client, req)
                code = _int_field(res, "retcode", -1) if res is not None else -1
                ok = res is not None and code == done_code
                decisions.append(
                    self._audit(
                        OrderDecision(ok, "FLATTENED" if ok else "REJECTED", f"{reason} (retcode={code})", resolved, dir_lbl, ticket=ticket, retcode=code, price=float(close_price), volume=vol, request=req),
                        ref_now,
                    )
                )
        return decisions

    def apply_breakeven(self, symbol: str, now: Optional[datetime] = None) -> List[OrderDecision]:
        """
        Move o Stop Loss para o 0 a 0 (`price_open + breakeven_offset_pts`) via `TRADE_ACTION_SLTP`
        assim que a cotação a favor (`bid` na compra / `ask` na venda) atingir `breakeven_trigger_pts`.
        Nunca piora um stop já protegido.
        """
        if self.config.breakeven_trigger_pts <= 0.0:
            return []
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        positions = self.get_open_positions(symbol) or []
        if not positions:
            return []

        decisions: List[OrderDecision] = []
        with self.provider._lock:
            resolved = self.provider.ensure_symbol(symbol) or self.provider.get_resolved_symbol(symbol)
            client = self.provider._client
            info = client.symbol_info(resolved) if client else None
            snap = self.provider.get_quote_snapshot(resolved)
            if snap is None:
                return []

            tick_size = float(_field(info, "trade_tick_size", 5.0) or 5.0)
            point = float(_field(info, "point", 1.0) or 1.0)
            stops_level = int(_field(info, "trade_stops_level", 0) or 0)
            min_stop_dist = stops_level * point
            pos_buy = self._const("POSITION_TYPE_BUY", POSITION_TYPE_BUY)
            done_code = self._const("TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)

            for pos in positions:
                ticket = _int_field(pos, "ticket", 0)
                p_type = _int_field(pos, "type", -1)
                entry_px = float(_field(pos, "price_open", 0.0) or 0.0)
                curr_sl = float(_field(pos, "sl", 0.0) or 0.0)
                curr_tp = float(_field(pos, "tp", 0.0) or 0.0)
                vol = float(_field(pos, "volume", 0.0) or 0.0)
                if ticket <= 0 or entry_px <= 0.0 or vol <= 0.0:
                    continue

                is_long = p_type == pos_buy
                if is_long:
                    ref_px = snap.bid if (snap.bid and snap.bid > 0.0) else float(_field(pos, "price_current", 0.0) or 0.0)
                    gain_pts = ref_px - entry_px
                    new_sl = round_to_tick(entry_px + self.config.breakeven_offset_pts, tick_size)
                    already_protected = curr_sl >= new_sl
                    respects_dist = (ref_px - new_sl) >= min_stop_dist
                    dir_lbl = "LONG"
                else:
                    ref_px = snap.ask if (snap.ask and snap.ask > 0.0) else float(_field(pos, "price_current", 0.0) or 0.0)
                    gain_pts = entry_px - ref_px
                    new_sl = round_to_tick(entry_px - self.config.breakeven_offset_pts, tick_size)
                    already_protected = curr_sl > 0.0 and curr_sl <= new_sl
                    respects_dist = (new_sl - ref_px) >= min_stop_dist
                    dir_lbl = "SHORT"

                if ref_px <= 0.0 or gain_pts < self.config.breakeven_trigger_pts or already_protected or not respects_dist:
                    continue

                req = {
                    "action": self._const("TRADE_ACTION_SLTP", TRADE_ACTION_SLTP),
                    "symbol": resolved,
                    "position": ticket,
                    "sl": new_sl,
                    "tp": curr_tp,
                    "magic": self.config.magic,
                }
                reason = f"BREAKEVEN_TRIGGERED (+{gain_pts:.1f} pts >= +{self.config.breakeven_trigger_pts:.1f} pts; SL {curr_sl:.0f} -> {new_sl:.0f})"
                if self.config.mode == RouterMode.DRY_RUN:
                    decisions.append(self._audit(OrderDecision(True, "DRY_RUN_OK", f"Breakeven simulado: {reason}", resolved, dir_lbl, ticket=ticket, price=ref_px, sl=new_sl, tp=curr_tp, volume=vol, request=req), ref_now))
                    continue
                if self._is_paper():
                    pos_rec = next((p for p in self._paper_positions if int(p["ticket"]) == ticket), None)
                    if pos_rec is not None:
                        pos_rec["sl"] = float(new_sl)
                        pos_rec["be_applied"] = True
                        self._save_paper_state()
                        decisions.append(
                            self._audit(
                                OrderDecision(True, "PAPER_BREAKEVEN_SET", reason, resolved, pos_rec["direction"], pos_rec["signal_id"], ticket=ticket, price=ref_px, sl=new_sl, tp=curr_tp, volume=vol, request=req),
                                ref_now,
                            )
                        )
                    continue
                if client is None:
                    decisions.append(self._audit(OrderDecision(False, "REJECTED", "MT5_NOT_CONNECTED", resolved, dir_lbl, ticket=ticket), ref_now))
                    continue
                res = self._send_order_or_block(client, req)
                code = _int_field(res, "retcode", -1) if res is not None else -1
                ok = res is not None and code == done_code
                decisions.append(
                    self._audit(
                        OrderDecision(ok, "BREAKEVEN_SET" if ok else "REJECTED", f"{reason} (retcode={code})", resolved, dir_lbl, ticket=ticket, retcode=code, price=ref_px, sl=new_sl, tp=curr_tp, volume=vol, request=req),
                        ref_now,
                    )
                )
        return decisions

    def _fetch_paper_samples(self, resolved: str, ref_now: datetime) -> List[Tuple[int, datetime, float, float, float]]:
        """Coleta ticks `COPY_TICKS_ALL` inéditos (ou fallback do snapshot L1 quando indisponível)."""
        client = self.provider._client
        cursor_msc = self._paper_last_tick_msc.get(resolved, 0)
        samples: List[Tuple[int, datetime, float, float, float]] = []
        copy_fn = getattr(client, "copy_ticks_range", None) if client is not None else None
        if callable(copy_fn) and cursor_msc > 0:
            start_dt = self.provider.mt5_timestamp_to_brt(0.0, cursor_msc)
            end_dt = max(ref_now, start_dt) + timedelta(seconds=2)
            flags = self._const("COPY_TICKS_ALL", 0xFFFFFFFF)
            raw = copy_fn(
                resolved,
                self.provider.brt_to_mt5_datetime(start_dt),
                self.provider.brt_to_mt5_datetime(end_dt),
                flags,
            )
            if raw is not None and len(raw) > 0:
                for item in raw:
                    t_msc = int(_field(item, "time_msc", 0) or 0)
                    t_sec = float(_field(item, "time", 0.0) or 0.0)
                    if t_msc <= 0 and t_sec > 0.0:
                        t_msc = int(round(t_sec * 1000.0))
                    if t_msc <= cursor_msc:
                        continue
                    bid = float(_field(item, "bid", 0.0) or 0.0)
                    ask = float(_field(item, "ask", 0.0) or 0.0)
                    last = float(_field(item, "last", 0.0) or 0.0)
                    if bid <= 0.0 and ask <= 0.0 and last <= 0.0:
                        continue
                    samples.append((t_msc, self.provider.mt5_timestamp_to_brt(t_sec, t_msc), bid, ask, last))
                if samples:
                    samples.sort(key=lambda row: row[0])
                    self._paper_last_tick_msc[resolved] = samples[-1][0]
                    self._paper_last_quote[resolved] = (samples[-1][2], samples[-1][3], samples[-1][4])
                    return samples

        snap = self.provider.get_quote_snapshot(resolved)
        if snap is None:
            return []
        bid = float(snap.bid or 0.0)
        ask = float(snap.ask or 0.0)
        last = float(snap.last or 0.0)
        if bid <= 0.0 and ask <= 0.0 and last <= 0.0:
            return []
        raw_tick = client.symbol_info_tick(resolved) if client is not None else None
        snap_msc = int(_field(raw_tick, "time_msc", 0) or 0) if raw_tick is not None else 0
        quote_tuple = (bid, ask, last)
        if snap_msc <= cursor_msc and quote_tuple == self._paper_last_quote.get(resolved):
            return []
        eff_msc = snap_msc if snap_msc > cursor_msc else cursor_msc
        self._paper_last_tick_msc[resolved] = eff_msc
        self._paper_last_quote[resolved] = quote_tuple
        return [(eff_msc, ref_now, bid, ask, last)]

    def _close_paper_position(
        self,
        pos: Dict[str, Any],
        exit_price: float,
        outcome: str,
        reason: str,
        closed_at: datetime,
        action: str = "PAPER_CLOSED",
    ) -> OrderDecision:
        self._paper_positions = [p for p in self._paper_positions if int(p["ticket"]) != int(pos["ticket"])]
        is_long = pos["direction"] == "LONG"
        entry = float(pos["entry_price"])
        vol = float(pos["volume"])
        point_value = float(pos.get("point_value") or get_asset_spec(pos["symbol"]).point_value)
        gross_pts = (exit_price - entry) if is_long else (entry - exit_price)
        cost_pts = float(self.config.paper_cost_pts)
        net_pts = gross_pts - cost_pts
        gross_brl = round(gross_pts * point_value * vol, 2)
        net_brl = round(net_pts * point_value * vol, 2)
        trade = {
            "session_date": ensure_brt(closed_at).date().isoformat(),
            "ticket": int(pos["ticket"]),
            "signal_id": pos["signal_id"],
            "symbol": pos["symbol"],
            "direction": pos["direction"],
            "volume": vol,
            "magic": int(pos["magic"]),
            "fill_mode": self.config.paper_fill_mode,
            "entry_price": entry,
            "exit_price": float(exit_price),
            "initial_sl": float(pos["initial_sl"]),
            "final_sl": float(pos["sl"]),
            "tp": float(pos["tp"]),
            "created_at": pos["created_at"],
            "filled_at": pos["filled_at"],
            "closed_at": ensure_brt(closed_at).isoformat(),
            "outcome": outcome,
            "gross_pts": round(gross_pts, 2),
            "cost_pts": round(cost_pts, 2),
            "net_pts": round(net_pts, 2),
            "point_value": point_value,
            "gross_brl": gross_brl,
            "net_brl": net_brl,
            "fill_spread_pts": round(float(pos.get("fill_spread_pts", 0.0)), 2),
            "mfe_pts": round(float(pos.get("mfe_pts", 0.0)), 2),
            "mae_pts": round(float(pos.get("mae_pts", 0.0)), 2),
            "be_applied": bool(pos.get("be_applied", False)),
            "order_check_note": pos.get("order_check_note", ""),
        }
        self._paper_closed.append(trade)
        self._append_paper_trade_csv(trade)
        self._save_paper_state()
        detail = (
            f"{reason} [{outcome}] | Entrada={entry:.2f} -> Saída={exit_price:.2f} | "
            f"Bruto={gross_pts:+.1f} pts | Líq={net_pts:+.1f} pts (custo {cost_pts:.1f}) | "
            f"R$ {net_brl:+.2f} | MFE={trade['mfe_pts']:.0f} / MAE={trade['mae_pts']:.0f}"
        )
        return self._audit(
            OrderDecision(
                True,
                action,
                detail,
                pos["symbol"],
                pos["direction"],
                pos["signal_id"],
                ticket=int(pos["ticket"]),
                price=float(exit_price),
                sl=float(pos["sl"]),
                tp=float(pos["tp"]),
                volume=vol,
            ),
            closed_at,
        )

    def _step_paper_simulation(self, symbol: str, ref_now: datetime) -> List[OrderDecision]:
        """Avança ordens pendentes e posições virtuais tick-a-tick espelhando `backtest_mt5_nov2026.py`."""
        events: List[OrderDecision] = []
        with self.provider._lock:
            self._ensure_paper_session(ref_now)
            resolved = self.provider.get_resolved_symbol(symbol)
            has_pending = any(o["symbol"] == resolved and int(o["magic"]) == self.config.magic for o in self._paper_orders)
            has_open = any(p["symbol"] == resolved and int(p["magic"]) == self.config.magic for p in self._paper_positions)
            if not has_pending and not has_open:
                return events

            client = self.provider._client
            info = client.symbol_info(resolved) if client is not None else None
            tick_size = float(_field(info, "trade_tick_size", 5.0) or 5.0)
            point = float(_field(info, "point", 1.0) or 1.0)
            min_stop_dist = int(_field(info, "trade_stops_level", 0) or 0) * point
            strict_through = self.config.paper_fill_mode == "TRADE_THROUGH"
            samples = self._fetch_paper_samples(resolved, ref_now)
            dirty = False

            for t_msc, t_dt, bid, ask, last in samples:
                filled_tickets_this_tick: Set[int] = set()

                for order in list(self._paper_orders):
                    if order["symbol"] != resolved or int(order["magic"]) != self.config.magic:
                        continue
                    exp_dt = ensure_brt(datetime.fromisoformat(order["expires_at"]))
                    if t_dt > exp_dt or t_dt.time() >= self.config.cancel_pending_time or t_dt.time() >= self.config.flatten_time:
                        continue
                    is_long = order["direction"] == "LONG"
                    limit_px = float(order["price"])
                    if is_long:
                        touch_hit = last > 0.0 and last <= limit_px
                        fill_hit = ((ask > 0.0 and ask <= limit_px) or (last > 0.0 and last < limit_px)) if strict_through else touch_hit
                    else:
                        touch_hit = last > 0.0 and last >= limit_px
                        fill_hit = ((bid > 0.0 and bid >= limit_px) or (last > 0.0 and last > limit_px)) if strict_through else touch_hit

                    if touch_hit and not order.get("touch_seen"):
                        order["touch_seen"] = True
                        dirty = True

                    if fill_hit:
                        self._paper_orders = [o for o in self._paper_orders if int(o["ticket"]) != int(order["ticket"])]
                        self._pending_deadlines.pop(int(order["ticket"]), None)
                        spread = max(0.0, ask - bid) if (bid > 0.0 and ask > 0.0) else 0.0
                        pos = {
                            "ticket": int(order["ticket"]),
                            "signal_id": order["signal_id"],
                            "symbol": order["symbol"],
                            "direction": order["direction"],
                            "volume": float(order["volume"]),
                            "entry_price": limit_px,
                            "initial_sl": float(order["sl"]),
                            "sl": float(order["sl"]),
                            "tp": float(order["tp"]),
                            "magic": int(order["magic"]),
                            "point_value": float(order.get("point_value") or self._resolve_point_value(info, resolved)),
                            "created_at": order["created_at"],
                            "filled_at": t_dt.isoformat(),
                            "filled_msc": t_msc,
                            "last_price": limit_px,
                            "fill_spread_pts": spread,
                            "mfe_pts": 0.0,
                            "mae_pts": 0.0,
                            "be_applied": False,
                            "order_check_note": order.get("order_check_note", ""),
                        }
                        self._paper_positions.append(pos)
                        filled_tickets_this_tick.add(int(pos["ticket"]))
                        self._save_paper_state()
                        dirty = False
                        events.append(
                            self._audit(
                                OrderDecision(
                                    True,
                                    "PAPER_FILLED",
                                    f"Ordem virtual preenchida ({self.config.paper_fill_mode}, bid={bid:.0f}, ask={ask:.0f}, last={last:.0f}, spread={spread:.0f}).",
                                    pos["symbol"],
                                    pos["direction"],
                                    pos["signal_id"],
                                    ticket=int(pos["ticket"]),
                                    price=limit_px,
                                    sl=float(pos["sl"]),
                                    tp=float(pos["tp"]),
                                    volume=float(pos["volume"]),
                                ),
                                t_dt,
                            )
                        )

                for pos in list(self._paper_positions):
                    if pos["symbol"] != resolved or int(pos["magic"]) != self.config.magic:
                        continue
                    if int(pos["ticket"]) in filled_tickets_this_tick:
                        continue
                    is_long = pos["direction"] == "LONG"
                    if strict_through:
                        ref_px = (bid if bid > 0.0 else last) if is_long else (ask if ask > 0.0 else last)
                    else:
                        ref_px = last if last > 0.0 else (bid if is_long else ask)
                    if ref_px <= 0.0:
                        continue

                    entry = float(pos["entry_price"])
                    curr_sl = float(pos["sl"])
                    curr_tp = float(pos["tp"])
                    delta_pts = (ref_px - entry) if is_long else (entry - ref_px)
                    pos["last_price"] = ref_px
                    if delta_pts > float(pos.get("mfe_pts", 0.0)):
                        pos["mfe_pts"] = delta_pts
                        dirty = True
                    if -delta_pts > float(pos.get("mae_pts", 0.0)):
                        pos["mae_pts"] = -delta_pts
                        dirty = True

                    hit_sl = (ref_px <= curr_sl) if is_long else (ref_px >= curr_sl)
                    hit_tp = (ref_px >= curr_tp) if is_long else (ref_px <= curr_tp)
                    if hit_sl:
                        ex_px = (min(curr_sl, ref_px) if is_long else max(curr_sl, ref_px)) if strict_through else curr_sl
                        gross = (ex_px - entry) if is_long else (entry - ex_px)
                        outcome = "BREAKEVEN" if gross == 0.0 else ("GAIN" if gross > 0.0 else "LOSS")
                        events.append(self._close_paper_position(pos, ex_px, outcome, "PAPER_STOP_HIT", t_dt))
                        dirty = False
                        continue
                    if hit_tp:
                        events.append(self._close_paper_position(pos, curr_tp, "GAIN", "PAPER_TARGET_HIT", t_dt))
                        dirty = False
                        continue

                    if self.config.breakeven_trigger_pts > 0.0 and delta_pts >= self.config.breakeven_trigger_pts:
                        if is_long:
                            new_sl = round_to_tick(entry + self.config.breakeven_offset_pts, tick_size)
                            already_protected = curr_sl >= new_sl
                            respects_dist = (ref_px - new_sl) >= min_stop_dist
                        else:
                            new_sl = round_to_tick(entry - self.config.breakeven_offset_pts, tick_size)
                            already_protected = curr_sl > 0.0 and curr_sl <= new_sl
                            respects_dist = (new_sl - ref_px) >= min_stop_dist
                        if not already_protected and respects_dist:
                            pos["sl"] = float(new_sl)
                            pos["be_applied"] = True
                            self._save_paper_state()
                            dirty = False
                            events.append(
                                self._audit(
                                    OrderDecision(
                                        True,
                                        "PAPER_BREAKEVEN_SET",
                                        f"BREAKEVEN_TRIGGERED (+{delta_pts:.1f} pts >= +{self.config.breakeven_trigger_pts:.1f} pts; SL {curr_sl:.0f} -> {new_sl:.0f})",
                                        pos["symbol"],
                                        pos["direction"],
                                        pos["signal_id"],
                                        ticket=int(pos["ticket"]),
                                        price=ref_px,
                                        sl=new_sl,
                                        tp=curr_tp,
                                        volume=float(pos["volume"]),
                                    ),
                                    t_dt,
                                )
                            )

            if dirty:
                self._save_paper_state()
        return events

    def enforce_housekeeping(self, symbol: str, now: Optional[datetime] = None) -> List[OrderDecision]:
        """Executa avanço `PAPER_LIVE` (quando ativo), breakeven, expiração (15m), cancelamento (17:45) e zeragem (17:55)."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        t = ref_now.time()
        events: List[OrderDecision] = []
        if self._is_paper():
            events.extend(self._step_paper_simulation(symbol, ref_now))
        if t >= self.config.flatten_time:
            events.extend(self.cancel_all_pending(symbol, "EOD_FLATTEN_CANCEL", now=ref_now))
            events.extend(self.flatten_positions(symbol, "EOD_FLATTEN_1755", now=ref_now))
        elif t >= self.config.cancel_pending_time:
            events.extend(self.apply_breakeven(symbol, now=ref_now))
            events.extend(self.cancel_all_pending(symbol, "EOD_CANCEL_PENDING_1745", now=ref_now))
        else:
            events.extend(self.apply_breakeven(symbol, now=ref_now))
            events.extend(self.cancel_expired_orders(symbol, now=ref_now))
        return events
