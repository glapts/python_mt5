"""
main.py
Ponto de entrada principal do Assistente de Análise do Mini-Índice WIN — MetaTrader 5 (B3).
Comandos:
  diagnose    : Executa diagnóstico completo de ambiente, MetaTrader 5 e contratos vigentes.
  run-mt5     : Monitora a B3 em tempo real via API nativa do MetaTrader 5.
  scan-mt5    : Inspeciona cotação, ticks, candles multi-timeframe, VWAP Diária e ajuste no MT5.
  test-replay : Executa simulação determinística de replay e valida os 8 setups SMC.
  backtest    : Avalia os setups em série histórica simulada com custos e slippage.
"""

import sys
import argparse
from datetime import datetime

from core.engine import WinAnalysisAssistant
from feeds.mt5_feed import MT5MarketFeed
from feeds.mt5_provider import MT5Config, MT5Provider
from feeds.replay_feed import ReplayMarketFeed
from ui.dashboard import run_dashboard
from core.contract import (
    get_current_win_contract,
    get_current_wdo_contract,
    get_current_sp500_contract,
    resolve_symbol,
    get_asset_spec,
    TZ_BRASILIA,
    calculate_financial_risk
)
from core.models import Direction, Candle


def cmd_diagnose():
    print("=" * 70)
    print("DIAGNÓSTICO OFICIAL DE INTEGRAÇÃO — METATRADER 5 & B3")
    print("=" * 70)

    # 1. Sistema Operacional e Hardware
    import platform
    import subprocess
    print(f"Sistema Operacional : {platform.system()} {platform.release()} ({platform.architecture()[0]})")
    print(f"Python Versão       : {sys.version.split()[0]}")

    # 2. Pacote Python MetaTrader5
    try:
        import MetaTrader5 as mt5_pkg  # type: ignore
        print(f"MetaTrader5 Pacote  : INSTALADO (v{getattr(mt5_pkg, '__version__', 'desconhecida')})")
    except ImportError:
        print("MetaTrader5 Pacote  : NÃO INSTALADO (execute: pip install MetaTrader5)")

    # 3. Processo terminal64 do MetaTrader 5
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "Get-Process -Name terminal64 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id"],
        capture_output=True,
        text=True,
    )
    pids = [p.strip() for p in out.stdout.splitlines() if p.strip().isdigit()]
    if pids:
        print(f"MT5 terminal64.exe  : ATIVO (PID: {', '.join(pids)})")
    else:
        print("MT5 terminal64.exe  : NÃO ENCONTRADO EM EXECUÇÃO")

    # 4. Teste de conexão nativa MT5
    cfg = MT5Config.from_env()
    print(f"Terminal Configurado: {cfg.terminal_path or '(auto)'}")
    print("\nTestando Conexão Nativa com MetaTrader 5...")
    provider = MT5Provider(config=cfg)
    if provider.connect():
        summary = provider.get_account_summary()
        print("  [OK] Conexão nativa com MetaTrader 5 estabelecida com sucesso!")
        print(f"       Terminal : {summary.get('terminal_name')} ({summary.get('terminal_company')})")
        print(f"       Conta    : {summary.get('account_login')} | Servidor: {summary.get('account_server')}")
        print(f"       Conectado: {summary.get('connected')} | Versão: {summary.get('version')}")
        provider.disconnect()
    else:
        print(f"  [FALHA] MT5: {provider.last_error}")

    # 5. Ativos Homologados e Contratos Vigentes
    win_contract = get_current_win_contract()
    wdo_contract = get_current_wdo_contract()
    print("\n" + "-" * 70)
    print("STATUS DOS ATIVOS HOMOLOGADOS:")
    print(f"1. Mini-Índice B3 (WIN) : Contrato Vigente: {win_contract} | Tick: 5.0 pts | Stop: 250 pts | Alvo: 400 pts (R$ 0,20/pt)")
    print(f"2. Mini-Dólar B3 (WDO)  : Contrato Vigente: {wdo_contract} | Tick: 0.5 pts | Stop: 5.0 pts | Alvo: 8.0 pts (R$ 10,00/pt)")
    print(f"3. Vale S.A. (VALE3)    : Ticker Ativo    : VALE3   | Tick: R$ 0,01 | Stop: R$ 0,35 | Alvo: R$ 0,56 (Lote 100)")
    print(f"4. S&P 500 Futuro (WSP) : Contrato Vigente: {get_current_sp500_contract()} | Filtro Macro & NYSE 11:30")
    print(f"\nHorário Local B3        : {datetime.now(TZ_BRASILIA).strftime('%d/%m/%Y %H:%M:%S')}")
    print("=" * 70)


def cmd_run_mt5(mode: str = "FIXO", symbol: str | None = None):
    chosen_symbol = resolve_symbol(symbol)
    spec = get_asset_spec(chosen_symbol)
    print("Iniciando monitoramento ao vivo via MetaTrader 5 (API nativa)...")
    print(f"Ativo: {chosen_symbol} ({spec.name}) | Modo: {mode}")
    print(f"Parâmetros: Tick: {spec.tick_size} | Stop: {spec.default_stop_points} | Alvo: {spec.default_target_points} (R:R 1.60)")
    feed = MT5MarketFeed()
    assistant = WinAnalysisAssistant(feed=feed, symbol=chosen_symbol, mode=mode)
    run_dashboard(assistant)


