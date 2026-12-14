# Backtest Histórico Real via MetaTrader 5 — Novembro/2026 (`WINZ26`)

- **Gerado em:** `2026-12-10 22:16:45`
- **Servidor MT5:** `BancoBTGPactual-PRD`
- **Ativo principal:** `WINZ26` (Mini-Índice B3, `R$ 0,20/pt/contrato` → `R$ 1,00/pt` em 5 contratos, bruto antes de emolumentos)
- **Período:** `2026-11-03` a `2026-11-30` (**19 pregões reais**)
- **Feriados excluídos:** `2026-11-02` (Finados), `2026-11-20` (Consciência Negra) + finais de semana
- **Total de ticks reais processados (`COPY_TICKS_TRADE`):** **121,495,848**
- **Cross-market `M1` real:** `WDOZ26`, `WSPZ26`, `DI1F29`, `DI1F31`, `PETR4`, `VALE3`, `ITUB4`
- **Referência (Baseline do usuário):** Assertividade `53,85%` | R:R `1,60` (Stop `250` / Alvo `400`) | Expectativa `+100,0 pts/trade`

## Premissas Metodológicas & Transparência
1. **Zero dado sintético e zero look-ahead bias:** candles `1m` foram agregados diretamente dos ticks reais `COPY_TICKS_TRADE` (com `buy_volume`, `sell_volume`, `delta` e `VWAP` acumulada exata). O `SetupEngine` usou warm-up causal rolante dos 2 pregões anteriores (~1.150 barras `M1`, espelhando o arranque diário ao vivo), e o Dealing Range / zonas `H1` de cada pregão usaram **exclusivamente** barras `H1` fechadas antes das `09:00 BRT` do respectivo dia.
2. **Execução tick-a-tick exata:** preenchimentos limitados (`ce_50`), spread real `Bid`/`Ask` (L1), alvo e stop foram verificados na trajetória comprimida sem perda de toda alteração de `(last, bid, ask)` em milissegundos.
3. **Gestão de posição:** máximo de **1 posição aberta por vez** por variante; encerramento intraday compulsório às `17:55:00 BRT` (`EOD`).
4. **Horário EUA:** Wall Street abriu às `11:30 BRT` durante todo novembro/2026 (blackout NY nas variantes filtradas: `11:28–11:35 BRT`).
5. **Diferenças do MT5 histórico vs Profit DLL paga:** sem `buy_agent`/`sell_agent` (corretoras), sem Book L2 histórico (usado L1 `Bid`/`Ask` real sincronizado no tick) e sem tags Profit-only de pré-leilão (`PRT`/`QTE`/`FLEI`) ou `TTradeType.RLP` explícito.

## 1. Resumo Consolidado — Todas as Estratégias

