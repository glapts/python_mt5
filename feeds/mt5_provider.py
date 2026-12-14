"""
feeds/mt5_provider.py
========================================================================================
Camada conector/provider isolada para a API nativa e gratuita do MetaTrader 5 (B3).
Responsável por:
  - Carregar configuração via variáveis de ambiente / arquivo `.env` local.
  - Gerenciar inicialização, validação de saúde, reconexão e encerramento thread-safe.
  - Resolver e habilitar ativos na Observação do Mercado (`mt5.symbol_select`).
  - Capturar cotações instantâneas (Last/Bid/Ask/Volume), Book L2, ticks de negócio
    com classificação nativa de agressão (`TICK_FLAG_BUY` / `TICK_FLAG_SELL`) e candles
    multi-timeframe (`1m`, `2m`, `5m`, `10m`, `15m`, `30m`, `60m`, `240m`, `D1`).
  - Calcular VWAP Diária (`sum(price * volume) / sum(volume)`) com fallback para M1.
  - Obter Prior Cote / Ajuste Anterior com cadeia determinística e origem auditável.

Nota sobre fuso horário do MetaTrader 5:
  A biblioteca oficial `MetaTrader5` retorna `time`/`time_msc` como epoch Unix no
  horário de parede do servidor da corretora interpretado como UTC. Em corretoras B3
  (servidor em Brasília, `America/Sao_Paulo`), `server_offset_from_brt_hours=0.0`.
========================================================================================
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from core.contract import (
    TZ_BRASILIA,
    get_current_sp500_contract,
    get_current_wdo_contract,
    get_current_win_contract,
    resolve_symbol,
)
from core.models import AggressorSide, BookLevel, BookSnapshot, Candle

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MT5_TERMINAL_PATH = r"C:\Program Files\MetaTrader 5\terminal64.exe"

# Prefixos de derivativos/futuros negociados na B3 (segmento BM&F)
BMF_PREFIXES: Tuple[str, ...] = (
    "WIN",
    "WDO",
    "IND",
    "DOL",
    "WSP",
    "ISP",
    "DI1",
    "BGI",
    "CCM",
    "ICF",
    "BIT",
)


def get_target_assets(dt: Optional[datetime] = None) -> Tuple[str, ...]:
    """Retorna a lista canônica de ativos B3 monitorados com contratos vigentes resolvidos."""
    return tuple(
        dict.fromkeys(
            (
                "DI1F29",
                "DI1F31",
                "ITUB4",
                "PETR4",
                "VALE3",
                "WDOFUT",
                get_current_wdo_contract(dt),
                "WINFUT",
                get_current_win_contract(dt),
                get_current_sp500_contract("WSP", dt),
            )
        )
    )


TARGET_ASSETS: Tuple[str, ...] = get_target_assets()

# Valores padrão oficiais das constantes da API MetaTrader5 (usados como fallback em mocks)
DEFAULT_COPY_TICKS_ALL = 0xFFFFFFFF
DEFAULT_COPY_TICKS_INFO = 1
DEFAULT_COPY_TICKS_TRADE = 2

DEFAULT_TICK_FLAG_BID = 0x02
DEFAULT_TICK_FLAG_ASK = 0x04
DEFAULT_TICK_FLAG_LAST = 0x08
DEFAULT_TICK_FLAG_VOLUME = 0x10
DEFAULT_TICK_FLAG_BUY = 0x20
DEFAULT_TICK_FLAG_SELL = 0x40

DEFAULT_BOOK_TYPE_SELL = 1
DEFAULT_BOOK_TYPE_BUY = 2
DEFAULT_BOOK_TYPE_SELL_MARKET = 3
DEFAULT_BOOK_TYPE_BUY_MARKET = 4

TIMEFRAME_ATTR_MAP: Dict[int, Tuple[str, int]] = {
    1: ("TIMEFRAME_M1", 1),
    2: ("TIMEFRAME_M2", 2),
    3: ("TIMEFRAME_M3", 3),
    4: ("TIMEFRAME_M4", 4),
    5: ("TIMEFRAME_M5", 5),
    6: ("TIMEFRAME_M6", 6),
    10: ("TIMEFRAME_M10", 10),
    12: ("TIMEFRAME_M12", 12),
    15: ("TIMEFRAME_M15", 15),
    20: ("TIMEFRAME_M20", 20),
    30: ("TIMEFRAME_M30", 30),
    60: ("TIMEFRAME_H1", 16385),
    120: ("TIMEFRAME_H2", 16386),
    180: ("TIMEFRAME_H3", 16387),
    240: ("TIMEFRAME_H4", 16388),
    1440: ("TIMEFRAME_D1", 16408),
}


def load_dotenv_file(env_path: Optional[Path] = None) -> Dict[str, str]:
    """Carrega pares CHAVE=VALOR de `.env` sem sobrescrever variáveis já exportadas."""
    path = Path(env_path) if env_path is not None else (PROJECT_ROOT / ".env")
    loaded: Dict[str, str] = {}
    if not path.is_file():
        return loaded

    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return loaded

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        loaded[key] = value
        os.environ.setdefault(key, value)

    return loaded


def _parse_optional_int(raw: Optional[str]) -> Optional[int]:
    if raw is None or not str(raw).strip():
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _parse_optional_float(raw: Optional[str]) -> Optional[float]:
    if raw is None or not str(raw).strip():
        return None
    try:
        clean = str(raw).strip().replace(",", ".")
        return float(clean)
    except ValueError:
        return None


def _parse_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "sim", "on")


def is_bmf_symbol(ticker: str) -> bool:
    """Retorna True para contratos futuros/derivativos BM&F."""
    return (ticker or "").strip().upper().startswith(BMF_PREFIXES)


def default_session_start_for_ticker(ticker: str) -> dt_time:
    """Início oficial da sessão regular: 09:00 BRT para futuros BM&F e 10:00 BRT para ações."""
    return dt_time(9, 0) if is_bmf_symbol(ticker) else dt_time(10, 0)


def default_open_cutoff_for_ticker(ticker: str) -> dt_time:
    """Corte padrão pós-leilão: 09:03 BRT para futuros BM&F e 10:00 BRT para ações."""
    return dt_time(9, 3) if is_bmf_symbol(ticker) else dt_time(10, 0)


def ensure_brt(dt: datetime) -> datetime:
    """Garante datetime timezone-aware em America/Sao_Paulo."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_BRASILIA)
    return dt.astimezone(TZ_BRASILIA)