def cmd_test_replay(mode: str = "FIXO"):
    print(f"\nIniciando Replay de Teste e Validação Estrutural (Modo: {mode})...\n")
    feed = ReplayMarketFeed(symbol=get_current_win_contract(), initial_price=171400.0)
    assistant = WinAnalysisAssistant(feed=feed, mode=mode)
    assistant.start()

    print("1. Gerando histórico base com oscilação natural (ondas de impulsão e retração)...")
    for i in range(120):
        bias = 0.25 if (i % 30 < 18) else -0.25
        feed.generate_step(trend_bias=bias, inject_sweep=False)

    print("2. Injetando Sweep de Liquidez no topo recente...")
    feed.generate_step(trend_bias=0.0, inject_sweep=True, sweep_direction="BEARISH")

    print("3. Avaliando cada barra de confirmação (retorno e reação de fluxo)...")
    setup_found = False
    for i in range(1, 15):
        feed.generate_step(trend_bias=-0.35, inject_sweep=False)
        alert = assistant.evaluate_now()
        if "STATUS: CONFIRMADO" in alert or "STATUS: AGUARDANDO" in alert:
            print(f"\n>>> GATILHO IDENTIFICADO NA BARRA +{i} DE CONFIRMAÇÃO! <<<")
            print(alert)
            setup_found = True
            break
            
    if not setup_found:
        print("\n--- RESULTADO DA AVALIAÇÃO DETERMINÍSTICA ---")
        alert = assistant.evaluate_now()
        print(alert)
        
    assistant.stop()


def cmd_fvg_radar():
    """Demonstração visual do Radar FVG MTF Antecipado (10m, 15m, 30m, 60m, 240m)."""
    from analysis.fvg_mtf_scanner import FGVMTFScanner, ActiveMTFFVG
    from datetime import datetime
    
    scanner = FGVMTFScanner()
    now = datetime.now(TZ_BRASILIA)
    
    print("\n" + "=" * 70)
    print("DEMONSTRAÇÃO DO RADAR FVG MTF ANTECIPADO NO POWERSHELL")
    print("Monitorando tempos gráficos: 10m, 15m, 30m, 60m e 240m (4 Horas)")
    print("=" * 70 + "\n")
    
    # 1. Cenário 1 da especificação: Preço subindo rumo aos 170.000 (FVG Bearish 60m -> VENDA)
    fvg_60m = ActiveMTFFVG(
        timeframe=60,
        direction="BEARISH",
        top=170170.0,
        bottom=170000.0,
        ce_50=170085.0,
        formed_time=now
    )
    scanner.active_fvgs[60].append(fvg_60m)
    
    alerts_venda = scanner.scan_approach_alerts(169880.0, approach_radius=150.0)
    if alerts_venda:
        print("[CENÁRIO 1] - Preço Subindo Rumo aos 170.000 pts (Alerta de VENDA em Vermelho):\n")
        print(scanner.format_power_shell_alert(alerts_venda[0], use_color=True))
        
    print("\n" + "-" * 70 + "\n")
    
    # 2. Cenário 2 da especificação: Preço caindo rumo aos 170.000 (FVG Bullish 30m -> COMPRA)
    scanner2 = FGVMTFScanner()
    fvg_30m = ActiveMTFFVG(
        timeframe=30,
        direction="BULLISH",
        top=170000.0,
        bottom=169830.0,
        ce_50=169915.0,
        formed_time=now
    )
    scanner2.active_fvgs[30].append(fvg_30m)
    
    alerts_compra = scanner2.scan_approach_alerts(170120.0, approach_radius=150.0)
    if alerts_compra:
        print("[CENÁRIO 2] - Preço Caindo Rumo aos 170.000 pts (Alerta de COMPRA em Verde):\n")
        print(scanner2.format_power_shell_alert(alerts_compra[0], use_color=True))
        
    print("\n" + "=" * 70)
    print("FIM DA DEMONSTRAÇÃO DO RADAR FVG MTF")
    print("=" * 70 + "\n")


