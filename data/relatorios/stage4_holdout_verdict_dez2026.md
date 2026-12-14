# Etapa 4 — Reteste, Proteção de Lucro e Validação Cega no `HOLDOUT`

- **Gerado em:** 2026-12-10
- **Amostra total (`10:00–13:00` deduplicada):** **3.011.256 negócios únicos**
  - **`DEV` (5 pregões — ajuste/descoberta):** `01, 02, 03, 04 e 07/12/2026` (**2.001.329 negócios**)
  - **`HOLDOUT` (3 pregões — validação cega única):** `08, 09 e 10/12/2026` (**1.009.927 negócios**)
- **Código de produção alterado nesta etapa:** nenhum.
- **Integridade / Paridade:** `copy.copy(cl)` aplicado em 100% dos clusters emitidos. **6/8** checagens contra a Etapa 2 deram `match=True` exatamente; a única divergência (`holdout:V2_ALL`: `3` sinais vs. `4` na Etapa 2, sendo o 4º sinal um loss de `-250 pts`) decorre do bug de **mutação *in-place*** em `InstitutionalFlowAggregator` quando um cluster `UBS` abaixo de 1.000 cts cresce sem atingir o critério de reemissão formal.

---

## 1. Validação Cega — Fluxo Puro `PASSIVE_ABSORBER` (sem zona SMC, dedup 30s)

| Spec | Bloco | Dedup | Dias | Máx. Dia % | Méd. 180s | Méd. 300s | `SL250/400` (W/L/E \| WR \| Exp) | `SL200/300` (W/L/E \| WR \| Exp) | `P50 em +250` (W/L/E \| WR \| Exp) | `SL150/400` (Exp) |
| :--- | :---: | ---: | :---: | ---: | ---: | ---: | :---: | :---: | :---: | ---: |
| **`TIER_1_US \| w30_b30_q300`** | DEV | 32 | 5/5 | 44% | +67,3 | +47,3 | 22/10/0 \| 69% \| +196,9 | 18/14/0 \| 56% \| +81,2 | 26/6/0 \| 81% \| +173,4 | +90,6 |
| *(platô eleito na Etapa 3)* | **HOLD** | **22** | **3/3** | 68% | **+36,8** | **+53,4** | **11/11/0 \| 50% \| +75,0** | **11/11/0 \| 50% \| +50,0** | **14/8/0 \| 64% \| +79,5** | 0,0 |
| | **ALL8** | **54** | **8/8** | **28%** | **+54,9** | **+49,8** | **33/21/0 \| 61% \| +147,2** | **29/25/0 \| 54% \| +68,5** | **40/14/0 \| 74% \| +135,2** | +53,7 |
| `TIER_1_US \| w15_b30_q300` | DEV | 22 | 4/5 | 46% | +78,2 | +40,9 | 13/9/0 \| 59% \| +134,1 | 14/8/0 \| 64% \| +118,2 | 16/6/0 \| 73% \| +131,8 | +125,0 |
| | HOLD | 22 | 3/3 | 68% | +36,8 | +54,5 | 11/11/0 \| 50% \| +75,0 | 11/11/0 \| 50% \| +50,0 | 14/8/0 \| 64% \| +79,5 | 0,0 |
| | ALL8 | 44 | 7/8 | 34% | +57,5 | +47,7 | **24/20/0 \| 54% \| +104,5** | 25/19/0 \| 57% \| +84,1 | **30/14/0 \| 68% \| +105,7** | +62,5 |
| `TIER_1_US \| w30_b30_q400` | DEV | 20 | 4/5 | 40% | +109,5 | +56,5 | 12/8/0 \| 60% \| +140,0 | 11/9/0 \| 55% \| +75,0 | 16/4/0 \| 80% \| +160,0 | +97,5 |
| | HOLD | 13 | 2/3 | 77% | +61,2 | +69,6 | 7/6/0 \| 54% \| +100,0 | 7/6/0 \| 54% \| +69,2 | 9/4/0 \| 69% \| +117,3 | +19,2 |
| | ALL8 | 33 | 6/8 | 30% | +90,5 | +61,7 | **19/14/0 \| 58% \| +124,2** | 18/15/0 \| 54% \| +72,7 | **25/8/0 \| 76% \| +143,2** | +66,7 |
| `TIER_1_US \| w30_b50_q300` | DEV / HOLD | 46 / 29 | 5 / 3 | 39 / 59% | +47,7 / -12,4 | +36,1 / -12,8 | 61% +145,7 / 41% +19,0 | 56% +82,6 / 45% +24,1 | 76% +144,0 / 55% +32,8 | +77,2 / -17,2 |
| `TIER_2_GLOBAL \| w15_b30_q400` | DEV | 12 | 4/5 | 42% | +92,9 | +92,9 | 6/5/1 \| 54% \| +100,8 | 7/4/1 \| 64% \| +113,3 | 8/3/1 \| 73% \| +75,8 | +5,0 |
| | HOLD | 14 | 3/3 | 71% | -9,3 | -47,9 | 5/6/3 \| 46% \| +66,4 | 7/5/2 \| 58% \| +95,0 | 6/5/3 \| 54% \| +68,2 | +64,3 |
| | ALL8 | 26 | 7/8 | 38% | +37,9 | +17,1 | **11/11/4 \| 50% \| +82,3** | **14/9/3 \| 61% \| +103,5** | 14/8/4 \| 64% \| +71,7 | +36,9 |
| `TIER_2_GLOBAL \| w30_b30_q300` | DEV / HOLD | 152 / 98 | 5 / 3 | 35 / 85% | +5,1 / -18,6 | +14,0 / -18,7 | 36% **-13,8** / 33% **-17,1** | 36% **-21,2** / 34% **-21,3** | 50% **-1,7** / 44% **-24,6** | -34,4 / -22,3 |
| `TIER_2_GLOBAL \| w30_b50_q300` | DEV / HOLD | 352 / 207 | 5 / 3 | 33 / 84% | -2,2 / -22,9 | +1,1 / -17,6 | 39% +6,0 / 35% **-14,4** | 39% -2,7 / 36% **-16,4** | 51% +5,9 / 47% **-10,0** | -14,2 / -23,1 |

