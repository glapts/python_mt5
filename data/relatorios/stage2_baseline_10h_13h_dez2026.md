# Etapa 2 — Baseline Limpo `10:00–13:00` (Whale Flow v1 Neutro vs. v2 Instrumentado)

- **Gerado em:** 2026-12-10
- **Amostra total deduplicada:** **3.011.256 negócios únicos** (`62.983` linhas sobrepostas removidas via união de multiconjuntos; `negocios.txt` removido; `dia10_10h.txt.txt` → `dia10_10h.txt`; `Novo(a) Documento de Texto.txt` → `dia03.txt`).
- **Divisão anti-overfitting:**
  - **DEV (ajuste/descoberta — 5 pregões):** `01/12`, `02/12`, `03/12`, `04/12`, `07/12` (**2.001.329 negócios únicos**, todos `10:00:00–12:59:59`).
  - **HOLDOUT (validação fora da amostra — 3 pregões):** `08/12`, `09/12`, `10/12` (**1.009.927 negócios únicos**).
- **Instrumentação aplicada (sem alterar parâmetros de trade):**
  - `core/smc/whale_flow_v2.py`: contagem única por setup armado de `SCORE_BELOW_MIN`; prioridade monotônica de tier/papel em `_arm_cluster` (evita que `TIER_2_GLOBAL` rebaixe `TIER_1_US` já armado).
  - `validate_whale_ab.py`: `CrossMarketState` neutro por padrão no `V1_BASELINE` offline (`--legacy-v1-macro` opcional), `infer_ref_date_from_filename`, `merge_and_deduplicate_file_trades`, `--zones-map` / `zones_by_day`, cobertura diária (`in_zone_pct` / `pd_ok_pct`) com alerta automático quando `pd_ok_pct == 0.0%`, e 8º cenário `V2_INSTITUTIONAL_PASSIVE_RETEST` (`TIER_1_US + TIER_2_GLOBAL`).
  - `tests/test_whale_flow_v2.py`: **11/11 testes aprovados**.

## 1. Cobertura Deduplicada por Pregão

| Pregão | Bloco | Arquivos | Brutas | Duplicadas | Únicas | Início → Fim | Range (pts) | Var. Líq. | Delta Líq. | Gaps > 10s |
| :---: | :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | :--- |
| 2026-12-01 | DEV | 3 | 423.734 | -2.629 | 421.105 | `10:00:00 → 12:59:59` | 3.190 | -2.720 | -98.396 | nenhum |
| 2026-12-02 | DEV | 3 | 425.668 | 0 | 425.668 | `10:00:00 → 12:59:59` | 2.405 | -630 | -100.158 | `11:29:59–11:30:36` (36,2s, leilão NY) |
| 2026-12-03 | DEV | 3 | 382.655 | -23.430 | 359.225 | `10:00:00 → 12:59:59` | 2.145 | -730 | -71.638 | nenhum |
| 2026-12-04 | DEV | 3 | 381.714 | -20.236 | 361.478 | `10:00:00 → 12:59:59` | 1.785 | +995 | +20.124 | nenhum |
| 2026-12-07 | DEV | 3 | 448.304 | -14.451 | 433.853 | `10:00:00 → 12:59:59` | 2.630 | -205 | -79.015 | nenhum |
| 2026-12-08 | HOLDOUT | 3 | 462.293 | -1.154 | 461.139 | `10:00:00 → 12:59:59` | 1.445 | -425 | -53.113 | nenhum |
| 2026-12-09 | HOLDOUT | 1 | 200.001 | 0 | 200.001 | `10:56:16 → 12:59:59` | 1.300 | +565 | -7.491 | nenhum |
| 2026-12-10 | HOLDOUT | 3 | 349.870 | -1.083 | 348.787 | `10:00:00 → 12:59:59` | 1.805 | -1.235 | -66.863 | nenhum |

## 2. Baseline A/B — `DEV` (5 dias `10:00–13:00` | 2.001.329 negócios | V1 macro neutro)