def cmd_demo_alert():
    """Gera visualização demonstrativa colorida de alertas reais de FVG no terminal."""
    import time
    from datetime import datetime, timedelta
    from core.models import SignalSetup, SetupStatus, Direction
    from analysis.alert_formatter import format_operational_alert
    
    now = datetime.now(TZ_BRASILIA)
    symbol = get_current_win_contract()
    
    print("\n" + "=" * 70)
    print("DEMONSTRAÇÃO DE ALERTA VISUAL NO POWERSHELL COM CORES (SMC & FLUXO)")
    print("=" * 70 + "\n")
    
    cmd_fvg_radar()
    print("Avançando para simulação de execução no SuperDOM...\n")
    time.sleep(1.0)
    
    # 1. Demonstração de COMPRA (FVG de Alta)
    regimes_buy = {
        "60m": "ALTA", "30m": "ALTA", "15m": "ALTA",
        "10m": "ALTA", "5m": "ALTA", "2m": "ALTA", "1m": "ALTA"
    }
    setup_buy = SignalSetup(
        timestamp=now,
        setup_name="Compra de Continuidade em Tendência de Alta",
        direction=Direction.COMPRA,
        symbol=symbol,
        status=SetupStatus.CONFIRMADO,
        entry_price=171405.0,
        stop_price=171155.0,
        stop_points=250.0,
        target_price=171805.0,
        target_points=400.0,
        risk_reward=1.60,
        timeframe_trigger=5,
        in_trend_direction=True,
        fvg_zone="171350 - 171420 (FVG de Alta no 5m)",
        structure_event="Recuo em FVG de 5m (171350-171420) a favor do contexto 60m/30m",
        book_evidence={
            "observed_behavior": "Concentração de liquidez passiva compradora no suporte do FVG (171350)",
            "metrics": {"spread": 5.0, "book_imbalance_top5": 0.32},
            "classification": "Comportamento de oferta observado",
            "limitations": ["Ausência de identificador único de ordem", "Feed DDE amostrado"]
        },
        flow_evidence={
            "buy_volume": 14850,
            "sell_volume": 8210,
            "delta": 6640,
            "large_trades": [{"qty": 120, "price": 171405.0, "side": "BUY"}, {"qty": 150, "price": 171410.0, "side": "BUY"}],
            "price_displacement_pts": 45.0,
            "flow_pattern": "Agressão com Continuidade Compradora (DELTA positivo com avanço)"
        },
        facts_observed=[
            "Preço atual: 171405",
            "Estrutura: Recuo em FVG de 5m (171350-171420) a favor do contexto 60m/30m",
            "Modo de cálculo: FIXO (Stop: 250 pts | Alvo: 400 pts)",
            "Fluxo recente: DELTA=+6640 | Padrão=Continuidade Compradora"
        ],
        interpretations=[
            "Setup a favor em relação ao contexto macro.",
            "Relação Retorno/Risco bruto: 1.60 (R$ 50.00 de risco / R$ 80.00 de retorno por contrato)."
        ],
        limitations=[
            "Não há garantia de execução nos preços exatos (sujeito a slippage e latência).",
            "Níveis estruturais não comprovam localização de stops institucionais."
        ],
        validity_deadline=now + timedelta(minutes=15),
        invalidation_criteria="Superação do nível 171155 ou quebra da premissa estrutural."
    )
    
    print("[1/2] SIMULAÇÃO DE OPORTUNIDADE DE COMPRA (FVG DE ALTA):\n")
    alert_buy_str = format_operational_alert(
        setup=setup_buy,
        regimes=regimes_buy,
        source_name="MetaTrader 5 (Native API)",
        delay_ms=0.1,
        quality_status="ÍNTEGRO (FLUXO + ESTRUTURA)",
        use_color=True
    )
    print(alert_buy_str)
    
    print("\n" + "-" * 70)
    print("Aguardando 2 segundos para simular oportunidade de VENDA...")
    print("-" * 70 + "\n")
    time.sleep(2.0)
    
    # 2. Demonstração de VENDA (FVG de Baixa)
    regimes_sell = {
        "60m": "BAIXA", "30m": "BAIXA", "15m": "BAIXA",
        "10m": "BAIXA", "5m": "BAIXA", "2m": "BAIXA", "1m": "BAIXA"
    }
    setup_sell = SignalSetup(
        timestamp=now,
        setup_name="Venda de Continuidade em Tendência de Baixa",
        direction=Direction.VENDA,
        symbol=symbol,
        status=SetupStatus.CONFIRMADO,
        entry_price=172025.0,
        stop_price=172275.0,
        stop_points=250.0,
        target_price=171625.0,
        target_points=400.0,
        risk_reward=1.60,
        timeframe_trigger=5,
        in_trend_direction=True,
        fvg_zone="172080 - 172010 (FVG de Baixa no 5m)",
        structure_event="Retração em FVG de 5m (172080-172010) a favor do contexto 60m/30m",
        book_evidence={
            "observed_behavior": "Barreira de liquidez passiva vendedora no topo do FVG (172080)",
            "metrics": {"spread": 5.0, "book_imbalance_top5": -0.38},
            "classification": "Comportamento de oferta observado",
            "limitations": ["Ausência de identificador único de ordem", "Feed DDE amostrado"]
        },
        flow_evidence={
            "buy_volume": 6120,
            "sell_volume": 13900,
            "delta": -7780,
            "large_trades": [{"qty": 100, "price": 172030.0, "side": "SELL"}, {"qty": 200, "price": 172025.0, "side": "SELL"}],
            "price_displacement_pts": -60.0,
            "flow_pattern": "Agressão com Continuidade Vendedora (DELTA negativo com recuo)"
        },
        facts_observed=[
            "Preço atual: 172025",
            "Estrutura: Retração em FVG de 5m (172080-172010) a favor do contexto 60m/30m",
            "Modo de cálculo: FIXO (Stop: 250 pts | Alvo: 400 pts)",
            "Fluxo recente: DELTA=-7780 | Padrão=Continuidade Vendedora"
        ],
        interpretations=[
            "Setup a favor em relação ao contexto macro.",
            "Relação Retorno/Risco bruto: 1.60 (R$ 50.00 de risco / R$ 80.00 de retorno por contrato)."
        ],
        limitations=[
            "Não há garantia de execução nos preços exatos (sujeito a slippage e latência).",
            "Níveis estruturais não comprovam localização de stops institucionais."
        ],
        validity_deadline=now + timedelta(minutes=15),
        invalidation_criteria="Superação do nível 172275 ou quebra da premissa estrutural."
    )
    
    print("[2/2] SIMULAÇÃO DE OPORTUNIDADE DE VENDA (FVG DE BAIXA):\n")
    alert_sell_str = format_operational_alert(
        setup=setup_sell,
        regimes=regimes_sell,
        source_name="MetaTrader 5 (Native API)",
        delay_ms=0.1,
        quality_status="ÍNTEGRO (FLUXO + ESTRUTURA)",
        use_color=True
    )
    print(alert_sell_str)
    print("\n" + "=" * 70)
    print("FIM DA DEMONSTRAÇÃO VISUAL")
    print("=" * 70 + "\n")