| Variante | Descrição | Sinais | Trades | Gain | Loss | EOD | Win Rate | WR (G/L) | Payoff | Expect. (pts) | Total (pts) | R$ (5 ct) | PF | DD Máx (pts) | Dias (+/-) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `S1a_SG_Puro_1m` | ScalperGlaucio puro (tend. VWAP/abe), ordem no ce_50 válida 1 min (toque) | 1392 | 415 | 254 | 158 | 3 | **61.45%** | 61.65% | 0.67 | **+4.1** | **+1695** | R$ +1,695 | 1.07 | 1900 | 13/6 |
| `S1b_SG_Puro_15m` | ScalperGlaucio puro (tend. VWAP/abe), ordem no ce_50 válida 15 min (toque) | 1392 | 652 | 438 | 212 | 2 | **67.18%** | 67.38% | 0.67 | **+18.4** | **+11985** | R$ +11,985 | 1.38 | 1550 | 15/2 |
| `S1c_SG_DQF_L1` | S1b + DataQualityFilter MT5 L1 (spread<=10, vol>=100, ATR 10..450) | 1382 | 649 | 436 | 211 | 2 | **67.18%** | 67.39% | 0.67 | **+18.4** | **+11935** | R$ +11,935 | 1.38 | 1550 | 16/2 |
| `S1d_SG_DQF_Delta` | S1c + VWAP tick real + Delta 1m alinhado à direção | 996 | 501 | 327 | 173 | 1 | **65.27%** | 65.40% | 0.67 | **+13.4** | **+6735** | R$ +6,735 | 1.26 | 1800 | 15/3 |
| `S1e_SG_Completo` | S1c + Orquestrador Cross-Market + janela 10:00-17:00 (sem 11:28-11:35) | 730 | 359 | 249 | 110 | 0 | **69.36%** | 69.36% | 0.67 | **+23.4** | **+8400** | R$ +8,400 | 1.51 | 1400 | 14/5 |
| `S1f_SG_TradeThrough` | S1e com fill trade-through estrito (ask<=ce_50 / bid>=ce_50) | 730 | 339 | 222 | 117 | 0 | **65.49%** | 65.49% | 0.65 | **+12.5** | **+4235** | R$ +4,235 | 1.24 | 2045 | 14/5 |
| `S1g_SG_SemTend_15m` | ScalperGlaucio filter_trend=False, ordem válida 15 min (toque) | 2290 | 826 | 547 | 277 | 2 | **66.22%** | 66.38% | 0.67 | **+15.8** | **+13085** | R$ +13,085 | 1.31 | 1525 | 15/4 |
| `S2a_SMC_Base_Last` | SetupEngine FIXO (flow>=20 + book L1), 09:05-17:30, Last 0 slip | 9090 | 642 | 243 | 386 | 13 | **39.10%** | 38.63% | 1.58 | **+1.8** | **+1130** | R$ +1,130 | 1.01 | 6540 | 10/9 |
| `S2b_SMC_SP500_Last` | S2a + SP500MacroFilter (WSPZ26 M1 real), Last 0 slip | 5896 | 574 | 215 | 351 | 8 | **38.50%** | 37.99% | 1.57 | **-2.4** | **-1360** | R$ -1,360 | 0.98 | 7525 | 8/11 |
| `S2c_SMC_SP500_L1` | S2b com spread L1 real (Bid/Ask) | 5896 | 562 | 203 | 348 | 11 | **37.54%** | 36.84% | 1.54 | **-11.7** | **-6590** | R$ -6,590 | 0.93 | 8820 | 9/10 |
| `S2d_SMC_SP500_L1_5pt` | S2b com spread L1 real + 5 pts slippage | 5896 | 562 | 203 | 348 | 11 | **37.54%** | 36.84% | 1.49 | **-16.7** | **-9400** | R$ -9,400 | 0.90 | 10920 | 7/12 |
| `S2e_SMC_Avancado_L1` | enable_smc_filters=True + WSPZ26 real, spread L1 real | 3116 | 357 | 123 | 229 | 5 | **35.57%** | 34.94% | 1.53 | **-25.1** | **-8965** | R$ -8,965 | 0.85 | 10495 | 5/14 |
| `S2f_SMC_Full_MT5_L1` | S2b + Orquestrador Cross-Market + VWAP + 10-17h (sem NY) + spread<=10 | 2333 | 241 | 98 | 139 | 4 | **42.32%** | 41.35% | 1.52 | **+17.1** | **+4115** | R$ +4,115 | 1.12 | 3860 | 10/8 |
| `S2g_SMC_Full_CB2_L1` | S2f + Circuit Breaker máx. 2 stops/dia | 416 | 71 | 35 | 36 | 0 | **49.30%** | 49.30% | 1.56 | **+67.0** | **+4755** | R$ +4,755 | 1.51 | 1295 | 8/10 |
| `S3a_Harness_NoAbs_Last` | Zonas H1 causais + P/D 50% (sem absorção, BOTH, 09:05-17:30, Last) | 62 | 48 | 22 | 25 | 1 | **45.83%** | 46.81% | 1.62 | **+50.0** | **+2400** | R$ +2,400 | 1.38 | 1850 | 7/6 |
| `S3b_Harness_Abs100_Last` | S3a + Anti-HFT>=20 + Absorção real>=100 cts (BOTH, Last) | 62 | 48 | 22 | 25 | 1 | **45.83%** | 46.81% | 1.62 | **+50.0** | **+2400** | R$ +2,400 | 1.38 | 1850 | 7/6 |
| `S3c_Harness_Orch_CB2_Last` | S3b + Orquestrador Cross-Market + CB 2 stops/dia (Last) | 24 | 18 | 7 | 10 | 1 | **38.89%** | 41.18% | 1.67 | **+9.4** | **+170** | R$ +170 | 1.06 | 980 | 4/3 |
| `S3d_Harness_Orch_CB2_L1` | S3c com spread L1 real (Bid/Ask) | 21 | 15 | 4 | 11 | 0 | **26.67%** | 26.67% | 1.57 | **-80.3** | **-1205** | R$ -1,205 | 0.57 | 1645 | 1/6 |
| `S3e_Harness_Orch_CB2_L1_5pt` | S3c com spread L1 real + 5 pts slippage | 21 | 15 | 4 | 11 | 0 | **26.67%** | 26.67% | 1.52 | **-85.3** | **-1280** | R$ -1,280 | 0.55 | 1690 | 1/6 |
| `S3f_Harness_Prime_L1` | S3c + janela 10:00-17:00 (sem 11:28-11:35) + spread<=10 (L1) | 16 | 12 | 3 | 9 | 0 | **25.00%** | 25.00% | 1.58 | **-90.4** | **-1085** | R$ -1,085 | 0.53 | 1085 | 2/5 |
| `S3g_Harness_Prime_VWAP_L1` | S3f + alinhamento à VWAP tick real | 12 | 9 | 3 | 6 | 0 | **33.33%** | 33.33% | 1.57 | **-36.7** | **-330** | R$ -330 | 0.78 | 1030 | 2/3 |
| `S4a_OpenDrive_Last` | Abertura B3 09:00-09:15 (ticks/VWAP/zonas H1 causais, sem tags PRT/QTE), Last | 16 | 15 | 6 | 9 | 0 | **40.00%** | 40.00% | 1.60 | **+10.0** | **+150** | R$ +150 | 1.07 | 1450 | 6/9 |
| `S4b_OpenDrive_L1` | S4a com spread L1 real (Bid/Ask) | 16 | 15 | 5 | 10 | 0 | **33.33%** | 33.33% | 1.56 | **-37.3** | **-560** | R$ -560 | 0.78 | 2160 | 5/10 |

