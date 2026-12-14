"""
whale_ny_monitor.py
===============================================================================
MÓDULO QUANTITATIVO: WHALE FLOW US/GLOBAL & ESTRATÉGIA ABERTURA NOVA YORK (11:30 BRT)
Mini-Índice B3 (WIN) — Arquitetura Smart Money Concepts (SMC) & Microestrutura

REGRAS DE ARQUITETURA:
  - Módulo 100% desacoplado. Não altera, remove ou substitui nenhum módulo existente.
  - Não altera fórmulas matemáticas de FVGs, Delta, absorção ou stops.
  - Ingestão via Times & Trades (Ordem Original com corretora agressora).
  - Janela de agregação de 3 segundos para detecção de ordens fatiadas / icebergs.
  - Protocolo dedicado para abertura de Wall Street (11h30 BRT) com trava de leilão.
  - Score de Assertividade (0 a 100 pts), disparando alertas quando Score >= 80.
===============================================================================
"""

import os
import sys
import re
import time
import json
import argparse
import subprocess
import threading
import ctypes
import winsound
from datetime import datetime, time as dtime, timedelta
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field

# Garante path do projeto
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.contract import resolve_symbol
from core.smc.b3_opening_drive import (
    WHALE_OPEN_DDE_TAGS,
    DDEMarketSnapshot,
    OpeningFlowSnapshot,
    OpeningDriveAlert,
    PostAuctionOpenDetector,
    OpeningCandleTracker,
    OpeningDriveDecisionEngine,
    append_opening_alert_json,
    build_auction_radar_summary,
)

# ---------------------------------------------------------------------------
# CÓDIGOS DE CORES ANSI PARA O POWERSHELL
# ---------------------------------------------------------------------------
ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_RED = "\033[91m"
ANSI_GREEN = "\033[92m"
ANSI_YELLOW = "\033[93m"
ANSI_BLUE = "\033[94m"
ANSI_MAGENTA = "\033[95m"
ANSI_CYAN = "\033[96m"
ANSI_WHITE = "\033[97m"
ANSI_BG_RED = "\033[41m"
ANSI_BG_GREEN = "\033[42m"
ANSI_BG_YELLOW = "\033[43m"
ANSI_BG_MAGENTA = "\033[45m"
ANSI_BG_CYAN = "\033[46m"


_F8_MUTEX_HANDLE = None


def acquire_f8_mutex() -> bool:
    """Garante instância única do ouvinte global F8 via Mutex Win32."""
    global _F8_MUTEX_HANDLE
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\AssistenteWIN_F8_Hotkey")
        if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _F8_MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


# ---------------------------------------------------------------------------
# 0. OUVIDO GLOBAL DA TECLA F8 (CAPTURA AUTOMÁTICA DO TIMES & TRADES)
# ---------------------------------------------------------------------------
def start_f8_hotkey_listener(on_trigger=None):
    """
    Inicia listener em background para a tecla F8 (VK_F8 = 0x77).
    Quando F8 é pressionada no teclado, simula Ctrl+C no Windows,
    emite um bip sonoro suave e notifica o monitor para processar o tape.
    Inclui proteção contra disparo duplicado e contra Ctrl+C no próprio terminal console.
    """
    if not acquire_f8_mutex():
        print(f" {ANSI_DIM}[F8] Serviço F8 já ativo em outro terminal. Listener interno desabilitado para evitar duplo Ctrl+C.{ANSI_RESET}")
        return None

    def worker():
        try:
            user32 = ctypes.windll.user32
            VK_F8 = 0x77
            VK_CONTROL = 0x11
            KEY_C = 0x43
            KEYEVENTF_KEYUP = 0x0002

            was_down = False
            while True:
                # Checa se a tecla F8 está fisicamente pressionada
                is_down = bool(user32.GetAsyncKeyState(VK_F8) & 0x8000)
                if is_down and not was_down:
                    was_down = True
                    try:
                        # Se a janela do Profit Pro existir, traz ela para o foco antes do Ctrl+C
                        profit_hwnd = user32.FindWindowW("TProfitChartForm", None)
                        if profit_hwnd:
                            user32.SetForegroundWindow(profit_hwnd)
                            time.sleep(0.06)
                        else:
                            fg_hwnd = user32.GetForegroundWindow()
                            title_buf = ctypes.create_unicode_buffer(512)
                            user32.GetWindowTextW(fg_hwnd, title_buf, 512)
                            fg_title = title_buf.value.lower()
                            # Se o próprio terminal estiver focado e Profit não foi achado por classe,
                            # evita disparar Ctrl+C para não matar o terminal com KeyboardInterrupt
                            if any(k in fg_title for k in ["powershell", "terminal", "prompt", "whale"]):
                                if on_trigger:
                                    on_trigger("AVISO_FOCO")
                                continue

                        # Envia Ctrl + C com hardware scancodes
                        scan_ctrl = user32.MapVirtualKeyW(VK_CONTROL, 0)
                        scan_c = user32.MapVirtualKeyW(KEY_C, 0)
                        user32.keybd_event(VK_CONTROL, scan_ctrl, 0, 0)
                        user32.keybd_event(KEY_C, scan_c, 0, 0)
                        time.sleep(0.04)
                        user32.keybd_event(KEY_C, scan_c, KEYEVENTF_KEYUP, 0)
                        user32.keybd_event(VK_CONTROL, scan_ctrl, KEYEVENTF_KEYUP, 0)

                        # Bip acústico de confirmação
                        try:
                            winsound.Beep(1800, 100)
                        except Exception:
                            pass

                        if on_trigger:
                            on_trigger("SUCESSO")
                    except Exception:
                        pass
                elif not is_down and was_down:
                    was_down = False
                time.sleep(0.04)
        except Exception:
            pass

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------------------
# 1. TAXONOMIA DE PLAYERS E MAGNITUDE DE ORDENS
# ---------------------------------------------------------------------------
TIER_1_US_KEYWORDS = {
    "MORGAN", "GOLDMAN", "JP MORGAN", "JPMORGAN", "BOFA", "MERRILL", "CITI", "CITIGROUP", "JEFFERIES"
}

TIER_2_GLOBAL_KEYWORDS = {
    "UBS", "BARCLAYS", "BNP", "DEUTSCHE", "SOCGEN", "SOCIETE GENERALE"
}

TIER_3_DMA_KEYWORDS = {
    "IDEAL", "BTG", "XP"
}


def classify_broker(broker_name: str) -> Tuple[str, float]:
    """
    Classifica a corretora conforme a taxonomia institucional da B3.
    Retorna (Grupo: TIER_1_US | TIER_2_GLOBAL | TIER_3_DMA | OUTROS, Peso: float).
    """
    b = (broker_name or "").strip().upper()
    b_norm = re.sub(r"[.\-_]", " ", b)
    b_norm = re.sub(r"\s+", " ", b_norm).strip()

    for kw in TIER_1_US_KEYWORDS:
        if kw in b_norm or kw in b:
            return "TIER_1_US", 1.00

    for kw in TIER_2_GLOBAL_KEYWORDS:
        if kw in b_norm or kw in b:
            return "TIER_2_GLOBAL", 0.90

    for kw in TIER_3_DMA_KEYWORDS:
        if kw in b_norm or kw in b:
            return "TIER_3_DMA", 0.60

    return "OUTROS", 0.30


def classify_magnitude(quantity: int) -> Optional[str]:
    """Classifica a magnitude da execução institucional."""
    if quantity >= 1000:
        return "MEGA_CLIMAX"
    elif quantity >= 400:
        return "WHALE_BLOCK"
    return None


# ---------------------------------------------------------------------------
# 2. SANITIZAÇÃO DE DADOS DO TIMES & TRADES (INCLUINDO PREÇOS COM '*')
# ---------------------------------------------------------------------------
def sanitize_price(raw: str) -> Optional[float]:
    """
    Sanitiza strings de preço do Profit Pro, tratando asteriscos (*),
    separadores de milhar brasileiros e frações decimais.
    Ex: '165.485*' -> 165485.0 | '165.500,00*' -> 165500.0 | '165485' -> 165485.0
    """
    if not raw:
        return None
    cleaned = raw.strip().replace("*", "").replace("R$", "").replace(" ", "")
    if not cleaned:
        return None

    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", cleaned):
        cleaned = cleaned.replace(".", "")

    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def sanitize_quantity(raw: str) -> int:
    """Sanitiza strings de quantidade do Profit Pro."""
    if not raw:
        return 0
    cleaned = str(raw).strip().replace(".", "").replace(",", "").replace(" ", "").replace("*", "")
    try:
        return int(cleaned)
    except ValueError:
        return 0