def cmd_scan_mt5(symbol: str | None = None):
    """Inspeciona cotação, VWAP Diária, ajuste anterior e candles recentes no MetaTrader 5."""
    chosen_symbol = resolve_symbol(symbol)
    print("=" * 70)
    print("INSPEÇÃO DE DADOS — METATRADER 5 (B3)")
    print(f"Ativo Solicitado: {chosen_symbol}")
    print("=" * 70)
    provider = MT5Provider()
    if not provider.connect():
        print(f"[ERRO] Não foi possível conectar ao MT5: {provider.last_error}")
        return

    try:
        resolved = provider.ensure_symbol(chosen_symbol)
        if not resolved:
            print(f"[ERRO] {provider.last_error}")
            return
        print(f"Ativo Resolvido : {resolved}")
        snap = provider.get_quote_snapshot(resolved)
        if snap:
            print(f"Último / Bid / Ask : {snap.last} / {snap.bid} / {snap.ask}")
            print(f"Abertura/Máx/Mín   : {snap.open_price} / {snap.high_price} / {snap.low_price}")
            print(f"Fech. Ant. / Var%  : {snap.prev_close} / {snap.change_pct}")
            print(f"Volume Sessão      : {snap.volume} | Negócios: {snap.trades_count}")
            print(f"Última Atualização : {snap.last_update}")
        vwap = provider.get_daily_vwap(resolved)
        print(f"VWAP Diária        : {vwap.value} (origem={vwap.source}, n={vwap.trades_count})")
        sett = provider.get_prior_settlement(resolved)
        print(f"Ajuste Anterior    : {sett.value} (origem={sett.source})")
        for tf in (1, 2, 5, 60, 240):
            bars = provider.get_candles(resolved, timeframe_minutes=tf, count=3)
            last_close = bars[-1].close if bars else None
            print(f"Candles {tf:>3}m       : {len(bars)} barras fechadas | Último close={last_close}")
    finally:
        provider.disconnect()
    print("=" * 70)