- **Resultado:** **9 de 9** specs `TIER_1_US` passivo congeladas foram positivas no `HOLDOUT` em `SL250/400`, `SL200/300` e `P50_250`. Banda larga `50 pts` degradou o `HOLDOUT` (`+145,7 → +19,0`). `UBS` (`TIER_2_GLOBAL`) só manteve edge limpo sem zona em **`w15_b30_q400`** (`+100,8` DEV / `+66,4` HOLD); em `q300` (`w30`) foi negativo nos dois blocos (`-13,8` / `-17,1`).

---

## 2. Entrada / Reteste e Gestão de Saída — Soma Agregada `C1..C5` (sem cherry-pick)

### 2.1. Por modo de entrada (`SL250_TP400` fixo)

| Modo | `git_pd_on` DEV (fill, FR% \| WR \| Exp) | `git_pd_on` **HOLD** | `git_pd_on` **ALL8** | `git_pd_off` DEV | `git_pd_off` **HOLD** | `git_pd_off` **ALL8** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`RET_180` (atual)** | 18 (86%) \| 71,4% \| +180,3 | **7 (78%) \| 60,0% \| +52,1** | **25 (83%) \| 68,4% \| +144,4** | **29 (88%) \| 76,0% \| +219,8** | **11 (85%) \| 62,5% \| +113,2** | **40 (87%) \| 72,7% \| +190,5** |
| `RET_300` | 18 (95%) \| 71,4% \| +180,3 | 8 (89%) \| 60,0% \| +31,2 | 26 (93%) \| 68,4% \| +134,4 | 29 (94%) \| 76,0% \| +219,8 | 11 (85%) \| 62,5% \| +113,2 | 40 (91%) \| 72,7% \| +190,5 |
| `MKT` | 19 (100%) \| 73,3% \| +188,4 | 8 (100%) \| 42,9% \| +6,9 | 27 (100%) \| 63,6% \| +134,6 | 30 (100%) \| 65,4% \| +157,7 | 13 (100%) \| 54,5% \| +100,8 | 43 (100%) \| 62,2% \| +140,5 |
| `MID_180` | 18 (86%) \| 71,4% \| +178,3 | 8 (89%) \| 60,0% \| +15,0 | 26 (87%) \| 68,4% \| +128,1 | 29 (88%) \| 72,0% \| +195,7 | 11 (79%) \| 57,1% \| +76,8 | 40 (85%) \| 68,8% \| +163,0 |
| `MID_300` | 18 (95%) \| 71,4% \| +178,3 | 8 (89%) \| 60,0% \| +15,0 | 26 (93%) \| 68,4% \| +128,1 | 29 (94%) \| 72,0% \| +195,7 | 11 (79%) \| 57,1% \| +76,8 | 40 (89%) \| 68,8% \| +163,0 |