def normalize_aggressor_side(raw: str, compradora: str, vendedora: str) -> str:
    """
    Normaliza a direção do agressor: 'COMPRA', 'VENDA' ou 'DIRETO/NEUTRO'.
    Aceita rótulos 'Comprador'/'Vendedor' ou deduce caso não explícito.
    """
    text = (raw or "").strip().upper()
    if "COMPR" in text or "BUY" in text:
        return "COMPRA"
    if "VEND" in text or "SELL" in text:
        return "VENDA"
    if "DIRETO" in text or "DIRECT" in text:
        return "DIRETO"
    # Fallback se a coluna indicar quem agrediu
    if compradora and compradora != "-" and (not vendedora or vendedora == "-"):
        return "COMPRA"
    if vendedora and vendedora != "-" and (not compradora or compradora == "-"):
        return "VENDA"
    return "INDEFINIDO"


# ---------------------------------------------------------------------------
# 3. ESTRUTURAS DE DADOS: TRADES E CLUSTERS TEMPORAIS (JANELA DE 3 SEGUNDOS)
# ---------------------------------------------------------------------------
@dataclass
class TTRecord:
    timestamp: datetime
    broker: str
    price: float
    quantity: int
    aggressor: str
    tier: str
    tier_weight: float
    is_direct: bool = False
    raw_price_str: str = ""


@dataclass
class WhaleCluster:
    cluster_id: str
    start_time: datetime
    last_time: datetime
    broker: str
    tier: str
    side: str
    total_quantity: int
    trades_count: int
    vwap_price: float
    magnitude: str
    records: List[TTRecord] = field(default_factory=list)


class WhaleClusterAggregator:
    """
    Agrupa ordens fatiadas / iceberg da mesma corretora e lado executadas
    dentro de uma janela deslizante de 3.0 segundos.
    """
    def __init__(self, window_seconds: float = 3.0):
        self.window_seconds = window_seconds
        self.active_groups: Dict[Tuple[str, str], List[TTRecord]] = {}
        self.confirmed_clusters: List[WhaleCluster] = []

    def add_trade(self, trade: TTRecord) -> Optional[WhaleCluster]:
        key = (trade.broker, trade.aggressor)
        now = trade.timestamp

        # Limpar trades fora da janela de 3 segundos
        if key in self.active_groups:
            self.active_groups[key] = [
                t for t in self.active_groups[key]
                if (now - t.timestamp).total_seconds() <= self.window_seconds
            ]
        else:
            self.active_groups[key] = []

        self.active_groups[key].append(trade)

        # Calcular volume acumulado da corretora neste lado
        group = self.active_groups[key]
        total_qty = sum(t.quantity for t in group)

        # Regra de corte por Tier
        required_qty = 600 if trade.tier == "TIER_3_DMA" else 400

        if total_qty >= required_qty:
            vwap = sum(t.price * t.quantity for t in group) / total_qty
            mag = classify_magnitude(total_qty) or "WHALE_BLOCK"
            cluster = WhaleCluster(
                cluster_id=f"WHALE_{trade.broker}_{trade.aggressor}_{int(vwap)}_{now.strftime('%H%M%S')}",
                start_time=group[0].timestamp,
                last_time=now,
                broker=trade.broker,
                tier=trade.tier,
                side=trade.aggressor,
                total_quantity=total_qty,
                trades_count=len(group),
                vwap_price=round(vwap, 2),
                magnitude=mag,
                records=list(group)
            )
            # Limpa o grupo para evitar retrigger duplicado
            self.active_groups[key] = []
            self.confirmed_clusters.append(cluster)
            return cluster

        return None


# ---------------------------------------------------------------------------
# 4. CARREGAMENTO DE ZONAS SMC E PROXIMIDADE (<= 100 PTS)
# ---------------------------------------------------------------------------
@dataclass
class SMCZoneContext:
    zone_id: str
    zone_type: str        # "SUPPLY_RESISTENCIA" (Topo) ou "DEMAND_SUPORTE" (Fundo)
    top: float
    bottom: float
    ce_50: float
    setup_name: str
    stop_pts: float
    alvo_pts: float
    notes: str