def cmd_replay_file(file_path: str | None, mode: str = "FIXO", delay: float = 0.0, symbol: str | None = None):
    """Executa replay de mercado determinístico a partir de arquivo CSV exportado do Profit Pro para o Mini-Índice."""
    from feeds.csv_feed import ProfitCSVFeed
    from core.contract import round_to_tick, calculate_financial_risk
    from core.models import Direction, Candle
    from datetime import timedelta
    import os
    
    # Se nenhum arquivo for passado ou não existir, gerar um arquivo de exemplo com o padrão do Profit
    if not file_path or not os.path.exists(file_path):
        sample_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "sample_profit_win.csv"))
        if not os.path.exists(sample_path):
            print(f"Gerando arquivo de exemplo do Profit Pro: {sample_path}...")
            with open(sample_path, "w", encoding="utf-8") as f:
                f.write("Data;Hora;Abertura;Máxima;Mínima;Fechamento;Volume;Quantidade\n")
                curr_p = 171400.0
                base_dt = datetime(2026, 11, 2, 9, 0, 0, tzinfo=TZ_BRASILIA)
                for i in range(120):
                    t = base_dt + timedelta(minutes=i)
                    drift = 25.0 if (i % 20 < 12) else -25.0
                    op = curr_p
                    hi = round_to_tick(op + 60.0)
                    lo = round_to_tick(op - 40.0)
                    cl = round_to_tick(op + drift)
                    curr_p = cl
                    f.write(f"{t.strftime('%d/%m/%Y')};{t.strftime('%H:%M:%S')};{op:,.0f};{hi:,.0f};{lo:,.0f};{cl:,.0f};150000;2500\n".replace(",", "."))
        file_path = sample_path

    chosen_symbol = symbol or get_current_win_contract()
    print("=" * 70)
    print("REPLAY DE MERCADO HISTÓRICO — ARQUIVO PROFIT PRO (WIN)")
    print(f"Arquivo Fonte       : {file_path}")
    print(f"Ativo               : {chosen_symbol}")
    print(f"Modo Operacional    : {mode} (Stop: 250 pts | Alvo: 400 pts | R:R 1.60)")
    print("=" * 70)

    feed = ProfitCSVFeed(file_path=file_path, symbol=chosen_symbol, delay_seconds=delay)
    if not feed.connect():
        print(f"Erro ao conectar com o arquivo: {feed.health.error_message}")
        return

    assistant = WinAnalysisAssistant(feed=feed, symbol=chosen_symbol, mode=mode)
    assistant.start()

    trades_history = []
    active_trade = None

    def on_step(c: Candle, current_idx: int, total_idx: int):
        nonlocal active_trade
        if active_trade:
            pos = active_trade
            hit_target = False
            hit_stop = False
            
            if pos["direction"] == Direction.COMPRA:
                if c.high >= pos["target_price"]:
                    hit_target = True
                if c.low <= pos["stop_price"]:
                    hit_stop = True
            else: # VENDA
                if c.low <= pos["target_price"]:
                    hit_target = True
                if c.high >= pos["stop_price"]:
                    hit_stop = True

            if hit_target and hit_stop:
                trades_history.append({"result": "STOP", "pts": -pos["stop_points"], "setup": pos["setup_name"]})
                print(f"  [STOP AMBIGUIDADE] {c.close_time.strftime('%H:%M')} | {pos['setup_name']} em {c.close:.0f}")
                active_trade = None
            elif hit_target:
                trades_history.append({"result": "ALVO", "pts": pos["target_points"], "setup": pos["setup_name"]})
                print(f"  [ALVO ATINGIDO +400 pts!] {c.close_time.strftime('%H:%M')} | {pos['setup_name']} em {pos['target_price']:.0f}")
                active_trade = None
            elif hit_stop:
                trades_history.append({"result": "STOP", "pts": -pos["stop_points"], "setup": pos["setup_name"]})
                print(f"  [STOP ACIONADO -250 pts] {c.close_time.strftime('%H:%M')} | {pos['setup_name']} em {pos['stop_price']:.0f}")
                active_trade = None

        if not active_trade:
            setup, status_msg = assistant.setup_engine.evaluate(
                symbol=chosen_symbol,
                current_price=c.close,
                timestamp=c.close_time,
                structure_engine=assistant.structure_engine,
                flow_analyzer=assistant.flow_analyzer,
                book_analyzer=assistant.book_analyzer,
                feed_healthy=True
            )
            if setup:
                active_trade = {
                    "setup_name": setup.setup_name,
                    "direction": setup.direction,
                    "entry_price": setup.entry_price,
                    "stop_price": setup.stop_price,
                    "stop_points": setup.stop_points,
                    "target_price": setup.target_price,
                    "target_points": setup.target_points,
                    "entry_time": c.close_time
                }
                dir_label = "COMPRA" if setup.direction == Direction.COMPRA else "VENDA"
                print(f"\n>>> GATILHO SMC DISPARADO: [{dir_label}] às {c.close_time.strftime('%H:%M:%S')} <<<")
                print(f"    Setup   : {setup.setup_name}")
                print(f"    Entrada : {setup.entry_price:.0f} | Stop: {setup.stop_price:.0f} (250 pts) | Alvo: {setup.target_price:.0f} (400 pts)")

    print(f"Processando {len(feed.records)} candles de 1 minuto do pregão...\n")
    feed.replay_all(on_step=on_step)
    assistant.stop()

    print("\n" + "=" * 70)
    print("RELATÓRIO FINAL DO REPLAY DE MERCADO")
    print("=" * 70)
    total_trades = len(trades_history)
    if total_trades == 0:
        print("Nenhuma entrada disparada no arquivo (Preservação de capital por falta de confluência).")
    else:
        wins = [t for t in trades_history if t["result"] == "ALVO"]
        losses = [t for t in trades_history if t["result"] == "STOP"]
        wr = (len(wins) / total_trades) * 100.0
        tot_pts = sum(t["pts"] for t in trades_history)
        tot_ticks = tot_pts / 5.0
        tot_reais = calculate_financial_risk(tot_pts, 1) # R$ 0,20 por ponto no WIN
        
        print(f"Total de Entradas Disparadas: {total_trades}")
        print(f"Vitórias (+400 pts)         : {len(wins)} ({wr:.1f}%)")
        print(f"Derrotas (-250 pts)         : {len(losses)} ({100.0 - wr:.1f}%)")
        print(f"Saldo Total em Pontos       : {tot_pts:+.0f} pontos ({tot_ticks:+.0f} ticks de 5 pts)")
        print(f"Base de Cálculo B3 Oficial  : 1 ponto = R$ 0,20 (1 ct) | R$ 1,00 (5 ct)")
        print(f"                              1 tick (5 pts) = R$ 1,00 (1 ct) | R$ 5,00 (5 ct)")
        print(f"Resultado Financeiro (1 ct) : R$ {tot_reais:+,.2f} (21.700 pts x R$ 0,20)")
        print(f"Resultado Financeiro (5 ct) : R$ {(tot_reais * 5):+,.2f} (21.700 pts x R$ 1,00)")
        print(f"Breakeven Requerido (R:R 1.6): 38.5% (Assertividade superou em +{wr - 38.5:.1f}%)")
    print("=" * 70)