| Cenário | `auto_h60` PD ON | Git `niveis_60m.json` PD ON | Git `niveis_60m.json` PD OFF | Somente JSON exato (`03/12` + `07/12`) |
| :--- | :--- | :--- | :--- | :--- |
| `V1_BASELINE` | 23f \| `7/14/2` \| 33,3% \| -740 | 30f \| `15/13/2` \| **53,6%** \| **+3.035** (`+101,2`) | 30f \| `15/13/2` \| 53,6% \| +3.035 | 18f \| `10/7/1` \| 58,8% \| +2.305 |
| `V2_ALL_MARKET` | 1f \| `0/1/0` \| 0,0% \| -250 | 5f \| `3/1/1` \| **75,0%** \| **+995** (`+199,0`, PF 4,98) | 9f \| `4/4/1` \| 50,0% \| +645 (`+71,7`) | 3f \| `2/0/1` \| 100,0% \| +845 |
| `V2_ALL_RETEST` | 0f (1 perd.) \| 0 | 3f (60%) \| `2/0/1` \| **100,0%** \| **+860** (`+286,7`, DD 0) | 5f (56%) \| `3/1/1` \| 75,0% \| +1.040 | 2f (67%) \| `1/0/1` \| 100,0% \| +460 |
| `V2_TIER1_MARKET` | 0f \| 0 | 2f \| `1/1/0` \| 50,0% \| +150 | 4f \| `1/3/0` \| 25,0% \| -350 | 0f \| 0 |
| `V2_TIER1_RETEST` | 0f \| 0 | 1f (50%) \| `1/0/0` \| 100,0% \| +400 | 3f (75%) \| `1/2/0` \| 33,3% \| -95 | 0f \| 0 |
| `V2_TIER1_RETEST_SL150` | 0f \| 0 | 1f (50%) \| `1/0/0` \| 100,0% \| +400 | 3f (75%) \| `1/2/0` \| 33,3% \| +105 | 0f \| 0 |
| `V2_TIER1_PASSIVE_RETEST` | 0f \| 0 | 0f \| 0 | 1f \| `0/1/0` \| 0,0% \| -145 (MFE 290) | 0f \| 0 |
| `V2_INSTITUTIONAL_PASSIVE_RETEST` | 0f (1 perd.) \| 0 | 1f \| `0/0/1` \| - \| +60 (MFE 185) | 3f \| `1/1/1` \| 50,0% \| +315 (MFE 292) | 1f \| `0/0/1` \| - \| +60 |

- **Comparação V1 legado (baixista) em `dev_git_json_pd_on`:** disparou `150` sinais (vs. `100` no modo neutro), `32` preenchidos (`16/14/2`, `53,3%`, `+97,7 pts/trade`, `+3.125 pts`).
- **Nova métrica `SCORE_BELOW_MIN` (`V2_ALL_MARKET`, `DEV`):** `21` setups com `PD ON` (`37` com `PD OFF`, `22` em `auto_h60`).
- **Alerta automático de cobertura:** `2026-12-01` com `pd_ok_pct = 0,0%` (`in_zone_pct = 15,4%`).

## 3. Baseline A/B — `HOLDOUT` (3 dias `08/12–10/12` | 1.009.927 negócios | referência fechada)

| Cenário | `auto_h60` PD ON | Git `niveis_60m.json` PD ON | Git `niveis_60m.json` PD OFF |
| :--- | :--- | :--- | :--- |
| `V1_BASELINE` | 13f \| `7/4/2` \| 63,6% \| +1.680 | 28f \| `9/16/3` \| 36,0% \| -205 | 28f \| `9/16/3` \| 36,0% \| -205 |
| `V2_ALL_MARKET` | 4f \| `1/2/1` \| 33,3% \| -20 | 3f \| `0/3/0` \| 0,0% \| -750 | 7f \| `1/5/1` \| 16,7% \| -770 |
| `V2_ALL_RETEST` | 3f (50%) \| `0/2/1` \| 0,0% \| -555 | 2f (50%) \| `0/1/1` \| 0,0% \| -305 | 3f (38%) \| `0/2/1` \| 0,0% \| -175 |
| `V2_TIER1_MARKET` | 3f \| `1/1/1` \| 50,0% \| +230 | 1f \| `0/1/0` \| 0,0% \| -250 | 3f \| `1/1/1` \| 50,0% \| +230 |
| `V2_TIER1_PASSIVE_RETEST` | 1f \| `0/1/0` \| 0,0% \| -150 | 0f \| 0 | 0f \| 0 |
| `V2_INSTITUTIONAL_PASSIVE_RETEST` | 1f \| `0/1/0` \| 0,0% \| -150 | 0f \| 0 | 0f \| 0 |

