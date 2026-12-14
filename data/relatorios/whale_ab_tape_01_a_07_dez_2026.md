# Validação Offline A/B e Diagnóstico de Microestrutura — `data/tape` (01 a 07/12/2026)

- **Gerado em:** 2026-12-10
- **Escopo principal:** `dia01.txt`, `dia02.txt`, `dia03.txt`, `dia04.txt`, `dia07.txt` (**5 pregões | 1.000.005 negócios válidos | 9.572.488 contratos**)
- **Referência comparativa:** `dia08.txt`, `dia09.txt`, `dia10.txt` (**3 pregões | 600.003 negócios**) e consolidado de **8 pregões** (**1.600.008 negócios**). `negocios.txt` foi excluído por ser duplicata de `dia10.txt`.
- **Motor auditado (sem alterações no código):** `validate_whale_ab.py`, `core/smc/whale_flow_v2.py` e `whale_ny_monitor.py` (baseline v1).
- **Checagem cruzada oficial:** `auto_h60_pd_on` (5 dias) validado contra `validate_whale_ab.run_ab_validation(..., auto_zones=True)` com **100% de paridade** nos 7 cenários (sinais, preenchimentos, W/L/EOD e pontuação idênticos).
- **Baseline de referência:** `53,85%` de assertividade | R:R `1,60` (SL `250` / TP `400`) | `+100,0 pts/trade`.

---

## 1. Alerta de Integridade dos Arquivos Exportados

> [!WARNING]
> **Nenhum arquivo começa às 10:00.** O Profit Pro truncou **todas** as exportações em exatamente **200.001 linhas** de trás para frente a partir de `12:59:59`, cobrindo ~88 a 124 minutos por pregão (início entre `11:13` e `11:30` nos 5 dias solicitados). Além disso, todos os arquivos foram exportados com **filtro de quantidade mínima ≥ 5 contratos** (lotes de 1 a 4 cts não constam no tape).

| Arquivo | Pregão | Início Real | Fim Real | Duração | Mín – Máx | Range (pts) | Var. Líq. (pts) | Delta Líq. (cts) | Lote Médio (`<20 cts`) | Máx Lote | Snapshot `niveis_60m.json` (Git, causal) |
| :--- | :---: | :---: | :---: | ---: | :---: | ---: | ---: | ---: | :---: | ---: | :--- |
| `dia01.txt` | 01/12/2026 | 11:29:12.195 | 12:59:59.672 | 90,8 min | 176.905 – 178.435 | 1.530 | +135 | +11.372 | 9,18 (94,6%) | 763 | `16e239c` (ref. 26/11) |
| `dia02.txt` | 02/12/2026 | 11:30:36.097 | 12:59:59.926 | 89,4 min | 173.440 – 175.165 | 1.725 | +255 | -17.333 | 9,30 (96,4%) | 1.200 | `16e239c` (snap 02/12, ref. 26/11) |
| `dia03.txt` | 03/12/2026 | 11:19:47.611 | 12:59:59.794 | 100,2 min | 171.780 – 173.925 | 2.145 | -970 | -57.682 | 10,02 (93,7%) | 407 | `3755164` (**exato pré-mercado 03/12**) |
| `dia04.txt` | 04/12/2026 | 11:13:39.145 | 12:59:59.474 | 106,3 min | 171.340 – 172.635 | 1.295 | +125 | -2.822 | 9,50 (95,9%) | 493 | `3755164` (anterior, 03/12) |
| `dia07.txt` | 07/12/2026 | 11:25:21.662 | 12:59:59.966 | 94,6 min | 171.165 – 172.885 | 1.720 | -770 | -68.989 | 9,87 (95,0%) | 1.000 | `78f818f` (**exato pré-mercado 07/12**) |
| *`dia08.txt`* | *08/12/2026* | *11:31:40.293* | *12:59:59.986* | *88,3 min* | *167.045 – 168.185* | *1.140* | *-735* | *-61.807* | *9,58 (96,4%)* | *2.475* | *`267f078` (exato pré-mercado 08/12)* |
| *`dia09.txt`* | *09/12/2026* | *10:56:16.580* | *12:59:59.911* | *123,7 min* | *168.245 – 169.545* | *1.300* | *+565* | *-7.491* | *10,76 (93,2%)* | *3.675* | *`709a693` (exato pré-mercado 09/12)* |
| *`dia10.txt`* | *10/12/2026* | *11:15:10.200* | *12:59:59.873* | *104,8 min* | *165.435 – 166.815* | *1.380* | *-650* | *-42.631* | *9,44 (95,0%)* | *4.000* | *worktree (ref. 09/12)* |