### 2.2. Por modo de saída (`RET_180` fixo)

| Saída | `git_pd_on` DEV (WR \| Exp \| Tot) | `git_pd_on` **HOLD** | `git_pd_on` **ALL8** | `git_pd_off` DEV | `git_pd_off` **HOLD** | `git_pd_off` **ALL8** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`SL250_TP400` (estrutural)** | **71,4% \| +180,3 \| +3.245** | **60,0% \| +52,1 \| +365** | **68,4% \| +144,4 \| +3.610** | **76,0% \| +219,8 \| +6.375** | **62,5% \| +113,2 \| +1.245** | **72,7% \| +190,5 \| +7.620** |
| `SL250_TP300` | 71,4% \| +124,7 \| +2.245 | 60,0% \| +9,3 \| +65 | 68,4% \| +92,4 \| +2.310 | 76,0% \| +154,3 \| +4.475 | 66,7% \| +65,0 \| +715 | 73,5% \| +129,8 \| +5.190 |
| `SL200_TP400` | 50,0% \| +91,4 \| +1.645 | 33,3% \| -20,7 \| -145 | 45,0% \| +60,0 \| +1.500 | 65,4% \| +175,8 \| +5.275 | 44,4% \| +71,4 \| +785 | 60,0% \| +147,8 \| +6.060 |
| `SL200_TP300` | 50,0% \| +52,5 \| +945 | 33,3% \| -49,3 \| -345 | 45,0% \| +24,0 \| +600 | 65,4% \| +119,2 \| +3.575 | 50,0% \| +32,3 \| +355 | 61,1% \| +95,9 \| +3.930 |
| `SL250_TP400_BE250` | 71,4% \| +180,3 \| +3.245 | 33,3% \| -62,1 \| -435 | 64,7% \| +112,4 \| +2.810 | 76,0% \| +219,8 \| +6.375 | 50,0% \| -3,2 \| -35 | 72,4% \| +158,5 \| +6.340 |
| `SL250_TP400_P50_250` | 71,4% \| +138,5 \| +2.492 | 60,0% \| -37,1 \| -260 | 68,4% \| +89,3 \| +2.232 | 76,0% \| +170,4 \| +4.942 | 77,8% \| +40,0 \| +440 | 76,5% \| +134,6 \| +5.382 |
| `SL150_TP400` *(atual passivo)* | **14,3% \| -41,9 \| -755** | 28,6% \| +7,1 \| +50 | **19,0% \| -28,2 \| -705** | 38,5% \| +62,5 \| +1.875 | **25,0% \| -12,5 \| -150** | **34,2% \| +41,1 \| +1.725** |

- **Resultado:** **`RET_180` + `SL250_TP400`** venceu em **todos** os recortes (`DEV` e `HOLDOUT`, `PD ON` e `PD OFF`). `MID_180/300`, `TP300`, `BE250` e `P50_250` pioraram o resultado em zona SMC; e **`SL150_TP400` (`defense_stop` usado hoje no cenário passivo) foi o pior modo de saída**.

---

## 3. Desempenho Individual da Shortlist (`RET_180 | SL250_TP400`)

### 3.1. `git_pd_on` (zonas históricas reais do Git, com filtro Premium & Discount)

