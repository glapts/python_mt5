"""
whale_ny_monitor_v2.py
===============================================================================
Monitor Paralelo Whale Flow v2 — MetaTrader 5 Contínuo + Clipboard/CSV Opcional para TIER 1
Integrado ao adaptador nativo `core.smc.whale_flow_v2.from_mt5_tick`.

Mantém `whale_ny_monitor.py` 100% intacto como fallback operacional.

Destaques em relação à v1:
  - DDE contínuo durante todo o pregão (candles 1m/2m/5m e Delta real via
    AGRVOLC/AGRVOLV/AGRSALDO/AGRNEGC/AGRNEGV — sem +20 fictício de CHoCH/Delta).
  - Radar automático: quando o WIN entra em zona 60m válida e o ticket médio
    salta, alerta no console/som para pressionar F8 no instante certo.
  - Leitura nativa do Clipboard Win32 via GetClipboardSequenceNumber() (zero
    subprocess PowerShell a cada segundo).
  - Cross-Market real via DDE (inclui WDO, WSP, DI1F29, PETR4, VALE3, ITUB4)
    integrado ao `allowed_direction` e `basket_regime` de `data/runtime_state.json`.
  - Máquina de estados em 2 estágios (ARMADO -> CONFIRMADO / INVALIDADO) com
    aviso sonoro quando o preço retorna à faixa de reteste (VWAP/POC) do TIER 1.
  - Suporta leitura de `Negócios` (agressor + absorvedor passivo) e `Ordem Original`.
===============================================================================
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import threading
import time
import winsound
from collections import Counter
from ctypes import wintypes
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.contract import (
    get_current_sp500_contract,
    get_current_wdo_contract,
    resolve_symbol,
)
from core.smc.whale_flow_v2 import (
    ArmedWhaleSetup,
    CrossMarketContext,
    InstitutionalCluster,
    NormalizedTapeTrade,
    SMCZoneRepository,
    WhaleFlowV2Engine,
    WhaleV2Config,
    WhaleV2Signal,
    ZoneRadarAlert,
    load_times_trades_csv,
    make_passive_defense_fast_config,
    parse_times_trades_text,
)
from whale_ny_monitor import (
    ANSI_BG_GREEN,
    ANSI_BG_RED,
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_MAGENTA,
    ANSI_RED,
    ANSI_RESET,
    ANSI_WHITE,
    ANSI_YELLOW,
    start_f8_hotkey_listener,
)

CF_UNICODETEXT = 13


def _configure_win32_clipboard():
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    return user32, kernel32


def read_clipboard_unicode(user32, kernel32, retries: int = 3) -> Optional[str]:
    """Lê texto UTF-16 do clipboard Win32 de forma segura em Python 64-bit."""
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    for _ in range(retries):
        if user32.OpenClipboard(None):
            try:
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return None
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return None


def _parse_dde_float(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    cleaned = raw.strip().replace("%", "").replace("+", "").replace("*", "").replace(" ", "")
    if not cleaned or cleaned in ("-", "N/D", "#N/D"):
        return None
    if "." in cleaned and "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif cleaned.count(".") >= 1 and all(len(p) == 3 for p in cleaned.lstrip("-").split(".")[1:]):
        cleaned = cleaned.replace(".", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _fmt_pts(val: float) -> str:
    return f"{val:,.0f}".replace(",", ".")


def _beep_async(pattern: Tuple[Tuple[int, int], ...]) -> None:
    def _run():
        for freq, dur in pattern:
            try:
                winsound.Beep(freq, dur)
            except Exception:
                break

    threading.Thread(target=_run, daemon=True).start()


def append_signal_json(path: str, signal: WhaleV2Signal) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = asdict(signal)
    payload["timestamp"] = signal.timestamp.isoformat(timespec="milliseconds")
    payload["armed_at"] = signal.armed_at.isoformat(timespec="milliseconds")
    records: List[Dict[str, Any]] = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                records = loaded
        except Exception:
            records = []
    records.append(payload)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records[-500:], f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


class WhaleV2Console:
    @staticmethod
    def banner(symbol: str, zones_count: int, cfg: WhaleV2Config, retest_timeout: float, pilot_enabled: bool = False) -> None:
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}╔{'═' * 78}╗{ANSI_RESET}")
        print(f"{ANSI_BOLD}{ANSI_CYAN}║ {'WHALE FLOW V2 — DDE CONTÍNUO + F8 GUIADO + RETESTE TIER 1'.center(76)} ║{ANSI_RESET}")
        print(f"{ANSI_BOLD}{ANSI_CYAN}╚{'═' * 78}╝{ANSI_RESET}")
        print(f" {ANSI_BOLD}Ativo Principal  :{ANSI_RESET} {symbol}  |  Fallback v1 preservado intacto")
        print(f" {ANSI_BOLD}Zonas SMC 60m    :{ANSI_RESET} {zones_count} zonas ativas (data/niveis_60m.json)")
        tier_mode = "SOMENTE TIER_1_US" if cfg.tier1_only else "TIER_1_US + TIER_2_GLOBAL + TIER_3_DMA (c/ macro)"
        if cfg.passive_only:
            tier_mode += " [SOMENTE ABSORÇÃO PASSIVA]"
        print(f" {ANSI_BOLD}Filtro Players   :{ANSI_RESET} {tier_mode} | OUTROS bloqueado")
        print(
            f" {ANSI_BOLD}Absorção Passiva :{ANSI_RESET} TIER_1_US >= {cfg.min_qty_tier1_passive} cts | "
            f"TIER_2_GLOBAL >= {cfg.min_qty_tier2_passive or cfg.min_qty_tier2} cts | "
            f"janela {cfg.passive_window_seconds:.0f}s / banda {cfg.passive_band_pts:.0f} pts"
        )
        print(f" {ANSI_BOLD}Travas Ativas    :{ANSI_RESET} CHoCH 2m real + Rejeição 5m + Delta real | "
              f"P&D 50%: {'ON' if cfg.require_premium_discount else 'OFF'} | "
              f"allowed_direction: {'VETO' if cfg.enforce_allowed_direction else 'AVISO'}")
        if pilot_enabled:
            print(
                f" {ANSI_BOLD}{ANSI_MAGENTA}Piloto C4 Ativo  :{ANSI_RESET} PASSIVE_DEFENSE_FAST paralelo "
                f"(5m sem rompimento, min_score=60, SL estrutural)"
            )
        print(f" {ANSI_BOLD}Dica de Aba      :{ANSI_RESET} Para detectar absorvedor passivo TIER 1, dê F8 na aba 'Negócios'.")
        print(f" {ANSI_BOLD}Reteste Alvo     :{ANSI_RESET} Alerta automático ao tocar VWAP/POC em até {retest_timeout:.0f}s.")
        print(f"{ANSI_CYAN}{'─' * 80}{ANSI_RESET}\n", flush=True)

    @staticmethod
    def radar(alert: ZoneRadarAlert) -> None:
        _beep_async(((1050, 90), (1400, 120)))
        d_col = ANSI_GREEN if alert.direction == "LONG" else ANSI_RED
        print(
            f"[{alert.timestamp.strftime('%H:%M:%S')}] {ANSI_BOLD}{ANSI_YELLOW}📡 [RADAR DDE — {d_col}{alert.direction}{ANSI_YELLOW}]{ANSI_RESET} "
            f"@ {_fmt_pts(alert.price)} | {alert.message}",
            flush=True,
        )

    @staticmethod
    def cluster(cl: InstitutionalCluster) -> None:
        s_col = ANSI_GREEN if cl.side == "BUY" else ANSI_RED
        t_col = ANSI_MAGENTA if cl.tier == "TIER_1_US" else (ANSI_CYAN if cl.tier == "TIER_2_GLOBAL" else ANSI_YELLOW)
        role_tag = "PASSIVO/ABS" if cl.role == "PASSIVE_ABSORBER" else "AGRESSOR"
        upd = " [UPGRADE]" if cl.is_upgrade else ""
        print(
            f"[{cl.last_time.strftime('%H:%M:%S')}] {ANSI_BOLD}{t_col}[{cl.tier}]{ANSI_RESET} "
            f"{ANSI_BOLD}{cl.broker:<11}{ANSI_RESET} {s_col}{cl.side:<4}{ANSI_RESET} ({role_tag:<11}) "
            f"{ANSI_BOLD}{cl.total_quantity:>5} cts{ANSI_RESET} | VWAP {_fmt_pts(cl.vwap_price)} | "
            f"POC {_fmt_pts(cl.poc_price)} | Âncora {ANSI_CYAN}{_fmt_pts(cl.anchor_price)}{ANSI_RESET} "
            f"[{cl.magnitude}{upd}] ({cl.trades_count} ticks)",
            flush=True,
        )

    @staticmethod
    def armed(setup: ArmedWhaleSetup) -> None:
        _beep_async(((900, 100),))
        d_col = ANSI_GREEN if setup.direction == "LONG" else ANSI_RED
        print(
            f"\n{ANSI_BOLD}{ANSI_YELLOW}┌─ 🎯 SETUP ARMADO ({d_col}{setup.direction}{ANSI_YELLOW} — {setup.setup_kind}) | "
            f"{setup.cluster.broker} [{setup.cluster.tier}] {setup.cluster.total_quantity} cts ─┐{ANSI_RESET}\n"
            f"  Zona: {setup.zone.zone_id} (dist {setup.dist_pts:.0f} pts) | "
            f"Faixa Reteste: {ANSI_CYAN}{_fmt_pts(setup.retest_low)} – {_fmt_pts(setup.retest_high)}{ANSI_RESET} "
            f"(âncora {_fmt_pts(setup.defense_price)})\n"
            f"  Invalidação: {ANSI_RED}{_fmt_pts(setup.invalidation_price)}{ANSI_RESET} | "
            f"Válido até: {setup.expires_at.strftime('%H:%M:%S')} | "
            f"Aguardando confirmação real: 5m + CHoCH 2m + Delta\n"
            f"{ANSI_BOLD}{ANSI_YELLOW}└{'─' * 78}┘{ANSI_RESET}\n",
            flush=True,
        )

    @staticmethod
    def invalidated(setup: ArmedWhaleSetup) -> None:
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] {ANSI_DIM}✖ [SETUP {setup.status}] "
            f"{setup.direction} em {setup.zone.zone_id} ({setup.cluster.broker}): {setup.status_reason}{ANSI_RESET}",
            flush=True,
        )

    @staticmethod
    def signal(sig: WhaleV2Signal, pilot: bool = False) -> None:
        _beep_async(((1250, 140), (1650, 220)) if sig.direction == "LONG" else ((820, 140), (580, 220)))
        border = ANSI_MAGENTA if pilot else (ANSI_YELLOW if sig.score >= 90 else (ANSI_GREEN if sig.direction == "LONG" else ANSI_RED))
        dir_bg = ANSI_BG_GREEN if sig.direction == "LONG" else ANSI_BG_RED
        sl_struct_pts = abs(sig.retest_entry_price - sig.structural_stop)
        sl_def_pts = abs(sig.retest_entry_price - sig.defense_stop)
        tp_pts = abs(sig.take_profit - sig.retest_entry_price)
        rr_struct = (tp_pts / sl_struct_pts) if sl_struct_pts > 0 else 0.0
        rr_def = (tp_pts / sl_def_pts) if sl_def_pts > 0 else 0.0
        rec_tag = " [recomendado]" if (pilot or sig.role == "PASSIVE_ABSORBER") else ""

        print(f"\n{ANSI_BOLD}{border}╔{'═' * 78}╗{ANSI_RESET}")
        title = (
            f"🧪 [PILOTO C4] PASSIVE_DEFENSE_FAST (SCORE {sig.score}/100)"
            if pilot
            else f"🚨 WHALE FLOW V2 CONFIRMADO (SCORE {sig.score}/100)"
        )
        print(f"{ANSI_BOLD}{border}║ {title.center(76)} ║{ANSI_RESET}")
        print(f"{ANSI_BOLD}{border}╠{'═' * 78}╣{ANSI_RESET}")
        print(f"  {ANSI_BOLD}Armado / Confirm :{ANSI_RESET} {sig.armed_at.strftime('%H:%M:%S')} -> {sig.timestamp.strftime('%H:%M:%S.%f')[:-3]}")
        print(f"  {ANSI_BOLD}Player / Papel   :{ANSI_RESET} {ANSI_WHITE}{sig.broker}{ANSI_RESET} ({sig.tier} | {sig.role}) — {ANSI_YELLOW}{sig.quantity} cts [{sig.magnitude}]{ANSI_RESET}")
        print(f"  {ANSI_BOLD}Setup / Zona     :{ANSI_RESET} {sig.setup_kind} ({sig.zone_id})")
        print(f"  {ANSI_BOLD}Direção          :{ANSI_RESET} {ANSI_BOLD}{dir_bg}{ANSI_WHITE} {sig.direction} {ANSI_RESET}")
        print(f"  {ANSI_BOLD}{ANSI_CYAN}RETESTE TIER 1   :{ANSI_RESET} {ANSI_BOLD}{ANSI_CYAN}{_fmt_pts(sig.retest_entry_price)}{ANSI_RESET} "
              f"(faixa {_fmt_pts(sig.retest_low)}–{_fmt_pts(sig.retest_high)} | VWAP {_fmt_pts(sig.cluster_vwap)} | POC {_fmt_pts(sig.cluster_poc)})")
        print(f"  {ANSI_BOLD}Preço Confirmação:{ANSI_RESET} {_fmt_pts(sig.market_entry_price)} (entrada a mercado)")
        print(f"  {ANSI_BOLD}Stop Defesa      :{ANSI_RESET} {ANSI_RED}{_fmt_pts(sig.defense_stop)} (-{sl_def_pts:.0f} pts | R:R {rr_def:.2f}){ANSI_RESET}")
        print(f"  {ANSI_BOLD}Stop Estrutural  :{ANSI_RESET} {ANSI_RED}{_fmt_pts(sig.structural_stop)} (-{sl_struct_pts:.0f} pts | R:R {rr_struct:.2f}){rec_tag}{ANSI_RESET}")
        print(f"  {ANSI_BOLD}Alvo de Ganho    :{ANSI_RESET} {ANSI_GREEN}{_fmt_pts(sig.take_profit)} (+{tp_pts:.0f} pts){ANSI_RESET}")
        if sig.tier1_vwap is not None:
            print(f"  {ANSI_BOLD}Resumo TIER 1 5m :{ANSI_RESET} Saldo {sig.tier1_net_qty:+d} cts | VWAP {sig.direction}: {_fmt_pts(sig.tier1_vwap)}")
        print(f"  {ANSI_BOLD}Regime NY        :{ANSI_RESET} {sig.ny_regime}")
        print(f"  {ANSI_BOLD}Confluências     :{ANSI_RESET}")
        for r in sig.reasons:
            print(f"     • {r}")
        print(f"{ANSI_BOLD}{border}╚{'═' * 78}╝{ANSI_RESET}\n", flush=True)

    @staticmethod
    def retest_hit(sig: WhaleV2Signal, price: float, ts: datetime, pilot: bool = False) -> None:
        _beep_async(((1800, 120), (1800, 120)))
        tag = "[TOQUE NO RETESTE — PILOTO C4]" if pilot else "[TOQUE NO RETESTE TIER 1]"
        color = ANSI_MAGENTA if pilot else ANSI_CYAN
        print(
            f"[{ts.strftime('%H:%M:%S')}] {ANSI_BOLD}{color}🔔 {tag} "
            f"{sig.direction} ({sig.broker} / {sig.zone_id}) — Preço {_fmt_pts(price)} "
            f"entrou na faixa {_fmt_pts(sig.retest_low)}–{_fmt_pts(sig.retest_high)}!{ANSI_RESET}",
            flush=True,
        )


class WhaleV2LiveMonitor:
    def __init__(
        self,
        symbol: Optional[str] = None,
        zones_path: str = "data/niveis_60m.json",
        runtime_path: str = "data/runtime_state.json",
        signals_log_path: str = "data/sinais_whale_v2.json",
        config: Optional[WhaleV2Config] = None,
        retest_timeout_sec: float = 180.0,
        max_staleness_sec: float = 180.0,
        enable_dde: bool = True,
        enable_passive_fast_pilot: bool = False,
        pilot_signals_log_path: str = "data/sinais_whale_v2_piloto_c4.json",
    ):
        self.symbol = resolve_symbol(symbol or "WIN")
        self.zones_repo = SMCZoneRepository(json_path=zones_path)
        self.runtime_path = runtime_path if os.path.isabs(runtime_path) else os.path.abspath(os.path.join(BASE_DIR, runtime_path))
        self.signals_log_path = signals_log_path if os.path.isabs(signals_log_path) else os.path.abspath(os.path.join(BASE_DIR, signals_log_path))
        self.pilot_signals_log_path = (
            pilot_signals_log_path
            if os.path.isabs(pilot_signals_log_path)
            else os.path.abspath(os.path.join(BASE_DIR, pilot_signals_log_path))
        )
        self.config = config or WhaleV2Config()
        self.retest_timeout_sec = retest_timeout_sec
        self.max_staleness_sec = max_staleness_sec
        self.enable_dde = enable_dde
        self.enable_passive_fast_pilot = enable_passive_fast_pilot

        self.engine = WhaleFlowV2Engine(self.zones_repo, self.config)
        self.pilot_engine: Optional[WhaleFlowV2Engine] = None
        if self.enable_passive_fast_pilot:
            pilot_cfg = make_passive_defense_fast_config(
                require_premium_discount=self.config.require_premium_discount,
                enforce_allowed_direction=self.config.enforce_allowed_direction,
                observe_only_09_10=self.config.observe_only_09_10,
                block_ny_1030_window=self.config.block_ny_1030_window,
                exclude_rlp=self.config.exclude_rlp,
                defense_stop_pts=self.config.defense_stop_pts,
                tick_size=self.config.tick_size,
            )
            self.pilot_engine = WhaleFlowV2Engine(self.zones_repo, pilot_cfg, structure=self.engine.structure)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._dde_thread: Optional[threading.Thread] = None
        self._last_dde_ts: Optional[datetime] = None
        self._dde_macro: Dict[str, Optional[float]] = {}
        self._pending_retests: List[Tuple[WhaleV2Signal, datetime, bool]] = []

        # Deduplicação por marca d'água temporal (permite negócios idênticos no mesmo ms)
        self._watermark_ts: Optional[datetime] = None
        self._watermark_counts: Counter = Counter()

    def _is_dde_fresh(self, now: datetime) -> bool:
        return self._last_dde_ts is not None and (now - self._last_dde_ts).total_seconds() <= 5.0

    def _get_cross_market(self, now: datetime) -> CrossMarketContext:
        return CrossMarketContext.from_runtime_json(self.runtime_path, dde_overrides=dict(self._dde_macro), now=now)

    def _check_pending_retests(self, ts: datetime, price: float) -> None:
        still_waiting: List[Tuple[WhaleV2Signal, datetime, bool]] = []
        for sig, exp, is_pilot in self._pending_retests:
            if ts > exp:
                continue
            touched = sig.retest_low <= price <= sig.retest_high or (
                sig.direction == "LONG" and price <= sig.retest_entry_price
            ) or (sig.direction == "SHORT" and price >= sig.retest_entry_price)
            if touched:
                WhaleV2Console.retest_hit(sig, price, ts, pilot=is_pilot)
                continue
            still_waiting.append((sig, exp, is_pilot))
        self._pending_retests = still_waiting

    def _handle_signals(self, signals: List[WhaleV2Signal], cm: CrossMarketContext, current_price: float, pilot: bool = False) -> None:
        log_path = self.pilot_signals_log_path if pilot else self.signals_log_path
        for sig in signals:
            if cm.circuit_breaker_active:
                tag = " [PILOTO C4]" if pilot else ""
                print(
                    f"\n{ANSI_BOLD}{ANSI_RED}🛑 [BLOQUEADO{tag} — CIRCUIT BREAKER ({cm.daily_stops_count}/{cm.max_daily_stops} stops)] "
                    f"{sig.direction} @ {_fmt_pts(sig.retest_entry_price)} (Score {sig.score}){ANSI_RESET}\n",
                    flush=True,
                )
                continue
            WhaleV2Console.signal(sig, pilot=pilot)
            try:
                append_signal_json(log_path, sig)
            except Exception as exc:
                print(f"{ANSI_DIM}[AVISO] Não foi possível salvar sinal em disco: {exc}{ANSI_RESET}", flush=True)
            in_band = sig.retest_low <= current_price <= sig.retest_high
            if not in_band:
                self._pending_retests.append((sig, sig.timestamp + timedelta(seconds=self.retest_timeout_sec), pilot))

    def ingest_trades(self, trades: List[NormalizedTapeTrade], check_staleness: bool = True, now: Optional[datetime] = None) -> List[WhaleV2Signal]:
        ref_now = now or datetime.now()
        fresh: List[NormalizedTapeTrade] = []
        stale_count = 0
        latest_stale: Optional[datetime] = None

        seen_at_wm: Counter = Counter()
        for tr in trades:
            if check_staleness and (ref_now - tr.timestamp).total_seconds() > self.max_staleness_sec:
                stale_count += 1
                latest_stale = tr.timestamp
                continue
            key = (tr.price, tr.quantity, tr.aggressor, tr.buyer_broker, tr.seller_broker, tr.trade_id)
            if self._watermark_ts is not None:
                if tr.timestamp < self._watermark_ts:
                    continue
                if tr.timestamp == self._watermark_ts:
                    seen_at_wm[key] += 1
                    if seen_at_wm[key] <= self._watermark_counts[key]:
                        continue
            fresh.append(tr)

        if not fresh:
            if stale_count > 0 and latest_stale is not None:
                age_min = max(1, int((ref_now - latest_stale).total_seconds() / 60))
                print(
                    f" {ANSI_YELLOW}⚠️ [TAPE EXPIRADO] Último negócio às {latest_stale.strftime('%H:%M:%S')} "
                    f"(~{age_min} min atrás). Copie o topo recente do Times & Trades.{ANSI_RESET}",
                    flush=True,
                )
            return []

        all_signals: List[WhaleV2Signal] = []
        with self._lock:
            self.zones_repo.reload()
            cm = self._get_cross_market(ref_now)
            update_struct = not self._is_dde_fresh(ref_now)
            for tr in fresh:
                res = self.engine.on_trade(tr, cm, update_structure=update_struct)
                for cl in res["clusters"]:
                    WhaleV2Console.cluster(cl)
                for armed in res["armed"]:
                    WhaleV2Console.armed(armed)
                for inv in res["invalidated"]:
                    WhaleV2Console.invalidated(inv)
                if res["signals"]:
                    self._handle_signals(res["signals"], cm, tr.price)
                    all_signals.extend(res["signals"])
                if self.pilot_engine is not None:
                    pilot_res = self.pilot_engine.on_trade(tr, cm, update_structure=False)
                    if pilot_res["signals"]:
                        self._handle_signals(pilot_res["signals"], cm, tr.price, pilot=True)
                        all_signals.extend(pilot_res["signals"])
                self._check_pending_retests(tr.timestamp, tr.price)

            last_ts = fresh[-1].timestamp
            if self._watermark_ts != last_ts:
                self._watermark_ts = last_ts
                self._watermark_counts = Counter()
            for tr in fresh:
                if tr.timestamp == last_ts:
                    key = (tr.price, tr.quantity, tr.aggressor, tr.buyer_broker, tr.seller_broker, tr.trade_id)
                    self._watermark_counts[key] += 1

            t1 = self.engine.aggregator.get_tier1_summary(ref_time=last_ts, window_seconds=300.0)
            if t1.active_brokers:
                b_v = _fmt_pts(t1.buy_vwap) if t1.buy_vwap else "-"
                s_v = _fmt_pts(t1.sell_vwap) if t1.sell_vwap else "-"
                print(
                    f" {ANSI_DIM}[TIER 1 — 5m] Saldo: {t1.net_qty:+d} cts "
                    f"(Agr C:{t1.aggr_buy_qty} V:{t1.aggr_sell_qty} | Pass C:{t1.passive_buy_qty} V:{t1.passive_sell_qty}) | "
                    f"VWAP C:{b_v} V:{s_v} | Macro: {cm.source_summary} ({cm.allowed_direction}){ANSI_RESET}",
                    flush=True,
                )

        return all_signals

    def _start_dde_thread(self) -> None:
        """Poller contínuo via MetaTrader 5 (preço, agressão acumulada e cross-market)."""
        if not self.enable_dde or (self._dde_thread and self._dde_thread.is_alive()):
            return

        def worker():
            from feeds.mt5_feed import MT5MarketFeed
            from feeds.mt5_provider import MT5Provider

            provider = MT5Provider()
            feed = MT5MarketFeed(
                provider=provider,
                enable_book=False,
                enable_polling=False,
                bootstrap_session=True,
            )
            connected = False
            last_macro_mono = 0.0
            last_reload_mono = 0.0
            announced_conn = False

            def q_var(sym: str) -> Optional[float]:
                s = provider.get_quote_snapshot(sym)
                return s.change_pct if s is not None else None

            try:
                while not self._stop_event.is_set():
                    if not connected:
                        if not feed.connect() or not feed.subscribe_symbol(self.symbol):
                            feed.disconnect()
                            announced_conn = False
                            self._stop_event.wait(3.0)
                            continue
                        connected = True
                        if not announced_conn:
                            announced_conn = True
                            resolved = provider.get_resolved_symbol(self.symbol)
                            print(f" {ANSI_GREEN}[MT5] Conectado ao MetaTrader 5 ({resolved} + Cross-Market ao vivo).{ANSI_RESET}", flush=True)

                    now = datetime.now()
                    feed.poll_once()
                    snap = feed.build_session_snapshot(self.symbol, now=now)
                    ult = snap.ult if snap is not None else None
                    if ult is None or ult <= 0:
                        if not provider.is_connected():
                            feed.disconnect()
                            connected = False
                            announced_conn = False
                        self._stop_event.wait(1.0)
                        continue

                    now_mono = time.monotonic()
                    if now_mono - last_macro_mono >= 2.0:
                        last_macro_mono = now_mono
                        wdo_sym = get_current_wdo_contract()
                        wsp_sym = get_current_sp500_contract()
                        macro_vals = {
                            "wdo": q_var(wdo_sym),
                            "wsp": q_var(wsp_sym),
                            "di1f29": q_var("DI1F29"),
                            "petr4": q_var("PETR4"),
                            "vale3": q_var("VALE3"),
                            "itub4": q_var("ITUB4"),
                        }
                        with self._lock:
                            self._dde_macro = macro_vals

                    av_c = snap.agrvolc
                    av_v = snap.agrvolv
                    an_c = snap.agrnegc
                    an_v = snap.agrnegv

                    with self._lock:
                        if now_mono - last_reload_mono >= 15.0:
                            last_reload_mono = now_mono
                            self.zones_repo.reload()
                        self._last_dde_ts = now
                        self.engine.structure.on_dde_sample(
                            timestamp=now,
                            price=ult,
                            agr_vol_buy=av_c,
                            agr_vol_sell=av_v,
                            agr_neg_buy=int(an_c) if an_c is not None else None,
                            agr_neg_sell=int(an_v) if an_v is not None else None,
                        )
                        cm = self._get_cross_market(now)
                        radar = self.engine.structure.check_dde_radar_spike(
                            timestamp=now,
                            price=ult,
                            zones_repo=self.zones_repo,
                            cross_market=cm,
                            proximity_pts=self.config.proximity_pts,
                            require_premium_discount=self.config.require_premium_discount,
                            enforce_allowed_direction=self.config.enforce_allowed_direction,
                        )
                        if radar is not None:
                            WhaleV2Console.radar(radar)
                        triggered, invalidated = self.engine.evaluate_market_state(now, ult, cm)
                        for inv in invalidated:
                            WhaleV2Console.invalidated(inv)
                        if triggered:
                            self._handle_signals(triggered, cm, ult)
                        if self.pilot_engine is not None:
                            pilot_triggered, _ = self.pilot_engine.evaluate_market_state(now, ult, cm)
                            if pilot_triggered:
                                self._handle_signals(pilot_triggered, cm, ult, pilot=True)
                        self._check_pending_retests(now, ult)

                    self._stop_event.wait(0.25)
            except Exception as exc:
                print(f" {ANSI_YELLOW}[MT5] Indisponível ({exc}). Seguindo apenas via Clipboard/CSV manual.{ANSI_RESET}", flush=True)
            finally:
                if connected:
                    feed.disconnect()

        self._dde_thread = threading.Thread(target=worker, name="WhaleV2MT5Poller", daemon=True)
        self._dde_thread.start()

    def run_live(self, enable_f8: bool = True, poll_interval: float = 0.25) -> None:
        if enable_f8:
            def on_f8(status: str = "SUCESSO"):
                if status == "AVISO_FOCO":
                    print(f" {ANSI_YELLOW}⚠️ [F8] Clique na janela do Profit Pro antes de teclar F8.{ANSI_RESET}", flush=True)
                else:
                    print(f" {ANSI_CYAN}⚡ [F8] Cópia enviada ao Times & Trades.{ANSI_RESET}", flush=True)

            start_f8_hotkey_listener(on_f8)

        WhaleV2Console.banner(
            self.symbol,
            len(self.zones_repo.zones),
            self.config,
            self.retest_timeout_sec,
            pilot_enabled=self.enable_passive_fast_pilot,
        )
        self._start_dde_thread()

        user32, kernel32 = _configure_win32_clipboard()
        last_seq = int(user32.GetClipboardSequenceNumber())
        print(f" {ANSI_DIM}[WHALE V2] Aguardando Radar MT5 ou cópia manual via Clipboard (Ctrl+C)... (Ctrl+C duas vezes para sair){ANSI_RESET}\n", flush=True)

        last_sigint: Optional[datetime] = None
        while True:
            try:
                seq = int(user32.GetClipboardSequenceNumber())
                if seq != last_seq:
                    last_seq = seq
                    text = read_clipboard_unicode(user32, kernel32)
                    if text and len(text) >= 15:
                        now = datetime.now()
                        trades, stats = parse_times_trades_text(text, ref_date=now)
                        if trades:
                            print(
                                f" {ANSI_DIM}⚡ [TAPE V2] {stats['parsed_trades']} negócios ({stats['detected_format']}) "
                                f"ingeridos às {now.strftime('%H:%M:%S')} | RLP={stats['rlp_count']}{ANSI_RESET}",
                                flush=True,
                            )
                            self.ingest_trades(trades, check_staleness=True, now=now)
                time.sleep(poll_interval)
            except KeyboardInterrupt:
                now = datetime.now()
                if last_sigint and (now - last_sigint).total_seconds() < 2.5:
                    self._stop_event.set()
                    print(f"\n{ANSI_YELLOW}[WHALE V2] Encerrado pelo operador.{ANSI_RESET}")
                    break
                last_sigint = now
                print(
                    f"\n {ANSI_YELLOW}⚠️ [CTRL+C no terminal] Clique no Profit Pro antes de copiar "
                    f"(ou pressione Ctrl+C novamente em 2s para fechar).{ANSI_RESET}",
                    flush=True,
                )


def main() -> int:
    parser = argparse.ArgumentParser(description="Whale Flow v2 — MetaTrader 5 Contínuo + Clipboard/CSV Opcional para TIER 1")
    parser.add_argument("--symbol", default=None, help="Contrato WIN ativo (padrão: resolução automática)")
    parser.add_argument("--zones", default="data/niveis_60m.json", help="JSON de zonas 60m")
    parser.add_argument("--tier1-only", action="store_true", help="Dispara somente com players TIER_1_US")
    parser.add_argument("--passive-only", action="store_true", help="Dispara somente com absorção passiva (requer aba 'Negócios')")
    parser.add_argument(
        "--passive-fast-pilot",
        action="store_true",
        help="Ativa alerta paralelo separado do piloto C4 (PASSIVE_DEFENSE_FAST: T1>=300/UBS>=400, w30/b30, 5m sem rompimento)",
    )
    parser.add_argument("--warn-direction", action="store_true", help="Não veta direção oposta ao allowed_direction do runtime_state.json")
    parser.add_argument("--no-pd-filter", action="store_true", help="Desativa trava Premium & Discount (50%%)")
    parser.add_argument("--observe-09-10", action="store_true", help="Bloqueia disparos entre 09:00 e 10:00 BRT")
    parser.add_argument("--include-rlp", action="store_true", help="Inclui negócios marcados como RLP")
    parser.add_argument("--retest-timeout", type=float, default=180.0, help="Janela em segundos para aviso de toque no reteste")
    parser.add_argument("--no-f8", action="store_true", help="Desativa listener global F8 interno")
    parser.add_argument("--no-mt5", "--no-dde", dest="no_mt5", action="store_true", help="Roda apenas via Clipboard/CSV sem polling MT5 contínuo")
    parser.add_argument("--csv", default=None, help="Reproduz um arquivo CSV/TXT localmente e encerra")
    args = parser.parse_args()

    cfg = WhaleV2Config(
        tier1_only=args.tier1_only,
        passive_only=args.passive_only,
        enforce_allowed_direction=not args.warn_direction,
        require_premium_discount=not args.no_pd_filter,
        observe_only_09_10=args.observe_09_10,
        exclude_rlp=not args.include_rlp,
    )
    monitor = WhaleV2LiveMonitor(
        symbol=args.symbol,
        zones_path=args.zones,
        config=cfg,
        retest_timeout_sec=args.retest_timeout,
        enable_dde=not args.no_mt5 and args.csv is None,
        enable_passive_fast_pilot=args.passive_fast_pilot,
    )

    if args.csv:
        trades, stats = load_times_trades_csv(args.csv)
        WhaleV2Console.banner(
            monitor.symbol,
            len(monitor.zones_repo.zones),
            cfg,
            args.retest_timeout,
            pilot_enabled=monitor.enable_passive_fast_pilot,
        )
        print(f" [CSV] {args.csv}: {stats['parsed_trades']} negócios ({stats['detected_format']})\n", flush=True)
        sigs = monitor.ingest_trades(trades, check_staleness=False)
        print(f" Total de sinais confirmados: {len(sigs)} | Rejeições: {monitor.engine.rejection_counts}")
        return 0

    monitor.run_live(enable_f8=not args.no_f8)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