**Qualidade do parsing:** `100%` `NEGOCIOS_COMPLETO` (ambas as corretoras preenchidas em 200.001/200.001 linhas por arquivo), `0` linhas puladas, `RLP=0`, `Leilão=0`, `Direto=0` nos 5 dias (`14` diretos nos dias 08–10).  
**Dica para futuras exportações (10:00–13:00):** exportar em **2 ou 3 janelas de 1 hora** (ex.: `10:00–11:00`, `11:00–12:00`, `12:00–13:00`) para não bater no teto de 200.001 linhas do Profit Pro.  
**Atenção operacional em `data/tape/`:** `dia10.txt` não contém data na coluna `Data` (o parser assume `datetime.now()` se chamado sem `ref_date`), e `negocios.txt` duplica `dia10.txt` caso o validador seja rodado apontando para a pasta inteira.

---

## 2. Metodologia e Ressalvas Importantes

Foram executadas **6 baterias estritamente causais** (sem look-ahead):
1. **`auto_h60_pd_on` / `auto_h60_pd_off`:** modo oficial `--auto-zones` de `validate_whale_ab.py` (máx./mín. da hora cheia anterior, meia-largura `40 pts`). Como `dia01`–`dia07` começam entre `11:13` e `11:30`, **não há hora fechada anterior antes das 12:00**, deixando a janela `11:33–11:59` (1ª meia hora da abertura de NY) sem nenhuma zona.
2. **`git_json_pd_on` / `git_json_pd_off`:** zonas estruturais reais de `data/niveis_60m.json` extraídas do histórico do Git de antes de cada pregão (com e sem veto de Premium & Discount 50%).
3. **`auto_m15_pd_on` / `auto_m15_pd_off`:** proxy experimental causal de máx./mín. de blocos de **15 minutos** já fechados (últimos 4 topos/fundos), apenas para medir cobertura dentro de `11:33–11:59`.

**Ressalva crítica sobre `V1_BASELINE`:** em `whale_ny_monitor.py` (linhas 502–507), `CrossMarketState()` é instanciado offline com **viés fixo baixista** (`wsp=-1.90%`, `wdo=+0.25%`, `di1f29=+4.0`, `blue_chips="BEARISH"`), enquanto o V2 usa `CrossMarketContext()` neutro (`None`, 0 pts de macro). Além disso, o V1 não aplica o filtro Premium & Discount.

---

## 3. Resultados A/B Consolidados

### 3.1. Zonas Automáticas Oficiais (`--auto-zones` 60m, PD ON)

*(Nota: `auto_h60_pd_off` produziu números exatamente idênticos a `auto_h60_pd_on`, pois o equilíbrio `eq` das duas únicas zonas horárias fica no ponto médio entre elas.)*

#### 5 dias solicitados (`dia01, dia02, dia03, dia04, dia07`)

| Cenário | Sinais | Preench. (FR%) | Perdidos | W / L / EOD | Acerto (%) | Δ vs 53,85% | Exp. (pts) | Total (pts) | PF | Max DD | MFE méd. | MAE méd. | Delay méd. |
| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `V1_BASELINE` | 57 | 14 (100,0%) | 0 | 3 / 10 / 1 | 23,1% | -30,8 pp | -94,6 | -1.325 | 0,48 | 1.725 | 195 | 203 | 0,0s |
| `V2_ALL_MARKET` | 2 | 2 (100,0%) | 0 | 0 / 2 / 0 | 0,0% | -53,9 pp | -250,0 | -500 | 0,00 | 500 | 90 | 250 | 0,0s |
| `V2_ALL_RETEST` | 2 | 1 (50,0%) | 1 | 0 / 1 / 0 | 0,0% | -53,9 pp | -250,0 | -250 | 0,00 | 250 | 130 | 250 | 76,2s |
| `V2_TIER1_MARKET` | 2 | 2 (100,0%) | 0 | 0 / 2 / 0 | 0,0% | -53,9 pp | -250,0 | -500 | 0,00 | 500 | 122 | 250 | 0,0s |
| `V2_TIER1_RETEST` | 2 | 0 (0,0%) | 2 | 0 / 0 / 0 | - | - | 0,0 | 0 | - | 0 | 0 | 0 | 0,0s |
| `V2_TIER1_RETEST_SL150` | 2 | 0 (0,0%) | 2 | 0 / 0 / 0 | - | - | 0,0 | 0 | - | 0 | 0 | 0 | 0,0s |
| `V2_TIER1_PASSIVE_RETEST` | 0 | 0 (0,0%) | 0 | 0 / 0 / 0 | - | - | 0,0 | 0 | - | 0 | 0 | 0 | 0,0s |