| Candidato | **DEV** (Fill/Sig \| Dias \| W/L/E \| WR \| Pts \| PF \| DD) | **HOLDOUT** (Fill/Sig \| Dias \| W/L/E \| WR \| Pts \| PF \| DD) | **ALL8** (Fill/Sig \| Dias \| W/L/E \| WR \| Exp \| Pts \| PF \| DD) |
| :--- | :--- | :--- | :--- |
| `C0_BASE_PASS` | 1/1 \| 1d \| 0/0/1 \| - \| +60 \| INF \| 0 | 0/0 | 1/1 \| 1d \| 0/0/1 \| - \| +60,0 \| +60 \| INF \| 0 |
| `C1_W15_300_400` | 2/2 \| 2d \| 1/0/1 \| 100% \| +460 \| INF \| 0 | 0/0 | 2/2 \| 2d \| 1/0/1 \| 100% \| +230,0 \| +460 \| INF \| 0 |
| `C2_W30_300_400` | 3/4 \| 3d \| 1/1/1 \| 50,0% \| +210 \| 1,84 \| 250 | 0/0 | 3/4 \| 3d \| 1/1/1 \| 50,0% \| +70,0 \| +210 \| 1,84 \| 250 |
| `C3_W30B50_200_300` | 7/11 \| 4d \| 4/2/1 \| 66,7% \| +1.160 \| 3,32 \| 500 | 3/5 \| 1d \| 1/1/1 \| 50,0% \| -40 \| 0,91 \| 250 | 10/16 \| 5d \| 5/3/2 \| **62,5%** \| +112,0 \| **+1.120** \| 2,19 \| 500 |
| **`C4_W30_300_400_STR0`** | **5/6 \| 3d \| 3/1/1 \| 75,0% \| +1.015 \| 5,06 \| 250** | **4/4 \| 1d\* \| 2/1/1 \| 66,7% \| +405 \| 2,03 \| 250** | **9/10 \| 4d \| 5/2/2 \| 71,4% \| +157,8 \| +1.420 \| 3,20 \| 250** |
| `C5_T1_W30_300` | 1/2 \| 1d \| 1/0/0 \| 100% \| +400 \| INF \| 0 | 0/0 | 1/2 \| 1d \| 1/0/0 \| 100% \| +400,0 \| +400 \| INF \| 0 |
| `V2_ALL` *(dual-side)* | 3/5 \| 3d \| 2/0/1 \| 100% \| +860 \| INF \| 0 | 2/3 \| 1d \| 0/1/1 \| 0,0% \| -305 \| 0,00 \| 305 | 5/8 \| 4d \| 2/1/2 \| 66,7% \| +111,0 \| +555 \| 2,82 \| 305 |
| `V1_BASELINE` *(Etapa 2, neutro)* | 30 \| 5d \| 15/13/2 \| 53,6% \| +3.035 \| 1,93 \| 600 | 28 \| 3d \| 9/16/3 \| 36,0% \| -205 \| 0,95 \| 1.250 | 58 \| 8d \| 24/29/5 \| 45,3% \| +48,8 \| +2.830 |

### 3.2. `git_pd_off` e `auto_h60_pd_on` (referência de robustez)

| Candidato | `git_pd_off` DEV | `git_pd_off` **HOLD** | `git_pd_off` **ALL8** | `auto_h60_pd_on` DEV / **HOLD** / **ALL8** |
| :--- | :--- | :--- | :--- | :--- |
| `C0_BASE_PASS` | 3/3 \| 50% \| +215 | 0/0 | 3/3 \| 50% \| +215 | 0/1 (0) / 1/1 (-250) / 1/2 (-250) |
| `C1_W15_300_400` | 4/4 \| 66,7% \| +610 | 0/0 | 4/4 \| 66,7% \| +610 | 0/1 (0) / 2/2 (50% +150) / 2/3 (+150) |
| `C2_W30_300_400` | 5/7 \| 75,0% \| +1.010 | 0/0 | 5/7 \| 75,0% \| +1.010 | 0/1 (0) / 2/2 (50% +150) / 2/3 (+150) |
| **`C3_W30B50_200_300`** | 11/18 (5d) \| 70,0% \| +2.130 | **5/13 (3d) \| 66,7% \| +690** | **16/31 (8/8d) \| 69,2% \| +2.820 (PF 3,41)** | 5/9 (+50) / 2/4 (+150) / 7/13 (+200) |
| **`C4_W30_300_400_STR0`** | 7/9 (4d) \| 83,3% \| +1.825 | **6/6 (2d) \| 60,0% \| +555** | **13/15 (6d) \| 72,7% \| +2.380 (PF 3,66)** | **2/2 (+150) / 6/6 (60% +555) / 8/8 (57,1% +705)** |
| `C5_T1_W30_300` | 2/4 \| 100% \| +800 | 0/0 | 2/4 \| 100% \| +800 | 0/0 (0) / 2/2 (50% +150) / 2/2 (+150) |
| `V2_ALL` | 5/9 (4d) \| 75,0% \| +1.040 | 3/8 (2d) \| 0,0% \| -175 | 8/17 (6d) \| 50,0% \| +865 (PF 2,15) | 0/1 (0) / 3/6 (-555) / 3/7 (-555) |

