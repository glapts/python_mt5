"""
core/smc/vwap_smc_config.py
========================================================================================
Configuração e Feature Flags da Fase 1 (Evolução WIN: MT5 + VWAP/SMC + Shadow Logging).

Todas as novas regras e integrações permanecem desativadas por padrão
(`ENABLE_VWAP_SMC_FASE1=False`), preservando 100% do comportamento legado quando a flag
não é habilitada explicitamente.
========================================================================================
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time as dt_time
from pathlib import Path
from typing import Dict, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_RTD_PLAYERS: Tuple[str, ...] = (
    "Goldman",
    "Merrill",
    "UBS",
    "JP Morgan",
    "Morgan",
    "BTG",
)


def _load_dotenv_local(env_path: Optional[Path] = None) -> Dict[str, str]:
    """Lê `.env` da raiz do workspace sem sobrescrever variáveis já exportadas."""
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


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "sim", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip().replace(",", "."))
    except ValueError:
        return default


def _env_hhmm(name: str, default: dt_time) -> dt_time:
    raw = os.getenv(name)
    if not raw or ":" not in raw:
        return default
    try:
        parts = [int(p.strip()) for p in raw.strip().split(":")]
        return dt_time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
    except (ValueError, IndexError):
        return default


def _env_players(name: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    items = tuple(p.strip() for p in raw.split(",") if p.strip())
    return items or default


@dataclass
class Fase1Config:
    """Parâmetros operacionais e feature flags da Fase 1 (SPEC_MT5_VWAP_SMC_FASE1.md)."""

    # --- Feature Flags Principais ---
    enable_vwap_smc_fase1: bool = False
    enable_fase2a_h41: bool = False  # Perfil estrutural H41 validado em 47 pregões reais (IS+OOS)
    enable_market_order_fast_path: bool = True
    skip_order_check_on_market: bool = True
    enable_htf_confluence_filter: bool = True
    enable_shadow_limit_2m: bool = True
    enable_profit_rtd_shadow: bool = False
    # Fase 1 / Fase 2A: Profit RTD / Saldo OCR seguem estritamente em modo sombra (até validação Fase 2B)
    enable_profit_veto: bool = False
    enable_profit_target_extender: bool = False
    # Modo DEMO / PAPER_LIVE: pregão sem desligamento precoce ou veto cross-market
    full_session_demo: bool = True
    allow_cross_market_veto: bool = False

    # --- Filtros Estruturais Modulares Fase 2A (defaults preservam 100% da Fase 1) ---
    allow_stretched_trend_with_htf: bool = True   # False na H41: corta TENDENCIA_VWAP > trend_max_dist_pts (350 pts)
    block_htf_fvg_60m: bool = False               # True na H41: bloqueia entradas contra ímã FVG_60M
    trend_min_vwap_sustained_bars: int = 1        # 10 na H41: exige >=10 candles M1 do mesmo lado da VWAP em TENDENCIA_VWAP

    # --- Payoff e Corredor de Stop (Seções 1 e 5) ---
    target_pts: float = 175.0
    max_stop_pts: float = 150.0
    morning_max_stop_pts: Optional[float] = None  # Opcional (H41 adaptativo): teto de stop matinal (< morning_max_stop_until)
    morning_max_stop_until: dt_time = dt_time(13, 0)
    min_stop_pts: float = 60.0
    adjust_short_stop_to_min: bool = True
    stop_buffer_pts: float = 20.0
    tick_size: float = 5.0

    # --- Máquina de Estados Determinística M1 (Seção 4) ---
    pivot_k: int = 2  # 2 ou 3 candles para cada lado
    min_swing_pts: float = 100.0
    engulf_mode: str = "STRICT"  # "STRICT" (C_t < L_{t-1}) | "BODY" (C_t < O_{t-1})
    require_sweep_on_engulf: bool = False
    wick_body_ratio: float = 2.0
    close_extreme_pct: float = 0.35
    min_doji_wick_pts: float = 15.0
    vol_sma_period: int = 20
    vol_multiplier: float = 1.2
    trend_max_dist_pts: float = 350.0
    stretch_min_pts: float = 600.0
    stretch_min_sigma: float = 2.0
    min_vwap_bars_for_sigma: int = 5
    vwap_sustained_bars: int = 1

    # --- Confluência Espacial HTF ---
    htf_timeframes: Tuple[int, ...] = (5, 10, 15, 30, 60)
    htf_warmup_bars: int = 120
    htf_confluence_tolerance_pts: float = 40.0
    htf_min_fvg_size: float = 10.0

    # --- Shadow Simulator de Ordem Limite 2m (Seção 5.2) ---
    shadow_limit_ttl_seconds: int = 120
    shadow_limit_invalidate_favor_pts: float = 100.0

    # --- Profit RTD Shadow Collector (Seção 3.2) ---
    rtd_prog_id: str = "RTDTrading.RtdServer"
    rtd_topic_suffix: str = "_F_0"
    rtd_players: Tuple[str, ...] = DEFAULT_RTD_PLAYERS
    rtd_poll_interval_ms: int = 200
    rtd_window_short_sec: float = 15.0
    rtd_window_long_sec: float = 30.0
    rtd_use_subprocess: bool = True
    rtd_topic_fallback_timeout_sec: float = 3.0
    enable_profit_saldo_ocr: bool = True
    saldo_ocr_poll_interval_ms: int = 1000
    saldo_ocr_scale: int = 3
    roll_on_expiry_day: bool = False  # Opcional: rola WIN automaticamente no dia do vencimento (ex.: 16/12 -> WING27)

    # --- Janela e Latência MT5 ---
    entry_start_demo: dt_time = dt_time(9, 3)
    entry_end_demo: dt_time = dt_time(17, 0)
    poll_interval_ms: int = 50

    # --- Caminhos de Telemetria (Seção 6) ---
    telemetry_csv_path: Path = PROJECT_ROOT / "data" / "fase1_vwap_smc_sinais.csv"
    telemetry_jsonl_path: Path = PROJECT_ROOT / "data" / "fase1_vwap_smc_sinais.jsonl"

    def __post_init__(self) -> None:
        self.pivot_k = max(2, min(3, int(self.pivot_k)))
        self.engulf_mode = str(self.engulf_mode or "STRICT").strip().upper()
        if self.engulf_mode not in ("STRICT", "BODY"):
            raise ValueError(f"engulf_mode inválido: {self.engulf_mode!r}. Use 'STRICT' ou 'BODY'.")
        self.target_pts = max(5.0, float(self.target_pts))
        self.max_stop_pts = max(5.0, float(self.max_stop_pts))
        if self.morning_max_stop_pts is not None:
            val_m = float(self.morning_max_stop_pts)
            self.morning_max_stop_pts = max(5.0, val_m) if val_m > 0.0 else None
        self.min_stop_pts = max(5.0, float(self.min_stop_pts))
        self.stop_buffer_pts = max(0.0, float(self.stop_buffer_pts))
        self.tick_size = max(0.01, float(self.tick_size))
        self.min_swing_pts = max(5.0, float(self.min_swing_pts))
        self.vol_sma_period = max(2, int(self.vol_sma_period))
        self.vol_multiplier = max(0.1, float(self.vol_multiplier))
        self.trend_max_dist_pts = max(0.0, float(self.trend_max_dist_pts))
        self.stretch_min_pts = max(0.0, float(self.stretch_min_pts))
        self.stretch_min_sigma = max(0.1, float(self.stretch_min_sigma))
        self.vwap_sustained_bars = max(1, int(self.vwap_sustained_bars))
        self.trend_min_vwap_sustained_bars = max(1, int(self.trend_min_vwap_sustained_bars))
        self.shadow_limit_ttl_seconds = max(10, int(self.shadow_limit_ttl_seconds))
        self.shadow_limit_invalidate_favor_pts = max(5.0, float(self.shadow_limit_invalidate_favor_pts))
        self.poll_interval_ms = max(25, int(self.poll_interval_ms))
        self.telemetry_csv_path = Path(self.telemetry_csv_path)
        self.telemetry_jsonl_path = Path(self.telemetry_jsonl_path)
        # Garantia inviolável das Fases 1 e 2A (Profit RTD / Saldo OCR permanecem em modo sombra até Fase 2B)
        self.enable_profit_veto = False
        self.enable_profit_target_extender = False

    def effective_max_stop_pts(self, ref_time: Optional[dt_time] = None) -> float:
        """
        Retorna o teto efetivo de stop estrutural para o horário BRT informado.
        Quando `morning_max_stop_pts` está ativo (perfil H41 adaptativo), usa o teto
        matinal (`200 pts`) antes de `morning_max_stop_until` (`13:00`) e `max_stop_pts`
        (`150 pts`) a partir desse horário, acompanhando a curva de volatilidade B3.
        """
        if (
            self.morning_max_stop_pts is not None
            and self.morning_max_stop_pts > 0.0
            and ref_time is not None
            and ref_time < self.morning_max_stop_until
        ):
            return float(self.morning_max_stop_pts)
        return float(self.max_stop_pts)

    def apply_fase2a_h41_profile(self, *, use_dedicated_telemetry: bool = True) -> "Fase1Config":
        """
        Aplica o perfil estrutural Fase 2A (H41 Adaptativo) validado nos 47 pregões reais (Out+Nov IS e Dez OOS):
          - Janela de entradas: 10:00-17:00 BRT (neutraliza assimetria 09h-10h)
          - Payoff: Alvo +300 pts / Stop adaptativo 60-200 pts (<13:00) e 60-150 pts (>=13:00) (Buffer +20 pts)
          - TENDENCIA_VWAP estritamente <= 350 pts da VWAP (`allow_stretched_trend_with_htf=False`)
          - Bloqueio de ímã `FVG_60M` (`block_htf_fvg_60m=True`)
          - Anti-chop VWAP: >= 10 candles M1 sustentados do mesmo lado da VWAP em TENDENCIA_VWAP
          - Players Americanos (`SALDO_OCR` / RTD) permanecem em Modo Sombra (VETO=False)
        """
        self.enable_vwap_smc_fase1 = True
        self.enable_fase2a_h41 = True
        self.entry_start_demo = dt_time(10, 0)
        self.entry_end_demo = dt_time(17, 0)
        self.target_pts = 300.0
        self.max_stop_pts = 150.0
        self.morning_max_stop_pts = 200.0
        self.morning_max_stop_until = dt_time(13, 0)
        self.trend_max_dist_pts = 350.0
        self.allow_stretched_trend_with_htf = False
        self.block_htf_fvg_60m = True
        self.trend_min_vwap_sustained_bars = 10
        self.enable_profit_veto = False
        self.enable_profit_target_extender = False
        if use_dedicated_telemetry:
            default_f1_csv = PROJECT_ROOT / "data" / "fase1_vwap_smc_sinais.csv"
            default_f1_jsonl = PROJECT_ROOT / "data" / "fase1_vwap_smc_sinais.jsonl"
            if self.telemetry_csv_path == default_f1_csv:
                self.telemetry_csv_path = PROJECT_ROOT / "data" / "fase2a_h41_sinais.csv"
            if self.telemetry_jsonl_path == default_f1_jsonl:
                self.telemetry_jsonl_path = PROJECT_ROOT / "data" / "fase2a_h41_sinais.jsonl"
        return self

    @classmethod
    def from_env(
        cls,
        env_path: Optional[Path] = None,
        enabled_override: Optional[bool] = None,
        fase2a_h41_override: Optional[bool] = None,
    ) -> "Fase1Config":
        _load_dotenv_local(env_path)

        fase2a_h41 = (
            _env_bool("ENABLE_FASE2A_H41", False)
            if fase2a_h41_override is None
            else bool(fase2a_h41_override)
        )
        enabled = (
            (_env_bool("ENABLE_VWAP_SMC_FASE1", False) or fase2a_h41)
            if enabled_override is None
            else bool(enabled_override)
        )

        default_csv_name = "fase2a_h41_sinais.csv" if fase2a_h41 else "fase1_vwap_smc_sinais.csv"
        default_jsonl_name = "fase2a_h41_sinais.jsonl" if fase2a_h41 else "fase1_vwap_smc_sinais.jsonl"

        csv_raw = os.getenv("FASE1_TELEMETRY_CSV_PATH", "").strip()
        csv_path = Path(csv_raw) if csv_raw else (PROJECT_ROOT / "data" / default_csv_name)
        if not csv_path.is_absolute():
            csv_path = PROJECT_ROOT / csv_path

        jsonl_raw = os.getenv("FASE1_TELEMETRY_JSONL_PATH", "").strip()
        jsonl_path = Path(jsonl_raw) if jsonl_raw else (PROJECT_ROOT / "data" / default_jsonl_name)
        if not jsonl_path.is_absolute():
            jsonl_path = PROJECT_ROOT / jsonl_path

        # Defaults dinâmicos: preservam 100% da Fase 1 quando ENABLE_FASE2A_H41=false,
        # e aplicam H41 adaptativo automaticamente quando ENABLE_FASE2A_H41=true (ou --fase2a).
        def_target = 300.0 if fase2a_h41 else 175.0
        def_morning_max_stop: Optional[float] = 200.0 if fase2a_h41 else None
        raw_morning_sl = os.getenv("FASE1_MORNING_MAX_STOP_PTS", "").strip()
        if raw_morning_sl:
            try:
                parsed_m = float(raw_morning_sl.replace(",", "."))
                morning_max_stop: Optional[float] = parsed_m if parsed_m > 0.0 else None
            except ValueError:
                morning_max_stop = def_morning_max_stop
        else:
            morning_max_stop = def_morning_max_stop

        def_entry_start = dt_time(10, 0) if fase2a_h41 else dt_time(9, 3)
        def_allow_stretched = (not fase2a_h41)
        def_block_fvg60 = fase2a_h41
        def_trend_sust = 10 if fase2a_h41 else 1

        return cls(
            enable_vwap_smc_fase1=enabled,
            enable_fase2a_h41=fase2a_h41,
            enable_market_order_fast_path=_env_bool("ENABLE_MARKET_ORDER_FAST_PATH", True),
            skip_order_check_on_market=_env_bool("FASE1_SKIP_ORDER_CHECK_ON_MARKET", True),
            enable_htf_confluence_filter=_env_bool("ENABLE_HTF_CONFLUENCE_FILTER", True),
            enable_shadow_limit_2m=_env_bool("ENABLE_SHADOW_LIMIT_2M", True),
            enable_profit_rtd_shadow=_env_bool("ENABLE_PROFIT_RTD_SHADOW", False),
            enable_profit_veto=False,
            enable_profit_target_extender=False,
            full_session_demo=_env_bool("FASE1_FULL_SESSION_DEMO", True),
            allow_cross_market_veto=_env_bool("FASE1_CROSS_MARKET_VETO", False),
            allow_stretched_trend_with_htf=_env_bool("FASE1_ALLOW_STRETCHED_TREND_HTF", def_allow_stretched),
            block_htf_fvg_60m=_env_bool("FASE1_BLOCK_HTF_FVG_60M", def_block_fvg60),
            trend_min_vwap_sustained_bars=_env_int("FASE1_TREND_MIN_VWAP_SUSTAINED_BARS", def_trend_sust),
            target_pts=_env_float("FASE1_TARGET_PTS", def_target),
            max_stop_pts=_env_float("FASE1_MAX_STOP_PTS", 150.0),
            morning_max_stop_pts=morning_max_stop,
            morning_max_stop_until=_env_hhmm("FASE1_MORNING_MAX_STOP_UNTIL", dt_time(13, 0)),
            min_stop_pts=_env_float("FASE1_MIN_STOP_PTS", 60.0),
            adjust_short_stop_to_min=_env_bool("FASE1_ADJUST_SHORT_STOP_TO_MIN", True),
            stop_buffer_pts=_env_float("FASE1_STOP_BUFFER_PTS", 20.0),
            pivot_k=_env_int("FASE1_PIVOT_K", 2),
            min_swing_pts=_env_float("FASE1_MIN_SWING_PTS", 100.0),
            engulf_mode=os.getenv("FASE1_ENGULF_MODE", "STRICT").strip().upper() or "STRICT",
            require_sweep_on_engulf=_env_bool("FASE1_REQUIRE_SWEEP", False),
            wick_body_ratio=_env_float("FASE1_WICK_BODY_RATIO", 2.0),
            close_extreme_pct=_env_float("FASE1_CLOSE_EXTREME_PCT", 0.35),
            vol_sma_period=_env_int("FASE1_VOL_SMA_PERIOD", 20),
            vol_multiplier=_env_float("FASE1_VOL_MULTIPLIER", 1.2),
            trend_max_dist_pts=_env_float("FASE1_TREND_MAX_DIST_PTS", 350.0),
            stretch_min_pts=_env_float("FASE1_STRETCH_MIN_PTS", 600.0),
            stretch_min_sigma=_env_float("FASE1_STRETCH_MIN_SIGMA", 2.0),
            htf_confluence_tolerance_pts=_env_float("FASE1_HTF_TOLERANCE_PTS", 40.0),
            shadow_limit_ttl_seconds=_env_int("FASE1_SHADOW_LIMIT_TTL_SEC", 120),
            shadow_limit_invalidate_favor_pts=_env_float("FASE1_SHADOW_LIMIT_INVALIDATE_PTS", 100.0),
            rtd_prog_id=os.getenv("PROFIT_RTD_PROG_ID", "RTDTrading.RtdServer").strip() or "RTDTrading.RtdServer",
            rtd_topic_suffix=os.getenv("PROFIT_RTD_TOPIC_SUFFIX", "_F_0").strip(),
            rtd_players=_env_players("PROFIT_RTD_PLAYERS", DEFAULT_RTD_PLAYERS),
            rtd_poll_interval_ms=_env_int("PROFIT_RTD_POLL_MS", 200),
            rtd_window_short_sec=_env_float("PROFIT_RTD_WIN_SHORT_SEC", 15.0),
            rtd_window_long_sec=_env_float("PROFIT_RTD_WIN_LONG_SEC", 30.0),
            rtd_use_subprocess=_env_bool("PROFIT_RTD_SUBPROCESS", True),
            rtd_topic_fallback_timeout_sec=_env_float("PROFIT_RTD_TOPIC_FALLBACK_SEC", 3.0),
            enable_profit_saldo_ocr=_env_bool("ENABLE_PROFIT_SALDO_OCR", True),
            saldo_ocr_poll_interval_ms=_env_int("PROFIT_SALDO_OCR_POLL_MS", 1000),
            saldo_ocr_scale=_env_int("PROFIT_SALDO_OCR_SCALE", 3),
            roll_on_expiry_day=_env_bool("FASE1_ROLL_ON_EXPIRY_DAY", False),
            entry_start_demo=_env_hhmm("FASE1_ENTRY_START", def_entry_start),
            entry_end_demo=_env_hhmm("FASE1_ENTRY_END", dt_time(17, 0)),
            poll_interval_ms=_env_int("FASE1_POLL_INTERVAL_MS", 50),
            telemetry_csv_path=csv_path,
            telemetry_jsonl_path=jsonl_path,
        )