- **Top rejeições `V2_ALL` (5d):** `OUTSIDE_SMC_ZONE=4.865`, `TIER3_MACRO_REQUIRED=944`, `NY_AUCTION_1130_1133=836`, `OUTROS_BLOCKED=64`, `DEFENSE_LEVEL_BROKEN=19`, `CONFIRM_EXPIRED=11`, `BREAKOUT_5M_INVALIDATED=5`.
- **Top rejeições `V2_TIER1` (5d):** `NOT_TIER1=5.946`, `NY_AUCTION_1130_1133=836`, `OUTSIDE_SMC_ZONE=11`.
- **Top rejeições `V2_TIER1_PASSIVE` (5d):** `NOT_PASSIVE=3.463`, `NOT_TIER1=2.496`, `NY_AUCTION_1130_1133=836`, `OUTSIDE_SMC_ZONE=1`.

#### Referência 3 dias (`dia08–dia10`) e Consolidado 8 dias (`dia01–dia10`) — `auto_h60_pd_on`

| Cenário | 3d Ref. (Fill \| W/L/E \| WR \| Pts) | 8d Total (Fill \| W/L/E \| WR \| Exp \| Pts \| PF \| DD) |
| :--- | :--- | :--- |
| `V1_BASELINE` | 13 \| 6/4/3 \| 60,0% \| +1.245 | 27 \| 9/14/4 \| 39,1% \| -3,0 \| -80 \| 0,98 \| 1.975 |
| `V2_ALL_MARKET` | 4 \| 1/2/1 \| 33,3% \| -20 | 6 \| 1/4/1 \| 20,0% \| -86,7 \| -520 \| 0,48 \| 520 |
| `V2_ALL_RETEST` | 2 (40%) \| 0/1/1 \| 0,0% \| -305 | 3 (42,9%) \| 0/2/1 \| 0,0% \| -185,0 \| -555 \| 0,00 \| 555 |
| `V2_TIER1_MARKET` | 3 \| 1/1/1 \| 50,0% \| +230 | 5 \| 1/3/1 \| 25,0% \| -54,0 \| -270 \| 0,64 \| 500 |
| `V2_TIER1_RETEST` | 0 (0%, 3 perd.) \| 0/0/0 \| - \| 0 | 0 (0,0%, 5 perd.) \| 0/0/0 \| - \| 0,0 \| 0 \| - \| 0 |
| `V2_TIER1_PASSIVE_RETEST` | 0 \| 0/0/0 \| - \| 0 | 0 \| 0/0/0 \| - \| 0,0 \| 0 \| - \| 0 |

---

### 3.2. Zonas Reais Históricas (`niveis_60m.json` do Git, causal) — PD ON

#### 5 dias solicitados (`dia01, dia02, dia03, dia04, dia07`)

| Cenário | Sinais | Preench. (FR%) | Perdidos | W / L / EOD | Acerto (%) | Δ vs 53,85% | Exp. (pts) | Total (pts) | PF | Max DD | MFE méd. | MAE méd. | Delay méd. |
| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `V1_BASELINE` | 96 | 18 (100,0%) | 0 | 8 / 8 / 2 | 50,0% | -3,9 pp | +79,2 | +1.425 | 1,71 | 500 | 257 | 171 | 0,0s |
| `V2_ALL_MARKET` | 4 | 4 (100,0%) | 0 | 2 / 1 / 1 | 66,7% | +12,8 pp | +148,8 | +595 | 3,38 | 250 | 250 | 159 | 0,0s |
| `V2_ALL_RETEST` | 4 | 4 (100,0%) | 0 | 2 / 1 / 1 | 66,7% | +12,8 pp | +152,5 | +610 | 3,44 | 250 | 279 | 139 | 24,6s |
| `V2_TIER1_MARKET` | 2 | 2 (100,0%) | 0 | 1 / 1 / 0 | 50,0% | -3,9 pp | +75,0 | +150 | 1,60 | 250 | 215 | 155 | 0,0s |
| `V2_TIER1_RETEST` | 2 | 1 (50,0%) | 1 | 1 / 0 / 0 | 100,0% | +46,1 pp | +400,0 | +400 | INF | 0 | 400 | 55 | 0,0s |
| `V2_TIER1_RETEST_SL150` | 2 | 1 (50,0%) | 1 | 1 / 0 / 0 | 100,0% | +46,1 pp | +400,0 | +400 | INF | 0 | 400 | 55 | 0,0s |
| `V2_TIER1_PASSIVE_RETEST` | 0 | 0 (0,0%) | 0 | 0 / 0 / 0 | - | - | 0,0 | 0 | - | 0 | 0 | 0 | 0,0s |