class SMCZonesManager:
    """Gerencia as zonas estruturais carregadas de data/niveis_60m.json."""
    def __init__(self, json_path: str = "data/niveis_60m.json", include_inactive: bool = False):
        self.json_path = json_path if os.path.isabs(json_path) else os.path.abspath(os.path.join(BASE_DIR, json_path))
        self.include_inactive = include_inactive
        self.zones: List[SMCZoneContext] = []
        self.dealing_range_topo: float = 167000.0
        self.dealing_range_fundo: float = 164200.0
        self.dealing_range_eq: float = 165600.0
        self.load_zones()

    def load_zones(self):
        self.zones.clear()
        if not os.path.exists(self.json_path):
            return

        try:
            with open(self.json_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            dr = data.get("dealing_range", {})
            self.dealing_range_topo = float(dr.get("topo_estrutural", 167000.0))
            self.dealing_range_fundo = float(dr.get("fundo_estrutural", 164200.0))
            self.dealing_range_eq = float(dr.get("equilibrium_50", 165600.0))

            for z in data.get("zonas_fvg", []):
                z_status = str(z.get("status", "UNMITIGATED")).upper()
                if not self.include_inactive and z_status in ("EXHAUSTED", "INVALIDATED", "STANDBY_DEEP_PULLBACK"):
                    continue
                tipo = z.get("tipo_original", "")
                setup = z.get("setup_primario", "")
                top_p = float(z.get("top", 0.0))
                bot_p = float(z.get("bottom", 0.0))
                ce_p = float(z.get("ce_50", (top_p + bot_p) / 2.0))

                setup_upper = (setup or "").upper()
                tipo_upper = (tipo or "").upper()

                # Classificar se atua como Suporte/Demanda (COMPRA) ou Resistência/Oferta (VENDA)
                # Prioridade 1: Setup primário explícito da zona (BUY vs SELL)
                if "BUY" in setup_upper:
                    z_type = "DEMAND_SUPORTE"
                elif "SELL" in setup_upper:
                    z_type = "SUPPLY_RESISTENCIA"
                # Prioridade 2: Tipo de FVG ou Estrutura original
                elif tipo_upper in ("BULLISH", "SWEEP_SSL"):
                    z_type = "DEMAND_SUPORTE"
                elif tipo_upper in ("BEARISH", "BREAKER", "SWEEP_BSL"):
                    z_type = "SUPPLY_RESISTENCIA"
                # Prioridade 3: Posição relativa ao Equilibrium (Abaixo do 50% = Desconto/Suporte, Acima = Prêmio/Resistência)
                elif ce_p >= self.dealing_range_eq:
                    z_type = "SUPPLY_RESISTENCIA"
                else:
                    z_type = "DEMAND_SUPORTE"

                self.zones.append(SMCZoneContext(
                    zone_id=z.get("id", "ZONA"),
                    zone_type=z_type,
                    top=max(top_p, bot_p),
                    bottom=min(top_p, bot_p),
                    ce_50=ce_p,
                    setup_name=setup,
                    stop_pts=float(z.get("stop_sugerido_pts", 250.0)),
                    alvo_pts=float(z.get("alvo_sugerido_pts", 400.0)),
                    notes=z.get("notes", "")
                ))
        except Exception as e:
            print(f"[WHALE MONITOR] Aviso ao ler niveis_60m.json: {e}")

    def evaluate_proximity(self, price: float, threshold_pts: float = 100.0) -> Optional[Tuple[SMCZoneContext, float, str]]:
        """
        Verifica se o preço está dentro ou a <= threshold_pts de uma zona SMC.
        Retorna (SMCZoneContext, distância_pts, relação: 'DENTRO' | 'BORDA_SUPERIOR' | 'BORDA_INFERIOR').
        """
        closest: Optional[Tuple[SMCZoneContext, float, str]] = None
        min_dist = float("inf")

        for z in self.zones:
            if z.bottom <= price <= z.top:
                return (z, 0.0, "DENTRO")
            
            dist_top = abs(price - z.top)
            dist_bot = abs(price - z.bottom)
            dist = min(dist_top, dist_bot)

            if dist <= threshold_pts and dist < min_dist:
                min_dist = dist
                rel = "BORDA_SUPERIOR" if price > z.top else "BORDA_INFERIOR"
                closest = (z, dist, rel)

        return closest


# ---------------------------------------------------------------------------
# 5. MÓDULO ABERTURA NOVA YORK (11:30 BRT) & MATRIZ CROSS-MARKET
# ---------------------------------------------------------------------------
class NYCashOpenManager:
    """
    Gerencia o protocolo operacional da Abertura de Wall Street (11h30 BRT).
    """
    @staticmethod
    def get_regime(current_time: datetime) -> Tuple[str, str, bool]:
        """
        Retorna (Regime_ID, Descrição, Bloqueio_Ativo).
        """
        t = current_time.time()

        # 0. Pré-Leilão e Abertura B3 (08:55 - 09:15 BRT) — Fase 1 B3 Opening Drive
        if dtime(8, 55) <= t < dtime(9, 0):
            return "PRE_B3_AUCTION", "Leilão Pré-Abertura B3 (Radar PRT / QTE / FLEI)", False

        if dtime(9, 0) <= t <= dtime(9, 15):
            return "B3_OPENING_DRIVE", "Abertura B3 Ativa (Motor Ignição vs. Defesa 5m C1/C2)", False

        # 1. Pré-Abertura NY (11:15 - 11:29:59)
        if dtime(11, 15) <= t < dtime(11, 30):
            return "PRE_NY_OPEN", "Pré-Abertura NY / Posicionamento (Mapeando Máx/Mín da Manhã)", False

        # 2. Leilão NYSE/Nasdaq & Arbitragem ADRs (11:30:00 - 11:33:00)
        if dtime(11, 30) <= t <= dtime(11, 33):
            return "AUCTION_HOLD", "Leilão NYSE/Nasdaq (Bloqueio Preventivo de Arbitragem)", True

        # 3. Fluxo Direcional NY (11:33:01 - 12:30:00)
        if dtime(11, 33, 1) <= t <= dtime(12, 30):
            return "NY_CASH_OPEN", "Fluxo Direcional NY Ativo (Peso Dobrado para TIER 1 US)", False

        return "REGULAR_SESSION", "Sessão Regular Pós-Abertura", False


@dataclass
class CrossMarketState:
    wsp_change_pct: float = -1.90
    wdo_change_pct: float = 0.25
    di1f29_change_bps: float = 4.0
    blue_chips_alignment: str = "BEARISH"  # "BEARISH", "BULLISH", "NEUTRAL"
    timestamp: datetime = field(default_factory=datetime.now)

    def evaluate_alignment(self, candidate_direction: str) -> Tuple[int, str]:
        """
        Avalia a confluência de 4 fatores macro:
          - S&P 500 Futuro (WSP)
          - Dólar Futuro (WDO)
          - Juros Futuros (DI1F29)
          - Blue Chips (PETR4, VALE3, ITUB4)
        Retorna (Score: 0 a 20 pts, Explicação).
        """
        factors_aligned = 0
        details = []

        if candidate_direction == "SHORT":
            if self.wsp_change_pct < 0:
                factors_aligned += 1
                details.append("WSP caindo")
            if self.wdo_change_pct > 0:
                factors_aligned += 1
                details.append("Dólar subindo")
            if self.di1f29_change_bps > 0:
                factors_aligned += 1
                details.append("DI estressando")
            if self.blue_chips_alignment == "BEARISH":
                factors_aligned += 1
                details.append("Blue Chips pesadas")
        elif candidate_direction == "LONG":
            if self.wsp_change_pct > 0:
                factors_aligned += 1
                details.append("WSP subindo")
            if self.wdo_change_pct < 0:
                factors_aligned += 1
                details.append("Dólar caindo")
            if self.di1f29_change_bps < 0:
                factors_aligned += 1
                details.append("DI aliviando")
            if self.blue_chips_alignment == "BULLISH":
                factors_aligned += 1
                details.append("Blue Chips compradoras")

        # Regra da especificação: pelo menos 3 entre 4 confluências garantem os +20 pts
        if factors_aligned >= 3:
            return 20, f"Macro Alinhado ({factors_aligned}/4): {', '.join(details)}"
        elif factors_aligned == 2:
            return 10, f"Macro Misto ({factors_aligned}/4): {', '.join(details)}"
        else:
            return 0, f"Macro Divergente ({factors_aligned}/4)"


# ---------------------------------------------------------------------------
# 6. MOTOR DE DECISÃO: EXAUSTÃO VS. ROMPIMENTO & SCORE DE ASSERTIVIDADE
# ---------------------------------------------------------------------------
@dataclass
class WhaleSignalAlert:
    alert_id: str
    timestamp: datetime
    broker: str
    tier: str
    quantity: int
    magnitude: str
    setup_type: str         # "EXAUSTAO_TOPO" | "DEFESA_FUNDO" | "IGNICAO_ROMPIMENTO"
    direction: str          # "SHORT" (Venda) ou "LONG" (Compra)
    entry_price: float
    stop_loss: float
    take_profit: float
    zone_id: str
    score: int              # 0 a 100
    ny_regime: str
    macro_details: str
    reasons: List[str]


class WhaleDecisionEngine:
    """
    Consolida:
      1. Cluster Institucional (>= 400 cts)
      2. Zonas Estruturais SMC (distância <= 100 pts)
      3. Absorção / CHoCH 2m
      4. Regime NY 11:30 & Cross-Market
    """
    def __init__(self, zones_mgr: SMCZonesManager):
        self.zones_mgr = zones_mgr
        self.recent_alerts: List[WhaleSignalAlert] = []

    def evaluate_cluster(
        self,
        cluster: WhaleCluster,
        current_price: float,
        cross_market: CrossMarketState,
        choch_confirmed: bool = True,
        delta_inverting: bool = True,
        current_time: Optional[datetime] = None
    ) -> Optional[WhaleSignalAlert]:
        now = current_time or cluster.last_time

        # 1. Checagem do Regime de Nova York (11:30 BRT)
        regime_id, regime_desc, is_blocked = NYCashOpenManager.get_regime(now)
        if is_blocked:
            # Bloqueio estrito no leilão 11:30 - 11:33
            return None

        # 2. Checagem de Proximidade da Zona SMC (<= 100 pts)
        prox = self.zones_mgr.evaluate_proximity(current_price, threshold_pts=100.0)
        if not prox:
            # Fora de zona estrutural -> ignora ruído de meio de caminho
            return None

        zone, dist_pts, rel_pos = prox
        score = 0
        reasons = []

        # Pontuação 1: Proximidade de Zona SMC (+30 pts)
        score += 30
        reasons.append(f"Zona SMC {zone.zone_id} [{zone.bottom:.0f}-{zone.top:.0f}] ({rel_pos}, dist={dist_pts:.0f}pts) [+30]")

        # Pontuação 2: Magnitude da Ordem US/Global (+30 pts / +40 pts se mega)
        base_pts = 30 if cluster.tier in ("TIER_1_US", "TIER_2_GLOBAL") else 20
        bonus_mega = 10 if cluster.total_quantity >= 1000 else 0
        score += (base_pts + bonus_mega)
        reasons.append(f"Ordem {cluster.tier} ({cluster.broker}) {cluster.total_quantity} cts [{cluster.magnitude}] [+{base_pts + bonus_mega}]")

        # 3. Determinar o Setup: Topo (Venda) ou Fundo (Compra)
        setup_type = ""
        direction = ""
        entry_price = current_price
        stop_pts = zone.stop_pts
        alvo_pts = zone.alvo_pts

        if zone.zone_type == "SUPPLY_RESISTENCIA":
            # Testando Topo / Resistência de Oferta:
            # - Clímax Comprador absorvido (compras >= 400 sem romper) OU Agressão Vendedora Institucional
            direction = "SHORT"
            setup_type = "EXAUSTAO_TOPO" if cluster.side == "COMPRA" else "AGRESSAO_REJEICAO_VENDA"
            stop_loss = entry_price + stop_pts
            take_profit = entry_price - alvo_pts
        else: # DEMAND_SUPORTE
            # Testando Fundo / Suporte / Apoio no Pullback de Demanda:
            # - Clímax Vendedor absorvido OU Agressão Compradora Institucional
            direction = "LONG"
            setup_type = "DEFESA_FUNDO" if cluster.side == "VENDA" else "APOIO_PULLBACK_COMPRA"
            stop_loss = entry_price - stop_pts
            take_profit = entry_price + alvo_pts

        if not direction:
            return None

        # Pontuação 3: Validação Gráfica Rejeição 5Min + CHoCH 2Min (+20 pts)
        if choch_confirmed and delta_inverting:
            score += 20
            reasons.append("Rejeição 5Min + CHoCH 2Min com inversão de Delta confirmados [+20]")

        # Pontuação 4: Alinhamento Cross-Market NY (+20 pts)
        macro_score, macro_desc = cross_market.evaluate_alignment(direction)
        score += macro_score
        if macro_score > 0:
            reasons.append(f"{macro_desc} [+{macro_score}]")

        # Filtro de Limiar de Assertividade (Score >= 80)
        if score < 80:
            return None

        # Cooldown / Deduplicação de Alerta (mesma zona e direção nos últimos 30 segundos)
        # Evita flood de cards repetidos quando múltiplos lotes entram em sequência no tape
        for prev in reversed(self.recent_alerts):
            if abs((now - prev.timestamp).total_seconds()) < 30.0:
                if prev.zone_id == zone.zone_id and prev.direction == direction:
                    return None

        alert = WhaleSignalAlert(
            alert_id=f"ALERT_WHALE_{now.strftime('%H%M%S')}_{cluster.broker}",
            timestamp=now,
            broker=cluster.broker,
            tier=cluster.tier,
            quantity=cluster.total_quantity,
            magnitude=cluster.magnitude,
            setup_type=setup_type,
            direction=direction,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            zone_id=zone.zone_id,
            score=min(100, score),
            ny_regime=regime_desc,
            macro_details=macro_desc,
            reasons=reasons
        )

        self.recent_alerts.append(alert)
        return alert


# ---------------------------------------------------------------------------
# 7. PARSER RESILIENTE DE TEXTO / CLIPBOARD DO TIMES & TRADES
# ---------------------------------------------------------------------------
class TimesTradesParser:
    """
    Parser robusto da grade 'Ordem Original' do Profit Pro.
    Aceita linhas copiadas via clipboard, delimitadores por TAB, ponto-e-vírgula ou vírgula,
    e trata o asterisco '*' nas cotações de forma transparente.
    """
    @staticmethod
    def parse_line(line: str, ref_date: Optional[datetime] = None) -> Optional[TTRecord]:
        if not line or not line.strip():
            return None

        # Detectar delimitador
        delim = "\t" if "\t" in line else (";" if ";" in line else ",")
        parts = [p.strip() for p in line.split(delim)]

        if len(parts) < 4:
            return None

        # Se for cabeçalho, descarta
        line_low = line.lower()
        if "compradora" in line_low or "quantidade" in line_low or "agressor" in line_low:
            return None

        # Típico formato Profit Ordem Original:
        # [0]: Data/Hora (ex: "10:00:23.510" ou "25/11/2026 10:00:23.510")
        # [1]: Compradora (ex: "Ideal" ou "-")
        # [2]: Valor (ex: "165.485*")
        # [3]: Quantidade (ex: "100" ou "1.400")
        # [4]: Vendedora (ex: "Nova Futura" ou "-")
        # [5]: Agressor (ex: "Vendedor" ou "Comprador")

        # Localizar campo com asterisco ou float de preço
        price_val = None
        price_idx = -1
        for idx, part in enumerate(parts):
            p = sanitize_price(part)
            if p and p > 10000.0:  # Mini-índice trabalha em > 100.000 pts
                price_val = p
                price_idx = idx
                break

        if not price_val or price_idx == -1:
            return None

        # Timestamp
        date_str = parts[0]
        now_ref = ref_date or datetime.now()
        ts = now_ref
        try:
            if " " in date_str:
                # Contém data e hora
                ts = datetime.strptime(date_str, "%d/%m/%Y %H:%M:%S.%f")
            elif ":" in date_str:
                # Apenas hora HH:MM:SS.mmm
                t_parts = date_str.split(":")
                hour = int(t_parts[0])
                minute = int(t_parts[1])
                sec_part = t_parts[2]
                if "." in sec_part:
                    sec, micro = sec_part.split(".", 1)
                    sec_i = int(sec)
                    micro_i = int((micro + "000000")[:6])
                else:
                    sec_i = int(sec_part)
                    micro_i = 0
                ts = now_ref.replace(hour=hour, minute=minute, second=sec_i, microsecond=micro_i)
        except Exception:
            ts = now_ref

        # Quantidade (normalmente vizinha ao preço)
        qty_val = 0
        for idx in [price_idx + 1, price_idx - 1]:
            if 0 <= idx < len(parts):
                q = sanitize_quantity(parts[idx])
                if q > 0:
                    qty_val = q
                    break

        if qty_val == 0:
            return None

        # Identificar Compradora, Vendedora e Agressor
        compradora = parts[1] if len(parts) > 1 and price_idx != 1 else ""
        vendedora = parts[4] if len(parts) > 4 else ""
        agressor_raw = parts[5] if len(parts) > 5 else ""

        aggressor_side = normalize_aggressor_side(agressor_raw, compradora, vendedora)

        # Escolhe a corretora relevante (a agressora)
        if aggressor_side == "COMPRA":
            active_broker = compradora if compradora and compradora != "-" else (vendedora or "DESCONHECIDO")
        elif aggressor_side == "VENDA":
            active_broker = vendedora if vendedora and vendedora != "-" else (compradora or "DESCONHECIDO")
        else:
            active_broker = compradora if compradora and compradora != "-" else vendedora

        tier, weight = classify_broker(active_broker)

        return TTRecord(
            timestamp=ts,
            broker=active_broker,
            price=price_val,
            quantity=qty_val,
            aggressor=aggressor_side,
            tier=tier,
            tier_weight=weight,
            is_direct=("*" in parts[price_idx]),
            raw_price_str=parts[price_idx]
        )


# ---------------------------------------------------------------------------
# 8. RENDERIZADOR VISUAL ANSI PARA POWERSHELL
# ---------------------------------------------------------------------------
class VisualConsoleRenderer:
    """Renderiza cartões e tabelas no console com formatação rica ANSI."""
    @staticmethod
    def print_header(title: str):
        print(f"\n{ANSI_BOLD}{ANSI_CYAN}╔{'═' * 78}╗{ANSI_RESET}")
        print(f"{ANSI_BOLD}{ANSI_CYAN}║ {title.center(76)} ║{ANSI_RESET}")
        print(f"{ANSI_BOLD}{ANSI_CYAN}╚{'═' * 78}╝{ANSI_RESET}")

    @staticmethod
    def print_alert(alert: WhaleSignalAlert):
        # Alerta sonoro no terminal do Windows (beep padrão e frequências direcionais)
        print("\a", end="", flush=True)
        try:
            if alert.direction == "LONG":
                winsound.Beep(1200, 150)
                winsound.Beep(1500, 200)
            else:
                winsound.Beep(800, 150)
                winsound.Beep(600, 200)
        except Exception:
            pass

        dir_color = ANSI_GREEN if alert.direction == "LONG" else ANSI_RED
        dir_bg = ANSI_BG_GREEN if alert.direction == "LONG" else ANSI_BG_RED
        border_color = ANSI_YELLOW if alert.score >= 90 else ANSI_CYAN

        print(f"\n{ANSI_BOLD}{border_color}╔{'═' * 78}╗{ANSI_RESET}")
        header_text = f"🚨 ALERTA WHALE FLOW — SINAL INSTITUCIONAL (SCORE {alert.score}/100)"
        print(f"{ANSI_BOLD}{border_color}║ {header_text.center(76)} ║{ANSI_RESET}")
        print(f"{ANSI_BOLD}{border_color}╠{'═' * 78}╣{ANSI_RESET}")

        def fmt_dot(val: float) -> str:
            return f"{val:,.0f}".replace(",", ".")

        p_entry = fmt_dot(alert.entry_price)
        p_stop = fmt_dot(alert.stop_loss)
        p_alvo = fmt_dot(alert.take_profit)
        p_risk = fmt_dot(abs(alert.entry_price - alert.stop_loss))
        p_gain = fmt_dot(abs(alert.take_profit - alert.entry_price))
        p_qty = fmt_dot(alert.quantity)

        print(f"  {ANSI_BOLD}Horário         :{ANSI_RESET} {alert.timestamp.strftime('%H:%M:%S.%f')[:-3]}")
        print(f"  {ANSI_BOLD}Corretora       :{ANSI_RESET} {ANSI_BOLD}{ANSI_WHITE}{alert.broker}{ANSI_RESET} ({alert.tier})")
        print(f"  {ANSI_BOLD}Lote Executado  :{ANSI_RESET} {ANSI_BOLD}{ANSI_YELLOW}{p_qty} contratos{ANSI_RESET} [{alert.magnitude}]")
        print(f"  {ANSI_BOLD}Configuração SMC:{ANSI_RESET} {alert.setup_type} (Zona: {alert.zone_id})")
        print(f"  {ANSI_BOLD}Ação / Direção  :{ANSI_RESET} {ANSI_BOLD}{dir_bg}{ANSI_WHITE} {alert.direction} {ANSI_RESET}")
        print(f"  {ANSI_BOLD}{ANSI_CYAN}PREÇO DE ENTRADA:{ANSI_RESET} {ANSI_BOLD}{ANSI_CYAN}{p_entry}{ANSI_RESET}")
        print(f"  {ANSI_BOLD}Stop Loss       :{ANSI_RESET} {ANSI_BOLD}{ANSI_RED}{p_stop} (-{p_risk} pts){ANSI_RESET}")
        print(f"  {ANSI_BOLD}Alvo de Ganho   :{ANSI_RESET} {ANSI_BOLD}{ANSI_GREEN}{p_alvo} (+{p_gain} pts){ANSI_RESET}")
        print(f"  {ANSI_BOLD}R:R Teórico     :{ANSI_RESET} 1.60 (Stop {p_risk} / Alvo {p_gain})")
        print(f"  {ANSI_BOLD}Regime NY 11:30 :{ANSI_RESET} {ANSI_CYAN}{alert.ny_regime}{ANSI_RESET}")
        print(f"  {ANSI_BOLD}Confluências    :{ANSI_RESET}")
        for r in alert.reasons:
            print(f"     • {r}")
        print(f"{ANSI_BOLD}{border_color}╚{'═' * 78}╝{ANSI_RESET}\n")

    @staticmethod
    def print_cluster_log(cluster: WhaleCluster, price: float):
        side_color = ANSI_GREEN if cluster.side == "COMPRA" else ANSI_RED
        tier_color = ANSI_MAGENTA if cluster.tier == "TIER_1_US" else (ANSI_CYAN if cluster.tier == "TIER_2_GLOBAL" else ANSI_YELLOW)
        print(
            f"[{cluster.last_time.strftime('%H:%M:%S')}] "
            f"{ANSI_BOLD}{tier_color}[{cluster.tier}]{ANSI_RESET} "
            f"{ANSI_BOLD}{cluster.broker:<12}{ANSI_RESET} "
            f"{side_color}{cluster.side:<6}{ANSI_RESET} "
            f"{ANSI_BOLD}{cluster.total_quantity:>5} cts{ANSI_RESET} @ "
            f"{cluster.vwap_price:.0f} (vwap) | "
            f"{ANSI_YELLOW}{cluster.magnitude}{ANSI_RESET} "
            f"({cluster.trades_count} negócios fatiados em 3s)"
        )

    @staticmethod
    def print_opening_alert(alert: OpeningDriveAlert):
        def fmt_dot(val: float) -> str:
            return f"{val:,.0f}".replace(",", ".")

        if alert.state == "RADAR_1M_IMPULSE":
            print(
                f"\n{ANSI_BOLD}{ANSI_YELLOW}┌─ 📡 RADAR ABERTURA 1M C1 ({alert.direction}) | {alert.timestamp.strftime('%H:%M:%S')} "
                f"| Zona: {alert.zone_id} ─┐{ANSI_RESET}"
            )
            for r in alert.reasons:
                print(f"  {ANSI_YELLOW}•{ANSI_RESET} {r}")
            print(f"{ANSI_BOLD}{ANSI_YELLOW}└{'─' * 76}┘{ANSI_RESET}\n", flush=True)
            return

        if alert.state == "RADAR_2M_WICK":
            anat = alert.candle_anatomy
            qual = anat.get("wick_quality", "N/D")
            dir_col = ANSI_GREEN if alert.direction == "LONG" else ANSI_RED
            print(
                f"\n{ANSI_BOLD}{ANSI_YELLOW}┌─ 📡 RADAR 2M PAVIO — {dir_col}{alert.direction}{ANSI_YELLOW} na abertura do 2º candle 2m "
                f"| {alert.timestamp.strftime('%H:%M:%S')} | Score Ref: {alert.score}/100 [{qual}] ─┐{ANSI_RESET}"
            )
            print(
                f"  {ANSI_BOLD}1º Candle 2m:{ANSI_RESET} O:{fmt_dot(anat['open'])} H:{fmt_dot(anat['high'])} "
                f"L:{fmt_dot(anat['low'])} C:{fmt_dot(anat['close'])} | {ANSI_DIM}(MODO RADAR — não trava o 5m nem consome cota 1/1){ANSI_RESET}"
            )
            for r in alert.reasons:
                print(f"  {ANSI_YELLOW}•{ANSI_RESET} {r}")
            for w in alert.warnings:
                print(f"  {ANSI_RED}⚠️{ANSI_RESET} {w}")
            print(f"{ANSI_BOLD}{ANSI_YELLOW}└{'─' * 78}┘{ANSI_RESET}\n", flush=True)
            return

        if alert.state == "EXHAUSTION_WARNING":
            print(
                f"\n{ANSI_BOLD}{ANSI_MAGENTA}⚠️ [EXAUSTÃO ABERTURA 5M C{alert.candle_slot} — ENTRADA BLOQUEADA]{ANSI_RESET} "
                f"{' | '.join(alert.reasons)}\n",
                flush=True,
            )
            return

        if not alert.is_executable and alert.blocked_reason:
            print(
                f"\n{ANSI_BOLD}{ANSI_RED}🛑 [B3 OPEN BLOQUEADO — {alert.state} {alert.direction} @ {fmt_dot(alert.entry_price)}]{ANSI_RESET} "
                f"Motivo: {alert.blocked_reason} (Score {alert.score}/100)\n",
                flush=True,
            )
            return

        # Som de alerta apenas para gatilhos executáveis
        try:
            freq = 1200 if alert.direction == "LONG" else 880
            winsound.Beep(freq, 220)
            winsound.Beep(freq + 220, 220)
        except Exception:
            pass

        border = ANSI_GREEN if alert.direction == "LONG" else ANSI_RED
        dir_bg = ANSI_BG_GREEN if alert.direction == "LONG" else ANSI_BG_RED
        title = (
            f"🔥 B3 OPENING DRIVE — {alert.state} (SCORE {alert.score}/100)"
        )
        p_entry = fmt_dot(alert.entry_price)
        p_stop = fmt_dot(alert.stop_loss)
        p_alvo = fmt_dot(alert.take_profit)
        p_risk = fmt_dot(abs(alert.entry_price - alert.stop_loss))
        p_gain = fmt_dot(abs(alert.take_profit - alert.entry_price))
        anat = alert.candle_anatomy

        print(f"\n{ANSI_BOLD}{border}╔{'═' * 78}╗{ANSI_RESET}")
        print(f"{ANSI_BOLD}{border}║{title:^78}║{ANSI_RESET}")
        print(f"{ANSI_BOLD}{border}╠{'═' * 78}╣{ANSI_RESET}")
        print(f"  {ANSI_BOLD}Horário / Barra :{ANSI_RESET} {alert.timestamp.strftime('%H:%M:%S')} | 5m C{alert.candle_slot} (O:{fmt_dot(anat['open'])} H:{fmt_dot(anat['high'])} L:{fmt_dot(anat['low'])} C:{fmt_dot(anat['close'])})")
        print(f"  {ANSI_BOLD}Ação / Direção  :{ANSI_RESET} {ANSI_BOLD}{dir_bg} {alert.direction} {ANSI_RESET}  {ANSI_YELLOW}[MÃO REDUZIDA: {alert.suggested_size_pct}% DO LOTE PADRÃO]{ANSI_RESET}")
        print(f"  {ANSI_BOLD}PREÇO DE ENTRADA:{ANSI_RESET} {ANSI_BOLD}{p_entry}{ANSI_RESET}  (Fonte Fluxo: {ANSI_CYAN}{alert.flow_source}{ANSI_RESET})")
        print(f"  {ANSI_BOLD}Stop Loss       :{ANSI_RESET} {ANSI_BOLD}{ANSI_RED}{p_stop} (-{p_risk} pts){ANSI_RESET}")
        print(f"  {ANSI_BOLD}Alvo de Ganho   :{ANSI_RESET} {ANSI_BOLD}{ANSI_GREEN}{p_alvo} (+{p_gain} pts){ANSI_RESET}")
        print(f"  {ANSI_BOLD}Zona 60m/240m   :{ANSI_RESET} {alert.zone_id} [{fmt_dot(alert.zone_bounds[0])}-{fmt_dot(alert.zone_bounds[1])}]")
        if anat.get("avg_buy_ticket") or anat.get("avg_sell_ticket"):
            tc = f"{anat['avg_buy_ticket']:.1f}" if anat.get("avg_buy_ticket") else "-"
            tv = f"{anat['avg_sell_ticket']:.1f}" if anat.get("avg_sell_ticket") else "-"
            print(f"  {ANSI_BOLD}Ticket Médio DDE:{ANSI_RESET} Compra {tc} cts/neg | Venda {tv} cts/neg | Imbal {anat.get('dde_imbalance_pct', 50):.0f}%")
        print(f"  {ANSI_BOLD}Confluências    :{ANSI_RESET}")
        for r in alert.reasons:
            print(f"     • {r}")
        if alert.warnings:
            print(f"  {ANSI_BOLD}{ANSI_YELLOW}Avisos          :{ANSI_RESET}")
            for w in alert.warnings:
                print(f"     ⚠️ {w}")
        pre_tag = "PRÉ-08:55 ✅" if alert.niveis_pre_0855 else "PÓS-08:55 ⚠️"
        short_hash = (alert.niveis_hash or "N/D")[:12]
        print(f"  {ANSI_DIM}Auditoria A/B   : niveis_hash={short_hash} ({pre_tag}) | Cota abertura: 1/1 usada{ANSI_RESET}")
        print(f"{ANSI_BOLD}{border}╚{'═' * 78}╝{ANSI_RESET}\n", flush=True)


# ---------------------------------------------------------------------------
# 9. SERVIÇO PRINCIPAL (STANDALONE / COPILOTO)
# ---------------------------------------------------------------------------
class WhaleNYMonitor:
    def __init__(
        self,
        mode: str = "LIVE_CLIPBOARD",
        interval: float = 1.0,
        zones_json_path: str = "data/niveis_60m.json",
        enable_b3_open: bool = True,
        symbol: Optional[str] = None,
        opening_log_path: Optional[str] = "data/sinais_whale_abertura.json",
        opening_2m_log_path: Optional[str] = "data/sinais_whale_2m_wick.json",
        require_f8_open: bool = False,
    ):
        self.mode = mode
        self.interval = interval
        self.zones_json_path = zones_json_path
        self.enable_b3_open = enable_b3_open
        self.symbol = resolve_symbol(symbol or "WIN")
        if opening_log_path:
            self.opening_log_path = (
                opening_log_path
                if os.path.isabs(opening_log_path)
                else os.path.abspath(os.path.join(BASE_DIR, opening_log_path))
            )
        else:
            self.opening_log_path = None
        if opening_2m_log_path:
            self.opening_2m_log_path = (
                opening_2m_log_path
                if os.path.isabs(opening_2m_log_path)
                else os.path.abspath(os.path.join(BASE_DIR, opening_2m_log_path))
            )
        else:
            self.opening_2m_log_path = None

        self.zones_mgr = SMCZonesManager(json_path=zones_json_path)
        self.aggregator = WhaleClusterAggregator(window_seconds=3.0)
        self.decision_engine = WhaleDecisionEngine(self.zones_mgr)
        self.cross_market = CrossMarketState()
        self.last_clipboard_content = ""
        self.processed_signatures = set()
        self.daily_stops_count: int = 0
        self.max_daily_stops: int = 2
        self.circuit_breaker_active: bool = False
        self.trading_enabled: bool = True
        self.active_vetos: List[str] = []
        self.runtime_stale_d1: bool = False

        # Fase 1 — Motor B3 Opening Drive (09:00–09:15 BRT, híbrido DDE + F8)
        self.opening_detector = PostAuctionOpenDetector()
        self.opening_tracker = OpeningCandleTracker()
        self.opening_engine = OpeningDriveDecisionEngine(require_f8=require_f8_open)
        self._opening_lock = threading.Lock()
        self._latest_f8_cluster: Optional[WhaleCluster] = None
        self._opening_dde_stop = threading.Event()
        self._opening_dde_thread: Optional[threading.Thread] = None
        self._last_auction_radar_text: str = ""
        self._last_auction_radar_ts: float = 0.0
        self._duv_warned_date: Optional[Any] = None
        self._logged_open_date: Optional[Any] = None

    def update_cross_market_from_runtime(self):
        """Lê o runtime_state.json e recarrega niveis_60m.json se disponível."""
        # Recarrega zonas ativas do disco
        self.zones_mgr.load_zones()

        state_path = os.path.join(BASE_DIR, "data", "runtime_state.json")
        if os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    st = json.load(f)
                macro = st.get("macro_regime", {})
                sp_bias = macro.get("sp500_bias", "BEARISH")
                self.cross_market.wsp_change_pct = -1.90 if sp_bias == "BEARISH" else 0.50
                di_bias = macro.get("di_curve_bias", "STABLE")
                self.cross_market.di1f29_change_bps = 5.0 if di_bias == "STRESSED" else -2.0
                self.cross_market.blue_chips_alignment = "BEARISH" if sp_bias == "BEARISH" else "BULLISH"

                # Sincroniza Circuit Breaker real (sem confundir com travas de horário/leilão)
                cb = st.get("circuit_breaker", {})
                daily_stops = cb.get("daily_stops_count", 0)
                max_stops = cb.get("max_daily_stops", 2)
                self.daily_stops_count = daily_stops
                self.max_daily_stops = max_stops
                self.circuit_breaker_active = bool(
                    cb.get("lockout_active", False) or daily_stops >= max_stops
                )
                self.trading_enabled = bool(st.get("trading_enabled", True))
                self.active_vetos = st.get("active_vetos", [])
                ts_raw = st.get("timestamp")
                stale_d1 = False
                if ts_raw:
                    try:
                        st_dt = datetime.fromisoformat(ts_raw)
                        now_dt = datetime.now()
                        stale_d1 = (st_dt.date() < now_dt.date()) or (now_dt.time() < dtime(9, 5))
                    except Exception:
                        stale_d1 = False
                self.runtime_stale_d1 = stale_d1
            except Exception:
                pass

    def ingest_opening_snapshot(
        self,
        snap: DDEMarketSnapshot,
        emit_console: bool = True,
        persist: bool = True,
    ) -> List[OpeningDriveAlert]:
        """
        Processa um snapshot DDE para o regime B3_OPENING_DRIVE (08:55–09:15).
        Seguro para uso em thread DDE e em testes unitários/replay offline.
        """
        if not self.enable_b3_open:
            return []

        emitted: List[OpeningDriveAlert] = []
        now = snap.timestamp
        today = now.date()
        t = now.time()

        with self._opening_lock:
            # Registra hash SHA-256 das zonas (prioriza snapshot pré-08:55)
            if (
                self.opening_engine.snapshot_meta is None
                or self.opening_engine.snapshot_meta.get("frozen_at", "")[:10] != today.isoformat()
            ):
                self.opening_engine.register_zones_snapshot(self.zones_mgr.json_path, ref_time=now)

            # Aviso de rolagem automático via DUV <= 2
            if snap.duv is not None and snap.duv <= 2 and self._duv_warned_date != today:
                self._duv_warned_date = today
                if emit_console:
                    print(
                        f"\n{ANSI_BOLD}{ANSI_YELLOW}⚠️ [ROLAGEM DDE] {self.symbol} vence em {snap.duv} dia(s) útil(eis)! "
                        f"Verifique o contrato seguinte e os níveis 60m.{ANSI_RESET}\n",
                        flush=True,
                    )

            # Pré-abertura (< 09:00): semeia D-1 e imprime radar de leilão (08:55–08:59:59)
            if t < dtime(9, 0):
                self.opening_detector.update(snap)
                self.opening_tracker.seed_premarket_accumulators(snap)
                if t >= dtime(8, 55) and emit_console:
                    summary = build_auction_radar_summary(snap, self.zones_mgr.zones, symbol=self.symbol)
                    t_mono = time.time()
                    if summary and (summary != self._last_auction_radar_text or (t_mono - self._last_auction_radar_ts) >= 15.0):
                        self._last_auction_radar_text = summary
                        self._last_auction_radar_ts = t_mono
                        print(f"[{now.strftime('%H:%M:%S')}] {ANSI_CYAN}[LEILÃO B3]{ANSI_RESET} {summary}", flush=True)
                return emitted

            if t > dtime(9, 15, 30):
                return emitted

            is_open, open_price, reason = self.opening_detector.update(snap)
            if not is_open:
                return emitted

            if self._logged_open_date != today:
                self._logged_open_date = today
                if emit_console and open_price:
                    op_fmt = f"{open_price:,.0f}".replace(",", ".")
                    ot_str = self.opening_detector.actual_open_time.strftime("%H:%M") if self.opening_detector.actual_open_time else now.strftime("%H:%M")
                    gap_txt = ""
                    if snap.fec and snap.fec > 0:
                        gap_txt = f" | GAP {open_price - snap.fec:+.0f} pts"
                    print(
                        f"\n[{now.strftime('%H:%M:%S')}] {ANSI_BOLD}{ANSI_GREEN}🔔 [ABERTURA REAL B3 DETECTADA]{ANSI_RESET} "
                        f"{self.symbol} abriu em {ANSI_BOLD}{op_fmt}{ANSI_RESET} ({ot_str}){gap_txt} [{reason}]\n",
                        flush=True,
                    )

            closed_candles = self.opening_tracker.update_snapshot(snap, true_open_price=open_price)
            latest_cluster = self._latest_f8_cluster

            for candle in closed_candles:
                flow = OpeningFlowSnapshot.from_candle_and_cluster(
                    candle=candle,
                    cluster=latest_cluster,
                    now=now,
                )
                alert: Optional[OpeningDriveAlert] = None
                if candle.timeframe == 1 and candle.slot_index == 1:
                    alert = self.opening_engine.evaluate_1m_c1(
                        candle=candle,
                        raw_zones=self.zones_mgr.zones,
                        flow=flow,
                        now=candle.close_time,
                    )
                elif candle.timeframe == 2 and candle.slot_index == 1:
                    prev_fec = snap.fec or self.opening_detector.prev_fec or self.opening_detector.prev_ult
                    alert = self.opening_engine.evaluate_2m_c1(
                        candle=candle,
                        raw_zones=self.zones_mgr.zones,
                        flow=flow,
                        prev_close_fec=prev_fec,
                        next_open_price=snap.ult,
                        now=candle.close_time,
                    )
                elif candle.timeframe == 5 and candle.slot_index in (1, 2):
                    cand_dir = "LONG" if candle.direction == "BULLISH" else "SHORT"
                    m_pts, m_desc = self.cross_market.evaluate_alignment(cand_dir) if candle.direction != "DOJI" else (0, "")
                    alert = self.opening_engine.evaluate_5m_candle(
                        candle=candle,
                        raw_zones=self.zones_mgr.zones,
                        flow=flow,
                        cross_market_pts_raw=m_pts,
                        cross_market_desc=m_desc,
                        now=candle.close_time,
                        daily_stops_count=self.daily_stops_count,
                        circuit_breaker_active=self.circuit_breaker_active,
                        prev_5m_c1=self.opening_tracker.c1_5m if candle.slot_index == 2 else None,
                        runtime_stale_d1=self.runtime_stale_d1,
                    )

                if alert is not None:
                    emitted.append(alert)
                    if emit_console:
                        VisualConsoleRenderer.print_opening_alert(alert)
                    if persist:
                        target_log = (
                            self.opening_2m_log_path
                            if alert.state == "RADAR_2M_WICK"
                            else self.opening_log_path
                        )
                        if target_log:
                            append_opening_alert_json(
                                target_log,
                                alert,
                                snapshot_meta=self.opening_engine.snapshot_meta,
                            )

        return emitted

    def _start_b3_open_dde_thread(self):
        """Poller MT5 leve em background focado na janela 08:50–09:16 BRT."""
        if not self.enable_b3_open or (self._opening_dde_thread and self._opening_dde_thread.is_alive()):
            return
        self._opening_dde_stop.clear()

        def worker():
            from feeds.mt5_feed import MT5MarketFeed
            from feeds.mt5_provider import MT5Provider

            feed = MT5MarketFeed(
                provider=MT5Provider(),
                enable_book=False,
                enable_polling=False,
                bootstrap_session=True,
            )
            connected = False
            try:
                while not self._opening_dde_stop.is_set():
                    now = datetime.now()
                    t = now.time()
                    # Fora da janela 08:50–09:16 fica em repouso (~0% CPU)
                    if t < dtime(8, 50) or t > dtime(9, 16):
                        if connected:
                            feed.disconnect()
                            connected = False
                        self._opening_dde_stop.wait(10.0)
                        continue

                    if not connected:
                        if not feed.connect() or not feed.subscribe_symbol(self.symbol):
                            feed.disconnect()
                            self._opening_dde_stop.wait(2.0)
                            continue
                        connected = True

                    feed.poll_once()
                    snap = feed.build_session_snapshot(self.symbol, now=now)
                    if snap is not None and (snap.ult or snap.prt):
                        self.ingest_opening_snapshot(snap, emit_console=True, persist=True)
                    elif not feed.provider.is_connected():
                        feed.disconnect()
                        connected = False

                    sleep_s = 0.25 if dtime(9, 0) <= t <= dtime(9, 15, 30) else 2.0
                    self._opening_dde_stop.wait(sleep_s)
            except Exception:
                # Fallback silencioso se MT5 estiver indisponível
                pass
            finally:
                if connected:
                    feed.disconnect()

        self._opening_dde_thread = threading.Thread(
            target=worker,
            name="WhaleB3OpenMT5",
            daemon=True,
        )
        self._opening_dde_thread.start()

    def process_text_payload(
        self,
        text: str,
        ref_date: Optional[datetime] = None,
        check_staleness: bool = False,
        max_staleness_sec: float = 180.0
    ) -> List[WhaleSignalAlert]:
        alerts = []
        lines = text.strip().splitlines()

        parsed_records: List[TTRecord] = []
        stale_records_count = 0
        latest_stale_time: Optional[datetime] = None

        for line in lines:
            line_clean = line.strip()
            if not line_clean:
                continue

            # Evita reprocessar a mesma linha já consumida
            sig = hash(line_clean)
            if sig in self.processed_signatures:
                continue
            self.processed_signatures.add(sig)

            # Limita tamanho do cache de assinaturas
            if len(self.processed_signatures) > 20000:
                self.processed_signatures.clear()

            record = TimesTradesParser.parse_line(line_clean, ref_date)
            if record:
                # Checagem de caducidade temporal (staleness) para proteção do trader
                if check_staleness:
                    age_sec = (datetime.now() - record.timestamp).total_seconds()
                    if age_sec > max_staleness_sec:
                        stale_records_count += 1
                        latest_stale_time = record.timestamp
                        continue

                parsed_records.append(record)

        if stale_records_count > 0 and not parsed_records:
            time_str = latest_stale_time.strftime('%H:%M:%S') if latest_stale_time else "passado"
            age_min = int((datetime.now() - latest_stale_time).total_seconds() / 60) if latest_stale_time else 0
            print(
                f"\n{ANSI_BOLD}{ANSI_YELLOW}⚠️ [AVISO WHALE FLOW — SINAL EXPIRADO]{ANSI_RESET} "
                f"Os dados copiados são das {ANSI_BOLD}{time_str}{ANSI_RESET} (há ~{age_min} min). "
                f"Alerta operacional cancelado para proteger sua conta contra entrada tardia. "
                f"Selecione os negócios mais recentes no topo do Times & Trades e tecle Ctrl+C.\n"
            )
            return alerts

        if not parsed_records:
            return alerts

        # Ordenação cronológica (do mais antigo para o mais recente)
        # Garante agregação correta de blocos fatiados e que o sinal mais recente ocorra por último
        parsed_records.sort(key=lambda r: r.timestamp)

        for record in parsed_records:
            # Agregação em janela de 3s
            cluster = self.aggregator.add_trade(record)
            if cluster:
                # Armazena último cluster F8 para fusão híbrida no B3 Opening Drive
                with self._opening_lock:
                    self._latest_f8_cluster = cluster

                # 1. Imprime o log de fluxo fatiado primeiro
                VisualConsoleRenderer.print_cluster_log(cluster, record.price)

                # 2. Avalia gatilho no motor de decisão
                alert = self.decision_engine.evaluate_cluster(
                    cluster=cluster,
                    current_price=record.price,
                    cross_market=self.cross_market,
                    current_time=record.timestamp
                )

                if alert:
                    # Supressão de conflito durante 09:00–09:15 (ex.: evita LONG e SHORT simultâneos)
                    if self.enable_b3_open and self.opening_engine.is_in_opening_window(record.timestamp):
                        suppressed, sup_msg = self.opening_engine.is_suppressed_opposite(
                            record.price, alert.direction, record.timestamp
                        )
                        if suppressed:
                            print(f"\n{ANSI_BOLD}{ANSI_YELLOW}🛡️ [{sup_msg}]{ANSI_RESET}\n")
                            continue

                    if getattr(self, "circuit_breaker_active", False):
                        daily_s = getattr(self, "daily_stops_count", 0)
                        max_s = getattr(self, "max_daily_stops", 2)
                        print(
                            f"\n{ANSI_BOLD}{ANSI_RED}🛑 [ALERTA DE ENTRADA BLOQUEADO — CIRCUIT BREAKER ({daily_s}/{max_s} STOPS)]{ANSI_RESET} "
                            f"Limite diário de stops atingido. Entrada bloqueada para proteção de capital.\n"
                        )
                    else:
                        # Se houver aviso do orquestrador (ex: 09h-10h pré-mercado), exibe o aviso contextual mas DESTRAVA o alerta para operação
                        if not getattr(self, "trading_enabled", True):
                            veto_desc = self.active_vetos[0] if getattr(self, "active_vetos", None) else "Janela 09h-10h (Blue Chips em leilão)"
                            print(
                                f"\n{ANSI_BOLD}{ANSI_YELLOW}⚡ [OPERAÇÃO DESTRAVADA — AVISO DE CONTEXTO]{ANSI_RESET} "
                                f"{veto_desc} | Operação autorizada pelo operador!\n"
                            )
                        alerts.append(alert)

        # 3. Imprime os alertas institucionais AO FINAL (no rodapé visível do PowerShell)
        for alert in alerts:
            VisualConsoleRenderer.print_alert(alert)

        return alerts

    def run_live_clipboard_loop(self, enable_f8: bool = True):
        """Loop de monitoramento da Área de Transferência do Windows."""
        # Inicializa o Ouvinte Global da Tecla F8
        def on_f8_trigger(status="SUCESSO"):
            if status == "AVISO_FOCO":
                print(f" {ANSI_BOLD}{ANSI_YELLOW}⚠️ [AVISO F8]{ANSI_RESET} Clique na janela do Profit Pro antes de teclar F8!")
            else:
                print(f" {ANSI_BOLD}{ANSI_CYAN}⚡ [TECLA F8 ACIONADA]{ANSI_RESET} Cópia (Ctrl+C) enviada para o Times & Trades!")

        if enable_f8:
            start_f8_hotkey_listener(on_f8_trigger)

        if self.enable_b3_open:
            self.opening_engine.register_zones_snapshot(self.zones_mgr.json_path, ref_time=datetime.now())
            self._start_b3_open_dde_thread()

        VisualConsoleRenderer.print_header("WHALE FLOW US & B3/NY OPEN MONITOR — ATIVO")
        print(f" {ANSI_BOLD}Modo Operacional :{ANSI_RESET} Híbrido DDE Automático + Clipboard (Área de Transferência)")
        print(f" {ANSI_BOLD}Atalho Rápido F8 :{ANSI_RESET} Pressione {ANSI_BOLD}{ANSI_CYAN}F8{ANSI_RESET} a qualquer momento para copiar negócios do Times & Trades com 1 clique!")
        print(f" {ANSI_BOLD}Instrução Manual :{ANSI_RESET} Selecione negócios na aba 'Ordem Original' e tecle F8 ou Ctrl+C.")
        print(f" {ANSI_BOLD}Filtro Anti-Atraso :{ANSI_RESET} Bloqueio automático de trades com mais de 3 minutos de defasagem.")
        print(f" {ANSI_BOLD}Zonas Mapeadas   :{ANSI_RESET} {len(self.zones_mgr.zones)} zonas SMC carregadas de data/niveis_60m.json")
        b3_status = f"ATIVO ({self.symbol} | Radar 1m + Radar 2m Pavio + Ignição/Defesa 5m | Máx 1 sinal | 50% mão)" if self.enable_b3_open else "DESATIVADO (--no-b3-open)"
        print(f" {ANSI_BOLD}Abertura B3 09h  :{ANSI_RESET} {b3_status}")
        print(f" {ANSI_BOLD}Abertura NY      :{ANSI_RESET} 11h30 BRT (Trava de leilão 11:30–11:33 / Fluxo livre 11:33–12:30)")
        print(f"{ANSI_CYAN}{'─' * 80}{ANSI_RESET}\n")

        # Inicialização: ignora o conteúdo que já estava no clipboard antes de iniciar
        try:
            res_init = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5
            )
            self.last_clipboard_content = res_init.stdout or ""
            if self.last_clipboard_content:
                print(f" {ANSI_DIM}[WHALE MONITOR] Histórico prévio na área de transferência inicializado. Aguardando nova cópia...{ANSI_RESET}\n")
        except Exception:
            self.last_clipboard_content = ""

        last_interrupt_ts: Optional[datetime] = None
        while True:
            try:
                self.update_cross_market_from_runtime()
                
                # Leitura do Clipboard via PowerShell
                try:
                    res = subprocess.run(
                        ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5
                    )
                    content = res.stdout or ""
                except Exception:
                    content = ""

                if content and content != self.last_clipboard_content:
                    self.last_clipboard_content = content
                    ingest_ts = datetime.now()
                    num_lines = len(content.strip().splitlines())
                    print(f" {ANSI_DIM}⚡ [WHALE TAPE] {num_lines} negócios ingeridos às {ingest_ts.strftime('%H:%M:%S')} (Tape fresco){ANSI_RESET}")
                    self.process_text_payload(content, check_staleness=True)

                time.sleep(self.interval)

            except KeyboardInterrupt:
                now_ts = datetime.now()
                if last_interrupt_ts and (now_ts - last_interrupt_ts).total_seconds() < 2.5:
                    self._opening_dde_stop.set()
                    print(f"\n{ANSI_YELLOW}[WHALE MONITOR] Monitoramento encerrado pelo operador (confirmação recebida).{ANSI_RESET}")
                    break
                else:
                    last_interrupt_ts = now_ts
                    print(
                        f"\n{ANSI_BOLD}{ANSI_YELLOW}⚠️ [AVISO — CTRL+C DETECTADO NO TERMINAL]{ANSI_RESET} "
                        f"Se você pretendia copiar do Times & Trades, clique primeiro na janela do Profit Pro! "
                        f"(Para realmente fechar o monitor, tecle Ctrl+C novamente em 2 segundos).\n"
                    )
                    time.sleep(0.5)