def classify_tick_aggressor(
    flags: int,
    buy_flag: int = DEFAULT_TICK_FLAG_BUY,
    sell_flag: int = DEFAULT_TICK_FLAG_SELL,
) -> AggressorSide:
    """Classifica o agressor usando exclusivamente as bitmasks nativas do MT5."""
    is_buy = bool(flags & buy_flag)
    is_sell = bool(flags & sell_flag)
    if is_buy and not is_sell:
        return AggressorSide.BUY
    if is_sell and not is_buy:
        return AggressorSide.SELL
    return AggressorSide.UNDEFINED


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Lê campo de dict, namedtuple, objeto ou elemento `numpy.void`."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    dtype = getattr(obj, "dtype", None)
    names = getattr(dtype, "names", None) if dtype is not None else None
    if names and name in names:
        val = obj[name]
        return val.item() if hasattr(val, "item") else val
    val = getattr(obj, name, default)
    return val.item() if hasattr(val, "item") else val


def _extract_volume(obj: Any, real_field: str = "volume_real", fallback_field: str = "volume") -> float:
    """Prioriza volume real em contratos B3 quando disponível (> 0)."""
    real_val = _field(obj, real_field, 0.0)
    try:
        real_f = float(real_val or 0.0)
    except (TypeError, ValueError):
        real_f = 0.0
    if real_f > 0.0:
        return real_f
    fb_val = _field(obj, fallback_field, 0.0)
    try:
        return max(0.0, float(fb_val or 0.0))
    except (TypeError, ValueError):
        return 0.0


@dataclass
class MT5Config:
    """Parâmetros de conexão e operação do provedor MetaTrader 5."""

    terminal_path: Optional[str] = None
    login: Optional[int] = None
    password: Optional[str] = None
    server: Optional[str] = None
    timeout_ms: int = 10000
    poll_interval_ms: int = 150
    default_symbol: str = ""
    symbol_suffix: str = ""
    prior_ajuste: Optional[float] = None
    enable_book: bool = True
    server_offset_from_brt_hours: float = 0.0

    def __post_init__(self) -> None:
        if not self.default_symbol:
            self.default_symbol = resolve_symbol(None)
        if self.terminal_path is not None:
            self.terminal_path = self.terminal_path.strip() or None
        self.symbol_suffix = (self.symbol_suffix or "").strip()
        self.timeout_ms = max(1000, int(self.timeout_ms))
        self.poll_interval_ms = max(25, int(self.poll_interval_ms))

    @classmethod
    def from_env(cls, env_path: Optional[Path] = None, auto_detect_terminal: bool = True) -> "MT5Config":
        """Constrói configuração a partir do ambiente (carregando `.env` da raiz se existir)."""
        load_dotenv_file(env_path)
        term_path = os.getenv("MT5_TERMINAL_PATH", "").strip() or None
        if term_path is None and auto_detect_terminal and Path(DEFAULT_MT5_TERMINAL_PATH).is_file():
            term_path = DEFAULT_MT5_TERMINAL_PATH

        return cls(
            terminal_path=term_path,
            login=_parse_optional_int(os.getenv("MT5_LOGIN")),
            password=os.getenv("MT5_PASSWORD", "").strip() or None,
            server=os.getenv("MT5_SERVER", "").strip() or None,
            timeout_ms=_parse_optional_int(os.getenv("MT5_TIMEOUT_MS")) or 10000,
            poll_interval_ms=_parse_optional_int(os.getenv("MT5_POLL_INTERVAL_MS")) or 150,
            default_symbol=resolve_symbol(os.getenv("DEFAULT_SYMBOL")),
            symbol_suffix=os.getenv("MT5_SYMBOL_SUFFIX", "").strip(),
            prior_ajuste=_parse_optional_float(os.getenv("MT5_PRIOR_AJUSTE")),
            enable_book=_parse_bool(os.getenv("MT5_ENABLE_BOOK"), True),
            server_offset_from_brt_hours=_parse_optional_float(os.getenv("MT5_SERVER_OFFSET_BRT_HOURS")) or 0.0,
        )


@dataclass(frozen=True)
class MT5Tick:
    """Tick de negócio/cotação normalizado proveniente do MetaTrader 5."""

    symbol: str
    timestamp: datetime
    time_msc: int
    last: float
    bid: float
    ask: float
    volume: float
    flags: int
    aggressor: AggressorSide


@dataclass
class MT5QuoteSnapshot:
    """Snapshot consolidado de cotação de um ativo no MT5."""

    ticker: str
    resolved_symbol: str
    last: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    bid_qty: int = 0
    ask_qty: int = 0
    last_qty: float = 0.0
    volume: float = 0.0
    trades_count: int = 0
    open_price: Optional[float] = None
    high_price: Optional[float] = None
    low_price: Optional[float] = None
    prev_close: Optional[float] = None
    settlement: Optional[float] = None
    open_interest: Optional[float] = None
    change_pct: Optional[float] = None
    last_update: Optional[datetime] = None