- **Top rejeições `V2_ALL` (5d):** `OUTSIDE_SMC_ZONE=4.279`, `TIER3_MACRO_REQUIRED=905`, `NY_AUCTION_1130_1133=836`, `PREMIUM_DISCOUNT_VETO=632`, `OUTROS_BLOCKED=64`, `COOLDOWN_ACTIVE=14`, `DEFENSE_LEVEL_BROKEN=10`.
- **Somente os 2 dias com JSON exato do próprio pregão (`dia03` + `dia07`):**
  - `V1_BASELINE`: 8 preench., `4/3/1`, `57,1%` (`+3,3 pp`), `+106,9 pts/trade`, **`+855 pts`**, PF `2,14`.
  - `V2_ALL_MARKET`: 2 preench., `1/0/1`, `100,0%`, `+222,5 pts/trade`, **`+445 pts`**.
  - `V2_ALL_RETEST`: 2 preench., `1/0/1`, `100,0%`, `+230,0 pts/trade`, **`+460 pts`**.
  - `V2_TIER1_*`: 0 sinais.

#### Referência 3 dias (`dia08–dia10`) e Consolidado 8 dias (`dia01–dia10`) — `git_json_pd_on`

| Cenário | 3d Ref. (Fill \| W/L/E \| WR \| Pts) | 8d Total (Fill \| W/L/E \| WR \| Exp \| Pts \| PF \| DD) |
| :--- | :--- | :--- |
| `V1_BASELINE` | 14 \| 5/6/3 \| 45,5% \| +1.005 | 32 \| 13/14/5 \| 48,1% \| +75,9 \| +2.430 \| 1,69 \| 750 |
| `V2_ALL_MARKET` | 1 \| 0/1/0 \| 0,0% \| -250 | 5 \| 2/2/1 \| 50,0% \| +69,0 \| +345 \| 1,69 \| 455 |
| `V2_ALL_RETEST` | 1 (50%) \| 0/0/1 \| - \| -55 | 5 (83,3%) \| 2/1/2 \| 66,7% \| +111,0 \| +555 \| 2,82 \| 250 |
| `V2_TIER1_MARKET` | 1 \| 0/1/0 \| 0,0% \| -250 | 3 \| 1/2/0 \| 33,3% \| -33,3 \| -100 \| 0,80 \| 500 |
| `V2_TIER1_RETEST` | 0 (0%, 1 perd.) \| 0/0/0 \| - \| 0 | 1 (33,3%, 2 perd.) \| 1/0/0 \| 100,0% \| +400,0 \| +400 \| INF \| 0 |
| `V2_TIER1_PASSIVE_RETEST` | 0 \| 0/0/0 \| - \| 0 | 0 \| 0/0/0 \| - \| 0,0 \| 0 \| - \| 0 |

### 3.3. Zonas Reais Históricas (`niveis_60m.json` do Git) — PD OFF (efeito do filtro Premium & Discount)

| Cenário | 5d Solicitados (Fill \| W/L/E \| WR \| Exp \| Pts) | 8d Consolidado (Fill \| W/L/E \| WR \| Exp \| Pts \| PF) |
| :--- | :--- | :--- |
| `V2_ALL_MARKET` | 6 \| 2/3/1 \| 40,0% \| +15,8 \| +95 | 10 \| 3/5/2 \| 37,5% \| +7,5 \| +75 \| 1,06 |
| `V2_ALL_RETEST` | 5 (83,3%) \| 2/2/1 \| 50,0% \| +72,0 \| +360 | 7 (63,6%) \| 2/3/2 \| 40,0% \| +62,1 \| +435 \| 1,58 |
| `V2_TIER1_MARKET` | 3 \| 1/2/0 \| 33,3% \| -33,3 \| -100 | 6 \| 2/3/1 \| 40,0% \| +21,7 \| +130 \| 1,17 |
| `V2_TIER1_RETEST` | 2 (66,7%) \| 1/1/0 \| 50,0% \| +75,0 \| +150 | 2 (33,3%) \| 1/1/0 \| 50,0% \| +75,0 \| +150 \| 1,60 |
| `V2_TIER1_RETEST_SL150` | 2 (66,7%) \| 1/1/0 \| 50,0% \| +125,0 \| +250 | 2 (33,3%) \| 1/1/0 \| 50,0% \| +125,0 \| +250 \| 2,67 |

- **Leitura:** manter o filtro **Premium & Discount ON** melhorou a expectativa em todos os cenários `V2_ALL` (`+15,8 → +148,8 pts` em 5d; `+7,5 → +69,0 pts` em 8d no `MARKET`; `+72,0 → +152,5 pts` em 5d e `+62,1 → +111,0 pts` em 8d no `RETEST`). Porém, quando o `niveis_60m.json` fica defasado (`dia01`: `pdOK=0,0%`; `dia09`: `pdOK=0,0%`), o filtro silencia 100% da sessão.

### 3.4. Diagnóstico Experimental — Proxy Causal 15m (`auto_m15`, cobrindo 11:33–11:59)