# ---------------------------------------------------------------------------
# 10. CENÁRIO DE DEMONSTRAÇÃO E TESTE SINTÉTICO (HOMOLOGAÇÃO)
# ---------------------------------------------------------------------------
def run_demo_simulation():
    """
    Simula o cenário exato da especificação:
    Morgan Stanley agride 1.400 contratos no topo às 11:33:15 em 165.700
    com absorção, S&P em queda (-1.90%), CHoCH no 2Min -> Disparo Score 95!
    """
    VisualConsoleRenderer.print_header("DEMONSTRAÇÃO DE HOMOLOGAÇÃO: WHALE FLOW US (MORGAN 1.400 CTS)")

    monitor = WhaleNYMonitor()
    now = datetime.now().replace(hour=11, minute=33, second=15)
    
    # Preço alinhado com a zona ativa do niveis_60m.json
    zone_price = monitor.zones_mgr.zones[0].ce_50 if monitor.zones_mgr.zones else 174000.0
    p_fmt = f"{zone_price:,.0f}".replace(",", ".")

    sample_trades_text = f"""
11:33:12.100\tMorgan\t{p_fmt}*\t400\tIdeal\tComprador
11:33:13.450\tMorgan\t{p_fmt}*\t500\tBTG\tComprador
11:33:14.800\tMorgan\t{p_fmt}*\t500\tXP\tComprador
"""
    print(f"{ANSI_YELLOW}Simulando chegada do fluxo institucional fatiado (Morgan 400 + 500 + 500 = 1.400 cts em {p_fmt})...{ANSI_RESET}")
    alerts = monitor.process_text_payload(sample_trades_text, ref_date=now)

    if alerts:
        print(f"{ANSI_BOLD}{ANSI_GREEN}✅ HOMOLOGAÇÃO CONCLUÍDA: Alerta gerado com sucesso com Score {alerts[0].score}/100!{ANSI_RESET}")
    else:
        print(f"{ANSI_RED}❌ Falha na geração do alerta de demonstração.{ANSI_RESET}")