## 2. Breakdown por Setup — `SetupEngine` (`S2c_SMC_SP500_L1`, Spread L1 Real)

| Variante | Descrição | Sinais | Trades | Gain | Loss | EOD | Win Rate | WR (G/L) | Payoff | Expect. (pts) | Total (pts) | R$ (5 ct) | PF | DD Máx (pts) | Dias (+/-) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `Venda de Continuidade em Tendência de Baixa` | Venda de Continuidade em Tendência de Baixa | 101 | 101 | 34 | 64 | 3 | **35.64%** | 34.69% | 1.53 | **-25.2** | **-2545** | R$ -2,545 | 0.84 | 4680 | 9/9 |
| `Operação Longa após Sweep em 60m` | Operação Longa após Sweep em 60m | 60 | 60 | 20 | 40 | 0 | **33.33%** | 33.33% | 1.57 | **-36.4** | **-2185** | R$ -2,185 | 0.79 | 4725 | 2/7 |
| `Compra de Continuidade em Tendência de Alta` | Compra de Continuidade em Tendência de Alta | 45 | 45 | 19 | 23 | 3 | **46.67%** | 45.24% | 1.55 | **+47.1** | **+2120** | R$ +2,120 | 1.35 | 1640 | 9/7 |
| `Operação Longa após Sweep em 30m` | Operação Longa após Sweep em 30m | 38 | 38 | 16 | 22 | 0 | **42.11%** | 42.11% | 1.54 | **+18.0** | **+685** | R$ +685 | 1.12 | 1275 | 4/4 |
| `Operação Longa após Sweep em 15m` | Operação Longa após Sweep em 15m | 36 | 36 | 11 | 25 | 0 | **30.56%** | 30.56% | 1.56 | **-55.8** | **-2010** | R$ -2,010 | 0.69 | 2570 | 4/8 |
| `Venda de Rompimento Estrutural (BOS 2m / Breakdown com Continuidade)` | Venda de Rompimento Estrutural (BOS 2m / Breakdown com Continuidade) | 25 | 25 | 13 | 12 | 0 | **52.00%** | 52.00% | 1.52 | **+81.8** | **+2045** | R$ +2,045 | 1.65 | 835 | 5/3 |
| `Compra de Rompimento Estrutural (BOS 2m / Breakout com Continuidade)` | Compra de Rompimento Estrutural (BOS 2m / Breakout com Continuidade) | 17 | 17 | 9 | 8 | 0 | **52.94%** | 52.94% | 1.56 | **+91.2** | **+1550** | R$ +1,550 | 1.76 | 775 | 5/3 |
| `Compra de Continuidade da Abertura (Opening Drive 5m)` | Compra de Continuidade da Abertura (Opening Drive 5m) | 15 | 15 | 11 | 4 | 0 | **73.33%** | 73.33% | 1.57 | **+225.3** | **+3380** | R$ +3,380 | 4.31 | 510 | 3/1 |
| `Venda por Defesa Institucional no Topo (Tape Reading + Desbalanceamento 1m)` | Venda por Defesa Institucional no Topo (Tape Reading + Desbalanceamento 1m) | 13 | 13 | 3 | 10 | 0 | **23.08%** | 23.08% | 1.58 | **-102.3** | **-1330** | R$ -1,330 | 0.47 | 1630 | 3/8 |
| `Compra após Falso Rompimento da Mínima (Sweep 2m)` | Compra após Falso Rompimento da Mínima (Sweep 2m) | 13 | 13 | 5 | 7 | 1 | **46.15%** | 41.67% | 1.42 | **+29.2** | **+380** | R$ +380 | 1.21 | 850 | 4/3 |
| `Compra após Falso Rompimento da Mínima (Sweep 5m)` | Compra após Falso Rompimento da Mínima (Sweep 5m) | 13 | 13 | 6 | 7 | 0 | **46.15%** | 46.15% | 1.60 | **+49.6** | **+645** | R$ +645 | 1.37 | 1005 | 3/3 |
| `Venda após Falso Rompimento da Máxima (Sweep 5m)` | Venda após Falso Rompimento da Máxima (Sweep 5m) | 12 | 12 | 5 | 7 | 0 | **41.67%** | 41.67% | 1.54 | **+15.4** | **+185** | R$ +185 | 1.10 | 655 | 2/4 |
| `Venda de Continuidade da Abertura (Opening Drive 5m)` | Venda de Continuidade da Abertura (Opening Drive 5m) | 12 | 12 | 3 | 9 | 0 | **25.00%** | 25.00% | 1.59 | **-88.8** | **-1065** | R$ -1,065 | 0.53 | 1765 | 2/3 |
| `Compra com Reversão Confirmada (CHoCH 15m)` | Compra com Reversão Confirmada (CHoCH 15m) | 12 | 12 | 4 | 8 | 0 | **33.33%** | 33.33% | 1.57 | **-36.7** | **-440** | R$ -440 | 0.78 | 760 | 1/4 |
| `Venda após Falso Rompimento da Máxima (Sweep 2m)` | Venda após Falso Rompimento da Máxima (Sweep 2m) | 10 | 10 | 5 | 5 | 0 | **50.00%** | 50.00% | 1.57 | **+72.5** | **+725** | R$ +725 | 1.57 | 520 | 4/3 |
| `Compra por Defesa Institucional no Fundo (Tape Reading + Desbalanceamento 1m)` | Compra por Defesa Institucional no Fundo (Tape Reading + Desbalanceamento 1m) | 10 | 10 | 4 | 5 | 1 | **50.00%** | 44.44% | 1.38 | **+48.5** | **+485** | R$ +485 | 1.38 | 515 | 3/4 |
| `Compra com Reversão Confirmada (CHoCH 5m)` | Compra com Reversão Confirmada (CHoCH 5m) | 10 | 10 | 3 | 7 | 0 | **30.00%** | 30.00% | 1.60 | **-55.0** | **-550** | R$ -550 | 0.69 | 750 | 2/2 |
| `Venda com Reversão Confirmada (CHoCH 1m)` | Venda com Reversão Confirmada (CHoCH 1m) | 10 | 10 | 2 | 8 | 0 | **20.00%** | 20.00% | 1.60 | **-120.0** | **-1200** | R$ -1,200 | 0.40 | 1200 | 2/5 |
| `Compra após Falso Rompimento da Mínima (Sweep 1m)` | Compra após Falso Rompimento da Mínima (Sweep 1m) | 9 | 9 | 0 | 9 | 0 | **0.00%** | 0.00% | 0.00 | **-258.9** | **-2330** | R$ -2,330 | 0.00 | 2330 | 0/6 |
| `Venda após Falso Rompimento da Máxima (Sweep 1m)` | Venda após Falso Rompimento da Máxima (Sweep 1m) | 8 | 8 | 2 | 6 | 0 | **25.00%** | 25.00% | 1.58 | **-90.0** | **-720** | R$ -720 | 0.53 | 1120 | 2/5 |
| `Compra após Falso Rompimento da Mínima (Sweep 10m)` | Compra após Falso Rompimento da Mínima (Sweep 10m) | 7 | 7 | 2 | 5 | 0 | **28.57%** | 28.57% | 1.50 | **-76.4** | **-535** | R$ -535 | 0.60 | 1035 | 2/2 |
| `Compra com Reversão Confirmada (CHoCH 1m)` | Compra com Reversão Confirmada (CHoCH 1m) | 7 | 7 | 3 | 4 | 0 | **42.86%** | 42.86% | 1.59 | **+27.9** | **+195** | R$ +195 | 1.19 | 755 | 2/4 |
| `Compra no Reteste de 50% do FVG de Deslocamento (C.E. 5m)` | Compra no Reteste de 50% do FVG de Deslocamento (C.E. 5m) | 6 | 6 | 2 | 4 | 0 | **33.33%** | 33.33% | 1.58 | **-35.8** | **-215** | R$ -215 | 0.79 | 515 | 2/4 |
| `Venda com Reversão Confirmada (CHoCH 2m)` | Venda com Reversão Confirmada (CHoCH 2m) | 6 | 6 | 0 | 6 | 0 | **0.00%** | 0.00% | 0.00 | **-252.5** | **-1515** | R$ -1,515 | 0.00 | 1515 | 0/6 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 2m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 2m) | 6 | 6 | 2 | 4 | 0 | **33.33%** | 33.33% | 1.52 | **-42.5** | **-255** | R$ -255 | 0.76 | 775 | 1/1 |
| `Venda com Reversão Confirmada (CHoCH 30m)` | Venda com Reversão Confirmada (CHoCH 30m) | 5 | 5 | 4 | 1 | 0 | **80.00%** | 80.00% | 1.57 | **+269.0** | **+1345** | R$ +1,345 | 6.27 | 255 | 2/1 |
| `Compra de Rompimento Estrutural (BOS 5m / Breakout com Continuidade)` | Compra de Rompimento Estrutural (BOS 5m / Breakout com Continuidade) | 4 | 4 | 2 | 1 | 1 | **50.00%** | 66.67% | 1.60 | **+137.5** | **+550** | R$ +550 | 3.20 | 250 | 2/0 |
| `Compra no Reteste de 50% do FVG de Deslocamento (C.E. 10m)` | Compra no Reteste de 50% do FVG de Deslocamento (C.E. 10m) | 4 | 4 | 1 | 3 | 0 | **25.00%** | 25.00% | 1.57 | **-91.2** | **-365** | R$ -365 | 0.52 | 515 | 1/3 |
| `Compra no Reteste de 50% do FVG de Deslocamento (C.E. 60m)` | Compra no Reteste de 50% do FVG de Deslocamento (C.E. 60m) | 3 | 3 | 1 | 2 | 0 | **33.33%** | 33.33% | 1.58 | **-35.0** | **-105** | R$ -105 | 0.79 | 505 | 1/2 |
| `Compra com Reversão Confirmada (CHoCH 10m)` | Compra com Reversão Confirmada (CHoCH 10m) | 3 | 3 | 0 | 3 | 0 | **0.00%** | 0.00% | 0.00 | **-251.7** | **-755** | R$ -755 | 0.00 | 755 | 0/2 |
| `Venda com Reversão Confirmada (CHoCH 60m)` | Venda com Reversão Confirmada (CHoCH 60m) | 3 | 3 | 0 | 2 | 1 | **33.33%** | 0.00% | 0.46 | **-128.3** | **-385** | R$ -385 | 0.23 | 500 | 1/2 |
| `Venda com Reversão Confirmada (CHoCH 10m)` | Venda com Reversão Confirmada (CHoCH 10m) | 3 | 3 | 1 | 2 | 0 | **33.33%** | 33.33% | 1.60 | **-33.3** | **-100** | R$ -100 | 0.80 | 500 | 1/1 |
| `Compra com Reversão Confirmada (CHoCH 2m)` | Compra com Reversão Confirmada (CHoCH 2m) | 3 | 3 | 0 | 3 | 0 | **0.00%** | 0.00% | 0.00 | **-253.3** | **-760** | R$ -760 | 0.00 | 760 | 0/3 |
| `Venda de Rompimento Estrutural (BOS 5m / Breakdown com Continuidade)` | Venda de Rompimento Estrutural (BOS 5m / Breakdown com Continuidade) | 3 | 3 | 1 | 2 | 0 | **33.33%** | 33.33% | 1.60 | **-33.3** | **-100** | R$ -100 | 0.80 | 500 | 1/1 |
| `Compra com Reversão Confirmada (CHoCH 30m)` | Compra com Reversão Confirmada (CHoCH 30m) | 3 | 3 | 1 | 2 | 0 | **33.33%** | 33.33% | 1.60 | **-33.3** | **-100** | R$ -100 | 0.80 | 500 | 0/1 |
| `Compra de Rompimento Estrutural (BOS 30m / Breakout com Continuidade)` | Compra de Rompimento Estrutural (BOS 30m / Breakout com Continuidade) | 2 | 2 | 0 | 2 | 0 | **0.00%** | 0.00% | 0.00 | **-250.0** | **-500** | R$ -500 | 0.00 | 500 | 0/2 |
| `Compra de Rompimento de Topo com Continuidade (Breakout 2m)` | Compra de Rompimento de Topo com Continuidade (Breakout 2m) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.60 | **+75.0** | **+150** | R$ +150 | 1.60 | 250 | 1/1 |
| `Compra no Reteste de 50% do FVG de Deslocamento (C.E. 30m)` | Compra no Reteste de 50% do FVG de Deslocamento (C.E. 30m) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.54 | **+70.0** | **+140** | R$ +140 | 1.54 | 260 | 1/1 |
| `Venda após Falso Rompimento da Máxima (Sweep 10m)` | Venda após Falso Rompimento da Máxima (Sweep 10m) | 2 | 2 | 0 | 2 | 0 | **0.00%** | 0.00% | 0.00 | **-252.5** | **-505** | R$ -505 | 0.00 | 505 | 0/2 |
| `Compra no Reteste de 50% do FVG de Deslocamento (C.E. 2m)` | Compra no Reteste de 50% do FVG de Deslocamento (C.E. 2m) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.60 | **+75.0** | **+150** | R$ +150 | 1.60 | 250 | 1/1 |
| `Venda com Reversão Confirmada (CHoCH 15m)` | Venda com Reversão Confirmada (CHoCH 15m) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.60 | **+75.0** | **+150** | R$ +150 | 1.60 | 250 | 1/1 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 1m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 1m) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.60 | **+75.0** | **+150** | R$ +150 | 1.60 | 250 | 1/1 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 10m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 10m) | 2 | 2 | 0 | 2 | 0 | **0.00%** | 0.00% | 0.00 | **-250.0** | **-500** | R$ -500 | 0.00 | 500 | 0/2 |
| `Compra de Rompimento Estrutural (BOS 10m / Breakout com Continuidade)` | Compra de Rompimento Estrutural (BOS 10m / Breakout com Continuidade) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.60 | **+75.0** | **+150** | R$ +150 | 1.60 | 250 | 1/0 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 5m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 5m) | 2 | 2 | 1 | 1 | 0 | **50.00%** | 50.00% | 1.60 | **+75.0** | **+150** | R$ +150 | 1.60 | 250 | 1/0 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 60m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 60m) | 1 | 1 | 0 | 1 | 0 | **0.00%** | 0.00% | 0.00 | **-250.0** | **-250** | R$ -250 | 0.00 | 250 | 0/1 |
| `Operação no Extremo Inferior do Caixote (5m)` | Operação no Extremo Inferior do Caixote (5m) | 1 | 1 | 0 | 0 | 1 | **100.00%** | 0.00% | ∞ | **+20.0** | **+20** | R$ +20 | ∞ | 0 | 1/0 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 15m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 15m) | 1 | 1 | 1 | 0 | 0 | **100.00%** | 100.00% | ∞ | **+400.0** | **+400** | R$ +400 | ∞ | 0 | 1/0 |
| `Venda com Reversão Confirmada (CHoCH 5m)` | Venda com Reversão Confirmada (CHoCH 5m) | 1 | 1 | 0 | 1 | 0 | **0.00%** | 0.00% | 0.00 | **-255.0** | **-255** | R$ -255 | 0.00 | 255 | 0/1 |
| `Venda no Reteste de 50% do FVG de Deslocamento (C.E. 30m)` | Venda no Reteste de 50% do FVG de Deslocamento (C.E. 30m) | 1 | 1 | 0 | 1 | 0 | **0.00%** | 0.00% | 0.00 | **-255.0** | **-255** | R$ -255 | 0.00 | 255 | 0/1 |
| `Venda de Rompimento Estrutural (BOS 10m / Breakdown com Continuidade)` | Venda de Rompimento Estrutural (BOS 10m / Breakdown com Continuidade) | 1 | 1 | 0 | 1 | 0 | **0.00%** | 0.00% | 0.00 | **-260.0** | **-260** | R$ -260 | 0.00 | 260 | 0/1 |
| `Compra no Reteste de 50% do FVG de Deslocamento (C.E. 1m)` | Compra no Reteste de 50% do FVG de Deslocamento (C.E. 1m) | 1 | 1 | 0 | 1 | 0 | **0.00%** | 0.00% | 0.00 | **-250.0** | **-250** | R$ -250 | 0.00 | 250 | 0/1 |