| Cenário | `auto_m15_pd_on` — 5d | `auto_m15_pd_on` — 8d | `auto_m15_pd_off` — 5d | `auto_m15_pd_off` — 8d |
| :--- | :--- | :--- | :--- | :--- |
| `V1_BASELINE` | 32f \| 10/17/5 \| 37,0% \| +245 | 49f \| 17/24/8 \| 41,5% \| +1.175 | 32f \| 10/17/5 \| 37,0% \| +245 | 49f \| 17/24/8 \| 41,5% \| +1.175 |
| `V2_ALL_MARKET` | 2f \| 0/2/0 \| 0,0% \| -500 | 6f \| 2/3/1 \| 40,0% \| +130 | 4f \| 0/4/0 \| 0,0% \| -1.000 | 8f \| 2/5/1 \| 28,6% \| -320 |
| `V2_ALL_RETEST` | 1f \| 0/1/0 \| 0,0% \| -250 | 2f \| 0/1/1 \| 0,0% \| -305 | 2f \| 0/2/0 \| 0,0% \| -500 | 4f \| 0/3/1 \| 0,0% \| -805 |
| `V2_TIER1_MARKET` | 2f \| 0/2/0 \| 0,0% \| -500 | 5f \| 1/3/1 \| 25,0% \| -270 | 4f \| 0/4/0 \| 0,0% \| -1.000 | 7f \| 1/5/1 \| 16,7% \| -770 |
| `V2_TIER1_RETEST` | 0f (2 perd.) \| 0 | 0f (5 perd.) \| 0 | 2f (2 perd.) \| 1/1/0 \| +150 | 2f (5 perd.) \| 1/1/0 \| +150 |

- Mesmo elevando o tempo em zona de `14%–29%` (`auto_h60`) para `45%–91%` (`auto_m15`), o V2 continuou gerando apenas **2 a 4 sinais em 5 dias**. Logo, **a escassez de sinais do V2 NÃO é causada apenas pelo corte das 11:13–11:30** — ela vem dos filtros de tier/lote/score descritos na Seção 5.

---

## 4. Desempenho Dia a Dia e Trades Individuais (`git_json_pd_on`)

| Dia | Ticks em Zona | Ticks PD OK | `V1_BASELINE` (Sig/Fill \| W/L/E \| Pts) | `V2_ALL_MARKET` | `V2_ALL_RETEST` | `V2_TIER1_MARKET` | `V2_TIER1_RETEST` |
| :--- | ---: | ---: | :--- | :--- | :--- | :--- | :--- |
| `dia01` | 27,8% | 0,0% | 29 / 5 \| 1/3/1 \| -130 | 0 | 0 | 0 | 0 |
| `dia02` | 13,2% | 13,2% | 5 / 2 \| 1/1/0 \| +150 | 1f \| 1/0/0 \| +400 | 1f \| 1/0/0 \| +400 | 1f \| 1/0/0 \| +400 | 1f \| 1/0/0 \| +400 |
| `dia03` | 26,0% | 15,4% | 18 / 4 \| 2/2/0 \| +300 | 1f \| 1/0/0 \| +400 | 1f \| 1/0/0 \| +400 | 0 | 0 |
| `dia04` | 30,2% | 30,2% | 11 / 3 \| 2/1/0 \| +550 | 1f \| 0/1/0 \| -250 | 1f \| 0/1/0 \| -250 | 1f \| 0/1/0 \| -250 | 0f (1 perd.) |
| `dia07` | 37,9% | 19,7% | 33 / 4 \| 2/1/1 \| +555 | 1f \| 0/0/1 \| +45 | 1f \| 0/0/1 \| +60 | 0 | 0 |
| *`dia08`* | *30,1%* | *21,8%* | *31 / 5 \| 3/1/1 \| +1.015* | *0* | *0* | *0* | *0* |
| *`dia09`* | *48,7%* | *0,0%* | *64 / 7 \| 2/4/1 \| -95* | *0* | *0* | *0* | *0* |
| *`dia10`* | *38,5%* | *10,3%* | *38 / 2 \| 0/1/1 \| +85* | *1f \| 0/1/0 \| -250* | *1f \| 0/0/1 \| -55* | *1f \| 0/1/0 \| -250* | *0f (1 perd.)* |

### Todos os sinais `V2_ALL_MARKET` (`git_json_pd_off`, marcando quais passaram no PD ON)