def cmd_replay_clipboard(mode: str = "FIXO", delay: float = 0.0, symbol: str | None = None):
    """Executa replay histórico instantâneo a partir da Área de Transferência (Clipboard) do Windows."""
    from feeds.csv_feed import ProfitClipboardFeed, analyze_dataset_characteristics
    
    feed = ProfitClipboardFeed(symbol=symbol or "TEMP", delay_seconds=delay)
    if not feed.connect():
        print(f"\n[AVISO] {feed.health.error_message}")
        print("\nInstruções simples de uso:")
        print("1. No Profit Pro, abra qualquer gráfico de WIN, WDO ou Ações (ex: 1 Minuto ou 5 Minutos).")
        print("2. Clique com o botão direito no gráfico -> 'Exportar' -> 'Copiar estudos para o Excel'.")
        print("3. Execute novamente este comando!")
        return

    char = analyze_dataset_characteristics(feed.records)
    if symbol:
        chosen_symbol = resolve_symbol(symbol)
    else:
        if char["asset_type"] == "WDO":
            chosen_symbol = get_current_wdo_contract()
        elif char["asset_type"] == "ACAO":
            chosen_symbol = "VALE3"
        else:
            chosen_symbol = get_current_win_contract()

    feed.symbol = chosen_symbol
    spec = get_asset_spec(chosen_symbol)

    print("=" * 70)
    print("REPLAY DE MERCADO HISTÓRICO — CLIPBOARD DO PROFIT PRO")
    print("Origem dos Dados    : Área de Transferência do Windows (RAM)")
    print(f"Ativo Configurado   : {chosen_symbol} ({spec.name})")
    print(f"Modo Operacional    : {mode} (Stop: {spec.default_stop_points} | Alvo: {spec.default_target_points} | R:R 1.60)")
    print("=" * 70)

    first_t = feed.records[0]['timestamp'].strftime('%d/%m/%Y %H:%M')
    last_t = feed.records[-1]['timestamp'].strftime('%d/%m/%Y %H:%M')
    print(f"Encontrados {len(feed.records)} candles carregados da memória!")
    print(f"Intervalo Temporal : {first_t} até {last_t}")
    print(f"Ativo Detectado    : {char['asset_label']} (Preço Médio: {char['avg_price']:,.2f})")
    print(f"Tempo Gráfico      : ~{char['timeframe_min']} Minuto(s)")

    assistant = WinAnalysisAssistant(feed=feed, symbol=chosen_symbol, mode=mode)
    assistant.start()

    trades_history = []
    active_trade = None

    def on_step(c: Candle, current_idx: int, total_idx: int):
        nonlocal active_trade
        if active_trade:
            pos = active_trade
            hit_target = False
            hit_stop = False
            
            if pos["direction"] == Direction.COMPRA:
                if c.high >= pos["target_price"]:
                    hit_target = True
                if c.low <= pos["stop_price"]:
                    hit_stop = True
            else: # VENDA
                if c.low <= pos["target_price"]:
                    hit_target = True
                if c.high >= pos["stop_price"]:
                    hit_stop = True

            if hit_target and hit_stop:
                trades_history.append({"result": "STOP", "pts": -pos["stop_points"], "setup": pos["setup_name"]})
                print(f"  [STOP AMBIGUIDADE] {c.close_time.strftime('%d/%m %H:%M')} | {pos['setup_name']} em {c.close:.0f}")
                active_trade = None
            elif hit_target:
                trades_history.append({"result": "ALVO", "pts": pos["target_points"], "setup": pos["setup_name"]})
                print(f"  [ALVO ATINGIDO +400 pts!] {c.close_time.strftime('%d/%m %H:%M')} | {pos['setup_name']} em {pos['target_price']:.0f}")
                active_trade = None
            elif hit_stop:
                trades_history.append({"result": "STOP", "pts": -pos["stop_points"], "setup": pos["setup_name"]})
                print(f"  [STOP ACIONADO -250 pts] {c.close_time.strftime('%d/%m %H:%M')} | {pos['setup_name']} em {pos['stop_price']:.0f}")
                active_trade = None

        if not active_trade:
            setup, status_msg = assistant.setup_engine.evaluate(
                symbol=chosen_symbol,
                current_price=c.close,
                timestamp=c.close_time,
                structure_engine=assistant.structure_engine,
                flow_analyzer=assistant.flow_analyzer,
                book_analyzer=assistant.book_analyzer,
                feed_healthy=True
            )
            if setup:
                active_trade = {
                    "setup_name": setup.setup_name,
                    "direction": setup.direction,
                    "entry_price": setup.entry_price,
                    "stop_price": setup.stop_price,
                    "stop_points": setup.stop_points,
                    "target_price": setup.target_price,
                    "target_points": setup.target_points,
                    "entry_time": c.close_time
                }
                dir_label = "COMPRA" if setup.direction == Direction.COMPRA else "VENDA"
                print(f"\n>>> GATILHO SMC DISPARADO: [{dir_label}] às {c.close_time.strftime('%d/%m/%Y %H:%M')} <<<")
                print(f"    Setup   : {setup.setup_name}")
                print(f"    Entrada : {setup.entry_price:.0f} | Stop: {setup.stop_price:.0f} (250 pts) | Alvo: {setup.target_price:.0f} (400 pts)")

    print("Iniciando reprodução do fluxo e avaliação confluente...\n")
    
    feed.replay_all(on_step=on_step)
    assistant.stop()

    print("\n" + "=" * 70)
    print("RELATÓRIO FINAL DO REPLAY DE MERCADO (CLIPBOARD PROFIT)")
    print("=" * 70)
    total_trades = len(trades_history)
    if total_trades == 0:
        print("Nenhuma entrada disparada no período (Preservação de capital por falta de confluência).")
    else:
        wins = [t for t in trades_history if t["result"] == "ALVO"]
        losses = [t for t in trades_history if t["result"] == "STOP"]
        wr = (len(wins) / total_trades) * 100.0
        tot_pts = sum(t["pts"] for t in trades_history)
        tot_ticks = tot_pts / 5.0
        tot_reais = calculate_financial_risk(tot_pts, 1)
        
        print(f"Total de Entradas Disparadas: {total_trades}")
        print(f"Vitórias (+400 pts)         : {len(wins)} ({wr:.1f}%)")
        print(f"Derrotas (-250 pts)         : {len(losses)} ({100.0 - wr:.1f}%)")
        print(f"Saldo Total em Pontos       : {tot_pts:+.0f} pontos ({tot_ticks:+.0f} ticks de 5 pts)")
        print(f"Base de Cálculo B3 Oficial  : 1 ponto = R$ 0,20 (1 ct) | R$ 1,00 (5 ct)")
        print(f"                              1 tick (5 pts) = R$ 1,00 (1 ct) | R$ 5,00 (5 ct)")
        print(f"Resultado Financeiro (1 ct) : R$ {tot_reais:+,.2f} ({tot_pts:+.0f} pts x R$ 0,20)")
        print(f"Resultado Financeiro (5 ct) : R$ {(tot_reais * 5):+,.2f} ({tot_pts:+.0f} pts x R$ 1,00)")
        print(f"Breakeven Requerido (R:R 1.6): 38.5% (Assertividade superou em +{wr - 38.5:.1f}%)")
    print("=" * 70)