## 3. Diagnóstico `B3OpeningDrive` (09:00–09:15 BRT)
- Total de alertas emitidos: `21` (Operacionais `>= 80 pts`: `16` | Radares informativos: `5`).
- Sem as tags Profit-only de pré-leilão (`PRT`/`QTE`/`FLEI`), a abertura foi ancorada no primeiro negócio real `COPY_TICKS_TRADE` de cada dia.

## 4. Diagnóstico `WhaleFlowV2` com MT5 Puro (`from_mt5_tick`, sem corretoras)
- **`tier1_only=True`:** `55,639` negócios `>= 100 cts` → clusters: `0`, armados: `0`, **sinais: `0`** (rejeições: `{}`).
- **`tier1_only=False`:** `55,639` negócios `>= 100 cts` → clusters: `0`, armados: `0`, **sinais: `0`** (rejeições: `{}`).
- *Conclusão técnica:* confirma que a camada de atribuição institucional por corretora (`TIER_1_US`) depende de `buy_agent`/`sell_agent`, ausente na API nativa do MT5.

## 5. Pregões Processados (Novembro/2026 — `WINZ26`)

| Data | Ticks Reais | Inst. (`>=20`) | Grandes (`>=100`) | Open | High | Low | Close | VWAP EOD | Spread Médio (RTH) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2026-11-03 | 7,400,261 | 70,046 | 1,542 | 169340 | 169355 | 166470 | 168035 | 167429.31 | 5.44 |
| 2026-11-04 | 6,808,253 | 80,422 | 2,339 | 169365 | 170090 | 168390 | 169530 | 169301.00 | 5.63 |
| 2026-11-05 | 7,195,926 | 118,292 | 2,759 | 170000 | 170975 | 167355 | 167495 | 169318.54 | 5.40 |
| 2026-11-06 | 6,297,233 | 109,803 | 2,960 | 167850 | 170990 | 167575 | 170720 | 169530.92 | 5.55 |
| 2026-11-09 | 6,107,280 | 130,309 | 3,357 | 170940 | 174425 | 170515 | 174235 | 172152.80 | 5.35 |
| 2026-11-10 | 6,298,693 | 129,567 | 3,187 | 173720 | 175350 | 172450 | 173305 | 173816.13 | 5.43 |
| 2026-11-11 | 5,134,547 | 123,841 | 2,441 | 173770 | 174850 | 173300 | 173375 | 174212.78 | 5.24 |
| 2026-11-12 | 5,848,646 | 153,264 | 2,750 | 173165 | 173575 | 171685 | 172770 | 172626.96 | 5.26 |
| 2026-11-13 | 4,991,746 | 132,968 | 2,728 | 172900 | 174430 | 172495 | 174360 | 173690.54 | 5.28 |
| 2026-11-16 | 5,623,595 | 138,749 | 2,979 | 173505 | 173660 | 170100 | 171000 | 171677.05 | 5.32 |
| 2026-11-17 | 5,851,568 | 154,055 | 3,502 | 170950 | 173410 | 170355 | 171540 | 172032.95 | 5.32 |
| 2026-11-18 | 6,286,099 | 174,210 | 3,708 | 171105 | 171780 | 168560 | 168970 | 170077.44 | 5.32 |
| 2026-11-19 | 6,584,911 | 150,711 | 3,427 | 169870 | 169950 | 167230 | 167605 | 168616.81 | 5.41 |
| 2026-11-23 | 6,614,933 | 123,940 | 3,118 | 166780 | 167270 | 165345 | 166250 | 166320.53 | 5.38 |
| 2026-11-24 | 6,263,726 | 131,895 | 3,106 | 165465 | 168935 | 165180 | 165285 | 166858.66 | 5.37 |
| 2026-11-25 | 6,727,933 | 120,455 | 3,036 | 164650 | 168300 | 164510 | 167725 | 166444.53 | 5.40 |
| 2026-11-26 | 6,986,863 | 125,821 | 3,878 | 169790 | 179895 | 169340 | 178960 | 173950.80 | 5.77 |
| 2026-11-27 | 7,722,282 | 93,648 | 2,603 | 184000 | 185655 | 177050 | 177600 | 180764.76 | 6.09 |
| 2026-11-30 | 6,751,353 | 89,693 | 2,219 | 178220 | 179975 | 177315 | 179780 | 178800.48 | 5.33 |