| Dia | Hora | Dir. | Corretora (Tier / Papel) | Setup | Lote | Score | PD ON? | Mercado | Reteste | Resultado (Mkt) | MFE / MAE (Mkt) |
| :--- | :---: | :---: | :--- | :--- | ---: | ---: | :---: | ---: | ---: | ---: | :---: |
| `dia01` | 12:30:15 | SHORT | Goldman (`T1` / `AGGR`) | `EXHAUSTION_ABSORPTION` | 433 | 80 | Não | 177.090 | 177.190 | LOSS (-250) | 55 / 250 |
| `dia02` | 11:49:12 | LONG | Merrill (`T1` / `AGGR`) | `AGGRESSIVE_PULLBACK` | 449 | 90 | **Sim** | 173.980 | 173.975 | WIN (+400) | 400 / 60 |
| `dia03` | 11:25:18 | LONG | UBS (`T2` / `AGGR`) | `EXHAUSTION_ABSORPTION` | 1.040 | 85 | **Sim** | 173.465 | 173.405 | WIN (+400) | 400 / 220 |
| `dia04` | 12:11:49 | LONG | Goldman (`T1` / `AGGR`) | `AGGRESSIVE_PULLBACK` | 543 | 90 | **Sim** | 171.815 | 171.690 | LOSS (-250) | 30 / 250 |
| `dia07` | 12:10:43 | LONG | UBS (`T2` / `AGGR`) | `AGGRESSIVE_PULLBACK` | 1.288 | 85 | Não | 171.595 | 171.530 | LOSS (-250) | **320** / 250 |
| `dia07` | 12:45:55 | SHORT | UBS (`T2` / `PASSIVE`) | `PASSIVE_DEFENSE` | 942 | 80 | **Sim** | 171.335 | 171.350 | EOD (+45) | 170 / 105 |
| *`dia08`* | *12:04:47* | *SHORT* | *Goldman (`T1` / `AGGR`)* | *`EXHAUSTION_ABSORPTION`* | *418* | *90* | *Não* | *167.965* | *168.140* | *WIN (+400)* | *400 / 0* |
| *`dia09`* | *11:03:03* | *SHORT* | *UBS (`T2` / `AGGR`)* | *`AGGRESSIVE_PULLBACK`* | *1.003* | *85* | *Não* | *168.610* | *168.635* | *LOSS (-250)* | ***365** / 250* |
| *`dia09`* | *12:54:07* | *SHORT* | *Merrill (`T1` / `AGGR`)* | *`AGGRESSIVE_PULLBACK`* | *421* | *80* | *Não* | *169.375* | *169.445* | *EOD (+80)* | *175 / 15* |
| *`dia10`* | *12:05:17* | *LONG* | *Goldman (`T1` / `AGGR`)* | *`EXHAUSTION_ABSORPTION`* | *910* | *90* | **Sim** | *165.770* | *165.550* | *LOSS (-250)* | ***345** / 250* |

*(Em `V1_BASELINE` com `git_json_pd_on`, **zero** dos 32 trades preenchidos em 8 dias vieram de `TIER_1_US`: 13 `UBS`, 11 `XP`, 5 `Genial`, 2 `Ideal` e 1 `Nova Futura`; por direção foram 23 `SHORT` [44%, +1.430] vs. 9 `LONG` [56%, +1.000].)*

---

## 5. Microestrutura: Volume por Tier, Lote Mínimo e Edge Pós-Cluster (Sem Zona SMC)

### 5.1. Participação Real de Volume (5 dias, compra + venda = 19.144.976 pontas)

| Tier | Contratos | Participação | Corretoras presentes |
| :--- | ---: | ---: | :--- |
| `TIER_3_DMA` | 14.929.580 | **77,98%** | Ideal (27,40%), XP (24,38%), Genial (13,76%), BTG (12,45%) |
| `OUTROS` | 2.165.566 | **11,31%** | Agora (5,65%), Santander (2,00%), Itaú (0,84%), CM Capital (0,73%), Nova Futura (0,39%), ... |
| `TIER_2_GLOBAL` | 1.832.502 | **9,57%** | **100% UBS** (nenhum Barclays/BNP/Deutsche/SocGen nos 8 dias) |
| `TIER_1_US` | 217.328 | **1,14%** | Goldman (0,38%), Morgan (0,28%), Merrill, Citigroup, JP Morgan |

### 5.2. Sensibilidade do Lote Mínimo `TIER_1_US` (clusters iniciais nos 5 dias)

| `min_qty_tier1` | `AGGRESSOR` (5d) | `PASSIVE_ABSORBER` (5d) | Total (5d) |
| ---: | ---: | ---: | ---: |
| 150 cts | 82 | 77 | 159 |
| 200 cts | 60 | 39 | 99 |
| 250 cts | 47 | 23 | 70 |
| 300 cts | 39 | 10 | 49 |
| **400 cts (atual)** | **16** | **2** | **18** *(4 no leilão 11:30–11:33)* |

### 5.3. Retorno Futuro Seguindo o Lado do Cluster (dedup 30s, **sem filtro de zona SMC**)