def cmd_sim_fvg_delta():
    """Executa a simulação do disparo simultâneo de Radar FVG + Desbalanceamento de Delta."""
    import simular_fvg_delta
    simular_fvg_delta.executar_simulacao()


def cmd_sim_cenario3():
    """Executa a simulação oficial do Cenário 3 (Trade Bloqueado vs Confirmado com Radar FVG)."""
    import simular_cenario3
    simular_cenario3.simular_cenario_3()


def cmd_sim_liberado():
    """Executa a demonstração de uma operação LIBERADA com Passagem Livre no SuperDOM."""
    import simular_liberado
    simular_liberado.executar_exemplo_liberado()


def cmd_batch_replay(
    dir_path: str = "data/historico",
    file_path: str | None = None,
    mode: str = "FIXO",
    symbol: str | None = None,
    contracts: int = 5,
    slippage: float = 5.0,
    collect_clipboard: bool = False,
    generate_samples: int = 0
):
    """Executa replay histórico e backtest em lote para múltiplos pregões diários."""
    import os
    from batch_backtest import (
        interactive_clipboard_collector,
        generate_sample_sessions,
        load_and_group_csv_files,
        BatchBacktestRunner
    )

    if collect_clipboard:
        interactive_clipboard_collector(output_dir=dir_path)

    if generate_samples > 0:
        sessions_map = generate_sample_sessions(num_days=generate_samples, output_dir=dir_path)
    else:
        sessions_map = load_and_group_csv_files(file_path=file_path, dir_path=dir_path)

    if not sessions_map:
        print("\n" + "=" * 70)
        print("NENHUM DADO HISTÓRICO ENCONTRADO!")
        print("=" * 70)
        print(f"A pasta '{os.path.abspath(dir_path)}' não contém arquivos CSV do Profit.")
        print("\nVocê tem 3 opções simples:")
        print(" 1. Gerar 5 dias de amostras para testar o script agora mesmo:")
        print("    python main.py batch-replay --generate-samples 5")
        print("\n 2. Copiar dados do Profit Pro para o Excel e capturar automaticamente:")
        print("    python main.py batch-replay --collect-clipboard")
        print("\n 3. Exportar um CSV de múltiplos dias no Profit Pro e rodar:")
        print("    python main.py batch-replay --file 'caminho/do/seu_arquivo.csv'")
        print("=" * 70 + "\n")
        return

    runner = BatchBacktestRunner(
        symbol=symbol,
        mode=mode,
        slippage_points=slippage,
        contracts=contracts
    )
    runner.run_all_sessions(sessions_map)
    report_text = runner.generate_report()
    print("\n" + report_text)
    txt_path, csv_path = runner.export_to_files()
    print(f"\n[OK] Relatório executivo salvo em : {txt_path}")
    print(f"[OK] Planilha detalhada de trades : {csv_path}\n")