@dataclass(frozen=True)
class SessionTickStats:
    """Agregação vetorizada (NumPy) dos ticks de negócio da sessão corrente."""

    symbol: str
    session_start: datetime
    cum_pv: float = 0.0
    cum_volume: float = 0.0
    trades_count: int = 0
    agr_vol_buy: float = 0.0
    agr_vol_sell: float = 0.0
    agr_neg_buy: int = 0
    agr_neg_sell: int = 0
    first_valid_time_msc: Optional[int] = None
    last_tick_msc: Optional[int] = None
    watermark_counts: Dict[Tuple[float, float, int], int] = field(default_factory=dict)

    @property
    def vwap(self) -> Optional[float]:
        return (self.cum_pv / self.cum_volume) if self.cum_volume > 0.0 else None


@dataclass(frozen=True)
class VWAPResult:
    """Resultado auditável do cálculo de VWAP Diária."""

    symbol: str
    value: Optional[float]
    cum_pv: float
    cum_volume: float
    trades_count: int
    source: str  # "MT5_TICKS" | "MT5_M1_FALLBACK" | "UNAVAILABLE"
    session_start: datetime


@dataclass(frozen=True)
class SettlementResult:
    """Resultado auditável da consulta ao ajuste/fechamento anterior."""

    symbol: str
    value: Optional[float]
    source: str  # "MANUAL" | "MT5_SETTLEMENT" | "MT5_SESSION_CLOSE" | "MT5_D1_CLOSE" | "UNAVAILABLE"