| Grupo (`Tier \| Papel`) | Amostra (`30s`) | Méd. 30s (%+) | Méd. 180s (%+) | Méd. 300s (%+) | MFE / MAE 5m | Barreira `SL150/TP300` (W/L/E \| WR \| Exp) | Barreira `SL250/TP400` (W/L/E \| WR \| Exp) |
| :--- | ---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`TIER_1_US \| PASSIVE` (5d)** | 2 | +200,0 (100%) | +225,0 (100%) | +162,5 (100%) | 438 / 43 | 2/0/0 \| 100,0% \| +300,0 | 2/0/0 \| 100,0% \| +400,0 |
| **`TIER_1_US \| PASSIVE` (8d)\*** | 10 | +58,5 (80%) | +129,5 (70%) | +123,5 (60%) | 318 / 123 | 5/5/0 \| 50,0% \| +75,0 | **7/3/0 \| 70,0% \| +205,0** |
| **`TIER_2_GLOBAL \| PASSIVE` (5d)** | 4 | +38,8 (75%) | +158,8 (100%) | +126,2 (50%) | 244 / 99 | 1/2/1 \| 33,3% \| 0,0 | 2/1/1 \| 66,7% \| +183,3 |
| **`TIER_2_GLOBAL \| PASSIVE` (8d)** | 12 | +14,6 (58%) | +90,8 (67%) | +97,5 (58%) | 217 / 99 | 5/5/2 \| 50,0% \| +75,0 | **5/3/4 \| 62,5% \| +156,2** |
| `TIER_1_US \| AGGRESSOR` (5d) | 12 | -29,6 (42%) | +62,5 (58%) | +65,4 (67%) | 247 / 168 | 5/7/0 \| 41,7% \| +37,5 | 3/7/2 \| 30,0% \| -55,0 |
| `TIER_1_US \| AGGRESSOR` (8d) | 20 | -7,8 (50%) | +37,8 (60%) | +17,8 (55%) | 217 / 174 | 6/13/1 \| 31,6% \| -7,9 | 4/12/4 \| 25,0% \| -87,5 |
| `TIER_2_GLOBAL \| AGGRESSOR` (5d) | 280 | +5,4 (49%) | +8,6 (53%) | +4,5 (54%) | 209 / 202 | 91/176/14 \| 34,1% \| +3,4 | 94/160/27 \| 37,0% \| -9,4 |
| `TIER_2_GLOBAL \| AGGRESSOR` (8d) | 510 | +3,7 (48%) | +6,5 (52%) | +5,0 (51%) | 189 / 184 | 158/329/24 \| 32,4% \| -4,0 | 165/280/66 \| 37,1% \| -9,0 |
| `TIER_3_DMA \| AGGRESSOR` (8d) | 973 | -1,4 (47%) | -4,0 (47%) | -4,7 (48%) | 183 / 190 | — | — |
| `TIER_3_DMA \| PASSIVE` (8d) | 1.242 | -1,2 (49%) | -1,1 (50%) | -1,0 (49%) | 180 / 181 | — | — |

*\*Ressalva de concentração:* 7 dos 11 clusters brutos `TIER_1_US | PASSIVE_ABSORBER` dos 8 dias ocorreram em `dia10` entre `11:21` e `11:29` (Citigroup na compra). Mesmo assim, somando `dia02`, `dia03`, `dia04`, `dia07`, `dia08`, `dia09` e `dia10`, o contraste entre **absorção passiva institucional (`TIER_1` + `TIER_2`)** e **agressão (`TIER_1` + `TIER_2`)** ou **DMA (`TIER_3`)** é o sinal mais consistente de toda a amostra.

---

## 6. Sensibilidade Diagnóstica de SL / TP (em `git_json`)

| Estratégia (Amostra) | `SL100/TP200` | `SL150/TP250` | `SL150/TP300` | `SL150/TP400` | `SL200/TP300` | `SL200/TP400` | `SL250/TP400` (atual) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `V1_BASELINE` 5d (`n=18`) | 22,2% \| -600 | 47,1% \| +655 | 43,8% \| +975 | 37,5% \| +1.125 | 56,2% \| +1.525 | **50,0% \| +1.825** | 50,0% \| +1.425 |
| `V1_BASELINE` 8d (`n=32`) | 25,0% \| -800 | 36,7% \| +10 | 34,5% \| +480 | 27,6% \| +380 | 55,2% \| +2.530 | **46,4% \| +2.865** | 48,1% \| +2.430 |
| `V2_ALL_MARKET` PD ON 5d (`n=4`) | 25,0% \| -100 | 33,3% \| -5 | 33,3% \| +45 | 33,3% \| +145 | 33,3% \| -55 | 33,3% \| +45 | **66,7% \| +595** |
| `V2_ALL_MARKET` PD ON 8d (`n=5`) | 40,0% \| +100 | 50,0% \| +245 | **50,0% \| +345** | 25,0% \| -5 | 50,0% \| +245 | 25,0% \| -155 | **50,0% \| +345** |
| `V2_ALL_RETEST` PD ON 5d (`n=4`) | 66,7% \| +360 | 33,3% \| +10 | 33,3% \| +60 | 33,3% \| +160 | 66,7% \| +460 | **66,7% \| +660** | 66,7% \| +610 |
| `V2_ALL_RETEST` PD ON 8d (`n=5`) | 66,7% \| +305 | 33,3% \| -45 | 33,3% \| +5 | 33,3% \| +105 | 66,7% \| +405 | **66,7% \| +605** | 66,7% \| +555 |
| `V2_ALL_MARKET` PD OFF 8d (`n=10`) | 55,6% \| +680 | 62,5% \| +925 | **62,5% \| +1.175** | 25,0% \| +25 | 62,5% \| +1.025 | 25,0% \| -275 | 37,5% \| +75 |
| `V2_ALL_RETEST` PD OFF 8d (`n=7`) | 66,7% \| +660 | 50,0% \| +360 | 50,0% \| +510 | 20,0% \| +185 | **66,7% \| +860** | 40,0% \| +585 | 40,0% \| +435 |