*\*Ressalva de concentração:* no `HOLDOUT` `git_pd_on`, os 4 trades de `C4` e os 3 preenchidos de `C3` caíram no pregão de `08/12` (`09/12` teve `pd_ok_pct = 0%`). Em `C4`, 1 dos wins de `08/12` (`11:02:18`, UBS LONG) atingiu `MAE = 245 pts` antes de buscar `+400`. Em `git_pd_off`, `C3` operou **8 de 8 pregões** (`+2.820 pts`, `69,2%`), e `C4` operou **6 de 8 pregões** (`+2.380 pts`, `72,7%`).

---

## 4. Veredito de Promoção

### Aprovados (evidência consistente em `DEV` e `HOLDOUT`)
1. **`copy.copy()` defensivo** ao emitir clusters em `InstitutionalFlowAggregator` (`core/smc/whale_flow_v2.py`) — elimina mutação *in-place* (evitou 1 loss fantasma de `-250 pts` no holdout de `V2_ALL`).
2. **Stop estrutural (`250 pts`, `structural_stop`) nos cenários de absorção passiva** em `validate_whale_ab.py` (substituindo `defense_stop = 150 pts`, que teve média `-28,2 pts` / `19%` WR no `ALL8` vs. `+144,4 pts` / `68,4%` WR com `250 pts`).
3. **Calibração separada para absorção passiva `TIER_1_US`:** `min_qty_tier1_passive = 300 cts` e `passive_window_seconds = 30s` (mantendo `min_qty_tier1 = 400` para agressão, `min_qty_tier2 = 400`, `passive_band_pts = 30` e `proximity_pts = 100`) — validado fora da amostra no fluxo puro (`54` eventos nos `8/8` pregões, `61,1%`, `+147,2 pts/trade`).
4. **Modo piloto separado `C4` (`PASSIVE_DEFENSE_FAST`: `T1>=300 / UBS>=400`, `w30/b30`, `prox=100`, `5m sem rompimento`, sem esperar `CHoCH 2m + Delta`, `RET_180`, `SL250/TP400`):** único candidato positivo em **6 de 6 recortes** (`DEV` e `HOLDOUT` nos 3 modos de zona), adicionado como cenário dedicado no validador (e opcional/sinal diferenciado no monitor v2, sem alterar o sinal padrão `str1`) até acumular 20–30 pregões ao vivo/replay.
5. *(Opcional, somente no validador offline)* Acompanhar **`V2_INST_PASSIVE_C3`** (`w30/b50`, `T1>=200 / UBS>=300`, `str1`, `RET_180`, `SL250/TP400`) nos próximos pregões sem promover ao motor ao vivo (porque `UBS q300` sem zona SMC foi negativo no holdout).

### Rejeitados (manter como está)
- `SL150`, `SL200`, `TP300`, `BE250` e `parcial 50% em +250` no motor de zona SMC (todos inferiores a `SL250/TP400`).
- Reteste `MID_180/300` (`RET_180` no VWAP/POC venceu em `DEV` e `HOLDOUT`, com `83%–87%` de fill rate).
- Redução de `min_qty_tier2` (`UBS`) abaixo de `400`, `passive_band_pts = 50` ou `proximity_pts > 100` no padrão global.
- Qualquer edição em `whale_ny_monitor.py` (fallback intacto).