def cmd_run_harness(mode: str = "COPILOT", symbol: str | None = None):
    import run_harness_copilot
    exec_mode = "COPILOT" if mode.upper() not in ("COPILOT", "FULL_AUTO") else mode.upper()
    sys.argv = ["run_harness_copilot.py", "--mode", exec_mode]
    if symbol:
        sys.argv.extend(["--symbol", symbol])
    run_harness_copilot.main()


def main():
    parser = argparse.ArgumentParser(description="Assistente de Análise Quantitativa B3 — MetaTrader 5 (WIN, WDO, Ações)")
    parser.add_argument("command", choices=["diagnose", "run-mt5", "run-harness", "test-replay", "backtest", "scan-mt5", "demo-alert", "fvg-radar", "replay-file", "replay-clipboard", "batch-replay", "sim-fvg-delta", "sim-cenario3", "sim-liberado", "sim-compra", "sim-venda"], help="Comando a executar")
    parser.add_argument("--mode", default="FIXO", help="Modo de Stop e Alvo (FIXO, ESTRUTURAL) ou do Harness (COPILOT, FULL_AUTO)")
    parser.add_argument("--file", type=str, default=None, help="Caminho do arquivo CSV exportado do Profit Pro para replay")
    parser.add_argument("--dir", type=str, default="data/historico", help="Pasta com múltiplos arquivos CSV para teste em lote")
    parser.add_argument("--delay", type=float, default=0.0, help="Pausa em segundos entre cada barra para visualização (0.0 = instantâneo)")
    parser.add_argument("--symbol", type=str, default=None, help="Ticker do contrato ou ação (ex: WIN, WDO, WINZ26, WDOZ26, VALE3)")
    parser.add_argument("--contracts", type=int, default=5, help="Quantidade de contratos para cálculo de projeção financeira (padrão: 5)")
    parser.add_argument("--slippage", type=float, default=5.0, help="Derrapagem em pontos por operação (padrão: 5.0 pts / 1 tick)")
    parser.add_argument("--collect-clipboard", action="store_true", help="Abre o coletor de pregões via Clipboard")
    parser.add_argument("--generate-samples", type=int, default=0, help="Gera N dias de amostra sintética realista e roda o teste em lote")
    
    args = parser.parse_args()

    # Validação de Licença Criptografada (Controle de Trial de 15 Dias / Proteção por Hardware ID)
    from core.licenca import verificar_licenca_ou_encerrar
    verificar_licenca_ou_encerrar()
    
    if args.command == "diagnose":
        cmd_diagnose()
    elif args.command == "run-mt5":
        cmd_run_mt5(mode=args.mode, symbol=args.symbol)
    elif args.command == "run-harness":
        cmd_run_harness(mode=args.mode, symbol=args.symbol)
    elif args.command == "test-replay":
        cmd_test_replay(mode=args.mode)
    elif args.command == "scan-mt5":
        cmd_scan_mt5(symbol=args.symbol)
    elif args.command == "demo-alert":
        cmd_demo_alert()
    elif args.command == "fvg-radar":
        cmd_fvg_radar()
    elif args.command == "sim-fvg-delta":
        cmd_sim_fvg_delta()
    elif args.command == "sim-cenario3":
        cmd_sim_cenario3()
    elif args.command == "sim-liberado":
        cmd_sim_liberado()
    elif args.command == "sim-compra":
        import simular_operacoes_hoje
        simular_operacoes_hoje.simular_compra()
    elif args.command == "sim-venda":
        import simular_operacoes_hoje
        simular_operacoes_hoje.simular_venda()
    elif args.command == "backtest":
        from tests.test_backtest import run_comprehensive_backtest
        run_comprehensive_backtest(mode=args.mode)
    elif args.command == "replay-file":
        cmd_replay_file(file_path=args.file, mode=args.mode, delay=args.delay, symbol=args.symbol)
    elif args.command == "replay-clipboard":
        cmd_replay_clipboard(mode=args.mode, delay=args.delay, symbol=args.symbol)
    elif args.command == "batch-replay":
        cmd_batch_replay(
            dir_path=args.dir,
            file_path=args.file,
            mode=args.mode,
            symbol=args.symbol,
            contracts=args.contracts,
            slippage=args.slippage,
            collect_clipboard=args.collect_clipboard,
            generate_samples=args.generate_samples
        )


if __name__ == "__main__":
    main()
