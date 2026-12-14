"""
validate_whale_ab.py
===============================================================================
Validador Offline A/B — Whale Flow v1 (intocado) vs. Whale Flow v2 (custo R$ 0).

Consome CSVs/TSVs reais exportados do Times & Trades do Profit Pro (aba 'Negócios'
ou 'Ordem Original') e compara, sem look-ahead, contra a baseline de referência
(53,85% | R:R 1.60 | +100 pts/trade):
  1. V1_BASELINE              - Motor atual de `whale_ny_monitor.py` (intocado)
  2. V2_ALL_MARKET            - v2 todos os tiers elegíveis, entrada na confirmação
  3. V2_ALL_RETEST            - v2 todos os tiers, ordem limite no VWAP/POC
  4. V2_TIER1_MARKET          - v2 somente TIER_1_US, entrada na confirmação
  5. V2_TIER1_RETEST          - v2 somente TIER_1_US, limite no VWAP/POC (SL 250 / TP 400)
  6. V2_TIER1_RETEST_SL150    - v2 somente TIER_1_US, limite no VWAP/POC (SL 150 / TP 400)
  7. V2_TIER1_PASSIVE_RETEST        - v2 absorção passiva TIER_1_US (T1>=300, w30/b30, SL estrutural)
  8. V2_INSTITUTIONAL_PASSIVE_RETEST - v2 absorção passiva TIER_1_US + TIER_2_GLOBAL (T1>=300/UBS>=400, w30/b30, SL estrutural)
  9. V2_INST_PASSIVE_FAST_PILOT     - piloto C4 PASSIVE_DEFENSE_FAST (5m sem rompimento, min_score=60, SL estrutural)
 10. V2_INST_PASSIVE_C3             - tracking offline C3 (w30/b50, T1>=200/UBS>=300, str1, SL estrutural)

Uso:
  python validate_whale_ab.py --input data/tape/WINZ26_20261210.csv --zones data/niveis_60m.json
  python validate_whale_ab.py --input data/tape/ --auto-zones --save-report
===============================================================================
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.smc.whale_flow_v2 import (
    CrossMarketContext,
    IntradayStructureTracker,
    NormalizedTapeTrade,
    SMCZoneRepository,
    SMCZoneV2,
    WhaleFlowV2Engine,
    WhaleV2Config,
    build_causal_hourly_zones,
    load_times_trades_csv,
    make_passive_defense_fast_config,
)
from whale_ny_monitor import (
    CrossMarketState,
    SMCZoneContext,
    SMCZonesManager,
    TTRecord,
    WhaleClusterAggregator,
    WhaleDecisionEngine,
    classify_broker,
)

BASELINE_WIN_RATE_PCT = 53.85
BASELINE_EXPECTANCY_PTS = 100.0


@dataclass
class PendingLimitOrder:
    signal_id: str
    signal_time: datetime
    expires_at: datetime
    direction: str
    entry_price: float
    stop_loss: float
    take_profit: float
    broker: str
    role: str
    zone_id: str
    score: int


@dataclass
class SimulatedTrade:
    signal_id: str
    signal_time: datetime
    fill_time: Optional[datetime]
    exit_time: Optional[datetime]
    direction: str
    broker: str
    role: str
    zone_id: str
    score: int
    entry_price: float
    stop_loss: float
    take_profit: float
    exit_price: Optional[float] = None
    outcome: str = "OPEN"  # "WIN" | "LOSS" | "EOD" | "MISSED_RETEST" | "INVALIDATED_PRE_FILL"
    pnl_pts: float = 0.0
    mfe_pts: float = 0.0
    mae_pts: float = 0.0
    fill_delay_sec: float = 0.0


@dataclass
class ScenarioMetrics:
    name: str
    signals: int = 0
    skipped_in_position: int = 0
    filled: int = 0
    missed_retest: int = 0
    wins: int = 0
    losses: int = 0
    eod_closed: int = 0
    fill_rate_pct: float = 0.0
    win_rate_pct: float = 0.0
    delta_wr_vs_baseline_pp: float = 0.0
    total_pts: float = 0.0
    expectancy_pts: float = 0.0
    profit_factor: Optional[float] = None
    max_drawdown_pts: float = 0.0
    avg_mfe_pts: float = 0.0
    avg_mae_pts: float = 0.0
    avg_fill_delay_sec: float = 0.0
    note: str = ""
    rejection_counts: Dict[str, int] = field(default_factory=dict)


class _ScenarioBook:
    """Simulador de ordem única por vez com desempate conservador (stop vence no empate)."""

    def __init__(self, name: str, retest_mode: bool, retest_timeout_sec: float):
        self.name = name
        self.retest_mode = retest_mode
        self.retest_timeout_sec = retest_timeout_sec
        self.signals_count = 0
        self.skipped_in_position = 0
        self.pending: Optional[PendingLimitOrder] = None
        self.active: Optional[SimulatedTrade] = None
        self.history: List[SimulatedTrade] = []

    def on_price(self, ts: datetime, price: float) -> None:
        if self.active is not None:
            tr = self.active
            if tr.direction == "LONG":
                fav = price - tr.entry_price
                adv = tr.entry_price - price
                tr.mfe_pts = max(tr.mfe_pts, fav)
                tr.mae_pts = max(tr.mae_pts, adv)
                if price <= tr.stop_loss:
                    tr.exit_time = ts
                    tr.exit_price = tr.stop_loss
                    tr.outcome = "LOSS"
                    tr.pnl_pts = tr.stop_loss - tr.entry_price
                    self.history.append(tr)
                    self.active = None
                elif price >= tr.take_profit:
                    tr.exit_time = ts
                    tr.exit_price = tr.take_profit
                    tr.outcome = "WIN"
                    tr.pnl_pts = tr.take_profit - tr.entry_price
                    self.history.append(tr)
                    self.active = None
            else:
                fav = tr.entry_price - price
                adv = price - tr.entry_price
                tr.mfe_pts = max(tr.mfe_pts, fav)
                tr.mae_pts = max(tr.mae_pts, adv)
                if price >= tr.stop_loss:
                    tr.exit_time = ts
                    tr.exit_price = tr.stop_loss
                    tr.outcome = "LOSS"
                    tr.pnl_pts = tr.entry_price - tr.stop_loss
                    self.history.append(tr)
                    self.active = None
                elif price <= tr.take_profit:
                    tr.exit_time = ts
                    tr.exit_price = tr.take_profit
                    tr.outcome = "WIN"
                    tr.pnl_pts = tr.entry_price - tr.take_profit
                    self.history.append(tr)
                    self.active = None

        if self.pending is not None and self.active is None:
            po = self.pending
            if ts > po.expires_at:
                self.history.append(
                    SimulatedTrade(
                        signal_id=po.signal_id,
                        signal_time=po.signal_time,
                        fill_time=None,
                        exit_time=ts,
                        direction=po.direction,
                        broker=po.broker,
                        role=po.role,
                        zone_id=po.zone_id,
                        score=po.score,
                        entry_price=po.entry_price,
                        stop_loss=po.stop_loss,
                        take_profit=po.take_profit,
                        outcome="MISSED_RETEST",
                    )
                )
                self.pending = None
                return

            # Se o preço já atingiu o alvo antes de buscar o reteste, a oportunidade foi perdida
            ran_away = (po.direction == "LONG" and price >= po.take_profit) or (
                po.direction == "SHORT" and price <= po.take_profit
            )
            if ran_away:
                self.history.append(
                    SimulatedTrade(
                        signal_id=po.signal_id,
                        signal_time=po.signal_time,
                        fill_time=None,
                        exit_time=ts,
                        direction=po.direction,
                        broker=po.broker,
                        role=po.role,
                        zone_id=po.zone_id,
                        score=po.score,
                        entry_price=po.entry_price,
                        stop_loss=po.stop_loss,
                        take_profit=po.take_profit,
                        outcome="MISSED_RETEST",
                    )
                )
                self.pending = None
                return

            filled_now = (po.direction == "LONG" and price <= po.entry_price) or (
                po.direction == "SHORT" and price >= po.entry_price
            )
            if filled_now:
                # Conservador: se já pulou direto além do stop no mesmo tick, encerra como LOSS
                self.active = SimulatedTrade(
                    signal_id=po.signal_id,
                    signal_time=po.signal_time,
                    fill_time=ts,
                    exit_time=None,
                    direction=po.direction,
                    broker=po.broker,
                    role=po.role,
                    zone_id=po.zone_id,
                    score=po.score,
                    entry_price=po.entry_price,
                    stop_loss=po.stop_loss,
                    take_profit=po.take_profit,
                    fill_delay_sec=max(0.0, (ts - po.signal_time).total_seconds()),
                )
                self.pending = None
                self.on_price(ts, price)

    def submit_signal(
        self,
        signal_id: str,
        ts: datetime,
        direction: str,
        entry_price: float,
        current_price: float,
        stop_loss: float,
        take_profit: float,
        broker: str,
        role: str,
        zone_id: str,
        score: int,
    ) -> None:
        self.signals_count += 1
        if self.active is not None or self.pending is not None:
            self.skipped_in_position += 1
            return

        if not self.retest_mode:
            self.active = SimulatedTrade(
                signal_id=signal_id,
                signal_time=ts,
                fill_time=ts,
                exit_time=None,
                direction=direction,
                broker=broker,
                role=role,
                zone_id=zone_id,
                score=score,
                entry_price=entry_price,
                stop_loss=stop_loss,
                take_profit=take_profit,
                fill_delay_sec=0.0,
            )
            return

        # No modo reteste, se o preço atual já está no nível (ou melhor), entra imediatamente naquele tick
        already_at_level = (direction == "LONG" and current_price <= entry_price) or (
            direction == "SHORT" and current_price >= entry_price
        )
        if already_at_level:
            fill_px = min(entry_price, current_price) if direction == "LONG" else max(entry_price, current_price)
            self.active = SimulatedTrade(
                signal_id=signal_id,
                signal_time=ts,
                fill_time=ts,
                exit_time=None,
                direction=direction,
                broker=broker,
                role=role,
                zone_id=zone_id,
                score=score,
                entry_price=fill_px,
                stop_loss=stop_loss,
                take_profit=take_profit,
                fill_delay_sec=0.0,
            )
            return

        self.pending = PendingLimitOrder(
            signal_id=signal_id,
            signal_time=ts,
            expires_at=ts + timedelta(seconds=self.retest_timeout_sec),
            direction=direction,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            broker=broker,
            role=role,
            zone_id=zone_id,
            score=score,
        )

    def close_session(self, last_ts: datetime, last_price: float) -> None:
        if self.pending is not None:
            po = self.pending
            self.history.append(
                SimulatedTrade(
                    signal_id=po.signal_id,
                    signal_time=po.signal_time,
                    fill_time=None,
                    exit_time=last_ts,
                    direction=po.direction,
                    broker=po.broker,
                    role=po.role,
                    zone_id=po.zone_id,
                    score=po.score,
                    entry_price=po.entry_price,
                    stop_loss=po.stop_loss,
                    take_profit=po.take_profit,
                    outcome="MISSED_RETEST",
                )
            )
            self.pending = None

        if self.active is not None:
            tr = self.active
            tr.exit_time = last_ts
            tr.exit_price = last_price
            tr.outcome = "EOD"
            tr.pnl_pts = (last_price - tr.entry_price) if tr.direction == "LONG" else (tr.entry_price - last_price)
            self.history.append(tr)
            self.active = None

    def summarize(self, rejection_counts: Optional[Dict[str, int]] = None, note: str = "") -> ScenarioMetrics:
        filled_trades = [t for t in self.history if t.outcome in ("WIN", "LOSS", "EOD")]
        missed = sum(1 for t in self.history if t.outcome == "MISSED_RETEST")
        wins = sum(1 for t in filled_trades if t.outcome == "WIN")
        losses = sum(1 for t in filled_trades if t.outcome == "LOSS")
        eod = sum(1 for t in filled_trades if t.outcome == "EOD")
        decided = wins + losses
        accepted = len(filled_trades) + missed
        wr = (wins / decided * 100.0) if decided > 0 else 0.0
        total_pts = sum(t.pnl_pts for t in filled_trades)
        exp_pts = (total_pts / len(filled_trades)) if filled_trades else 0.0
        gross_win = sum(t.pnl_pts for t in filled_trades if t.pnl_pts > 0)
        gross_loss = abs(sum(t.pnl_pts for t in filled_trades if t.pnl_pts < 0))
        pf: Optional[float] = round(gross_win / gross_loss, 2) if gross_loss > 0 else (None if gross_win == 0 else float("inf"))

        equity = peak = max_dd = 0.0
        for t in filled_trades:
            equity += t.pnl_pts
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)

        return ScenarioMetrics(
            name=self.name,
            signals=self.signals_count,
            skipped_in_position=self.skipped_in_position,
            filled=len(filled_trades),
            missed_retest=missed,
            wins=wins,
            losses=losses,
            eod_closed=eod,
            fill_rate_pct=round((len(filled_trades) / accepted * 100.0), 1) if accepted > 0 else 0.0,
            win_rate_pct=round(wr, 2),
            delta_wr_vs_baseline_pp=round(wr - BASELINE_WIN_RATE_PCT, 2) if decided > 0 else 0.0,
            total_pts=round(total_pts, 1),
            expectancy_pts=round(exp_pts, 1),
            profit_factor=pf if (pf is None or pf != float("inf")) else 999.0,
            max_drawdown_pts=round(max_dd, 1),
            avg_mfe_pts=round(sum(t.mfe_pts for t in filled_trades) / len(filled_trades), 1) if filled_trades else 0.0,
            avg_mae_pts=round(sum(t.mae_pts for t in filled_trades) / len(filled_trades), 1) if filled_trades else 0.0,
            avg_fill_delay_sec=round(sum(t.fill_delay_sec for t in filled_trades) / len(filled_trades), 1) if filled_trades else 0.0,
            note=note,
            rejection_counts=dict(sorted((rejection_counts or {}).items(), key=lambda kv: -kv[1])[:8]),
        )


def _sync_v1_zones(mgr: SMCZonesManager, zones: Sequence[SMCZoneV2], eq: Optional[float]) -> None:
    mgr.zones = [
        SMCZoneContext(
            zone_id=z.zone_id,
            zone_type=z.zone_type,
            top=z.top,
            bottom=z.bottom,
            ce_50=z.ce_50,
            setup_name=z.setup_name,
            stop_pts=z.stop_pts,
            alvo_pts=z.alvo_pts,
            notes=z.notes,
        )
        for z in zones
    ]
    if eq is not None:
        mgr.dealing_range_eq = eq


def _to_v1_record(tr: NormalizedTapeTrade) -> Optional[TTRecord]:
    if tr.aggressor == "BUY":
        side = "COMPRA"
        broker = tr.buyer_broker or tr.seller_broker
    elif tr.aggressor == "SELL":
        side = "VENDA"
        broker = tr.seller_broker or tr.buyer_broker
    else:
        return None
    if not broker:
        return None
    tier, weight = classify_broker(broker)
    return TTRecord(
        timestamp=tr.timestamp,
        broker=broker,
        price=tr.price,
        quantity=tr.quantity,
        aggressor=side,
        tier=tier,
        tier_weight=weight,
        is_direct=tr.is_direct_mark,
    )


def infer_ref_date_from_filename(file_path: str, fallback: Optional[datetime] = None) -> Optional[datetime]:
    """Infere data de referência a partir do nome do arquivo para exportações sem coluna de data."""
    base = os.path.basename(file_path)
    m_iso = re.search(r"(?<!\d)(20\d{2})[-_]?(\d{2})[-_]?(\d{2})(?!\d)", base)
    if m_iso:
        try:
            return datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass

    m_br = re.search(r"(?<!\d)(\d{2})[-_](\d{2})[-_](20\d{2})(?!\d)", base)
    if m_br:
        try:
            return datetime(int(m_br.group(3)), int(m_br.group(2)), int(m_br.group(1)))
        except ValueError:
            pass

    m_day = re.search(r"(?i)(?:^|[^a-z])dia[-_]?0?(\d{1,2})(?!\d)", base)
    if m_day:
        anchor = fallback
        if anchor is None and os.path.exists(file_path):
            anchor = datetime.fromtimestamp(os.path.getmtime(file_path))
        if anchor is None:
            anchor = datetime.now()
        try:
            return datetime(anchor.year, anchor.month, int(m_day.group(1)))
        except ValueError:
            pass

    return fallback


def _trade_dedup_key(tr: NormalizedTapeTrade) -> Tuple[Any, ...]:
    return (
        tr.timestamp,
        tr.price,
        tr.quantity,
        tr.aggressor,
        tr.buyer_broker,
        tr.seller_broker,
        tr.trade_type,
        tr.trade_id,
    )


def merge_and_deduplicate_file_trades(
    batches: Sequence[Sequence[NormalizedTapeTrade]],
) -> Tuple[List[NormalizedTapeTrade], int]:
    """
    Une negócios de múltiplos arquivos do mesmo ou de vários pregões eliminando
    sobreposições entre fatias via união de multiconjuntos (preserva negócios
    idênticos no mesmo milissegundo dentro de um mesmo arquivo).
    """
    non_empty: List[List[NormalizedTapeTrade]] = []
    for batch in batches:
        if batch:
            ordered_b = sorted(batch, key=lambda t: t.timestamp)
            non_empty.append(ordered_b)
    if not non_empty:
        return [], 0
    if len(non_empty) == 1:
        return non_empty[0], 0

    non_empty.sort(key=lambda b: (b[0].timestamp, -len(b)))
    merged: List[NormalizedTapeTrade] = list(non_empty[0])
    covered_ranges: List[Tuple[datetime, datetime]] = [(non_empty[0][0].timestamp, non_empty[0][-1].timestamp)]
    removed = 0

    for batch in non_empty[1:]:
        b_start, b_end = batch[0].timestamp, batch[-1].timestamp
        overlaps = [(max(b_start, s), min(b_end, e)) for s, e in covered_ranges if b_start <= e and b_end >= s]
        if not overlaps:
            merged.extend(batch)
            covered_ranges.append((b_start, b_end))
            continue

        ov_start = min(s for s, _ in overlaps)
        ov_end = max(e for _, e in overlaps)
        existing_counts: Counter = Counter()
        for tr in merged:
            if ov_start <= tr.timestamp <= ov_end and any(s <= tr.timestamp <= e for s, e in overlaps):
                existing_counts[_trade_dedup_key(tr)] += 1

        seen_in_batch: Counter = Counter()
        for tr in batch:
            if ov_start <= tr.timestamp <= ov_end and any(s <= tr.timestamp <= e for s, e in overlaps):
                key = _trade_dedup_key(tr)
                seen_in_batch[key] += 1
                if seen_in_batch[key] <= existing_counts[key]:
                    removed += 1
                    continue
            merged.append(tr)

        covered_ranges.append((b_start, b_end))

    merged.sort(key=lambda t: t.timestamp)
    return merged, removed


def make_neutral_v1_cross_market() -> CrossMarketState:
    """Instancia `CrossMarketState` neutro para comparação A/B justa no modo offline."""
    return CrossMarketState(
        wsp_change_pct=0.0,
        wdo_change_pct=0.0,
        di1f29_change_bps=0.0,
        blue_chips_alignment="NEUTRAL",
    )


def run_ab_validation(
    trades: Sequence[NormalizedTapeTrade],
    zones_repo: SMCZoneRepository,
    retest_timeout_sec: float = 180.0,
    stop_pts_override: Optional[float] = None,
    target_pts_override: Optional[float] = None,
    defense_stop_pts: float = 150.0,
    require_premium_discount: bool = True,
    observe_only_09_10: bool = False,
    auto_zones: bool = False,
    cross_market_v2: Optional[CrossMarketContext] = None,
    cross_market_v1: Optional[CrossMarketState] = None,
    neutral_v1_macro: bool = True,
    zones_by_day: Optional[Dict[date, SMCZoneRepository]] = None,
) -> Dict[str, Any]:
    """Executa replay determinístico A/B agrupado por pregão (sem vazamento overnight)."""
    ordered = sorted(trades, key=lambda t: t.timestamp)
    by_day: Dict[date, List[NormalizedTapeTrade]] = {}
    for tr in ordered:
        by_day.setdefault(tr.timestamp.date(), []).append(tr)

    both_brokers = sum(1 for t in ordered if t.has_both_brokers)
    has_passive_data = bool(ordered) and (both_brokers / len(ordered)) >= 0.15

    books = {
        "V1_BASELINE": _ScenarioBook("V1_BASELINE", retest_mode=False, retest_timeout_sec=retest_timeout_sec),
        "V2_ALL_MARKET": _ScenarioBook("V2_ALL_MARKET", retest_mode=False, retest_timeout_sec=retest_timeout_sec),
        "V2_ALL_RETEST": _ScenarioBook("V2_ALL_RETEST", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
        "V2_TIER1_MARKET": _ScenarioBook("V2_TIER1_MARKET", retest_mode=False, retest_timeout_sec=retest_timeout_sec),
        "V2_TIER1_RETEST": _ScenarioBook("V2_TIER1_RETEST", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
        "V2_TIER1_RETEST_SL150": _ScenarioBook("V2_TIER1_RETEST_SL150", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
        "V2_TIER1_PASSIVE_RETEST": _ScenarioBook("V2_TIER1_PASSIVE_RETEST", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
        "V2_INSTITUTIONAL_PASSIVE_RETEST": _ScenarioBook("V2_INSTITUTIONAL_PASSIVE_RETEST", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
        "V2_INST_PASSIVE_FAST_PILOT": _ScenarioBook("V2_INST_PASSIVE_FAST_PILOT", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
        "V2_INST_PASSIVE_C3": _ScenarioBook("V2_INST_PASSIVE_C3", retest_mode=True, retest_timeout_sec=retest_timeout_sec),
    }

    rej_all: Dict[str, int] = {}
    rej_t1: Dict[str, int] = {}
    rej_t1_p: Dict[str, int] = {}
    rej_inst_p: Dict[str, int] = {}
    rej_fast_c4: Dict[str, int] = {}
    rej_c3: Dict[str, int] = {}

    def merge_counts(dst: Dict[str, int], src: Dict[str, int]) -> None:
        for k, v in src.items():
            dst[k] = dst.get(k, 0) + v

    def clone_zones(repo_src: SMCZoneRepository) -> List[SMCZoneV2]:
        return [
            SMCZoneV2(
                zone_id=z.zone_id,
                zone_type=z.zone_type,
                top=z.top,
                bottom=z.bottom,
                ce_50=z.ce_50,
                inversion_level=z.inversion_level,
                setup_name=z.setup_name,
                stop_pts=stop_pts_override if stop_pts_override is not None else z.stop_pts,
                alvo_pts=target_pts_override if target_pts_override is not None else z.alvo_pts,
                notes=z.notes,
            )
            for z in repo_src.zones
        ]

    cm_v2 = cross_market_v2 or CrossMarketContext()
    cm_v1 = cross_market_v1 if cross_market_v1 is not None else (make_neutral_v1_cross_market() if neutral_v1_macro else CrossMarketState())
    day_coverage: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []

    for day_dt, day_trades in sorted(by_day.items()):
        src_repo = zones_by_day.get(day_dt, zones_repo) if zones_by_day else zones_repo
        schedule = build_causal_hourly_zones(day_trades) if auto_zones else None
        if schedule and (stop_pts_override is not None or target_pts_override is not None):
            for z_list in schedule.values():
                for z in z_list:
                    if stop_pts_override is not None:
                        z.stop_pts = stop_pts_override
                    if target_pts_override is not None:
                        z.alvo_pts = target_pts_override

        day_repo = SMCZoneRepository(
            json_path=None,
            zones=[] if schedule is not None else clone_zones(src_repo),
            dealing_range_eq=None if schedule is not None else src_repo.dealing_range_eq,
        )
        v1_mgr = SMCZonesManager(json_path="__unused_in_ab__")
        _sync_v1_zones(v1_mgr, day_repo.zones, day_repo.dealing_range_eq)
        v1_agg = WhaleClusterAggregator(window_seconds=3.0)
        v1_eng = WhaleDecisionEngine(v1_mgr)

        day_structure = IntradayStructureTracker()
        common_kwargs = dict(
            require_premium_discount=require_premium_discount,
            enforce_allowed_direction=True,
            require_structure_confirmation=True,
            defense_stop_pts=defense_stop_pts,
            observe_only_09_10=observe_only_09_10,
        )
        eng_all = WhaleFlowV2Engine(day_repo, WhaleV2Config(tier1_only=False, passive_only=False, **common_kwargs), structure=day_structure)
        eng_t1 = WhaleFlowV2Engine(day_repo, WhaleV2Config(tier1_only=True, passive_only=False, **common_kwargs), structure=day_structure)
        eng_t1_p = WhaleFlowV2Engine(day_repo, WhaleV2Config(tier1_only=True, passive_only=True, **common_kwargs), structure=day_structure)
        eng_inst_p = WhaleFlowV2Engine(
            day_repo,
            WhaleV2Config(tier1_only=False, allow_tier3_trigger=False, passive_only=True, **common_kwargs),
            structure=day_structure,
        )
        eng_fast_c4 = WhaleFlowV2Engine(
            day_repo,
            make_passive_defense_fast_config(
                require_premium_discount=require_premium_discount,
                enforce_allowed_direction=True,
                defense_stop_pts=defense_stop_pts,
                observe_only_09_10=observe_only_09_10,
            ),
            structure=day_structure,
        )
        eng_c3 = WhaleFlowV2Engine(
            day_repo,
            WhaleV2Config(
                tier1_only=False,
                allow_tier3_trigger=False,
                passive_only=True,
                min_qty_tier1_passive=200,
                min_qty_tier2_passive=300,
                passive_window_seconds=30.0,
                passive_band_pts=50.0,
                **common_kwargs,
            ),
            structure=day_structure,
        )

        last_hour: Optional[datetime] = None
        in_zone_ticks = 0
        pd_ok_ticks = 0
        for tr in day_trades:
            if schedule is not None:
                h_key = tr.timestamp.replace(minute=0, second=0, microsecond=0)
                if h_key != last_hour:
                    last_hour = h_key
                    h_zones = schedule.get(h_key, [])
                    eq = None
                    if h_zones:
                        eq = (max(z.ce_50 for z in h_zones) + min(z.ce_50 for z in h_zones)) / 2.0
                    day_repo.zones = h_zones
                    day_repo.dealing_range_eq = eq
                    _sync_v1_zones(v1_mgr, h_zones, eq)

            prox = day_repo.find_nearest(tr.price, threshold_pts=eng_all.config.proximity_pts)
            if prox is not None:
                in_zone_ticks += 1
                z0 = prox[0]
                eq0 = day_repo.dealing_range_eq
                if (
                    not require_premium_discount
                    or eq0 is None
                    or (z0.zone_type == "SUPPLY_RESISTENCIA" and tr.price >= eq0)
                    or (z0.zone_type == "DEMAND_SUPORTE" and tr.price <= eq0)
                ):
                    pd_ok_ticks += 1

            for book in books.values():
                book.on_price(tr.timestamp, tr.price)

            # 1. V1 intocado
            rec_v1 = _to_v1_record(tr)
            if rec_v1 is not None:
                cl_v1 = v1_agg.add_trade(rec_v1)
                if cl_v1 is not None:
                    al_v1 = v1_eng.evaluate_cluster(cl_v1, tr.price, cm_v1, current_time=tr.timestamp)
                    if al_v1 is not None:
                        books["V1_BASELINE"].submit_signal(
                            signal_id=al_v1.alert_id,
                            ts=al_v1.timestamp,
                            direction=al_v1.direction,
                            entry_price=al_v1.entry_price,
                            current_price=tr.price,
                            stop_loss=al_v1.stop_loss,
                            take_profit=al_v1.take_profit,
                            broker=al_v1.broker,
                            role="AGGRESSOR",
                            zone_id=al_v1.zone_id,
                            score=al_v1.score,
                        )

            # 2. V2 todos os tiers elegíveis
            out_all = eng_all.on_trade(tr, cm_v2, update_structure=True)
            for sig in out_all["signals"]:
                stop_dist = abs(sig.retest_entry_price - sig.structural_stop)
                tp_dist = abs(sig.take_profit - sig.retest_entry_price)
                m_sl = (sig.market_entry_price - stop_dist) if sig.direction == "LONG" else (sig.market_entry_price + stop_dist)
                m_tp = (sig.market_entry_price + tp_dist) if sig.direction == "LONG" else (sig.market_entry_price - tp_dist)
                books["V2_ALL_MARKET"].submit_signal(
                    sig.signal_id, sig.timestamp, sig.direction, sig.market_entry_price, tr.price,
                    m_sl, m_tp, sig.broker, sig.role, sig.zone_id, sig.score,
                )
                books["V2_ALL_RETEST"].submit_signal(
                    sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                    sig.structural_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                )

            # 3. V2 somente TIER_1_US (compartilha `day_structure` já atualizado por `eng_all`)
            out_t1 = eng_t1.on_trade(tr, cm_v2, update_structure=False)
            for sig in out_t1["signals"]:
                stop_dist = abs(sig.retest_entry_price - sig.structural_stop)
                tp_dist = abs(sig.take_profit - sig.retest_entry_price)
                m_sl = (sig.market_entry_price - stop_dist) if sig.direction == "LONG" else (sig.market_entry_price + stop_dist)
                m_tp = (sig.market_entry_price + tp_dist) if sig.direction == "LONG" else (sig.market_entry_price - tp_dist)
                books["V2_TIER1_MARKET"].submit_signal(
                    sig.signal_id, sig.timestamp, sig.direction, sig.market_entry_price, tr.price,
                    m_sl, m_tp, sig.broker, sig.role, sig.zone_id, sig.score,
                )
                books["V2_TIER1_RETEST"].submit_signal(
                    sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                    sig.structural_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                )
                books["V2_TIER1_RETEST_SL150"].submit_signal(
                    sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                    sig.defense_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                )

            # 4. V2 absorção passiva com stop estrutural (250 pts padrão do JSON)
            if has_passive_data:
                out_p = eng_t1_p.on_trade(tr, cm_v2, update_structure=False)
                for sig in out_p["signals"]:
                    books["V2_TIER1_PASSIVE_RETEST"].submit_signal(
                        sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                        sig.structural_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                    )
                out_ip = eng_inst_p.on_trade(tr, cm_v2, update_structure=False)
                for sig in out_ip["signals"]:
                    books["V2_INSTITUTIONAL_PASSIVE_RETEST"].submit_signal(
                        sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                        sig.structural_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                    )
                out_fast = eng_fast_c4.on_trade(tr, cm_v2, update_structure=False)
                for sig in out_fast["signals"]:
                    books["V2_INST_PASSIVE_FAST_PILOT"].submit_signal(
                        sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                        sig.structural_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                    )
                out_c3 = eng_c3.on_trade(tr, cm_v2, update_structure=False)
                for sig in out_c3["signals"]:
                    books["V2_INST_PASSIVE_C3"].submit_signal(
                        sig.signal_id, sig.timestamp, sig.direction, sig.retest_entry_price, tr.price,
                        sig.structural_stop, sig.take_profit, sig.broker, sig.role, sig.zone_id, sig.score,
                    )

        last_tr = day_trades[-1]
        for book in books.values():
            book.close_session(last_tr.timestamp, last_tr.price)
        merge_counts(rej_all, eng_all.rejection_counts)
        merge_counts(rej_t1, eng_t1.rejection_counts)
        merge_counts(rej_t1_p, eng_t1_p.rejection_counts)
        merge_counts(rej_inst_p, eng_inst_p.rejection_counts)
        merge_counts(rej_fast_c4, eng_fast_c4.rejection_counts)
        merge_counts(rej_c3, eng_c3.rejection_counts)

        n_day = len(day_trades)
        in_z_pct = round(in_zone_ticks / n_day * 100.0, 1) if n_day else 0.0
        pd_pct = round(pd_ok_ticks / n_day * 100.0, 1) if n_day else 0.0
        day_iso = day_dt.isoformat()
        day_coverage[day_iso] = {
            "trades": n_day,
            "start": day_trades[0].timestamp.strftime("%H:%M:%S.%f")[:-3],
            "end": last_tr.timestamp.strftime("%H:%M:%S.%f")[:-3],
            "in_zone_pct": in_z_pct,
            "pd_ok_pct": pd_pct,
            "zones_source": "AUTO_H60" if auto_zones else (src_repo.json_path or "custom"),
        }
        if require_premium_discount and in_z_pct > 0.0 and pd_pct == 0.0:
            warnings.append(
                f"{day_iso}: pd_ok_pct=0.0% apesar de {in_z_pct:.1f}% dos ticks em zona — verifique se o niveis_60m.json / equilibrium_50 está atualizado."
            )

    passive_note = "" if has_passive_data else "CSV sem contraparte passiva (exporte a aba 'Negócios' do Profit)"
    scenarios = [
        books["V1_BASELINE"].summarize(),
        books["V2_ALL_MARKET"].summarize(rejection_counts=rej_all),
        books["V2_ALL_RETEST"].summarize(rejection_counts=rej_all),
        books["V2_TIER1_MARKET"].summarize(rejection_counts=rej_t1),
        books["V2_TIER1_RETEST"].summarize(rejection_counts=rej_t1),
        books["V2_TIER1_RETEST_SL150"].summarize(rejection_counts=rej_t1),
        books["V2_TIER1_PASSIVE_RETEST"].summarize(rejection_counts=rej_t1_p, note=passive_note),
        books["V2_INSTITUTIONAL_PASSIVE_RETEST"].summarize(rejection_counts=rej_inst_p, note=passive_note),
        books["V2_INST_PASSIVE_FAST_PILOT"].summarize(
            rejection_counts=rej_fast_c4,
            note=passive_note or "Piloto C4 (PASSIVE_DEFENSE_FAST: 5m sem rompimento, min_score=60)",
        ),
        books["V2_INST_PASSIVE_C3"].summarize(
            rejection_counts=rej_c3,
            note=passive_note or "Tracking offline C3 (w30/b50, T1>=200/UBS>=300; fora do motor ao vivo)",
        ),
    ]

    if auto_zones:
        zones_mode = "AUTO_HOURLY_CAUSAL_PROXY"
    elif zones_by_day:
        zones_mode = f"JSON_BY_DAY ({len(zones_by_day)} pregões mapeados)"
    else:
        zones_mode = f"JSON ({zones_repo.json_path or 'custom'})"

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "baseline_win_rate_pct": BASELINE_WIN_RATE_PCT,
        "baseline_expectancy_pts": BASELINE_EXPECTANCY_PTS,
        "days_count": len(by_day),
        "days": [d.isoformat() for d in sorted(by_day.keys())],
        "trades_count": len(ordered),
        "has_passive_counterparty": has_passive_data,
        "v1_macro_mode": "CUSTOM" if cross_market_v1 is not None else ("NEUTRAL" if neutral_v1_macro else "LEGACY_BEARISH_DEFAULT"),
        "zones_mode": zones_mode,
        "day_coverage": day_coverage,
        "warnings": warnings,
        "scenarios": [asdict(s) for s in scenarios],
    }


def discover_input_files(input_path: str) -> List[str]:
    if os.path.isfile(input_path):
        return [input_path]
    if os.path.isdir(input_path):
        found: List[str] = []
        for ext in ("*.csv", "*.txt", "*.tsv", "*.xlsx"):
            found.extend(p for p in glob.glob(os.path.join(input_path, ext)) if not os.path.basename(p).startswith("~$"))
        return sorted(found)
    return sorted(glob.glob(input_path))


def format_report_markdown(result: Dict[str, Any], file_stats: Sequence[Dict[str, Any]]) -> str:
    lines = [
        "# Validação A/B Offline — Whale Flow v1 vs. v2 (CSV Real)",
        "",
        f"- **Gerado em:** {result['generated_at']}",
        f"- **Pregões analisados:** {result['days_count']} ({', '.join(result['days']) if result['days'] else 'N/D'})",
        f"- **Negócios válidos:** {result['trades_count']:,}".replace(",", "."),
        f"- **Contraparte passiva detectada:** {'Sim (aba Negócios)' if result['has_passive_counterparty'] else 'Não (aba Ordem Original)'}",
        f"- **Origem das zonas:** {result['zones_mode']}",
        f"- **Macro offline V1:** {result.get('v1_macro_mode', 'NEUTRAL')}",
        f"- **Baseline de referência:** {BASELINE_WIN_RATE_PCT:.2f}% | +{BASELINE_EXPECTANCY_PTS:.0f} pts/trade",
        "",
        "| Cenário | Sinais | Preench. | Perdidos | W / L / EOD | Acerto (%) | Δ vs 53,85% | Exp. (pts) | Total (pts) | PF | Max DD | Fill médio |",
        "| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for s in result["scenarios"]:
        pf_str = "-" if s["profit_factor"] is None else ("INF" if s["profit_factor"] >= 999.0 else f"{s['profit_factor']:.2f}")
        decided = s["wins"] + s["losses"]
        wr_str = f"{s['win_rate_pct']:.2f}%" if decided > 0 else "-"
        d_str = f"{s['delta_wr_vs_baseline_pp']:+.2f} pp" if decided > 0 else "-"
        lines.append(
            f"| {s['name']} | {s['signals']} | {s['filled']} ({s['fill_rate_pct']:.0f}%) | {s['missed_retest']} | "
            f"{s['wins']}/{s['losses']}/{s['eod_closed']} | {wr_str} | {d_str} | "
            f"{s['expectancy_pts']:+.1f} | {s['total_pts']:+.1f} | {pf_str} | {s['max_drawdown_pts']:.0f} | {s['avg_fill_delay_sec']:.1f}s |"
        )
    notes = [f"- **{s['name']}:** {s['note']}" for s in result["scenarios"] if s.get("note")]
    if result.get("dedup_removed_count"):
        notes.append(f"- **Deduplicação entre arquivos:** {result['dedup_removed_count']:,} registros sobrepostos removidos.".replace(",", "."))
    if notes:
        lines.extend(["", "## Observações", *notes])

    if result.get("warnings"):
        lines.extend(["", "## Alertas de Cobertura", *[f"- {w}" for w in result["warnings"]]])

    if result.get("day_coverage"):
        lines.extend([
            "",
            "## Cobertura por Pregão",
            "| Pregão | Negócios | Início | Fim | Em Zona (%) | PD OK (%) |",
            "| :---: | ---: | :---: | :---: | ---: | ---: |",
        ])
        for d_iso, cov in sorted(result["day_coverage"].items()):
            trades_fmt = f"{cov['trades']:,}".replace(",", ".")
            lines.append(
                f"| {d_iso} | {trades_fmt} | {cov['start']} | {cov['end']} | "
                f"{cov['in_zone_pct']:.1f}% | {cov['pd_ok_pct']:.1f}% |"
            )

    rej_rows = []
    for key_name in (
        "V2_ALL_MARKET",
        "V2_TIER1_MARKET",
        "V2_TIER1_PASSIVE_RETEST",
        "V2_INSTITUTIONAL_PASSIVE_RETEST",
        "V2_INST_PASSIVE_FAST_PILOT",
        "V2_INST_PASSIVE_C3",
    ):
        match = next((s for s in result["scenarios"] if s["name"] == key_name and s.get("rejection_counts")), None)
        if match:
            joined = ", ".join(f"`{k}`={v}" for k, v in match["rejection_counts"].items())
            rej_rows.append(f"- **{key_name}:** {joined}")
    if rej_rows:
        lines.extend(["", "## Principais Rejeições (v2)", *rej_rows])

    lines.extend(["", "## Diagnóstico dos Arquivos"])
    for st in file_stats:
        lines.append(
            f"- `{os.path.basename(st.get('file_path', '?'))}`: {st['parsed_trades']} negócios "
            f"({st['detected_format']} | RLP={st['rlp_count']} | Direto={st['direct_count']} | Leilão={st['auction_count']})"
        )
    return "\n".join(lines) + "\n"


def _looks_like_ohlcv_csv(path: str) -> bool:
    try:
        with open(path, "r", encoding="latin-1", errors="replace") as f:
            head = "".join(f.readline() for _ in range(3)).lower()
        return any(k in head for k in ("abertura", "fechamento", "maxima", "máxima")) or (
            head.count(";") >= 7 and not any(k in head for k in ("comprador", "vendedor", "agressor"))
        )
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Validador offline A/B: Whale Flow v1 vs v2 (CSV Times & Trades)")
    parser.add_argument("--input", required=True, help="Arquivo CSV/TXT/TSV/XLSX ou pasta com exportações do Times & Trades do Profit Pro")
    parser.add_argument("--zones", default="data/niveis_60m.json", help="Arquivo JSON de zonas 60m (padrão: data/niveis_60m.json)")
    parser.add_argument("--zones-map", default=None, help="JSON mapeando 'YYYY-MM-DD' -> caminho do niveis_60m.json específico do pregão")
    parser.add_argument("--auto-zones", action="store_true", help="Deriva zonas proxy causais de máx/mín horária já fechada (para datas sem JSON)")
    parser.add_argument("--legacy-v1-macro", action="store_true", help="Usa defaults baixistas legados no CrossMarketState da v1 (padrão: neutro)")
    parser.add_argument("--retest-timeout", type=float, default=180.0, help="Validade da ordem limite de reteste em segundos (padrão: 180)")
    parser.add_argument("--stop", type=float, default=None, help="Sobrescreve stop estrutural em pontos (padrão: stop do JSON)")
    parser.add_argument("--target", type=float, default=None, help="Sobrescreve alvo em pontos (padrão: alvo do JSON)")
    parser.add_argument("--defense-stop", type=float, default=150.0, help="Stop curto atrás da defesa TIER 1 em pontos (padrão: 150)")
    parser.add_argument("--no-pd-filter", action="store_true", help="Desativa filtro Premium & Discount (50%% equilibrium)")
    parser.add_argument("--observe-09-10", action="store_true", help="Bloqueia sinais entre 09:00 e 10:00 BRT")
    parser.add_argument("--save-report", action="store_true", help="Salva JSON e Markdown em data/relatorios/")
    args = parser.parse_args()

    files = discover_input_files(args.input)
    if not files:
        print(f"[ERRO] Nenhum arquivo encontrado em: {args.input}")
        return 1

    file_batches: List[List[NormalizedTapeTrade]] = []
    file_stats: List[Dict[str, Any]] = []
    for fp in files:
        inferred_dt = infer_ref_date_from_filename(fp)
        trades, st = load_times_trades_csv(fp, ref_date=inferred_dt)
        st["inferred_ref_date"] = inferred_dt.date().isoformat() if inferred_dt else None
        file_stats.append(st)
        file_batches.append(trades)
        if not trades and _looks_like_ohlcv_csv(fp):
            print(
                f"[AVISO] '{os.path.basename(fp)}' parece ser CSV de candles OHLCV (sem corretora/agressor).\n"
                "        Exporte no Profit Pro: Times & Trades -> aba 'Negócios' (ideal, traz absorvedor passivo) "
                "-> clique direito -> Exportar para Excel/CSV."
            )

    all_trades, dedup_removed = merge_and_deduplicate_file_trades(file_batches)
    if not all_trades:
        print("[ERRO] Nenhum negócio Times & Trades válido foi carregado.")
        return 2

    zones_by_day: Optional[Dict[date, SMCZoneRepository]] = None
    if args.zones_map and not args.auto_zones:
        with open(args.zones_map, "r", encoding="utf-8") as f:
            raw_map = json.load(f)
        zones_by_day = {date.fromisoformat(k): SMCZoneRepository(json_path=v) for k, v in raw_map.items()}

    zones_repo = SMCZoneRepository(json_path=None if args.auto_zones else args.zones)
    if not args.auto_zones and not zones_by_day and not zones_repo.zones:
        print(f"[AVISO] Nenhuma zona ativa encontrada em {args.zones}. Use --auto-zones para zonas proxy causais.")

    result = run_ab_validation(
        trades=all_trades,
        zones_repo=zones_repo,
        retest_timeout_sec=args.retest_timeout,
        stop_pts_override=args.stop,
        target_pts_override=args.target,
        defense_stop_pts=args.defense_stop,
        require_premium_discount=not args.no_pd_filter,
        observe_only_09_10=args.observe_09_10,
        auto_zones=args.auto_zones,
        neutral_v1_macro=not args.legacy_v1_macro,
        zones_by_day=zones_by_day,
    )
    result["dedup_removed_count"] = dedup_removed
    md = format_report_markdown(result, file_stats)
    print(md)

    if args.save_report:
        out_dir = os.path.join(BASE_DIR, "data", "relatorios")
        os.makedirs(out_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        md_path = os.path.join(out_dir, f"whale_ab_v1_vs_v2_{stamp}.md")
        json_path = os.path.join(out_dir, f"whale_ab_v1_vs_v2_{stamp}.json")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump({"result": result, "files": file_stats}, f, indent=2, ensure_ascii=False)
        print(f"Relatórios salvos em:\n  - {md_path}\n  - {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