- **Alerta automático de cobertura:** `2026-12-09` com `pd_ok_pct = 0,0%` (`in_zone_pct = 48,7%`).

## 4. Microestrutura Pós-Cluster Sem Zona SMC (`min_qty=400`, dedup 30s) — `DEV` vs. `HOLDOUT`

| Grupo (`Tier \| Papel`) | Amostra | `n` (30s) | MFE / MAE 5m | `SL150/TP300` (W/L/E \| WR \| Exp) | `SL200/TP300` (W/L/E \| WR \| Exp) | `SL250/TP400` (W/L/E \| WR \| Exp) |
| :--- | :---: | ---: | :---: | :---: | :---: | :---: |
| **`TIER_1_US \| PASSIVE`** | DEV | 5 | 359 / 159 | 3/2/0 \| 60,0% \| **+120,0** | 3/2/0 \| 60,0% \| **+100,0** | 2/3/0 \| 40,0% \| **+10,0** |
| **`TIER_1_US \| PASSIVE`** | HOLDOUT | 8 | 288 / 143 | 3/5/0 \| 37,5% \| **+18,8** | 4/4/0 \| 50,0% \| **+50,0** | 5/3/0 \| 62,5% \| **+156,2** |
| **`TIER_2_GLOBAL \| PASSIVE`** | DEV | 12 | 250 / 162 | 5/6/1 \| 45,5% \| **+54,5** | 7/4/1 \| 63,6% \| **+118,2** | 6/5/1 \| 54,5% \| **+104,5** |
| **`TIER_2_GLOBAL \| PASSIVE`** | HOLDOUT | 14 | 205 / 233 | 6/7/1 \| 46,2% \| **+57,7** | 7/5/2 \| 58,3% \| **+91,7** | 5/6/3 \| 45,5% \| **+45,5** |
| `TIER_1_US \| AGGRESSOR` | DEV | 14 | 260 / 166 | 6/8/0 \| 42,9% \| +42,9 | 8/6/0 \| 57,1% \| +85,7 | 4/8/2 \| 33,3% \| -33,3 |
| `TIER_1_US \| AGGRESSOR` | HOLDOUT | 8 | 171 / 183 | 1/6/1 \| 14,3% \| -85,7 | 1/6/1 \| 14,3% \| -128,6 | 1/5/2 \| 16,7% \| -141,7 |
| `TIER_2_GLOBAL \| AGGRESSOR` | DEV | 565 | 216 / 205 | 192/360/14 \| 34,8% \| +6,5 | 227/321/18 \| 41,4% \| +7,1 | 213/326/27 \| 39,5% \| +6,9 |
| `TIER_2_GLOBAL \| AGGRESSOR` | HOLDOUT | 351 | 191 / 176 | 113/228/10 \| 33,1% \| -0,9 | 137/198/16 \| 40,9% \| +4,5 | 125/187/39 \| 40,1% \| +10,4 |
| `TIER_3_DMA \| AGGRESSOR` | DEV / HOLD | 1.272 / 591 | 202/212 · 187/190 | ruído (-10,8 a +0,4 pts em 300s) | — | — |
| `TIER_3_DMA \| PASSIVE` | DEV / HOLD | 1.388 / 800 | 203/202 · 182/184 | ruído (-1,9 a +2,0 pts em 300s) | — | — |

**Síntese para a Etapa 3:** `PASSIVE_ABSORBER` institucional (`TIER_1_US` + `UBS`) foi o **único** padrão positivo nos **dois** conjuntos independentes (`DEV` e `HOLDOUT`) em todas as barreiras testadas (`SL200/TP300` somado = **`21W / 15L / 3EOD` | `58,3%` | `+91,7 pts/trade`** sem filtro de zona SMC).