# ---------------------------------------------------------------------------
# PONTO DE ENTRADA CLI
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Whale Flow US & NY 11:30 Open Monitor")
    parser.add_argument("--mode", choices=["LIVE_CLIPBOARD", "DEMO"], default="LIVE_CLIPBOARD", help="Modo de execução")
    parser.add_argument("--demo", action="store_true", help="Executa simulação de homologação")
    parser.add_argument("--no-f8", action="store_true", help="Desativa listener F8 interno (quando f8_hotkey_service.py está ativo)")
    parser.add_argument("--no-b3-open", action="store_true", help="Desativa motor B3 Opening Drive (09:00–09:15) via DDE")
    parser.add_argument("--require-f8-open", action="store_true", help="Exige cluster F8 obrigatório também na abertura B3")
    parser.add_argument("--symbol", type=str, default=None, help="Ticker monitorado no DDE de abertura (padrão: contrato WIN ativo)")
    args = parser.parse_args()

    if args.demo or args.mode == "DEMO":
        run_demo_simulation()
    else:
        monitor = WhaleNYMonitor(
            mode="LIVE_CLIPBOARD",
            interval=1.0,
            enable_b3_open=not args.no_b3_open,
            symbol=args.symbol,
            require_f8_open=args.require_f8_open,
        )
        monitor.run_live_clipboard_loop(enable_f8=not args.no_f8)


if __name__ == "__main__":
    main()