---

## 7. Principais Gargalos e Pontos Candidatos a Alteração (Aguardando Análise)

1. **Coleta de dados (`10:00–13:00` reais):** antes de otimizar parâmetros definitivos, exportar em fatias de 1h para escapar do limite de 200.001 linhas do Profit Pro e remover a cópia duplicada `data/tape/negocios.txt`.
2. **Calibração do lote mínimo para `PASSIVE_ABSORBER` (`TIER_1_US` + `TIER_2_GLOBAL`):** com `400 cts`, `V2_TIER1_PASSIVE_RETEST` teve **0 sinais** em 8 dias (dos 11 clusters, 9 ficaram fora da zona SMC, 1 no leilão 11:30–11:33 e 1 vetado por PD). Testar em A/B:
   - `min_qty_tier1` passivo em `200` / `250` / `300` cts (e opcionalmente `passive_window_seconds` de `15s` → `20–30s` ou `proximity_pts` `100` → `150 pts`).
   - Incluir `V2_INSTITUTIONAL_PASSIVE_RETEST` (`TIER_1_US + TIER_2_GLOBAL` passivo) no validador.
3. **Manter `TIER_3_DMA` e `UBS AGGRESSOR < 1.000` bloqueados como gatilho isolado:** no teste sem zona (8d), `TIER_3_DMA` (`n=973` aggr / `1.242` pass) e `UBS AGGRESSOR` (`n=510`) tiveram expectativa próxima de zero/negativa.
4. **Mecânica do Reteste em `TIER_1_US`:** esperar `CHoCH 2m + Delta >= 50` faz o preço andar `70–245 pts` antes de lançar a ordem limite no VWAP/POC original, derrubando o *fill rate* para `0%` (`auto_h60`) e `33,3%` (`git_json_pd_on`). Vale testar reteste em **retração de 50% do movimento** (entre `anchor_price` e `market_entry_price`), entrada híbrida (limite até `X` pts de distância) ou `retest_timeout_sec` maior (`300s`).
5. **Proteção de alvo após `+300 pts`:** em `git_json_pd_off` (8d, `n=10`), 3 de 5 stops no `V2_ALL_MARKET` atingiram **MFE de `+320`, `+345` e `+365 pts`** antes de voltar para `-250`. Vale testar **TP em `300 pts`** ou **parcial / breakeven ao atingir `+250 pts`**.
6. **Correções de instrumentação e justeza do A/B:**
   - Em `core/smc/whale_flow_v2.py` (linha 1868): contabilizar `self._reject("SCORE_BELOW_MIN")` quando `score < min_score` (hoje os clusters `TIER_2_GLOBAL` < 1.000 cts com score 75 são descartados silenciosamente).
   - Em `core/smc/whale_flow_v2.py` (linhas 1753–1765): revisar a regra de substituição do `armed_setup` na mesma zona — no `dia04`, um cluster `TIER_2_GLOBAL` prévio em `V2_ALL` alterou a âncora retida para o cluster de Goldman (`q=543 @ 171.690` vs. `q=653 @ 171.570` em `V2_TIER1`).
   - Em `validate_whale_ab.py`: neutralizar o `CrossMarketState` do `V1_BASELINE` no modo offline (para eliminar o viés fixo baixista de `-1,90%` no WSP) e suportar inferência de data / pareamento de `niveis_60m.json` por pregão (evitando que `dia10.txt` herde `datetime.now()`).
   - Alerta de `niveis_60m.json` desatualizado: `dia01` e `dia09` ficaram com `0,0%` de ticks elegíveis no filtro PD porque todas as zonas próximas estavam do lado oposto ao `equilibrium_50`.