class MT5Provider:
    """
    Cliente thread-safe sobre a API oficial `MetaTrader5`.
    Aceita injeção de `client` para testes unitários determinísticos sem terminal aberto.
    """

    def __init__(
        self,
        config: Optional[MT5Config] = None,
        client: Optional[Any] = None,
    ):
        self.config = config or MT5Config.from_env(auto_detect_terminal=(client is None))
        self._client = client
        self._lock = threading.RLock()
        self._connected = False
        self.last_error: str = ""
        self._symbol_map: Dict[str, str] = {}
        self._book_symbols: set[str] = set()
        self._quote_cache: Dict[str, MT5QuoteSnapshot] = {}

    def _get_client(self) -> Optional[Any]:
        if self._client is not None:
            return self._client
        try:
            import MetaTrader5 as mt5  # type: ignore

            self._client = mt5
            return mt5
        except ImportError as exc:
            self.last_error = (
                "Biblioteca 'MetaTrader5' não instalada no interpretador Python atual. "
                f"Execute: pip install MetaTrader5 ({exc})"
            )
            return None

    def _const(self, name: str, default: int) -> int:
        client = self._get_client()
        if client is None:
            return default
        return int(getattr(client, name, default))

    def _resolve_timeframe(self, timeframe_minutes: int) -> int:
        tf_int = int(timeframe_minutes)
        if tf_int not in TIMEFRAME_ATTR_MAP:
            supported = ", ".join(str(k) for k in sorted(TIMEFRAME_ATTR_MAP))
            raise ValueError(f"Timeframe {timeframe_minutes}m não suportado no MT5. Use: {supported}")
        attr, fallback = TIMEFRAME_ATTR_MAP[tf_int]
        return self._const(attr, fallback)

    def _format_last_error(self, client: Any, prefix: str) -> str:
        try:
            err = client.last_error()
            return f"{prefix}: {err}"
        except Exception:
            return prefix

    def brt_to_mt5_datetime(self, dt: datetime) -> datetime:
        """Converte datetime BRT para datetime UTC com horário de parede do servidor MT5."""
        brt = ensure_brt(dt)
        shifted = brt + timedelta(hours=self.config.server_offset_from_brt_hours)
        return shifted.replace(tzinfo=timezone.utc)

    def mt5_timestamp_to_brt(self, ts_seconds: float, time_msc: Optional[int] = None) -> datetime:
        """Converte epoch retornado pelo MT5 (horário do servidor como UTC) para BRT."""
        if time_msc is not None and int(time_msc) > 0:
            sec = int(time_msc) / 1000.0
        else:
            sec = float(ts_seconds)
        server_dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        brt_wall = server_dt - timedelta(hours=self.config.server_offset_from_brt_hours)
        return brt_wall.replace(tzinfo=TZ_BRASILIA)

    def connect(self) -> bool:
        """Inicializa conexão com o terminal local do MetaTrader 5."""
        with self._lock:
            client = self._get_client()
            if client is None:
                self._connected = False
                return False

            kwargs: Dict[str, Any] = {"timeout": self.config.timeout_ms}
            if self.config.login is not None:
                kwargs["login"] = self.config.login
                if self.config.password:
                    kwargs["password"] = self.config.password
                if self.config.server:
                    kwargs["server"] = self.config.server

            try:
                if self.config.terminal_path:
                    ok = bool(client.initialize(self.config.terminal_path, **kwargs))
                else:
                    ok = bool(client.initialize(**kwargs))
            except Exception as exc:
                self._connected = False
                self.last_error = f"Exceção em mt5.initialize(): {exc}"
                return False

            if not ok:
                self._connected = False
                self.last_error = self._format_last_error(client, "Falha em mt5.initialize()")
                return False

            term_info = client.terminal_info()
            if term_info is None:
                self._connected = False
                self.last_error = self._format_last_error(client, "Terminal MT5 sem resposta em terminal_info()")
                return False

            if not bool(_field(term_info, "connected", True)):
                logger.warning("Terminal MT5 aberto, porém reportando connected=False ao servidor da corretora.")

            self._connected = True
            self.last_error = ""
            return True

    def disconnect(self) -> None:
        """Libera assinaturas de book e encerra a sessão com o MetaTrader 5."""
        with self._lock:
            client = self._client
            if client is not None:
                for sym in list(self._book_symbols):
                    try:
                        client.market_book_release(sym)
                    except Exception:
                        pass
                self._book_symbols.clear()
                if self._connected:
                    try:
                        client.shutdown()
                    except Exception as exc:
                        logger.debug("Erro ao executar mt5.shutdown(): %s", exc)
            self._connected = False

    def check_health(self) -> Tuple[bool, str]:
        """Verifica se o terminal MT5 segue acessível e conectado ao servidor da corretora."""
        with self._lock:
            if not self._connected or self._client is None:
                return False, self.last_error or "MT5 não inicializado"
            try:
                info = self._client.terminal_info()
            except Exception as exc:
                return False, f"Falha ao consultar terminal_info(): {exc}"
            if info is None:
                return False, self._format_last_error(self._client, "terminal_info() retornou None")
            if not bool(_field(info, "connected", True)):
                return False, "Terminal MT5 desconectado da corretora"
            return True, "OK"

    def is_connected(self) -> bool:
        ok, _ = self.check_health()
        return ok

    def reconnect_with_backoff(
        self,
        symbols: Iterable[str] = (),
        delays: Tuple[float, ...] = (1.0, 2.0, 5.0),
    ) -> bool:
        """Tenta reconectar ao terminal MT5 com backoff progressivo e reabilita os ativos."""
        self.disconnect()
        for delay in delays:
            if delay > 0:
                time.sleep(delay)
            if self.connect():
                self._symbol_map.clear()
                for sym in symbols:
                    self.ensure_symbol(sym)
                return True
        return False

    def get_account_summary(self) -> Dict[str, Any]:
        """Retorna metadados seguros da conta/terminal conectados (sem credenciais)."""
        with self._lock:
            if not self._connected or self._client is None:
                return {}
            term = self._client.terminal_info()
            acct = self._client.account_info()
            ver = None
            try:
                ver = self._client.version()
            except Exception:
                ver = None
            return {
                "version": ver,
                "terminal_name": _field(term, "name", ""),
                "terminal_company": _field(term, "company", ""),
                "terminal_path": _field(term, "path", ""),
                "connected": bool(_field(term, "connected", False)),
                "trade_allowed": bool(_field(term, "trade_allowed", False)),
                "account_login": _field(acct, "login", None),
                "account_server": _field(acct, "server", ""),
                "account_company": _field(acct, "company", ""),
                "account_currency": _field(acct, "currency", ""),
                "account_trade_mode": _field(acct, "trade_mode", None),
            }

    def resolve_candidates(self, symbol: str) -> List[str]:
        """Gera lista ordenada de tickers candidatos no MT5 (inclui séries contínuas B3)."""
        raw = (symbol or "").strip().upper()
        resolved = resolve_symbol(raw)
        candidates: List[str] = []

        if raw in ("WIN", "IND", "WINFUT", "WIN$N", "WIN$"):
            candidates.extend([raw if "$" in raw else resolved, resolved, "WIN$N", "WINFUT", "WIN$"])
        elif raw in ("WDO", "DOL", "WDOFUT", "WDO$N", "WDO$"):
            candidates.extend([raw if "$" in raw else resolved, resolved, "WDO$N", "WDOFUT", "WDO$"])
        elif raw in ("WSP", "ISP", "SP500", "WSPFUT", "WSP$N"):
            candidates.extend([raw if "$" in raw else resolved, resolved, "WSP$N", "WSPFUT"])
        else:
            candidates.append(resolved)
            if raw and raw != resolved:
                candidates.append(raw)

        suffix = self.config.symbol_suffix
        expanded: List[str] = []
        for cand in candidates:
            if not cand:
                continue
            if suffix and not cand.endswith(suffix):
                expanded.append(f"{cand}{suffix}")
            expanded.append(cand)
        return list(dict.fromkeys(expanded))

    def ensure_symbol(self, symbol: str) -> Optional[str]:
        """Seleciona o ativo (ou fallback vigente) na Observação do Mercado do MT5."""
        key = (symbol or "").strip().upper()
        if not key:
            return None
        with self._lock:
            if not self._connected and not self.connect():
                return None
            assert self._client is not None

            cached = self._symbol_map.get(key)
            if cached:
                info = self._client.symbol_info(cached)
                if info is not None and bool(_field(info, "visible", True)):
                    return cached

            for cand in self.resolve_candidates(key):
                try:
                    info = self._client.symbol_info(cand)
                    if info is None:
                        if not self._client.symbol_select(cand, True):
                            continue
                        info = self._client.symbol_info(cand)
                    elif not bool(_field(info, "visible", True)):
                        if not self._client.symbol_select(cand, True):
                            continue
                except Exception:
                    continue
                if info is not None:
                    self._symbol_map[key] = cand
                    self._symbol_map[cand] = cand
                    return cand

            self.last_error = f"Ativo '{key}' não encontrado/selecionável na Observação do Mercado do MT5."
            return None

    def get_resolved_symbol(self, symbol: str) -> str:
        key = (symbol or "").strip().upper()
        return self._symbol_map.get(key, resolve_symbol(key))

    def get_quote_snapshot(self, symbol: str) -> Optional[MT5QuoteSnapshot]:
        """Obtém snapshot atual de cotação via `symbol_info_tick` + `symbol_info`."""
        key = (symbol or "").strip().upper()
        if not key:
            return None
        with self._lock:
            resolved = self.ensure_symbol(key)
            if not resolved or self._client is None:
                return self._quote_cache.get(key)

            tick = self._client.symbol_info_tick(resolved)
            info = self._client.symbol_info(resolved)
            if tick is None and info is None:
                return self._quote_cache.get(key)

            last_raw = float(_field(tick, "last", 0.0) or _field(info, "last", 0.0) or 0.0)
            bid_raw = float(_field(tick, "bid", 0.0) or _field(info, "bid", 0.0) or 0.0)
            ask_raw = float(_field(tick, "ask", 0.0) or _field(info, "ask", 0.0) or 0.0)

            last_price = last_raw if last_raw > 0 else None
            bid_price = bid_raw if bid_raw > 0 else None
            ask_price = ask_raw if ask_raw > 0 else None

            open_raw = float(_field(info, "session_open", 0.0) or 0.0)
            high_raw = float(_field(info, "session_high", 0.0) or _field(info, "lasthigh", 0.0) or 0.0)
            low_raw = float(_field(info, "session_low", 0.0) or _field(info, "lastlow", 0.0) or 0.0)
            prev_close_raw = float(_field(info, "session_close", 0.0) or 0.0)
            settlement_raw = float(_field(info, "session_price_settlement", 0.0) or 0.0)
            open_interest_raw = float(_field(info, "session_interest", 0.0) or 0.0)
            session_vol_raw = float(_field(info, "session_volume", 0.0) or 0.0)
            session_deals_raw = int(_field(info, "session_deals", 0) or 0)
            last_qty = _extract_volume(tick) if tick is not None else 0.0

            ref_price = last_price or bid_price or ask_price
            change_pct: Optional[float] = None
            if ref_price is not None and prev_close_raw > 0:
                change_pct = ((ref_price - prev_close_raw) / prev_close_raw) * 100.0

            t_msc = int(_field(tick, "time_msc", 0) or 0) if tick is not None else 0
            t_sec = float(_field(tick, "time", 0.0) or _field(info, "time", 0.0) or 0.0)
            if t_msc > 0 or t_sec > 0:
                last_update = self.mt5_timestamp_to_brt(t_sec, t_msc)
            else:
                last_update = datetime.now(TZ_BRASILIA)

            snap = MT5QuoteSnapshot(
                ticker=key,
                resolved_symbol=resolved,
                last=last_price,
                bid=bid_price,
                ask=ask_price,
                bid_qty=int(round(float(_field(info, "session_buy_orders_volume", 0.0) or 0.0))),
                ask_qty=int(round(float(_field(info, "session_sell_orders_volume", 0.0) or 0.0))),
                last_qty=last_qty,
                volume=session_vol_raw if session_vol_raw > 0 else last_qty,
                trades_count=session_deals_raw,
                open_price=open_raw if open_raw > 0 else None,
                high_price=high_raw if high_raw > 0 else None,
                low_price=low_raw if low_raw > 0 else None,
                prev_close=prev_close_raw if prev_close_raw > 0 else None,
                settlement=settlement_raw if settlement_raw > 0 else None,
                open_interest=open_interest_raw if open_interest_raw > 0 else None,
                change_pct=change_pct,
                last_update=last_update,
            )
            self._quote_cache[key] = snap
            self._quote_cache[resolved] = snap
            return snap

    # Atalhos diretos compatíveis com o contrato legado do projeto
    def GetLastPrice(self, ticker: str) -> Optional[float]:
        snap = self.get_quote_snapshot(ticker)
        return snap.last if snap else None

    def GetBid(self, ticker: str) -> Optional[float]:
        snap = self.get_quote_snapshot(ticker)
        return snap.bid if snap else None

    def GetAsk(self, ticker: str) -> Optional[float]:
        snap = self.get_quote_snapshot(ticker)
        return snap.ask if snap else None

    def GetVolume(self, ticker: str) -> float:
        snap = self.get_quote_snapshot(ticker)
        return snap.volume if snap else 0.0

    def _convert_ticks(self, symbol: str, raw_ticks: Any) -> List[MT5Tick]:
        if raw_ticks is None or len(raw_ticks) == 0:
            return []
        buy_flag = self._const("TICK_FLAG_BUY", DEFAULT_TICK_FLAG_BUY)
        sell_flag = self._const("TICK_FLAG_SELL", DEFAULT_TICK_FLAG_SELL)
        result: List[MT5Tick] = []
        for item in raw_ticks:
            t_sec = float(_field(item, "time", 0.0) or 0.0)
            t_msc = int(_field(item, "time_msc", 0) or 0)
            if t_msc <= 0 and t_sec > 0:
                t_msc = int(round(t_sec * 1000.0))
            flags = int(_field(item, "flags", 0) or 0)
            last = float(_field(item, "last", 0.0) or 0.0)
            bid = float(_field(item, "bid", 0.0) or 0.0)
            ask = float(_field(item, "ask", 0.0) or 0.0)
            vol = _extract_volume(item, "volume_real", "volume")
            result.append(
                MT5Tick(
                    symbol=symbol,
                    timestamp=self.mt5_timestamp_to_brt(t_sec, t_msc),
                    time_msc=t_msc,
                    last=last,
                    bid=bid,
                    ask=ask,
                    volume=vol,
                    flags=flags,
                    aggressor=classify_tick_aggressor(flags, buy_flag=buy_flag, sell_flag=sell_flag),
                )
            )
        return result

    def get_ticks_from(
        self,
        symbol: str,
        from_dt: datetime,
        count: int = 5000,
        trade_only: bool = True,
    ) -> List[MT5Tick]:
        """Lê até `count` ticks a partir de `from_dt` (horário de Brasília)."""
        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return []
            flags = (
                self._const("COPY_TICKS_TRADE", DEFAULT_COPY_TICKS_TRADE)
                if trade_only
                else self._const("COPY_TICKS_ALL", DEFAULT_COPY_TICKS_ALL)
            )
            mt5_from = self.brt_to_mt5_datetime(from_dt)
            raw = self._client.copy_ticks_from(resolved, mt5_from, int(count), flags)
            return self._convert_ticks(resolved, raw)

    def get_ticks_range(
        self,
        symbol: str,
        start_dt: datetime,
        end_dt: datetime,
        trade_only: bool = True,
    ) -> List[MT5Tick]:
        """Lê todos os ticks no intervalo `[start_dt, end_dt]` (horário de Brasília)."""
        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return []
            flags = (
                self._const("COPY_TICKS_TRADE", DEFAULT_COPY_TICKS_TRADE)
                if trade_only
                else self._const("COPY_TICKS_ALL", DEFAULT_COPY_TICKS_ALL)
            )
            mt5_start = self.brt_to_mt5_datetime(start_dt)
            mt5_end = self.brt_to_mt5_datetime(end_dt)
            raw = self._client.copy_ticks_range(resolved, mt5_start, mt5_end, flags)
            return self._convert_ticks(resolved, raw)

    def _convert_rates(self, raw_rates: Any, timeframe_minutes: int, mark_last_open: bool = False) -> List[Candle]:
        if raw_rates is None or len(raw_rates) == 0:
            return []
        delta = timedelta(minutes=int(timeframe_minutes))
        total = len(raw_rates)
        candles: List[Candle] = []
        for idx, bar in enumerate(raw_rates):
            t_sec = float(_field(bar, "time", 0.0) or 0.0)
            open_time = self.mt5_timestamp_to_brt(t_sec)
            close_time = open_time + delta
            tick_vol = int(_field(bar, "tick_volume", 0) or 0)
            vol = _extract_volume(bar, "real_volume", "tick_volume")
            is_closed = not (mark_last_open and idx == total - 1)
            candles.append(
                Candle(
                    timeframe=int(timeframe_minutes),
                    open_time=open_time,
                    close_time=close_time,
                    open=float(_field(bar, "open", 0.0) or 0.0),
                    high=float(_field(bar, "high", 0.0) or 0.0),
                    low=float(_field(bar, "low", 0.0) or 0.0),
                    close=float(_field(bar, "close", 0.0) or 0.0),
                    volume=vol,
                    trades_count=tick_vol,
                    buy_volume=0.0,
                    sell_volume=0.0,
                    is_closed=is_closed,
                )
            )
        return candles

    def get_candles(
        self,
        symbol: str,
        timeframe_minutes: int = 1,
        count: int = 100,
        start_pos: Optional[int] = None,
        include_forming: bool = False,
    ) -> List[Candle]:
        """Obtém candles via `mt5.copy_rates_from_pos` (por padrão apenas barras fechadas)."""
        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return []
            tf_const = self._resolve_timeframe(timeframe_minutes)
            pos = (0 if include_forming else 1) if start_pos is None else int(start_pos)
            raw = self._client.copy_rates_from_pos(resolved, tf_const, pos, int(count))
            return self._convert_rates(raw, timeframe_minutes, mark_last_open=(pos == 0))

    def get_candles_range(
        self,
        symbol: str,
        timeframe_minutes: int,
        start_dt: datetime,
        end_dt: datetime,
    ) -> List[Candle]:
        """Obtém candles no intervalo `[start_dt, end_dt]` via `mt5.copy_rates_range`."""
        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return []
            tf_const = self._resolve_timeframe(timeframe_minutes)
            mt5_start = self.brt_to_mt5_datetime(start_dt)
            mt5_end = self.brt_to_mt5_datetime(end_dt)
            raw = self._client.copy_rates_range(resolved, tf_const, mt5_start, mt5_end)
            return self._convert_rates(raw, timeframe_minutes, mark_last_open=False)

    def get_candles_dataframe(
        self,
        symbol: str,
        timeframe_minutes: int = 1,
        count: int = 100,
        include_forming: bool = False,
    ):
        """Retorna candles do MT5 em `pandas.DataFrame` padronizado."""
        import pandas as pd

        candles = self.get_candles(
            symbol=symbol,
            timeframe_minutes=timeframe_minutes,
            count=count,
            include_forming=include_forming,
        )
        rows = [
            {
                "open_time": c.open_time,
                "close_time": c.close_time,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
                "trades_count": c.trades_count,
                "is_closed": c.is_closed,
            }
            for c in candles
        ]
        return pd.DataFrame(rows)

    def get_session_tick_stats(
        self,
        symbol: str,
        session_date: Optional[date] = None,
        now: Optional[datetime] = None,
    ) -> SessionTickStats:
        """Agrega VWAP, volume de agressão e marca d'água da sessão via NumPy vetorizado."""
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        target_date = session_date or ref_now.date()
        open_t = default_session_start_for_ticker(symbol)
        session_start = datetime.combine(target_date, open_t, tzinfo=TZ_BRASILIA)
        if session_date is not None and session_date < ref_now.date():
            session_end = datetime.combine(target_date, dt_time(18, 35), tzinfo=TZ_BRASILIA)
        else:
            session_end = max(ref_now, session_start)

        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return SessionTickStats(symbol=resolve_symbol(symbol), session_start=session_start)
            flags_mode = self._const("COPY_TICKS_TRADE", DEFAULT_COPY_TICKS_TRADE)
            buy_flag = self._const("TICK_FLAG_BUY", DEFAULT_TICK_FLAG_BUY)
            sell_flag = self._const("TICK_FLAG_SELL", DEFAULT_TICK_FLAG_SELL)
            raw = self._client.copy_ticks_range(
                resolved,
                self.brt_to_mt5_datetime(session_start),
                self.brt_to_mt5_datetime(session_end),
                flags_mode,
            )

        if raw is None or len(raw) == 0:
            return SessionTickStats(symbol=resolved, session_start=session_start)

        dtype_names = getattr(getattr(raw, "dtype", None), "names", None)
        if dtype_names and "last" in dtype_names and "flags" in dtype_names:
            last = np.asarray(raw["last"], dtype=np.float64)
            vol_real = np.asarray(raw["volume_real"], dtype=np.float64) if "volume_real" in dtype_names else np.zeros_like(last)
            vol_int = np.asarray(raw["volume"], dtype=np.float64) if "volume" in dtype_names else np.zeros_like(last)
            vol = np.where(vol_real > 0.0, vol_real, vol_int)
            flags = np.asarray(raw["flags"], dtype=np.int64)
            if "time_msc" in dtype_names:
                time_msc = np.asarray(raw["time_msc"], dtype=np.int64)
            else:
                time_msc = (np.asarray(raw["time"], dtype=np.int64) * 1000)

            valid = (last > 0.0) & (vol > 0.0)
            valid_last = last[valid]
            valid_vol = vol[valid]
            cum_pv = float(np.dot(valid_last, valid_vol)) if valid_last.size else 0.0
            cum_vol = float(np.sum(valid_vol)) if valid_vol.size else 0.0
            trades_count = int(valid_last.size)

            is_buy = (flags & buy_flag) != 0
            is_sell = (flags & sell_flag) != 0
            only_buy = valid & is_buy & (~is_sell)
            only_sell = valid & is_sell & (~is_buy)

            first_valid_msc = int(time_msc[int(np.argmax(valid))]) if trades_count > 0 else None
            last_msc = int(np.max(time_msc))
            tail_mask = time_msc == last_msc
            wm: Counter = Counter()
            for p_v, q_v, f_v in zip(last[tail_mask].tolist(), vol[tail_mask].tolist(), flags[tail_mask].tolist()):
                wm[(float(p_v), float(q_v), int(f_v))] += 1

            return SessionTickStats(
                symbol=resolved,
                session_start=session_start,
                cum_pv=cum_pv,
                cum_volume=cum_vol,
                trades_count=trades_count,
                agr_vol_buy=float(np.sum(vol[only_buy])) if np.any(only_buy) else 0.0,
                agr_vol_sell=float(np.sum(vol[only_sell])) if np.any(only_sell) else 0.0,
                agr_neg_buy=int(np.count_nonzero(only_buy)),
                agr_neg_sell=int(np.count_nonzero(only_sell)),
                first_valid_time_msc=first_valid_msc,
                last_tick_msc=last_msc,
                watermark_counts=dict(wm),
            )

        ticks = self._convert_ticks(resolved, raw)
        cum_pv = 0.0
        cum_vol = 0.0
        trades_count = 0
        agr_vol_buy = 0.0
        agr_vol_sell = 0.0
        agr_neg_buy = 0
        agr_neg_sell = 0
        first_valid_msc = None
        last_msc = None
        wm_fallback: Counter = Counter()
        for tk in ticks:
            key = (tk.last, tk.volume, tk.flags)
            if last_msc is None or tk.time_msc > last_msc:
                last_msc = tk.time_msc
                wm_fallback = Counter({key: 1})
            elif tk.time_msc == last_msc:
                wm_fallback[key] += 1
            if tk.last > 0.0 and tk.volume > 0.0:
                if first_valid_msc is None:
                    first_valid_msc = tk.time_msc
                cum_pv += tk.last * tk.volume
                cum_vol += tk.volume
                trades_count += 1
                if tk.aggressor == AggressorSide.BUY:
                    agr_vol_buy += tk.volume
                    agr_neg_buy += 1
                elif tk.aggressor == AggressorSide.SELL:
                    agr_vol_sell += tk.volume
                    agr_neg_sell += 1

        return SessionTickStats(
            symbol=resolved,
            session_start=session_start,
            cum_pv=cum_pv,
            cum_volume=cum_vol,
            trades_count=trades_count,
            agr_vol_buy=agr_vol_buy,
            agr_vol_sell=agr_vol_sell,
            agr_neg_buy=agr_neg_buy,
            agr_neg_sell=agr_neg_sell,
            first_valid_time_msc=first_valid_msc,
            last_tick_msc=last_msc,
            watermark_counts=dict(wm_fallback),
        )

    def get_daily_vwap(
        self,
        symbol: str,
        session_date: Optional[date] = None,
        now: Optional[datetime] = None,
    ) -> VWAPResult:
        """
        Calcula a VWAP Diária da sessão:
          1. Primária (exata): ticks `COPY_TICKS_TRADE` desde a abertura (`sum(last * vol) / sum(vol)`),
             agregados de forma vetorizada em NumPy.
          2. Fallback: candles `M1` da sessão ponderando preço típico `(H + L + C) / 3` pelo volume real.
        """
        ref_now = ensure_brt(now or datetime.now(TZ_BRASILIA))
        target_date = session_date or ref_now.date()
        stats = self.get_session_tick_stats(symbol, session_date=session_date, now=ref_now)
        if stats.cum_volume > 0.0:
            return VWAPResult(
                symbol=stats.symbol,
                value=stats.vwap,
                cum_pv=stats.cum_pv,
                cum_volume=stats.cum_volume,
                trades_count=stats.trades_count,
                source="MT5_TICKS",
                session_start=stats.session_start,
            )

        session_start = stats.session_start
        session_end = (
            datetime.combine(target_date, dt_time(18, 35), tzinfo=TZ_BRASILIA)
            if (session_date is not None and session_date < ref_now.date())
            else max(ref_now, session_start)
        )
        cum_pv = 0.0
        cum_vol = 0.0
        count = 0
        bars = self.get_candles_range(stats.symbol, 1, session_start, session_end)
        for bar in bars:
            if bar.volume > 0.0 and bar.high > 0.0 and bar.low > 0.0:
                typical = (bar.high + bar.low + bar.close) / 3.0
                cum_pv += typical * bar.volume
                cum_vol += bar.volume
                count += 1

        if cum_vol > 0.0:
            return VWAPResult(
                symbol=stats.symbol,
                value=cum_pv / cum_vol,
                cum_pv=cum_pv,
                cum_volume=cum_vol,
                trades_count=count,
                source="MT5_M1_FALLBACK",
                session_start=session_start,
            )

        return VWAPResult(
            symbol=stats.symbol,
            value=None,
            cum_pv=0.0,
            cum_volume=0.0,
            trades_count=0,
            source="UNAVAILABLE",
            session_start=session_start,
        )

    def get_prior_settlement(self, symbol: str) -> SettlementResult:
        """
        Retorna Prior Cote / Ajuste Anterior em ordem determinística de prioridade:
          1. Override explícito `MT5_PRIOR_AJUSTE` no `.env` (para o ativo principal).
          2. `symbol_info(symbol).session_price_settlement` (> 0).
          3. `symbol_info(symbol).session_close` (> 0).
          4. Fechamento do último candle diário fechado (`TIMEFRAME_D1`, posição 1).
        """
        resolved = self.ensure_symbol(symbol) or resolve_symbol(symbol)
        default_res = self.get_resolved_symbol(self.config.default_symbol)
        if (
            self.config.prior_ajuste is not None
            and self.config.prior_ajuste > 0.0
            and resolved.upper() in (self.config.default_symbol.upper(), default_res.upper())
        ):
            return SettlementResult(symbol=resolved, value=self.config.prior_ajuste, source="MANUAL")

        with self._lock:
            if self._connected and self._client is not None:
                info = self._client.symbol_info(resolved)
                settlement = float(_field(info, "session_price_settlement", 0.0) or 0.0)
                if settlement > 0.0:
                    return SettlementResult(symbol=resolved, value=settlement, source="MT5_SETTLEMENT")
                prev_close = float(_field(info, "session_close", 0.0) or 0.0)
                if prev_close > 0.0:
                    return SettlementResult(symbol=resolved, value=prev_close, source="MT5_SESSION_CLOSE")

        d1_bars = self.get_candles(resolved, timeframe_minutes=1440, count=1, start_pos=1)
        if d1_bars and d1_bars[-1].close > 0.0:
            return SettlementResult(symbol=resolved, value=d1_bars[-1].close, source="MT5_D1_CLOSE")

        return SettlementResult(symbol=resolved, value=None, source="UNAVAILABLE")

    def subscribe_book(self, symbol: str) -> bool:
        """Habilita assinatura de Book de Ofertas (DOM/L2) para o ativo no MT5."""
        if not self.config.enable_book:
            return False
        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return False
            if resolved in self._book_symbols:
                return True
            try:
                ok = bool(self._client.market_book_add(resolved))
            except Exception:
                ok = False
            if ok:
                self._book_symbols.add(resolved)
            return ok

    def get_book_snapshot(self, symbol: str, depth: int = 10) -> Optional[BookSnapshot]:
        """Lê Book L2 via `market_book_get`, com fallback para topo L1 (`bid`/`ask`)."""
        now = datetime.now(TZ_BRASILIA)
        with self._lock:
            resolved = self.ensure_symbol(symbol)
            if not resolved or self._client is None:
                return None

            if self.config.enable_book and (resolved in self._book_symbols or self.subscribe_book(resolved)):
                try:
                    entries = self._client.market_book_get(resolved)
                except Exception:
                    entries = None
                if entries:
                    buy_types = {
                        self._const("BOOK_TYPE_BUY", DEFAULT_BOOK_TYPE_BUY),
                        self._const("BOOK_TYPE_BUY_MARKET", DEFAULT_BOOK_TYPE_BUY_MARKET),
                    }
                    sell_types = {
                        self._const("BOOK_TYPE_SELL", DEFAULT_BOOK_TYPE_SELL),
                        self._const("BOOK_TYPE_SELL_MARKET", DEFAULT_BOOK_TYPE_SELL_MARKET),
                    }
                    bids: List[BookLevel] = []
                    asks: List[BookLevel] = []
                    for entry in entries:
                        b_type = int(_field(entry, "type", 0) or 0)
                        price = float(_field(entry, "price", 0.0) or 0.0)
                        qty = int(round(_extract_volume(entry, "volume_real", "volume")))
                        if price <= 0.0 or qty <= 0:
                            continue
                        level = BookLevel(price=price, quantity=qty)
                        if b_type in buy_types:
                            bids.append(level)
                        elif b_type in sell_types:
                            asks.append(level)
                    bids.sort(key=lambda lv: lv.price, reverse=True)
                    asks.sort(key=lambda lv: lv.price)
                    if bids or asks:
                        return BookSnapshot(timestamp=now, bids=bids[:depth], asks=asks[:depth])

        snap = self.get_quote_snapshot(symbol)
        if snap and (snap.bid is not None or snap.ask is not None):
            bids = [BookLevel(price=snap.bid, quantity=max(0, snap.bid_qty))] if snap.bid is not None else []
            asks = [BookLevel(price=snap.ask, quantity=max(0, snap.ask_qty))] if snap.ask is not None else []
            return BookSnapshot(timestamp=snap.last_update or now, bids=bids, asks=asks)
        return None
